"""Lightweight IOU tracker.

Associates detections across frames by IOU (greedy, highest-overlap first), assigns stable track
ids, and confirms a track only after ``min_hits`` associations — this plus the event engine's
temporal confirmation is what stops a single noisy frame from raising an alert.
"""

from __future__ import annotations

from ..core.clock import monotonic
from ..core.types import BGRImage, Detection, Track

CENTRE_REACH = 1.2  # a detection this many of the track's heights away may still be it
SIZE_RATIO = 1.8  # ...if it is not twice or half the size
RECENT_KEPT = 8  # confidences of the latest detections kept on each track (Track.recent)


class IOUTracker:
    def __init__(self, iou_threshold: float = 0.3, max_misses: int = 15, min_hits: int = 3) -> None:
        self._iou = iou_threshold
        self._max_misses = max_misses
        self._min_hits = min_hits
        self._tracks: dict[int, Track] = {}
        self._next_id = 1

    def reset(self) -> None:
        """Discard tracks across a discontinuity without reusing old track IDs."""
        self._tracks.clear()

    def update(self, detections: list[Detection], image: BGRImage | None = None,
               now: float | None = None) -> list[Track]:
        now = monotonic() if now is None else now
        track_ids = list(self._tracks.keys())
        unmatched_dets = set(range(len(detections)))

        # Greedy IOU matching, restricted to detections of the SAME class. Without the class gate
        # an overlapping object of another class can take over a track and silently rewrite its
        # label mid-life — which would change the object_class of every event keyed off that track.
        pairs: list[tuple[float, int, int]] = []
        for tid in track_ids:
            t = self._tracks[tid]
            for di, d in enumerate(detections):
                if d.label != t.label:
                    continue
                iou = t.bbox.iou(d.bbox)
                if iou >= self._iou:
                    pairs.append((iou, tid, di))
        pairs.sort(reverse=True)
        matched_tracks: set[int] = set()
        for _iou, tid, di in pairs:
            if tid in matched_tracks or di not in unmatched_dets:
                continue
            self._match(tid, detections[di], now, matched_tracks)
            unmatched_dets.discard(di)

        # What overlap could not pair, by distance. At three frames a second somebody walking
        # across the picture moves further than their own width between looks, and the boxes
        # stop overlapping: on 74 stored clips 24 % of people's tracks broke, 19 % with this.
        near: list[tuple[float, int, int]] = []
        for tid in track_ids:
            if tid in matched_tracks:
                continue
            t = self._tracks[tid]
            (tx, ty), height = t.bbox.center, max(1.0, t.bbox.height)
            reach = CENTRE_REACH * (1 + 0.5 * t.misses)  # further, the longer it was not seen
            for di in unmatched_dets:
                d = detections[di]
                if d.label != t.label:
                    continue
                dx, dy = d.bbox.center
                distance = ((dx - tx) ** 2 + (dy - ty) ** 2) ** 0.5 / height
                ratio = max(d.bbox.height, height) / max(1.0, min(d.bbox.height, height))
                if distance <= reach and ratio < SIZE_RATIO:
                    near.append((distance, tid, di))
        near.sort()
        for _distance, tid, di in near:
            if tid in matched_tracks or di not in unmatched_dets:
                continue
            self._match(tid, detections[di], now, matched_tracks)
            unmatched_dets.discard(di)

        # Age unmatched tracks; drop the stale ones.
        for tid in track_ids:
            if tid not in matched_tracks:
                t = self._tracks[tid]
                t.misses += 1
                if t.misses > self._max_misses:
                    del self._tracks[tid]

        # New tracks for unmatched detections.
        for di in unmatched_dets:
            d = detections[di]
            tid = self._next_id
            self._next_id += 1
            self._tracks[tid] = Track(
                track_id=tid,
                label=d.label,
                bbox=d.bbox,
                confidence=d.confidence,
                first_monotonic=now,
                last_monotonic=now,
                first_bbox=d.bbox,
                hits=1,
                confirmed=self._min_hits <= 1,
                recent=[d.confidence],
            )
        return list(self._tracks.values())

    def _match(self, tid: int, d: Detection, now: float, matched: set[int]) -> None:
        t = self._tracks[tid]
        t.bbox = d.bbox
        t.confidence = d.confidence
        t.recent = [*t.recent[-(RECENT_KEPT - 1):], d.confidence]
        t.label = d.label
        t.last_monotonic = now
        t.hits += 1
        t.misses = 0
        if t.hits >= self._min_hits:
            t.confirmed = True
        matched.add(tid)

    @property
    def active(self) -> list[Track]:
        return [t for t in self._tracks.values() if t.confirmed]
