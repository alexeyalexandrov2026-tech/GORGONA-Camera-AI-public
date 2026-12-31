"""Score the person rules on labelled house episodes (docs/EXAMINER_RU.md).

    runtime\\python.exe scripts\\examiner.py [--limit N] [--crown]

Episodes come from scripts/examiner_sheets.py (data/examiner/sheets/episodes.json) and the labels
given tile by tile (data/examiner/labels_by_tile.json): P a real person on the property, S a real
person off it (across the street, over a neighbour's fence: scored apart, never blocking), N no
person, V a real vehicle, A an animal, ? unclear (left out). Every person episode's clip is
replayed through the live stages (scripts/replay_person_events.py): the raw rules and the rules
as configured now.

An episode the raw rules do not reproduce is counted apart; an unreproduced real person blocks
promotion because zero losses has not been established for that person. Of the rest:
  - a real person the current rules drop is a LOSS (must stay 0);
  - a false one they keep is a FALSE ALARM (as few as possible).

The scorecard goes to data/examiner/runs/<time>.json; --crown promotes only a complete eligible
run (and requires fewer false alarms on the same set when replacing a champion). Partial
checkpoints preserve finished episodes for inspection, not automatic resumption. This is an
offline person-presence proxy, including for loitering clips, not loitering or live recall
validation. CPU only, below-normal priority, read-only on the store.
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
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from examiner_cache import cache_path, fingerprint, load, record, replay_record, save  # noqa: E402
from replay_person_events import replay  # noqa: E402

from gorgona.ai.detector import YoloOnnxDetector  # noqa: E402
from gorgona.config.loader import load_config  # noqa: E402
from gorgona.pipeline.places import PlaceMemory  # noqa: E402

LIVE = Path.home() / "AppData" / "Local" / "Programs" / "GORGONA"
PERSON_TYPES = ("person_detected", "loitering")


def provider_outcome(db: sqlite3.Connection, event_id: str) -> str | None:
    """Historical provider state, independent of this offline replay and receipt on a phone."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                      "AND name='alert_deliveries'").fetchone():
        return None
    states = {r[0] for r in db.execute(
        "SELECT state FROM alert_deliveries WHERE event_id=?", (event_id,))}
    if "provider_accepted" in states:
        return "accepted"
    if states & {"queued", "sending"}:
        return "pending"
    if states and states <= {"failed", "quarantined"}:
        return "failed"
    return None


def score(results: list[dict[str, Any]]) -> dict[str, Any]:
    """The scorecard: overall, by day/night and by camera."""
    def card(rows: list[dict[str, Any]]) -> dict[str, Any]:
        total = len(rows)
        exclusions: dict[str, int] = {}
        measured = []
        for row in rows:
            reason = ("unmeasured_part" if row.get("part") else
                      "missing" if row.get("missing") else
                      "empty_clip" if row.get("frames", 1) <= 0 else None)
            if reason:
                exclusions[reason] = exclusions.get(reason, 0) + 1
            else:
                measured.append(row)
        rows = measured
        positives = [r for r in rows if r["label"] == "P"]
        real = [r for r in positives if r["raw"]]
        false = [r for r in rows if r["label"] == "N"]
        kept_real = sum(r["now"] for r in real)
        kept_false = sum(r["now"] for r in false)
        street = [r for r in rows if r["label"] == "S" and r["raw"]]
        return {
            # People off the property (across the street, over a neighbour's fence): counted
            # apart. Losing one is reported but does not block a champion.
            "street_labelled": sum(r["label"] == "S" for r in rows),
            "street_reproduced": len(street), "street_kept": sum(r["now"] for r in street),
            "real_labelled": sum(r["label"] == "P" for r in rows),
            "real_not_reproduced": sum(r["label"] == "P" and not r["raw"] for r in rows),
            "real_reproduced": len(real), "real_kept": kept_real,
            "losses": len(real) - kept_real,
            "planned": total, "measured": len(rows),
            "excluded": total - len(rows), "exclusion_reasons": exclusions,
            "recall": round(kept_real / len(real), 3) if real else None,  # legacy denominator
            "conditional_recall": round(kept_real / len(real), 3) if real else None,
            "labelled_recall": (round(sum(r["now"] for r in positives) / len(positives), 3)
                                if positives else None),
            "detector_person_frames": sum(r.get("detector_person_frames") or 0 for r in rows),
            "inferred_frames": sum(r.get("inferred_frames") or 0 for r in rows),
            "frame_counts_missing": sum(r.get("inferred_frames") is None or
                                        r.get("detector_person_frames") is None for r in rows),
            "replayed_events": sum(bool(r["now"]) for r in rows),
            "recorded_provider": {
                outcome: sum((r.get("recorded_provider") or "unknown") == outcome for r in rows)
                for outcome in ("accepted", "pending", "failed", "unknown")
            },
            "alert_delivery_measured": False,
            "false_labelled": len(false),
            "false_reproduced": sum(r["raw"] for r in false), "false_kept": kept_false,
            "false_rate": round(kept_false / len(false), 3) if false else None,
            "not_reproduced": sum(1 for r in rows if not r["raw"]),
        }

    out = {"all": card(results),
           "day": card([r for r in results if not r["night"]]),
           "night": card([r for r in results if r["night"]])}
    out["cameras"] = {cam: card([r for r in results if r["camera_id"] == cam])
                      for cam in sorted({r["camera_id"] for r in results})}
    return out


def promotion_blockers(run: dict[str, Any], champion: dict[str, Any] | None) -> list[str]:
    """A score is diagnostic until the complete labelled set supports promotion."""
    rows = run["results"]
    card = score(rows)["all"]  # do not trust a saved aggregate
    reasons = []
    if (not rows or run.get("limited", True)
            or run.get("expected_episodes") != len(rows) or run.get("episodes") != len(rows)):
        reasons.append("run is empty, limited, or incomplete")
    if card["excluded"]:
        reasons.append("evidence is missing")
    if not card["real_reproduced"] or not card["false_labelled"]:
        reasons.append("both real people and false examples are required")
    if card["losses"] or card["real_not_reproduced"]:
        reasons.append("a labelled person was lost or not reproduced")

    def identity(items: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
        keys = ("event_id", "n", "label", "camera_id", "night", "type", "raw", "clip_sha256")
        return sorted(tuple(r.get(key) for key in keys) for r in items)

    if len({r["event_id"] for r in rows}) != len(rows):
        reasons.append("duplicate episodes")
    if champion is not None:
        previous = champion["results"]
        if promotion_blockers(champion, None):
            reasons.append("previous champion lacks complete eligible evidence")
        if identity(rows) != identity(previous):
            reasons.append("dataset or reproduced baseline differs from champion")
        if card["false_kept"] >= score(previous)["all"]["false_kept"]:
            reasons.append("false alarms did not decrease")
    return reasons


def apply_overrides(app: Any, pairs: list[str]) -> dict[str, Any]:
    """``section.key=value`` settings for a rule variant, e.g. events.person_strong_confidence=0.6.

    Values are read as JSON when they parse (numbers, true/false, null), else taken as text; the
    section's own validation applies, so an impossible value fails here, not halfway through.
    """
    applied: dict[str, Any] = {}
    for pair in pairs:
        name, sep, raw = pair.partition("=")
        section, dot, key = name.partition(".")
        if not sep or not dot or not hasattr(app, section):
            raise SystemExit(f"--set wants section.key=value, got {pair!r}")
        try:
            value: Any = json.loads(raw)
        except ValueError:
            value = raw
        model = getattr(app, section)
        if key not in type(model).model_fields:
            raise SystemExit(f"--set: {section} has no setting {key!r}")
        setattr(app, section, type(model).model_validate({**model.model_dump(), key: value}))
        applied[name] = value
    return applied


def full_speed() -> None:
    """Keep the below-normal priority, but opt this process out of Windows' efficiency mode.

    A hidden, low-priority process started outside the session is put on the efficiency cores
    at low clocks (EcoQoS): on 25 September the examiner ran fifteen times slower that way with
    two thirds of the CPU idle. The priority already keeps it behind the live service; this only
    stops the clock-down, and for this process alone.
    """
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes

    class Throttling(ctypes.Structure):
        _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG),
                    ("StateMask", wintypes.ULONG)]

    execution_speed = 0x1  # PROCESS_POWER_THROTTLING_EXECUTION_SPEED; state 0 = never throttle
    state = Throttling(1, execution_speed, 0)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                               wintypes.DWORD]
    kernel32.SetProcessInformation.restype = wintypes.BOOL
    process_power_throttling = 4  # PROCESS_INFORMATION_CLASS.ProcessPowerThrottling
    if not kernel32.SetProcessInformation(kernel32.GetCurrentProcess(), process_power_throttling,
                                          ctypes.byref(state), ctypes.sizeof(state)):
        print(f"efficiency mode stays on (error {ctypes.get_last_error()})", flush=True)


def write_json(path: Path, value: dict[str, Any]) -> None:
    """Replace reports only after a complete write, including progress checkpoints."""
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps(value, indent=1), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=LIVE)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--crown", action="store_true", help="make this run the champion")
    ap.add_argument("--set", action="append", default=[], metavar="SECTION.KEY=VALUE",
                    help="a rule variant to score, e.g. events.person_strong_confidence=0.6")
    ap.add_argument("--no-cache", action="store_true",
                    help="replay every clip from scratch instead of from its record")
    args = ap.parse_args()
    if args.limit < 0:
        ap.error("--limit must be nonnegative")
    base = args.root / "data" / "examiner"
    episodes = json.loads((base / "sheets" / "episodes.json").read_text(encoding="utf-8"))
    labels = {int(k): v for k, v in
              json.loads((base / "labels_by_tile.json").read_text(encoding="utf-8")).items()}
    chosen = [e for e in episodes
              if e["type"] in PERSON_TYPES and labels.get(e["n"]) in ("P", "N", "S")]
    expected = len(chosen)
    if args.limit:
        chosen = chosen[:args.limit]


    from gorgona.core.priority import lower_priority

    lower_priority()
    full_speed()
    app = load_config(args.root / "config" / "gorgona.yaml", root=args.root)
    overrides = apply_overrides(app, args.set)
    detector = YoloOnnxDetector(args.root / app.ai.model_path, providers=["cpu"],
                                conf=app.ai.conf_threshold,
                                person_conf=app.ai.person_conf_threshold, iou=app.ai.iou_threshold,
                                input_size=app.ai.input_size)
    cache_base = (None if args.no_cache else
                  fingerprint(app, args.root / app.ai.model_path, detector))
    cams = {c.id: c for c in app.cameras}
    # One still-place memory per camera, carried from episode to episode in time order (the
    # episodes are sorted by camera, then time): it learns only from what came before.
    memories: dict[str, PlaceMemory] = {}
    results: list[dict[str, Any]] = []
    started = time.monotonic()
    stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}"
    runs = base / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    progress = runs / f"{stamp}.partial.json"
    with closing(sqlite3.connect((args.root / "data" / "gorgona.db").resolve().as_uri()
                                 + "?mode=ro", uri=True)) as db:
        for i, ep in enumerate(chosen, 1):
            row = db.execute("SELECT clip_path, object_class FROM events WHERE event_id = ?",
                             (ep["event_id"],)).fetchone()
            clip = Path(row[0]) if row and row[0] else None
            entry = {"n": ep["n"], "event_id": ep["event_id"], "camera_id": ep["camera_id"],
                     "night": ep["night"], "label": labels[ep["n"]], "type": ep["type"]}
            if clip is None or not clip.is_file() or ep["camera_id"] not in cams:
                entry.update(raw=False, now=False, missing=True)
            elif row and row[1] in ("hand", "face"):
                # The body detector cannot measure part recognition. Never impute a verdict.
                entry.update(raw=False, now=False, part=row[1], missing=True)
            else:
                with clip.open("rb") as source:
                    digest = hashlib.file_digest(source, "sha256").hexdigest()
                entry["clip_sha256"] = digest
                places = (memories.setdefault(ep["camera_id"], PlaceMemory())
                          if app.events.place_memory else None)
                if cache_base is None:
                    replayed = replay(clip, cams[ep["camera_id"]], app, detector,
                                      places, ep.get("started_wall_ms", 0))
                else:
                    want = {**cache_base, "clip_sha256": digest}
                    stored = cache_path(base, ep["event_id"])
                    rec = load(stored, want)
                    if rec is None:
                        rec = record(clip, app, detector, want)
                        save(stored, rec)
                    replayed, added = replay_record(rec, clip, cams[ep["camera_id"]], app, detector,
                                                    places=places,
                                                    start_ms=ep.get("started_wall_ms", 0))
                    if added:
                        save(stored, rec)
                entry["recorded_provider"] = provider_outcome(db, ep["event_id"])
                entry.update(raw=bool(replayed["old"]), now=bool(replayed["new"]),
                             frames=replayed["frames"],
                             detector_person_frames=replayed.get("detector_person_frames"),
                             inferred_frames=replayed.get("inferred_frames"))
                if replayed["frames"] <= 0:
                    entry["missing"] = True
            results.append(entry)
            write_json(progress, {"complete": False, "expected_episodes": expected,
                                  "episodes": len(results), "results": results})
            print(f"{i}/{len(chosen)} in {time.monotonic() - started:.0f} s", flush=True)

    card = score(results)
    run = {"at": stamp, "overrides": overrides, "cached": not args.no_cache,
           "rules": {"person_proof": True,
                     "live_person_proof": app.events.person_proof,
                     "person_strong_confidence": app.events.person_strong_confidence,
                     "conf_threshold": app.ai.conf_threshold,
                     "person_conf_threshold": app.ai.person_conf_threshold},
           "episodes": len(results), "expected_episodes": expected, "limited": bool(args.limit),
           "score": card, "results": results}
    champion = base / "champion.json"
    previous = json.loads(champion.read_text(encoding="utf-8")) if champion.exists() else None
    blockers = promotion_blockers(run, previous)
    run["promotion_blockers"] = blockers
    write_json(runs / f"{stamp}.json", run)
    progress.unlink(missing_ok=True)

    def line(name: str, c: dict[str, Any]) -> str:
        return (f"{name:10} real {c['real_kept']}/{c['real_reproduced']} (losses {c['losses']})  "
                f"false kept {c['false_kept']}/{c['false_labelled']} labelled  "
                f"real not reproduced {c['real_not_reproduced']}  "
                f"street {c['street_kept']}/{c['street_reproduced']}  "
                f"not reproduced {c['not_reproduced']}")

    elapsed = time.monotonic() - started
    print(f"\nexaminer: {len(results)} labelled person episodes, {elapsed:.0f} s")
    for name in ("all", "day", "night"):
        print(line(name, card[name]))
    total = card["all"]
    print(f"Replay: {total['inferred_frames']} inferred frames, "
          f"{total['detector_person_frames']} frames with people, "
          f"{total['frame_counts_missing']} episodes missing counts, "
          f"{total['replayed_events']} events")
    print(f"Historical provider outcomes: {total['recorded_provider']}. "
          "Device delivery was not measured.")
    for cam, c in card["cameras"].items():
        print(line("  " + cam, c))
    lost = [r["n"] for r in results if r["label"] == "P" and r["raw"] and not r["now"]]
    kept = [r["n"] for r in results if r["label"] == "N" and r["now"]]
    street_lost = [r["n"] for r in results if r["label"] == "S" and r["raw"] and not r["now"]]
    print(f"lost real people (tiles): {lost}")
    print(f"street people not reported (tiles, not blocking): {street_lost}")
    print(f"false ones still kept (tiles): {kept}")
    if previous is not None:
        best = score(previous["results"])["all"]
        now = card["all"]
        print(f"vs champion: losses {best['losses']} -> {now['losses']}, "
              f"false kept {best['false_kept']} -> {now['false_kept']}")
    if args.crown:
        if blockers:
            print("not crowned: " + "; ".join(blockers))
            return 2
        write_json(champion, run)
        print("crowned as champion")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
