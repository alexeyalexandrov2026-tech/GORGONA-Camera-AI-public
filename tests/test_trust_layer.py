"""The trust layer: sensitive to people, deaf to still things that only look like one.

With the person threshold at 0.3 (24 September), a fence post, a gate gap, a car headrest and
a thing on a lawn across the street became 433 "people" in 16.7 hours, and two weak ones in a
row made a critical "came in from Driveway". A weak human is now reported once movement has
been seen inside its box; a clear one needs no movement; a face must move; a hand alone is
never a person; and a weak sighting never leads a visit.
"""

from __future__ import annotations

from gorgona.config.schema import CameraConfig, EventsConfig
from gorgona.core.types import BBox, EventType
from gorgona.pipeline.events import MOTION_MEMORY_FRAMES, EventEngine
from gorgona.pipeline.zones import ZoneSet
from tests.test_events import Collector, make_track
from tests.test_sensitive_humans import frame

CAM = CameraConfig(id="yard", name="Yard", kind="synthetic")
POST = (300.0, 150.0, 316.0, 200.0)  # a fence post's size, where the detector found "a person"


def engine(collector: Collector, **kw: object) -> EventEngine:
    settings: dict[str, object] = {"person_min_confidence": 0.3, "confirm_frames": 1,
                                   "cooldown_s": 0.0}
    settings.update(kw)
    return EventEngine(CAM, EventsConfig(**settings), ZoneSet([], 640, 360), collector)


def test_a_still_weak_person_is_held_until_it_moves() -> None:
    collector = Collector()
    e = engine(collector)
    post = make_track(confidence=0.34, box=POST)
    for _ in range(20):  # still for five seconds of analysed frames
        e.note_motion([])
        e.process_tracks([post], [], frame())
    assert collector.events == [] and e.unproven == 1, "counted once, not per frame"
    e.note_motion([BBox(298, 148, 318, 205)])  # it moves: somebody was standing there after all
    e.process_tracks([post], [], frame())
    assert collector.types == [EventType.PERSON_DETECTED]


def test_movement_elsewhere_or_too_little_proves_nothing() -> None:
    collector = Collector()
    e = engine(collector)
    post = make_track(confidence=0.34, box=POST)
    e.note_motion([BBox(0, 0, 60, 60)])  # the tree across the frame
    e.note_motion([BBox(314, 195, 316, 200)])  # a sliver at the post's foot
    e.process_tracks([post], [], frame())
    assert collector.events == []


def test_movement_is_remembered_only_for_a_few_seconds() -> None:
    collector = Collector()
    e = engine(collector)
    post = make_track(confidence=0.34, box=POST)
    e.note_motion([BBox(*POST)])
    for _ in range(MOTION_MEMORY_FRAMES):
        e.note_motion([])
    e.process_tracks([post], [], frame())
    assert collector.events == [], "a car's headlights a minute ago prove nothing now"
    e.note_motion([BBox(*POST)])
    for _ in range(MOTION_MEMORY_FRAMES - 1):
        e.note_motion([])
    e.process_tracks([post], [], frame())
    assert collector.types == [EventType.PERSON_DETECTED]


def test_once_seen_moving_a_person_may_stand_still() -> None:
    collector = Collector()
    e = engine(collector)
    walker = make_track(confidence=0.36, box=POST, hits=1)
    e.note_motion([BBox(*POST)])
    e.process_tracks([walker], [], frame())  # not confirmed yet: nothing, but it has moved
    for _ in range(MOTION_MEMORY_FRAMES + 3):
        e.note_motion([])
    walker.hits = 5
    e.process_tracks([walker], [], frame())
    assert collector.types == [EventType.PERSON_DETECTED], "standing at the gate now"


def test_a_clear_person_needs_no_movement() -> None:
    collector = Collector()
    e = engine(collector)
    e.process_tracks([make_track(confidence=0.72, box=POST)], [], frame())
    assert collector.types == [EventType.PERSON_DETECTED]


def test_a_face_must_move_and_a_hand_is_never_a_person_alone() -> None:
    collector = Collector()
    e = engine(collector)
    face = make_track(track_id=-1, label="face", confidence=0.95, box=(200, 60, 220, 80))
    hand = make_track(track_id=-2, label="hand", confidence=0.95, box=(400, 200, 430, 230))
    e.process_tracks([face, hand], [], frame())
    assert collector.events == []
    e.note_motion([BBox(195, 55, 225, 85), BBox(395, 195, 435, 235)])
    e.process_tracks([face, hand], [], frame())
    assert [ev.object_class for ev in collector.events] == ["face"]


def test_vehicles_are_untouched() -> None:
    collector = Collector()
    e = engine(collector, min_displacement_frac=0.0)
    e.process_tracks([make_track(label="car", confidence=0.8)], [], frame())
    assert collector.types == [EventType.VEHICLE_DETECTED], "no movement asked of a car"


def test_off_restores_the_plain_confidence_rule() -> None:
    collector = Collector()
    e = engine(collector, person_proof=False)
    e.process_tracks([make_track(confidence=0.31, box=POST),
                      make_track(track_id=-2, label="hand", confidence=0.9)], [], frame())
    assert len(collector.events) == 2


# -- a weak sighting never leads a visit ----------------------------------------------------------
def _assessor(strong: float):  # type: ignore[no-untyped-def]
    from types import SimpleNamespace

    from gorgona.config.schema import SecurityConfig
    from gorgona.pipeline.threat import ThreatAssessor

    security = SimpleNamespace(config=SecurityConfig(), effective=lambda: "night")
    return ThreatAssessor(security, None, None, strong=strong)  # type: ignore[arg-type]


def _person(camera: CameraConfig, confidence: float, **meta: object):  # type: ignore[no-untyped-def]
    from gorgona.core.types import Event, Severity

    return Event(camera_id=camera.id, camera_name=camera.name, type=EventType.PERSON_DETECTED,
                 severity=Severity.HIGH, started_wall_ms=1_790_000_000_000,
                 confidence=confidence, object_class="person", metadata=dict(meta))


def test_two_weak_sightings_make_no_came_in_from() -> None:
    driveway = CameraConfig(id="driveway", name="Driveway", kind="synthetic", role="perimeter")
    side = CameraConfig(id="sideyard", name="Side Yard", kind="synthetic", role="private")
    assessor = _assessor(0.5)
    _, first = assessor.assess(_person(driveway, 0.33), driveway)
    assert first.trusted is False
    threat, _ = assessor.assess(_person(side, 0.36), side, [first])
    assert not any("came in from" in r for r in threat.reasons)

    _, strong = assessor.assess(_person(driveway, 0.81), driveway)
    threat, _ = assessor.assess(_person(side, 0.36), side, [strong])
    assert any("came in from Driveway" in r for r in threat.reasons)

    _, verified = assessor.assess(_person(driveway, 0.33, verified=True), driveway)
    assert verified.trusted is True


def test_without_the_layer_every_sighting_leads() -> None:
    driveway = CameraConfig(id="driveway", name="Driveway", kind="synthetic", role="perimeter")
    _, first = _assessor(0.0).assess(_person(driveway, 0.33), driveway)
    assert first.trusted is True


# -- a weak human that moved is also looked at closely ---------------------------------------------
def test_leaves_that_move_are_not_a_person_up_close() -> None:
    collector = Collector()
    looks: list[BBox] = []

    def closer(frame, box):  # type: ignore[no-untyped-def]
        looks.append(box)
        return 0.22  # up close: leaves

    e = engine(collector)
    e._closer_look = closer
    leaf = make_track(confidence=0.33, box=(20, 40, 90, 120))
    for _ in range(3):
        e.note_motion([BBox(15, 35, 95, 125)])  # the wind
        e.process_tracks([leaf], [], frame())
    assert collector.events == [] and len(looks) == 1, "one look, then it waits"
    for _ in range(8):
        e.note_motion([BBox(15, 35, 95, 125)])
    e.process_tracks([leaf], [], frame())
    assert len(looks) == 2 and collector.events == []


def test_a_far_person_seen_clearly_up_close_is_reported() -> None:
    collector = Collector()
    e = engine(collector)
    e._closer_look = lambda frame, box: 0.71
    walker = make_track(confidence=0.31, box=POST)
    e.note_motion([BBox(*POST)])
    e.process_tracks([walker], [], frame())
    assert collector.types == [EventType.PERSON_DETECTED]


def test_a_failed_closer_look_reports_nothing_and_breaks_nothing() -> None:
    collector = Collector()
    e = engine(collector)

    def broken(frame, box):  # type: ignore[no-untyped-def]
        raise RuntimeError("GPU busy")

    e._closer_look = broken
    e.note_motion([BBox(*POST)])
    e.process_tracks([make_track(confidence=0.31, box=POST)], [], frame())
    assert collector.events == []


def test_a_moving_face_needs_no_body_up_close() -> None:
    collector = Collector()
    e = engine(collector)
    e._closer_look = lambda frame, box: 0.0  # no body behind the gate
    face = make_track(track_id=-1, label="face", confidence=0.9, box=(200, 60, 220, 80))
    e.note_motion([BBox(195, 55, 225, 85)])
    e.process_tracks([face], [], frame())
    assert [ev.object_class for ev in collector.events] == ["face"]


def test_a_clear_person_is_not_looked_at_again() -> None:
    collector = Collector()
    e = engine(collector)
    calls: list[int] = []
    e._closer_look = lambda frame, box: calls.append(1) or 0.0  # type: ignore[func-returns-value]
    e.process_tracks([make_track(confidence=0.8, box=POST)], [], frame())
    assert collector.types == [EventType.PERSON_DETECTED] and calls == []


# -- a still object that flashes strong (the examiner, 25 September) -------------------------------
def test_a_still_strong_flash_waits_for_strength_that_holds() -> None:
    collector = Collector()
    e = engine(collector, person_strong_frames=3)
    mailbox = make_track(confidence=0.82, box=POST)
    mailbox.recent = [0.35, 0.36, 0.82]  # usually 0.35; one frame flashed past strong
    e.note_motion([])
    e.process_tracks([mailbox], [], frame())
    assert collector.events == [], "one strong frame of a still thing is not a person"
    mailbox.recent = [0.82, 0.6, 0.7]  # strong three detections running
    mailbox.confidence = 0.7
    e.note_motion([])
    e.process_tracks([mailbox], [], frame())
    assert collector.types == [EventType.PERSON_DETECTED]


def test_a_strong_person_who_moves_is_reported_at_once() -> None:
    collector = Collector()
    e = engine(collector, person_strong_frames=3)
    walker = make_track(confidence=0.8, box=POST)
    walker.recent = [0.3, 0.8]
    e.note_motion([BBox(*POST)])
    e.process_tracks([walker], [], frame())
    assert collector.types == [EventType.PERSON_DETECTED], "movement in the box needs no waiting"


def test_one_strong_frame_is_enough_by_default() -> None:
    collector = Collector()
    e = engine(collector)
    flash = make_track(confidence=0.82, box=POST)
    flash.recent = [0.35, 0.82]
    e.note_motion([])
    e.process_tracks([flash], [], frame())
    assert collector.types == [EventType.PERSON_DETECTED], "person_strong_frames=1: as before"
