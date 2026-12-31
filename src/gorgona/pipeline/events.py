"""Event engine — turns per-frame observations into confirmed, de-duplicated events.

Design goals (from the spec): never alert on a single noisy frame; one logical happening ->
one event (+ optional resolution); vegetation/lighting/noise never generate alarms. It combines:

* **object events** (person/vehicle/animal) gated by tracker confirmation, zone membership,
  confidence and a per-track "emit once" rule + per-type cooldown, plus a memory of where
  vehicles and animals were already reported, so a still one is not reported again and again;
* **stationary-object** appear/remove (a bag left behind, an object taken);
* **infrastructure/health** events (offline/online/frozen/black/obstructed/moved) emitted only on
  state transitions.

It owns no I/O: confirmed events are handed to an ``on_event`` callback (persist + record + alert).
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from math import hypot
from typing import Any

from ..config.schema import CameraConfig, EventsConfig, ZoneConfig
from ..core.clock import monotonic, wall_ms
from ..core.types import BBox, Detection, Event, EventType, Frame, Severity, Track
from ..obs.logging import get_logger
from .places import RELEASE_TRAVEL, STATIC_FRAMES, STATIC_TRAVEL, PlaceMemory, same_place, travelled
from .roles import ROLE_RANK, role_of
from .zones import ZoneSet

log = get_logger("EVENT", "gorgona.events")

VEHICLE = {"car", "truck", "bus", "motorcycle", "bicycle"}
CAR_LIKE = {"car", "truck", "bus"}
EDGE_PX = 2.0  # a box this close to the left or right border of the picture touches it
INSIDE_COVER = 0.9  # a "person" box this much inside a car's box...
INSIDE_HEIGHT = 0.6  # ...and less than this share of the car's height lies within the car
ANIMAL = {"dog", "cat", "bird", "horse", "sheep", "cow", "bear"}
OBJECT = {"backpack", "handbag", "suitcase", "bottle", "potted plant", "chair", "bench"}

OnEvent = Callable[[Event, Frame | None, list[Detection]], None]

# Spot memory (see EventEngine._seen_here). Only kinds that can legitimately stand still for
# hours; a person is always reported.
SPOT_KINDS = {"vehicle", "animal"}
SPOT_IOU = 0.3  # boxes overlapping this much are the same place...
SPOT_COVER = 0.7  # ...as is a box lying mostly inside the other (the detector's box wobbles)
MAX_SPOTS = 64
# A place marked as a false alarm (see EventEngine._suppressed). A box mostly inside the marked
# one still counts - the detector's box for a still object wobbles - but only if the two are of
# a like size: a person walking through a large dismissed patch is a different thing.
SUPPRESSION_COVER = 0.85
SUPPRESSION_MIN_RATIO = 1 / 3
# A watched zone's sensitivity moves the confidence an object needs there: "low" asks more (a
# zone over a busy street), "high" asks less (the front door) - the same direction the motion
# preset already uses. "medium" is no change at all, and is what every zone written before this
# existed carries, so wiring it changes nothing for any of them.
ZONE_CONFIDENCE_SHIFT = {"low": 0.15, "medium": 0.0, "high": -0.15}

_SEVERITY: dict[EventType, Severity] = {
    EventType.PERSON_DETECTED: Severity.HIGH,
    EventType.VEHICLE_DETECTED: Severity.WARNING,
    EventType.ANIMAL_DETECTED: Severity.INFO,
    EventType.LOITERING: Severity.HIGH,
    EventType.RUNNING: Severity.WARNING,
    EventType.VEHICLE_STOPPED: Severity.WARNING,
    EventType.PERSON_DOWN: Severity.CRITICAL,
    EventType.CROUCHING: Severity.HIGH,
    EventType.OBJECT_DETECTED: Severity.WARNING,
    EventType.OBJECT_APPEARED: Severity.WARNING,
    EventType.OBJECT_REMOVED: Severity.WARNING,
    EventType.MOTION_STARTED: Severity.INFO,
    EventType.SCENE_CHANGED: Severity.WARNING,
    EventType.CAMERA_MOVED: Severity.HIGH,
    EventType.CAMERA_OBSTRUCTED: Severity.CRITICAL,
    EventType.STREAM_FROZEN: Severity.HIGH,
    EventType.BLACK_FRAME: Severity.WARNING,
    EventType.CAMERA_OFFLINE: Severity.CRITICAL,
    EventType.CAMERA_ONLINE: Severity.INFO,
    EventType.DECODER_FAILURE: Severity.HIGH,
    EventType.STORAGE_LOW: Severity.CRITICAL,
    EventType.SYSTEM_RECOVERED: Severity.INFO,
    EventType.RECONNECTING: Severity.WARNING,
}


# The trust layer (audit of 24 September): with the person threshold lowered to 0.3, 433 "people"
# came in 16.7 hours against 59 in the week before - a fence post, a gate gap, a car headrest, a
# shadow, 160 times one thing on a lawn across the street - and every weak one was still. A real
# person below person_strong_confidence has moved at some point to be there, so a weak human is
# reported only once movement has been seen inside its box within MOTION_MEMORY_FRAMES analysed
# frames (about three seconds). A face must move to count at all; a hand alone (the palm
# detector finds them in foliage at 0.8) is never a person.
MOTION_MEMORY_FRAMES = 12
MOTION_COVER = 0.15  # a moving region must cover this share of the box
# Movement alone is not enough: on the replay of 24 September the garden's leaves, lit by the
# infrared and moved by the wind, passed it. So a weak human that has moved is also looked at
# closely - the frame around its box shown to the detector at full size (ai/verify.py) - and
# must be a clear person there. Leaves up close are no person; a real one far away is seen
# better. Asked again at most every CLOSER_LOOK_EVERY analysed frames while the track waits.
CLOSER_LOOK_EVERY = 8

# A closer look: (frame, box) -> the confidence of the same kind found there, 0.0 if none.
CloserLook = Callable[[Frame, BBox], float]


def _covers(region: BBox, box: BBox, share: float) -> bool:
    if box.area <= 0:
        return False
    overlap_w = max(0.0, min(region.x2, box.x2) - max(region.x1, box.x1))
    overlap_h = max(0.0, min(region.y2, box.y2) - max(region.y1, box.y1))
    return overlap_w * overlap_h / box.area >= share


# Running: the centre of a person's box moving faster than this many of their own heights a
# second (walking is under one), for at least RUN_FOR_S.
RUN_SPEED = 1.8
RUN_FOR_S = 1.0
STILL_FRAC = 0.03  # a vehicle whose centre stays within this share of the frame is standing


def _speed(trail: deque[tuple[float, float, float, float]]) -> float | None:
    """Heights per second over the last second and a half of a trail, if long enough to say."""
    if len(trail) < 3:
        return None
    now = trail[-1][0]
    recent = [p for p in trail if now - p[0] <= 1.5]
    dt = now - recent[0][0]
    if dt < 0.6:
        return None
    height = sum(p[3] for p in recent) / len(recent)
    # Net displacement becomes zero on a U-turn; measure the actual travelled path.
    distance = sum(hypot(b[1] - a[1], b[2] - a[2])
                   for a, b in pairwise(recent))
    return distance / dt / max(1.0, height)


def classify(label: str) -> tuple[EventType, str] | None:
    if label in ("person", "face", "hand"):
        return EventType.PERSON_DETECTED, "person"
    if label in VEHICLE:
        return EventType.VEHICLE_DETECTED, "vehicle"
    if label in ANIMAL:
        return EventType.ANIMAL_DETECTED, "animal"
    return None


@dataclass(slots=True)
class _Spot:
    kind: str
    bbox: BBox
    last: float


@dataclass(slots=True, frozen=True)
class SuppressionRule:
    """A place the owner marked as a false alarm: nothing of this kind is reported there.

    ``box`` is in fractions of the frame, so it survives a change of stream resolution.
    """

    rule_id: str
    kind: str  # person / vehicle / animal - the same buckets classify() returns
    box: BBox
    expires_wall_ms: int | None = None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> SuppressionRule:
        expires = row.get("expires_wall_ms")
        return cls(rule_id=str(row["rule_id"]), kind=str(row["kind"]),
                   box=BBox(float(row["x1"]), float(row["y1"]), float(row["x2"]),
                            float(row["y2"])),
                   expires_wall_ms=int(expires) if expires else None)


@dataclass(slots=True)
class _Followed:
    """A track already reported, followed for what it does next: the most sensitive place it was
    reported in, whether it has lingered, run or (a vehicle) stopped, and where it has been."""

    rank: int
    lingered: bool = False
    ran: bool = False
    fast_since: float | None = None
    stopped: bool = False
    still_at: tuple[float, float] | None = None
    still_since: float = 0.0
    trail: deque[tuple[float, float, float, float]] = field(
        default_factory=lambda: deque(maxlen=12))  # (time, x, y, height)


@dataclass(slots=True)
class _Stationary:
    label: str
    bbox: BBox
    since: float
    last_seen: float
    reported_appeared: bool = False


class EventEngine:
    def __init__(
        self, cam: CameraConfig, cfg: EventsConfig, zones: ZoneSet, on_event: OnEvent,
        suppressions: Sequence[SuppressionRule] = (),
        loiter_s: Callable[[], float] = lambda: 30.0,
        stopped_s: Callable[[], float] = lambda: 60.0,
        closer_look: CloserLook | None = None,
        places: PlaceMemory | None = None,
    ) -> None:
        self._cam = cam
        self._cfg = cfg
        self._zones = zones
        self._on_event = on_event
        # Read each time: the owner changes them in the dashboard (security.loiter_s, stopped_s).
        self._loiter_s = loiter_s
        self._stopped_s = stopped_s
        self._emitted: dict[int, _Followed] = {}
        self._cooldowns: dict[str, float] = {}
        self._infra_state: dict[str, bool] = {}
        # When the current outage began, or None while the camera is delivering frames.
        self._offline_since: float | None = None
        self._offline_wall = 0
        self._stationary: dict[int, _Stationary] = {}
        self._spots: list[_Spot] = []
        self._motion_since: float | None = None
        self._motion_last = -1e9
        self._motion_reported = False
        self._motion_emitted = -1e9
        # Moving regions of the last analysed frames, and the tracks already seen moving: the
        # proof a weak human needs (see MOTION_MEMORY_FRAMES).
        self._motion_history: deque[list[BBox]] = deque(maxlen=MOTION_MEMORY_FRAMES)
        self._moved: set[int] = set()
        self._held: set[int] = set()
        self._closer_look = closer_look
        # track id -> (best closer-look confidence so far, frame count at the last look)
        self._looked: dict[int, tuple[float, int]] = {}
        self._frames = 0
        # Habituation (pipeline/places.py): where "people" stand still again and again. Human
        # tracks are followed - first box, last box, analysed frames - until they end.
        self._places = places
        self._humans: dict[int, tuple[BBox | None, BBox, int]] = {}
        self.unproven = 0  # human tracks held back for want of proof, for the System tab
        self._vehicle_boxes: list[BBox] = []
        # Replaced whole, never changed in place: the dashboard adds and removes rules from its
        # own thread while analysis reads them.
        self._suppressions: tuple[SuppressionRule, ...] = tuple(suppressions)
        self._suppressions_lock = threading.Lock()

    def reset_view(self) -> None:
        """Forget evidence tied to an uninterrupted view, keeping owner rules and outages."""
        for state in (self._emitted, self._stationary, self._spots, self._motion_history,
                      self._moved, self._held, self._looked, self._humans, self._vehicle_boxes):
            state.clear()
        self._motion_since = None
        self._motion_last = self._motion_emitted = -1e9
        self._motion_reported = False
        self._frames = 0

    def set_zones(self, zones: ZoneSet) -> None:
        self._zones = zones

    # -- object events ------------------------------------------------------------------
    def process_tracks(
        self, tracks: list[Track], detections: list[Detection], frame: Frame
    ) -> None:
        live_ids = set()
        # Cars in view now: a "person" lying inside one is often a part of it (see _demanding).
        self._vehicle_boxes = [t.bbox for t in tracks if t.label in CAR_LIKE]
        for t in tracks:
            live_ids.add(t.track_id)
            if self._places is not None and t.label == "person" and t.confirmed and not t.misses:
                first, _last, seen = self._humans.get(t.track_id, (t.first_bbox, t.bbox, 0))
                self._humans[t.track_id] = (first, t.bbox, seen + 1)
            human = t.label in ("person", "face", "hand")
            required = ((self._cfg.person_confirm_frames or self._cfg.confirm_frames)
                        if human else self._cfg.confirm_frames)
            if t.misses or not t.confirmed or t.hits < required:
                continue
            if t.track_id in self._emitted:
                self._follow(t, frame, detections)
                continue
            cls = classify(t.label)
            if cls is None:
                # Left objects have no zone of their own: the plain threshold, as always.
                if t.confidence >= self._cfg.min_confidence:
                    self._track_stationary(t)
                continue

            if (cls[1] != "person" and t.first_bbox is not None
                    and frame.width > 0 and frame.height > 0):
                dx = (t.bbox.center[0] - t.first_bbox.center[0]) / frame.width
                dy = (t.bbox.center[1] - t.first_bbox.center[1]) / frame.height
                if (dx**2 + dy**2) ** 0.5 < self._cfg.min_displacement_frac:
                    continue

            etype, oclass = cls
            cx, cy = t.bbox.center
            if not self._zones.is_allowed_point(cx, cy):
                continue
            zone = self._zones.zone_for_point(cx, cy)
            if t.confidence < self._min_confidence(zone, person=oclass == "person"):
                continue
            # Not marked emitted: the proof may still come - the person moves, or is seen better.
            if oclass == "person" and not self._proven(t, frame):
                continue
            if zone is not None:
                if oclass == "person" and not zone.person_alerts:
                    continue
                if oclass == "vehicle" and not zone.vehicle_alerts:
                    continue
                if oclass == "animal" and not zone.animal_alerts:
                    continue
            # Neither check marks the track emitted: if the object later leaves the place, it
            # is reported there.
            if self._suppressed(oclass, t.bbox, frame):
                continue
            if oclass in SPOT_KINDS and self._seen_here(oclass, t.bbox):
                continue
            followed = _Followed(ROLE_RANK[role_of(zone, self._cam)])
            if not self._cooldown_ok(f"{etype.value}"):
                self._emitted[t.track_id] = followed
                continue
            ev = Event(
                camera_id=self._cam.id,
                camera_name=self._cam.name,
                type=etype,
                severity=_SEVERITY[etype],
                started_wall_ms=wall_ms(),
                confidence=t.confidence,
                object_class=t.label,
                track_id=t.track_id,
                zone=zone.name if zone else None,
                bbox=t.bbox,
                metadata={"human_evidence": t.label} if t.label in ("face", "hand") else {},
            )
            self._emitted[t.track_id] = followed
            if oclass in SPOT_KINDS:
                self._remember(oclass, t.bbox)
            self._emit(ev, frame, detections)
        # Forget departed tracks; monotonically increasing IDs must not leak memory.
        self._emitted = {tid: f for tid, f in self._emitted.items() if tid in live_ids}
        self._moved &= live_ids
        self._held &= live_ids
        self._looked = {tid: v for tid, v in self._looked.items() if tid in live_ids}
        self._learn_places(live_ids, frame.wall_ms)
        self._reap_stationary(live_ids, frame)

    def _learn_places(self, live_ids: set[int], at_ms: int) -> None:
        """Human tracks that ended without going anywhere leave a sighting at their place."""
        if self._places is None:
            return
        for tid in [tid for tid in self._humans if tid not in live_ids]:
            first, last, seen = self._humans.pop(tid)
            if seen >= STATIC_FRAMES and travelled(first, last) < STATIC_TRAVEL:
                self._places.note_still(last, at_ms)

    def end_of_view(self, at_ms: int) -> None:
        """The watching stops here (a replayed clip's last frame): tracks still open end now."""
        self._learn_places(set(), at_ms)

    def note_motion(self, regions: list[BBox]) -> None:
        """Every analysed frame's moving regions, kept a few seconds for the trust layer."""
        self._motion_history.append(list(regions))
        self._frames += 1

    def _proven(self, t: Track, frame: Frame) -> bool:
        """Is this human worth reporting yet? See MOTION_MEMORY_FRAMES and CLOSER_LOOK_EVERY."""
        if not self._cfg.person_proof:
            return True
        strong = self._cfg.person_strong_confidence
        # At a place where "people" have stood still again and again, only one that walks
        # counts: whoever comes to the mailbox arrives from elsewhere.
        at_still_place = (self._places is not None and t.label == "person"
                          and travelled(t.first_bbox, t.bbox) < RELEASE_TRAVEL
                          and self._places.known_at(t.bbox, frame.wall_ms))
        demanding = None if at_still_place else self._demanding(t, frame)
        if demanding is not None:
            # At the border of the picture, or inside a car's box: foliage at the lens and car
            # parts fool the closer look too, so only a clearly seen person counts here, or one
            # that walks in (26 September: garden leaves at 0.35-0.54 passed, a person at the
            # driveway's edge scored 0.63).
            if t.track_id not in self._moved and any(
                    _covers(region, t.bbox, MOTION_COVER)
                    for regions in self._motion_history for region in regions):
                self._moved.add(t.track_id)
            if t.confidence >= demanding and (t.track_id in self._moved
                                              or self._clearly_seen(t, demanding)):
                return True
        elif t.label != "hand" and not at_still_place:
            if t.track_id not in self._moved and any(
                    _covers(region, t.bbox, MOTION_COVER)
                    for regions in self._motion_history for region in regions):
                self._moved.add(t.track_id)
            # A strong detection counts at once where something moved in its box; a still
            # one must stay strong for person_strong_frames detections (1: at once, as before).
            if t.label != "face" and t.confidence >= strong and (
                    t.track_id in self._moved or self._clearly_seen(t, strong)):
                return True
            # A face behind a gate may show the detector no body at all: moving is its proof.
            if t.track_id in self._moved and (t.label == "face"
                                              or self._looks_like_one(t, frame, strong)):
                return True
        if t.track_id not in self._held:
            self._held.add(t.track_id)
            self.unproven += 1
        return False

    def _demanding(self, t: Track, frame: Frame) -> float | None:
        """The stricter confidence a person needs where decoys gather, or None where it doesn't.

        Two places, each switched on by its setting: the left or right border of the picture
        (``edge_strong_confidence``), for a box that has not come inward; and inside a car's box,
        for a box much shorter than the car (``inside_vehicle_confidence``). Whoever walks in from
        the border or away from the car travels, and is judged as anywhere else.
        """
        if t.label != "person" or travelled(t.first_bbox, t.bbox) >= RELEASE_TRAVEL:
            return None
        cfg, box = self._cfg, t.bbox
        needed: float | None = None
        width = float(frame.image.shape[1]) if frame.image is not None else 0.0
        if (cfg.edge_strong_confidence is not None and width
                and (box.x1 <= EDGE_PX or box.x2 >= width - EDGE_PX)):
            needed = cfg.edge_strong_confidence
        if cfg.inside_vehicle_confidence is not None and any(
                _covers(car, box, INSIDE_COVER) and box.height < INSIDE_HEIGHT * car.height
                for car in self._vehicle_boxes):
            needed = max(needed or 0.0, cfg.inside_vehicle_confidence)
        return needed

    def _clearly_seen(self, t: Track, strong: float) -> bool:
        """Strong now, and for person_strong_frames detections in a row (see the config)."""
        need = self._cfg.person_strong_frames
        latest = (t.recent or [t.confidence])[-need:]
        return t.confidence >= strong and len(latest) >= need and min(latest) >= strong

    def _looks_like_one(self, t: Track, frame: Frame, strong: float) -> bool:
        """A weak human that has moved, looked at closely: a clear person there, or not yet."""
        if self._closer_look is None:
            return True
        best, at = self._looked.get(t.track_id, (0.0, -CLOSER_LOOK_EVERY))
        if best >= strong:
            return True
        if self._frames - at < CLOSER_LOOK_EVERY:
            return False
        try:
            seen = self._closer_look(frame, t.bbox)
        except Exception as exc:  # a failed look must not report or lose anything by itself
            log.warning("closer look failed: %s", exc)
            seen = 0.0
        best = max(best, seen)
        self._looked[t.track_id] = (best, self._frames)
        return best >= strong

    def _follow(self, t: Track, frame: Frame, detections: list[Detection]) -> None:
        """A person or vehicle already reported: report what it does next.

        Somebody who crosses from a perimeter zone to the one by the back door is reported there
        too, cooldown or not - that is the moment that matters. Somebody who runs is reported
        once, as is somebody who stays in one place for ``loiter_s``; a vehicle that drove in and
        stays put for ``stopped_s`` is reported as stopped. The threat assessment decides whether
        any of it is worth an alert.
        """
        cls = classify(t.label)
        if cls is None or cls[1] not in ("person", "vehicle"):
            return
        kind = cls[1]
        # A face/palm box is not a whole body: its motion cannot establish running or posture.
        if t.label in ("face", "hand"):
            return
        cx, cy = t.bbox.center
        if not self._zones.is_allowed_point(cx, cy):
            return
        zone = self._zones.zone_for_point(cx, cy)
        allowed = zone is None or (zone.person_alerts if kind == "person" else zone.vehicle_alerts)
        if not allowed or self._suppressed(kind, t.bbox, frame):
            return
        followed = self._emitted[t.track_id]
        role = role_of(zone, self._cam)
        if kind == "vehicle":
            self._follow_vehicle(t, followed, zone, role, frame, detections)
            return
        if ROLE_RANK[role] > followed.rank:
            followed.rank = ROLE_RANK[role]
            self._emit(self._track_event(EventType.PERSON_DETECTED, t, zone,
                                         {"went_deeper": True}), frame, detections)
            return
        now = t.last_monotonic
        followed.trail.append((now, cx, cy, t.bbox.height))
        speed = _speed(followed.trail)
        if not followed.ran and speed is not None and speed >= RUN_SPEED:
            if followed.fast_since is None:
                followed.fast_since = now
            if now - followed.fast_since >= RUN_FOR_S:
                followed.ran = True
                self._emit(self._track_event(EventType.RUNNING, t, zone,
                                             {"speed": round(speed, 1)}), frame, detections)
                return
        elif speed is not None and speed < RUN_SPEED:
            followed.fast_since = None
        stayed = t.last_monotonic - t.first_monotonic
        if not followed.lingered and role != "street" and stayed >= self._loiter_s():
            followed.lingered = True
            self._emit(self._track_event(EventType.LOITERING, t, zone,
                                         {"dwell_s": int(stayed)}), frame, detections)

    def _follow_vehicle(self, t: Track, followed: _Followed, zone: ZoneConfig | None, role: str,
                        frame: Frame, detections: list[Detection]) -> None:
        """A vehicle that drove in (it was reported moving) and has not moved since."""
        if followed.stopped or role == "street":
            return
        now, centre = t.last_monotonic, t.bbox.center
        limit = STILL_FRAC * max(1, frame.width)
        if (followed.still_at is None
                or abs(centre[0] - followed.still_at[0]) > limit
                or abs(centre[1] - followed.still_at[1]) > limit):
            followed.still_at, followed.still_since = centre, now
            return
        stood = now - followed.still_since
        if stood >= self._stopped_s():
            followed.stopped = True
            self._emit(self._track_event(EventType.VEHICLE_STOPPED, t, zone,
                                         {"stopped_s": int(stood)}), frame, detections)

    def _track_event(self, etype: EventType, t: Track, zone: ZoneConfig | None,
                     metadata: dict[str, Any]) -> Event:
        return Event(
            camera_id=self._cam.id,
            camera_name=self._cam.name,
            type=etype,
            severity=_SEVERITY[etype],
            started_wall_ms=wall_ms(),
            confidence=t.confidence,
            object_class=t.label,
            track_id=t.track_id,
            zone=zone.name if zone else None,
            bbox=t.bbox,
            metadata=metadata,
        )

    def _seen_here(self, kind: str, bbox: BBox) -> bool:
        """Was a ``kind`` already reported at this place recently?

        The detector loses and re-finds a still object again and again, and every time the tracker
        gives it a new id, so per-track dedup cannot help; nor can the displacement gate, because
        the box's height alone can jump by a quarter of the frame. On 16 September the deck camera
        reported its grill as a car eleven times in ninety minutes. Remembering where alerts came
        from - and refreshing that memory while the object stays - ends such series.
        """
        memory = self._cfg.static_memory_s
        if memory <= 0:
            return False
        now = monotonic()
        self._spots = [s for s in self._spots if now - s.last <= memory]
        for spot in self._spots:
            if spot.kind == kind and same_place(spot.bbox, bbox, iou=SPOT_IOU, cover=SPOT_COVER):
                spot.last = now
                return True
        return False

    def _min_confidence(self, zone: ZoneConfig | None, *, person: bool = False) -> float:
        """The confidence an object needs to be reported: shifted by its watched zone's setting."""
        base = self._cfg.min_confidence
        if person and self._cfg.person_min_confidence is not None:
            base = self._cfg.person_min_confidence
        if zone is None:
            return base
        return min(1.0, max(0.0, base + ZONE_CONFIDENCE_SHIFT.get(zone.sensitivity, 0.0)))

    def _suppressed(self, kind: str, bbox: BBox, frame: Frame) -> bool:
        """Did the owner mark this place as a false alarm for this kind of thing?

        The automatic spot memory above forgets after half an hour, knows only vehicles and
        animals, and is lost on restart. This is the owner's own correction - a shadow taken for
        a person, the grill taken for a car - so it holds for every kind, and until removed.
        """
        rules = self._suppressions
        if not rules or frame.width <= 0 or frame.height <= 0:
            return False
        now = wall_ms()
        box = BBox(*bbox.normalized(frame.width, frame.height))
        return any(
            rule.kind == kind
            and (rule.expires_wall_ms is None or rule.expires_wall_ms > now)
            and same_place(rule.box, box, iou=self._cfg.suppression_iou,
                           cover=SUPPRESSION_COVER, min_ratio=SUPPRESSION_MIN_RATIO)
            for rule in rules
        )

    def add_suppression(self, rule: SuppressionRule) -> None:
        """Takes effect on the next frame - no restart."""
        with self._suppressions_lock:
            others = tuple(r for r in self._suppressions if r.rule_id != rule.rule_id)
            self._suppressions = (*others, rule)

    def remove_suppression(self, rule_id: str) -> None:
        with self._suppressions_lock:
            self._suppressions = tuple(r for r in self._suppressions if r.rule_id != rule_id)

    def _remember(self, kind: str, bbox: BBox) -> None:
        if self._cfg.static_memory_s <= 0:
            return
        self._spots.append(_Spot(kind, bbox, monotonic()))
        del self._spots[:-MAX_SPOTS]

    def _track_stationary(self, t: Track) -> None:
        if t.label not in OBJECT:
            return
        now = monotonic()
        st = self._stationary.get(t.track_id)
        if st is None:
            self._stationary[t.track_id] = _Stationary(
                label=t.label, bbox=t.bbox, since=now, last_seen=now
            )
            return
        st.last_seen = now
        if st.bbox.iou(t.bbox) < 0.5:  # moved -> reset persistence
            st.bbox = t.bbox
            st.since = now
            st.reported_appeared = False

    def _reap_stationary(self, live_ids: set[int], frame: Frame) -> None:
        now = monotonic()
        for tid, st in list(self._stationary.items()):
            if (not st.reported_appeared and tid not in live_ids
                    and now - st.last_seen >= max(1.0, self._cfg.object_persist_s)):
                del self._stationary[tid]
                continue
            # appeared: persisted long enough and still present
            if (
                not st.reported_appeared
                and tid in live_ids
                and (now - st.since) >= self._cfg.object_persist_s
            ):
                st.reported_appeared = True
                ev = Event(
                    camera_id=self._cam.id,
                    camera_name=self._cam.name,
                    type=EventType.OBJECT_APPEARED,
                    severity=Severity.WARNING,
                    started_wall_ms=wall_ms(),
                    confidence=0.8,
                    object_class=st.label,
                    bbox=st.bbox,
                    metadata={"reason": "new persistent object"},
                )
                if self._cooldown_ok("object_appeared"):
                    self._emit(ev, frame, [])
            # Removed: it was reported present and its track is now gone. Requiring the track to
            # be absent (not merely idle) is what stops a still-present object from emitting
            # APPEARED and REMOVED back-to-back in the same pass when object_persist_s is 0.
            if (
                st.reported_appeared
                and tid not in live_ids
                and (now - st.last_seen) >= self._cfg.object_persist_s
            ):
                ev = Event(
                    camera_id=self._cam.id,
                    camera_name=self._cam.name,
                    type=EventType.OBJECT_REMOVED,
                    severity=Severity.WARNING,
                    started_wall_ms=wall_ms(),
                    confidence=0.8,
                    object_class=st.label,
                    bbox=st.bbox,
                    metadata={"reason": "persistent object removed"},
                )
                del self._stationary[tid]
                if self._cooldown_ok("object_removed"):
                    self._emit(ev, frame, [])

    # -- infrastructure / scene events --------------------------------------------------
    def process_motion(self, frame: Frame, regions: list[BBox]) -> None:
        """Persist an unclassified movement episode; wind and gate motion are not human proof."""
        if not self._cfg.record_motion:
            return
        now = frame.monotonic_ts
        if now - self._motion_last >= 3.0:
            self._motion_since = None
            self._motion_reported = False
        allowed = [b for b in regions if self._zones.is_allowed_point(*b.center)]
        if not allowed:
            return
        if self._motion_since is None:
            self._motion_since = now
        self._motion_last = now
        if (self._motion_reported or now - self._motion_since < self._cfg.motion_persist_s
                or now - self._motion_emitted < self._cfg.motion_cooldown_s):
            return
        self._motion_reported = True
        self._motion_emitted = now
        box = max(allowed, key=lambda b: b.area)
        zone = self._zones.zone_for_point(*box.center)
        event = Event(camera_id=self._cam.id, camera_name=self._cam.name,
                      type=EventType.MOTION_STARTED, severity=Severity.INFO,
                      started_wall_ms=frame.wall_ms, bbox=box,
                      zone=zone.name if zone else None,
                      metadata={"summary": "Movement detected; cause unclassified"})
        self._emit(event, frame, [])

    def process_scene(
        self, frame: Frame, *, frozen: bool, black: bool, obstructed: bool, moved: bool
    ) -> None:
        self._edge(EventType.STREAM_FROZEN, frozen, frame, recovered=EventType.SYSTEM_RECOVERED)
        self._edge(EventType.BLACK_FRAME, black, frame)
        self._edge(
            EventType.CAMERA_OBSTRUCTED, obstructed, frame, recovered=EventType.SYSTEM_RECOVERED
        )
        self._edge(EventType.CAMERA_MOVED, moved, frame)

    def mark_offline(self, frame: Frame | None) -> None:
        """Report the camera gone only once it has stayed gone.

        Measured on 20 September: the link to this recorder broke 51 to 352 times an hour, all
        day, and in the worst hour each camera went round the offline/online loop some thirty
        times. Reporting every break buried the real events and sent a critical alert for a gap
        nobody could see. The capture loop calls this again on each retry, so the outage is
        timed from the first call and reported once it outlasts ``offline_grace_s`` - dated
        from when it actually began, not when we gave up on it.
        """
        if self._infra_state.get(EventType.CAMERA_OFFLINE.value):
            return  # already reported; one outage is one event
        now = monotonic()
        if self._offline_since is None:
            self._offline_since = now
            self._offline_wall = wall_ms()
        down_for = now - self._offline_since
        if down_for < self._cfg.offline_grace_s:
            return
        self._infra_state[EventType.CAMERA_OFFLINE.value] = True
        self._raw_emit(EventType.CAMERA_OFFLINE, frame, started_wall_ms=self._offline_wall,
                       metadata={"down_for_s": round(down_for, 1)})

    def mark_online(self, frame: Frame | None) -> None:
        reported = self._infra_state.get(EventType.CAMERA_OFFLINE.value)
        self._offline_since = None  # a break the owner never heard about is simply forgotten
        if reported:
            self._infra_state[EventType.CAMERA_OFFLINE.value] = False
            self._raw_emit(EventType.CAMERA_ONLINE, frame)

    def storage_low(self, free_gb: float) -> None:
        if not self._infra_state.get("storage_low"):
            self._infra_state["storage_low"] = True
            ev = Event(
                camera_id=self._cam.id,
                camera_name=self._cam.name,
                type=EventType.STORAGE_LOW,
                severity=Severity.CRITICAL,
                started_wall_ms=wall_ms(),
                metadata={"free_gb": round(free_gb, 2)},
            )
            self._emit(ev, None, [])

    def storage_ok(self) -> None:
        self._infra_state["storage_low"] = False

    def _edge(
        self,
        etype: EventType,
        condition: bool,
        frame: Frame | None,
        recovered: EventType | None = None,
    ) -> None:
        prev = self._infra_state.get(etype.value, False)
        if condition and not prev:
            self._infra_state[etype.value] = True
            self._raw_emit(etype, frame)
        elif not condition and prev:
            self._infra_state[etype.value] = False
            if recovered is not None:
                self._raw_emit(recovered, frame)

    def _raw_emit(self, etype: EventType, frame: Frame | None, *,
                  started_wall_ms: int | None = None,
                  metadata: dict[str, object] | None = None) -> None:
        ev = Event(
            camera_id=self._cam.id,
            camera_name=self._cam.name,
            type=etype,
            severity=_SEVERITY.get(etype, Severity.WARNING),
            started_wall_ms=wall_ms() if started_wall_ms is None else started_wall_ms,
            metadata=dict(metadata or {}),
        )
        self._emit(ev, frame, [])

    # -- helpers ------------------------------------------------------------------------
    def _cooldown_ok(self, key: str) -> bool:
        now = monotonic()
        last = self._cooldowns.get(key, -1e9)
        if now - last < self._cfg.cooldown_s:
            return False
        self._cooldowns[key] = now
        return True

    def _emit(self, ev: Event, frame: Frame | None, detections: list[Detection]) -> None:
        log.info(
            "event %s sev=%s cam=%s conf=%.2f",
            ev.type.value,
            ev.severity.value,
            ev.camera_id,
            ev.confidence,
        )
        try:
            self._on_event(ev, frame, detections)
        except Exception as exc:  # an event sink failure must not stop analysis
            log.error("on_event sink failed: %s", exc)
