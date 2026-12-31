"""The object detector and the choice of graphics card it runs on.

The detector is tested against the real YOLOv8n model and the canonical bus photograph, on the
processor: a stronger check than any mock, and under two seconds. The graphics-card choice is
pure logic once the list of adapters is given, so it is tested with made-up adapters.
"""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
import pytest

from gorgona.ai import detector as detector_mod
from gorgona.ai import windows_gpu
from gorgona.ai.detector import YoloOnnxDetector, _resolve_providers
from gorgona.ai.windows_gpu import Adapter, preferred_adapter
from gorgona.core.errors import ModelLoadError

ROOT = Path(__file__).resolve().parents[1]
MODEL = ROOT / "models" / "yolov8n.onnx"
BUS = ROOT / "tests" / "assets" / "bus.jpg"


# -- which execution providers are asked for --------------------------------------------------
@pytest.mark.parametrize(("requested", "available", "expected"), [
    (["directml", "cpu"], ["DmlExecutionProvider", "CPUExecutionProvider"],
     ["DmlExecutionProvider", "CPUExecutionProvider"]),
    (["directml", "cpu"], ["CPUExecutionProvider"], ["CPUExecutionProvider"]),
    (["cuda"], ["CPUExecutionProvider"], ["CPUExecutionProvider"]),
    (["dml", "directml", "gpu"], ["DmlExecutionProvider", "CPUExecutionProvider"],
     ["DmlExecutionProvider", "CPUExecutionProvider"]),
    (["DirectML", "warp-drive"], ["DmlExecutionProvider", "CPUExecutionProvider"],
     ["DmlExecutionProvider", "CPUExecutionProvider"]),
])
def test_providers_asked_for_exist_and_the_processor_is_always_last(
    monkeypatch: pytest.MonkeyPatch, requested: list[str], available: list[str],
    expected: list[str],
) -> None:
    monkeypatch.setattr(detector_mod.ort, "get_available_providers", lambda: available)
    assert _resolve_providers(requested) == expected


def test_a_missing_model_is_reported_as_such(tmp_path: Path) -> None:
    with pytest.raises(ModelLoadError, match="model not found"):
        YoloOnnxDetector(tmp_path / "nope.onnx", providers=["cpu"])


# -- geometry, without loading a model ---------------------------------------------------------
def bare(size: int = 640) -> YoloOnnxDetector:
    instance = YoloOnnxDetector.__new__(YoloOnnxDetector)
    instance._sz = size
    return instance


def test_letterboxing_keeps_the_aspect_and_pads_with_grey() -> None:
    image = np.full((720, 1280, 3), 200, np.uint8)
    canvas, scale, dx, dy = bare()._letterbox(image)
    assert canvas.shape == (640, 640, 3)
    assert (scale, dx, dy) == (0.5, 0, 140)
    assert (canvas[:140] == 114).all() and (canvas[500:] == 114).all()
    assert (canvas[140:500] == 200).all()


@pytest.mark.parametrize(("provider", "adapter", "device"), [
    ("DmlExecutionProvider", "NVIDIA GeForce RTX 3050", "GPU (DirectML: NVIDIA GeForce RTX 3050)"),
    ("DmlExecutionProvider", "", "GPU (DirectML)"),
    ("CUDAExecutionProvider", "", "GPU (CUDA)"),
    ("CPUExecutionProvider", "", "CPU"),
])
def test_the_device_is_named_for_the_dashboard(provider: str, adapter: str, device: str) -> None:
    instance = bare()
    instance._provider, instance._adapter_name = provider, adapter
    assert instance.device == device


# -- the real model --------------------------------------------------------------------------
@pytest.fixture(scope="module")
def yolo() -> YoloOnnxDetector:
    if not MODEL.exists():
        pytest.skip("model not present")
    return YoloOnnxDetector(MODEL, providers=["cpu"])


def test_the_bus_photograph_shows_a_bus_and_people(yolo: YoloOnnxDetector) -> None:
    image = cv2.imread(str(BUS))
    assert image is not None
    found = yolo.detect(image)
    labels = {d.label for d in found}
    assert {"bus", "person"} <= labels
    height, width = image.shape[:2]
    for detection in found:
        box = detection.bbox
        assert 0 <= box.x1 < box.x2 <= width and 0 <= box.y1 < box.y2 <= height
        assert detection.confidence >= 0.35
        assert 0 <= detection.class_id < 80


def test_an_empty_frame_shows_nothing(yolo: YoloOnnxDetector) -> None:
    assert yolo.detect(np.zeros((360, 640, 3), np.uint8)) == []


def test_the_processor_is_used_when_asked(yolo: YoloOnnxDetector) -> None:
    assert yolo.provider == "CPUExecutionProvider"
    assert yolo.device == "CPU"
    assert yolo.warmup_ms > 0


def test_several_images_give_the_same_answers_as_one_at_a_time(yolo: YoloOnnxDetector) -> None:
    bus = cv2.imread(str(BUS))
    empty = np.zeros((360, 640, 3), np.uint8)
    one_by_one = [yolo.detect(bus), yolo.detect(empty)]
    assert yolo.batch == 1
    assert yolo.detect_batch([bus, empty]) == one_by_one


def test_a_batched_model_is_padded_and_the_padding_ignored() -> None:
    """A model exported for five frames always gets five; two real ones get two answers."""

    class Session:
        def __init__(self) -> None:
            self.shapes: list[tuple[int, ...]] = []

        def run(self, _outputs: object, feed: dict[str, np.ndarray]) -> list[np.ndarray]:
            blob = feed["images"]
            self.shapes.append(blob.shape)
            out = np.zeros((blob.shape[0], 84, 8400), np.float32)
            out[:, :4, 0] = [320, 320, 100, 200]  # one box in the middle of every frame...
            out[:, 4, 0] = [0.9 if blob[i].any() else 0.0 for i in range(blob.shape[0])]
            return [out]  # ...a person wherever the frame is not empty padding

    instance = bare()
    instance.batch, instance._conf, instance._iou = 5, 0.35, 0.45
    instance._input_name, instance._sess = "images", Session()
    frames = [np.full((360, 640, 3), 90, np.uint8)] * 2
    found = instance.detect_batch(frames)
    assert instance._sess.shapes == [(5, 3, 640, 640)]
    assert [len(f) for f in found] == [1, 1] and found[0][0].label == "person"


# -- which graphics card -----------------------------------------------------------------------
def test_the_largest_card_is_preferred_and_nvidia_breaks_a_tie(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cards = [Adapter(0, "Intel UHD", 0x8086, 128 << 20),
             Adapter(1, "NVIDIA RTX 3050", 0x10DE, 4 << 30),
             Adapter(2, "AMD Radeon", 0x1002, 4 << 30)]
    monkeypatch.setattr(windows_gpu, "adapters", lambda: cards)
    assert preferred_adapter() == cards[1]


def test_no_card_means_no_preference(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows_gpu, "adapters", lambda: [])
    assert preferred_adapter() is None


def test_other_systems_list_no_cards(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows_gpu.sys, "platform", "linux")
    assert windows_gpu.adapters() == []


@pytest.mark.windows_only
def test_the_real_card_list_is_well_formed() -> None:
    try:
        found = windows_gpu.adapters()
    except OSError as exc:  # no DXGI in this session (a service desktop, say)
        pytest.skip(str(exc))
    for card in found:
        assert isinstance(card.name, str) and card.name
        assert card.index >= 0 and card.vram >= 0
