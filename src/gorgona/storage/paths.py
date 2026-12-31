"""Filesystem layout for runtime data (config vs. logs vs. db vs. evidence are kept separate)."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass(slots=True)
class DataPaths:
    root: Path
    data_dir: Path

    @classmethod
    def create(cls, root: Path, data_dir: str) -> DataPaths:
        dd = (root / data_dir) if not Path(data_dir).is_absolute() else Path(data_dir)
        p = cls(root=root, data_dir=dd)
        for d in (p.data_dir, p.events_dir, p.logs_dir, p.tmp_dir):
            d.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def db_path(self) -> Path:
        return self.data_dir / "gorgona.db"

    @property
    def events_dir(self) -> Path:
        return self.data_dir / "events"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    def event_dir(self, event_id: str, wall_ms: int) -> Path:
        day = time.strftime("%Y-%m-%d", time.localtime(wall_ms / 1000.0))
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", event_id):
            raise ValueError("invalid event directory identifier")
        d = self.events_dir / day / f"event_{event_id}"
        d.mkdir(parents=True, exist_ok=True)
        return d
