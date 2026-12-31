"""Named, non-expiring access links using the existing revocable credentials."""

from __future__ import annotations

from typing import Literal
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from .auth import DashboardAuth, local_request
from .state import ApiState


class NewAccessLink(BaseModel):
    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1, max_length=60)
    connection: Literal["internet", "lan", "control"]
    address: str = Field("", max_length=45)
    owner: bool = False

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = value.strip()
        if not value or any(ord(c) < 32 for c in value):
            raise ValueError("Enter a person's or device's name")
        return value


class AccessLink(BaseModel):
    schema_version: Literal[1] = 1
    id: str
    name: str
    url: str
    expires: Literal[0] = 0
    access: Literal["view", "admin"] = "view"
    connection: Literal["internet", "lan", "control"]
    video_available: bool


def link_origin(state: ApiState, body: NewAccessLink) -> str:
    if body.connection == "lan":
        from ..service.network import lan_addresses

        if not state.config.dashboard.lan_enabled:
            raise HTTPException(409, "Local network access is disabled")
        addresses = {a["address"] for a in lan_addresses()}
        if body.address not in addresses:
            raise HTTPException(422, "Choose an address assigned to this computer")
        return f"http://{body.address}:{state.config.dashboard.port}"
    source = state.tunnel if body.connection == "control" else state.remote
    status = source.status if source else {}
    if not status.get("ready"):
        raise HTTPException(409, "The selected connection is not ready")
    raw = str(status.get("url", ""))
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError as exc:
        raise HTTPException(503, "The selected connection has an invalid address") from exc
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.path not in ("", "/")
            or parts.query or parts.fragment or "\\" in raw
            or (port is not None and not 1 <= port <= 65535)
            or any(c.isspace() for c in raw)):
        raise HTTPException(503, "The selected connection has an invalid address")
    return f"https://{parts.netloc}"


def build_router(state: ApiState, auth: DashboardAuth) -> APIRouter:
    router = APIRouter()

    @router.post("/api/network/links", response_model=AccessLink)
    def create_link(body: NewAccessLink, request: Request) -> JSONResponse:
        auth.require_write(request)
        if body.owner and not local_request(request):
            raise HTTPException(403, "An administrator link can only be made on this computer")
        origin = link_origin(state, body)  # Never issue a credential for a failed connection.
        identifier, secret = auth.create_guest_token(body.name, ttl_days=0, owner=body.owner,
                                                    connection=body.connection)
        result = AccessLink(id=identifier, name=body.name,
                            url=f"{origin}/#pair={quote(secret, safe='')}",
                            connection=body.connection,
                            access="admin" if body.owner else "view",
                            video_available=body.connection != "control")
        # Only this response contains the link. Persistence retains its digest, not the secret.
        return JSONResponse(result.model_dump(), headers={"Cache-Control": "no-store"})

    return router
