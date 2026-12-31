"""Run a 20-inference D-FINE-X TensorRT smoke in an isolated GPU window.

Requires an environment with onnxruntime-gpu and TensorrtExecutionProvider.

    python scripts/bench/dfine_tensorrt.py build/onnx/dfine-x.onnx --synthetic
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import sys
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import onnxruntime as ort

ITERATIONS = 20
WARMUP = 5
LATENCY_TARGET_MS = 20.0
DEFAULT_MODEL = Path(__file__).resolve().parents[2] / "build" / "onnx" / "dfine-x.onnx"


def dimension(value: Any, fallback: int) -> int:
    if isinstance(value, int) and value > 0:
        return value
    dynamic = (value is None or isinstance(value, str)
               or (isinstance(value, int) and value <= 0))
    if dynamic and fallback > 0:
        return fallback
    raise ValueError(f"invalid ONNX dimension: {value!r}")


def make_feed(inputs: list[Any], frame: np.ndarray | None, *, batch: int,
              height: int, width: int) -> dict[str, np.ndarray]:
    by_name = {item.name: item for item in inputs}
    image_arg, size_arg = by_name["images"], by_name["orig_target_sizes"]
    source_h, source_w = frame.shape[:2] if frame is not None else (height, width)
    n = dimension(image_arg.shape[0], batch)
    h = dimension(image_arg.shape[2], source_h)
    w = dimension(image_arg.shape[3], source_w)

    if frame is None:
        pixels = np.random.default_rng(0).random((n, 3, h, w), dtype=np.float32)
    else:
        resized = cv2.resize(frame, (w, h), interpolation=cv2.INTER_LINEAR)
        rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)
        one = (rgb.astype(np.float32) / 255.0).transpose(2, 0, 1)
        pixels = np.repeat(one[None], n, axis=0)
    dtype = np.int64 if size_arg.type == "tensor(int64)" else np.int32
    sizes = np.repeat(np.array([[source_w, source_h]], dtype=dtype), n, axis=0)
    return {"images": np.ascontiguousarray(pixels), "orig_target_sizes": sizes}


def tensorrt_session(model: Path, device_id: int) -> Any:
    if hasattr(ort, "preload_dlls"):
        package_file = getattr(ort, "__file__", None)
        if package_file:
            nvidia = Path(package_file).resolve().parents[1] / "nvidia"
            bins = sorted(path for path in nvidia.glob("*/bin") if path.is_dir())
            if bins:
                os.environ["PATH"] = os.pathsep.join(
                    [*(str(path) for path in bins), os.environ.get("PATH", "")]
                )
        ort.preload_dlls(directory="")
    if "TensorrtExecutionProvider" not in ort.get_available_providers():
        raise RuntimeError("TensorrtExecutionProvider unavailable")

    cache_dir = model.parent / "trt_cache"
    cache_dir.mkdir(exist_ok=True, parents=True)

    trt_options = {
        "device_id": device_id,
        "trt_fp16_enable": True,
        "trt_engine_cache_enable": True,
        "trt_engine_cache_path": str(cache_dir),
    }

    options = ort.SessionOptions()
    options.add_session_config_entry("session.disable_cpu_ep_fallback", "1")
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    session = ort.InferenceSession(
        str(model), sess_options=options,
        providers=[
            ("TensorrtExecutionProvider", trt_options),
            ("CUDAExecutionProvider", {"device_id": device_id})
        ],
    )
    session.disable_fallback()
    return session


def benchmark(session: Any, feed: dict[str, np.ndarray]) -> dict[str, Any]:
    # Warmup
    for _ in range(WARMUP):
        session.run(None, feed)

    times_ms = []
    wall_start = time.perf_counter()
    for _ in range(ITERATIONS):
        started = time.perf_counter()
        try:
            outputs = session.run(None, feed)
        except Exception as exc:
            raise RuntimeError(f"inference failed: {exc}") from exc
        times_ms.append((time.perf_counter() - started) * 1000)
    elapsed = time.perf_counter() - wall_start
    return {
        "iterations": ITERATIONS,
        "completed_iterations": len(times_ms),
        "inference_errors": 0,
        "warmup": WARMUP,
        "average_latency_ms": statistics.fmean(times_ms),
        "p50_latency_ms": round(statistics.median(times_ms), 3),
        "p95_latency_ms": round(float(np.percentile(times_ms, 95)), 3),
        "average_fps": round(ITERATIONS / elapsed, 3),
        "elapsed_s": round(elapsed, 3),
        "output_shapes": [list(value.shape) for value in outputs],
    }


def assessment(average_latency_ms: float) -> str:
    if average_latency_ms < LATENCY_TARGET_MS:
        return ("Under 20 ms model-inference target")
    return ("At or above 20 ms model-inference target")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", nargs="?", type=Path, default=DEFAULT_MODEL)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--image", type=Path)
    inputs.add_argument("--synthetic", action="store_true", help="use seeded synthetic pixels")
    parser.add_argument("--batch", type=int, default=1)
    parser.add_argument("--height", type=int, default=640)
    parser.add_argument("--width", type=int, default=640)
    parser.add_argument("--device-id", type=int, default=0)
    args = parser.parse_args(argv)
    try:
        frame = cv2.imread(str(args.image)) if args.image else None
        if frame is None and not args.synthetic:
            raise ValueError("image is missing or unreadable")
        session = tensorrt_session(args.model, args.device_id)
        feed = make_feed(session.get_inputs(), frame, batch=args.batch,
                         height=args.height, width=args.width)
        result = benchmark(session, feed)
        environment = {"python": sys.version.split()[0], "platform": platform.platform(),
                       "onnxruntime": ort.__version__, "numpy": np.__version__,
                       "opencv": cv2.__version__, "providers": session.get_providers(),
                       "device_id": args.device_id}
        result.update({"environment": environment, "synthetic": args.synthetic})
        print(json.dumps(result, indent=2))
        return 0
    except Exception as exc:
        print(f"TensorRT benchmark failed: {exc}", file=sys.stderr)
        return 2

if __name__ == "__main__":
    raise SystemExit(main())
