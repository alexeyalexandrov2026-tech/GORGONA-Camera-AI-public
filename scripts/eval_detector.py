"""Measure a detector model: its speed on this machine, and a second look at stored events.

    runtime\\python.exe scripts\\eval_detector.py --model models\\yolo11s.onnx [--model ...]
        [--db data\\gorgona.db] [--limit 300]

Speed: milliseconds per frame on the graphics card and on the processor - and per batch, for a
model exported with a fixed batch. Stored events: every person or vehicle event that has a 1080p
still gets the second look the monitor gives it (gorgona.ai.verify), and the table says how often
each model confirms what the sub stream saw, by day and by night. Nothing is written anywhere.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from gorgona.ai.detector import YoloOnnxDetector  # noqa: E402
from gorgona.ai.verify import second_look  # noqa: E402
from gorgona.core.types import BBox  # noqa: E402

KINDS = {"person_detected": "person", "vehicle_detected": "vehicle"}
DARK_LUMA = 70.0  # a still darker than this on average was taken at night


def is_dark(image: np.ndarray) -> bool:
    return float(cv2.cvtColor(cv2.resize(image, (160, 90)), cv2.COLOR_BGR2GRAY).mean()) < DARK_LUMA


def speed(model: Path, providers: list[str], runs: int = 40) -> tuple[str, float]:
    detector = YoloOnnxDetector(model, providers=providers)
    frame = (np.random.default_rng(1).random((360, 640, 3)) * 255).astype(np.uint8)
    for _ in range(5):
        detector.detect(frame)
    started = time.perf_counter()
    for _ in range(runs):
        detector.detect(frame)
    return detector.provider, (time.perf_counter() - started) * 1000 / runs


def batch_speed(model: Path, runs: int = 20) -> tuple[int, float, str] | None:
    """(batch, ms per batch) on the graphics card, for a model with a fixed batch above one."""
    import onnxruntime as ort

    session = ort.InferenceSession(str(model), providers=["DmlExecutionProvider",
                                                          "CPUExecutionProvider"])
    shape = session.get_inputs()[0].shape
    if not isinstance(shape[0], int) or shape[0] <= 1:
        return None
    blob = np.random.default_rng(1).random((shape[0], 3, shape[2], shape[3])).astype(np.float32)
    name = session.get_inputs()[0].name
    for _ in range(3):
        session.run(None, {name: blob})
    started = time.perf_counter()
    for _ in range(runs):
        session.run(None, {name: blob})
    return shape[0], (time.perf_counter() - started) * 1000 / runs, session.get_providers()[0]


def stored_events(db: Path, limit: int) -> list[dict]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT event_id, type, bbox, metadata, started_wall_ms FROM events "
        "WHERE type IN ('person_detected', 'vehicle_detected') AND metadata LIKE '%full_path%' "
        "ORDER BY started_wall_ms DESC LIMIT ?", (limit,)).fetchall()
    events = []
    for row in rows:
        meta = json.loads(row["metadata"] or "{}")
        bbox = json.loads(row["bbox"]) if row["bbox"] else None
        full = Path(meta.get("full_path", ""))
        size = meta.get("frame_size") or [640, 360]  # the sub stream, for events before frame_size
        if bbox and full.exists():
            events.append({"id": row["event_id"], "kind": KINDS[row["type"]], "bbox": BBox(*bbox),
                           "size": (int(size[0]), int(size[1])), "full": full})
    return events


def evaluate(model: Path, events: list[dict]) -> dict[tuple[str, str], list]:
    detector = YoloOnnxDetector(model, providers=["directml", "cpu"])
    results: dict[tuple[str, str], list] = {}
    for ev in events:
        still = cv2.imread(str(ev["full"]))
        if still is None:
            continue
        when = "night" if is_dark(still) else "day"
        look = second_look(detector.detect_batch, still, ev["bbox"], ev["size"], ev["kind"])
        results.setdefault((ev["kind"], when), []).append(look)
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", action="append", required=True, type=Path)
    parser.add_argument("--db", type=Path, default=ROOT / "data" / "gorgona.db")
    parser.add_argument("--limit", type=int, default=300)
    args = parser.parse_args()
    events = stored_events(args.db, args.limit) if args.db.exists() else []
    print(f"stored events with a 1080p still: {len(events)}")
    for model in args.model:
        print(f"\n== {model.name}")
        for requested in ("directml", "cpu"):
            provider, elapsed = speed(model, [requested])
            print(f"  speed: requested={requested}, provider={provider} {elapsed:.1f} ms/frame")
        batched = batch_speed(model)
        if batched:
            print(f"  batch {batched[0]} provider={batched[2]}: {batched[1]:.1f} ms per batch, "
                  f"{batched[1] / batched[0]:.1f} ms per frame")
        if not events:
            continue
        for (kind, when), looks in sorted(evaluate(model, events).items()):
            place = sum(look.where == "place" for look in looks)
            moved = sum(look.where == "moved" for look in looks)
            print(f"  {kind:7s} {when:5s}: confirmed {place + moved:3d}/{len(looks):3d} "
                  f"({(place + moved) / len(looks):4.0%}; at the place {place}, moved {moved})")


if __name__ == "__main__":
    main()
