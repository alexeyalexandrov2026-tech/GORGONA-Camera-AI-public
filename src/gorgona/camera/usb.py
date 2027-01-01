"""Locally attached UVC, virtual camera and video capture devices."""

from __future__ import annotations

import sys
import threading
from typing import cast

import cv2

from ..config.schema import CameraConfig
from ..core.clock import monotonic, wall_ms
from ..core.errors import CameraConnectError, CameraError
from ..core.types import BGRImage, Frame
from .base import CameraSource, SourceInfo


class UsbSource(CameraSource):
    def __init__(self, cam: CameraConfig) -> None:
        super().__init__(cam.id)
        self._index = cam.channel
        self._capture: cv2.VideoCapture | None = None
        self._seq = 0
        self._lock = threading.Lock()
        self._info = SourceInfo(transport="usb")

    def open(self) -> None:
        backends = (cv2.CAP_DSHOW, cv2.CAP_MSMF) if sys.platform == "win32" else (cv2.CAP_ANY,)
        with self._lock:
            if self._capture is not None:
                return
            for backend in backends:
                capture = cv2.VideoCapture(self._index, backend)
                if capture.isOpened():
                    self._capture = capture
                    if hasattr(capture, "get"):
                        fps = capture.get(cv2.CAP_PROP_FPS)
                        if 0 < fps <= 1000:
                            self._info.extra["fps"] = round(fps, 2)
                    return
                capture.release()
        raise CameraConnectError("Cannot open camera. Check device number, access and other apps.")

    def read(self) -> Frame:
        with self._lock:
            if self._capture is None:
                raise CameraConnectError("USB source not open")
            ok, image = self._capture.read()
            if not ok or image is None or image.ndim != 3 or image.shape[2] != 3:
                raise CameraError("USB frame unavailable")
            self._info = SourceInfo(transport="usb", codec="BGR", decoder="OpenCV",
                                    width=image.shape[1], height=image.shape[0],
                                    extra=self._info.extra)
            self._seq += 1
            return Frame(camera_id=self.camera_id, seq=self._seq, image=cast(BGRImage, image),
                         monotonic_ts=monotonic(), wall_ms=wall_ms())

    def close(self) -> None:
        with self._lock:
            if self._capture is not None:
                self._capture.release()
                self._capture = None

    @property
    def info(self) -> SourceInfo:
        return self._info
