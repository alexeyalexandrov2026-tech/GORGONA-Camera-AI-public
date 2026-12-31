"""Contact sheets for labelling stored events: the examiner's episodes (docs/EXAMINER_RU.md).

    runtime\\python.exe scripts\\examiner_sheets.py --out <folder> [--limit 340]

Each tile shows one event: the detected box cut from the full-resolution still (what a person
would need to decide "is that a human?") above the analysed frame with the box drawn, and the
tile's number. The chosen events are written to <folder>/episodes.json in tile order, so labels
given by tile number map back to event ids. Pictures stay in <folder>; nothing leaves the PC.
Read-only on the database; runs on the CPU.
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np

LIVE = Path.home() / "AppData" / "Local" / "Programs" / "GORGONA"
TILE_W = 240
CROP_H = 240
FRAME_H = 135
COLS, ROWS = 5, 4
# How many of each kind make one balanced set of episodes.
QUOTA = {("person_detected", "day"): 150, ("person_detected", "night"): 100,
         ("vehicle_detected", "day"): 25, ("vehicle_detected", "night"): 15,
         ("loitering", "any"): 19, ("vehicle_stopped", "any"): 14, ("animal_detected", "any"): 2}


def _night(ms: int) -> bool:
    hour = time.localtime(ms / 1000).tm_hour
    return hour < 7 or hour >= 19


def choose(db: sqlite3.Connection, limit: int, seed: int) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT event_id, camera_id, type, started_wall_ms, confidence, bbox, snapshot_path, "
        "metadata FROM events WHERE type IN ('person_detected','vehicle_detected','loitering',"
        "'vehicle_stopped','animal_detected') AND snapshot_path IS NOT NULL").fetchall()
    events = [{"event_id": r[0], "camera_id": r[1], "type": r[2], "started_wall_ms": r[3],
               "confidence": r[4], "bbox": json.loads(r[5]) if r[5] else None,
               "snapshot": r[6], "metadata": json.loads(r[7] or "{}")} for r in rows]
    labelled = {r[0] for r in db.execute("SELECT event_id FROM feedback")}
    rng = random.Random(seed)
    chosen = [e for e in events
              if e["event_id"] in labelled or e["metadata"].get("false_alarm")]
    taken = {e["event_id"] for e in chosen}
    for (kind, when), quota in QUOTA.items():
        pool = [e for e in events if e["type"] == kind and e["event_id"] not in taken
                and (when == "any" or (when == "night") == _night(e["started_wall_ms"]))]
        rng.shuffle(pool)
        chosen += pool[:quota]
        taken |= {e["event_id"] for e in pool[:quota]}
    chosen.sort(key=lambda e: (e["camera_id"], e["started_wall_ms"]))
    return chosen[:limit]


def _box(event: dict[str, Any], image: np.ndarray) -> list[float]:
    height, width = image.shape[:2]
    src_w, src_h = event.get("metadata", {}).get("frame_size", (width, height))
    scales = (width / src_w, height / src_h) * 2
    return [value * scale for value, scale in zip(event["bbox"], scales, strict=True)]


def _crop(event: dict[str, Any]) -> np.ndarray:
    frame = cv2.imread(event["snapshot"])
    full_path = Path(event["snapshot"]).with_name("full.jpg")
    full = cv2.imread(str(full_path)) if full_path.exists() else None
    tile = np.zeros((CROP_H, TILE_W, 3), np.uint8)
    source = full if full is not None and event.get("metadata", {}).get("frame_size") else frame
    if source is None or not event["bbox"]:
        return tile
    x1, y1, x2, y2 = _box(event, source)
    w, h = max(x2 - x1, 1), max(y2 - y1, 1)
    side = max(w, h) * 2.2 + 30  # room around the box, and never a crop of a few pixels
    cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
    left = int(max(0, cx - side / 2))
    top = int(max(0, cy - side / 2))
    right = int(min(source.shape[1], cx + side / 2))
    bottom = int(min(source.shape[0], cy + side / 2))
    piece = source[top:bottom, left:right]
    if piece.size == 0:
        return tile
    fit = min(TILE_W / piece.shape[1], CROP_H / piece.shape[0])
    size = (max(1, int(piece.shape[1] * fit)), max(1, int(piece.shape[0] * fit)))
    piece = cv2.resize(piece, size, interpolation=cv2.INTER_CUBIC)
    # The box itself, faintly, so the eye knows which of two figures was meant.
    bx1, by1 = (x1 - left) * fit, (y1 - top) * fit
    bx2, by2 = (x2 - left) * fit, (y2 - top) * fit
    oy, ox = (CROP_H - piece.shape[0]) // 2, (TILE_W - piece.shape[1]) // 2
    tile[oy:oy + piece.shape[0], ox:ox + piece.shape[1]] = piece
    cv2.rectangle(tile, (int(bx1) + ox, int(by1) + oy), (int(bx2) + ox, int(by2) + oy),
                  (0, 200, 255), 1)
    return tile


def _frame(event: dict[str, Any]) -> np.ndarray:
    frame = cv2.imread(event["snapshot"])
    if frame is None:
        return np.zeros((FRAME_H, TILE_W, 3), np.uint8)
    if event["bbox"]:
        x1, y1, x2, y2 = (int(v) for v in _box(event, frame))
        cv2.rectangle(frame, (x1, y1), (x2, y2), (0, 200, 255), 2)
    return cv2.resize(frame, (TILE_W, FRAME_H), interpolation=cv2.INTER_AREA)


def sheet(events: list[dict[str, Any]], first: int) -> np.ndarray:
    tile_h = CROP_H + FRAME_H + 22
    out = np.full((ROWS * tile_h, COLS * TILE_W + (COLS - 1) * 4, 3), 40, np.uint8)
    for i, event in enumerate(events):
        r, c = divmod(i, COLS)
        x, y = c * (TILE_W + 4), r * tile_h
        out[y:y + CROP_H, x:x + TILE_W] = _crop(event)
        out[y + CROP_H:y + CROP_H + FRAME_H, x:x + TILE_W] = _frame(event)
        stamp = time.strftime("%d.%m %H:%M", time.localtime(event["started_wall_ms"] / 1000))
        kind = {"person_detected": "P", "vehicle_detected": "V", "loitering": "L",
                "vehicle_stopped": "S", "animal_detected": "A"}[event["type"]]
        text = f"#{first + i} {kind} {event['camera_id'][:8]} {stamp} {event['confidence']:.2f}"
        cv2.putText(out, text, (x + 4, y + tile_h - 6), cv2.FONT_HERSHEY_SIMPLEX, 0.45,
                    (255, 255, 255), 1, cv2.LINE_AA)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--limit", type=int, default=340)
    ap.add_argument("--seed", type=int, default=25)
    args = ap.parse_args()
    db = sqlite3.connect(f"file:{LIVE / 'data' / 'gorgona.db'}?mode=ro", uri=True, timeout=5)
    events = choose(db, args.limit, args.seed)
    args.out.mkdir(parents=True, exist_ok=True)
    per = COLS * ROWS
    for start in range(0, len(events), per):
        path = args.out / f"sheet_{start // per + 1:02d}.jpg"
        cv2.imwrite(str(path), sheet(events[start:start + per], start + 1),
                    [cv2.IMWRITE_JPEG_QUALITY, 88])
    (args.out / "episodes.json").write_text(json.dumps(
        [{"n": i + 1, **{k: e[k] for k in ("event_id", "camera_id", "type", "started_wall_ms",
                                           "confidence")},
          "night": _night(e["started_wall_ms"]),
          "false_alarm": bool(e["metadata"].get("false_alarm"))}
         for i, e in enumerate(events)], indent=1), encoding="utf-8")
    print(f"{len(events)} episodes on {(len(events) + per - 1) // per} sheets in {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
