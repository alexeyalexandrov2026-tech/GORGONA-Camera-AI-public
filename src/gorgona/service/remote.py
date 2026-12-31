"""Direct HTTPS phone access: local video never traverses a relay provider."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import re
import socket
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import uvicorn
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..config.schema import RemoteConfig
from ..obs.health import HEALTH, Status
from ..obs.logging import get_logger
from .certificate import certificate_valid, obtain_certificate
from .router import Gateway

log = get_logger("SYSTEM", "gorgona.remote")
LABEL = "GORGONA encrypted phone access"
_DECISION = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


# What the owner's own phone may also do through the internet: correct the detector, change how
# alerts are sent, cut off a lost phone, look at the system. Cameras (their probes reach into the
# home network), new codes and the Wi-Fi firewall stay at home. The routes check the owner's
# rights and the CSRF token again; this list only decides what can reach them at all.
_OWNER_ROUTES: dict[str, re.Pattern[str]] = {
    "GET": re.compile(
        r"^/api/(suppressions|alerts|network/tokens|system|security|security/briefing|"
        r"corrections/pending|events/[A-Za-z0-9]{8,64}/decisions|"
        rf"decisions/{_DECISION}/corrections|"
        rf"corrections/{_DECISION}/reviews)$"),
    # Marking a false alarm; "away" on leaving the house, set from wherever the owner is; and a
    # report of the last hours on demand.
    "POST": re.compile(
        r"^/api/(events/[A-Za-z0-9]{8,64}/(false-alarm|feedback)|security/mode|"
        rf"security/briefing|decisions/{_DECISION}/corrections|"
        rf"corrections/{_DECISION}/reviews)$"),
    "PATCH": re.compile(r"^/api/(alerts|security)$"),
    "DELETE": re.compile(r"^/api/(suppressions|network/tokens)/[A-Za-z0-9]{4,64}$"),
}
# Anyone on the internet can post a login, so that body stays small; the owner's settings are
# a little larger.
_VIEWER_BODY = 4096
_OWNER_BODY = 16 * 1024


class RemoteBoundary:
    """Public listener permits viewing; the owner's phone also a short list of corrections.

    Camera, network and pairing administration never pass, whoever asks.
    """

    def __init__(self, app: ASGIApp, is_owner: Callable[[Scope], bool] | None = None) -> None:
        self.app = app
        self._is_owner = is_owner or (lambda scope: False)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return
        scope = dict(scope, gorgona_remote=True)
        path = scope["path"]
        # Push pairing has to work from outside: a service worker needs a secure origin,
        # and this HTTPS listener is the only one. The three routes are self-scoped -
        # they register or drop the calling phone and nothing else.
        push_routes = {"/api/push/vapid-key", "/api/push/subscribe", "/api/push/unsubscribe"}
        allowed = (path in {"/", "/sw.js", "/manifest.webmanifest", "/api/session",
                            "/api/status", "/api/events", "/api/network", "/api/overlay"}
                   or path in push_routes
                   or path == "/api/source"
                   or path.startswith(("/static/", "/api/events/", "/api/snapshot/",
                                       "/api/live/")))
        # SSE belongs to the local event loop. Public clients poll persisted events instead.
        allowed = allowed and path != "/api/events/stream"
        method = scope["method"]
        writable = {"/api/session", "/api/push/subscribe", "/api/push/unsubscribe"}
        owner_read = method == "GET" and bool(_OWNER_ROUTES["GET"].fullmatch(path))
        viewer_ok = (allowed and not owner_read
                     and (method == "GET" or (method == "POST" and path in writable)))
        limit = _VIEWER_BODY
        if not viewer_ok:
            owner_route = _OWNER_ROUTES.get(method)
            if not (owner_route and owner_route.match(path) and self._is_owner(scope)):
                await self.error(send, 403, "Remote access permits viewing only")
                return
            limit = _OWNER_BODY
        if method in ("POST", "PATCH", "DELETE"):
            data = bytearray()
            try:
                async with asyncio.timeout(5):
                    while True:
                        message = await receive()
                        if message["type"] == "http.disconnect":
                            return
                        data.extend(message.get("body", b""))
                        if len(data) > limit:
                            await self.error(send, 413, "Request too large")
                            return
                        if not message.get("more_body"):
                            break
            except TimeoutError:
                await self.error(send, 408, "Request timed out")
                return
            delivered = False

            async def replay() -> Message:
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": bytes(data), "more_body": False}
                return await receive()

            await self.app(scope, replay, send)
        else:
            await self.app(scope, receive, send)

    @staticmethod
    async def error(send: Send, code: int, detail: str) -> None:
        await send({"type": "http.response.start", "status": code,
                    "headers": [(b"content-type", b"application/json"),
                                (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": json.dumps({"detail": detail}).encode()})


def lan_address(configured: str, gateway_url: str) -> str:
    """The address this PC uses to reach the router now.

    DHCP gives the PC another address when it pleases: after the Windows Update restart of
    23 September it came back as 192.0.2.16 instead of the configured 192.0.2.13, and the
    listener - bound to an address the PC no longer had - never started, so no phone could get
    in. The route to the router names the right one; the configured address is the fallback.
    """
    host = urlsplit(gateway_url).hostname or ""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect((host, 9))  # sends nothing: the system only chooses the route
            found = ipaddress.ip_address(probe.getsockname()[0])
    except (OSError, ValueError):
        return configured
    return str(found) if found.is_private and not found.is_loopback else configured


class RemoteAccess:
    def __init__(self, config: RemoteConfig, data_dir: Path, app: ASGIApp,
                 is_owner: Callable[[Scope], bool] | None = None) -> None:
        self.config = config
        self.directory = data_dir / "remote"
        self.app = RemoteBoundary(app, is_owner)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._server: uvicorn.Server | None = None
        self._server_thread: threading.Thread | None = None
        self._bound = ""  # the LAN address the listener runs on
        self.status: dict[str, Any] = {"enabled": config.enabled, "ready": False, "url": ""}
        HEALTH.register("remote:https", stale_after=360)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="remote-manager", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._stop_server()
        if self._thread:
            self._thread.join(timeout=10)

    def _stop_server(self) -> None:
        if self._server:
            self._server.should_exit = True
        if self._server_thread:
            self._server_thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                local = lan_address(self.config.local_address, self.config.gateway_description_url)
                if local != self.config.local_address and local != self._bound:
                    log.warning("this PC is now %s on the home network (configured %s); "
                                "remote access follows it", local, self.config.local_address)
                gateway = Gateway(self.config.gateway_description_url, local)
                address = gateway.external_ip()
                bundle = self.directory / "server.pem"
                renewed = not certificate_valid(bundle, address)
                if renewed:
                    self.status = {"enabled": True, "ready": False, "url": "",
                                   "detail": "Obtaining HTTPS certificate"}
                    HEALTH.set("remote:https", Status.DEGRADED, "obtaining certificate")
                    obtain_certificate(self.directory, gateway, address, self.config.challenge_port)
                if self._stop.is_set():
                    break
                alive = self._server_thread is not None and self._server_thread.is_alive()
                if renewed or local != self._bound or not alive:
                    self._stop_server()
                    self._server = uvicorn.Server(uvicorn.Config(
                        self.app, host=local, port=self.config.https_port,
                        ssl_certfile=str(bundle), log_level="warning", access_log=False,
                        proxy_headers=False, limit_concurrency=64, backlog=64,
                        timeout_graceful_shutdown=2,
                    ))
                    self._server_thread = threading.Thread(target=self._server.run,
                                                           name="remote-https", daemon=True)
                    self._server_thread.start()
                    for _ in range(100):
                        if self._server.started or self._stop.wait(0.05):
                            break
                    if not self._server.started:
                        raise RuntimeError(f"HTTPS listener did not start on {local}")
                    self._bound = local
                gateway.ensure_mapping(self.config.public_port, self.config.https_port, LABEL)
                url = f"https://{address}:{self.config.public_port}/"
                self.status = {"enabled": True, "ready": True, "url": url,
                               "detail": "HTTPS listening; verify with phone mobile data"}
                HEALTH.set("remote:https", Status.OK, "HTTPS ready; direct connection")
                (self.directory / "status.json").write_text(
                    json.dumps(self.status), encoding="utf-8"
                )
            except Exception as exc:
                log.error("Direct remote access unavailable: %s", exc)
                self.status = {"enabled": True, "ready": False, "url": "", "detail": str(exc)[:200]}
                HEALTH.set("remote:https", Status.DEGRADED, str(exc)[:160])
            self._stop.wait(300)
        self._stop_server()
        with contextlib.suppress(Exception):
            gateway = Gateway(self.config.gateway_description_url,
                              self._bound or self.config.local_address)
            gateway.remove_mapping(self.config.public_port, self.config.https_port, LABEL)
