"""The owner's phone away from home: an owner code, and a short list of what it may change.

Visitors through the internet still only watch. The owner's own phone - paired with a code made
at the computer itself - may also correct the detector, change alerts and cut off a lost phone.
Cameras, new codes and the Wi-Fi firewall stay at home for everyone.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from gorgona.api.auth import DashboardAuth
from gorgona.api.hub import EventHub
from gorgona.api.server import create_app
from gorgona.api.state import ApiState
from gorgona.core.types import BBox, Event, EventType, Severity
from gorgona.service.remote import RemoteBoundary
from tests.test_api import TOKEN_ENV, _request

OWNER_TOKEN = {"x-gorgona-token": "s3cret", "authorization": "Bearer s3cret"}


# -- owner codes -------------------------------------------------------------------------------
def _login(auth: DashboardAuth, secret: str) -> dict[str, Any]:
    from starlette.requests import Request
    from starlette.responses import Response

    request = Request({"type": "http", "method": "POST", "path": "/api/session",
                       "scheme": "https", "query_string": b"", "server": ("gorgona", 443),
                       "client": ("198.51.100.7", 5000), "headers": [(b"host", b"gorgona")]})
    return auth.login(request, Response(), secret)


def test_an_owner_code_signs_in_with_the_owners_rights(tmp_path: Path) -> None:
    auth = DashboardAuth("admin-token", tmp_path)
    _, visitor = auth.create_guest_token("Grandma")
    _, mine = auth.create_guest_token("My phone", owner=True)
    assert _login(auth, visitor)["owner"] is False
    signed = _login(auth, mine)
    assert signed["owner"] is True
    assert signed["guest"] is True, "a device code: the phone may keep it"
    listed = {d["name"]: d["owner"] for d in auth.list_guest_tokens()}
    assert listed == {"Grandma": False, "My phone": True}


def test_revoking_an_owner_code_ends_its_sessions(tmp_path: Path) -> None:
    auth = DashboardAuth("admin-token", tmp_path)
    token_id, mine = auth.create_guest_token("My phone", owner=True)
    _login(auth, mine)
    assert any(s.is_admin and s.guest_id == token_id for s in auth.sessions.values())
    auth.revoke_guest_token(token_id)
    assert not any(s.guest_id == token_id for s in auth.sessions.values())


def test_codes_from_before_owner_codes_stay_visitors(tmp_path: Path) -> None:
    """guest_tokens.json written by an older build has no owner field: those stay view-only."""
    import json

    from gorgona.api.auth import _digest

    (tmp_path / "guest_tokens.json").write_text(json.dumps([{
        "token_id": "abcd1234", "name": "Old phone", "digest": _digest("old-secret"),
        "created": 1.0, "expires": 0, "last_seen": None}]), encoding="utf-8")
    auth = DashboardAuth("admin-token", tmp_path)
    assert _login(auth, "old-secret")["owner"] is False


# -- through the API and the boundary -----------------------------------------------------------
@pytest.fixture
def api(app_config, data_paths, store, monkeypatch: pytest.MonkeyPatch  # type: ignore[no-untyped-def]
        ) -> tuple[Any, ApiState]:
    monkeypatch.setenv(TOKEN_ENV, "s3cret")
    state = ApiState(config=app_config, paths=data_paths, store=store, hub=EventHub())
    return create_app(state), state


async def _session(app: Any, secret: str) -> dict[str, str]:
    """Sign in like a phone through the internet; the headers it would then send."""
    r = await _request(RemoteBoundary(app), "/api/session", method="POST",
                       payload={"token": secret}, scheme="https")
    assert r.status_code == 200, r.text
    cookie = r.headers["set-cookie"].split(";", 1)[0]
    return {"cookie": cookie, "x-gorgona-token": r.json()["csrf"]}


def _owner_check(state: ApiState):  # type: ignore[no-untyped-def]
    from starlette.requests import Request

    return lambda scope: bool(state.auth and state.auth.is_owner(Request(scope)))


async def test_an_owner_code_cannot_be_made_away_from_the_computer(api: Any) -> None:
    app, _ = api
    r = await _request(app, "/api/network/token", method="POST", headers=OWNER_TOKEN,
                       payload={"name": "My phone", "owner": True})
    assert r.status_code == 403, "the test client is not loopback by name: like a LAN phone"


async def test_an_owner_code_made_at_the_computer(api: Any,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    from gorgona.api import auth as auth_module

    monkeypatch.setattr(auth_module, "local_request", lambda request: True)
    app, _ = api
    r = await _request(app, "/api/network/token", method="POST", headers=OWNER_TOKEN,
                       payload={"name": "My phone", "owner": True})
    assert r.status_code == 200 and r.json()["owner"] is True


def _stored_car(state: ApiState) -> str:
    ev = Event(camera_id="cam1", camera_name="Cam One", type=EventType.VEHICLE_DETECTED,
               severity=Severity.WARNING, started_wall_ms=1, object_class="car",
               bbox=BBox(10, 10, 50, 50), metadata={"frame_size": [100, 100]})
    state.store.insert(ev, created_wall_ms=1)
    return ev.event_id


async def test_through_the_internet_a_visitor_watches_and_the_owner_corrects(api: Any) -> None:
    app, state = api
    event_id = _stored_car(state)
    _, visitor = state.auth.create_guest_token("Grandma")  # type: ignore[union-attr]
    _, mine = state.auth.create_guest_token("My phone", owner=True)  # type: ignore[union-attr]
    remote = RemoteBoundary(app, _owner_check(state))

    as_visitor = await _session(app, visitor)
    r = await _request(remote, f"/api/events/{event_id}/false-alarm", method="POST",
                       headers=as_visitor, payload={}, scheme="https")
    assert r.status_code == 403

    as_owner = await _session(app, mine)
    r = await _request(remote, f"/api/events/{event_id}/false-alarm", method="POST",
                       headers=as_owner, payload={}, scheme="https")
    assert r.status_code == 200, r.text
    r = await _request(remote, "/api/suppressions", headers=as_owner, scheme="https")
    assert r.status_code == 200 and len(r.json()["rules"]) == 1


@pytest.mark.parametrize(("method", "path"), [
    ("POST", "/api/cameras"),
    ("DELETE", "/api/cameras/cam1"),
    ("POST", "/api/cameras/test"),
    ("POST", "/api/network"),
    ("POST", "/api/network/token"),
])
async def test_what_stays_at_home_stays_at_home_even_for_the_owner(
    api: Any, method: str, path: str
) -> None:
    app, state = api
    _, mine = state.auth.create_guest_token("My phone", owner=True)  # type: ignore[union-attr]
    remote = RemoteBoundary(app, _owner_check(state))
    as_owner = await _session(app, mine)
    r = await _request(remote, path, method=method, headers=as_owner, payload={}, scheme="https")
    assert r.status_code == 403


async def test_the_dashboard_is_told_who_is_looking(api: Any) -> None:
    app, state = api
    _, visitor = state.auth.create_guest_token("Grandma")  # type: ignore[union-attr]
    _, mine = state.auth.create_guest_token("My phone", owner=True)  # type: ignore[union-attr]
    remote = RemoteBoundary(app, _owner_check(state))
    for secret, owner in ((visitor, False), (mine, True)):
        headers = await _session(app, secret)
        body = (await _request(remote, "/api/network", headers=headers, scheme="https")).json()
        assert (body["via_internet"], body["owner"], body["view_only"]) == (True, owner, not owner)


async def test_an_oversized_login_is_still_refused(api: Any) -> None:
    app, state = api
    remote = RemoteBoundary(app, _owner_check(state))
    r = await _request(remote, "/api/session", method="POST", payload={"token": "x" * 5000})
    assert r.status_code == 413


# -- push health ---------------------------------------------------------------------------------
def test_no_phone_subscribed_is_a_warning_not_ok(tmp_path: Path) -> None:
    from gorgona.alerting.webpush import WebPushNotifier
    from gorgona.obs.health import HEALTH

    push = WebPushNotifier(str(tmp_path))
    push.report_health()
    line = next(c for c in HEALTH.snapshot()["components"] if c["name"] == "alert:webpush")
    assert line["status"] == "degraded" and "no phone" in line["detail"]
    import base64
    import secrets

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    phone = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    assert push.add_subscription({
        "endpoint": "https://fcm.googleapis.com/fcm/send/abc",
        "keys": {"p256dh": base64.urlsafe_b64encode(phone).decode().rstrip("="),
                 "auth": secrets.token_urlsafe(16)},
    })
    push.report_health()
    line = next(c for c in HEALTH.snapshot()["components"] if c["name"] == "alert:webpush")
    assert line["status"] == "ok" and line["detail"] == "1 phone(s) subscribed"
