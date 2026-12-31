"""Monotonic timing primitives.

All *duration* and *liveness* logic uses :func:`time.monotonic` (never wall-clock, which can
jump on NTP sync or DST) so timeouts, FPS and stale-stream detection stay correct across
Windows sleep/wake and clock adjustments. Wall-clock time is used only for human-facing
timestamps on events and log lines.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field


def monotonic() -> float:
    """Seconds from an arbitrary monotonic origin (never goes backwards)."""
    return time.monotonic()


def wall_ms() -> int:
    """Current wall-clock time in integer milliseconds since the Unix epoch (UTC)."""
    return int(time.time() * 1000)


@dataclass(slots=True)
class Stopwatch:
    """Measures elapsed monotonic time for one operation (e.g. inference latency)."""

    _start: float = field(default_factory=monotonic)

    def reset(self) -> None:
        self._start = monotonic()

    def elapsed(self) -> float:
        return monotonic() - self._start

    def elapsed_ms(self) -> float:
        return (monotonic() - self._start) * 1000.0


@dataclass(slots=True)
class RateEstimator:
    """Exponentially-weighted moving-average rate estimator (events per second).

    Robust to bursts and gaps; used for capture/inference FPS gauges. ``alpha`` closer to 1
    reacts faster; 0.1 gives a smooth ~10-sample memory.
    """

    alpha: float = 0.1
    _last: float | None = None
    _rate: float = 0.0

    def tick(self, now: float | None = None) -> float:
        t = monotonic() if now is None else now
        if self._last is None:
            self._last = t
            return self._rate
        dt = t - self._last
        if dt <= 0:
            return self._rate
        self._last = t
        inst = 1.0 / dt
        self._rate = (
            inst if self._rate == 0.0 else (self.alpha * inst + (1 - self.alpha) * self._rate)
        )
        return self._rate

    def rate_at(self, now: float) -> float:
        """Smoothed rate as of ``now``, decayed toward 0 once ticks stop arriving.

        Takes the timestamp explicitly so callers driving :meth:`tick` from an injected/replay
        clock stay on that same time base (reading :attr:`value` would mix in the real clock and
        silently decay to zero).
        """
        if self._last is None:
            return 0.0
        idle = now - self._last
        if idle > 5.0:
            # No activity for a while -> report a decayed estimate approaching zero.
            return max(0.0, self._rate * max(0.0, 1.0 - (idle - 5.0)))
        return self._rate

    @property
    def value(self) -> float:
        """Current smoothed rate against the real monotonic clock."""
        return self.rate_at(monotonic())


class WindowRate:
    """Events per second, counted over a trailing window.

    :class:`RateEstimator` averages *instantaneous* rates, so a burst of frames 1 ms apart reads as
    ~1000 fps and dominates the mean: the dashboard showed 26-42 fps for streams that really
    delivered 8. Counting what arrived in the last few seconds cannot be inflated that way.
    """

    __slots__ = ("_lock", "_stamps", "window")

    def __init__(self, window: float = 3.0) -> None:
        self.window = window
        self._stamps: deque[float] = deque()
        # Ticked by the capture thread and read by the live-view thread.
        self._lock = threading.Lock()

    def tick(self, now: float | None = None) -> float:
        t = monotonic() if now is None else now
        with self._lock:
            self._stamps.append(t)
        return self.rate_at(t)

    def rate_at(self, now: float) -> float:
        cutoff = now - self.window
        with self._lock:
            while self._stamps and self._stamps[0] < cutoff:
                self._stamps.popleft()
            return len(self._stamps) / self.window

    @property
    def value(self) -> float:
        return self.rate_at(monotonic())
