"""Offline tools lower their priority on every platform without touching Windows-only names."""

from __future__ import annotations

import types

import psutil
import pytest

from gorgona.core import priority


class _Proc:
    def __init__(self, calls: list[int], error: BaseException | None = None) -> None:
        self.calls, self.error = calls, error

    def nice(self, value: int) -> None:
        if self.error:
            raise self.error
        self.calls.append(value)


def _fake_psutil(calls: list[int], *, windows: bool, error: BaseException | None = None):
    fake = types.SimpleNamespace(Process=lambda: _Proc(calls, error),
                                 AccessDenied=psutil.AccessDenied)
    if windows:
        fake.BELOW_NORMAL_PRIORITY_CLASS = 0x4000
    return fake


@pytest.mark.parametrize(("windows", "expected"), [(True, 0x4000),
                                                    (False, priority.POSIX_BELOW_NORMAL)])
def test_lower_priority_uses_the_platform_level(monkeypatch: pytest.MonkeyPatch,
                                                windows: bool, expected: int) -> None:
    calls: list[int] = []
    monkeypatch.setitem(__import__("sys").modules, "psutil", _fake_psutil(calls, windows=windows))
    priority.lower_priority()
    assert calls == [expected]


def test_lower_priority_is_not_fatal_when_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    fake = _fake_psutil(calls, windows=False, error=psutil.AccessDenied())
    monkeypatch.setitem(__import__("sys").modules, "psutil", fake)
    priority.lower_priority()
    assert calls == []


def test_no_script_names_the_windows_only_constant() -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    offenders = [p.relative_to(root).as_posix() for p in (root / "scripts").rglob("*.py")
                 if "BELOW_NORMAL_PRIORITY_CLASS" in p.read_text(encoding="utf-8")]
    assert offenders == []
