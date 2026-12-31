"""How much a sighting matters: a threat level, with its reasons in plain words.

Until 24 September every person was "high" and every car "warning", wherever and whenever: in a
week the driveway camera saw 111 cars (the street) and the yard 24 people at night, and a passer-by
looked exactly like somebody by the pool at two in the morning. This module weighs what a security
guard would weigh:

- what it is (a person counts far more than a car or a cat);
- where (street / perimeter / entry / private - the zone's role, else the camera's) and the mode
  the house is in (at home, asleep, away) - one table, below, so the whole policy reads at a glance;
- what it does (stays in one place, comes in from the driveway to the back, a car that keeps coming
  back), whether it belongs (a household car), whether it is unusual for the hour here, and whether
  the 1080p still confirmed it.

The result goes into the event (``metadata.threat``), sets its severity, and decides the alert
(alerting/dispatcher.py: only from ``alerts.min_threat`` up). Mode "off" still records the level,
but mutes the alert.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..config.schema import CameraConfig
from ..core.clock import monotonic
from ..core.types import BBox, Event, EventType, Severity
from .events import VEHICLE, classify
from .roles import ROLE_RANK, role_of

if TYPE_CHECKING:
    from ..service.security import SecurityState
    from ..storage.db import EventStore

LEVELS = ("none", "low", "medium", "high", "critical")
_FLOORS = ((80, "critical"), (65, "high"), (50, "medium"), (25, "low"))
SEVERITY_FOR_LEVEL = {"none": Severity.INFO, "low": Severity.WARNING, "medium": Severity.WARNING,
                      "high": Severity.HIGH, "critical": Severity.CRITICAL}
ROLE_REASON = {"street": "in the street", "perimeter": "on the perimeter",
               "entry": "at an entrance", "private": "in a private area"}
# What people and vehicles do, reported by the event engine and the pose model; the kind of thing
# doing it is the event's object class.
BEHAVIOURS = frozenset({EventType.LOITERING, EventType.RUNNING, EventType.VEHICLE_STOPPED,
                        EventType.PERSON_DOWN, EventType.CROUCHING})
ASSESSED = frozenset({EventType.PERSON_DETECTED, EventType.VEHICLE_DETECTED,
                      EventType.ANIMAL_DETECTED}) | BEHAVIOURS

# Points for being there, by what it is, the place's role, and the mode in force ("off" is
# weighed as "home" and muted). Read across: a person in the private yard is 30 while the family
# is at home in daylight, 70 once they are asleep, 75 when nobody is home.
PLACE: dict[str, dict[str, dict[str, int]]] = {
    "person": {
        "street":    {"home": 0,  "night": 10, "away": 10},
        "perimeter": {"home": 10, "night": 50, "away": 50},
        "entry":     {"home": 25, "night": 60, "away": 60},
        "private":   {"home": 30, "night": 70, "away": 75},
    },
    "vehicle": {
        "street":    {"home": 0,  "night": 0,  "away": 0},
        "perimeter": {"home": 5,  "night": 25, "away": 30},
        "entry":     {"home": 10, "night": 30, "away": 35},
        "private":   {"home": 20, "night": 45, "away": 45},
    },
    "animal": {
        "street":    {"home": 0,  "night": 0,  "away": 0},
        "perimeter": {"home": 0,  "night": 5,  "away": 5},
        "entry":     {"home": 0,  "night": 10, "away": 10},
        "private":   {"home": 5,  "night": 15, "away": 15},
    },
}
# What behaviour adds, by mode: in daylight at home the gardener lingering is nothing to report.
LINGER = {"home": 5, "night": 15, "away": 15}
RUNNING = {"home": 0, "night": 10, "away": 10}
STOPPED = {"home": 5, "night": 20, "away": 20}  # a car that came and stayed
CROUCHING = {"home": 5, "night": 20, "away": 20}  # low by somebody's car: how a break-in looks
DOWN_FLOOR = 65  # somebody who fell and stays down is at least "high", in every mode
CAME_IN = {"home": 0, "night": 10, "away": 10}  # from the perimeter to the back, in one visit
UNUSUAL = 10  # nobody here at this hour in four weeks
RETURNING_CAR = 15  # the same unknown plate again within the hour
CONFIRMED = 5  # found again on the 1080p still
WITH_OWN_CAR = -20  # somebody arriving with a household car is most likely the household
RETURN_WINDOW_S = 3600.0
# The owner's verdicts on like events (same camera, kind, place and mode, within an hour of the
# time of day, over the last two months): each "not a threat" more than "a threat" takes 10 off,
# each "a threat" more adds 10. Never "not a threat" while nobody is home: the gardener's hour is
# not a reason to shrug at somebody in the yard of an empty house.
FEEDBACK_STEP = 10
FEEDBACK_FLOOR = -30
FEEDBACK_CEILING = 20
FEEDBACK_DAYS = 60


def level_for(score: int) -> str:
    return next((level for floor, level in _FLOORS if score >= floor), "none")


def rank(level: str) -> int:
    return LEVELS.index(level) if level in LEVELS else 0


# A plate typed with Cyrillic letters that look Latin (as Russian plates are) against what the
# plate reader writes, which is Latin.
_CYRILLIC = (0x410, 0x412, 0x415, 0x41A, 0x41C, 0x41D, 0x41E, 0x420, 0x421, 0x422, 0x423, 0x425)
_LOOKALIKES = str.maketrans("".join(map(chr, _CYRILLIC)), "ABEKMHOPCTYX")


def plain_plate(text: str) -> str:
    return "".join(ch for ch in text.upper().translate(_LOOKALIKES) if ch.isalnum())


def same_plate(a: str, b: str) -> bool:
    """Equal, or one reading error apart (a letter misread, dropped or added) on a long plate."""
    a, b = plain_plate(a), plain_plate(b)
    if a == b:
        return True
    if min(len(a), len(b)) < 5 or abs(len(a) - len(b)) > 1:
        return False
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1] <= 1


def kind_of(ev: Event) -> str | None:
    found = classify(ev.object_class or "") if ev.type in BEHAVIOURS else None
    if found is not None:
        return found[1]
    return {EventType.PERSON_DETECTED: "person", EventType.VEHICLE_DETECTED: "vehicle",
            EventType.ANIMAL_DETECTED: "animal"}.get(ev.type)


@dataclass(slots=True, frozen=True)
class Threat:
    score: int
    level: str
    reasons: tuple[str, ...]
    mode: str
    muted: bool = False
    kind: str = ""  # person / vehicle / animal, and the place's role: what a verdict is filed under
    role: str = ""

    def to_metadata(self) -> dict[str, Any]:
        return {"score": self.score, "level": self.level, "reasons": list(self.reasons),
                "mode": self.mode, "muted": self.muted, "kind": self.kind, "role": self.role}


@dataclass(slots=True, frozen=True)
class Sighting:
    """What a visit has seen so far, for the next event of it to be weighed against."""

    camera_name: str
    role: str
    kind: str
    household_car: bool = False
    # Seen well enough to lead a visit. On the night of 24 September two weak "people" in a row
    # (a fence post, then a gate gap) made "came in from Driveway" and a critical alert.
    trusted: bool = True


class Baseline:
    """How often each camera sees each kind of thing, hour by hour, over the last four weeks."""

    WINDOW_DAYS = 28
    REFRESH_S = 3600.0
    MIN_HISTORY = 20  # fewer sightings than this and nothing is unusual yet

    def __init__(self, store: EventStore | None) -> None:
        self._store = store
        self._lock = threading.Lock()
        self._counts: dict[tuple[str, str, int], int] = {}
        self._totals: dict[tuple[str, str], int] = {}
        self._loaded_at = -1e9

    def _refresh(self) -> None:
        if self._store is None or monotonic() - self._loaded_at < self.REFRESH_S:
            return
        since = int((time.time() - self.WINDOW_DAYS * 86400) * 1000)
        counts = self._store.hourly_counts(since)
        totals: dict[tuple[str, str], int] = {}
        for (camera, kind, _hour), n in counts.items():
            totals[(camera, kind)] = totals.get((camera, kind), 0) + n
        with self._lock:
            self._counts, self._totals, self._loaded_at = counts, totals, monotonic()

    def unusual(self, camera_id: str, event_type: str, hour: int) -> bool:
        self._refresh()
        with self._lock:
            if self._totals.get((camera_id, event_type), 0) < self.MIN_HISTORY:
                return False
            return all(self._counts.get((camera_id, event_type, (hour + d) % 24), 0) == 0
                       for d in (-1, 0, 1))


@dataclass(slots=True)
class _Plates:
    seen: deque[tuple[float, str]] = field(default_factory=deque)
    lock: threading.Lock = field(default_factory=threading.Lock)


class ThreatAssessor:
    """Shared by every camera: weighs each person, vehicle and animal event before it alerts."""

    def __init__(self, security: SecurityState, baseline: Baseline | None = None,
                 store: EventStore | None = None, strong: float = 0.0) -> None:
        self._security = security
        self._baseline = baseline
        self._store = store  # the owner's verdicts (feedback table)
        self._plates = _Plates()
        # Below this (events.person_strong_confidence) and unconfirmed on 1080p, a sighting is
        # weighed on its own but never leads a visit. 0 trusts every sighting.
        self._strong = strong

    @property
    def loiter_s(self) -> float:
        return self._security.config.loiter_s

    @property
    def stopped_s(self) -> float:
        return self._security.config.stopped_s

    def assess(self, ev: Event, camera: CameraConfig,
               visit: list[Sighting] | None = None) -> tuple[Threat, Sighting]:
        kind = kind_of(ev) or "person"
        zone = next((z for z in camera.zones if z.name == ev.zone), None)
        role = role_of(zone, camera)
        chosen = self._security.effective()
        mode = "home" if chosen == "off" else chosen
        score = PLACE[kind][role][mode]
        reasons = [ROLE_REASON[role]]
        if mode == "night":
            reasons.append("night")
        elif mode == "away":
            reasons.append("nobody home")

        if ev.type is EventType.LOITERING:
            score += LINGER[mode]
            stayed = ev.metadata.get("dwell_s")
            reasons.append(f"stayed {stayed} s" if stayed else "lingering")
        elif ev.type is EventType.RUNNING:
            score += RUNNING[mode]
            reasons.append("running")
        elif ev.type is EventType.VEHICLE_STOPPED:
            score += STOPPED[mode]
            stood = ev.metadata.get("stopped_s")
            reasons.append(f"stopped {stood} s" if stood else "stopped")
        elif ev.type is EventType.CROUCHING:
            score += CROUCHING[mode]
            reasons.append("crouching by a car")
        elif ev.type is EventType.PERSON_DOWN:
            reasons.insert(0, "fell and is not getting up")
        earlier = [s for s in visit or [] if s.trusted]
        origin = next((s.camera_name for s in earlier
                       if s.role != "street" and ROLE_RANK[s.role] < ROLE_RANK[role]), None)
        if kind == "person" and origin and CAME_IN[mode]:
            score += CAME_IN[mode]
            reasons.append(f"came in from {origin}")

        household = self._household_car(ev)
        if household:
            score = min(score, 10)
            reasons.append(f"household car: {household}")
        elif kind == "vehicle":
            returns = self._returning(ev)
            if returns:
                score += RETURNING_CAR
                reasons.append(f"same car {returns + 1} times in an hour")
        if kind == "person" and any(s.household_car for s in earlier):
            score += WITH_OWN_CAR
            reasons.append("arrived with a household car")

        hour = time.localtime(ev.started_wall_ms / 1000).tm_hour
        if self._baseline is not None and self._baseline.unusual(ev.camera_id,
                                                                 _baseline_type(ev), hour):
            score += UNUSUAL
            reasons.append("unusual here at this hour")
        if ev.metadata.get("verified") is True:
            score += CONFIRMED
            reasons.append("confirmed on 1080p")
        shift, said = self._owner_says(ev.camera_id, kind, role, mode, hour)
        if said:
            score += shift
            reasons.append(said)

        down = ev.type is EventType.PERSON_DOWN
        # Somebody down by the pool is a safety matter, not a burglar: at least "high", and it
        # alerts even with the system switched off.
        score = max(DOWN_FLOOR if down else 0, score)
        threat = Threat(score, level_for(score), tuple(reasons), chosen,
                        muted=chosen == "off" and not down, kind=kind, role=role)
        trusted = ev.confidence >= self._strong or ev.metadata.get("verified") is True
        return threat, Sighting(camera.name, role, kind, household_car=bool(household),
                                trusted=trusted or bool(household))

    def _owner_says(self, camera_id: str, kind: str, role: str, mode: str,
                    hour: int) -> tuple[int, str]:
        """What the owner's verdicts on like events add or take off, and how to say so."""
        if self._store is None:
            return 0, ""
        since = int((time.time() - FEEDBACK_DAYS * 86400) * 1000)
        like = [f for f in self._store.feedback_for(camera_id, since)
                if f["kind"] == kind and f["role"] == role and f["mode"] == mode
                and min((f["hour"] - hour) % 24, (hour - f["hour"]) % 24) <= 1]
        benign = sum(f["verdict"] == "benign" for f in like)
        threat = sum(f["verdict"] == "threat" for f in like)
        net = benign - threat
        if net > 0 and mode != "away":
            return (max(FEEDBACK_FLOOR, -FEEDBACK_STEP * net),
                    f"you marked {benign} like this as not a threat")
        if net < 0:
            return (min(FEEDBACK_CEILING, FEEDBACK_STEP * -net),
                    f"you marked {threat} like this as a threat")
        return 0, ""

    def _plates_of(self, ev: Event) -> list[str]:
        # Descriptions cover the whole scene. A plate belongs to this event only if the
        # corresponding car is an unambiguous match for the triggering object.
        if kind_of(ev) != "vehicle":
            return []
        vehicles = [o for o in ev.metadata.get("objects") or []
                    if isinstance(o, dict) and o.get("label") in VEHICLE]
        candidates = []
        for obj in vehicles:
            box = obj.get("box")
            if obj.get("track_id") != ev.track_id:
                continue
            if (ev.bbox is not None and isinstance(box, list) and len(box) == 4
                    and all(isinstance(v, int | float) for v in box)
                    and ev.bbox.iou(BBox(*box)) >= 0.5):
                candidates.append(obj)
        if len(candidates) != 1 or not candidates[0].get("plate"):
            return []
        return [plain_plate(str(candidates[0]["plate"]))]

    def _household_car(self, ev: Event) -> str:
        for plate in self._plates_of(ev):
            for known in self._security.config.known_plates:
                if same_plate(plate, known.plate):
                    return known.name or known.plate
        return ""

    def _returning(self, ev: Event) -> int:
        """How often this unknown plate was seen in the past hour (and remember it)."""
        plates = self._plates_of(ev)
        if not plates:
            return 0
        now = monotonic()
        with self._plates.lock:
            seen = self._plates.seen
            while seen and now - seen[0][0] > RETURN_WINDOW_S:
                seen.popleft()
            before = sum(1 for _, p in seen if any(same_plate(p, q) for q in plates))
            seen.extend((now, p) for p in plates)
        return before


def _baseline_type(ev: Event) -> str:
    """Lingering, running and the rest count as the person or vehicle they are, in the history."""
    kind = kind_of(ev) if ev.type in BEHAVIOURS else None
    return f"{kind}_detected" if kind else str(ev.type.value)
