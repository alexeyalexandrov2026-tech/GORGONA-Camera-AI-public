"""Tests for the event engine (``gorgona.pipeline.events``).

Covers the three gates that turn raw tracks into alerts (tracker confirmation, zone policy,
per-track dedup + per-type cooldown), the severity table, and the edge-triggered
infrastructure/health events.

No network, no camera, no GPU, no filesystem: the engine owns no I/O, so every test drives it
through its callback sink. Timing-sensitive tests use short sleeps with wide margins
(``time.monotonic`` has ~15ms granularity on Windows).
"""

from __future__ import annotations

import time

import pytest

from gorgona.config.schema import CameraConfig, EventsConfig, ZoneConfig
from gorgona.core.clock import monotonic, wall_ms
from gorgona.core.types import BBox, Detection, Event, EventType, Frame, Severity, Track
from gorgona.pipeline import events as events_module
from gorgona.pipeline.events import EventEngine, SuppressionRule, classify
from gorgona.pipeline.zones import ZoneSet

FRAME_W, FRAME_H = 320, 180

FULL_FRAME = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]
RIGHT_HALF = [(0.5, 0.0), (1.0, 0.0), (1.0, 1.0), (0.5, 1.0)]

# Default track box; its centre is (35, 65) -> inside FULL_FRAME, outside RIGHT_HALF.
BOX = (10.0, 10.0, 60.0, 120.0)
BOX_CENTER = (35.0, 65.0)


# ---------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------
class Collector:
    """Records every ``(event, frame, detections)`` triple handed to the engine's sink."""

    def __init__(self) -> None:
        self.calls: list[tuple[Event, Frame | None, list[Detection]]] = []

    def __call__(self, ev: Event, frame: Frame | None, detections: list[Detection]) -> None:
        self.calls.append((ev, frame, detections))

    @property
    def events(self) -> list[Event]:
        return [c[0] for c in self.calls]

    @property
    def types(self) -> list[EventType]:
        return [e.type for e in self.events]


@pytest.fixture
def collector() -> Collector:
    return Collector()


def make_track(track_id: int = 1, label: str = "person", confidence: float = 0.9,
               box: tuple[float, float, float, float] = BOX, hits: int = 5,
               confirmed: bool = True) -> Track:
    """A track that satisfies every gate by default (confirmed, plenty of hits, confident)."""
    now = monotonic()
    return Track(track_id=track_id, label=label, bbox=BBox(*box), confidence=confidence,
                 first_monotonic=now, last_monotonic=now, hits=hits, confirmed=confirmed)


def build_engine(cam: CameraConfig, on_event, *, zones: list[ZoneConfig] | None = None,
                 suppressions: tuple[SuppressionRule, ...] | list[SuppressionRule] = (),
                 **events_kwargs) -> EventEngine:
    # Spot memory is off unless a test asks for it: many tests reuse one box for several objects.
    # Blip suppression is off unless a test asks for it: most tests want the edge at once.
    # The trust layer is off unless a test asks for it: these tests are about the other rules,
    # and it has tests of its own (tests/test_trust_layer.py).
    cfg_kwargs = {"confirm_frames": 1, "cooldown_s": 0.0, "min_confidence": 0.3,
                  "static_memory_s": 0.0, "offline_grace_s": 0.0, "person_proof": False}
    cfg_kwargs.update(events_kwargs)
    cfg = EventsConfig(**cfg_kwargs)
    zone_set = ZoneSet(list(zones or []), FRAME_W, FRAME_H)
    return EventEngine(cam, cfg, zone_set, on_event, suppressions=suppressions)


def zone(name: str = "yard", polygon=FULL_FRAME, **flags) -> ZoneConfig:
    return ZoneConfig(name=name, kind="include", polygon=list(polygon), **flags)


# ---------------------------------------------------------------------------------------
# classify()
# ---------------------------------------------------------------------------------------
@pytest.mark.parametrize(("label", "expected"), [
    ("person", (EventType.PERSON_DETECTED, "person")),
    ("car", (EventType.VEHICLE_DETECTED, "vehicle")),
    ("truck", (EventType.VEHICLE_DETECTED, "vehicle")),
    ("bus", (EventType.VEHICLE_DETECTED, "vehicle")),
    ("motorcycle", (EventType.VEHICLE_DETECTED, "vehicle")),
    ("bicycle", (EventType.VEHICLE_DETECTED, "vehicle")),
    ("dog", (EventType.ANIMAL_DETECTED, "animal")),
    ("cat", (EventType.ANIMAL_DETECTED, "animal")),
    ("bird", (EventType.ANIMAL_DETECTED, "animal")),
    ("bear", (EventType.ANIMAL_DETECTED, "animal")),
])
def test_classify_maps_label_to_event_type_and_class(label, expected) -> None:
    assert classify(label) == expected


@pytest.mark.parametrize("label", ["backpack", "suitcase", "chair", "potted plant",
                                   "traffic light", "", "Person", "CAR"])
def test_classify_returns_none_for_unalertable_labels(label) -> None:
    assert classify(label) is None


# ---------------------------------------------------------------------------------------
# object events: confirmation gates
# ---------------------------------------------------------------------------------------
def test_confirmed_person_track_emits_person_detected(camera_config, collector, make_frame) -> None:
    engine = build_engine(camera_config, collector)
    engine.process_tracks([make_track()], [], make_frame())
    assert collector.types == [EventType.PERSON_DETECTED]


def test_unconfirmed_track_emits_nothing(camera_config, collector, make_frame) -> None:
    engine = build_engine(camera_config, collector)
    engine.process_tracks([make_track(confirmed=False)], [], make_frame())
    assert collector.events == []


def test_track_with_too_few_hits_emits_nothing(camera_config, collector, make_frame) -> None:
    engine = build_engine(camera_config, collector, confirm_frames=3)
    engine.process_tracks([make_track(hits=2)], [], make_frame())
    assert collector.events == []


def test_track_reaching_confirm_frames_emits(camera_config, collector, make_frame) -> None:
    engine = build_engine(camera_config, collector, confirm_frames=3)
    engine.process_tracks([make_track(hits=2)], [], make_frame())
    assert collector.events == []
    engine.process_tracks([make_track(hits=3)], [], make_frame())
    assert collector.types == [EventType.PERSON_DETECTED]


def test_track_below_min_confidence_emits_nothing(camera_config, collector, make_frame) -> None:
    engine = build_engine(camera_config, collector, min_confidence=0.8)
    engine.process_tracks([make_track(confidence=0.5)], [], make_frame())
    assert collector.events == []


def test_low_confidence_track_can_still_fire_once_it_gets_confident(
    camera_config, collector, make_frame
) -> None:
    engine = build_engine(camera_config, collector, min_confidence=0.8)
    engine.process_tracks([make_track(confidence=0.5)], [], make_frame())
    engine.process_tracks([make_track(confidence=0.95)], [], make_frame())
    assert collector.types == [EventType.PERSON_DETECTED]


# ---------------------------------------------------------------------------------------
# object events: per-track dedup
# ---------------------------------------------------------------------------------------
def test_same_track_processed_repeatedly_emits_exactly_one_event(
    camera_config, collector, make_frame
) -> None:
    """One logical happening -> one event, even at 12 fps for many frames."""
    engine = build_engine(camera_config, collector)
    track = make_track(track_id=7)
    for _ in range(10):
        engine.process_tracks([track], [], make_frame())
    assert collector.types == [EventType.PERSON_DETECTED]
    assert collector.events[0].track_id == 7


def test_dedup_is_per_track_not_global(camera_config, collector, make_frame) -> None:
    """A second person (different track id) is a new happening when no cooldown applies."""
    engine = build_engine(camera_config, collector, cooldown_s=0.0)
    engine.process_tracks([make_track(track_id=1)], [], make_frame())
    engine.process_tracks([make_track(track_id=1), make_track(track_id=2)], [], make_frame())
    assert collector.types == [EventType.PERSON_DETECTED, EventType.PERSON_DETECTED]
    assert [e.track_id for e in collector.events] == [1, 2]


# ---------------------------------------------------------------------------------------
# object events: severity mapping + payload
# ---------------------------------------------------------------------------------------
@pytest.mark.parametrize(("label", "etype", "severity"), [
    ("person", EventType.PERSON_DETECTED, Severity.HIGH),
    ("car", EventType.VEHICLE_DETECTED, Severity.WARNING),
    ("dog", EventType.ANIMAL_DETECTED, Severity.INFO),
])
def test_severity_mapping(camera_config, collector, make_frame, label, etype, severity) -> None:
    engine = build_engine(camera_config, collector)
    engine.process_tracks([make_track(label=label)], [], make_frame())
    assert collector.types == [etype]
    assert collector.events[0].severity is severity


def test_unclassified_label_emits_no_object_event(camera_config, collector, make_frame) -> None:
    engine = build_engine(camera_config, collector)
    engine.process_tracks([make_track(label="traffic light")], [], make_frame())
    assert collector.events == []


def test_event_payload_carries_camera_track_and_bbox(camera_config, collector, make_frame) -> None:
    engine = build_engine(camera_config, collector)
    frame = make_frame()
    detections = [Detection(label="person", confidence=0.9, bbox=BBox(*BOX))]
    engine.process_tracks([make_track(track_id=42, confidence=0.77)], detections, frame)

    ev, got_frame, got_dets = collector.calls[0]
    assert ev.camera_id == camera_config.id
    assert ev.camera_name == camera_config.name
    assert ev.object_class == "person"
    assert ev.track_id == 42
    assert ev.confidence == pytest.approx(0.77)
    assert ev.bbox == BBox(*BOX)
    assert ev.started_wall_ms > 0
    # the sink receives the triggering frame and detections for evidence capture
    assert got_frame is frame
    assert got_dets is detections


# ---------------------------------------------------------------------------------------
# object events: cooldown
# ---------------------------------------------------------------------------------------
def test_cooldown_suppresses_second_event_of_same_type(camera_config, collector,
                                                       make_frame) -> None:
    engine = build_engine(camera_config, collector, cooldown_s=60.0)
    engine.process_tracks([make_track(track_id=1)], [], make_frame())
    engine.process_tracks([make_track(track_id=2)], [], make_frame())
    assert collector.types == [EventType.PERSON_DETECTED]
    assert collector.events[0].track_id == 1


def test_cooldown_is_per_event_type(camera_config, collector, make_frame) -> None:
    """A vehicle is not muted by a person's cooldown — the keys are per type."""
    engine = build_engine(camera_config, collector, cooldown_s=60.0)
    engine.process_tracks([make_track(track_id=1, label="person")], [], make_frame())
    engine.process_tracks([make_track(track_id=2, label="car")], [], make_frame())
    engine.process_tracks([make_track(track_id=3, label="dog")], [], make_frame())
    assert collector.types == [EventType.PERSON_DETECTED, EventType.VEHICLE_DETECTED,
                               EventType.ANIMAL_DETECTED]


def test_event_fires_again_once_cooldown_expires(camera_config, collector, make_frame) -> None:
    engine = build_engine(camera_config, collector, cooldown_s=0.05)
    engine.process_tracks([make_track(track_id=1)], [], make_frame())
    engine.process_tracks([make_track(track_id=2)], [], make_frame())  # muted by cooldown
    assert collector.types == [EventType.PERSON_DETECTED]

    time.sleep(0.25)
    engine.process_tracks([make_track(track_id=3)], [], make_frame())
    assert collector.types == [EventType.PERSON_DETECTED, EventType.PERSON_DETECTED]
    assert [e.track_id for e in collector.events] == [1, 3]


def test_track_muted_by_cooldown_stays_muted_afterwards(camera_config, collector,
                                                        make_frame) -> None:
    """A track suppressed by cooldown is marked emitted, so it never fires later."""
    engine = build_engine(camera_config, collector, cooldown_s=0.05)
    engine.process_tracks([make_track(track_id=1)], [], make_frame())
    muted = make_track(track_id=2)
    engine.process_tracks([make_track(track_id=1), muted], [], make_frame())
    assert collector.types == [EventType.PERSON_DETECTED]

    time.sleep(0.25)
    engine.process_tracks([make_track(track_id=1), muted], [], make_frame())
    assert collector.types == [EventType.PERSON_DETECTED]


# ---------------------------------------------------------------------------------------
# object events: zones
# ---------------------------------------------------------------------------------------
def test_zone_with_person_alerts_disabled_suppresses_person(camera_config, collector,
                                                            make_frame) -> None:
    engine = build_engine(camera_config, collector,
                          zones=[zone("porch", person_alerts=False)])
    engine.process_tracks([make_track(label="person")], [], make_frame())
    assert collector.events == []


def test_zone_with_person_alerts_disabled_still_alerts_on_vehicles(camera_config, collector,
                                                                   make_frame) -> None:
    engine = build_engine(camera_config, collector,
                          zones=[zone("porch", person_alerts=False)])
    engine.process_tracks([make_track(track_id=1, label="person")], [], make_frame())
    engine.process_tracks([make_track(track_id=2, label="car")], [], make_frame())
    assert collector.types == [EventType.VEHICLE_DETECTED]


@pytest.mark.parametrize(("flag", "label", "etype"), [
    ("vehicle_alerts", "car", EventType.VEHICLE_DETECTED),
    ("animal_alerts", "dog", EventType.ANIMAL_DETECTED),
])
def test_zone_class_flags_suppress_their_own_class(camera_config, collector, make_frame,
                                                   flag, label, etype) -> None:
    off = build_engine(camera_config, collector, zones=[zone("porch", **{flag: False})])
    off.process_tracks([make_track(label=label)], [], make_frame())
    assert collector.events == []

    on_collector = Collector()
    on = build_engine(camera_config, on_collector, zones=[zone("porch")])
    on.process_tracks([make_track(label=label)], [], make_frame())
    assert on_collector.types == [etype]


def test_person_outside_every_include_zone_is_suppressed(camera_config, collector,
                                                         make_frame) -> None:
    """The track centre (35, 65) lies outside the right-half include zone."""
    engine = build_engine(camera_config, collector, zones=[zone("driveway", RIGHT_HALF)])
    engine.process_tracks([make_track()], [], make_frame())
    assert collector.events == []


def test_person_inside_include_zone_records_the_zone_name(camera_config, collector,
                                                          make_frame) -> None:
    engine = build_engine(camera_config, collector, zones=[zone("yard")])
    engine.process_tracks([make_track()], [], make_frame())
    assert collector.types == [EventType.PERSON_DETECTED]
    assert collector.events[0].zone == "yard"


def test_no_zones_configured_means_whole_frame_is_allowed(camera_config, collector,
                                                          make_frame) -> None:
    engine = build_engine(camera_config, collector)
    engine.process_tracks([make_track()], [], make_frame())
    assert collector.types == [EventType.PERSON_DETECTED]
    assert collector.events[0].zone is None


# ---------------------------------------------------------------------------------------
# infrastructure edges: frozen / black / obstructed / moved
# ---------------------------------------------------------------------------------------
def scene(engine: EventEngine, frame: Frame, **flags) -> None:
    """``process_scene`` with every health flag defaulting to False."""
    state = {"frozen": False, "black": False, "obstructed": False, "moved": False}
    state.update(flags)
    engine.process_scene(frame, **state)


def test_healthy_scene_emits_nothing(camera_config, collector, make_frame) -> None:
    engine = build_engine(camera_config, collector)
    for _ in range(3):
        scene(engine, make_frame())
    assert collector.events == []


def test_stream_frozen_emits_once_on_the_rising_edge(camera_config, collector,
                                                     make_frame) -> None:
    engine = build_engine(camera_config, collector)
    scene(engine, make_frame(), frozen=True)
    assert collector.types == [EventType.STREAM_FROZEN]
    assert collector.events[0].severity is Severity.HIGH


def test_stream_staying_frozen_does_not_re_emit(camera_config, collector, make_frame) -> None:
    engine = build_engine(camera_config, collector)
    for _ in range(5):
        scene(engine, make_frame(), frozen=True)
    assert collector.types == [EventType.STREAM_FROZEN]


def test_stream_unfreezing_emits_a_recovery(camera_config, collector, make_frame) -> None:
    engine = build_engine(camera_config, collector)
    scene(engine, make_frame(), frozen=True)
    scene(engine, make_frame(), frozen=True)
    scene(engine, make_frame(), frozen=False)
    assert collector.types == [EventType.STREAM_FROZEN, EventType.SYSTEM_RECOVERED]
    assert collector.events[-1].severity is Severity.INFO


def test_freeze_cycle_can_repeat(camera_config, collector, make_frame) -> None:
    engine = build_engine(camera_config, collector)
    scene(engine, make_frame(), frozen=True)
    scene(engine, make_frame(), frozen=False)
    scene(engine, make_frame(), frozen=True)
    assert collector.types == [EventType.STREAM_FROZEN, EventType.SYSTEM_RECOVERED,
                               EventType.STREAM_FROZEN]


def test_obstruction_emits_once_and_recovers(camera_config, collector, make_frame) -> None:
    engine = build_engine(camera_config, collector)
    scene(engine, make_frame(), obstructed=True)
    scene(engine, make_frame(), obstructed=True)
    scene(engine, make_frame(), obstructed=False)
    assert collector.types == [EventType.CAMERA_OBSTRUCTED, EventType.SYSTEM_RECOVERED]
    assert collector.events[0].severity is Severity.CRITICAL


def test_black_frame_emits_once_and_has_no_recovery_event(camera_config, collector,
                                                          make_frame) -> None:
    engine = build_engine(camera_config, collector)
    scene(engine, make_frame(), black=True)
    scene(engine, make_frame(), black=True)
    scene(engine, make_frame(), black=False)
    assert collector.types == [EventType.BLACK_FRAME]
    assert collector.events[0].severity is Severity.WARNING


def test_camera_moved_emits_once_and_has_no_recovery_event(camera_config, collector,
                                                           make_frame) -> None:
    engine = build_engine(camera_config, collector)
    scene(engine, make_frame(), moved=True)
    scene(engine, make_frame(), moved=True)
    scene(engine, make_frame(), moved=False)
    assert collector.types == [EventType.CAMERA_MOVED]
    assert collector.events[0].severity is Severity.HIGH


def test_independent_health_flags_each_emit(camera_config, collector, make_frame) -> None:
    engine = build_engine(camera_config, collector)
    scene(engine, make_frame(), frozen=True, black=True)
    assert collector.types == [EventType.STREAM_FROZEN, EventType.BLACK_FRAME]


# ---------------------------------------------------------------------------------------
# infrastructure edges: offline / online
# ---------------------------------------------------------------------------------------
def test_mark_offline_then_online_emits_the_pair(camera_config, collector, make_frame) -> None:
    engine = build_engine(camera_config, collector)
    frame = make_frame()
    engine.mark_offline(frame)
    engine.mark_online(frame)
    assert collector.types == [EventType.CAMERA_OFFLINE, EventType.CAMERA_ONLINE]
    assert collector.events[0].severity is Severity.CRITICAL
    assert collector.events[1].severity is Severity.INFO


def test_mark_offline_is_idempotent(camera_config, collector) -> None:
    engine = build_engine(camera_config, collector)
    for _ in range(4):
        engine.mark_offline(None)
    assert collector.types == [EventType.CAMERA_OFFLINE]


def test_mark_online_is_idempotent(camera_config, collector) -> None:
    engine = build_engine(camera_config, collector)
    engine.mark_offline(None)
    engine.mark_online(None)
    engine.mark_online(None)
    engine.mark_online(None)
    assert collector.types == [EventType.CAMERA_OFFLINE, EventType.CAMERA_ONLINE]


def test_mark_online_without_a_prior_offline_emits_nothing(camera_config, collector) -> None:
    engine = build_engine(camera_config, collector)
    engine.mark_online(None)
    assert collector.events == []


class _Clock:
    """A monotonic clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_a_drop_that_does_not_last_is_never_reported(camera_config, collector,
                                                     monkeypatch) -> None:
    """Weak Wi-Fi breaks the link for seconds at a time, dozens of times an hour."""
    clock = _Clock()
    monkeypatch.setattr(events_module, "monotonic", clock)
    engine = build_engine(camera_config, collector, offline_grace_s=60.0)

    for _ in range(5):  # the capture loop retries while the camera is away
        engine.mark_offline(None)
        clock.advance(8.0)  # forty seconds of outage in all
    engine.mark_online(None)

    assert collector.events == [], "a forty-second break is not a camera going offline"


def test_an_outage_that_lasts_is_reported_from_when_it_began(camera_config, collector,
                                                             monkeypatch) -> None:
    clock = _Clock()
    monkeypatch.setattr(events_module, "monotonic", clock)
    engine = build_engine(camera_config, collector, offline_grace_s=60.0)

    engine.mark_offline(None)
    began = collector_wall = None
    for _ in range(20):
        clock.advance(8.0)
        engine.mark_offline(None)
        if collector.events and began is None:
            began = clock.now
            collector_wall = collector.events[0].started_wall_ms
    engine.mark_online(None)

    assert collector.types == [EventType.CAMERA_OFFLINE, EventType.CAMERA_ONLINE]
    assert began == 1064.0, "reported on the first retry past the minute"
    assert collector.events[0].metadata["down_for_s"] == 64.0
    # Dated from the start of the outage, not from the moment we gave up on it.
    assert collector_wall <= collector.events[1].started_wall_ms


def test_a_second_outage_after_a_recovery_is_reported_again(camera_config, collector,
                                                            monkeypatch) -> None:
    """Forgetting the first outage must not make the next one invisible."""
    clock = _Clock()
    monkeypatch.setattr(events_module, "monotonic", clock)
    engine = build_engine(camera_config, collector, offline_grace_s=60.0)

    engine.mark_offline(None)
    clock.advance(30.0)
    engine.mark_online(None)  # a short break, nothing reported
    assert collector.events == []

    engine.mark_offline(None)
    clock.advance(90.0)
    engine.mark_offline(None)
    assert collector.types == [EventType.CAMERA_OFFLINE]


def test_offline_online_cycle_can_repeat(camera_config, collector) -> None:
    engine = build_engine(camera_config, collector)
    engine.mark_offline(None)
    engine.mark_online(None)
    engine.mark_offline(None)
    engine.mark_online(None)
    assert collector.types == [EventType.CAMERA_OFFLINE, EventType.CAMERA_ONLINE,
                               EventType.CAMERA_OFFLINE, EventType.CAMERA_ONLINE]


def test_offline_event_works_without_a_frame(camera_config, collector) -> None:
    engine = build_engine(camera_config, collector)
    engine.mark_offline(None)
    ev, frame, detections = collector.calls[0]
    assert ev.type is EventType.CAMERA_OFFLINE
    assert frame is None
    assert detections == []


# ---------------------------------------------------------------------------------------
# infrastructure edges: storage
# ---------------------------------------------------------------------------------------
def test_storage_low_emits_once(camera_config, collector) -> None:
    engine = build_engine(camera_config, collector)
    engine.storage_low(0.5)
    engine.storage_low(0.4)
    engine.storage_low(0.3)
    assert collector.types == [EventType.STORAGE_LOW]
    ev = collector.events[0]
    assert ev.severity is Severity.CRITICAL
    assert ev.metadata == {"free_gb": 0.5}


def test_storage_ok_re_arms_storage_low(camera_config, collector) -> None:
    engine = build_engine(camera_config, collector)
    engine.storage_low(0.5)
    engine.storage_ok()
    assert collector.types == [EventType.STORAGE_LOW]  # storage_ok is silent

    engine.storage_low(0.25)
    assert collector.types == [EventType.STORAGE_LOW, EventType.STORAGE_LOW]
    assert collector.events[1].metadata == {"free_gb": 0.25}


def test_storage_low_is_not_muted_by_the_object_cooldown(camera_config, collector) -> None:
    engine = build_engine(camera_config, collector, cooldown_s=600.0)
    engine.storage_low(0.5)
    engine.storage_ok()
    engine.storage_low(0.5)
    assert collector.types == [EventType.STORAGE_LOW, EventType.STORAGE_LOW]


# ---------------------------------------------------------------------------------------
# stationary objects
# ---------------------------------------------------------------------------------------
def test_stationary_object_reports_appeared_after_persisting(camera_config, collector,
                                                             make_frame) -> None:
    engine = build_engine(camera_config, collector, object_persist_s=0.05)
    bag = make_track(track_id=9, label="backpack")
    engine.process_tracks([bag], [], make_frame())
    assert collector.events == []  # not persistent yet

    time.sleep(0.25)
    engine.process_tracks([bag], [], make_frame())
    assert collector.types == [EventType.OBJECT_APPEARED]
    ev = collector.events[0]
    assert ev.object_class == "backpack"
    assert ev.severity is Severity.WARNING
    assert ev.metadata["reason"] == "new persistent object"


def test_stationary_object_appeared_is_reported_once(camera_config, collector,
                                                     make_frame) -> None:
    engine = build_engine(camera_config, collector, object_persist_s=0.05)
    bag = make_track(track_id=9, label="backpack")
    engine.process_tracks([bag], [], make_frame())
    time.sleep(0.25)
    for _ in range(3):
        engine.process_tracks([bag], [], make_frame())
    assert collector.types == [EventType.OBJECT_APPEARED]


# ---------------------------------------------------------------------------------------
# sink robustness
# ---------------------------------------------------------------------------------------
def test_failing_sink_does_not_break_analysis(camera_config, make_frame) -> None:
    seen: list[EventType] = []

    def boom(ev: Event, frame: Frame | None, detections: list[Detection]) -> None:
        seen.append(ev.type)
        raise RuntimeError("sink is down")

    engine = build_engine(camera_config, boom)
    engine.process_tracks([make_track()], [], make_frame())
    engine.mark_offline(None)
    engine.storage_low(0.1)

    assert seen == [EventType.PERSON_DETECTED, EventType.CAMERA_OFFLINE, EventType.STORAGE_LOW]


# ---------------------------------------------------------------------------------------
# stationary-object suppression (the "pool detected as a car" regression)
# ---------------------------------------------------------------------------------------
# A pool, a parked trailer or a garden bench is re-detected forever. Because the detector
# keeps losing and re-acquiring it, the tracker hands out a NEW track_id each time, so the
# per-track dedup never fires and the alert repeats all day. The only thing that separates
# such scenery from a real intruder is that it never moves.
def moving_track(start: tuple[float, float, float, float],
                 now_box: tuple[float, float, float, float],
                 label: str = "car", track_id: int = 1) -> Track:
    t = monotonic()
    return Track(track_id=track_id, label=label, bbox=BBox(*now_box), confidence=0.9,
                 first_monotonic=t, last_monotonic=t, first_bbox=BBox(*start),
                 hits=5, confirmed=True)


def test_perfectly_static_object_is_not_reported(camera_config, collector, make_frame) -> None:
    """The pool: identical first and current box must never raise a vehicle alert."""
    engine = build_engine(camera_config, collector, min_displacement_frac=0.05)
    engine.process_tracks([moving_track(BOX, BOX)], [], make_frame())
    assert collector.events == []


def test_detector_jitter_on_static_object_is_not_reported(
    camera_config, collector, make_frame
) -> None:
    """Box corners wobble by a few pixels between frames; that is not movement."""
    jittered = (BOX[0] + 3, BOX[1] - 2, BOX[2] + 2, BOX[3] + 3)
    engine = build_engine(camera_config, collector, min_displacement_frac=0.05)
    engine.process_tracks([moving_track(BOX, jittered)], [], make_frame())
    assert collector.events == []


def test_object_that_crossed_the_frame_is_reported(camera_config, collector, make_frame) -> None:
    """A real vehicle drives in: centre moves far more than the threshold."""
    driven = (150.0, 10.0, 200.0, 120.0)  # centre x 35 -> 175 on a 320px-wide frame
    engine = build_engine(camera_config, collector, min_displacement_frac=0.05)
    engine.process_tracks([moving_track(BOX, driven)], [], make_frame())
    assert collector.types == [EventType.VEHICLE_DETECTED]


def test_person_looking_through_gate_need_not_move(camera_config, collector, make_frame) -> None:
    """A confirmed person must be reported even while standing completely still."""
    engine = build_engine(camera_config, collector, min_displacement_frac=0.05)
    engine.process_tracks([moving_track(BOX, BOX, label="person")], [], make_frame())
    assert collector.types == [EventType.PERSON_DETECTED]


def test_track_without_origin_box_is_still_reported(camera_config, collector, make_frame) -> None:
    """``first_bbox`` is optional; when it is absent the gate must not silently swallow events."""
    engine = build_engine(camera_config, collector, min_displacement_frac=0.05)
    engine.process_tracks([make_track(label="car")], [], make_frame())
    assert collector.types == [EventType.VEHICLE_DETECTED]


def test_zero_threshold_disables_the_gate(camera_config, collector, make_frame) -> None:
    """Operators who want every detection back can turn the gate off entirely."""
    engine = build_engine(camera_config, collector, min_displacement_frac=0.0)
    engine.process_tracks([moving_track(BOX, BOX)], [], make_frame())
    assert collector.types == [EventType.VEHICLE_DETECTED]


# ---------------------------------------------------------------------------------------
# spot memory: a still vehicle or animal is reported once, not every time it is re-found
# ---------------------------------------------------------------------------------------
# The deck camera on 16 September: a grill taken for a car, box height jumping between frames
# (enough to pass the displacement gate), a new track id every few minutes - eleven alerts in
# ninety minutes. Boxes below are those detections scaled to the 320x180 test frame.
GRILL_A = ((0.0, 86.0, 36.0, 112.0), (0.0, 86.0, 36.0, 145.0))
GRILL_B = ((0.0, 86.0, 34.0, 141.0), (0.0, 87.0, 35.0, 112.0))


def test_a_still_vehicle_found_again_is_not_reported_again(
    camera_config, collector, make_frame
) -> None:
    engine = build_engine(camera_config, collector, static_memory_s=1800.0)
    engine.process_tracks([moving_track(*GRILL_A, track_id=1)], [], make_frame())
    engine.process_tracks([moving_track(*GRILL_B, track_id=2)], [], make_frame())
    engine.process_tracks([moving_track(*GRILL_A, track_id=3)], [], make_frame())
    assert collector.types == [EventType.VEHICLE_DETECTED]


def test_the_spot_is_forgotten_after_the_memory_time(camera_config, collector, make_frame) -> None:
    engine = build_engine(camera_config, collector, static_memory_s=0.05)
    engine.process_tracks([moving_track(*GRILL_A, track_id=1)], [], make_frame())
    time.sleep(0.12)
    engine.process_tracks([moving_track(*GRILL_B, track_id=2)], [], make_frame())
    assert collector.types == [EventType.VEHICLE_DETECTED] * 2


def test_the_memory_is_refreshed_while_the_object_stays(
    camera_config, collector, make_frame
) -> None:
    engine = build_engine(camera_config, collector, static_memory_s=0.2)
    engine.process_tracks([moving_track(*GRILL_A, track_id=1)], [], make_frame())
    for track_id in range(2, 7):  # re-found every 0.1 s: never quiet for the memory time
        time.sleep(0.1)
        engine.process_tracks([moving_track(*GRILL_B, track_id=track_id)], [], make_frame())
    assert collector.types == [EventType.VEHICLE_DETECTED]


def test_a_vehicle_elsewhere_is_reported(camera_config, collector, make_frame) -> None:
    engine = build_engine(camera_config, collector, static_memory_s=1800.0)
    engine.process_tracks([moving_track(*GRILL_A, track_id=1)], [], make_frame())
    driveway = ((200.0, 60.0, 300.0, 120.0), (160.0, 60.0, 260.0, 120.0))
    engine.process_tracks([moving_track(*driveway, track_id=2)], [], make_frame())
    assert collector.types == [EventType.VEHICLE_DETECTED] * 2


def test_people_are_always_reported(camera_config, collector, make_frame) -> None:
    engine = build_engine(camera_config, collector, static_memory_s=1800.0)
    for track_id in (1, 2, 3):
        engine.process_tracks([moving_track(*GRILL_A, label="person", track_id=track_id)], [],
                              make_frame())
    assert collector.types == [EventType.PERSON_DETECTED] * 3


def test_animals_have_their_own_memory(camera_config, collector, make_frame) -> None:
    engine = build_engine(camera_config, collector, static_memory_s=1800.0)
    engine.process_tracks([moving_track(*GRILL_A, label="car", track_id=1)], [], make_frame())
    engine.process_tracks([moving_track(*GRILL_A, label="dog", track_id=2)], [], make_frame())
    engine.process_tracks([moving_track(*GRILL_B, label="cat", track_id=3)], [], make_frame())
    assert collector.types == [EventType.VEHICLE_DETECTED, EventType.ANIMAL_DETECTED]


def test_a_vehicle_leaving_its_spot_is_reported(camera_config, collector, make_frame) -> None:
    """A parked car that was already reported drives off: that is news."""
    engine = build_engine(camera_config, collector, static_memory_s=1800.0)
    engine.process_tracks([moving_track(*GRILL_A, track_id=1)], [], make_frame())
    start = GRILL_A[0]
    engine.process_tracks([moving_track(start, (0.0, 86.0, 36.0, 140.0), track_id=2)], [],
                          make_frame())
    assert collector.types == [EventType.VEHICLE_DETECTED], "still at the spot: quiet"
    engine.process_tracks([moving_track(start, (150.0, 86.0, 186.0, 112.0), track_id=2)], [],
                          make_frame())
    assert collector.types == [EventType.VEHICLE_DETECTED] * 2


def test_zero_memory_turns_it_off(camera_config, collector, make_frame) -> None:
    engine = build_engine(camera_config, collector, static_memory_s=0.0)
    engine.process_tracks([moving_track(*GRILL_A, track_id=1)], [], make_frame())
    engine.process_tracks([moving_track(*GRILL_B, track_id=2)], [], make_frame())
    assert collector.types == [EventType.VEHICLE_DETECTED] * 2


def test_the_memory_is_on_by_default() -> None:
    assert EventsConfig().static_memory_s == 1800.0


# ---------------------------------------------------------------------------------------
# Places the owner marked as false alarms: the grill again, but this time corrected by hand,
# and kept for good - the automatic spot memory is off in every test below.
# ---------------------------------------------------------------------------------------
def marked(box: tuple[float, float, float, float], frame: Frame, *, kind: str = "vehicle",
           rule_id: str = "r1", expires: int | None = None) -> SuppressionRule:
    x1, y1, x2, y2 = box
    w, h = frame.width, frame.height
    return SuppressionRule(rule_id, kind, BBox(x1 / w, y1 / h, x2 / w, y2 / h), expires)


def test_a_place_marked_as_a_false_alarm_stays_quiet(camera_config, collector, make_frame) -> None:
    frame = make_frame()
    engine = build_engine(camera_config, collector, suppressions=[marked(GRILL_A[1], frame)])
    for track_id, boxes in enumerate((GRILL_A, GRILL_B, GRILL_A), start=1):
        engine.process_tracks([moving_track(*boxes, track_id=track_id)], [], frame)
    assert collector.events == []


def test_a_mark_is_for_one_kind_of_thing(camera_config, collector, make_frame) -> None:
    """The grill was dismissed as a car; a person standing there is still reported."""
    frame = make_frame()
    engine = build_engine(camera_config, collector, suppressions=[marked(GRILL_A[1], frame)])
    engine.process_tracks([moving_track(*GRILL_A, label="person")], [], frame)
    assert collector.types == [EventType.PERSON_DETECTED]


def test_a_vehicle_elsewhere_is_still_reported(camera_config, collector, make_frame) -> None:
    frame = make_frame()
    engine = build_engine(camera_config, collector, suppressions=[marked(GRILL_A[1], frame)])
    driveway = ((200.0, 60.0, 300.0, 120.0), (160.0, 60.0, 260.0, 120.0))
    engine.process_tracks([moving_track(*driveway)], [], frame)
    assert collector.types == [EventType.VEHICLE_DETECTED]


def test_someone_small_walking_through_a_large_marked_patch_is_reported(
    camera_config, collector, make_frame
) -> None:
    """A dismissed shadow covering half the lawn must not hide a person crossing it."""
    frame = make_frame()
    shadow = (0.0, 0.0, 200.0, 170.0)
    engine = build_engine(camera_config, collector,
                          suppressions=[marked(shadow, frame, kind="person")])
    walker = ((60.0, 60.0, 80.0, 110.0), (90.0, 60.0, 110.0, 110.0))
    engine.process_tracks([moving_track(*walker, label="person")], [], frame)
    assert collector.types == [EventType.PERSON_DETECTED]
    # The shadow itself, wobbling, stays quiet.
    wobble = ((0.0, 0.0, 200.0, 170.0), (0.0, 0.0, 200.0, 120.0))  # the height jumps
    engine.process_tracks([moving_track(*wobble, label="person", track_id=2)], [], frame)
    assert collector.types == [EventType.PERSON_DETECTED]


def test_an_expired_mark_no_longer_applies(camera_config, collector, make_frame) -> None:
    frame = make_frame()
    rule = marked(GRILL_A[1], frame, expires=wall_ms() - 1)
    engine = build_engine(camera_config, collector, suppressions=[rule])
    engine.process_tracks([moving_track(*GRILL_A)], [], frame)
    assert collector.types == [EventType.VEHICLE_DETECTED]


def test_marks_are_added_and_taken_back_without_a_restart(
    camera_config, collector, make_frame
) -> None:
    frame = make_frame()
    engine = build_engine(camera_config, collector)
    engine.add_suppression(marked(GRILL_A[1], frame, rule_id="grill"))
    engine.process_tracks([moving_track(*GRILL_A, track_id=1)], [], frame)
    assert collector.events == []
    engine.remove_suppression("grill")
    engine.process_tracks([moving_track(*GRILL_B, track_id=2)], [], frame)
    assert collector.types == [EventType.VEHICLE_DETECTED]


def test_adding_the_same_mark_twice_keeps_one(camera_config, collector, make_frame) -> None:
    frame = make_frame()
    engine = build_engine(camera_config, collector)
    engine.add_suppression(marked(GRILL_A[1], frame, rule_id="grill"))
    engine.add_suppression(marked(GRILL_A[1], frame, rule_id="grill"))
    engine.remove_suppression("grill")
    engine.process_tracks([moving_track(*GRILL_A)], [], frame)
    assert collector.types == [EventType.VEHICLE_DETECTED]


def test_leaving_a_marked_place_gets_an_object_reported(
    camera_config, collector, make_frame
) -> None:
    """Held back at the marked place, not dismissed for good: the same track, moved, counts."""
    frame = make_frame()
    engine = build_engine(camera_config, collector, suppressions=[marked(GRILL_A[1], frame)])
    engine.process_tracks([moving_track(*GRILL_A, track_id=7)], [], frame)
    away = ((0.0, 86.0, 36.0, 145.0), (220.0, 60.0, 300.0, 120.0))
    engine.process_tracks([moving_track(*away, track_id=7)], [], frame)
    assert collector.types == [EventType.VEHICLE_DETECTED]


def test_a_rule_is_read_from_its_stored_row() -> None:
    rule = SuppressionRule.from_row({"rule_id": "r1", "kind": "vehicle", "x1": 0.1, "y1": 0.2,
                                     "x2": 0.3, "y2": 0.4, "expires_wall_ms": None})
    assert rule == SuppressionRule("r1", "vehicle", BBox(0.1, 0.2, 0.3, 0.4), None)
    later = SuppressionRule.from_row({"rule_id": "r2", "kind": "person", "x1": 0, "y1": 0,
                                      "x2": 1, "y2": 1, "expires_wall_ms": 99})
    assert later.expires_wall_ms == 99


# ---------------------------------------------------------------------------------------
# A watched zone's sensitivity: the confidence an object needs there
# ---------------------------------------------------------------------------------------
@pytest.mark.parametrize(("sensitivity", "confidence", "reported"), [
    ("medium", 0.55, True), ("medium", 0.45, False),  # exactly the old threshold
    ("low", 0.60, False), ("low", 0.70, True),         # a busy street asks more
    ("high", 0.40, True), ("high", 0.30, False),       # the front door asks less
])
def test_a_zones_sensitivity_moves_the_confidence_needed(
    camera_config, collector, make_frame, sensitivity: str, confidence: float, reported: bool
) -> None:
    engine = build_engine(camera_config, collector, min_confidence=0.5,
                          zones=[zone(sensitivity=sensitivity)])
    engine.process_tracks([make_track(confidence=confidence)], [], make_frame())
    assert (collector.types == [EventType.PERSON_DETECTED]) is reported


def test_without_a_watched_zone_the_threshold_is_unchanged(camera_config, collector,
                                                             make_frame) -> None:
    engine = build_engine(camera_config, collector, min_confidence=0.5)
    engine.process_tracks([make_track(track_id=1, confidence=0.45)], [], make_frame())
    engine.process_tracks([make_track(track_id=2, confidence=0.55)], [], make_frame())
    assert collector.types == [EventType.PERSON_DETECTED]


def test_the_shifted_threshold_stays_within_zero_and_one(camera_config, collector,
                                                         make_frame) -> None:
    strict = build_engine(camera_config, collector, min_confidence=0.95,
                          zones=[zone(sensitivity="low")])
    strict.process_tracks([make_track(confidence=0.99)], [], make_frame())
    assert collector.events == [], "0.95 + 0.15 is capped at 1.0, which 0.99 does not reach"
    assert strict._min_confidence(zone(sensitivity="low")) == 1.0
    assert strict._min_confidence(None) == 0.95
    lenient = build_engine(camera_config, collector, min_confidence=0.1)
    assert lenient._min_confidence(zone(sensitivity="high")) == 0.0


def test_left_objects_keep_the_plain_threshold(camera_config, collector, make_frame) -> None:
    """A bag left behind has no zone setting of its own; a sensitive zone must not lower its bar."""
    engine = build_engine(camera_config, collector, min_confidence=0.5,
                          zones=[zone(sensitivity="high")])
    engine.process_tracks([make_track(track_id=1, label="backpack", confidence=0.4)], [],
                          make_frame())
    assert engine._stationary == {}
    engine.process_tracks([make_track(track_id=2, label="backpack", confidence=0.6)], [],
                          make_frame())
    assert list(engine._stationary) == [2]


def test_transient_bag_tracks_expire_after_grace(camera_config, collector, make_frame,
                                                 monkeypatch):
    now = 1.0
    monkeypatch.setattr("gorgona.pipeline.events.monotonic", lambda: now)
    engine = build_engine(camera_config, collector, object_persist_s=5.0)
    engine.process_tracks([make_track(track_id=i, label="backpack") for i in range(100)],
                          [], make_frame())
    now += .1
    engine.process_tracks([], [], make_frame())
    assert len(engine._stationary) == 100
    now += 599
    engine.process_tracks([], [], make_frame())
    assert not engine._stationary and not collector.events
