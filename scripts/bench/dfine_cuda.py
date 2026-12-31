"""Run a 20-inference D-FINE-X CUDA smoke in an isolated GPU window.

Requires an environment with onnxruntime-gpu and CUDAExecutionProvider. The
installed GORGONA worker also uses the GPU; monitor its health and GPU memory
during this smoke. This measures default batch-1 model inference with CPU
input/output copies, not camera capture, decoding, alerts, or five-stream throughput.

    python scripts/bench/dfine_cuda.py build/onnx/dfine-x.onnx --image FRAME.jpg

Without --image, a deterministic synthetic RGB tensor is used. The model's
static dimensions take precedence; symbolic dimensions use the image size or
--height/--width. All 20 calls use the exact same tensor; there is no warm-up
inference, so a cold first call is included. This is not an endurance test.
"""

from __future__ import annotations

import argparse
import hashlib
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
WARMUP = 0
LATENCY_TARGET_MS = 20.0
DEFAULT_MODEL = Path(__file__).resolve().parents[2] / "build" / "onnx" / "dfine-x.onnx"


def dimension(value: Any, fallback: int) -> int:
    """Resolve a fixed or symbolic ONNX dimension without guessing zero sizes."""
    if isinstance(value, int) and value > 0:
        return value
    dynamic = (value is None or isinstance(value, str)
               or (isinstance(value, int) and value <= 0))
    if dynamic and fallback > 0:
        return fallback
    raise ValueError(f"invalid ONNX dimension: {value!r}")


def make_feed(inputs: list[Any], frame: np.ndarray | None, *, batch: int,
              height: int, width: int) -> dict[str, np.ndarray]:
    """Build the two inputs of the exported D-FINE-X model from ONNX metadata."""
    by_name = {item.name: item for item in inputs}
    if set(by_name) != {"images", "orig_target_sizes"}:
        raise ValueError(f"unexpected model inputs: {sorted(by_name)}")
    image_arg, size_arg = by_name["images"], by_name["orig_target_sizes"]
    if len(image_arg.shape) != 4 or image_arg.type != "tensor(float)":
        raise ValueError("images must be a rank-4 float32 NCHW tensor")
    if len(size_arg.shape) != 2 or size_arg.type not in {"tensor(int64)", "tensor(int32)"}:
        raise ValueError("orig_target_sizes must be a rank-2 integer tensor")

    source_h, source_w = frame.shape[:2] if frame is not None else (height, width)
    n = dimension(image_arg.shape[0], batch)
    channels = dimension(image_arg.shape[1], 3)
    h = dimension(image_arg.shape[2], source_h)
    w = dimension(image_arg.shape[3], source_w)
    if channels != 3:
        raise ValueError(f"D-FINE-X expects three color channels, got {channels}")
    if dimension(size_arg.shape[0], n) != n or dimension(size_arg.shape[1], 2) != 2:
        raise ValueError("orig_target_sizes shape does not match images batch")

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


def cuda_session(model: Path, device_id: int) -> Any:
    """Fail closed if CUDA is absent or any graph node needs the CPU EP."""
    if hasattr(ort, "preload_dlls"):
        package_file = getattr(ort, "__file__", None)
        if package_file:
            nvidia = Path(package_file).resolve().parents[1] / "nvidia"
            bins = sorted(path for path in nvidia.glob("*/bin") if path.is_dir())
            if bins:
                os.environ["PATH"] = os.pathsep.join(
                    [*(str(path) for path in bins), os.environ.get("PATH", "")]
                )
        ort.preload_dlls(directory="")  # NVIDIA wheels in this isolated environment
    if "CUDAExecutionProvider" not in ort.get_available_providers():
        raise RuntimeError(
            "CUDAExecutionProvider unavailable; use a compatible onnxruntime-gpu environment"
        )
    options = ort.SessionOptions()
    options.add_session_config_entry("session.disable_cpu_ep_fallback", "1")
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    session = ort.InferenceSession(
        str(model), sess_options=options,
        providers=[("CUDAExecutionProvider", {"device_id": device_id})],
    )
    session.disable_fallback()
    if not session.get_providers() or session.get_providers()[0] != "CUDAExecutionProvider":
        raise RuntimeError(f"CUDA provider did not initialize: {session.get_providers()}")
    return session


def benchmark(session: Any, feed: dict[str, np.ndarray]) -> dict[str, Any]:
    times_ms = []
    wall_start = time.perf_counter()
    for index in range(ITERATIONS):
        started = time.perf_counter()
        try:
            outputs = session.run(None, feed)  # returned CPU arrays synchronize CUDA work
        except Exception as exc:
            raise RuntimeError(
                f"inference {index + 1}/{ITERATIONS} failed; {len(times_ms)} completed: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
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
        return ("Under 20 ms model-inference target: X-tier is a real-time NVR candidate; "
                "five-stream capture, alerts, and resource impact still need validation.")
    return ("At or above 20 ms model-inference target: evaluate Medium/Small fallback "
            "models; do not switch production automatically.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", nargs="?", type=Path, default=DEFAULT_MODEL)
    parser.add_argument("--image", type=Path,
                        help="real BGR frame; defaults to deterministic synthetic RGB")
    parser.add_argument("--batch", type=int, default=1, help="symbolic batch fallback (default: 1)")
    parser.add_argument("--height", type=int, default=640,
                        help="symbolic height fallback (default: 640)")
    parser.add_argument("--width", type=int, default=640,
                        help="symbolic width fallback (default: 640)")
    parser.add_argument("--device-id", type=int, default=0, help="CUDA device ID (default: 0)")
    args = parser.parse_args(argv)
    if min(args.batch, args.height, args.width) <= 0 or args.device_id < 0:
        parser.error("batch, height, and width must be positive; device ID cannot be negative")
    try:
        if not args.model.is_file():
            raise FileNotFoundError(args.model)
        frame = None
        if args.image is not None:
            frame = cv2.imread(str(args.image))
            if frame is None:
                raise ValueError(f"cannot read image: {args.image}")
        session = cuda_session(args.model, args.device_id)
        feed = make_feed(session.get_inputs(), frame, batch=args.batch,
                         height=args.height, width=args.width)
        result = benchmark(session, feed)
        with args.model.open("rb") as stream:
            model_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
        environment = {"python": sys.version.split()[0], "platform": platform.platform(),
                       "onnxruntime": ort.__version__, "numpy": np.__version__,
                       "opencv": cv2.__version__, "providers": session.get_providers(),
                       "device_id": args.device_id}
        environment_sha256 = hashlib.sha256(json.dumps(
            environment, sort_keys=True).encode()).hexdigest()
        result.update({
            "model_sha256": model_sha256,
            "environment": environment,
            "environment_sha256": environment_sha256,
            "input_shapes": {name: list(value.shape) for name, value in feed.items()},
            "input_sha256": hashlib.sha256(feed["images"].tobytes()).hexdigest(),
            "input_source": str(args.image) if args.image else "synthetic_seed_0",
        })
        print(json.dumps(result, indent=2))
        print(assessment(result["average_latency_ms"]))
        return 0
    except Exception as exc:  # ORT exposes provider errors through several exception classes
        print(f"CUDA benchmark not verified: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
