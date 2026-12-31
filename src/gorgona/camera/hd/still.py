"""One full-resolution frame from the recorder, on demand.

The monitor watches the 640x360 sub stream: cheap, and enough to notice a car. It is not enough
to read the car's plate, nor to describe what somebody is wearing. When an event is worth a closer
look, this opens a short main-stream session (1920x1080), waits for the first key frame, decodes
that single frame and closes again - a few seconds, and nothing left running.
"""

from __future__ import annotations

import contextlib
import subprocess
import threading
from typing import TYPE_CHECKING, cast

import cv2
import numpy as np

from ...core.clock import monotonic
from ...core.types import BGRImage
from ...obs.logging import get_logger
from ..ffmpeg import find_ffmpeg
from .source import HdVendorSource

if TYPE_CHECKING:
    from ...config.schema import CameraConfig
    from .protocol import MediaHeader

log = get_logger("CAMERA", "gorgona.camera.hd.still")

_CREATE_NO_WINDOW = 0x08000000
DEFAULT_TIMEOUT_S = 8.0


class _KeyFrameTap(HdVendorSource):
    """A main-stream session that keeps the first key frame and nothing else."""

    def __init__(self, cam: CameraConfig) -> None:
        super().__init__(cam)
        self.frame: bytes | None = None
        self.codec = ""
        self.arrived = threading.Event()

    def _feed(self, data: bytes) -> None:
        assert self._client is not None and self._client.media_header is not None
        header: MediaHeader = self._client.media_header
        if self.arrived.is_set() or not header.keyframe:
            return
        self.frame = bytes(data)
        self.codec = header.codec
        self.arrived.set()


def decode_frame(data: bytes, codec: str) -> BGRImage | None:
    """Decode one encoded key frame with ffmpeg. Returns None if it cannot be decoded."""
    try:
        ffmpeg = find_ffmpeg()
    except Exception as exc:
        log.warning("no ffmpeg for a full-resolution still: %s", exc)
        return None
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", codec, "-i", "pipe:0",
         "-frames:v", "1", "-f", "mjpeg", "pipe:1"],
        input=data, capture_output=True, timeout=20, creationflags=_CREATE_NO_WINDOW,
    )
    if not result.stdout:
        log.warning("could not decode a full-resolution still: %s",
                    result.stderr.decode("utf-8", "replace")[:160])
        return None
    image = cv2.imdecode(np.frombuffer(result.stdout, np.uint8), cv2.IMREAD_COLOR)
    return cast("BGRImage", image) if image is not None else None


def capture_still(cam: CameraConfig, *, timeout_s: float = DEFAULT_TIMEOUT_S) -> BGRImage | None:
    """A 1080p frame from ``cam``'s main stream, or None if the recorder did not provide one."""
    main = cam.model_copy(update={"stream": "main"})
    tap = _KeyFrameTap(main)
    started = monotonic()
    try:
        tap.open()
        if not tap.arrived.wait(timeout=max(0.5, timeout_s - (monotonic() - started))):
            log.info("[%s] no key frame for a full-resolution still in %.1fs", cam.id, timeout_s)
            return None
    except Exception as exc:
        log.info("[%s] full-resolution still unavailable: %s", cam.id, exc)
        return None
    finally:
        with contextlib.suppress(Exception):
            tap.close()
    assert tap.frame is not None
    return decode_frame(tap.frame, tap.codec)
