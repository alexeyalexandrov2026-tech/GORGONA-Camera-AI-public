"""Evidence for an event: the frames before it, the moment itself, the clip after it.

The ring buffer and the file layout are tested for real on disk; only ffmpeg is replaced - the
clip encoder is tested separately, with its subprocess stubbed.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from gorgona.config.schema import EventsConfig, StorageConfig
from gorgona.core.clock import monotonic, wall_ms
from gorgona.core.types import BBox, Detection, Event, EventType, Frame, Severity
from gorgona.pipeline import ffmpeg_encode
from gorgona.pipeline import recorder as recorder_mod
from gorgona.pipeline.recorder import _MAX_ACTIVE, Recorder
from gorgona.storage.paths import DataPaths


class Store:
    def __init__(self) -> None:
        self.updates: list[tuple[str, dict[str, Any]]] = []

    def update_paths(self, event_id: str, **fields: Any) -> None:
        self.updates.append((event_id, fields))


def frame(seq: int = 1, width: int = 320, height: int = 180, camera_id: str = "cam1") -> Frame:
    image = np.full((height, width, 3), seq % 255, np.uint8)
    return Frame(camera_id=camera_id, seq=seq, image=image, monotonic_ts=monotonic(),
                 wall_ms=wall_ms())


def event(camera_id: str = "cam1") -> Event:
    return Event(camera_id=camera_id, camera_name="Cam", type=EventType.PERSON_DETECTED,
                 severity=Severity.HIGH, started_wall_ms=wall_ms(), confidence=0.9)


def recorder(data_paths: DataPaths, store: Store, **events: Any) -> Recorder:
    config = EventsConfig(**{"pre_event_s": 2.0, "post_event_s": 0.0, **events})
    return Recorder(config, StorageConfig(), data_paths, store)  # type: ignore[arg-type]


def test_original_counter_excludes_gaps_and_idle_time(data_paths):
    from gorgona.camera.base import VideoPacket

    rec = recorder(data_paths, Store(), save_snapshot=False, post_event_s=20)
    push = rec.packet_sink("cam1")
    start = monotonic() - 1
    for i in range(6):
        push(VideoPacket(b"packet", "h264", i == 0, i, 1000000 + i * 100000, start))
    assert rec.rates("cam1") == (10.0, 0)
    ev = event()
    rec.trigger(ev, frame(), [], 8)
    try:
        assert rec.rates("cam1") == (10.0, 10.0)
        push(VideoPacket(b"packet", "h264", False, 8, 1800000, start + 0.8))
        assert rec.rates("cam1") == (7.5, 0)
    finally:
        rec.flush_all()
    assert ev.metadata["original"]["status"] == "discontinuity"
    assert not rec.is_recording("cam1")


def test_the_ring_holds_the_pre_event_seconds_and_a_little_more(data_paths: DataPaths) -> None:
    rec = recorder(data_paths, Store(), pre_event_s=3.0)
    for seq in range(200):
        rec.on_frame(frame(seq), fps=10.0)
    assert len(rec._rings["cam1"]) == (3 + 2) * 10


def test_wide_frames_are_stored_at_clip_width(data_paths: DataPaths) -> None:
    rec = recorder(data_paths, Store())
    assert rec._downscale(frame(width=1280, height=720).image).shape == (360, 640, 3)
    small = frame(width=320, height=180).image
    assert rec._downscale(small) is small


def test_an_event_writes_its_before_and_detection_pictures_at_once(data_paths: DataPaths) -> None:
    store = Store()
    rec = recorder(data_paths, store, save_clip=False)
    for seq in range(5):
        rec.on_frame(frame(seq), fps=10.0)
    ev = event()
    rec.trigger(ev, frame(9), [Detection("person", 0.9, BBox(10, 10, 60, 100))], fps=10.0)
    assert Path(ev.before_path or "").read_bytes() == rec._rings["cam1"][0].jpeg
    assert Path(ev.snapshot_path or "").stat().st_size > 0
    raw = cv2.imread(str(Path(ev.snapshot_path or "").with_name("detection_raw.jpg")))
    assert raw is not None and raw.shape == frame(9).image.shape, "unboxed, for shadow mode"
    assert store.updates == [(ev.event_id, {"before": ev.before_path,
                                            "snapshot": ev.snapshot_path,
                                            "after": None, "clip": None,
                                            "ended_wall_ms": ev.started_wall_ms,
                                            "status": "closed",
                                            "recording_reason": "clip_disabled"})]
    assert rec._active == [], "no clip was asked for"


def test_the_clip_is_finished_when_the_post_event_time_is_up(
    data_paths: DataPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    encoded: list[int] = []

    def fake_encode(jpegs: list[bytes], out: Path, fps: float) -> bool:
        encoded.append(len(jpegs))
        out.write_bytes(b"mp4")
        return True

    monkeypatch.setattr(recorder_mod, "encode_clip", fake_encode)
    store = Store()
    rec = recorder(data_paths, store, post_event_s=0.0)
    rec.on_frame(frame(1), fps=10.0)
    ev = event()
    rec.trigger(ev, frame(2), [], fps=10.0)
    rec.on_frame(frame(3), fps=10.0)  # past the (zero) post-event time: finalized in a thread
    deadline = time.monotonic() + 3
    while not any(f.get("status") == "closed" for _, f in store.updates):
        assert time.monotonic() < deadline, "the clip was never finished"
        time.sleep(0.02)
    closed = next(f for _, f in store.updates if f.get("status") == "closed")
    assert Path(closed["clip"]).read_bytes() == b"mp4"
    assert Path(closed["after"]).exists()
    written = json.loads((Path(closed["clip"]).parent / "event.json").read_text("utf-8"))
    assert written["event_id"] == ev.event_id and written["status"] == "closed"
    assert encoded == [2], "the frame before the event and the one after it"


def test_a_failed_encode_still_closes_the_event_without_a_clip(
    data_paths: DataPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recorder_mod, "encode_clip", lambda jpegs, out, fps: False)
    store = Store()
    rec = recorder(data_paths, store, post_event_s=60.0)
    rec.on_frame(frame(1), fps=10.0)
    ev = event()
    rec.trigger(ev, frame(2), [], fps=10.0)
    rec.flush_all()  # shutdown: finish everything now
    closed = store.updates[-1][1]
    assert closed["status"] == "closed" and closed["clip"] is None
    assert rec._active == []


def test_too_many_recordings_at_once_skip_the_newest(data_paths: DataPaths) -> None:
    store = Store()
    rec = recorder(data_paths, store, post_event_s=60.0)
    for _ in range(_MAX_ACTIVE):
        rec.trigger(event(), frame(), [], fps=10.0)
    before = len(store.updates)
    extra = event()
    rec.trigger(extra, frame(), [], fps=10.0)
    assert len(store.updates) == before + 1, "the ninth is closed without a recording"
    assert store.updates[-1][1]["status"] == "closed"
    assert store.updates[-1][1]["clip"] is None
    assert extra.metadata["recording_reason"] == "capacity_or_shutdown"
    assert extra.snapshot_path is None
    assert len(rec._active) == _MAX_ACTIVE
    rec.flush_all()


def test_frames_only_join_their_own_cameras_recording(data_paths: DataPaths,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(recorder_mod, "encode_clip", lambda *args: False)
    rec = recorder(data_paths, Store(), post_event_s=60.0)
    rec.trigger(event("cam1"), frame(camera_id="cam1"), [], fps=10.0)
    rec.on_frame(frame(2, camera_id="cam2"), fps=10.0)
    rec.on_frame(frame(3, camera_id="cam1"), fps=10.0)
    assert len(rec._active[0].frames) == 1
    rec.flush_all()


# -- the clip encoder ----------------------------------------------------------------------------
class _Proc:
    def __init__(self, out: Path, returncode: int, timeout: bool = False) -> None:
        self.out, self.returncode, self.timeout, self.killed = out, returncode, timeout, False

    def communicate(self, input: bytes | None = None, timeout: float | None = None
                    ) -> tuple[bytes, bytes]:
        if self.timeout and not self.killed:
            raise subprocess.TimeoutExpired("ffmpeg", timeout or 0)
        if self.returncode == 0:
            self.out.write_bytes(b"mp4")
        return b"", b"encoder not found"

    def kill(self) -> None:
        self.killed = True


def encoder(monkeypatch: pytest.MonkeyPatch, outcomes: list[tuple[int, bool]]
            ) -> list[list[str]]:
    """Stub ffmpeg: each launch takes the next (returncode, times_out) outcome."""
    launches: list[list[str]] = []
    monkeypatch.setattr(ffmpeg_encode, "find_ffmpeg", lambda: "ffmpeg")

    def popen(cmd: list[str], **kwargs: Any) -> _Proc:
        launches.append(cmd)
        code, timeout = outcomes[len(launches) - 1]
        return _Proc(Path(cmd[-1]), code, timeout)

    monkeypatch.setattr(ffmpeg_encode.subprocess, "Popen", popen)
    return launches


def codec_of(cmd: list[str]) -> str:
    return cmd[cmd.index("-c:v") + 1]


def test_nothing_to_encode_launches_nothing(monkeypatch: pytest.MonkeyPatch,
                                            tmp_path: Path) -> None:
    launches = encoder(monkeypatch, [])
    assert ffmpeg_encode.encode_clip([], tmp_path / "c.mp4", 12.0) is False
    assert launches == []


def test_the_first_codec_that_works_is_used(monkeypatch: pytest.MonkeyPatch,
                                            tmp_path: Path) -> None:
    launches = encoder(monkeypatch, [(0, False)])
    assert ffmpeg_encode.encode_clip([b"jpg"], tmp_path / "c.mp4", 12.0) is True
    assert [codec_of(c) for c in launches] == ["libopenh264"]
    assert "12.000" in launches[0]


def test_a_failing_codec_falls_back_to_windows_media_foundation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launches = encoder(monkeypatch, [(1, False), (0, False)])
    assert ffmpeg_encode.encode_clip([b"jpg"], tmp_path / "c.mp4", 12.0) is True
    assert [codec_of(c) for c in launches] == ["libopenh264", "h264_mf"]


def test_a_stuck_encoder_is_killed_and_the_next_one_tried(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launches = encoder(monkeypatch, [(0, True), (0, False)])
    assert ffmpeg_encode.encode_clip([b"jpg"], tmp_path / "c.mp4", 12.0) is True
    assert len(launches) == 2


def test_when_every_codec_fails_there_is_no_clip(monkeypatch: pytest.MonkeyPatch,
                                                  tmp_path: Path) -> None:
    encoder(monkeypatch, [(1, False), (1, False)])
    assert ffmpeg_encode.encode_clip([b"jpg"], tmp_path / "c.mp4", 12.0) is False


def test_asking_for_the_fallback_codec_does_not_try_it_twice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launches = encoder(monkeypatch, [(1, False)])
    assert ffmpeg_encode.encode_clip([b"jpg"], tmp_path / "c.mp4", 12.0, codec="h264_mf") is False
    assert [codec_of(c) for c in launches] == ["h264_mf"]


def test_disconnected_stream_finishes_and_shutdown_waits_for_encoder(
        data_paths: DataPaths, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    entered = threading.Event()
    release = threading.Event()
    flushed = threading.Event()
    duration = []

    def blocked(jpegs: list[bytes], path: Path, fps: float) -> bool:
        duration.append(len(jpegs) / fps)
        entered.set()
        release.wait(3)
        return False

    monkeypatch.setattr(recorder_mod, "encode_clip", blocked)
    monkeypatch.setattr(cv2, "imwrite", lambda *a: False)
    rec = recorder(data_paths, Store(), pre_event_s=10.0, post_event_s=0)
    for i in range(60):
        current = frame(i)
        current.monotonic_ts = i / 6
        rec.on_frame(current, fps=6)
    ev = event()
    rec.trigger(ev, current, [], fps=6)
    assert not ev.snapshot_path
    assert entered.wait(2), "timer must finish without further input"

    def shutdown() -> None:
        rec.flush_all()
        flushed.set()

    waiter = threading.Thread(target=shutdown)
    waiter.start()
    try:
        assert not flushed.wait(.1)
    finally:
        release.set()
        waiter.join(2)
    assert flushed.is_set() and ev.status == "closed"
    assert ev.metadata["recording_reason"] == "encoding_failed"
    assert duration == [pytest.approx(10.0)]
