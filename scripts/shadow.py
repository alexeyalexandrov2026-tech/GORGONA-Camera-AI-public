"""Shadow mode runner (I2): a challenger judges the live champion's events, on the CPU, offline.

    runtime\\python.exe scripts\\shadow.py run MODEL.onnx [--hours 72] [--limit 300] [--conf 0.5]
    runtime\\python.exe scripts\\shadow.py report MODEL.onnx

Reads the live database read-only, takes each object's clean detection-time frame (never the
annotated detection.jpg or a later HD still), runs the challenger at below-normal priority with
two threads so the live service keeps the machine, and appends one record per event to
data/shadow/<model>/records.jsonl. Events already judged by the same model bytes are skipped, so
it can run again and again. See src/gorgona/ai/shadow.py for what the numbers mean.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("OMP_NUM_THREADS", "2")

import cv2  # noqa: E402

from gorgona.ai import shadow  # noqa: E402

LIVE = Path.home() / "AppData" / "Local" / "Programs" / "GORGONA"


def out_dir(root: Path, model: Path) -> Path:
    return root / "data" / "shadow" / model.stem


def load_records(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def raw_still(snapshot_path: str | None) -> Path | None:
    if not snapshot_path:
        return None
    raw = Path(snapshot_path).with_name("detection_raw.jpg")
    return raw if raw.is_file() else None


def run(root: Path, model: Path, hours: float, limit: int, conf: float) -> int:
    from gorgona.ai.detr import load_detector
    from gorgona.core.priority import lower_priority

    lower_priority()
    digest = hashlib.sha256(model.read_bytes()).hexdigest()
    target = out_dir(root, model)
    target.mkdir(parents=True, exist_ok=True)
    records_path = target / "records.jsonl"
    done = {(r["event_id"], r.get("verdict"), r.get("feedback_revision"))
            for r in load_records(records_path)
            if r["model_sha256"] == digest and r.get("source") == "detection_raw.jpg"
            and r.get("threshold") == conf and "feedback_revision" in r}
    detector = load_detector(model, providers=["cpu"], conf=min(conf, 0.25))
    db = sqlite3.connect(f"file:{(root / 'data' / 'gorgona.db').as_posix()}?mode=ro", uri=True,
                         timeout=10)
    db.row_factory = sqlite3.Row
    since = (time.time() - hours * 3600) * 1000
    rows = db.execute(
        "SELECT e.event_id, e.camera_id, e.type, e.bbox, e.metadata, e.started_wall_ms, "
        "e.snapshot_path, "
        "f.verdict, f.created_wall_ms AS feedback_revision FROM events e "
        "LEFT JOIN feedback f ON f.event_id = e.event_id "
        "WHERE e.type IN (?, ?, ?) AND e.started_wall_ms >= ? ORDER BY e.started_wall_ms",
        (*shadow.GROUPS, since)).fetchall()
    db.close()
    written = 0
    with records_path.open("a", encoding="utf-8") as out:
        for row in rows:
            if written >= limit:
                break
            if (row["event_id"], row["verdict"], row["feedback_revision"]) in done:
                continue
            meta = json.loads(row["metadata"] or "{}")
            # Only compare the frame the champion saw; a later still can change the verdict.
            still = raw_still(row["snapshot_path"])
            image = cv2.imread(str(still)) if still else None
            if image is None:
                continue  # offloaded or never taken: shadow never pulls files from the cloud
            box = json.loads(row["bbox"]) if row["bbox"] else None
            frame = meta.get("frame_size")
            if box and frame:
                box = shadow.scaled(box, frame, (image.shape[1], image.shape[0]))
            started = time.perf_counter()
            found = detector.detect(image)
            verdict = shadow.judge(row["type"], box, found, conf)
            out.write(json.dumps({
                "event_id": row["event_id"], "camera_id": row["camera_id"],
                "type": row["type"], "at_ms": row["started_wall_ms"],
                "feedback_revision": row["feedback_revision"],
                "verdict": row["verdict"], "model_sha256": digest, "threshold": conf,
                "ms": round((time.perf_counter() - started) * 1000, 1),
                "source": still.name, **verdict}) + "\n")
            written += 1
    print(f"{written} events judged; {len(done)} already done; records: {records_path}")
    return report(root, model, conf)


def report(root: Path, model: Path, conf: float = 0.5) -> int:
    digest = hashlib.sha256(model.read_bytes()).hexdigest()
    latest = {r["event_id"]: r for r in load_records(out_dir(root, model) / "records.jsonl")
              if r["model_sha256"] == digest and r.get("source") == "detection_raw.jpg"
              and r.get("threshold") == conf}
    path = root / "data" / "gorgona.db"
    if path.exists():
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
            current = {event_id: (verdict, revision) for event_id, verdict, revision in db.execute(
                "SELECT event_id, verdict, created_wall_ms FROM feedback") if event_id in latest}
        for event_id, rec in latest.items():
            rec["verdict"], rec["feedback_revision"] = current.get(event_id, (None, None))
    summary = shadow.summarise(list(latest.values()))
    summary.update(threshold=conf, model_sha256=digest, feedback_current=path.exists())
    print(json.dumps(summary, indent=1))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=["run", "report"])
    parser.add_argument("model", type=Path)
    parser.add_argument("--root", type=Path, default=LIVE)
    parser.add_argument("--hours", type=float, default=72.0)
    parser.add_argument("--limit", type=int, default=300)
    parser.add_argument("--conf", type=float, default=0.5)
    args = parser.parse_args()
    model = args.model if args.model.is_absolute() else (args.root / args.model)
    if args.action == "run":
        return run(args.root, model.resolve(), args.hours, args.limit, args.conf)
    return report(args.root, model.resolve(), args.conf)


if __name__ == "__main__":
    raise SystemExit(main())
