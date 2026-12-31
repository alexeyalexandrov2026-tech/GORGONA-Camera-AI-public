"""The 1080p still taken for a closer look: the first key frame, decoded, and the session closed.

No recorder and no ffmpeg: the tap's network side and the decoder's subprocess are replaced at
their boundaries, the way test_live_hd.py treats the live HD tap.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any

import cv2
import numpy as np
import pytest

from gorgona.camera.hd import still
from gorgona.camera.hd.still import _KeyFrameTap, capture_still, decode_frame
from gorgona.config.schema import CameraConfig


def camera(**kwargs: Any) -> CameraConfig:
    return CameraConfig(**{"id": "drive", "name": "Driveway", "kind": "hd_vendor",
                           "host": "10.0.0.73", "stream": "sub", **kwargs})


def header(keyframe: bool, codec: str = "hevc") -> SimpleNamespace:
    return SimpleNamespace(media_header=SimpleNamespace(keyframe=keyframe, codec=codec))


# -- keeping the first key frame ----------------------------------------------------------------
def test_frames_before_the_first_key_frame_are_ignored() -> None:
    tap = _KeyFrameTap(camera())
    tap._client = header(keyframe=False)  # type: ignore[assignment]
    tap._feed(b"delta")
    assert not tap.arrived.is_set() and tap.frame is None


def test_the_first_key_frame_is_kept_and_later_ones_are_not() -> None:
    tap = _KeyFrameTap(camera())
    tap._client = header(keyframe=True, codec="hevc")  # type: ignore[assignment]
    tap._feed(b"first")
    tap._client = header(keyframe=True, codec="h264")  # type: ignore[assignment]
    tap._feed(b"second")
    assert tap.arrived.is_set()
    assert (tap.frame, tap.codec) == (b"first", "hevc")


# -- decoding it ----------------------------------------------------------------------------------
def jpeg(width: int = 64, height: int = 36) -> bytes:
    ok, data = cv2.imencode(".jpg", np.full((height, width, 3), 100, np.uint8))
    assert ok
    return data.tobytes()


def test_a_key_frame_is_decoded_by_ffmpeg_with_its_codec(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(still, "find_ffmpeg", lambda: "ffmpeg")

    def run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append({"cmd": cmd, **kwargs})
        return SimpleNamespace(stdout=jpeg(), stderr=b"")

    monkeypatch.setattr(still.subprocess, "run", run)
    image = decode_frame(b"hevc bytes", "hevc")
    assert image is not None and image.shape == (36, 64, 3)
    cmd = calls[0]["cmd"]
    assert cmd[cmd.index("-f") + 1] == "hevc"
    assert cmd[-3:] == ["-f", "mjpeg", "pipe:1"]
    assert calls[0]["input"] == b"hevc bytes"


def test_nothing_decoded_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(still, "find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(still.subprocess, "run",
                        lambda cmd, **kw: SimpleNamespace(stdout=b"", stderr=b"Invalid data"))
    assert decode_frame(b"junk", "hevc") is None


def test_without_ffmpeg_there_is_no_still(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing() -> str:
        raise FileNotFoundError("ffmpeg not found")

    monkeypatch.setattr(still, "find_ffmpeg", missing)
    assert decode_frame(b"x", "hevc") is None


# -- the whole capture ----------------------------------------------------------------------------
class _Tap:
    """Stands in for the main-stream session."""

    instances: list[_Tap] = []
    deliver = True
    fail_open = False

    def __init__(self, cam: CameraConfig) -> None:
        self.cam, self.closed = cam, False
        self.frame: bytes | None = None
        self.codec = ""
        self.arrived = threading.Event()
        _Tap.instances.append(self)

    def open(self) -> None:
        if self.fail_open:
            raise ConnectionError("recorder refused the login")
        if self.deliver:
            self.frame, self.codec = b"key", "hevc"
            self.arrived.set()

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def tap(monkeypatch: pytest.MonkeyPatch) -> type[_Tap]:
    _Tap.instances, _Tap.deliver, _Tap.fail_open = [], True, False
    monkeypatch.setattr(still, "_KeyFrameTap", _Tap)
    return _Tap


def test_the_still_comes_from_the_main_stream(tap: type[_Tap],
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    decoded = np.zeros((1080, 1920, 3), np.uint8)
    monkeypatch.setattr(still, "decode_frame", lambda data, codec: decoded)
    assert capture_still(camera(stream="sub")) is decoded
    session = tap.instances[0]
    assert session.cam.stream == "main", "the sub stream cannot read a plate"
    assert session.closed, "nothing is left running"


def test_no_key_frame_in_time_gives_up_and_closes(tap: type[_Tap]) -> None:
    tap.deliver = False
    assert capture_still(camera(), timeout_s=0.2) is None
    assert tap.instances[0].closed


def test_a_session_that_cannot_open_is_still_closed(tap: type[_Tap]) -> None:
    tap.fail_open = True
    assert capture_still(camera()) is None
    assert tap.instances[0].closed
