"""Cheap first-stage motion / change detection (MOG2 background subtraction).

Runs continuously on a downscaled grayscale frame — orders of magnitude cheaper than the neural
detector — and gates it: the detector only runs when motion is present (plus a periodic idle
sweep). Zone/ignore masks suppress vegetation. Returns changed-area fraction and the moving
regions in full-resolution coordinates.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import cv2
import numpy as np

from ..config.schema import MotionConfig
from ..core.types import BBox, BGRImage

_SENS = {  # sensitivity -> (var_threshold, min_area_frac multiplier)
    "low": (40.0, 3.0),
    "medium": (24.0, 1.0),
    "high": (12.0, 0.4),
}


@dataclass(slots=True)
class MotionResult:
    active: bool
    score: float  # changed-area fraction within the allowed mask [0..1]
    regions: list[BBox] = field(default_factory=list)


class MotionDetector:
    def __init__(self, cfg: MotionConfig) -> None:
        self._cfg = cfg
        # `sensitivity` is a preset for the MOG2 variance threshold; an explicitly configured
        # motion.var_threshold overrides the preset (otherwise the setting would be dead config).
        preset_var, area_mul = _SENS[cfg.sensitivity]
        var_thr = cfg.var_threshold if "var_threshold" in cfg.model_fields_set else preset_var
        self._min_area_frac = cfg.min_area_frac * area_mul
        self._bg = cv2.createBackgroundSubtractorMOG2(
            history=cfg.history, varThreshold=var_thr, detectShadows=False
        )
        self._frames = 0
        self._dw = cfg.downscale_width

    def process(self, image: BGRImage, allowed_mask: BGRImage | None = None) -> MotionResult:
        h, w = image.shape[:2]
        scale = self._dw / w
        dh = max(1, int(h * scale))
        small = cv2.resize(image, (self._dw, dh), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        gray = cv2.GaussianBlur(gray, (5, 5), 0)
        fg = self._bg.apply(gray)
        self._frames += 1
        if self._frames <= self._cfg.warmup_frames:
            return MotionResult(active=False, score=0.0)

        _, fg = cv2.threshold(fg, 200, 255, cv2.THRESH_BINARY)  # drop shadow (127) values
        if self._cfg.dilate_iterations:
            fg = cv2.dilate(fg, np.ones((3, 3), np.uint8), iterations=self._cfg.dilate_iterations)

        if allowed_mask is not None:
            small_mask = cv2.resize(allowed_mask, (self._dw, dh), interpolation=cv2.INTER_NEAREST)
            fg = cv2.bitwise_and(fg, small_mask)

        changed = int(np.count_nonzero(fg))
        total = fg.shape[0] * fg.shape[1]
        score = changed / total if total else 0.0

        regions: list[BBox] = []
        if score >= self._min_area_frac:
            contours, _ = cv2.findContours(fg, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            inv = 1.0 / scale
            min_px = self._min_area_frac * total
            for c in contours:
                area = cv2.contourArea(c)
                if area < min_px:
                    continue
                x, y, cw, ch = cv2.boundingRect(c)
                regions.append(BBox(x1=x * inv, y1=y * inv, x2=(x + cw) * inv, y2=(y + ch) * inv))

        return MotionResult(active=score >= self._min_area_frac, score=score, regions=regions)
