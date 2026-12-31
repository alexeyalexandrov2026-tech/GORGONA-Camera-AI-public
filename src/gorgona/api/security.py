"""The security mode and its settings from the dashboard - and from the owner's phone.

The mode (home / away / night / off) is one tap: the owner sets "away" on leaving, from wherever
they are, so it is also open to the owner's phone through the internet (service/remote.py). The
settings - night hours, how long counts as lingering, the household's cars - are saved to
gorgona.yaml like the alert settings, and apply at once.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from ..config.schema import KnownPlate, SecurityMode
from ..core.errors import ConfigError
from .auth import DashboardAuth
from .state import ApiState

_TIME = r"^([01]\d|2[0-3]):[0-5]\d$"


class ModeChange(BaseModel):
    model_config = {"extra": "forbid"}
    mode: SecurityMode


class SecurityPatch(BaseModel):
    """Only what the caller sends is changed; everything left out stays as it is."""

    model_config = {"extra": "forbid"}
    schedule: bool | None = None
    night_start: str | None = Field(default=None, pattern=_TIME)
    night_end: str | None = Field(default=None, pattern=_TIME)
    loiter_s: float | None = Field(default=None, ge=5, le=600)
    stopped_s: float | None = Field(default=None, ge=10, le=3600)
    known_plates: list[KnownPlate] | None = Field(default=None, max_length=50)
    briefing: bool | None = None
    briefing_at: str | None = Field(default=None, pattern=_TIME)


def build_router(state: ApiState, auth: DashboardAuth) -> APIRouter:
    router = APIRouter(prefix="/api/security", tags=["security"])

    def body() -> dict[str, Any]:
        if state.security is None:
            raise HTTPException(503, "the security mode is not available")
        config = state.config.security
        return {**state.security.snapshot(), "loiter_s": config.loiter_s,
                "stopped_s": config.stopped_s,
                "briefing": config.briefing, "briefing_at": config.briefing_at,
                "known_plates": [p.model_dump() for p in config.known_plates]}

    @router.get("")
    def read_security(request: Request) -> dict[str, Any]:
        # The owner's alone, like the alert settings: "away" tells anyone that nobody is home.
        auth.require_write(request)
        return body()

    @router.post("/mode")
    def set_mode(change: ModeChange, request: Request) -> dict[str, Any]:
        auth.require_write(request)
        if state.security is None:
            raise HTTPException(503, "the security mode is not available")
        state.security.set_mode(change.mode)
        return body()

    @router.get("/briefing")
    def latest_briefing(request: Request) -> dict[str, Any]:
        """The last morning report (ai/briefing.py), for the card on the Live tab."""
        auth.require_write(request)
        rows = state.store.list(type="daily_report", limit=1)
        return {"report": rows[0] if rows else None}

    @router.post("/briefing")
    def briefing_now(request: Request) -> dict[str, Any]:
        """A report for the last twelve hours, now: shown, not stored and not sent."""
        from ..ai.briefing import build_report
        from ..obs.health import HEALTH

        auth.require_write(request)
        report = build_report(state.store, state.config.security,
                              health=HEALTH.snapshot()["components"])
        return {"report": {"metadata": report.to_metadata(), "started_wall_ms": report.until_ms}}

    @router.patch("")
    def update_security(patch: SecurityPatch, request: Request) -> dict[str, Any]:
        if not state.config.dashboard.allow_write_api:
            raise HTTPException(403, "write API disabled by configuration")
        auth.require_write(request)
        if state.control is None:
            raise HTTPException(503, "settings cannot be changed right now")
        try:
            state.control.update_security(patch.model_dump(mode="json", exclude_none=True))
        except ConfigError as exc:
            raise HTTPException(422, str(exc)) from exc
        return body()

    return router
