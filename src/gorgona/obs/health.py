"""Component health registry.

Every long-lived subsystem (each camera worker, the AI engine, the recorder, each alert
provider, storage) registers a :class:`Component` and periodically calls :meth:`heartbeat` or
:meth:`set`. The dashboard reads :meth:`overall` to show honest, aggregate status and to flag
*degraded* conditions (e.g. AI down but video up).
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from ..core.clock import monotonic, wall_ms


class Status(str, Enum):
    OK = "ok"
    DEGRADED = "degraded"
    DOWN = "down"
    UNKNOWN = "unknown"

    @property
    def rank(self) -> int:
        """Coarse severity score. DEGRADED and UNKNOWN score equally on purpose: neither is a
        confirmed failure. Use :data:`_AGGREGATE_ORDER` when a deterministic winner is required."""
        return {"ok": 0, "degraded": 1, "down": 2, "unknown": 1}[self.value]


# Total order used to aggregate many components into one status. Unlike ``rank`` this never ties,
# so ``overall()`` cannot depend on dictionary insertion order.
_AGGREGATE_ORDER: dict[Status, int] = {
    Status.OK: 0,
    Status.UNKNOWN: 1,
    Status.DEGRADED: 2,
    Status.DOWN: 3,
}


@dataclass(slots=True)
class Component:
    name: str
    status: Status = Status.UNKNOWN
    detail: str = ""
    updated_monotonic: float = field(default_factory=monotonic)
    updated_wall_ms: int = field(default_factory=wall_ms)
    stale_after: float = 30.0

    def effective_status(self, now: float | None = None) -> Status:
        # A component that reported OK but stopped heart-beating is downgraded to DEGRADED: we no
        # longer have evidence it is healthy, but absence of a heartbeat alone is not proof it died.
        tick = monotonic() if now is None else now
        if self.status is Status.OK and (tick - self.updated_monotonic) > self.stale_after:
            return Status.DEGRADED
        return self.status


class HealthRegistry:
    def __init__(self) -> None:
        self._components: dict[str, Component] = {}
        self._lock = threading.Lock()

    def register(self, name: str, stale_after: float = 30.0) -> None:
        with self._lock:
            if name not in self._components:
                self._components[name] = Component(name=name, stale_after=stale_after)

    def set(self, name: str, status: Status, detail: str = "") -> None:
        with self._lock:
            comp = self._components.get(name)
            if comp is None:
                comp = Component(name=name)
                self._components[name] = comp
            comp.status = status
            comp.detail = detail
            comp.updated_monotonic = monotonic()
            comp.updated_wall_ms = wall_ms()

    def remove(self, name: str) -> None:
        """Forget a component entirely.

        Needed when a camera is deleted from a running system: its last reported status would
        otherwise linger, go stale, and drag :meth:`overall` down for a device that no longer
        exists. Removing an unknown name is a no-op.
        """
        with self._lock:
            self._components.pop(name, None)

    def heartbeat(self, name: str) -> None:
        with self._lock:
            comp = self._components.get(name)
            if comp is not None:
                comp.updated_monotonic = monotonic()
                comp.updated_wall_ms = wall_ms()

    def overall(self) -> Status:
        with self._lock:
            tick = monotonic()
            return max((c.effective_status(tick) for c in self._components.values()),
                       key=_AGGREGATE_ORDER.__getitem__, default=Status.UNKNOWN)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = monotonic()
            rows = [(c, c.effective_status(now)) for c in self._components.values()]
            worst = max((s for _, s in rows), key=_AGGREGATE_ORDER.__getitem__,
                        default=Status.UNKNOWN)
            return {
                "overall": worst.value,
                "components": [
                    {
                        "name": c.name,
                        "status": status.value,
                        "detail": c.detail,
                        "updated_wall_ms": c.updated_wall_ms,
                        "age_s": round(now - c.updated_monotonic, 1),
                    }
                    for c, status in rows
                ],
            }


HEALTH = HealthRegistry()
