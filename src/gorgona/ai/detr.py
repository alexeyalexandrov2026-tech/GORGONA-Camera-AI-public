"""Detection transformers (D-FINE, RT-DETRv4, RF-DETR) behind the same interface as the YOLO one.

A challenger in the detector championship must meet the same frames, the same class names and the
same threshold as the champion. ``load_detector`` looks at an ONNX file's inputs and outputs and
returns the right adapter, so the benchmark (scripts/bench) needs no per-model code:

- one output: an Ultralytics YOLO export -> ai/detector.YoloOnnxDetector;
- inputs ``images`` + ``orig_target_sizes``, outputs ``labels, boxes, scores`` (D-FINE and
  RT-DETRv4 tools/deployment/export_onnx.py): the picture stretched to the model's square, RGB,
  0..1; boxes come back as x1,y1,x2,y2 in the original picture's pixels, labels as contiguous
  COCO indices 0..79 (deploy returns before category remapping), no NMS needed;
- outputs ``dets`` + ``labels`` (RF-DETR ``model.export()``): the picture stretched to the model's
  square, RGB, ImageNet mean/std; boxes are centre x, centre y, width, height relative to the
  picture, labels are per-class logits indexed by COCO category id.

Every adapter reports COCO names (ai/detector.COCO_NAMES) and the same Detection objects.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import onnxruntime as ort

from ..core.errors import ModelLoadError
from ..core.types import BBox, BGRImage, Detection
from .detector import COCO_NAMES, YoloOnnxDetector, _resolve_providers

# COCO's 80 contiguous classes -> the 91 category ids the DETR family predicts.
COCO91 = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25,
          27, 28, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40, 41, 42, 43, 44, 46, 47, 48, 49, 50, 51,
          52, 53, 54, 55, 56, 57, 58, 59, 60, 61, 62, 63, 64, 65, 67, 70, 72, 73, 74, 75, 76, 77,
          78, 79, 80, 81, 82, 84, 85, 86, 87, 88, 89, 90]
_BY_CATEGORY = {cat: (index, COCO_NAMES[index]) for index, cat in enumerate(COCO91)}
_MEAN = np.array([0.485, 0.456, 0.406], np.float32)
_STD = np.array([0.229, 0.224, 0.225], np.float32)


def load_detector(path: Path, *, providers: list[str], conf: float = 0.35,
                  person_conf: float | None = None, iou: float = 0.45,
                  input_size: int = 640) -> Any:
    """The adapter an ONNX file needs, told apart by its inputs and outputs."""
    if not path.exists():
        raise ModelLoadError(f"model not found: {path}")
    probe = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
    inputs = {i.name for i in probe.get_inputs()}
    outputs = {o.name for o in probe.get_outputs()}
    del probe
    if "orig_target_sizes" in inputs or {"dets", "labels"} <= outputs:
        return DetrOnnxDetector(path, providers=providers, conf=conf, person_conf=person_conf)
    return YoloOnnxDetector(path, providers=providers, conf=conf, person_conf=person_conf,
                            iou=iou, input_size=input_size)


class DetrOnnxDetector:
    def __init__(self, path: Path, *, providers: list[str], conf: float = 0.35,
                 person_conf: float | None = None) -> None:
        self._conf = conf
        self._person_conf = conf if person_conf is None else person_conf
        try:
            self._sess = ort.InferenceSession(str(path), providers=_resolve_providers(providers))
        except Exception as exc:  # onnxruntime raises its own types
            raise ModelLoadError(f"could not load {path.name}: {type(exc).__name__}") from exc
        first = self._sess.get_inputs()[0]
        self._input = first.name
        side = first.shape[-1]
        self._side = int(side) if isinstance(side, int) else 640
        names = [o.name for o in self._sess.get_outputs()]
        self._kind = "rtdetr" if "boxes" in names and "scores" in names else "rfdetr"
        self._outputs = names
        self._provider = str(self._sess.get_providers()[0])

    @property
    def provider(self) -> str:
        return self._provider

    @property
    def device(self) -> str:
        return "cpu" if self._provider == "CPUExecutionProvider" else "gpu"

    def detect_batch(self, images: Sequence[BGRImage]) -> list[list[Detection]]:
        return [self.detect(image) for image in images]

    def detect(self, image: BGRImage) -> list[Detection]:
        h, w = image.shape[:2]
        if self._kind == "rtdetr":
            rgb = cv2.cvtColor(cv2.resize(image, (self._side, self._side)), cv2.COLOR_BGR2RGB)
            pixels = rgb.astype(np.float32) / 255.0
            blob = pixels.transpose(2, 0, 1)[None]
            sizes = np.array([[w, h]], np.int64)
            out = dict(zip(self._outputs, self._sess.run(
                None, {self._input: blob, "orig_target_sizes": sizes}), strict=True))
            labels, boxes, scores = out["labels"][0], out["boxes"][0], out["scores"][0]
            found = [(int(lab), float(s), b) for lab, s, b in zip(labels, scores, boxes,
                                                                     strict=True)]
        else:
            # RF-DETR resizes float pixels (no uint8 rounding before normalization).
            rf_pixels = cv2.resize(cv2.cvtColor(image, cv2.COLOR_BGR2RGB).astype(np.float32)
                                   / 255.0, (self._side, self._side))
            blob = ((rf_pixels - _MEAN) / _STD).transpose(2, 0, 1)[None].astype(np.float32)
            out = dict(zip(self._outputs, self._sess.run(None, {self._input: blob}),
                           strict=True))
            dets, logits = out["dets"][0], out["labels"][0]
            # Supported official COCO L/M/S checkpoints select the top 300 query/class pairs.
            # Argmax per query can drop a confident person behind another class.
            probs = 1.0 / (1.0 + np.exp(-np.clip(logits, -80.0, 80.0)))
            selected = np.argsort(-probs.ravel(), kind="stable")[:300]
            queries, cats = np.divmod(selected, probs.shape[1])
            found = []
            for query, cat in zip(queries, cats, strict=True):
                cx, cy, bw, bh = dets[query]
                box = [(cx - bw / 2) * w, (cy - bh / 2) * h, (cx + bw / 2) * w,
                       (cy + bh / 2) * h]
                found.append((int(cat), float(probs[query, cat]), box))
        detections = []
        for cat, score, box in found:
            if self._kind == "rtdetr":
                known = (cat, COCO_NAMES[cat]) if 0 <= cat < len(COCO_NAMES) else None
            else:
                known = _BY_CATEGORY.get(cat)
            if known is None:
                continue
            index, name = known
            if not np.isfinite(score) or score < (
                self._person_conf if name == "person" else self._conf
            ):
                continue
            x1, y1, x2, y2 = (float(v) for v in box)
            if not all(np.isfinite(v) for v in (x1, y1, x2, y2)):
                continue
            x1, y1, x2, y2 = max(0.0, x1), max(0.0, y1), min(float(w), x2), min(float(h), y2)
            if x2 > x1 and y2 > y1:
                detections.append(Detection(name, score, BBox(x1, y1, x2, y2), index))
        return detections
