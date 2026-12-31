"""Scene-health analysis: black frame, frozen stream, obstruction, and camera-move detection.

Operates on a small grayscale image (cheap) and is stateful per camera. Uses temporal persistence
(seconds, not single frames) so transient noise never trips a health event. These signals feed the
event engine and the health registry.

In the week to 24 September these signals said "camera moved" 74 times and "camera obstructed"
(critical) 26 times, and no camera had moved. 26 of 31 obstructions and 48 of 97 moves came within
90 s of the camera reconnecting: the first frames after a reconnect are grey and smeared, and the
reference picture was the one from before. So the analyzer now starts over after a reconnect or a
stall and settles for a few seconds; a shift counts only when phase correlation is sure of it
(``MOVE_MIN_RESPONSE``: on 300 stored before/after pairs a response gate of 0.1 left no false move
and still caught 288 of 300 simulated knocks); and a steady view refreshes the reference, so slow
changes of light do not pile up into a "move".

From 20 to 25 September all 25 "black frames" came from the driveway after dark, where a motion
light lights the yard: when it goes off the picture is dark for one to three seconds, until the
camera turns to infrared, and 1.5 s was not long enough to tell. A camera that is covered, broken
or blind stays dark, so darkness counts after ``BLACK_PERSIST_S``, and a dark frame is never taken
for an obstruction.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import cast

import cv2
import numpy as np
from numpy.typing import NDArray

from ..config.schema import EventsConfig
from ..core.clock import monotonic
from ..core.types import BGRImage

SETTLE_S = 5.0  # after a (re)connect or a stall, frames are not judged for this long
STALL_S = 2.0  # a gap in frames this long counts as a stall
MOVE_MIN_RESPONSE = 0.1  # phase-correlation peak below which a "shift" is noise, not a move
MOVE_PERSIST_S = 5.0  # a real knock stays; a gust or a car's headlights do not
BLACK_PERSIST_S = 5.0  # a light going off darkens the view 1-3 s, until infrared takes over
REF_REFRESH_S = 60.0  # a steady view becomes the new reference this often


@dataclass(slots=True)
class SceneSignals:
    luma: float
    is_black: bool
    is_frozen: bool
    obstruction_frac: float
    is_obstructed: bool
    camera_moved: bool
    shift_px: float


class SceneAnalyzer:
    def __init__(self, cfg: EventsConfig, small_width: int = 240) -> None:
        self._cfg = cfg
        self._w = small_width
        self._prev_frame: BGRImage | None = None
        self._ref: NDArray[np.float32] | None = None  # reference for camera-move
        self._ref_at = 0.0
        self._edge_baseline: float | None = None
        self._black_since: float | None = None
        self._frozen_since: float | None = None
        self._obstruct_since: float | None = None
        self._move_since: float | None = None
        self._settle_until = 0.0
        self._last_update: float | None = None

    def reset(self) -> None:
        """Start over: the stream was reconnected, so nothing seen before it is a reference."""
        self._prev_frame = None
        self._ref = None
        self._edge_baseline = None
        self._black_since = self._frozen_since = self._obstruct_since = self._move_since = None
        self._settle_until = monotonic() + SETTLE_S

    def _small_gray(self, image: BGRImage) -> NDArray[np.uint8]:
        h, w = image.shape[:2]
        sh = max(1, int(h * self._w / w))
        g = cv2.cvtColor(
            cv2.resize(image, (self._w, sh), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY
        )
        return cast(NDArray[np.uint8], g)

    def update(self, image: BGRImage) -> SceneSignals:
        now = monotonic()
        if self._last_update is not None and now - self._last_update >= STALL_S:
            self.reset()  # frames stopped and came back: the decoder has started over too
        self._last_update = now
        settling = now < self._settle_until
        g = self._small_gray(image).astype(np.float32)
        luma = float(g.mean())

        # --- black frame: dark for longer than a light switching over takes ---
        dark = luma < self._cfg.black_frame_luma
        is_black = self._persist(dark and not settling, "_black_since", now, BLACK_PERSIST_S)

        # --- frozen: exactly repeated decoded frames, not a merely quiet scene ---
        frozen = False
        if self._prev_frame is not None:
            frozen = self._persist(
                np.array_equal(image, self._prev_frame) and not settling,
                "_frozen_since",
                now,
                self._cfg.freeze_seconds,
            )
        self._prev_frame = image.copy()

        # --- obstruction: collapse of edge energy vs running baseline ---
        edges = float(cv2.Laplacian(g, cv2.CV_32F).var())
        if settling:
            self._edge_baseline = None  # learnt afresh from the first settled frame
        elif self._edge_baseline is None:
            self._edge_baseline = edges
        obstruction_frac = 0.0
        if self._edge_baseline is not None and self._edge_baseline > 1e-3:
            obstruction_frac = max(0.0, 1.0 - edges / self._edge_baseline)
        is_obstructed = self._persist(
            obstruction_frac >= self._cfg.obstruction_frac and not dark and not settling,
            "_obstruct_since",
            now,
            self._cfg.obstruction_persist_s,
        )
        # slowly adapt the baseline in healthy conditions
        if not is_obstructed and not dark and self._edge_baseline is not None:
            self._edge_baseline = 0.98 * self._edge_baseline + 0.02 * edges

        # --- camera move: phase correlation shift vs reference ---
        shift, response = 0.0, 0.0
        if settling:
            self._ref = None  # the first settled frame becomes the reference
        elif self._ref is not None and self._ref.shape == g.shape:
            (dx, dy), response = cv2.phaseCorrelate(self._ref, g)
            shift = float((dx * dx + dy * dy) ** 0.5)
        else:
            self._ref, self._ref_at = g.copy(), now
        suspect = shift > (self._w * 0.06) and response >= MOVE_MIN_RESPONSE
        moved = self._persist(suspect, "_move_since", now, MOVE_PERSIST_S)
        if moved:
            self._ref, self._ref_at = g.copy(), now  # accept the new viewpoint after the move
        elif not suspect and shift < 2.0 and now - self._ref_at >= REF_REFRESH_S:
            self._ref, self._ref_at = g.copy(), now  # the light drifts; a steady view is normal

        return SceneSignals(
            luma=luma,
            is_black=is_black,
            is_frozen=frozen,
            obstruction_frac=obstruction_frac,
            is_obstructed=is_obstructed,
            camera_moved=moved,
            shift_px=shift,
        )

    def _persist(self, condition: bool, attr: str, now: float, seconds: float) -> bool:
        since: float | None = getattr(self, attr)
        if condition:
            if since is None:
                setattr(self, attr, now)
                since = now
            return (now - since) >= seconds
        setattr(self, attr, None)
        return False
