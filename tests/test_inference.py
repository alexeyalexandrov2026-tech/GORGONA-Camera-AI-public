"""The shared detector: one thread owns the graphics card, callers queue, queued frames batch.

Measured on 24 September, the lock it replaces made five cameras wait 62-109 ms for an 18.6 ms
model. Fakes stand in for the models here; the batched model's arithmetic is checked against the
real one in test_detector.py.
"""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from gorgona.ai.inference import BATCH_FROM, InferenceService
from gorgona.core.types import BBox, Detection


class FakeModel:
    """Answers one detection per image, labelled with the image's own marker value.

    Like the real detector it prepares on the caller's thread, runs on the worker's, and reads
    the answer back on the caller's; ``runs`` records what reached the card, and how many.
    """

    def __init__(self, batch: int = 1, gate: threading.Event | None = None) -> None:
        self.batch = batch
        self.runs: list[int] = []
        self.gate = gate
        self.entered = threading.Event()
        self.provider, self.device = "FakeProvider", "GPU (fake)"
        self.name = f"fake_b{batch}.onnx"
        self.fail = False

    def prepare(self, image: np.ndarray) -> SimpleNamespace:
        return SimpleNamespace(blob=image, geometry=None)

    def run(self, blobs: list[np.ndarray]) -> list[np.ndarray]:
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(5)  # hold the card busy while other callers queue
        if self.fail:
            raise RuntimeError("device removed")
        self.runs.append(len(blobs))
        return list(blobs)

    def decode(self, out: np.ndarray, prepared: SimpleNamespace) -> list[Detection]:
        return [Detection(label=f"thing{int(out[0, 0, 0])}", confidence=0.9,
                          bbox=BBox(0, 0, 1, 1))]


def frame(marker: int) -> np.ndarray:
    return np.full((4, 4, 3), marker, np.uint8)


@pytest.fixture
def stop_after() -> Any:
    services: list[InferenceService] = []
    yield services.append
    for service in services:
        service.stop()


def test_each_caller_gets_its_own_answers(stop_after: Any) -> None:
    service = InferenceService(FakeModel())
    stop_after(service)
    assert service.detect(frame(7))[0].label == "thing7"
    answers = service.detect_many([frame(1), frame(2), frame(3)])
    assert [a[0].label for a in answers] == ["thing1", "thing2", "thing3"]
    assert service.detect_many([]) == []
    assert (service.provider, service.device) == ("FakeProvider", "GPU (fake)")


def test_per_frame_model_identity_includes_the_unbatched_remainder(stop_after: Any) -> None:
    single, batch = FakeModel(), FakeModel(batch=5)
    single.model_version, batch.model_version = "single", "batched"
    service = InferenceService(single, batch)
    stop_after(service)
    service.detect_many([frame(i) for i in range(6)])
    assert service.last_model_versions == ("batched",) * 5 + ("single",)
    assert [e.mode for e in service.last_executions] == ["batch"] * 5 + ["single"]
    service.detect(frame(1))
    assert service.last_model_versions == ("single",)


def test_frames_queued_while_the_card_is_busy_share_one_batch(stop_after: Any) -> None:
    gate = threading.Event()
    single, batched = FakeModel(gate=gate), FakeModel(batch=5)
    service = InferenceService(single, batched)
    stop_after(service)
    first = threading.Thread(target=service.detect, args=(frame(0),))
    first.start()
    assert single.entered.wait(5), "the first frame has the card; the gate keeps it busy"
    answers: dict[int, str] = {}

    def camera(i: int) -> None:
        answers[i] = service.detect(frame(i))[0].label

    cameras = [threading.Thread(target=camera, args=(i,)) for i in range(1, 6)]
    for t in cameras:
        t.start()
    while len(service._queue) < 5:  # five cameras waiting behind the first
        threading.Event().wait(0.005)
    gate.set()
    first.join()
    for t in cameras:
        t.join()
    assert answers == {i: f"thing{i}" for i in range(1, 6)}
    assert batched.runs == [5], "the five that queued went through as one batch"


def test_cameras_asking_moments_apart_are_gathered_into_one_run(stop_after: Any) -> None:
    single, batched = FakeModel(), FakeModel(batch=5)
    service = InferenceService(single, batched)
    stop_after(service)
    start = threading.Barrier(5)

    def camera(i: int) -> None:
        start.wait()  # answered in one batch, the cameras ask again together, give or take
        service.detect(frame(i))

    threads = [threading.Thread(target=camera, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert batched.runs == [5] and single.runs == []


def test_a_short_queue_runs_frame_by_frame(stop_after: Any) -> None:
    single, batched = FakeModel(), FakeModel(batch=5)
    service = InferenceService(single, batched)
    stop_after(service)
    service.detect_many([frame(i) for i in range(BATCH_FROM - 1)])
    assert batched.runs == [] and single.runs == [BATCH_FROM - 1]


def test_a_long_queue_fills_whole_batches_and_runs_a_short_rest_singly(stop_after: Any) -> None:
    single, batched = FakeModel(), FakeModel(batch=5)
    service = InferenceService(single, batched)
    stop_after(service)
    answers = service.detect_many([frame(i) for i in range(7)])
    assert [a[0].label for a in answers] == [f"thing{i}" for i in range(7)]
    assert batched.runs == [5] and single.runs == [2]


def test_a_failure_reaches_the_caller_and_the_service_lives_on(stop_after: Any) -> None:
    model = FakeModel()
    service = InferenceService(model)
    stop_after(service)
    model.fail = True
    with pytest.raises(RuntimeError, match="device removed"):
        service.detect(frame(1))
    model.fail = False
    assert service.detect(frame(2))[0].label == "thing2"


def test_timing_is_kept_for_the_dashboard(stop_after: Any) -> None:
    service = InferenceService(FakeModel(), FakeModel(batch=5))
    stop_after(service)
    for _ in range(3):
        service.detect_many([frame(i) for i in range(5)])
    assert service.frames_per_run > 1.0 and service.model_ms >= 0.0 and service.wait_ms >= 0.0
    stats = service.stats()
    assert (stats["model"], stats["batch_model"]) == ("fake_b1.onnx", "fake_b5.onnx")
    assert set(stats) == {"model", "batch_model", "model_ms", "frames_per_run", "wait_ms",
                          "provider", "device", "recoveries", "cpu_fallback"}


# -- the supervisor's choice of model -----------------------------------------------------------
MODEL = Path(__file__).resolve().parents[1] / "models" / "yolov8n.onnx"


@pytest.mark.requires_models("yolov8n.onnx")
def test_a_missing_model_falls_back_instead_of_leaving_the_house_blind(
    tmp_path: Path, app_config: Any
) -> None:
    from gorgona.service.supervisor import Supervisor

    app_config.ai.enabled = True
    app_config.ai.providers = ["cpu"]
    app_config.ai.model_path = str(tmp_path / "yolo11s.onnx")  # never copied over
    app_config.ai.fallback_model_path = str(MODEL)
    app_config.ai.batch_model_path = str(tmp_path / "yolo11s_b5.onnx")
    supervisor = Supervisor.__new__(Supervisor)
    supervisor._cfg, supervisor._root = app_config, tmp_path
    service = supervisor._build_detector()
    assert service is not None
    try:
        assert service.device == "CPU" and service._batched is None
        assert service.detect(np.zeros((360, 640, 3), np.uint8)) == []
    finally:
        service.stop()
