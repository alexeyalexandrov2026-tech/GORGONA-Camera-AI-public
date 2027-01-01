"""Read-only, opt-in mobile history. No URLs, arbitrary files or HTTP proxying."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from .state import ApiState

PAGE = 25
CHUNK = 240 * 1024
MAX_CLIP = 64 * 1024 * 1024


def message(**values: Any) -> bytes:
    return b"J" + json.dumps(values, separators=(",", ":"), allow_nan=False).encode()


class PhoneHistory:
    """One bounded transfer per authenticated session, rechecked on every request."""

    def __init__(self, state: ApiState, enabled: bool) -> None:
        self.state = state
        self.enabled = enabled
        self._next: tuple[str, int, int, int] | None = None

    def read(self, request: str) -> bytes:
        if not self.enabled:
            return message(error="locked")
        try:
            if match := re.fullmatch(
                r"@1/(events|clips|alerts)/([0-9]{1,6})(?:/([A-Za-z0-9_-]{1,64}))?", request
            ):
                section, start, camera = match.groups()
                cameras = tuple(self.state.pipelines.copy())
                if camera:
                    cameras = (camera,) if camera in cameras else ()
                rows = self.state.store.phone_events(
                    cameras, section, int(start), PAGE + 1
                )
                return message(items=rows[:PAGE], more=len(rows) > PAGE)
            if match := re.fullmatch(r"@1/clip/([a-f0-9]{32})/([0-9]{1,8})", request):
                return self._clip(match[1], int(match[2]))
            if request == "@1/status":
                mode = self.state.security.effective() if self.state.security else None
                cfg = self.state.config.alerts
                return message(mode=mode, alerts=cfg.enabled, threshold=cfg.min_threat)
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            return message(error="unavailable")
        return message(error="invalid")

    def _clip(self, event_id: str, offset: int) -> bytes:
        row = self.state.store.get(event_id)
        if not row or row["camera_id"] not in self.state.pipelines or not row.get("clip_path"):
            return message(error="unavailable")
        root = self.state.paths.events_dir.resolve(strict=True)
        path = Path(row["clip_path"]).resolve(strict=True)
        if (not path.is_relative_to(root) or path.parent.name != "event_" + event_id
                or path.name not in ("clip.mp4", "original.mp4") or not path.is_file()):
            return message(error="unavailable")
        stat = path.stat()
        size = stat.st_size
        if size > MAX_CLIP:
            return message(error="large")
        if offset >= size or (offset and self._next != (event_id, offset, size, stat.st_mtime_ns)):
            return message(error="invalid")
        with path.open("rb") as source:
            source.seek(offset)
            data = source.read(CHUNK)
        if len(data) != min(CHUNK, size - offset):
            return message(error="unavailable")
        self._next = (event_id, offset + len(data), size, stat.st_mtime_ns)
        return b"B" + size.to_bytes(4, "big") + data
