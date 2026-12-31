"""Isolated, metadata-only origin for a named Cloudflare Tunnel, and optionally its connector.

The listener never carries camera media. cloudflared either runs on its own (a Windows service)
or, with tunnel.run_connector, as a child of the monitor (TunnelConnector). Local video, AI,
recording and the direct HTTPS listener stay independent of both.

What passes: the dashboard's page and scripts (so a phone can open it), sign-in, push
subscription, the event list and its details, and the owner's short list of controls. What
never passes: live video, snapshots, clips, camera and network administration.
"""

from __future__ import annotations

import ipaddress
import re
import secrets
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any
from urllib.parse import urlsplit

import uvicorn
from starlette.types import ASGIApp, Receive, Scope, Send

from ..config.tunnel import TunnelConfig
from ..core.clock import monotonic, wall_ms
from ..obs.health import HEALTH, Status
from ..obs.logging import get_logger
from .remote import RemoteBoundary

if TYPE_CHECKING:
    from .relay import RelayClient

log = get_logger("SYSTEM", "gorgona.tunnel")
_READ_PATHS = frozenset({
    # The page itself: without it a phone has nothing to open at the tunnel's address.
    "/", "/sw.js", "/manifest.webmanifest",
    "/api/session", "/api/status", "/api/network", "/api/events", "/api/events/search",
    "/api/suppressions", "/api/alerts", "/api/security", "/api/security/briefing",
    "/api/push/vapid-key", "/api/system", "/api/source",
})
_STATIC = re.compile(r"/static/[A-Za-z0-9_-]{1,64}\.(js|css|png|json)")
_EVENT = re.compile(r"/api/events/[A-Za-z0-9]{8,64}")
_DECISION = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_OWNER_READ = re.compile(
    r"/api/corrections/pending|/api/events/[A-Za-z0-9]{8,64}/decisions|"
    rf"/api/decisions/{_DECISION}/corrections|"
    rf"/api/corrections/{_DECISION}/reviews")
_CONTROL: dict[str, re.Pattern[str]] = {
    "POST": re.compile(r"/api/(session|push/(subscribe|unsubscribe)|security/(mode|briefing)|"
                       r"events/[A-Za-z0-9]{8,64}/(false-alarm|feedback)|"
                       rf"decisions/{_DECISION}/corrections|"
                       rf"corrections/{_DECISION}/reviews)"),
    "PATCH": re.compile(r"/api/(alerts|security)"),
    "DELETE": re.compile(r"/api/suppressions/[A-Za-z0-9]{4,64}"),
}
# The external check: this PC asks its own public address for a one-time path. Only an answer
# that came back through Cloudflare and cloudflared to this listener proves the route works.
_PROBE = re.compile(r"/\.well-known/gorgona-probe/([0-9a-f]{32})")
PROBE_EVERY_S = 60.0
PROBE_VALID_S = 180.0


class TunnelBoundary:
    """Only the configured HTTPS origin reaches the existing remote authorization layer."""

    def __init__(self, app: ASGIApp, config: TunnelConfig,
                 is_owner: Callable[[Scope], bool] | None = None) -> None:
        if not config.public_origin:
            raise ValueError("Tunnel boundary requires a public origin")
        self.app = RemoteBoundary(app, is_owner)
        self.origin = config.public_origin
        self.authority = urlsplit(self.origin).netloc.encode("ascii")
        self.hostname = urlsplit(self.origin).hostname
        self.port = urlsplit(self.origin).port or 443
        self._probes: set[str] = set()
        self._consumed: str | None = None
        self._probe_lock = threading.Lock()

    def expect_probe(self) -> str:
        nonce = secrets.token_hex(16)
        with self._probe_lock:
            self._consumed = None
            self._probes = {nonce}  # only the newest; an old one can never be replayed
        return nonce

    def finish_probe(self, nonce: str) -> bool:
        """Retire the challenge and verify that this listener handled it."""
        with self._probe_lock:
            self._probes.discard(nonce)
            if self._consumed != nonce:
                return False
            self._consumed = None
            return True

    def _take_probe(self, nonce: str) -> bool:
        with self._probe_lock:
            if nonce in self._probes:
                self._probes.discard(nonce)
                self._consumed = nonce
                return True
        return False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            return
        client = scope.get("client")
        try:
            loopback = bool(client and ipaddress.ip_address(client[0]).is_loopback)
        except ValueError:
            loopback = False
        headers = scope.get("headers", [])
        hosts = [value for name, value in headers if name.lower() == b"host"]
        origins = [value for name, value in headers if name.lower() == b"origin"]
        if not loopback or hosts != [self.authority]:
            await RemoteBoundary.error(send, 403, "Untrusted tunnel origin")
            return
        if origins and origins != [self.origin.encode("ascii")]:
            await RemoteBoundary.error(send, 403, "Cross-origin request rejected")
            return
        path = scope["path"]
        # Percent escapes, alternate separators and path normalization must never turn a
        # permitted metadata request into an evidence download in another routing layer.
        raw = scope.get("raw_path", path.encode("utf-8"))
        canonical = (raw == path.encode("utf-8") and "%" not in path
                     and "\\" not in path and "//" not in path
                     and not any(p in (".", "..") for p in path.split("/")))
        method = scope["method"]
        probe = _PROBE.fullmatch(path) if canonical and method == "GET" else None
        if probe and self._take_probe(probe.group(1)):
            await send({"type": "http.response.start", "status": 204,
                        "headers": [(b"cache-control", b"no-store")]})
            await send({"type": "http.response.body", "body": b""})
            return
        pattern = _CONTROL.get(method)
        permitted = (method == "GET" and (path in _READ_PATHS or _EVENT.fullmatch(path)
                                          or _STATIC.fullmatch(path)))
        permitted = bool(permitted or (pattern and pattern.fullmatch(path))
                         or (method == "GET" and _OWNER_READ.fullmatch(path)))
        if not canonical or not permitted:
            await RemoteBoundary.error(send, 403, "Tunnel permits metadata and controls only")
            return
        # cloudflared forwards the named hostname unchanged to this loopback-only listener.
        # HTTPS is configuration, never inferred from spoofable forwarding headers. Keeping
        # the remote marker prevents the local dashboard's automatic owner bootstrap; the
        # tunnel marker tells the page that video is not available on this address.
        trusted = dict(scope, scheme="https", server=(self.hostname, self.port),
                       gorgona_remote=True, gorgona_tunnel=True)
        trusted["headers"] = [(name, value) for name, value in headers
                              if not name.lower().startswith((b"x-forwarded-", b"cf-"))
                              and name.lower() != b"forwarded"]
        await self.app(trusted, receive, send)


# (url, timeout) -> (HTTP status, the relay Worker's x-gorgona-path header or "").
Probe = Callable[[str, float], tuple[int, str]]


def _probe_request(url: str, timeout: float) -> tuple[int, str]:
    import requests

    session = requests.Session()
    session.trust_env = False
    try:
        response = session.get(url, timeout=timeout, allow_redirects=False)
        return response.status_code, response.headers.get("x-gorgona-path", "")
    finally:
        session.close()


class TunnelAccess:
    """Serve a dedicated loopback origin and prove, from outside, that the route reaches it."""

    def __init__(self, config: TunnelConfig, app: ASGIApp,
                 is_owner: Callable[[Scope], bool] | None = None,
                 probe: Probe | None = None,
                 connector: TunnelConnector | None = None,
                 relay: RelayClient | None = None) -> None:
        self.config = config
        self.app = TunnelBoundary(app, config, is_owner) if config.enabled else None
        self._probe = probe or _probe_request
        self.connector = connector
        # The way in over port 443 (service/relay.py): it answers through this same listener.
        self.relay = relay
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._monitor_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._failed = False
        self._verified_at: float | None = None
        self._last_success_wall_ms: int | None = None
        self._last_check_ok: bool | None = None
        self._route = ""  # which way the last good check came back: "tunnel" or "relay"
        self._probe_detail = "public route not checked yet"

    @property
    def listening(self) -> bool:
        return bool(self._server and self._server.started and self._thread
                    and self._thread.is_alive() and not self._stop.is_set())

    @property
    def verified(self) -> bool:
        return (self._last_check_ok is True and self._verified_at is not None
                and monotonic() - self._verified_at < PROBE_VALID_S)

    @property
    def status(self) -> dict[str, Any]:
        listening = self.listening
        verified = listening and self.verified
        detail = "Disabled"
        if self.config.enabled:
            relayed = verified and self._route == "relay"
            detail = ("Public route verified through the 443 relay; the tunnel is not connected"
                      if relayed else "Public route verified" if verified else
                      f"Listener ready; {self._probe_detail}" if listening else
                      "Listener unavailable" if self._failed else "Listener not running")
        if self.connector is not None and not verified and self.connector.problem:
            detail += f"; {self.connector.problem}"
        return {"enabled": self.config.enabled, "listener_ready": listening,
                "ready": verified, "public_route_verified": verified,
                "route": self._route if verified else "",
                "last_check_ok": self._last_check_ok,
                "last_success_wall_ms": self._last_success_wall_ms,
                "url": self.config.public_origin if self.config.enabled else "",
                "media_enabled": False, "detail": detail,
                "connector": self.connector.status if self.connector is not None else None,
                "relay": self.relay.status if self.relay is not None else None}

    def start(self) -> None:
        if not self.config.enabled or (self._thread and self._thread.is_alive()):
            return
        assert self.app is not None
        self._stop.clear()
        self._failed = False
        self._server = uvicorn.Server(uvicorn.Config(
            self.app, host="127.0.0.1", port=self.config.listen_port,
            proxy_headers=False, access_log=False, log_level="warning",
            limit_concurrency=32, backlog=32, timeout_graceful_shutdown=2,
        ))
        HEALTH.register("cloud:tunnel", stale_after=PROBE_EVERY_S * 3)
        self._thread = threading.Thread(target=self._serve, name="tunnel-http", daemon=True)
        self._thread.start()
        self._monitor_thread = threading.Thread(target=self._monitor,
                                                name="tunnel-health", daemon=True)
        self._monitor_thread.start()
        if self.connector is not None:
            self.connector.start()
        if self.relay is not None:
            self.relay.start()

    def _serve(self) -> None:
        assert self._server is not None
        try:
            self._server.run()
        except (Exception, SystemExit):
            self._failed = True
            log.error("Tunnel control listener failed; local monitoring continues")
        finally:
            if not self._stop.is_set():
                self._failed = True

    def check_route(self) -> bool:
        """Ask the public address for a one-time path; True if it came back to this listener."""
        if self.app is None or not self.listening:
            self._last_check_ok = False
            return False
        nonce = self.app.expect_probe()
        url = f"{self.config.public_origin}/.well-known/gorgona-probe/{nonce}"
        try:
            code, via = self._probe(url, 10.0)
        except Exception as exc:  # DNS, TLS, timeout: the route does not work right now
            self.app.finish_probe(nonce)
            self._last_check_ok = False
            self._probe_detail = f"public route unreachable ({type(exc).__name__})"
            return False
        handled = self.app.finish_probe(nonce)
        if code == 204 and handled:
            self._verified_at = monotonic()
            self._last_success_wall_ms = wall_ms()
            self._route = "relay" if via == "relay" else "tunnel"
            self._probe_detail = "public route verified"
            self._last_check_ok = True
            return True
        self._last_check_ok = False
        if via == "none":  # the relay Worker answered: neither way reaches this PC
            self._probe_detail = (f"public route answered {code}: neither the tunnel nor the "
                                  "443 relay is connected")
            return False
        # 404/403/502 from Cloudflare: DNS points elsewhere or cloudflared is not connected.
        self._probe_detail = f"public route answered {code} (is cloudflared running?)"
        return False

    def _monitor(self) -> None:
        while not self._stop.is_set():
            if self.listening:
                self.check_route()
            current = self.status
            health = (Status.DOWN if self._failed else
                      Status.OK if current["public_route_verified"] else Status.DEGRADED)
            HEALTH.set("cloud:tunnel", health, current["detail"])
            self._stop.wait(PROBE_EVERY_S if current["listener_ready"] else 5)

    def stop(self) -> None:
        self._stop.set()
        if self.relay is not None:
            self.relay.stop()
        if self.connector is not None:
            self.connector.stop()
        if self._server:
            self._server.should_exit = True
        if self._thread:
            self._thread.join(timeout=5)
        if self._monitor_thread:
            self._monitor_thread.join(timeout=12)
        HEALTH.remove("cloud:tunnel")


# -- cloudflared as a child of the monitor ------------------------------------------------------
_JOB: int | None = None  # the Windows job every connector joins (see _bind_to_this_process)


def _bind_to_this_process(proc: subprocess.Popen[bytes]) -> bool:
    """Make the child die with this process, even when this process is killed.

    Windows does not end children with their parent. ffmpeg ends itself when its pipe breaks,
    but cloudflared reads nothing from us: on 25 September four of them were running, one left
    behind by each restart of the worker. A job object with KILL_ON_JOB_CLOSE is closed by the
    system when this process ends, whatever way it ends, and takes the connector with it.
    """
    global _JOB
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                 wintypes.DWORD]
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]

    class _Counters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in (
            "read_ops", "write_ops", "other_ops", "read_bytes", "write_bytes", "other_bytes")]

    class _Basic(ctypes.Structure):
        _fields_ = [("per_process_time", ctypes.c_longlong), ("per_job_time", ctypes.c_longlong),
                    ("flags", wintypes.DWORD), ("min_ws", ctypes.c_size_t),
                    ("max_ws", ctypes.c_size_t), ("active", wintypes.DWORD),
                    ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
                    ("scheduling", wintypes.DWORD)]

    class _Extended(ctypes.Structure):
        _fields_ = [("basic", _Basic), ("io", _Counters), ("process_memory", ctypes.c_size_t),
                    ("job_memory", ctypes.c_size_t), ("peak_process", ctypes.c_size_t),
                    ("peak_job", ctypes.c_size_t)]

    if _JOB is None:
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return False
        info = _Extended()
        info.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            return False
        _JOB = job
    handle = getattr(proc, "_handle", None)
    return bool(handle and kernel32.AssignProcessToJobObject(_JOB, int(handle)))


def _stop_leftovers(config: Path) -> int:
    """End connectors a killed earlier run of the monitor left behind (same config file)."""
    import psutil

    wanted = str(config).lower()
    ended = 0
    for process in psutil.process_iter(["name", "cmdline"]):
        try:
            name = (process.info.get("name") or "").lower()
            cmdline = [part.lower() for part in (process.info.get("cmdline") or [])]
            if name.startswith("cloudflared") and wanted in cmdline:
                process.terminate()
                ended += 1
        except (psutil.Error, OSError):
            continue
    return ended


CONNECTOR_BACKOFF_S = (5.0, 15.0, 60.0, 300.0)
CONNECTOR_STABLE_S = 120.0  # a run this long resets the backoff
CONNECTOR_LOG_MAX = 10 * 1024 * 1024


class TunnelConnector:
    """Run cloudflared with the monitor: started with it, restarted if it exits, stopped with it.

    A Windows service would need administrator rights; the monitor already starts at logon, so
    the connector simply follows it. cloudflared reads the tunnel name and its credentials file
    from its own config: no token is ever on the command line, in a log or in this process.
    """

    def __init__(self, exe: Path, config: Path, log_path: Path,
                 popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
                 backoff: tuple[float, ...] = CONNECTOR_BACKOFF_S,
                 leftovers: Callable[[Path], int] = _stop_leftovers,
                 bind: Callable[[subprocess.Popen[bytes]], bool] = _bind_to_this_process) -> None:
        self.exe = exe
        self.config = config
        self.log_path = log_path
        self._popen = popen
        self._backoff = backoff
        self._leftovers = leftovers
        self._bind = bind
        self._proc: subprocess.Popen[bytes] | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.restarts = 0
        self.last_exit: int | None = None
        self.problem = ""

    @property
    def command(self) -> list[str]:
        return [str(self.exe), "--no-autoupdate", "--config", str(self.config), "tunnel", "run"]

    @property
    def running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    @property
    def status(self) -> dict[str, Any]:
        return {"running": self.running, "restarts": self.restarts,
                "last_exit": self.last_exit, "problem": self.problem}

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="cloudflared", daemon=True)
        self._thread.start()

    def _open_log(self) -> IO[bytes]:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if self.log_path.stat().st_size > CONNECTOR_LOG_MAX:
                self.log_path.replace(self.log_path.with_suffix(".log.1"))
        except OSError:
            pass
        return self.log_path.open("ab")

    def _run(self) -> None:
        failures = 0
        try:
            ended = self._leftovers(self.config)
            if ended:
                log.warning("tunnel connector: ended %d cloudflared left by an earlier run", ended)
        except Exception as exc:  # cleaning up must never keep the connector from starting
            log.warning("tunnel connector: could not look for leftovers (%s)", type(exc).__name__)
        while not self._stop.is_set():
            if not self.exe.is_file() or not self.config.is_file():
                missing = self.exe if not self.exe.is_file() else self.config
                self.problem = f"missing {missing.name}"
                self._stop.wait(self._backoff[-1])
                continue
            started = monotonic()
            try:
                with self._open_log() as out:
                    flags = (getattr(subprocess, "CREATE_NO_WINDOW", 0)
                             if sys.platform == "win32" else 0)
                    proc = self._popen(self.command, stdout=out, stderr=subprocess.STDOUT,
                                       stdin=subprocess.DEVNULL, creationflags=flags)
                    if not self._bind(proc) and sys.platform == "win32":
                        log.warning("tunnel connector: could not tie cloudflared to the monitor")
                    with self._lock:
                        self._proc = proc
                    self.problem = ""
                    code = proc.wait()
            except OSError as exc:
                self.problem = f"cloudflared failed to start ({type(exc).__name__})"
                code = None
            with self._lock:
                self._proc = None
            if self._stop.is_set():
                break
            self.last_exit = code
            self.restarts += 1
            failures = 0 if monotonic() - started >= CONNECTOR_STABLE_S else failures + 1
            delay = self._backoff[min(max(failures - 1, 0), len(self._backoff) - 1)]
            if code is not None:
                self.problem = f"cloudflared exited ({code}); restarting in {delay:.0f} s"
            log.warning("tunnel connector: %s", self.problem)
            self._stop.wait(delay)

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        if self._thread:
            self._thread.join(timeout=15)
