"""Camera rates and event originals. Use the release encoder when available."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from gorgona.ai.inference import FrameBudget, InferenceService
from gorgona.camera.base import VideoPacket
from gorgona.camera.ffmpeg import FfmpegRawReader
from gorgona.camera.packet_stream import read_mjpeg, read_packets
from gorgona.config.schema import AppConfig, CameraConfig
from gorgona.pipeline import original as native
from gorgona.pipeline.engine import CameraPipeline, CameraStatus
from gorgona.pipeline.original import PacketRing


def test_weighted_capacity_redistributes_spare_and_forgets_disconnected() -> None:
    budget = FrameBudget()

    def share(cam: str, weight: int, now: float = 1, demand: float = 30) -> float:
        return budget.allocate(cam, now, demand, weight, 30, 0)

    share("quiet", 1)
    share("motion", 2)
    alert = share("alert", 4)
    assert alert == pytest.approx(4 * share("quiet", 1))
    assert alert == pytest.approx(2 * share("motion", 2))
    assert share("quiet", 1, demand=1) == 1
    assert share("alert", 4) == pytest.approx(29 * 4 / 6)
    assert share("quiet", 1, now=5) == 30
    assert budget.allocate("quiet", 6, 30, 1, 100, 250) == 7


def test_motion_and_threat_priorities_respect_limits():
    detector = InferenceService.__new__(InferenceService)
    detector.model_ms, detector.wait_ms = 20, 0
    detector.budget = FrameBudget()
    pipe = CameraPipeline.__new__(CameraPipeline)
    pipe._detector = detector
    pipe._cam = CameraConfig(id="cam", name="Cam", kind="usb", target_fps=16)
    pipe._app = AppConfig(cameras=[pipe._cam])
    pipe._app.ai.motion_gated = False
    pipe._status = CameraStatus("cam", "Cam")
    pipe._motion_until = pipe._threat_until = 0
    assert pipe._interval(1, True, 0.25) == 0.25
    pipe._app.ai.burst_infer_fps = 12
    assert pipe._interval(5, False, 0.25) == 0.25
    assert pipe._interval(6, True, 0.25) == 1 / 8
    assert pipe._interval(7, False, 0.25) == 1 / 8
    pipe._threat_until = 11
    assert pipe._interval(10, False, 0.25) == 1 / 12
    assert pipe._interval(12, False, 0.25) == 0.25


def packet(i: int) -> VideoPacket:
    return VideoPacket(b"video", "h264", i % 10 == 0, i, i * 100000, i / 10)


def test_pre_roll_and_missing_packet(tmp_path: Path) -> None:
    ring = PacketRing(1)
    for i in range(36):
        ring.push(packet(i))
    clip = ring.start()
    assert [p.seq for p in clip.packets] == list(range(20, 36))
    ring.push(packet(37))
    assert clip.save(tmp_path)["status"] == "discontinuity"
    assert not ring.frames
    ring.push(packet(40))
    new = ring.start()
    ring.disconnect()
    assert new.error == "disconnected"
    assert not list(tmp_path.iterdir())


def test_packet_boundaries_reject_unexpected_data() -> None:
    with pytest.raises(ValueError):
        read_packets(io.BytesIO(b"not media" * 256), lambda p: None)


def test_bounded_clip_never_publishes_truncated_video(monkeypatch, tmp_path):
    monkeypatch.setattr(native, "_MAX_RING", 12)
    monkeypatch.setattr(native, "_MAX_CLIP", 16)
    ring = PacketRing(10)
    ring.push(packet(0))
    clip = ring.start()
    for i in range(1, 5):
        ring.push(packet(i))
    assert not ring.frames and ring.size == 0
    assert clip.save(tmp_path)["status"] == "capacity"
    assert ring.start().error == "awaiting_keyframe"
    ring.push(packet(10))
    assert ring.start().packets == [packet(10)]
    assert not list(tmp_path.iterdir())


def test_mjpeg_packet_copy_preserves_bytes():
    pictures = [b"\xff\xd8" + bytes([i]) * 36000 + b"\xff\xd9" for i in range(4)]
    packets = []
    read_mjpeg(io.BytesIO(b"".join(pictures)), packets.append)
    assert [packet.data for packet in packets] == pictures
    assert [packet.seq for packet in packets] == list(range(4))


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                    reason="requires FFmpeg and ffprobe")
@pytest.mark.parametrize("fps", [25, 30, 60])
def test_native_video_at_source_rate(tmp_path: Path, fps: int) -> None:
    source = tmp_path / "source.mp4"
    encoders = subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"])
    codec = "libopenh264" if b"libopenh264" in encoders else "libx264"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                    f"testsrc2=size=160x96:rate={fps}:duration=2", "-c:v", codec, "-bf", "0",
                    "-g", str(fps), str(source)], check=True)
    reader = FfmpegRawReader("cam", ["-i", str(source)], 160, 96, queue_size=2 * fps)
    ring = PacketRing(3)
    reader.packet_sink = ring.push
    reader.start()
    try:
        assert reader._proc is not None
        assert reader._proc.wait(timeout=15) == 0
    finally:
        reader.stop()
    assert len(ring.frames) == 2 * fps
    assert len(reader._q) == 2 * fps
    original = ring.start()
    info = original.save(tmp_path)
    assert info["status"] == "saved"
    assert info["fps"] == pytest.approx(fps, abs=0.01)
    output = tmp_path / "original.mp4"
    stream = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-count_frames", "-show_streams", "-of", "json", str(output)
    ]))["streams"][0]
    assert int(stream["nb_read_frames"]) == 2 * fps
    assert float(stream["duration"]) == pytest.approx(2, abs=0.02)

    def decoded(path: Path) -> bytes:
        return subprocess.check_output(["ffmpeg", "-loglevel", "error", "-i", str(path),
                                        "-pix_fmt", "yuv420p", "-f", "rawvideo", "-"])

    assert decoded(source) == decoded(output)
