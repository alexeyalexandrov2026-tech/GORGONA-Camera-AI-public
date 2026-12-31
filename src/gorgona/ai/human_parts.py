"""Local face and palm evidence when the rest of a person is hidden.

YuNet (MIT) and MediaPipe palm (Apache-2.0) are pinned in MODEL_FILES. No identity recognition
and no claim to see through objects: a face or palm must occupy enough visible pixels. One
shared CPU instance keeps these small nets off the DirectML device and bounds memory use.
Palm decoding follows OpenCV Zoo's mp_palmdet.py; see third_party/human_models for attribution.
"""

from __future__ import annotations

import hashlib
import threading
import time
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort
from numpy.typing import NDArray

from ..core.types import BBox, BGRImage, Detection
from ..obs.logging import get_logger
from ..obs.metrics import METRICS

log = get_logger("AI", "gorgona.ai.human_parts")

REVISION = "80711adb4b659eaf6d1329a9864e821eb87761b6"
MODEL_FILES = {
    "face_detection_yunet/face_detection_yunet_2023mar.onnx":
        "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
    "palm_detection_mediapipe/palm_detection_mediapipe_2023feb.onnx":
        "78ff51c38496b7fc8b8ebdb6cc8c1abb02fa6c38427c6848254cdaba57fcce7c",
}
FACE_CONFIDENCE = 0.8
PALM_CONFIDENCE = 0.75


def palm_anchors() -> NDArray[np.float32]:
    """The model's 2016 SSD centres: 24x24 with two anchors, 12x12 with six."""
    return np.asarray([((x + 0.5) / side, (y + 0.5) / side)
                       for side, repeats in ((24, 2), (12, 6))
                       for y in range(side) for x in range(side) for _ in range(repeats)],
                      dtype=np.float32)


def windows(image: BGRImage) -> list[tuple[BGRImage, int, int]]:
    """Four overlapping crops keep small palms larger than in a whole-frame 192px input."""
    h, w = image.shape[:2]
    cw, ch = max(1, round(w * 0.6)), max(1, round(h * 0.6))
    return [(image[y:y + ch, x:x + cw], x, y)
            for y in (0, h - ch) for x in (0, w - cw)]


def merge_parts(parts: list[Detection], bodies: list[Detection]) -> list[Detection]:
    """Keep visible parts not already explained by a whole-person box; collapse crop overlaps."""
    kept: list[Detection] = []
    for part in sorted(parts, key=lambda d: d.confidence, reverse=True):
        box = part.bbox
        cx, cy = box.center
        if any(d.label == "person" and d.bbox.x1 <= cx <= d.bbox.x2
               and d.bbox.y1 <= cy <= d.bbox.y2 for d in bodies):
            continue
        if any(d.label == part.label and _same_part(d.bbox, box) for d in kept):
            continue
        kept.append(part)
        if len(kept) == 12:
            break
    return kept


def _same_part(a: BBox, b: BBox) -> bool:
    overlap = (max(0.0, min(a.x2, b.x2) - max(a.x1, b.x1)) *
               max(0.0, min(a.y2, b.y2) - max(a.y1, b.y1)))
    return a.iou(b) > 0.3 or overlap / max(1.0, min(a.area, b.area)) > 0.65


class HumanPartsDetector:
    def __init__(self, models: Path) -> None:
        paths = []
        for relative, expected in MODEL_FILES.items():
            path = models / Path(relative).name
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                raise ValueError(f"missing or invalid human model: {path.name}")
            paths.append(str(path))
        self._face = cv2.FaceDetectorYN.create(paths[0], "", (640, 384), FACE_CONFIDENCE,
                                               0.3, 1000)
        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        self._palm = ort.InferenceSession(paths[1], sess_options=options,
                                          providers=["CPUExecutionProvider"])
        self._palm_input = self._palm.get_inputs()[0].name
        self._anchors = palm_anchors()
        self._lock = threading.Lock()
        self._last_slow_log = 0.0

    def detect(self, image: BGRImage) -> list[Detection]:
        if image.size == 0:
            return []
        requested = time.perf_counter()
        with self._lock:
            started = time.perf_counter()
            found = self._faces(image)
            faced = time.perf_counter()
            for crop, x, y in [(image, 0, 0), *windows(image)]:
                for part in self._palms(crop):
                    b = part.bbox
                    part.bbox = BBox(b.x1 + x, b.y1 + y, b.x2 + x, b.y2 + y)
                    found.append(part)
            finished = time.perf_counter()
            METRICS.gauge("human_parts_face_ms", (faced - started) * 1000)
            METRICS.gauge("human_parts_palms_ms", (finished - faced) * 1000)
            if finished - started > 0.5 and finished - self._last_slow_log > 30:
                self._last_slow_log = finished
                log.warning("slow human detail scan %s: wait %.0fms, face %.0fms, palms %.0fms",
                            image.shape, (started - requested) * 1000,
                            (faced - started) * 1000, (finished - faced) * 1000)
            return merge_parts(found, [])

    def _faces(self, image: BGRImage) -> list[Detection]:
        h, w = image.shape[:2]
        scale = min(1.0, 640 / max(h, w))
        nw, nh = max(1, round(w * scale)), max(1, round(h * scale))
        small = cv2.resize(image, (nw, nh)) if scale < 1 else image
        # YuNet needs dimensions divisible by 32. Pad instead of stretching the scene.
        pw, ph = (nw + 31) // 32 * 32, (nh + 31) // 32 * 32
        canvas = cv2.copyMakeBorder(small, 0, ph - nh, 0, pw - nw, cv2.BORDER_CONSTANT)
        self._face.setInputSize((pw, ph))
        _, faces = self._face.detect(canvas)
        result = []
        if faces is not None:
            for row in np.asarray(faces, dtype=np.float32).reshape(-1, 15):
                x, y, bw, bh = (float(v) / scale for v in row[:4])
                box = BBox(max(0, x), max(0, y), min(w, x + bw), min(h, y + bh))
                if box.width >= 8 and box.height >= 8:
                    result.append(Detection("face", float(row[-1]), box))
        return result

    def _palms(self, image: BGRImage) -> list[Detection]:
        h, w = image.shape[:2]
        scale = 192 / max(h, w)
        nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
        left, top = (192 - nw) // 2, (192 - nh) // 2
        canvas = np.zeros((192, 192, 3), np.uint8)
        canvas[top:top + nh, left:left + nw] = cv2.resize(image, (nw, nh))
        blob = np.asarray(canvas[:, :, ::-1], dtype=np.float32) / 255.0
        outputs = self._palm.run(None, {self._palm_input: blob[None]})
        boxes = next(np.asarray(o[0], dtype=np.float32) for o in outputs if o.shape[-1] == 18)
        logits = next(np.asarray(o[0, :, 0], dtype=np.float32)
                      for o in outputs if o.shape[-1] == 1)
        scores = 1.0 / (1.0 + np.exp(-np.clip(logits, -80, 80)))
        selected = scores >= PALM_CONFIDENCE
        if not selected.any():
            return []
        delta, centres, scores = boxes[selected], self._anchors[selected] * 192, scores[selected]
        xy = (delta[:, :2] + centres - delta[:, 2:4] / 2 - [left, top]) / scale
        wh = delta[:, 2:4] / scale
        rects = np.concatenate((xy, wh), axis=1).tolist()  # OpenCV NMS expects xywh, NOT xyxy
        indices = cv2.dnn.NMSBoxes(rects, scores.tolist(), PALM_CONFIDENCE, 0.3)
        result = []
        for i in np.asarray(indices).flatten():
            x, y, bw, bh = rects[i]
            box = BBox(max(0, x), max(0, y), min(w, x + bw), min(h, y + bh))
            if box.width >= 6 and box.height >= 6:
                result.append(Detection("hand", float(scores[i]), box))
        return result
