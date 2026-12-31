"""Explicit camera connection state machine.

A device's lifecycle is modelled as a small, total state machine with an explicit set of legal
transitions. Illegal transitions raise, which surfaces logic bugs immediately rather than
letting the system drift into an undefined state during 24/7 operation.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from enum import Enum


class CameraState(str, Enum):
    STOPPED = "stopped"
    CONNECTING = "connecting"
    AUTHENTICATING = "authenticating"
    STREAMING = "streaming"
    DEGRADED = "degraded"
    RECONNECTING = "reconnecting"
    FAILED = "failed"


# Legal transitions. Every *running* state may go to STOPPED (graceful shutdown) or FAILED (hard
# error); STOPPED itself is the idle state and may only start a new connection attempt.
_ALLOWED: dict[CameraState, set[CameraState]] = {
    CameraState.STOPPED: {CameraState.CONNECTING},
    CameraState.CONNECTING: {
        CameraState.AUTHENTICATING,
        CameraState.STREAMING,
        CameraState.RECONNECTING,
        CameraState.FAILED,
        CameraState.STOPPED,
    },
    CameraState.AUTHENTICATING: {
        CameraState.STREAMING,
        CameraState.RECONNECTING,
        CameraState.FAILED,
        CameraState.STOPPED,
    },
    CameraState.STREAMING: {
        CameraState.DEGRADED,
        CameraState.RECONNECTING,
        CameraState.FAILED,
        CameraState.STOPPED,
    },
    CameraState.DEGRADED: {
        CameraState.STREAMING,
        CameraState.RECONNECTING,
        CameraState.FAILED,
        CameraState.STOPPED,
    },
    CameraState.RECONNECTING: {CameraState.CONNECTING, CameraState.FAILED, CameraState.STOPPED},
    CameraState.FAILED: {CameraState.RECONNECTING, CameraState.CONNECTING, CameraState.STOPPED},
}

OnChange = Callable[[CameraState, CameraState], None]


class StateMachine:
    """Thread-safe holder for a :class:`CameraState` with transition validation."""

    def __init__(
        self, initial: CameraState = CameraState.STOPPED, on_change: OnChange | None = None
    ) -> None:
        self._state = initial
        self._on_change = on_change
        self._lock = threading.Lock()

    @property
    def state(self) -> CameraState:
        with self._lock:
            return self._state

    def can_transition(self, to: CameraState) -> bool:
        with self._lock:
            return to == self._state or to in _ALLOWED.get(self._state, set())

    def transition(self, to: CameraState) -> bool:
        """Move to ``to``. Returns False (no-op) if already there; raises on illegal move."""
        with self._lock:
            frm = self._state
            if to == frm:
                return False
            if to not in _ALLOWED.get(frm, set()):
                raise ValueError(f"illegal camera state transition {frm.value} -> {to.value}")
            self._state = to
        if self._on_change is not None:
            self._on_change(frm, to)
        return True
