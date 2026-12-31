"""Visits: what several cameras saw one after another, taken as one happening.

Somebody walks up the driveway, along the side of the house and into the back garden: three
cameras, three events - and until now three alerts. The events stay separate (each camera's
pictures and clip are evidence of their own) but share a visit, and the dispatcher sends one
alert per kind of thing seen in it - unless the visit becomes more serious.

A visit is time, not identity: any person, vehicle or animal on any camera within ``gap_s`` of
the last one joins the visit in progress. At a house that is what "a visit" means; somebody
arriving by car and walking to the door is one visit with a vehicle and a person in it. What the
visit has seen so far (``Sighting``: where, what, a household car) is what the next event of it
is weighed against in pipeline/threat.py - "came in from the driveway".
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..core.types import Event, EventType
from .events import classify

if TYPE_CHECKING:
    from .threat import Sighting

# The events a visit is made of; a camera going offline is no part of anybody's visit.
VISIT_KINDS: dict[EventType, str] = {
    EventType.PERSON_DETECTED: "person",
    EventType.VEHICLE_DETECTED: "vehicle",
    EventType.ANIMAL_DETECTED: "animal",
}
_KEEP = 32  # visits remembered for late assessments; each lasts at most visit_max_s


# What a person or vehicle does - lingering, running, stopping, falling - belongs to their visit.
_BEHAVIOURS = frozenset({EventType.LOITERING, EventType.RUNNING, EventType.VEHICLE_STOPPED,
                         EventType.PERSON_DOWN, EventType.CROUCHING})


def visit_kind(ev: Event) -> str | None:
    """person / vehicle / animal for the events a visit is made of; a behaviour is its object's."""
    kind = VISIT_KINDS.get(ev.type)
    if kind is None and ev.type in _BEHAVIOURS:
        found = classify(ev.object_class or "")
        kind = found[1] if found else None
    return kind


@dataclass(slots=True)
class _Visit:
    visit_id: str
    started_ms: int
    last_ms: int
    sightings: list[Sighting] = field(default_factory=list)


class VisitTracker:
    """Shared by every camera's pipeline: they report from their own threads."""

    def __init__(self, gap_s: float, max_s: float) -> None:
        self._gap_ms = int(gap_s * 1000)
        self._max_ms = int(max_s * 1000)
        self._lock = threading.Lock()
        self._current: _Visit | None = None
        self._recent: dict[str, _Visit] = {}

    def assign(self, ev: Event) -> str | None:
        """Put the event into the visit in progress, or start one. Sets and returns its id."""
        if self._gap_ms <= 0 or visit_kind(ev) is None:
            return None
        moment = ev.started_wall_ms
        with self._lock:
            visit = self._current
            if visit is not None and self._fits(visit, moment):
                # Cameras report from their own threads; one may arrive a moment late.
                visit.started_ms = min(visit.started_ms, moment)
                visit.last_ms = max(visit.last_ms, moment)
            else:
                visit = _Visit(uuid.uuid4().hex[:16], moment, moment)
                self._recent[visit.visit_id] = visit
                while len(self._recent) > _KEEP:
                    self._recent.pop(next(iter(self._recent)))
                if self._current is None or moment >= self._current.last_ms:
                    # Only something newer replaces the visit in progress; a report that
                    # turns up long after its moment must not cut the current one in two.
                    self._current = visit
            ev.visit_id = visit.visit_id
            return visit.visit_id

    def sightings(self, visit_id: str | None) -> list[Sighting]:
        """What the visit has seen so far, in the order it was assessed."""
        with self._lock:
            visit = self._recent.get(visit_id or "")
            return list(visit.sightings) if visit else []

    def record(self, visit_id: str | None, sighting: Sighting) -> None:
        with self._lock:
            visit = self._recent.get(visit_id or "")
            if visit is not None:
                visit.sightings.append(sighting)

    def _fits(self, visit: _Visit, moment: int) -> bool:
        return (visit.started_ms - self._gap_ms <= moment <= visit.last_ms + self._gap_ms
                and moment - visit.started_ms <= self._max_ms)
