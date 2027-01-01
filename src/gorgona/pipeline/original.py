"""Bounded encoded pre-roll and event clips, independent of preview and inference."""

from __future__ import annotations

import subprocess
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from ..camera.base import VideoPacket
from ..camera.ffmpeg import _CREATE_NO_WINDOW, find_ffmpeg, find_ffprobe
from ..core.clock import WindowRate, monotonic
from ..obs.logging import get_logger

log = get_logger("STORAGE", "gorgona.original")
_MAX_RING = 32 << 20
_MAX_CLIP = 96 << 20
_MAX_FRAMES = 16384


class VideoRate:
    """Prefer the NVR's capture clock. A burst of buffered packets is not a faster camera."""

    def __init__(self) -> None:
        self._arrivals = WindowRate()
        self._clock: deque[int] = deque(maxlen=1024)
        self._last = 0.0

    def tick(self, packet: VideoPacket) -> None:
        self._last = packet.arrived
        self._arrivals.tick(packet.arrived)
        if packet.codec not in ("h264", "hevc") or packet.capture_us <= 0:
            self._clock.clear()
            return
        if self._clock and packet.capture_us <= self._clock[-1]:
            self._clock.clear()
        self._clock.append(packet.capture_us)
        while self._clock and packet.capture_us - self._clock[0] > 3_000_000:
            self._clock.popleft()

    @property
    def value(self) -> float:
        if monotonic() - self._last >= self._arrivals.window:
            return 0.0
        if len(self._clock) >= 2 and self._clock[-1] - self._clock[0] >= 500_000:
            return (len(self._clock) - 1) * 1_000_000 / (self._clock[-1] - self._clock[0])
        return self._arrivals.value


@dataclass(slots=True, eq=False)
class Original:
    packets: list[VideoPacket] = field(default_factory=list)
    size: int = 0
    error: str = ""
    accepted: VideoRate = field(default_factory=VideoRate)

    def append(self, packet: VideoPacket) -> None:
        if self.error:
            return
        if not self.packets and not packet.key:
            return
        if self.size + len(packet.data) > _MAX_CLIP or len(self.packets) >= _MAX_FRAMES:
            self.error = "capacity"
            return
        if self.packets:
            last = self.packets[-1]
            if packet.seq != (last.seq + 1) % (1 << 32) or last.codec != packet.codec:
                self.error = "discontinuity"
                return
        self.packets.append(packet)
        self.accepted.tick(packet)
        self.size += len(packet.data)

    def save(self, directory: Path) -> dict[str, object]:
        """Publish only a complete stream copy. Never label a sampled clip as original."""
        frames = self.packets
        if self.error or len(frames) < 2:
            return {"status": self.error or "awaiting_keyframe"}
        codec = frames[0].codec
        elapsed = (frames[-1].capture_us - frames[0].capture_us) / 1e6
        if elapsed <= 0:
            elapsed = frames[-1].arrived - frames[0].arrived
        fps = (len(frames) - 1) / elapsed if elapsed > 0 else 0
        if not 0 < fps <= 1000:
            return {"status": "invalid_timing"}
        tmp = directory / "original.partial.mp4"
        try:
            probe = find_ffprobe()
            if not probe:
                return {"status": "probe_unavailable"}
            cmd = [find_ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
            if codec in ("h264", "hevc", "mjpeg"):
                cmd += ["-r", f"{fps:.6f}"]
            cmd += ["-f", codec, "-i", "pipe:0", "-map", "0:v:0", "-c:v", "copy",
                    "-movflags", "+faststart", str(tmp)]
            subprocess.run(cmd, input=b"".join(p.data for p in frames),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
                           creationflags=_CREATE_NO_WINDOW, timeout=60)
            count = subprocess.check_output(
                [probe, "-v", "error", "-count_packets", "-select_streams", "v:0",
                 "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(tmp)],
                stderr=subprocess.DEVNULL, creationflags=_CREATE_NO_WINDOW, timeout=30)
            if int(count.strip()) != len(frames):
                return {"status": "frame_count_mismatch"}
            tmp.replace(directory / "original.mp4")
            return {"status": "saved", "frames": len(frames), "fps": round(fps, 3),
                    "format": codec, "bytes": self.size}
        except Exception as exc:
            log.error("original stream copy failed (%s)", type(exc).__name__)
            return {"status": "copy_failed"}
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                log.error("Cannot remove incomplete original clip")


class PacketRing:
    """Owned by the recorder lock. Keep the GOP spanning the pre-event boundary."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.frames: deque[VideoPacket] = deque()
        self.size = 0
        self.rate = VideoRate()
        self.clips: list[Original] = []
        self._keys: deque[VideoPacket] = deque()

    def push(self, packet: VideoPacket) -> None:
        self.rate.tick(packet)
        for clip in self.clips:
            clip.append(packet)
        if self.frames:
            last = self.frames[-1]
            if packet.seq != (last.seq + 1) % (1 << 32) or last.codec != packet.codec:
                self.frames.clear()
                self._keys.clear()
                self.size = 0
        if packet.key:
            self._keys.append(packet)
        if not self._keys:
            return
        self.frames.append(packet)
        self.size += len(packet.data)
        while self.frames and (
            (len(self._keys) > 1 and self._keys[1].arrived <= packet.arrived - self.seconds)
            or self.size > _MAX_RING or len(self.frames) > _MAX_FRAMES
        ):
            self._keys.popleft()
            while self.frames:
                self.size -= len(self.frames.popleft().data)
                if self.frames and self.frames[0].key:
                    break

    def start(self) -> Original:
        clip = Original(list(self.frames), self.size, "" if self.frames else "awaiting_keyframe")
        for packet in self.frames:
            if packet.arrived >= self.frames[-1].arrived - 3.0:
                clip.accepted.tick(packet)
        self.clips.append(clip)
        return clip

    def disconnect(self) -> None:
        for clip in self.clips:
            clip.error = clip.error or "disconnected"
        self.clips.clear()
