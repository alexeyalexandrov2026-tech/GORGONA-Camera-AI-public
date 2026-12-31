"""Shared pytest fixtures.

Conventions for all test modules:
  * Never touch the real ``data/`` tree or the user's config — use ``tmp_path`` fixtures.
  * Never require network, the real camera, or a running server (use TestClient / fakes).
  * Never assert on wall-clock sleeps longer than ~2s; prefer injecting/advancing state.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from gorgona.config.schema import (
    AIConfig,
    AlertsConfig,
    AppConfig,
    CameraConfig,
    EventsConfig,
    MotionConfig,
    StorageConfig,
)
from gorgona.core.clock import monotonic, wall_ms
from gorgona.core.types import BBox, Detection, Frame
from gorgona.storage.db import EventStore
from gorgona.storage.paths import DataPaths

ROOT = Path(__file__).resolve().parents[1]


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip environment-bound tests with an explicit reason (see the markers in pyproject)."""
    import sys

    for item in items:
        if item.get_closest_marker("windows_only") and sys.platform != "win32":
            item.add_marker(pytest.mark.skip(reason="Windows-only"))
        for mark in item.iter_markers("requires_models"):
            missing = [n for n in mark.args if not (ROOT / "models" / n).exists()]
            if missing:
                item.add_marker(pytest.mark.skip(reason=f"models/ lacks {', '.join(missing)}"))


@pytest.fixture
def bgr() -> callable:  # type: ignore[valid-type]
    """Factory: solid-colour BGR image, optionally with a bright rectangle."""

    def _make(w: int = 320, h: int = 180, value: int = 40,
              rect: tuple[int, int, int, int] | None = None, rect_value: int = 220) -> np.ndarray:
        img = np.full((h, w, 3), value, np.uint8)
        if rect is not None:
            x1, y1, x2, y2 = rect
            img[y1:y2, x1:x2] = rect_value
        return img

    return _make


@pytest.fixture
def make_frame(bgr):  # type: ignore[no-untyped-def]
    """Factory: a :class:`Frame` wrapping an image."""
    counter = {"n": 0}

    def _make(image: np.ndarray | None = None, camera_id: str = "cam1") -> Frame:
        counter["n"] += 1
        img = image if image is not None else bgr()
        return Frame(camera_id=camera_id, seq=counter["n"], image=img,
                     monotonic_ts=monotonic(), wall_ms=wall_ms())

    return _make


@pytest.fixture
def make_detection():  # type: ignore[no-untyped-def]
    def _make(label: str = "person", conf: float = 0.9,
              box: tuple[float, float, float, float] = (10, 10, 60, 120)) -> Detection:
        return Detection(label=label, confidence=conf,
                         bbox=BBox(x1=box[0], y1=box[1], x2=box[2], y2=box[3]))

    return _make


@pytest.fixture
def camera_config() -> CameraConfig:
    return CameraConfig(id="cam1", name="Cam One", kind="synthetic", target_fps=10)


@pytest.fixture
def app_config(tmp_path: Path, camera_config: CameraConfig) -> AppConfig:
    cfg = AppConfig(
        cameras=[camera_config],
        ai=AIConfig(enabled=False, max_infer_fps=4),
        motion=MotionConfig(warmup_frames=0, sensitivity="high"),
        events=EventsConfig(confirm_frames=1, cooldown_s=0, pre_event_s=1, post_event_s=1,
                            min_confidence=0.3, offline_seconds=2),
        storage=StorageConfig(data_dir=str(tmp_path / "data"), max_disk_gb=1, min_free_gb=0.001),
        alerts=AlertsConfig(enabled=True),
    )
    cfg.root = tmp_path
    return cfg


@pytest.fixture
def data_paths(tmp_path: Path) -> DataPaths:
    return DataPaths.create(tmp_path, "data")


@pytest.fixture
def store(data_paths: DataPaths) -> EventStore:
    s = EventStore(data_paths.db_path)
    yield s
    s.close()


@pytest.fixture(autouse=True)
def _no_windows_notification_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Starting a dispatcher asks Windows, through PowerShell, whether toasts may show - and
    registers a Start Menu shortcut to ask it. Not in a test: the probe's own tests call it
    directly."""
    from gorgona.alerting.windows import WindowsNotifier

    monkeypatch.setattr(WindowsNotifier, "probe", lambda self: None)
