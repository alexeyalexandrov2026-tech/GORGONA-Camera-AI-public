"""The second look on the 1080p still: it confirms what the sub stream saw, and never cancels.

Among 52 stored person events, the nine that no model found again on the still were all real
people who had walked out of the picture in the two seconds the still takes to arrive.
"""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np

from gorgona.ai.verify import MIN_SIDE, SecondLook, crop_region, quarters, second_look
from gorgona.core.types import BBox, Detection

STILL = np.zeros((1080, 1920, 3), np.uint8)
SUB = (640, 360)  # the sub stream the box was drawn on


def test_the_crop_is_the_box_on_the_still_with_room_around_it() -> None:
    crop, inside = crop_region(STILL, BBox(300, 100, 340, 200), SUB)
    # three times the sub stream: the box is 120 x 300 on the still, with 75 % of it around
    assert crop.shape[1] >= 120 * 2.5 and crop.shape[0] >= 300 * 2.5
    assert (round(inside.width), round(inside.height)) == (120, 300)
    assert 0 < inside.x1 < inside.x2 <= crop.shape[1] and 0 < inside.y1 < inside.y2 <= crop.shape[0]


def test_a_tiny_box_still_gets_enough_around_it_and_the_crop_stays_on_the_still() -> None:
    crop, _ = crop_region(STILL, BBox(0, 0, 4, 8), SUB)
    assert crop.shape[0] >= MIN_SIDE / 2 and crop.shape[1] >= MIN_SIDE / 2
    crop, _ = crop_region(STILL, BBox(630, 350, 640, 360), SUB)
    assert crop.size and crop.shape[0] <= 1080 and crop.shape[1] <= 1920


def test_the_quarters_cover_the_whole_still() -> None:
    parts = quarters(STILL)
    assert len(parts) == 4
    assert all(p.shape[0] > 540 and p.shape[1] > 960 for p in parts)  # they overlap


class Detector:
    """Answers per image position: the crop first, then the four quarters."""

    def __init__(self, answers: dict[int, list[Detection]]) -> None:
        self.answers = answers
        self.calls: list[int] = []

    def __call__(self, images: Sequence[np.ndarray]) -> list[list[Detection]]:
        self.calls.append(len(images))
        return [self.answers.get(i, []) for i in range(len(images))]


def seen(label: str, box: BBox, conf: float = 0.8) -> Detection:
    return Detection(label=label, confidence=conf, bbox=box)


def test_found_again_where_it_was_seen() -> None:
    box = BBox(300, 100, 340, 200)
    _, inside = crop_region(STILL, box, SUB)
    detector = Detector({0: [seen("person", inside)]})
    look = second_look(detector, STILL, box, SUB, "person")
    assert look == SecondLook(True, 0.8, "place")
    assert detector.calls == [5], "the place and the four quarters in one batch"


def test_found_elsewhere_because_the_walker_moved_on() -> None:
    detector = Detector({3: [seen("person", BBox(10, 10, 60, 160), 0.7)]})
    look = second_look(detector, STILL, BBox(300, 100, 340, 200), SUB, "person")
    assert (look.confirmed, look.where) == (True, "moved")


def test_something_of_another_kind_confirms_nothing() -> None:
    box = BBox(300, 100, 340, 200)
    _, inside = crop_region(STILL, box, SUB)
    detector = Detector({0: [seen("dog", inside)], 2: [seen("car", BBox(0, 0, 90, 60))]})
    look = second_look(detector, STILL, box, SUB, "person")
    assert not look.confirmed and look.where == ""


def test_a_faint_find_is_not_a_confirmation() -> None:
    detector = Detector({1: [seen("person", BBox(0, 0, 30, 90), 0.2)]})
    look = second_look(detector, STILL, BBox(300, 100, 340, 200), SUB, "person")
    assert look == SecondLook(False, 0.2, "")
    assert look.to_metadata() == {"verified": False, "verify_confidence": 0.2,
                                  "verified_where": ""}


def test_a_vehicle_counts_as_any_vehicle() -> None:
    box = BBox(100, 200, 300, 300)
    _, inside = crop_region(STILL, box, SUB)
    look = second_look(Detector({0: [seen("truck", inside)]}), STILL, box, SUB, "vehicle")
    assert look.confirmed
