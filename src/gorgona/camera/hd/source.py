"""`CameraSource` adapter for the Anko/HD proprietary device.

Bridges :class:`HdClient` (protocol) to :class:`FfmpegJpegReader` (decode): media H.264 payloads
are fed to ffmpeg, which hands back decoded frames. Keeps the proprietary details fully isolated
from the rest of the application.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ...config.schema import CameraConfig
from ...core.clock import monotonic
from ...core.errors import CameraAuthError, CameraError
from ...core.types import Frame
from ...obs.logging import get_logger
from ..base import CameraSource, SourceInfo, VideoPacket
from ..ffmpeg import FfmpegJpegReader
from .client import HdClient, HdParams

if TYPE_CHECKING:
    from ...live.hub import LiveStream
    from .protocol import MediaHeader

log = get_logger("CAMERA", "gorgona.camera.hd.source")


class HdVendorSource(CameraSource):
    def __init__(self, cam: CameraConfig) -> None:
        super().__init__(cam.id)
        self._cam = cam
        self._reader: FfmpegJpegReader | None = None
        self._client: HdClient | None = None
        self._info = SourceInfo(transport="hd_vendor", decoder="ffmpeg")
        self._live: LiveStream | None = None
        self._live_failed = False

    def attach_live(self, live: LiveStream) -> bool:
        self._live = live
        return True

    def _tap_live(self, data: bytes, header: MediaHeader) -> None:
        # The live view is a passenger: whatever goes wrong there must never cost the analysis
        # or the recording a frame, so errors are logged once and otherwise ignored.
        live = self._live
        if live is None or header.codec != "h264":
            return
        try:
            live.push(data, keyframe=header.keyframe, capture_us=header.capture_us,
                      width=header.width, height=header.height)
        except Exception:
            if not self._live_failed:
                self._live_failed = True
                log.exception("[%s] live video stopped", self.camera_id)

    def _feed(self, data: bytes) -> None:
        assert self._client is not None and self._client.media_header is not None
        header = self._client.media_header
        if self.packet_sink is not None:
            self.packet_sink(VideoPacket(data, header.codec, header.keyframe,
                                         header.sequence, header.capture_us, monotonic()))
        self._tap_live(data, header)
        if self._reader is None:
            self._reader = FfmpegJpegReader(
                # No output_fps: every frame the recorder sends is kept. Thinning to target_fps
                # cut a 12 fps camera to 7 in the live view (16 September); the expensive work is
                # already limited downstream (analysis and recording run at target_fps).
                self.camera_id,
                input_fmt=header.codec,
                read_timeout=self._cam.read_timeout_s,
            )
            self._reader.start()
            self._info = SourceInfo(
                transport="hd_vendor",
                codec=header.codec,
                decoder="ffmpeg",
                width=header.width,
                height=header.height,
            )
        self._reader.feed(data)

    def _params(self) -> HdParams:
        if not self._cam.host:
            raise CameraError("hd_vendor camera requires host")
        if self._cam.username is None or self._cam.password is None:
            raise CameraAuthError(
                f"camera '{self.camera_id}': missing credentials. "
                "Set CAMERA_USERNAME / CAMERA_PASSWORD in config\\.env"
            )
        return HdParams(
            host=self._cam.host,
            control_port=self._cam.control_port,
            stream_port=self._cam.stream_port,
            channel=self._cam.channel,
            stream_type=0 if self._cam.stream == "main" else 1,
            username=self._cam.username.get_secret_value(),
            password=self._cam.password.get_secret_value(),
            connect_timeout=self._cam.connect_timeout_s,
            auth_timeout=self._cam.auth_timeout_s,
            read_timeout=self._cam.read_timeout_s,
        )

    def open(self) -> None:
        params = self._params()
        if self._live is not None:
            self._live.restart()
        client = HdClient(params, on_media=self._feed)
        self._client = client
        try:
            client.connect()
            client.login()
            client.start_stream()
        except Exception:
            self.close()
            raise
        log.info("hd_vendor stream started for %s", self.camera_id)

    def read(self) -> Frame | None:
        reader = self._reader
        client = self._client
        if client is None or reader is None:
            raise CameraError("source not open")
        if client.error:
            raise CameraError(client.error)
        if not reader.alive:
            raise CameraError(f"decoder exited: {reader.stderr_tail[-160:]}")
        frame = reader.read()
        if frame is None and client.last_media_age > self._cam.read_timeout_s:
            raise CameraError(f"no media for {client.last_media_age:.1f}s")
        if frame is not None and self._info.width == 0:
            self._info = SourceInfo(
                transport="hd_vendor",
                codec="h264",
                decoder="ffmpeg",
                width=frame.width,
                height=frame.height,
            )
        return frame

    def close(self) -> None:
        if self._reader is not None:
            self._reader.stop()
        if self._client is not None:
            self._client.close()
            self._client = None
        self._reader = None

    @property
    def info(self) -> SourceInfo:
        return self._info
