"""Opt-in push and live QR pairing. No dashboard credential or inbound listener."""

from __future__ import annotations

import base64
import hashlib
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock
from time import monotonic
from typing import Any

import requests
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from ..alerting.base import AlertPayload
from ..alerting.webpush import WebPushNotifier, valid_push_endpoint
from ..core.clock import wall_ms
from ..core.types import Event, EventType, Severity
from .auth import DashboardAuth, local_request

ORIGIN = "https://gorgona-push.alexey-alexandrov2026.workers.dev"
TTL = 300
MAX_PACKET = 8192


class Keys(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    auth: str = Field(pattern=r"^[A-Za-z0-9_-]{22}$")
    p256dh: str = Field(pattern=r"^[A-Za-z0-9_-]{87}$")


class Reply(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    code: str = Field(pattern=r"^[0-9]{6}$")
    endpoint: str = Field(max_length=4096)
    keys: Keys


class Ticket(BaseModel):
    ticket: str = Field(pattern=r"^[a-f0-9]{32}$")


class Options(BaseModel):
    live: bool = Field(default=False, strict=True)


class Confirmation(Ticket, Options):
    code: str = Field(pattern=r"^[0-9]{6}$")


class Device(BaseModel):
    device: str = Field(pattern=r"^[a-f0-9]{32}$")


class HistoryAccess(Device):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool


@dataclass
class Pending:
    ticket: str
    key: bytes
    until: float
    public: str
    reply: Reply | None = None
    private: ec.EllipticCurvePrivateKey | None = None
    viewer: bytes | None = None


def open_live(packet: bytes, session: Pending) -> tuple[Reply, bytes]:
    if not session.private or len(packet) < 93:
        raise ValueError("Missing phone key")
    phone = packet[:65]
    peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), phone)
    shared = session.private.exchange(ec.ECDH(), peer)
    material = HKDF(hashes.SHA256(), 68, session.key + phone, b"gorgona-live-v1").derive(shared)
    reply = open_packet(packet[65:], material[:32])
    code = f"{int.from_bytes(material[64:], 'big') % 1000000:06}"
    if not secrets.compare_digest(code, reply.code):
        raise ValueError("Wrong pairing code")
    return reply, material[32:64]


def fetch_packet(room: str) -> bytes | None:
    """The relay stores only the sealed subscription and never sees the fragment."""
    with requests.Session() as client:
        client.trust_env = False
        with client.get(
            f"{ORIGIN}/v1/{room}",
            timeout=(3, 5),
            stream=True,
            allow_redirects=False,
            headers={"Accept-Encoding": "identity"},
        ) as response:
            if response.status_code == 204:
                return None
            if response.status_code != 200 or response.headers.get("Content-Encoding"):
                raise OSError("Relay unavailable")
            packet = response.raw.read(MAX_PACKET + 1)
            if len(packet) > MAX_PACKET:
                raise ValueError("Invalid packet")
            return bytes(packet)


def open_packet(packet: bytes, key: bytes) -> Reply:
    plain = AESGCM(key).decrypt(packet[:12], packet[12:], b"gorgona-push-v1")
    reply = Reply.model_validate_json(plain)
    if not valid_push_endpoint(reply.endpoint):
        raise ValueError("Unknown provider")
    point = base64.urlsafe_b64decode(reply.keys.p256dh + "=")
    ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
    return reply


def qr_image(url: str) -> str | None:
    import cv2

    params = cv2.QRCodeEncoder.Params()
    params.version = 10  # Avoid OpenCV selecting a version with insufficient byte capacity.
    params.mode = cv2.QRCodeEncoder_MODE_BYTE
    image = cv2.QRCodeEncoder.create(params).encode(url)
    image = cv2.copyMakeBorder(image, 4, 4, 4, 4, cv2.BORDER_CONSTANT, value=(255,))
    image = cv2.resize(image, None, fx=6, fy=6, interpolation=cv2.INTER_NEAREST)
    if cv2.QRCodeDetector().detectAndDecode(image)[0] != url:
        return None
    ok, png = cv2.imencode(".png", image)
    if not ok:
        raise HTTPException(503, "QR generation failed")
    return base64.b64encode(png.tobytes()).decode("ascii")


def build_router(auth: DashboardAuth, notifier: Callable[[], WebPushNotifier]) -> APIRouter:
    lock = Lock()
    pending: Pending | None = None

    def local_owner(request: Request) -> None:
        auth.require_write(request)
        if not local_request(request) or not auth.is_owner(request):
            raise HTTPException(403, "Pair on the monitoring PC")

    router = APIRouter(prefix="/api/phone-pair", dependencies=[Depends(local_owner)])

    def current(ticket: str) -> Pending:
        nonlocal pending
        if pending and monotonic() >= pending.until:
            pending = None
        if not pending or not secrets.compare_digest(ticket, pending.ticket):
            raise HTTPException(410, "Pairing expired. Generate another QR code.")
        return pending

    @router.post("/start")
    def start(options: Options | None = None) -> dict[str, Any]:
        nonlocal pending
        public = notifier().vapid_public_key
        if not public:
            raise HTTPException(503, "Web Push unavailable")
        for _ in range(6):
            private = ec.generate_private_key(ec.SECP256R1()) if options and options.live else None
            key = (
                private.public_key().public_bytes(
                    serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
                )
                if private
                else secrets.token_bytes(32)
            )
            url = ORIGIN + "/#" + base64.urlsafe_b64encode(key).decode().rstrip("=") + "." + public
            url += f".{wall_ms() // 1000 + TTL}"
            qr = qr_image(url)
            if qr:
                break
        else:
            raise HTTPException(503, "Could not generate a readable QR code. Retry.")
        with lock:
            pending = Pending(
                secrets.token_hex(16), key, monotonic() + TTL, public, private=private
            )
            return {"ticket": pending.ticket, "url": url, "qr": qr, "seconds": TTL}

    @router.post("/cancel")
    def cancel(body: Ticket) -> dict[str, bool]:
        nonlocal pending
        with lock:
            current(body.ticket)
            pending = None
        return {"cancelled": True}

    @router.post("/poll")
    def poll(body: Ticket) -> dict[str, Any]:
        with lock:
            session = current(body.ticket)
            if session.reply:
                return {"code": session.reply.code}
        try:
            packet = fetch_packet(hashlib.sha256(session.key).hexdigest())
            if packet is None:
                return {"waiting": True}
            viewer = None
            if session.private:
                reply, viewer = open_live(packet, session)
            else:
                reply = open_packet(packet, session.key)
        except (InvalidTag, ValueError) as exc:
            raise HTTPException(422, "Invalid phone response. Start again.") from exc
        except (OSError, requests.RequestException) as exc:
            raise HTTPException(503, "Pairing service unreachable. Check Internet access.") from exc
        with lock:
            session = current(body.ticket)
            if not session.reply:
                session.reply = reply
                session.viewer = viewer
            return {"code": session.reply.code}

    @router.post("/confirm")
    def confirm(body: Confirmation) -> dict[str, str]:
        nonlocal pending
        with lock:
            session = current(body.ticket)
            reply = session.reply
            wp = notifier()
            if (
                not reply
                or body.live != (session.viewer is not None)
                or not secrets.compare_digest(body.code, reply.code)
                or session.public != wp.vapid_public_key
            ):
                raise HTTPException(409, "Pairing details changed")
            device = secrets.token_hex(16)
            try:
                saved = wp.add_subscription(
                    {
                        "endpoint": reply.endpoint,
                        "keys": reply.keys.model_dump(),
                        "phone_id": device,
                        **(
                            {
                                "viewer": session.viewer.hex(),
                                "room": hashlib.sha256(session.key).hexdigest(),
                            }
                            if session.viewer
                            else {}
                        ),
                        "paired_at": wall_ms(),
                    }
                )
            except (OSError, ValueError) as exc:
                raise HTTPException(503, "Phone could not be saved") from exc
            if not saved:
                raise HTTPException(409, "Subscription limit reached or Web Push is off")
            pending = None
        wp.report_health()
        return {"device": device}

    @router.post("/devices")
    def devices() -> dict[str, Any]:
        return {"devices": notifier().paired_phones()}

    @router.post("/history")
    def history(body: HistoryAccess) -> dict[str, bool]:
        try:
            if not notifier().set_phone_history(body.device, body.enabled):
                raise HTTPException(404, "Live phone not found")
        except OSError as exc:
            raise HTTPException(503, "Could not save phone permissions") from exc
        return {"history": body.enabled}

    @router.post("/remove")
    def remove(body: Device) -> dict[str, bool]:
        wp = notifier()
        if not wp.remove_phone(body.device):
            raise HTTPException(404, "Unknown phone")
        wp.report_health()
        return {"removed": True}

    @router.post("/test")
    def test_delivery(body: Device) -> dict[str, bool]:
        wp = notifier()
        target = wp.phone_target(body.device)
        if not target:
            raise HTTPException(404, "Unknown phone")
        event = Event("system", "GORGONA", EventType.SYSTEM_NOTICE, Severity.INFO, wall_ms())
        payload = AlertPayload(event, None, "GORGONA", "Test notification / Тестовое уведомление")
        try:
            accepted = wp.send_to(payload, target)
        except Exception as exc:
            raise HTTPException(502, "Delivery not confirmed. Check Internet and retry.") from exc
        if not accepted:
            raise HTTPException(410, "Subscription expired. Pair the phone again.")
        return {"accepted": True}

    return router
