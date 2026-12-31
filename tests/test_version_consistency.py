"""One product, one version: core, Python package metadata, Desktop shell and installer agree."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

from gorgona.version import __version__

ROOT = Path(__file__).resolve().parents[1]


def test_core_version_is_semver() -> None:
    assert re.fullmatch(r"\d+\.\d+\.\d+", __version__)


def test_pyproject_matches_core() -> None:
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert meta["project"]["version"] == __version__


def test_desktop_package_and_lock_match_core() -> None:
    pkg = json.loads((ROOT / "desktop" / "package.json").read_text(encoding="utf-8"))
    lock = json.loads((ROOT / "desktop" / "package-lock.json").read_text(encoding="utf-8"))
    assert pkg["version"] == __version__
    assert lock["version"] == __version__
    assert lock["packages"][""]["version"] == __version__


def test_installer_default_matches_core() -> None:
    iss = (ROOT / "installer" / "gorgona.iss").read_text(encoding="utf-8")
    m = re.search(r'#define MyAppVersion "([^"]+)"', iss)
    assert m and m.group(1) == __version__


def test_installer_build_refuses_a_core_version_mismatch() -> None:
    ps1 = (ROOT / "scripts" / "build_installer.ps1").read_text(encoding="utf-8")
    assert "differs from core" in ps1
