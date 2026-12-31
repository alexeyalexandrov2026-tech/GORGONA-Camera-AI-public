"""Full-resolution live video, started only while somebody watches it.

The recorder's main stream is 1080p HEVC, which many browsers cannot play. While a viewer is
watching, a second session with the recorder is opened and the stream is converted to H.264 on
the graphics card (NVENC, then Quick Sync, then a software encoder as the last resort), then
shared through the same :class:`~gorgona.live.hub.LiveStream` as the sub stream.

Frames keep the recorder's capture times: ffmpeg returns frames in the order it was given them
(``-fps_mode passthrough``), and its key frames are forced onto the source's own, which lets the
timestamp queue re-align after a lost frame.

**Latency.** A raw stream gives no sign that a frame is complete until the next one begins, so
each input frame is followed by an access unit delimiter, and the output is FLV, whose tags carry
their own length. Measured on 16 September, ffmpeg still holds exactly one frame whatever the
flags; without these two measures it held three.
"""

from __future__ import annotations

import contextlib
import subprocess
import threading
from collections import deque
from typing import TYPE_CHECKING, Any

from ..camera.ffmpeg import find_ffmpeg
from ..camera.hd.source import HdVendorSource
from ..core.clock import monotonic
from ..obs.logging import get_logger
from .hub import LiveStream

if TYPE_CHECKING:
    from ..camera.hd.protocol import MediaHeader
    from ..config.schema import CameraConfig

log = get_logger("STREAM", "gorgona.live.hd")

_CREATE_NO_WINDOW = 0x08000000
HEVC_AUD = b"\x00\x00\x00\x01\x46\x01\x50"  # access unit delimiter, any picture type
START = b"\x00\x00\x00\x01"
FLV_VIDEO = 9
FLV_AVC = 7
LINGER_S = 20.0  # keep the session a little after the last viewer leaves (tab switches, reloads)
MAX_PENDING = 30  # capture times waiting for their encoded frame
RETRY_S = (2.0, 4.0, 8.0, 15.0, 30.0)

# (encoder, options). Tried in order; the first that works on this machine is kept.
ENCODERS: list[tuple[str, list[str]]] = [
    ("h264_nvenc", ["-preset", "p2", "-tune", "ll", "-zerolatency", "1", "-delay", "0",
                    "-bf", "0", "-rc", "vbr", "-cq", "23", "-b:v", "3M", "-maxrate", "5M",
                    "-g", "600", "-no-scenecut", "1"]),
    ("h264_qsv", ["-preset", "veryfast", "-bf", "0", "-b:v", "3M", "-maxrate", "5M",
                  "-g", "600"]),
    ("libopenh264", ["-allow_skip_frames", "0", "-b:v", "3M", "-maxrate", "5M", "-g", "600"]),
]
# Key frames follow the source (-force_key_frames source); the long -g only guarantees one now
# and then should the source ever stop sending them, and no scene-cut key frames are added,
# because every key frame re-aligns the capture-time queue.
HWACCEL = ["-hwaccel", "dxva2"]  # decoding on the GPU; dropped for good if it ever fails

_choice_lock = threading.Lock()
_encoder: tuple[str, list[str]] | None = None


def choose_encoder(ffmpeg: str) -> tuple[str, list[str]]:
    """The first H.264 encoder that actually runs here, found once per process."""
    global _encoder
    with _choice_lock:
        if _encoder is None:
            for name, options in ENCODERS:
                probe = [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                         "-i", "testsrc=size=1920x1080:rate=8", "-frames:v", "3",
                         "-c:v", name, *options, "-f", "null", "-"]
                try:
                    ok = subprocess.run(probe, capture_output=True, timeout=20,
                                        creationflags=_CREATE_NO_WINDOW).returncode == 0
                except (OSError, subprocess.TimeoutExpired):
                    ok = False
                if ok:
                    _encoder = (name, options)
                    log.info("HD live video encoder: %s", name)
                    break
            else:
                raise RuntimeError("no working H.264 encoder for HD live video")
        return _encoder


class HevcToH264:
    """ffmpeg converting one HEVC stream to H.264 access units, capture times preserved."""

    def __init__(self, camera_id: str, on_frame: Any, *, hwaccel: bool) -> None:
        self.camera_id = camera_id
        self._on_frame = on_frame  # (annexb access unit, keyframe, capture_us)
        self._hwaccel = hwaccel
        self._proc: subprocess.Popen[bytes] | None = None
        self._pending: deque[tuple[int, bool]] = deque()
        self._lock = threading.Lock()
        self._last_capture = 0
        self._errors: deque[str] = deque(maxlen=10)
        self.started_at = 0.0
        self.frames_out = 0
        self.last_output: float | None = None
        self._reader_done = threading.Event()
        self.input_problem: str | None = None

    def start(self) -> None:
        ffmpeg = find_ffmpeg()
        encoder, options = choose_encoder(ffmpeg)
        cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error",
            # The input format is explicit. A large probe can stall on a quiet scene
            # before the capture-time queue fills, even with complete HEVC access units.
            "-flags", "low_delay", "-probesize", "32", "-analyzeduration", "0",
            # Frame threading holds one frame per thread back; slice threading holds none.
            "-thread_type", "slice",
            *(HWACCEL if self._hwaccel else []),
            "-f", "hevc", "-i", "pipe:0",
            "-fps_mode", "passthrough", "-force_key_frames", "source", "-forced-idr", "1",
            "-c:v", encoder, *options,
            "-bsf:v", "setts=ts=N", "-f", "flv", "-flvflags", "no_duration_filesize", "pipe:1",
        ]
        self._proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=_CREATE_NO_WINDOW, bufsize=0,
        )
        self.started_at = monotonic()
        threading.Thread(target=self._read, name=f"hd-out-{self.camera_id}", daemon=True).start()
        threading.Thread(target=self._drain, name=f"hd-err-{self.camera_id}", daemon=True).start()

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    @property
    def errors(self) -> str:
        return " | ".join(self._errors)

    def feed(self, data: bytes, keyframe: bool, capture_us: int) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            return
        with self._lock:
            self._pending.append((capture_us, keyframe))
            while len(self._pending) > MAX_PENDING:
                self._pending.popleft()
        proc.stdin.write(bytes(data) + HEVC_AUD)

    def _capture_time(self, keyframe: bool) -> int:
        with self._lock:
            if keyframe:
                # Key frames were forced onto the source's: skip entries until the source's
                # key frame, which re-aligns the queue if a frame was ever lost.
                while len(self._pending) > 1 and not self._pending[0][1]:
                    self._pending.popleft()
            if self._pending:
                self._last_capture = self._pending.popleft()[0]
            else:
                self._last_capture += 100_000
            return self._last_capture

    def output_problem(self, now: float, timeout: float) -> str | None:
        if self.input_problem:
            return self.input_problem
        if self._reader_done.is_set():
            return f"HD output reader stopped: {self.errors[-160:]}"
        last = self.last_output if self.last_output is not None else self.started_at
        if now - last > timeout:
            return f"no converted HD frame for {now - last:.1f}s"
        return None

    def _read(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        pipe = proc.stdout
        try:
            if len(_read_exact(pipe, 13)) < 13:  # FLV header + first previous-tag size
                return
            parameters = b""
            length_size = 4
            while True:
                header = _read_exact(pipe, 11)
                if len(header) < 11:
                    return
                size = int.from_bytes(header[1:4], "big")
                body = _read_exact(pipe, size + 4)  # tag data + previous-tag size
                if len(body) < size + 4:
                    return
                if header[0] != FLV_VIDEO or size < 5:
                    continue
                data = body[:size]
                if data[0] & 0x0F != FLV_AVC:
                    self._errors.append("unexpected FLV video codec")
                    return
                if data[1] == 0:  # AVCDecoderConfigurationRecord
                    parameters, length_size = _parameter_sets(data[5:])
                elif data[1] == 1:
                    key = data[0] >> 4 == 1
                    unit = _annexb(data[5:], length_size)
                    if key:
                        unit = parameters + unit
                    self._on_frame(unit, key, self._capture_time(key))
                    self.frames_out += 1
                    self.last_output = monotonic()
        except (OSError, ValueError) as exc:
            self._errors.append(f"invalid HD output ({type(exc).__name__})")
        finally:
            self._reader_done.set()

    def _drain(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stderr is not None
        for raw in iter(proc.stderr.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            if line:
                self._errors.append(line[:200])

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        with contextlib.suppress(OSError):
            if proc.stdin:
                proc.stdin.close()
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)


def _read_exact(pipe: Any, n: int) -> bytes:
    data = b""
    while len(data) < n:
        chunk = pipe.read(n - len(data))
        if not chunk:
            break
        data += chunk
    return data


def _parameter_sets(record: bytes) -> tuple[bytes, int]:
    """SPS and PPS from an AVCDecoderConfigurationRecord, as Annex-B, and the NAL length size."""
    if len(record) < 7:
        raise ValueError("truncated AVC configuration")
    length_size = (record[4] & 0x03) + 1
    out = b""
    pos = 5
    for count_mask in (0x1F, 0xFF):
        if pos >= len(record):
            raise ValueError("missing parameter count")
        count = record[pos] & count_mask
        pos += 1
        for _ in range(count):
            n = int.from_bytes(record[pos:pos + 2], "big")
            if not n or pos + 2 + n > len(record):
                raise ValueError("invalid parameter set length")
            out += START + record[pos + 2:pos + 2 + n]
            pos += 2 + n
    return out, length_size


def _annexb(payload: bytes, length_size: int) -> bytes:
    """Length-prefixed NAL units (as FLV and MP4 store them) to Annex-B."""
    out = []
    pos = 0
    while pos + length_size <= len(payload):
        n = int.from_bytes(payload[pos:pos + length_size], "big")
        pos += length_size
        if not n or pos + n > len(payload):
            raise ValueError("invalid AVC unit length")
        out.append(START + payload[pos:pos + n])
        pos += n
    if not out or pos != len(payload):
        raise ValueError("truncated AVC payload")
    return b"".join(out)


class _MainStreamTap(HdVendorSource):
    """The recorder session for the main stream; frames go to the converter, not to analysis."""

    def __init__(self, cam: CameraConfig, sink: Any) -> None:
        super().__init__(cam)
        self._sink = sink
        self._opened_at = 0.0

    def open(self) -> None:
        self._opened_at = monotonic()
        super().open()

    def _feed(self, data: bytes) -> None:
        assert self._client is not None and self._client.media_header is not None
        header: MediaHeader = self._client.media_header
        self._sink(data, header)

    @property
    def failure(self) -> str | None:
        client = self._client
        if client is None:
            return "session closed"
        if client.error:
            return client.error
        age = client.last_media_age
        if age > 1e8:  # nothing received yet: allow the recorder its usual start-up time
            age = monotonic() - self._opened_at
        if age > self._cam.read_timeout_s:
            return f"no media for {age:.1f}s"
        return None


class OnDemandLive:
    """Main-stream live video that runs while it has viewers (and briefly after)."""

    def __init__(self, cam: CameraConfig) -> None:
        self._cam = cam.model_copy(update={"stream": "main"})
        self.stream = LiveStream(f"{cam.id}:hd")
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._linger_until = 0.0
        self._closed = threading.Event()
        self._hwaccel = True
        self._size = (1920, 1080)  # replaced by the stream's own size once it arrives
        self.detail = ""

    @property
    def codec(self) -> str | None:
        return self.stream.codec

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        """Make sure the session is up; a viewer is about to arrive."""
        with self._lock:
            if self._closed.is_set():
                return
            self._linger_until = monotonic() + LINGER_S
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run, name=f"hd-live-{self._cam.id}", daemon=True
                )
                self._thread.start()

    def subscribe(self, loop: Any) -> Any:
        self.start()
        return self.stream.subscribe(loop)

    def unsubscribe(self, sub: Any) -> None:
        self.stream.unsubscribe(sub)
        with self._lock:
            self._linger_until = monotonic() + LINGER_S

    def close(self) -> None:
        self._closed.set()
        self.stream.close()

    def _wanted(self) -> bool:
        if self._closed.is_set():
            return False
        return self.stream.viewers > 0 or monotonic() < self._linger_until

    def _run(self) -> None:
        attempt = 0
        while self._wanted():
            converter = HevcToH264(self._cam.id, self._on_converted, hwaccel=self._hwaccel)
            tap = _MainStreamTap(self._cam, self._on_payload(converter))
            try:
                converter.start()
                tap.open()
                self.detail = "streaming"
                log.info("[%s] HD live video started", self._cam.id)
                started = monotonic()
                while self._wanted():
                    self._closed.wait(0.5)
                    source_problem = tap.failure
                    problem = source_problem
                    if problem is None:
                        problem = converter.output_problem(monotonic(), self._cam.read_timeout_s)
                    if problem is None and not converter.alive:
                        problem = f"converter stopped: {converter.errors[-160:]}"
                    if (problem and not source_problem and self._hwaccel
                            and converter.frames_out == 0):
                        self._hwaccel = False  # GPU decoding did not work here
                    if problem:
                        raise RuntimeError(problem)
                    if monotonic() - started > 30:
                        attempt = 0
            except Exception as exc:  # the dashboard keeps its picture; just retry later
                self.detail = str(exc)[:160]
                log.warning("[%s] HD live video: %s", self._cam.id, self.detail)
                delay = RETRY_S[min(attempt, len(RETRY_S) - 1)]
                attempt += 1
                self._closed.wait(delay)
            finally:
                tap.close()
                converter.stop()
                self.stream.restart(clear=True)
        self.detail = "idle"
        log.info("[%s] HD live video stopped (no viewers)", self._cam.id)

    def _on_payload(self, converter: HevcToH264) -> Any:
        waiting_for_key = [True]

        def feed(data: bytes, header: MediaHeader) -> None:
            if header.codec != "hevc":
                converter.input_problem = f"unsupported HD codec: {header.codec}"
                return
            self._size = (header.width, header.height)
            if waiting_for_key[0]:
                if not header.keyframe:
                    return  # the decoder can only start at a key frame
                waiting_for_key[0] = False
            # If the converter died, the supervising loop notices and restarts it.
            with contextlib.suppress(OSError):
                converter.feed(data, header.keyframe, header.capture_us)

        return feed

    def _on_converted(self, unit: bytes, keyframe: bool, capture_us: int) -> None:
        width, height = self._size
        self.stream.push(unit, keyframe=keyframe, capture_us=capture_us, width=width, height=height)
