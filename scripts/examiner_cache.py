"""Record what the rules cannot change, once per episode; replay any rule variant from it.

Motion regions and detector boxes depend on the clip, the detector and the motion settings,
never on the person rules. scripts/replay_person_events.py recomputes them on every run: about
eight seconds of CPU per clip, half an hour for the labelled set. Recorded once (gzip JSON under
data/examiner/cache, keyed by event), a rule variant replays the set in seconds, so thresholds
can be tried, not guessed.

The closer look (ai/verify.py) does depend on the rules: which track is weak decides which box
is looked at, and when. Its answers are recorded as they are asked for; one not yet asked
decodes the clip up to that frame and is added. The replay itself is the same code path as
replay_person_events.replay - tracker, two EventEngines, the same frame stride - with the
frame's time taken from the clip (index / fps) instead of the replaying PC's clock.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import cv2  # noqa: E402

from gorgona.ai.verify import moment_crop, moment_look  # noqa: E402
from gorgona.core.types import BBox, Detection, Event, EventType, Frame  # noqa: E402
from gorgona.pipeline.events import EventEngine  # noqa: E402
from gorgona.pipeline.motion import MotionDetector  # noqa: E402
from gorgona.pipeline.places import PlaceMemory  # noqa: E402
from gorgona.pipeline.tracker import IOUTracker  # noqa: E402
from gorgona.pipeline.zones import ZoneSet  # noqa: E402

RECORD_VERSION = 2
INFER_FPS = 4.0  # as replay_person_events: the live detector's rate per camera


def fingerprint(app: Any, model: Path, detector: Any = None) -> dict[str, Any]:
    """What a record depends on; a record made under anything else is made again."""
    with model.open("rb") as data:
        digest = hashlib.file_digest(data, "sha256").hexdigest()
    return {"v": RECORD_VERSION, "model": model.name, "model_sha256": digest,
            "provider": getattr(detector, "provider", "unknown"), "input_size": app.ai.input_size,
            "detector": type(detector).__qualname__, "infer_fps": INFER_FPS,
            "conf": app.ai.conf_threshold, "person_conf": app.ai.person_conf_threshold,
            "iou": app.ai.iou_threshold, "classes": sorted(app.ai.classes_of_interest),
            "motion": app.motion.model_dump(mode="json")}


def cache_path(base: Path, event_id: str) -> Path:
    return base / "cache" / f"{event_id}.json.gz"


def load(path: Path, want: dict[str, Any]) -> dict[str, Any] | None:
    try:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            rec = json.load(fh)
    except (OSError, ValueError):
        return None
    return rec if rec.get("fingerprint") == want else None


def save(path: Path, rec: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with gzip.open(temporary, "wt", encoding="utf-8") as fh:
        json.dump(rec, fh, separators=(",", ":"))
    temporary.replace(path)


def record(clip: Path, app: Any, detector: Any, want: dict[str, Any]) -> dict[str, Any]:
    """Every frame's motion regions, and the detector's boxes on every stride-th frame."""
    cap = cv2.VideoCapture(str(clip))
    count = cap.get(cv2.CAP_PROP_FRAME_COUNT)
    fps = cap.get(cv2.CAP_PROP_FPS) or 8.0
    every = max(1, round(fps / INFER_FPS))
    coi = set(app.ai.classes_of_interest)
    motion = MotionDetector(app.motion)
    frames: list[dict[str, Any]] = []
    size: list[int] = [0, 0]
    index = 0
    try:
        while True:
            ok, image = cap.read()
            if not ok:
                break
            size = [int(image.shape[0]), int(image.shape[1])]
            entry: dict[str, Any] = {"m": [[r.x1, r.y1, r.x2, r.y2]
                                           for r in motion.process(image, None).regions]}
            if index % every == 0:
                entry["d"] = [[d.label, d.confidence, d.bbox.x1, d.bbox.y1, d.bbox.x2, d.bbox.y2,
                               d.class_id] for d in detector.detect(image) if d.label in coi]
            frames.append(entry)
            index += 1
    finally:
        cap.release()
    if count > 0 and len(frames) != round(count):
        raise ValueError("incomplete clip decode")
    return {"fingerprint": want, "fps": fps, "every": every, "size": size, "frames": frames,
            "looks": {}}


class _Frames:
    """The clip's pictures, decoded only for a closer look nobody has asked before."""

    def __init__(self, clip: Path) -> None:
        self._clip = clip
        self._cap: Any = None
        self._next = 0

    def image(self, index: int) -> np.ndarray | None:
        if self._cap is None or index < self._next:
            if self._cap is not None:
                self._cap.release()
            self._cap = cv2.VideoCapture(str(self._clip))
            self._next = 0
        image = None
        while self._next <= index:
            ok, image = self._cap.read()
            self._next += 1
            if not ok:
                return None
        return image

    def close(self) -> None:
        if self._cap is not None:
            self._cap.release()


def replay_record(rec: dict[str, Any], clip: Path, cam_cfg: Any, app: Any,
                  detector: Any, places: PlaceMemory | None = None,
                  start_ms: int = 0) -> tuple[dict[str, Any], bool]:
    """Same result shape as replay_person_events.replay; True if new looks were recorded.

    ``places`` is the camera's still-place memory carried from earlier episodes (habituation);
    ``start_ms`` puts the clip's frames at their wall-clock time, which that memory needs.
    """
    h, w = rec["size"]
    blank = np.zeros((max(h, 1), max(w, 1), 3), np.uint8)
    person_frames = app.events.person_confirm_frames or app.events.confirm_frames
    tracker = IOUTracker(min_hits=min(app.events.confirm_frames, person_frames))
    zones = ZoneSet(list(cam_cfg.zones), w, h)
    looks: dict[str, float] = rec.setdefault("looks", {})
    pictures = _Frames(clip)
    added = False
    found: dict[str, list[dict[str, Any]]] = {"old": [], "new": []}

    def sink(which: str):  # type: ignore[no-untyped-def]
        def on_event(ev: Event, frame: Frame | None, detections: list[Any]) -> None:
            if ev.type is EventType.PERSON_DETECTED:
                box = ev.bbox
                found[which].append({"conf": round(ev.confidence, 3),
                                     "box": [round(box.x1), round(box.y1), round(box.x2),
                                             round(box.y2)] if box else None})
        return on_event

    def closer_look(frame: Frame, box: BBox) -> float:
        nonlocal added
        key = f"{frame.seq}:{box.x1:.2f},{box.y1:.2f},{box.x2:.2f},{box.y2:.2f}"
        if key not in looks:
            image = pictures.image(frame.seq)
            if image is None:
                return 0.0
            crop, expected = moment_crop(image, box)
            looks[key] = moment_look(detector.detect_batch, crop, expected, "person").confidence
            added = True
        return looks[key]

    old_cfg = app.events.model_copy(update={"person_proof": False})
    new_cfg = app.events.model_copy(update={"person_proof": True})
    engines = {"old": EventEngine(cam_cfg, old_cfg, zones, sink("old")),
               "new": EventEngine(cam_cfg, new_cfg, zones, sink("new"), closer_look=closer_look,
                                  places=places)}
    fps = rec["fps"] or 8.0
    try:
        for index, entry in enumerate(rec["frames"]):
            frame = Frame(cam_cfg.id, index, blank, index / fps,
                          start_ms + int(index * 1000 / fps))
            regions = [BBox(*r) for r in entry["m"]]
            for engine in engines.values():
                engine.note_motion(regions)
            if "d" in entry:
                detections = [Detection(d[0], d[1], BBox(d[2], d[3], d[4], d[5]), d[6])
                              for d in entry["d"]]
                tracks = tracker.update(detections, now=frame.monotonic_ts)
                for engine in engines.values():
                    engine.process_tracks(tracks, detections, frame)
        # The clip ends: whatever the new engine still follows ends here too (habituation).
        engines["new"].end_of_view(start_ms + int(len(rec["frames"]) * 1000 / fps))
    finally:
        pictures.close()
    person_frames_seen = sum(any(d[0] == "person" for d in f.get("d", []))
                             for f in rec["frames"])
    return {"frames": len(rec["frames"]), "old": found["old"], "new": found["new"],
            "detector_person_frames": person_frames_seen,
            "inferred_frames": sum("d" in f for f in rec["frames"])}, added
