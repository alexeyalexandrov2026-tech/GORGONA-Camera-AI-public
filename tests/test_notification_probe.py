"""Windows notifications switched off are noticed when the monitor starts, not at the next alert.

On 23 September the owner's notifications had been off in Windows settings for days; the only
sign was each alert failing, and a restart made the dashboard read "configured" again.
"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gorgona.alerting import windows
from gorgona.alerting.dispatcher import AlertDispatcher
from gorgona.alerting.windows import WindowsNotifier
from gorgona.config.schema import AlertsConfig
from gorgona.obs.health import HEALTH

REAL_PROBE = WindowsNotifier.probe  # taken before conftest switches probing off for other tests


@pytest.fixture
def notifier(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> WindowsNotifier:
    monkeypatch.setattr(windows, "ensure_identity", lambda: tmp_path / "shortcut.lnk")
    monkeypatch.setattr(windows.tempfile, "gettempdir", lambda: str(tmp_path))
    return WindowsNotifier(enabled=True)


def answering(monkeypatch: pytest.MonkeyPatch, stdout: str, code: int = 0) -> list[list[str]]:
    ran: list[list[str]] = []

    def run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        ran.append(cmd)
        return SimpleNamespace(returncode=code, stdout=stdout, stderr="")

    monkeypatch.setattr(windows.subprocess, "run", run)
    return ran


def test_switched_off_notifications_are_named(notifier: WindowsNotifier,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    ran = answering(monkeypatch, "DisabledForUser\r\n")
    assert REAL_PROBE(notifier) == "Windows notifications disabled: DisabledForUser"
    assert ran[0][0] == "powershell"


def test_enabled_notifications_are_no_problem(notifier: WindowsNotifier,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    answering(monkeypatch, "Unregistered")
    assert REAL_PROBE(notifier) is None
    answering(monkeypatch, "Enabled\r\n")
    assert REAL_PROBE(notifier) is None


def test_when_windows_cannot_be_asked_nothing_is_claimed(notifier: WindowsNotifier,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    answering(monkeypatch, "", code=1)
    assert REAL_PROBE(notifier) is None
    monkeypatch.setattr(windows, "ensure_identity", lambda: (_ for _ in ()).throw(OSError("x")))
    assert REAL_PROBE(WindowsNotifier(enabled=True)) is None


def test_the_probe_leaves_no_script_behind(notifier: WindowsNotifier, tmp_path: Path,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    answering(monkeypatch, "Enabled")
    REAL_PROBE(notifier)
    assert list((tmp_path / "gorgona_toasts").glob("probe_*.ps1")) == []


def test_a_dispatcher_reports_the_problem_as_soon_as_it_starts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(WindowsNotifier, "probe",
                        lambda self: "Windows notifications disabled: DisabledForUser")
    dispatcher = AlertDispatcher(AlertsConfig(), str(tmp_path))
    dispatcher.start()
    try:
        deadline = time.monotonic() + 3
        while True:
            windows_health = next(c for c in HEALTH.snapshot()["components"]
                                  if c["name"] == "alert:windows")
            if windows_health["status"] == "degraded":
                break
            assert time.monotonic() < deadline, "never reported"
            time.sleep(0.02)
        assert "DisabledForUser" in windows_health["detail"]
    finally:
        dispatcher.stop()


def test_a_switched_off_channel_is_not_asked(monkeypatch: pytest.MonkeyPatch,
                                             tmp_path: Path) -> None:
    asked: list[bool] = []
    monkeypatch.setattr(WindowsNotifier, "probe", lambda self: asked.append(True))
    dispatcher = AlertDispatcher(AlertsConfig(windows={"enabled": False}), str(tmp_path))
    dispatcher._probe_channels()
    assert asked == []
