"""Fetch the two small local human-detail models from pinned OpenCV Zoo assets, verify SHA256."""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from gorgona.ai.human_parts import MODEL_FILES, REVISION  # noqa: E402


def main() -> None:
    target = ROOT / "models"
    target.mkdir(exist_ok=True)
    for relative, expected in MODEL_FILES.items():
        destination = target / Path(relative).name
        valid = destination.exists() and hashlib.sha256(destination.read_bytes()).hexdigest()
        if valid == expected:
            print(f"verified {destination.name}")
            continue
        url = f"https://media.githubusercontent.com/media/opencv/opencv_zoo/{REVISION}/models/"
        response = requests.get(url + relative, timeout=60)
        response.raise_for_status()
        if hashlib.sha256(response.content).hexdigest() != expected:
            raise ValueError(f"model checksum mismatch: {destination.name}")
        tmp = destination.with_suffix(".tmp")
        tmp.write_bytes(response.content)
        tmp.replace(destination)
        print(f"verified {destination.name}: {len(response.content)} bytes")


if __name__ == "__main__":
    main()
