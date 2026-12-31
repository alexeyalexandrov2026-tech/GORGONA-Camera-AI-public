"""Bounded exponential backoff and a simple circuit breaker.

Used by every reconnect/retry path (camera transport, alert providers) so failures produce a
controlled, jittered retry cadence instead of a tight loop ("retry storm") that would peg the
CPU and hammer the device.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

from .clock import monotonic


@dataclass(slots=True)
class ExponentialBackoff:
    """Computes the next retry delay, capped at ``maximum``.

    ``base`` is the first delay; each attempt multiplies by ``factor`` up to ``maximum``.
    ``jitter`` in [0,1] is *proportional*: the returned delay is drawn uniformly from
    ``[raw * (1 - jitter), raw]``. So ``jitter=1.0`` gives full jitter ``[0, raw]`` (the default),
    ``jitter=0.5`` gives ``[raw/2, raw]`` and ``jitter=0`` is deterministic.
    """

    base: float = 1.0
    factor: float = 2.0
    maximum: float = 30.0
    jitter: float = 1.0
    _attempt: int = 0

    def reset(self) -> None:
        self._attempt = 0

    @property
    def attempt(self) -> int:
        return self._attempt

    def next_delay(self) -> float:
        raw = min(self.maximum, self.base * (self.factor**self._attempt))
        # Stop counting once the delay has reached its ceiling. Nothing above that changes the
        # result, and a camera that stays broken for days would otherwise drive the exponent
        # high enough to overflow the float outright (seen in production as
        # "OverflowError: Result too large" after the retry delay was allowed to grow).
        if raw < self.maximum:
            self._attempt += 1
        if self.jitter <= 0:
            return raw
        low = raw * (1.0 - self.jitter)
        return random.uniform(low, raw)


@dataclass(slots=True)
class CircuitBreaker:
    """Trips open after ``fail_threshold`` consecutive failures and stays open for
    ``reset_timeout`` seconds, then allows a single trial call (half-open).

    Prevents wasting resources repeatedly calling a subsystem that is hard-down.
    """

    fail_threshold: int = 5
    reset_timeout: float = 60.0
    _failures: int = 0
    _opened_at: float | None = field(default=None)
    _trial_taken: bool = False

    @property
    def is_open(self) -> bool:
        """True while the breaker is rejecting calls outright (before the reset window)."""
        if self._opened_at is None:
            return False
        return (monotonic() - self._opened_at) < self.reset_timeout

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = None
        self._trial_taken = False

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self.fail_threshold:
            self._opened_at = monotonic()
            self._trial_taken = False  # re-arm a fresh probe for the next reset window

    def allow(self) -> bool:
        """Return True if a call should be attempted now.

        Once ``reset_timeout`` has elapsed the breaker goes half-open and admits exactly **one**
        trial call per reset window. Without that single-probe limit every caller would be let
        through at the same instant, hammering a dependency that is still hard-down.
        """
        if self._opened_at is None:
            return True
        if (monotonic() - self._opened_at) < self.reset_timeout:
            return False
        if self._trial_taken:
            return False
        self._trial_taken = True
        return True
