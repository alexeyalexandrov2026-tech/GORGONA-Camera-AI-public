"""The look at the moment itself: the detection frame around the object, shown to the detector
at full size. It cannot come too late for a walker the way the 1080p still does, and it works on
cameras that have no still at all.
"""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace

import numpy as np

from gorgona.ai.describe import Description, ObjectDetail
from gorgona.ai.enrich import Enricher, Job
from gorgona.ai.verify import MOMENT_MIN_SIDE, moment_crop, moment_look
from gorgona.config.schema import StorageConfig
from gorgona.core.types import BBox, BGRImage, Detection, Event, EventType, Severity
from gorgona.storage.paths import DataPaths

FRAME = np.zeros((360, 640, 3), np.uint8)
WALKER = BBox(300, 150, 316, 200)  # twenty pixels wide across the garden


def detector(answer: list[Detection]) -> SimpleNamespace:
    calls: list[int] = []

    def detect_many(images: Sequence[BGRImage]) -> list[list[Detection]]:
        calls.append(len(images))
        return [answer for _ in images]

    return SimpleNamespace(detect_many=detect_many, calls=calls)


def test_the_moment_crop_keeps_room_around_a_small_box_and_is_its_own_copy() -> None:
    frame = FRAME.copy()
    crop, expected = moment_crop(frame, WALKER)
    assert min(crop.shape[:2]) >= MOMENT_MIN_SIDE - 1
    assert 0 <= expected.x1 < expected.x2 <= crop.shape[1]
    frame[:] = 255
    assert crop.max() == 0, "the event keeps the moment after the frame is reused"


def test_a_clear_person_where_it_was_seen_confirms() -> None:
    crop, expected = moment_crop(FRAME, WALKER)
    found = Detection("person", 0.74, BBox(expected.x1 - 2, expected.y1, expected.x2 + 2,
                                           expected.y2))
    look = moment_look(detector([found]).detect_many, crop, expected, "person")
    assert look.confirmed and look.where == "moment" and look.confidence == 0.74


def test_a_faint_or_misplaced_find_confirms_nothing() -> None:
    crop, expected = moment_crop(FRAME, WALKER)
    faint = Detection("person", 0.42, expected)
    assert not moment_look(detector([faint]).detect_many, crop, expected, "person").confirmed
    far = Detection("person", 0.9, BBox(0, 0, 10, 20))
    assert not moment_look(detector([far]).detect_many, crop, expected, "person").confirmed


def _job(kind: str, moment: bool) -> Job:
    event = Event(camera_id="garden", camera_name="Garden", type=EventType.PERSON_DETECTED,
                  severity=Severity.HIGH, started_wall_ms=1_700_000_000_000, confidence=0.34,
                  object_class="person", bbox=WALKER)
    camera = SimpleNamespace(id="garden", name="Garden", kind=kind)
    description = Description(summary="A person",
                              objects=[ObjectDetail(label="person", confidence=0.34,
                                                    box=[300, 150, 316, 200])])
    return Job(event=event, camera=camera, description=description, frame_size=(640, 360),
               moment=moment_crop(FRAME, WALKER) if moment else None)


class Store:
    def __init__(self) -> None:
        self.metadata: dict[str, dict] = {}

    def merge_metadata(self, event_id: str, metadata: dict) -> None:
        self.metadata.setdefault(event_id, {}).update(metadata)


def _run(tmp_path, job: Job, answer: list[Detection], still=None):  # type: ignore[no-untyped-def]
    store = Store()
    fake = detector(answer)
    enricher = Enricher(DataPaths.create(tmp_path, "data"), store, StorageConfig(), None,
                        still=still, detector=fake)  # type: ignore[arg-type]
    enricher.start()
    try:
        assert enricher.submit(job).wait(10)
    finally:
        enricher.stop()
    return store, fake


def test_confirmed_at_the_moment_the_still_cannot_undo_it(tmp_path) -> None:
    job = _job("hd_vendor", moment=True)
    crop, expected = job.moment  # type: ignore[misc]
    clear = Detection("person", 0.8, expected)
    store, fake = _run(tmp_path, job, [clear], still=lambda cam: np.zeros((1080, 1920, 3),
                                                                           np.uint8))
    meta = store.metadata[job.event.event_id]
    assert meta["verified"] is True and meta["verified_where"] == "moment"
    assert fake.calls == [1], "no second look on the still once the moment said yes"


def test_a_camera_without_stills_is_still_looked_at(tmp_path) -> None:
    job = _job("rtsp", moment=True)
    _, expected = job.moment  # type: ignore[misc]
    store, _ = _run(tmp_path, job, [Detection("person", 0.8, expected)])
    assert store.metadata[job.event.event_id]["verified"] is True


def test_not_clear_at_the_moment_the_still_gets_its_turn(tmp_path) -> None:
    job = _job("hd_vendor", moment=True)
    store, fake = _run(tmp_path, job, [], still=lambda cam: np.zeros((1080, 1920, 3), np.uint8))
    assert fake.calls == [1, 5], "the moment, then the place and four quarters of the still"
    assert store.metadata[job.event.event_id]["verified"] is False
