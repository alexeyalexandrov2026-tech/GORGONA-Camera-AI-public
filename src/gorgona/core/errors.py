"""Typed error hierarchy.

Every failure the application raises deliberately derives from :class:`GorgonaError`,
so callers can distinguish *our* well-understood failure modes from unexpected bugs.
Errors carry a machine-readable ``code`` and optional structured ``context`` (which must
never contain secrets — the logging layer redacts, but callers should not put credentials
here in the first place).
"""

from __future__ import annotations

from typing import Any


class GorgonaError(Exception):
    """Base class for all deliberate application errors."""

    code: str = "gorgona_error"

    def __init__(self, message: str, *, context: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.context: dict[str, Any] = context or {}

    def __str__(self) -> str:  # pragma: no cover - trivial
        if self.context:
            return f"{self.message} ({self.context})"
        return self.message


# --- Configuration -----------------------------------------------------------------
class ConfigError(GorgonaError):
    code = "config_error"


# --- Camera / transport ------------------------------------------------------------
class CameraError(GorgonaError):
    code = "camera_error"


class CameraConnectError(CameraError):
    code = "camera_connect_error"


class CameraAuthError(CameraError):
    code = "camera_auth_error"


class CameraStreamError(CameraError):
    code = "camera_stream_error"


class CameraTimeoutError(CameraError):
    code = "camera_timeout"


class DecodeError(CameraError):
    code = "decode_error"


# --- AI ----------------------------------------------------------------------------
class AIError(GorgonaError):
    code = "ai_error"


class ModelLoadError(AIError):
    code = "model_load_error"


# --- Storage -----------------------------------------------------------------------
class StorageError(GorgonaError):
    code = "storage_error"


class RetentionError(StorageError):
    code = "retention_error"


# --- Alerting ----------------------------------------------------------------------
class AlertError(GorgonaError):
    code = "alert_error"
