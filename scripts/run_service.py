"""Headless service entry point (used by the autostart task and the installer).

Resolves the install root from its own location, wires ``src`` onto the path, sets GORGONA_ROOT,
and starts the supervisor in ``--service`` mode. Safe to double-click / run via pythonw.exe.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ["GORGONA_ROOT"] = str(ROOT)
sys.path.insert(0, str(ROOT / "src"))

# Under pythonw.exe there is no console: sys.stdout/sys.stderr are None, so ANY stray write (a
# third-party library banner, a warning, a traceback) raises AttributeError and kills startup
# silently. Bind them to a file before importing anything heavy, so the service always starts and
# stray output is still captured.
if sys.stdout is None or sys.stderr is None:
    _logdir = ROOT / "data" / "logs"
    try:
        _logdir.mkdir(parents=True, exist_ok=True)

        # process lifetime, so a context manager would be wrong here.
        _stream = open(_logdir / "service_stdio.log", "a", buffering=1,  # noqa: SIM115
                       encoding="utf-8", errors="replace")
    except OSError:
        _stream = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    if sys.stdout is None:
        sys.stdout = _stream
    if sys.stderr is None:
        sys.stderr = _stream

from gorgona.cli import main  # noqa: E402

if __name__ == "__main__":
    if "--worker" in sys.argv:
        # Task Scheduler can launch the guardian below normal priority. Continuous camera
        # analysis should have ordinary application priority, including after recovery.
        if os.name == "nt":
            import psutil

            try:
                psutil.Process().nice(psutil.NORMAL_PRIORITY_CLASS)
            except psutil.Error as exc:
                print(f"Could not set normal monitoring priority: {exc}", file=sys.stderr)
        raise SystemExit(main(["run", "--service"]))
    from gorgona.service.guardian import run

    raise SystemExit(run(ROOT))
