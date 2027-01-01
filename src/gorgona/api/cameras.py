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

import base64
import subprocess
from dataclasses import asdict
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field, SecretStr, field_validator

from ..camera import cable, discovery, onboarding
from ..config.schema import Role, ZoneConfig
from ..core.errors import ConfigError, GorgonaError
from ..core.types import Frame
from ..obs.logging import get_logger
from ..service.control import CameraController, CameraNotFoundError, DuplicateCameraError
from .auth import DashboardAuth, local_request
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
    onvif_https: bool | None = None
    transport: Literal["tcp", "udp"] | None = None
    stream: str | None = None
    url: str | None = None
    target_fps: float | None = Field(default=None, gt=0, le=60)
    username: str | None = None
    password: str | None = None
    zones: list[ZoneConfig] | None = None
    role: Role | None = None  # what the whole picture is to the house (pipeline/threat.py)

    @field_validator("url")
    @classmethod
    def safe_template(cls, value: str | None) -> str | None:
        if value:
            parsed = urlsplit(value)
            if (parsed.username not in (None, "{user}")
                    or parsed.password not in (None, "{password}")):
                raise ValueError("Use the separate camera login fields and URL placeholders")
        return value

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
    first_channel: int = Field(default=0, ge=0, le=31)
    stream: Literal["main", "sub"] = "sub"


class CableRequest(BaseModel):
    model_config = {"extra": "forbid"}
    cable_id: UUID
    action: Literal["listen", "apply"]
    confirm: Literal[True]


class DeviceInfo(BaseModel):
    model_config = {"extra": "forbid"}
    host: str = Field(max_length=64)
    port: int = Field(ge=1, le=65535)
    secure: bool = False
    username: str = Field(default="", max_length=128)
    password: SecretStr = SecretStr("")


class Rotation(BaseModel):
    model_config = {"extra": "forbid"}
    host: str = Field(min_length=1, max_length=64)
    port: int = Field(ge=1, le=65535)
    account: str = Field(min_length=1, max_length=128)
    admin: str = Field(min_length=1, max_length=128)
    authorization: SecretStr = Field(min_length=1, max_length=256)
    replacement: SecretStr = Field(min_length=12, max_length=128)
    targets: list[str] = Field(min_length=1, max_length=64)
    confirm: Literal[True]


def _preview(frame: Frame, state: ApiState) -> dict[str, Any]:
    """One transient thumbnail and inference. No storage, alert dispatch or cloud upload."""
    import cv2

    data: dict[str, Any] = {"ai": "unavailable", "preview": None}
    try:
        scale = 640 / max(frame.width, frame.height)
        size = max(1, round(frame.width * scale)), max(1, round(frame.height * scale))
        image = (cv2.resize(frame.image, size, interpolation=cv2.INTER_AREA)
                 if scale < 1 else frame.image)
        ok, jpeg = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 78])
        if ok and jpeg.size <= 512 * 1024:
            data["preview"] = base64.b64encode(jpeg.tobytes()).decode("ascii")
    except cv2.error:
        pass
    if state.detector is not None:
        try:
            detections = state.detector.detect(frame.image)
            data.update(ai="checked", objects=len(detections))
        except Exception:
            # Driver and inference-library errors may contain local configuration.
            data["ai"] = "failed"
    return data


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

    def require_local_owner(request: Request) -> None:
        require_write(request)
        if not local_request(request) or not auth.is_owner(request):
            raise HTTPException(403, "Open this setting on the gateway computer.")

    @router.post("/setup/find")
    def find_devices(request: Request) -> dict[str, Any]:
        require_local_owner(request)
        try:
            return {"devices": [asdict(d) for d in onboarding.discover()]}
        except ConfigError as exc:
            raise HTTPException(409, str(exc)) from None

    @router.post("/setup/sources")
    def list_sources(request: Request) -> discovery.Results:
        require_local_owner(request)
        try:
            return discovery.find_sources()
        except ConfigError as exc:
            raise HTTPException(409, str(exc)) from None

    @router.post("/setup/cable")
    def direct_link(body: CableRequest, request: Request) -> dict[str, str | int]:
        require_local_owner(request)
        try:
            return cable.setup(body.cable_id, body.action == "apply")
        except ConfigError as exc:
            raise HTTPException(409, str(exc)) from None
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise HTTPException(503, "Check Ethernet settings in Windows and retry.") from exc

    @router.post("/setup/identify")
    def device_identity(body: DeviceInfo, request: Request) -> dict[str, str]:
        require_local_owner(request)
        try:
            return onboarding.identify(body.host, body.port, body.secure, body.username,
                                       body.password.get_secret_value())
        except ConfigError as exc:
            raise HTTPException(422, str(exc)) from None

    @router.post("/{camera_id}/password")
    def rotate(camera_id: str, body: Rotation, request: Request) -> dict[str, list[str]]:
        require_local_owner(request)
        try:
            count = controller().rotate(
                camera_id, body.host, body.account, body.port, body.admin,
                body.authorization.get_secret_value(), body.replacement.get_secret_value(),
                body.targets
            )
            return {"updated": count}
        except CameraNotFoundError:
            raise HTTPException(404, "Unknown camera") from None
        except ConfigError as exc:
            raise HTTPException(409, str(exc)) from None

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
    def test(spec: CameraSpec, request: Request, response: Response,
             preview: bool = False) -> dict[str, Any]:
        require_write(request)
        result = controller().test(spec.payload(), spec.username, spec.password)
        data: dict[str, Any] = {
            "ok": result.ok,
            "detail": result.detail,
            "board_name": result.board_name,
            "codec": result.codec,
            "width": result.width,
            "height": result.height,
        }
        if (preview and local_request(request) and auth.is_owner(request)
                and result.ok and result.frame is not None):
            response.headers["Cache-Control"] = "no-store"
            data.update(_preview(result.frame, state))
        return data

    @router.post("/discover")
    def discover(req: DiscoverRequest, request: Request) -> dict[str, Any]:
        require_write(request)
        if req.first_channel + req.max_channels > 32:
            raise HTTPException(status_code=422, detail="Channel range exceeds 32")
        found = controller().discover(
            req.host,
            req.username,
            req.password,
            control_port=req.control_port,
            stream_port=req.stream_port,
            max_channels=req.max_channels,
            first_channel=req.first_channel,
            stream=req.stream,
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
                    "auth_failed": c.auth_failed,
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
