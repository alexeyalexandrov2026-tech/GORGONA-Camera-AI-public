"""A second look before an alert: the same place, on the full-resolution still.

The monitor detects on the 640x360 sub stream, where a person across the garden is twenty pixels
tall and a bush at night can pass for one. Once something has been seen, the closer look fetches a
1080p still (ai/enrich.py). Cutting the object's surroundings out of it and asking the detector
again gives it three times the detail in each direction.

The still arrives a couple of seconds after the event (2.3 s median, measured 24 September), and
by then a walker has moved on. So the whole still is searched too, in four overlapping quarters
for the same detail: somebody who walked on is still somebody. And even when neither finds the
kind, that proves nothing - every one of the nine people unconfirmed that way among 52 stored
events was real and had simply left the picture. A second look therefore confirms; it never
cancels an alert.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from ..core.types import BBox, BGRImage, Detection
from ..pipeline.events import classify

MARGIN = 0.75  # the crop reaches this share of the box's size beyond each of its sides
MIN_SIDE = 320  # and is never smaller than this, in still pixels: the detector needs context
MIN_CONFIDENCE = 0.4  # on the crop; it sees far more than the sub stream did


@dataclass(slots=True, frozen=True)
class SecondLook:
    confirmed: bool
    confidence: float  # the best detection of the same kind found; 0.0 when none
    where: str = ""  # "place" (where it was seen), "moved" (elsewhere in the still) or ""

    def to_metadata(self) -> dict[str, object]:
        return {"verified": self.confirmed, "verify_confidence": round(self.confidence, 3),
                "verified_where": self.where}


def crop_region(image: BGRImage, box: BBox, frame_size: tuple[int, int],
                min_side: int = MIN_SIDE) -> tuple[BGRImage, BBox]:
    """The still around ``box`` (given in ``frame_size`` coordinates), and the box within it."""
    height, width = image.shape[:2]
    frame_w, frame_h = frame_size
    sx = width / frame_w if frame_w else 1.0
    sy = height / frame_h if frame_h else 1.0
    x1, y1, x2, y2 = box.x1 * sx, box.y1 * sy, box.x2 * sx, box.y2 * sy
    reach_x = max((x2 - x1) * MARGIN, (min_side - (x2 - x1)) / 2, 0.0)
    reach_y = max((y2 - y1) * MARGIN, (min_side - (y2 - y1)) / 2, 0.0)
    left, top = int(max(0.0, x1 - reach_x)), int(max(0.0, y1 - reach_y))
    right, bottom = int(min(width, x2 + reach_x)), int(min(height, y2 + reach_y))
    crop = image[top:bottom, left:right]
    return crop, BBox(x1 - left, y1 - top, x2 - left, y2 - top)


def quarters(image: BGRImage, overlap: float = 0.15) -> list[BGRImage]:
    """Four overlapping quarters of the still, each shown to the detector at its own scale."""
    height, width = image.shape[:2]
    half_w, half_h = int(width * (0.5 + overlap / 2)), int(height * (0.5 + overlap / 2))
    return [image[top:top + half_h, left:left + half_w]
            for top in (0, height - half_h) for left in (0, width - half_w)]


def _best(detections: list[Detection], kind: str, near: BBox | None = None) -> float:
    best = 0.0
    for found in detections:
        found_kind = classify(found.label)
        if found_kind is None or found_kind[1] != kind:
            continue
        if near is not None:
            # The box drawn on the sub stream is rough; anything of the kind overlapping it counts.
            cx, cy = found.bbox.center
            inside = near.x1 <= cx <= near.x2 and near.y1 <= cy <= near.y2
            if near.iou(found.bbox) < 0.1 and not inside:
                continue
        best = max(best, found.confidence)
    return best


def second_look(detect_many: Callable[[Sequence[BGRImage]], list[list[Detection]]],
                image: BGRImage, box: BBox, frame_size: tuple[int, int],
                kind: str) -> SecondLook:
    """Is there really a ``kind`` (person / vehicle / animal) where the sub stream saw one?

    The place and the four quarters go to the detector together: five frames are one batch.
    """
    crop, expected = crop_region(image, box, frame_size)
    parts = ([crop] if crop.size else []) + quarters(image)
    found = detect_many(parts)
    if crop.size:
        at_place = _best(found[0], kind, near=expected)
        if at_place >= MIN_CONFIDENCE:
            return SecondLook(True, at_place, "place")
        found = found[1:]
    elsewhere = max((_best(detections, kind) for detections in found), default=0.0)
    if elsewhere >= MIN_CONFIDENCE:
        return SecondLook(True, elsewhere, "moved")
    return SecondLook(False, elsewhere)


# The look at the moment itself: the sub-stream frame the event was raised on, cut around the box
# and shown to the detector at its full input size - a person twenty pixels tall across the garden
# becomes four times larger. Unlike the still it cannot come too late for a walker. A clear
# answer is asked for: this is what lets a weak sighting lead a visit.
MOMENT_MIN_SIDE = 160
MOMENT_CONFIDENCE = 0.5


def moment_crop(image: BGRImage, box: BBox) -> tuple[BGRImage, BBox]:
    """The detection frame around ``box``: copied, so the event keeps it after the frame goes."""
    height, width = image.shape[:2]
    crop, expected = crop_region(image, box, (width, height), min_side=MOMENT_MIN_SIDE)
    return crop.copy(), expected


def moment_look(detect_many: Callable[[Sequence[BGRImage]], list[list[Detection]]],
                crop: BGRImage, expected: BBox, kind: str) -> SecondLook:
    """Is the ``kind`` clearly there, looked at closely, at the moment it was seen?"""
    if not crop.size:
        return SecondLook(False, 0.0)
    best = _best(detect_many([crop])[0], kind, near=expected)
    clear = best >= MOMENT_CONFIDENCE
    return SecondLook(clear, best, "moment" if clear else "")
