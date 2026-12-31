"""Storage retention & quota enforcement.

Periodically: (1) delete events past their per-severity retention window, (2) if the events
directory exceeds ``max_disk_gb`` or free space drops below ``min_free_gb``, delete oldest
low-severity events first (critical kept longest), and (3) raise/clear a STORAGE_LOW signal. The
system drive is never allowed to fill from recordings.
"""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from ..config.schema import RetentionConfig, StorageConfig
from ..core.clock import wall_ms
from ..obs.logging import get_logger
from ..obs.metrics import METRICS
from ..storage.db import EventStore
from ..storage.delivery import RETENTION_MS
from ..storage.paths import DataPaths

log = get_logger("STORAGE", "gorgona.retention")

_SEV_DAYS = ("info", "warning", "high", "critical")


class RetentionManager:
    def __init__(
        self,
        cfg: StorageConfig,
        paths: DataPaths,
        store: EventStore,
        on_low: Callable[[float], None] | None = None,
        on_ok: Callable[[], None] | None = None,
        before_cleanup: Callable[[], bool] | None = None,
        can_remove: Callable[[Path], bool] | None = None,
    ) -> None:
        self._cfg = cfg
        self._paths = paths
        self._store = store
        self._on_low = on_low
        self._on_ok = on_ok
        self._before_cleanup = before_cleanup
        self._can_remove = can_remove
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="retention", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception as exc:
                log.error("retention pass failed: %s", exc)
            self._stop.wait(timeout=self._cfg.cleanup_interval_s)

    def run_once(self) -> None:
        # The archive runs first so that nothing is deleted before it has been copied. Only a
        # failing archive defers clean-up: on a busy camera there is always a file being copied
        # right now, and waiting for that moment to pass stopped clean-up 46 times in two days
        # (19 September) while the disk kept growing.
        if self._before_cleanup and not self._before_cleanup():
            log.warning("Retention deferred: the event archive is unavailable or paused")
            self._check_free_space()
            return
        self._expire_by_age()
        self._enforce_quota()
        self._check_free_space()
        self._prune_deliveries()

    def _prune_deliveries(self) -> None:
        """Finished alert deliveries are kept 90 days (storage/delivery.py), then forgotten."""
        try:
            removed = self._store.delivery.prune(wall_ms() - RETENTION_MS)
        except Exception as exc:
            log.error("delivery retention failed: %s", type(exc).__name__)
            return
        if any(removed.values()):
            log.info("retention: forgot %(deliveries)d delivery and %(intents)d intent rows",
                     removed)

    def _retention_days(self) -> dict[str, int]:
        r: RetentionConfig = self._cfg.retention
        return {
            "info": r.info_days,
            "warning": r.warning_days,
            "high": r.high_days,
            "critical": r.critical_days,
        }

    def _candidates(self, severity: str, cutoff: int) -> Iterator[dict[str, Any]]:
        cursor: tuple[int, str] | None = None
        while not self._stop.is_set():
            batch = self._store.retention_page(severity, cutoff, cursor)
            if not batch:
                return
            for row in batch:
                if self._stop.is_set():
                    return
                yield row
            cursor = (batch[-1]["started_wall_ms"], batch[-1]["event_id"])

    def _expire_by_age(self) -> None:
        now = wall_ms()
        for sev, days in self._retention_days().items():
            if days <= 0:
                continue
            removed = 0
            for row in self._candidates(sev, now - days * 86_400_000):
                if self._delete_evidence(row) is not None:
                    self._store.delete_event(row["event_id"])
                    removed += 1
            if removed:
                log.info("retention: removed %d %s events older than %dd", removed, sev, days)

    def _enforce_quota(self) -> None:
        max_bytes = int(self._cfg.max_disk_gb * (1024**3))
        size = self._dir_size(self._paths.events_dir)
        METRICS.gauge("events_bytes", size)
        if size <= max_bytes:
            return
        for sev in _SEV_DAYS:
            for row in self._candidates(sev, 2**63 - 1):
                freed = self._delete_evidence(row)
                if freed:
                    self._store.delete_event(row["event_id"])
                    size -= freed
                    if size <= max_bytes:
                        METRICS.gauge("events_bytes", size)
                        return
        METRICS.gauge("events_bytes", size)
        log.warning("retention: quota still exceeded, %.2f GB remain", size / (1024**3))

    def _check_free_space(self) -> None:
        free_gb = shutil.disk_usage(str(self._paths.data_dir)).free / (1024**3)
        METRICS.gauge("disk_free_gb", free_gb)
        if free_gb < self._cfg.min_free_gb:
            log.warning("low disk: %.1f GB free (< %.1f GB)", free_gb, self._cfg.min_free_gb)
            if self._on_low:
                self._on_low(free_gb)
        elif self._on_ok:
            self._on_ok()

    def _delete_evidence(self, row: dict[str, Any]) -> int | None:
        """None defers the database deletion. Zero permits age expiry of metadata only."""
        try:
            paths = {Path(row[k]).parent for k in (
                "snapshot_path", "before_path", "after_path", "clip_path") if row.get(k)}
            if not paths:
                return 0
            if len(paths) != 1:
                return None
            folder = paths.pop()
            root = self._paths.events_dir.resolve()
            if not folder.resolve().is_relative_to(root):
                return 0  # legacy external path, never touch it
            if (folder.resolve().parent.parent != root or folder.is_symlink()
                    or folder.is_junction() or folder.parent.is_symlink()
                    or folder.parent.is_junction()
                    or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", folder.parent.name)
                    or not folder.name.startswith("event_")):
                return None
            suffix = folder.name.removeprefix("event_")
            if not self._store.owns_directory(row["event_id"], suffix):
                return None
            try:
                folder.stat()
            except FileNotFoundError:
                return 0

            def manifest() -> dict[Path, tuple[int, int, int, int]]:
                result = {}
                for path in folder.iterdir():
                    if path.is_symlink() or not path.is_file():
                        raise OSError("unexpected entry in evidence directory")
                    stat = path.stat()
                    result[path] = (stat.st_size, stat.st_mtime_ns, stat.st_dev, stat.st_ino)
                    if path.name == "event.json":
                        data = json.loads(path.read_text(encoding="utf-8"))
                        if not isinstance(data, dict) or data.get("event_id") != row["event_id"]:
                            raise ValueError("event directory manifest mismatch")
                return result

            files = manifest()
            if self._can_remove and not all(self._can_remove(p) for p in files):
                return None
            if not self._store.owns_directory(row["event_id"], suffix) or files != manifest():
                return None
            shutil.rmtree(folder)
            return sum(stat[0] for stat in files.values()) if not folder.exists() else None
        except (OSError, ValueError) as exc:
            log.warning("Retention deferred for %s (%s)", row["event_id"], type(exc).__name__)
            return None

    @staticmethod
    def _dir_size(path: Path) -> int:
        total = 0
        if not path.exists():
            return 0
        for p in path.rglob("*"):
            if p.is_file():
                with contextlib.suppress(OSError):
                    total += p.stat().st_size
        return total
