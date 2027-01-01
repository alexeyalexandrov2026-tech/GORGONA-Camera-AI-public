"""Minimal ONVIF source: resolve the RTSP URI via ONVIF Media GetStreamUri, then decode with
ffmpeg. Kept dependency-free (hand-rolled SOAP + WS-UsernameToken digest) to avoid a heavy ONVIF
library. Used for future standards-compliant cameras; the current device is not ONVIF.
"""

from __future__ import annotations

import base64
import hashlib
import os
import time
from datetime import UTC, datetime
from urllib.parse import quote, urlsplit
from xml.etree import ElementTree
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
        self._rates: dict[str, float] = {}

    def _resolve_rtsp(self) -> str:
        user = self._cam.username.get_secret_value() if self._cam.username else ""
        pwd = self._cam.password.get_secret_value() if self._cam.password else ""
        deadline = time.monotonic() + self._cam.connect_timeout_s

        def request(path: str, operation: str) -> ElementTree.Element:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise requests.Timeout()
            envelope = (
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
                f"{_ws_security(user, pwd)}<s:Body>{operation}</s:Body></s:Envelope>"
            )
            scheme = "https" if self._cam.onvif_https else "http"
            response = requests.post(
                f"{scheme}://{self._cam.host}:{self._cam.http_port}{path}",
                data=envelope.encode(), timeout=min(remaining, 3.0), allow_redirects=False,
                headers={"Content-Type": "application/soap+xml; charset=utf-8"},
                stream=True,
            )
            with response:
                if response.status_code >= 300:
                    raise ValueError("ONVIF service unavailable")
                raw = bytearray()
                for chunk in response.iter_content(16384):
                    raw.extend(chunk)
                    if len(raw) > 1048576 or time.monotonic() > deadline:
                        raise ValueError("ONVIF response limit")
            text = raw.decode("utf-8-sig")
            if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
                raise ValueError("unexpected XML declaration")
            return ElementTree.fromstring(text)

        media = "http://www.onvif.org/ver10/media/wsdl"
        errors = (requests.RequestException, ValueError, ElementTree.ParseError)
        for path in _MEDIA_PATHS:
            tokens: list[str] = []
            encoders: dict[str, ElementTree.Element] = {}
            try:
                profiles = request(path, f'<GetProfiles xmlns="{media}"/>')
                tokens = [node.attrib["token"] for node in profiles.iter()
                          if node.tag.split("}")[-1] == "Profiles" and node.get("token")]
                for profile in profiles.iter():
                    encoder = profile.find("{*}VideoEncoderConfiguration")
                    if profile.get("token") and encoder is not None:
                        encoders[profile.attrib["token"]] = encoder
            except errors:
                pass  # Older devices implement only GetStreamUri.
            for token in tokens[:16] or ["Profile_1"]:
                try:
                    result = request(path, (
                        f'<GetStreamUri xmlns="{media}"><StreamSetup>'
                        '<Stream xmlns="http://www.onvif.org/ver10/schema">RTP-Unicast</Stream>'
                        '<Transport xmlns="http://www.onvif.org/ver10/schema">'
                        '<Protocol>RTSP</Protocol></Transport></StreamSetup>'
                        f'<ProfileToken>{escape(token)}</ProfileToken></GetStreamUri>'
                    ))
                    for node in result.iter():
                        if node.tag.split("}")[-1] != "Uri" or not node.text:
                            continue
                        uri = node.text.strip()
                        parts = urlsplit(uri)
                        if (uri.startswith("rtsp://")
                                and parts.hostname == (self._cam.host or "").lower()
                                and chr(92) not in uri and not any(c.isspace() for c in uri)):
                            encoder = encoders.get(token)
                            if encoder is not None:
                                codec = encoder.findtext("{*}Encoding")
                                if codec in ("H264", "MPEG4", "JPEG", "H265"):
                                    try:
                                        options = request(path, (
                                            f'<GetVideoEncoderConfigurationOptions xmlns="{media}">'
                                            f'<ProfileToken>{escape(token)}</ProfileToken>'
                                            '</GetVideoEncoderConfigurationOptions>'
                                        ))
                                        value = options.findtext(
                                            f".//{{*}}{codec}/{{*}}FrameRateRange/{{*}}Max")
                                        if value and 0 < float(value) <= 1000:
                                            self._rates["max_fps"] = float(value)
                                    except errors:
                                        pass  # Optional. Never reject a working stream URI.
                                    value = encoder.findtext("{*}RateControl/{*}FrameRateLimit")
                                    if value and value.isascii() and value.isdigit() and len(
                                            value) <= 4 and 0 < int(value) <= 1000:
                                        self._rates["encoder_limit_fps"] = int(value)
                            return uri
                except errors:
                    continue
        raise CameraConnectError(f"ONVIF GetStreamUri failed for {self.camera_id}")

    def open(self) -> None:
        self._rates.clear()
        rtsp = self._resolve_rtsp()
        user = self._cam.username.get_secret_value() if self._cam.username else ""
        pwd = self._cam.password.get_secret_value() if self._cam.password else ""
        if user and "@" not in rtsp.split("://", 1)[1].split("/", 1)[0]:
            credentials = f"{quote(user, safe='')}:{quote(pwd, safe='')}@"
            rtsp = rtsp.replace("rtsp://", "rtsp://" + credentials, 1)
        cam = self._cam.model_copy(update={"kind": "rtsp", "url": rtsp})
        self._delegate = FfmpegNetworkSource(cam)
        self._delegate.packet_sink = self.packet_sink
        self._delegate.open()
        self.packet_sink = self._delegate.packet_sink
        self._delegate.info.extra.update(self._rates)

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
