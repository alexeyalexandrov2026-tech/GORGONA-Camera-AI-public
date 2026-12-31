"""Fit an offline cat-exemplar candidate from owner-validated corrections.

This is a small-data experiment, never an active detector or a model promotion.
Images are read into memory from the verified Drive archive; only the fitted
model and provenance manifest are retained locally.

--control points to a frozen, independently labelled holdout directory.
manifest.json contains items and items_sha256 (canonical compact sorted JSON of items).
Each item needs event_id, label (cat or person), image (relative path), sha256,
frame_size [width,height] and bbox [left,top,right,bottom] in that coordinate system.
At least two distinct examples per class are required even for this offline experiment.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import urllib.request
from pathlib import Path

import cv2
import numpy as np

HOG = cv2.HOGDescriptor((64, 64), (16, 16), (8, 8), (8, 8), 9)


def features(image: bytes, box_json: str, frame_size: list[int] | None = None) -> np.ndarray:
    frame = cv2.imdecode(np.frombuffer(image, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    if frame is None:
        raise ValueError("invalid evidence image")
    x1, y1, x2, y2 = [float(v) for v in json.loads(box_json)]
    height, width = frame.shape
    if frame_size is not None:
        sx, sy = width / frame_size[0], height / frame_size[1]
        x1, y1, x2, y2 = x1 * sx, y1 * sy, x2 * sx, y2 * sy
    x1, x2 = max(0, int(x1)), min(width, int(x2 + 1))
    y1, y2 = max(0, int(y1)), min(height, int(y2 + 1))
    if x2 - x1 < 8 or y2 - y1 < 8:
        raise ValueError("object box too small")
    crop = cv2.resize(frame[y1:y2, x1:x2], (64, 64), interpolation=cv2.INTER_AREA)
    vector = HOG.compute(crop).reshape(-1).astype(np.float32)
    return vector / max(float(np.linalg.norm(vector)), 1e-8)


def read_token(root: Path) -> str:
    for line in (root / "config" / ".env").read_text(encoding="utf-8-sig").splitlines():
        if line.startswith("GORGONA_DASHBOARD_TOKEN="):
            token = line.partition("=")[2].strip().strip('"').strip("'")
            if token:
                return token
    raise ValueError("dashboard token unavailable")


def verified_archive_image(root: Path, event_id: str, path: str, token: str) -> bytes:
    relative = Path(path).resolve().relative_to((root / "data" / "events").resolve())
    with sqlite3.connect(f"file:{(root / 'data' / 'drive_archive.sqlite3').as_posix()}?mode=ro",
                         uri=True) as db:
        receipt = db.execute("SELECT size, md5 FROM receipts WHERE path = ?",
                             (relative.as_posix(),)).fetchone()
    if receipt is None:
        raise ValueError(f"archive receipt missing for {event_id}")
    request = urllib.request.Request(
        f"http://127.0.0.1:8765/api/events/{event_id}/evidence/snapshot",
        headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=15) as response:
        data = response.read(1_048_577)
    if len(data) != receipt[0] or hashlib.md5(data).hexdigest() != receipt[1]:
        raise ValueError(f"archive evidence mismatch for {event_id}")
    return data


def validated_cat_rows(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return db.execute("""
        SELECT DISTINCT d.event_id, e.bbox, e.snapshot_path, e.metadata
        FROM ai_corrections c
        JOIN ai_decisions d ON d.decision_id = c.decision_id
        JOIN events e ON e.event_id = d.event_id
        JOIN ai_correction_reviews r ON r.review_id = (
            SELECT rr.review_id FROM ai_correction_reviews rr
            WHERE rr.correction_id = c.correction_id
            ORDER BY rr.rowid DESC LIMIT 1)
        WHERE d.kind = 'event' AND d.label = 'person'
          AND c.corrected_label = 'cat' AND r.status = 'validated'
        ORDER BY d.event_id
    """).fetchall()


def fit_one_class(vectors: list[np.ndarray]) -> cv2.ml_SVM:
    samples = np.vstack(vectors).astype(np.float32)
    model = cv2.ml.SVM_create()
    model.setType(cv2.ml.SVM_ONE_CLASS)
    model.setKernel(cv2.ml.SVM_RBF)
    model.setGamma(0.0005)
    model.setNu(0.1)
    if not model.train(samples, cv2.ml.ROW_SAMPLE, np.ones(len(samples), np.int32)):
        raise RuntimeError("SVM training failed")
    return model


def load_control(directory: Path, train_ids: set[str], train_hashes: set[str]
                 ) -> tuple[list[tuple[str, np.ndarray]], str]:
    """Verify the whole holdout before fitting. Never skip a missing or unusable item."""
    directory = directory.resolve(strict=True)
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    items = manifest["items"]
    material = json.dumps(items, sort_keys=True, separators=(",", ":")).encode()
    digest = hashlib.sha256(material).hexdigest()
    if digest != manifest["items_sha256"]:
        raise ValueError("control manifest hash mismatch")
    ids, hashes = set(train_ids), set(train_hashes)
    counts = {"person": 0, "cat": 0}
    samples = []
    for item in items:
        label, event_id = item["label"], item["event_id"]
        if label not in counts or not event_id:
            raise ValueError("invalid control label or event identity")
        path = (directory / item["image"]).resolve(strict=True)
        path.relative_to(directory)
        data = path.read_bytes()
        sha256 = hashlib.sha256(data).hexdigest()
        if sha256 != item["sha256"]:
            raise ValueError("control image hash mismatch")
        if event_id in ids or sha256 in hashes:
            raise ValueError("duplicate control or training overlap")
        ids.add(event_id)
        hashes.add(sha256)
        samples.append((label, features(data, json.dumps(item["bbox"]), item["frame_size"])))
        counts[label] += 1
    if min(counts.values()) < 2:
        raise ValueError("control minimum is two independent samples per class")
    return samples, digest


def main() -> int:
    parser = argparse.ArgumentParser()
    local = os.environ.get("LOCALAPPDATA")
    parser.add_argument("--installed-root", type=Path, required=not local,
                        default=Path(local) / "Programs" / "GORGONA" if local else None)
    parser.add_argument("--control", type=Path, required=True, help="frozen cat/person holdout")
    parser.add_argument("--output", type=Path, required=True,
                        help="new, immutable candidate directory")
    args = parser.parse_args()
    root = args.installed_root.resolve()
    target = args.output.resolve()
    if target.exists():
        raise FileExistsError(f"candidate already exists: {target}")
    with sqlite3.connect(f"file:{(root / 'data' / 'gorgona.db').as_posix()}?mode=ro",
                         uri=True) as db:
        db.row_factory = sqlite3.Row
        rows = validated_cat_rows(db)
    if len(rows) < 2:
        raise ValueError("fewer than two independently validated cat events")
    token = read_token(root)
    vectors, sources = [], []
    for row in rows:
        data = verified_archive_image(root, row["event_id"], row["snapshot_path"], token)
        size = json.loads(row["metadata"] or "{}").get("frame_size")
        if not size:
            raise ValueError("missing coordinates for training evidence")
        vectors.append(features(data, row["bbox"], size))
        sources.append({"event_id": row["event_id"], "sha256": hashlib.sha256(data).hexdigest()})
    train_hashes = {item["sha256"] for item in sources}
    if len(train_hashes) != len(sources):
        raise ValueError("duplicate training image")
    holdout, control_hash = load_control(args.control, {s["event_id"] for s in sources},
                                         train_hashes)
    model = fit_one_class(vectors)
    outputs = [int(model.predict(v.reshape(1, -1))[1][0, 0]) for v in vectors]
    if outputs != [1] * len(vectors):
        raise RuntimeError("candidate rejects its own training examples")
    person_total = person_as_cat = cat_total = cat_detected = 0
    for label, vector in holdout:
        predicted_cat = int(model.predict(vector.reshape(1, -1))[1][0, 0] == 1)
        if label == "person":
            person_total += 1
            person_as_cat += predicted_cat
        else:
            cat_total += 1
            cat_detected += predicted_cat
    target.mkdir(parents=True)
    model.save(str(target / "model.xml"))
    restored = cv2.ml.SVM_load(str(target / "model.xml"))
    if [int(restored.predict(v.reshape(1, -1))[1][0, 0]) for v in vectors] != outputs:
        raise RuntimeError("saved model did not reproduce training predictions")
    manifest = {"status": "EXPERIMENTAL_ONLY", "active": False,
                "independent_cat_events": len(sources), "training_sources": sources,
                "self_predictions": outputs,
                "frozen_person_evaluation": {"total": person_total,
                                             "false_cat": person_as_cat},
                "control_items_sha256": control_hash,
                "frozen_cat_evaluation": {"total": cat_total, "detected": cat_detected},
                "limitation": "Experimental sample size only. Promotion requires separate review."}
    (target / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(json.dumps({"candidate": str(target), "cat_events": len(sources),
                      "self_predictions": outputs, "person_evaluation":
                      manifest["frozen_person_evaluation"], "status": manifest["status"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
