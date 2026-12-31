"""The threat level at work: which alerts go out, what they say, where it is stored and set.

Below ``alerts.min_threat`` a sighting is recorded, not sent; mode "off" sends nothing; a visit that
gets worse alerts again even inside the cooldown. The mode is set from the dashboard or the owner's
phone through the internet; the settings are saved to gorgona.yaml.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from gorgona.api.hub import EventHub
from gorgona.api.server import create_app
from gorgona.api.state import ApiState
from gorgona.config.schema import AppConfig, SecurityConfig
from gorgona.core.types import BBox, Event, EventType, Severity
from gorgona.pipeline.threat import ThreatAssessor
from gorgona.service.control import CameraController
from gorgona.service.remote import RemoteBoundary
from gorgona.service.security import SecurityState
from gorgona.storage.db import EventStore
from tests.test_alerting import drain, make_dispatcher
from tests.test_api import TOKEN_ENV, _request
from tests.test_owner_access import _owner_check, _session

OWNER = {"x-gorgona-token": "s3cret", "authorization": "Bearer s3cret"}


def weighed(level: str, *, camera: str = "cam1", visit: str | None = "v1",
            kind: EventType = EventType.PERSON_DETECTED, muted: bool = False,
            reasons: tuple[str, ...] = ("in a private area", "night")) -> Event:
    return Event(camera_id=camera, camera_name="Backyard (pool)", type=kind,
                 severity=Severity.HIGH, started_wall_ms=int(time.time() * 1000),
                 confidence=0.9, object_class="person", visit_id=visit,
                 metadata={"threat": {"level": level, "score": 70, "reasons": list(reasons),
                                      "mode": "night", "muted": muted}})


# -- the dispatcher ------------------------------------------------------------------------------
def test_below_the_owners_level_it_is_recorded_not_sent() -> None:
    disp = make_dispatcher(cooldown_s=0, min_threat="medium")
    disp.dispatch(weighed("low", visit=None), None)
    disp.dispatch(weighed("medium", visit=None, camera="cam2"), None)
    assert [p.event.camera_id for p in drain(disp)] == ["cam2"]


def test_mode_off_sends_nothing_however_serious() -> None:
    disp = make_dispatcher(cooldown_s=0, min_threat="low")
    disp.dispatch(weighed("critical", muted=True), None)
    assert drain(disp) == []


def test_a_visit_that_gets_worse_alerts_again_even_in_the_cooldown() -> None:
    disp = make_dispatcher(cooldown_s=300, min_threat="medium")
    disp.dispatch(weighed("medium"), None)
    disp.dispatch(weighed("medium"), None)  # the same visit, no worse: nothing new
    disp.dispatch(weighed("high"), None)  # reached the pool: that is news
    disp.dispatch(weighed("medium"), None)
    assert [p.event.metadata["threat"]["level"] for p in drain(disp)] == ["medium", "high"]


def test_the_alert_says_how_serious_and_why() -> None:
    disp = make_dispatcher(cooldown_s=0, min_threat="medium")
    disp.dispatch(weighed("high", reasons=("in a private area", "night", "stayed 45 s")), None)
    payload = drain(disp)[0]
    assert payload.title == "HIGH threat — Person detected · Backyard (pool)"
    assert payload.body.splitlines()[0] == "in a private area · night · stayed 45 s"


def test_events_without_an_assessment_alert_as_before() -> None:
    disp = make_dispatcher(cooldown_s=0)
    ev = weighed("none")
    ev.metadata = {}
    disp.dispatch(ev, None)
    assert len(drain(disp)) == 1


# -- storage -------------------------------------------------------------------------------------
def test_the_assessment_is_stored_and_threats_can_be_listed(store: EventStore) -> None:
    for i, level in enumerate(("none", "low", "medium", "critical")):
        ev = weighed(level, camera=f"cam{i}")
        store.insert(ev, created_wall_ms=ev.started_wall_ms)
        store.update_assessment(ev.event_id, "warning", level, ev.metadata)
    threats = store.list(min_threat="medium")
    assert sorted(r["threat_level"] for r in threats) == ["critical", "medium"]
    assert all(r["severity"] == "warning" for r in threats)
    assert len(store.list()) == 4
    assert store.search(terms=[], min_threat="critical")[0]["camera_id"] == "cam3"


def test_hourly_counts_feed_the_unusual(store: EventStore) -> None:
    ev = weighed("low")
    store.insert(ev, created_wall_ms=ev.started_wall_ms)
    hour = time.localtime(ev.started_wall_ms / 1000).tm_hour
    assert store.hourly_counts(0) == {("cam1", "person_detected", hour): 1}


# -- the pipeline ----------------------------------------------------------------------------------
def test_the_pipeline_weighs_an_event_before_it_alerts(app_config: Any, camera_config: Any,
                                                      store: EventStore, tmp_path: Path) -> None:
    from gorgona.pipeline.engine import CameraPipeline

    security = SecurityState(tmp_path / "security.json", SecurityConfig())
    security.set_mode("away")
    camera = camera_config.model_copy(update={"role": "private"})
    alerted: list[Event] = []
    pipe = CameraPipeline(app_config, camera, None, SimpleNamespace(trigger=lambda *a: None),
                          alert_sink=lambda ev, snap: alerted.append(ev), store=store,
                          threats=ThreatAssessor(security))
    ev = Event(camera_id="cam1", camera_name="Cam One", type=EventType.PERSON_DETECTED,
               severity=Severity.HIGH, started_wall_ms=int(time.time() * 1000),
               confidence=0.9, object_class="person", bbox=BBox(1, 1, 5, 5))
    pipe._on_event(ev, None, [])
    threat = alerted[0].metadata["threat"]
    assert (threat["level"], threat["mode"]) == ("high", "away")
    stored = store.get(ev.event_id)
    assert stored is not None and stored["threat_level"] == "high"
    assert stored["severity"] == "high" and stored["metadata"]["threat"]["score"] == 75


# -- the API and the owner's phone -----------------------------------------------------------------
CONFIG = """\
cameras: []
security:
  night_start: "23:00"   # the owner's own note
dashboard:
  port: 8765
"""


@pytest.fixture
def api(tmp_path: Path, data_paths: Any, store: EventStore,
        monkeypatch: pytest.MonkeyPatch) -> tuple[Any, ApiState, Path]:
    monkeypatch.setenv(TOKEN_ENV, "s3cret")
    (tmp_path / "config").mkdir()
    path = tmp_path / "config" / "gorgona.yaml"
    path.write_text(CONFIG, encoding="utf-8")
    cfg = AppConfig.model_validate(yaml.safe_load(CONFIG))
    cfg.root = tmp_path
    security = SecurityState(tmp_path / "security.json", cfg.security)
    state = ApiState(config=cfg, paths=data_paths, store=store, hub=EventHub(),
                     security=security)
    sup = SimpleNamespace(_cfg=cfg, _pipelines={}, _security=security,
                          restart_alerts=lambda: None)
    state.control = CameraController(sup)  # type: ignore[arg-type]
    return create_app(state), state, path


async def test_the_mode_is_set_and_the_settings_saved(api: Any) -> None:
    app, state, path = api
    r = await _request(app, "/api/security/mode", method="POST", headers=OWNER,
                       payload={"mode": "away"})
    assert r.status_code == 200 and r.json()["mode"] == "away" == r.json()["effective"]
    r = await _request(app, "/api/security", method="PATCH", headers=OWNER,
                       payload={"known_plates": [{"plate": "93 tgcy", "name": "Family"},
                                                 {"plate": "007123"}], "loiter_s": 45})
    assert r.status_code == 200, r.text
    assert r.json()["known_plates"][0] == {"plate": "93TGCY", "name": "Family"}
    text = path.read_text(encoding="utf-8")
    assert "# the owner's own note" in text
    saved = yaml.safe_load(text)["security"]
    assert saved["known_plates"][1]["plate"] == "007123", "digits stay a text, zeros and all"
    assert saved["loiter_s"] == 45 and state.security.config.loiter_s == 45
    bad = await _request(app, "/api/security/mode", method="POST", headers=OWNER,
                         payload={"mode": "party"})
    assert bad.status_code == 422


async def test_from_the_internet_the_owner_arms_the_house_and_a_visitor_cannot(api: Any) -> None:
    app, state, _ = api
    _, visitor = state.auth.create_guest_token("Grandma")  # type: ignore[union-attr]
    _, mine = state.auth.create_guest_token("My phone", owner=True)  # type: ignore[union-attr]
    remote = RemoteBoundary(app, _owner_check(state))
    as_visitor = await _session(app, visitor)
    r = await _request(remote, "/api/security/mode", method="POST", headers=as_visitor,
                       payload={"mode": "off"}, scheme="https")
    assert r.status_code == 403
    r = await _request(remote, "/api/security", headers=as_visitor, scheme="https")
    assert r.status_code == 403, "whether anybody is home is the owner's business"
    as_owner = await _session(app, mine)
    r = await _request(remote, "/api/security/mode", method="POST", headers=as_owner,
                       payload={"mode": "away"}, scheme="https")
    assert r.status_code == 200 and state.security.mode == "away"


def test_the_mode_file_is_written_whole(tmp_path: Path) -> None:
    """Two threads setting the mode at once never leave a half-written file."""
    security = SecurityState(tmp_path / "security.json", SecurityConfig())
    threads = [threading.Thread(target=security.set_mode, args=(mode,))
               for mode in ("away", "home", "night", "off") * 5]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert SecurityState(tmp_path / "security.json", SecurityConfig()).mode == security.mode
