"""5-minute detector smoke test: every candidate, the same frames, a hard time budget.

    runtime\\python.exe scripts\\bench\\smoke.py build            # once per version
    runtime\\python.exe scripts\\bench\\smoke.py sheets           # contact sheets to verify labels
    runtime\\python.exe scripts\\bench\\smoke.py run MODEL [MODEL...] [--budget 22] [--gpu]
    runtime\\python.exe scripts\\bench\\smoke.py run MODEL --dataset smoke@v3

A screening round, not the benchmark. Frames come from the frozen regression@v1 clips:
- person frames: the middle of clips with a real person (the moment the event fired), day, night,
  every camera, and people in the street (a person is a person to the detector);
- no-person frames: the middle of labelled false-alarm clips (leaves, shadows, the mailbox,
  car parts) - the hard negatives;
- pool frames: the backyard, whose pool the current model calls a "boat".
Labels are per frame (a person present or not), verified on contact sheets; there are no boxes
yet, so this measures whether a model sees a person in a frame, not where.

Every model gets the same frames in the same order (shuffled once by frame hash so a
time-limited model still sees a mix), batch 1, CPU unless --gpu, a short warm-up, the same
threshold (THRESHOLD) and class mapping. Each model runs in its own process for ``--budget``
seconds at most: a slow model is reported TIME-LIMITED with what it processed, never dropped.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve()
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "src"))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

LIVE = Path.home() / "AppData" / "Local" / "Programs" / "GORGONA"
THRESHOLD = 0.5  # identical for every model; no per-model tuning in the smoke round
VEHICLES = {"car", "truck", "bus", "motorcycle"}
POOL = (0.0, 104.0, 278.0, 355.0)  # the backyard pool, in 640x360 pixels


VERSION = "v2"  # v1 took the middle frame of each clip: often the person had already left
DEFAULT_DATASET = f"smoke@{VERSION}"


def dataset_dir(root: Path, ref: str = DEFAULT_DATASET) -> Path:
    if re.fullmatch(r"smoke@v[1-9][0-9]*", ref) is None:
        raise ValueError(f"invalid smoke dataset reference: {ref}")
    return root / "data" / "datasets" / ref


def busiest_frame(root: Path, item: dict[str, Any]) -> tuple[float, list[float]] | None:
    """Where the most movement is (the examiner's motion record, not any detector's opinion):
    the clip fraction and the union box of the moving regions there."""
    import gzip

    path = root / "data" / "examiner" / "cache" / f"{item['event_id']}.json.gz"
    if not path.exists():
        return None
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        rec = json.loads(fh.read())
    frames = rec["frames"]
    lo, hi = int(len(frames) * 0.1), int(len(frames) * 0.9)
    best, best_area = None, 0.0
    for index in range(lo, hi):
        regions = frames[index]["m"]
        area = sum((r[2] - r[0]) * (r[3] - r[1]) for r in regions)
        if area > best_area:
            best, best_area = index, area
    if best is None:
        return None
    regions = frames[best]["m"]
    box = [min(r[0] for r in regions), min(r[1] for r in regions),
           max(r[2] for r in regions), max(r[3] for r in regions)]
    return best / len(frames), box


def frame_at(clip: Path, fraction: float) -> np.ndarray | None:
    cap = cv2.VideoCapture(str(clip))
    count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, int(count * fraction)))
    ok, image = cap.read()
    cap.release()
    return image if ok else None


def build(root: Path, ref: str = DEFAULT_DATASET) -> int:
    target = dataset_dir(root, ref)
    if target.exists():
        print(f"refused: {ref} exists (versions are immutable)", file=sys.stderr)
        return 2
    items = json.loads((root / "data" / "datasets" / "regression@v1" / "manifest.json")
                       .read_text(encoding="utf-8"))["items"]
    (target / "frames").mkdir(parents=True)
    frames: list[dict[str, Any]] = []

    def add(item: dict[str, Any], fraction: float, person: bool, kind: str,
            motion: list[float] | None = None) -> None:
        image = frame_at(root / "data" / "datasets" / item["clip"], fraction)
        if image is None:
            return
        ok, jpeg = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 95])
        digest = hashlib.sha256(jpeg.tobytes()).hexdigest()
        (target / "frames" / f"{digest}.jpg").write_bytes(jpeg.tobytes())
        frames.append({"frame": digest, "tile": item["tile"], "camera_id": item["camera_id"],
                       "night": item["night"], "person": person, "kind": kind,
                       "fraction": round(fraction, 3), "motion": motion})

    for item in items:
        if item["label"] in ("P", "S"):
            busiest = busiest_frame(root, item)
            if busiest is not None:
                add(item, busiest[0], True, "person" if item["label"] == "P" else "street",
                    busiest[1])
    negatives = sorted((i for i in items if i["label"] == "N" and i["camera_id"] != "backyard"),
                       key=lambda i: i["clip_sha256"])
    for item in negatives[:130]:
        add(item, 0.5, False, "hard-negative")
    backyard_n = [i for i in items if i["label"] == "N" and i["camera_id"] == "backyard"]
    for item in backyard_n:
        add(item, 0.02, False, "pool")  # the start of the clip: the yard before anything moved
    frames.sort(key=lambda f: f["frame"])  # one fixed mixed order for every model
    manifest = {"name": "smoke", "version": ref.split("@", 1)[1],
                "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "source": "regression@v1", "threshold": THRESHOLD, "frames": frames}
    (target / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    kinds: dict[str, int] = {}
    for f in frames:
        kinds[f["kind"]] = kinds.get(f["kind"], 0) + 1
    print(f"{ref}: {len(frames)} frames {kinds}, "
          f"night {sum(f['night'] for f in frames)}")
    return 0


def sheets(root: Path, ref: str = DEFAULT_DATASET) -> int:
    target = dataset_dir(root, ref)
    frames = json.loads((target / "manifest.json").read_text(encoding="utf-8"))["frames"]
    out = target / "sheets"
    if out.exists():
        print(f"refused: {ref} sheets exist (versions are immutable)", file=sys.stderr)
        return 2
    out.mkdir()
    per = 12  # person frames only, large, with the moving region outlined: is a person there?
    people = [(i, f) for i, f in enumerate(frames) if f["person"]]
    for page in range(0, len(people), per):
        tiles = []
        for index, f in people[page:page + per]:
            image = cv2.imread(str(target / "frames" / f"{f['frame']}.jpg"))
            if f.get("motion"):
                x1, y1, x2, y2 = (int(v) for v in f["motion"])
                cv2.rectangle(image, (x1, y1), (x2, y2), (0, 255, 255), 2)
            cv2.putText(image, f"{index} {f['kind'][:6]} {f['camera_id']}", (6, 350),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 255, 0), 2)
            tiles.append(image)
        while len(tiles) % 4:
            tiles.append(np.zeros((360, 640, 3), np.uint8))
        sheet = np.vstack([np.hstack(tiles[i:i + 4]) for i in range(0, len(tiles), 4)])
        cv2.imwrite(str(out / f"sheet_{page // per:02d}.jpg"), sheet)
    print(f"{(len(people) + per - 1) // per} sheets in {out}")
    return 0


def load_detector(path: Path, provider: list[str]) -> Any:
    from gorgona.ai.detr import load_detector as load

    return load(path, providers=provider, conf=0.25)


def verified_frames(root: Path, ref: str = DEFAULT_DATASET) -> tuple[list[dict[str, Any]], str]:
    target = dataset_dir(root, ref)
    raw = (target / "manifest.json").read_bytes()
    manifest = json.loads(raw)
    if manifest.get("name") != "smoke" or manifest.get("version") != ref.split("@", 1)[1]:
        raise ValueError(f"smoke manifest identity mismatch: {ref}")
    frames = [f for f in manifest["frames"] if not f.get("excluded")]
    if not frames:
        raise ValueError("smoke dataset has no included frames")
    for frame in frames:
        digest = frame["frame"]
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError("invalid frame SHA256")
        if hashlib.sha256((target / "frames" / f"{digest}.jpg").read_bytes()).hexdigest() != digest:
            raise ValueError(f"frame SHA256 mismatch: {digest}")
    return frames, hashlib.sha256(raw).hexdigest()


def measure(root: Path, model: Path, budget: float, gpu: bool,
            ref: str = DEFAULT_DATASET) -> dict[str, Any]:
    import onnxruntime
    import psutil

    from gorgona.core.priority import lower_priority

    lower_priority()
    frames, manifest_sha256 = verified_frames(root, ref)
    model_sha256 = hashlib.sha256(model.read_bytes()).hexdigest()
    provider = ["directml", "cpu"] if gpu else ["cpu"]
    try:
        detector = load_detector(model, provider)
    except Exception as exc:
        return {"status": "LOAD-FAILED", "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    if gpu and detector.provider != "DmlExecutionProvider":
        return {"status": "LOAD-FAILED", "error":
                f"GPU benchmark requires DirectML, got {detector.provider}"}
    images = {f["frame"]: cv2.imread(str(dataset_dir(root, ref) / "frames" / f"{f['frame']}.jpg"))
              for f in frames[:3]}
    for image in images.values():
        detector.detect(image)  # short warm-up
    timings: list[float] = []
    rows: list[dict[str, Any]] = []
    started = time.perf_counter()
    for f in frames:
        if time.perf_counter() - started > budget:
            break
        image = cv2.imread(str(dataset_dir(root, ref) / "frames" / f"{f['frame']}.jpg"))
        t0 = time.perf_counter()
        detections = detector.detect(image)
        timings.append((time.perf_counter() - t0) * 1000)
        person = max((d.confidence for d in detections if d.label == "person"), default=0.0)
        pool = [(d.label, round(d.confidence, 2)) for d in detections
                if d.confidence >= THRESHOLD and _iou(d.bbox.to_list(), POOL) > 0.3
                and (d.label in VEHICLES or d.label == "boat")]
        rows.append({"frame": f["frame"], "person": f["person"], "night": f["night"],
                     "kind": f["kind"], "score": person, "pool": pool})
    info = psutil.Process().memory_info()
    peak = getattr(info, "peak_wset", info.rss)
    environment = {"python": sys.version, "platform": platform.platform(),
                   "processor": platform.processor(), "logical_cpus": os.cpu_count(),
                   "onnxruntime": onnxruntime.__version__, "numpy": np.__version__,
                   "opencv": cv2.__version__, "provider": detector.provider,
                   "omp_num_threads": os.environ.get("OMP_NUM_THREADS"),
                   "priority": psutil.Process().nice()}
    return {"status": "COMPLETE" if len(rows) == len(frames) else "TIME-LIMITED",
            "manifest_sha256": manifest_sha256, "model_sha256": model_sha256,
            "environment": environment,
            "environment_sha256": hashlib.sha256(json.dumps(
                environment, sort_keys=True).encode()).hexdigest(),
            "source_sha256": {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
                              for p in (HERE, ROOT / "src/gorgona/ai/detr.py",
                                        ROOT / "src/gorgona/ai/detector.py")},
            "warmup_frames": len(images), "timings_ms": timings,
            "frames": len(rows), "of": len(frames), "rows": rows,
            "p50_ms": round(statistics.median(timings), 1) if timings else None,
            "p95_ms": round(float(np.percentile(timings, 95)), 1) if timings else None,
            "fps": round(len(timings) / (sum(timings) / 1000), 2) if timings else None,
            "ram_mb": round(peak / 2**20)}


def _iou(a: list[float], b: tuple[float, ...]) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def summarise(result: dict[str, Any]) -> dict[str, Any]:
    rows = result.get("rows", [])
    if not rows:
        return {"recall": None, "precision": None, "fp": None, "misses": None,
                "night_recall": None, "pool": "-"}
    positives = [r for r in rows if r["person"]]
    negatives = [r for r in rows if not r["person"]]
    tp = sum(r["score"] >= THRESHOLD for r in positives)
    fp = sum(r["score"] >= THRESHOLD for r in negatives)
    night = [r for r in positives if r["night"]]
    pool_rows = [r for r in rows if r["kind"] == "pool"]
    cars = [p for r in pool_rows for p in r["pool"] if p[0] in VEHICLES]
    boats = [p for r in pool_rows for p in r["pool"] if p[0] == "boat"]
    pool = ("-" if not pool_rows else
            f"FAIL ({max(c for _, c in cars)})" if cars else
            f"PASS (boat {max(c for _, c in boats)})" if boats else "PASS")
    return {"recall": round(tp / len(positives), 3) if positives else None,
            "precision": round(tp / (tp + fp), 3) if tp + fp else None,
            "fp": fp, "misses": len(positives) - tp,
            "night_recall": (round(sum(r["score"] >= THRESHOLD for r in night) / len(night), 3)
                             if night else None), "pool": pool}


def run(root: Path, models: list[str], budget: float, gpu: bool,
        ref: str = DEFAULT_DATASET) -> int:
    if not models:
        print("at least one model is required", file=sys.stderr)
        return 2
    report = {"at": time.strftime("%Y%m%d-%H%M%S"), "threshold": THRESHOLD, "budget_s": budget,
              "provider": "directml" if gpu else "cpu", "dataset": ref, "models": []}
    lines = ["| Model | Recall | Precision | FP | Misses | Night Recall | p50 | p95 | FPS | RAM "
             "| Pool->Car | Status |", "|---|--:|--:|--:|--:|--:|--:|--:|--:|--:|---|---|"]
    for model in models:
        path = (root / model) if not Path(model).is_absolute() else Path(model)
        if not path.exists():
            result: dict[str, Any] = {"status": "NOT-READY", "error": "no ONNX file"}
        else:
            command = [sys.executable, str(HERE), "one", str(path), "--budget", str(budget),
                       "--root", str(root), "--dataset", ref] + (["--gpu"] if gpu else [])
            try:
                done = subprocess.run(command, capture_output=True, text=True, timeout=budget + 180)
                found = [x for x in done.stdout.splitlines() if x.startswith("RESULT ")]
                result = (json.loads(found[-1][7:]) if found and done.returncode == 0 else
                          {"status": "RUN-FAILED", "error": done.stderr.strip()[-200:]})
            except subprocess.TimeoutExpired:
                result = {"status": "TIMEOUT", "error": "child process exceeded deadline"}
        summary = summarise(result)
        report["models"].append({"model": model, **result, **summary})
        status = result["status"]
        if status == "TIME-LIMITED":
            status += f" ({result['frames']}/{result['of']})"
        lines.append(f"| {Path(model).stem} | {summary['recall']} | {summary['precision']} | "
                     f"{summary['fp']} | {summary['misses']} | {summary['night_recall']} | "
                     f"{result.get('p50_ms')} | {result.get('p95_ms')} | {result.get('fps')} | "
                     f"{result.get('ram_mb')} | {summary['pool']} | {status} |")
        print(lines[-1], flush=True)
    out = root / "data" / "bench" / f"smoke-{report['at']}"
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n" + "\n".join(lines) + f"\n\nreport: {out}")
    return 0 if all(m["status"] == "COMPLETE" for m in report["models"]) else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=("build", "sheets", "run", "one"))
    ap.add_argument("models", nargs="*")
    ap.add_argument("--budget", type=float, default=22.0)
    ap.add_argument("--gpu", action="store_true", help="only in an agreed window")
    ap.add_argument("--root", type=Path, default=LIVE)
    ap.add_argument("--dataset", default=DEFAULT_DATASET, help="versioned smoke set, e.g. smoke@v3")
    args = ap.parse_args()
    try:
        dataset_dir(args.root, args.dataset)
    except ValueError as exc:
        ap.error(str(exc))
    if args.command == "build":
        return build(args.root, args.dataset)
    if args.command == "sheets":
        return sheets(args.root, args.dataset)
    if args.command == "one" and len(args.models) != 1:
        ap.error("one requires exactly one model")
    if args.command == "one":
        result = measure(args.root, Path(args.models[0]), args.budget, args.gpu, args.dataset)
        print("RESULT " + json.dumps(result), flush=True)
        return 0
    os.environ.setdefault("OMP_NUM_THREADS", str(os.cpu_count() or 4))
    return run(args.root, args.models, args.budget, args.gpu, args.dataset)


if __name__ == "__main__":
    raise SystemExit(main())
