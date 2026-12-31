"""Boxes, labels and the status banner drawn on the preview. The input frame is never changed."""

from __future__ import annotations

import cv2
import numpy as np

from gorgona.core.types import BBox, Detection, Track
from gorgona.pipeline.draw import _color, annotate, encode_jpeg


def frame() -> np.ndarray:
    return np.full((120, 200, 3), 90, np.uint8)


def track(confirmed: bool) -> Track:
    return Track(track_id=3, label="car", bbox=BBox(40, 40, 120, 100), confidence=0.9,
                 first_monotonic=0.0, last_monotonic=0.0, confirmed=confirmed)


def test_the_frame_handed_in_is_never_drawn_on() -> None:
    image = frame()
    before = image.copy()
    out = annotate(image, [Detection("person", 0.9, BBox(10, 10, 60, 100))],
                   [track(True)], banner="LIVE")
    assert np.array_equal(image, before)
    assert not np.array_equal(out, before)


def test_a_detection_gets_a_box_in_its_class_colour() -> None:
    out = annotate(frame(), [Detection("person", 0.9, BBox(10, 30, 60, 100))])
    assert tuple(int(c) for c in out[60, 10]) == _color("person")  # the left edge of the box


def test_only_confirmed_tracks_are_drawn() -> None:
    image = frame()
    assert np.array_equal(annotate(image, tracks=[track(False)]), image)
    assert not np.array_equal(annotate(image, tracks=[track(True)]), image)


def test_the_banner_is_a_black_strip_across_the_top() -> None:
    out = annotate(frame(), banner="REC")
    assert (out[0:4] == 0).all()
    assert (out[30:] == 90).all(), "nothing below the strip changes"


def test_colours_by_class_with_a_default() -> None:
    assert _color("person") == (0, 200, 0)
    assert _color("truck") == _color("car")
    assert _color("toaster") == (0, 165, 255)


def test_a_jpeg_decodes_back_to_the_same_size() -> None:
    data = encode_jpeg(frame())
    decoded = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    assert decoded.shape == (120, 200, 3)
    noisy = np.random.default_rng(1).integers(0, 255, (120, 200, 3), dtype=np.uint8)
    assert len(encode_jpeg(noisy, quality=30)) < len(encode_jpeg(noisy, quality=95))
