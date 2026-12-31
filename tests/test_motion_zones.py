"""Motion detection and zone geometry.

Covers :mod:`gorgona.pipeline.zones` (``ZoneSet``) and :mod:`gorgona.pipeline.motion`
(``MotionDetector``).  Everything here is synthetic and deterministic: no camera, no network,
no sleeps.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest

from gorgona.config.schema import MotionConfig, ZoneConfig
from gorgona.pipeline.motion import MotionDetector, MotionResult
from gorgona.pipeline.zones import ZoneSet

W, H = 640, 360  # full-resolution test frame size
DOWNSCALE = 320  # motion works on a half-size copy -> scale factor 0.5, inverse 2.0

LEFT_HALF = [(0.0, 0.0), (0.5, 0.0), (0.5, 1.0), (0.0, 1.0)]
RIGHT_HALF = [(0.5, 0.0), (1.0, 0.0), (1.0, 1.0), (0.5, 1.0)]
TOP_LEFT_QUARTER = [(0.0, 0.0), (0.5, 0.0), (0.5, 0.5), (0.0, 0.5)]


def _zone(name: str, kind: str = "include",
          polygon: list[tuple[float, float]] | None = None) -> ZoneConfig:
    return ZoneConfig(name=name, kind=kind, polygon=polygon or [])


def _motion_cfg(**overrides: Any) -> MotionConfig:
    """A MotionConfig tuned for small, fast, deterministic tests."""
    base: dict[str, Any] = {
        "sensitivity": "medium",  # min_area_frac multiplier 1.0
        "downscale_width": DOWNSCALE,
        "min_area_frac": 0.02,
        "history": 10,
        "dilate_iterations": 0,  # keep region geometry crisp
        "warmup_frames": 3,
    }
    base.update(overrides)
    return MotionConfig(**base)


def _warm(det: MotionDetector, image: np.ndarray, frames: int = 8,
          allowed_mask: np.ndarray | None = None) -> MotionResult:
    """Feed the same static image repeatedly so the background model converges."""
    result = MotionResult(active=False, score=0.0)
    for _ in range(frames):
        result = det.process(image, allowed_mask)
    return result


# ======================================================================================
# ZoneSet
# ======================================================================================
def test_no_zones_allows_the_whole_frame() -> None:
    zs = ZoneSet([], W, H)
    assert zs.allowed_mask.shape == (H, W)
    assert np.all(zs.allowed_mask == 255)


def test_allowed_mask_is_binary_uint8() -> None:
    zs = ZoneSet([_zone("drive", polygon=LEFT_HALF)], W, H)
    mask = zs.allowed_mask
    assert mask.dtype == np.uint8
    assert set(np.unique(mask).tolist()) <= {0, 255}


def test_no_zones_reports_every_point_allowed() -> None:
    zs = ZoneSet([], W, H)
    for x, y in [(0, 0), (W - 1, H - 1), (W // 2, H // 2), (10, H - 5)]:
        assert zs.is_allowed_point(x, y) is True


def test_no_zones_has_no_containing_zone() -> None:
    zs = ZoneSet([], W, H)
    assert zs.zone_for_point(W // 2, H // 2) is None


def test_include_polygon_restricts_the_allowed_mask() -> None:
    zs = ZoneSet([_zone("drive", polygon=LEFT_HALF)], W, H)
    mask = zs.allowed_mask
    assert mask[H // 2, 100] == 255  # inside the include polygon
    assert mask[H // 2, W - 20] == 0  # outside it
    # Roughly half the frame survives (fillPoly boundary rounding aside).
    assert 0.4 < np.count_nonzero(mask) / mask.size < 0.6


def test_include_polygon_rejects_points_outside_it() -> None:
    zs = ZoneSet([_zone("drive", polygon=LEFT_HALF)], W, H)
    assert zs.is_allowed_point(100, H // 2) is True
    assert zs.is_allowed_point(W - 20, H // 2) is False


def test_include_zone_with_empty_polygon_allows_whole_frame() -> None:
    zs = ZoneSet([_zone("everywhere", polygon=[])], W, H)
    assert np.all(zs.allowed_mask == 255)


def test_two_include_zones_union_their_areas() -> None:
    zs = ZoneSet(
        [_zone("left", polygon=LEFT_HALF), _zone("right", polygon=RIGHT_HALF)], W, H)
    assert zs.is_allowed_point(50, H // 2) is True
    assert zs.is_allowed_point(W - 50, H // 2) is True


def test_exclude_polygon_subtracts_from_the_full_frame() -> None:
    zs = ZoneSet([_zone("trees", kind="exclude", polygon=TOP_LEFT_QUARTER)], W, H)
    assert zs.is_allowed_point(50, 50) is False  # inside the excluded quarter
    assert zs.is_allowed_point(W - 50, H - 50) is True  # elsewhere still allowed


def test_ignore_polygon_subtracts_just_like_exclude() -> None:
    zs = ZoneSet([_zone("trees", kind="ignore", polygon=TOP_LEFT_QUARTER)], W, H)
    assert zs.is_allowed_point(50, 50) is False
    assert zs.is_allowed_point(W - 50, H - 50) is True


def test_exclude_polygon_carves_a_hole_out_of_an_include_zone() -> None:
    zs = ZoneSet(
        [
            _zone("drive", polygon=LEFT_HALF),
            _zone("trees", kind="ignore", polygon=TOP_LEFT_QUARTER),
        ],
        W, H,
    )
    assert zs.is_allowed_point(50, 50) is False  # include AND ignore -> removed
    assert zs.is_allowed_point(50, H - 50) is True  # include only -> kept
    assert zs.is_allowed_point(W - 50, H - 50) is False  # outside the include zone


def test_exclude_wins_over_include_on_full_overlap() -> None:
    zs = ZoneSet(
        [
            _zone("drive", polygon=LEFT_HALF),
            _zone("blocked", kind="exclude", polygon=LEFT_HALF),
        ],
        W, H,
    )
    assert np.count_nonzero(zs.allowed_mask) == 0


def test_zone_for_point_returns_the_containing_include_zone() -> None:
    drive = _zone("drive", polygon=LEFT_HALF)
    zs = ZoneSet([drive], W, H)
    found = zs.zone_for_point(100, H // 2)
    assert found is drive
    assert found.name == "drive"


def test_zone_for_point_returns_none_outside_every_zone() -> None:
    zs = ZoneSet([_zone("drive", polygon=LEFT_HALF)], W, H)
    assert zs.zone_for_point(W - 20, H // 2) is None


def test_zone_for_point_picks_the_zone_actually_containing_the_point() -> None:
    left = _zone("left", polygon=LEFT_HALF)
    right = _zone("right", polygon=RIGHT_HALF)
    zs = ZoneSet([left, right], W, H)
    assert zs.zone_for_point(50, H // 2) is left
    assert zs.zone_for_point(W - 50, H // 2) is right


def test_zone_for_point_returns_the_first_of_overlapping_zones() -> None:
    first = _zone("first", polygon=LEFT_HALF)
    second = _zone("second", polygon=LEFT_HALF)
    zs = ZoneSet([first, second], W, H)
    assert zs.zone_for_point(100, H // 2) is first


def test_zone_for_point_never_returns_an_exclude_zone() -> None:
    zs = ZoneSet([_zone("trees", kind="exclude", polygon=LEFT_HALF)], W, H)
    assert zs.zone_for_point(100, H // 2) is None


def test_zone_for_point_honours_whole_frame_include_zone() -> None:
    # Its person/vehicle policy and sensitivity must apply just like its whole-frame mask.
    zs = ZoneSet([_zone("everywhere", polygon=[])], W, H)
    assert np.all(zs.allowed_mask == 255)
    assert zs.zone_for_point(100, H // 2).name == "everywhere"


def test_is_allowed_point_matches_the_mask_everywhere() -> None:
    zs = ZoneSet(
        [
            _zone("drive", polygon=LEFT_HALF),
            _zone("trees", kind="ignore", polygon=TOP_LEFT_QUARTER),
        ],
        W, H,
    )
    mask = zs.allowed_mask
    for y in range(5, H, 37):
        for x in range(5, W, 53):
            assert zs.is_allowed_point(x, y) == bool(mask[y, x]), f"mismatch at {(x, y)}"


def test_is_allowed_point_clamps_out_of_range_coordinates() -> None:
    zs = ZoneSet([_zone("drive", polygon=LEFT_HALF)], W, H)
    assert zs.is_allowed_point(-500, -500) is True  # clamps to (0, 0), inside the zone
    assert zs.is_allowed_point(10_000, 10_000) is False  # clamps to bottom-right, outside


def test_zoneset_keeps_its_dimensions_and_zone_list() -> None:
    zones = [_zone("drive", polygon=LEFT_HALF)]
    zs = ZoneSet(zones, W, H)
    assert (zs.width, zs.height) == (W, H)
    assert zs.zones is zones


# ======================================================================================
# MotionDetector — warmup
# ======================================================================================
def test_motion_is_inactive_during_warmup(bgr) -> None:  # type: ignore[no-untyped-def]
    det = MotionDetector(_motion_cfg(warmup_frames=4))
    static = bgr(w=W, h=H)
    for i in range(4):
        res = det.process(static)
        assert res.active is False, f"frame {i + 1} should be swallowed by warmup"
        assert res.score == 0.0
        assert res.regions == []


def test_warmup_swallows_even_a_huge_change(bgr) -> None:  # type: ignore[no-untyped-def]
    det = MotionDetector(_motion_cfg(warmup_frames=3))
    det.process(bgr(w=W, h=H))
    det.process(bgr(w=W, h=H))
    # Third (still warming up) frame is almost entirely different.
    res = det.process(bgr(w=W, h=H, rect=(0, 0, W, H)))
    assert res.active is False
    assert res.regions == []


def test_zero_warmup_frames_lets_the_first_frame_through(bgr) -> None:  # type: ignore[no-untyped-def]
    det = MotionDetector(_motion_cfg(warmup_frames=0))
    res = det.process(bgr(w=W, h=H))
    assert isinstance(res, MotionResult)
    assert 0.0 <= res.score <= 1.0


# ======================================================================================
# MotionDetector — detection
# ======================================================================================
def test_static_scene_reports_no_motion(bgr) -> None:  # type: ignore[no-untyped-def]
    det = MotionDetector(_motion_cfg())
    static = bgr(w=W, h=H)
    res = _warm(det, static, frames=10)
    assert res.active is False
    assert res.score == pytest.approx(0.0, abs=1e-3)
    assert res.regions == []


def test_large_bright_rectangle_triggers_motion(bgr) -> None:  # type: ignore[no-untyped-def]
    det = MotionDetector(_motion_cfg())
    _warm(det, bgr(w=W, h=H), frames=8)
    res = det.process(bgr(w=W, h=H, rect=(200, 100, 360, 220)))
    assert res.active is True
    assert res.score > 0.02
    assert res.regions


def test_motion_regions_are_in_full_resolution_coordinates(bgr) -> None:  # type: ignore[no-untyped-def]
    rect = (200, 100, 360, 220)  # x1, y1, x2, y2 in full-resolution pixels
    det = MotionDetector(_motion_cfg())
    _warm(det, bgr(w=W, h=H), frames=8)
    res = det.process(bgr(w=W, h=H, rect=rect))

    assert res.active is True
    assert len(res.regions) == 1
    box = res.regions[0]
    # Full-resolution, not the 320-wide working copy: x2 alone exceeds half the frame.
    assert box.x1 == pytest.approx(rect[0], abs=12)
    assert box.y1 == pytest.approx(rect[1], abs=12)
    assert box.x2 == pytest.approx(rect[2], abs=12)
    assert box.y2 == pytest.approx(rect[3], abs=12)
    assert box.width == pytest.approx(rect[2] - rect[0], abs=20)
    assert box.height == pytest.approx(rect[3] - rect[1], abs=20)


def test_moved_rectangle_is_reported_in_full_resolution(bgr) -> None:  # type: ignore[no-untyped-def]
    before = bgr(w=W, h=H, rect=(40, 40, 200, 160))
    after = bgr(w=W, h=H, rect=(420, 200, 580, 320))
    det = MotionDetector(_motion_cfg())
    _warm(det, before, frames=8)
    res = det.process(after)

    assert res.active is True
    assert res.regions
    # Every region lies inside the full-resolution frame...
    for box in res.regions:
        assert 0 <= box.x1 < box.x2 <= W
        assert 0 <= box.y1 < box.y2 <= H
    # ...and the new position (beyond the 320px working width) is covered.
    assert max(b.x2 for b in res.regions) > DOWNSCALE
    assert any(b.x2 > 400 and b.y2 > 190 for b in res.regions)


def test_region_coordinates_scale_with_the_downscale_width(bgr) -> None:  # type: ignore[no-untyped-def]
    """Same frame, two working widths -> the same full-resolution box."""
    rect = (200, 100, 360, 220)
    boxes = []
    for dw in (160, 320):
        det = MotionDetector(_motion_cfg(downscale_width=dw))
        _warm(det, bgr(w=W, h=H), frames=8)
        res = det.process(bgr(w=W, h=H, rect=rect))
        assert res.active is True, f"downscale_width={dw}"
        boxes.append(res.regions[0])
    assert boxes[0].x1 == pytest.approx(boxes[1].x1, abs=16)
    assert boxes[0].x2 == pytest.approx(boxes[1].x2, abs=16)


def test_score_is_a_fraction_of_the_frame(bgr) -> None:  # type: ignore[no-untyped-def]
    det = MotionDetector(_motion_cfg())
    _warm(det, bgr(w=W, h=H), frames=8)
    # A rectangle covering a quarter of the frame area.
    res = det.process(bgr(w=W, h=H, rect=(0, 0, W // 2, H // 2)))
    assert 0.0 <= res.score <= 1.0
    assert res.score == pytest.approx(0.25, abs=0.05)


def test_tiny_change_below_min_area_stays_inactive(bgr) -> None:  # type: ignore[no-untyped-def]
    det = MotionDetector(_motion_cfg())
    _warm(det, bgr(w=W, h=H), frames=8)
    res = det.process(bgr(w=W, h=H, rect=(300, 180, 308, 188)))  # 8x8 px full-res
    assert res.active is False
    assert res.score < 0.02
    assert res.regions == []


def test_inactive_result_carries_no_regions(bgr) -> None:  # type: ignore[no-untyped-def]
    det = MotionDetector(_motion_cfg())
    _warm(det, bgr(w=W, h=H), frames=8)
    res = det.process(bgr(w=W, h=H, rect=(300, 180, 306, 186)))
    assert res.active is False
    assert res.regions == []


def test_high_sensitivity_catches_what_low_sensitivity_ignores(bgr) -> None:  # type: ignore[no-untyped-def]
    # ~3% of the frame changes: above the "high" threshold (0.4x) and below "low" (3x).
    rect = (100, 100, 292, 136)
    results = {}
    for sensitivity in ("high", "low"):
        det = MotionDetector(_motion_cfg(sensitivity=sensitivity))
        _warm(det, bgr(w=W, h=H), frames=8)
        results[sensitivity] = det.process(bgr(w=W, h=H, rect=rect))
    assert results["high"].active is True
    assert results["low"].active is False
    # Both settings see a similarly sized changed area (sensitivity also nudges the MOG2
    # variance threshold); what flips the verdict is the min-area threshold applied to it.
    assert results["high"].score == pytest.approx(results["low"].score, abs=0.02)


# ======================================================================================
# MotionDetector — allowed masks (the ZoneSet integration)
# ======================================================================================
def test_allowed_mask_excluding_the_moving_region_suppresses_detection(bgr) -> None:  # type: ignore[no-untyped-def]
    # Motion happens on the right; the zone only allows the left half.
    mask = ZoneSet([_zone("left", polygon=LEFT_HALF)], W, H).allowed_mask
    det = MotionDetector(_motion_cfg())
    static = bgr(w=W, h=H)
    _warm(det, static, frames=8, allowed_mask=mask)
    res = det.process(bgr(w=W, h=H, rect=(420, 120, 600, 300)), mask)
    assert res.active is False
    assert res.score == pytest.approx(0.0, abs=1e-3)
    assert res.regions == []


def test_allowed_mask_covering_the_moving_region_keeps_detection(bgr) -> None:  # type: ignore[no-untyped-def]
    mask = ZoneSet([_zone("right", polygon=RIGHT_HALF)], W, H).allowed_mask
    det = MotionDetector(_motion_cfg())
    _warm(det, bgr(w=W, h=H), frames=8, allowed_mask=mask)
    res = det.process(bgr(w=W, h=H, rect=(420, 120, 600, 300)), mask)
    assert res.active is True
    assert res.regions
    assert max(b.x2 for b in res.regions) > DOWNSCALE


def test_ignore_zone_over_the_moving_region_suppresses_detection(bgr) -> None:  # type: ignore[no-untyped-def]
    mask = ZoneSet([_zone("trees", kind="ignore", polygon=RIGHT_HALF)], W, H).allowed_mask
    det = MotionDetector(_motion_cfg())
    _warm(det, bgr(w=W, h=H), frames=8, allowed_mask=mask)
    res = det.process(bgr(w=W, h=H, rect=(420, 120, 600, 300)), mask)
    assert res.active is False
    assert res.regions == []


def test_all_allowing_mask_matches_no_mask_at_all(bgr) -> None:  # type: ignore[no-untyped-def]
    rect = (200, 100, 360, 220)
    full = ZoneSet([], W, H).allowed_mask  # no zones -> everything allowed

    with_mask = MotionDetector(_motion_cfg())
    _warm(with_mask, bgr(w=W, h=H), frames=8, allowed_mask=full)
    masked = with_mask.process(bgr(w=W, h=H, rect=rect), full)

    without_mask = MotionDetector(_motion_cfg())
    _warm(without_mask, bgr(w=W, h=H), frames=8)
    plain = without_mask.process(bgr(w=W, h=H, rect=rect))

    assert masked.active == plain.active is True
    assert masked.score == pytest.approx(plain.score, abs=1e-6)
    assert len(masked.regions) == len(plain.regions)


def test_mask_clips_the_reported_region_to_the_allowed_area(bgr) -> None:  # type: ignore[no-untyped-def]
    # A rectangle straddling the vertical midline, with only the left half allowed.
    mask = ZoneSet([_zone("left", polygon=LEFT_HALF)], W, H).allowed_mask
    det = MotionDetector(_motion_cfg())
    _warm(det, bgr(w=W, h=H), frames=8, allowed_mask=mask)
    res = det.process(bgr(w=W, h=H, rect=(200, 100, 500, 300)), mask)
    assert res.active is True
    assert res.regions
    # Nothing may be reported meaningfully past the zone boundary at x = 320.
    assert max(b.x2 for b in res.regions) <= DOWNSCALE + 12
