"""Live video: the recorder's H.264 packed as fragmented MP4 and shared between browsers.

The container is checked twice: structurally here, and by ffprobe on real H.264 (produced by the
bundled ffmpeg) to prove that a real demuxer reads every frame with the intended timestamps.
"""

from __future__ import annotations

import json
import struct
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from gorgona.api.hub import EventHub
from gorgona.api.server import create_app
from gorgona.api.state import ApiState
from gorgona.camera.ffmpeg import find_ffmpeg
from gorgona.camera.hd.protocol import MAGIC, MEDIA_HEADER_SIZE, parse_media_header
from gorgona.live import fmp4
from gorgona.live.hd import ENCODERS
from gorgona.live.hub import MAX_QUEUED, LiveStream
from tests.test_api import TOKEN_ENV, _request, _stream, fake_pipeline

SPS = bytes([0x67, 0x4D, 0x40, 0x1E, 0xAA, 0xBB])
PPS = bytes([0x68, 0xEE, 0x3C, 0x80])
SC = b"\x00\x00\x00\x01"


def key_frame(tag: int = 1) -> bytes:
    return SC + SPS + SC + PPS + SC + bytes([0x65, 0x88, tag])


def delta_frame(tag: int = 2) -> bytes:
    return SC + bytes([0x41, 0x9A, tag])


def boxes(data: bytes) -> list[tuple[bytes, bytes]]:
    out, pos = [], 0
    while pos < len(data):
        size, kind = struct.unpack(">I4s", data[pos:pos + 8])
        out.append((kind, data[pos + 8:pos + size]))
        pos += size
    return out


def find(data: bytes, path: list[bytes]) -> bytes:
    for kind, body in boxes(data):
        if kind == path[0]:
            return body if len(path) == 1 else find(body, path[1:])
    raise KeyError(path)


def timing(segment: bytes) -> tuple[int, int, bool]:
    """(decode time, duration, key frame) of a one-frame media segment."""
    tfdt = find(segment, [b"moof", b"traf", b"tfdt"])
    trun = find(segment, [b"moof", b"traf", b"trun"])
    decode_time = struct.unpack(">Q", tfdt[4:12])[0]
    duration, _size, flags = struct.unpack(">III", trun[12:24])
    return decode_time, duration, flags == 0x02000000


class Loop:
    """Stands in for an event loop: runs the callback immediately."""

    def call_soon_threadsafe(self, fn, *args):
        fn(*args)


def drain(sub) -> list[bytes | None]:
    items = []
    while not sub._queue.empty():
        items.append(sub._queue.get_nowait())
    sub._pending = 0
    return items


def push(stream: LiveStream, data: bytes, ms: int, key: bool) -> None:
    stream.push(data, keyframe=key, capture_us=1_000_000_000 + ms * 1000, width=640, height=360)


# -- recorder header ---------------------------------------------------------------------
def test_media_header_carries_key_flag_and_capture_time() -> None:
    fields = [MAGIC, 0, 0, 2, 1, 77, 640, 360, 1_789_624_703, 796_859, 1234]
    header = parse_media_header(struct.pack("<11I", *fields))
    assert len(struct.pack("<11I", *fields)) == MEDIA_HEADER_SIZE
    assert header.keyframe and header.sequence == 77
    assert header.capture_us == 1_789_624_703_796_859
    fields[2] = 1
    assert not parse_media_header(struct.pack("<11I", *fields)).keyframe


# -- container ---------------------------------------------------------------------------
def test_annexb_split_handles_both_start_codes() -> None:
    data = b"\x00\x00\x00\x01\x67\x01\x00\x00\x01\x68\x02\x00\x00\x00\x01\x65\x03"
    assert fmp4.split_annexb(data) == [b"\x67\x01", b"\x68\x02", b"\x65\x03"]


def test_codec_string() -> None:
    assert fmp4.codec_string(SPS) == "avc1.4d401e"


def test_init_segment_describes_the_track() -> None:
    init = fmp4.init_segment(SPS, PPS, 640, 360)
    assert [k for k, _ in boxes(init)] == [b"ftyp", b"moov"]
    stsd = find(init, [b"moov", b"trak", b"mdia", b"minf", b"stbl", b"stsd"])
    avcc = find(stsd[8 + 86:], [b"avcC"])  # past the entry count and avc1's own fields
    assert avcc[1:4] == SPS[1:4]
    assert SPS in avcc and PPS in avcc
    assert find(init, [b"moov", b"mvex", b"trex"])


def test_media_segment_points_at_its_sample() -> None:
    sample = fmp4.sample_from_nals(fmp4.split_annexb(key_frame()))
    assert sample == struct.pack(">I", 3) + b"\x65\x88\x01", "parameter sets are not repeated"
    seg = fmp4.media_segment(5, 9000, 3000, sample, True)
    assert timing(seg) == (9000, 3000, True)
    trun = find(seg, [b"moof", b"traf", b"trun"])
    offset = struct.unpack(">i", trun[8:12])[0]
    assert seg[offset:] == sample


# -- sharing and timing ------------------------------------------------------------------
def test_durations_follow_capture_time_not_arrival() -> None:
    stream = LiveStream("cam")
    sub = stream.subscribe(Loop())
    push(stream, key_frame(), 0, True)
    push(stream, delta_frame(), 60, False)  # frames 60 ms and 180 ms apart,
    push(stream, delta_frame(), 240, False)  # though they all arrived at once
    items = drain(sub)
    assert items[0] == fmp4.init_segment(SPS, PPS, 640, 360)
    assert [timing(s) for s in items[1:]] == [(0, 5400, True), (5400, 16200, False)]


def test_frames_before_the_first_key_frame_are_dropped() -> None:
    stream = LiveStream("cam")
    push(stream, delta_frame(), 0, False)
    push(stream, key_frame(), 100, True)
    push(stream, delta_frame(), 200, False)
    sub = stream.subscribe(Loop())
    segments = drain(sub)[1:]
    assert [timing(s)[2] for s in segments] == [True], "the stream starts at the key frame"


def test_a_new_viewer_starts_at_the_latest_key_frame() -> None:
    stream = LiveStream("cam")
    for i, key in enumerate([True, False, False, True, False, False]):
        push(stream, key_frame() if key else delta_frame(), i * 100, key)
    sub = stream.subscribe(Loop())
    items = drain(sub)
    assert items[0][4:8] == b"ftyp"
    assert [timing(s)[2] for s in items[1:]] == [True, False], "from the last key frame on"
    push(stream, delta_frame(), 600, False)
    assert [timing(s)[0] for s in drain(sub)] == [45000], "and then continues seamlessly"


def test_long_gop_can_join_without_exhausting_the_queue() -> None:
    stream = LiveStream("cam")
    push(stream, key_frame(), 0, True)
    for n in range(1, 162):
        push(stream, delta_frame(), 100 * n, False)
    sub = stream.subscribe(Loop())
    assert not sub.closed
    assert drain(sub)[0][4:8] == b"ftyp"
    push(stream, key_frame(), 16200, True)
    push(stream, delta_frame(), 16300, False)
    assert timing(drain(sub)[0])[2]


def test_a_stall_or_clock_jump_keeps_the_timeline_continuous() -> None:
    stream = LiveStream("cam")
    sub = stream.subscribe(Loop())
    push(stream, key_frame(), 0, True)
    push(stream, delta_frame(), 100, False)
    push(stream, delta_frame(), 60_000, False)  # a minute later: not a one-minute frame
    push(stream, delta_frame(), 60_100, False)
    decode = [timing(s)[:2] for s in drain(sub)[1:]]
    assert decode == [(0, 9000), (9000, 9000), (18000, 9000)]


def test_reconnect_waits_for_a_key_frame_and_continues_the_timeline() -> None:
    stream = LiveStream("cam")
    sub = stream.subscribe(Loop())
    push(stream, key_frame(), 0, True)
    push(stream, delta_frame(), 100, False)
    stream.restart()
    push(stream, delta_frame(), 5000, False)  # a P-frame of the new session: undecodable
    push(stream, key_frame(), 5100, True)
    push(stream, delta_frame(), 5200, False)
    items = [timing(s) for s in drain(sub)[1:]]
    assert items == [(0, 9000, True), (9000, 9000, False), (18000, 9000, True)]


def test_new_parameters_send_a_new_init_segment() -> None:
    stream = LiveStream("cam")
    sub = stream.subscribe(Loop())
    push(stream, key_frame(), 0, True)
    push(stream, delta_frame(), 100, False)
    other_sps = bytes([0x67, 0x64, 0x00, 0x28, 0x01])
    stream.push(SC + other_sps + SC + PPS + SC + bytes([0x65, 0x77]), keyframe=True,
                capture_us=1_000_200_000, width=1280, height=720)
    items = drain(sub)
    assert items[-1] == fmp4.init_segment(other_sps, PPS, 1280, 720)
    assert stream.codec == "avc1.640028"


# Two parameter sets the backyard camera alternates between at dusk: identical except for the
# frame-rate hint in the VUI.
DUSK_SPS_A = bytes.fromhex("674d001e9635c1405ff2cdc0404050000003001000000300a840")
DUSK_SPS_B = bytes.fromhex("674d001e9635c1405ff2cdc04040500000030010000003014840")


def test_a_frame_rate_hint_change_does_not_restart_the_player() -> None:
    assert fmp4.sps_decoding_key(DUSK_SPS_A) != DUSK_SPS_A, "the SPS must actually parse"
    assert fmp4.sps_decoding_key(DUSK_SPS_A) == fmp4.sps_decoding_key(DUSK_SPS_B)

    stream = LiveStream("cam")
    sub = stream.subscribe(Loop())
    for i, sps in enumerate([DUSK_SPS_A, DUSK_SPS_B, DUSK_SPS_A]):
        stream.push(SC + sps + SC + PPS + SC + bytes([0x65, 0x88, i]), keyframe=True,
                    capture_us=i * 100_000, width=640, height=360)
    inits = [c for c in drain(sub) if c and c[4:8] == b"ftyp"]
    assert len(inits) == 1


def _encoded_sps(size: str) -> bytes:
    ffmpeg = _ffmpeg()
    raw = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", f"testsrc=size={size}:rate=10", "-frames:v", "1", "-c:v", _h264(ffmpeg),
         "-f", "h264", "-"],
        capture_output=True, check=True,
    ).stdout
    return next(n for n in fmp4.split_annexb(raw) if fmp4.nal_type(n) == fmp4.NAL_SPS)


def test_a_real_size_change_does_change_the_key() -> None:
    small, large = _encoded_sps("320x180"), _encoded_sps("640x360")
    assert fmp4.sps_decoding_key(small) != small, "the SPS must actually parse"
    assert fmp4.sps_decoding_key(small) != fmp4.sps_decoding_key(large)


def test_an_unparsable_sps_is_compared_whole() -> None:
    assert fmp4.sps_decoding_key(b"\x67\x4d") == b"\x67\x4d"


def test_a_viewer_that_falls_behind_is_dropped() -> None:
    stream = LiveStream("cam")
    sub = stream.subscribe(Loop())
    push(stream, key_frame(), 0, True)
    for i in range(1, MAX_QUEUED + 5):
        push(stream, delta_frame(), i * 100, False)
    items = [sub._queue.get_nowait() for _ in range(sub._queue.qsize())]
    assert items[-1] is None and sub.closed
    assert stream.viewers == 0 or all(s.closed for s in stream._subs)


def test_closing_ends_every_viewer() -> None:
    stream = LiveStream("cam")
    sub = stream.subscribe(Loop())
    stream.close()
    assert drain(sub) == [None]
    late = stream.subscribe(Loop())
    assert drain(late) == [None]


# -- a real demuxer reads it -------------------------------------------------------------
def _ffmpeg() -> str:
    try:
        return find_ffmpeg()
    except Exception:
        pytest.skip("ffmpeg not available")


_H264: dict[str, str | None] = {}


def _h264(ffmpeg: str) -> str:
    """An H.264 encoder that works with this ffmpeg build.

    The shipped (LGPL) build has OpenH264 and the live path probes NVENC/QSV/OpenH264 in that
    order (live/hd.py ENCODERS). Developer and CI builds often lack OpenH264, so the tests also
    accept libx264 there: the point is a real H.264 bitstream, not a particular encoder.
    """
    if ffmpeg not in _H264:
        _H264[ffmpeg] = None
        for name in [*(n for n, _ in ENCODERS), "libx264"]:
            probe = [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                     "-i", "testsrc=size=320x180:rate=10", "-frames:v", "2", "-c:v", name,
                     "-f", "null", "-"]
            try:
                ok = subprocess.run(probe, capture_output=True, timeout=20).returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                ok = False
            if ok:
                _H264[ffmpeg] = name
                break
    encoder = _H264[ffmpeg]
    if encoder is None:
        pytest.skip("no working H.264 encoder in this ffmpeg build")
    return encoder


def test_ffprobe_reads_every_frame_with_capture_timestamps(tmp_path: Path) -> None:
    ffmpeg = _ffmpeg()
    raw = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", "testsrc=size=320x180:rate=10", "-frames:v", "20", "-c:v", _h264(ffmpeg),
         "-g", "8", "-bf", "0", "-bsf:v", "h264_metadata=aud=insert", "-f", "h264", "-"],
        capture_output=True, check=True,
    ).stdout
    # One access unit per recorder packet: split the stream at its access unit delimiters.
    units = [u for u in raw.split(b"\x00\x00\x00\x01\x09") if u]
    frames = [b"\x00\x00\x00\x01\x09" + u for u in units]
    assert len(frames) == 20

    stream = LiveStream("cam")
    sub = stream.subscribe(Loop())
    capture_ms = [0, 100, 180, 300, 400, 520, 600, 700, 800, 900,
                  1000, 1100, 1240, 1300, 1400, 1500, 1600, 1700, 1800, 1900]
    for data, ms in zip(frames, capture_ms, strict=True):
        key = any(fmp4.nal_type(n) == fmp4.NAL_IDR for n in fmp4.split_annexb(data))
        stream.push(data, keyframe=key, capture_us=ms * 1000, width=320, height=180)
    out = tmp_path / "live.mp4"
    out.write_bytes(b"".join(c for c in drain(sub) if c))

    probe = subprocess.run(
        [str(Path(ffmpeg).with_name("ffprobe" + Path(ffmpeg).suffix)), "-v", "error",
         "-select_streams", "v:0", "-show_entries", "frame=pts_time,key_frame",
         "-of", "json", str(out)],
        capture_output=True, text=True, check=True,
    )
    shown = json.loads(probe.stdout)["frames"]
    assert len(shown) == 19, "every frame but the one still held for its duration"
    assert [round(float(f["pts_time"]) * 1000) for f in shown] == capture_ms[:19]
    assert shown[0]["key_frame"] == 1


# -- HTTP endpoint -----------------------------------------------------------------------
@pytest.fixture
def live_api(app_config, data_paths, store, monkeypatch):  # type: ignore[no-untyped-def]
    """(state, app) with auth disabled, as in test_api."""
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    state = ApiState(config=app_config, paths=data_paths, store=store, hub=EventHub(),
                     pipelines={}, detector_device="cpu", detector_provider="onnx-cpu")
    return state, create_app(state)


async def test_live_endpoint_streams_init_then_frames(live_api) -> None:
    api_state, app = live_api
    stream = LiveStream("cam1")
    stream.push(key_frame(), keyframe=True, capture_us=0, width=640, height=360)
    stream.push(delta_frame(), keyframe=False, capture_us=100_000, width=640, height=360)
    pipe = fake_pipeline()
    pipe.live = stream
    api_state.pipelines["cam1"] = pipe

    response, chunks = await _stream(app, "/api/live/cam1", chunks_wanted=2)
    assert response.status_code == 200
    assert response.headers["content-type"] == "video/mp4"
    assert response.headers["x-codec"] == "avc1.4d401e"
    assert chunks[0][4:8] == b"ftyp"
    assert timing(chunks[1])[2], "the first frame a viewer gets is a key frame"
    assert stream.viewers == 0, "the viewer is removed once the browser disconnects"


async def test_live_endpoint_is_404_without_live_video(live_api) -> None:
    api_state, app = live_api
    pipe = fake_pipeline()
    pipe.live = None
    api_state.pipelines["cam1"] = pipe
    response = await _request(app, "/api/live/cam1")
    assert response.status_code == 404


def test_remote_listener_allows_live_video() -> None:
    source = (Path(__file__).resolve().parents[1] / "src" / "gorgona" / "service"
              / "remote.py").read_text(encoding="utf-8")
    assert '"/api/live/"' in source


# -- detection boxes over the video ------------------------------------------------------
def overlay_pipe(age_s: float):
    import threading

    import numpy as np

    from gorgona.core.clock import monotonic
    from gorgona.core.types import BBox, Detection, Track
    from gorgona.pipeline.engine import CameraPipeline

    pipe = CameraPipeline.__new__(CameraPipeline)
    pipe._latest_lock = threading.Lock()
    pipe._latest = SimpleNamespace(width=640, height=360, image=np.zeros((360, 640, 3), "uint8"))
    pipe._last_detections = [Detection("person", 0.876, BBox(10.4, 20, 110, 220))]
    pipe._last_tracks = [
        Track(7, "car", BBox(300, 100, 400, 180), 0.9, 0.0, 0.0, confirmed=True),
        Track(8, "dog", BBox(1, 1, 2, 2), 0.5, 0.0, 0.0, confirmed=False),
    ]
    pipe._overlay_at = monotonic() - age_s
    return pipe


def test_overlay_lists_detections_and_confirmed_tracks() -> None:
    data = overlay_pipe(age_s=0.1).overlay()
    assert (data["width"], data["height"]) == (640, 360)
    assert data["boxes"] == [
        {"label": "person", "text": "person 88%", "box": [10, 20, 110, 220]},
        {"label": "car", "text": "car #7", "box": [300, 100, 400, 180]},
    ]


def test_overlay_drops_boxes_nobody_has_confirmed_lately() -> None:
    assert overlay_pipe(age_s=5.0).overlay()["boxes"] == []


async def test_overlay_endpoint_reports_every_camera(live_api) -> None:
    api_state, app = live_api
    api_state.pipelines["cam1"] = SimpleNamespace(
        overlay=lambda: {"width": 640, "height": 360, "boxes": []})
    api_state.pipelines["cam2"] = fake_pipeline("cam2")  # no overlay support: left out
    response = await _request(app, "/api/overlay")
    assert response.status_code == 200
    assert response.json() == {"cam1": {"width": 640, "height": 360, "boxes": []}}


def test_remote_listener_allows_the_overlay() -> None:
    source = (Path(__file__).resolve().parents[1] / "src" / "gorgona" / "service"
              / "remote.py").read_text(encoding="utf-8")
    assert '"/api/overlay"' in source


# -- HD on demand ------------------------------------------------------------------------
class _HdStream:
    def __init__(self) -> None:
        self.started = 0
        self.stream = LiveStream("cam1:hd")
        self.stream.push(key_frame(), keyframe=True, capture_us=0, width=1920, height=1080)
        self.stream.push(delta_frame(), keyframe=False, capture_us=125_000, width=1920,
                         height=1080)

    @property
    def codec(self):
        return self.stream.codec

    def start(self) -> None:
        self.started += 1

    def subscribe(self, loop):
        return self.stream.subscribe(loop)

    def unsubscribe(self, sub) -> None:
        self.stream.unsubscribe(sub)


async def test_hd_quality_starts_the_on_demand_session(live_api) -> None:
    api_state, app = live_api
    pipe = fake_pipeline()
    pipe.live = LiveStream("cam1")
    pipe.live_hd = _HdStream()
    api_state.pipelines["cam1"] = pipe
    response, chunks = await _stream(app, "/api/live/cam1", params={"quality": "hd"},
                                     chunks_wanted=2)
    assert response.status_code == 200
    assert pipe.live_hd.started == 1
    assert chunks[0][4:8] == b"ftyp"
    assert fmp4.init_segment(SPS, PPS, 1920, 1080) == chunks[0]


async def test_unknown_quality_is_rejected(live_api) -> None:
    api_state, app = live_api
    pipe = fake_pipeline()
    pipe.live = LiveStream("cam1")
    api_state.pipelines["cam1"] = pipe
    response = await _request(app, "/api/live/cam1", params={"quality": "4k"})
    assert response.status_code == 400


# -- limits on open live views -----------------------------------------------------------
async def _hold(app, path: str, params: dict | None = None):  # type: ignore[no-untyped-def]
    """Open a streaming GET and keep it open; returns (status, close) once headers arrive."""
    import asyncio

    from tests.test_api import _scope

    started: asyncio.Future = asyncio.get_running_loop().create_future()
    disconnect = asyncio.Event()
    sent = False

    async def receive():  # type: ignore[no-untyped-def]
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):  # type: ignore[no-untyped-def]
        if message["type"] == "http.response.start" and not started.done():
            started.set_result(message["status"])

    task = asyncio.create_task(app(_scope(path, params, None), receive, send))
    status = await asyncio.wait_for(started, 3.0)

    async def close() -> None:
        disconnect.set()
        await asyncio.wait_for(task, 3.0)
        await asyncio.sleep(0)

    return status, close


def _two_hd_cameras(api_state) -> None:  # type: ignore[no-untyped-def]
    for cam in ("cam1", "cam2"):
        pipe = fake_pipeline()
        pipe.live = LiveStream(cam)
        pipe.live.push(key_frame(), keyframe=True, capture_us=0, width=640, height=360)
        pipe.live_hd = _HdStream()
        api_state.pipelines[cam] = pipe


async def test_a_second_hd_camera_beyond_the_cap_is_refused_until_one_closes(live_api) -> None:
    api_state, app = live_api
    api_state.config.dashboard.max_hd_streams = 1
    _two_hd_cameras(api_state)
    status, close = await _hold(app, "/api/live/cam1", {"quality": "hd"})
    assert status == 200
    refused = await _request(app, "/api/live/cam2", params={"quality": "hd"})
    assert refused.status_code == 429
    assert api_state.pipelines["cam2"].live_hd.started == 0, "no session opened for a refusal"
    await close()
    status2, close2 = await _hold(app, "/api/live/cam2", {"quality": "hd"})
    assert status2 == 200, "the slot is given back when the viewer leaves"
    await close2()


async def test_more_viewers_of_one_hd_camera_do_not_take_more_hd_slots(live_api) -> None:
    api_state, app = live_api
    api_state.config.dashboard.max_hd_streams = 1
    _two_hd_cameras(api_state)
    first, close1 = await _hold(app, "/api/live/cam1", {"quality": "hd"})
    second, close2 = await _hold(app, "/api/live/cam1", {"quality": "hd"})
    assert (first, second) == (200, 200)
    await close1()
    await close2()


async def test_viewers_per_stream_are_capped(live_api) -> None:
    api_state, app = live_api
    api_state.config.dashboard.max_viewers_per_stream = 1
    _two_hd_cameras(api_state)
    status, close = await _hold(app, "/api/live/cam1")
    assert status == 200
    assert (await _request(app, "/api/live/cam1")).status_code == 429
    other, close_other = await _hold(app, "/api/live/cam2")
    assert other == 200, "other cameras are unaffected"
    await close()
    await close_other()
