"""Tests for :mod:`gorgona.pipeline.tracker` (the greedy IOU tracker).

Every tracker here is built explicitly with ``iou_threshold`` / ``min_hits`` / ``max_misses``
so the association and lifecycle behaviour is deterministic and independent of the defaults.
No sleeps, no filesystem, no network: the tracker only reads the monotonic clock.
"""

from __future__ import annotations

import pytest

from gorgona.core.types import BBox, Detection, Track
from gorgona.pipeline.tracker import IOUTracker


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------
def det(x1: float, y1: float, x2: float, y2: float, label: str = "person",
        conf: float = 0.9) -> Detection:
    """A detection with an explicit pixel box."""
    return Detection(label=label, confidence=conf, bbox=BBox(x1=x1, y1=y1, x2=x2, y2=y2))


def ids(tracks: list[Track]) -> set[int]:
    return {t.track_id for t in tracks}


def by_id(tracks: list[Track], track_id: int) -> Track:
    matches = [t for t in tracks if t.track_id == track_id]
    assert matches, f"track {track_id} not present (have {sorted(ids(tracks))})"
    return matches[0]


# Two boxes with a large mutual IOU (~0.82) -> always associated at threshold 0.3.
BOX_A = (0.0, 0.0, 100.0, 100.0)
BOX_A_SHIFTED = (10.0, 0.0, 110.0, 100.0)
# Far away from BOX_A, zero overlap.
BOX_FAR = (400.0, 400.0, 500.0, 500.0)


@pytest.fixture
def tracker() -> IOUTracker:
    """Default-ish tracker with explicit, test-visible parameters."""
    return IOUTracker(iou_threshold=0.3, max_misses=2, min_hits=3)


# --------------------------------------------------------------------------------------
# Creation
# --------------------------------------------------------------------------------------
def test_empty_update_on_empty_tracker_is_safe(tracker: IOUTracker) -> None:
    assert tracker.update([]) == []
    assert tracker.active == []


def test_repeated_empty_updates_do_not_consume_ids(tracker: IOUTracker) -> None:
    for _ in range(5):
        assert tracker.update([]) == []
    (track,) = tracker.update([det(*BOX_A)])
    assert track.track_id == 1


def test_single_detection_creates_one_track(tracker: IOUTracker) -> None:
    tracks = tracker.update([det(*BOX_A)])
    assert len(tracks) == 1
    t = tracks[0]
    assert t.track_id == 1
    assert t.label == "person"
    assert t.bbox == BBox(*BOX_A)
    assert t.confidence == pytest.approx(0.9)
    assert t.hits == 1
    assert t.misses == 0


def test_new_track_timestamps_are_initialised(tracker: IOUTracker) -> None:
    (t,) = tracker.update([det(*BOX_A)])
    assert t.first_monotonic == t.last_monotonic
    assert t.age == pytest.approx(0.0)


def test_update_returns_every_live_track_including_unconfirmed(tracker: IOUTracker) -> None:
    tracks = tracker.update([det(*BOX_A), det(*BOX_FAR)])
    assert len(tracks) == 2
    assert all(not t.confirmed for t in tracks)
    # ``active`` exposes only the confirmed subset.
    assert tracker.active == []


# --------------------------------------------------------------------------------------
# Association: one object -> one stable id
# --------------------------------------------------------------------------------------
def test_same_object_across_frames_keeps_one_track_id(tracker: IOUTracker) -> None:
    (first,) = tracker.update([det(*BOX_A)])
    seen = {first.track_id}
    for step in range(1, 8):
        tracks = tracker.update([det(step * 2.0, 0.0, 100.0 + step * 2.0, 100.0)])
        assert len(tracks) == 1, "a slowly drifting object must not spawn extra tracks"
        seen.add(tracks[0].track_id)
    assert seen == {1}


def test_matched_track_accumulates_hits_and_keeps_first_monotonic(tracker: IOUTracker) -> None:
    (first,) = tracker.update([det(*BOX_A)])
    born = first.first_monotonic
    for expected_hits in (2, 3, 4):
        (t,) = tracker.update([det(*BOX_A_SHIFTED)])
        assert t.hits == expected_hits
        assert t.misses == 0
        assert t.first_monotonic == born
        assert t.last_monotonic >= born


def test_match_adopts_the_latest_detection_geometry_and_confidence(tracker: IOUTracker) -> None:
    tracker.update([det(*BOX_A, conf=0.4)])
    (t,) = tracker.update([det(*BOX_A_SHIFTED, conf=0.77)])
    assert t.bbox == BBox(*BOX_A_SHIFTED)
    assert t.confidence == pytest.approx(0.77)


def test_overlap_exactly_at_threshold_is_matched() -> None:
    """The association test is ``iou >= threshold`` — the boundary counts as a match."""
    tr = IOUTracker(iou_threshold=1 / 3, max_misses=5, min_hits=3)
    tr.update([det(0, 0, 100, 100)])
    tracks = tr.update([det(50, 0, 150, 100)])  # iou == 5000/15000 == 1/3
    assert len(tracks) == 1
    assert tracks[0].track_id == 1
    assert tracks[0].hits == 2


def test_a_step_too_long_to_overlap_still_continues_the_track() -> None:
    """At three frames a second a walker moves further than their width between looks."""
    tr = IOUTracker(iou_threshold=0.3, max_misses=5, min_hits=3)
    tr.update([det(0, 0, 100, 100)])
    tracks = tr.update([det(80, 0, 180, 100)])  # iou ~= 0.11, the centre 0.8 heights away
    assert ids(tracks) == {1}
    assert by_id(tracks, 1).hits == 2 and by_id(tracks, 1).misses == 0


def test_a_detection_well_away_starts_a_new_track() -> None:
    tr = IOUTracker(iou_threshold=0.3, max_misses=5, min_hits=3)
    tr.update([det(0, 0, 100, 100)])
    tracks = tr.update([det(150, 0, 250, 100)])  # 1.5 heights away: somebody else
    assert ids(tracks) == {1, 2}
    assert by_id(tracks, 1).misses == 1
    assert by_id(tracks, 2).hits == 1


def test_something_twice_the_size_nearby_is_not_the_same_thing() -> None:
    tr = IOUTracker(iou_threshold=0.3, max_misses=5, min_hits=3)
    tr.update([det(0, 0, 50, 100)])
    tracks = tr.update([det(60, 0, 160, 220)])  # no overlap, 2.2 times as tall
    assert ids(tracks) == {1, 2}


def test_teleporting_object_gets_a_fresh_id() -> None:
    tr = IOUTracker(iou_threshold=0.3, max_misses=0, min_hits=1)
    (first,) = tr.update([det(*BOX_A)])
    (second,) = tr.update([det(*BOX_FAR)])
    assert first.track_id == 1
    assert second.track_id == 2


# --------------------------------------------------------------------------------------
# Distinct objects
# --------------------------------------------------------------------------------------
def test_two_separated_detections_produce_two_distinct_ids(tracker: IOUTracker) -> None:
    tracks = tracker.update([det(*BOX_A), det(*BOX_FAR)])
    assert len(tracks) == 2
    assert len(ids(tracks)) == 2
    assert ids(tracks) == {1, 2}


def test_two_objects_keep_their_own_ids_across_frames(tracker: IOUTracker) -> None:
    tracks = tracker.update([det(*BOX_A), det(*BOX_FAR)])
    left_id = next(t.track_id for t in tracks if t.bbox.x1 < 200)
    right_id = next(t.track_id for t in tracks if t.bbox.x1 >= 200)
    assert left_id != right_id

    for step in range(1, 5):
        tracks = tracker.update([
            det(400 + step, 400.0, 500 + step, 500.0),  # deliberately out of input order
            det(step * 1.0, 0.0, 100 + step, 100.0),
        ])
        assert len(tracks) == 2
        assert next(t.track_id for t in tracks if t.bbox.x1 < 200) == left_id
        assert next(t.track_id for t in tracks if t.bbox.x1 >= 200) == right_id


def test_one_detection_is_claimed_by_the_best_overlapping_track_only() -> None:
    """Greedy matching: the higher-IOU track wins; the loser ages instead of stealing."""
    tr = IOUTracker(iou_threshold=0.3, max_misses=5, min_hits=3)
    tr.update([det(0, 0, 100, 100), det(30, 0, 130, 100)])
    tracks = tr.update([det(28, 0, 128, 100)])  # closest to the second track
    assert len(tracks) == 2, "one detection must never feed two tracks"
    matched = [t for t in tracks if t.hits == 2]
    aged = [t for t in tracks if t.misses == 1]
    assert len(matched) == 1 and len(aged) == 1
    assert matched[0].track_id != aged[0].track_id
    assert matched[0].bbox == BBox(28, 0, 128, 100)


# --------------------------------------------------------------------------------------
# Confirmation
# --------------------------------------------------------------------------------------
def test_track_is_not_confirmed_before_min_hits() -> None:
    tr = IOUTracker(iou_threshold=0.3, max_misses=5, min_hits=3)
    (t1,) = tr.update([det(*BOX_A)])
    assert (t1.hits, t1.confirmed) == (1, False)
    (t2,) = tr.update([det(*BOX_A)])
    assert (t2.hits, t2.confirmed) == (2, False)
    assert tr.active == []


def test_track_becomes_confirmed_exactly_at_min_hits() -> None:
    tr = IOUTracker(iou_threshold=0.3, max_misses=5, min_hits=3)
    for _ in range(2):
        tr.update([det(*BOX_A)])
    (t,) = tr.update([det(*BOX_A)])
    assert t.hits == 3
    assert t.confirmed is True
    assert [a.track_id for a in tr.active] == [t.track_id]


def test_confirmed_stays_true_on_later_matches() -> None:
    tr = IOUTracker(iou_threshold=0.3, max_misses=5, min_hits=2)
    for _ in range(6):
        (t,) = tr.update([det(*BOX_A)])
    assert t.hits == 6
    assert t.confirmed is True


def test_confirmed_stays_true_while_the_track_is_only_missing() -> None:
    tr = IOUTracker(iou_threshold=0.3, max_misses=4, min_hits=2)
    tr.update([det(*BOX_A)])
    (t,) = tr.update([det(*BOX_A)])
    assert t.confirmed is True
    for expected_misses in (1, 2, 3, 4):
        (t,) = tr.update([])
        assert t.misses == expected_misses
        assert t.confirmed is True, "a confirmed track must not un-confirm while it ages"
    assert tr.active == [t]


def test_min_hits_of_one_confirms_the_track_on_creation() -> None:
    tr = IOUTracker(iou_threshold=0.3, max_misses=5, min_hits=1)
    (t,) = tr.update([det(*BOX_A)])
    assert t.hits == 1
    assert t.confirmed is True
    assert tr.active == [t]


def test_large_min_hits_keeps_the_track_unconfirmed() -> None:
    tr = IOUTracker(iou_threshold=0.3, max_misses=20, min_hits=10)
    for _ in range(9):
        (t,) = tr.update([det(*BOX_A)])
        assert t.confirmed is False
    (t,) = tr.update([det(*BOX_A)])
    assert t.confirmed is True


def test_a_miss_resets_the_hit_streak_counter_but_not_hits() -> None:
    """``misses`` is zeroed by a re-match; ``hits`` keeps accumulating."""
    tr = IOUTracker(iou_threshold=0.3, max_misses=5, min_hits=3)
    tr.update([det(*BOX_A)])
    (t,) = tr.update([])
    assert (t.hits, t.misses) == (1, 1)
    (t,) = tr.update([det(*BOX_A)])
    assert (t.hits, t.misses) == (2, 0)


# --------------------------------------------------------------------------------------
# Disappearance / deletion
# --------------------------------------------------------------------------------------
def test_track_survives_max_misses_empty_updates_then_is_dropped() -> None:
    """Deletion triggers on ``misses > max_misses`` (i.e. the update after ``max_misses``)."""
    tr = IOUTracker(iou_threshold=0.3, max_misses=3, min_hits=1)
    tr.update([det(*BOX_A)])
    for expected_misses in (1, 2, 3):
        tracks = tr.update([])
        assert ids(tracks) == {1}, "track dropped too early"
        assert by_id(tracks, 1).misses == expected_misses
    assert tr.update([]) == []
    assert tr.active == []


def test_max_misses_zero_drops_the_track_on_the_first_missed_update() -> None:
    tr = IOUTracker(iou_threshold=0.3, max_misses=0, min_hits=1)
    tr.update([det(*BOX_A)])
    assert tr.update([]) == []


def test_a_disappeared_track_is_dropped_even_while_others_persist() -> None:
    tr = IOUTracker(iou_threshold=0.3, max_misses=1, min_hits=1)
    tracks = tr.update([det(*BOX_A), det(*BOX_FAR)])
    stayer = next(t.track_id for t in tracks if t.bbox.x1 < 200)
    leaver = next(t.track_id for t in tracks if t.bbox.x1 >= 200)

    for _ in range(3):
        tracks = tr.update([det(*BOX_A)])
    assert ids(tracks) == {stayer}
    assert leaver not in ids(tracks)


def test_partial_misses_do_not_kill_a_returning_track() -> None:
    """Misses below the limit, then a re-detection: same id, counter cleared."""
    tr = IOUTracker(iou_threshold=0.3, max_misses=3, min_hits=2)
    tr.update([det(*BOX_A)])
    tr.update([])
    tr.update([])
    (t,) = tr.update([det(*BOX_A)])
    assert t.track_id == 1
    assert t.misses == 0
    assert t.hits == 2


# --------------------------------------------------------------------------------------
# Id allocation
# --------------------------------------------------------------------------------------
def test_ids_are_never_reused_after_deletion() -> None:
    tr = IOUTracker(iou_threshold=0.3, max_misses=0, min_hits=1)
    (first,) = tr.update([det(*BOX_A)])
    assert first.track_id == 1
    assert tr.update([]) == []

    # Same object, same pixels, after the old track was deleted -> a brand-new id.
    (second,) = tr.update([det(*BOX_A)])
    assert second.track_id == 2
    assert second.hits == 1
    assert second.misses == 0


def test_ids_increase_monotonically_across_many_lifecycles() -> None:
    tr = IOUTracker(iou_threshold=0.3, max_misses=0, min_hits=1)
    seen: list[int] = []
    for _ in range(6):
        (t,) = tr.update([det(*BOX_A)])
        seen.append(t.track_id)
        tr.update([])  # kill it
    assert seen == [1, 2, 3, 4, 5, 6]
    assert len(set(seen)) == len(seen)


def test_ids_are_unique_among_simultaneously_live_tracks() -> None:
    tr = IOUTracker(iou_threshold=0.3, max_misses=5, min_hits=1)
    tracks = tr.update([det(0, 0, 50, 50), det(200, 0, 250, 50), det(400, 0, 450, 50)])
    assert len(tracks) == 3
    assert len(ids(tracks)) == 3
    live_before = ids(tracks)

    tracks = tr.update([det(0, 0, 50, 50), det(600, 600, 650, 650)])
    assert len(ids(tracks)) == len(tracks)
    assert live_before <= ids(tracks)  # nothing recycled while the old tracks still age


# --------------------------------------------------------------------------------------
# Misc robustness
# --------------------------------------------------------------------------------------
def test_active_is_a_snapshot_list_not_the_internal_store() -> None:
    tr = IOUTracker(iou_threshold=0.3, max_misses=5, min_hits=1)
    tr.update([det(*BOX_A)])
    snapshot = tr.active
    snapshot.clear()
    assert len(tr.active) == 1


def test_duplicate_overlapping_detections_create_only_one_extra_track() -> None:
    """Two boxes that overlap each other still map to two tracks on the first frame,
    but a single following detection can only sustain one of them."""
    tr = IOUTracker(iou_threshold=0.3, max_misses=0, min_hits=1)
    tracks = tr.update([det(0, 0, 100, 100), det(5, 5, 105, 105)])
    assert len(tracks) == 2
    tracks = tr.update([det(0, 0, 100, 100)])
    assert len(tracks) == 1


def test_tracker_handles_zero_area_detections_without_crashing() -> None:
    tr = IOUTracker(iou_threshold=0.3, max_misses=2, min_hits=1)
    tracks = tr.update([det(10, 10, 10, 10)])
    assert len(tracks) == 1
    # IOU with a degenerate box is 0.0; the distance pass still pairs the same point.
    tracks = tr.update([det(10, 10, 10, 10)])
    assert ids(tracks) == {1}


def test_overlapping_detection_of_another_class_does_not_steal_the_track() -> None:
    """Association is class-aware: a 'car' overlapping a 'person' track must open its own track
    instead of silently re-labelling the existing one.

    Regression: matching used to be purely geometric, so an overlapping detection of another class
    took over the track and rewrote its label while keeping the id — which would change the
    object_class of every event keyed off that track, mid-life.
    """
    tr = IOUTracker(iou_threshold=0.3, max_misses=5, min_hits=1)
    (t,) = tr.update([det(*BOX_A, label="person")])
    assert t.label == "person"

    tracks = tr.update([det(*BOX_A, label="car")])
    by_label = {x.label: x for x in tracks}
    assert "car" in by_label, "the car detection must create its own track"
    assert by_label["car"].track_id != t.track_id
    # the original track keeps both its identity and its label
    assert by_label["person"].track_id == t.track_id
    assert by_label["person"].label == "person"


def test_a_track_keeps_its_latest_confidences() -> None:
    from gorgona.pipeline.tracker import RECENT_KEPT

    tracker = IOUTracker(min_hits=1)
    box = BBox(100, 100, 140, 200)
    for i in range(RECENT_KEPT + 3):
        [track] = tracker.update([Detection("person", 0.3 + i * 0.01, box)])
    assert len(track.recent) == RECENT_KEPT
    assert track.recent[-1] == track.confidence
    assert track.recent[0] == pytest.approx(0.3 + 3 * 0.01)
