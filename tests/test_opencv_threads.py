"""OpenCV must not run its own thread pool inside the monitor.

Each camera already has its own threads. OpenCV's default pool (one worker per core) turned every
small image operation of five cameras into a 12-thread fan-out; with the real workload that cost
56% of a core against 32% single-threaded.
"""

from __future__ import annotations

import contextlib
from types import SimpleNamespace

import cv2

import gorgona.service.supervisor as sup_mod


def test_the_supervisor_turns_the_opencv_pool_off(monkeypatch) -> None:
    calls: list[int] = []
    monkeypatch.setattr(sup_mod.cv2, "setNumThreads", calls.append)

    class Stop(Exception):
        pass

    def halt(*_a, **_k):
        raise Stop

    monkeypatch.setattr(sup_mod, "DataPaths", SimpleNamespace(create=halt))
    with contextlib.suppress(Stop):
        sup_mod.Supervisor(SimpleNamespace(root=None, storage=SimpleNamespace(data_dir="d")))
    assert calls == [1]


def test_setting_one_thread_is_honoured_by_this_opencv_build() -> None:
    before = cv2.getNumThreads()
    try:
        cv2.setNumThreads(1)
        assert cv2.getNumThreads() == 1
    finally:
        cv2.setNumThreads(before)
