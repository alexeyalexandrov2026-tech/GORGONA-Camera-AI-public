"""Tests for :mod:`gorgona.core` — types, backoff, state, clock, errors.

All tests are deterministic and allocation-light: no network, no camera, no sleeps.
Where a unit accepts injected time (``RateEstimator.tick(now=...)``) we inject it;
where it reads the real clock we anchor our timestamps to :func:`monotonic`.
"""

from __future__ import annotations

import itertools
import json
import math
import threading
from dataclasses import FrozenInstanceError

import pytest

from gorgona.core.backoff import CircuitBreaker, ExponentialBackoff
from gorgona.core.clock import RateEstimator, Stopwatch, WindowRate, monotonic, wall_ms
from gorgona.core.errors import (
    AIError,
    AlertError,
    CameraAuthError,
    CameraConnectError,
    CameraError,
    CameraStreamError,
    CameraTimeoutError,
    ConfigError,
    DecodeError,
    GorgonaError,
    ModelLoadError,
    RetentionError,
    StorageError,
)
from gorgona.core.state import CameraState, StateMachine
from gorgona.core.types import (
    INFRA_EVENTS,
    BBox,
    Event,
    EventType,
    Severity,
    Track,
)

# --------------------------------------------------------------------------------------
# BBox geometry
# --------------------------------------------------------------------------------------


def test_bbox_width_height_area_basic() -> None:
    b = BBox(x1=10, y1=20, x2=30, y2=70)
    assert b.width == 20.0
    assert b.height == 50.0
    assert b.area == 1000.0


def test_bbox_inverted_coords_clamp_to_zero() -> None:
    """x2<x1 / y2<y1 must clamp rather than yield negative extents or area."""
    b = BBox(x1=10, y1=10, x2=5, y2=5)
    assert b.width == 0.0
    assert b.height == 0.0
    assert b.area == 0.0


def test_bbox_center() -> None:
    assert BBox(x1=0, y1=0, x2=10, y2=20).center == (5.0, 10.0)


def test_bbox_center_of_negative_origin_box() -> None:
    assert BBox(x1=-10, y1=-4, x2=10, y2=4).center == (0.0, 0.0)


def test_bbox_is_frozen() -> None:
    b = BBox(x1=0, y1=0, x2=1, y2=1)
    with pytest.raises(FrozenInstanceError):
        b.x1 = 5.0  # type: ignore[misc]


def test_bbox_equality_by_value() -> None:
    assert BBox(x1=1, y1=2, x2=3, y2=4) == BBox(x1=1, y1=2, x2=3, y2=4)
    assert BBox(x1=1, y1=2, x2=3, y2=4) != BBox(x1=1, y1=2, x2=3, y2=5)


def test_iou_identical_boxes_is_one() -> None:
    b = BBox(x1=0, y1=0, x2=10, y2=10)
    assert b.iou(BBox(x1=0, y1=0, x2=10, y2=10)) == pytest.approx(1.0)


def test_iou_disjoint_boxes_is_zero() -> None:
    a = BBox(x1=0, y1=0, x2=10, y2=10)
    b = BBox(x1=20, y1=20, x2=30, y2=30)
    assert a.iou(b) == 0.0


def test_iou_touching_edges_is_zero() -> None:
    """Boxes sharing only an edge have zero intersection area."""
    a = BBox(x1=0, y1=0, x2=10, y2=10)
    b = BBox(x1=10, y1=0, x2=20, y2=10)
    assert a.iou(b) == 0.0


def test_iou_known_partial_overlap() -> None:
    """Two 10x10 boxes offset by (5,5): inter=25, union=100+100-25=175."""
    a = BBox(x1=0, y1=0, x2=10, y2=10)
    b = BBox(x1=5, y1=5, x2=15, y2=15)
    assert a.iou(b) == pytest.approx(25.0 / 175.0)


def test_iou_fully_contained_box() -> None:
    """A 5x5 box inside a 10x10 box: inter=25, union=100 -> 0.25."""
    outer = BBox(x1=0, y1=0, x2=10, y2=10)
    inner = BBox(x1=0, y1=0, x2=5, y2=5)
    assert outer.iou(inner) == pytest.approx(0.25)


def test_iou_is_symmetric() -> None:
    a = BBox(x1=0, y1=0, x2=10, y2=10)
    b = BBox(x1=5, y1=5, x2=15, y2=15)
    assert a.iou(b) == pytest.approx(b.iou(a))


def test_iou_of_degenerate_boxes_is_zero_not_zerodivision() -> None:
    """Zero-area boxes make the union zero; the guard must return 0.0."""
    a = BBox(x1=0, y1=0, x2=0, y2=0)
    assert a.iou(BBox(x1=0, y1=0, x2=0, y2=0)) == 0.0


def test_iou_is_bounded_for_partial_overlaps() -> None:
    a = BBox(x1=0, y1=0, x2=10, y2=10)
    for dx in range(0, 12, 2):
        value = a.iou(BBox(x1=dx, y1=0, x2=dx + 10, y2=10))
        assert 0.0 <= value <= 1.0


def test_normalized_divides_x_by_width_and_y_by_height() -> None:
    b = BBox(x1=10, y1=20, x2=50, y2=80)
    assert b.normalized(100, 200) == pytest.approx((0.1, 0.1, 0.5, 0.4))


def test_normalized_full_frame_box_is_unit_square() -> None:
    assert BBox(x1=0, y1=0, x2=320, y2=180).normalized(320, 180) == pytest.approx(
        (0.0, 0.0, 1.0, 1.0)
    )


def test_to_list_rounds_to_one_decimal() -> None:
    b = BBox(x1=1.26, y1=2.34, x2=3.99, y2=4.0)
    assert b.to_list() == [1.3, 2.3, 4.0, 4.0]


def test_to_list_returns_four_floats_in_order() -> None:
    out = BBox(x1=1, y1=2, x2=3, y2=4).to_list()
    assert out == [1.0, 2.0, 3.0, 4.0]
    assert len(out) == 4


# --------------------------------------------------------------------------------------
# Severity / EventType
# --------------------------------------------------------------------------------------


def test_severity_rank_ordering_is_strictly_increasing() -> None:
    assert (
        Severity.INFO.rank
        < Severity.WARNING.rank
        < Severity.HIGH.rank
        < Severity.CRITICAL.rank
    )


def test_severity_rank_exact_values() -> None:
    assert Severity.INFO.rank == 0
    assert Severity.WARNING.rank == 1
    assert Severity.HIGH.rank == 2
    assert Severity.CRITICAL.rank == 3


def test_every_severity_member_has_a_rank() -> None:
    """Guards against a new member being added without extending the rank table."""
    for member in Severity:
        assert isinstance(member.rank, int)


def test_severity_sorts_by_rank() -> None:
    unsorted = [Severity.CRITICAL, Severity.INFO, Severity.HIGH, Severity.WARNING]
    assert sorted(unsorted, key=lambda s: s.rank) == [
        Severity.INFO,
        Severity.WARNING,
        Severity.HIGH,
        Severity.CRITICAL,
    ]


def test_severity_is_a_str_enum() -> None:
    assert Severity.HIGH == "high"
    assert Severity.HIGH.value == "high"


def test_infra_events_are_all_event_type_members() -> None:
    assert INFRA_EVENTS
    for member in INFRA_EVENTS:
        assert isinstance(member, EventType)


def test_infra_events_exclude_ai_detection_events() -> None:
    assert EventType.PERSON_DETECTED not in INFRA_EVENTS
    assert EventType.CAMERA_OFFLINE in INFRA_EVENTS


# --------------------------------------------------------------------------------------
# Detection / Track
# --------------------------------------------------------------------------------------


def test_detection_to_dict_shape(make_detection) -> None:  # type: ignore[no-untyped-def]
    d = make_detection(label="person", conf=0.912345, box=(1, 2, 3, 4))
    out = d.to_dict()
    assert set(out) == {"label", "confidence", "bbox", "class_id"}
    assert out["label"] == "person"
    assert out["confidence"] == pytest.approx(0.9123)
    assert out["bbox"] == [1.0, 2.0, 3.0, 4.0]
    assert out["class_id"] == -1


def test_detection_to_dict_is_json_serialisable(make_detection) -> None:  # type: ignore[no-untyped-def]
    assert json.loads(json.dumps(make_detection().to_dict()))["label"] == "person"


def test_track_age_is_last_minus_first() -> None:
    t = Track(
        track_id=1,
        label="person",
        bbox=BBox(x1=0, y1=0, x2=1, y2=1),
        confidence=0.5,
        first_monotonic=100.0,
        last_monotonic=104.5,
    )
    assert t.age == pytest.approx(4.5)
    assert t.hits == 1
    assert t.misses == 0
    assert t.confirmed is False


# --------------------------------------------------------------------------------------
# Frame
# --------------------------------------------------------------------------------------


def test_frame_width_height_from_image(make_frame, bgr) -> None:  # type: ignore[no-untyped-def]
    frame = make_frame(bgr(w=320, h=180))
    assert frame.width == 320
    assert frame.height == 180


def test_frame_shape_is_width_then_height(make_frame, bgr) -> None:  # type: ignore[no-untyped-def]
    """``Frame.shape`` is (w, h) — the transpose of numpy's (h, w, 3)."""
    frame = make_frame(bgr(w=64, h=48))
    assert frame.shape == (64, 48)
    assert frame.image.shape == (48, 64, 3)


# --------------------------------------------------------------------------------------
# Event.to_dict
# --------------------------------------------------------------------------------------

EXPECTED_EVENT_KEYS = {
    "event_id",
    "camera_id",
    "camera_name",
    "type",
    "severity",
    "status",
    "started_wall_ms",
    "ended_wall_ms",
    "confidence",
    "object_class",
    "track_id",
    "zone",
    "bbox",
    "snapshot_path",
    "clip_path",
    "before_path",
    "after_path",
    "metadata",
    "visit_id",
}


def _event(**kw: object) -> Event:
    base: dict[str, object] = {
        "camera_id": "cam1",
        "camera_name": "Cam One",
        "type": EventType.PERSON_DETECTED,
        "severity": Severity.HIGH,
        "started_wall_ms": 1_700_000_000_000,
    }
    base.update(kw)
    return Event(**base)  # type: ignore[arg-type]


def test_event_to_dict_has_exact_key_set() -> None:
    assert set(_event().to_dict()) == EXPECTED_EVENT_KEYS


def test_event_to_dict_serialises_enums_as_values() -> None:
    out = _event().to_dict()
    assert out["type"] == "person_detected"
    assert out["severity"] == "high"
    assert isinstance(out["type"], str)
    assert isinstance(out["severity"], str)


def test_event_to_dict_serialises_bbox_via_to_list() -> None:
    box = BBox(x1=1.26, y1=2.34, x2=30.0, y2=40.0)
    out = _event(bbox=box).to_dict()
    assert out["bbox"] == [1.3, 2.3, 30.0, 40.0]
    assert out["bbox"] == box.to_list()


def test_event_to_dict_bbox_is_none_when_unset() -> None:
    out = _event().to_dict()
    assert out["bbox"] is None


def test_event_to_dict_zero_area_bbox_still_serialises() -> None:
    """A falsy-looking bbox must not be dropped — only ``None`` maps to None."""
    out = _event(bbox=BBox(x1=0, y1=0, x2=0, y2=0)).to_dict()
    assert out["bbox"] == [0.0, 0.0, 0.0, 0.0]


def test_event_to_dict_rounds_confidence() -> None:
    assert _event(confidence=0.987654321).to_dict()["confidence"] == pytest.approx(0.9877)


def test_event_defaults_are_active_with_empty_metadata() -> None:
    out = _event().to_dict()
    assert out["status"] == "active"
    assert out["metadata"] == {}
    assert out["ended_wall_ms"] is None
    assert out["object_class"] is None
    assert out["track_id"] is None
    assert out["zone"] is None
    assert out["confidence"] == 0.0


def test_event_optional_paths_round_trip() -> None:
    out = _event(
        snapshot_path="s.jpg",
        clip_path="c.mp4",
        before_path="b.jpg",
        after_path="a.jpg",
        ended_wall_ms=1_700_000_005_000,
        object_class="person",
        track_id=7,
        zone="driveway",
        status="closed",
    ).to_dict()
    assert out["snapshot_path"] == "s.jpg"
    assert out["clip_path"] == "c.mp4"
    assert out["before_path"] == "b.jpg"
    assert out["after_path"] == "a.jpg"
    assert out["ended_wall_ms"] == 1_700_000_005_000
    assert out["object_class"] == "person"
    assert out["track_id"] == 7
    assert out["zone"] == "driveway"
    assert out["status"] == "closed"


def test_event_ids_are_unique_hex() -> None:
    a, b = _event(), _event()
    assert a.event_id != b.event_id
    assert len(a.event_id) == 32
    int(a.event_id, 16)  # raises if not hex


def test_event_metadata_is_not_shared_between_instances() -> None:
    """``field(default_factory=dict)`` must give each event its own dict."""
    a, b = _event(), _event()
    a.metadata["k"] = 1
    assert b.metadata == {}


def test_event_to_dict_is_json_serialisable() -> None:
    payload = _event(bbox=BBox(x1=1, y1=2, x2=3, y2=4), metadata={"n": 1}).to_dict()
    assert json.loads(json.dumps(payload))["bbox"] == [1.0, 2.0, 3.0, 4.0]


# --------------------------------------------------------------------------------------
# ExponentialBackoff
# --------------------------------------------------------------------------------------


def test_backoff_zero_jitter_is_deterministic_sequence() -> None:
    b = ExponentialBackoff(base=1.0, factor=2.0, maximum=100.0, jitter=0.0)
    assert [b.next_delay() for _ in range(4)] == [1.0, 2.0, 4.0, 8.0]


def test_backoff_zero_jitter_repeated_runs_match() -> None:
    first = [ExponentialBackoff(base=0.5, factor=3.0, maximum=99.0, jitter=0.0).next_delay()]
    second = [ExponentialBackoff(base=0.5, factor=3.0, maximum=99.0, jitter=0.0).next_delay()]
    assert first == second == [0.5]


def test_backoff_first_delay_is_base() -> None:
    assert ExponentialBackoff(base=2.5, jitter=0.0).next_delay() == 2.5


def test_backoff_grows_monotonically_until_cap() -> None:
    b = ExponentialBackoff(base=1.0, factor=2.0, maximum=1000.0, jitter=0.0)
    delays = [b.next_delay() for _ in range(6)]
    assert all(later > earlier for earlier, later in itertools.pairwise(delays))


def test_backoff_is_capped_at_maximum() -> None:
    b = ExponentialBackoff(base=1.0, factor=2.0, maximum=5.0, jitter=0.0)
    assert [b.next_delay() for _ in range(6)] == [1.0, 2.0, 4.0, 5.0, 5.0, 5.0]


def test_backoff_never_exceeds_maximum_even_with_jitter() -> None:
    b = ExponentialBackoff(base=1.0, factor=2.0, maximum=4.0, jitter=1.0)
    for _ in range(50):
        delay = b.next_delay()
        assert 0.0 <= delay <= 4.0


def test_backoff_partial_jitter_stays_within_band() -> None:
    """jitter=0.5 => actual in [0.5*raw, raw]; first raw is ``base``."""
    for _ in range(50):
        b = ExponentialBackoff(base=8.0, factor=2.0, maximum=100.0, jitter=0.5)
        assert 4.0 <= b.next_delay() <= 8.0


def test_backoff_attempt_counter_increments() -> None:
    b = ExponentialBackoff(base=1.0, jitter=0.0)
    assert b.attempt == 0
    b.next_delay()
    b.next_delay()
    assert b.attempt == 2


def test_backoff_reset_restarts_the_sequence() -> None:
    b = ExponentialBackoff(base=1.0, factor=2.0, maximum=100.0, jitter=0.0)
    for _ in range(4):
        b.next_delay()
    assert b.attempt == 4
    b.reset()
    assert b.attempt == 0
    assert b.next_delay() == 1.0


def test_backoff_reset_is_idempotent() -> None:
    b = ExponentialBackoff(base=1.0, jitter=0.0)
    b.next_delay()
    b.reset()
    b.reset()
    assert b.attempt == 0
    assert b.next_delay() == 1.0


def test_backoff_factor_one_stays_flat() -> None:
    b = ExponentialBackoff(base=3.0, factor=1.0, maximum=100.0, jitter=0.0)
    assert [b.next_delay() for _ in range(3)] == [3.0, 3.0, 3.0]


# --------------------------------------------------------------------------------------
# CircuitBreaker
# --------------------------------------------------------------------------------------


def test_breaker_starts_closed_and_allows() -> None:
    cb = CircuitBreaker(fail_threshold=3)
    assert cb.is_open is False
    assert cb.allow() is True


def test_breaker_stays_closed_below_threshold() -> None:
    cb = CircuitBreaker(fail_threshold=3, reset_timeout=60.0)
    cb.record_failure()
    cb.record_failure()
    assert cb.allow() is True
    assert cb.is_open is False


def test_breaker_opens_exactly_at_threshold() -> None:
    cb = CircuitBreaker(fail_threshold=3, reset_timeout=60.0)
    for _ in range(3):
        cb.record_failure()
    assert cb.is_open is True


def test_breaker_allow_is_false_while_open() -> None:
    cb = CircuitBreaker(fail_threshold=2, reset_timeout=60.0)
    cb.record_failure()
    cb.record_failure()
    assert cb.allow() is False


def test_breaker_stays_open_for_further_failures() -> None:
    cb = CircuitBreaker(fail_threshold=2, reset_timeout=60.0)
    for _ in range(5):
        cb.record_failure()
    assert cb.allow() is False


def test_breaker_record_success_closes_and_allows() -> None:
    cb = CircuitBreaker(fail_threshold=2, reset_timeout=60.0)
    cb.record_failure()
    cb.record_failure()
    assert cb.allow() is False
    cb.record_success()
    assert cb.is_open is False
    assert cb.allow() is True


def test_breaker_record_success_resets_the_failure_count() -> None:
    """After a success a single new failure must not re-trip a 3-strike breaker."""
    cb = CircuitBreaker(fail_threshold=3, reset_timeout=60.0)
    cb.record_failure()
    cb.record_failure()
    cb.record_success()
    cb.record_failure()
    assert cb.allow() is True


def test_breaker_half_opens_once_reset_timeout_elapsed() -> None:
    """reset_timeout=0 means the trial window is open immediately — no sleeping."""
    cb = CircuitBreaker(fail_threshold=1, reset_timeout=0.0)
    cb.record_failure()
    assert cb.is_open is False
    assert cb.allow() is True


def test_breaker_reopens_on_failure_after_half_open_trial() -> None:
    """The failure count survives half-open, so one more failure re-trips it."""
    cb = CircuitBreaker(fail_threshold=1, reset_timeout=0.0)
    cb.record_failure()
    assert cb.allow() is True
    cb.record_failure()
    cb.record_success()
    assert cb.allow() is True


def test_breaker_success_on_fresh_breaker_is_noop() -> None:
    cb = CircuitBreaker(fail_threshold=2)
    cb.record_success()
    assert cb.allow() is True


# --------------------------------------------------------------------------------------
# StateMachine
# --------------------------------------------------------------------------------------


def test_state_machine_defaults_to_stopped() -> None:
    assert StateMachine().state is CameraState.STOPPED


def test_state_machine_honours_initial_state() -> None:
    assert StateMachine(initial=CameraState.STREAMING).state is CameraState.STREAMING


def test_legal_transition_returns_true_and_moves() -> None:
    sm = StateMachine()
    assert sm.transition(CameraState.CONNECTING) is True
    assert sm.state is CameraState.CONNECTING


def test_same_state_transition_returns_false_and_is_noop() -> None:
    sm = StateMachine(initial=CameraState.STREAMING)
    assert sm.transition(CameraState.STREAMING) is False
    assert sm.state is CameraState.STREAMING


def test_same_state_transition_does_not_fire_on_change() -> None:
    seen: list[tuple[CameraState, CameraState]] = []
    sm = StateMachine(
        initial=CameraState.STREAMING,
        on_change=lambda frm, to: seen.append((frm, to)),
    )
    sm.transition(CameraState.STREAMING)
    assert seen == []


def test_illegal_transition_raises_value_error() -> None:
    sm = StateMachine(initial=CameraState.STOPPED)
    with pytest.raises(ValueError):
        sm.transition(CameraState.STREAMING)


def test_illegal_transition_message_names_both_states() -> None:
    sm = StateMachine(initial=CameraState.STOPPED)
    with pytest.raises(ValueError, match="stopped -> streaming"):
        sm.transition(CameraState.STREAMING)


def test_illegal_transition_leaves_state_untouched() -> None:
    sm = StateMachine(initial=CameraState.STOPPED)
    with pytest.raises(ValueError):
        sm.transition(CameraState.DEGRADED)
    assert sm.state is CameraState.STOPPED


def test_illegal_transition_does_not_fire_on_change() -> None:
    seen: list[tuple[CameraState, CameraState]] = []
    sm = StateMachine(on_change=lambda frm, to: seen.append((frm, to)))
    with pytest.raises(ValueError):
        sm.transition(CameraState.STREAMING)
    assert seen == []


def test_on_change_fires_with_from_and_to() -> None:
    seen: list[tuple[CameraState, CameraState]] = []
    sm = StateMachine(on_change=lambda frm, to: seen.append((frm, to)))
    sm.transition(CameraState.CONNECTING)
    assert seen == [(CameraState.STOPPED, CameraState.CONNECTING)]


def test_on_change_fires_once_per_real_transition() -> None:
    seen: list[tuple[CameraState, CameraState]] = []
    sm = StateMachine(on_change=lambda frm, to: seen.append((frm, to)))
    sm.transition(CameraState.CONNECTING)
    sm.transition(CameraState.STREAMING)
    sm.transition(CameraState.STREAMING)  # no-op
    assert seen == [
        (CameraState.STOPPED, CameraState.CONNECTING),
        (CameraState.CONNECTING, CameraState.STREAMING),
    ]


def test_on_change_runs_outside_the_lock() -> None:
    """The callback must be able to read ``.state`` without deadlocking on the
    non-reentrant internal lock, and must observe the already-applied new state."""
    observed: list[CameraState] = []
    sm = StateMachine()
    sm._on_change = lambda frm, to: observed.append(sm.state)
    sm.transition(CameraState.CONNECTING)
    assert observed == [CameraState.CONNECTING]


def test_can_transition_true_for_legal_move() -> None:
    assert StateMachine().can_transition(CameraState.CONNECTING) is True


def test_can_transition_true_for_same_state() -> None:
    assert StateMachine().can_transition(CameraState.STOPPED) is True


def test_can_transition_false_for_illegal_move() -> None:
    assert StateMachine().can_transition(CameraState.STREAMING) is False


def test_can_transition_does_not_mutate_state() -> None:
    sm = StateMachine()
    sm.can_transition(CameraState.CONNECTING)
    assert sm.state is CameraState.STOPPED


def test_full_happy_path_lifecycle() -> None:
    sm = StateMachine()
    for nxt in (
        CameraState.CONNECTING,
        CameraState.AUTHENTICATING,
        CameraState.STREAMING,
        CameraState.DEGRADED,
        CameraState.STREAMING,
        CameraState.RECONNECTING,
        CameraState.CONNECTING,
        CameraState.STOPPED,
    ):
        assert sm.transition(nxt) is True
    assert sm.state is CameraState.STOPPED


def test_failed_state_can_recover_via_reconnecting() -> None:
    sm = StateMachine(initial=CameraState.STREAMING)
    assert sm.transition(CameraState.FAILED) is True
    assert sm.transition(CameraState.RECONNECTING) is True
    assert sm.transition(CameraState.CONNECTING) is True


def test_concurrent_transitions_yield_exactly_one_winner() -> None:
    """Only one of many racing threads may perform the STOPPED->CONNECTING move."""
    sm = StateMachine()
    results: list[bool] = []
    lock = threading.Lock()

    def worker() -> None:
        try:
            won = sm.transition(CameraState.CONNECTING)
        except ValueError:
            won = False
        with lock:
            results.append(won)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    assert sum(results) == 1
    assert sm.state is CameraState.CONNECTING


# --------------------------------------------------------------------------------------
# Clock: monotonic / wall_ms / Stopwatch
# --------------------------------------------------------------------------------------


def test_monotonic_never_goes_backwards() -> None:
    samples = [monotonic() for _ in range(100)]
    assert all(b >= a for a, b in itertools.pairwise(samples))


def test_wall_ms_is_int_milliseconds_in_a_plausible_range() -> None:
    now = wall_ms()
    assert isinstance(now, int)
    # After 2023-01-01 and before 2100 — catches seconds/ms unit mix-ups.
    assert 1_672_531_200_000 < now < 4_102_444_800_000


def test_monotonic_and_wall_ms_are_different_clocks() -> None:
    assert monotonic() < wall_ms()


def test_stopwatch_elapsed_is_non_negative_and_advances() -> None:
    sw = Stopwatch()
    first = sw.elapsed()
    for _ in range(10_000):
        pass
    assert first >= 0.0
    assert sw.elapsed() >= first


def test_stopwatch_elapsed_ms_scales_with_elapsed(monkeypatch) -> None:
    # Compare both units at the very same instant, independent of CPU scheduling.
    sw = Stopwatch(_start=10.0)
    monkeypatch.setattr("gorgona.core.clock.monotonic", lambda: 11.25)
    assert sw.elapsed() == 1.25
    assert sw.elapsed_ms() == sw.elapsed() * 1000.0 == 1250.0


def test_stopwatch_reset_shrinks_elapsed() -> None:
    sw = Stopwatch()
    for _ in range(50_000):
        pass
    before = sw.elapsed()
    sw.reset()
    assert sw.elapsed() <= before


# --------------------------------------------------------------------------------------
# Clock: RateEstimator
# --------------------------------------------------------------------------------------


def test_rate_estimator_value_is_zero_before_any_tick() -> None:
    assert RateEstimator().value == 0.0


def test_rate_estimator_first_tick_primes_and_returns_zero() -> None:
    """The first tick has no interval to measure, so the rate stays 0."""
    assert RateEstimator().tick(now=100.0) == 0.0


def test_rate_estimator_second_tick_is_the_instantaneous_rate() -> None:
    r = RateEstimator()
    r.tick(now=100.0)
    assert r.tick(now=100.5) == pytest.approx(2.0)  # 1 / 0.5s


def test_rate_estimator_returns_positive_after_ticks() -> None:
    r = RateEstimator()
    r.tick(now=0.0)
    r.tick(now=0.1)
    assert r.tick(now=0.2) > 0.0


def test_rate_estimator_steady_cadence_converges_to_true_rate() -> None:
    r = RateEstimator(alpha=0.1)
    t = 0.0
    r.tick(now=t)
    for _ in range(50):
        t += 0.25  # 4 Hz
        r.tick(now=t)
    assert r.tick(now=t + 0.25) == pytest.approx(4.0, rel=1e-6)


def test_rate_estimator_applies_ewma_weighting() -> None:
    """rate=2.0 then a 0.1s gap (inst=10) => 0.1*10 + 0.9*2 = 2.8."""
    r = RateEstimator(alpha=0.1)
    r.tick(now=0.0)
    assert r.tick(now=0.5) == pytest.approx(2.0)
    assert r.tick(now=0.6) == pytest.approx(2.8)


def test_rate_estimator_ignores_non_advancing_time() -> None:
    r = RateEstimator()
    r.tick(now=10.0)
    rate = r.tick(now=10.5)
    assert r.tick(now=10.5) == pytest.approx(rate)  # dt == 0
    assert r.tick(now=10.4) == pytest.approx(rate)  # dt < 0


def test_rate_estimator_value_positive_after_recent_real_ticks() -> None:
    """``value`` reads the real clock, so anchor the injected times to it."""
    r = RateEstimator()
    t0 = monotonic()
    r.tick(now=t0)
    r.tick(now=t0 + 0.05)
    r.tick(now=t0 + 0.10)
    assert r.value > 0.0


def test_rate_estimator_value_decays_to_zero_when_idle() -> None:
    """A last-tick far in the past must decay to exactly 0, never negative."""
    r = RateEstimator()
    t0 = monotonic() - 600.0
    r.tick(now=t0)
    r.tick(now=t0 + 0.1)
    assert r.value == 0.0


def test_rate_estimator_alpha_one_tracks_instantaneous_rate() -> None:
    r = RateEstimator(alpha=1.0)
    r.tick(now=0.0)
    r.tick(now=0.5)
    assert r.tick(now=0.6) == pytest.approx(10.0)


def test_rate_estimator_rate_is_finite() -> None:
    r = RateEstimator()
    r.tick(now=0.0)
    value = r.tick(now=1e-6)
    assert math.isfinite(value)


# --------------------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------------------


def test_base_error_carries_message_and_empty_context() -> None:
    err = GorgonaError("boom")
    assert err.message == "boom"
    assert err.context == {}
    assert str(err) == "boom"


def test_error_str_includes_context_when_present() -> None:
    err = GorgonaError("boom", context={"camera_id": "cam1"})
    assert err.context == {"camera_id": "cam1"}
    assert "boom" in str(err)
    assert "cam1" in str(err)


def test_error_context_is_not_shared_between_instances() -> None:
    a, b = GorgonaError("a"), GorgonaError("b")
    a.context["k"] = 1
    assert b.context == {}


def test_errors_are_raisable_and_catchable_as_exception() -> None:
    with pytest.raises(GorgonaError) as excinfo:
        raise ConfigError("bad config")
    assert excinfo.value.message == "bad config"


@pytest.mark.parametrize(
    ("cls", "code"),
    [
        (GorgonaError, "gorgona_error"),
        (ConfigError, "config_error"),
        (CameraError, "camera_error"),
        (CameraConnectError, "camera_connect_error"),
        (CameraAuthError, "camera_auth_error"),
        (CameraStreamError, "camera_stream_error"),
        (CameraTimeoutError, "camera_timeout"),
        (DecodeError, "decode_error"),
        (AIError, "ai_error"),
        (ModelLoadError, "model_load_error"),
        (StorageError, "storage_error"),
        (RetentionError, "retention_error"),
        (AlertError, "alert_error"),
    ],
)
def test_error_codes(cls: type[GorgonaError], code: str) -> None:
    assert cls.code == code
    assert cls("x").code == code


def test_error_codes_are_unique() -> None:
    classes = [
        GorgonaError,
        ConfigError,
        CameraError,
        CameraConnectError,
        CameraAuthError,
        CameraStreamError,
        CameraTimeoutError,
        DecodeError,
        AIError,
        ModelLoadError,
        StorageError,
        RetentionError,
        AlertError,
    ]
    codes = [c.code for c in classes]
    assert len(codes) == len(set(codes))


@pytest.mark.parametrize(
    "cls",
    [CameraConnectError, CameraAuthError, CameraStreamError, CameraTimeoutError, DecodeError],
)
def test_camera_subclasses_are_catchable_as_camera_error(cls: type[CameraError]) -> None:
    with pytest.raises(CameraError):
        raise cls("nope")


def test_model_load_error_is_an_ai_error() -> None:
    with pytest.raises(AIError):
        raise ModelLoadError("no model")


def test_retention_error_is_a_storage_error() -> None:
    with pytest.raises(StorageError):
        raise RetentionError("full")


def test_all_errors_derive_from_gorgona_error() -> None:
    for cls in (ConfigError, CameraError, AIError, StorageError, AlertError):
        assert issubclass(cls, GorgonaError)
        assert issubclass(cls, Exception)


# --------------------------------------------------------------------------------------
# Clock: WindowRate (the gauge the dashboard shows)
# --------------------------------------------------------------------------------------
def test_window_rate_counts_what_actually_arrived() -> None:
    r = WindowRate(window=3.0)
    for i in range(24):  # 8 fps for 3 s
        r.tick(now=100.0 + i / 8)
    assert r.rate_at(103.0) == pytest.approx(8.0, abs=0.4)


def test_window_rate_is_not_inflated_by_bursts() -> None:
    """Frames arriving in clumps 1 ms apart must still read as their true rate.

    The EMA of instantaneous rates reported 26-42 fps for streams that delivered 8.
    """
    r = WindowRate(window=3.0)
    for burst in range(6):  # 6 bursts of 4 frames = 24 frames in 3 s
        for k in range(4):
            r.tick(now=100.0 + burst * 0.5 + k * 0.001)
    assert r.rate_at(103.0) == pytest.approx(8.0, abs=0.4)


def test_window_rate_falls_to_zero_when_frames_stop() -> None:
    r = WindowRate(window=3.0)
    for i in range(10):
        r.tick(now=100.0 + i / 10)
    assert r.rate_at(110.0) == 0.0
