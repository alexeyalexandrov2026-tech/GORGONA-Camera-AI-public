"""Habituation: places where a "person" stood still again and again, and what that changes.

The mailbox across the street, the plant at the edge of the driveway, leaves at the garden camera:
the detector sees a person there now and then, and it never goes anywhere. A place becomes known
after enough still sightings over enough time; there a human counts only once it walks.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from gorgona.config.schema import CameraConfig, EventsConfig
from gorgona.core.types import BBox, EventType, Frame
from gorgona.pipeline import places as pl
from gorgona.pipeline.events import EventEngine
from gorgona.pipeline.places import PlaceMemory
from gorgona.pipeline.zones import ZoneSet
from tests.test_events import Collector, make_track

CAM = CameraConfig(id="yard", name="Yard", kind="synthetic")
MAILBOX = BBox(300.0, 150.0, 316.0, 200.0)
HOUR = 3_600_000


def frame(wall_ms: int) -> Frame:
    return Frame("yard", 1, np.zeros((360, 640, 3), np.uint8), wall_ms / 1000, wall_ms)


def _learned(memory: PlaceMemory, box: BBox = MAILBOX, *, times: int = pl.KNOWN_SIGHTINGS,
             every_ms: int = HOUR // 2, start: int = 1_000_000) -> int:
    at = start
    for _ in range(times):
        memory.note_still(box, at)
        at += every_ms
    return at


def test_a_place_is_known_after_enough_still_sightings_over_enough_time() -> None:
    memory = PlaceMemory()
    at = _learned(memory, times=pl.KNOWN_SIGHTINGS - 1)
    assert not memory.known_at(MAILBOX, at), "one sighting short"
    memory.note_still(BBox(301, 151, 317, 202), at)  # the detector's box wobbles
    assert memory.known_at(MAILBOX, at)
    assert not memory.known_at(BBox(100, 100, 116, 150), at), "somewhere else"


def test_one_long_stay_is_not_a_habit() -> None:
    memory = PlaceMemory()
    at = _learned(memory, times=pl.KNOWN_SIGHTINGS * 2, every_ms=60_000)  # all within ten minutes
    assert not memory.known_at(MAILBOX, at)


def test_a_place_not_seen_for_a_week_is_forgotten() -> None:
    memory = PlaceMemory()
    at = _learned(memory)
    assert memory.known_at(MAILBOX, at)
    assert not memory.known_at(MAILBOX, at + pl.FORGET_MS + 1)


def test_the_memory_survives_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "places" / "yard.json"
    memory = PlaceMemory(path)
    at = _learned(memory)
    memory.save()
    again = PlaceMemory(path)
    assert again.known_at(MAILBOX, at)
    assert again.snapshot()[0]["count"] == pl.KNOWN_SIGHTINGS


def _engine(collector: Collector, memory: PlaceMemory) -> EventEngine:
    cfg = EventsConfig(person_min_confidence=0.3, confirm_frames=1, cooldown_s=0.0,
                       place_memory=True)
    return EventEngine(CAM, cfg, ZoneSet([], 640, 360), collector, places=memory)


def test_at_a_known_place_a_still_person_waits_and_a_walker_counts() -> None:
    memory = PlaceMemory()
    at = _learned(memory)
    collector = Collector()
    e = _engine(collector, memory)
    still = make_track(confidence=0.82, box=(300, 150, 316, 200))
    still.first_bbox = still.bbox
    still.recent = [0.8, 0.82, 0.81]  # strong and steady: without the memory it would count
    e.note_motion([MAILBOX])
    e.process_tracks([still], [], frame(wall_ms=at))
    assert collector.events == [], "the mailbox, strong as it looks, is a known still place"
    walker = make_track(track_id=2, confidence=0.82, box=(300, 150, 316, 200))
    walker.first_bbox = BBox(200.0, 150.0, 216.0, 200.0)  # came from further left
    walker.recent = [0.8, 0.82]
    e.note_motion([MAILBOX])
    e.process_tracks([still, walker], [], frame(wall_ms=at))
    assert collector.types == [EventType.PERSON_DETECTED], "whoever walked up to it counts"


def test_a_still_track_that_ends_teaches_the_place_and_a_walker_does_not() -> None:
    memory = PlaceMemory()
    e = _engine(Collector(), memory)
    post = make_track(confidence=0.34, box=(300, 150, 316, 200))
    post.first_bbox = post.bbox
    for _ in range(pl.STATIC_FRAMES):
        e.note_motion([])
        e.process_tracks([post], [], frame(wall_ms=5_000))
    walker = make_track(track_id=2, confidence=0.34, box=(400, 150, 416, 200))
    walker.first_bbox = BBox(100.0, 150.0, 116.0, 200.0)
    for _ in range(pl.STATIC_FRAMES):
        e.process_tracks([walker], [], frame(wall_ms=6_000))
    e.process_tracks([], [], frame(wall_ms=7_000))  # both tracks end
    places = memory.snapshot()
    assert len(places) == 1 and places[0]["count"] == 1
    assert places[0]["box"] == [300.0, 150.0, 316.0, 200.0]


def test_the_end_of_view_closes_the_tracks_still_open() -> None:
    memory = PlaceMemory()
    e = _engine(Collector(), memory)
    post = make_track(confidence=0.34, box=(300, 150, 316, 200))
    post.first_bbox = post.bbox
    for _ in range(pl.STATIC_FRAMES):
        e.process_tracks([post], [], frame(wall_ms=5_000))
    assert memory.snapshot() == []
    e.end_of_view(9_000)
    assert memory.snapshot()[0]["count"] == 1
