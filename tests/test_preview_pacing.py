"""The live view always shows the newest frame, straight away.

A queue that spaced frames out evenly was tried on 16 September and reverted: it added up to a
second of delay and the picture felt slower than before.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import numpy as np

from gorgona.core.types import Frame
from gorgona.pipeline.engine import CameraPipeline


def make_pipe() -> CameraPipeline:
    pipe = CameraPipeline.__new__(CameraPipeline)
    pipe._stop = threading.Event()
    pipe._preview_ready = threading.Event()
    pipe._latest_lock = threading.Lock()
    pipe._latest = None
    pipe._last_detections = []
    pipe._last_tracks = []
    pipe._overlay_at = 0.0
    pipe._latest_jpeg = None
    pipe._latest_jpeg_seq = 0
    pipe._jpeg_at = 0.0
    pipe._app = SimpleNamespace(dashboard=SimpleNamespace(mjpeg_fps=10, mjpeg_quality=70))
    return pipe


def frame(seq: int) -> Frame:
    return Frame("bench", seq, np.zeros((2, 2, 3), "uint8"), time.monotonic(),
                 int(time.time()*1000), jpeg=b"jpeg%d" % seq)


def run(pipe: CameraPipeline):
    worker = threading.Thread(target=pipe._preview_loop, daemon=True)
    worker.start()
    return worker


def wait_for(cond, timeout: float = 1.0) -> float:
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        if cond():
            return time.monotonic() - start
        time.sleep(0.002)
    raise AssertionError("condition not met in time")


def test_a_new_frame_is_shown_within_a_fraction_of_a_second() -> None:
    pipe = make_pipe()
    worker = run(pipe)
    try:
        pipe._latest = frame(1)
        delay = wait_for(lambda: pipe._latest_jpeg_seq == 1)
        assert delay < 0.15, delay
        assert pipe.fresh_jpeg(5) == b"jpeg1"
        assert pipe._latest_jpeg == b"jpeg1", "the decoder's JPEG is passed through unchanged"
    finally:
        pipe._stop.set()
        worker.join(1)


def test_the_newest_frame_wins_over_older_ones() -> None:
    pipe = make_pipe()
    worker = run(pipe)
    try:
        for seq in (1, 2, 3):  # a clump: only the newest matters for a live picture
            pipe._latest = frame(seq)
        wait_for(lambda: pipe._latest_jpeg_seq == 3)
        pipe._latest = frame(4)
        wait_for(lambda: pipe._latest_jpeg_seq == 4)
    finally:
        pipe._stop.set()
        worker.join(1)


def test_a_fast_camera_is_not_slowed_down() -> None:
    """Twelve frames a second in, twelve distinct frames a second out."""
    pipe = make_pipe()
    worker = run(pipe)
    shown = set()
    try:
        for seq in range(1, 13):
            pipe._latest = frame(seq)
            deadline = time.monotonic() + 1 / 12
            while time.monotonic() < deadline:
                shown.add(pipe._latest_jpeg_seq)
                time.sleep(0.002)
    finally:
        pipe._stop.set()
        worker.join(1)
    assert len(shown - {0}) >= 11, sorted(shown)
