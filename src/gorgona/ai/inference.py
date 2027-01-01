"""One graphics card, five cameras: the detector as a shared service.

Each camera's analysis thread used to take a lock around the detector and wait its turn. Measured
on 24 September: the model needs 18.6 ms a frame on the RTX 3050, the cameras saw 62-109 ms - the
rest was the queue - and the card sat at 2 % while every camera was looked at 0.7 times a second.

Here one thread owns the model. Callers hand in frames and wait for their answer; whatever queued
up while the card was busy goes through as one batch when a model exported for several frames at
once is available (``ai.batch_model_path``: five frames of yolo11s take 58 ms, one takes 25 ms).
The first frame waits up to ``GATHER_S`` for the others - thirty milliseconds, against alerts
that take seconds.
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field

import numpy as np
from numpy.typing import NDArray

from ..core.clock import Stopwatch, monotonic
from ..core.types import BGRImage, Detection
from ..obs.health import HEALTH, Status
from ..obs.logging import get_logger
from .detector import YoloOnnxDetector, is_device_lost_error

log = get_logger("AI", "gorgona.ai.inference")

ANSWER_TIMEOUT_S = 30.0  # a card that stopped answering must not hang a camera for ever
BATCH_FROM = 3  # frames waiting at which one batch beats running them one by one (58 < 3 x 25)
# How long the first frame waits for the others. Cameras answered in one batch ask again at the
# same moment a quarter of a second later, so after a few rounds they arrive together; without
# the wait they drift apart and every frame runs alone (1.25 frames per run, measured live).
GATHER_S = 0.03
GPU_RECOVERY_INTERVAL_S = 300.0
# On the CPU after a device loss, five cameras get about a frame a second each instead of four.
# A laptop GPU usually comes back after a driver reset, so it is tried again this often.
GPU_RETRY_S = 600.0


@dataclass(frozen=True, slots=True)
class Execution:
    version: str
    filename: str
    provider: str
    mode: str

    @classmethod
    def using(cls, model: YoloOnnxDetector, mode: str) -> Execution:
        return cls(getattr(model, "model_version", "unverified"),
                   getattr(model, "name", "unknown"), getattr(model, "provider", "unknown"), mode)


@dataclass(slots=True)
class _Request:
    images: list[NDArray[np.float32]]  # prepared blobs (YoloOnnxDetector.prepare)
    queued: float
    done: threading.Event = field(default_factory=threading.Event)
    result: list[NDArray[np.float32]] | None = None  # the model's raw output for each
    error: BaseException | None = None
    executions: tuple[Execution, ...] = ()


class FrameBudget:
    """Weighted fair sharing of measured detector capacity, including CPU fallback."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: dict[str, tuple[float, float, int]] = {}

    def allocate(self, camera: str, now: float, demand: float, weight: int,
                 model_ms: float, wait_ms: float) -> float:
        with self._lock:
            self._requests[camera] = (now, demand, weight)
            for name, (last, _, _) in list(self._requests.items()):
                if now - last > 3:
                    del self._requests[name]
            active = list(self._requests.values())
        if model_ms <= 0:
            return demand
        # Reserve headroom for secondary crops and slow batches. Do not charge the full
        # queue wait as GPU time, which would count other cameras' work twice.
        capacity = (700 if wait_ms > 2 * model_ms else 900) / model_ms
        shares = sum(row[2] for row in active)
        for _, limit, priority in sorted(active, key=lambda row: row[1] / row[2]):
            if limit * shares >= capacity * priority:
                return min(demand, capacity * weight / shares)
            capacity -= limit
            shares -= priority
        return demand


class InferenceService:
    """The detector for every pipeline: :meth:`detect` may be called from any thread."""

    def __init__(self, single: YoloOnnxDetector,
                 batched: YoloOnnxDetector | None = None) -> None:
        self._single = single
        self._caller = threading.local()
        self._executions: tuple[Execution, ...] = ()
        self._batched = batched if batched is not None and batched.batch > 1 else None
        self._queue: deque[_Request] = deque()
        self._cond = threading.Condition()
        self._stopping = False
        self._last_gpu_recovery = float("-inf")
        self._recoveries = 0
        self._cpu_fallback = False
        self._recovery_not_before = 0.0
        self._last_failure_log = float("-inf")
        # What to try again on after a fallback to the CPU (fakes in tests may not say).
        self._gpu_providers = list(getattr(single, "requested_providers", []) or [])
        self._last_gpu_retry = float("-inf")
        # What the dashboard shows: model time per frame, frames per run, time spent waiting.
        self.model_ms = 0.0
        self.budget = FrameBudget()
        self.frames_per_run = 1.0
        self.wait_ms = 0.0
        self._thread = threading.Thread(target=self._run, name="inference", daemon=True)
        self._thread.start()

    # -- the detector protocol ------------------------------------------------------------
    @property
    def provider(self) -> str:
        return self._single.provider

    @property
    def device(self) -> str:
        return self._single.device

    def stats(self) -> dict[str, object]:
        """For the System tab: which model, how long a frame takes, how much batching helps."""
        return {
            "model": self._single.name,
            "batch_model": self._batched.name if self._batched is not None else None,
            "model_ms": round(self.model_ms, 1),
            "frames_per_run": round(self.frames_per_run, 2),
            "wait_ms": round(self.wait_ms, 1),
            "provider": self.provider,
            "device": self.device,
            "recoveries": self._recoveries,
            "cpu_fallback": self._cpu_fallback,
        }

    @property
    def last_model_versions(self) -> tuple[str, ...]:
        """Per-frame executor identity for the last completed call on this caller thread."""
        return tuple(e.version for e in self.last_executions)

    @property
    def last_executions(self) -> tuple[Execution, ...]:
        return tuple(getattr(self._caller, "executions", ()))

    def detect(self, image: BGRImage) -> list[Detection]:
        return self.detect_many([image])[0]

    def detect_many(self, images: Sequence[BGRImage]) -> list[list[Detection]]:
        """The detections in each image; several images from one caller share a batch.

        Preparing the images and reading the answers happen here, on the caller's thread: done
        by the worker they cost it the interpreter lock over and over while five cameras held
        it, and a batch that takes 58 ms on the card took 150 in the monitor.
        """
        self._caller.executions = ()
        if not images:
            return []
        model = self._single  # both models take the same input and give the same output
        prepared = [model.prepare(image) for image in images]
        request = _Request([p.blob for p in prepared], monotonic())
        with self._cond:
            if self._stopping:
                raise RuntimeError("detector is stopped")
            self._queue.append(request)
            self._cond.notify()
        if not request.done.wait(ANSWER_TIMEOUT_S):
            with self._cond:
                # Do not accumulate old images if recovery/model execution takes too long.
                for index, queued in enumerate(self._queue):
                    if queued is request:
                        del self._queue[index]
                        break
            raise TimeoutError(f"the detector did not answer in {ANSWER_TIMEOUT_S:.0f} s")
        if request.error is not None:
            raise request.error
        assert request.result is not None
        self._caller.executions = request.executions
        return [model.decode(out, p) for out, p in zip(request.result, prepared, strict=True)]

    def stop(self) -> None:
        with self._cond:
            self._stopping = True
            for request in self._queue:
                request.error = RuntimeError("detector is stopped")
                request.done.set()
            self._queue.clear()
            self._cond.notify()
        self._thread.join(timeout=5)

    # -- the worker -----------------------------------------------------------------------
    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._stopping:
                    self._cond.wait()
                if self._batched is not None:
                    deadline = monotonic() + GATHER_S
                    while (sum(len(r.images) for r in self._queue) < self._batched.batch
                           and not self._stopping):
                        left = deadline - monotonic()
                        if left <= 0:
                            break
                        self._cond.wait(left)
                if self._stopping:
                    return
                requests = list(self._queue)  # everything that queued while the card was busy
                self._queue.clear()
            started = monotonic()
            frames = [image for request in requests for image in request.images]
            try:
                sw = Stopwatch()
                results = self._detect_with_recovery(frames)
                self._measure(sw.elapsed_ms(), len(frames), requests, started)
                HEALTH.set("ai:detector", Status.DEGRADED if self._cpu_fallback else Status.OK,
                           "GPU unavailable; detection continues on CPU" if self._cpu_fallback
                           else self.device)
            except Exception as exc:  # each caller gets the failure; the worker lives on
                HEALTH.set("ai:detector", Status.DOWN,
                           f"Detection failed ({type(exc).__name__}); see logs")
                if monotonic() - self._last_failure_log >= 30:
                    self._last_failure_log = monotonic()
                    log.warning("detection failed: %s", exc)
                for request in requests:
                    request.error = exc
                    request.done.set()
                continue
            position = 0
            for request in requests:
                request.result = results[position:position + len(request.images)]
                request.executions = self._executions[position:position + len(request.images)]
                position += len(request.images)
                request.done.set()

    def _detect_with_recovery(
        self, frames: list[NDArray[np.float32]],
    ) -> list[NDArray[np.float32]]:
        if monotonic() < self._recovery_not_before:
            raise RuntimeError("Detector recovery failed; waiting before retry")
        if self._cpu_fallback and monotonic() - self._last_gpu_retry >= GPU_RETRY_S:
            self._last_gpu_retry = monotonic()
            self._try_gpu_again()
        try:
            return self._detect(frames)
        except Exception as exc:
            dml = self.provider == "DmlExecutionProvider" or (
                self._batched is not None and self._batched.provider == "DmlExecutionProvider")
            if not dml or not is_device_lost_error(exc):
                raise
        # A removed device invalidates both sessions. Drop batching for this run of the
        # service; recreating only one while reusing the other repeats the failure forever.
        self._batched = None
        self._recoveries += 1
        HEALTH.set("ai:detector", Status.DEGRADED, "GPU reset; rebuilding detector")
        now = monotonic()
        if now - self._last_gpu_recovery >= GPU_RECOVERY_INTERVAL_S:
            self._last_gpu_recovery = now
            log.warning("DirectML device lost; rebuilding the single-frame detector")
            try:
                self._single = self._single.recreate()
            except Exception as exc:
                log.warning("GPU rebuild failed (%s); trying CPU", type(exc).__name__)
            else:
                self._cpu_fallback = self.provider == "CPUExecutionProvider"
                try:
                    return self._detect(frames)
                except Exception as exc:
                    if self._cpu_fallback or not is_device_lost_error(exc):
                        raise
        log.warning("GPU recovery unavailable/repeated; continuing detection on CPU")
        try:
            self._single = self._single.recreate(providers=["cpu"])
        except Exception:
            # Model allocation can fail too. Five cameras must not each reallocate it on
            # every frame while the machine is out of resources.
            self._recovery_not_before = monotonic() + GPU_RECOVERY_INTERVAL_S
            raise
        self._cpu_fallback = True
        self._last_gpu_retry = monotonic()
        return self._detect(frames)

    def _try_gpu_again(self) -> None:
        """On the CPU since a device loss: see whether the graphics card is back."""
        if not self._gpu_providers or self._gpu_providers == ["cpu"]:
            return
        try:
            candidate = self._single.recreate(providers=self._gpu_providers)
        except Exception as exc:
            log.info("GPU still unavailable (%s); detection stays on the CPU",
                     type(exc).__name__)
            return
        if candidate.provider != "DmlExecutionProvider":
            return  # the new session fell back to the CPU by itself
        self._single = candidate
        self._cpu_fallback = False
        log.warning("GPU is back; detection returns to the graphics card")

    def _detect(self, frames: list[NDArray[np.float32]]) -> list[NDArray[np.float32]]:
        batched = self._batched
        single = Execution.using(self._single, "single")
        if batched is None or len(frames) < BATCH_FROM:
            self._executions = (single,) * len(frames)
            return self._single.run(frames)
        # Whole batches on the batched model; a short remainder one by one when that is cheaper.
        remainder = len(frames) % batched.batch
        cut = len(frames) - remainder if remainder < BATCH_FROM else len(frames)
        self._executions = ((Execution.using(batched, "batch"),) * cut
                            + (single,) * (len(frames) - cut))
        rest = self._single.run(frames[cut:]) if cut < len(frames) else []
        return batched.run(frames[:cut]) + rest

    def _measure(self, elapsed_ms: float, frames: int, requests: list[_Request],
                 started: float) -> None:
        waited = sum(started - request.queued for request in requests) / len(requests)
        blend = 0.1  # a running average over the last few dozen runs
        self.model_ms += blend * (elapsed_ms / frames - self.model_ms)
        self.frames_per_run += blend * (frames - self.frames_per_run)
        self.wait_ms += blend * (waited * 1000 - self.wait_ms)
