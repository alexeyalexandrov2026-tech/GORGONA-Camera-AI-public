"""The owner teaches the threat assessment: "not a threat" / "a threat" on an event.

Like events - same camera, kind, place and mode, within an hour of the time of day - are weighed by
the verdicts from then on. "Not a threat" never counts while nobody is home.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from gorgona.api.hub import EventHub
from gorgona.api.server import create_app
from gorgona.api.state import ApiState
from gorgona.config.schema import AppConfig, CameraConfig, SecurityConfig
from gorgona.core.types import BBox, Event, EventType, Severity
from gorgona.pipeline.threat import ThreatAssessor
from gorgona.service.remote import RemoteBoundary
from gorgona.service.security import SecurityState
from gorgona.storage.db import EventStore
from tests.test_api import TOKEN_ENV, _request
from tests.test_owner_access import _owner_check, _session

OWNER = {"x-gorgona-token": "s3cret", "authorization": "Bearer s3cret"}
POOL = CameraConfig(id="backyard", name="Backyard (pool)", kind="synthetic", role="private")


def person(at_ms: int | None = None) -> Event:
    return Event(camera_id="backyard", camera_name="Backyard (pool)",
                 type=EventType.PERSON_DETECTED, severity=Severity.HIGH,
                 started_wall_ms=at_ms or int(time.time() * 1000), confidence=0.9,
                 object_class="person", bbox=BBox(1, 1, 5, 5))


_ids = iter(range(10**6))


def verdict(store: EventStore, verdict: str, mode: str = "night", hour: int | None = None,
            kind: str = "person", role: str = "private") -> None:
    store.set_feedback({"event_id": f"e{next(_ids)}", "camera_id": "backyard", "kind": kind,
                        "role": role, "mode": mode,
                        "hour": time.localtime().tm_hour if hour is None else hour,
                        "verdict": verdict, "created_wall_ms": int(time.time() * 1000)})


def assessed(store: EventStore, tmp_path: Path, mode: str) -> Any:
    security = SecurityState(tmp_path / "security.json", SecurityConfig(schedule=False))
    security.set_mode(mode)
    return ThreatAssessor(security, store=store).assess(person(), POOL)[0]


def test_what_the_owner_calls_harmless_counts_less_next_time(store: EventStore,
                                                            tmp_path: Path) -> None:
    before = assessed(store, tmp_path, "night")
    verdict(store, "benign")
    verdict(store, "benign")
    after = assessed(store, tmp_path, "night")
    assert after.score == before.score - 20
    assert "you marked 2 like this as not a threat" in after.reasons
    for _ in range(3):
        verdict(store, "benign")
    assert assessed(store, tmp_path, "night").score == before.score - 30, "never more than 30"


def test_harmless_habits_never_count_while_nobody_is_home(store: EventStore,
                                                         tmp_path: Path) -> None:
    before = assessed(store, tmp_path, "away")
    verdict(store, "benign", mode="away")
    assert assessed(store, tmp_path, "away").score == before.score


def test_what_the_owner_calls_a_threat_counts_more_even_when_away(store: EventStore,
                                                                  tmp_path: Path) -> None:
    before = assessed(store, tmp_path, "away")
    verdict(store, "threat", mode="away")
    after = assessed(store, tmp_path, "away")
    assert after.score == before.score + 10
    assert "you marked 1 like this as a threat" in after.reasons


def test_only_like_events_are_weighed(store: EventStore, tmp_path: Path) -> None:
    before = assessed(store, tmp_path, "night")
    far = (time.localtime().tm_hour + 6) % 24
    verdict(store, "benign", hour=far)  # another time of day
    verdict(store, "benign", kind="vehicle")
    verdict(store, "benign", role="perimeter")
    verdict(store, "benign", mode="home")
    assert assessed(store, tmp_path, "night").score == before.score


# -- through the API and the owner's phone -----------------------------------------------------
@pytest.fixture
def api(data_paths: Any, store: EventStore,
        monkeypatch: pytest.MonkeyPatch) -> tuple[Any, ApiState]:
    monkeypatch.setenv(TOKEN_ENV, "s3cret")
    cfg = AppConfig.model_validate(yaml.safe_load(
        "cameras:\n- {id: backyard, name: Backyard (pool), kind: synthetic, role: private}\n"))
    state = ApiState(config=cfg, paths=data_paths, store=store, hub=EventHub())
    return create_app(state), state


def stored(store: EventStore, *, threat: bool = True) -> Event:
    ev = person()
    if threat:
        ev.metadata["threat"] = {"level": "high", "score": 70, "reasons": [], "mode": "night",
                                 "muted": False, "kind": "person", "role": "private"}
    store.insert(ev, created_wall_ms=ev.started_wall_ms)
    return ev


async def test_the_verdict_is_saved_and_can_be_taken_back(api: Any) -> None:
    app, state = api
    ev = stored(state.store)
    r = await _request(app, f"/api/events/{ev.event_id}/feedback", method="POST", headers=OWNER,
                       payload={"verdict": "benign"})
    assert r.status_code == 200 and r.json()["verdict"] == "benign"
    assert state.store.get(ev.event_id)["metadata"]["feedback"] == "benign"  # type: ignore[index]
    saved = state.store.feedback_for("backyard", 0)
    assert [(f["kind"], f["role"], f["mode"], f["verdict"]) for f in saved] == [
        ("person", "private", "night", "benign")]
    r = await _request(app, f"/api/events/{ev.event_id}/feedback", method="POST", headers=OWNER,
                       payload={"verdict": None})
    assert r.status_code == 200 and state.store.feedback_for("backyard", 0) == []


async def test_an_event_without_a_level_cannot_be_judged(api: Any) -> None:
    app, state = api
    ev = stored(state.store, threat=False)
    r = await _request(app, f"/api/events/{ev.event_id}/feedback", method="POST", headers=OWNER,
                       payload={"verdict": "threat"})
    assert r.status_code == 409


async def test_from_the_internet_the_owner_judges_and_a_visitor_cannot(api: Any) -> None:
    app, state = api
    ev = stored(state.store)
    _, visitor = state.auth.create_guest_token("Grandma")  # type: ignore[union-attr]
    _, mine = state.auth.create_guest_token("My phone", owner=True)  # type: ignore[union-attr]
    remote = RemoteBoundary(app, _owner_check(state))
    as_visitor = await _session(app, visitor)
    r = await _request(remote, f"/api/events/{ev.event_id}/feedback", method="POST",
                       headers=as_visitor, payload={"verdict": "benign"}, scheme="https")
    assert r.status_code == 403
    as_owner = await _session(app, mine)
    r = await _request(remote, f"/api/events/{ev.event_id}/feedback", method="POST",
                       headers=as_owner, payload={"verdict": "benign"}, scheme="https")
    assert r.status_code == 200
