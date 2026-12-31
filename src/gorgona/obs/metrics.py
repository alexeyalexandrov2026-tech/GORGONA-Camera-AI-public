"""Thread-safe in-process metrics registry.

Counters only ever increase (frames_received_total, ...); gauges hold the latest value
(capture_fps, queue_depth, ...). A single global registry is snapshotted by the API/dashboard
and the health monitor. Deliberately dependency-free (no Prometheus client) to stay lean.
"""

from __future__ import annotations

import threading
from typing import Any


class Metrics:
    def __init__(self) -> None:
        self._counters: dict[str, float] = {}
        self._gauges: dict[str, float] = {}
        self._labels: dict[str, dict[str, float]] = {}
        self._lock = threading.Lock()

    def inc(self, name: str, amount: float = 1.0) -> None:
        with self._lock:
            self._counters[name] = self._counters.get(name, 0.0) + amount

    def gauge(self, name: str, value: float) -> None:
        with self._lock:
            self._gauges[name] = value

    def observe_labeled(self, name: str, label: str, value: float) -> None:
        """Set a gauge that is broken out per label (e.g. per-camera fps)."""
        with self._lock:
            self._labels.setdefault(name, {})[label] = value

    def get(self, name: str, default: float = 0.0) -> float:
        with self._lock:
            return self._counters.get(name, self._gauges.get(name, default))

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "counters": dict(self._counters),
                "gauges": dict(self._gauges),
                "labeled": {k: dict(v) for k, v in self._labels.items()},
            }


# Process-wide registry.
METRICS = Metrics()
