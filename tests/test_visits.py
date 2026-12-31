"""Visits: somebody crossing several cameras is one happening, and one alert per kind of thing.

The events stay separate - each camera's pictures and clip are evidence of their own - but share
a visit id; the dispatcher sends the first person of a visit, not the second and third.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gorgona.api.hub import EventHub
from gorgona.api.server import create_app
from gorgona.api.state import ApiState
from gorgona.core.types import Event, EventType, Severity
from gorgona.pipeline.visits import VisitTracker
from gorgona.storage.db import EventStore
from tests.test_alerting import drain, make_dispatcher
from tests.test_api import TOKEN_ENV, _request, add_event

T0 = 1_790_000_000_000  # some September evening, in wall-clock milliseconds


def _event(camera: str, at_s: float, kind: EventType = EventType.PERSON_DETECTED,
           confidence: float = 0.9) -> Event:
    return Event(camera_id=camera, camera_name=camera.title(), type=kind,
                 severity=Severity.HIGH, started_wall_ms=T0 + int(at_s * 1000),
                 confidence=confidence, object_class="person")


# -- the tracker ---------------------------------------------------------------------------------
def test_one_walk_past_three_cameras_is_one_visit() -> None:
    visits = VisitTracker(gap_s=90, max_s=600)
    walk = [_event("driveway", 0), _event("side", 40), _event("garden", 100)]
    ids = {visits.assign(ev) for ev in walk}
    assert len(ids) == 1 and None not in ids
    assert all(ev.visit_id == walk[0].visit_id for ev in walk)


def test_a_pause_longer_than_the_gap_starts_a_new_visit() -> None:
    visits = VisitTracker(gap_s=90, max_s=600)
    first, later = _event("driveway", 0), _event("driveway", 91)
    assert visits.assign(first) != visits.assign(later)


def test_a_cat_about_all_evening_is_not_one_visit() -> None:
    visits = VisitTracker(gap_s=90, max_s=600)
    ids = [visits.assign(_event("garden", minute * 60, EventType.ANIMAL_DETECTED))
           for minute in range(25)]
    assert len(set(ids)) == 3, "cut every ten minutes"


def test_a_car_and_the_person_getting_out_share_the_visit() -> None:
    visits = VisitTracker(gap_s=90, max_s=600)
    car = _event("driveway", 0, EventType.VEHICLE_DETECTED)
    person = _event("front door", 30)
    assert visits.assign(car) == visits.assign(person)


def test_a_camera_going_offline_is_nobodys_visit() -> None:
    visits = VisitTracker(gap_s=90, max_s=600)
    offline = _event("garden", 0, EventType.CAMERA_OFFLINE)
    assert visits.assign(offline) is None and offline.visit_id is None


def test_a_gap_of_zero_turns_visits_off() -> None:
    visits = VisitTracker(gap_s=0, max_s=600)
    ev = _event("driveway", 0)
    assert visits.assign(ev) is None and ev.visit_id is None


def test_a_report_arriving_long_after_its_moment_does_not_split_the_visit() -> None:
    visits = VisitTracker(gap_s=90, max_s=600)
    first = visits.assign(_event("driveway", 1000))
    stale = visits.assign(_event("side", 700))  # a camera that reported five minutes late
    assert stale != first
    assert visits.assign(_event("garden", 1050)) == first


# -- the dispatcher ------------------------------------------------------------------------------
def _in_visit(ev: Event, visit_id: str = "v1") -> Event:
    ev.visit_id = visit_id
    return ev


def test_one_visit_alerts_once_for_each_kind_of_thing() -> None:
    disp = make_dispatcher(cooldown_s=0)
    for ev in (_event("driveway", 0), _event("side", 40), _event("garden", 100),
               _event("driveway", 5, EventType.VEHICLE_DETECTED)):
        disp.dispatch(_in_visit(ev), None)
    sent = drain(disp)
    assert [p.event.camera_id for p in sent] == ["driveway", "driveway"]
    assert {p.event.type for p in sent} == {EventType.PERSON_DETECTED,
                                            EventType.VEHICLE_DETECTED}


def test_the_next_visit_alerts_again() -> None:
    disp = make_dispatcher(cooldown_s=0)
    disp.dispatch(_in_visit(_event("driveway", 0), "v1"), None)
    disp.dispatch(_in_visit(_event("driveway", 200), "v2"), None)
    assert len(drain(disp)) == 2


def test_an_event_held_back_does_not_use_up_the_visits_alert() -> None:
    """Below the confidence bar nothing is sent, so the next, surer sighting must be."""
    disp = make_dispatcher(cooldown_s=0, min_confidence=0.5)
    disp.dispatch(_in_visit(_event("driveway", 0, confidence=0.3)), None)
    disp.dispatch(_in_visit(_event("side", 20, confidence=0.8)), None)
    assert [p.event.camera_id for p in drain(disp)] == ["side"]


def test_an_alert_lost_to_a_full_queue_does_not_use_up_the_visit() -> None:
    import queue

    disp = make_dispatcher(cooldown_s=0)
    disp._q = queue.Queue(maxsize=1)
    disp._q.put_nowait(SimpleNamespace())  # something else already waiting
    disp.dispatch(_in_visit(_event("driveway", 0)), None)
    drain(disp)
    disp.dispatch(_in_visit(_event("side", 20)), None)
    assert [p.event.camera_id for p in drain(disp)] == ["side"]


def test_two_cameras_seeing_one_person_at_once_send_one_alert() -> None:
    """Overlapping views report in the same instant, each from its own thread."""
    disp = make_dispatcher(cooldown_s=0)
    cameras = [f"cam{i}" for i in range(8)]
    start = threading.Barrier(len(cameras))

    def report(camera: str) -> None:
        ev = _in_visit(_event(camera, 0))
        start.wait()
        disp.dispatch(ev, None)

    threads = [threading.Thread(target=report, args=(c,)) for c in cameras]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(drain(disp)) == 1


def test_events_without_a_visit_alert_as_before() -> None:
    disp = make_dispatcher(cooldown_s=0)
    disp.dispatch(_event("driveway", 0), None)
    disp.dispatch(_event("side", 40), None)
    assert len(drain(disp)) == 2


# -- the pipeline --------------------------------------------------------------------------------
def test_the_pipeline_files_each_event_under_its_visit_before_storing_and_alerting(
    app_config: Any, camera_config: Any, store: EventStore
) -> None:
    from gorgona.pipeline.engine import CameraPipeline

    alerted: list[Event] = []
    pipe = CameraPipeline(app_config, camera_config, None,
                          SimpleNamespace(trigger=lambda *a: None),
                          alert_sink=lambda ev, snap: alerted.append(ev), store=store,
                          visits=VisitTracker(gap_s=90, max_s=600))
    first, second = _event("cam1", 0), _event("cam1", 30)
    pipe._on_event(first, None, [])
    pipe._on_event(second, None, [])
    assert first.visit_id and first.visit_id == second.visit_id
    assert [ev.visit_id for ev in alerted] == [first.visit_id] * 2
    stored = store.get(second.event_id)
    assert stored is not None and stored["visit_id"] == first.visit_id


# -- storage and the event card -------------------------------------------------------------------
def test_a_visits_events_come_back_in_order(store: EventStore) -> None:
    for camera, at_s in (("garden", 100), ("driveway", 0), ("side", 40)):
        store.insert(_in_visit(_event(camera, at_s)), created_wall_ms=T0)
    store.insert(_in_visit(_event("street", 50), "another"), created_wall_ms=T0)
    assert [r["camera_id"] for r in store.list_visit("v1")] == ["driveway", "side", "garden"]
    assert store.list_visit("") == []


def test_a_database_from_before_visits_gains_the_column(tmp_path: Path) -> None:
    db = tmp_path / "events.db"
    old = sqlite3.connect(db)
    old.execute("CREATE TABLE events (event_id TEXT PRIMARY KEY, camera_id TEXT NOT NULL, "
                "camera_name TEXT NOT NULL, type TEXT NOT NULL, severity TEXT NOT NULL, "
                "status TEXT NOT NULL, started_wall_ms INTEGER NOT NULL, ended_wall_ms INTEGER, "
                "confidence REAL NOT NULL DEFAULT 0, object_class TEXT, track_id INTEGER, "
                "zone TEXT, bbox TEXT, snapshot_path TEXT, clip_path TEXT, before_path TEXT, "
                "after_path TEXT, metadata TEXT, created_wall_ms INTEGER NOT NULL)")
    old.execute("INSERT INTO events (event_id, camera_id, camera_name, type, severity, status, "
                "started_wall_ms, created_wall_ms) VALUES ('old1', 'cam1', 'Cam One', "
                "'person_detected', 'high', 'closed', 1, 1)")
    old.commit()
    old.close()
    store = EventStore(db)
    try:
        assert store.get("old1")["visit_id"] is None  # type: ignore[index]
        store.insert(_in_visit(_event("driveway", 0)), created_wall_ms=T0)
        assert len(store.list_visit("v1")) == 1
    finally:
        store.close()


@pytest.fixture
def app(app_config: Any, data_paths: Any, store: EventStore,
        monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.delenv(TOKEN_ENV, raising=False)  # no dashboard token: no sign-in needed
    return create_app(ApiState(config=app_config, paths=data_paths, store=store, hub=EventHub()))


async def test_the_event_card_lists_the_rest_of_its_visit(app: Any, store: EventStore) -> None:
    walk = [_in_visit(_event(camera, at_s)) for camera, at_s in
            (("driveway", 0), ("side", 40), ("garden", 100))]
    for ev in walk:
        store.insert(ev, created_wall_ms=T0)
    body = (await _request(app, f"/api/events/{walk[1].event_id}")).json()
    assert body["visit_id"] == "v1"
    assert [o["camera_name"] for o in body["visit_events"]] == ["Driveway", "Garden"]
    assert set(body["visit_events"][0]) == {"event_id", "camera_name", "type",
                                            "started_wall_ms", "object_class", "summary",
                                            "dwell_s", "threat_level"}
    alone = add_event(store)
    assert (await _request(app, f"/api/events/{alone.event_id}")).json()["visit_events"] == []
