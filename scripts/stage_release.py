"""Stage only committed source and a separately reviewed, digest-pinned Windows inventory."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from zipfile import ZipFile

if __package__:
    from .sbom import models
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from sbom import models

REQUIRED = {
    "runtime/python.exe", "runtime/pythonw.exe", "models/registry.json",
    "models/yolo11s.onnx", "models/yolo11s_b5.onnx", "models/yolov8n.onnx",
    "models/face_detection_yunet_2023mar.onnx", "models/palm_detection_mediapipe_2023feb.onnx",
    "third_party/ffmpeg/bin/ffmpeg.exe", "third_party/ffmpeg/bin/ffprobe.exe",
    "third_party/ffmpeg/LICENSE.txt", "third_party/ffmpeg/PROVENANCE.md",
    "third_party/ffmpeg/source/FFmpeg.tar.gz", "third_party/ffmpeg/source/recipes.tar.gz",
    "third_party/ffmpeg/source/sources.json", "third_party/human_models/README.md",
    "third_party/human_models/YuNet-LICENSE.txt", "third_party/human_models/Palm-LICENSE.txt",
    "desktop/GORGONA Desktop.exe",
    "desktop/resources/app.asar", "desktop/LICENSE", "desktop/LICENSES.chromium.html",
}
SOURCE = {
    "scripts/run_service.py", "scripts/run_console.py", "scripts/configure_firewall.ps1",
    "scripts/configure_remote.ps1", "scripts/firewall_rules.ps1", "docs/QUICKSTART.md",
    "config/gorgona.demo.yaml", "config/gorgona.distribution.yaml",
    "requirements.txt", "requirements-runtime.lock", "pyproject.toml",
    "LICENSE", "THIRD_PARTY_NOTICES.md",
}


def require_distribution_approval(inventory: dict[str, Any]) -> None:
    """The separately pinned inventory must grant this specific distribution scope."""
    if (inventory.get("scope") != "commercial-distribution"
            or inventory.get("status") != "approved"):
        raise ValueError("Inventory is not approved for commercial distribution")
    for key in ("approved_at", "approved_by", "rights_review"):
        value = inventory.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Missing distribution approval field: {key}")
    if datetime.fromisoformat(inventory["approved_at"]).tzinfo is None:
        raise ValueError("Distribution approval needs a timezone")


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def tree(directory: Path) -> dict[str, Path]:
    if directory.is_symlink() or directory.is_junction() or not directory.is_dir():
        raise ValueError(f"Invalid package directory: {directory}")
    paths = {}
    for file in directory.iterdir():
        if file.is_symlink() or file.is_junction():
            raise ValueError(f"Linked package input: {file.name}")
        if file.is_dir():
            paths.update({f"{file.name}/{rel}": p for rel, p in tree(file).items()})
        elif (file.is_file() and file.name.lower() != ".env"
              and not file.name.lower().endswith((".bak", ".tmp", ".pyc"))):
            paths[file.name] = file
        else:
            raise ValueError(f"Unsafe package input: {file.name}")
    return paths


def verify(files: dict[str, Path], reviewed: dict[str, Any]) -> None:
    if set(files) != set(reviewed):
        raise ValueError("Bundle file list differs from reviewed inventory")
    for rel, path in files.items():
        info = reviewed[rel]
        if not all(isinstance(info.get(k), str)
                   and info[k].strip().upper() not in ("", "UNKNOWN", "NOASSERTION")
                   for k in ("license", "source")):
            raise ValueError(f"Missing license or provenance: {rel}")
        if path.stat().st_size != info["size"] or digest(path) != info["sha256"]:
            raise ValueError(f"Bundle hash or size mismatch: {rel}")


# These are the three monitoring roles shipped by config/gorgona.distribution.yaml.
DETECTOR_ROLES = {
    "models/yolo11s.onnx": "detector",
    "models/yolo11s_b5.onnx": "detector-batch",
    "models/yolov8n.onnx": "detector",
}


def verify_model(entry: dict[str, Any], meta: dict[str, Any]) -> None:
    for key in ("id", "role", "approved_by", "evaluation"):
        if not isinstance(entry.get(key), str) or not entry[key].strip():
            raise ValueError(f"Missing registered model {key}")
    if (entry["license"] != meta["license"] or entry["stage"] not in ("active", "approved")):
        raise ValueError("Unapproved model or inconsistent license")
    expected = DETECTOR_ROLES.get(entry["file"])
    if expected and (entry["role"] != expected or entry["stage"] != "active"):
        raise ValueError("Configured detector would be refused by the runtime")


def stage_source(archive: Path, stage: Path) -> None:
    with ZipFile(archive) as source:
        files = SOURCE | {n for n in source.namelist()
                          if n.startswith("src/") and not n.endswith("/")}
        for name in sorted(files):
            target = "config/gorgona.yaml" if name == "config/gorgona.distribution.yaml" else name
            dest = stage / target
            if not dest.resolve().is_relative_to(stage.resolve()):
                raise ValueError("Unsafe source path")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with source.open(name) as inp, dest.open("xb") as out:
                shutil.copyfileobj(inp, out)
    (stage / "config/.env.example").write_text(
        "# Optional dashboard credentials\nCAMERA_USERNAME=\nCAMERA_PASSWORD=\n"
        "# GORGONA_VAPID_CONTACT=mailto:operator@example.org\n"
        "GORGONA_DASHBOARD_TOKEN=\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    for name in ("root", "binary", "desktop", "stage", "inventory"):
        parser.add_argument(name, type=Path)
    parser.add_argument("expected_hash")
    parser.add_argument("commit")
    parser.add_argument("version")
    parser.add_argument("--commercial", action="store_true")
    args = parser.parse_args()
    data = args.inventory.read_bytes()
    if hashlib.sha256(data).hexdigest() != args.expected_hash.lower():
        raise ValueError("Untrusted release inventory")
    manifest = json.loads(data)
    if (manifest["schema_version"] != 1 or manifest["commit"] != args.commit
            or manifest["version"] != args.version):
        raise ValueError("Stale inventory")
    if args.commercial:
        require_distribution_approval(manifest)
    folders = {k: args.binary / k for k in ("runtime", "models", "third_party")}
    folders["desktop"] = args.desktop
    files = {f"{k}/{rel}": p for k, folder in folders.items() for rel, p in tree(folder).items()}
    if missing := REQUIRED.difference(files):
        raise ValueError(f"Missing release inputs: {sorted(missing)}")
    verify(files, manifest["files"])
    stage = args.stage
    stage.mkdir(parents=True, exist_ok=False)
    for rel, file in files.items():
        dest = stage / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        with file.open("rb") as inp, dest.open("xb") as out:
            shutil.copyfileobj(inp, out)
    verify(tree(stage), manifest["files"])
    registry = models(stage)
    if json.loads((stage / "models/registry.json").read_text("utf-8")).get("schema_version") != 1:
        raise ValueError("Unsupported model registry schema")
    for entry in registry:
        verify_model(entry, manifest["files"][entry["file"]])
    if len({entry["id"] for entry in registry}) != len(registry):
        raise ValueError("Duplicate model identifier")
    onnx = {name for name in files if name.lower().endswith(".onnx") and name.startswith("models/")}
    if {entry["file"] for entry in registry} != onnx:
        raise ValueError("Model registry does not match release artifacts")
    archive = stage / "source/GORGONA-source.zip"
    archive.parent.mkdir()
    subprocess.run(["git", "-C", str(args.root), "archive", "--format=zip", args.commit,
                    "-o", str(archive)], check=True)
    stage_source(archive, stage)
    (archive.parent / "inventory.json").write_bytes(data)
    (archive.parent / "manifest.json").write_text(json.dumps({
        "commit": args.commit, "version": args.version, "license": "AGPL-3.0-only",
        "source_sha256": digest(archive), "inventory_sha256": args.expected_hash,
        "files": {rel: digest(p) for rel, p in tree(stage).items()},
    }, indent=2, sort_keys=True), encoding="utf-8")


if __name__ == "__main__":
    main()
