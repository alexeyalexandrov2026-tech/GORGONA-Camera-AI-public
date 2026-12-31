"""The measuring tools themselves: percentiles, immutable dataset versions, the quick set."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def module(name: str, path: Path):  # type: ignore[no-untyped-def]
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    loaded = importlib.util.module_from_spec(spec)
    sys.modules[name] = loaded
    spec.loader.exec_module(loaded)
    return loaded


datasets = module("gorgona_datasets", ROOT / "scripts" / "datasets.py")


def item(tile: int, camera: str, label: str, night: bool) -> dict[str, object]:
    return {"tile": tile, "event_id": f"e{tile}", "camera_id": camera, "night": night,
            "type": "person_detected", "label": label, "clip": f"blobs/{tile:064d}.mp4",
            "clip_sha256": f"{tile:064d}", "clip_bytes": 1}


def source(tmp_path: Path, items: list[dict[str, object]]) -> Path:
    target = tmp_path / "data" / "datasets" / "regression@v1"
    target.mkdir(parents=True)
    (target / "manifest.json").write_text(json.dumps(
        {"items": items, "items_sha256": datasets.canonical_hash(items)}), encoding="utf-8")
    return tmp_path


def test_the_quick_set_covers_every_camera_day_and_night_and_is_immutable(tmp_path: Path) -> None:
    items = [item(n, cam, lab, night) for n, (cam, lab, night) in enumerate(
        [(c, lab, nt) for c in ("garden", "driveway") for lab in ("P", "N")
         for nt in (False, True) for _ in range(4)])]
    root = source(tmp_path, items)
    assert datasets.quick(root, "v1", "regression@v1") == 0
    manifest = json.loads((root / "data" / "datasets" / "quick@v1" / "manifest.json")
                          .read_text(encoding="utf-8"))
    cells = {(i["camera_id"], i["label"], i["night"]) for i in manifest["items"]}
    assert len(cells) == 8 and len(manifest["items"]) == 8 * datasets.QUICK_PER_CELL
    assert manifest["items_sha256"] == datasets.canonical_hash(manifest["items"])
    assert datasets.quick(root, "v1", "regression@v1") == 2, "a version is never rewritten"


def test_verify_finds_a_changed_clip(tmp_path: Path) -> None:
    blob = tmp_path / "data" / "datasets" / "blobs" / "a.mp4"
    blob.parent.mkdir(parents=True)
    blob.write_bytes(b"clip")
    items = [dict(item(1, "garden", "N", True), clip="blobs/a.mp4",
                  clip_sha256=datasets.sha256_file(blob))]
    target = tmp_path / "data" / "datasets" / "hard-negatives@v1"
    target.mkdir(parents=True)
    (target / "manifest.json").write_text(json.dumps(
        {"items": items, "items_sha256": datasets.canonical_hash(items)}), encoding="utf-8")
    assert datasets.verify(tmp_path, "hard-negatives@v1") == 0
    blob.write_bytes(b"edit")
    assert datasets.verify(tmp_path, "hard-negatives@v1") == 1


def test_cached_metrics_refuse_stale_evidence_and_unknown_cameras(tmp_path):
    from gorgona.config.schema import AppConfig, CameraConfig

    bench = module("gorgona_bench", ROOT / "scripts" / "bench" / "run.py")
    model = tmp_path / "fixture"
    model.write_bytes(b"model")
    app = AppConfig(cameras=[CameraConfig(id="lab", name="Lab", kind="synthetic")])
    sample = item(1, "lab", "P", True)
    path = tmp_path / "data" / "datasets" / str(sample["clip"])
    path.parent.mkdir(parents=True)
    cache = tmp_path / "cache"
    bench.save(cache / "e1.json.gz", {"fingerprint": bench.fingerprint(app, model),
                                      "size": [2, 2], "fps": 1, "frames": [{"m": []}]})
    with pytest.raises(ValueError, match="missing clip"):
        bench.event_metrics([sample], tmp_path, app, None, model, cache)
    path.write_bytes(b"x")
    with pytest.raises(ValueError, match="clip hash"):
        bench.event_metrics([sample], tmp_path, app, None, model, cache)
    with pytest.raises(ValueError, match="unknown camera"):
        bench.event_metrics([dict(sample, camera_id="other")], tmp_path, app, None, model, cache)


@pytest.mark.parametrize(("q", "expected"), [(0.5, 3.0), (0.95, 4.8), (0.0, 1.0)])
def test_percentiles_interpolate(q: float, expected: float) -> None:
    bench = module("gorgona_bench", ROOT / "scripts" / "bench" / "run.py")
    assert bench.percentile([5.0, 1.0, 3.0, 2.0, 4.0], q) == pytest.approx(expected)


def test_full_benchmark_passes_runtime_configuration_to_shared_loader(tmp_path, monkeypatch):
    bench = module("gorgona_bench", ROOT / "scripts" / "bench" / "run.py")
    model = tmp_path / "candidate.onnx"
    model.write_bytes(b"fixture")
    calls = []
    detector = object()

    def load(path, **kwargs):
        calls.append((path, kwargs))
        return detector

    monkeypatch.setattr(bench, "load_detector", load)
    seen = []
    monkeypatch.setattr(bench, "event_metrics", lambda *a: seen.append(a[3]) or {})
    monkeypatch.setattr(bench, "speed", lambda *a: seen.append(a[2]) or {})
    args = SimpleNamespace(root=tmp_path, gpu=False, latency_frames=10)
    app = SimpleNamespace(ai=SimpleNamespace(conf_threshold=0.4, person_conf_threshold=0.6,
                                             iou_threshold=0.45, input_size=704))
    result = bench.measure(str(model), args, [], app, ["cpu"])
    assert seen == [detector, detector]
    assert calls == [(model, {"providers": ["cpu"], "conf": 0.4, "person_conf": 0.6,
                              "iou": 0.45, "input_size": 704})]
    assert result["vram_mb"] is None


def test_full_gpu_benchmark_rejects_cpu_fallback(tmp_path, monkeypatch):
    bench = module("gorgona_bench", ROOT / "scripts" / "bench" / "run.py")
    model = tmp_path / "candidate.onnx"
    model.write_bytes(b"fixture")
    monkeypatch.setattr(bench, "load_detector", lambda *a, **kw:
                        SimpleNamespace(provider="CPUExecutionProvider"))
    args = SimpleNamespace(root=tmp_path, gpu=True, latency_frames=1)
    app = SimpleNamespace(ai=SimpleNamespace(conf_threshold=0.4, person_conf_threshold=0.6,
                                             iou_threshold=0.45, input_size=640))
    with pytest.raises(RuntimeError, match="requires DirectML"):
        bench.measure(str(model), args, [], app, ["directml", "cpu"])


def test_gpu_smoke_rejects_cpu_fallback_before_inference(tmp_path, monkeypatch):
    smoke = module("gorgona_smoke", ROOT / "scripts" / "bench" / "smoke.py")
    model = tmp_path / "candidate.onnx"
    model.write_bytes(b"fixture")
    monkeypatch.setattr(smoke, "verified_frames", lambda *a: ([], "manifest"))
    monkeypatch.setattr(smoke, "load_detector", lambda *a:
                        SimpleNamespace(provider="CPUExecutionProvider"))
    result = smoke.measure(tmp_path, model, 1, True)
    assert result["status"] == "LOAD-FAILED"
    assert "requires DirectML" in result["error"]


def test_smoke_rejects_changed_frame_without_rewriting_dataset(tmp_path):
    import hashlib

    smoke = module("gorgona_smoke", ROOT / "scripts" / "bench" / "smoke.py")
    target = smoke.dataset_dir(tmp_path)
    (target / "frames").mkdir(parents=True)
    digest = hashlib.sha256(b"frame").hexdigest()
    image = target / "frames" / f"{digest}.jpg"
    image.write_bytes(b"frame")
    manifest = target / "manifest.json"
    manifest.write_text(json.dumps({"name": "smoke", "version": "v2",
                                    "frames": [{"frame": digest}]}))
    original = manifest.read_bytes()
    assert smoke.verified_frames(tmp_path)[1] == hashlib.sha256(original).hexdigest()
    image.write_bytes(b"corrupted")
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        smoke.verified_frames(tmp_path)
    assert manifest.read_bytes() == original


def test_smoke_uses_selected_immutable_version(tmp_path, monkeypatch):
    import hashlib

    smoke = module("gorgona_smoke", ROOT / "scripts" / "bench" / "smoke.py")
    digest = hashlib.sha256(b"frame").hexdigest()
    for ref, person in (("smoke@v2", False), ("smoke@v3", True)):
        target = smoke.dataset_dir(tmp_path, ref)
        (target / "frames").mkdir(parents=True)
        (target / "frames" / f"{digest}.jpg").write_bytes(b"frame")
        (target / "manifest.json").write_text(json.dumps({
            "name": "smoke", "version": ref.split("@", 1)[1],
            "frames": [{"frame": digest, "person": person}]}), encoding="utf-8")
    assert smoke.verified_frames(tmp_path, "smoke@v2")[0][0]["person"] is False
    assert smoke.verified_frames(tmp_path, "smoke@v3")[0][0]["person"] is True
    with pytest.raises(ValueError, match="invalid smoke dataset reference"):
        smoke.dataset_dir(tmp_path, "../smoke@v3")

    model = tmp_path / "candidate.onnx"
    model.touch()
    calls = []

    def completed(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(stdout='RESULT {"status":"COMPLETE","rows":[]}',
                               stderr="", returncode=0)

    monkeypatch.setattr(smoke.subprocess, "run", completed)
    assert smoke.run(tmp_path, [str(model)], 1, False, "smoke@v3") == 0
    assert calls[0][-2:] == ["--dataset", "smoke@v3"]
    report = next((tmp_path / "data/bench").glob("*/report.json"))
    assert json.loads(report.read_text())["dataset"] == "smoke@v3"
    wrong = smoke.dataset_dir(tmp_path, "smoke@v3") / "manifest.json"
    wrong.write_text(json.dumps({"name": "smoke", "version": "v2",
                                 "frames": [{"frame": digest, "person": True}]}))
    with pytest.raises(ValueError, match="manifest identity mismatch"):
        smoke.verified_frames(tmp_path, "smoke@v3")


def test_smoke_sheets_refuses_to_overwrite_version(tmp_path):
    smoke = module("gorgona_smoke", ROOT / "scripts" / "bench" / "smoke.py")
    target = smoke.dataset_dir(tmp_path)
    target.mkdir(parents=True)
    (target / "manifest.json").write_text(json.dumps({"frames": []}), encoding="utf-8")
    assert smoke.sheets(tmp_path) == 0
    assert smoke.sheets(tmp_path) == 2


def test_smoke_does_not_round_a_miss_into_a_hit():
    smoke = module("gorgona_smoke", ROOT / "scripts" / "bench" / "smoke.py")
    result = {"rows": [{"person": True, "score": 0.4999, "night": True, "kind": "person"}]}
    assert smoke.summarise(result)["recall"] == 0


def test_smoke_missing_model_is_not_ready_and_fails_run(tmp_path):
    smoke = module("gorgona_smoke", ROOT / "scripts" / "bench" / "smoke.py")
    assert smoke.run(tmp_path, ["missing.onnx"], 20, False) == 1
    report = next((tmp_path / "data/bench").glob("*/report.json"))
    assert json.loads(report.read_text())["models"][0]["status"] == "NOT-READY"


def test_smoke_timeout_preserves_report_and_continues(tmp_path, monkeypatch):
    smoke = module("gorgona_smoke", ROOT / "scripts" / "bench" / "smoke.py")
    (tmp_path / "slow.onnx").touch()

    def timeout(*a, **kw):
        raise smoke.subprocess.TimeoutExpired("fixture", 200)

    monkeypatch.setattr(smoke.subprocess, "run", timeout)
    assert smoke.run(tmp_path, ["slow.onnx", "missing.onnx"], 20, False) == 1
    report = next((tmp_path / "data/bench").glob("*/report.json"))
    assert [m["status"] for m in json.loads(report.read_text())["models"]] == [
        "TIMEOUT", "NOT-READY"]


def test_measurement_cannot_succeed_without_inputs(tmp_path, monkeypatch):
    from scripts import eval_detector
    from scripts.bench import dfine_tensorrt, smoke

    assert smoke.run(tmp_path, [], 1, False) != 0
    assert not (tmp_path / "data").exists()
    monkeypatch.setattr(dfine_tensorrt, "tensorrt_session",
                        lambda *args: pytest.fail("GPU session must not start"))
    assert dfine_tensorrt.main(["--image", str(tmp_path / "missing.jpg")]) != 0
    monkeypatch.setattr(eval_detector, "YoloOnnxDetector", lambda *a, **kw:
                        SimpleNamespace(provider="CPUExecutionProvider", detect=lambda image: []))
    provider, elapsed = eval_detector.speed(tmp_path / "test.onnx", ["directml"], runs=1)
    assert provider == "CPUExecutionProvider" and elapsed >= 0


def test_frozen_control_blocks_changed_missing_sparse_or_overlapping_samples(tmp_path):
    import hashlib

    import cv2
    import numpy as np
    from scripts.train_cat_candidate import load_control

    items = []
    for index, label in enumerate(["person", "person", "cat", "cat"]):
        path = tmp_path / f"{index}.png"
        assert cv2.imwrite(str(path), np.full((48, 48), index, np.uint8))
        items.append({"label": label, "event_id": f"e{index}", "image": path.name,
                      "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                      "bbox": [12, 12, 84, 84], "frame_size": [96, 96]})

    def write_control(rows):
        payload = json.dumps(rows, sort_keys=True, separators=(",", ":"))
        (tmp_path / "manifest.json").write_text(json.dumps(
            {"items": rows, "items_sha256": hashlib.sha256(payload.encode()).hexdigest()}))

    write_control(items[:-1])
    with pytest.raises(ValueError, match="minimum"):
        load_control(tmp_path, set(), set())
    write_control(items)
    with pytest.raises(ValueError, match="overlap"):
        load_control(tmp_path, {"e0"}, set())
    samples, digest = load_control(tmp_path, set(), set())
    assert len(samples) == 4 and len(digest) == 64
    (tmp_path / "1.png").write_bytes(b"changed")
    with pytest.raises(ValueError, match="hash"):
        load_control(tmp_path, set(), set())
    (tmp_path / "1.png").unlink()
    with pytest.raises(FileNotFoundError):
        load_control(tmp_path, set(), set())


def test_training_cli_describes_required_holdout_without_windows_environment(monkeypatch):
    from scripts import train_cat_candidate

    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(sys, "argv", ["train_cat_candidate", "--help"])
    with pytest.raises(SystemExit) as exc:
        train_cat_candidate.main()
    assert exc.value.code == 0
