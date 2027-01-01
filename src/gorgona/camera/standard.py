"""Standard camera transports: RTSP / MJPEG / file (ffmpeg) and HTTP snapshot polling.

These cover the majority of ONVIF/RTSP cameras and are what the user's *future* cameras will use.
The proprietary Anko/HD device uses :mod:`gorgona.camera.hd` instead.
"""

from __future__ import annotations

import threading
from typing import cast
from urllib.parse import quote

import cv2
import numpy as np
import requests

from ..config.schema import CameraConfig
from ..core.clock import monotonic, wall_ms
from ..core.errors import CameraConnectError, CameraError
from ..core.types import BGRImage, Frame
from ..obs.logging import get_logger
from .base import CameraSource, SourceInfo, VideoPacket
from .ffmpeg import FfmpegRawReader, probe_stream

log = get_logger("STREAM", "gorgona.camera.standard")


def _rtsp_url(cam: CameraConfig) -> str:
    if cam.url:
        return cam.url
    user = cam.username.get_secret_value() if cam.username else ""
    pwd = cam.password.get_secret_value() if cam.password else ""
    auth = f"{quote(user, safe='')}:{quote(pwd, safe='')}@" if user else ""
    return f"rtsp://{auth}{cam.host}:554/"


class FfmpegNetworkSource(CameraSource):
    """RTSP / MJPEG / file source decoded by ffmpeg into bgr24 frames."""

    def __init__(self, cam: CameraConfig) -> None:
        super().__init__(cam.id)
        self._cam = cam
        self._reader: FfmpegRawReader | None = None
        self._info = SourceInfo(transport=cam.kind)

    def _input_url(self) -> str:
        if self._cam.kind == "rtsp":
            return _rtsp_url(self._cam)
        if self._cam.kind in ("mjpeg", "file", "rtmp", "srt"):
            if not self._cam.url:
                raise CameraConnectError(f"camera '{self.camera_id}': '{self._cam.kind}' needs url")
            return self._cam.url
        raise CameraConnectError(f"unsupported ffmpeg kind: {self._cam.kind}")

    def _pre_input_args(self) -> list[str]:
        args: list[str] = []
        if self._cam.hwaccel == "cuda":
            args += ["-hwaccel", "cuda"]
        if self._cam.kind == "rtsp":
            args += [
                "-rtsp_transport",
                self._cam.transport,
                "-timeout",
                str(int(self._cam.read_timeout_s * 1_000_000)),
            ]
        if self._cam.kind == "file":
            args += ["-re", "-stream_loop", "-1"]
        return args

    def open(self) -> None:
        url = self._input_url()
        pre = self._pre_input_args()
        probe_extra = ["-rtsp_transport", self._cam.transport] if self._cam.kind == "rtsp" else None
        try:
            w, h, fps, codec = probe_stream(
                url, timeout=self._cam.connect_timeout_s, extra_input=probe_extra
            )
        except CameraError as exc:
            raise CameraConnectError(f"camera '{self.camera_id}': probe failed: {exc}") from exc
        self._info = SourceInfo(
            transport=self._cam.kind,
            codec=codec,
            width=w,
            height=h,
            decoder="ffmpeg" + ("/nvdec" if self._cam.hwaccel == "cuda" else ""),
            extra={"fps": round(fps, 2)},
        )
        reader = FfmpegRawReader(
            self.camera_id, [*pre, "-i", url], w, h, read_timeout=self._cam.read_timeout_s
        )
        if codec in ("h264", "hevc", "mpeg2video", "mjpeg") and self.packet_sink:
            reader.mjpeg_copy = codec == "mjpeg"
            reader.packet_sink = self.packet_sink
        else:
            self.packet_sink = None
        reader.start()
        self._reader = reader
        log.info("opened %s %dx%d %s (%s)", self._cam.kind, w, h, codec, self.camera_id)

    def read(self) -> Frame | None:
        reader = self._reader
        if reader is None:
            raise CameraConnectError("source not open")
        if not reader.alive and not reader._q:  # process exited
            reason = ("Connection refused" if "Connection refused" in reader.stderr_tail
                      else "stream lost")
            raise CameraError(f"ffmpeg exited: {reason}")
        return reader.read()

    def close(self) -> None:
        if self._reader is not None:
            self._reader.stop()
            self._reader = None

    @property
    def info(self) -> SourceInfo:
        return self._info


class SnapshotSource(CameraSource):
    """Polls an HTTP JPEG endpoint at a fixed interval."""

    def __init__(self, cam: CameraConfig) -> None:
        super().__init__(cam.id)
        self._cam = cam
        self._session = requests.Session()
        self._url = cam.url or f"http://{cam.host}:{cam.http_port}/snapshot.jpg"
        self._interval = cam.snapshot_interval_s
        self._seq = 0
        self._next = 0.0
        self._info = SourceInfo(transport="snapshot", codec="mjpeg", decoder="cv2")
        self._closed = threading.Event()
        if cam.username:
            self._session.auth = (
                cam.username.get_secret_value(),
                cam.password.get_secret_value() if cam.password else "",
            )

    def open(self) -> None:
        # A single successful fetch validates connectivity/credentials.
        img = self._fetch()
        if img is None:
            raise CameraConnectError(
                f"snapshot camera '{self.camera_id}': no image received"
            )
        self._info = SourceInfo(
            transport="snapshot",
            codec="mjpeg",
            decoder="cv2",
            width=int(img.shape[1]),
            height=int(img.shape[0]),
        )
        self._next = monotonic()

    def _fetch(self) -> BGRImage | None:
        try:
            r = self._session.get(self._url, timeout=self._cam.read_timeout_s,
                                  allow_redirects=False)
            if getattr(r, "is_redirect", False):
                return None
            r.raise_for_status()
            buf = np.frombuffer(r.content, dtype=np.uint8)
            img = cv2.imdecode(buf, cv2.IMREAD_COLOR)
            if img is not None and self.packet_sink and r.content.startswith(b"\xff\xd8"):
                now = monotonic()
                self.packet_sink(VideoPacket(r.content, "mjpeg", True, self._seq,
                                             int(now * 1e6), now))
            return cast(BGRImage | None, img)
        except Exception as exc:  # transient — treated as staleness by the ingest loop
            log.debug("snapshot fetch failed (%s): %s", self.camera_id, type(exc).__name__)
            return None

    def read(self) -> Frame | None:
        if self._closed.is_set():
            return None
        wait = self._next - monotonic()
        if wait > 0 and self._closed.wait(timeout=wait):
            return None
        self._next = monotonic() + self._interval
        img = self._fetch()
        if img is None:
            return None
        self._seq += 1
        return Frame(
            camera_id=self.camera_id,
            seq=self._seq,
            image=img,
            monotonic_ts=monotonic(),
            wall_ms=wall_ms(),
        )

    def close(self) -> None:
        self._closed.set()
        self._session.close()

    @property
    def info(self) -> SourceInfo:
        return self._info
