"""The examiner's record: replaying a rule variant from it must equal replaying the clip itself."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import examiner_cache as ec  # noqa: E402
from examiner import apply_overrides  # noqa: E402
from replay_person_events import replay  # noqa: E402

from gorgona.config.schema import AppConfig, CameraConfig  # noqa: E402
from gorgona.core.types import BBox, Detection  # noqa: E402


class BlobDetector:
    """Finds the white rectangle: weak on the whole frame, clear when looked at closely."""

    def __init__(self, conf: float) -> None:
        self.conf = conf
        self.calls = 0

    def _blob(self, image: np.ndarray) -> BBox | None:
        mask = cv2.inRange(image, (200, 200, 200), (255, 255, 255))
        points = cv2.findNonZero(mask)
        if points is None:
            return None
        x, y, w, h = cv2.boundingRect(points)
        return BBox(float(x), float(y), float(x + w), float(y + h))

    def detect(self, image: np.ndarray) -> list[Detection]:
        self.calls += 1
        box = self._blob(image)
        return [Detection("person", self.conf, box, 0)] if box else []

    def detect_batch(self, images: list[np.ndarray]) -> list[list[Detection]]:
        out = []
        for image in images:
            box = self._blob(image)
            out.append([Detection("person", 0.8, box, 0)] if box else [])
        return out


def _clip(path: Path, frames: int = 48) -> Path:
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 8.0, (320, 180))
    for i in range(frames):
        image = np.full((180, 320, 3), 40, np.uint8)
        x = 20 + i * 4  # a figure walking right
        cv2.rectangle(image, (x, 60), (x + 18, 130), (255, 255, 255), -1)
        writer.write(image)
    writer.release()
    return path


@pytest.fixture
def app() -> AppConfig:
    config = AppConfig(cameras=[CameraConfig(id="cam1", name="Cam", kind="synthetic")])
    # As at the house: weak people are considered at all (then the trust layer judges them).
    config.events = config.events.model_copy(update={"person_min_confidence": 0.3,
                                                     "person_confirm_frames": 2})
    return config


@pytest.mark.parametrize("conf", [0.4, 0.8])  # weak (needs motion and a closer look) and strong
def test_the_record_replays_exactly_like_the_clip(tmp_path: Path, app: AppConfig,
                                                  conf: float) -> None:
    clip = _clip(tmp_path / "walk.mp4")
    cam = app.cameras[0]
    direct = replay(clip, cam, app, BlobDetector(conf))
    detector = BlobDetector(conf)
    model = tmp_path / "model.onnx"
    model.write_bytes(b"stand-in")
    want = ec.fingerprint(app, model)
    rec = ec.record(clip, app, detector, want)
    stored = ec.cache_path(tmp_path, "event-1")
    ec.save(stored, rec)
    loaded = ec.load(stored, want)
    assert loaded is not None
    again, _ = ec.replay_record(loaded, clip, cam, app, detector)
    assert direct["old"] and direct["new"], "the walking figure is a person under both rules"
    assert again == direct
    calls = detector.calls
    ec.replay_record(loaded, clip, cam, app, detector)
    assert detector.calls == calls, "a second replay needs no detector at all"


def test_a_record_made_under_other_settings_is_not_used(tmp_path: Path, app: AppConfig) -> None:
    model = tmp_path / "model.onnx"
    model.write_bytes(b"stand-in")
    want = ec.fingerprint(app, model)
    stored = ec.cache_path(tmp_path, "event-1")
    ec.save(stored, {"fingerprint": want, "frames": []})
    other = app.model_copy(update={"ai": app.ai.model_copy(update={"conf_threshold": 0.9})})
    assert ec.load(stored, ec.fingerprint(other, model)) is None
    assert ec.load(stored, want) is not None


def test_a_variant_is_validated_and_recorded(app: AppConfig) -> None:
    applied = apply_overrides(app, ["events.person_strong_confidence=0.6"])
    assert applied == {"events.person_strong_confidence": 0.6}
    assert app.events.person_strong_confidence == 0.6
    for bad in ("events.no_such_setting=1", "nosection.x=1", "events.person_strong_confidence",
                "events.person_strong_confidence=7"):
        with pytest.raises((SystemExit, ValueError)):
            apply_overrides(app, [bad])


def _unused(*_: Any) -> None:  # keeps the Any import meaningful for type checkers
    return None
