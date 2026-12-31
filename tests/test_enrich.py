"""The closer look at an event: a full-resolution still, and the plates readable on it.

A plate named in an alert points at a car; a misread plate points at the wrong one. These tests
pin when a reading is kept, which vehicle it is attached to, and that nothing here can lose an
event or hold an alert for ever.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import numpy as np
import pytest

from gorgona.ai.describe import Description, ObjectDetail
from gorgona.ai.enrich import Enricher, Job, _closest
from gorgona.ai.plates import MIN_CHAR_CONFIDENCE, Plate, PlateReader
from gorgona.core.types import Event, EventType, Severity


# -- reading a plate ---------------------------------------------------------------------
def reader(detections, readings) -> PlateReader:
    """A reader with the two models replaced by canned answers."""
    plate_reader = PlateReader()
    plate_reader._detector = SimpleNamespace(predict=lambda image: detections)
    plate_reader._ocr = SimpleNamespace(run=lambda crop, return_confidence=True: readings)
    return plate_reader


def found(x1=100, y1=100, x2=200, y2=140, confidence=0.9):
    box = SimpleNamespace(x1=x1, y1=y1, x2=x2, y2=y2)
    return SimpleNamespace(confidence=confidence, bounding_box=box)


def reading(plate: str, *probabilities: float):
    # The real reader returns a numpy array here, which must never be tested for truth.
    return SimpleNamespace(plate=plate, char_probs=np.array(probabilities, dtype=np.float32))


IMAGE = np.full((1080, 1920, 3), 120, np.uint8)


def test_a_confident_reading_is_reported() -> None:
    plates = reader([found()], [reading("7ABC123", *[0.95] * 7)]).read(IMAGE)
    assert [p.text for p in plates] == ["7ABC123"]
    assert plates[0].box == (95, 95, 205, 145)


def test_a_plate_washed_out_by_infrared_is_not_reported() -> None:
    """At night the plate burns to white and the reader guesses; those guesses must not ship."""
    weak = reading("3336", 0.09, 0.10, 0.58, 0.97)
    assert reader([found()], [weak]).read(IMAGE) == []


def test_too_few_characters_is_not_a_plate() -> None:
    assert reader([found()], [reading("AB", 0.99, 0.99)]).read(IMAGE) == []


def test_a_box_the_detector_doubts_is_skipped() -> None:
    assert reader([found(confidence=0.2)], [reading("7ABC123", *[0.99] * 7)]).read(IMAGE) == []


def test_the_confidence_reported_is_the_weakest_character() -> None:
    plates = reader([found()], [reading("ABC1", 0.9, 0.8, 0.71, 0.99)]).read(IMAGE)
    assert plates and plates[0].confidence == pytest.approx(0.71)
    assert plates[0].confidence >= MIN_CHAR_CONFIDENCE


def test_models_that_are_not_installed_switch_plate_reading_off() -> None:
    plate_reader = PlateReader(detector_model="no-such-model")
    assert plate_reader.read(IMAGE) == []
    assert plate_reader.unavailable, "the reason is kept for the log, and not retried per frame"


# -- attaching a plate to its vehicle ------------------------------------------------------
def vehicle(box, label="car") -> ObjectDetail:
    return ObjectDetail(label=label, confidence=0.9, box=box)


def test_the_plate_goes_to_the_vehicle_it_sits_on() -> None:
    """Boxes come from the 640x360 frame; the plate from the 1920x1080 still."""
    left, right = vehicle([10, 50, 120, 140]), vehicle([300, 60, 500, 180])
    chosen = _closest([left, right], centre=(1200.0, 300.0), scale_x=3.0, scale_y=3.0)
    assert chosen is right


def test_ambiguous_or_outside_plate_cannot_clear_a_vehicle() -> None:
    a, b = vehicle([0, 0, 100, 80]), vehicle([70, 0, 140, 90])
    assert _closest([a, b], (80, 50), 1, 1) is None
    assert _closest([a], (102, 50), 1, 1) is None


def test_a_plate_nowhere_near_a_vehicle_is_attached_to_none() -> None:
    assert _closest([vehicle([10, 10, 60, 60])], centre=(1800.0, 900.0),
                    scale_x=3.0, scale_y=3.0) is None


# -- the closer look ------------------------------------------------------------------------
class Store:
    def __init__(self) -> None:
        self.metadata: dict = {}

    def merge_metadata(self, event_id: str, metadata: dict) -> None:
        self.metadata.setdefault(event_id, {}).update(metadata)


def event() -> Event:
    return Event(camera_id="driveway", camera_name="Driveway", type=EventType.VEHICLE_DETECTED,
                 severity=Severity.WARNING, started_wall_ms=1_700_000_000_000)


def job(description: Description) -> Job:
    camera = SimpleNamespace(id="driveway", name="Driveway", kind="hd_vendor")
    return Job(event=event(), camera=camera, description=description, frame_size=(640, 360))


def build(tmp_path, still, plates=None) -> tuple[Enricher, Store]:
    from gorgona.config.schema import StorageConfig
    from gorgona.storage.paths import DataPaths

    store = Store()
    paths = DataPaths.create(tmp_path, "data")
    return Enricher(paths, store, StorageConfig(), plates, still=still), store


def run(enricher: Enricher, one: Job) -> None:
    enricher.start()
    try:
        assert enricher.submit(one).wait(10), "the closer look must always finish"
    finally:
        enricher.stop()


def test_the_still_is_saved_and_recorded(tmp_path) -> None:
    enricher, store = build(tmp_path, still=lambda cam: IMAGE)
    one = job(Description(summary="A car", objects=[vehicle([10, 50, 120, 140])]))
    run(enricher, one)
    saved = one.event.metadata["full_path"]
    assert saved.endswith("full.jpg") and store.metadata[one.event.event_id]["full_path"] == saved
    from pathlib import Path
    assert Path(saved).stat().st_size > 1000, "a real picture, not an empty file"


def test_no_full_still_when_saving_is_disabled(tmp_path) -> None:
    enricher, store = build(tmp_path, still=lambda cam: IMAGE)
    one = job(Description(objects=[vehicle([10, 50, 120, 140])]))
    one.save_snapshot = False
    run(enricher, one)
    assert "full_path" not in one.event.metadata
    assert not list(tmp_path.rglob("*.jpg"))



def test_a_plate_read_on_the_still_joins_the_description(tmp_path) -> None:
    class Plates:
        def warm_up(self):
            return True

        def read(self, image):
            return [Plate("7ABC123", 0.9, (60, 200, 200, 260))]

    car = vehicle([10, 50, 120, 140])
    enricher, store = build(tmp_path, still=lambda cam: IMAGE, plates=Plates())
    one = job(Description(summary="A white car", objects=[car]))
    run(enricher, one)
    assert car.plate == "7ABC123"
    assert one.event.metadata["summary"] == "A car, plate 7ABC123"
    assert store.metadata[one.event.event_id]["objects"][0]["plate"] == "7ABC123"


def test_a_recorder_that_gives_no_still_costs_nothing(tmp_path) -> None:
    enricher, store = build(tmp_path, still=lambda cam: None)
    one = job(Description(summary="A car", objects=[vehicle([10, 50, 120, 140])]))
    run(enricher, one)
    assert one.event.metadata == {} and store.metadata == {}


def test_a_still_that_takes_for_ever_does_not_hold_the_alert(tmp_path) -> None:
    blocked = threading.Event()
    enricher, _ = build(tmp_path, still=lambda cam: blocked.wait(30) or IMAGE)
    one = job(Description(summary="A car", objects=[vehicle([10, 50, 120, 140])]))
    enricher.start()
    try:
        done = enricher.submit(one)
        assert not done.wait(0.3), "still working"
    finally:
        blocked.set()
        enricher.stop()


def test_the_plate_models_are_loaded_before_the_first_event(tmp_path) -> None:
    """Ten seconds of model loading must not land on the first alert of the day."""
    loaded = threading.Event()

    class Plates:
        def warm_up(self):
            loaded.set()
            return True

    enricher, _ = build(tmp_path, still=lambda cam: None, plates=Plates())
    enricher.start()
    try:
        assert loaded.wait(3), "warmed up in the background at start"
    finally:
        enricher.stop()


# -- local event description -----------------------------------------------------------------
def test_closer_look_keeps_local_description_without_external_vision(tmp_path) -> None:
    enricher, store = build(tmp_path, still=lambda cam: IMAGE)
    one = job(Description(summary="A white car", objects=[vehicle([10, 50, 120, 140])]))
    one.event.metadata["summary"] = "A white car"
    store.metadata[one.event.event_id] = dict(one.event.metadata)

    run(enricher, one)
    saved = store.metadata[one.event.event_id]
    assert saved["summary"] == "A white car"
    assert "full_path" in saved
    assert "ai_summary" not in saved

def test_the_plate_models_stay_off_the_graphics_card(monkeypatch) -> None:
    """Two ONNX sessions on DirectML crashed the NVIDIA driver on 17 September."""
    import fast_plate_ocr
    import open_image_models

    asked: dict = {}

    def detector(model, **kwargs):
        asked["detector"] = kwargs
        return SimpleNamespace(predict=lambda image: [])

    def recognizer(model, **kwargs):
        asked["ocr"] = kwargs
        return SimpleNamespace(run=lambda crop, return_confidence=True: [])

    monkeypatch.setattr(open_image_models, "create_detector", detector)
    monkeypatch.setattr(fast_plate_ocr, "LicensePlateRecognizer", recognizer)
    assert PlateReader().warm_up() is True
    assert asked["detector"]["providers"] == ["CPUExecutionProvider"]
    assert asked["ocr"]["device"] == "cpu"
