"""The reconnect delay must grow for a camera that keeps dropping.

Observed in production on 15 September: a camera connected fine, streamed for ten seconds, died,
and retried immediately - 7740 times, six hours of it overnight. The cause was resetting the
backoff on a successful *connect*, when the failure that matters happens later, while streaming.

These call the real method on a bare instance rather than a copy of its logic, so a change to
the rule breaks the test.
"""

from __future__ import annotations

import gorgona.pipeline.engine as engine_mod
from gorgona.core.backoff import ExponentialBackoff
from gorgona.pipeline.engine import STABLE_STREAM_S, CameraPipeline


def make_pipe() -> CameraPipeline:
    """A pipeline shell with only the backoff wired up - no threads, sockets or detector."""
    pipe = CameraPipeline.__new__(CameraPipeline)
    pipe._backoff = ExponentialBackoff(base=1.0, factor=2.0, maximum=30.0, jitter=0.0)
    return pipe


def at(monkeypatch, now: float) -> None:
    """Pin the clock the method reads."""
    monkeypatch.setattr(engine_mod, "monotonic", lambda: now)


def test_short_lived_stream_does_not_clear_the_delay(monkeypatch) -> None:
    pipe = make_pipe()
    at(monkeypatch, 110.0)
    for _ in range(4):
        pipe._reset_backoff_if_stream_held(100.0)  # died ten seconds after starting
        pipe._backoff.next_delay()
    assert pipe._backoff.attempt == 4, "a flapping camera must keep escalating"
    assert pipe._backoff.next_delay() > 1.0


def test_stream_that_held_earns_a_clean_slate(monkeypatch) -> None:
    pipe = make_pipe()
    for _ in range(3):
        pipe._backoff.next_delay()
    at(monkeypatch, 100.0 + STABLE_STREAM_S)
    pipe._reset_backoff_if_stream_held(100.0)
    assert pipe._backoff.attempt == 0
    assert pipe._backoff.next_delay() == 1.0


def test_failure_before_streaming_leaves_the_delay_growing(monkeypatch) -> None:
    """Connect itself failed, so there is no stream duration to credit."""
    pipe = make_pipe()
    pipe._backoff.next_delay()
    at(monkeypatch, 999.0)
    pipe._reset_backoff_if_stream_held(None)
    assert pipe._backoff.attempt == 1


def test_delay_is_capped_and_reaches_the_cap() -> None:
    pipe = make_pipe()
    delays = [pipe._backoff.next_delay() for _ in range(12)]
    assert max(delays) <= 30.0
    assert delays[-1] == 30.0, "a persistently broken camera should settle at the cap"


def test_delay_survives_days_of_failure() -> None:
    """A camera unplugged for days must not overflow the exponent.

    Production hit "OverflowError: Result too large" here once the delay was genuinely allowed
    to grow: the attempt counter kept climbing and 2**attempt eventually left float range.
    """
    b = ExponentialBackoff(base=1.0, factor=2.0, maximum=30.0, jitter=0.0)
    for _ in range(50_000):  # ~17 days at the 30s ceiling
        assert b.next_delay() == 30.0 or b.attempt < 10
    assert b.next_delay() == 30.0
