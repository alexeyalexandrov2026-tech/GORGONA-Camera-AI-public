"""What the camera saw, in words: colours and other details the detector alone cannot give.

The detector answers "car" or "person". An operator reading an alert wants "a white car" or
"a person in a dark jacket and blue trousers", because that is what makes one event tell itself
apart from the next. This module derives those details from the frame the event was raised on -
no model, no network, a few milliseconds - and writes one English line for the alert.

Colours are named the way people name them: brightness and saturation first (black, white, grey),
hue only when there is enough colour to speak of. Samples are taken from the middle of a box, away
from the edges where the background bleeds in; for a person the upper and lower halves are
sampled separately, which is what a description of clothing needs.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import cv2
import numpy as np

from ..core.types import BBox, BGRImage, Detection, Track

VEHICLES = {"car", "truck", "bus", "motorcycle", "bicycle"}
ANIMALS = {"dog", "cat", "bird", "horse", "sheep", "cow", "bear"}

# Hue ranges in OpenCV's 0-179 scale, in the order they are tested.
_HUES: tuple[tuple[str, int, int], ...] = (
    ("red", 0, 9),
    ("orange", 10, 20),
    ("yellow", 21, 33),
    ("green", 34, 85),
    ("blue", 86, 130),
    ("purple", 131, 158),
    ("red", 159, 179),
)
MIN_PATCH = 24  # pixels; below this a sample is noise, not a colour
# Every name colour_name() can return - what a search for a colour can hope to find.
COLOUR_WORDS = frozenset({"black", "white", "silver", "grey", "red", "orange", "yellow",
                          "green", "blue", "purple", "brown"})


def colour_name(patch: BGRImage | None) -> str | None:
    """The colour a person would call this patch, or None when there is too little to judge."""
    if patch is None or patch.size < MIN_PATCH * 3:
        return None
    hsv = np.asarray(cv2.cvtColor(patch, cv2.COLOR_BGR2HSV), dtype=np.uint8)
    hue, saturation, value = (np.median(hsv[:, :, i]) for i in range(3))
    if value < 55:
        return "black"
    if saturation < 40:
        if value > 195:
            return "white"
        return "silver" if value > 120 else "grey"
    for name, low, high in _HUES:
        if low <= hue <= high:
            # Brown is dark orange, and no camera ever shows a "dark orange" car.
            if name in ("orange", "yellow") and value < 165:
                return "brown"
            return name
    return None


def _patch(image: BGRImage, box: BBox, top: float, bottom: float) -> BGRImage | None:
    """The middle half of the box's width between two heights, clipped to the frame."""
    height, width = image.shape[:2]
    x1 = int(max(0, box.x1 + box.width * 0.25))
    x2 = int(min(width, box.x1 + box.width * 0.75))
    y1 = int(max(0, box.y1 + box.height * top))
    y2 = int(min(height, box.y1 + box.height * bottom))
    if x2 - x1 < 3 or y2 - y1 < 3:
        return None
    return image[y1:y2, x1:x2]


@dataclass(slots=True)
class ObjectDetail:
    """One object of an event, with whatever could be said about it."""

    label: str
    confidence: float
    box: list[int]
    colour: str | None = None
    upper: str | None = None
    lower: str | None = None
    plate: str | None = None
    track_id: int | None = None

    def phrase(self) -> str:
        if self.label in ("face", "hand"):
            return f"a visible {self.label} (partial human evidence)"
        if self.label == "person":
            worn = [f"a {self.upper} top" if self.upper else "", f"{self.lower} below"
                    if self.lower else ""]
            worn = [w for w in worn if w]
            return "a person" + (" in " + " and ".join(worn) if worn else "")
        words = [self.colour, self.label]
        phrase = "a " + " ".join(w for w in words if w)
        if self.plate:
            phrase += f", plate {self.plate}"
        return phrase

    def to_dict(self) -> dict[str, Any]:
        data = {"label": self.label, "confidence": round(self.confidence, 3), "box": self.box}
        if self.track_id is not None:
            data["track_id"] = self.track_id
        for key in ("colour", "upper", "lower", "plate"):
            value = getattr(self, key)
            if value:
                data[key] = value
        return data


@dataclass(slots=True)
class Description:
    summary: str = ""
    objects: list[ObjectDetail] = field(default_factory=list)

    def to_metadata(self) -> dict[str, Any]:
        if not self.objects:
            return {}
        return {"summary": self.summary, "objects": [o.to_dict() for o in self.objects]}


def describe(image: BGRImage, detections: list[Detection], *, limit: int = 4,
             tracks: Sequence[Track] = ()) -> Description:
    """Details for the largest few detections, and one line summing them up."""
    if image is None or not detections:
        return Description()
    ordered = sorted(detections, key=lambda d: d.bbox.area, reverse=True)
    objects: list[ObjectDetail] = []
    described: list[Detection] = []
    for detection in ordered:
        if len(objects) >= limit:
            break
        # One object, one phrase: a detection and the track following it are the same car.
        if any(d.label == detection.label and d.bbox.iou(detection.bbox) > 0.6
               for d in described):
            continue
        described.append(detection)
        box = detection.bbox
        # IOUTracker assigns the original detection box to a matched track.
        matches = [t.track_id for t in tracks
                   if t.misses == 0 and t.label == detection.label and t.bbox == box]
        detail = ObjectDetail(
            label=detection.label,
            track_id=matches[0] if len(matches) == 1 else None,
            confidence=detection.confidence,
            box=[round(box.x1), round(box.y1), round(box.x2), round(box.y2)],
        )
        if detection.label == "person":
            detail.upper = colour_name(_patch(image, box, 0.18, 0.45))
            detail.lower = colour_name(_patch(image, box, 0.55, 0.85))
        elif detection.label in VEHICLES or detection.label in ANIMALS:
            detail.colour = colour_name(_patch(image, box, 0.25, 0.75))
        objects.append(detail)
    return Description(summary=summarize(objects), objects=objects)


def summarize(objects: list[ObjectDetail]) -> str:
    """One English line, e.g. "A white car and a person in a dark top"."""
    if not objects:
        return ""
    phrases = [o.phrase() for o in objects]
    line = phrases[0] if len(phrases) == 1 else ", ".join(phrases[:-1]) + " and " + phrases[-1]
    return line[0].upper() + line[1:]
