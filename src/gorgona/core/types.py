"""Core domain types shared across every layer.

Hot-path objects (:class:`Frame`, :class:`BBox`, :class:`Detection`) are ``slots`` dataclasses
to keep per-frame allocation cheap. Boundary/serialisable objects (:class:`Event`) provide
explicit dict conversion for the database and JSON evidence files.
"""

from __future__ import annotations

import uuid
from copy import deepcopy
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

import numpy as np
from numpy.typing import NDArray

BGRImage = NDArray[np.uint8]


# --------------------------------------------------------------------------------------
# Geometry
# --------------------------------------------------------------------------------------
@dataclass(slots=True, frozen=True)
class BBox:
    """Axis-aligned bounding box in pixel coordinates (x1,y1 top-left; x2,y2 bottom-right)."""

    x1: float
    y1: float
    x2: float
    y2: float

    @property
    def width(self) -> float:
        return max(0.0, self.x2 - self.x1)

    @property
    def height(self) -> float:
        return max(0.0, self.y2 - self.y1)

    @property
    def area(self) -> float:
        return self.width * self.height

    @property
    def center(self) -> tuple[float, float]:
        return ((self.x1 + self.x2) / 2.0, (self.y1 + self.y2) / 2.0)

    def iou(self, other: BBox) -> float:
        ix1, iy1 = max(self.x1, other.x1), max(self.y1, other.y1)
        ix2, iy2 = min(self.x2, other.x2), min(self.y2, other.y2)
        iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
        inter = iw * ih
        union = self.area + other.area - inter
        return inter / union if union > 0 else 0.0

    def normalized(self, w: int, h: int) -> tuple[float, float, float, float]:
        """Box as fractions of the frame size.

        A degenerate frame size returns zeros instead of raising ZeroDivisionError, matching the
        defensive guards already used by :meth:`iou` and :attr:`width`/:attr:`height`.
        """
        if w <= 0 or h <= 0:
            return (0.0, 0.0, 0.0, 0.0)
        return (self.x1 / w, self.y1 / h, self.x2 / w, self.y2 / h)

    def to_list(self) -> list[float]:
        return [round(self.x1, 1), round(self.y1, 1), round(self.x2, 1), round(self.y2, 1)]

    def translated(self, dx: float, dy: float) -> BBox:
        return BBox(self.x1 + dx, self.y1 + dy, self.x2 + dx, self.y2 + dy)


# --------------------------------------------------------------------------------------
# Frames
# --------------------------------------------------------------------------------------
@dataclass(slots=True)
class Frame:
    """A single decoded BGR frame plus provenance metadata."""

    camera_id: str
    seq: int
    image: BGRImage  # HxWx3 uint8, BGR (OpenCV convention)
    monotonic_ts: float
    wall_ms: int
    is_keyframe: bool = False
    # The encoded image as the decoder produced it, when there is one. The live view sends it
    # unchanged instead of re-encoding ``image``, which matters at five cameras.
    jpeg: bytes | None = None

    @property
    def height(self) -> int:
        return int(self.image.shape[0])

    @property
    def width(self) -> int:
        return int(self.image.shape[1])

    @property
    def shape(self) -> tuple[int, int]:
        return (self.width, self.height)


# --------------------------------------------------------------------------------------
# Detections & tracks
# --------------------------------------------------------------------------------------
@dataclass(slots=True)
class Detection:
    label: str
    confidence: float
    bbox: BBox
    class_id: int = -1

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "confidence": round(self.confidence, 4),
            "bbox": self.bbox.to_list(),
            "class_id": self.class_id,
        }


@dataclass(slots=True)
class Track:
    track_id: int
    label: str
    bbox: BBox
    confidence: float
    first_monotonic: float
    last_monotonic: float
    first_bbox: BBox | None = None
    hits: int = 1
    misses: int = 0
    confirmed: bool = False
    velocity: tuple[float, float] = (0.0, 0.0)
    # The confidences of its latest detections, newest last (pipeline/tracker.py keeps a few):
    # a mailbox the detector sees at 0.35 now and then flashes to 0.8 for one frame.
    recent: list[float] = field(default_factory=list)

    @property
    def age(self) -> float:
        return self.last_monotonic - self.first_monotonic


# --------------------------------------------------------------------------------------
# Events
# --------------------------------------------------------------------------------------
class Severity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    HIGH = "high"
    CRITICAL = "critical"

    @property
    def rank(self) -> int:
        return {"info": 0, "warning": 1, "high": 2, "critical": 3}[self.value]


class EventType(str, Enum):
    # AI / scene
    PERSON_DETECTED = "person_detected"
    VEHICLE_DETECTED = "vehicle_detected"
    ANIMAL_DETECTED = "animal_detected"
    LOITERING = "loitering"  # somebody staying in one place (pipeline/events.py)
    RUNNING = "running"  # somebody running (pipeline/events.py)
    VEHICLE_STOPPED = "vehicle_stopped"  # a vehicle that came and stayed (pipeline/events.py)
    PERSON_DOWN = "person_down"  # somebody who fell and stays down (ai/pose.py)
    CROUCHING = "crouching"  # somebody crouching by a vehicle (ai/pose.py)
    OBJECT_DETECTED = "object_detected"
    MOTION_STARTED = "motion_started"
    MOTION_ENDED = "motion_ended"
    SCENE_CHANGED = "scene_changed"
    OBJECT_APPEARED = "object_appeared"
    OBJECT_REMOVED = "object_removed"
    CAMERA_MOVED = "camera_moved"
    CAMERA_OBSTRUCTED = "camera_obstructed"
    # Health / infrastructure
    STREAM_FROZEN = "stream_frozen"
    BLACK_FRAME = "black_frame"
    CAMERA_OFFLINE = "camera_offline"
    CAMERA_ONLINE = "camera_online"
    DECODER_FAILURE = "decoder_failure"
    RECONNECTING = "reconnecting"
    SYSTEM_RECOVERED = "system_recovered"
    STORAGE_LOW = "storage_low"
    DAILY_REPORT = "daily_report"  # the morning report (ai/briefing.py)
    # The PC itself: on battery, power back, asleep and unguarded (service/netsense.py).
    SYSTEM_NOTICE = "system_notice"


# Event types that are "infrastructure" and must be de-duplicated aggressively.
INFRA_EVENTS: frozenset[EventType] = frozenset(
    {
        EventType.CAMERA_OFFLINE,
        EventType.CAMERA_ONLINE,
        EventType.STREAM_FROZEN,
        EventType.BLACK_FRAME,
        EventType.DECODER_FAILURE,
        EventType.RECONNECTING,
        EventType.SYSTEM_RECOVERED,
        EventType.STORAGE_LOW,
        EventType.CAMERA_OBSTRUCTED,
        EventType.CAMERA_MOVED,
    }
)


@dataclass(slots=True)
class Event:
    """A confirmed, structured observation worth persisting and (optionally) alerting on."""

    camera_id: str
    camera_name: str
    type: EventType
    severity: Severity
    started_wall_ms: int
    confidence: float = 0.0
    object_class: str | None = None
    track_id: int | None = None
    zone: str | None = None
    bbox: BBox | None = None
    ended_wall_ms: int | None = None
    snapshot_path: str | None = None
    clip_path: str | None = None
    before_path: str | None = None
    after_path: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    event_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    status: str = "active"  # active | closed
    visit_id: str | None = None  # events one after another, on any camera (pipeline/visits.py)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "camera_id": self.camera_id,
            "camera_name": self.camera_name,
            "type": self.type.value,
            "severity": self.severity.value,
            "status": self.status,
            "started_wall_ms": self.started_wall_ms,
            "ended_wall_ms": self.ended_wall_ms,
            "confidence": round(self.confidence, 4),
            "object_class": self.object_class,
            "track_id": self.track_id,
            "zone": self.zone,
            "bbox": self.bbox.to_list() if self.bbox else None,
            "snapshot_path": self.snapshot_path,
            "clip_path": self.clip_path,
            "before_path": self.before_path,
            "after_path": self.after_path,
            "metadata": deepcopy(self.metadata),
            "visit_id": self.visit_id,
        }
