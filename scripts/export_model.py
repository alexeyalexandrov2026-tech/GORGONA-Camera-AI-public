"""How models/yolo11s.onnx and models/yolo11s_b5.onnx were made (24 September 2026).

The monitor runs ONNX models on ONNX Runtime and never needs PyTorch. Exporting one does, so this
runs in a throw-away environment, not in runtime\\:

    runtime\\python.exe -m venv %TEMP%\\yolo_export
    %TEMP%\\yolo_export\\Scripts\\python.exe -m pip install ultralytics onnx onnxslim
    %TEMP%\\yolo_export\\Scripts\\python.exe scripts\\export_model.py yolo11s models

The weights come from the official release (github.com/ultralytics/assets). Two files come out:
one frame per run (``ai.model_path``) and five (``ai.batch_model_path`` - five cameras, or the five
pieces of a second look, in one run). Both give the same boxes to four decimal places.
Afterwards delete the environment: it is over a gigabyte and nothing refers to it.

Chosen with scripts/eval_detector.py on this machine's RTX 3050 and 160 stored events: yolo11s
confirmed 90 % of people and 93 % of vehicles on the 1080p stills at 25 ms a frame (11.6 ms in a
batch of five); yolov8n 83 % / 89 % at 16 ms; yolo11m no better than yolo11s at 40 ms.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path


def main() -> None:
    from ultralytics import YOLO

    name = sys.argv[1] if len(sys.argv) > 1 else "yolo11s"
    target = Path(sys.argv[2] if len(sys.argv) > 2 else "models")
    target.mkdir(parents=True, exist_ok=True)
    model = YOLO(f"{name}.pt")  # downloaded on first use
    for batch in (1, 5):
        exported = Path(model.export(format="onnx", imgsz=640, opset=17, simplify=True,
                                     batch=batch, dynamic=False))
        destination = target / f"{name}{'' if batch == 1 else f'_b{batch}'}.onnx"
        shutil.move(str(exported), destination)
        print(f"{destination}  {destination.stat().st_size / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
