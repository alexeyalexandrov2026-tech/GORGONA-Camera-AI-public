"""Camera source abstraction.

Every transport (proprietary HD, RTSP, MJPEG, snapshot, ONVIF, synthetic, file) implements the
same tiny interface. The ingest worker owns threading, the state machine, reconnect and
back-pressure; a :class:`CameraSource` is just "connect, hand me frames, close" and must be safe
to ``close()`` from another thread.
"""

from __future__ import annotations

import abc
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..core.types import Frame


@dataclass(frozen=True, slots=True)
class VideoPacket:
    """A compressed video access unit before decoding or latest-frame sampling."""

    data: bytes
    codec: str
    key: bool
    seq: int
    capture_us: int
    arrived: float


@dataclass(slots=True)
class SourceInfo:
    """Non-secret, human-readable description of the live stream (for UI/logs)."""

    transport: str
    codec: str = "unknown"
    width: int = 0
    height: int = 0
    decoder: str = "unknown"
    extra: dict[str, Any] = field(default_factory=dict)


class CameraSource(abc.ABC):
    """Blocking, single-consumer frame source."""

    def __init__(self, camera_id: str) -> None:
        self.camera_id = camera_id
        self.packet_sink: Callable[[VideoPacket], None] | None = None

    @abc.abstractmethod
    def open(self) -> None:
        """Connect and authenticate. Raise a :class:`CameraError` subclass on failure."""

    @abc.abstractmethod
    def read(self) -> Frame | None:
        """Return the next frame, or ``None`` if none arrived within the read timeout.

        Must raise a :class:`CameraError` for a fatal condition (process died, socket closed) so
        the ingest worker transitions to RECONNECTING.
        """

    @abc.abstractmethod
    def close(self) -> None:
        """Release all resources. Must be idempotent and safe to call from another thread."""

    @property
    def info(self) -> SourceInfo:
        return SourceInfo(transport="unknown")

    def attach_live(self, live: Any) -> bool:
        """Also hand the encoded stream to ``live`` (a LiveStream). False if unsupported."""
        return False

    def __enter__(self) -> CameraSource:
        self.open()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
