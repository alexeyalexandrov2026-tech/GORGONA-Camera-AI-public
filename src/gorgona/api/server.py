"""FastAPI application: dashboard + JSON API + MJPEG live stream + SSE event feed.

Binds to localhost by default. A paired browser holds an HttpOnly session cookie, which <img>,
<video> and EventSource send on their own; scripts use a bearer token. A client that can do
neither (a media player given a clip link) asks ``POST /api/media-url`` for a signed URL that
names one path and expires within two minutes. The dashboard key is never put in a URL.
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
import re
import secrets
import time
import uuid
from pathlib import Path
from typing import Any, Literal

import requests
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..brain.evidence import MAX_SNAPSHOT_BYTES, selected_crop
from ..brain.records import CorrectionRecord, CorrectionReview, decision_id
from ..config.secrets import get_secret
from ..core.clock import wall_ms
from ..core.types import Event, EventType, Severity
from ..obs.health import HEALTH
from ..obs.metrics import METRICS
from ..obs.system import gpu_info, host_info
from ..storage.db import THREAT_LEVELS, VALID_SEVERITIES, VALID_TYPES
from ..version import APP_TITLE, __version__
from .state import ApiState

_STATIC = Path(__file__).parent / "static"
# Pairing codes are secrets.token_urlsafe(32); nothing else belongs in a start URL.
CODE_PATTERN = re.compile(r"[A-Za-z0-9_-]{16,128}")
SNAPSHOT_WAIT_S = 1.0  # longest a live-view request waits for a newer frame
SNAPSHOT_POLL_S = 0.005
LIVE_READY_WAIT_S = 5.0  # a just-started camera needs a key frame before video can begin
LIVE_READY_POLL_S = 0.1
HD_READY_WAIT_S = 15.0  # login, the recorder's next key frame and encoder start-up


# Paths a signed media URL may name: read-only media, never JSON API or settings.
SIGNABLE_MEDIA = re.compile(
    r"/api/events/[A-Za-z0-9_-]{1,64}/evidence/(snapshot|before|after|full|clip|original)"
    r"|/api/stream/[A-Za-z0-9_.-]{1,64}"
)


class MediaUrl(BaseModel):
    path: str = Field(min_length=1, max_length=200)


class Login(BaseModel):
    token: str


class NetworkChange(BaseModel):
    enabled: bool


class FalseAlarm(BaseModel):
    reason: str = Field("", max_length=200)


class Verdict(BaseModel):
    """The owner's word on an event's threat level; None takes it back."""

    verdict: Literal["benign", "threat"] | None = None


class DecisionCorrection(BaseModel):
    """An explicit owner correction; sharing is opt-in for this individual record."""

    correction_id: uuid.UUID = Field(default_factory=uuid.uuid4)
    corrected_label: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_ -]*$")
    note: str = Field("", max_length=500)
    share_for_learning: bool = False


class CorrectionValidation(BaseModel):
    """A separate human curation decision; never mutates the original correction."""

    review_id: uuid.UUID = Field(default_factory=uuid.uuid4)
    status: Literal["validated", "rejected"]
    note: str = Field("", max_length=500)


def _review_snapshot(state: ApiState, row: dict[str, Any]) -> bytes:
    """Read only this event's still, from the bounded local spool or its verified Drive receipt."""
    source = row.get("snapshot_path")
    if not isinstance(source, str) or not source or state.paths is None:
        raise ValueError("event snapshot is unavailable")
    root = state.paths.events_dir.resolve()
    path = Path(source).resolve()
    if not path.is_relative_to(root):
        raise ValueError("event snapshot is outside the evidence store")
    if path.is_file():
        with path.open("rb") as handle:
            content = handle.read(MAX_SNAPSHOT_BYTES + 1)
        if len(content) > MAX_SNAPSHOT_BYTES:
            raise ValueError("event snapshot is too large")
        return content
    if state.drive_archive is None:
        raise ValueError("event snapshot is unavailable")
    remote = state.drive_archive.open_stream(path.relative_to(root))
    try:
        parts: list[bytes] = []
        size = 0
        for part in remote.iter_content(chunk_size=1 << 16):
            size += len(part)
            if size > MAX_SNAPSHOT_BYTES:
                raise ValueError("event snapshot is too large")
            parts.append(part)
        return b"".join(parts)
    finally:
        remote.close()


class NewDevice(BaseModel):
    """A phone or tablet being paired; the name is what the owner sees in the list."""

    name: str = ""
    owner: bool = False  # the owner's own phone: full rights, from anywhere


def create_app(state: ApiState) -> FastAPI:
    app = FastAPI(title=APP_TITLE, version=__version__, docs_url=None, redoc_url=None)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            {"detail": [{"loc": e["loc"], "msg": e["msg"]} for e in exc.errors()]}, status_code=422
        )

    from .auth import SIGNED_URL_TTL_S, DashboardAuth, SecurityHeaders
    from .cameras import build_router

    if state.auth is None:
        state.auth = DashboardAuth(
            get_secret("GORGONA_DASHBOARD_TOKEN"),
            state.paths.data_dir if state.paths else None,
        )
    auth = state.auth
    check_token = auth.require
    require = auth.require
    app.include_router(build_router(state, auth))
    from .access_links import build_router as build_access_links_router

    app.include_router(build_access_links_router(state, auth))
    from .alerts import build_router as build_alerts_router

    app.include_router(build_alerts_router(state, auth))
    from .security import build_router as build_security_router

    app.include_router(build_security_router(state, auth))

    app.add_middleware(SecurityHeaders)

    @app.get("/api/session")
    def session(request: Request, response: Response) -> dict[str, Any]:
        return auth.bootstrap(request, response)

    @app.post("/api/session")
    def login(body: Login, request: Request, response: Response) -> dict[str, Any]:
        return auth.login(request, response, body.token)

    @app.post("/api/media-url")
    def media_url(body: MediaUrl, request: Request) -> dict[str, Any]:
        """A short-lived signed URL for one media path, for clients without the session cookie."""
        auth.require(request)
        if not SIGNABLE_MEDIA.fullmatch(body.path):
            raise HTTPException(400, "only event evidence and live MJPEG can be signed")
        return {"url": auth.sign_url(body.path), "expires_in": SIGNED_URL_TTL_S}

    @app.get("/api/network")
    def network(request: Request) -> dict[str, Any]:
        from ..service.network import lan_addresses
        from .auth import local_request

        auth.require(request)
        local = local_request(request)
        via_internet = bool(request.scope.get("gorgona_remote"))
        owner = auth.is_owner(request)
        return {
            "enabled": state.config.dashboard.lan_enabled,
            "local": local,
            # Through the internet, only the owner's own phone may do more than watch.
            "view_only": via_internet and not owner,
            "via_internet": via_internet,
            "owner": owner,
            "addresses": lan_addresses() if local else [],
            "port": state.config.dashboard.port,
            # The dashboard key is never sent to a browser, not even a local one: devices are
            # added with revocable access links (POST /api/network/links).
            "remote": (state.remote.status if state.remote else
                       {"enabled": False, "ready": False, "url": ""}),
            "tunnel": (state.tunnel.status if state.tunnel else
                       {"enabled": False, "ready": False, "url": ""}),
            "via_tunnel": bool(request.scope.get("gorgona_tunnel")),
        }

    @app.post("/api/network")
    def change_network(body: NetworkChange, request: Request) -> dict[str, bool]:
        from .auth import local_request

        auth.require_write(request)
        if not local_request(request):
            raise HTTPException(403, "change network access on the monitoring computer")
        if state.control is None:
            raise HTTPException(503, "camera management unavailable")
        try:
            state.control.set_lan(body.enabled)
        except (OSError, TimeoutError) as exc:
            raise HTTPException(409, "Windows firewall change failed or was not approved") from exc
        return {"enabled": body.enabled, "reconnecting": True}

    @app.get("/api/network/qr")
    @app.get("/api/network/remote-qr")
    def retired_qr(request: Request) -> Response:
        auth.require(request)
        raise HTTPException(410, "QR access has been removed; use a named access link")

    @app.post("/api/network/token")
    def create_network_token(body: NewDevice, request: Request) -> JSONResponse:
        """Pair one more device. The secret is returned here and never retrievable again."""
        from .auth import local_request

        auth.require_write(request)
        if body.owner and not local_request(request):
            # An owner code opens everything from anywhere; it is made at the computer itself.
            raise HTTPException(403, "an owner code can only be made on the computer itself")
        token_id, secret = auth.create_guest_token(body.name, owner=body.owner)
        return JSONResponse({"id": token_id, "name": body.name.strip(), "token": secret,
                             "owner": body.owner})

    @app.get("/api/network/tokens")
    def list_network_tokens(request: Request) -> JSONResponse:
        auth.require_write(request)
        return JSONResponse({"devices": auth.list_guest_tokens()})

    @app.delete("/api/network/tokens/{token_id}")
    def revoke_network_token(token_id: str, request: Request) -> JSONResponse:
        """Cut off a single device; every other paired phone keeps working."""
        auth.require_write(request)
        if not auth.revoke_guest_token(token_id):
            raise HTTPException(404, "no such device")
        return JSONResponse({"revoked": token_id})

    # -- Web Push subscription management -----------------------------------------------
    def _get_webpush() -> Any:
        """The push notifier, created on first use if the supervisor did not supply one."""
        if state.webpush is None:
            from ..alerting.webpush import WebPushNotifier

            data_dir = state.paths.data_dir if state.paths else None
            if not data_dir:
                raise HTTPException(503, "Web Push is unavailable without a data directory")
            state.webpush = WebPushNotifier(data_dir)
        return state.webpush

    from .phone_pair import build_router as phone_pair_router

    app.include_router(phone_pair_router(auth, _get_webpush))

    @app.get("/api/push/vapid-key")
    def push_vapid_key(request: Request) -> JSONResponse:
        auth.require(request)
        wp = _get_webpush()
        if not wp.vapid_public_key:
            raise HTTPException(503, "Web Push unavailable")
        return JSONResponse({"publicKey": wp.vapid_public_key})

    @app.post("/api/push/subscribe")
    async def push_subscribe(request: Request) -> JSONResponse:
        device_id = auth.require_write(request, allow_guest=True)
        wp = _get_webpush()
        body = await request.json()
        if not isinstance(body, dict) or not body.get("endpoint"):
            raise HTTPException(400, "missing endpoint")
        try:
            subscription = {"endpoint": body["endpoint"], "keys": body.get("keys")}
            if device_id:
                subscription["guest_id"] = device_id
            if wp.add_subscription(subscription) is False:
                raise HTTPException(503, "push unavailable or subscription limit reached")
        except OSError:
            raise HTTPException(503, "could not save subscription") from None
        except ValueError:
            raise HTTPException(400, "unsupported push destination") from None
        wp.report_health()
        return JSONResponse({"ok": True})

    @app.post("/api/push/unsubscribe")
    async def push_unsubscribe(request: Request) -> JSONResponse:
        # Only the endpoint supplied is removed, and endpoints are per-browser and
        # unguessable, so this cannot be used to silence somebody else.
        auth.require_write(request, allow_guest=True)
        wp = _get_webpush()
        body = await request.json()
        endpoint = body.get("endpoint", "")
        if not endpoint:
            raise HTTPException(400, "missing endpoint")
        try:
            wp.remove_subscription(endpoint)
        except OSError:
            raise HTTPException(503, "could not save subscriptions") from None
        wp.report_health()
        return JSONResponse({"ok": True})

    @app.get("/api/snapshot/{camera_id}")
    async def snapshot(camera_id: str, request: Request) -> Response:
        auth.require(request)
        pipe = state.pipelines.get(camera_id)
        if not pipe:
            raise HTTPException(404, "camera unavailable")
        reader = getattr(pipe, "latest_jpeg_with_seq", None)
        read = reader or (lambda: (pipe.latest_jpeg(), 0))
        jpeg, seq = read()
        if not jpeg:
            raise HTTPException(503, "waiting for first frame")
        # The frame number lets the dashboard say which picture it already shows. Rather than
        # answer "unchanged" at once, hold the request until the next frame exists: the
        # dashboard asks again straight away, so every frame reaches it the moment it is ready
        # instead of whenever the next poll happens to land (4-6 of 10 fps did, 16 September).
        known = request.headers.get("if-none-match")
        if seq and known == f'"{seq}"':
            deadline = asyncio.get_running_loop().time() + SNAPSHOT_WAIT_S
            while known == f'"{seq}"' and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(SNAPSHOT_POLL_S)
                jpeg, seq = read()
        tag = f'"{seq}"'
        if seq and known == tag:
            return Response(status_code=304, headers={"ETag": tag})
        return Response(jpeg, media_type="image/jpeg", headers={"ETag": tag} if seq else None)

    @app.get("/api/overlay")
    def overlay(request: Request) -> JSONResponse:
        """Detection boxes for every camera, drawn by the dashboard over its live video."""
        auth.require(request)
        boxes = {
            cid: pipe.overlay()
            for cid, pipe in list(state.pipelines.items())
            if callable(getattr(pipe, "overlay", None))
        }
        return JSONResponse(boxes, headers={"Cache-Control": "no-store"})

    # Open live views, keyed by (camera, quality). Checked and changed only on the event loop.
    live_viewers: dict[tuple[str, str], int] = {}

    def reserve_live(camera_id: str, quality: str) -> None:
        dash = state.config.dashboard
        key = (camera_id, quality)
        if live_viewers.get(key, 0) >= dash.max_viewers_per_stream:
            raise HTTPException(429, "too many viewers on this camera; close another tab")
        if quality == "hd" and key not in live_viewers:
            hd_open = sum(1 for (_, q) in live_viewers if q == "hd")
            if hd_open >= dash.max_hd_streams:
                raise HTTPException(
                    429, f"at most {dash.max_hd_streams} cameras can be watched in HD at once")
        live_viewers[key] = live_viewers.get(key, 0) + 1

    def release_live(camera_id: str, quality: str) -> None:
        key = (camera_id, quality)
        left = live_viewers.get(key, 0) - 1
        if left > 0:
            live_viewers[key] = left
        else:
            live_viewers.pop(key, None)

    @app.get("/api/live/{camera_id}")
    async def live_video(camera_id: str, request: Request, quality: str = "sub") -> Response:
        """The camera's own H.264 as fragmented MP4, for the browser's MediaSource.

        ``quality=hd`` serves the full-resolution main stream, which is opened on demand and
        converted on the graphics card; the default is the sub stream the monitor already reads.
        ``X-Codec`` carries the RFC 6381 codec string the player needs before the first byte.
        The response never ends by itself; it ends when the browser goes away or falls too far
        behind (it then reconnects and resumes from the latest key frame).
        """
        auth.require(request)
        if quality not in ("sub", "hd"):
            raise HTTPException(400, "quality must be 'sub' or 'hd'")
        pipe = state.pipelines.get(camera_id)
        stream = getattr(pipe, "live" if quality == "sub" else "live_hd", None) if pipe else None
        if stream is None:
            raise HTTPException(404, "live video is not available for this camera")
        reserve_live(camera_id, quality)
        released = False

        def release() -> None:
            nonlocal released
            if not released:
                released = True
                release_live(camera_id, quality)

        try:
            sub = await open_live(stream, quality)
        except BaseException:
            release()
            raise

        async def body() -> Any:
            try:
                while True:
                    chunk = await sub.get()
                    if chunk is None:
                        return
                    yield chunk
            finally:
                stream.unsubscribe(sub)
                release()

        return StreamingResponse(
            body(),
            media_type="video/mp4",
            headers={"X-Codec": stream.codec, "Cache-Control": "no-store"},
        )

    async def open_live(stream: Any, quality: str) -> Any:
        wait_s = LIVE_READY_WAIT_S
        if quality == "hd":
            await asyncio.to_thread(stream.start)  # the session exists only while watched
            wait_s = HD_READY_WAIT_S
        for _ in range(int(wait_s / LIVE_READY_POLL_S)):
            if stream.codec:
                break
            await asyncio.sleep(LIVE_READY_POLL_S)
        if not stream.codec:
            raise HTTPException(503, "live video is not ready")
        return stream.subscribe(asyncio.get_running_loop())

    @app.get("/manifest.webmanifest")
    def manifest(code: str | None = Query(None, alias="code")) -> Response:
        """The web app description a phone reads when the page is added to the Home Screen.

        An installed app on iOS keeps storage of its own, so the pairing code Safari remembers
        is invisible to it and the owner was asked for a key on every launch. Two things
        prevent that. Given a code, the app starts at that code and signs itself in. Given
        none, the manifest leaves ``start_url`` out, and the phone bookmarks whatever page is
        open instead - which is the ``#pair=`` access link.

        The code is the caller's own, and neither listener writes an access log.
        """
        body: dict[str, Any] = {
            "name": APP_TITLE,
            "short_name": "GORGONA",
            "description": "24/7 AI camera monitoring",
            "scope": "/",
            "display": "standalone",
            "background_color": "#0b0e13",
            "theme_color": "#1a73e8",
            "icons": [
                {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
                {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"},
            ],
        }
        if code and CODE_PATTERN.fullmatch(code):
            body["start_url"] = f"/#pair={code}"
        return JSONResponse(body, media_type="application/manifest+json",
                            headers={"Cache-Control": "no-store"})

    @app.get("/sw.js")
    def service_worker() -> Response:
        """The notification worker, served from the root so its scope is the whole dashboard.

        A worker under ``/static/`` may only control ``/static/`` pages, so a tapped notification
        could not focus the dashboard itself.
        """
        return FileResponse(
            _STATIC / "sw.js",
            media_type="application/javascript",
            headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
        )

    @app.get("/api/source")
    def corresponding_source() -> FileResponse:
        """Public source offer for this release, never a general file browser."""
        root = state.paths.root.resolve()
        directory = root / "source"
        archive = directory / "GORGONA-source.zip"
        if (directory.is_symlink() or directory.is_junction() or archive.is_symlink()
                or not archive.is_file() or archive.resolve().parent != directory):
            raise HTTPException(404, "Corresponding source archive is not installed")
        return FileResponse(archive, media_type="application/zip",
                            filename=f"GORGONA-Source-{__version__}.zip",
                            headers={"Cache-Control": "no-store"})

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        idx = _STATIC / "index.html"
        return HTMLResponse(idx.read_text(encoding="utf-8"))

    @app.get("/api/status")
    async def status(request: Request, _: None = Depends(require)) -> JSONResponse:
        cams = []
        # Snapshot: the supervisor can add or remove a camera while this request is being served.
        for _cid, pipe in list(state.pipelines.items()):
            s = pipe.status
            cams.append(
                {
                    "id": s.camera_id,
                    "generation": str(id(pipe)),
                    "name": s.name,
                    "state": s.state,
                    "transport": s.transport,
                    "codec": s.codec,
                    "resolution": s.resolution,
                    "capture_fps": s.capture_fps,
                    "source_fps": getattr(s, "source_fps", s.capture_fps),
                    "nominal_fps": getattr(s, "nominal_fps", None),
                    "max_fps": getattr(s, "max_fps", None),
                    "encoder_limit_fps": getattr(s, "encoder_limit_fps", None),
                    "recording_fps": getattr(s, "recording_fps", 0),
                    "inference_budget_fps": getattr(s, "inference_budget_fps", 0),
                    "inference_fps": s.inference_fps,
                    "inference_ms": s.inference_ms,
                    "frames": s.frames,
                    "reconnects": s.reconnects,
                    "ai_active": s.ai_active,
                    "recording": getattr(s, "recording", False),
                    "last_frame_age": round(s.last_frame_age, 1),
                    "last_event_wall_ms": s.last_event_wall_ms,
                    "detail": s.detail,
                    # Why it froze or slowed, in plain words (service/netsense.py), if it did.
                    "network": (state.netsense.camera_diagnosis(s.camera_id)
                                if state.netsense else None),
                }
            )
        return JSONResponse(
            {
                "app": APP_TITLE,
                "version": __version__,
                "uptime_s": round(state.uptime_s, 1),
                "cameras": cams,
                # The detector as it is now: after a GPU loss it may be running on the CPU.
                "ai": {
                    "provider": (state.detector.provider if state.detector
                                 else state.detector_provider),
                    "device": state.detector.device if state.detector else state.detector_device,
                },
                "health": HEALTH.snapshot(),
                "counts_today": state.store.counts_today(),
                "cloud": state.cloud.status if state.cloud else {"enabled": False},
            }
        )

    @app.get("/api/netsense")
    async def netsense(request: Request, _: None = Depends(require)) -> JSONResponse:
        """Every link a picture travels, the PC's power, the last day of both and what failed."""
        if state.netsense is None:
            return JSONResponse({"enabled": False})
        return JSONResponse(state.netsense.status)

    @app.get("/api/system")
    async def system(request: Request, _: None = Depends(require)) -> JSONResponse:
        detector = state.detector
        return JSONResponse(
            {
                "gpu": gpu_info(),
                "host": host_info(state.paths.data_dir),
                "metrics": METRICS.snapshot(),
                "uptime_s": round(state.uptime_s, 1),
                "ai": detector.stats() if detector is not None else None,
            }
        )

    @app.get("/api/events")
    async def events(
        request: Request,
        _: None = Depends(require),
        camera: str | None = None,
        type: str | None = None,
        severity: str | None = None,
        min_confidence: float = 0.0,
        day: str | None = None,
        limit: int = Query(100, le=500),
        offset: int = 0,
        threat: str | None = None,
    ) -> JSONResponse:
        if type and type not in VALID_TYPES:
            raise HTTPException(400, "invalid type")
        if severity and severity not in VALID_SEVERITIES:
            raise HTTPException(400, "invalid severity")
        if threat and threat not in THREAT_LEVELS:
            raise HTTPException(400, "invalid threat level")
        rows = state.store.list(
            camera_id=camera,
            type=type,
            severity=severity,
            min_confidence=min_confidence,
            day=day,
            limit=limit,
            offset=offset,
            min_threat=threat,
        )
        return JSONResponse({"events": rows})

    # Declared before "/api/events/{event_id}" for the same reason as the stream below.
    @app.get("/api/events/search")
    async def search_events(
        request: Request,
        _: None = Depends(require),
        q: str = Query("", max_length=200),
        camera: str | None = None,
        type: str | None = None,
        severity: str | None = None,
        min_confidence: float = 0.0,
        day: str | None = None,
        limit: int = Query(100, le=500),
        offset: int = 0,
        threat: str | None = None,
    ) -> JSONResponse:
        """Events found by what the owner typed: "red car in the driveway yesterday".

        What the words mean is worked out locally (gorgona.ai.query_parse) and returned as
        ``parsed``, so the dashboard can say what it searched for. A filter chosen explicitly in
        the dashboard wins over one read from the words.
        """
        if type and type not in VALID_TYPES:
            raise HTTPException(400, "invalid type")
        if severity and severity not in VALID_SEVERITIES:
            raise HTTPException(400, "invalid severity")
        if threat and threat not in THREAT_LEVELS:
            raise HTTPException(400, "invalid threat level")
        from ..ai.query_parse import parse_query

        parsed = parse_query(q, state.config.cameras)
        rows = state.store.search(
            terms=parsed.terms,
            camera_id=camera or parsed.camera_id,
            type=type or parsed.type,
            severity=severity,
            min_confidence=min_confidence,
            day=day,
            since_ms=None if day else parsed.since_ms,
            until_ms=None if day else parsed.until_ms,
            limit=limit,
            offset=offset,
            min_threat=threat,
        )
        return JSONResponse({"events": rows, "parsed": parsed.to_dict()})

    # NOTE: this literal route MUST be declared before "/api/events/{event_id}", otherwise FastAPI
    # matches "stream" as an event_id and the SSE feed 404s.
    @app.get("/api/events/stream")
    async def events_stream(request: Request) -> StreamingResponse:
        check_token(request)
        q, history = state.hub.subscribe_with_history(request.headers.get("last-event-id"))
        reset = 'event: reset\nid:\ndata: {"reload":true}\n\n'

        async def gen() -> Any:
            try:
                if state.hub.take_gap(q):
                    yield reset
                for ev in history:
                    yield f"id: {ev.cursor}\ndata: {json.dumps(ev)}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        ev = await asyncio.wait_for(q.get(), timeout=15.0)
                        if state.hub.take_gap(q):
                            yield reset
                        yield f"id: {ev.cursor}\ndata: {json.dumps(ev)}\n\n"
                    except TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                state.hub.unsubscribe(q)

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.get("/api/events/{event_id}")
    async def event_detail(
        event_id: str, request: Request, _: None = Depends(require)
    ) -> JSONResponse:
        row = state.store.get(event_id)
        if not row:
            raise HTTPException(404, "not found")
        # The rest of its visit, so the card can tell the story: where the person went next,
        # what they looked like there, how long they stayed, how serious each moment was.
        def moment(other: dict[str, Any]) -> dict[str, Any]:
            meta = other.get("metadata") or {}
            return {**{k: other[k] for k in ("event_id", "camera_name", "type",
                                              "started_wall_ms", "object_class")},
                    "summary": meta.get("ai_summary") or meta.get("summary"),
                    "dwell_s": meta.get("dwell_s"), "threat_level": other.get("threat_level")}

        rule_id = row["metadata"].get("suppression_rule_id")
        if rule_id:
            row["suppression_active"] = any(
                r["rule_id"] == rule_id and (
                    r["expires_wall_ms"] is None or r["expires_wall_ms"] > wall_ms())
                for r in state.store.list_suppression_rules(row["camera_id"]))
        row["visit_events"] = [moment(other)
                               for other in state.store.list_visit(row.get("visit_id") or "")
                               if other["event_id"] != event_id]
        return JSONResponse(row)

    # -- false alarms ------------------------------------------------------------------
    def _rule_from_event(row: dict[str, Any], reason: str) -> dict[str, Any] | None:
        """The place an event's box covered, in fractions of the frame; None if there is none.

        Only people, vehicles and animals: those are what the detector reports, and what it can
        be wrong about. The frame size comes from the event itself, or - for events stored
        before it was recorded - from the camera's current stream, which is the same one.
        """
        from ..pipeline.events import classify

        kind = classify(row.get("object_class") or "")
        box = row.get("bbox")
        if kind is None or not isinstance(box, list) or len(box) != 4:
            return None
        size = (row.get("metadata") or {}).get("frame_size")
        if not (isinstance(size, list) and len(size) == 2):
            pipe = state.pipelines.get(row["camera_id"])
            size = list(pipe.latest_frame_size() or ()) if pipe is not None else []
        if len(size) != 2 or size[0] <= 0 or size[1] <= 0:
            return None
        width, height = float(size[0]), float(size[1])
        x1, y1, x2, y2 = (float(v) for v in box)
        now = wall_ms()
        days = state.config.events.suppression_ttl_days
        return {
            "rule_id": secrets.token_hex(8),
            "camera_id": row["camera_id"],
            "kind": kind[1],
            "label": row.get("object_class"),
            "x1": min(max(x1 / width, 0.0), 1.0),
            "y1": min(max(y1 / height, 0.0), 1.0),
            "x2": min(max(x2 / width, 0.0), 1.0),
            "y2": min(max(y2 / height, 0.0), 1.0),
            "source_event_id": row["event_id"],
            "reason": reason or None,
            "created_wall_ms": now,
            "expires_wall_ms": now + days * 86_400_000 if days else None,
        }

    @app.post("/api/events/{event_id}/false-alarm")
    def mark_false_alarm(event_id: str, body: FalseAlarm, request: Request) -> JSONResponse:
        """The owner says this event was wrong: remember the place, report nothing there again.

        Effective on the camera's next frame, and kept across restarts. Marking the same event
        twice changes nothing.
        """
        from ..pipeline.events import SuppressionRule

        auth.require_write(request)
        row = state.store.get(event_id)
        if not row:
            raise HTTPException(404, "not found")
        reason = body.reason.strip()
        rule = _rule_from_event(row, reason)
        try:
            rule_id, created = state.store.mark_false_alarm(event_id, reason, rule)
        except KeyError:
            raise HTTPException(404, "not found") from None
        if created and rule is not None:
            pipe = state.pipelines.get(row["camera_id"])
            if pipe is not None:
                pipe.add_suppression(SuppressionRule.from_row(rule))
        return JSONResponse({"ok": True, "rule_id": rule_id})

    @app.post("/api/events/{event_id}/feedback")
    def event_feedback(event_id: str, body: Verdict, request: Request) -> JSONResponse:
        """ "Not a threat" / "a threat": like events are weighed by it from now on.

        Filed under what the event was - camera, kind, place, mode, hour - which the threat
        assessment wrote down; for an event assessed before it did, taken from the camera.
        """
        from ..pipeline.roles import role_of
        from ..pipeline.threat import kind_of

        auth.require_write(request)
        row = state.store.get(event_id)
        if not row:
            raise HTTPException(404, "not found")
        metadata = dict(row.get("metadata") or {})
        threat = metadata.get("threat")
        if not isinstance(threat, dict):
            raise HTTPException(409, "this event has no threat level to judge")
        feedback_row: dict[str, Any] | None = None
        if body.verdict is None:
            metadata.pop("feedback", None)
        else:
            camera = next((c for c in state.config.cameras if c.id == row["camera_id"]), None)
            zone = next((z for z in camera.zones if z.name == row.get("zone")), None) \
                if camera else None
            event = Event(camera_id=row["camera_id"], camera_name=row["camera_name"],
                          type=EventType(row["type"]), severity=Severity(row["severity"]),
                          started_wall_ms=row["started_wall_ms"],
                          object_class=row.get("object_class"))
            mode = str(threat.get("mode") or "home")
            feedback_row = {
                "event_id": event_id, "camera_id": row["camera_id"],
                "kind": threat.get("kind") or kind_of(event) or "person",
                "role": threat.get("role") or (role_of(zone, camera) if camera else "perimeter"),
                "mode": "home" if mode == "off" else mode,
                "hour": time.localtime(row["started_wall_ms"] / 1000).tm_hour,
                "verdict": body.verdict, "created_wall_ms": wall_ms(),
            }
            metadata["feedback"] = body.verdict
        state.store.apply_feedback(
            event_id, feedback_row, metadata,
            CorrectionRecord(str(uuid.uuid4()), decision_id(event_id, "threat"),
                             body.verdict or "withdrawn", "", "owner", False, wall_ms()))
        return JSONResponse({"ok": True, "verdict": body.verdict})

    @app.get("/api/events/{event_id}/decisions")
    def event_decisions(event_id: str, request: Request) -> JSONResponse:
        auth.require_write(request)
        if state.store.get(event_id) is None:
            raise HTTPException(404, "not found")
        state.store.decisions.ensure_for_event(event_id)
        return JSONResponse({"decisions": state.store.decisions.for_event(event_id)})

    @app.get("/api/decisions/{identifier}/corrections")
    def decision_corrections(identifier: str, request: Request) -> JSONResponse:
        auth.require_write(request)
        if state.store.decisions.get(identifier) is None:
            raise HTTPException(404, "decision not found")
        return JSONResponse({"corrections": state.store.decisions.corrections_for(identifier)})

    @app.post("/api/decisions/{identifier}/corrections")
    def correct_decision(identifier: str, body: DecisionCorrection,
                         request: Request) -> JSONResponse:
        auth.require_write(request)
        decision = state.store.decisions.get(identifier)
        if decision is None:
            raise HTTPException(404, "decision not found")
        note = body.note.strip()
        existing = state.store.decisions.get_correction(str(body.correction_id))
        if existing is not None:
            same = (existing["decision_id"] == identifier
                    and existing["corrected_label"] == body.corrected_label
                    and existing["note"] == note
                    and bool(existing["share_for_learning"]) == body.share_for_learning)
            if not same:
                raise HTTPException(409, "correction ID already used for different data")
            return JSONResponse({"correction_id": str(body.correction_id),
                                 "status": "duplicate"})
        crop: bytes | None = None
        crop_sha256: str | None = None
        if body.share_for_learning:
            event_row = state.store.get(decision["event_id"])
            if event_row is None:
                raise HTTPException(409, "original event evidence is unavailable")
            try:
                snapshot = _review_snapshot(state, event_row)
                crop, crop_sha256 = selected_crop(snapshot, event_row.get("bbox") or [],
                                                  (event_row.get("metadata") or {}).get(
                                                      "frame_size") or [])
            except requests.RequestException as exc:
                raise HTTPException(503, "archive temporarily unavailable") from exc
            except (OSError, ValueError) as exc:
                raise HTTPException(409, str(exc)) from exc
        record = CorrectionRecord(str(body.correction_id), identifier, body.corrected_label,
                                  note, "owner", body.share_for_learning,
                                  wall_ms(), crop_sha256)
        try:
            applied = state.store.decisions.append_correction(record, crop)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except OverflowError as exc:
            raise HTTPException(507, str(exc)) from exc
        return JSONResponse({"correction_id": record.correction_id,
                             "status": "applied" if applied else "duplicate"})

    @app.get("/api/corrections/pending")
    def pending_correction_reviews(request: Request) -> JSONResponse:
        auth.require_write(request)
        return JSONResponse({"corrections": state.store.decisions.pending_reviews()})

    @app.get("/api/corrections/{identifier}/reviews")
    def correction_reviews(identifier: str, request: Request) -> JSONResponse:
        auth.require_write(request)
        if state.store.decisions.get_correction(identifier) is None:
            raise HTTPException(404, "correction not found")
        return JSONResponse({"reviews": state.store.decisions.reviews_for(identifier)})

    @app.post("/api/corrections/{identifier}/reviews")
    def review_correction(identifier: str, body: CorrectionValidation,
                          request: Request) -> JSONResponse:
        auth.require_write(request)
        record = CorrectionReview(str(body.review_id), identifier, body.status,
                                  "owner", body.note.strip(), wall_ms())
        try:
            applied = state.store.decisions.append_review(record)
        except KeyError as exc:
            raise HTTPException(404, "correction not found") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return JSONResponse({"review_id": record.review_id,
                             "status": "applied" if applied else "duplicate"})

    @app.get("/api/suppressions")
    def list_suppressions(request: Request) -> JSONResponse:
        """The places marked as false alarms, newest first."""
        auth.require_write(request)
        names = {c.id: c.name for c in state.config.cameras}
        now = wall_ms()
        rules = [r for r in state.store.list_suppression_rules()
                 if r["expires_wall_ms"] is None or r["expires_wall_ms"] > now]
        for rule in rules:
            rule["camera_name"] = names.get(rule["camera_id"], rule["camera_id"])
        return JSONResponse({"rules": rules})

    @app.delete("/api/suppressions/{rule_id}")
    def remove_suppression(rule_id: str, request: Request) -> JSONResponse:
        """Take a false-alarm mark back: the place is watched again, the event unmarked."""
        auth.require_write(request)
        rule = state.store.delete_suppression_rule(rule_id)
        if rule is None:
            raise HTTPException(404, "no such rule")
        pipe = state.pipelines.get(rule["camera_id"])
        if pipe is not None:
            pipe.remove_suppression(rule_id)
        return JSONResponse({"removed": rule_id})

    @app.get("/api/events/{event_id}/evidence/{which}")
    async def evidence(
        event_id: str,
        which: str,
        request: Request,
    ) -> Response:
        check_token(request)
        row = state.store.get(event_id)
        if not row:
            raise HTTPException(404, "not found")
        col = {
            "snapshot": "snapshot_path",
            "before": "before_path",
            "after": "after_path",
            "clip": "clip_path",
        }.get(which)
        # The full-resolution still is taken after the event was stored, so it lives in the
        # metadata rather than in a column of its own.
        source = row.get(col) if col else None
        if which == "full":
            source = (row.get("metadata") or {}).get("full_path")
        if which == "original":
            original = (row.get("metadata") or {}).get("original")
            if isinstance(original, dict) and original.get("status") == "saved":
                # Never resolve a path supplied in editable metadata.
                day = time.strftime("%Y-%m-%d", time.localtime(row["started_wall_ms"] / 1000))
                source = str(state.paths.events_dir / day / f"event_{event_id}" / "original.mp4")
        if not source:
            raise HTTPException(404, "no such evidence")
        path = Path(source).resolve()
        events_root = state.paths.events_dir.resolve()
        if not path.is_relative_to(events_root):
            raise HTTPException(404, "evidence unavailable")
        if not path.exists():
            if state.drive_archive is not None:
                relative = path.relative_to(events_root)
                try:
                    remote = await asyncio.to_thread(state.drive_archive.open_stream, relative)
                except FileNotFoundError as exc:
                    raise HTTPException(404, "evidence unavailable") from exc
                except OSError as exc:
                    raise HTTPException(503, "archive temporarily unavailable") from exc

                def chunks() -> Any:
                    try:
                        yield from remote.iter_content(chunk_size=1 << 20)
                    finally:
                        remote.close()

                mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                return StreamingResponse(chunks(), media_type=mime)
            # Legacy Dropbox archives can still serve evidence until migration is complete.
            archive_dir = state.config.storage.backup_dir
            archive_root = Path(archive_dir).resolve() if archive_dir else None
            if archive_root is None:
                raise HTTPException(404, "evidence unavailable")
            copy = (archive_root / path.relative_to(events_root)).resolve()
            if not copy.is_relative_to(archive_root) or not copy.is_file():
                raise HTTPException(404, "evidence unavailable")
            path = copy
        return FileResponse(str(path))

    @app.get("/api/stream/{camera_id}")
    async def stream(camera_id: str, request: Request) -> StreamingResponse:
        check_token(request)
        pipe = state.pipelines.get(camera_id)
        if pipe is None:
            raise HTTPException(404, "no such camera")
        fps = state.config.dashboard.mjpeg_fps

        async def gen() -> Any:
            boundary = b"--frame\r\n"
            last_seq: int | None = None
            read = getattr(pipe, "latest_jpeg_with_seq", None)
            deadline = time.monotonic()
            while True:
                if await request.is_disconnected():
                    break
                if state.pipelines.get(camera_id) is not pipe:
                    break
                jpeg, seq = read() if read else (pipe.latest_jpeg(), None)
                if jpeg and (seq is None or seq != last_seq):
                    last_seq = seq
                    yield boundary + b"Content-Type: image/jpeg\r\n\r\n" + jpeg + b"\r\n"
                now = time.monotonic()
                deadline = max(now, deadline + 1.0 / fps)
                await asyncio.sleep(deadline - now)

        return StreamingResponse(gen(), media_type="multipart/x-mixed-replace; boundary=frame")

    @app.get("/api/config")
    async def config(request: Request, _: None = Depends(require)) -> JSONResponse:
        cfg = state.config.model_dump(mode="json", exclude={"root"})
        return JSONResponse(cfg)  # secrets are excluded from the model by design

    if _STATIC.exists():
        app.mount("/static", StaticFiles(directory=str(_STATIC)), name="static")

    @app.on_event("startup")
    async def _bind_loop() -> None:
        from .phone_live import run_viewers

        state.hub.bind_loop(asyncio.get_running_loop())
        app.state.viewers = asyncio.create_task(run_viewers(state))

    @app.on_event("shutdown")
    async def _stop_viewers() -> None:
        app.state.viewers.cancel()
        await asyncio.gather(app.state.viewers, return_exceptions=True)

    return app
