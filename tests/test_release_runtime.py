"""Release packaging must reject missing, mismatched or unpinned dependencies."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError
from pathlib import Path

import pytest
from scripts import check_release_runtime


@pytest.mark.parametrize(("content", "actual", "expected"), [
    ("package==1.2.3 # comment\n", "1.2.3", []),
    ("package==1.2.3\n", "1.0", ["package: expected 1.2.3, found 1.0"]),
    ("package>=1.2\n", "1.2.3",
     ["Unpinned dependency in lock: package>=1.2", "No pinned dependencies in lock"]),
    ("# empty\n", "1.2.3", ["No pinned dependencies in lock"]),
])
def test_pin_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                        content: str, actual: str, expected: list[str]) -> None:
    lock = tmp_path / "lock"
    lock.write_text(content, encoding="utf-8")
    monkeypatch.setattr(check_release_runtime, "version", lambda _name: actual)
    assert check_release_runtime.check_pins(lock) == expected


def test_missing_dependency_is_not_accepted(tmp_path: Path,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    lock = tmp_path / "lock"
    lock.write_text("missing==1.2.3\n", encoding="utf-8")

    def missing(_name: str) -> str:
        raise PackageNotFoundError

    monkeypatch.setattr(check_release_runtime, "version", missing)
    assert check_release_runtime.check_pins(lock) == ["Missing missing==1.2.3"]


def test_windows_release_requirements_are_satisfied_by_its_lock(monkeypatch):
    from packaging.utils import canonicalize_name

    root = Path(__file__).resolve().parents[1]
    versions = dict(line.split("==") for line in (root / "requirements-runtime.lock")
                    .read_text().splitlines() if line and not line.startswith("#"))
    names = []

    def installed(name):
        names.append(name.lower())
        return versions[canonicalize_name(name)]

    monkeypatch.setattr(check_release_runtime, "version", installed)
    assert check_release_runtime.check_pins(root / "requirements.txt") == []
    assert "onnxruntime-directml" in names and "onnxruntime" not in names


def test_pip_is_subject_to_the_same_version_and_membership_checks(tmp_path, monkeypatch):
    from types import SimpleNamespace

    lock = tmp_path / "release.lock"
    dist = SimpleNamespace(metadata={"Name": "pip"})
    monkeypatch.setattr(check_release_runtime, "distributions", lambda: [dist])
    monkeypatch.setattr(check_release_runtime, "version", lambda name: "26.0")
    lock.write_text("other==1.2.3\n")
    assert check_release_runtime.check_inventory(lock) == ["Unpinned runtime package: pip"]
    lock.write_text("pip==26.1\n")
    assert not check_release_runtime.check_inventory(lock)
    assert check_release_runtime.check_pins(lock) == ["pip: expected 26.1, found 26.0"]
    lock.write_text("pip==26.0\n")
    assert not check_release_runtime.check_pins(lock)
