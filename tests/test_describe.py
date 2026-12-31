"""Details read off the event's own frame: colours, and the line they make.

A detector says "car"; an alert is worth reading when it says "a white car". These tests use
painted frames, so what a colour name should be is never a matter of opinion.
"""

from __future__ import annotations

import numpy as np
import pytest

from gorgona.ai.describe import ObjectDetail, colour_name, describe, summarize
from gorgona.core.types import BBox, Detection


def patch(bgr: tuple[int, int, int], size: int = 40) -> np.ndarray:
    return np.full((size, size, 3), bgr, np.uint8)


@pytest.mark.parametrize(("bgr", "expected"), [
    ((250, 250, 250), "white"),
    ((12, 12, 12), "black"),
    ((128, 128, 128), "silver"),
    ((70, 70, 70), "grey"),
    ((40, 40, 220), "red"),
    ((220, 60, 40), "blue"),
    ((40, 180, 40), "green"),
    ((20, 190, 230), "yellow"),
    ((30, 90, 130), "brown"),
])
def test_colours_are_named_the_way_people_name_them(bgr, expected) -> None:
    assert colour_name(patch(bgr)) == expected


def test_a_sample_too_small_to_judge_is_left_unnamed() -> None:
    assert colour_name(np.zeros((1, 1, 3), np.uint8)) is None
    assert colour_name(None) is None


def frame(size: tuple[int, int] = (360, 640)) -> np.ndarray:
    return np.full((*size, 3), 90, np.uint8)


def test_a_vehicle_is_described_by_its_colour() -> None:
    image = frame()
    image[100:300, 100:400] = (245, 245, 245)  # a white car filling its box
    detections = [Detection("car", 0.91, BBox(100, 100, 400, 300))]
    described = describe(image, detections)
    assert described.summary == "A white car"
    assert described.objects[0].colour == "white"
    assert described.to_metadata()["objects"][0]["box"] == [100, 100, 400, 300]


def test_a_person_is_described_by_what_they_wear() -> None:
    image = frame()
    box = BBox(200, 60, 260, 300)
    image[100:170, 200:260] = (30, 30, 30)  # dark top
    image[200:265, 200:260] = (200, 80, 40)  # blue trousers
    described = describe(image, [Detection("person", 0.88, box)])
    detail = described.objects[0]
    assert (detail.upper, detail.lower) == ("black", "blue")
    assert described.summary == "A person in a black top and blue below"


def test_the_largest_objects_come_first_and_the_line_reads_as_a_sentence() -> None:
    image = frame()
    image[100:300, 100:400] = (40, 40, 210)  # red car (large)
    image[100:200, 500:540] = (240, 240, 240)  # small person
    detections = [
        Detection("person", 0.8, BBox(500, 100, 540, 200)),
        Detection("car", 0.9, BBox(100, 100, 400, 300)),
    ]
    summary = describe(image, detections).summary
    assert summary.startswith("A red car and a person"), summary


def test_nothing_detected_means_nothing_said() -> None:
    described = describe(frame(), [])
    assert described.summary == "" and described.to_metadata() == {}


def test_a_plate_is_named_when_one_was_read() -> None:
    detail = ObjectDetail(label="car", confidence=0.9, box=[0, 0, 10, 10], colour="black",
                          plate="7ABC123")
    assert detail.phrase() == "a black car, plate 7ABC123"
    assert summarize([detail]) == "A black car, plate 7ABC123"
    assert detail.to_dict()["plate"] == "7ABC123"


def test_the_same_object_twice_is_described_once() -> None:
    """Detections and the tracks following them arrive together; that is still one car."""
    image = frame()
    image[100:300, 100:400] = (245, 245, 245)
    box = BBox(100, 100, 400, 300)
    nudged = BBox(104, 98, 396, 305)
    described = describe(image, [Detection("car", 0.9, box), Detection("car", 0.8, nudged)])
    assert described.summary == "A white car"
    assert len(described.objects) == 1
