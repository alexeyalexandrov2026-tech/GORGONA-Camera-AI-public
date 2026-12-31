"""Sensitivity must not erase temporal, class, zone, or inference pacing boundaries."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from gorgona.ai.human_parts import HumanPartsDetector, merge_parts, palm_anchors
from gorgona.ai.human_parts_worker import HumanPartsWorker
from gorgona.config.schema import AIConfig, AppConfig, CameraConfig, EventsConfig, ZoneConfig
from gorgona.core.types import BBox, Detection, Event, EventType, Frame, Severity
from gorgona.pipeline.engine import CameraPipeline
from gorgona.pipeline.events import EventEngine
from gorgona.pipeline.zones import ZoneSet
from tests.test_detector import bare
from tests.test_events import Collector, make_track


def frame(at: float = 10.0) -> Frame:
    return Frame("yard", 1, np.zeros((360, 640, 3), np.uint8), at, int(at * 1000))


def test_person_threshold_and_nms_do_not_lower_vehicle_threshold() -> None:
    detector = bare()
    detector._conf, detector._person_conf, detector._iou = 0.5, 0.25, 0.45
    out = np.zeros((84, 3), np.float32)
    out[:4] = np.array([[320, 320, 80, 100]] * 3).T
    out[4, 0], out[6, 1], out[6, 2] = 0.3, 0.9, 0.4
    found = detector._decode(out, 1, 0, 0, 640, 640)
    assert sorted(d.label for d in found) == ["car", "person"]


@pytest.mark.parametrize(("label", "confidence", "moving", "reported"), [
    ("person", 0.32, True, True),    # weak and moving: a real person walking in
    ("person", 0.32, False, False),  # weak and still: the fence post of 24 September
    ("person", 0.9, False, True),    # clearly a person: need not move
    ("face", 0.9, True, True),       # a face behind the gate that moves
    ("face", 0.9, False, False),     # a face-like pattern that never moves
    ("hand", 0.9, True, False),      # a palm "found" in foliage is never a person alone
])
def test_a_human_needs_confirmation_and_a_weak_one_proof_of_movement(
        label: str, confidence: float, moving: bool, reported: bool) -> None:
    cam = CameraConfig(id="yard", name="Yard", kind="synthetic")
    collector = Collector()
    engine = EventEngine(cam, EventsConfig(person_min_confidence=0.3), ZoneSet([], 640, 360),
                         collector)
    track = make_track(label=label, confidence=confidence)
    track.first_bbox = track.bbox
    if moving:
        engine.note_motion([track.bbox])
    track.hits = 2
    engine.process_tracks([track], [], frame())
    assert not collector.events, "still needs a third confirmed frame"
    track.hits = 3
    engine.process_tracks([track], [], frame())
    assert (collector.types == [EventType.PERSON_DETECTED]) is reported
    if reported and label != "person":
        assert collector.events[0].metadata["human_evidence"] == label


def test_lost_person_is_not_reported_from_a_stale_track() -> None:
    collector = Collector()
    cam = CameraConfig(id="yard", name="Yard", kind="synthetic")
    engine = EventEngine(cam, EventsConfig(), ZoneSet([], 640, 360), collector)
    track = make_track()
    track.misses = 1
    engine.process_tracks([track], [], frame())
    assert not collector.events


def test_hand_respects_ignore_zone() -> None:
    collector = Collector()
    cam = CameraConfig(id="yard", name="Yard", kind="synthetic")
    zones = ZoneSet([ZoneConfig(name="ignored", kind="ignore")], 640, 360)
    engine = EventEngine(cam, EventsConfig(), zones, collector)
    engine.process_tracks([make_track(label="hand")], [], frame())
    assert not collector.events


def test_parts_inside_whole_person_and_overlapping_crops_are_deduplicated() -> None:
    a = Detection("face", 0.9, BBox(10, 10, 30, 30))
    b = Detection("face", 0.85, BBox(11, 10, 31, 30))
    assert merge_parts([a, b], []) == [a]
    assert not merge_parts([a, b], [Detection("person", 0.7, BBox(0, 0, 60, 180))])


def test_model_anchor_order_matches_ssd_layout() -> None:
    anchors = palm_anchors()
    assert anchors.shape == (2016, 2)
    np.testing.assert_allclose(anchors[0], [0.5 / 24, 0.5 / 24])
    np.testing.assert_allclose(anchors[1152], [0.5 / 12, 0.5 / 12])
    np.testing.assert_allclose(anchors[-1], [11.5 / 12, 11.5 / 12])


def test_models_must_be_present_and_verified(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="missing or invalid"):
        HumanPartsDetector(tmp_path)


def test_real_models_do_not_find_people_on_a_blank_frame() -> None:
    models = Path(__file__).resolve().parents[1] / "models"
    if not (models / "face_detection_yunet_2023mar.onnx").exists():
        pytest.skip("run scripts/fetch_human_models.py for real model smoke tests")
    cv2.setNumThreads(1)
    detector = HumanPartsDetector(models)
    assert detector.detect(frame().image) == []
    photo = cv2.imread(str(models.parent / "tests/assets/bus.jpg"))
    assert any(d.label == "face" for d in detector.detect(photo))


def test_skipped_inference_does_not_age_tracks_or_erase_overlay(monkeypatch) -> None:
    cam = CameraConfig(id="yard", name="Yard", kind="synthetic")
    detector = SimpleNamespace(detect=lambda img: [Detection("person", 0.9, BBox(1, 1, 50, 100))],
                               device="test")
    pipe = CameraPipeline(AppConfig(cameras=[cam], ai=AIConfig(motion_gated=False)), cam, detector,
                          SimpleNamespace(trigger=lambda *a: None))
    monkeypatch.setattr("gorgona.pipeline.engine.monotonic", lambda: 10.0)
    pipe._analyze(frame(), 0.25)
    before = pipe._last_detections[:]
    monkeypatch.setattr("gorgona.pipeline.engine.monotonic", lambda: 10.1)
    pipe._analyze(frame(10.1), 0.25)
    assert pipe._last_detections == before
    assert pipe._tracker._tracks[1].misses == 0


def test_waiting_for_nvr_still_does_not_block_analysis() -> None:
    cam = CameraConfig(id="yard", name="Yard", kind="synthetic")
    ready, delivered = threading.Event(), threading.Event()
    pipe = CameraPipeline(AppConfig(cameras=[cam]), cam, None,
                          SimpleNamespace(trigger=lambda *a: None),
                          enricher=SimpleNamespace(submit=lambda job: ready),
                          alert_sink=lambda *a: delivered.set())
    pipe._notify_thread = threading.Thread(target=pipe._notification_loop)
    pipe._notify_thread.start()
    try:
        event = Event(camera_id="yard", camera_name="Yard", type=EventType.PERSON_DETECTED,
                      severity=Severity.HIGH, started_wall_ms=0)
        start = time.perf_counter()
        pipe._on_event(event, frame(), [Detection("person", 0.9, BBox(1, 1, 30, 60))])
        assert time.perf_counter() - start < 0.5
        assert not delivered.is_set()
        ready.set()
        assert delivered.wait(1)
    finally:
        ready.set()
        pipe._stop.set()
        pipe._notify_thread.join(2)


def test_gate_motion_is_recorded_as_unclassified_not_a_person() -> None:
    cam = CameraConfig(id="yard", name="Yard", kind="synthetic")
    collector = Collector()
    engine = EventEngine(cam, EventsConfig(record_motion=True), ZoneSet([], 640, 360), collector)
    regions = [BBox(1, 1, 40, 80)]
    for t in (10.0, 10.3, 10.6, 11.0, 11.5):
        engine.process_motion(frame(t), regions)
    assert collector.types == [EventType.MOTION_STARTED]
    assert collector.events[0].object_class is None
    assert collector.events[0].confidence == 0


def test_sensitive_human_confirms_in_two_frames_but_vehicle_still_needs_three() -> None:
    cam = CameraConfig(id="yard", name="Yard", kind="synthetic")
    collector = Collector()
    config = EventsConfig(person_confirm_frames=2)
    engine = EventEngine(cam, config, ZoneSet([], 640, 360), collector)
    for label in ("person", "car"):
        track = make_track(label=label, track_id=1 if label == "person" else 2, confidence=0.9)
        track.hits = 2
        engine.process_tracks([track], [], frame())
    assert collector.types == [EventType.PERSON_DETECTED]


def test_status_reports_age_even_while_capture_read_is_stuck(monkeypatch) -> None:
    cam = CameraConfig(id="yard", name="Yard", kind="synthetic")
    pipe = CameraPipeline(AppConfig(cameras=[cam]), cam, None,
                          SimpleNamespace(trigger=lambda *a: None, is_recording=lambda _: False))
    pipe._latest = frame(10)
    pipe._status.capture_fps = 8
    pipe._status.ai_active = True
    monkeypatch.setattr("gorgona.pipeline.engine.monotonic", lambda: 30)
    assert pipe.status.last_frame_age == 20
    assert pipe.status.capture_fps == 0 and not pipe.status.ai_active
    # Reading status does not clobber the capture thread's counters.
    assert pipe._status.capture_fps == 8


def test_slow_detail_model_cannot_block_camera_and_pending_frames_are_bounded() -> None:
    entered, release = threading.Event(), threading.Event()

    def detect(image):
        entered.set()
        release.wait(2)
        return []

    worker = HumanPartsWorker(SimpleNamespace(detect=detect))
    try:
        original = frame()
        worker.submit("yard", original, [])
        assert entered.wait(1)
        start = time.perf_counter()
        for i in range(100):
            worker.submit("yard", frame(i + 11), [])
        assert time.perf_counter() - start < 0.5
        with worker._cv:
            assert len(worker._pending) == 1
            assert worker._pending["yard"][0].monotonic_ts == 110
        assert worker.take("yard") is None
    finally:
        release.set()
        worker.stop()
