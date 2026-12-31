"""The house's security mode: at home, away, asleep, or off - and which of them it is right now.

The owner chose (24 September) a schedule plus a button: "home" turns into "night" by itself during
the night hours, and "away" or "off" is one tap in the dashboard or on the phone. The mode is kept
in data\\security.json rather than gorgona.yaml: it changes several times a day, from the phone, and
rewriting the configuration for that would be both slow and risky.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from ..config.schema import SecurityConfig
from ..core.clock import wall_ms
from ..obs.logging import get_logger

log = get_logger("SYSTEM", "gorgona.security")

MODES = ("home", "away", "night", "off")


def in_window(now: str, start: str, end: str) -> bool:
    """Is the time of day ``now`` ("HH:MM") inside start..end, which may wrap midnight?"""
    if start <= end:
        return start <= now < end
    return now >= start or now < end


class SecurityState:
    def __init__(self, path: Path, config: SecurityConfig) -> None:
        self._path = path
        self._config = config
        self._lock = threading.RLock()
        self._load_warning: str | None = None
        self._mode, self._changed_ms = self._load()

    def _load(self) -> tuple[str, int]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("mode") not in MODES:
                raise ValueError("invalid security mode")
            changed = data.get("changed_wall_ms", 0)
            if type(changed) is not int or changed < 0:
                raise ValueError("invalid security timestamp")
            return str(data["mode"]), changed
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError) as exc:
            self._load_warning = ("Security mode could not be read. Using the configured "
                                  f"default ({self._config.default_mode}).")
            log.warning("%s (%s)", self._load_warning, type(exc).__name__)
        return self._config.default_mode, 0

    @property
    def config(self) -> SecurityConfig:
        return self._config

    def update_config(self, config: SecurityConfig) -> None:
        """New schedule, lingering time or household cars, from the dashboard; no restart."""
        with self._lock:
            self._config = config

    @property
    def mode(self) -> str:
        """The mode chosen: what the owner set, before the schedule has its say."""
        return self._mode

    def set_mode(self, mode: str) -> None:
        if mode not in MODES:
            raise ValueError(f"unknown mode: {mode}")
        with self._lock:
            changed = wall_ms()
            temporary = self._path.with_suffix(".tmp")
            temporary.write_text(json.dumps({"mode": mode, "changed_wall_ms": changed}),
                                 encoding="utf-8")
            os.replace(temporary, self._path)
            self._mode, self._changed_ms = mode, changed
            self._load_warning = None
        log.info("security mode set to %s", mode)

    def effective(self, now: time.struct_time | None = None) -> str:
        """The mode in force: "home" is "night" during the scheduled night hours."""
        mode = self._mode
        config = self._config
        if mode == "home" and config.schedule:
            clock = time.strftime("%H:%M", now or time.localtime())
            if in_window(clock, config.night_start, config.night_end):
                return "night"
        return mode

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            effective = self.effective()
            return {"mode": self._mode, "effective": effective,
                    "automatic": effective != self._mode,
                    "changed_wall_ms": self._changed_ms or None,
                    "load_warning": self._load_warning,
                    "night_start": self._config.night_start, "night_end": self._config.night_end,
                    "schedule": self._config.schedule}
