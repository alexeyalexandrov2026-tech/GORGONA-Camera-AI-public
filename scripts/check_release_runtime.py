"""Reject stale or development runtimes before creating a release installer."""

from __future__ import annotations

import argparse
import json
import platform
import re
import sys
from importlib.metadata import PackageNotFoundError, distributions, version
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement


def check_pins(path: Path) -> list[str]:
    errors: list[str] = []
    pins = 0
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        value = line.partition("#")[0].strip()
        if not value:
            continue
        try:
            dependency = Requirement(value)
        except InvalidRequirement:
            errors.append(f"Invalid dependency in {path.name}: {value}")
            continue
        if dependency.marker and not dependency.marker.evaluate({"sys_platform": "win32"}):
            continue
        match = re.fullmatch(r"==([\w.+!-]+)", str(dependency.specifier))
        if match is None or dependency.url or dependency.extras:
            errors.append(f"Unpinned dependency in {path.name}: {value}")
            continue
        name, expected = dependency.name, match.group(1)
        pins += 1
        try:
            actual = version(name)
        except PackageNotFoundError:
            errors.append(f"Missing {name}=={expected}")
            continue
        if actual != expected:
            errors.append(f"{name}: expected {expected}, found {actual}")
    if not pins:
        errors.append(f"No pinned dependencies in {path.name}")
    return errors


def check_inventory(lock: Path) -> list[str]:
    def normalized(value: str) -> str:
        return re.sub("[-_.]+", "-", value).lower()

    expected = {normalized(line.partition("==")[0].strip())
                for line in lock.read_text(encoding="utf-8-sig").splitlines()
                if "==" in line and not line.lstrip().startswith("#")}
    seen: set[str] = set()
    errors = []
    for dist in distributions():
        name = normalized(dist.metadata.get("Name") or "")
        if name in seen:
            errors.append(f"Duplicate package: {name}")
        seen.add(name)
        if name not in expected:
            errors.append(f"Unpinned runtime package: {name}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    errors = check_pins(args.root / "requirements.txt")
    errors.extend(check_pins(args.root / "requirements-runtime.lock"))
    if (sys.version_info[:2] != (3, 12) or sys.platform != "win32"
            or sys.implementation.name != "cpython" or sys.maxsize <= 2**32
            or platform.machine().lower() not in {"amd64", "x86_64"}):
        errors.append("Release runtime must be CPython 3.12 x64")
    errors.extend(check_inventory(args.root / "requirements-runtime.lock"))
    try:
        import onnxruntime

        providers = onnxruntime.get_available_providers()
        if "DmlExecutionProvider" not in providers:
            errors.append("DirectML execution provider is missing")
    except ImportError:
        providers = []
        errors.append("ONNX Runtime cannot be imported")
    print(json.dumps({"status": "FAIL" if errors else "PASS", "python": platform.python_version(),
                      "providers": providers, "errors": errors}))
    return 2 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
