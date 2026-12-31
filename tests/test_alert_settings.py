"""Alert settings changed from the dashboard: saved to gorgona.yaml, applied without a restart.

The notifiers read their switches once, when they are made, so a change means a new dispatcher;
these tests hold that swap to its promises - the setting really applies, a switched-off channel
stops reporting, and a fault already known is not papered over by the rebuild.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from gorgona.alerting.dispatcher import AlertDispatcher, rebuild_dispatcher
from gorgona.api.hub import EventHub
from gorgona.api.server import create_app
from gorgona.api.state import ApiState
from gorgona.config.schema import AlertsConfig, AppConfig
from gorgona.config.writer import save_alerts
from gorgona.core.errors import ConfigError
from gorgona.obs.health import HEALTH, Status
from gorgona.service.control import CameraController
from tests.test_api import TOKEN_ENV, _request

OWNER = {"x-gorgona-token": "s3cret", "authorization": "Bearer s3cret"}

CONFIG = """\
# The owner's own notes stay where they are.
cameras: []
alerts:
  enabled: true   # master switch
  windows: {enabled: true, min_severity: high}
  telegram: {enabled: false, min_severity: high}
dashboard:
  port: 8765
"""


# -- writing the section -------------------------------------------------------------------------
def test_only_the_alerts_section_is_rewritten_and_comments_survive(tmp_path: Path) -> None:
    path = tmp_path / "gorgona.yaml"
    path.write_text(CONFIG, encoding="utf-8")
    alerts = AlertsConfig(telegram={"enabled": True, "min_severity": "warning"},
                          quiet_hours={"enabled": True, "start": "23:00", "end": "06:30"})
    save_alerts(path, alerts)
    text = path.read_text(encoding="utf-8")
    assert "# The owner's own notes stay where they are." in text
    assert "# master switch" in text
    data = yaml.safe_load(text)
    assert data["dashboard"] == {"port": 8765}
    assert data["alerts"]["telegram"] == {"enabled": True, "min_severity": "warning"}
    assert data["alerts"]["quiet_hours"] == {"enabled": True, "start": "23:00", "end": "06:30"}
    assert AlertsConfig.model_validate(data["alerts"]) == alerts


def test_a_file_without_an_alerts_section_gets_one(tmp_path: Path) -> None:
    path = tmp_path / "gorgona.yaml"
    path.write_text("cameras: []\n", encoding="utf-8")
    save_alerts(path, AlertsConfig(cooldown_s=90))
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["alerts"]["cooldown_s"] == 90


# -- the controller ------------------------------------------------------------------------------
@pytest.fixture
def controller(tmp_path: Path) -> tuple[CameraController, Any, Path]:
    (tmp_path / "config").mkdir()
    path = tmp_path / "config" / "gorgona.yaml"
    path.write_text(CONFIG, encoding="utf-8")
    cfg = AppConfig.model_validate(yaml.safe_load(CONFIG))
    cfg.root = tmp_path
    restarts: list[AlertsConfig] = []
    sup = SimpleNamespace(_cfg=cfg, _pipelines={},
                          restart_alerts=lambda: restarts.append(cfg.alerts))
    return CameraController(sup), restarts, path  # type: ignore[arg-type]


def test_a_change_is_saved_applied_and_the_rest_kept(controller: Any) -> None:
    ctl, restarts, path = controller
    ctl.update_alerts({"telegram": {"enabled": True}, "cooldown_s": 120})
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))["alerts"]
    assert saved["telegram"] == {"enabled": True, "min_severity": "high"}, \
        "switching Telegram on keeps its minimum severity"
    assert saved["cooldown_s"] == 120
    assert len(restarts) == 1 and restarts[0].telegram.enabled is True


def test_an_invalid_change_touches_nothing(controller: Any) -> None:
    ctl, restarts, path = controller
    before = path.read_bytes()
    with pytest.raises(ConfigError, match="min_severity"):
        ctl.update_alerts({"email": {"min_severity": "apocalyptic"}})
    assert path.read_bytes() == before
    assert restarts == []


# -- the dispatcher swap ---------------------------------------------------------------------------
def test_a_known_fault_survives_the_rebuild(tmp_path: Path) -> None:
    old = AlertDispatcher(AlertsConfig(), str(tmp_path))
    old.start()
    HEALTH.set("alert:windows", Status.DEGRADED, "Windows notifications disabled: DisabledForUser")
    new = rebuild_dispatcher(old, AlertsConfig(cooldown_s=5), str(tmp_path))
    try:
        windows = next(c for c in HEALTH.snapshot()["components"] if c["name"] == "alert:windows")
        assert windows["status"] == "degraded"
        assert "DisabledForUser" in windows["detail"]
    finally:
        new.stop()


def test_a_channel_switched_off_stops_reporting(tmp_path: Path) -> None:
    old = AlertDispatcher(AlertsConfig(), str(tmp_path))
    old.start()
    assert "alert:windows" in {c["name"] for c in HEALTH.snapshot()["components"]}
    new = rebuild_dispatcher(old, AlertsConfig(windows={"enabled": False}), str(tmp_path))
    try:
        assert "alert:windows" not in {c["name"] for c in HEALTH.snapshot()["components"]}
        assert "alert:windows" not in new.channel_names()
        assert "alert:webpush" in new.channel_names(), "phones are always served"
    finally:
        new.stop()


# -- the API -------------------------------------------------------------------------------------
class _Control:
    def __init__(self, state: ApiState) -> None:
        self.state, self.patches = state, []

    def update_alerts(self, patch: dict[str, Any]) -> AlertsConfig:
        self.patches.append(patch)
        merged = self.state.config.alerts.model_dump(mode="json")
        for key, value in patch.items():
            merged[key] = {**merged[key], **value} if isinstance(value, dict) else value
        self.state.config.alerts = AlertsConfig.model_validate(merged)
        return self.state.config.alerts


@pytest.fixture
def api(app_config, data_paths, store, monkeypatch: pytest.MonkeyPatch  # type: ignore[no-untyped-def]
        ) -> tuple[Any, ApiState]:
    monkeypatch.setenv(TOKEN_ENV, "s3cret")
    for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "SMTP_HOST", "SMTP_TO", "WEBHOOK_URL"):
        monkeypatch.delenv(key, raising=False)
    state = ApiState(config=app_config, paths=data_paths, store=store, hub=EventHub())
    state.control = _Control(state)  # type: ignore[assignment]
    return create_app(state), state


async def test_the_owner_reads_the_settings_and_which_channels_can_send(
    api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _ = api
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:secret-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    r = await _request(app, "/api/alerts", headers=OWNER)
    assert r.status_code == 200
    body = r.json()
    assert body["ready"] == {"windows": True, "telegram": True, "email": False, "webhook": False}
    assert "person_detected" in body["event_types"]
    assert body["alerts"]["windows"]["enabled"] is True
    assert "secret-token" not in r.text, "credentials are never read back out"


async def test_a_change_goes_through_and_comes_back(api: Any) -> None:
    app, state = api
    r = await _request(app, "/api/alerts", method="PATCH", headers=OWNER,
                       payload={"quiet_hours": {"enabled": True, "start": "23:00", "end": "07:00"},
                                "enabled_event_types": ["person_detected", "person_detected",
                                                        "camera_offline"]})
    assert r.status_code == 200
    assert r.json()["alerts"]["quiet_hours"]["start"] == "23:00"
    assert state.control.patches[0]["enabled_event_types"] == ["person_detected",  # type: ignore[union-attr]
                                                               "camera_offline"]


@pytest.mark.parametrize("payload", [
    {"quiet_hours": {"start": "25:00"}},
    {"telegram": {"min_severity": "apocalyptic"}},
    {"enabled_event_types": ["ufo_detected"]},
    {"cooldown_s": -1},
    {"telegram_token": "123:abc"},  # no secrets through here, not even by accident
])
async def test_bad_settings_are_refused(api: Any, payload: dict[str, Any]) -> None:
    app, state = api
    r = await _request(app, "/api/alerts", method="PATCH", headers=OWNER, payload=payload)
    assert r.status_code == 422
    assert state.control.patches == []  # type: ignore[union-attr]


async def test_settings_are_the_owners(api: Any) -> None:
    app, state = api
    r = await _request(app, "/api/alerts", method="PATCH",
                       headers={"authorization": "Bearer s3cret"}, payload={"enabled": False})
    assert r.status_code in (401, 403)
    assert (await _request(app, "/api/alerts")).status_code in (401, 403)
    assert state.control.patches == []  # type: ignore[union-attr]


async def test_the_remote_view_cannot_change_alerts(api: Any) -> None:
    from gorgona.service.remote import RemoteBoundary

    app, _ = api
    r = await _request(RemoteBoundary(app), "/api/alerts", method="PATCH", headers=OWNER,
                       payload={"enabled": False})
    assert r.status_code == 403


async def test_without_a_controller_settings_cannot_change(api: Any) -> None:
    app, state = api
    state.control = None
    r = await _request(app, "/api/alerts", method="PATCH", headers=OWNER,
                       payload={"enabled": False})
    assert r.status_code == 503


# -- times of day and YAML 1.1 --------------------------------------------------------------------
def test_quiet_hours_saved_from_the_dashboard_load_back_as_times(tmp_path: Path) -> None:
    """Unquoted, 23:00 is the number 1380 to the loader's YAML 1.1 - and the monitor won't start."""
    from gorgona.config.loader import DEFAULT_YAML, load_config

    (tmp_path / "config").mkdir()
    path = tmp_path / "config" / "gorgona.yaml"
    path.write_text(DEFAULT_YAML, encoding="utf-8")
    save_alerts(path, AlertsConfig(quiet_hours={"enabled": True, "start": "23:00",
                                                "end": "07:00"}))
    assert '"23:00"' in path.read_text(encoding="utf-8")
    loaded = load_config(root=tmp_path)
    assert (loaded.alerts.quiet_hours.start, loaded.alerts.quiet_hours.end) == ("23:00", "07:00")


@pytest.mark.parametrize(("written", "read"), [
    (1380, "23:00"),   # a hand-edited, unquoted 23:00
    (1320, "22:00"),
    ("7:00", "07:00"),
    ("06:30", "06:30"),
])
def test_a_time_of_day_is_understood_however_the_file_wrote_it(written: object, read: str) -> None:
    from gorgona.config.schema import QuietHours

    assert QuietHours(start=written).start == read  # type: ignore[arg-type]
