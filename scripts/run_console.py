"""Console entry point (foreground, with logging to the terminal). For manual runs/debugging."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ["GORGONA_ROOT"] = str(ROOT)
sys.path.insert(0, str(ROOT / "src"))

from gorgona.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:] or ["run"]))
