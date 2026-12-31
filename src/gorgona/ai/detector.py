"""YOLO object detector (YOLOv8 / YOLO11 output layout) on ONNX Runtime.

GPU via the DirectML execution provider (drives the RTX 3050 through DX12 with no CUDA/cuDNN
dependency), automatic fall-back to CPU. The rest of the pipeline depends only on the
:class:`ObjectDetector` protocol, so the model/backend can be swapped without touching detection
logic (dependency inversion, per the architecture spec).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import cv2
import numpy as np
import onnxruntime as ort
from numpy.typing import NDArray

from ..core.clock import Stopwatch
from ..core.errors import ModelLoadError
from ..core.types import BBox, BGRImage, Detection
from ..obs.logging import get_logger
from .registry import file_sha256

log = get_logger("AI", "gorgona.ai.detector")

COCO_NAMES: tuple[str, ...] = (
    "person",
    "bicycle",
    "car",
    "motorcycle",
    "airplane",
    "bus",
    "train",
    "truck",
    "boat",
    "traffic light",
    "fire hydrant",
    "stop sign",
    "parking meter",
    "bench",
    "bird",
    "cat",
    "dog",
    "horse",
    "sheep",
    "cow",
    "elephant",
    "bear",
    "zebra",
    "giraffe",
    "backpack",
    "umbrella",
    "handbag",
    "tie",
    "suitcase",
    "frisbee",
    "skis",
    "snowboard",
    "sports ball",
    "kite",
    "baseball bat",
    "baseball glove",
    "skateboard",
    "surfboard",
    "tennis racket",
    "bottle",
    "wine glass",
    "cup",
    "fork",
    "knife",
    "spoon",
    "bowl",
    "banana",
    "apple",
    "sandwich",
    "orange",
    "broccoli",
    "carrot",
    "hot dog",
    "pizza",
    "donut",
    "cake",
    "chair",
    "couch",
    "potted plant",
    "bed",
    "dining table",
    "toilet",
    "tv",
    "laptop",
    "mouse",
    "remote",
    "keyboard",
    "cell phone",
    "microwave",
    "oven",
    "toaster",
    "sink",
    "refrigerator",
    "book",
    "clock",
    "vase",
    "scissors",
    "teddy bear",
    "hair drier",
    "toothbrush",
)

_PROVIDER_MAP = {
    "cuda": "CUDAExecutionProvider",
    "dml": "DmlExecutionProvider",
    "directml": "DmlExecutionProvider",
    "gpu": "DmlExecutionProvider",
    "cpu": "CPUExecutionProvider",
}


def is_device_lost_error(exc: BaseException) -> bool:
    """Recognize DirectX device loss, not arbitrary ONNX shape/model failures."""
    text = str(exc).lower()
    return any(marker in text for marker in (
        "887a0005", "887a0006", "887a0007", "dxgi_error_device_removed",
        "dxgi_error_device_hung", "dxgi_error_device_reset",
        "the gpu device instance has been suspended",
    ))


@dataclass(slots=True, frozen=True)
class Prepared:
    """One image made ready for the model, and how to map the model's boxes back onto it."""

    blob: NDArray[np.float32]  # (3, size, size), RGB, 0..1
    geometry: tuple[float, int, int, int, int]  # scale, dx, dy, width, height


class ObjectDetector(Protocol):
    def detect(self, image: BGRImage) -> list[Detection]: ...
    @property
    def provider(self) -> str: ...
    @property
    def device(self) -> str: ...


def _resolve_providers(requested: list[str]) -> list[str]:
    available = set(ort.get_available_providers())
    out: list[str] = []
    for r in requested:
        ep = _PROVIDER_MAP.get(r.lower())
        if ep and ep in available and ep not in out:
            out.append(ep)
    if "CPUExecutionProvider" not in out:
        out.append("CPUExecutionProvider")  # always keep a CPU fallback
    return out


class YoloOnnxDetector:
    def __init__(
        self,
        model_path: str | Path,
        *,
        providers: list[str] | None = None,
        conf: float = 0.35,
        person_conf: float | None = None,
        iou: float = 0.45,
        input_size: int = 640,
        validate: Callable[[], None] | None = None,
    ) -> None:
        path = Path(model_path)
        if not path.exists():
            raise ModelLoadError(f"model not found: {path}")
        self._validate = validate
        if validate is not None:
            validate()
        try:
            self.model_version = "sha256:" + file_sha256(path)
        except OSError as exc:
            raise ModelLoadError(f"unreadable model: {path}") from exc
        self._conf = conf
        self._person_conf = conf if person_conf is None else person_conf
        self._iou = iou
        self._sz = input_size
        self.name = path.name
        self._model_path = path.resolve()
        self._requested_providers = list(providers or ["directml", "cpu"])
        eps = _resolve_providers(self._requested_providers)
        provider_options: list[dict[str, str]] = [{} for _ in eps]
        self._adapter_name = ""
        if "DmlExecutionProvider" in eps:
            from .windows_gpu import preferred_adapter

            try:
                adapter = preferred_adapter()
                if adapter is not None:
                    provider_options[eps.index("DmlExecutionProvider")] = {
                        "device_id": str(adapter.index)
                    }
                    self._adapter_name = adapter.name
            except OSError as exc:
                log.warning("GPU selection unavailable: %s", exc)
        so = ort.SessionOptions()
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        so.intra_op_num_threads = 4
        # Several ONNX sessions share the PC. Idle pool threads must not spin against the
        # capture, preview and CPU detail workers between GPU batches.
        so.add_session_config_entry("session.intra_op.allow_spinning", "0")
        so.add_session_config_entry("session.inter_op.allow_spinning", "0")
        if "DmlExecutionProvider" in eps:
            so.enable_mem_pattern = False
            so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        try:
            self._sess = ort.InferenceSession(
                str(path), sess_options=so, providers=eps, provider_options=provider_options
            )
            self._initialize_session()
        except Exception as exc:  # GPU creation AND its first run must both succeed
            if eps == ["CPUExecutionProvider"]:
                raise ModelLoadError("model could not be loaded on CPU") from exc
            log.warning("GPU initialization/warmup failed (%s); using CPU", type(exc).__name__)
            try:
                self._sess = ort.InferenceSession(
                    str(path), sess_options=so, providers=["CPUExecutionProvider"]
                )
                self._initialize_session()
            except Exception as fallback_exc:
                raise ModelLoadError("model could not be loaded on GPU or CPU") from fallback_exc
        log.info(
            "detector ready: provider=%s input=%d warmup=%.0fms",
            self._provider,
            self._sz,
            self.warmup_ms,
        )

    def _initialize_session(self) -> None:
        self._input_name = self._sess.get_inputs()[0].name
        # A model exported with a fixed batch takes that many frames per run (detect_batch pads a
        # short batch with empty frames); any other model takes one.
        batch = self._sess.get_inputs()[0].shape[0]
        self.batch = batch if isinstance(batch, int) and batch > 0 else 1
        self._provider = str(self._sess.get_providers()[0])
        self.warmup_ms = self._warmup()

    @property
    def requested_providers(self) -> list[str]:
        """What this session was asked to run on (a CPU fallback was asked for ["cpu"])."""
        return list(self._requested_providers)

    def recreate(self, *, providers: list[str] | None = None) -> YoloOnnxDetector:
        """Rebuild device-dependent state; called only by the shared inference worker."""
        if "sha256:" + file_sha256(self._model_path) != self.model_version:
            raise ModelLoadError("model changed during monitoring; manual restart required")
        return YoloOnnxDetector(
            self._model_path, providers=providers or self._requested_providers,
            conf=self._conf, person_conf=self._person_conf, iou=self._iou, input_size=self._sz,
            validate=self._validate,
        )

    @property
    def provider(self) -> str:
        return self._provider

    @property
    def device(self) -> str:
        if self._provider == "DmlExecutionProvider" and self._adapter_name:
            return f"GPU (DirectML: {self._adapter_name})"
        return {
            "DmlExecutionProvider": "GPU (DirectML)",
            "CUDAExecutionProvider": "GPU (CUDA)",
        }.get(self._provider, "CPU")

    def _warmup(self) -> float:
        dummy = np.zeros((self._sz, self._sz, 3), np.uint8)
        sw = Stopwatch()
        self.detect_batch([dummy])
        return sw.elapsed_ms()

    def _letterbox(self, img: BGRImage) -> tuple[BGRImage, float, int, int]:
        h, w = img.shape[:2]
        scale = min(self._sz / w, self._sz / h)
        nw, nh = int(round(w * scale)), int(round(h * scale))
        resized = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_LINEAR)
        canvas = np.full((self._sz, self._sz, 3), 114, np.uint8)
        dx, dy = (self._sz - nw) // 2, (self._sz - nh) // 2
        canvas[dy : dy + nh, dx : dx + nw] = resized
        return canvas, scale, dx, dy

    def detect(self, image: BGRImage) -> list[Detection]:
        return self.detect_batch([image])[0]

    def detect_batch(self, images: Sequence[BGRImage]) -> list[list[Detection]]:
        """The detections in each image, running the model once per ``batch`` of them."""
        prepared = [self.prepare(image) for image in images]
        outputs = self.run([p.blob for p in prepared])
        return [self.decode(out, p) for out, p in zip(outputs, prepared, strict=True)]

    # The three steps apart, so the shared detector (ai/inference.py) can do the arithmetic on
    # each camera's own thread and keep the thread that owns the card on the card alone.
    def prepare(self, image: BGRImage) -> Prepared:
        """The image letterboxed into the model's input: one (3, size, size) float array."""
        canvas, scale, dx, dy = self._letterbox(image)
        blob = cv2.dnn.blobFromImage(canvas, 1 / 255.0, swapRB=True)[0]
        return Prepared(blob, (scale, dx, dy, image.shape[1], image.shape[0]))

    def run(self, blobs: Sequence[NDArray[np.float32]]) -> list[NDArray[np.float32]]:
        """The raw output for each blob, one run per ``batch`` of them (short batches padded)."""
        outputs: list[NDArray[np.float32]] = []
        for start in range(0, len(blobs), self.batch):
            chunk = blobs[start:start + self.batch]
            batch = np.zeros((self.batch, 3, self._sz, self._sz), np.float32)
            batch[:len(chunk)] = chunk
            out = np.asarray(self._sess.run(None, {self._input_name: batch})[0], dtype=np.float32)
            if (out.ndim != 3 or out.shape[:2] != (self.batch, 4 + len(COCO_NAMES))
                    or out.shape[2] < 1):
                raise ModelLoadError(f"incompatible YOLO output layout: {out.shape}")
            outputs.extend(out[i] for i in range(len(chunk)))
        return outputs

    def decode(self, out: NDArray[np.float32], prepared: Prepared) -> list[Detection]:
        return self._decode(out, *prepared.geometry)

    def _decode(self, out: NDArray[np.float32], scale: float, dx: int, dy: int, w: int,
                h: int) -> list[Detection]:
        # YOLOv8 and YOLO11: (84, 8400) = [cx, cy, bw, bh, 80 class scores] x 8400 candidates.
        # Read in that layout: each row is contiguous, so the per-class maximum is one fast pass.
        scores_all = out[4:]
        class_ids = np.argmax(scores_all, axis=0)
        confidences = np.max(scores_all, axis=0)
        person_conf = getattr(self, "_person_conf", self._conf)
        thresholds = np.where(class_ids == 0, person_conf, self._conf)
        keep = confidences >= thresholds
        if not keep.any():
            return []
        boxes_xywh, class_ids, confidences = out[:4, keep], class_ids[keep], confidences[keep]
        # xywh(center, letterboxed) -> xyxy(original image)
        cx, cy, bw, bh = boxes_xywh
        x1 = (cx - bw / 2 - dx) / scale
        y1 = (cy - bh / 2 - dy) / scale
        x2 = (cx + bw / 2 - dx) / scale
        y2 = (cy + bh / 2 - dy) / scale
        rects = np.stack([x1, y1, x2 - x1, y2 - y1], axis=1).tolist()
        # An overlapping car must not suppress a person. Thresholds were applied per class.
        idxs = cv2.dnn.NMSBoxesBatched(rects, confidences.tolist(), class_ids.tolist(),
                                     0.0, self._iou)
        if len(idxs) == 0:
            return []
        indices = np.array(idxs).flatten()
        dets: list[Detection] = []
        for i in indices:
            cid = int(class_ids[i])
            label = COCO_NAMES[cid] if 0 <= cid < len(COCO_NAMES) else str(cid)
            bb = BBox(
                x1=float(max(0, x1[i])),
                y1=float(max(0, y1[i])),
                x2=float(min(w, x2[i])),
                y2=float(min(h, y2[i])),
            )
            if bb.area <= 1:
                continue
            dets.append(
                Detection(label=label, confidence=float(confidences[i]), bbox=bb, class_id=cid)
            )
        return dets
