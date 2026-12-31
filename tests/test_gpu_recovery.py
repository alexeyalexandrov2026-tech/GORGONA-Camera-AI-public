"""Device loss must recover inference without a real GPU or camera in the test process."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from gorgona.ai import detector as detector_mod
from gorgona.ai import inference as inference_mod
from gorgona.ai import windows_gpu
from gorgona.ai.detector import YoloOnnxDetector
from gorgona.ai.inference import InferenceService
from gorgona.core.errors import ModelLoadError
from gorgona.obs.health import HealthRegistry
from tests.test_inference import FakeModel, frame

DEVICE_LOSS = "DirectML 887A0005 The GPU device instance has been suspended"


class RecoverableModel(FakeModel):
    def __init__(self, *, batch: int = 1, cpu: bool = False) -> None:
        super().__init__(batch)
        self.provider = "CPUExecutionProvider" if cpu else "DmlExecutionProvider"
        self.device = "CPU" if cpu else "GPU (DirectML)"
        self.error: Exception | None = None
        self.replacement: RecoverableModel | Exception | None = None
        self.recreates: list[tuple[list[str] | None, str]] = []

    def run(self, blobs: list[np.ndarray]) -> list[np.ndarray]:
        if self.error is not None:
            raise self.error
        return super().run(blobs)

    def recreate(self, *, providers: list[str] | None = None) -> RecoverableModel:
        self.recreates.append((providers, threading.current_thread().name))
        if isinstance(self.replacement, Exception):
            raise self.replacement
        assert self.replacement is not None, "an unexpected model recreation was attempted"
        return self.replacement


@pytest.fixture
def services(monkeypatch: pytest.MonkeyPatch) -> Any:
    # Recovery tests must not change the process-wide health used by unrelated tests.
    monkeypatch.setattr(inference_mod, "HEALTH", HealthRegistry())
    created: list[InferenceService] = []

    def build(single: RecoverableModel, batched: RecoverableModel | None = None):
        service = InferenceService(single, batched)
        created.append(service)
        return service

    yield build
    for service in created:
        service.stop()


@pytest.mark.parametrize("message", [
    DEVICE_LOSS,
    "DmlExecutionProvider 887a0006",
    "DmlExecutionProvider 887A0007",
    "DXGI_ERROR_DEVICE_REMOVED",
    "DXGI_ERROR_DEVICE_HUNG",
    "DXGI_ERROR_DEVICE_RESET",
])
def test_device_loss_is_recognized(message: str) -> None:
    assert detector_mod.is_device_lost_error(RuntimeError(message))


@pytest.mark.parametrize("message", [
    "invalid input dimensions",
    "DmlExecutionProvider invalid shape",
    "out of memory",
    "CPU inference failed",
])
def test_unrelated_errors_are_not_device_loss(message: str) -> None:
    assert not detector_mod.is_device_lost_error(RuntimeError(message))


def test_lost_batch_is_discarded_and_recovery_keeps_answer_order(services: Any) -> None:
    single, batch, healthy = RecoverableModel(), RecoverableModel(batch=5), RecoverableModel()
    single.replacement = healthy
    batch.error = RuntimeError(DEVICE_LOSS)
    service = services(single, batch)

    answers = service.detect_many([frame(i) for i in range(5)])

    assert [answer[0].label for answer in answers] == [f"thing{i}" for i in range(5)]
    assert single.recreates == [(None, "inference")]
    assert not batch.recreates and service._batched is None
    assert service.provider == "DmlExecutionProvider"
    assert service.stats()["recoveries"] >= 1


def test_second_device_loss_uses_cpu_without_retrying_gpu(services: Any) -> None:
    original, replacement, cpu = RecoverableModel(), RecoverableModel(), RecoverableModel(cpu=True)
    original.error = RuntimeError(DEVICE_LOSS)
    original.replacement, replacement.replacement = replacement, cpu
    service = services(original)

    assert service.detect(frame(1))[0].label == "thing1"
    replacement.error = RuntimeError(DEVICE_LOSS)
    assert service.detect(frame(2))[0].label == "thing2"
    assert service.detect(frame(3))[0].label == "thing3"

    assert original.recreates == [(None, "inference")]
    assert replacement.recreates == [(["cpu"], "inference")]
    assert not cpu.recreates
    assert service.provider == "CPUExecutionProvider" and service.device == "CPU"
    assert service.stats()["cpu_fallback"] is True
    assert service.stats()["provider"] == "CPUExecutionProvider"


def test_new_gpu_session_failing_its_first_run_uses_cpu(services: Any) -> None:
    original, replacement, cpu = RecoverableModel(), RecoverableModel(), RecoverableModel(cpu=True)
    original.error = replacement.error = RuntimeError(DEVICE_LOSS)
    original.replacement, replacement.replacement = replacement, cpu
    service = services(original)

    assert service.detect(frame(9))[0].label == "thing9"
    assert service.provider == "CPUExecutionProvider"
    assert replacement.recreates == [(["cpu"], "inference")]


def test_gpu_recreation_failure_still_allows_cpu_detection(
    services: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original, cpu = RecoverableModel(), RecoverableModel(cpu=True)
    original.error = RuntimeError(DEVICE_LOSS)

    def recreate(*, providers: list[str] | None = None) -> RecoverableModel:
        original.recreates.append((providers, threading.current_thread().name))
        if providers is None:
            raise ModelLoadError("GPU could not be initialized")
        assert providers == ["cpu"]
        return cpu

    monkeypatch.setattr(original, "recreate", recreate)
    service = services(original)
    assert service.detect(frame(4))[0].label == "thing4"
    assert original.recreates == [(None, "inference"), (["cpu"], "inference")]
    assert service.stats()["cpu_fallback"] is True


def test_failed_cpu_recreation_is_backed_off_before_retry(
    services: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(inference_mod, "monotonic", lambda: clock[0])
    original, healthy = RecoverableModel(), RecoverableModel()
    original.error = RuntimeError(DEVICE_LOSS)
    run_calls: list[int] = []
    can_rebuild = [False]

    def run(blobs: list[np.ndarray]) -> list[np.ndarray]:
        run_calls.append(len(blobs))
        raise RuntimeError(DEVICE_LOSS)

    def recreate(*, providers: list[str] | None = None) -> RecoverableModel:
        original.recreates.append((providers, threading.current_thread().name))
        if can_rebuild[0]:
            return healthy
        raise ModelLoadError("CPU recreation failed" if providers else "GPU recreation failed")

    monkeypatch.setattr(original, "run", run)
    monkeypatch.setattr(original, "recreate", recreate)
    service = services(original)
    with pytest.raises(ModelLoadError, match="CPU recreation failed"):
        service.detect(frame(1))
    assert original.recreates == [(None, "inference"), (["cpu"], "inference")]
    with pytest.raises(RuntimeError, match="waiting before retry"):
        service.detect(frame(2))
    assert len(original.recreates) == 2, "camera traffic must not trigger model-load storms"
    assert run_calls == [1], "a known-broken session must not run during the backoff"
    clock[0] += 301
    can_rebuild[0] = True
    assert service.detect(frame(3))[0].label == "thing3"
    assert len(original.recreates) == 3


def test_unrelated_error_after_gpu_recreation_is_not_hidden_by_cpu(services: Any) -> None:
    original, replacement = RecoverableModel(), RecoverableModel()
    original.error, original.replacement = RuntimeError(DEVICE_LOSS), replacement
    replacement.error = ValueError("invalid output shape")
    service = services(original)
    with pytest.raises(ValueError, match="invalid output shape"):
        service.detect(frame(1))
    assert original.recreates == [(None, "inference")]
    assert not replacement.recreates


def test_a_normal_model_error_propagates_without_recreation(services: Any) -> None:
    model = RecoverableModel()
    model.error = ValueError("invalid input dimensions")
    service = services(model)
    with pytest.raises(ValueError, match="invalid input dimensions"):
        service.detect(frame(1))
    assert not model.recreates
    state = {item["name"]: item for item in inference_mod.HEALTH.snapshot()["components"]}
    assert state["ai:detector"]["status"] != "ok"
    model.error = None
    assert service.detect(frame(2))[0].label == "thing2"
    state = {item["name"]: item for item in inference_mod.HEALTH.snapshot()["components"]}
    assert state["ai:detector"]["status"] == "ok"


def test_cpu_errors_do_not_create_an_endless_recovery_loop(services: Any) -> None:
    cpu = RecoverableModel(cpu=True)
    cpu.error = RuntimeError(DEVICE_LOSS)
    service = services(cpu)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="887A0005"):
            service.detect(frame(1))
    assert not cpu.recreates


def test_concurrent_cameras_all_receive_answers_after_one_recovery(services: Any) -> None:
    original, healthy = RecoverableModel(), RecoverableModel()
    original.error, original.replacement = RuntimeError(DEVICE_LOSS), healthy
    service = services(original)
    barrier = threading.Barrier(5)
    answers: dict[int, str] = {}
    errors: list[Exception] = []

    def camera(marker: int) -> None:
        try:
            barrier.wait(timeout=2)
            answers[marker] = service.detect(frame(marker))[0].label
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=camera, args=(i,)) for i in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=2)
    assert not any(thread.is_alive() for thread in threads)
    assert not errors and answers == {i: f"thing{i}" for i in range(5)}
    assert original.recreates == [(None, "inference")]


def _wait_for_queue(service: InferenceService) -> None:
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline:
        with service._cond:
            if service._queue:
                return
        threading.Event().wait(0.005)
    pytest.fail("the second camera never queued")


def test_stop_resolves_queued_callers_and_rejects_new_work(services: Any) -> None:
    model = RecoverableModel()
    model.gate = threading.Event()
    service = services(model)
    errors: list[Exception] = []

    def call(marker: int) -> None:
        try:
            service.detect(frame(marker))
        except Exception as exc:
            errors.append(exc)

    first = threading.Thread(target=call, args=(1,))
    pending = threading.Thread(target=call, args=(2,))
    stopper = threading.Thread(target=service.stop)
    first.start()
    try:
        assert model.entered.wait(1)
        pending.start()
        _wait_for_queue(service)
        stopper.start()
        pending.join(timeout=1)
        assert not pending.is_alive(), "queued callers must not wait for the inference timeout"
        assert errors and isinstance(errors[0], RuntimeError)
        with pytest.raises(RuntimeError, match="stop"):
            service.detect(frame(3))
    finally:
        model.gate.set()
        first.join(timeout=2)
        if pending.ident is not None:
            pending.join(timeout=2)
        if stopper.ident is not None:
            stopper.join(timeout=2)


def test_timed_out_queued_frames_are_never_inferred(
    services: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(inference_mod, "ANSWER_TIMEOUT_S", 0.1)
    model = RecoverableModel()
    model.gate = threading.Event()
    service = services(model)
    first_done = threading.Event()

    def first_call() -> None:
        try:
            service.detect(frame(1))
        except TimeoutError:
            pass
        finally:
            first_done.set()

    first = threading.Thread(target=first_call)
    first.start()
    try:
        assert model.entered.wait(1)
        with pytest.raises(TimeoutError):
            service.detect(frame(2))
        with service._cond:
            assert not service._queue, "timed-out work must release its queued frames"
        assert first_done.wait(1)
    finally:
        model.gate.set()
        first.join(timeout=2)
    assert service.detect(frame(3))[0].label == "thing3"
    assert model.runs == [1, 1], "the discarded second frame must never reach the model"


def _fake_sessions(monkeypatch: pytest.MonkeyPatch, *, fail_gpu: bool, fail_cpu: bool = False):
    requested: list[tuple[str, list[str]]] = []

    class Session:
        def __init__(self, path: str, *, providers: list[str], **kwargs: Any) -> None:
            requested.append((path, providers))
            self.providers = providers

        def get_inputs(self):
            return [SimpleNamespace(name="images", shape=[1, 3, 32, 32])]

        def get_providers(self):
            return self.providers

        def run(self, outputs: Any, feed: Any):
            if self.providers[0] == "DmlExecutionProvider" and fail_gpu:
                raise RuntimeError(DEVICE_LOSS)
            if self.providers[0] == "CPUExecutionProvider" and fail_cpu:
                raise RuntimeError("CPU warmup failed")
            return [np.zeros((1, 84, 1), np.float32)]

    monkeypatch.setattr(detector_mod.ort, "get_available_providers",
                        lambda: ["DmlExecutionProvider", "CPUExecutionProvider"])
    monkeypatch.setattr(detector_mod.ort, "InferenceSession", Session)
    monkeypatch.setattr(windows_gpu, "preferred_adapter", lambda: None)
    return requested


def test_gpu_warmup_failure_falls_back_to_cpu(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    requested = _fake_sessions(monkeypatch, fail_gpu=True)
    model_path = tmp_path / "fake.onnx"
    model_path.touch()
    model = YoloOnnxDetector(model_path, input_size=32)
    assert model.provider == "CPUExecutionProvider"
    assert [providers[0] for _, providers in requested] == [
        "DmlExecutionProvider", "CPUExecutionProvider",
    ]


def test_both_warmups_failing_is_a_model_load_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _fake_sessions(monkeypatch, fail_gpu=True, fail_cpu=True)
    model_path = tmp_path / "fake.onnx"
    model_path.touch()
    with pytest.raises(ModelLoadError):
        YoloOnnxDetector(model_path, input_size=32)


def test_recreation_preserves_model_and_threshold_configuration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    requested = _fake_sessions(monkeypatch, fail_gpu=False)
    model_path = tmp_path / "fake.onnx"
    model_path.touch()
    original = YoloOnnxDetector(model_path, providers=["directml", "cpu"], conf=0.4,
                                person_conf=0.18, iou=0.37, input_size=32)
    gpu = original.recreate()
    cpu = gpu.recreate(providers=["cpu"])
    for model in (gpu, cpu):
        assert (model._conf, model._person_conf, model._iou, model._sz) == (0.4, 0.18, 0.37, 32)
        assert model.name == model_path.name
    assert all(path == str(model_path) for path, _ in requested)
    assert [providers[0] for _, providers in requested] == [
        "DmlExecutionProvider", "DmlExecutionProvider", "CPUExecutionProvider",
    ]
    model_path.write_bytes(b"different model")
    with pytest.raises(ModelLoadError, match="changed"):
        original.recreate()


# -- back to the graphics card after a fallback ------------------------------------------------
class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _on_cpu_after_two_losses(services: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    clock = Clock()
    monkeypatch.setattr(inference_mod, "monotonic", clock)
    original, replacement, cpu = RecoverableModel(), RecoverableModel(), RecoverableModel(cpu=True)
    original.requested_providers = ["directml", "cpu"]  # what the real detector reports
    original.error = RuntimeError(DEVICE_LOSS)
    original.replacement, replacement.replacement = replacement, cpu
    service = services(original)
    service.detect(frame(1))
    replacement.error = RuntimeError(DEVICE_LOSS)
    service.detect(frame(2))
    assert service.stats()["cpu_fallback"] is True
    return service, cpu, clock


def test_the_gpu_is_tried_again_and_detection_returns_to_it(
        services: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    service, cpu, clock = _on_cpu_after_two_losses(services, monkeypatch)
    back = RecoverableModel()
    cpu.replacement = back
    clock.now += inference_mod.GPU_RETRY_S - 1
    service.detect(frame(3))
    assert cpu.recreates == [], "not before the retry interval"
    clock.now += 2
    assert service.detect(frame(4))[0].label == "thing4"
    assert cpu.recreates == [(["directml", "cpu"], "inference")]
    assert service.stats()["cpu_fallback"] is False
    assert service.provider == "DmlExecutionProvider"


def test_a_gpu_still_missing_leaves_detection_on_the_cpu(
        services: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    service, cpu, clock = _on_cpu_after_two_losses(services, monkeypatch)
    cpu.replacement = RecoverableModel(cpu=True)  # the new session fell back by itself
    clock.now += inference_mod.GPU_RETRY_S + 1
    assert service.detect(frame(5))[0].label == "thing5"
    assert service.stats()["cpu_fallback"] is True and service.provider == "CPUExecutionProvider"
    cpu.replacement = RuntimeError("no adapter")
    clock.now += inference_mod.GPU_RETRY_S + 1
    assert service.detect(frame(6))[0].label == "thing6", "a failed retry costs no answer"
    assert service.stats()["cpu_fallback"] is True
