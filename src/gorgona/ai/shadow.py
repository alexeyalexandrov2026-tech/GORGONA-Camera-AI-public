"""Shadow mode (I2): a challenger detector judges the champion's events without acting on them.

A challenger in SHADOW sees the same moments the live champion alerted on - the clean
detection-time frame stored with each object event - and its answer is only written down. Per
event it says whether it finds the same kind of object in the same place ("agree"), the same kind
elsewhere in the picture ("elsewhere"), or none ("missed"). Where the owner marked the event
("threat" or "benign"), that is kept too, so a challenger's worth shows as: does it still see
every real threat, and how many of the owner's false alarms would it have let pass?

For older events without the detection-time frame, the runner skips the comparison. "The same
place" requires a positive overlap and the proximity test. Without a champion box the class
is counted as present, while the target remains unverified.

What shadow cannot show: moments the champion never alerted on. A challenger that would have
caught a person the champion missed is measured by the benchmark (scripts/bench), not here.
Nothing here touches the live service: scripts/shadow.py reads the database read-only.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ..core.types import Detection

GROUPS = {
    "person_detected": frozenset({"person"}),
    "vehicle_detected": frozenset({"car", "truck", "bus", "motorcycle", "bicycle"}),
    "animal_detected": frozenset({"dog", "cat", "bird", "horse", "sheep", "cow", "bear"}),
}
IOU_MIN = 0.3


def same_place(a: Sequence[float], b: Sequence[float]) -> bool:
    if iou(a, b) >= IOU_MIN:
        return True
    width = max(a[2] - a[0], b[2] - b[0])
    height = max(a[3] - a[1], b[3] - b[1])
    return (abs((a[0] + a[2]) - (b[0] + b[2])) / 2 <= width
            and abs((a[1] + a[3]) - (b[1] + b[3])) / 2 <= height / 2)


def iou(a: Sequence[float], b: Sequence[float]) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def scaled(box: Sequence[float], frame: Sequence[int], image: Sequence[int]) -> list[float]:
    """The champion's box (analysis-frame pixels) in the stored still's pixels."""
    sx, sy = image[0] / frame[0], image[1] / frame[1]
    return [box[0] * sx, box[1] * sy, box[2] * sx, box[3] * sy]


def judge(event_type: str, champion_box: Sequence[float] | None,
          found: Sequence[Detection], threshold: float) -> dict[str, Any]:
    """The challenger's verdict on one champion event."""
    wanted = GROUPS.get(event_type, frozenset())
    same = [d for d in found if d.label in wanted and d.confidence >= threshold]
    if not same:
        return {"outcome": "missed", "confidence": None, "iou": None}
    if champion_box is None:
        best = max(same, key=lambda d: d.confidence)
        return {"outcome": "unlocated", "confidence": round(best.confidence, 4), "iou": None}
    near = [d for d in same if same_place(d.bbox.to_list(), champion_box)
            and iou(d.bbox.to_list(), champion_box) > 0]
    best = max(near or same, key=lambda d: d.confidence)
    overlap = iou(best.bbox.to_list(), champion_box)
    return {"outcome": "agree" if near else "elsewhere",
            "confidence": round(best.confidence, 4), "iou": round(overlap, 3)}


def summarise(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Counts the owner can read: agreement, and the two numbers that decide a promotion."""
    total = len(records)
    seen = sum(r["outcome"] in ("agree", "elsewhere", "unlocated") for r in records)
    matched = sum(r["outcome"] == "agree" for r in records)
    threats = [r for r in records if r.get("verdict") == "threat"]
    benign = [r for r in records if r.get("verdict") == "benign"]
    return {
        "events": total,
        "agree": matched,
        "unlocated": sum(r["outcome"] == "unlocated" for r in records),
        "elsewhere": sum(r["outcome"] == "elsewhere" for r in records),
        "missed": sum(r["outcome"] == "missed" for r in records),
        "agreement": round(matched / total, 3) if total else None,
        "class_presence": round(seen / total, 3) if total else None,
        # Must be 0 before any promotion: a real threat the challenger would not have seen.
        "owner_threats_missed": sum(r["outcome"] != "agree" for r in threats),
        "owner_threats": len(threats),
        # False alarms the owner marked that the challenger would not have raised.
        "owner_false_alarms_avoided": sum(r["outcome"] == "missed" for r in benign),
        "owner_false_alarms": len(benign),
    }
