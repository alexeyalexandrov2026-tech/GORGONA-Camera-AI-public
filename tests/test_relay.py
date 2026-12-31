"""The panel over port 443: the PC's side of the relay (service/relay.py).

The relay Worker is played by a small aiohttp server that speaks the same frames; behind the
client is the real TunnelBoundary served by uvicorn, as in production. Whatever comes over the
relay meets exactly the rules a request through cloudflared meets.
"""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
import uvicorn
from aiohttp import WSMsgType, web

from gorgona.config.tunnel import TunnelConfig
from gorgona.core.errors import GorgonaError
from gorgona.obs.health import HEALTH
from gorgona.service.relay import CHUNK, RelayClient, decode_frame, encode_frame, parse_request
from gorgona.service.tunnel import TunnelBoundary

ORIGIN = "https://cam.example.org"
TOKEN = "n" * 43
BIG = bytes(range(256)) * (CHUNK * 3 // 256 + 7)  # more than three frames, not a multiple


class Dashboard:
    """Stands in for the dashboard behind the boundary: records what reached it."""

    def __init__(self) -> None:
        self.seen: list[tuple[dict[str, Any], bytes]] = []

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        self.seen.append((scope, body))
        payload = BIG if scope["path"] == "/static/big.js" else b"ok:" + body
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"text/plain"), (b"set-cookie", b"a=1"),
                                (b"set-cookie", b"b=2")]})
        await send({"type": "http.response.body", "body": payload})


class FakeWorker:
    """Plays the relay Worker: takes the PC's WebSocket, sends it requests, collects answers."""

    def __init__(self) -> None:
        self.sockets: list[web.WebSocketResponse] = []
        self.frames: dict[str, list[tuple[dict[str, Any], bytes]]] = {}
        self.connects = 0
        self.asked = 0
        self.pings = 0
        self.refuse_with: int | None = None
        self.answer_pings = True
        self.port = 0
        self._runner: web.AppRunner | None = None

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/v1/relay/connect", self._connect)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = self._runner.addresses[0][1]

    async def close(self) -> None:
        for ws in self.sockets:
            await ws.close()
        if self._runner:
            await self._runner.cleanup()

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/v1/relay/connect"

    async def _connect(self, request: web.Request) -> web.StreamResponse:
        self.connects += 1
        if self.refuse_with:
            return web.Response(status=self.refuse_with)
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return web.Response(status=401)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.sockets.append(ws)
        async for message in ws:
            if message.type is WSMsgType.TEXT and message.data == "ping":
                self.pings += 1
                if self.answer_pings:
                    await ws.send_str("pong")
            elif message.type is WSMsgType.BINARY:
                frame = decode_frame(message.data)
                assert frame is not None
                self.frames.setdefault(frame[0]["id"], []).append(frame)
        return ws

    async def ask(self, method: str, path: str, headers: list[list[str]] | None = None,
                  body: bytes = b"", rid: str = "") -> tuple[dict[str, Any], bytes, int]:
        """Send one request; return the answer's head, its whole body and how many frames."""
        self.asked += 1
        rid = rid or f"r{self.asked}"
        await self.sockets[-1].send_bytes(encode_frame(
            {"t": "req", "id": rid, "method": method, "path": path, "headers": headers or []},
            body))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            frames = self.frames.get(rid, [])
            if frames and (frames[-1][0].get("end") is True or frames[-1][0]["t"] == "err"):
                return frames[0][0], b"".join(b for _, b in frames), len(frames)
            await asyncio.sleep(0.01)
        raise AssertionError(f"no answer to {method} {path}")


async def _until(check: Any, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        await asyncio.sleep(0.01)
    return bool(check())


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def listener() -> Iterator[tuple[Dashboard, int]]:
    """The real tunnel boundary on a loopback port, as TunnelAccess serves it."""
    dashboard = Dashboard()
    boundary = TunnelBoundary(dashboard, TunnelConfig(enabled=True, public_origin=ORIGIN),
                              is_owner=lambda scope: True)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(boundary, host="127.0.0.1", port=port,
                                           log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    yield dashboard, port
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
async def worker() -> AsyncIterator[FakeWorker]:
    fake = FakeWorker()
    await fake.start()
    yield fake
    await fake.close()


class Running:
    """A client driven as a task in the test's own loop."""

    def __init__(self, client: RelayClient) -> None:
        self.client = client
        self.task = asyncio.create_task(client.run())

    async def stop(self) -> None:
        self.client.stop()
        await asyncio.wait_for(self.task, 5)
        HEALTH.remove("cloud:relay")


def _client(url: str, port: int, token: str = TOKEN, **kw: Any) -> RelayClient:
    kw.setdefault("ping_every_s", 0.2)
    kw.setdefault("backoff", (0.05,))
    return RelayClient(url, lambda: token, port, ORIGIN, **kw)


# -- the wire format and what a request may carry --------------------------------------------------
def test_frames_round_trip_and_anything_malformed_is_nothing() -> None:
    head, body = decode_frame(encode_frame({"t": "req", "id": "a"}, b"body")) or ({}, b"")
    assert head == {"t": "req", "id": "a"} and body == b"body"
    for bad in (b"\x00\x00\x00", encode_frame({"t": "x"})[:6], b"\x00\x00\x00\x02[]",
                b"\x00\x00\x00\x01\xff", b"\x7f\x00\x00\x00"):
        assert decode_frame(bad) is None


def test_a_relayed_request_is_rebuilt_under_the_public_name() -> None:
    request = parse_request({"method": "POST", "path": "/api/session?x=1", "headers": [
        ["Host", "evil.example"], ["cookie", "s=1"], ["cf-connecting-ip", "1.2.3.4"],
        ["x-forwarded-for", "1.2.3.4"], ["x-bad", "a\r\nb"], ["accept-encoding", "gzip"],
        ["content-type", "application/json"]]}, b"{}", "cam.example.org")
    assert request is not None
    assert request.headers == [("cookie", "s=1"), ("content-type", "application/json"),
                               ("host", "cam.example.org"), ("accept-encoding", "identity")]
    assert request.method == "POST" and request.path == "/api/session?x=1"
    good = {"method": "GET", "path": "/", "headers": []}
    for bad in ({**good, "method": "TRACE"}, {**good, "method": ["GET"]},
                {**good, "path": "api"}, {**good, "path": "/a b"}, {**good, "path": "/a#b"},
                {**good, "path": "/" + "a" * 4096}, {**good, "headers": [["a"]]},
                {**good, "headers": "cookie"}, {**good, "path": "http://evil/"}):
        assert parse_request(bad, b"", "cam.example.org") is None, bad
    assert parse_request(good, b"x" * (64 * 1024 + 1), "cam.example.org") is None


# -- through the real boundary --------------------------------------------------------------------
async def test_requests_meet_the_same_boundary_as_the_tunnel(
        worker: FakeWorker, listener: tuple[Dashboard, int]) -> None:
    dashboard, port = listener
    running = Running(_client(worker.url, port))
    try:
        assert await _until(lambda: running.client.connected)
        head, body, _ = await worker.ask("GET", "/", [["cookie", "s=1"]])
        assert head["status"] == 200 and body == b"ok:"
        answered = [value for name, value in head["headers"] if name == "set-cookie"]
        assert answered == ["a=1", "b=2"]
        scope, _ = dashboard.seen[-1]
        assert dict(scope["headers"])[b"host"] == b"cam.example.org"
        assert scope["gorgona_tunnel"] is True, "marked as the tunnel: no video in the page"

        for path in ("/api/cameras", "/api/events/stream", "/api/snapshot/cam1",
                     "/static/../api/cameras"):
            assert (await worker.ask("GET", path))[0]["status"] == 403, path
        head, body, _ = await worker.ask("POST", "/api/session", [
            ["origin", ORIGIN], ["content-type", "application/json"]], b'{"pin":"1"}')
        assert head["status"] == 200 and body == b'ok:{"pin":"1"}'
        head, _, _ = await worker.ask("POST", "/api/session", [["origin", "https://evil"]], b"{}")
        assert head["status"] == 403, "a foreign page cannot post through the relay either"

        head, body, frames = await worker.ask("GET", "/static/big.js")
        assert head["status"] == 200 and body == BIG and frames >= 4
        head, body, _ = await worker.ask("GET", "/a b")
        assert head["status"] == 400
        assert running.client.status["relayed_total"] >= 8
    finally:
        await running.stop()


async def test_the_listener_down_is_an_error_not_a_hang(worker: FakeWorker) -> None:
    running = Running(_client(worker.url, _free_port()))
    try:
        assert await _until(lambda: running.client.connected)
        head, _, _ = await worker.ask("GET", "/")
        assert head["t"] == "err"
    finally:
        await running.stop()


# -- the connection --------------------------------------------------------------------------------
async def test_a_refused_credential_waits_and_says_so(worker: FakeWorker) -> None:
    running = Running(_client(worker.url, _free_port(), token="x" * 43))
    try:
        assert await _until(lambda: running.client.status["state"] == "credential")
        assert "401" in running.client.status["detail"]
        await asyncio.sleep(0.3)
        assert worker.connects == 1, "a refused credential is not tried again at once"
    finally:
        await running.stop()


async def test_without_a_credential_nothing_is_sent(worker: FakeWorker) -> None:
    def missing() -> str:
        raise GorgonaError("node credential missing - run: gorgona cloud-token")

    running = Running(RelayClient(worker.url, missing, _free_port(), ORIGIN))
    try:
        assert await _until(lambda: running.client.status["state"] == "credential")
        assert "cloud-token" in running.client.status["detail"] and worker.connects == 0
    finally:
        await running.stop()


async def test_a_closed_connection_is_opened_again(worker: FakeWorker) -> None:
    running = Running(_client(worker.url, _free_port()))
    try:
        assert await _until(lambda: len(worker.sockets) == 1 and running.client.connected)
        await worker.sockets[0].close(code=4000, message=b"replaced")
        assert await _until(lambda: len(worker.sockets) == 2 and running.client.connected)
    finally:
        await running.stop()


async def test_a_connection_that_stops_answering_pings_is_replaced(worker: FakeWorker) -> None:
    running = Running(_client(worker.url, _free_port(), ping_every_s=0.1))
    try:
        assert await _until(lambda: worker.pings >= 2)
        worker.answer_pings = False
        assert await _until(lambda: len(worker.sockets) >= 2, seconds=5)
    finally:
        await running.stop()


async def test_an_unreachable_worker_is_retried_and_shown(listener: tuple[Dashboard, int]) -> None:
    running = Running(_client(f"ws://127.0.0.1:{_free_port()}/v1/relay/connect", listener[1]))
    try:
        assert await _until(lambda: running.client.status["state"] == "retrying")
        assert "unreachable" in running.client.status["detail"]
    finally:
        await running.stop()


def test_the_thread_starts_connects_and_stops_promptly(listener: tuple[Dashboard, int]) -> None:
    async def scenario() -> None:
        fake = FakeWorker()
        await fake.start()
        client = _client(fake.url, listener[1])
        # The real thread, with its own loop, as the supervisor runs it.
        await asyncio.to_thread(client.start)
        try:
            assert await _until(lambda: client.connected)
            health = {c["name"]: c for c in HEALTH.snapshot()["components"]}
            assert health["cloud:relay"]["status"] == "ok"
        finally:
            started = time.monotonic()
            await asyncio.to_thread(client.stop)
            assert time.monotonic() - started < 3
            assert client.status["state"] == "stopped" and not client.connected
            await fake.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("url", [
    "ws://relay.example.org/v1/relay/connect", "wss://relay.example.org/",
    "wss://relay.example.org/v1/relay/connect?x=1", "wss://u:p@relay.example.org/v1/relay/connect",
    "wss://relay.example.org/v1/relay/connect#", "https://relay.example.org/v1/relay/connect",
])
def test_the_relay_address_is_an_exact_wss_url(url: str) -> None:
    with pytest.raises(ValueError):
        TunnelConfig(enabled=True, public_origin=ORIGIN, relay_url=url)
    ok = "wss://gorgona-relay.example.workers.dev/v1/relay/connect"
    assert TunnelConfig(enabled=True, public_origin=ORIGIN, relay_url=ok).relay_url == ok
