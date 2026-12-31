"""One camera's live video, shared by every browser that watches it.

Frames arrive on the camera's network thread; browsers are served by the web server's event
loop(s). :class:`LiveStream` sits between the two: it turns each H.264 frame into an MP4 media
segment and hands the bytes to every subscriber's queue.

**Timing.** Each frame is given its duration from the recorder's own capture timestamps, not from
when it reached us. Over Wi-Fi frames arrive in clumps (three at once after a one-second pause is
common), but their capture times are evenly spaced; played by capture time, motion is smooth. A
frame's duration is only known once the next frame exists, so every frame is held back by one.

**Joining.** A new viewer is sent the initialization segment and every frame since the last key
frame, so the picture appears at once instead of after the next key frame.
"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass

from ..core.clock import monotonic
from ..obs.logging import get_logger
from . import fmp4

log = get_logger("STREAM", "gorgona.live")

MAX_GOP_FRAMES = 600  # frames kept for joining viewers; a longer GOP waits for the next key frame
MAX_QUEUED = 150  # a viewer this far behind is dropped; its browser reconnects
MAX_FRAME_GAP_US = 3_000_000  # longer gaps are treated as a restart, not as a slow frame
DEFAULT_DURATION = fmp4.TIMESCALE // 10


class Subscription:
    """One browser's queue. Filled from the camera thread, drained on an event loop."""

    def __init__(self, loop: asyncio.AbstractEventLoop, limit: int) -> None:
        self._loop = loop
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._limit = limit
        self._pending = 0
        self._lock = threading.Lock()
        self.closed = False
        self.needs_key = False

    def send(self, chunk: bytes | None) -> None:
        with self._lock:
            if self.closed:
                return
            if chunk is None or self._pending >= self._limit:
                self.closed = True
                chunk = None
            self._pending += 1
        try:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, chunk)
        except RuntimeError:  # the loop has shut down
            self.closed = True

    async def get(self) -> bytes | None:
        chunk = await self._queue.get()
        with self._lock:
            self._pending -= 1
        return chunk


@dataclass(slots=True)
class _Frame:
    sample: bytes
    keyframe: bool
    capture_us: int


class LiveStream:
    def __init__(self, camera_id: str) -> None:
        self.camera_id = camera_id
        self._lock = threading.Lock()
        self._sps: bytes | None = None
        self._pps: bytes | None = None
        self._size = (0, 0)
        self._init: bytes | None = None
        self.codec: str | None = None
        self._gop: list[bytes] = []
        self._gop_valid = False
        self._subs: set[Subscription] = set()
        self._held: _Frame | None = None
        self._sequence = 1
        self._decode_time = 0
        self._last_duration = DEFAULT_DURATION
        self._needs_key = True
        self._closed = False
        self.frames_in = 0
        self.frames_out = 0
        # What the recorder actually delivers, for the network sensor (service/netsense.py):
        # bytes as they came and the longest silence between two frames since the last reading.
        self.bytes_in = 0
        self._last_in: float | None = None
        self._longest_gap = 0.0

    def delivery(self) -> tuple[int, int, float]:
        """(frames, bytes) so far and the longest gap in seconds since the previous call.

        A stream that is silent right now counts its silence as a gap, so a stall shows while it
        lasts, not only once the next frame arrives.
        """
        now = monotonic()
        with self._lock:
            gap = self._longest_gap
            if self._last_in is not None:
                gap = max(gap, now - self._last_in)
            self._longest_gap = 0.0
            return self.frames_in, self.bytes_in, gap

    # -- camera side -----------------------------------------------------------------------
    def restart(self, *, clear: bool = False) -> None:
        """A new session with the recorder: finish the held frame, then wait for a key frame.

        ``clear`` also forgets the frames kept for joining viewers - for a stream that is about to
        go quiet, so that the next viewer is not shown minutes-old video first.
        """
        with self._lock:
            self._flush_held(self._last_duration)
            self._needs_key = True
            if clear:
                self._gop = []
                self._gop_valid = False

    def push(self, data: bytes, *, keyframe: bool, capture_us: int, width: int,
             height: int) -> None:
        nals = fmp4.split_annexb(bytes(data))
        if not nals:
            return
        now = monotonic()
        with self._lock:
            if self._closed:
                return
            self.frames_in += 1
            self.bytes_in += len(data)
            if self._last_in is not None:
                self._longest_gap = max(self._longest_gap, now - self._last_in)
            self._last_in = now
            self._update_parameters(nals, width, height)
            key = keyframe or any(fmp4.nal_type(n) == fmp4.NAL_IDR for n in nals)
            if self._init is None or (self._needs_key and not key):
                return
            sample = fmp4.sample_from_nals(nals)
            if not sample:
                return
            self._needs_key = False
            held = self._held
            if held is not None:
                gap = capture_us - held.capture_us
                if 0 < gap <= MAX_FRAME_GAP_US:
                    duration = max(1, round(gap * fmp4.TIMESCALE / 1_000_000))
                    self._last_duration = duration
                else:  # clock reset or a long stall: keep the timeline continuous
                    duration = self._last_duration
                self._emit(held, duration)
            self._held = _Frame(sample, key, capture_us)

    def _update_parameters(self, nals: list[bytes], width: int, height: int) -> None:
        sps = next((n for n in nals if fmp4.nal_type(n) == fmp4.NAL_SPS), None)
        pps = next((n for n in nals if fmp4.nal_type(n) == fmp4.NAL_PPS), None)
        if sps is None or pps is None or (sps == self._sps and pps == self._pps):
            return
        if len(sps) < 4:
            return
        if (self._sps is not None and pps == self._pps and (width, height) == self._size
                and fmp4.sps_decoding_key(sps) == fmp4.sps_decoding_key(self._sps)):
            self._sps = sps  # only the timing hints changed; the player needs no restart
            return
        # New parameters start a new sequence: the frame held from the old one is finished
        # first, and nothing is sent until the new sequence's first key frame.
        self._flush_held(self._last_duration)
        self._sps, self._pps = sps, pps
        self._size = (width, height)
        self._init = fmp4.init_segment(sps, pps, width, height)
        self.codec = fmp4.codec_string(sps)
        self._gop = []
        self._gop_valid = False
        self._needs_key = True
        for sub in list(self._subs):
            sub.send(self._init)
            sub.needs_key = True
        log.info("[%s] live video %s %dx%d", self.camera_id, self.codec, width, height)

    def _flush_held(self, duration: int) -> None:
        if self._held is not None:
            self._emit(self._held, duration)
            self._held = None

    def _emit(self, frame: _Frame, duration: int) -> None:
        segment = fmp4.media_segment(
            self._sequence, self._decode_time, duration, frame.sample, frame.keyframe
        )
        self._sequence += 1
        self._decode_time += duration
        self.frames_out += 1
        if frame.keyframe:
            self._gop = [segment]
            self._gop_valid = True
        elif self._gop_valid:
            self._gop.append(segment)
            if len(self._gop) > MAX_GOP_FRAMES:
                self._gop = []
                self._gop_valid = False
        for sub in list(self._subs):
            if sub.closed:
                self._subs.discard(sub)
                continue
            if sub.needs_key:
                if not frame.keyframe:
                    continue
                sub.needs_key = False
            sub.send(segment)

    # -- viewer side -----------------------------------------------------------------------
    def subscribe(self, loop: asyncio.AbstractEventLoop) -> Subscription:
        sub = Subscription(loop, MAX_QUEUED)
        with self._lock:
            if self._closed:
                sub.send(None)
                return sub
            if self._init is not None:
                sub.send(self._init)
            # Keep room for init and live frames. Do not replay a partial group:
            # without its key frame the buffered deltas cannot be decoded.
            if self._gop_valid and len(self._gop) < MAX_QUEUED - 1:
                for segment in self._gop:
                    sub.send(segment)
            else:
                sub.needs_key = True
            self._subs.add(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        with self._lock:
            self._subs.discard(sub)

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def viewers(self) -> int:
        with self._lock:
            return len(self._subs)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            subs, self._subs = self._subs, set()
        for sub in subs:
            sub.send(None)
