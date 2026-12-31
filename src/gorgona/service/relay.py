"""The panel over port 443 when the Cloudflare Tunnel cannot connect (cloud/relay).

cloudflared reaches Cloudflare only on port 7844. A VPN with a kill switch, a hotel or a guest
Wi-Fi may pass nothing but 443, and then the tunnel answers 530 to everyone. The relay Worker sits
in front of the panel's hostname: a request goes through the tunnel as before, and only when
Cloudflare says the tunnel has no connector does it come over this connection instead - a
WebSocket this PC keeps open to the Worker, outward on port 443, signed with the node credential.

Each relayed request is replayed against the same loopback listener cloudflared uses
(TunnelBoundary) under the public host name, so the same allowlist, the same owner checks and
the same "no video" apply. Nothing here decides what may pass.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import random
import re
import struct
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import urlsplit

from ..core.clock import monotonic, wall_ms
from ..core.errors import GorgonaError
from ..obs.health import HEALTH, Status
from ..obs.logging import get_logger

if TYPE_CHECKING:
    import aiohttp

log = get_logger("SYSTEM", "gorgona.relay")

# The wire format is cloud/relay/src/frames.js: 4-byte big-endian head length, JSON head, body.
MAX_HEAD = 64 * 1024
MAX_REQUEST_BODY = 64 * 1024
MAX_MESSAGE = 4 + MAX_HEAD + MAX_REQUEST_BODY
CHUNK = 256 * 1024
MAX_RESPONSE = 16 * 1024 * 1024
MAX_CONCURRENT = 8
PING_EVERY_S = 15.0  # the Worker counts a connection silent for 45 s as gone
SILENT_PINGS = 2.8  # no pong for this many ping intervals: the connection is gone
BACKOFF_S = (1.0, 5.0, 15.0, 60.0)
STABLE_S = 120.0  # a connection that lasted this long starts the backoff over
REFUSED_WAIT_S = 300.0
LOCAL_TIMEOUT_S = 30.0

_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
# Printable ASCII after the slash, no space and no "#": what a browser puts on the wire.
_PATH = re.compile(r"/[\x21\x22\x24-\x7e]{0,4095}")
_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9a-z-]{1,64}")
_BAD_VALUE = re.compile(r"[\r\n\x00]")
_DROP = frozenset({
    "host", "connection", "keep-alive", "proxy-connection", "proxy-authorization", "te",
    "trailer", "transfer-encoding", "upgrade", "content-length", "accept-encoding", "expect",
    "forwarded", "cdn-loop", "x-real-ip",
})
_DROP_ANSWER = frozenset({
    "connection", "keep-alive", "proxy-connection", "te", "trailer", "transfer-encoding",
    "upgrade", "content-length",
})


def encode_frame(head: dict[str, Any], body: bytes = b"") -> bytes:
    raw = json.dumps(head, separators=(",", ":")).encode("utf-8")
    return struct.pack(">I", len(raw)) + raw + body


def decode_frame(data: bytes) -> tuple[dict[str, Any], bytes] | None:
    """(head, body), or None for anything that is not a well-formed frame."""
    if len(data) < 4:
        return None
    (size,) = struct.unpack_from(">I", data)
    if size > MAX_HEAD or 4 + size > len(data):
        return None
    try:
        head = json.loads(data[4:4 + size].decode("utf-8"))
    except (ValueError, UnicodeError):
        return None
    return (head, data[4 + size:]) if isinstance(head, dict) else None


class RelayedRequest(NamedTuple):
    method: str
    path: str
    headers: list[tuple[str, str]]
    body: bytes


def parse_request(head: dict[str, Any], body: bytes, host: str) -> RelayedRequest | None:
    """The request to replay on the loopback listener, or None if anything about it is off."""
    method, path, pairs = head.get("method"), head.get("path"), head.get("headers")
    if (not isinstance(method, str) or method not in _METHODS
            or not isinstance(path, str) or not _PATH.fullmatch(path)
            or not isinstance(pairs, list) or len(pairs) > 100 or len(body) > MAX_REQUEST_BODY):
        return None
    headers: list[tuple[str, str]] = []
    for pair in pairs:
        if not (isinstance(pair, list) and len(pair) == 2
                and isinstance(pair[0], str) and isinstance(pair[1], str)):
            return None
        name, value = pair[0].lower(), pair[1]
        if (name in _DROP or name.startswith(("cf-", "x-forwarded-"))
                or not _NAME.fullmatch(name) or _BAD_VALUE.search(value)):
            continue
        headers.append((name, value))
    # The public name, as cloudflared sends it: the boundary accepts no other. No compression,
    # so the bytes can pass through the Worker as they are.
    headers += [("host", host), ("accept-encoding", "identity")]
    return RelayedRequest(method, path, headers, body)


async def _fill(reader: aiohttp.StreamReader, size: int) -> bytes:
    """Up to ``size`` bytes of the answer; fewer only at its end."""
    parts: list[bytes] = []
    have = 0
    while have < size:
        part = await reader.read(size - have)
        if not part:
            break
        parts.append(part)
        have += len(part)
    return b"".join(parts)


class _Refused(Exception):
    """The Worker refused the credential, or there is none: waiting is the only fix."""


class RelayClient:
    """Keep the connection to the relay Worker open and answer what arrives on it.

    One thread with its own event loop; ``run`` is the whole client and is what the tests drive.
    """

    def __init__(self, url: str, credential: Callable[[], str], target_port: int,
                 public_origin: str, *, ping_every_s: float = PING_EVERY_S,
                 backoff: tuple[float, ...] = BACKOFF_S) -> None:
        self.url = url
        self._credential = credential
        self._target = f"http://127.0.0.1:{target_port}"
        self._host = urlsplit(public_origin).netloc
        self._ping_every = ping_every_s
        self._silent_after = ping_every_s * SILENT_PINGS
        self._backoff = backoff
        self._stop = threading.Event()
        self._wake: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._state = "starting"
        self._detail = "not connected yet"
        self._connected_since: int | None = None
        self._relayed = 0
        self._last_request: int | None = None
        self._last_pong = 0.0

    # -- lifecycle ----------------------------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        HEALTH.register("cloud:relay", stale_after=self._ping_every * 4)
        self._stop.clear()
        self._thread = threading.Thread(target=self._main, name="cloud-relay", daemon=True)
        self._thread.start()

    def _main(self) -> None:
        try:
            asyncio.run(self.run())
        except Exception:  # the relay must never take the monitor down
            log.exception("relay stopped by an internal error")
            self._set("stopped", Status.DOWN, "stopped by an internal error")

    def stop(self) -> None:
        self._stop.set()
        loop, wake = self._loop, self._wake
        if loop is not None and wake is not None:
            with contextlib.suppress(RuntimeError):  # the loop is already gone
                loop.call_soon_threadsafe(wake.set)
        if self._thread:
            self._thread.join(timeout=10)
        HEALTH.remove("cloud:relay")

    # -- the connection -----------------------------------------------------------------------
    async def run(self) -> None:
        import aiohttp

        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        failures = 0
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=5, sock_read=LOCAL_TIMEOUT_S)
        # Replays go to the loopback listener only: no proxy, no redirects, bytes as they are.
        async with aiohttp.ClientSession(timeout=timeout, auto_decompress=False) as local:
            while not self._stop.is_set():
                started = monotonic()
                try:
                    await self._connection(local)
                    detail = "relay connection closed"
                except _Refused as exc:
                    self._set("credential", Status.DOWN, str(exc))
                    await self._pause(REFUSED_WAIT_S)
                    continue
                except Exception as exc:  # DNS, TLS, refused, reset: all "try again"
                    detail = f"relay unreachable ({type(exc).__name__})"
                if self._stop.is_set():
                    break
                failures = 1 if monotonic() - started >= STABLE_S else failures + 1
                delay = self._backoff[min(failures, len(self._backoff)) - 1]
                delay *= random.uniform(0.7, 1.0)
                self._set("retrying", Status.DEGRADED, f"{detail}; next try in {delay:.0f} s")
                await self._pause(delay)
        with self._lock:
            self._state, self._detail, self._connected_since = "stopped", "stopped", None

    async def _connection(self, local: aiohttp.ClientSession) -> None:
        import aiohttp

        try:
            token = self._credential()
        except GorgonaError as exc:
            raise _Refused(str(exc)) from exc
        headers = {"Authorization": f"Bearer {token}", "User-Agent": "GORGONA-node"}
        # No proxy from the environment: a proxy variable must not route the credential elsewhere.
        async with aiohttp.ClientSession(trust_env=False) as remote:
            try:
                ws = await remote.ws_connect(self.url, headers=headers, autoping=True,
                                             max_msg_size=MAX_MESSAGE,
                                             timeout=aiohttp.ClientWSTimeout(ws_close=5.0))
            except aiohttp.WSServerHandshakeError as exc:
                if exc.status in (401, 403):
                    raise _Refused(f"relay refused the node credential ({exc.status})") from exc
                raise
            async with ws:
                self._last_pong = monotonic()
                self._set("connected", Status.OK, "connected")
                await self._serve(ws, local)

    async def _serve(self, ws: aiohttp.ClientWebSocketResponse,
                     local: aiohttp.ClientSession) -> None:
        import aiohttp

        send_lock = asyncio.Lock()
        limiter = asyncio.Semaphore(MAX_CONCURRENT)
        tasks: set[asyncio.Task[None]] = set()
        keeper = asyncio.create_task(self._keep_alive(ws, send_lock))
        try:
            async for message in ws:
                if message.type is aiohttp.WSMsgType.BINARY:
                    # Apply admission control before a task captures the full message.
                    # Keep reading control frames so overload cannot starve keepalives.
                    if len(tasks) >= MAX_CONCURRENT:
                        frame = decode_frame(message.data)
                        if (frame and frame[0].get("t") == "req"
                                and isinstance(frame[0].get("id"), str)):
                            await self._send(ws, send_lock, {
                                "t": "head", "id": frame[0]["id"], "status": 503,
                                "headers": [], "end": True})
                        continue
                    task = asyncio.create_task(
                        self._answer(ws, send_lock, limiter, local, message.data))
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
                elif message.type is aiohttp.WSMsgType.TEXT and message.data == "pong":
                    self._last_pong = monotonic()
                    self._set("connected", Status.OK, "connected")  # keeps the health fresh
                elif message.type is aiohttp.WSMsgType.ERROR:
                    break
        finally:
            keeper.cancel()
            for task in tasks:
                task.cancel()
            await asyncio.gather(keeper, *tasks, return_exceptions=True)

    async def _keep_alive(self, ws: aiohttp.ClientWebSocketResponse,
                          send_lock: asyncio.Lock) -> None:
        """Ping; a connection that stops answering is closed so a new one can be opened."""
        assert self._wake is not None
        while not self._stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self._ping_every)
            if self._stop.is_set():
                break
            silent = monotonic() - self._last_pong
            if silent > self._silent_after:
                log.warning("relay: no answer to pings for %.0f s; reconnecting", silent)
                break
            async with send_lock:
                await ws.send_str("ping")
        await ws.close()

    # -- one request --------------------------------------------------------------------------
    async def _answer(self, ws: aiohttp.ClientWebSocketResponse, send_lock: asyncio.Lock,
                      limiter: asyncio.Semaphore, local: aiohttp.ClientSession,
                      data: bytes) -> None:
        from yarl import URL

        frame = decode_frame(data)
        if frame is None or frame[0].get("t") != "req" or not isinstance(frame[0].get("id"), str):
            return  # nothing that could be answered
        head, body = frame
        rid = head["id"]
        request = parse_request(head, body, self._host)
        if request is None:
            await self._send(ws, send_lock, {
                "t": "head", "id": rid, "status": 400, "end": True,
                "headers": [["content-type", "text/plain; charset=utf-8"]]},
                b"bad relayed request\n")
            return
        with self._lock:
            self._relayed += 1
            self._last_request = wall_ms()
        async with limiter:
            try:
                # aiohttp adds nothing of its own (User-Agent, Accept, Content-Type): the
                # listener sees what the browser sent, under the public host name.
                async with local.request(
                        request.method, URL(self._target + request.path, encoded=True),
                        headers=request.headers, data=request.body or None,
                        allow_redirects=False,
                        skip_auto_headers=("User-Agent", "Accept", "Content-Type")) as resp:
                    await self._pass_back(ws, send_lock, rid, resp)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # the listener is down, or the connection went away
                with contextlib.suppress(Exception):
                    await self._send(ws, send_lock,
                                     {"t": "err", "id": rid, "reason": type(exc).__name__})

    async def _pass_back(self, ws: aiohttp.ClientWebSocketResponse, send_lock: asyncio.Lock,
                         rid: str, resp: aiohttp.ClientResponse) -> None:
        headers = [[name.lower(), value] for name, value in resp.headers.items()
                   if name.lower() not in _DROP_ANSWER]
        chunk = await _fill(resp.content, CHUNK)
        end = len(chunk) < CHUNK or resp.content.at_eof()
        await self._send(ws, send_lock, {"t": "head", "id": rid, "status": resp.status,
                                         "headers": headers, "end": end}, chunk)
        total = len(chunk)
        while not end:
            chunk = await _fill(resp.content, CHUNK)
            total += len(chunk)
            if total > MAX_RESPONSE:
                await self._send(ws, send_lock, {"t": "err", "id": rid, "reason": "too large"})
                return
            end = len(chunk) < CHUNK or resp.content.at_eof()
            await self._send(ws, send_lock, {"t": "body", "id": rid, "end": end}, chunk)

    @staticmethod
    async def _send(ws: aiohttp.ClientWebSocketResponse, lock: asyncio.Lock,
                    head: dict[str, Any], body: bytes = b"") -> None:
        async with lock:  # one whole frame at a time, whichever answer it belongs to
            await ws.send_bytes(encode_frame(head, body))

    async def _pause(self, seconds: float) -> None:
        assert self._wake is not None
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._wake.wait(), seconds)

    # -- what the dashboard shows -------------------------------------------------------------
    def _set(self, state: str, health: Status, detail: str) -> None:
        with self._lock:
            changed = (state, detail) != (self._state, self._detail)
            if state != "connected":
                self._connected_since = None
            elif self._state != "connected":
                self._connected_since = wall_ms()
            self._state, self._detail = state, detail
        HEALTH.set("cloud:relay", health, detail)
        if changed:
            (log.info if state == "connected" else log.warning)("relay: %s", detail)

    @property
    def connected(self) -> bool:
        with self._lock:
            return self._state == "connected"

    @property
    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"enabled": True, "url": self.url, "state": self._state,
                    "detail": self._detail, "connected": self._state == "connected",
                    "connected_since_wall_ms": self._connected_since,
                    "relayed_total": self._relayed, "last_request_wall_ms": self._last_request}
