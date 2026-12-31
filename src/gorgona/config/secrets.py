"""Central secret access. Every read also registers the value with the log redactor so it can
never leak, and returns ``None`` for blank/unset variables.
"""

from __future__ import annotations

import os

from ..obs.logging import register_secret
from .vault import reveal


def get_secret(name: str) -> str | None:
    val = os.environ.get(name)
    if val is not None:
        val = val.strip()
    if not val:
        return None
    if name.startswith("CAMERA_"):
        val = reveal(name, val)
    register_secret(val)
    return val


def get_plain(name: str, default: str = "") -> str:
    """Non-secret env value (not registered for redaction), e.g. SMTP host/port."""
    return os.environ.get(name, default).strip()
