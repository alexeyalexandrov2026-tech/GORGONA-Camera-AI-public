"""Places where a "person" stands still again and again: the house's own decoys (habituation).

A mailbox across the street, a plant at the edge of the driveway, leaves right at the garden
camera, a car's headrest: the detector takes each for a person now and then - always at the same
place, and it never goes anywhere. People come and go. So every human track that ends without
having travelled leaves a sighting at its place, and a place with enough sightings over a long
enough time is known. At a known place a human counts only once its box has travelled: somebody
walking up to the mailbox arrives from elsewhere and is reported as before.
The memory is per camera, survives restarts, and forgets a place not seen for a week.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.types import BBox
from ..obs.logging import get_logger

log = get_logger("AI", "gorgona.places")

STATIC_TRAVEL = 0.25  # a track that went less than this many of its heights went nowhere...
STATIC_FRAMES = 6  # ...judged only once it was seen for this many analysed frames
KNOWN_SIGHTINGS = 5  # a place is known after this many still sightings...
KNOWN_SPAN_MS = 3_600_000  # ...spread over at least an hour: one long stay is not a habit
RELEASE_TRAVEL = 0.5  # at a known place a human counts once its box has gone this far
FORGET_MS = 7 * 86_400_000  # a place not seen for a week is forgotten
MAX_PLACES = 64
SAVE_EVERY_S = 30.0


def same_place(a: BBox, b: BBox, *, iou: float = 0.3, cover: float = 0.7,
               min_ratio: float = 0.0) -> bool:
    """Boxes that overlap this much, or of which the smaller lies mostly inside the larger."""
    if a.iou(b) >= iou:
        return True
    smaller, larger = sorted((a.area, b.area))
    if smaller <= 0 or smaller / larger < min_ratio:
        return False
    overlap_w = max(0.0, min(a.x2, b.x2) - max(a.x1, b.x1))
    overlap_h = max(0.0, min(a.y2, b.y2) - max(a.y1, b.y1))
    return overlap_w * overlap_h / smaller >= cover


def travelled(first: BBox | None, last: BBox) -> float:
    """How far a box's centre went from ``first`` to ``last``, in the last box's heights."""
    if first is None:
        return 0.0
    (x0, y0), (x1, y1) = first.center, last.center
    return float(((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5 / max(last.height, 1.0))


@dataclass(slots=True)
class Place:
    box: BBox  # the mean of its sightings' boxes, in analysed-frame pixels
    count: int
    first_ms: int
    last_ms: int

    @property
    def known(self) -> bool:
        return self.count >= KNOWN_SIGHTINGS and self.last_ms - self.first_ms >= KNOWN_SPAN_MS


class PlaceMemory:
    """One camera's still places. Thread-safe: analysis writes, the dashboard may read."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._places: list[Place] = []
        self._lock = threading.Lock()
        self._dirty = False
        self._saved_at = 0.0
        if path is not None:
            self._load(path)

    def note_still(self, box: BBox, at_ms: int) -> None:
        """A human track ended without going anywhere: one more sighting at its place."""
        with self._lock:
            self._places = [p for p in self._places if at_ms - p.last_ms <= FORGET_MS]
            for place in self._places:
                if same_place(place.box, box):
                    was_known = place.known
                    n = place.count
                    place.box = BBox((place.box.x1 * n + box.x1) / (n + 1),
                                     (place.box.y1 * n + box.y1) / (n + 1),
                                     (place.box.x2 * n + box.x2) / (n + 1),
                                     (place.box.y2 * n + box.y2) / (n + 1))
                    place.count += 1
                    place.first_ms = min(place.first_ms, at_ms)
                    place.last_ms = max(place.last_ms, at_ms)
                    if place.known and not was_known:
                        log.info("learned a still place (%d sightings) at %s", place.count,
                                 [round(v) for v in place.box.to_list()])
                    break
            else:
                if len(self._places) >= MAX_PLACES:
                    self._places.remove(min(self._places, key=lambda p: (p.count, p.last_ms)))
                self._places.append(Place(box, 1, at_ms, at_ms))
            self._dirty = True
        self._maybe_save()

    def known_at(self, box: BBox, at_ms: int) -> bool:
        with self._lock:
            return any(p.known and at_ms - p.last_ms <= FORGET_MS and same_place(p.box, box)
                       for p in self._places)

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return [{"box": [round(v, 1) for v in p.box.to_list()], "count": p.count,
                     "first_ms": p.first_ms, "last_ms": p.last_ms, "known": p.known}
                    for p in self._places]

    # -- persistence ---------------------------------------------------------------------------
    def _load(self, path: Path) -> None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            self._places = [Place(BBox(*p["box"]), int(p["count"]), int(p["first_ms"]),
                                  int(p["last_ms"])) for p in data.get("places", [])]
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log.warning("still places unreadable (%s); starting afresh", exc)
            self._places = []

    def _maybe_save(self, force: bool = False) -> None:
        if self._path is None or not self._dirty:
            return
        now = time.monotonic()
        if not force and now - self._saved_at < SAVE_EVERY_S:
            return
        self.save()

    def save(self) -> None:
        if self._path is None:
            return
        with self._lock:
            data = {"places": [{"box": p.box.to_list(), "count": p.count, "first_ms": p.first_ms,
                                "last_ms": p.last_ms} for p in self._places]}
            self._dirty = False
        self._saved_at = time.monotonic()
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self._path.with_name(self._path.name + ".tmp")
            temporary.write_text(json.dumps(data), encoding="utf-8")
            temporary.replace(self._path)
        except OSError as exc:
            log.warning("could not save still places: %s", exc)
