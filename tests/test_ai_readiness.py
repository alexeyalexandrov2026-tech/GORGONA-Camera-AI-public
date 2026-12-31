"""Offline failures observed at the boundaries of capture, decisions and storage."""
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from gorgona.ai.registry import ModelRegistry, Stage
from gorgona.config.schema import (
    AppConfig,
    CameraConfig,
    EventsConfig,
    KnownPlate,
    SecurityConfig,
    StorageConfig,
)
from gorgona.core.clock import monotonic, wall_ms
from gorgona.core.errors import ModelLoadError
from gorgona.core.types import BBox, Detection, Event, EventType, Frame, Severity
from gorgona.pipeline import recorder as recording
from gorgona.pipeline.engine import CameraPipeline
from gorgona.pipeline.recorder import Recorder
from gorgona.pipeline.threat import ThreatAssessor
from gorgona.service.security import SecurityState
from gorgona.service.supervisor import Supervisor
from gorgona.storage.db import EventStore
from gorgona.storage.paths import DataPaths

CAM = CameraConfig(id="lab", name="Synthetic", kind="synthetic", role="private")
BOX = BBox(800, 300, 1100, 600)


def event(kind: str = "person") -> Event:
    return Event(camera_id=CAM.id, camera_name=CAM.name,
                 type=EventType.PERSON_DETECTED if kind == "person" else EventType.VEHICLE_DETECTED,
                 severity=Severity.HIGH, started_wall_ms=wall_ms(), object_class=kind,
                 bbox=BOX, confidence=.99)


def assessor(tmp_path: Path) -> ThreatAssessor:
    state = SecurityState(tmp_path / "test.json", SecurityConfig(
        schedule=False, known_plates=[KnownPlate(plate="SIM001", name="Family")]))
    state.set_mode("night")
    return ThreatAssessor(state)


@pytest.mark.parametrize("kind", ["person", "car"])
def test_nearby_household_car_never_suppresses_another_object(tmp_path, kind):
    engine = assessor(tmp_path)
    ev = event(kind)
    base = engine.assess(ev, CAM)[0]
    own = {"label": "car", "plate": "SIM001", "box": [1, 1, 100, 150]}
    subject = {"label": kind, "box": BOX.to_list()}
    ev.metadata["objects"] = [own, subject]
    score, sighting = engine.assess(ev, CAM)
    assert score.score == base.score and not sighting.household_car
    if kind == "car":
        ev.metadata["objects"] = [dict(own, box=BOX.to_list())]
        assert engine.assess(ev, CAM)[1].household_car
        ev.track_id = 3
        ev.metadata["objects"][0]["track_id"] = 4
        assert not engine.assess(ev, CAM)[1].household_car
        ev.metadata["objects"][0]["track_id"] = 3
        assert engine.assess(ev, CAM)[1].household_car


def test_readonly_store_cannot_prevent_an_alert(tmp_path, data_paths):
    store = EventStore(data_paths.db_path)
    sent = []
    try:
        rec = Recorder(EventsConfig(save_clip=False), StorageConfig(), data_paths, store)
        app = AppConfig(cameras=[CAM], root=tmp_path)
        pipe = CameraPipeline(app, CAM, None, rec, store=store, threats=assessor(tmp_path),
                              alert_sink=lambda ev, _: sent.append(ev.event_id))
        ev = event()
        store._conn.execute("PRAGMA query_only=ON")
        pipe._engine._emit(ev, None, [])
        assert "threat" in ev.metadata and not store.get(ev.event_id)
        assert sent == [ev.event_id]
    finally:
        store.close()


def test_shadow_cannot_be_loaded_for_monitoring(tmp_path):
    model = tmp_path / "probe.bin"
    model.write_bytes(b"labelled fixture only")
    reg = ModelRegistry(tmp_path)
    reg.register("demo", model.name, "detector", "test")
    reg.advance("demo", Stage.OFFLINE_EVALUATION, at="test")
    reg.advance("demo", Stage.SHADOW, at="test", evidence="sample")
    reg.save()
    host = SimpleNamespace(_root=tmp_path, _cfg=AppConfig(cameras=[CAM], root=tmp_path))
    host._cfg.ai.registry_required = True
    assert reg.verify(model.name).ok  # eligible for shadow evaluation
    with pytest.raises(ModelLoadError):
        Supervisor._check_registry(host, model.name)


def test_operator_metadata_survives_late_assessment_and_enrichment(data_paths):
    store = EventStore(data_paths.db_path)
    try:
        ev = event()
        ev.metadata.update(model_version="actual", rules_version="rules")
        store.insert(ev, ev.started_wall_ms)
        store.update_metadata(ev.event_id, {"owner": "retain"})
        store.merge_metadata(ev.event_id, {"summary": "car"})
        store.update_assessment(ev.event_id, "high", "high", {"threat": {"score": 72}})
        row = store.get(ev.event_id)
        assert row["metadata"] == {"owner": "retain", "summary": "car", "threat": {"score": 72}}
        assert row["model_version"] == "actual" and row["rules_version"] == "rules"
    finally:
        store.close()


@pytest.mark.parametrize("snapshot,clip", [(True, False), (False, True), (False, False),
                                          (True, True)])
def test_media_policy_closes_and_indexes_only_real_files(
        data_paths: DataPaths, monkeypatch, snapshot, clip):
    store = EventStore(data_paths.db_path)
    try:
        def encode(images, path, fps):
            path.write_bytes(b"synthetic clip")
            return True
        monkeypatch.setattr(recording, "encode_clip", encode)
        rec = Recorder(EventsConfig(save_snapshot=snapshot, save_clip=clip),
                       StorageConfig(), data_paths, store)
        ev = event()
        store.insert(ev, ev.started_wall_ms)
        frame = Frame(CAM.id, 1, np.zeros((720, 1280, 3), np.uint8), monotonic(), wall_ms())
        rec.on_frame(frame, 10.)
        rec.trigger(ev, frame, [Detection("person", .95, BOX)], 10.)
        assert rec.is_recording(CAM.id) == clip
        assert not rec.is_recording("another")
        rec.flush_all()
        assert not rec.is_recording(CAM.id)
        row = store.get(ev.event_id)
        assert row["status"] == "closed" and row["ended_wall_ms"] >= ev.started_wall_ms
        assert bool(row["snapshot_path"]) == bool(row["before_path"]) == snapshot
        assert bool(row["after_path"]) == (snapshot and clip)
        assert bool(row["clip_path"]) == clip
        folder = data_paths.event_dir(ev.event_id, ev.started_wall_ms)
        assert bool(list(folder.glob("*.jpg"))) == snapshot
        if snapshot:
            out = cv2.imread(row["snapshot_path"])
            assert out[145:305, 395:555].max() > 0
    finally:
        store.close()



def test_reconnect_resets_tracks_geometry_and_dwell_before_motion(tmp_path, data_paths):
    pipe = CameraPipeline(AppConfig(cameras=[CAM], root=tmp_path), CAM, None,
                          Recorder(EventsConfig(), StorageConfig(), data_paths, None))
    first = Frame(CAM.id, 1, np.zeros((64, 64, 3), np.uint8), 1.0, wall_ms())
    pipe._ensure_scene_components(first)
    pipe._tracker.update([Detection("person", .99, BBox(0, 0, 20, 40))], now=1.0)
    pipe._engine._motion_since = 1.0
    pipe._scene_reset.set()
    second = Frame(CAM.id, 1, np.zeros((64, 64, 3), np.uint8), 100.0, wall_ms())
    pipe._ensure_scene_components(second)
    assert not pipe._tracker.active and pipe._engine._motion_since is None
    changed = Frame(CAM.id, 2, np.zeros((80, 120, 3), np.uint8), 101.0, wall_ms())
    pipe._ensure_scene_components(changed)
    assert pipe._zones.allowed_mask.shape == (80, 120)


def test_release_before_retry_and_interrupt_read(tmp_path, data_paths, monkeypatch):
    import threading

    from gorgona.camera.base import SourceInfo
    from gorgona.core.errors import CameraError

    pipe = CameraPipeline(AppConfig(cameras=[CAM], root=tmp_path), CAM, None,
                          Recorder(EventsConfig(), StorageConfig(), data_paths, None))
    closed = threading.Event()
    reading = threading.Event()
    def fail():
        raise CameraError("synthetic loss")
    source = SimpleNamespace(open=lambda: None, close=closed.set,
                             info=SourceInfo(transport="test", codec="raw", decoder="test"),
                             read=fail)
    monkeypatch.setattr("gorgona.pipeline.engine.build_source", lambda *a, **kw: source)
    def retry():
        pipe._stop.set()
        assert closed.is_set()
    monkeypatch.setattr(pipe, "_sleep_backoff", retry)
    pipe._capture_loop()
    closed.clear()
    def wait():
        reading.set()
        closed.wait(10)
    source.read = wait
    pipe.start()
    assert reading.wait(2)
    pipe.stop()
    assert closed.is_set() and not pipe._cap_thread.is_alive()



def test_alert_survives_failures_before_and_after_accept(tmp_path, data_paths):
    def unavailable(*args):
        raise RuntimeError("deliberate dependency failure")
    sent = []
    store = EventStore(data_paths.db_path)
    try:
        rec = Recorder(EventsConfig(), StorageConfig(), data_paths, store,
                       can_record=unavailable)
        visits = SimpleNamespace(assign=unavailable, sightings=lambda _: [], record=unavailable)
        pipe = CameraPipeline(AppConfig(cameras=[CAM], root=tmp_path), CAM, None, rec,
                              alert_sink=lambda ev, _: sent.append(ev.event_id),
                              store=store, visits=visits, threats=assessor(tmp_path),
                              enricher=SimpleNamespace(submit=unavailable),
                              rules_version=unavailable)
        ev = event()
        frame = Frame(CAM.id, 1, np.zeros((720, 1280, 3), np.uint8), monotonic(), wall_ms())
        pipe._on_event(ev, frame, [Detection("person", .95, BOX)])
        row = store.get(ev.event_id)
        assert row["metadata"]["recording_reason"] == "storage_unavailable"
        assert row["status"] == "closed" and "threat" in row["metadata"]
        assert sent == [ev.event_id]
    finally:
        store.close()
