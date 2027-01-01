"""Offline and wire-format coverage of push-only phone onboarding."""

import base64
import hashlib
import json
import time

import cv2
import numpy as np
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from gorgona.api import phone_pair as pairing
from tests.test_api import _request

pytest_plugins = ("tests.test_api",)

PATH = "/api/phone-pair/"
HEADERS = {"host": "127.0.0.1", "origin": "http://127.0.0.1"}


async def session(app):
    r = await _request(app, "/api/session", headers=HEADERS)
    return {
        **HEADERS,
        "cookie": r.headers["set-cookie"].split(";")[0],
        "x-gorgona-token": r.json()["csrf"],
    }


async def test_local_only(app):
    headers = await session(app)
    for h in (
        HEADERS,
        {**headers, "origin": "https://invalid.example"},
        {**headers, "host": "192.168.1.3", "origin": "http://192.168.1.3"},
    ):
        result = await _request(app, PATH + "start", headers=h, method="POST")
        assert result.status_code in (401, 403)
        result = await _request(
            app, PATH + "history", headers=h, method="POST",
            payload={"device": "a" * 32, "enabled": True},
        )
        assert result.status_code in (401, 403)


async def test_pair_confirm_test_and_revoke(app, api_state, monkeypatch):
    headers = await session(app)

    async def call(method, **body):
        return await _request(app, PATH + method, headers=headers, method="POST", payload=body)

    r = await call("start")
    assert r.status_code == 200, r.text
    link = r.json()["url"]
    png = base64.b64decode(r.json()["qr"])
    assert (
        cv2.QRCodeDetector().detectAndDecode(cv2.imdecode(np.frombuffer(png, np.uint8), 0))[0]
        == link
    )
    secret, public, expiry = link.split("#")[1].split(".")
    assert 0 < int(expiry) - time.time() <= 300
    assert public == api_state.webpush.vapid_public_key
    key = base64.urlsafe_b64decode(secret + "=")
    ticket = r.json()["ticket"]
    assert (await call("confirm", ticket=ticket, code="123456")).status_code == 409
    endpoint = "https://fcm.googleapis.com/push/example"
    data = {"code": "123456", "endpoint": endpoint, "keys": {"p256dh": public, "auth": "A" * 22}}
    box = AESGCM(key)
    body = b"B" * 12 + box.encrypt(b"B" * 12, json.dumps(data).encode(), b"gorgona-push-v1")
    monkeypatch.setattr(pairing, "fetch_packet", lambda room: None)
    assert (await call("poll", ticket=ticket)).json() == {"waiting": True}

    def receive(room):
        assert room == hashlib.sha256(key).hexdigest()
        return body

    monkeypatch.setattr(pairing, "fetch_packet", receive)
    assert (await call("poll", ticket=ticket)).json() == {"code": "123456"}
    assert not api_state.webpush.enabled()
    assert (await call("confirm", ticket=ticket, code="111111")).status_code == 409
    assert not api_state.webpush.enabled()
    assert (await call("confirm", ticket=ticket, code="123456")).status_code == 200
    assert (await call("confirm", ticket=ticket, code="123456")).status_code == 410
    listed = await call("devices")
    assert endpoint not in listed.text and len(listed.json()["devices"]) == 1
    device = listed.json()["devices"][0]["id"]
    assert (await call("history", device=device, enabled=True)).status_code == 404
    assert not api_state.webpush.live_grants()
    assert api_state.auth.list_guest_tokens() == []
    sent = []
    monkeypatch.setattr(
        api_state.webpush, "send_to", lambda msg, target: sent.append(target) or True
    )
    assert (await call("test", device=device)).json() == {"accepted": True}
    assert sent == api_state.webpush.delivery_targets()
    assert (await call("remove", device=device)).status_code == 200
    assert not api_state.webpush.enabled()
    assert (await call("test", device=device)).status_code == 404
    assert api_state.webpush.add_subscription(
        {"endpoint": endpoint, "phone_id": "f" * 32, "keys": data["keys"]}
    )
    assert sent[0] not in api_state.webpush.delivery_targets()


async def test_cancel_expiry_and_tamper(app, monkeypatch):
    headers = await session(app)

    async def call(method, **body):
        return await _request(app, PATH + method, headers=headers, method="POST", payload=body)

    first = (await call("start")).json()["ticket"]
    assert (await call("cancel", ticket=first)).status_code == 200
    assert (await call("poll", ticket=first)).status_code == 410
    new = (await call("start")).json()["ticket"]
    monkeypatch.setattr(pairing, "fetch_packet", lambda room: b"x" * 80)
    assert (await call("poll", ticket=new)).status_code == 422
    later = time.monotonic() + 360
    monkeypatch.setattr(pairing, "monotonic", lambda: later)
    assert (await call("poll", ticket=new)).status_code == 410
    assert (await call("devices")).json() == {"devices": []}
