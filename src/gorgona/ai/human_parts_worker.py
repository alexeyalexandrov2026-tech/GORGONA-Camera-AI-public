"""Bounded, fair CPU detail scans, independent of each camera's real-time body detector."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict

from ..core.types import Detection, Frame
from ..obs.health import HEALTH, Status
from ..obs.logging import get_logger
from ..obs.metrics import METRICS
from .human_parts import HumanPartsDetector, merge_parts

log = get_logger("AI", "gorgona.ai.human_parts_worker")


class HumanPartsWorker:
    def __init__(self, detector: HumanPartsDetector) -> None:
        self._detector = detector
        self._pending: OrderedDict[str, tuple[Frame, list[Detection]]] = OrderedDict()
        self._results: OrderedDict[str, tuple[Frame, list[Detection]]] = OrderedDict()
        self._cv = threading.Condition()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="human-details", daemon=True)
        self._thread.start()

    def submit(self, camera: str, frame: Frame, bodies: list[Detection]) -> None:
        with self._cv:
            # Replacing a pending frame does not move the camera to the back of the queue.
            self._pending[camera] = (frame, bodies[:])
            if len(self._pending) > 32:
                self._pending.popitem(last=False)
            self._cv.notify()

    def take(self, camera: str) -> tuple[Frame, list[Detection]] | None:
        with self._cv:
            return self._results.pop(camera, None)

    def _run(self) -> None:
        while not self._stop.is_set():
            with self._cv:
                self._cv.wait_for(lambda: bool(self._pending) or self._stop.is_set(), timeout=1)
                if self._stop.is_set():
                    return
                if not self._pending:
                    continue
                camera, (frame, bodies) = self._pending.popitem(last=False)
            try:
                started = time.perf_counter()
                found = merge_parts(self._detector.detect(frame.image), bodies)
                METRICS.observe_labeled("human_parts_ms", camera,
                                        (time.perf_counter() - started) * 1000)
            except Exception as exc:
                HEALTH.set("ai:human_parts", Status.DEGRADED, str(exc))
                log.warning("detail scan failed: %s", exc)
                self._stop.wait(30)
                continue
            HEALTH.set("ai:human_parts", Status.OK, "local face/palm detection active")
            with self._cv:
                self._results[camera] = (frame, found)
                if len(self._results) > 32:
                    self._results.popitem(last=False)

    def stop(self) -> None:
        self._stop.set()
        with self._cv:
            self._cv.notify_all()
        self._thread.join(timeout=5)
        with self._cv:
            self._pending.clear()
            self._results.clear()
