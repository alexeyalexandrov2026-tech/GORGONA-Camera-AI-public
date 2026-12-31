"""The Cloudflare Tunnel origin: what a request through the tunnel may reach, and what never.

cloudflared runs on this PC and forwards the public hostname to a loopback-only listener. The
boundary accepts only that exact hostname from loopback, lets the dashboard page, sign-in, push
subscription, the event list and the owner's short list of controls through, and refuses video,
pictures, clips and all administration however the path is spelled.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from gorgona.config.schema import AppConfig, CameraConfig
from gorgona.config.tunnel import TunnelConfig
from gorgona.service.tunnel import TunnelAccess, TunnelBoundary, TunnelConnector

ORIGIN = "https://cam.example.org"
EVENT = "0123456789abcdef0123456789abcdef"


class Inner:
    """Stands in for the dashboard: records what reached it."""

    def __init__(self) -> None:
        self.scopes: list[dict[str, Any]] = []

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        self.scopes.append(scope)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


def _boundary(owner: bool = False) -> tuple[TunnelBoundary, Inner]:
    inner = Inner()
    config = TunnelConfig(enabled=True, public_origin=ORIGIN)
    return TunnelBoundary(inner, config, is_owner=lambda scope: owner), inner


async def _call(app: Any, path: str, *, method: str = "GET", host: str = "cam.example.org",
                client: str = "127.0.0.1", headers: list[tuple[bytes, bytes]] | None = None,
                raw_path: bytes | None = None, body: bytes = b"") -> int:
    status: dict[str, int] = {}
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            status["code"] = message["status"]

    scope = {"type": "http", "method": method, "path": path, "scheme": "http",
             "raw_path": raw_path if raw_path is not None else path.encode(),
             "query_string": b"", "client": (client, 50000), "server": ("127.0.0.1", 8766),
             "headers": [(b"host", host.encode()), *(headers or [])]}
    await asyncio.wait_for(app(scope, receive, send), 5)
    return status["code"]


async def test_the_page_and_the_event_list_pass_marked_as_the_tunnel() -> None:
    app, inner = _boundary()
    forged = [(b"x-forwarded-for", b"203.0.113.9"), (b"cf-connecting-ip", b"203.0.113.9"),
              (b"forwarded", b"for=203.0.113.9"), (b"origin", ORIGIN.encode())]
    for path in ("/", "/static/app.js", "/sw.js", "/api/events", f"/api/events/{EVENT}",
                 "/api/push/vapid-key", "/api/network"):
        assert await _call(app, path, headers=forged) == 200, path
    scope = inner.scopes[-1]
    assert scope["scheme"] == "https" and scope["server"] == ("cam.example.org", 443)
    assert scope["gorgona_remote"] is True and scope["gorgona_tunnel"] is True
    names = {name for name, _ in scope["headers"]}
    assert not names & {b"x-forwarded-for", b"cf-connecting-ip", b"forwarded"}


@pytest.mark.parametrize("path", [
    "/api/live/cam1", "/api/snapshot/cam1", f"/api/events/{EVENT}/evidence/clip",
    f"/api/events/{EVENT}/evidence/full", "/api/stream/cam1", "/api/cameras", "/api/config",
    "/api/events/stream", "/api/network/tokens", "/api/network/links", "/api/network/qr",
    "/api/network/remote-qr",
    "/api/overlay", "/static/../api/live/cam1", "/static/sub/app.js", "/docs",
])
async def test_video_pictures_and_administration_never_pass(path: str) -> None:
    app, inner = _boundary(owner=True)
    assert await _call(app, path) == 403
    assert inner.scopes == []


@pytest.mark.parametrize(("path", "raw"), [
    ("/api/live/cam1", b"/api/live%2Fcam1"),
    ("/api/events", b"/api/%65vents"),
    ("//api/events", b"//api/events"),
    ("/api/events/./x", b"/api/events/./x"),
])
async def test_odd_spellings_are_refused(path: str, raw: bytes) -> None:
    app, inner = _boundary(owner=True)
    assert await _call(app, path, raw_path=raw) == 403
    assert inner.scopes == []


async def test_only_the_named_host_from_this_pc() -> None:
    app, inner = _boundary()
    assert await _call(app, "/api/events", client="192.168.1.20") == 403
    assert await _call(app, "/api/events", host="evil.example.org") == 403
    assert await _call(app, "/api/events", headers=[(b"host", b"cam.example.org")]) == 403
    assert await _call(app, "/api/events",
                       headers=[(b"origin", b"https://evil.example.org")]) == 403
    assert inner.scopes == []


async def test_controls_are_the_owners_alone() -> None:
    body = json.dumps({"mode": "away"}).encode()
    visitor, seen = _boundary(owner=False)
    assert await _call(visitor, "/api/security/mode", method="POST", body=body) == 403
    assert seen.scopes == []
    owner, seen = _boundary(owner=True)
    assert await _call(owner, "/api/security/mode", method="POST", body=body) == 200
    assert await _call(owner, "/api/cameras", method="POST", body=b"{}") == 403
    assert await _call(owner, "/api/network/token", method="POST", body=b"{}") == 403
    assert await _call(owner, "/api/push/subscribe", method="POST", body=b"{}") == 200


async def test_decision_review_is_owner_only_and_media_stays_blocked() -> None:
    decision = "11111111-2222-4333-8444-555555555555"
    paths = [("/api/corrections/pending", "GET"),
             (f"/api/events/{EVENT}/decisions", "GET"),
             (f"/api/decisions/{decision}/corrections", "GET"),
             (f"/api/decisions/{decision}/corrections", "POST"),
             (f"/api/corrections/{decision}/reviews", "GET"),
             (f"/api/corrections/{decision}/reviews", "POST")]
    visitor, unseen = _boundary(owner=False)
    owner, seen = _boundary(owner=True)
    for path, method in paths:
        assert await _call(visitor, path, method=method) == 403
        assert await _call(owner, path, method=method, body=b"{}") == 200
    assert unseen.scopes == [] and len(seen.scopes) == len(paths)
    assert await _call(owner, "/api/corrections/pending", method="POST") == 403
    for path in (f"/api/events/{EVENT}/evidence/snapshot",
                 f"/api/decisions/{decision}/corrections/../evidence"):
        assert await _call(owner, path) == 403


async def test_direct_remote_pending_corrections_read_is_owner_only() -> None:
    from gorgona.service.remote import RemoteBoundary

    app = RemoteBoundary(Inner(), is_owner=lambda scope: True)
    visitor = RemoteBoundary(Inner(), is_owner=lambda scope: False)
    path = "/api/corrections/pending"
    assert await _call(app, path) == 200
    assert await _call(visitor, path) == 403
    assert await _call(app, path, method="POST") == 403
    assert await _call(app, path + "/extra") == 403


async def test_a_large_body_is_refused_before_the_dashboard() -> None:
    app, inner = _boundary(owner=True)
    assert await _call(app, "/api/session", method="POST", body=b"x" * 5000) == 413
    assert inner.scopes == []


async def test_websockets_are_closed() -> None:
    app, _ = _boundary()
    closed: list[int] = []

    async def send(message: dict[str, Any]) -> None:
        closed.append(message["code"])

    async def receive() -> dict[str, Any]:
        return {"type": "websocket.connect"}

    await app({"type": "websocket", "path": "/api/live/cam1", "headers": [],
               "client": ("127.0.0.1", 1)}, receive, send)
    assert closed == [1008]


async def test_the_route_check_answers_only_its_own_one_time_path() -> None:
    app, inner = _boundary()
    nonce = app.expect_probe()
    probe = f"/.well-known/gorgona-probe/{nonce}"
    assert await _call(app, probe) == 204
    assert await _call(app, probe) == 403, "used once"
    assert await _call(app, "/.well-known/gorgona-probe/" + "0" * 32) == 403
    assert inner.scopes == []


def test_the_route_is_verified_only_through_the_public_address(
        monkeypatch: pytest.MonkeyPatch) -> None:
    access = TunnelAccess(TunnelConfig(enabled=True, public_origin=ORIGIN), Inner(),
                          probe=lambda url, timeout: (0, ""))
    assert access.check_route() is False, "not listening yet"

    asked: list[str] = []
    boundary = access.app
    assert boundary is not None

    def through_cloudflare(url: str, timeout: float) -> tuple[int, str]:
        asked.append(url)
        path = url.removeprefix(ORIGIN)
        return asyncio.run(_call(boundary, path)), ""

    access._probe = through_cloudflare
    monkeypatch.setattr(TunnelAccess, "listening", property(lambda self: True))
    assert access.check_route() is True and asked[0].startswith(ORIGIN + "/.well-known/")
    assert access.status["public_route_verified"] is True
    assert access.status["route"] == "tunnel"
    access._probe = lambda url, timeout: (502, "")
    assert access.check_route() is False and "cloudflared" in access._probe_detail
    assert not access.status["ready"] and not access.status["route"]
    assert access.status["last_success_wall_ms"]
    access._probe = lambda url, timeout: (204, "relay")
    assert not access.check_route(), "a 204 without our listener is not a route"
    assert not access.status["ready"] and not boundary._probes


def test_the_route_check_names_the_way_it_came_back(monkeypatch: pytest.MonkeyPatch) -> None:
    access = TunnelAccess(TunnelConfig(enabled=True, public_origin=ORIGIN), Inner(),
                          probe=lambda url, timeout: (204, "relay"))
    monkeypatch.setattr(TunnelAccess, "listening", property(lambda self: True))

    def through_relay(url: str, timeout: float) -> tuple[int, str]:
        return asyncio.run(_call(access.app, url.removeprefix(ORIGIN))), "relay"

    access._probe = through_relay
    assert access.check_route() is True
    status = access.status
    assert status["route"] == "relay" and "443 relay" in status["detail"]
    access._probe = lambda url, timeout: (503, "none")
    assert access.check_route() is False
    assert "neither the tunnel nor the 443 relay" in access._probe_detail
    assert not access.status["ready"]
    assert access.status["last_check_ok"] is False


def test_the_tunnel_never_shares_the_dashboard_port() -> None:
    camera = CameraConfig(id="cam1", name="Cam", kind="synthetic")
    with pytest.raises(ValueError, match="port of its own"):
        AppConfig(cameras=[camera], tunnel=TunnelConfig(enabled=True, public_origin=ORIGIN,
                                                        listen_port=8765))
    AppConfig(cameras=[camera], tunnel=TunnelConfig(enabled=True, public_origin=ORIGIN))


@pytest.mark.parametrize("origin", [
    "http://cam.example.org", "https://cam.example.org/", "https://127.0.0.1",
    "https://cam.localhost", "https://user@cam.example.org", "https://CAM.example.org",
])
def test_the_public_origin_is_an_exact_https_hostname(origin: str) -> None:
    with pytest.raises(ValueError):
        TunnelConfig(enabled=True, public_origin=origin)


# -- cloudflared as a child of the monitor --------------------------------------------------------
def _connector_files(tmp_path: Path) -> tuple[Path, Path]:
    exe = tmp_path / "cloudflared.exe"
    exe.write_bytes(b"stand-in")
    config = tmp_path / "cloudflared.yml"
    config.write_text("tunnel: gorgona\ncredentials-file: creds.json\n", encoding="utf-8")
    return exe, config


def _runs(script: str) -> Any:
    """A popen that ignores cloudflared's command line and runs this Python snippet instead."""
    seen: list[list[str]] = []

    def popen(cmd: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        seen.append(cmd)
        return subprocess.Popen([sys.executable, "-c", script], **kwargs)

    popen.seen = seen  # type: ignore[attr-defined]
    return popen


def _until(check: Any, seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.02)
    return check()


def test_the_connector_runs_cloudflared_from_its_config_without_a_token(tmp_path: Path) -> None:
    exe, config = _connector_files(tmp_path)
    popen = _runs("import time; time.sleep(30)")
    connector = TunnelConnector(exe, config, tmp_path / "logs" / "cloudflared.log", popen=popen)
    connector.start()
    try:
        assert _until(lambda: connector.running)
        [cmd] = popen.seen
        assert cmd == [str(exe), "--no-autoupdate", "--config", str(config), "tunnel", "run"]
        assert not any("token" in part.lower() for part in cmd)
    finally:
        connector.stop()
    assert not connector.running and connector.restarts == 0
    assert (tmp_path / "logs" / "cloudflared.log").exists()


def test_a_connector_that_exits_is_started_again(tmp_path: Path) -> None:
    exe, config = _connector_files(tmp_path)
    popen = _runs("raise SystemExit(3)")
    connector = TunnelConnector(exe, config, tmp_path / "cloudflared.log", popen=popen,
                                backoff=(0.05,))
    connector.start()
    try:
        assert _until(lambda: connector.restarts >= 2)
        assert connector.last_exit == 3 and "exited (3)" in connector.problem
    finally:
        connector.stop()


def test_without_cloudflared_nothing_is_started_and_it_says_why(tmp_path: Path) -> None:
    exe, config = _connector_files(tmp_path)
    exe.unlink()
    popen = _runs("import time; time.sleep(30)")
    connector = TunnelConnector(exe, config, tmp_path / "cloudflared.log", popen=popen)
    connector.start()
    assert _until(lambda: connector.problem == "missing cloudflared.exe")
    started = time.monotonic()
    connector.stop()
    assert time.monotonic() - started < 2, "stop does not wait out the backoff"
    assert popen.seen == []


def test_the_tunnel_status_carries_the_connector(tmp_path: Path) -> None:
    exe, config = _connector_files(tmp_path)
    exe.unlink()
    connector = TunnelConnector(exe, config, tmp_path / "cloudflared.log")
    connector.problem = "missing cloudflared.exe"
    access = TunnelAccess(TunnelConfig(enabled=True, public_origin=ORIGIN), Inner(),
                          connector=connector)
    status = access.status
    assert status["connector"] == {"running": False, "restarts": 0, "last_exit": None,
                                   "problem": "missing cloudflared.exe"}
    assert "missing cloudflared.exe" in status["detail"]


def test_leftover_connectors_with_this_config_are_ended(tmp_path: Path, monkeypatch) -> None:
    import psutil

    from gorgona.service import tunnel as tunnel_module

    config = tmp_path / "cloudflared.yml"
    ended: list[str] = []

    class Fake:
        def __init__(self, name: str, cmdline: list[str]) -> None:
            self.info = {"name": name, "cmdline": cmdline}

        def terminate(self) -> None:
            ended.append(self.info["cmdline"][-1] if self.info["cmdline"] else self.info["name"])

    fakes = [
        Fake("cloudflared.exe", ["cloudflared.exe", "--config", str(config), "tunnel", "run"]),
        Fake("cloudflared.exe", ["cloudflared.exe", "--config", "C:\\other.yml", "tunnel", "run"]),
        Fake("python.exe", ["python.exe", "--config", str(config)]),
    ]
    monkeypatch.setattr(psutil, "process_iter", lambda attrs=None: iter(fakes))
    assert tunnel_module._stop_leftovers(config) == 1
    assert ended == ["run"]


def test_the_connector_cleans_up_once_and_ties_every_run_to_the_monitor(tmp_path: Path) -> None:
    exe, config = _connector_files(tmp_path)
    cleaned: list[Path] = []
    bound: list[int] = []
    popen = _runs("raise SystemExit(0)")
    connector = TunnelConnector(exe, config, tmp_path / "cloudflared.log", popen=popen,
                                backoff=(0.05,), leftovers=lambda c: cleaned.append(c) or 0,
                                bind=lambda proc: bound.append(proc.pid) or True)
    connector.start()
    try:
        assert _until(lambda: len(bound) >= 2)
    finally:
        connector.stop()
    assert cleaned == [config], "leftovers are looked for once, before the first start"


@pytest.mark.windows_only
def test_a_real_child_is_put_in_the_kill_on_close_job() -> None:
    import ctypes
    from ctypes import wintypes

    from gorgona.service import tunnel as tunnel_module

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert tunnel_module._bind_to_this_process(child) is True
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE,
                                            ctypes.POINTER(wintypes.BOOL)]
        inside = wintypes.BOOL()
        assert kernel32.IsProcessInJob(int(child._handle), tunnel_module._JOB,
                                       ctypes.byref(inside))
        assert inside.value, "the system ends it when the monitor ends"
    finally:
        child.kill()
        child.wait(5)
