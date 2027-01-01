"""HTTP API tests: routing, filters, evidence path guard, SSE feed, dashboard.

Covers ``gorgona.api.server`` / ``gorgona.api.state`` / ``gorgona.api.hub``.

NOTE ON THE CLIENT
------------------
``fastapi.testclient.TestClient`` requires ``httpx``, which is **not installed in
``runtime\\python.exe``** (it is absent from both ``requirements.txt`` and
``requirements-dev.txt``); importing it raises
``RuntimeError: The starlette.testclient module requires the httpx package``.
Rather than skip the whole module, these tests drive the real ASGI application
directly (``await app(scope, receive, send)``) through the tiny client below.
The full middleware + routing stack runs exactly as it does under uvicorn, which
is what the routing/regression assertions here depend on; only the HTTP wire
serialisation is bypassed. Swap ``_request``/``_stream`` for ``TestClient`` /
``client.stream`` verbatim once httpx is added to the runtime.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode

import pytest

from gorgona.api.hub import EventHub
from gorgona.api.server import create_app
from gorgona.api.state import ApiState
from gorgona.core.clock import wall_ms
from gorgona.core.types import BBox, Event, EventType, Severity
from gorgona.storage.db import EventStore
from gorgona.version import APP_TITLE, __version__

TOKEN_ENV = "GORGONA_DASHBOARD_TOKEN"


# ======================================================================================
# Minimal ASGI client (stand-in for fastapi.testclient.TestClient; see module docstring)
# ======================================================================================
@dataclass(slots=True)
class Resp:
    status_code: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "")

    def json(self) -> Any:
        return json.loads(self.body)


def _headers_to_dict(raw: list[tuple[bytes, bytes]]) -> dict[str, str]:
    return {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in raw}


def _scope(path: str, params: dict[str, Any] | None,
           headers: dict[str, str] | None) -> dict[str, Any]:
    raw_headers = ([] if any(key.lower() == "host" for key in (headers or {}))
                   else [(b"host", b"testserver")])
    for key, value in (headers or {}).items():
        raw_headers.append((key.lower().encode("latin-1"), value.encode("latin-1")))
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": urlencode(params or {}).encode(),
        "headers": raw_headers,
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }


async def _request(app: Any, path: str, *, params: dict[str, Any] | None = None,
                   headers: dict[str, str] | None = None, wait_s: float = 5.0,
                   method: str = "GET", payload: dict[str, Any] | None = None,
                   scheme: str = "http") -> Resp:
    """Perform a complete (non-streaming) GET against the ASGI app."""
    start: dict[str, Any] = {}
    body = bytearray()
    sent_request = False

    async def receive() -> dict[str, Any]:
        nonlocal sent_request
        if not sent_request:
            sent_request = True
            data = json.dumps(payload).encode() if payload is not None else b""
            return {"type": "http.request", "body": data, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            start["status"] = message["status"]
            start["headers"] = _headers_to_dict(message["headers"])
        elif message["type"] == "http.response.body":
            body.extend(message.get("body", b""))

    scope = _scope(path, params, headers)
    scope["method"] = method
    scope["scheme"] = scheme
    if payload is not None:
        scope["headers"].append((b"content-type", b"application/json"))
    await asyncio.wait_for(app(scope, receive, send), wait_s)
    return Resp(status_code=start["status"], headers=start.get("headers", {}), body=bytes(body))


async def _stream(app: Any, path: str, *, params: dict[str, Any] | None = None,
                  headers: dict[str, str] | None = None, chunks_wanted: int = 1,
                  wait_s: float = 2.0) -> tuple[Resp, list[bytes]]:
    """Open a streaming GET, read up to ``chunks_wanted`` body chunks, then disconnect.

    Equivalent to ``with client.stream("GET", path) as r: next(r.iter_raw())`` — it never
    waits for the endpoint to finish on its own (the SSE feed never does).
    """
    start: dict[str, Any] = {}
    chunks: list[bytes] = []
    got_chunk = asyncio.Event()
    disconnect = asyncio.Event()
    sent_request = False

    async def receive() -> dict[str, Any]:
        nonlocal sent_request
        if not sent_request:
            sent_request = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            start["status"] = message["status"]
            start["headers"] = _headers_to_dict(message["headers"])
        elif message["type"] == "http.response.body":
            chunk = message.get("body", b"")
            if chunk:
                chunks.append(chunk)
            if len(chunks) >= chunks_wanted or not message.get("more_body", False):
                got_chunk.set()

    task = asyncio.create_task(app(_scope(path, params, headers), receive, send))
    waiter = asyncio.create_task(got_chunk.wait())
    try:
        await asyncio.wait({task, waiter}, timeout=wait_s,
                           return_when=asyncio.FIRST_COMPLETED)
    finally:
        waiter.cancel()
        disconnect.set()
        if not task.done():
            _, pending = await asyncio.wait({task}, timeout=2.0)
            for t in pending:
                t.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(waiter, return_exceptions=True)

    if task.done() and not task.cancelled() and task.exception() is not None:
        raise task.exception()  # surface endpoint crashes instead of an opaque assert
    assert "status" in start, f"no response started for {path}"
    return Resp(status_code=start["status"], headers=start.get("headers", {})), chunks


async def _run_lifespan_startup(app: Any) -> Any:
    """Run the app's ASGI lifespan startup; returns an awaitable shutdown callable."""
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def receive() -> dict[str, Any]:
        return await inbox.get()

    async def send(message: dict[str, Any]) -> None:
        if message["type"].startswith("lifespan.startup"):
            started.set()
        elif message["type"].startswith("lifespan.shutdown"):
            stopped.set()

    task = asyncio.create_task(app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send))
    await inbox.put({"type": "lifespan.startup"})
    await asyncio.wait_for(started.wait(), 2.0)

    async def shutdown() -> None:
        await inbox.put({"type": "lifespan.shutdown"})
        with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
            await asyncio.wait_for(stopped.wait(), 2.0)
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    return shutdown


# ======================================================================================
# Fixtures & helpers
# ======================================================================================
@pytest.fixture
def api_state(app_config, data_paths, store) -> ApiState:  # type: ignore[no-untyped-def]
    return ApiState(config=app_config, paths=data_paths, store=store, hub=EventHub(),
                    pipelines={}, detector_device="cpu", detector_provider="onnx-cpu")


@pytest.fixture
def app(api_state: ApiState, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The API with auth disabled (no dashboard token in the environment)."""
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    return create_app(api_state)


async def test_netsense_returns_network_status_without_restart_side_effect(
    app: Any, api_state: ApiState,
) -> None:
    api_state.netsense = SimpleNamespace(status={"enabled": True, "sample": "test"})
    response = await _request(app, "/api/netsense")
    assert response.status_code == 200
    assert response.json() == {"enabled": True, "sample": "test"}


@pytest.fixture
def token_app(api_state: ApiState, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The API with bearer-token auth enabled."""
    monkeypatch.setenv(TOKEN_ENV, "s3cret")
    return create_app(api_state)


async def test_phone_login_accepts_json_body_and_issues_cookie(token_app: Any) -> None:
    response = await _request(token_app, "/api/session", method="POST",
                              payload={"token": "s3cret"})
    assert response.status_code == 200
    assert response.json()["csrf"]
    assert "HttpOnly" in response.headers["set-cookie"]


async def test_corresponding_source_missing_is_not_success(token_app: Any) -> None:
    response = await _request(token_app, "/api/source")
    assert response.status_code == 404


@pytest.mark.parametrize("boundary", ["local", "direct", "tunnel"])
async def test_corresponding_source_is_public_on_all_transports(
        token_app: Any, api_state: ApiState, boundary: str) -> None:
    import io
    import zipfile

    from gorgona.config.tunnel import TunnelConfig
    from gorgona.service.remote import RemoteBoundary
    from gorgona.service.tunnel import TunnelBoundary

    directory = api_state.paths.root / "source"
    directory.mkdir()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("LICENSE", "release licence fixture")
    (directory / "GORGONA-source.zip").write_bytes(buffer.getvalue())
    if boundary == "direct":
        target = RemoteBoundary(token_app)
    elif boundary == "tunnel":
        target = TunnelBoundary(token_app, TunnelConfig(
            enabled=True, public_origin="https://cam.example.org"))
    else:
        target = token_app
    response = await _request(target, "/api/source", scheme="https",
                              headers={"host": "cam.example.org"})
    assert response.status_code == 200
    assert response.body == buffer.getvalue()
    assert response.content_type == "application/zip"
    assert response.headers["cache-control"] == "no-store"
    assert f"GORGONA-Source-{__version__}.zip" in response.headers["content-disposition"]


@pytest.mark.windows_only
async def test_corresponding_source_refuses_directory_junction(
        token_app: Any, api_state: ApiState, tmp_path: Path) -> None:
    directory = api_state.paths.root / "source"
    private = tmp_path / "private"
    private.mkdir()
    (private / "GORGONA-source.zip").write_bytes(b"not public source")
    process = await asyncio.create_subprocess_exec(
        "cmd", "/c", "mklink", "/J", str(directory), str(private),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    await process.communicate()
    assert process.returncode == 0
    response = await _request(token_app, "/api/source")
    assert response.status_code == 404


async def test_phone_login_rejects_incorrect_token(token_app: Any) -> None:
    response = await _request(token_app, "/api/session", method="POST",
                              payload={"token": "incorrect"})
    assert response.status_code == 401


async def test_network_json_body_reaches_local_access_guard(token_app: Any) -> None:
    response = await _request(token_app, "/api/network", method="POST",
                              headers={"x-gorgona-token": "s3cret"},
                              payload={"enabled": True})
    assert response.status_code == 403  # testserver Host is not trusted loopback


async def test_public_https_login_issues_secure_cookie(token_app: Any) -> None:
    from gorgona.service.remote import RemoteBoundary

    response = await _request(RemoteBoundary(token_app), "/api/session", method="POST",
                              payload={"token": "s3cret"}, scheme="https")
    assert response.status_code == 200
    assert "Secure" in response.headers["set-cookie"]


@pytest.mark.parametrize("path", ["/api/config", "/api/cameras", "/api/network/links",
                                  "/api/network/qr",
                                  "/api/network/remote-qr", "/api/events/stream"])
async def test_public_listener_blocks_admin_routes(token_app: Any, path: str) -> None:
    from gorgona.service.remote import RemoteBoundary

    response = await _request(RemoteBoundary(token_app), path,
                              headers={"authorization": "Bearer s3cret"})
    assert response.status_code == 403


async def test_public_listener_blocks_network_mutation(token_app: Any) -> None:
    from gorgona.service.remote import RemoteBoundary

    response = await _request(RemoteBoundary(token_app), "/api/network", method="POST",
                              headers={"x-gorgona-token": "s3cret"}, payload={"enabled": True})
    assert response.status_code == 403


async def test_public_listener_bounds_login_body(token_app: Any) -> None:
    from gorgona.service.remote import RemoteBoundary

    response = await _request(RemoteBoundary(token_app), "/api/session", method="POST",
                              payload={"token": "x" * 4097})
    assert response.status_code == 413


async def test_public_listener_requires_auth_for_video(token_app: Any) -> None:
    from gorgona.service.remote import RemoteBoundary

    response = await _request(RemoteBoundary(token_app), "/api/snapshot/cam1")
    assert response.status_code == 401


def add_event(store: EventStore, *, camera_id: str = "cam1", camera_name: str = "Cam One",
              type: EventType = EventType.PERSON_DETECTED,
              severity: Severity = Severity.HIGH, confidence: float = 0.9,
              started_wall_ms: int | None = None, snapshot_path: str | None = None,
              clip_path: str | None = None, object_class: str | None = "person") -> Event:
    ev = Event(
        camera_id=camera_id, camera_name=camera_name, type=type, severity=severity,
        started_wall_ms=started_wall_ms if started_wall_ms is not None else wall_ms(),
        confidence=confidence, object_class=object_class, bbox=BBox(1, 2, 3, 4),
        snapshot_path=snapshot_path, clip_path=clip_path, metadata={"note": "unit-test"},
    )
    store.insert(ev, created_wall_ms=ev.started_wall_ms)
    return ev


def fake_pipeline(camera_id: str = "cam1") -> SimpleNamespace:
    return SimpleNamespace(status=SimpleNamespace(
        camera_id=camera_id, name="Cam One", state="streaming", transport="tcp", codec="h264",
        resolution="1920x1080", capture_fps=11.9, inference_fps=4.0, inference_ms=22.5,
        frames=1234, reconnects=2, ai_active=True, last_frame_age=0.24,
        last_event_wall_ms=1700000000000, detail="ok",
    ))


def day_of(ms: int) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ms / 1000.0))


# ======================================================================================
# GET /  — dashboard
# ======================================================================================
async def test_index_returns_dashboard_html(app: Any) -> None:
    r = await _request(app, "/")
    assert r.status_code == 200
    assert r.content_type.startswith("text/html")
    assert "<!DOCTYPE html>" in r.text
    assert "GORGONA" in r.text


# ======================================================================================
# GET /api/status
# ======================================================================================
async def test_status_returns_app_version_cameras_health(app: Any) -> None:
    r = await _request(app, "/api/status")
    assert r.status_code == 200
    body = r.json()
    for key in ("app", "version", "cameras", "health"):
        assert key in body, f"missing {key!r} in {sorted(body)}"
    assert body["app"] == APP_TITLE
    assert body["version"] == __version__
    assert body["cameras"] == []
    assert body["health"]["overall"] in {"ok", "degraded", "down", "unknown"}
    assert isinstance(body["health"]["components"], list)


async def test_status_reports_ai_provider_and_uptime(app: Any) -> None:
    body = (await _request(app, "/api/status")).json()
    assert body["ai"] == {"provider": "onnx-cpu", "device": "cpu"}
    assert isinstance(body["uptime_s"], float)
    assert body["uptime_s"] >= 0.0


async def test_status_serialises_pipeline_status(api_state: ApiState, app: Any) -> None:
    api_state.pipelines["cam1"] = fake_pipeline()
    body = (await _request(app, "/api/status")).json()
    assert len(body["cameras"]) == 1
    cam = body["cameras"][0]
    assert cam["id"] == "cam1"
    assert cam["name"] == "Cam One"
    assert cam["state"] == "streaming"
    assert cam["frames"] == 1234
    assert cam["ai_active"] is True
    assert cam["last_frame_age"] == 0.2  # rounded to 1dp by the endpoint


async def test_status_counts_today_includes_inserted_event(app: Any, store: EventStore) -> None:
    add_event(store, type=EventType.PERSON_DETECTED)
    body = (await _request(app, "/api/status")).json()
    assert body["counts_today"].get("person_detected") == 1


# ======================================================================================
# GET /api/system
# ======================================================================================
async def test_system_returns_gpu_and_host(app: Any) -> None:
    r = await _request(app, "/api/system")
    assert r.status_code == 200
    body = r.json()
    assert "gpu" in body and "host" in body
    assert isinstance(body["gpu"]["available"], bool)  # never raises, GPU optional
    host = body["host"]
    for key in ("cpu_pct", "cpu_count", "ram_total_mb", "disk_free_gb", "proc_rss_mb"):
        assert key in host, f"missing host key {key!r}"


async def test_system_includes_metrics_and_uptime(app: Any) -> None:
    body = (await _request(app, "/api/system")).json()
    assert set(body["metrics"]) >= {"counters", "gauges"}
    assert body["uptime_s"] >= 0.0


# ======================================================================================
# GET /api/events  — listing & filters
# ======================================================================================
async def test_events_empty_store_returns_empty_list(app: Any) -> None:
    r = await _request(app, "/api/events")
    assert r.status_code == 200
    assert r.json() == {"events": []}


async def test_events_returns_inserted_event(app: Any, store: EventStore) -> None:
    ev = add_event(store)
    body = (await _request(app, "/api/events")).json()
    assert [e["event_id"] for e in body["events"]] == [ev.event_id]
    row = body["events"][0]
    assert row["camera_id"] == "cam1"
    assert row["type"] == "person_detected"
    assert row["severity"] == "high"
    assert row["bbox"] == [1.0, 2.0, 3.0, 4.0]  # JSON round-tripped by the store
    assert row["metadata"] == {"note": "unit-test"}


async def test_events_newest_first(app: Any, store: EventStore) -> None:
    now = wall_ms()
    old = add_event(store, started_wall_ms=now - 60_000)
    new = add_event(store, started_wall_ms=now)
    ids = [e["event_id"] for e in (await _request(app, "/api/events")).json()["events"]]
    assert ids == [new.event_id, old.event_id]


async def test_events_filter_by_camera(app: Any, store: EventStore) -> None:
    keep = add_event(store, camera_id="cam1")
    add_event(store, camera_id="cam2")
    body = (await _request(app, "/api/events", params={"camera": "cam1"})).json()
    assert [e["event_id"] for e in body["events"]] == [keep.event_id]


async def test_events_filter_by_type(app: Any, store: EventStore) -> None:
    keep = add_event(store, type=EventType.VEHICLE_DETECTED)
    add_event(store, type=EventType.PERSON_DETECTED)
    body = (await _request(app, "/api/events", params={"type": "vehicle_detected"})).json()
    assert [e["event_id"] for e in body["events"]] == [keep.event_id]


async def test_events_filter_by_severity(app: Any, store: EventStore) -> None:
    keep = add_event(store, severity=Severity.CRITICAL)
    add_event(store, severity=Severity.INFO)
    body = (await _request(app, "/api/events", params={"severity": "critical"})).json()
    assert [e["event_id"] for e in body["events"]] == [keep.event_id]


async def test_events_filter_by_min_confidence(app: Any, store: EventStore) -> None:
    keep = add_event(store, confidence=0.91)
    add_event(store, confidence=0.20)
    body = (await _request(app, "/api/events", params={"min_confidence": 0.5})).json()
    assert [e["event_id"] for e in body["events"]] == [keep.event_id]


async def test_events_filter_by_day(app: Any, store: EventStore) -> None:
    ev = add_event(store)
    today = day_of(ev.started_wall_ms)
    body = (await _request(app, "/api/events", params={"day": today})).json()
    assert [e["event_id"] for e in body["events"]] == [ev.event_id]
    other = (await _request(app, "/api/events", params={"day": "1999-01-01"})).json()
    assert other["events"] == []


async def test_events_limit_and_offset(app: Any, store: EventStore) -> None:
    now = wall_ms()
    evs = [add_event(store, started_wall_ms=now - i * 1000) for i in range(3)]  # newest first
    page1 = (await _request(app, "/api/events", params={"limit": 2})).json()["events"]
    page2 = (await _request(app, "/api/events", params={"limit": 2, "offset": 2})).json()["events"]
    assert [e["event_id"] for e in page1] == [evs[0].event_id, evs[1].event_id]
    assert [e["event_id"] for e in page2] == [evs[2].event_id]


async def test_events_invalid_type_returns_400(app: Any) -> None:
    r = await _request(app, "/api/events", params={"type": "teleportation"})
    assert r.status_code == 400
    assert r.json()["detail"] == "invalid type"


async def test_events_invalid_severity_returns_400(app: Any) -> None:
    r = await _request(app, "/api/events", params={"severity": "apocalyptic"})
    assert r.status_code == 400
    assert r.json()["detail"] == "invalid severity"


async def test_events_limit_above_max_rejected(app: Any) -> None:
    r = await _request(app, "/api/events", params={"limit": 501})
    assert r.status_code == 422  # Query(..., le=500)


# ======================================================================================
# GET /api/events/{event_id}
# ======================================================================================
async def test_event_detail_returns_row(app: Any, store: EventStore) -> None:
    ev = add_event(store)
    r = await _request(app, f"/api/events/{ev.event_id}")
    assert r.status_code == 200
    body = r.json()
    assert body["event_id"] == ev.event_id
    assert body["camera_name"] == "Cam One"
    assert body["object_class"] == "person"


async def test_event_detail_unknown_id_returns_404(app: Any) -> None:
    r = await _request(app, "/api/events/does-not-exist")
    assert r.status_code == 404
    assert r.json()["detail"] == "not found"


# ======================================================================================
# GET /api/events/stream  — REGRESSION: must not be captured by /api/events/{event_id}
# ======================================================================================
async def test_events_stream_route_declared_before_event_id_route(app: Any) -> None:
    """Static guard: FastAPI matches in declaration order, so the literal must come first."""
    paths = [getattr(r, "path", "") for r in app.routes]
    assert "/api/events/stream" in paths
    assert "/api/events/{event_id}" in paths
    assert paths.index("/api/events/stream") < paths.index("/api/events/{event_id}"), (
        "'/api/events/stream' is declared after '/api/events/{event_id}' — the SSE feed "
        "will be swallowed by the event-detail route and 404"
    )


async def test_events_stream_is_not_swallowed_by_event_id_route(app: Any) -> None:
    resp, _chunks = await _stream(app, "/api/events/stream")
    assert resp.status_code != 404, "SSE feed matched /api/events/{event_id} and 404'd"
    assert resp.status_code == 200
    assert resp.content_type.startswith("text/event-stream")


async def test_events_stream_backfills_recent_hub_events(app: Any, api_state: ApiState) -> None:
    api_state.hub.publish({"event_id": "evt-backfill", "type": "person_detected"})
    resp, chunks = await _stream(app, "/api/events/stream")
    assert resp.status_code == 200
    assert chunks, "expected the recent-event backfill as the first SSE chunk"
    first = chunks[0].decode()
    cursor, data = first.split("\n", 1)
    assert cursor.startswith("id: ") and data.startswith("data: ")
    assert first.endswith("\n\n")
    assert json.loads(data[len("data: "):].strip())["event_id"] == "evt-backfill"


async def test_events_stream_unsubscribes_on_disconnect(app: Any, api_state: ApiState) -> None:
    api_state.hub.publish({"event_id": "evt-1"})
    await _stream(app, "/api/events/stream")
    await asyncio.sleep(0.05)  # let the generator's finally: run after cancellation
    assert api_state.hub._subscribers == set()


# ======================================================================================
# EventHub unit behaviour
# ======================================================================================
async def test_hub_recent_is_capped_and_ordered() -> None:
    hub = EventHub(history=3)
    for i in range(5):
        hub.publish({"n": i})
    assert [e["n"] for e in hub.recent()] == [2, 3, 4]


async def test_hub_publish_without_loop_does_not_raise() -> None:
    hub = EventHub()
    hub.publish({"n": 1})  # loop never bound (supervisor not started)
    assert hub.recent() == [{"n": 1}]


async def test_hub_unsubscribe_is_idempotent() -> None:
    hub = EventHub()
    q = await hub.subscribe()
    hub.unsubscribe(q)
    hub.unsubscribe(q)
    assert hub._subscribers == set()


async def test_startup_binds_loop_so_worker_threads_reach_subscribers(
        app: Any, api_state: ApiState) -> None:
    shutdown = await _run_lifespan_startup(app)
    try:
        q = await api_state.hub.subscribe()
        payload = {"event_id": "from-worker-thread"}
        await asyncio.to_thread(api_state.hub.publish, payload)  # thread -> loop handoff
        assert await asyncio.wait_for(q.get(), 2.0) == payload
    finally:
        api_state.hub.unsubscribe(q)
        await shutdown()


# ======================================================================================
# GET /api/events/{id}/evidence/{which}  — path-traversal guard
# ======================================================================================
async def test_original_needs_verified_recording_and_uses_fixed_path(
        app: Any, store: EventStore, data_paths: Any) -> None:
    ev = add_event(store)
    folder = data_paths.event_dir(ev.event_id, ev.started_wall_ms)
    (folder / "original.mp4").write_bytes(b"verified")
    endpoint = f"/api/events/{ev.event_id}/evidence/original"
    assert (await _request(app, endpoint)).status_code == 404
    store.update_paths(ev.event_id, status="closed", original={"status": "saved"})
    response = await _request(app, endpoint)
    assert response.status_code == 200
    assert response.body == b"verified"


async def test_evidence_serves_file_inside_events_dir(app: Any, store: EventStore,
                                                      data_paths: Any) -> None:
    snap = data_paths.events_dir / "2024-01-01" / "event_abc" / "snapshot.jpg"
    snap.parent.mkdir(parents=True, exist_ok=True)
    snap.write_bytes(b"\xff\xd8jpeg-bytes")
    ev = add_event(store, snapshot_path=str(snap))
    r = await _request(app, f"/api/events/{ev.event_id}/evidence/snapshot")
    assert r.status_code == 200
    assert r.body == b"\xff\xd8jpeg-bytes"


async def test_evidence_rejects_path_outside_events_dir(app: Any, store: EventStore,
                                                        tmp_path: Path) -> None:
    outside = tmp_path / "secret.jpg"
    outside.write_bytes(b"do-not-serve")
    ev = add_event(store, snapshot_path=str(outside))
    r = await _request(app, f"/api/events/{ev.event_id}/evidence/snapshot")
    assert r.status_code == 404, "an absolute path outside events/ must never be served"
    assert r.body != b"do-not-serve"


async def test_evidence_rejects_parent_directory_traversal(app: Any, store: EventStore,
                                                           data_paths: Any) -> None:
    # A traversal that resolves to a real, sensitive file (the event database itself).
    traversal = data_paths.events_dir / ".." / "gorgona.db"
    assert traversal.resolve().exists()
    ev = add_event(store, snapshot_path=str(traversal))
    r = await _request(app, f"/api/events/{ev.event_id}/evidence/snapshot")
    assert r.status_code == 404
    assert r.json()["detail"] == "evidence unavailable"


async def test_evidence_missing_kind_returns_404(app: Any, store: EventStore) -> None:
    ev = add_event(store, clip_path=None)  # event has no clip recorded
    r = await _request(app, f"/api/events/{ev.event_id}/evidence/clip")
    assert r.status_code == 404
    assert r.json()["detail"] == "no such evidence"


async def test_evidence_unknown_kind_returns_404(app: Any, store: EventStore) -> None:
    ev = add_event(store)
    r = await _request(app, f"/api/events/{ev.event_id}/evidence/passwd")
    assert r.status_code == 404
    assert r.json()["detail"] == "no such evidence"


async def test_offloaded_evidence_is_served_from_the_dropbox_archive(
    app: Any, store: EventStore, data_paths: Any, api_state: ApiState, tmp_path: Path
) -> None:
    """After storage.keep_local_h only the archive copy is left; the dashboard still shows it."""
    archive_root = tmp_path / "Dropbox" / "Events"
    copy = archive_root / "2024-01-01" / "event_old" / "snapshot.jpg"
    copy.parent.mkdir(parents=True)
    copy.write_bytes(b"\xff\xd8from-dropbox")
    (tmp_path / "outside.jpg").write_bytes(b"do-not-serve")
    api_state.config.storage.backup_dir = str(archive_root)
    gone = data_paths.events_dir / "2024-01-01" / "event_old" / "snapshot.jpg"
    ev = add_event(store, snapshot_path=str(gone))
    r = await _request(app, f"/api/events/{ev.event_id}/evidence/snapshot")
    assert r.status_code == 200 and r.body == b"\xff\xd8from-dropbox"
    sneaky = add_event(store, snapshot_path=str(data_paths.events_dir / ".." / ".." /
                                                 "outside.jpg"))
    r = await _request(app, f"/api/events/{sneaky.event_id}/evidence/snapshot")
    assert r.status_code == 404, "the fallback never leaves the archive either"


async def test_offloaded_evidence_streams_from_google_drive(
    app: Any, store: EventStore, data_paths: Any, api_state: ApiState,
) -> None:
    class Remote:
        def __init__(self) -> None:
            self.closed = False

        def iter_content(self, chunk_size: int) -> Any:
            assert chunk_size <= 1 << 20
            yield b"\xff\xd8from-google-drive"

        def close(self) -> None:
            self.closed = True

    class Archive:
        def open_stream(self, relative: Path) -> Remote:
            assert relative == Path("2024-01-01/event_old/snapshot.jpg")
            return remote

    remote = Remote()
    api_state.drive_archive = Archive()  # type: ignore[assignment]
    gone = data_paths.events_dir / "2024-01-01" / "event_old" / "snapshot.jpg"
    ev = add_event(store, snapshot_path=str(gone))
    r, chunks = await _stream(app, f"/api/events/{ev.event_id}/evidence/snapshot")
    assert r.status_code == 200 and b"".join(chunks) == b"\xff\xd8from-google-drive"
    assert remote.closed


async def test_google_drive_outage_is_not_reported_as_missing_evidence(
    app: Any, store: EventStore, data_paths: Any, api_state: ApiState,
) -> None:
    class OfflineArchive:
        def open_stream(self, relative: Path) -> Any:
            raise OSError("offline")

    api_state.drive_archive = OfflineArchive()  # type: ignore[assignment]
    gone = data_paths.events_dir / "2024-01-01" / "event_old" / "snapshot.jpg"
    ev = add_event(store, snapshot_path=str(gone))
    r = await _request(app, f"/api/events/{ev.event_id}/evidence/snapshot")
    assert r.status_code == 503


async def test_evidence_missing_file_returns_404(app: Any, store: EventStore,
                                                 data_paths: Any) -> None:
    ghost = data_paths.events_dir / "2024-01-01" / "event_ghost" / "snapshot.jpg"
    ev = add_event(store, snapshot_path=str(ghost))  # inside events/, but never written
    r = await _request(app, f"/api/events/{ev.event_id}/evidence/snapshot")
    assert r.status_code == 404
    assert r.json()["detail"] == "evidence unavailable"


async def test_evidence_unknown_event_returns_404(app: Any) -> None:
    r = await _request(app, "/api/events/nope/evidence/snapshot")
    assert r.status_code == 404
    assert r.json()["detail"] == "not found"


# ======================================================================================
# Misc endpoints
# ======================================================================================
async def test_stream_unknown_camera_returns_404(app: Any) -> None:
    r = await _request(app, "/api/stream/no-such-cam")
    assert r.status_code == 404
    assert r.json()["detail"] == "no such camera"


async def test_config_excludes_root_and_camera_secrets(app: Any) -> None:
    r = await _request(app, "/api/config")
    assert r.status_code == 200
    cfg = r.json()
    assert "root" not in cfg
    assert cfg["cameras"][0]["id"] == "cam1"
    assert "password" not in cfg["cameras"][0]
    assert "username" not in cfg["cameras"][0]


# ======================================================================================
# Bearer-token auth
# ======================================================================================
async def test_token_missing_returns_401(token_app: Any) -> None:
    r = await _request(token_app, "/api/status")
    assert r.status_code == 401
    assert r.json()["detail"] == "unauthorized"


async def test_public_listener_fails_closed_without_token_even_from_loopback(app: Any) -> None:
    from gorgona.service.remote import RemoteBoundary

    response = await _request(RemoteBoundary(app), "/api/status")
    assert response.status_code == 401


async def test_public_network_response_is_view_only_without_pairing_secret(token_app: Any) -> None:
    from gorgona.service.remote import RemoteBoundary

    response = await _request(RemoteBoundary(token_app), "/api/network",
                              headers={"authorization": "Bearer s3cret"})
    assert response.status_code == 200
    assert response.json()["view_only"] is True
    assert "token" not in response.json()
    assert response.json()["local"] is False


async def test_local_network_response_never_carries_the_dashboard_key(token_app: Any) -> None:
    response = await _request(token_app, "/api/network",
                              headers={"authorization": "Bearer s3cret", "host": "127.0.0.1"})
    assert response.status_code == 200
    assert response.json()["local"] is True
    assert "token" not in response.json()
    assert b"s3cret" not in response.body


async def test_token_wrong_bearer_returns_401(token_app: Any) -> None:
    r = await _request(token_app, "/api/status", headers={"authorization": "Bearer nope"})
    assert r.status_code == 401


async def test_token_correct_bearer_is_accepted(token_app: Any) -> None:
    r = await _request(token_app, "/api/status", headers={"authorization": "Bearer s3cret"})
    assert r.status_code == 200
    assert r.json()["app"] == APP_TITLE


def _snapshot_event(store: EventStore, data_paths: Any) -> str:
    snap = data_paths.events_dir / "2024-01-01" / "event_q" / "snapshot.jpg"
    snap.parent.mkdir(parents=True, exist_ok=True)
    snap.write_bytes(b"img")
    ev = add_event(store, snapshot_path=str(snap))
    return f"/api/events/{ev.event_id}/evidence/snapshot"


async def test_media_endpoints_no_longer_accept_the_key_in_the_url(
        token_app: Any, store: EventStore, data_paths: Any) -> None:
    path = _snapshot_event(store, data_paths)
    assert (await _request(token_app, path)).status_code == 401
    leaked = await _request(token_app, path, params={"token": "s3cret"})
    assert leaked.status_code == 401
    sse, _ = await _stream(token_app, "/api/events/stream", params={"token": "s3cret"})
    assert sse.status_code == 401


async def _signed(app: Any, path: str) -> str:
    response = await _request(app, "/api/media-url", method="POST", payload={"path": path},
                              headers={"authorization": "Bearer s3cret"})
    assert response.status_code == 200, response.body
    assert response.json()["expires_in"] <= 120
    return str(response.json()["url"])


async def test_a_signed_media_url_opens_exactly_its_path(
        token_app: Any, store: EventStore, data_paths: Any) -> None:
    path = _snapshot_event(store, data_paths)
    url = await _signed(token_app, path)
    assert "s3cret" not in url
    target, _, query = url.partition("?")
    params = dict(part.split("=") for part in query.split("&"))
    ok = await _request(token_app, target, params=params)
    assert ok.status_code == 200 and ok.body == b"img"
    other = await _request(token_app, "/api/events/other/evidence/snapshot", params=params)
    assert other.status_code == 401
    tampered = {**params, "sig": params["sig"][:-1] + ("0" if params["sig"][-1] != "0" else "1")}
    assert (await _request(token_app, target, params=tampered)).status_code == 401
    longer = {**params, "exp": str(int(params["exp"]) + 1)}
    assert (await _request(token_app, target, params=longer)).status_code == 401


async def test_a_signed_media_url_expires(token_app: Any, store: EventStore, data_paths: Any,
                                          monkeypatch: pytest.MonkeyPatch) -> None:
    import gorgona.api.auth as auth_mod

    path = _snapshot_event(store, data_paths)
    url = await _signed(token_app, path)
    target, _, query = url.partition("?")
    params = dict(part.split("=") for part in query.split("&"))
    real = auth_mod.time.time
    monkeypatch.setattr(auth_mod.time, "time", lambda: real() + 121)
    assert (await _request(token_app, target, params=params)).status_code == 401


async def test_only_media_paths_can_be_signed_and_only_by_a_signed_in_caller(
        token_app: Any) -> None:
    refused = await _request(token_app, "/api/media-url", method="POST",
                             payload={"path": "/api/config"},
                             headers={"authorization": "Bearer s3cret"})
    assert refused.status_code == 400
    anonymous = await _request(token_app, "/api/media-url", method="POST",
                               payload={"path": "/api/stream/cam1"})
    assert anonymous.status_code == 401


async def test_sse_stream_accepts_bearer_and_rejects_bad_one(token_app: Any,
                                                             api_state: ApiState) -> None:
    api_state.hub.publish({"event_id": "evt-auth"})
    bad, _ = await _stream(token_app, "/api/events/stream",
                           headers={"authorization": "Bearer wrong"})
    assert bad.status_code == 401
    good, chunks = await _stream(token_app, "/api/events/stream",
                                 headers={"authorization": "Bearer s3cret"})
    assert good.status_code == 200
    assert good.content_type.startswith("text/event-stream")
    assert chunks and b"evt-auth" in chunks[0]


async def test_a_non_ascii_key_is_a_401_and_counts_as_a_failed_attempt(token_app: Any) -> None:
    for _ in range(5):
        response = await _request(token_app, "/api/session", method="POST",
                                  payload={"token": "é"})
        assert response.status_code == 401
    blocked = await _request(token_app, "/api/session", method="POST",
                             payload={"token": "s3cret"})
    assert blocked.status_code == 429


async def test_a_non_ascii_bearer_or_csrf_header_is_a_401(token_app: Any) -> None:
    bearer = await _request(token_app, "/api/status", headers={"authorization": "Bearer é"})
    assert bearer.status_code == 401
    write = await _request(token_app, "/api/network/token", method="POST",
                           payload={"name": "x"}, headers={"x-gorgona-token": "é"})
    assert write.status_code == 401


# ---------------------------------------------------------------------------------------
# Paired devices: one personal access link, revocable individually
# ---------------------------------------------------------------------------------------
async def test_pairing_a_device_returns_a_named_code_once(token_app: Any) -> None:
    response = await _request(token_app, "/api/network/token", method="POST",
                              payload={"name": "Alex phone"},
                              headers={"x-gorgona-token": "s3cret"})
    assert response.status_code == 200
    body = response.json()
    assert body["name"] == "Alex phone"
    assert body["token"] and body["id"]


async def test_each_paired_device_is_listed_without_its_secret(token_app: Any) -> None:
    for name in ("Alex phone", "Kids tablet"):
        created = await _request(token_app, "/api/network/token", method="POST",
                                 payload={"name": name},
                                 headers={"x-gorgona-token": "s3cret"})
        secret = created.json()["token"]

    listed = await _request(token_app, "/api/network/tokens",
                            headers={"x-gorgona-token": "s3cret",
                                     "authorization": "Bearer s3cret"})
    assert listed.status_code == 200
    devices = listed.json()["devices"]
    assert [d["name"] for d in devices] == ["Alex phone", "Kids tablet"]
    assert secret not in listed.text, "the listing must never echo a code back"


async def test_revoking_one_device_leaves_the_others(token_app: Any) -> None:
    keep = await _request(token_app, "/api/network/token", method="POST",
                          payload={"name": "Alex phone"},
                          headers={"x-gorgona-token": "s3cret"})
    drop = await _request(token_app, "/api/network/token", method="POST",
                          payload={"name": "Lost phone"},
                          headers={"x-gorgona-token": "s3cret"})

    gone = await _request(token_app, f"/api/network/tokens/{drop.json()['id']}",
                          method="DELETE", headers={"x-gorgona-token": "s3cret"})
    assert gone.status_code == 200

    listed = await _request(token_app, "/api/network/tokens",
                            headers={"x-gorgona-token": "s3cret",
                                     "authorization": "Bearer s3cret"})
    remaining = [d["id"] for d in listed.json()["devices"]]
    assert remaining == [keep.json()["id"]]


async def test_revoking_an_unknown_device_is_a_404(token_app: Any) -> None:
    response = await _request(token_app, "/api/network/tokens/nope", method="DELETE",
                              headers={"x-gorgona-token": "s3cret"})
    assert response.status_code == 404


async def test_pairing_requires_write_rights(token_app: Any) -> None:
    """A guest holding an access link must not be able to mint more links."""
    response = await _request(token_app, "/api/network/token", method="POST",
                              payload={"name": "Sneaky"},
                              headers={"authorization": "Bearer s3cret"})
    assert response.status_code == 401


# ---------------------------------------------------------------------------------------
# Live view: an unchanged frame is not sent again
# ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("connection,origin,video", [
    ("internet", "https://camera.example:8843", True),
    ("control", "https://control.example", False),
])
async def test_permanent_access_link_uses_verified_connection(
    token_app, api_state, connection, origin, video,
) -> None:
    api_state.remote = SimpleNamespace(status={"ready": True, "url": "https://camera.example:8843/"})
    api_state.tunnel = SimpleNamespace(status={"ready": True, "url": "https://control.example"})
    response = await _request(token_app, "/api/network/links", method="POST",
                              payload={"name": " Alice phone ", "connection": connection},
                              headers={"x-gorgona-token": "s3cret"})
    assert response.status_code == 200
    link = response.json()
    assert link["url"].startswith(origin + "/#pair=")
    assert link["expires"] == 0 and link["access"] == "view"
    assert link["name"] == "Alice phone" and link["video_available"] is video
    assert response.headers["cache-control"] == "no-store"
    secret = link["url"].split("#pair=", 1)[1]
    entry = api_state.auth._match_guest(secret)
    assert entry is not None and entry.connection == connection and not entry.owner
    stored = api_state.auth.tokens_file.read_text(encoding="utf-8")
    assert secret not in stored and link["url"] not in stored
    duplicate = await _request(token_app, "/api/network/links", method="POST",
                               payload={"name": "alice phone", "connection": connection},
                               headers={"x-gorgona-token": "s3cret"})
    assert duplicate.status_code == 409 and len(api_state.auth.guests) == 1


async def test_permanent_lan_link_rejects_unassigned_addresses(token_app, api_state, monkeypatch):
    api_state.config.dashboard.lan_enabled = True
    monkeypatch.setattr("gorgona.service.network.lan_addresses",
                        lambda: [{"address": "10.0.0.4", "interface": "Ethernet"}])
    for address, expected in [("evil.example", 422), ("10.0.0.4", 200)]:
        response = await _request(token_app, "/api/network/links", method="POST",
                                  payload={"name": "Bob", "connection": "lan", "address": address},
                                  headers={"x-gorgona-token": "s3cret"})
        assert response.status_code == expected
        if expected == 200:
            assert response.json()["url"].startswith("http://10.0.0.4:8765/#pair=")
    assert len(api_state.auth.guests) == 1


async def test_unavailable_link_connection_does_not_create_credential(token_app, api_state):
    response = await _request(token_app, "/api/network/links", method="POST",
                              payload={"name": "Nobody", "connection": "internet"},
                              headers={"x-gorgona-token": "s3cret"})
    assert response.status_code == 409 and not api_state.auth.guests


async def test_access_link_guest_cannot_create_or_revoke(token_app, api_state):
    identifier, secret = api_state.auth.create_guest_token("Guest")
    login = await _request(token_app, "/api/session", method="POST", payload={"token": secret})
    cookie = login.headers["set-cookie"].split(";", 1)[0]
    headers = {"cookie": cookie, "x-gorgona-token": login.json()["csrf"]}
    for path, method, body in [("/api/network/links", "POST",
                               {"name": "Intruder", "connection": "lan"}),
                               (f"/api/network/tokens/{identifier}", "DELETE", None)]:
        refused = await _request(token_app, path, method=method, payload=body, headers=headers)
        assert refused.status_code == 403
    revoked = await _request(token_app, f"/api/network/tokens/{identifier}", method="DELETE",
                             headers={"x-gorgona-token": "s3cret"})
    assert revoked.status_code == 200
    denied = await _request(token_app, "/api/status", headers={"cookie": cookie})
    assert denied.status_code == 401
    relogin = await _request(token_app, "/api/session", method="POST", payload={"token": secret})
    assert relogin.status_code == 401


@pytest.mark.parametrize("path", ["/api/network/qr", "/api/network/remote-qr"])
async def test_qr_generation_is_retired(token_app, path):
    response = await _request(token_app, path, headers={"authorization": "Bearer s3cret"})
    assert response.status_code == 410
    assert response.content_type.startswith("application/json")


def snapshot_pipeline(seq: int) -> SimpleNamespace:
    pipe = fake_pipeline()
    pipe.latest_jpeg = lambda: b"\xff\xd8jpeg\xff\xd9"
    pipe.latest_jpeg_with_seq = lambda: (b"\xff\xd8jpeg\xff\xd9", seq)
    return pipe


async def test_snapshot_carries_the_frame_number(api_state: ApiState, app: Any) -> None:
    api_state.pipelines["cam1"] = snapshot_pipeline(41)
    r = await _request(app, "/api/snapshot/cam1")
    assert r.status_code == 200
    assert r.headers.get("etag") == '"41"'


async def test_snapshot_of_a_frame_already_shown_is_a_304(api_state: ApiState, app: Any) -> None:
    """Five cameras polled many times a second must not re-download unchanged pictures."""
    api_state.pipelines["cam1"] = snapshot_pipeline(41)
    r = await _request(app, "/api/snapshot/cam1", headers={"if-none-match": '"41"'})
    assert r.status_code == 304
    assert r.body == b""


async def test_snapshot_waits_for_the_next_frame(api_state: ApiState, app: Any) -> None:
    """A request for a picture the dashboard already has is answered by the next frame."""
    frames = iter([41, 41, 41, 42])
    pipe = fake_pipeline()
    pipe.latest_jpeg_with_seq = lambda: (b"\xff\xd8new\xff\xd9", next(frames, 42))
    api_state.pipelines["cam1"] = pipe
    started = time.monotonic()
    r = await _request(app, "/api/snapshot/cam1", headers={"if-none-match": '"41"'})
    assert r.status_code == 200
    assert r.headers.get("etag") == '"42"'
    assert time.monotonic() - started < 0.9, "the frame is sent as soon as it exists"


async def test_snapshot_of_a_newer_frame_is_sent(api_state: ApiState, app: Any) -> None:
    api_state.pipelines["cam1"] = snapshot_pipeline(42)
    r = await _request(app, "/api/snapshot/cam1", headers={"if-none-match": '"41"'})
    assert r.status_code == 200
    assert r.headers.get("etag") == '"42"'


async def test_the_home_screen_app_starts_at_the_code_it_was_installed_with(app: Any) -> None:
    """Otherwise an iPhone asks for the key at every launch: its storage is not Safari's."""
    code = "Yl9-aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789_x"
    r = await _request(app, "/manifest.webmanifest", params={"code": code})
    assert r.status_code == 200
    assert "manifest+json" in r.content_type
    assert r.json()["start_url"] == f"/#pair={code}"


async def test_a_manifest_without_a_code_leaves_the_open_page_as_the_start(app: Any) -> None:
    """No start_url means the phone bookmarks the page in front of it - the QR link itself."""
    for params in ({}, {"code": "short"}, {"code": "not a code!"}):
        r = await _request(app, "/manifest.webmanifest", params=params)
        assert r.status_code == 200, params
        assert "start_url" not in r.json(), params
        assert r.json()["scope"] == "/"


async def test_the_service_worker_is_served_from_the_root_with_its_scope(app: Any) -> None:
    """A worker under /static/ cannot control the dashboard a notification should focus."""
    r = await _request(app, "/sw.js")
    assert r.status_code == 200
    assert r.headers["service-worker-allowed"] == "/"
    assert "javascript" in r.headers["content-type"]


async def test_the_full_resolution_still_is_served_as_evidence(api_state: ApiState, app: Any,
                                                               data_paths: Any) -> None:
    """It is taken after the event was stored, so it lives in the metadata, not a column."""
    directory = data_paths.events_dir / "2024-01-01" / "event_full"
    directory.mkdir(parents=True, exist_ok=True)
    still = directory / "full.jpg"
    still.write_bytes(b"\xff\xd8jpeg\xff\xd9")
    ev = add_event(api_state.store)
    api_state.store.update_metadata(ev.event_id, {"full_path": str(still)})
    r = await _request(app, f"/api/events/{ev.event_id}/evidence/full")
    assert r.status_code == 200
    missing = await _request(app, "/api/events/nope/evidence/full")
    assert missing.status_code == 404


# ---------------------------------------------------------------------------------------
# Search: the owner's words, understood locally
# ---------------------------------------------------------------------------------------
def _stored(store: EventStore, **kwargs: Any) -> Event:
    ev = Event(camera_id=kwargs.pop("camera_id", "cam1"),
               camera_name=kwargs.pop("camera_name", "Cam One"),
               type=kwargs.pop("type", EventType.VEHICLE_DETECTED),
               severity=kwargs.pop("severity", Severity.WARNING),
               started_wall_ms=kwargs.pop("started_wall_ms", wall_ms()), **kwargs)
    store.insert(ev, created_wall_ms=ev.started_wall_ms)
    return ev


async def test_search_reads_the_words_and_says_what_it_understood(
    api_state: ApiState, app: Any
) -> None:
    red = _stored(api_state.store, object_class="car", metadata={"summary": "a red car"})
    _stored(api_state.store, object_class="car", metadata={"summary": "a white car"})
    _stored(api_state.store, type=EventType.PERSON_DETECTED, object_class="person",
            metadata={"summary": "a person in a red top"})
    r = await _request(app, "/api/events/search", params={"q": "красная машина"})
    assert r.status_code == 200
    body = r.json()
    assert [e["event_id"] for e in body["events"]] == [red.event_id]
    assert body["parsed"]["type"] == "vehicle_detected"
    assert body["parsed"]["colours"] == ["red"]


async def test_search_finds_a_plate(api_state: ApiState, app: Any) -> None:
    car = _stored(api_state.store, object_class="car",
                  metadata={"summary": "a white car, plate 93TGCY"})
    r = await _request(app, "/api/events/search", params={"q": "93TGCY"})
    assert [e["event_id"] for e in r.json()["events"]] == [car.event_id]


async def test_a_filter_chosen_in_the_dashboard_wins_over_the_words(
    api_state: ApiState, app: Any
) -> None:
    person = _stored(api_state.store, type=EventType.PERSON_DETECTED, object_class="person",
                     metadata={"summary": "a person in a red top"})
    _stored(api_state.store, object_class="car", metadata={"summary": "a red car"})
    r = await _request(app, "/api/events/search",
                       params={"q": "red car", "type": "person_detected"})
    assert [e["event_id"] for e in r.json()["events"]] == [person.event_id]


async def test_search_by_camera_name(api_state: ApiState, app: Any) -> None:
    from gorgona.config.schema import CameraConfig

    api_state.config.cameras.append(
        CameraConfig(id="driveway", name="Driveway", kind="synthetic"))
    wanted = _stored(api_state.store, camera_id="driveway", camera_name="Driveway",
                     object_class="car", metadata={"summary": "a car"})
    _stored(api_state.store, object_class="car", metadata={"summary": "a car"})
    r = await _request(app, "/api/events/search", params={"q": "car in the driveway"})
    assert [e["event_id"] for e in r.json()["events"]] == [wanted.event_id]
    assert r.json()["parsed"]["camera"] == "Driveway"


async def test_search_rejects_unknown_filters_like_the_event_list(app: Any) -> None:
    r = await _request(app, "/api/events/search", params={"q": "car", "type": "nonsense"})
    assert r.status_code == 400
    r = await _request(app, "/api/events/search", params={"q": "car", "severity": "nope"})
    assert r.status_code == 400


async def test_search_is_not_taken_for_an_event_id(app: Any) -> None:
    """Declared before /api/events/{event_id}; otherwise "search" would 404 as an id."""
    r = await _request(app, "/api/events/search")
    assert r.status_code == 200
    assert "events" in r.json()


async def test_search_needs_a_session_when_auth_is_on(token_app: Any) -> None:
    r = await _request(token_app, "/api/events/search", params={"q": "car"})
    assert r.status_code == 401


# ---------------------------------------------------------------------------------------
# False alarms: the owner corrects the detector
# ---------------------------------------------------------------------------------------
OWNER = {"x-gorgona-token": "s3cret", "authorization": "Bearer s3cret"}


class _Pipe:
    """Stands in for a running camera: records the rules pushed to it."""

    def __init__(self, size: tuple[int, int] | None = (640, 360)) -> None:
        self.size = size
        self.added: list[Any] = []
        self.removed: list[str] = []

    def latest_frame_size(self) -> tuple[int, int] | None:
        return self.size

    def add_suppression(self, rule: Any) -> None:
        self.added.append(rule)

    def remove_suppression(self, rule_id: str) -> None:
        self.removed.append(rule_id)


def _grill(store: EventStore, **metadata: Any) -> Event:
    return _stored(store, object_class="car", bbox=BBox(64.0, 180.0, 192.0, 270.0),
                   metadata={"summary": "a grey car", **metadata})


async def test_marking_a_false_alarm_remembers_the_place(api_state: ApiState,
                                                         token_app: Any) -> None:
    pipe = _Pipe()
    api_state.pipelines["cam1"] = pipe  # type: ignore[assignment]
    ev = _grill(api_state.store, frame_size=[640, 360])
    r = await _request(token_app, f"/api/events/{ev.event_id}/false-alarm", method="POST",
                       payload={"reason": "the grill"}, headers=OWNER)
    assert r.status_code == 200
    rule_id = r.json()["rule_id"]
    assert rule_id

    stored = api_state.store.list_suppression_rules()
    assert len(stored) == 1
    rule = stored[0]
    assert (rule["camera_id"], rule["kind"], rule["label"]) == ("cam1", "vehicle", "car")
    assert (rule["x1"], rule["y1"], rule["x2"], rule["y2"]) == (0.1, 0.5, 0.3, 0.75)
    assert rule["reason"] == "the grill"
    # The running camera learns it at once.
    assert [r.rule_id for r in pipe.added] == [rule_id]
    # And the event says so.
    meta = api_state.store.get(ev.event_id)["metadata"]  # type: ignore[index]
    assert meta["false_alarm"] is True and meta["suppression_rule_id"] == rule_id


async def test_marking_twice_makes_one_rule(api_state: ApiState, token_app: Any) -> None:
    ev = _grill(api_state.store, frame_size=[640, 360])
    for _ in range(2):
        r = await _request(token_app, f"/api/events/{ev.event_id}/false-alarm", method="POST",
                           payload={}, headers=OWNER)
        assert r.status_code == 200
    assert len(api_state.store.list_suppression_rules()) == 1


async def test_an_older_event_is_measured_against_the_live_stream(
    api_state: ApiState, token_app: Any
) -> None:
    """Events stored before the frame size was recorded use the camera's current stream."""
    api_state.pipelines["cam1"] = _Pipe((640, 360))  # type: ignore[assignment]
    ev = _grill(api_state.store)  # no frame_size in its metadata
    r = await _request(token_app, f"/api/events/{ev.event_id}/false-alarm", method="POST",
                       payload={}, headers=OWNER)
    assert r.json()["rule_id"]
    assert api_state.store.list_suppression_rules()[0]["x2"] == 0.3


async def test_an_event_with_no_place_is_marked_but_silences_nothing(
    api_state: ApiState, token_app: Any
) -> None:
    ev = _stored(api_state.store, type=EventType.CAMERA_MOVED, severity=Severity.HIGH)
    r = await _request(token_app, f"/api/events/{ev.event_id}/false-alarm", method="POST",
                       payload={}, headers=OWNER)
    assert r.status_code == 200
    assert r.json()["rule_id"] is None
    assert api_state.store.list_suppression_rules() == []
    assert api_state.store.get(ev.event_id)["metadata"]["false_alarm"] is True  # type: ignore[index]


async def test_marking_an_unknown_event_is_a_404(token_app: Any) -> None:
    r = await _request(token_app, "/api/events/nope/false-alarm", method="POST",
                       payload={}, headers=OWNER)
    assert r.status_code == 404


async def test_marking_needs_the_owner(api_state: ApiState, token_app: Any) -> None:
    ev = _grill(api_state.store, frame_size=[640, 360])
    r = await _request(token_app, f"/api/events/{ev.event_id}/false-alarm", method="POST",
                       payload={})
    assert r.status_code in (401, 403)
    assert api_state.store.list_suppression_rules() == []


async def test_marked_places_are_listed_with_their_camera(api_state: ApiState,
                                                          token_app: Any) -> None:
    ev = _grill(api_state.store, frame_size=[640, 360])
    await _request(token_app, f"/api/events/{ev.event_id}/false-alarm", method="POST",
                   payload={}, headers=OWNER)
    r = await _request(token_app, "/api/suppressions", headers=OWNER)
    assert r.status_code == 200
    rules = r.json()["rules"]
    assert [(x["camera_name"], x["label"]) for x in rules] == [("Cam One", "car")]


async def test_taking_a_mark_back_watches_the_place_and_unmarks_the_event(
    api_state: ApiState, token_app: Any
) -> None:
    pipe = _Pipe()
    api_state.pipelines["cam1"] = pipe  # type: ignore[assignment]
    ev = _grill(api_state.store, frame_size=[640, 360])
    marked = await _request(token_app, f"/api/events/{ev.event_id}/false-alarm", method="POST",
                            payload={}, headers=OWNER)
    rule_id = marked.json()["rule_id"]

    r = await _request(token_app, f"/api/suppressions/{rule_id}", method="DELETE",
                       headers=OWNER)
    assert r.status_code == 200
    assert api_state.store.list_suppression_rules() == []
    assert pipe.removed == [rule_id]
    meta = api_state.store.get(ev.event_id)["metadata"]  # type: ignore[index]
    assert "false_alarm" not in meta and "suppression_rule_id" not in meta
    assert meta["summary"] == "a grey car", "the rest of the event is left alone"

    again = await _request(token_app, f"/api/suppressions/{rule_id}", method="DELETE",
                           headers=OWNER)
    assert again.status_code == 404


async def test_the_remote_view_cannot_mark_or_list(api_state: ApiState, token_app: Any) -> None:
    """Phones outside the house only watch; correcting the detector stays at home."""
    from gorgona.service.remote import RemoteBoundary

    ev = _grill(api_state.store, frame_size=[640, 360])
    remote = RemoteBoundary(token_app)
    r = await _request(remote, f"/api/events/{ev.event_id}/false-alarm", method="POST",
                       payload={}, headers=OWNER)
    assert r.status_code == 403
    r = await _request(remote, "/api/suppressions", headers=OWNER)
    assert r.status_code == 403
    # Searching is watching, and allowed.
    r = await _request(remote, "/api/events/search", params={"q": "car"}, headers=OWNER)
    assert r.status_code == 200



async def test_every_response_carries_a_strict_content_security_policy(token_app: Any) -> None:
    from gorgona.api.auth import CONTENT_SECURITY_POLICY

    for path in ("/", "/api/session", "/api/events"):
        response = await _request(token_app, path)
        assert response.headers.get("content-security-policy") == CONTENT_SECURITY_POLICY, path
    for directive in ("script-src 'self'", "style-src 'self'", "object-src 'none'",
                      "frame-ancestors 'none'", "base-uri 'none'"):
        assert directive in CONTENT_SECURITY_POLICY
    assert "unsafe-inline" not in CONTENT_SECURITY_POLICY
    assert "unsafe-eval" not in CONTENT_SECURITY_POLICY


async def test_marking_false_alarm_is_atomic(api_state: ApiState, token_app: Any) -> None:
    import asyncio

    ev = _grill(api_state.store, frame_size=[640, 360])
    responses = await asyncio.gather(*(
        _request(token_app, f"/api/events/{ev.event_id}/false-alarm", method="POST",
                 payload={}, headers=OWNER) for _ in range(12)))
    assert all(r.status_code == 200 for r in responses)
    rules = api_state.store.list_suppression_rules()
    assert len(rules) == 1
    assert {r.json()["rule_id"] for r in responses} == {rules[0]["rule_id"]}


async def test_hub_replay_has_a_single_boundary_and_reports_overflow():
    hub = EventHub()
    hub.bind_loop(asyncio.get_running_loop())
    hub.publish({"n": 1})
    q, history = hub.subscribe_with_history()
    assert history == [{"n": 1}]
    hub.publish({"n": 2})
    await asyncio.sleep(0)
    assert q.get_nowait() == {"n": 2}
    assert q.empty()
    for i in range(101):
        hub.publish({"n": i})
    await asyncio.sleep(0)
    assert hub.take_gap(q)
    assert not hub.take_gap(q)
    assert q.qsize() == 1 and q.get_nowait() == {"n": 100}
    hub.unsubscribe(q)


async def test_expired_exception_can_be_renewed(api_state: ApiState, token_app: Any) -> None:
    store = api_state.store
    event = _grill(store, frame_size=[640, 360])
    url = f"/api/events/{event.event_id}"
    first = await _request(token_app, url + "/false-alarm", method="POST",
                           payload={}, headers=OWNER)
    with store._lock, store._conn:
        store._conn.execute("UPDATE suppression_rules SET expires_wall_ms = 1")
    detail = await _request(token_app, url, headers=OWNER)
    assert detail.json()["suppression_active"] is False
    rules = await _request(token_app, "/api/suppressions", headers=OWNER)
    assert rules.json()["rules"] == []
    new = await _request(token_app, url + "/false-alarm", method="POST", payload={}, headers=OWNER)
    assert first.json()["rule_id"] != new.json()["rule_id"]
    assert (await _request(token_app, url, headers=OWNER)).json()["suppression_active"] is True


async def test_stream_resume_or_request_fresh_history(app: Any, api_state: ApiState) -> None:
    hub = api_state.hub
    hub.publish({"event_id": "first"})
    path = "/api/events/stream"
    _, chunks = await _stream(app, path)
    cursor = chunks[0].decode().splitlines()[0].removeprefix("id: ")
    hub.publish({"event_id": "second"})
    _, chunks = await _stream(app, path, headers={"last-event-id": cursor})
    assert b"second" in chunks[0] and b"first" not in chunks[0]
    for n in range(55):
        hub.publish({"n": n})
    _, chunks = await _stream(app, path, headers={"last-event-id": cursor})
    assert chunks[0].startswith(b"event: reset\nid:\n")
