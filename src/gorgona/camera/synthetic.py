"""Procedurally-generated camera for deterministic, offline validation.

Renders an outdoor scene with the exact nuisances the detector must *ignore* (wind-driven
vegetation noise, a per-second timestamp overlay, sensor grain, gradual light drift, optional IR
night mode) plus scripted *real* events (a person and a vehicle sprite crossing the frame). When
real sprite PNGs are supplied it composites them so the production ONNX detector genuinely fires;
otherwise it draws silhouettes for motion/plumbing tests.

This is the backbone of the test suite and lets every gate except the live-camera ones pass
without hardware.
"""

from __future__ import annotations

import math
import random
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import cv2
import numpy as np

from ..core.clock import monotonic, wall_ms
from ..core.types import BGRImage, Frame
from ..obs.logging import get_logger
from .base import CameraSource, SourceInfo

log = get_logger("STREAM", "gorgona.camera.synthetic")


@dataclass(slots=True)
class Sprite:
    image: BGRImage  # HxWx3 or HxWx4 (with alpha)
    label: str
    period_s: float  # how often it crosses
    duration_s: float  # crossing duration
    y_frac: float  # vertical band centre
    scale: float = 1.0
    phase_s: float = 0.0


@dataclass(slots=True)
class SyntheticScene:
    width: int = 960
    height: int = 540
    fps: float = 12.0
    night_mode: bool = False
    vegetation: bool = True
    seed: int = 1234
    sprites: list[Sprite] = field(default_factory=list)


class SyntheticSource(CameraSource):
    def __init__(
        self,
        camera_id: str,
        scene: SyntheticScene | None = None,
        sprites_dir: Path | None = None,
        target_fps: float | None = None,
    ) -> None:
        super().__init__(camera_id)
        self._scene = scene or SyntheticScene()
        if target_fps:
            self._scene.fps = target_fps
        self._rng = random.Random(self._scene.seed)
        self._np_rng = np.random.default_rng(self._scene.seed)
        self._seq = 0
        self._t0 = monotonic()
        self._next = 0.0
        self._closed = threading.Event()
        self._bg = self._build_background()
        self._missing = ["person", "car"]
        if sprites_dir is not None:
            self._load_sprites(sprites_dir)

    # -- scene construction -------------------------------------------------------------
    def _build_background(self) -> BGRImage:
        w, h = self._scene.width, self._scene.height
        bg = np.zeros((h, w, 3), np.uint8)
        # sky / far wall gradient (top) and ground (bottom)
        horizon = int(h * 0.45)
        for y in range(h):
            if y < horizon:
                shade = 70 + int(30 * (y / max(1, horizon)))
                bg[y, :] = (shade + 20, shade + 10, shade)  # bluish
            else:
                g = 55 + int(25 * ((y - horizon) / max(1, h - horizon)))
                bg[y, :] = (g - 15, g, g - 10)  # greenish-grey ground
        # a "structure" (building/fence) — a static solid object for baseline tests
        cv2.rectangle(
            bg, (int(w * 0.05), int(h * 0.30)), (int(w * 0.28), horizon), (60, 62, 68), -1
        )
        cv2.rectangle(
            bg, (int(w * 0.70), int(h * 0.34)), (int(w * 0.95), horizon), (58, 60, 66), -1
        )
        # fence posts along the mid-line
        for i in range(10):
            x = int(w * (0.30 + i * 0.045))
            cv2.line(bg, (x, horizon - 6), (x, horizon + 30), (90, 92, 96), 2)
        return bg

    def _load_sprites(self, sprites_dir: Path) -> None:
        specs = [
            ("person.png", "person", 30.0, 6.0, 0.72, 0.9),
            ("car.png", "car", 75.0, 5.0, 0.62, 1.0),
        ]
        for fname, label, period, dur, yfrac, scale in specs:
            p = sprites_dir / fname
            img = cv2.imread(str(p), cv2.IMREAD_UNCHANGED) if p.exists() else None
            if img is None:
                # Without the sprite the scripted event never appears and the detector has
                # nothing real to fire on: say so instead of producing an empty demo silently.
                log.warning("synthetic: sprite %s missing or unreadable in %s; no %s will cross "
                            "the frame", fname, sprites_dir, label)
                continue
            self._missing.remove(label)
            self._scene.sprites.append(
                Sprite(
                    image=cast(BGRImage, img),
                    label=label,
                    period_s=period,
                    duration_s=dur,
                    y_frac=yfrac,
                    scale=scale,
                    phase_s=self._rng.uniform(0, period),
                )
            )
            log.info("synthetic: loaded sprite %s (%s)", fname, label)

    # -- rendering ----------------------------------------------------------------------
    def _render(self, t: float) -> BGRImage:
        frame = self._bg.copy()
        w, h = self._scene.width, self._scene.height

        if self._scene.vegetation:
            # A vegetation band (e.g. trees on the right) that jitters with the wind — the classic
            # false-positive source the detector must ignore.
            bx0, by0, bx1, by1 = int(w * 0.30), int(h * 0.12), int(w * 0.68), int(h * 0.44)
            sway = int(4 * math.sin(t * 1.7) + 3 * math.sin(t * 4.3))
            noise = self._np_rng.integers(-18, 18, (by1 - by0, bx1 - bx0, 3), dtype=np.int16)
            region = frame[by0:by1, bx0 + sway : bx1 + sway]
            if region.shape[:2] == noise.shape[:2]:
                base = np.full_like(region, (40, 85, 45))
                frame[by0:by1, bx0 + sway : bx1 + sway] = np.clip(base + noise, 0, 255).astype(
                    np.uint8
                )

        # gradual light drift (day/cloud) — small global brightness change over minutes
        drift = 1.0 + 0.05 * math.sin(t / 30.0)
        frame = np.clip(frame.astype(np.float32) * drift, 0, 255).astype(np.uint8)

        # scripted sprites
        for sp in self._scene.sprites:
            local = (t + sp.phase_s) % sp.period_s
            if local <= sp.duration_s:
                prog = local / sp.duration_s
                self._composite_sprite(frame, sp, prog)

        # sensor grain (mild) — must not trigger motion on its own
        grain = self._np_rng.integers(-6, 6, (h, w, 1), dtype=np.int16)
        frame = np.clip(frame.astype(np.int16) + grain, 0, 255).astype(np.uint8)

        if self._scene.night_mode:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            frame = cast(BGRImage, cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR))
            frame = np.clip(frame.astype(np.float32) * 0.7, 0, 255).astype(np.uint8)

        # timestamp overlay (changes every second) — a change region to be ignored
        ts = f"CAM {self.camera_id}  {wall_ms() // 1000}"
        cv2.putText(
            frame, ts, (8, h - 10), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (230, 230, 230), 1, cv2.LINE_AA
        )
        return frame

    def _composite_sprite(self, frame: BGRImage, sp: Sprite, prog: float) -> None:
        w, h = self._scene.width, self._scene.height
        img = sp.image
        sh, sw = img.shape[:2]
        target_h = int(h * 0.30 * sp.scale)
        target_w = max(1, int(sw * (target_h / sh)))
        resized = cv2.resize(img, (target_w, target_h))
        cx = int(-target_w + prog * (w + target_w * 2))
        cy = int(h * sp.y_frac) - target_h
        x0, y0 = cx, cy
        x1, y1 = x0 + target_w, y0 + target_h
        fx0, fy0 = max(0, x0), max(0, y0)
        fx1, fy1 = min(w, x1), min(h, y1)
        if fx1 <= fx0 or fy1 <= fy0:
            return
        sub = resized[fy0 - y0 : fy1 - y0, fx0 - x0 : fx1 - x0]
        if sub.shape[2] == 4:
            alpha = (sub[:, :, 3:4].astype(np.float32)) / 255.0
            rgb = sub[:, :, :3].astype(np.float32)
            dst = frame[fy0:fy1, fx0:fx1].astype(np.float32)
            frame[fy0:fy1, fx0:fx1] = (alpha * rgb + (1 - alpha) * dst).astype(np.uint8)
        else:
            frame[fy0:fy1, fx0:fx1] = sub[:, :, :3]

    # -- CameraSource -------------------------------------------------------------------
    def open(self) -> None:
        self._t0 = monotonic()
        self._next = monotonic()

    def read(self) -> Frame | None:
        if self._closed.is_set():
            return None
        period = 1.0 / self._scene.fps
        wait = self._next - monotonic()
        if wait > 0 and self._closed.wait(timeout=wait):
            return None
        self._next += period
        now = monotonic()
        if self._next < now - 1.0:  # fell behind (e.g. debugger) — resync
            self._next = now
        img = self._render(now - self._t0)
        self._seq += 1
        return Frame(
            camera_id=self.camera_id,
            seq=self._seq,
            image=img,
            monotonic_ts=now,
            wall_ms=wall_ms(),
            is_keyframe=(self._seq % 30 == 1),
        )

    def close(self) -> None:
        self._closed.set()

    @property
    def info(self) -> SourceInfo:
        return SourceInfo(
            transport="synthetic",
            codec="raw",
            decoder="procedural",
            width=self._scene.width,
            height=self._scene.height,
            extra={"night_mode": self._scene.night_mode, "missing_sprites": self._missing.copy()},
        )
