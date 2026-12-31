"""The GORGONA benchmark: champion, challengers and external baselines on one frozen dataset.

    runtime\\python.exe scripts\\bench\\run.py --model models/yolo11s.onnx [--model ...]
        [--dataset regression@v1] [--latency-frames 200] [--gpu-window]

Every model meets the same clips (data/datasets/<name>@<version>, hash-checked), the same
preprocessing, the same thresholds and rules (the live configuration, with place memory off so
episodes are independent), on the same runtime. Two families of numbers per model:

- events, through the live stages (tracker, trust layer) exactly as scripts/examiner.py replays
  them: real people reported (recall, losses), false episodes reported, by day/night and camera;
    per-frame detector counts and baseline events with person proof disabled;
- speed: detector latency p50/p95/p99 over sampled frames, frames per second, process memory.

CPU by default, at below-normal priority, so the live service keeps the GPU. ``--gpu``
runs on DirectML and must only be used in a window the owner agreed to, with live analysis moved
to the CPU first: two DirectML processes on this card broke live detection on 25 September.

The report goes to data/bench/<stamp>/report.json and report.md. It states what was measured and
nothing more: no model wins on COCO mAP or on an impression.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve()
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import cv2  # noqa: E402
import psutil  # noqa: E402
from examiner import full_speed, score  # noqa: E402
from examiner_cache import fingerprint, load, record, replay_record, save  # noqa: E402

from gorgona.ai.detr import load_detector  # noqa: E402
from gorgona.config.loader import load_config  # noqa: E402

LIVE = Path.home() / "AppData" / "Local" / "Programs" / "GORGONA"


def percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    k = (len(ordered) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


def load_dataset(root: Path, ref: str) -> list[dict[str, Any]]:
    manifest = json.loads((root / "data" / "datasets" / ref / "manifest.json")
                          .read_text(encoding="utf-8"))
    raw = json.dumps(manifest["items"], sort_keys=True, ensure_ascii=True,
                     separators=(",", ":"))
    if hashlib.sha256(raw.encode()).hexdigest() != manifest["items_sha256"]:
        raise SystemExit(f"{ref}: manifest items changed since the version was written")
    return list(manifest["items"])


def event_metrics(items: list[dict[str, Any]], root: Path, app: Any, detector: Any,
                  model: Path, cache_dir: Path) -> dict[str, Any]:
    cams = {c.id: c for c in app.cameras}
    if not items or len({i["event_id"] for i in items}) != len(items):
        raise ValueError("empty dataset or duplicate event ids")
    base = fingerprint(app, model, detector)
    results: list[dict[str, Any]] = []
    for item in items:
        base_dir = (root / "data" / "datasets").resolve()
        clip = (base_dir / item["clip"]).resolve()
        clip.relative_to(base_dir)
        if Path(item["event_id"]).name != item["event_id"]:
            raise ValueError("invalid event identity")
        if item["camera_id"] not in cams:
            raise ValueError(f"{item['event_id']}: unknown camera {item['camera_id']}")
        if not clip.is_file():
            raise ValueError(f"{item['event_id']}: missing clip")
        with clip.open("rb") as data:
            digest = hashlib.file_digest(data, "sha256").hexdigest()
        if digest != item.get("clip_sha256"):
            raise ValueError(f"{item['event_id']}: clip hash differs from dataset")
        want = {**base, "clip_sha256": digest}
        stored = cache_dir / f"{item['event_id']}.json.gz"
        rec = load(stored, want)
        if rec is None:  # the examiner may have recorded this clip with this model already
            rec = load(root / "data" / "examiner" / "cache" / f"{item['event_id']}.json.gz", want)
            if rec is not None:
                save(stored, rec)
        if rec is None:
            rec = record(clip, app, detector, want)
            if not rec["frames"]:
                raise ValueError(f"{item['event_id']}: no decodable frames")
            save(stored, rec)
        else:
            # The original frames must still be decodable on this host, even on a cache hit.
            cap = cv2.VideoCapture(str(clip))
            decoded = 0
            try:
                expected = cap.get(cv2.CAP_PROP_FRAME_COUNT)
                while cap.read()[0]:
                    decoded += 1
            finally:
                cap.release()
            if decoded != len(rec["frames"]) or (expected > 0 and decoded != round(expected)):
                raise ValueError(f"{item['event_id']}: cached and decoded frame counts differ")
        if not rec["frames"]:
            raise ValueError(f"{item['event_id']}: empty replay")
        replayed, added = replay_record(rec, clip, cams[item["camera_id"]], app, detector)
        if added:
            save(stored, rec)
        results.append({"n": item["tile"], "event_id": item["event_id"],
                        "camera_id": item["camera_id"], "night": item["night"],
                        "label": item["label"], "type": item["type"],
                        "raw": bool(replayed["old"]), "now": bool(replayed["new"]),
                        "frames": replayed["frames"],
                        "detector_person_frames": replayed["detector_person_frames"],
                        "inferred_frames": replayed["inferred_frames"]})
    card = score(results)
    real = [r for r in results if r["label"] == "P"]
    card["detector_person_frames"] = sum(r["detector_person_frames"] for r in results)
    card["inferred_frames"] = sum(r["inferred_frames"] for r in results)
    card["alert_delivery_measured"] = False
    card["episode_results"] = results
    card["baseline_event_recall"] = (round(sum(r["raw"] for r in real) / len(real), 4)
                                     if real else None)
    card["losses_tiles"] = [r["n"] for r in real if r["raw"] and not r["now"]]
    card["false_kept_tiles"] = [r["n"] for r in results if r["label"] == "N" and r["now"]]
    night = [r for r in real if r["night"]]
    card["recall"] = round(sum(r["now"] for r in real) / len(real), 3) if real else None
    card["night_recall"] = round(sum(r["now"] for r in night) / len(night), 3) if night else None
    card["false_positives"] = len(card["false_kept_tiles"])
    card["missed_tiles"] = [r["n"] for r in real if not r["now"]]
    return card


def speed(items: list[dict[str, Any]], root: Path, detector: Any, frames: int) -> dict[str, Any]:
    images = []
    per_clip = max(1, frames // max(1, len(items)))
    for item in items:
        cap = cv2.VideoCapture(str(root / "data" / "datasets" / item["clip"]))
        for _ in range(per_clip):
            ok, image = cap.read()
            if not ok:
                break
            images.append(image)
            for _ in range(10):  # a spread of moments, not ten copies of one
                cap.grab()
        cap.release()
        if len(images) >= frames:
            break
    if not images:
        raise ValueError("no decodable frames for a timing measurement")
    for image in images[:5]:
        detector.detect(image)  # warm-up, not measured
    process = psutil.Process()
    rss_before = process.memory_info().rss
    timings = []
    for image in images:
        started = time.perf_counter()
        detector.detect(image)
        timings.append((time.perf_counter() - started) * 1000)
    mean = statistics.fmean(timings) if timings else 0.0
    info = process.memory_info()
    peak = getattr(info, "peak_wset", info.rss)  # Windows keeps the peak working set
    return {"frames": len(timings), "p50_ms": round(percentile(timings, 0.5), 1),
            "peak_rss_mb": round(peak / 2**20, 1),
            "p95_ms": round(percentile(timings, 0.95), 1),
            "p99_ms": round(percentile(timings, 0.99), 1),
            "fps": round(1000 / mean, 2) if mean else 0.0,
            "rss_mb": round(process.memory_info().rss / 2**20, 1),
            "rss_growth_mb": round((process.memory_info().rss - rss_before) / 2**20, 1)}


def measure(model_text: str, args: argparse.Namespace, items: list[dict[str, Any]], app: Any,
            provider: list[str]) -> dict[str, Any]:
    model = (args.root / model_text).resolve()
    detector = load_detector(model, providers=provider, conf=app.ai.conf_threshold,
                             person_conf=app.ai.person_conf_threshold,
                             iou=app.ai.iou_threshold, input_size=app.ai.input_size)
    actual_provider = getattr(detector, "provider", "unknown")
    if args.gpu and actual_provider != "DmlExecutionProvider":
        raise RuntimeError(f"GPU benchmark requires DirectML, got {actual_provider}")
    cache_dir = args.root / "data" / "bench" / "cache" / model.stem
    started = time.monotonic()
    events = event_metrics(items, args.root, app, detector, model, cache_dir)
    return {"model": model_text, "sha256": hashlib.sha256(model.read_bytes()).hexdigest(),
            "actual_provider": actual_provider,
            "events": events, "speed": speed(items, args.root, detector, args.latency_frames),
            "vram_mb": gpu_memory_mb() if args.gpu else None,
            "seconds": round(time.monotonic() - started)}


def gpu_memory_mb() -> float | None:
    """This process's dedicated GPU memory (Windows performance counter), or None."""
    query = (f"(Get-Counter '\\GPU Process Memory(pid_{os.getpid()}_*)\\Dedicated Usage' "
             "-ErrorAction SilentlyContinue).CounterSamples | Measure-Object CookedValue -Sum "
             "| ForEach-Object { $_.Sum }")
    try:
        done = subprocess.run(["powershell", "-NoProfile", "-Command", query],
                              capture_output=True, text=True, timeout=30)
        return round(float(done.stdout.strip()) / 2**20, 1)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def quick_table(report: dict[str, Any]) -> str:
    lines = ["| Model | Recall | False Positives | Night Recall | p50 | p95 | FPS | RAM | VRAM |",
             "|---|---|---|---|---|---|---|---|---|"]
    for m in report["models"]:
        e, s = m["events"], m["speed"]
        vram = f"{m['vram_mb']} MB" if m.get("vram_mb") is not None else "-"
        lines.append(f"| {m['model']} | {e['recall']} | {e['false_positives']} | "
                     f"{e['night_recall']} | {s['p50_ms']} ms | {s['p95_ms']} ms | {s['fps']} | "
                     f"{s['peak_rss_mb']} MB | {vram} |")
    return "\n".join(lines) + "\n"


def markdown(report: dict[str, Any]) -> str:
    lines = [f"# GORGONA benchmark {report['at']}", "",
             f"Dataset {report['dataset']} ({report['items']} items), runtime "
             f"{report['provider']}, rules: live configuration, place memory off.", "",
             "| Model | Real kept | Losses | False kept | Baseline event recall | p50 ms | "
             "p95 ms | p99 ms | FPS | RSS MB |", "|---|---|---|---|---|---|---|---|---|---|"]
    for m in report["models"]:
        a, s = m["events"]["all"], m["speed"]
        lines.append(f"| {m['model']} | {a['real_kept']}/{a['real_reproduced']} | {a['losses']} "
                     f"| {a['false_kept']}/{a['false_labelled']} | "
                     f"{m['events']['baseline_event_recall']} | {s['p50_ms']} | {s['p95_ms']} | "
                     f"{s['p99_ms']} | {s['fps']} | {s['rss_mb']} |")
    lines += ["", "Night and per-camera cards are in report.json. Losses and false alarms are "
              "counted on labelled episodes, not per camera-hour of live video."]
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", action="append", required=True, help="ONNX file, repeatable")
    ap.add_argument("--dataset", default="regression@v1")
    ap.add_argument("--latency-frames", type=int, default=200)
    ap.add_argument("--quick", action="store_true",
                    help="screen models in minutes on quick@v1; the compact table only")
    ap.add_argument("--gpu", "--gpu-window", dest="gpu", action="store_true",
                    help="DirectML: only in an agreed window with live analysis on the CPU")
    ap.add_argument("--root", type=Path, default=LIVE)
    ap.add_argument("--one", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()
    from gorgona.core.priority import lower_priority

    lower_priority()
    full_speed()
    if args.quick:
        args.dataset = "quick@v1" if args.dataset == "regression@v1" else args.dataset
        args.latency_frames = min(args.latency_frames, 100)
    items = load_dataset(args.root, args.dataset)
    app = load_config(args.root / "config" / "gorgona.yaml", root=args.root)
    app.events.place_memory = False  # episodes judged independently of one another
    provider = ["directml", "cpu"] if args.gpu else ["cpu"]
    stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}"
    out = args.root / "data" / "bench" / stamp
    report: dict[str, Any] = {"at": stamp, "dataset": args.dataset, "items": len(items),
                              "provider": provider[0], "models": [], "failures": []}
    if args.one:  # a child: one model, its result as JSON on the last line of stdout
        entry = measure(args.model[0], args, items, app, provider)
        print("RESULT " + json.dumps(entry), flush=True)
        return 0
    for model_text in args.model:
        # Each model in a process of its own, so its peak memory is its own.
        command = [sys.executable, str(HERE), "--one", "--model", model_text,
                   "--dataset", args.dataset, "--latency-frames", str(args.latency_frames),
                   "--root", str(args.root)] + (["--gpu"] if args.gpu else [])
        done = subprocess.run(command, capture_output=True, text=True)
        lines = [line for line in done.stdout.splitlines() if line.startswith("RESULT ")]
        if done.returncode or not lines:
            report["failures"].append({"model": model_text, "returncode": done.returncode,
                                       "error": done.stderr.strip()[-300:]})
            print(f"{model_text}: failed ({done.returncode}) {done.stderr.strip()[-300:]}")
            continue
        entry = json.loads(lines[-1][len("RESULT "):])
        report["models"].append(entry)
        print(f"{model_text}: recall {entry['events']['recall']}, false positives "
              f"{entry['events']['false_positives']}, p50 {entry['speed']['p50_ms']} ms, "
              f"{entry['seconds']} s", flush=True)
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    text = quick_table(report) if args.quick else markdown(report)
    (out / "report.md").write_text(text, encoding="utf-8")
    print("\n" + text)
    print(f"report: {out}")
    return 1 if report["failures"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
