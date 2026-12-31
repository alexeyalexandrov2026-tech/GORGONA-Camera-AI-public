"""What the trust layer would have done to stored person events: replay their clips.

    runtime\\python.exe scripts\\replay_person_events.py --day 2026-09-24 [--limit N] [--camera id]

Each clip - the camera's own 640x360 frames around the event - runs through the stages of the
live pipeline: motion (MOG2) on every frame, the detector at the live rate (four frames a second),
the tracker and the event rules, twice over the same tracks: without the trust layer (the rules
live on 24 September) and with it. Hands and faces are not replayed (the parts models run on the
CPU once a second); a stored "hand" event is gone under the new rules by definition.

Read-only: the event store and the evidence files are only read. Writes a JSON report to --out.
It runs on the CPU at below-normal priority: a second DirectML session beside the live service
took the service's GPU down on 25 September.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from examiner_cache import record, replay_record  # noqa: E402

from gorgona.ai.detector import YoloOnnxDetector  # noqa: E402
from gorgona.config.loader import load_config  # noqa: E402
from gorgona.pipeline.places import PlaceMemory  # noqa: E402


def replay(clip: Path, cam_cfg: Any, app: Any, detector: YoloOnnxDetector,
           places: PlaceMemory | None = None, start_ms: int = 0) -> dict[str, Any]:
    """Use the same replay clock and place memory with or without a persisted cache."""
    rec = record(clip, app, detector, {})
    return replay_record(rec, clip, cam_cfg, app, detector, places, start_ms)[0]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root",
                    default=str(Path.home() / "AppData" / "Local" / "Programs" / "GORGONA"))
    ap.add_argument("--day", required=True, help="YYYY-MM-DD, local time")
    ap.add_argument("--camera")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--per-camera", type=int, default=0,
                    help="at most this many events per camera, spread evenly over the day")
    ap.add_argument("--out", default="replay_report.json")
    args = ap.parse_args()

    root = Path(args.root)
    app = load_config(root / "config" / "gorgona.yaml")
    day = datetime.strptime(args.day, "%Y-%m-%d")
    t0 = int(day.timestamp() * 1000)
    t1 = t0 + 86_400_000
    db = sqlite3.connect(f"file:{root / 'data' / 'gorgona.db'}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    rows = db.execute(
        "SELECT event_id, camera_id, confidence, object_class, bbox, clip_path, started_wall_ms "
        "FROM events WHERE type = 'person_detected' AND started_wall_ms BETWEEN ? AND ? "
        "ORDER BY started_wall_ms", (t0, t1)).fetchall()
    if args.camera:
        rows = [r for r in rows if r["camera_id"] == args.camera]
    if args.per_camera:
        picked = []
        for cam in sorted({r["camera_id"] for r in rows}):
            mine = [r for r in rows if r["camera_id"] == cam]
            step = max(1, len(mine) // args.per_camera)
            picked += mine[::step][:args.per_camera]
        rows = sorted(picked, key=lambda r: r["started_wall_ms"])
    if args.limit:
        rows = rows[:args.limit]

    from gorgona.core.priority import lower_priority

    lower_priority()
    model = root / app.ai.model_path
    detector = YoloOnnxDetector(model, providers=["cpu"], conf=app.ai.conf_threshold,
                                person_conf=app.ai.person_conf_threshold,
                                iou=app.ai.iou_threshold)
    cams = {c.id: c for c in app.cameras}
    report: list[dict[str, Any]] = []
    started = time.monotonic()
    for n, row in enumerate(rows, 1):
        entry: dict[str, Any] = {"event_id": row["event_id"], "camera": row["camera_id"],
                                 "stored_conf": row["confidence"], "class": row["object_class"],
                                 "at": datetime.fromtimestamp(row["started_wall_ms"] / 1000)
                                 .strftime("%H:%M:%S")}
        clip = Path(row["clip_path"] or "")
        if row["object_class"] in ("hand", "face"):
            entry["result"] = "part"  # not replayed: the new rules drop a hand by definition
        elif not clip.is_file() or row["camera_id"] not in cams:
            entry["result"] = "no clip"
        else:
            entry.update(replay(clip, cams[row["camera_id"]], app, detector))
        report.append(entry)
        if n % 25 == 0:
            print(f"{n}/{len(rows)} in {time.monotonic() - started:.0f} s", flush=True)
    Path(args.out).write_text(json.dumps(report, indent=1), encoding="utf-8")

    replayed = [r for r in report if "frames" in r]
    old = [r for r in replayed if r["old"]]
    new = [r for r in replayed if r["new"]]
    print(f"\nperson events on {args.day}: {len(report)}; replayed {len(replayed)}; "
          f"hands/faces {sum(r.get('result') == 'part' for r in report)}; "
          f"no clip {sum(r.get('result') == 'no clip' for r in report)}")
    print(f"replayed clips producing a person event: without the layer {len(old)}, "
          f"with it {len(new)}")
    by_cam: Counter[str] = Counter()
    kept: Counter[str] = Counter()
    for r in old:
        by_cam[r["camera"]] += 1
        kept[r["camera"]] += bool(r["new"])
    for cam in sorted(by_cam):
        print(f"  {cam:10} {by_cam[cam]:4} -> {kept[cam]:4}")
    print(f"report: {Path(args.out).resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
