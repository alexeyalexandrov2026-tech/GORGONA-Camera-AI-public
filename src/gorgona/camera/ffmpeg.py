"""FFmpeg-backed raw-frame reader.

Reuses the system ``ffmpeg``/``ffprobe`` (mature, hardware-accelerated) to decode any input into
tightly-sliced ``bgr24`` frames. Two modes:

* **network/file** — ffmpeg reads the input URL itself (RTSP/MJPEG/file).
* **stdin H.264** — the caller feeds an Annex-B H.264 elementary stream via :meth:`feed`
  (used by the proprietary HD adapter, whose payloads are H.264).

A dedicated reader thread pulls fixed-size frames off the pipe into a small *latest-wins* queue,
so a slow consumer never backs pressure onto the decoder and memory stays bounded. ``close()`` is
idempotent and terminates the child cleanly (no zombies).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import cast

import cv2
import numpy as np

from ..core.clock import monotonic, wall_ms
from ..core.errors import DecodeError
from ..core.types import BGRImage, Frame
from ..obs.logging import get_logger
from .base import VideoPacket
from .packet_stream import read_mjpeg, read_packets

log = get_logger("STREAM", "gorgona.ffmpeg")

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
RATE_WINDOW_S = 3.0  # FfmpegJpegReader thins to output_fps averaged over this long


def find_ffmpeg() -> str:
    bundled = _bundled_tool("ffmpeg")
    if bundled:
        return bundled
    exe = shutil.which("ffmpeg")
    if not exe:
        raise DecodeError("ffmpeg not found on PATH")
    return exe


def find_ffprobe() -> str | None:
    return _bundled_tool("ffprobe") or shutil.which("ffprobe")


def _bundled_tool(name: str) -> str | None:
    root = Path(os.environ.get("GORGONA_ROOT", Path(__file__).resolve().parents[3]))
    path = root / "third_party" / "ffmpeg" / "bin" / f"{name}.exe"
    return str(path) if path.is_file() else None


def probe_stream(
    url: str, timeout: float = 8.0, extra_input: list[str] | None = None
) -> tuple[int, int, float, str]:
    """Return (width, height, fps, codec) via ffprobe. Raises :class:`DecodeError` on failure."""
    ffprobe = find_ffprobe()
    if not ffprobe:
        raise DecodeError("ffprobe not found on PATH")
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,codec_name,avg_frame_rate",
        "-of",
        "default=noprint_wrappers=1:nokey=0",
        *(extra_input or []),
        url,
    ]
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, creationflags=_CREATE_NO_WINDOW
        ).stdout
    except subprocess.TimeoutExpired as exc:
        raise DecodeError("ffprobe timed out for stream") from exc
    w = h = 0
    codec = "unknown"
    fps = 0.0
    for line in out.splitlines():
        k, _, v = line.partition("=")
        if k == "width":
            w = int(v or 0)
        elif k == "height":
            h = int(v or 0)
        elif k == "codec_name":
            codec = v or "unknown"
        elif k == "avg_frame_rate" and "/" in v:
            num, den = v.split("/")
            fps = (float(num) / float(den)) if float(den) else 0.0
    if w <= 0 or h <= 0:
        raise DecodeError("ffprobe could not determine stream dimensions")
    return w, h, fps, codec


def _stop_decoder(
    proc: subprocess.Popen[bytes],
    reader: threading.Thread | None,
    stderr_reader: threading.Thread | None,
) -> None:
    # Stop the writer first. Closing a pipe while its reader waits can block
    # shutdown or cause an unhandled read on a closed file.
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)
    for worker in (reader, stderr_reader):
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=3)
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe is not None:
            pipe.close()


class FfmpegRawReader:
    def __init__(
        self,
        camera_id: str,
        input_args: list[str],
        width: int,
        height: int,
        *,
        feed_stdin: bool = False,
        read_timeout: float = 10.0,
        queue_size: int = 4,
    ) -> None:
        if width <= 0 or height <= 0:
            raise DecodeError("FfmpegRawReader requires positive width/height")
        self.camera_id = camera_id
        self._input_args = input_args
        self.packet_sink: Callable[[VideoPacket], None] | None = None
        self.mjpeg_copy = False
        self.width = width
        self.height = height
        self._frame_bytes = width * height * 3
        self._feed_stdin = feed_stdin
        self._read_timeout = read_timeout
        self._proc: subprocess.Popen[bytes] | None = None
        self._reader: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._q: deque[Frame] = deque(maxlen=queue_size)
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._seq = 0
        self._stderr_tail: deque[str] = deque(maxlen=40)
        self._alive = False

    def start(self) -> None:
        ffmpeg = find_ffmpeg()
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "warning"]
        if not self._feed_stdin:
            cmd.append("-nostdin")
        cmd += self._input_args
        cmd += ["-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "bgr24",
                "-an", "pipe:1"]
        if self.packet_sink is not None:
            # Reserve stderr exclusively for the muxer. Never log binary data or URLs.
            cmd[cmd.index("warning")] = "quiet"
            cmd += ["-nostats", "-map", "0:v:0", "-c:v", "copy"]
            cmd += (["-f", "mjpeg"] if self.mjpeg_copy else [
                "-f", "mpegts", "-mpegts_flags", "+pat_pmt_at_frames"])
            cmd += ["-flush_packets", "1", "pipe:2"]
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if self._feed_stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=_CREATE_NO_WINDOW,
            bufsize=0,
        )
        self._alive = True
        self._reader = threading.Thread(
            target=self._read_loop, name=f"ffread-{self.camera_id}", daemon=True
        )
        self._reader.start()
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, name=f"fferr-{self.camera_id}", daemon=True
        )
        self._stderr_thread.start()

    def _drain_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        if self.packet_sink is not None:
            try:
                read = read_mjpeg if self.mjpeg_copy else read_packets
                read(proc.stderr, self.packet_sink)
            except (ValueError, OSError):
                if not self._stop.is_set():
                    log.error("Camera %s original stream interrupted", self.camera_id)
                    self.packet_sink(VideoPacket(b"", "", False, 0, 0, monotonic()))
                    while not self._stop.is_set() and proc.stderr.read(65536):
                        pass
            return
        for raw in iter(proc.stderr.readline, b""):
            if self._stop.is_set():
                break
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                self._stderr_tail.append(line)

    def _read_exact(self, n: int) -> bytes | None:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        buf = bytearray()
        while len(buf) < n:
            if self._stop.is_set():
                return None
            chunk = proc.stdout.read(n - len(buf))
            if not chunk:
                return None  # EOF -> ffmpeg exited
            buf += chunk
        return bytes(buf)

    def _read_loop(self) -> None:
        try:
            while not self._stop.is_set():
                data = self._read_exact(self._frame_bytes)
                if data is None:
                    break
                img = np.frombuffer(data, dtype=np.uint8).reshape(self.height, self.width, 3)
                self._seq += 1
                frame = Frame(
                    camera_id=self.camera_id,
                    seq=self._seq,
                    image=cast(BGRImage, img),
                    monotonic_ts=monotonic(),
                    wall_ms=wall_ms(),
                )
                with self._cond:
                    self._q.append(frame)  # deque(maxlen) drops oldest -> latest-wins backpressure
                    self._cond.notify()
        finally:
            self._alive = False
            with self._cond:
                self._cond.notify_all()

    def feed(self, data: bytes) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise DecodeError("reader not started in feed mode")
        try:
            proc.stdin.write(data)
            proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise DecodeError(f"ffmpeg stdin closed: {exc}") from exc

    def read(self) -> Frame | None:
        deadline = monotonic() + self._read_timeout
        with self._cond:
            while not self._q:
                if not self._alive:
                    return None
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(timeout=min(remaining, 0.5))
            return self._q.popleft()

    @property
    def alive(self) -> bool:
        return self._alive

    @property
    def stderr_tail(self) -> str:
        return " | ".join(self._stderr_tail)

    def stop(self) -> None:
        self._stop.set()
        proc = self._proc
        if proc is not None:
            _stop_decoder(proc, self._reader, self._stderr_thread)
        self._alive = False
        self._proc = None
        with self._cond:
            self._cond.notify_all()


class FfmpegJpegReader:
    """Feeds an encoded elementary stream (e.g. H.264) into ffmpeg via stdin and reads decoded
    frames back as self-delimiting MJPEG. Avoids needing the resolution up front — ideal for the
    proprietary HD transport whose frame size is unknown until the first keyframe is decoded.
    """

    _SOI = b"\xff\xd8"
    _EOI = b"\xff\xd9"

    def __init__(
        self,
        camera_id: str,
        input_fmt: str = "h264",
        *,
        quality: int = 5,
        read_timeout: float = 10.0,
        queue_size: int = 4,
        output_fps: float | None = None,
    ) -> None:
        self.camera_id = camera_id
        self._input_fmt = input_fmt
        # At most output_fps * RATE_WINDOW_S frames are passed on in any window of that length.
        self._allowance = round(output_fps * RATE_WINDOW_S) if output_fps else 0
        self._emitted: deque[float] = deque()
        self._quality = quality
        self._read_timeout = read_timeout
        self._proc: subprocess.Popen[bytes] | None = None
        self._reader: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._q: deque[Frame] = deque(maxlen=queue_size)
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._seq = 0
        self._alive = False
        self._stderr_tail: deque[str] = deque(maxlen=40)

    def start(self) -> None:
        ffmpeg = find_ffmpeg()
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "warning",
            "-flags",
            "low_delay",
            "-probesize",
            "32768",
            "-analyzeduration",
            "0",
            "-f",
            self._input_fmt,
            "-i",
            "pipe:0",
            "-fps_mode",
            "passthrough",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-q:v",
            str(self._quality),
            "pipe:1",
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=_CREATE_NO_WINDOW,
            bufsize=0,
        )
        self._alive = True
        self._reader = threading.Thread(
            target=self._read_loop, name=f"ffjpg-{self.camera_id}", daemon=True
        )
        self._reader.start()
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, name=f"ffjpgerr-{self.camera_id}", daemon=True
        )
        self._stderr_thread.start()

    def _drain_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        for raw in iter(proc.stderr.readline, b""):
            if self._stop.is_set():
                break
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                self._stderr_tail.append(line)

    def _read_loop(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        buf = bytearray()
        try:
            while not self._stop.is_set():
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                buf += chunk
                while True:
                    start = buf.find(self._SOI)
                    if start < 0:
                        if len(buf) > 1_000_000:
                            del buf[:-2]  # runaway guard
                        break
                    end = buf.find(self._EOI, start + 2)
                    if end < 0:
                        if len(buf) > 16 * 1024 * 1024:
                            raise DecodeError("decoded JPEG exceeds memory limit")
                        if start > 0:
                            del buf[:start]
                        break
                    jpeg = bytes(buf[start : end + 2])
                    del buf[: end + 2]
                    # Surplus frames are dropped here, by wall clock and before decoding.
                    # ffmpeg's own fps filter is no good for this: a raw H.264 pipe carries no
                    # real timestamps, so it guesses 25 fps and then duplicates or discards
                    # frames according to that guess rather than to what actually arrived.
                    # Count, not spacing: the recorder delivers in clumps, and a minimum gap
                    # would throw away most of a clump even when the average is below target.
                    # The window is several seconds long for the same reason: after a stall the
                    # recorder catches up with a burst, and a one-second window cut ~1 fps of
                    # real frames from a 6-7 fps stream (measured 16 September: 4.8 vs 5.8).
                    arrived = monotonic()
                    if self._allowance:
                        while self._emitted and arrived - self._emitted[0] >= RATE_WINDOW_S:
                            self._emitted.popleft()
                        if len(self._emitted) >= self._allowance:
                            continue
                        self._emitted.append(arrived)
                    img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
                    if img is None:
                        continue
                    self._seq += 1
                    frame = Frame(
                        camera_id=self.camera_id,
                        seq=self._seq,
                        image=cast(BGRImage, img),
                        monotonic_ts=monotonic(),
                        wall_ms=wall_ms(),
                        jpeg=jpeg,
                    )
                    with self._cond:
                        self._q.append(frame)
                        self._cond.notify()
        finally:
            self._alive = False
            with self._cond:
                self._cond.notify_all()

    def feed(self, data: bytes) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise DecodeError("jpeg reader not started")
        try:
            pending = memoryview(data)
            while pending:
                written = proc.stdin.write(pending)
                if not written:
                    raise DecodeError("decoder pipe accepted no data")
                pending = pending[written:]
            proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise DecodeError(f"ffmpeg stdin closed: {exc}") from exc

    def read(self) -> Frame | None:
        deadline = monotonic() + self._read_timeout
        with self._cond:
            while not self._q:
                if not self._alive:
                    return None
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(timeout=min(remaining, 0.5))
            return self._q.popleft()

    @property
    def alive(self) -> bool:
        return self._alive

    @property
    def stderr_tail(self) -> str:
        return " | ".join(self._stderr_tail)

    def stop(self) -> None:
        self._stop.set()
        proc = self._proc
        if proc is not None:
            _stop_decoder(proc, self._reader, self._stderr_thread)
        self._alive = False
        self._proc = None
        with self._cond:
            self._cond.notify_all()
