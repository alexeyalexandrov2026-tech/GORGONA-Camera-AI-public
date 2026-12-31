"""Export the detector championship candidates to ONNX (batch 1, CPU) once their weights are whole.

    build\\export-env\\Scripts\\python.exe scripts\\export_candidates.py [NAME ...] [--untrained]

Each candidate is exported in its own process at below-normal priority with two threads, and only
when at least MIN_FREE_GB of memory is free, because the live service shares this PC. A weight file
is used only when it is complete (no .part) and, where the publisher gives one, its MD5 matches.
Nothing is downloaded: the RF-DETR library is pointed at the verified local file and Hugging Face
is kept offline. Every export is loaded back through gorgona.ai.detr.load_detector and run once on
a blank picture; the result, with the SHA-256 of the weights and of the ONNX file, is written to
build/onnx/manifest.json.

--untrained exports the architecture with random weights: it checks the export path itself (the
graph, its inputs and outputs, the adapter) before the real weights arrive. Such a file is named
*-untrained.onnx and is never a candidate.

D-FINE's and RT-DETRv4's own exporters trace a batch of 32 at 640; here the batch is 1, the
input 640 and the outputs labels, boxes, scores (labels are contiguous COCO 0..79 before the
category remap, which the adapter expects).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve()
ROOT = HERE.parents[1]
BUILD = ROOT / "build"
WEIGHTS = BUILD / "weights"
ONNX = BUILD / "onnx"
SOURCES = BUILD / "models-src"
MIN_FREE_GB = 3.0

CANDIDATES: dict[str, dict[str, Any]] = {
    "rf-detr-large": {"family": "rfdetr", "cls": "RFDETRLarge", "file": "rf-detr-large-2026.pth",
                      "md5": "5cb72153541cbcb9aa6efa26222acc75"},
    "rf-detr-medium": {"family": "rfdetr", "cls": "RFDETRMedium", "file": "rf-detr-medium.pth",
                       "md5": "7223f764a87b863f02eb8d52bf0ce2ee"},
    "rf-detr-small": {"family": "rfdetr", "cls": "RFDETRSmall", "file": "rf-detr-small.pth",
                      "md5": "fb37061c1af7bace359c91b723a8d5c1"},
    "dfine-x": {"family": "dfine", "config": "configs/dfine/dfine_hgnetv2_x_coco.yml",
                "file": "dfine_x_coco.pth"},
    "dfine-m": {"family": "dfine", "config": "configs/dfine/dfine_hgnetv2_m_coco.yml",
                "file": "dfine_m_coco.pth"},
    "rtv4-x": {"family": "rtv4", "config": "configs/rtv4/rtv4_hgnetv2_x_coco.yml",
               "file": "RTv4-X-hgnet.pth"},
    "rtv4-m": {"family": "rtv4", "config": "configs/rtv4/rtv4_hgnetv2_m_coco.yml",
               "file": "RTv4-M-hgnet.pth"},
    # The smallest D-FINE: only for --untrained checks of the export path, never a candidate.
    "dfine-n": {"family": "dfine", "config": "configs/dfine/dfine_hgnetv2_n_coco.yml",
                "file": None},
}


def digest(path: Path, kind: str = "sha256") -> str:
    h = hashlib.new(kind)
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def free_gb() -> float:
    import psutil

    return float(psutil.virtual_memory().available) / 1024**3


def weights_for(name: str, untrained: bool) -> tuple[Path | None, str | None]:
    """The verified weight file, or why there is none."""
    spec = CANDIDATES[name]
    if untrained:
        return None, None
    if not spec["file"]:
        return None, "no published weights (untrained checks only)"
    path = WEIGHTS / spec["file"]
    if not path.is_file():
        part = path.with_name(path.name + ".part")
        size = part.stat().st_size if part.is_file() else 0
        return None, f"not downloaded yet ({size} bytes so far)"
    if spec.get("md5") and digest(path, "md5") != spec["md5"]:
        return None, "MD5 does not match the publisher's"
    return path, None


def export_rfdetr(spec: dict[str, Any], weights: Path | None, out: Path) -> None:
    import rfdetr

    if weights is None:
        raise RuntimeError("RF-DETR cannot be built offline without its weights")
    model = getattr(rfdetr, spec["cls"])(pretrain_weights=str(weights))
    made = model.export(output_dir=str(out.parent), format="onnx", opset_version=17,
                        batch_size=1, dynamic_batch=False, fp16=False, verbose=False,
                        output_name=out.name)
    if Path(made) != out and Path(made).is_file():
        os.replace(made, out)


def export_detr(spec: dict[str, Any], weights: Path | None, out: Path) -> dict[str, Any]:
    import torch
    from torch import nn

    source = SOURCES / ("D-FINE" if spec["family"] == "dfine" else "RT-DETRv4")
    sys.path.insert(0, str(source))
    os.chdir(source)
    if spec["family"] == "dfine":
        from src.core import YAMLConfig  # type: ignore[import-not-found]
    else:
        from engine.core import YAMLConfig  # type: ignore[import-not-found]
    cfg = YAMLConfig(spec["config"])
    if "HGNetv2" in cfg.yaml_cfg:
        cfg.yaml_cfg["HGNetv2"]["pretrained"] = False
    notes: dict[str, Any] = {}
    if weights is not None:
        checkpoint = torch.load(weights, map_location="cpu", weights_only=True)
        state = checkpoint["ema"]["module"] if "ema" in checkpoint else checkpoint["model"]
        own = cfg.model.state_dict()
        # RT-DETRv4 checkpoints may carry the distillation teacher: keep only this model's keys.
        dropped = sorted(k for k in state if k not in own)
        missing = sorted(k for k in own if k not in state)
        if missing:
            raise RuntimeError(f"checkpoint lacks {len(missing)} weights, e.g. {missing[:3]}")
        cfg.model.load_state_dict({k: v for k, v in state.items() if k in own})
        notes = {"checkpoint_keys_dropped": len(dropped), "dropped_examples": dropped[:5],
                 "source": "ema" if "ema" in checkpoint else "model"}

    class Deployed(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.model = cfg.model.deploy()
            self.postprocessor = cfg.postprocessor.deploy()

        def forward(self, images: Any, orig_target_sizes: Any) -> Any:
            return self.postprocessor(self.model(images), orig_target_sizes)

    model = Deployed().eval()
    data = torch.rand(1, 3, 640, 640)
    size = torch.tensor([[640, 640]])
    with torch.no_grad():
        model(data, size)
        torch.onnx.export(model, (data, size), str(out),
                          input_names=["images", "orig_target_sizes"],
                          output_names=["labels", "boxes", "scores"], opset_version=17,
                          do_constant_folding=True, dynamo=False)
    return notes


def one(name: str, untrained: bool) -> dict[str, Any]:
    """Runs in a child process: export one candidate and load it back."""
    import numpy as np

    from gorgona.core.priority import lower_priority

    lower_priority()
    spec = CANDIDATES[name]
    weights, why = weights_for(name, untrained)
    if why:
        return {"model": name, "status": "NOT-READY", "why": why}
    ONNX.mkdir(parents=True, exist_ok=True)
    out = ONNX / f"{name}{'-untrained' if untrained else ''}.onnx"
    started = time.monotonic()
    notes = (export_detr(spec, weights, out) if spec["family"] != "rfdetr"
             else export_rfdetr(spec, weights, out)) or {}
    sys.path.insert(0, str(ROOT / "src"))
    from gorgona.ai.detr import DetrOnnxDetector, load_detector

    detector = load_detector(out, providers=["cpu"], conf=0.25)
    if not isinstance(detector, DetrOnnxDetector):
        raise RuntimeError("the adapter did not recognise the export as a DETR")
    found = detector.detect(np.zeros((360, 640, 3), np.uint8))
    return {"model": name, "status": "EXPORTED", "untrained": untrained,
            "onnx": str(out.relative_to(ROOT)), "onnx_sha256": digest(out),
            "onnx_bytes": out.stat().st_size,
            "weights_sha256": digest(weights) if weights else None,
            "input": detector._side, "kind": detector._kind,
            "blank_picture_detections": len(found),
            "seconds": round(time.monotonic() - started, 1), **notes}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("names", nargs="*", default=[n for n in CANDIDATES if n != "dfine-n"])
    parser.add_argument("--untrained", action="store_true")
    parser.add_argument("--one", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.one:
        os.environ.update(OMP_NUM_THREADS="2", HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
        import torch

        torch.set_num_threads(2)
        print("RESULT " + json.dumps(one(args.one, args.untrained)), flush=True)
        return 0
    manifest_path = ONNX / "manifest.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.is_file() else {}
    failed = False
    for name in args.names:
        if name not in CANDIDATES:
            print(f"{name}: unknown; choose from {', '.join(CANDIDATES)}")
            failed = True
            continue
        if free_gb() < MIN_FREE_GB:
            print(f"{name}: skipped, only {free_gb():.1f} GB memory free (needs {MIN_FREE_GB})")
            failed = True
            continue
        env = {**os.environ, "OMP_NUM_THREADS": "2", "HF_HUB_OFFLINE": "1"}
        done = subprocess.run([sys.executable, str(HERE), "--one", name]
                              + (["--untrained"] if args.untrained else []),
                              capture_output=True, text=True, env=env, timeout=3600)
        lines = [x for x in done.stdout.splitlines() if x.startswith("RESULT ")]
        result = (json.loads(lines[-1][7:]) if lines and done.returncode == 0 else
                  {"model": name, "status": "FAILED", "error": done.stderr.strip()[-400:]})
        result["at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        manifest[name + ("-untrained" if args.untrained else "")] = result
        failed |= result["status"] == "FAILED"
        print(f"{name}: {result['status']} {result.get('why') or result.get('error') or ''}"
              f"{result.get('onnx', '')}")
    ONNX.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
