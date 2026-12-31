"""The decoder must drop surplus frames before Python decodes them - and never invent frames.

Every frame that reaches Python costs a JPEG decode and an analysis pass. Thinning happens by wall
clock in the reader: ffmpeg's own fps filter was tried and rejected, because a raw H.264 pipe
carries no real timestamps, so the filter guessed 25 fps and duplicated frames from a 6 fps
recorder while discarding real ones elsewhere.
"""

from __future__ import annotations

from typing import Any

import gorgona.camera.ffmpeg as ff_mod
from gorgona.camera.ffmpeg import FfmpegJpegReader

JPEG = b"\xff\xd8" + b"x" * 20 + b"\xff\xd9"


class _Pipe:
    """Delivers one JPEG per read and moves the clock to that JPEG's arrival time."""

    def __init__(self, arrivals: list[float], clock: dict[str, float]) -> None:
        self._arrivals = list(arrivals)
        self._clock = clock

    def read(self, _n: int) -> bytes:
        if not self._arrivals:
            return b""
        self._clock["now"] = self._arrivals.pop(0)
        return JPEG


def run_reader(monkeypatch, arrivals: list[float], **kwargs: Any) -> int:
    """Feed one JPEG per arrival time and count how many frames the reader emits."""
    clock = {"now": 0.0}
    monkeypatch.setattr(ff_mod, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(ff_mod.cv2, "imdecode", lambda *a, **k: ff_mod.np.zeros((2, 2, 3), "uint8"))
    reader = FfmpegJpegReader("cam", "h264", queue_size=1000, **kwargs)
    reader._proc = type("P", (), {"stdout": _Pipe(arrivals, clock)})()
    reader._read_loop()
    return reader._seq


def test_the_command_line_carries_no_timestamp_dependent_filter(monkeypatch) -> None:
    seen: dict[str, list[str]] = {}

    class _Proc:
        stdin = stdout = stderr = None

        def __init__(self, cmd: list[str], **_: Any) -> None:
            seen["cmd"] = cmd

    monkeypatch.setattr(ff_mod, "find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(ff_mod.subprocess, "Popen", _Proc)
    monkeypatch.setattr(ff_mod.threading.Thread, "start", lambda self: None)
    FfmpegJpegReader("cam", "h264", output_fps=8).start()
    assert "-vf" not in seen["cmd"]


def test_a_fast_source_is_thinned_to_the_target_rate(monkeypatch) -> None:
    arrivals = [i / 30 for i in range(90)]  # 3 s at 30 fps
    emitted = run_reader(monkeypatch, arrivals, output_fps=8)
    assert 22 <= emitted <= 26, emitted


def test_a_slow_source_is_never_padded(monkeypatch) -> None:
    """A 6 fps recorder must yield 6 fps, not duplicates up to 8."""
    arrivals = [i / 6 for i in range(18)]  # 3 s at 6 fps
    assert run_reader(monkeypatch, arrivals, output_fps=8) == 18


def test_a_burst_beyond_the_allowance_is_cut(monkeypatch) -> None:
    """Forty frames at once: only a window's worth (8 fps x 3 s) may pass."""
    arrivals = [k * 0.01 for k in range(40)]
    assert run_reader(monkeypatch, arrivals, output_fps=8) == 24


def test_a_catch_up_burst_after_a_stall_is_kept(monkeypatch) -> None:
    """The recorder stalls for a second, then delivers the missed frames together.

    Six frames a second on average, but ten arrive inside one second after each stall.
    A one-second window cut ~1 fps of real frames from exactly this pattern.
    """
    arrivals = []
    for cycle in range(5):  # 2 s cycles: 2 frames, a stall, then a 10-frame burst
        base = cycle * 2.0
        arrivals += [base, base + 0.1]
        arrivals += [base + 1.0 + k * 0.05 for k in range(10)]
    assert run_reader(monkeypatch, arrivals, output_fps=8) == len(arrivals)


def test_no_limit_passes_everything(monkeypatch) -> None:
    arrivals = [i / 30 for i in range(30)]
    assert run_reader(monkeypatch, arrivals) == 30


def test_a_clumpy_slow_source_keeps_every_frame(monkeypatch) -> None:
    """The real recorder: ~6 fps, delivered three at a time with pauses between clumps.

    A minimum-gap rule kept one frame per clump and cut the live view to 2 fps.
    """
    arrivals = [second + clump * 0.5 + k * 0.005 for second in range(3)
                for clump in range(2) for k in range(3)]  # 18 frames in 3 s
    assert run_reader(monkeypatch, arrivals, output_fps=8) == 18
