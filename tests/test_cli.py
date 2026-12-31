"""The command line: every subcommand, its output and its exit code.

Configuration loading, the dashboard, the camera and the autostart task are replaced at the
boundary; what is tested is the dispatch, the messages and the numbers scripts rely on.
"""

from __future__ import annotations

import itertools
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr

from gorgona import cli
from gorgona.config.schema import AppConfig, CameraConfig
from gorgona.core.errors import ConfigError, GorgonaError
from gorgona.version import APP_TITLE, __version__


def config(tmp_path: Path, *cameras: CameraConfig) -> AppConfig:
    cfg = AppConfig(cameras=list(cameras))
    cfg.root = tmp_path
    return cfg


def hd(**kwargs: Any) -> CameraConfig:
    return CameraConfig(**{"id": "drive", "name": "Driveway", "kind": "hd_vendor",
                           "host": "10.0.0.73", **kwargs})


@pytest.fixture
def loaded(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[AppConfig]:
    """What load_config returns; a test appends the config it wants."""
    holder: list[AppConfig] = [config(tmp_path)]
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: holder[-1])
    return holder


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["version"]) == 0
    assert capsys.readouterr().out.strip() == f"{APP_TITLE} v{__version__}"


def test_a_subcommand_is_required() -> None:
    with pytest.raises(SystemExit):
        cli.main([])


# -- validate --------------------------------------------------------------------------------
def test_validate_lists_the_cameras_and_missing_credentials(
    loaded: list[AppConfig], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    loaded.append(config(tmp_path, hd(), hd(id="deck", name="Deck",
                                            username=SecretStr("u"), password=SecretStr("p"))))
    assert cli.main(["validate"]) == 0
    out = capsys.readouterr().out
    assert "2 camera(s)" in out
    assert "drive: hd_vendor host=10.0.0.73 creds=NO" in out
    assert "deck: hd_vendor host=10.0.0.73 creds=yes" in out


def test_a_broken_configuration_exits_2(monkeypatch: pytest.MonkeyPatch,
                                        capsys: pytest.CaptureFixture[str]) -> None:
    def broken(*args: Any, **kwargs: Any) -> None:
        raise ConfigError("cameras[0].host is required")

    monkeypatch.setattr(cli, "load_config", broken)
    assert cli.main(["validate"]) == 2
    assert "configuration error: cameras[0].host is required" in capsys.readouterr().err


def test_any_other_failure_exits_1(monkeypatch: pytest.MonkeyPatch,
                                   capsys: pytest.CaptureFixture[str]) -> None:
    def failing(*args: Any, **kwargs: Any) -> None:
        raise GorgonaError("disk unavailable")

    monkeypatch.setattr(cli, "load_config", failing)
    assert cli.main(["validate"]) == 1
    assert "error: disk unavailable" in capsys.readouterr().err


def test_cloud_retry_rejected_requeues_one_preserved_event(
    loaded: list[AppConfig], capsys: pytest.CaptureFixture[str],
) -> None:
    from gorgona.storage.db import EventStore
    from gorgona.storage.paths import DataPaths

    cfg = loaded[-1]
    cfg.cloud.enabled = True
    cfg.cloud.endpoint = "https://feed.example.org"
    paths = DataPaths.create(cfg.root, cfg.storage.data_dir)
    store = EventStore(paths.db_path, cloud_sync=True)
    event_id = "testevent0001"
    with store._conn:
        store._conn.execute(
            "INSERT INTO cloud_rejections "
            "(event_id, revision, deleted, payload, queued_wall_ms, rejected_wall_ms, reason) "
            "VALUES (?, 1, 1, ?, 1, 2, 'invalid')",
            (event_id, '{"camera_id":"cam1"}'),
        )
    store.close()

    assert cli.main(["cloud-retry-rejected", event_id]) == 0
    assert f"requeued refused event {event_id}" in capsys.readouterr().out
    again = EventStore(paths.db_path, cloud_sync=True)
    try:
        assert again.cloud_pending()[0]["event_id"] == event_id
        assert again.cloud_backlog()["rejected"] == 0
    finally:
        again.close()


# -- status -----------------------------------------------------------------------------------
def test_status_summarises_the_running_dashboard(
    loaded: list[AppConfig], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import requests

    body = {"app": "GORGONA", "version": "1.0", "uptime_s": 3600, "ai": {"device": "GPU"},
            "health": {"overall": "ok"},
            "cameras": [{"state": "streaming", "name": "Driveway", "transport": "hd_vendor",
                         "resolution": "640x360", "capture_fps": 9.5, "inference_ms": 94,
                         "reconnects": 2}]}
    def respond(session, url, **kwargs):
        assert url.startswith("http://127.0.0.1:")
        assert not session.trust_env
        assert kwargs["allow_redirects"] is False
        return SimpleNamespace(json=lambda: body, status_code=200)

    monkeypatch.setattr(requests.Session, "get", respond)
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "uptime 3600s" in out and "AI=GPU" in out
    assert "Driveway" in out and "cap=9.5fps" in out and "recon=2" in out
    assert "health: ok" in out


def test_status_says_when_the_dashboard_is_not_there(
    loaded: list[AppConfig], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import requests

    def refused(session, url: str, **kwargs) -> None:
        raise requests.ConnectionError("refused")

    monkeypatch.setattr(requests.Session, "get", refused)
    assert cli.main(["status"]) == 1
    assert "could not reach dashboard" in capsys.readouterr().out


@pytest.mark.parametrize("status", [401, 503, 302, 200])
def test_status_rejects_failed_or_incomplete_responses(loaded, monkeypatch, capsys, status):
    import requests

    def respond(session, url, **kwargs):
        assert kwargs["headers"]["Authorization"] == "Bearer local-test"
        assert kwargs["allow_redirects"] is False
        return SimpleNamespace(status_code=status, json=lambda: {"detail": "local-test"})

    monkeypatch.setenv("GORGONA_DASHBOARD_TOKEN", "local-test")
    monkeypatch.setattr(requests.Session, "get", respond)
    assert cli.main(["status"]) == 1
    assert "local-test" not in capsys.readouterr().out


# -- probe-camera ------------------------------------------------------------------------------
class _Source:
    frames: int = 30
    fail_open: bool = False
    instances: list[_Source] = []

    def __init__(self, cam: CameraConfig) -> None:
        self.cam, self.closed, self.sent = cam, False, 0
        self.info = SimpleNamespace(codec="h264", width=640, height=360)
        _Source.instances.append(self)

    def open(self) -> None:
        if self.fail_open:
            raise GorgonaError("login rejected")

    def read(self) -> object | None:
        if self.sent < self.frames:
            self.sent += 1
            return object()
        return None

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def source(monkeypatch: pytest.MonkeyPatch) -> type[_Source]:
    from gorgona.camera.hd import source as hd_source

    _Source.frames, _Source.fail_open, _Source.instances = 30, False, []
    monkeypatch.setattr(hd_source, "HdVendorSource", _Source)
    return _Source


def test_probe_needs_an_nvr_camera(loaded: list[AppConfig],
                                   capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["probe-camera"]) == 1
    assert "no hd_vendor camera" in capsys.readouterr().out


def test_probe_needs_credentials(loaded: list[AppConfig], tmp_path: Path,
                                 capsys: pytest.CaptureFixture[str]) -> None:
    loaded.append(config(tmp_path, hd()))
    assert cli.main(["probe-camera"]) == 2
    assert "no credentials" in capsys.readouterr().out


def test_probe_passes_on_thirty_real_frames(
    loaded: list[AppConfig], tmp_path: Path, source: type[_Source],
    capsys: pytest.CaptureFixture[str],
) -> None:
    loaded.append(config(tmp_path, hd(username=SecretStr("u"), password=SecretStr("p"))))
    assert cli.main(["probe-camera", "drive"]) == 0
    assert "PROBE PASS: 30 decoded frames, h264, 640x360" in capsys.readouterr().out
    assert source.instances[0].closed


def test_probe_fails_on_too_few_frames(
    loaded: list[AppConfig], tmp_path: Path, source: type[_Source],
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    loaded.append(config(tmp_path, hd(username=SecretStr("u"), password=SecretStr("p"))))
    source.frames = 5
    clock = itertools.count(0.0, 1.0)  # a second per look at the clock: the deadline comes fast
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    assert cli.main(["probe-camera"]) == 3
    assert "only 5/30 real frames" in capsys.readouterr().out
    assert source.instances[0].closed


def test_probe_reports_a_refused_login(
    loaded: list[AppConfig], tmp_path: Path, source: type[_Source],
    capsys: pytest.CaptureFixture[str],
) -> None:
    loaded.append(config(tmp_path, hd(username=SecretStr("u"), password=SecretStr("p"))))
    source.fail_open = True
    assert cli.main(["probe-camera"]) == 3
    assert "PROBE FAILED: login rejected" in capsys.readouterr().out
    assert source.instances[0].closed, "closed even when opening failed"


# -- autostart ---------------------------------------------------------------------------------
@pytest.mark.parametrize(("command", "outcome", "code"), [
    ("install-autostart", True, 0), ("install-autostart", False, 1),
    ("uninstall-autostart", True, 0), ("uninstall-autostart", False, 1),
])
def test_autostart_install_and_removal(loaded: list[AppConfig], monkeypatch: pytest.MonkeyPatch,
                                       command: str, outcome: bool, code: int) -> None:
    from gorgona.service import autostart

    roots: list[Path] = []

    def operation(root: Path) -> bool:
        roots.append(root)
        return outcome

    monkeypatch.setattr(autostart, "install", operation)
    monkeypatch.setattr(autostart, "uninstall", operation)
    assert cli.main([command]) == code
    assert roots == [loaded[-1].root]


def test_autostart_status_is_printed(loaded: list[AppConfig], monkeypatch: pytest.MonkeyPatch,
                                     capsys: pytest.CaptureFixture[str]) -> None:
    from gorgona.service import autostart

    monkeypatch.setattr(autostart, "status", lambda: {"installed": True, "state": "Ready"})
    assert cli.main(["autostart-status"]) == 0
    out = capsys.readouterr().out
    assert "installed: True" in out and "state: Ready" in out


# -- discover ----------------------------------------------------------------------------------
def test_discover_asks_the_recorder_how_many_channels_it_has(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """It was parsed but never dispatched: "gorgona discover" did nothing and said nothing."""
    from gorgona.camera.hd.client import HdClient

    asked: list[dict[str, Any]] = []

    def discover(**kwargs: Any) -> SimpleNamespace:
        asked.append(kwargs)
        return SimpleNamespace(board_name="NVR-8", channels=8)

    monkeypatch.setattr(HdClient, "discover", staticmethod(discover))
    assert cli.main(["discover", "10.0.0.73", "--port", "6001", "--username", "test-operator"]) == 0
    assert "board NVR-8 reports 8 channels" in capsys.readouterr().out
    assert asked == [{"host": "10.0.0.73", "username": "test-operator", "password": "",
                      "control_port": 6001}]


def test_discover_failure_exits_1(monkeypatch: pytest.MonkeyPatch,
                                  capsys: pytest.CaptureFixture[str]) -> None:
    from gorgona.camera.hd.client import HdClient

    def unreachable(**kwargs: Any) -> None:
        raise OSError("timed out")

    monkeypatch.setattr(HdClient, "discover", staticmethod(unreachable))
    assert cli.main(["discover", "10.0.0.99"]) == 1
    assert "DISCOVER FAILED: timed out" in capsys.readouterr().out


# -- run -------------------------------------------------------------------------------------
def test_run_starts_waits_for_and_stops_the_supervisor(
    loaded: list[AppConfig], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from gorgona.service import supervisor

    calls: list[str] = []

    class _Supervisor:
        def __init__(self, cfg: AppConfig) -> None:
            calls.append(f"console={cfg.logging.console}")

        def start(self) -> None:
            calls.append("start")

        def wait(self) -> None:
            calls.append("wait")

        def stop(self) -> None:
            calls.append("stop")

    monkeypatch.setattr(supervisor, "Supervisor", _Supervisor)
    monkeypatch.setattr(cli.signal, "signal", lambda *args: None)
    assert cli.main(["run", "--service"]) == 0
    assert calls == ["console=False", "start", "wait", "stop"]
    assert capsys.readouterr().out == "", "headless: nothing on a console that is not there"
