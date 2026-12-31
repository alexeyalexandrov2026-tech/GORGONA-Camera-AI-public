"""Software bill of materials, licence inventory and a pinned lock file for one runtime.

    runtime\\python.exe scripts\\sbom.py [--root DIR] [--out DIR]

Reads what is actually installed in the Python running this script (importlib.metadata) and the
model registry (models/registry.json): no tool is downloaded, no network is used. Writes
    sbom.cdx.json       CycloneDX 1.5 JSON: every package with version, licence, hashes of models
    licenses.md         the licence inventory, strong copyleft (GPL/AGPL) flagged
    requirements.lock   name==version for every installed distribution
A licence the package metadata does not state is reported as UNKNOWN, never guessed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from importlib import metadata
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
COPYLEFT = re.compile(r"\b(A?GPL|AGPL|GNU (Affero )?General Public)", re.IGNORECASE)


def licence_of(dist: metadata.Distribution) -> str:
    meta = dist.metadata
    expression = meta.get("License-Expression")
    if expression:
        return str(expression)
    classifiers = [c.split(" :: ")[-1] for c in meta.get_all("Classifier") or []
                   if c.startswith("License ::")]
    if classifiers:
        return " OR ".join(sorted(set(classifiers)))
    text = (meta.get("License") or "").strip()
    return text.splitlines()[0][:80] if text else "UNKNOWN"


def packages() -> list[dict[str, str]]:
    seen: dict[str, dict[str, str]] = {}
    for dist in metadata.distributions():
        name = dist.metadata.get("Name")
        if not name:
            continue
        seen[name.lower()] = {"name": name, "version": dist.version, "license": licence_of(dist)}
    return sorted(seen.values(), key=lambda p: p["name"].lower())


def models(root: Path) -> list[dict[str, Any]]:
    path = root / "models" / "registry.json"
    if not path.exists():
        return []
    entries = list(json.loads(path.read_text(encoding="utf-8"))["models"])
    seen: set[Path] = set()
    for entry in entries:
        model = (root / entry["file"]).resolve()
        if not model.is_relative_to((root / "models").resolve()) or model in seen:
            raise ValueError("Invalid or duplicate registered model path")
        seen.add(model)
        with model.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        if digest != entry["sha256"] or model.stat().st_size != entry["size"]:
            raise ValueError(f"Model bytes do not match registry: {model.name}")
        entry["sha256"] = digest
    return entries


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=ROOT)
    ap.add_argument("--out", type=Path, default=ROOT / "build" / "sbom")
    args = ap.parse_args()
    pkgs, mods = packages(), models(args.root)
    args.out.mkdir(parents=True, exist_ok=True)
    components: list[dict[str, Any]] = [
        {"type": "library", "name": p["name"], "version": p["version"],
         "purl": f"pkg:pypi/{p['name'].lower()}@{p['version']}",
         "licenses": [{"license": {"name": p["license"]}}]} for p in pkgs]
    components += [
        {"type": "machine-learning-model", "name": m["id"], "version": m.get("created", ""),
         "hashes": [{"alg": "SHA-256", "content": m["sha256"]}],
         "licenses": [{"license": {"name": m.get("license", "UNKNOWN")}}],
         "externalReferences": ([{"type": "vcs", "url": m["source_repo"]}]
                                if m.get("source_repo") else [])} for m in mods]
    sbom = {"bomFormat": "CycloneDX", "specVersion": "1.5", "version": 1,
            "metadata": {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                         "component": {"type": "application", "name": "GORGONA"},
                         "properties": [{"name": "python", "value": sys.version.split()[0]}]},
            "components": components}
    (args.out / "sbom.cdx.json").write_text(json.dumps(sbom, indent=1), encoding="utf-8")
    (args.out / "requirements.lock").write_text(
        "".join(f"{p['name']}=={p['version']}\n" for p in pkgs), encoding="utf-8")
    flagged = [p for p in pkgs if COPYLEFT.search(p["license"])]
    unknown = [p for p in pkgs if p["license"] == "UNKNOWN"]
    lines = ["# Licence inventory", "",
             f"{len(pkgs)} Python distributions, {len(mods)} registered models.", "",
             "## Strong copyleft (review before commercial distribution)", ""]
    lines += [f"- {p['name']} {p['version']}: {p['license']}" for p in flagged] or ["- none"]
    lines += [f"- model {m['id']}: {m.get('license')}" for m in mods
              if COPYLEFT.search(str(m.get("license", "")))]
    lines += ["", "## Licence not stated in package metadata", ""]
    lines += [f"- {p['name']} {p['version']}" for p in unknown] or ["- none"]
    lines += ["", "## All", "", "| Package | Version | Licence |", "|---|---|---|"]
    lines += [f"| {p['name']} | {p['version']} | {p['license']} |" for p in pkgs]
    (args.out / "licenses.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"{len(pkgs)} packages, {len(mods)} models; copyleft {len(flagged)}, "
          f"unknown licence {len(unknown)} -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
