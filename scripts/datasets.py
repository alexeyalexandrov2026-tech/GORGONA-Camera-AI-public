"""Versioned, immutable evaluation datasets built from the labelled house episodes.

    runtime\\python.exe scripts\\datasets.py build [--version v1]
    runtime\\python.exe scripts\\datasets.py verify NAME@VERSION

A dataset version is a directory data/datasets/<name>@<version>/ holding manifest.json: every
item with its episode tile, event id, camera, day/night, label and label history, and the
SHA-256 of its clip, plus the SHA-256 of the whole item list. A version once written is never
changed: building an existing version is refused, and ``verify`` recomputes every clip hash so a
replaced or edited clip is found. Clips are copied into a content-addressed store,
data/datasets/blobs/<sha256>.mp4, shared by every set: retention deletes evidence from
data/events after days, and a frozen benchmark must not lose its clips with it. Evidence stays on
the PC (data/ is not in git).

Built from one labelling pass, one version holds these sets:
    episodes        every labelled person episode (P, N, S)
    regression      the same items, frozen: evaluated on, never trained on
    hard-negatives  N: what fooled the detector (leaves, shadows, the mailbox, car parts)
    night           items recorded in the dark
    camera-<id>     per camera, for camera-specific results
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any

LIVE = Path.home() / "AppData" / "Local" / "Programs" / "GORGONA"
PERSON_LABELS = ("P", "N", "S")
THREAT_CORRECTION_LABELS = frozenset(
    ("none", "low", "medium", "high", "critical", "benign", "threat", "withdrawn")
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_hash(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def store_blob(root: Path, clip: Path) -> tuple[str, str]:
    """Copy a clip into the content-addressed store once; its hash and store path."""
    digest = sha256_file(clip)
    blob = root / "data" / "datasets" / "blobs" / f"{digest}{clip.suffix}"
    if not blob.exists():
        blob.parent.mkdir(parents=True, exist_ok=True)
        temporary = blob.with_name(blob.name + ".tmp")
        shutil.copyfile(clip, temporary)
        temporary.replace(blob)
    return digest, blob.relative_to(root / "data" / "datasets").as_posix()


def load_items(root: Path) -> list[dict[str, Any]]:
    base = root / "data" / "examiner"
    episodes = json.loads((base / "sheets" / "episodes.json").read_text(encoding="utf-8"))
    labels = {int(k): v for k, v in
              json.loads((base / "labels_by_tile.json").read_text(encoding="utf-8")).items()}
    items: list[dict[str, Any]] = []
    db_path = (root / "data" / "gorgona.db").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(db_path, uri=True)) as db:
        for ep in episodes:
            label = labels.get(ep["n"])
            if label not in PERSON_LABELS:
                continue
            row = db.execute("SELECT clip_path FROM events WHERE event_id = ?",
                             (ep["event_id"],)).fetchone()
            clip = Path(row[0]) if row and row[0] else None
            if clip is None or not clip.is_file():
                continue  # evidence deleted by retention: cannot be frozen
            digest, blob = store_blob(root, clip)
            items.append({"tile": ep["n"], "event_id": ep["event_id"],
                          "camera_id": ep["camera_id"], "night": bool(ep["night"]),
                          "type": ep["type"], "label": label,
                          "label_history": [{"label": label, "source": "owner-agent review"}],
                          "clip": blob, "clip_sha256": digest,
                          "clip_bytes": clip.stat().st_size})
    return items


def subsets(items: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    sets = {"episodes": items, "regression": items,
            "hard-negatives": [i for i in items if i["label"] == "N"],
            "night": [i for i in items if i["night"]]}
    for camera in sorted({i["camera_id"] for i in items}):
        sets[f"camera-{camera}"] = [i for i in items if i["camera_id"] == camera]
    return sets


def build(root: Path, version: str) -> int:
    out = root / "data" / "datasets"
    items = load_items(root)
    written = []
    for name, members in subsets(items).items():
        target = out / f"{name}@{version}"
        if target.exists():
            print(f"refused: {target.name} exists (versions are immutable)", file=sys.stderr)
            return 2
        written.append((target, name, members))
    for target, name, members in written:
        target.mkdir(parents=True)
        manifest = {"name": name, "version": version,
                    "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "source": "data/examiner (labels_by_tile.json, episodes.json)",
                    "counts": {lab: sum(i["label"] == lab for i in members)
                               for lab in PERSON_LABELS},
                    "items_sha256": canonical_hash(members), "items": members}
        (target / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
        print(f"{target.name}: {len(members)} items {manifest['counts']}")
    return 0


def correction_items(root: Path) -> list[dict[str, Any]]:
    """Freeze only human-validated, locally available evidence; never infer missing labels."""
    # The existing examiner dataset commands remain stdlib-only.
    source_dir = str(Path(__file__).resolve().parent.parent / "src")
    if source_dir not in sys.path:
        sys.path.insert(0, source_dir)
    from gorgona.brain.evidence import MAX_SNAPSHOT_BYTES
    from gorgona.storage.decisions import VALIDATED_DATASET_QUERY

    db_path = (root / "data" / "gorgona.db").resolve().as_uri() + "?mode=ro"
    evidence_root = (root / "data" / "events").resolve()
    items: list[dict[str, Any]] = []
    with closing(sqlite3.connect(db_path, uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(VALIDATED_DATASET_QUERY).fetchall()
        # An owner's approval admits a record for evaluation, not a mismatched training label.
        # Check the whole set before writing any content-addressed evidence blobs.
        for row in rows:
            if row["kind"] == "event" and row["corrected_label"] == row["original_label"]:
                raise ValueError(
                    f"correction {row['correction_id']}: event label is unchanged; "
                    "curate note separately")
            if row["kind"] == "threat" and row["corrected_label"] not in THREAT_CORRECTION_LABELS:
                raise ValueError(
                    f"correction {row['correction_id']}: object label is not a threat label")
        for row in rows:
            source = row["snapshot_path"]
            if not source:
                raise ValueError(f"correction {row['correction_id']}: snapshot unavailable")
            snapshot = Path(source).resolve()
            if not snapshot.is_relative_to(evidence_root) or not snapshot.is_file():
                raise ValueError(f"correction {row['correction_id']}: local evidence unavailable")
            if not 0 < snapshot.stat().st_size <= MAX_SNAPSHOT_BYTES:
                raise ValueError(f"correction {row['correction_id']}: evidence size invalid")
            digest, blob = store_blob(root, snapshot)
            if sha256_file(root / "data" / "datasets" / blob) != digest:
                raise ValueError(f"correction {row['correction_id']}: frozen evidence changed")
            items.append({
                "tile": row["correction_id"], "correction_id": row["correction_id"],
                "decision_id": row["decision_id"], "event_id": row["event_id"],
                "camera_id": row["camera_id"], "kind": row["kind"],
                "original_label": row["original_label"],
                "label": row["corrected_label"], "note": row["note"],
                "original_confidence": row["raw_confidence"],
                "evidence_sha256": row["evidence_sha256"],
                "model_version": row["model_version"],
                "rules_version": row["rules_version"],
                "agent_version": row["agent_version"],
                "clip": blob, "clip_sha256": digest,
                "clip_bytes": snapshot.stat().st_size,
            })
    return items


def build_corrections(root: Path, version: str) -> int:
    """An immutable local candidate set, never fed into the active detector automatically."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,47}", version):
        print("refused: invalid dataset version", file=sys.stderr)
        return 2
    target = root / "data" / "datasets" / f"corrections@{version}"
    if target.exists():
        print(f"refused: {target.name} exists (versions are immutable)", file=sys.stderr)
        return 2
    try:
        items = correction_items(root)
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    if not items:
        print("refused: no validated corrections with local evidence", file=sys.stderr)
        return 1
    manifest = {"name": "corrections", "version": version,
                "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "source": "owner-validated ai_corrections",
                "items_sha256": canonical_hash(items), "items": items}
    target.mkdir(parents=True)
    (target / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    print(f"{target.name}: {len(items)} validated items")
    return 0


QUICK_PER_CELL = 2  # items per camera x label (P, N) x day/night in the quick set


def quick(root: Path, version: str, source: str) -> int:
    """A small fixed subset for screening models in minutes: every camera, day and night,
    real people and false alarms. Chosen by clip hash, so the same set every time."""
    target = root / "data" / "datasets" / f"quick@{version}"
    if target.exists():
        print(f"refused: {target.name} exists (versions are immutable)", file=sys.stderr)
        return 2
    items = json.loads((root / "data" / "datasets" / source / "manifest.json")
                       .read_text(encoding="utf-8"))["items"]
    chosen: list[dict[str, Any]] = []
    for camera in sorted({i["camera_id"] for i in items}):
        for label in ("P", "N"):
            for night in (False, True):
                cell = sorted((i for i in items if i["camera_id"] == camera
                               and i["label"] == label and i["night"] == night),
                              key=lambda i: i["clip_sha256"])
                chosen += cell[:QUICK_PER_CELL]
    target.mkdir(parents=True)
    manifest = {"name": "quick", "version": version,
                "created": time.strftime("%Y-%m-%dT%H:%M:%S"), "source": source,
                "counts": {lab: sum(i["label"] == lab for i in chosen) for lab in PERSON_LABELS},
                "night": sum(i["night"] for i in chosen),
                "items_sha256": canonical_hash(chosen), "items": chosen}
    (target / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    print(f"{target.name}: {len(chosen)} items {manifest['counts']}, night {manifest['night']}")
    return 0


def verify(root: Path, ref: str) -> int:
    manifest = json.loads((root / "data" / "datasets" / ref / "manifest.json")
                          .read_text(encoding="utf-8"))
    problems = []
    if canonical_hash(manifest["items"]) != manifest["items_sha256"]:
        problems.append("item list changed since the version was written")
    for item in manifest["items"]:
        clip = root / "data" / "datasets" / item["clip"]
        if not clip.is_file():
            problems.append(f"tile {item['tile']}: clip missing")
        elif sha256_file(clip) != item["clip_sha256"]:
            problems.append(f"tile {item['tile']}: clip bytes changed")
    for line in problems:
        print(line)
    print(f"{ref}: {len(manifest['items'])} items, {len(problems)} problems")
    return 1 if problems else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=("build", "verify", "quick", "build-corrections"))
    ap.add_argument("--source", default="regression@v1")
    ap.add_argument("ref", nargs="?", help="NAME@VERSION for verify")
    ap.add_argument("--version", default="v1")
    ap.add_argument("--root", type=Path, default=LIVE)
    args = ap.parse_args()
    if args.command == "build":
        return build(args.root, args.version)
    if args.command == "build-corrections":
        return build_corrections(args.root, args.version)
    if args.command == "quick":
        return quick(args.root, args.version, args.source)
    if not args.ref:
        ap.error("verify needs NAME@VERSION")
    return verify(args.root, args.ref)


if __name__ == "__main__":
    raise SystemExit(main())
