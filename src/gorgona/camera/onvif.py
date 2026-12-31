"""Minimal ONVIF source: resolve the RTSP URI via ONVIF Media GetStreamUri, then decode with
ffmpeg. Kept dependency-free (hand-rolled SOAP + WS-UsernameToken digest) to avoid a heavy ONVIF
library. Used for future standards-compliant cameras; the current device is not ONVIF.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
from datetime import UTC, datetime
from urllib.parse import quote
from xml.sax.saxutils import escape

import requests

from ..config.schema import CameraConfig
from ..core.errors import CameraConnectError
from ..core.types import Frame
from ..obs.logging import get_logger
from .base import CameraSource, SourceInfo
from .standard import FfmpegNetworkSource

log = get_logger("CAMERA", "gorgona.camera.onvif")

_MEDIA_PATHS = ("/onvif/media_service", "/onvif/Media", "/onvif/device_service")


def _ws_security(user: str, password: str) -> str:
    nonce = os.urandom(16)
    created = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    digest = base64.b64encode(
        hashlib.sha1(nonce + created.encode() + password.encode()).digest()
    ).decode()
    nonce_b64 = base64.b64encode(nonce).decode()
    return (
        '<s:Header><Security s:mustUnderstand="1" '
        'xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">'
        f"<UsernameToken><Username>{escape(user)}</Username>"
        f'<Password Type="http://docs.oasis-open.org/wss/2004/01/'
        f'oasis-200401-wss-username-token-profile-1.0#PasswordDigest">{digest}</Password>'
        f'<Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/'
        f'oasis-200401-wss-soap-message-security-1.0#Base64Binary">{nonce_b64}</Nonce>'
        f"<Created xmlns='http://docs.oasis-open.org/wss/2004/01/"
        f"oasis-200401-wss-wssecurity-utility-1.0.xsd'>{created}</Created>"
        "</UsernameToken></Security></s:Header>"
    )


class OnvifSource(CameraSource):
    def __init__(self, cam: CameraConfig) -> None:
        super().__init__(cam.id)
        self._cam = cam
        self._delegate: FfmpegNetworkSource | None = None

    def _resolve_rtsp(self) -> str:
        user = self._cam.username.get_secret_value() if self._cam.username else ""
        pwd = self._cam.password.get_secret_value() if self._cam.password else ""
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
            f"{_ws_security(user, pwd)}"
            "<s:Body><GetStreamUri xmlns='http://www.onvif.org/ver10/media/wsdl'>"
            "<StreamSetup><Stream xmlns='http://www.onvif.org/ver10/schema'>RTP-Unicast</Stream>"
            "<Transport xmlns='http://www.onvif.org/ver10/schema'><Protocol>RTSP</Protocol>"
            "</Transport></StreamSetup><ProfileToken>Profile_1</ProfileToken>"
            "</GetStreamUri></s:Body></s:Envelope>"
        )
        for path in _MEDIA_PATHS:
            url = f"http://{self._cam.host}:{self._cam.http_port}{path}"
            try:
                r = requests.post(
                    url,
                    data=body,
                    timeout=self._cam.connect_timeout_s,
                    headers={"Content-Type": "application/soap+xml; charset=utf-8"},
                )
                m = re.search(r"<.*?Uri>(rtsp://[^<]+)</", r.text)
                if m:
                    return m.group(1)
            except requests.RequestException:
                continue
        raise CameraConnectError(f"ONVIF GetStreamUri failed for {self.camera_id}")

    def open(self) -> None:
        rtsp = self._resolve_rtsp()
        user = self._cam.username.get_secret_value() if self._cam.username else ""
        pwd = self._cam.password.get_secret_value() if self._cam.password else ""
        if user and "@" not in rtsp.split("://", 1)[1].split("/", 1)[0]:
            credentials = f"{quote(user, safe='')}:{quote(pwd, safe='')}@"
            rtsp = rtsp.replace("rtsp://", "rtsp://" + credentials, 1)
        cam = self._cam.model_copy(update={"kind": "rtsp", "url": rtsp})
        self._delegate = FfmpegNetworkSource(cam)
        self._delegate.open()

    def read(self) -> Frame | None:
        if self._delegate is None:
            raise CameraConnectError("onvif source not open")
        return self._delegate.read()

    def close(self) -> None:
        if self._delegate is not None:
            self._delegate.close()
            self._delegate = None

    @property
    def info(self) -> SourceInfo:
        return self._delegate.info if self._delegate else SourceInfo(transport="onvif")
