"""Zone geometry: turn normalized polygons into pixel masks and answer point/zone queries.

An empty zone list means the whole frame is one implicit ``include`` zone. ``ignore``/``exclude``
regions (e.g. a tree line) are subtracted from the motion-allowed mask so wind-driven vegetation
never triggers work.
"""

from __future__ import annotations

import cv2
import numpy as np
from numpy.typing import NDArray

from ..config.schema import ZoneConfig


class ZoneSet:
    def __init__(self, zones: list[ZoneConfig], width: int, height: int) -> None:
        self.width = width
        self.height = height
        self.zones = zones
        self._allowed = self._build_allowed_mask()

    def _poly_px(self, z: ZoneConfig) -> NDArray[np.int32]:
        pts = [(int(x * self.width), int(y * self.height)) for x, y in z.polygon]
        return np.array(pts, dtype=np.int32)

    def _build_allowed_mask(self) -> NDArray[np.uint8]:
        mask = np.zeros((self.height, self.width), np.uint8)
        includes = [z for z in self.zones if z.kind == "include"]
        if not includes:
            mask[:] = 255  # whole frame
        else:
            for z in includes:
                if z.polygon:
                    cv2.fillPoly(mask, [self._poly_px(z)], (255,))
                else:
                    mask[:] = 255
        for z in self.zones:
            if z.kind in ("exclude", "ignore"):
                if z.polygon:
                    cv2.fillPoly(mask, [self._poly_px(z)], (0,))
                else:
                    mask[:] = 0
        return mask

    @property
    def allowed_mask(self) -> NDArray[np.uint8]:
        return self._allowed

    def zone_for_point(self, x: float, y: float) -> ZoneConfig | None:
        """Return the first include-zone polygon containing the point, else None."""
        for z in self.zones:
            if z.kind != "include":
                continue
            if not z.polygon:
                return z
            if cv2.pointPolygonTest(self._poly_px(z), (float(x), float(y)), False) >= 0:
                return z
        return None

    def is_allowed_point(self, x: float, y: float) -> bool:
        xi = min(self.width - 1, max(0, int(x)))
        yi = min(self.height - 1, max(0, int(y)))
        return bool(self._allowed[yi, xi])
