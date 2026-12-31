"""Scene health: frozen, obstructed and moved only when they are, never after a reconnect.

Quiet live scenes must not be confused with a repeated decoded frame. And since the week to
24 September - 74 "camera moved" and 26 "camera obstructed" with no camera touched, most of them
seconds after a reconnect - the analyzer settles after a reconnect or a stall, trusts a shift only
when phase correlation is sure of it, and wants a move to last.
"""

import cv2
import numpy as np
import pytest

from gorgona.ai import scene
from gorgona.ai.scene import SETTLE_S, SceneAnalyzer
from gorgona.config.schema import EventsConfig


@pytest.fixture
def clock(monkeypatch):  # type: ignore[no-untyped-def]
    now = [0.0]
    monkeypatch.setattr("gorgona.ai.scene.monotonic", lambda: now[0])
    return now


def textured(seed: int = 1) -> np.ndarray:
    """A picture with detail everywhere, like a yard: edges to lose, texture to correlate."""
    rng = np.random.default_rng(seed)
    small = (rng.random((45, 80, 3)) * 255).astype(np.uint8)
    return cv2.resize(small, (640, 360), interpolation=cv2.INTER_CUBIC)


def run(analyzer: SceneAnalyzer, clock: list[float], image: np.ndarray, until: float,
        step: float = 0.25) -> list[scene.SceneSignals]:
    out = []
    while clock[0] < until:
        clock[0] = round(clock[0] + step, 6)
        out.append(analyzer.update(image))
    return out


def test_small_real_changes_do_not_report_frozen(clock) -> None:  # type: ignore[no-untyped-def]
    analyzer = SceneAnalyzer(EventsConfig(freeze_seconds=2))
    image = np.full((360, 640, 3), 100, np.uint8)
    for i in range(40):
        clock[0] = i * 0.25
        image[0, 0, 0] = 100 + i
        assert not analyzer.update(image).is_frozen


def test_exactly_repeated_frame_is_frozen_then_recovers(clock) -> None:  # type: ignore[no-untyped-def]
    analyzer = SceneAnalyzer(EventsConfig(freeze_seconds=2))
    image = np.full((360, 640, 3), 100, np.uint8)
    signals = run(analyzer, clock, image, until=1.0)
    assert not any(s.is_frozen for s in signals)
    assert run(analyzer, clock, image, until=4.0)[-1].is_frozen
    image[0, 0, 0] = 101
    clock[0] += 0.25
    assert not analyzer.update(image).is_frozen


def test_a_covered_lens_is_still_reported(clock) -> None:  # type: ignore[no-untyped-def]
    analyzer = SceneAnalyzer(EventsConfig(obstruction_persist_s=10))
    run(analyzer, clock, textured(), until=30)
    covered = np.full((360, 640, 3), 90, np.uint8)  # a hand, a bag, a spray of paint: no detail
    signals = run(analyzer, clock, covered, until=45)
    assert signals[-1].is_obstructed
    assert not any(s.is_obstructed for s in signals[: int(9 / 0.25)]), "only after 10 s"


def test_a_motion_light_going_off_is_not_a_black_frame(clock) -> None:  # type: ignore[no-untyped-def]
    """The driveway after dark: the light goes off, three dark seconds, then infrared."""
    analyzer = SceneAnalyzer(EventsConfig())
    lit = textured()
    run(analyzer, clock, lit, until=30)
    dark = np.full((360, 640, 3), 5, np.uint8)
    infrared = cv2.cvtColor(cv2.cvtColor(lit, cv2.COLOR_BGR2GRAY), cv2.COLOR_GRAY2BGR)
    signals = run(analyzer, clock, dark, until=33, step=0.2)
    signals += run(analyzer, clock, infrared, until=45, step=0.2)
    assert not any(s.is_black or s.is_obstructed for s in signals)


def test_a_camera_that_stays_dark_is_a_black_frame_not_an_obstruction(clock) -> None:  # type: ignore[no-untyped-def]
    analyzer = SceneAnalyzer(EventsConfig(obstruction_persist_s=3))
    run(analyzer, clock, textured(), until=30)
    signals = run(analyzer, clock, np.full((360, 640, 3), 5, np.uint8), until=40, step=0.2)
    assert signals[-1].is_black
    assert not any(s.is_black for s in signals[: int((scene.BLACK_PERSIST_S - 0.5) / 0.2)])
    assert not any(s.is_obstructed for s in signals), "darkness is no covered lens"


def test_grey_frames_after_a_reconnect_are_not_an_obstruction(clock) -> None:  # type: ignore[no-untyped-def]
    analyzer = SceneAnalyzer(EventsConfig(obstruction_persist_s=3))
    run(analyzer, clock, textured(), until=30)
    analyzer.reset()  # the stream came back
    grey = np.full((360, 640, 3), 128, np.uint8)
    signals = run(analyzer, clock, grey, until=30 + SETTLE_S - 0.5)
    signals += run(analyzer, clock, textured(), until=60)
    assert not any(s.is_obstructed or s.camera_moved for s in signals)


def test_a_stall_in_frames_starts_over_by_itself(clock) -> None:  # type: ignore[no-untyped-def]
    analyzer = SceneAnalyzer(EventsConfig(obstruction_persist_s=3))
    run(analyzer, clock, textured(), until=30)
    clock[0] += 8  # eight seconds without a frame, then smeared ones
    signals = run(analyzer, clock, np.full((360, 640, 3), 128, np.uint8), until=clock[0] + 4)
    assert not any(s.is_obstructed for s in signals)


def test_a_real_knock_is_reported_once_it_has_lasted(clock) -> None:  # type: ignore[no-untyped-def]
    analyzer = SceneAnalyzer(EventsConfig())
    image = textured()
    run(analyzer, clock, image, until=20)
    knocked = cv2.warpAffine(image, np.float32([[1, 0, 60], [0, 1, 20]]), (640, 360),
                             borderMode=cv2.BORDER_REFLECT)
    signals = run(analyzer, clock, knocked, until=30)
    moved_at = [i for i, s in enumerate(signals) if s.camera_moved]
    assert moved_at, "a lasting shift of a tenth of the frame is a move"
    assert moved_at[0] * 0.25 >= scene.MOVE_PERSIST_S - 0.3


def test_a_passing_shake_is_not_a_move(clock) -> None:  # type: ignore[no-untyped-def]
    analyzer = SceneAnalyzer(EventsConfig())
    image = textured()
    run(analyzer, clock, image, until=20)
    shaken = cv2.warpAffine(image, np.float32([[1, 0, 60], [0, 1, 20]]), (640, 360),
                            borderMode=cv2.BORDER_REFLECT)
    signals = run(analyzer, clock, shaken, until=22)  # two seconds of wind, then back
    signals += run(analyzer, clock, image, until=40)
    assert not any(s.camera_moved for s in signals)


def test_a_different_picture_is_not_a_move(clock) -> None:  # type: ignore[no-untyped-def]
    """Night falls, the lights change: nothing correlates, and that is no knock."""
    analyzer = SceneAnalyzer(EventsConfig())
    run(analyzer, clock, textured(1), until=20)
    signals = run(analyzer, clock, textured(2), until=40)
    assert not any(s.camera_moved for s in signals)


def test_a_steady_view_refreshes_the_reference(clock) -> None:  # type: ignore[no-untyped-def]
    analyzer = SceneAnalyzer(EventsConfig())
    run(analyzer, clock, textured(1), until=10)
    first = analyzer._ref
    run(analyzer, clock, textured(1), until=10 + scene.REF_REFRESH_S + 1)
    assert analyzer._ref is not first
