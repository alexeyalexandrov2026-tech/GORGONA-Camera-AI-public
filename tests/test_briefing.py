"""The morning report: what the night brought, in a few lines, once a day.

It reads what is already stored - threat levels, visits, plates, cameras dropping - and says it
like a night guard handing over: visits, the serious ones with their reasons, the household's and
unknown cars, cameras that went away, and anything that needs the owner.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from gorgona.ai.briefing import BriefingScheduler, build_report, report_event
from gorgona.config.schema import KnownPlate, SecurityConfig
from gorgona.core.types import Event, EventType, Severity
from gorgona.service.security import SecurityState
from gorgona.storage.db import EventStore
from tests.test_alerting import drain, make_dispatcher

NOW = int(time.time() * 1000)


def put(store: EventStore, kind: EventType, minutes_ago: float, *, camera: str = "Backyard (pool)",
        level: str | None = None, reasons: tuple[str, ...] = (), plate: str | None = None,
        visit: str | None = None) -> Event:
    metadata: dict[str, Any] = {}
    if level:
        metadata["threat"] = {"level": level, "score": 70, "reasons": list(reasons),
                              "mode": "night", "muted": False}
    if plate:
        metadata["objects"] = [{"label": "car", "plate": plate}]
    ev = Event(camera_id=camera.lower().split()[0], camera_name=camera, type=kind,
               severity=Severity.WARNING, started_wall_ms=NOW - int(minutes_ago * 60_000),
               metadata=metadata, visit_id=visit)
    store.insert(ev, created_wall_ms=ev.started_wall_ms)
    return ev


def test_a_quiet_night_says_so(store: EventStore) -> None:
    report = build_report(store, SecurityConfig(), until_ms=NOW)
    assert report.title == "Overnight: no event data"
    assert report.lines[0].endswith("no visits recorded")
    assert any("continuity unverified" in line for line in report.lines)


def test_the_night_is_told_like_a_guard_would(store: EventStore) -> None:
    put(store, EventType.PERSON_DETECTED, 300, level="high", visit="v1",
        reasons=("in a private area", "night", "stayed 45 s"))
    put(store, EventType.PERSON_DETECTED, 299, camera="Driveway", level="medium", visit="v1")
    put(store, EventType.VEHICLE_DETECTED, 200, camera="Driveway", level="none", plate="93T6CY")
    put(store, EventType.VEHICLE_DETECTED, 100, camera="Driveway", level="none", plate="ABC1234")
    put(store, EventType.CAMERA_OFFLINE, 50, camera="Garden")
    put(store, EventType.PERSON_DETECTED, 13 * 60, level="critical")  # yesterday: not tonight
    security = SecurityConfig(known_plates=[KnownPlate(plate="93TGCY", name="Family")])
    report = build_report(store, security, until_ms=NOW, health=[
        {"name": "backup:dropbox", "status": "degraded", "detail": "Dropbox is not running"},
        {"name": "remote:https", "status": "unknown", "detail": ""},  # not checked yet
        {"name": "camera:garden", "status": "down", "detail": "no frames"}])
    assert not any("remote:https" in line for line in report.lines)
    assert report.title == "Overnight: 2 threats (highest HIGH)" and report.highest == "high"
    assert report.lines[0].endswith("3 visits: 2 people, 2 vehicles")
    assert any("Backyard (pool): HIGH — in a private area · night · stayed 45 s" in line
               for line in report.lines)
    assert "Cars — household: Family (1x); unknown plates: ABC1234" in report.lines
    assert "Cameras lost: Garden (1 time)" in report.lines
    assert "Needs you: backup:dropbox — Dropbox is not running" in report.lines
    assert not any("camera:garden" in line for line in report.lines), "cameras are said above"


def test_the_report_goes_out_once_a_day_and_not_again_after_a_restart(
    store: EventStore, tmp_path: Path
) -> None:
    security = SecurityState(tmp_path / "security.json", SecurityConfig(briefing_at="07:00"))
    sent: list[Event] = []
    scheduler = BriefingScheduler(store, security, sent.append, tmp_path / "briefing.json")
    at = lambda hhmm: time.strptime(f"2026-09-24 {hhmm}", "%Y-%m-%d %H:%M")  # noqa: E731
    assert scheduler.run_once(at("06:59")) is None
    event = scheduler.run_once(at("07:00"))
    assert event is not None and sent == [event] and event.type is EventType.DAILY_REPORT
    assert store.list(type="daily_report")[0]["metadata"]["title"] == event.metadata["title"]
    restarted = BriefingScheduler(store, security, sent.append, tmp_path / "briefing.json")
    assert restarted.run_once(at("09:30")) is None and len(sent) == 1
    assert json.loads((tmp_path / "briefing.json").read_text())["date"] == "2026-09-24"


def test_switched_off_it_stays_quiet(store: EventStore, tmp_path: Path) -> None:
    security = SecurityState(tmp_path / "security.json", SecurityConfig(briefing=False))
    scheduler = BriefingScheduler(store, security, lambda e: None, tmp_path / "briefing.json")
    assert scheduler.run_once(time.strptime("2026-09-24 08:00", "%Y-%m-%d %H:%M")) is None


def test_the_report_reaches_every_channel_whatever_its_level(store: EventStore) -> None:
    disp = make_dispatcher(min_threat="critical", quiet_hours={"enabled": True, "start": "00:00",
                                                               "end": "23:59"})
    event = report_event(build_report(store, SecurityConfig(), until_ms=NOW))
    disp.send_report(event)
    payload = drain(disp)[0]
    assert payload.title == "Overnight: no event data" and "no visits recorded" in payload.body
    fake = disp._routes[0].notifier
    disp._routes[0].toggle.min_severity = "critical"  # a channel for critical alerts only...
    disp._deliver(payload)
    assert fake.sent == [payload], "...still gets the report"


def test_an_escalation_says_which_way_the_visit_came() -> None:
    disp = make_dispatcher(cooldown_s=0, min_threat="medium")
    ev = Event(camera_id="backyard", camera_name="Backyard (pool)",
               type=EventType.PERSON_DETECTED, severity=Severity.HIGH, started_wall_ms=NOW,
               confidence=0.9, object_class="person", metadata={
                   "threat": {"level": "high", "reasons": ["night"], "muted": False},
                   "visit_trail": ["Driveway", "Driveway", "Backyard (pool)"]})
    disp.dispatch(ev, None)
    assert "Route: Driveway → Backyard (pool)" in drain(disp)[0].body.splitlines()
