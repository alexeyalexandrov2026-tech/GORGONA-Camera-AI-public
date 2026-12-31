"""Catching the wall clock being set: backwards (evidence would go back in time) or far forward.

Wall time is compared with a clock nobody can set. On Windows that is the interrupt-time count
(QueryInterruptTime): Microsoft documents it as "not subject to adjustments by users or the
Windows time service", and as the "biased" count - the one that keeps running through sleep and
hibernation, unlike QueryUnbiasedInterruptTime. So a laptop waking from sleep moves both clocks
alike, and only a real change of the wall clock opens a gap between them. Where that count is not
available, Python's monotonic clock stands in; it may stop during sleep, so only jumps backwards
are reported there.

A finding is reported, never corrected: the journal and the health line say it happened, and the
event sequence (storage/node.py) keeps the true order of what was recorded around it.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from dataclasses import dataclass

BACKWARD_S = 5.0  # the wall clock went back more than this: a rollback
FORWARD_S = 120.0  # ...forward more than this, beyond sleep: a jump


def _interrupt_time() -> Callable[[], float] | None:
    """Seconds of Windows' biased interrupt time, or None where it cannot be read."""
    if sys.platform != "win32":
        return None
    import ctypes

    # Windows 10 and later. Exported by the realtime API set and KernelBase, not by kernel32
    # itself, whatever the documentation's "DLL" line says (checked on Windows 11, 26 Sep).
    query = None
    for library in ("api-ms-win-core-realtime-l1-1-1", "kernelbase"):
        try:
            query = ctypes.WinDLL(library).QueryInterruptTime
            break
        except (AttributeError, OSError):
            continue
    if query is None:
        return None
    query.restype = None
    query.argtypes = [ctypes.POINTER(ctypes.c_ulonglong)]

    def read() -> float:
        value = ctypes.c_ulonglong()
        query(ctypes.byref(value))
        return value.value / 1e7  # 100-nanosecond units

    return read


@dataclass(slots=True)
class ClockFinding:
    kind: str  # "rollback" or "jump"
    delta_s: float  # wall time minus reference time over the interval; negative = backwards


class ClockGuard:
    def __init__(self, *, wall: Callable[[], float] = time.time,
                 reference: Callable[[], float] | None = None,
                 includes_sleep: bool | None = None) -> None:
        interrupt = _interrupt_time() if reference is None else None
        self._reference = reference or interrupt or time.monotonic
        # Forward jumps can only be told from sleep when the reference counts sleep too.
        self._forward = includes_sleep if includes_sleep is not None else interrupt is not None
        self._wall = wall
        self._last: tuple[float, float] | None = None

    def check(self) -> ClockFinding | None:
        wall, ref = self._wall(), self._reference()
        last, self._last = self._last, (wall, ref)
        if last is None:
            return None
        drift = (wall - last[0]) - (ref - last[1])
        if drift < -BACKWARD_S:
            return ClockFinding("rollback", drift)
        if self._forward and drift > FORWARD_S:
            return ClockFinding("jump", drift)
        return None
