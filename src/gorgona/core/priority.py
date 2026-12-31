"""Run offline work (benchmarks, examiners, exports) below the live monitor's priority."""

from __future__ import annotations

import contextlib

POSIX_BELOW_NORMAL = 10
"""Niceness used where Windows priority classes do not exist (developer machines, Linux CI)."""


def lower_priority() -> None:
    """Drop the current process to "below normal" so the live cameras keep the CPU.

    psutil only defines ``BELOW_NORMAL_PRIORITY_CLASS`` on Windows; elsewhere the same intent is a
    positive niceness. Failing to lower the priority is never fatal for offline tools.
    """
    import psutil

    level = getattr(psutil, "BELOW_NORMAL_PRIORITY_CLASS", None)
    with contextlib.suppress(psutil.AccessDenied, OSError):
        psutil.Process().nice(POSIX_BELOW_NORMAL if level is None else level)
