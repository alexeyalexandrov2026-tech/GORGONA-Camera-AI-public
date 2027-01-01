"""Live access requires new, locally approved QR pairing."""

import base64
import hashlib
import json
from types import SimpleNamespace

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from gorgona.api import phone_pair
from tests.test_api import _request
from tests.test_phone_pair import PATH, session

pytest_plugins = ("tests.test_api",)


async def test_private_live_grant(app, api_state, monkeypatch):
    headers = await session(app)

    async def call(name, **body):
        return await _request(app, PATH + name, headers=headers, method="POST", payload=body)

    start = (await call("start", live=True)).json()
    public, vapid, _ = start["url"].split("#")[1].split(".")
    assert len(public) == 87
    pc = base64.urlsafe_b64decode(public + "=")
    private = ec.generate_private_key(ec.SECP256R1())
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    phone = private.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    shared = private.exchange(
        ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), pc)
    )
    material = HKDF(hashes.SHA256(), 68, pc + phone, b"gorgona-live-v1").derive(shared)
    code = f"{int.from_bytes(material[64:], 'big') % 1000000:06}"
    payload = json.dumps(
        {
            "code": code,
            "endpoint": "https://fcm.googleapis.com/qa",
            "keys": {"p256dh": vapid, "auth": "A" * 22},
        }
    ).encode()
    iv = b"q" * 12
    packet = phone + iv + AESGCM(material[:32]).encrypt(iv, payload, b"gorgona-push-v1")

    def fetch(room):
        assert room == hashlib.sha256(pc).hexdigest()
        return packet

    monkeypatch.setattr(phone_pair, "fetch_packet", fetch)
    ticket = start["ticket"]
    assert (await call("poll", ticket=ticket)).json() == {"code": code}
    assert (await call("confirm", ticket=ticket, code=code)).status_code == 409
    assert not api_state.webpush.live_grants()
    resp = await call("confirm", ticket=ticket, code=code, live=True)
    device = resp.json()["device"]
    assert api_state.webpush.live_grants() == {
        device: (material[32:64], hashlib.sha256(pc).hexdigest(), False)
    }
    listed = await call("devices")
    assert listed.json()["devices"][0]["live"]
    assert material[32:64].hex() not in listed.text
    assert not listed.json()["devices"][0]["history"]
    assert (await call("history", device=device, enabled="yes")).status_code == 422
    assert (await call("history", device=device, enabled=True)).status_code == 200
    assert api_state.webpush.live_grants()[device].history
    assert (await call("history", device=device, enabled=False)).status_code == 200
    assert not api_state.webpush.live_grants()[device].history
    assert (await call("remove", device=device)).status_code == 200
    assert not api_state.webpush.live_grants()


def test_local_phone_history_is_scoped_and_paged(api_state):
    from gorgona.api.phone_history import CHUNK, PAGE, PhoneHistory
    from gorgona.core.types import Severity
    from tests.test_api import add_event

    api_state.pipelines["cam1"] = SimpleNamespace()
    archive = PhoneHistory(api_state, True)
    for i in range(PAGE):
        add_event(api_state.store, severity=Severity.INFO, started_wall_ms=i + 100)
    add_event(api_state.store, camera_id="other")
    ev = add_event(api_state.store)
    path = api_state.paths.event_dir(ev.event_id, ev.started_wall_ms) / "clip.mp4"
    path.write_bytes(b"x" * CHUNK + b"end")
    api_state.store.update_paths(ev.event_id, clip=str(path))
    req = f"@1/clip/{ev.event_id}/"
    for query in ("@1/status", "@1/events/0", req+"0"):
        assert b"locked" in PhoneHistory(api_state, False).read(query)
    first = json.loads(archive.read("@1/events/0")[1:])
    assert first["more"] and len(first["items"]) == PAGE
    assert first == json.loads(archive.read("@1/events/0/cam1")[1:])
    assert not json.loads(archive.read("@1/events/0/other")[1:])["items"]
    assert b"invalid" in archive.read("@1/events/0/../cam1")
    assert len(json.loads(archive.read(f"@1/events/{PAGE}")[1:])["items"]) == 1
    for section in ("clips", "alerts"):
        data = archive.read(f"@1/{section}/0")
        assert b"metadata" not in data and b"clip_path" not in data
        assert [r["event_id"] for r in json.loads(data[1:])["items"]] == [ev.event_id]
    assert b"invalid" in archive.read(req+"1")
    assert archive.read(req+"0")[5:] == b"x"*CHUNK
    assert archive.read(req+str(CHUNK))[5:] == b"end"
    assert b"invalid" in archive.read(req+str(CHUNK))
    assert archive.read(req+"0")[5:] == b"x"*CHUNK
    path.write_bytes(b"x" * CHUNK + b"changed")
    assert b"invalid" in archive.read(req+str(CHUNK))
    with path.open("wb") as file:
        file.truncate(64 * 1024 * 1024 + 1)
    assert b"large" in archive.read(req+"0")
    assert b"invalid" in archive.read("@1/clip/../0")
    other = api_state.paths.data_dir / "clip.mp4"
    other.write_bytes(b"private")
    api_state.store.update_paths(ev.event_id, clip=str(other))
    assert b"unavailable" in archive.read(req+"0")
    api_state.pipelines.clear()
    assert not json.loads(archive.read("@1/events/0")[1:])["items"]


def test_encoded_frame_expiry_even_when_camera_is_alive(monkeypatch):
    from threading import Lock

    from gorgona.pipeline import engine

    camera = SimpleNamespace(_latest_lock=Lock(), _latest_jpeg=b"alive", _jpeg_at=20)
    monkeypatch.setattr(engine, "monotonic", lambda: 21)
    assert engine.CameraPipeline.fresh_jpeg(camera, 5) == b"alive"
    monkeypatch.setattr(engine, "monotonic", lambda: 26)
    assert engine.CameraPipeline.fresh_jpeg(camera, 5) is None


def test_live_only_current_frames_and_one_use_challenges():
    from gorgona.api.phone_live import Stream

    key = b"k" * 32
    pipe = SimpleNamespace(
        status=SimpleNamespace(name="Gate", last_frame_age=0),
        fresh_jpeg=lambda age: b"jpeg" if pipe.status.last_frame_age < age else None,
    )
    stream = Stream(key, {"gate": pipe})
    challenge = stream.challenge
    iv = b"v" * 12
    packet = iv + AESGCM(key).encrypt(iv, b"gate", b"ask" + challenge)
    with pytest.raises(InvalidTag):
        stream.answer(packet[:-1] + bytes([packet[-1] ^ 1]))
    out = stream.answer(packet)
    assert (
        AESGCM(key).decrypt(out[:12], out[12:], b"show" + challenge + iv)
        == stream.challenge + b"Fjpeg"
    )
    with pytest.raises(InvalidTag):
        stream.answer(packet)
    pipe.status.last_frame_age = 30
    challenge = stream.challenge
    iv = b"w" * 12
    out = stream.answer(iv + AESGCM(key).encrypt(iv, b"gate", b"ask" + challenge))
    assert (
        AESGCM(key).decrypt(out[:12], out[12:], b"show" + challenge + iv) == stream.challenge + b"W"
    )
