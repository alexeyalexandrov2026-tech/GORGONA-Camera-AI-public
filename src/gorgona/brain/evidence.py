"""Make a small, explicit review crop without putting a full frame in a cloud queue."""

from __future__ import annotations

import hashlib
import math

import cv2
import numpy as np

MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024
MAX_CROP_BYTES = 96 * 1024


def selected_crop(snapshot: bytes, bbox: list[float],
                  frame_size: list[int]) -> tuple[bytes, str]:
    """Crop the decision's box with context; the caller already authorized this event."""
    if not 0 < len(snapshot) <= MAX_SNAPSHOT_BYTES:
        raise ValueError("snapshot is missing or too large")
    if not isinstance(bbox, list) or not isinstance(frame_size, list):
        raise ValueError("event has no usable evidence box")
    if len(bbox) != 4 or len(frame_size) != 2:
        raise ValueError("event has no usable evidence box")
    fw, fh = frame_size
    if (not all(isinstance(value, int | float) and not isinstance(value, bool)
                and math.isfinite(value) for value in [*bbox, fw, fh])
            or fw <= 0 or fh <= 0):
        raise ValueError("invalid evidence coordinates")
    try:
        image = cv2.imdecode(np.frombuffer(snapshot, dtype=np.uint8), cv2.IMREAD_COLOR)
    except cv2.error as exc:
        raise ValueError("snapshot could not be decoded") from exc
    if image is None or image.size == 0:
        raise ValueError("snapshot could not be decoded")
    h, w = image.shape[:2]
    x1, y1, x2, y2 = bbox
    if not (0 <= x1 < x2 <= fw and 0 <= y1 < y2 <= fh):
        raise ValueError("evidence box is outside the source frame")
    pad_x, pad_y = (x2 - x1) * 0.25, (y2 - y1) * 0.25
    left = max(0, int((x1 - pad_x) * w / fw))
    top = max(0, int((y1 - pad_y) * h / fh))
    right = min(w, int(np.ceil((x2 + pad_x) * w / fw)))
    bottom = min(h, int(np.ceil((y2 + pad_y) * h / fh)))
    if right <= left or bottom <= top:
        raise ValueError("evidence crop is empty")
    crop = image[top:bottom, left:right]
    scale = min(1.0, 384 / max(crop.shape[:2]))
    if scale < 1:
        crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    for quality in (75, 55, 35):
        ok, encoded = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, quality])
        if ok and len(encoded) <= MAX_CROP_BYTES:
            data = encoded.tobytes()
            return data, hashlib.sha256(data).hexdigest()
    raise ValueError("selected evidence crop exceeds the upload limit")
