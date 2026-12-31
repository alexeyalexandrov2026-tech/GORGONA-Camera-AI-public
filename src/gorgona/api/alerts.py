"""Alert settings from the dashboard: who is told, about what, how often, and when to keep quiet.

Only settings live here. The credentials a channel needs - the Telegram bot token, the mail
server, the webhook address - stay in config\\.env, edited by hand: this API never reads a secret
back out and never writes one. What it does say is whether each channel has its credentials,
because "Telegram is on but never sends" is otherwise a mystery.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from ..config.schema import ThreatLevel
from ..core.errors import ConfigError
from ..core.types import EventType
from .auth import DashboardAuth
from .state import ApiState

_TIME = r"^([01]\d|2[0-3]):[0-5]\d$"
_SEVERITY = Literal["info", "warning", "high", "critical"]


class QuietHoursPatch(BaseModel):
    model_config = {"extra": "forbid"}
    enabled: bool | None = None
    start: str | None = Field(default=None, pattern=_TIME)
    end: str | None = Field(default=None, pattern=_TIME)


class ChannelPatch(BaseModel):
    model_config = {"extra": "forbid"}
    enabled: bool | None = None
    min_severity: _SEVERITY | None = None


class AlertsPatch(BaseModel):
    """Only what the caller sends is changed; everything left out stays as it is."""

    model_config = {"extra": "forbid"}
    enabled: bool | None = None
    min_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    min_threat: ThreatLevel | None = None
    cooldown_s: float | None = Field(default=None, ge=0, le=86_400)
    quiet_hours: QuietHoursPatch | None = None
    windows: ChannelPatch | None = None
    telegram: ChannelPatch | None = None
    email: ChannelPatch | None = None
    webhook: ChannelPatch | None = None
    enabled_event_types: list[str] | None = None

    @field_validator("enabled_event_types")
    @classmethod
    def _known_types(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        known = {t.value for t in EventType}
        unknown = sorted(set(value) - known)
        if unknown:
            raise ValueError(f"unknown event types: {', '.join(unknown)}")
        return list(dict.fromkeys(value))  # as given, each once

    def payload(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True)


def _ready() -> dict[str, bool]:
    """Whether each channel has what it needs in config\\.env - yes or no, never the values."""
    from ..alerting.email_webhook import EmailNotifier, WebhookNotifier
    from ..alerting.telegram import TelegramNotifier

    return {
        "windows": True,  # nothing to configure
        "telegram": TelegramNotifier(enabled=True).enabled(),
        "email": EmailNotifier(enabled=True).enabled(),
        "webhook": WebhookNotifier(enabled=True).enabled(),
    }


def build_router(state: ApiState, auth: DashboardAuth) -> APIRouter:
    router = APIRouter(prefix="/api/alerts", tags=["alerts"])

    def body() -> dict[str, Any]:
        return {"alerts": state.config.alerts.model_dump(mode="json"), "ready": _ready(),
                "event_types": [t.value for t in EventType]}

    @router.get("")
    def read_alerts(request: Request) -> dict[str, Any]:
        auth.require_write(request)  # the owner's settings, like the list of paired phones
        return body()

    @router.patch("")
    def update_alerts(patch: AlertsPatch, request: Request) -> dict[str, Any]:
        if not state.config.dashboard.allow_write_api:
            raise HTTPException(403, "write API disabled by configuration")
        auth.require_write(request)
        if state.control is None:
            raise HTTPException(503, "settings cannot be changed right now")
        try:
            state.control.update_alerts(patch.payload())
        except ConfigError as exc:
            raise HTTPException(422, str(exc)) from exc
        return body()

    return router
