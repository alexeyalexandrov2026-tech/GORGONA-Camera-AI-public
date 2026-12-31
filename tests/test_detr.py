"""Export contract tests; synthetic tensors do not validate real model accuracy."""

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from gorgona.ai import detr


class ExportSession:
    def __init__(self, outputs: dict[str, np.ndarray]) -> None:
        self.outputs = outputs
        self.feed: dict[str, np.ndarray] = {}

    def get_inputs(self):
        inputs = [SimpleNamespace(name="images", shape=[1, 3, 640, 640])]
        if "boxes" in self.outputs:
            inputs.append(SimpleNamespace(name="orig_target_sizes", shape=[1, 2]))
        return inputs

    def get_outputs(self):
        return [SimpleNamespace(name=name) for name in self.outputs]

    def get_providers(self):
        return ["CPUExecutionProvider"]

    def run(self, names, feed):
        self.feed = feed
        return list(self.outputs.values())


def adapter(monkeypatch, tmp_path, outputs, **kwargs):
    session = ExportSession(outputs)
    monkeypatch.setattr(detr.ort, "InferenceSession", lambda *a, **kw: session)
    path = tmp_path / "fixture.onnx"
    path.touch()
    return detr.load_detector(path, providers=["cpu"], **kwargs), session


def test_deployed_dfine_rtv4_class_zero_is_person(monkeypatch, tmp_path):
    detector, session = adapter(monkeypatch, tmp_path, {
        "scores": np.array([[0.9, 0.8, 0.7]], np.float32),
        "labels": np.array([[0, 2, 79]], np.int64),
        "boxes": np.array([[[10, 20, 100, 200]] * 3], np.float32),
    })
    image = np.full((360, 640, 3), [10, 20, 30], np.uint8)
    found = detector.detect(image)
    assert [(d.label, d.class_id) for d in found] == [
        ("person", 0), ("car", 2), ("toothbrush", 79)]
    assert found[0].bbox.to_list() == [10, 20, 100, 200]
    np.testing.assert_array_equal(session.feed["orig_target_sizes"], [[640, 360]])
    assert session.feed["orig_target_sizes"].dtype == np.int64
    np.testing.assert_allclose(session.feed["images"][0, :, 0, 0],
                               np.array([30, 20, 10]) / 255, rtol=1e-6)


def test_rfdetr_category_mapping_normalization_and_multilabel(monkeypatch, tmp_path):
    logits = np.full((1, 2, 91), -1000, np.float32)
    logits[0, 0, 1] = 2  # person must survive even when car has a higher score
    logits[0, 0, 3] = 3
    detector, session = adapter(monkeypatch, tmp_path, {
        "dets": np.array([[[0.5, 0.5, 0.5, 0.5]] * 2], np.float32),
        "labels": logits,
    })
    with np.errstate(over="raise"):
        found = detector.detect(np.full((360, 640, 3), [10, 20, 30], np.uint8))
    assert [(d.label, d.class_id) for d in found] == [("car", 2), ("person", 0)]
    assert found[1].confidence == pytest.approx(0.880797, abs=1e-6)
    assert found[1].bbox.to_list() == [160, 90, 480, 270]
    expected = (np.array([30, 20, 10]) / 255 - detr._MEAN) / detr._STD
    np.testing.assert_allclose(session.feed["images"][0, :, 0, 0], expected, rtol=1e-6)


def test_bad_boxes_and_nonfinite_scores_never_become_detections(monkeypatch, tmp_path):
    detector, _ = adapter(monkeypatch, tmp_path, {
        "labels": np.array([[0] * 5]),
        "boxes": np.array([[[0, 0, 20, 20], [700, 0, 800, 20],
                            [0, 0, np.nan, 20], [20, 0, 10, 20], [-10, -10, 650, 400]]]),
        "scores": np.array([[np.nan, 0.9, 0.9, 0.9, 0.9]]),
    })
    found = detector.detect(np.zeros((360, 640, 3), np.uint8))
    assert len(found) == 1
    assert found[0].bbox.to_list() == [0, 0, 640, 360]


def test_person_threshold_is_separate(monkeypatch, tmp_path):
    detector, _ = adapter(monkeypatch, tmp_path, {
        "labels": np.array([[0, 2]]),
        "boxes": np.array([[[0, 0, 20, 20]] * 2]),
        "scores": np.array([[0.6, 0.6]]),
    }, conf=0.5, person_conf=0.7)
    assert [d.label for d in detector.detect(np.zeros((360, 640, 3), np.uint8))] == ["car"]


def test_rfdetr_resize_preserves_fractional_pixel_values(monkeypatch, tmp_path):
    detector, session = adapter(monkeypatch, tmp_path, {
        "dets": np.array([[[0.5, 0.5, 1, 1]]], np.float32),
        "labels": np.full((1, 1, 91), -10, np.float32),
    })
    detector._side = 3
    image = np.repeat(np.array([[0, 1], [2, 3]], np.uint8)[:, :, None], 3, axis=2)
    detector.detect(image)
    # The centre averages the four pixels to 1.5, before ImageNet normalization.
    expected = (1.5 / 255 - detr._MEAN) / detr._STD
    np.testing.assert_allclose(session.feed["images"][0, :, 1, 1], expected, rtol=1e-6)


def test_rfdetr_keeps_only_top_300_pairs(monkeypatch, tmp_path):
    logits = np.full((1, 301, 91), -10, np.float32)
    logits[0, :, 1] = np.linspace(1, 5, 301)
    detector, _ = adapter(monkeypatch, tmp_path, {
        "dets": np.tile(np.array([0.5, 0.5, 1, 1], np.float32), (1, 301, 1)),
        "labels": logits,
    })
    found = detector.detect(np.zeros((360, 640, 3), np.uint8))
    assert len(found) == 300
    assert all(d.label == "person" for d in found)
    assert found[0].confidence >= found[-1].confidence > 1 / (1 + np.exp(-1))


def test_yolo_still_routes_to_existing_adapter(monkeypatch, tmp_path):
    session = ExportSession({"output0": np.empty((1, 84, 8400))})
    monkeypatch.setattr(detr.ort, "InferenceSession", lambda *a, **kw: session)
    path = tmp_path / "yolo.onnx"
    path.touch()
    calls = []
    sentinel = object()

    def yolo(model: Path, **kwargs):
        calls.append((model, kwargs))
        return sentinel

    monkeypatch.setattr(detr, "YoloOnnxDetector", yolo)
    assert detr.load_detector(path, providers=["cpu"], conf=0.6, iou=0.4) is sentinel
    assert calls[0][1]["providers"] == ["cpu"]
    assert calls[0][1]["conf"] == 0.6 and calls[0][1]["iou"] == 0.4
