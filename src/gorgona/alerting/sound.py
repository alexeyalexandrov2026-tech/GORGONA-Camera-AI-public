"""An audible alarm on this PC: the one alert that needs no network, no provider, no phone.

When the Internet is down, web push, Telegram and email all wait in the durable queue; Windows
notifications may be switched off, and are silent anyway. This channel sounds the PC's speaker
through winsound - a rising two-tone pattern, repeated longer for a critical alert. It never
carries the morning report or the PC's own notices (``reports = False``), and follows the same
gates as every channel: threat level, quiet hours, its own ``min_severity``. "Accepted" here means
the pattern was played, not that anybody heard it; the system volume is the owner's.
"""

from __future__ import annotations

from collections.abc import Callable

from ..core.types import Severity
from .base import AlertPayload

Tone = tuple[int, int]  # frequency in Hz, duration in ms
PATTERN: list[Tone] = [(880, 220), (1320, 220)]
REPEATS = {Severity.CRITICAL: 5, Severity.HIGH: 3}


def _winsound_beep() -> Callable[[int, int], None] | None:
    try:
        import winsound
    except ImportError:  # not Windows: the channel stays off
        return None
    return winsound.Beep


class SoundNotifier:
    name = "sound"
    reports = False  # the morning report and PC notices do not sound an alarm

    def __init__(self, enabled: bool = False,
                 beep: Callable[[int, int], None] | None = None) -> None:
        self._enabled = enabled
        self._beep = beep if beep is not None else _winsound_beep()

    def enabled(self) -> bool:
        return self._enabled and self._beep is not None

    def send(self, payload: AlertPayload) -> None:
        if self._beep is None:
            raise RuntimeError("no sound device API on this system")
        for _ in range(REPEATS.get(payload.event.severity, 2)):
            for frequency, duration in PATTERN:
                self._beep(frequency, duration)
