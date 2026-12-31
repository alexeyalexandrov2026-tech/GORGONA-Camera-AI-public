"""Camera management endpoints: list, create, update, delete, test, discover.

**Why these are guarded harder than the read endpoints.** Binding to loopback is not a security
boundary: any web page the operator visits can POST to ``http://127.0.0.1:8765`` from their
browser. Three independent barriers close that hole, and a request must clear all of them:

1. a token, which a cross-origin attacker cannot read because it is injected into the dashboard
   page and same-origin policy keeps that page unreadable to other sites;
2. the token must arrive in the custom ``X-Gorgona-Token`` header - custom headers force a CORS
   preflight, and no ``CORSMiddleware`` is installed, so a browser will never send the real
   request from another origin;
3. an ``Origin``/``Referer``, when present, must match the dashboard's own address.

Endpoints are declared ``def`` rather than ``async def`` on purpose: FastAPI runs sync handlers
in a worker thread, so a device probe or a pipeline stop (seconds, not milliseconds) cannot block
the event loop that is also serving MJPEG and SSE.
"""

from __future__ import annotations

from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from ..config.schema import Role, ZoneConfig
from ..core.errors import ConfigError, GorgonaError
from ..obs.logging import get_logger
from ..service.control import CameraController, CameraNotFoundError, DuplicateCameraError
from .auth import DashboardAuth
from .state import ApiState

log = get_logger("SYSTEM", "gorgona.api.cameras")

WRITE_HEADER = "x-gorgona-token"


class CameraSpec(BaseModel):
    """Request body for create/update.

    Deliberately separate from :class:`~gorgona.config.schema.CameraConfig`: that model marks
    the credential fields ``exclude=True`` (so they would never round-trip through a response)
    and forbids extras in ways that make poor HTTP error messages. Here the credentials are
    ordinary optional strings that are routed straight into ``.env``.
    """

    model_config = {"extra": "forbid"}

    id: str | None = None
    name: str | None = None
    enabled: bool | None = None
    kind: str | None = None
    host: str | None = None
    control_port: int | None = Field(default=None, ge=1, le=65535)
    stream_port: int | None = Field(default=None, ge=1, le=65535)
    http_port: int | None = Field(default=None, ge=1, le=65535)
    channel: int | None = Field(default=None, ge=0, le=31)
    transport: Literal["tcp", "udp"] | None = None
    stream: str | None = None
    url: str | None = None
    target_fps: float | None = Field(default=None, gt=0, le=60)
    username: str | None = None
    password: str | None = None
    zones: list[ZoneConfig] | None = None
    role: Role | None = None  # what the whole picture is to the house (pipeline/threat.py)

    def payload(self) -> dict[str, Any]:
        """Only the fields the caller actually sent, minus the credentials."""
        data = self.model_dump(exclude_none=True)
        data.pop("username", None)
        data.pop("password", None)
        return data


class DiscoverRequest(BaseModel):
    model_config = {"extra": "forbid"}
    host: str
    control_port: int = Field(default=6001, ge=1, le=65535)
    stream_port: int = Field(default=6002, ge=1, le=65535)
    username: str | None = None
    password: str | None = None
    max_channels: int = Field(default=8, ge=1, le=32)


def build_router(state: ApiState, auth: DashboardAuth) -> APIRouter:
    router = APIRouter(prefix="/api/cameras", tags=["cameras"])

    def controller() -> CameraController:
        if state.control is None:
            raise HTTPException(status_code=503, detail="camera management is not available")
        return state.control

    def require_write(request: Request) -> None:
        if not state.config.dashboard.allow_write_api:
            raise HTTPException(status_code=403, detail="write API disabled by configuration")
        auth.require_write(request)

    # -- reads ---------------------------------------------------------------------------
    @router.get("")
    def list_cameras(request: Request) -> dict[str, Any]:
        auth.require(request)
        return {"cameras": controller().list_cameras()}

    # -- writes --------------------------------------------------------------------------
    @router.post("", status_code=201)
    def create(spec: CameraSpec, request: Request) -> dict[str, Any]:
        require_write(request)
        ctl = controller()
        try:
            cid = ctl.create(spec.payload(), spec.username, spec.password)
        except DuplicateCameraError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except GorgonaError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return {"id": cid}

    @router.patch("/{camera_id}")
    def update(camera_id: str, spec: CameraSpec, request: Request) -> dict[str, Any]:
        require_write(request)
        ctl = controller()
        try:
            ctl.update(
                camera_id, {**spec.payload(), "username": spec.username, "password": spec.password}
            )
        except CameraNotFoundError as exc:
            raise HTTPException(status_code=404, detail=f"no such camera: {camera_id}") from exc
        except ConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except GorgonaError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return {"id": camera_id}

    @router.delete("/{camera_id}", status_code=204)
    def delete(camera_id: str, request: Request) -> Response:
        require_write(request)
        ctl = controller()
        try:
            ctl.delete(camera_id)
        except CameraNotFoundError as exc:
            raise HTTPException(status_code=404, detail=f"no such camera: {camera_id}") from exc
        except ConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except GorgonaError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return Response(status_code=204)

    # -- device probes (no persistence) ---------------------------------------------------
    @router.post("/test")
    def test(spec: CameraSpec, request: Request) -> dict[str, Any]:
        require_write(request)
        result = controller().test(spec.payload(), spec.username, spec.password)
        return {
            "ok": result.ok,
            "detail": result.detail,
            "board_name": result.board_name,
            "codec": result.codec,
            "width": result.width,
            "height": result.height,
        }

    @router.post("/discover")
    def discover(req: DiscoverRequest, request: Request) -> dict[str, Any]:
        require_write(request)
        found = controller().discover(
            req.host,
            req.username,
            req.password,
            control_port=req.control_port,
            stream_port=req.stream_port,
            max_channels=req.max_channels,
        )
        taken = {
            (c.host, c.channel) for c in state.config.cameras if c.host and c.kind == "hd_vendor"
        }
        return {
            "channels": [
                {
                    "channel": c.channel,
                    "ok": c.ok,
                    "detail": c.detail,
                    "codec": c.codec,
                    "width": c.width,
                    "height": c.height,
                    "already_configured": (req.host, c.channel) in taken,
                }
                for c in found
            ]
        }

    return router


def _read_guard(request: Request, token: str | None) -> None:
    """Same rule the read endpoints use: bearer header or nothing when no token is set."""
    if not token:
        return
    auth = request.headers.get("authorization", "")
    supplied = auth[7:] if auth.lower().startswith("bearer ") else request.query_params.get("token")
    if supplied != token and request.headers.get(WRITE_HEADER) != token:
        raise HTTPException(status_code=401, detail="unauthorized")


def _origin_of(value: str) -> str:
    parts = urlsplit(value)
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme else value
