"""CUDA benchmark input-shape and fail-closed control checks without GPU work."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

PATH = Path(__file__).resolve().parents[1] / "scripts" / "bench" / "dfine_cuda.py"
SPEC = importlib.util.spec_from_file_location("gorgona_dfine_cuda_bench", PATH)
assert SPEC and SPEC.loader
bench = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = bench
SPEC.loader.exec_module(bench)


def args(image_shape: list[object], size_shape: list[object]) -> list[SimpleNamespace]:
    return [SimpleNamespace(name="images", shape=image_shape, type="tensor(float)"),
            SimpleNamespace(name="orig_target_sizes", shape=size_shape,
                            type="tensor(int64)")]


def test_dynamic_dimensions_follow_real_frame_and_size_input() -> None:
    frame = np.zeros((720, 1280, 3), dtype=np.uint8)
    feed = bench.make_feed(args([-1, 3, None, "W"], ["N", 2]), frame,
                           batch=1, height=640, width=640)
    assert feed["images"].shape == (1, 3, 720, 1280)
    assert feed["images"].dtype == np.float32
    np.testing.assert_array_equal(feed["orig_target_sizes"], [[1280, 720]])


def test_static_model_size_overrides_frame_size() -> None:
    frame = np.zeros((360, 640, 3), dtype=np.uint8)
    feed = bench.make_feed(args([1, 3, 640, 640], [1, 2]), frame,
                           batch=1, height=480, width=480)
    assert feed["images"].shape == (1, 3, 640, 640)
    np.testing.assert_array_equal(feed["orig_target_sizes"], [[640, 360]])


def test_cuda_unavailable_fails_before_session_creation(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(bench, "ort", SimpleNamespace(
        get_available_providers=lambda: ["DmlExecutionProvider", "CPUExecutionProvider"],
    ))
    with pytest.raises(RuntimeError, match="CUDAExecutionProvider unavailable"):
        bench.cuda_session(tmp_path / "dfine-x.onnx", 0)


def test_cuda_session_disables_cpu_and_runtime_fallback(monkeypatch, tmp_path: Path) -> None:
    configured = {}
    cudnn_bin = tmp_path / "site-packages" / "nvidia" / "cudnn" / "bin"
    cudnn_bin.mkdir(parents=True)
    monkeypatch.setenv("PATH", "original")

    class Options:
        def add_session_config_entry(self, name: str, value: str) -> None:
            configured[name] = value

    class Session:
        def disable_fallback(self) -> None:
            configured["runtime_fallback"] = False

        def get_providers(self) -> list[str]:
            return ["CUDAExecutionProvider"]

    def make_session(*_args, **kwargs):
        configured["providers"] = kwargs["providers"]
        return Session()

    monkeypatch.setattr(bench, "ort", SimpleNamespace(
        __file__=str(tmp_path / "site-packages" / "onnxruntime" / "__init__.py"),
        preload_dlls=lambda **kwargs: configured.update(preload=kwargs),
        get_available_providers=lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"],
        SessionOptions=Options,
        ExecutionMode=SimpleNamespace(ORT_SEQUENTIAL="sequential"),
        InferenceSession=make_session,
    ))
    bench.cuda_session(tmp_path / "dfine-x.onnx", 0)
    assert os.environ["PATH"].split(os.pathsep)[:2] == [str(cudnn_bin), "original"]
    assert configured == {"preload": {"directory": ""},
                          "session.disable_cpu_ep_fallback": "1",
                          "providers": [("CUDAExecutionProvider", {"device_id": 0})],
                          "runtime_fallback": False}


def test_exactly_20_gpu_smoke_runs_with_no_extra_warmup() -> None:
    class Session:
        calls = 0

        def run(self, _outputs, _feed):
            self.calls += 1
            return [np.zeros((1, 1), dtype=np.float32)]

    session = Session()
    result = bench.benchmark(session, {"images": np.zeros((1, 3, 2, 2))})
    assert session.calls == 20
    assert result["iterations"] == 20
    assert result["completed_iterations"] == 20
    assert result["inference_errors"] == 0
    assert result["warmup"] == 0
    assert result["average_fps"] > 0
    assert result["output_shapes"] == [[1, 1]]
    assert "X-tier" in bench.assessment(19.999)
    assert "Medium/Small" in bench.assessment(20.0)
