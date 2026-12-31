"""Decoys that fooled the detector on 26 September: foliage at the lens, and car parts.

The garden's IR-lit leaves at the right border scored "person" 0.35-0.54 and passed, some through
the closer look; a car's rear corner scored "person" 0.52 and "hand" 0.83. A real person at the
driveway's border scored 0.63 and walked in. The examiner (345 episodes) chose
edge_strong_confidence 0.7: false alarms 9 -> 7, no real person lost.
"""

from __future__ import annotations

import numpy as np

from gorgona.config.schema import CameraConfig, EventsConfig
from gorgona.core.types import BBox, Detection, EventType, Frame
from gorgona.pipeline.engine import hands_on_bodies
from gorgona.pipeline.events import EventEngine
from gorgona.pipeline.zones import ZoneSet
from tests.test_events import Collector, make_track

CAM = CameraConfig(id="garden", name="Garden", kind="synthetic")
LEAVES = (598.0, 80.0, 640.0, 182.0)  # the right border of a 640x360 picture


def frame() -> Frame:
    return Frame("garden", 1, np.zeros((360, 640, 3), np.uint8), 0.0, 1)


def engine(collector: Collector, **rules: object) -> EventEngine:
    cfg = EventsConfig(person_min_confidence=0.3, confirm_frames=1, cooldown_s=0.0,
                       person_strong_frames=3, **rules)  # type: ignore[arg-type]
    return EventEngine(CAM, cfg, ZoneSet([], 640, 360), collector,
                       closer_look=lambda frame, box: 0.9)  # the closer look is fooled too


def swaying_leaves(e: EventEngine, confidence: float) -> None:
    leaves = make_track(confidence=confidence, box=LEAVES)
    leaves.first_bbox = leaves.bbox
    leaves.recent = [confidence] * 3
    e.note_motion([BBox(*LEAVES)])  # the wind moves them
    e.process_tracks([leaves], [], frame())


def test_leaves_at_the_border_are_no_person_unless_clearly_seen() -> None:
    collector = Collector()
    swaying_leaves(engine(collector, edge_strong_confidence=0.7), 0.54)
    assert collector.events == []
    collector = Collector()
    swaying_leaves(engine(collector, edge_strong_confidence=0.7), 0.35)
    assert collector.events == [], "the closer look is no proof at the border"
    collector = Collector()
    swaying_leaves(engine(collector, edge_strong_confidence=0.7), 0.82)
    assert [e.type for e in collector.events] == [EventType.PERSON_DETECTED]


def test_without_the_setting_the_border_is_like_anywhere() -> None:
    collector = Collector()
    swaying_leaves(engine(collector), 0.54)
    assert [e.type for e in collector.events] == [EventType.PERSON_DETECTED]


def test_somebody_walking_in_from_the_border_counts_as_anywhere() -> None:
    collector = Collector()
    e = engine(collector, edge_strong_confidence=0.7)
    walker = make_track(confidence=0.55, box=(560.0, 120.0, 610.0, 260.0))
    walker.first_bbox = BBox(600.0, 120.0, 640.0, 260.0)  # came in from the right border
    walker.bbox = BBox(420.0, 120.0, 470.0, 260.0)
    walker.recent = [0.55] * 3
    e.note_motion([walker.bbox])
    e.process_tracks([walker], [], frame())
    assert [ev.type for ev in collector.events] == [EventType.PERSON_DETECTED]


def test_a_person_inside_a_cars_box_needs_to_be_clearly_seen() -> None:
    car = make_track(track_id=7, label="car", confidence=0.9, box=(180.0, 110.0, 400.0, 230.0))
    corner = make_track(confidence=0.52, box=(330.0, 150.0, 360.0, 200.0))
    corner.first_bbox = corner.bbox
    corner.recent = [0.52] * 3
    collector = Collector()
    e = engine(collector, inside_vehicle_confidence=0.7)
    e.note_motion([corner.bbox])
    e.process_tracks([car, corner], [], frame())
    assert [ev.type for ev in collector.events] == [EventType.VEHICLE_DETECTED]
    tall = make_track(track_id=3, confidence=0.52, box=(300.0, 40.0, 340.0, 225.0))
    tall.first_bbox = tall.bbox
    tall.recent = [0.52] * 3
    e.note_motion([tall.bbox])
    e.process_tracks([car, tall], [], frame())
    assert EventType.PERSON_DETECTED in [ev.type for ev in collector.events], \
        "someone standing behind the car rises above it"


def test_a_hand_needs_a_body_and_a_face_does_not() -> None:
    bumper_hand = Detection("hand", 0.83, BBox(270.0, 180.0, 300.0, 212.0))
    near_hand = Detection("hand", 0.7, BBox(470.0, 150.0, 490.0, 170.0))
    lone_face = Detection("face", 0.8, BBox(100.0, 60.0, 120.0, 85.0))
    person = BBox(420.0, 100.0, 465.0, 260.0)
    kept = hands_on_bodies([bumper_hand, near_hand, lone_face], [person])
    assert kept == [near_hand, lone_face]
    assert hands_on_bodies([bumper_hand], []) == []
