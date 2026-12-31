"""HD live video: on-demand session, HEVC -> H.264 conversion, capture times preserved."""

from __future__ import annotations

import subprocess
import threading
import time
from itertools import pairwise
from types import SimpleNamespace

import pytest

import gorgona.live.hd as hd
from gorgona.camera.ffmpeg import find_ffmpeg
from gorgona.live import fmp4
from gorgona.live.hd import HEVC_AUD, HevcToH264, OnDemandLive


def converter(frames: list) -> HevcToH264:
    conv = HevcToH264("cam", lambda unit, key, ts: frames.append((unit, key, ts)), hwaccel=False)
    return conv


# -- capture-time queue ------------------------------------------------------------------
def test_capture_times_follow_the_order_frames_were_fed() -> None:
    out: list = []
    conv = converter(out)
    conv._pending.extend([(100, True), (200, False), (300, False)])
    assert [conv._capture_time(k) for k in (True, False, False)] == [100, 200, 300]


def test_a_key_frame_realigns_after_a_lost_frame() -> None:
    conv = converter([])
    # The encoder lost frame 200; its next output is the key frame fed at 400.
    conv._pending.extend([(100, True), (200, False), (300, False), (400, True), (500, False)])
    assert conv._capture_time(True) == 100
    assert conv._capture_time(False) == 200
    assert conv._capture_time(True) == 400, "skips to the source's own key frame"
    assert conv._capture_time(False) == 500


def test_an_empty_queue_still_moves_time_forward() -> None:
    conv = converter([])
    conv._pending.append((1_000_000, True))
    assert conv._capture_time(True) == 1_000_000
    assert conv._capture_time(False) == 1_100_000


# -- frames from the ffmpeg pipe ---------------------------------------------------------
class _Pipe:
    """Returns the stream in awkward pieces, as a pipe may."""

    def __init__(self, data: bytes, piece: int = 7) -> None:
        self._data = data
        self._piece = piece

    def read(self, n: int) -> bytes:
        chunk, self._data = self._data[:min(n, self._piece)], self._data[min(n, self._piece):]
        return chunk


def flv_tag(kind: int, data: bytes) -> bytes:
    header = bytes([kind]) + len(data).to_bytes(3, "big") + bytes(7)
    return header + data + (11 + len(data)).to_bytes(4, "big")


SPS = bytes([0x67, 0x4D, 0x40, 0x1E, 0x9A])
PPS = bytes([0x68, 0xEE, 0x3C])
IDR = bytes([0x65, 0x88, 0x84])
P_SLICE = bytes([0x41, 0x9A, 0x02])
START = b"\x00\x00\x00\x01"


def test_flv_tags_become_annexb_frames_with_their_capture_times() -> None:
    record = (bytes([1, 0x4D, 0x40, 0x1E, 0xFF, 0xE1]) + len(SPS).to_bytes(2, "big") + SPS
              + b"\x01" + len(PPS).to_bytes(2, "big") + PPS)
    stream = (
        b"FLV\x01\x01\x00\x00\x00\x09" + bytes(4)
        + flv_tag(18, b"onMetaData")  # script data is skipped
        + flv_tag(9, bytes([0x17, 0, 0, 0, 0]) + record)
        + flv_tag(9, bytes([0x17, 1, 0, 0, 0]) + len(IDR).to_bytes(4, "big") + IDR)
        + flv_tag(9, bytes([0x27, 1, 0, 0, 0]) + len(P_SLICE).to_bytes(4, "big") + P_SLICE)
    )
    out: list = []
    conv = converter(out)
    conv._pending.extend([(1, True), (2, False)])
    conv._proc = SimpleNamespace(stdout=_Pipe(stream))
    conv._read()
    assert out == [
        (START + SPS + START + PPS + START + IDR, True, 1),  # parameter sets go with key frames
        (START + P_SLICE, False, 2),
    ]


def test_every_fed_frame_is_closed_by_a_delimiter() -> None:
    written: list[bytes] = []
    conv = converter([])
    conv._proc = SimpleNamespace(stdin=SimpleNamespace(write=written.append))
    conv.feed(b"frame", True, 5)
    assert written == [b"frame" + HEVC_AUD]
    assert (HEVC_AUD[4] >> 1) & 0x3F == 35, "an HEVC access unit delimiter"


# -- session follows its viewers ---------------------------------------------------------
@pytest.mark.parametrize("record", [b"", bytes(5), bytes(6), b"12345\x01\x00\x10"])
def test_truncated_parameters_are_reported(record: bytes) -> None:
    with pytest.raises(ValueError):
        hd._parameter_sets(record)


def test_converter_progress_is_required_on_startup_and_after_frames() -> None:
    conv = converter([])
    conv.started_at = 15.0
    assert conv.output_problem(25, 10) is None
    assert conv.output_problem(26, 10)
    conv.last_output = 24
    assert conv.output_problem(26, 10) is None
    assert conv.output_problem(38, 10)
    conv._reader_done.set()
    assert conv.output_problem(26, 10)


class _FakeTap:
    opened = 0

    def __init__(self, cam, sink) -> None:
        self.sink = sink

    def open(self) -> None:
        _FakeTap.opened += 1

    def close(self) -> None:
        pass

    failure = None


class _FakeConverter:
    def __init__(self, camera_id, on_frame, *, hwaccel) -> None:
        self.alive = True
        self.frames_out = 0
        self.errors = ""

    def start(self) -> None:
        pass

    def stop(self) -> None:
        self.alive = False

    def output_problem(self, now, timeout):
        return None


class Loop:
    def call_soon_threadsafe(self, fn, *args):
        fn(*args)


def wait_until(cond, timeout: float = 3.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met")


@pytest.fixture
def session(monkeypatch):
    monkeypatch.setattr(hd, "_MainStreamTap", _FakeTap)
    monkeypatch.setattr(hd, "HevcToH264", _FakeConverter)
    monkeypatch.setattr(hd, "LINGER_S", 0.3)
    _FakeTap.opened = 0
    cam = SimpleNamespace(id="cam", model_copy=lambda update: SimpleNamespace(
        id="cam", read_timeout_s=10, **update))
    live = OnDemandLive(cam)
    yield live
    live.close()


def test_the_session_runs_only_while_watched(session) -> None:
    assert not session.running, "nothing is opened until somebody watches"
    sub = session.subscribe(Loop())
    wait_until(lambda: _FakeTap.opened == 1 and session.running)
    time.sleep(0.5)
    assert session.running, "a viewer keeps it open past the linger time"
    session.unsubscribe(sub)
    wait_until(lambda: not session.running)


def test_closing_stops_the_session(session) -> None:
    session.subscribe(Loop())
    wait_until(lambda: session.running)
    session.close()
    wait_until(lambda: not session.running)
    assert session.closed


def test_a_failing_session_is_retried(session, monkeypatch) -> None:
    monkeypatch.setattr(hd, "RETRY_S", (0.05,))
    failures = iter(["no media for 11.0s", None, None, None, None, None, None, None])

    class Flaky(_FakeTap):
        @property
        def failure(self):
            return next(failures, None)

    monkeypatch.setattr(hd, "_MainStreamTap", Flaky)
    sub = session.subscribe(Loop())
    wait_until(lambda: _FakeTap.opened >= 2)
    assert session.detail in ("streaming", "no media for 11.0s")
    session.unsubscribe(sub)


# -- the real converter ------------------------------------------------------------------
def _hevc_sample(ffmpeg: str, source: str = "testsrc=size=640x360:rate=10") -> bytes:
    for encoder in ("libx265", "hevc_nvenc", "hevc_qsv", "hevc_amf", "hevc_mf"):
        result = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
             "-i", source, "-frames:v", "30", "-c:v", encoder,
             "-g", "10", "-bf", "0", "-f", "hevc", "-"],
            capture_output=True, check=False, timeout=60,
        )
        if result.returncode == 0 and result.stdout:
            return result.stdout
    pytest.skip("no HEVC encoder to make test input")


def _hevc_frames(data: bytes) -> list[tuple[bytes, bool]]:
    """Split an HEVC byte stream into access units (a new picture starts at first_slice=1)."""
    frames: list[tuple[bytes, bool]] = []
    current = b""
    key = False
    pos = data.find(b"\x00\x00\x01")
    starts = []
    while pos >= 0:
        starts.append(pos - 1 if pos > 0 and data[pos - 1] == 0 else pos)
        pos = data.find(b"\x00\x00\x01", pos + 3)
    starts.append(len(data))
    for begin, end in pairwise(starts):
        nal = data[begin:end]
        header = nal[nal.find(b"\x00\x00\x01") + 3:]
        kind = (header[0] >> 1) & 0x3F
        is_vcl = kind < 32
        first_slice = is_vcl and bool(header[2] & 0x80)
        if (first_slice or kind in (32, 33, 34)) and current and current_has_vcl(current):
            frames.append((current, key))
            current, key = b"", False
        current += nal
        if is_vcl and kind in (16, 17, 18, 19, 20, 21):
            key = True
    if current:
        frames.append((current, key))
    return frames


def current_has_vcl(data: bytes) -> bool:
    pos = data.find(b"\x00\x00\x01")
    while pos >= 0:
        if ((data[pos + 3] >> 1) & 0x3F) < 32:
            return True
        pos = data.find(b"\x00\x00\x01", pos + 3)
    return False


@pytest.mark.parametrize("source", ["testsrc=size=640x360:rate=10", "color=size=320x240:rate=10"])
def test_real_conversion_keeps_every_frame_and_its_time(source: str) -> None:
    try:
        ffmpeg = find_ffmpeg()
        hd.choose_encoder(ffmpeg)
    except Exception:
        pytest.skip("ffmpeg or an H.264 encoder is not available")
    sample = _hevc_sample(ffmpeg, source)
    frames = _hevc_frames(sample)
    assert len(frames) == 30
    out: list = []
    done = threading.Event()

    def got(unit, key, ts):
        out.append((unit, key, ts))
        if len(out) >= len(frames) - 1:  # the last unit waits for a following delimiter
            done.set()

    conv = HevcToH264("cam", got, hwaccel=False)
    conv.start()
    try:
        for i, (data, key) in enumerate(frames):
            conv.feed(data, key, 1_000_000 * 100 + i * 100_000)
        conv._proc.stdin.flush()
        assert done.wait(30), f"only {len(out)} frames came back: {conv.errors}"
    finally:
        conv.stop()
    assert [ts for _, _, ts in out] == [1_000_000 * 100 + i * 100_000 for i in range(len(out))]
    keys_in = [i for i, (_, key) in enumerate(frames) if key][: len(out)]
    keys_out = [i for i, (_, key, _) in enumerate(out) if key]
    assert keys_out == [k for k in keys_in if k < len(out)], "key frames stay on the source's"
    nals = fmp4.split_annexb(out[0][0])
    assert any(fmp4.nal_type(n) == fmp4.NAL_SPS for n in nals), "H.264 with its parameters"
