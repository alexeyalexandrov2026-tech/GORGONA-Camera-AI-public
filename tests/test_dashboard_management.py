"""Management security and persistence, without touching the operator's real cameras.

The write API is the one part of the dashboard that can change what the system monitors, so
these tests are mostly about what must be *refused*: a request from a non-loopback peer, a write
without the CSRF token, a cross-origin write, a brute-forced remote login, a credential smuggled
into ``.env`` as a second line, and a password reaching the YAML file.
"""

import os
from types import SimpleNamespace

import pytest
import yaml
from fastapi import HTTPException, Response
from starlette.requests import Request

from gorgona.api.auth import DashboardAuth
from gorgona.config.loader import DEFAULT_YAML, load_config, load_dotenv
from gorgona.config.schema import AppConfig
from gorgona.config.writer import upsert_env
from gorgona.core.errors import ConfigError
from gorgona.service.control import CameraController


def request(host: str = "127.0.0.1:8765", peer: str = "127.0.0.1", **headers) -> Request:
    """A minimal ASGI request; header names use underscores for keyword convenience."""
    encoded = [(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()]
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/cameras",
            "scheme": "http",
            "query_string": b"",
            "server": ("127.0.0.1", 8765),
            "client": (peer, 1234),
            "headers": [(b"host", host.encode()), *encoded],
        }
    )


# --- session bootstrap ------------------------------------------------------------------
def test_local_session_requires_both_loopback_host_and_peer() -> None:
    """A page served to localhost is trusted; a spoofed Host header or a LAN peer is not."""
    auth = DashboardAuth("pairing-token")
    assert auth.bootstrap(request(), Response())["csrf"]

    for bad in (
        request(host="evil.example"),
        request(peer="192.168.1.3"),
        request(origin="https://evil.example"),
    ):
        with pytest.raises(HTTPException):
            auth.bootstrap(bad, Response())


def test_write_requires_csrf_and_rejects_cross_origin() -> None:
    """Loopback alone is no defence: any page the operator visits can POST to 127.0.0.1."""
    auth = DashboardAuth("pairing-token")
    response = Response()
    session = auth.bootstrap(request(), response)
    cookie = response.headers["set-cookie"].split(";")[0]

    auth.require_write(request(cookie=cookie, x_gorgona_token=session["csrf"]))

    with pytest.raises(HTTPException):  # cookie alone, no CSRF header
        auth.require_write(request(cookie=cookie))

    with pytest.raises(HTTPException):  # correct CSRF, but someone else's origin
        auth.require_write(
            request(
                cookie=cookie,
                x_gorgona_token=session["csrf"],
                origin="http://evil.example",
            )
        )


def test_remote_login_rate_limit_and_cookie_flags() -> None:
    auth = DashboardAuth("pairing-token")
    for _ in range(5):
        with pytest.raises(HTTPException) as error:
            auth.login(request(peer="192.168.1.3"), Response(), "wrong")
        assert error.value.status_code == 401

    with pytest.raises(HTTPException) as error:
        auth.login(request(peer="192.168.1.3"), Response(), "wrong")
    assert error.value.status_code == 429, "guessing must be throttled, not merely rejected"

    response = Response()
    auth.login(request(peer="192.168.1.4"), response, "pairing-token")
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie, "script must not be able to read the session cookie"
    assert "SameSite=strict" in cookie


# --- persistence ------------------------------------------------------------------------
def test_env_special_characters_round_trip_and_injection_rejected(tmp_path, monkeypatch) -> None:
    """A password may contain quotes, hashes and backslashes; it may not contain a newline."""
    monkeypatch.delenv("CAMERA_TEST_PASSWORD", raising=False)
    env = tmp_path / ".env"
    secret = 'test # "quoted" $HOME \\ backslash'

    upsert_env(env, {"CAMERA_TEST_PASSWORD": secret})
    monkeypatch.delenv("CAMERA_TEST_PASSWORD")
    load_dotenv(env)
    assert os.environ["CAMERA_TEST_PASSWORD"] == secret

    before = env.read_bytes()
    with pytest.raises(ConfigError):
        upsert_env(env, {"CAMERA_TEST_PASSWORD": "x\nINJECTED=true"})
    assert env.read_bytes() == before, "a rejected write must not touch the file"


def test_create_update_zone_delete_and_reload(tmp_path, monkeypatch) -> None:
    """The full lifecycle, ending in a real reload from disk."""
    for key in list(os.environ):
        if key.startswith("CAMERA_"):
            monkeypatch.delenv(key)

    (tmp_path / "config").mkdir()
    path = tmp_path / "config/gorgona.yaml"
    path.write_text(DEFAULT_YAML, encoding="utf-8")

    cfg = AppConfig(cameras=[])
    cfg.root = tmp_path
    sup = SimpleNamespace(_cfg=cfg, _pipelines={})
    sup.add_camera = lambda cam: cfg.cameras.append(cam)
    sup.remove_camera = lambda cid: setattr(
        cfg, "cameras", [c for c in cfg.cameras if c.id != cid]
    )

    def update(cam) -> None:
        sup.remove_camera(cam.id)
        sup.add_camera(cam)

    sup.update_camera = update
    ctl = CameraController(sup)

    ctl.create({"id": "test", "name": "Test", "host": "192.0.2.1"}, "test-user", "test-password")
    ctl.update(
        "test",
        {"zones": [{"name": "Ignore", "kind": "ignore", "polygon": [[0, 0], [1, 0], [1, 1]]}]},
    )

    loaded = load_config(root=tmp_path)
    assert len(loaded.cameras[0].zones[0].polygon) == 3
    assert loaded.cameras[0].password.get_secret_value() == "test-password"
    assert "test-password" not in path.read_text(encoding="utf-8"), "secret leaked into YAML"
    assert "test-password" not in str(ctl.list_cameras()), "secret leaked through the API"

    # An unknown host must not silently inherit another camera's credentials.
    assert ctl._resolve_credentials("", None, None, "192.0.2.2") == ("", "")

    from unittest.mock import patch

    with patch("gorgona.service.control._probe_channel") as probe:
        spec = {"id": "new_channel", "host": "192.0.2.1", "kind": "hd_vendor", "channel": 6}
        ctl.test(spec, None, None)
        assert probe.call_args.args[3:5] == ("test-user", "test-password")
        ctl.test({**spec, "control_port": 6011}, None, None)
        assert probe.call_args.args[3:5] == ("", "")
        ctl.test(spec, "different-account", None)
        assert probe.call_args.args[3:5] == ("different-account", "")

    before = path.read_bytes()
    with pytest.raises(ConfigError):
        ctl.update("test", {"channel": 32})  # one past the one-hot channel mask
    with pytest.raises(ConfigError, match="Re-enter"):
        ctl.update("test", {"control_port": 6011})
    assert path.read_bytes() == before, "a rejected edit must leave the file untouched"

    ctl.delete("test")
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["cameras"] == []
    assert load_config(root=tmp_path).cameras == []


def test_a_watched_zone_keeps_its_alerts_and_sensitivity_on_disk(tmp_path, monkeypatch) -> None:
    """What the zone dialog now sends - kind, who to report, sensitivity - survives a reload."""
    for key in list(os.environ):
        if key.startswith("CAMERA_"):
            monkeypatch.delenv(key)
    (tmp_path / "config").mkdir()
    (tmp_path / "config/gorgona.yaml").write_text(DEFAULT_YAML, encoding="utf-8")
    cfg = AppConfig(cameras=[])
    cfg.root = tmp_path
    sup = SimpleNamespace(_cfg=cfg, _pipelines={})
    sup.add_camera = lambda cam: cfg.cameras.append(cam)
    sup.remove_camera = lambda cid: setattr(cfg, "cameras",
                                            [c for c in cfg.cameras if c.id != cid])
    sup.update_camera = lambda cam: (sup.remove_camera(cam.id), sup.add_camera(cam))
    ctl = CameraController(sup)
    ctl.create({"id": "door", "name": "Door", "host": "192.0.2.1"}, "u", "p")

    ctl.update("door", {"zones": [{
        "name": "Porch", "kind": "include", "polygon": [[0, 0], [1, 0], [1, 1]],
        "person_alerts": True, "vehicle_alerts": False, "animal_alerts": False,
        "sensitivity": "high"}]})

    porch = load_config(root=tmp_path).cameras[0].zones[0]
    assert porch.kind == "include"
    assert (porch.person_alerts, porch.vehicle_alerts, porch.animal_alerts) == (True, False, False)
    assert porch.sensitivity == "high"
