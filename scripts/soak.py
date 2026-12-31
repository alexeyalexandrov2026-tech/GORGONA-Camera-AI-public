"""Endurance / leak-detection harness.

Polls a running GORGONA instance and records resource usage over time, then reports whether memory,
threads or handles are trending upward (the signature of a leak during 24/7 operation).

    runtime\\python.exe scripts\\soak.py --minutes 30
    runtime\\python.exe scripts\\soak.py --minutes 1440 --interval 60     # unattended 24h run

Writes a CSV next to the data dir and prints a verdict. Designed to be run unattended: it never
raises on a transient poll failure, it just records the gap.
"""

from __future__ import annotations

import argparse
import csv
import itertools
import math
import statistics
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))


def poll(url: str, timeout: float = 8.0,
         session: requests.Session | None = None) -> dict[str, float] | None:
    client = session if session is not None else requests.Session()
    client.trust_env = False
    try:
        sys_response = client.get(f"{url}/api/system", timeout=timeout)
        status_response = client.get(f"{url}/api/status", timeout=timeout)
        sys_response.raise_for_status()
        status_response.raise_for_status()
        sysd = sys_response.json()
        std = status_response.json()
    except (requests.RequestException, ValueError):
        return None
    if not isinstance(sysd, dict) or not isinstance(std, dict):
        return None
    host = sysd.get("host", {})
    gpu = sysd.get("gpu", {})
    counters = sysd.get("metrics", {}).get("counters", {})
    cams = std.get("cameras", [])
    if not isinstance(host, dict) or not isinstance(gpu, dict) or not isinstance(counters, dict):
        return None
    if not isinstance(cams, list) or not cams or any(not isinstance(c, dict) for c in cams):
        return None
    if any(c.get("state") != "streaming" for c in cams):
        # The sample still describes the degraded service; do not turn missing cameras into 0 FPS.
        active = sum(c.get("state") == "streaming" for c in cams)
    else:
        active = len(cams)
    return {
        "uptime_s": float(std.get("uptime_s", 0)),
        "rss_mb": float(host.get("proc_rss_mb", 0)),
        "threads": float(host.get("threads", 0)),
        "cpu_pct": float(host.get("cpu_pct", 0)),
        "ram_pct": float(host.get("ram_pct", 0)),
        "disk_free_gb": float(host.get("disk_free_gb", 0)),
        "gpu_mem_mb": float(gpu.get("mem_used_mb", 0)),
        "gpu_util": float(gpu.get("util_pct", 0)),
        "frames_total": float(counters.get("frames_received_total", 0)),
        "events_total": float(counters.get("events_total", 0)),
        "reconnects": float(counters.get("reconnect_total", 0)),
        "decode_errors": float(counters.get("decode_errors_total", 0)),
        "camera_count": float(len(cams)),
        "active_cameras": float(active),
        "capture_fps": sum(float(c.get("capture_fps", 0)) for c in cams),
        "inference_fps": sum(float(c.get("inference_fps", 0)) for c in cams),
        "min_capture_fps": min(float(c.get("capture_fps", 0)) for c in cams),
        "max_frame_age_s": max(float(c.get("last_frame_age", math.inf)) for c in cams),
        **{f"frames:{c['camera_id']}": float(c.get("frames", -1))
           for c in cams if c.get("camera_id")},
        **{f"reconnects:{c['camera_id']}": float(c.get("reconnects", 0))
           for c in cams if c.get("camera_id")},
    }


def slope_per_hour(times: list[float], values: list[float]) -> float:
    """Least-squares slope in units/hour; 0 when there is not enough signal."""
    if len(times) < 3:
        return 0.0
    mt, mv = statistics.fmean(times), statistics.fmean(values)
    denom = sum((t - mt) ** 2 for t in times)
    if denom == 0:
        return 0.0
    slope_per_s = sum((t - mt) * (v - mv) for t, v in zip(times, values, strict=False)) / denom
    return slope_per_s * 3600.0


def verdict(rows: list[dict[str, float]], misses: int,
            rss_slope: float, thr_slope: float, gpu_slope: float) -> str:
    """A healthy endpoint must also keep its camera streams and decoder continuous."""
    if len(rows) < 3:
        return "INCOMPLETE — fewer than three samples"
    frames = [key for key in rows[0] if key.startswith("frames:")]
    if misses or not frames or any(
            r["active_cameras"] != r["camera_count"] or len(frames) != r["camera_count"]
            or r.keys() != rows[0].keys() or any(r[k] < 0 for k in frames)
            for r in rows):
        return "INCOMPLETE — camera or API unavailable"
    counters = ["reconnects", "decode_errors",
                *(k for k in rows[0] if k.startswith("reconnects:"))]
    for row in rows:
        if (not all(math.isfinite(value) for value in row.values())
                or row.get("min_capture_fps", 0) <= 0
                or not 0 <= row.get("max_frame_age_s", math.inf) <= 5):
            return "UNSTABLE — capture stalled or frame is stale"
    for prev, cur in itertools.pairwise(rows):
        if any(cur[k] != prev[k] for k in counters):
            return "UNSTABLE — camera or decoder counters changed"
        if cur.get("uptime_s", 0) <= prev.get("uptime_s", 0) or any(
                cur[key] <= prev[key] for key in frames):
            return "UNSTABLE — stream stopped or restarted"
    if rss_slope > 40.0 or thr_slope > 2.0 or gpu_slope > 50.0:
        return "POSSIBLE LEAK — investigate"
    return "STABLE (no significant upward trend)"


def main() -> int:
    ap = argparse.ArgumentParser(description="GORGONA soak test")
    ap.add_argument("--minutes", type=float, default=30.0)
    ap.add_argument("--interval", type=float, default=10.0)
    ap.add_argument("--url", default="http://127.0.0.1:8765")
    ap.add_argument("--out", default=str(ROOT / "data" / "soak"))
    args = ap.parse_args()

    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    csv_path = outdir / f"soak_{int(time.time())}.csv"

    session = requests.Session()
    session.trust_env = False
    try:
        login = session.get(f"{args.url}/api/session", timeout=8)
        login.raise_for_status()
        if login.json().get("owner") is not True:
            print("ERROR: this session is not authorized to inspect GORGONA.")
            return 2
    except (requests.RequestException, ValueError):
        print(f"ERROR: no authorized GORGONA session at {args.url}.")
        return 2
    first = poll(args.url, session=session)
    if first is None:
        print(f"ERROR: no running GORGONA at {args.url} — start it first.")
        return 2

    deadline = time.monotonic() + args.minutes * 60
    rows: list[dict[str, float]] = []
    t0 = time.monotonic()
    misses = 0
    print(f"soaking {args.minutes:.0f} min, sampling every {args.interval:.0f}s -> {csv_path}")

    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["t_s", *first.keys()])
        writer.writeheader()
        while time.monotonic() < deadline:
            sample = poll(args.url, session=session)
            if sample is None or sample.keys() != first.keys():
                misses += 1
            else:
                row = {"t_s": round(time.monotonic() - t0, 1), **sample}
                rows.append(row)
                writer.writerow(row)
                fh.flush()
                if len(rows) % 6 == 1:
                    print(
                        f"  t={row['t_s']:7.0f}s rss={row['rss_mb']:6.0f}MB "
                        f"thr={row['threads']:4.0f} fps={row['capture_fps']:5.1f} "
                        f"ev={row['events_total']:4.0f} rec={row['reconnects']:3.0f} "
                        f"gpu={row['gpu_mem_mb']:5.0f}MB", flush=True)
            time.sleep(args.interval)

    if len(rows) < 3:
        print("not enough samples for a verdict")
        return 1

    elapsed_s = time.monotonic() - t0
    ts = [r["t_s"] for r in rows]
    rss_slope = slope_per_hour(ts, [r["rss_mb"] for r in rows])
    thr_slope = slope_per_hour(ts, [r["threads"] for r in rows])
    gpu_slope = slope_per_hour(ts, [r["gpu_mem_mb"] for r in rows])

    print("\n================ SOAK SUMMARY ================")
    print(f"duration        : {elapsed_s/60:.1f} min ({len(rows)} samples, {misses} failed polls)")
    print(f"RSS             : {rows[0]['rss_mb']:.0f} -> {rows[-1]['rss_mb']:.0f} MB "
          f"(trend {rss_slope:+.1f} MB/h)")
    print(f"threads         : {rows[0]['threads']:.0f} -> {rows[-1]['threads']:.0f} "
          f"(trend {thr_slope:+.1f}/h)")
    print(f"GPU memory      : {rows[0]['gpu_mem_mb']:.0f} -> {rows[-1]['gpu_mem_mb']:.0f} MB "
          f"(trend {gpu_slope:+.1f} MB/h)")
    print(f"frames          : {rows[-1]['frames_total']:.0f}")
    print(f"events          : {rows[-1]['events_total']:.0f}")
    print(f"reconnects      : {rows[-1]['reconnects']:.0f}")
    print(f"new reconnects  : {rows[-1]['reconnects'] - rows[0]['reconnects']:.0f}")
    print(f"decode errors   : {rows[-1]['decode_errors']:.0f}")
    print(f"new decode errors: {rows[-1]['decode_errors'] - rows[0]['decode_errors']:.0f}")
    print(f"disk free       : {rows[-1]['disk_free_gb']:.1f} GB")
    print(f"cameras         : {min(r['active_cameras'] for r in rows):.0f}/"
          f"{max(r['camera_count'] for r in rows):.0f} minimum active")
    print(f"capture FPS sum : {statistics.fmean(r['capture_fps'] for r in rows):.1f}")
    print(f"inference FPS sum: {statistics.fmean(r['inference_fps'] for r in rows):.1f}")
    print(f"csv             : {csv_path}")

    result = verdict(rows, misses, rss_slope, thr_slope, gpu_slope)
    print(f"\nVERDICT: {result}")
    return 0 if result.startswith("STABLE") else 1


if __name__ == "__main__":
    raise SystemExit(main())
