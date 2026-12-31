"""Opt-in cloud synchronization settings. Credentials are read from a private file."""

from __future__ import annotations

from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator, model_validator


class CloudSyncConfig(BaseModel):
    model_config = {"extra": "forbid"}

    enabled: bool = False
    endpoint: str = ""
    token_file: str = "secrets/cloud-node.token"
    batch_size: int = Field(32, ge=1, le=100)
    interval_s: float = Field(5.0, ge=0.25, le=3600, allow_inf_nan=False)
    request_timeout_s: float = Field(10.0, ge=0.5, le=30, allow_inf_nan=False)
    max_backoff_s: float = Field(300.0, ge=1, le=3600, allow_inf_nan=False)
    daily_request_limit: int = Field(3000, ge=1, le=3000)

    @field_validator("endpoint")
    @classmethod
    def _https_origin(cls, value: str) -> str:
        value = value.strip()
        if not value:
            return ""
        try:
            parsed = urlsplit(value)
            valid = (parsed.scheme == "https" and bool(parsed.hostname)
                     and parsed.username is None and parsed.password is None
                     and not parsed.query and not parsed.fragment and parsed.path in ("", "/")
                     and parsed.port != 0 and "?" not in value and "#" not in value
                     and "\\" not in value and not any(c.isspace() for c in value))
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("Cloud endpoint must be an HTTPS origin without credentials or path")
        return value.rstrip("/")

    @field_validator("token_file")
    @classmethod
    def _token_file(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Cloud token file location must not be empty")
        return value

    @model_validator(mode="after")
    def _configured(self) -> CloudSyncConfig:
        if self.enabled and not self.endpoint:
            raise ValueError("An HTTPS endpoint is required when cloud sync is enabled")
        return self
