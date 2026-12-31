"""The threat assessment: how much a sighting matters, and why - the policy as scenarios.

Until 24 September every person was "high" and every car "warning": a passer-by and somebody by
the pool at two in the morning looked the same. These scenarios pin what a guard would say.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from gorgona.config.schema import CameraConfig, KnownPlate, SecurityConfig, ZoneConfig
from gorgona.core.types import BBox, Event, EventType, Severity
from gorgona.pipeline.threat import (
    Baseline,
    Sighting,
    ThreatAssessor,
    level_for,
    same_plate,
)
from gorgona.service.security import SecurityState

DRIVEWAY = CameraConfig(id="driveway", name="Driveway", kind="synthetic", role="perimeter")
POOL = CameraConfig(id="backyard", name="Backyard (pool)", kind="synthetic", role="private")


def security(tmp_path: Path, mode: str = "home", **config: Any) -> SecurityState:
    state = SecurityState(tmp_path / "security.json", SecurityConfig(**config))
    state.set_mode(mode)
    return state


def seen(camera: CameraConfig, kind: EventType = EventType.PERSON_DETECTED,
         plate: str | None = None, **meta: Any) -> Event:
    metadata: dict[str, Any] = dict(meta)
    if plate:
        metadata["objects"] = [{"label": "car", "plate": plate, "box": [1, 1, 5, 5],
                                "track_id": 1}]
    return Event(camera_id=camera.id, camera_name=camera.name, type=kind,
                 severity=Severity.HIGH, started_wall_ms=int(time.time() * 1000),
                 object_class="car" if kind is EventType.VEHICLE_DETECTED else "person",
                 bbox=BBox(1, 1, 5, 5), track_id=1, metadata=metadata)


def assess(state: SecurityState, ev: Event, camera: CameraConfig,
           visit: list[Sighting] | None = None, baseline: Baseline | None = None) -> Any:
    return ThreatAssessor(state, baseline).assess(ev, camera, visit)[0]


# -- the scenarios ------------------------------------------------------------------------------
def test_a_car_passing_the_driveway_while_the_family_is_home_is_nothing(tmp_path: Path) -> None:
    threat = assess(security(tmp_path, "home", schedule=False),
                    seen(DRIVEWAY, EventType.VEHICLE_DETECTED), DRIVEWAY)
    assert threat.level == "none"


def test_the_family_in_their_own_yard_by_day_is_logged_not_sent(tmp_path: Path) -> None:
    threat = assess(security(tmp_path, "home", schedule=False), seen(POOL), POOL)
    assert threat.level == "low"


def test_somebody_by_the_pool_at_night_is_high_and_lingering_there_critical(
    tmp_path: Path,
) -> None:
    state = security(tmp_path, "night")
    assert assess(state, seen(POOL), POOL).level == "high"
    lingering = seen(POOL, EventType.LOITERING, dwell_s=45)
    threat = assess(state, lingering, POOL)
    assert threat.level == "critical"
    assert "stayed 45 s" in threat.reasons and "night" in threat.reasons


def test_anyone_in_the_yard_while_nobody_is_home_confirmed_is_critical(tmp_path: Path) -> None:
    threat = assess(security(tmp_path, "away"), seen(POOL, verified=True), POOL)
    assert threat.level == "critical"
    assert {"nobody home", "confirmed on 1080p"} <= set(threat.reasons)


def test_a_stranger_on_the_driveway_at_night_is_worth_telling(tmp_path: Path) -> None:
    assert assess(security(tmp_path, "night"), seen(DRIVEWAY), DRIVEWAY).level == "medium"


def test_the_street_is_the_street_even_at_night(tmp_path: Path) -> None:
    camera = DRIVEWAY.model_copy(update={"zones": [ZoneConfig(name="Street", role="street",
                                                              polygon=[(0, 0), (1, 0), (1, 1)])]})
    ev = seen(camera)
    ev.zone = "Street"
    assert assess(security(tmp_path, "night"), ev, camera).level == "none"


def test_coming_in_from_the_driveway_to_the_back_counts(tmp_path: Path) -> None:
    state = security(tmp_path, "night")
    alone = assess(state, seen(POOL), POOL)
    after_driveway = assess(state, seen(POOL), POOL,
                            visit=[Sighting("Driveway", "perimeter", "person")])
    assert after_driveway.score == alone.score + 10
    assert "came in from Driveway" in after_driveway.reasons


def test_a_household_car_is_nothing_and_whoever_it_brings_counts_less(tmp_path: Path) -> None:
    state = security(tmp_path, "night", known_plates=[KnownPlate(plate="93TGCY", name="Family")])
    assessor = ThreatAssessor(state)
    car, sighting = assessor.assess(seen(DRIVEWAY, EventType.VEHICLE_DETECTED, plate="93T6CY"),
                                    DRIVEWAY)  # one letter misread by the plate reader
    assert car.level == "none" and "household car: Family" in car.reasons
    assert sighting.household_car
    person, _ = assessor.assess(seen(DRIVEWAY), DRIVEWAY, [sighting])
    assert "arrived with a household car" in person.reasons
    assert person.score == assess(state, seen(DRIVEWAY), DRIVEWAY).score - 20


def test_an_unknown_car_that_keeps_coming_back_counts_more(tmp_path: Path) -> None:
    assessor = ThreatAssessor(security(tmp_path, "night"))
    scores = [assessor.assess(seen(DRIVEWAY, EventType.VEHICLE_DETECTED, plate="ABC1234"),
                              DRIVEWAY)[0] for _ in range(3)]
    assert scores[1].score == scores[0].score + 15
    assert "same car 3 times in an hour" in scores[2].reasons


def test_mode_off_still_weighs_but_mutes(tmp_path: Path) -> None:
    threat = assess(security(tmp_path, "off"), seen(POOL), POOL)
    assert threat.muted and threat.mode == "off" and threat.level == "low"


def test_the_unusual_needs_history_first(tmp_path: Path) -> None:
    class Store:
        def __init__(self, counts: dict[tuple[str, str, int], int]) -> None:
            self.counts = counts

        def hourly_counts(self, since_ms: int) -> dict[tuple[str, str, int], int]:
            return self.counts

    hour = time.localtime().tm_hour
    busy_by_day = {("backyard", "person_detected", (hour + 12) % 24): 30}
    state = security(tmp_path, "night")
    threat = assess(state, seen(POOL), POOL, baseline=Baseline(Store(busy_by_day)))  # type: ignore[arg-type]
    assert "unusual here at this hour" in threat.reasons
    new_house = {("backyard", "person_detected", (hour + 12) % 24): 3}
    threat = assess(state, seen(POOL), POOL, baseline=Baseline(Store(new_house)))  # type: ignore[arg-type]
    assert "unusual here at this hour" not in threat.reasons


@pytest.mark.parametrize(("score", "level"), [(0, "none"), (24, "none"), (25, "low"),
                                               (50, "medium"), (65, "high"), (80, "critical")])
def test_levels(score: int, level: str) -> None:
    assert level_for(score) == level


@pytest.mark.parametrize(("a", "b", "same"), [
    ("93TGCY", "93TGCY", True), ("93TGCY", "93T6CY", True), ("93TGCY", "93TGC", True),
    ("93TGCY", "93TXXY", False), ("AB12", "AB13", False), ("93-tg cy", "93TGCY", True),
])
def test_plates_match_through_one_reading_error(a: str, b: str, same: bool) -> None:
    assert same_plate(a, b) is same


# -- the mode --------------------------------------------------------------------------------------
def test_home_turns_to_night_by_the_schedule_and_away_stays_away(tmp_path: Path) -> None:
    state = security(tmp_path, "home", night_start="23:00", night_end="06:00")
    at = lambda hhmm: time.strptime(f"2026-09-24 {hhmm}", "%Y-%m-%d %H:%M")  # noqa: E731
    assert state.effective(at("02:00")) == "night"
    assert state.effective(at("12:00")) == "home"
    state.set_mode("away")
    assert state.effective(at("02:00")) == "away"


def test_the_mode_survives_a_restart_and_a_damaged_file_falls_back(tmp_path: Path) -> None:
    security(tmp_path, "away")
    assert SecurityState(tmp_path / "security.json", SecurityConfig()).mode == "away"
    (tmp_path / "security.json").write_text("{not json", encoding="utf-8")
    assert SecurityState(tmp_path / "security.json", SecurityConfig()).mode == "home"
    with pytest.raises(ValueError):
        SecurityState(tmp_path / "security.json", SecurityConfig()).set_mode("party")
    state = SecurityState(tmp_path / "security.json", SecurityConfig())
    state.set_mode("night")
    assert json.loads((tmp_path / "security.json").read_text())["mode"] == "night"
