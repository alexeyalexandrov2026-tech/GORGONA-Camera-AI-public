"""What people do, not only that they are there: lingering, and going deeper in.

A person already reported is followed: staying ``loiter_s`` in one place is reported once as
lingering, and crossing into a more sensitive zone (the perimeter, then the back door) is reported
there too, cooldown or not. The threat assessment decides what either is worth.
"""

from __future__ import annotations

import numpy as np

from gorgona.config.schema import CameraConfig, ZoneConfig
from gorgona.core.types import BBox, EventType, Frame, Track
from tests.test_events import FRAME_H, FRAME_W, Collector, build_engine

LEFT = [(0.0, 0.0), (0.5, 0.0), (0.5, 1.0), (0.0, 1.0)]
RIGHT = [(0.5, 0.0), (1.0, 0.0), (1.0, 1.0), (0.5, 1.0)]
IN_LEFT = (10.0, 10.0, 60.0, 120.0)  # centre (35, 65)
IN_RIGHT = (200.0, 10.0, 250.0, 120.0)  # centre (225, 65)
CAM = CameraConfig(id="cam1", name="Cam One", kind="synthetic", role="perimeter")


def frame() -> Frame:
    return Frame(camera_id="cam1", seq=1, image=np.zeros((FRAME_H, FRAME_W, 3), np.uint8),
                 monotonic_ts=0.0, wall_ms=0)


def track(first: float, last: float, box: tuple[float, float, float, float] = IN_LEFT,
          label: str = "person") -> Track:
    return Track(track_id=7, label=label, bbox=BBox(*box), confidence=0.9, first_monotonic=first,
                 last_monotonic=last, hits=10, confirmed=True)


def engine(collector: Collector, zones: list[ZoneConfig] | None = None, loiter: float = 30.0):  # type: ignore[no-untyped-def]
    built = build_engine(CAM, collector, zones=zones)
    built._loiter_s = lambda: loiter
    return built


def test_somebody_staying_is_reported_once_as_lingering() -> None:
    collector = Collector()
    eng = engine(collector)
    eng.process_tracks([track(0, 1)], [], frame())
    eng.process_tracks([track(0, 20)], [], frame())
    assert collector.types == [EventType.PERSON_DETECTED]
    eng.process_tracks([track(0, 31)], [], frame())
    eng.process_tracks([track(0, 90)], [], frame())
    assert collector.types == [EventType.PERSON_DETECTED, EventType.LOITERING]
    lingering = collector.events[-1]
    assert lingering.metadata["dwell_s"] == 31 and lingering.object_class == "person"


def test_a_parked_car_is_never_lingering() -> None:
    collector = Collector()
    eng = engine(collector)
    for last in (1, 40, 400):
        eng.process_tracks([track(0, last, label="car")], [], frame())
    assert EventType.LOITERING not in collector.types


def test_nobody_lingers_in_the_street() -> None:
    collector = Collector()
    street = ZoneConfig(name="Street", polygon=LEFT, role="street")
    eng = engine(collector, zones=[street])
    for last in (1, 40, 90):
        eng.process_tracks([track(0, last)], [], frame())
    assert EventType.LOITERING not in collector.types


def moving(first: float, last: float, x: float, label: str = "person",
           height: float = 110.0) -> Track:
    return Track(track_id=7, label=label, bbox=BBox(x, 10.0, x + 50.0, 10.0 + height),
                 confidence=0.9, first_monotonic=first, last_monotonic=last, hits=10,
                 confirmed=True)


def test_somebody_running_is_reported_once() -> None:
    collector = Collector()
    eng = engine(collector)
    x = 0.0
    for step in range(12):  # three looks a second, 80 px a look: over two heights a second
        eng.process_tracks([moving(0, step / 3, x)], [], frame())
        x += 80.0 if x < 200 else -80.0  # back and forth across the frame
    assert collector.types.count(EventType.RUNNING) == 1
    running = next(e for e in collector.events if e.type is EventType.RUNNING)
    assert running.metadata["speed"] >= 1.8


def test_somebody_walking_is_not_running() -> None:
    collector = Collector()
    eng = engine(collector)
    for step in range(12):  # 25 px a look: under one height a second
        eng.process_tracks([moving(0, step / 3, 25.0 * step)], [], frame())
    assert EventType.RUNNING not in collector.types


def vehicle(first: float, last: float, x: float) -> Track:
    return Track(track_id=9, label="car", bbox=BBox(x, 60.0, x + 90.0, 120.0), confidence=0.9,
                 first_monotonic=first, last_monotonic=last, hits=10, confirmed=True)


def test_a_car_that_drove_in_and_stays_is_reported_as_stopped() -> None:
    collector = Collector()
    eng = engine(collector)
    eng._stopped_s = lambda: 60.0
    eng.process_tracks([vehicle(0, 1, 0.0)], [], frame())  # reported as it drives in
    eng.process_tracks([vehicle(0, 3, 100.0)], [], frame())  # still moving
    for last in (10, 40, 62):
        eng.process_tracks([vehicle(0, last, 101.0)], [], frame())  # parked, a pixel of wobble
    assert collector.types.count(EventType.VEHICLE_STOPPED) == 0, "not a minute yet"
    eng.process_tracks([vehicle(0, 75, 100.5)], [], frame())
    assert collector.types.count(EventType.VEHICLE_STOPPED) == 1
    stopped = next(e for e in collector.events if e.type is EventType.VEHICLE_STOPPED)
    assert stopped.metadata["stopped_s"] >= 60 and stopped.object_class == "car"
    eng.process_tracks([vehicle(0, 200, 100.0)], [], frame())
    assert collector.types.count(EventType.VEHICLE_STOPPED) == 1, "once per car"


def test_going_deeper_in_is_reported_again_even_inside_the_cooldown() -> None:
    collector = Collector()
    zones = [ZoneConfig(name="Drive", polygon=LEFT, role="perimeter"),
             ZoneConfig(name="Back door", polygon=RIGHT, role="entry")]
    eng = build_engine(CAM, collector, zones=zones, cooldown_s=300.0)
    eng.process_tracks([track(0, 1, IN_LEFT)], [], frame())
    eng.process_tracks([track(0, 3, IN_RIGHT)], [], frame())
    assert collector.types == [EventType.PERSON_DETECTED, EventType.PERSON_DETECTED]
    assert [e.zone for e in collector.events] == ["Drive", "Back door"]
    assert collector.events[1].metadata == {"went_deeper": True}
    eng.process_tracks([track(0, 5, IN_LEFT)], [], frame())  # back out again: nothing new
    assert len(collector.events) == 2
