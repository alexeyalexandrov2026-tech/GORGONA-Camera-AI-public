"""Camera sources other than the NVR's own protocol: the factory and every adapter it builds.

None of these touch a network or a real ffmpeg: the ffmpeg probe/reader and HTTP calls are
replaced at their boundary. The synthetic camera is tested for real - every other suite that
leans on it assumes it renders what its docstring promises.
"""

from __future__ import annotations

import base64
import hashlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest
import requests
from pydantic import SecretStr

from gorgona.camera import onvif as onvif_mod
from gorgona.camera import standard as standard_mod
from gorgona.camera.base import CameraSource, SourceInfo
from gorgona.camera.hd.source import HdVendorSource
from gorgona.camera.onvif import OnvifSource, _ws_security
from gorgona.camera.registry import build_source
from gorgona.camera.standard import FfmpegNetworkSource, SnapshotSource, _rtsp_url
from gorgona.camera.synthetic import Sprite, SyntheticScene, SyntheticSource
from gorgona.config.schema import CameraConfig
from gorgona.core.errors import CameraConnectError, CameraError, ConfigError
from gorgona.core.types import Frame

ROOT = Path(__file__).resolve().parents[1]


def cam(**kwargs: Any) -> CameraConfig:
    base: dict[str, Any] = {"id": "cam1", "name": "Cam", "kind": "rtsp", "host": "10.0.0.5"}
    base.update(kwargs)
    return CameraConfig(**base)


# -- the base class ---------------------------------------------------------------------------
class _Recorder(CameraSource):
    def __init__(self) -> None:
        super().__init__("x")
        self.calls: list[str] = []

    def open(self) -> None:
        self.calls.append("open")

    def read(self) -> Frame | None:
        return None

    def close(self) -> None:
        self.calls.append("close")


def test_a_source_used_with_with_is_opened_and_closed() -> None:
    source = _Recorder()
    with source as same:
        assert same is source
    assert source.calls == ["open", "close"]


def test_a_source_that_cannot_share_its_stream_says_so() -> None:
    source = _Recorder()
    assert source.attach_live(object()) is False
    assert source.info == SourceInfo(transport="unknown")


# -- the factory ------------------------------------------------------------------------------
@pytest.mark.parametrize(("kind", "extra", "expected"), [
    ("hd_vendor", {}, HdVendorSource),
    ("rtsp", {}, FfmpegNetworkSource),
    ("mjpeg", {"url": "http://10.0.0.5/video"}, FfmpegNetworkSource),
    ("file", {"url": "clip.mp4"}, FfmpegNetworkSource),
    ("snapshot", {}, SnapshotSource),
    ("onvif", {}, OnvifSource),
])
def test_each_kind_builds_its_adapter(kind: str, extra: dict[str, Any], expected: type) -> None:
    source = build_source(cam(kind=kind, **extra))
    assert type(source) is expected
    assert source.camera_id == "cam1"


def _install_with_sprites(root: Path) -> Path:
    """A minimal install tree: sprites are install artefacts (*.png is gitignored), not source."""
    sprites = root / "models" / "sprites"
    sprites.mkdir(parents=True)
    for name in ("person.png", "car.png"):
        cv2.imwrite(str(sprites / name), np.full((40, 20, 4), 200, np.uint8))
    return root


def test_a_synthetic_camera_takes_sprites_from_the_install_and_night_from_its_id(
        tmp_path: Path) -> None:
    root = _install_with_sprites(tmp_path)
    day = build_source(CameraConfig(id="yard", name="Y", kind="synthetic", target_fps=5),
                       root=root)
    night = build_source(CameraConfig(id="yard-night", name="N", kind="synthetic"), root=root)
    assert isinstance(day, SyntheticSource) and isinstance(night, SyntheticSource)
    assert day.info.extra["night_mode"] is False
    assert night.info.extra["night_mode"] is True
    assert day._scene.fps == 5
    assert {s.label for s in day._scene.sprites} == {"person", "car"}


def test_an_unknown_kind_is_a_configuration_error() -> None:
    config = cam()
    config.kind = "carrier-pigeon"  # type: ignore[assignment]
    with pytest.raises(ConfigError):
        build_source(config)


# -- the synthetic camera ---------------------------------------------------------------------
def small(**kwargs: Any) -> SyntheticSource:
    scene = SyntheticScene(width=160, height=90, fps=1000.0, **kwargs)
    return SyntheticSource("synth", scene=scene)


def test_the_same_seed_draws_the_same_scene() -> None:
    a, b = small(seed=7), small(seed=7)
    assert a._bg.shape == (90, 160, 3)
    assert np.array_equal(a._bg, b._bg)


def test_frames_are_numbered_and_every_thirtieth_is_a_key_frame() -> None:
    source = small()
    source.open()
    frames = [source.read() for _ in range(31)]
    assert [f.seq for f in frames if f] == list(range(1, 32))
    assert [f.seq for f in frames if f and f.is_keyframe] == [1, 31]
    assert frames[0] is not None and frames[0].image.shape == (90, 160, 3)


def test_night_mode_is_grey_and_darker() -> None:
    day, night = small(seed=3), small(seed=3, night_mode=True)
    day.open()
    night.open()
    day_frame, night_frame = day.read(), night.read()
    assert day_frame is not None and night_frame is not None
    image = night_frame.image
    assert np.array_equal(image[:, :, 0], image[:, :, 1])
    assert np.array_equal(image[:, :, 1], image[:, :, 2])
    assert image.mean() < day_frame.image.mean()


def test_a_closed_camera_hands_out_nothing() -> None:
    source = small()
    source.open()
    source.close()
    assert source.read() is None


def test_a_sprite_with_alpha_is_blended_where_it_is_opaque() -> None:
    source = small(vegetation=False)
    sprite = np.zeros((20, 20, 4), np.uint8)
    sprite[:, :, 2] = 255  # red
    sprite[5:15, 5:15, 3] = 255  # opaque only in the middle
    frame = np.zeros((90, 160, 3), np.uint8)
    source._composite_sprite(frame, Sprite(sprite, "person", 10.0, 5.0, 0.8), 0.5)
    red = frame[:, :, 2] == 255
    assert red.any(), "the opaque middle is drawn"
    assert red.sum() < frame.shape[0] * frame.shape[1], "the transparent edge is not"


def test_sprites_are_loaded_from_a_folder(tmp_path: Path) -> None:
    cv2.imwrite(str(tmp_path / "person.png"), np.full((40, 20, 4), 200, np.uint8))
    source = SyntheticSource("synth", scene=SyntheticScene(width=160, height=90),
                             sprites_dir=tmp_path)
    assert [s.label for s in source._scene.sprites] == ["person"]


def test_missing_sprites_are_reported_not_silently_skipped(
        tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    cv2.imwrite(str(tmp_path / "person.png"), np.full((40, 20, 4), 200, np.uint8))
    with caplog.at_level("WARNING"):
        SyntheticSource("synth", scene=SyntheticScene(width=160, height=90), sprites_dir=tmp_path)
    assert "car.png" in caplog.text and "person.png" not in caplog.text


def test_the_synthetic_camera_describes_itself() -> None:
    info = small(night_mode=True).info
    assert (info.transport, info.width, info.height) == ("synthetic", 160, 90)
    assert info.extra == {"night_mode": True, "missing_sprites": ["person", "car"]}


# -- RTSP / MJPEG / file through ffmpeg ---------------------------------------------------------
def test_an_rtsp_url_is_built_from_host_and_credentials() -> None:
    assert _rtsp_url(cam()) == "rtsp://10.0.0.5:554/"
    with_login = cam(username=SecretStr("test-operator"), password=SecretStr("pw"))
    assert _rtsp_url(with_login) == "rtsp://test-operator:pw@10.0.0.5:554/"
    escaped = cam(username=SecretStr("a@b"), password=SecretStr("a:b#/%"))
    assert _rtsp_url(escaped) == "rtsp://a%40b:a%3Ab%23%2F%25@10.0.0.5:554/"
    assert _rtsp_url(cam(url="rtsp://other/stream")) == "rtsp://other/stream"


def test_ffmpeg_is_told_how_to_reach_each_kind() -> None:
    rtsp = FfmpegNetworkSource(cam(transport="udp", read_timeout_s=2.5, hwaccel="cuda"))
    assert rtsp._pre_input_args() == ["-hwaccel", "cuda", "-rtsp_transport", "udp",
                                      "-timeout", "2500000"]
    looped = FfmpegNetworkSource(cam(kind="file", url="clip.mp4"))
    assert looped._pre_input_args() == ["-re", "-stream_loop", "-1"]
    assert looped._input_url() == "clip.mp4"


def test_an_mjpeg_camera_without_a_url_cannot_be_opened() -> None:
    source = FfmpegNetworkSource(cam(kind="mjpeg", url="http://x/v"))
    source._cam = source._cam.model_copy(update={"url": None})
    with pytest.raises(CameraConnectError):
        source._input_url()


class _Reader:
    def __init__(self, camera_id: str, args: list[str], w: int, h: int,
                 read_timeout: float) -> None:
        self.args, self.size = args, (w, h)
        self.alive, self._q, self.stderr_tail = True, [], ""
        self.started = self.stopped = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def read(self) -> str:
        return "frame"


def test_opening_probes_the_stream_then_starts_the_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(standard_mod, "probe_stream",
                        lambda url, timeout, extra_input: (640, 360, 12.5, "h264"))
    monkeypatch.setattr(standard_mod, "FfmpegRawReader", _Reader)
    source = FfmpegNetworkSource(cam(hwaccel="cuda"))
    source.open()
    info = source.info
    assert (info.codec, info.width, info.height, info.decoder) == ("h264", 640, 360,
                                                                   "ffmpeg/nvdec")
    reader = source._reader
    assert isinstance(reader, _Reader) and reader.started
    assert reader.args[-2:] == ["-i", "rtsp://10.0.0.5:554/"]
    assert source.read() == "frame"
    source.close()
    assert reader.stopped and source._reader is None


def test_a_failed_probe_is_a_connection_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        raise CameraError("no stream")

    monkeypatch.setattr(standard_mod, "probe_stream", fail)
    with pytest.raises(CameraConnectError, match="probe failed"):
        FfmpegNetworkSource(cam()).open()


def test_reading_an_unopened_or_dead_stream_raises() -> None:
    source = FfmpegNetworkSource(cam())
    with pytest.raises(CameraConnectError):
        source.read()
    dead = _Reader("x", [], 1, 1, 1.0)
    dead.alive, dead.stderr_tail = False, "Connection refused"
    source._reader = dead  # type: ignore[assignment]
    with pytest.raises(CameraError, match="Connection refused"):
        source.read()


# -- HTTP snapshots -----------------------------------------------------------------------------
class _Response:
    def __init__(self, content: bytes, status: int = 200) -> None:
        self.content, self.status = content, status

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise requests.HTTPError(str(self.status))


def jpeg(w: int = 32, h: int = 24) -> bytes:
    ok, data = cv2.imencode(".jpg", np.full((h, w, 3), 120, np.uint8))
    assert ok
    return data.tobytes()


def test_a_snapshot_camera_fetches_and_decodes_jpegs() -> None:
    source = SnapshotSource(cam(kind="snapshot", snapshot_interval_s=0.01))
    source._session.get = lambda url, timeout, allow_redirects: _Response(jpeg())  # type: ignore[method-assign]
    source.open()
    assert (source.info.width, source.info.height) == (32, 24)
    frame = source.read()
    assert frame is not None and frame.seq == 1 and frame.image.shape == (24, 32, 3)
    source.close()
    assert source.read() is None


def test_a_snapshot_camera_that_answers_nothing_cannot_be_opened() -> None:
    source = SnapshotSource(cam(kind="snapshot"))
    source._session.get = lambda url, timeout, allow_redirects: _Response(b"", 500)  # type: ignore[method-assign]
    with pytest.raises(CameraConnectError):
        source.open()


def test_a_snapshot_camera_logs_in_only_when_given_credentials() -> None:
    assert SnapshotSource(cam(kind="snapshot"))._session.auth is None
    with_login = SnapshotSource(cam(kind="snapshot", username=SecretStr("u"),
                                    password=SecretStr("p")))
    assert with_login._session.auth == ("u", "p")
    assert with_login._url == "http://10.0.0.5:80/snapshot.jpg"


# -- ONVIF ---------------------------------------------------------------------------------------
def test_the_ws_security_digest_is_what_the_standard_says(monkeypatch: pytest.MonkeyPatch) -> None:
    """Base64(SHA1(nonce + created + password)) - a slip here fails every login, silently."""
    nonce = bytes(range(16))
    created = datetime(2026, 9, 22, 10, 30, tzinfo=UTC)
    monkeypatch.setattr(onvif_mod.os, "urandom", lambda n: nonce)

    class _Clock:
        @staticmethod
        def now(tz: Any) -> datetime:
            return created

    monkeypatch.setattr(onvif_mod, "datetime", _Clock)
    assert "<Username>a&amp;b</Username>" in _ws_security("a&b", "test")
    header = _ws_security("test-operator", "secret")
    stamp = "2026-09-22T10:30:00Z"
    digest = base64.b64encode(hashlib.sha1(nonce + stamp.encode() + b"secret").digest()).decode()
    assert "<Username>test-operator</Username>" in header
    assert f">{digest}</Password>" in header
    assert f">{base64.b64encode(nonce).decode()}</Nonce>" in header
    assert f">{stamp}</Created>" in header


def test_the_stream_address_is_asked_for_on_each_known_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[str] = []

    def post(url: str, **kwargs: Any) -> requests.Response:
        asked.append(url)
        if url.endswith("/onvif/Media"):
            assert b"Profile_1" in kwargs["data"] or b"GetProfiles" in kwargs["data"]
            return _soap_reply('<tt:Uri xmlns:tt="urn:tt">rtsp://10.0.0.5/live</tt:Uri>')
        raise requests.ConnectionError("no")

    monkeypatch.setattr(onvif_mod.requests, "post", post)
    source = OnvifSource(cam(kind="onvif"))
    assert source._resolve_rtsp() == "rtsp://10.0.0.5/live"
    assert asked == ["http://10.0.0.5:80/onvif/media_service"] * 2 + [
        "http://10.0.0.5:80/onvif/Media"] * 2


def test_no_answer_on_any_path_is_a_connection_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def post(url: str, **kwargs: Any) -> None:
        raise requests.ConnectionError("no")

    monkeypatch.setattr(onvif_mod.requests, "post", post)
    with pytest.raises(CameraConnectError):
        OnvifSource(cam(kind="onvif"))._resolve_rtsp()


@pytest.mark.parametrize(("resolved", "expected"), [
    ("rtsp://10.0.0.5/live", "rtsp://u:p@10.0.0.5/live"),
    ("rtsp://x:y@10.0.0.5/live", "rtsp://x:y@10.0.0.5/live"),
])
def test_credentials_are_added_to_the_stream_address_only_when_missing(
    monkeypatch: pytest.MonkeyPatch, resolved: str, expected: str
) -> None:
    opened: list[str] = []

    class _Delegate:
        def __init__(self, config: CameraConfig) -> None:
            opened.append(config.url or "")
            self.info = SourceInfo(transport="rtsp")

        def open(self) -> None:
            pass

        def read(self) -> str:
            return "frame"

        def close(self) -> None:
            opened.append("closed")

    monkeypatch.setattr(onvif_mod, "FfmpegNetworkSource", _Delegate)
    source = OnvifSource(cam(kind="onvif", username=SecretStr("u"), password=SecretStr("p")))
    monkeypatch.setattr(source, "_resolve_rtsp", lambda: resolved)
    source.open()
    assert opened == [expected]
    assert source.read() == "frame"
    assert source.info.transport == "rtsp"
    source.close()
    assert opened[-1] == "closed"
    assert source.info.transport == "onvif"


def test_an_unopened_onvif_source_cannot_be_read() -> None:
    with pytest.raises(CameraConnectError):
        OnvifSource(cam(kind="onvif")).read()


def test_decoder_shutdown_waits_for_readers_before_closing_pipes() -> None:
    from unittest.mock import Mock

    from gorgona.camera.ffmpeg import FfmpegRawReader

    events: list[str] = []
    decoder = FfmpegRawReader("rtsp", [], 8, 8)
    proc = Mock()
    proc.poll.return_value = None
    proc.terminate.side_effect = lambda: events.append("terminate")
    proc.wait.side_effect = lambda timeout: events.append("exit")
    proc.stdin = None
    proc.stdout.close.side_effect = lambda: events.append("stdout")
    proc.stderr.close.side_effect = lambda: events.append("stderr")
    decoder._proc = proc
    decoder._reader = Mock(join=lambda timeout: events.append("frames"))
    decoder._stderr_thread = Mock(join=lambda timeout: events.append("errors"))
    decoder.stop()
    decoder.stop()
    assert events == ["terminate", "exit", "frames", "errors", "stdout", "stderr"]
    assert not decoder.alive


@pytest.mark.parametrize("kind,url", [
    ("rtmp", "rtmps://{host}:443/live/input"), ("srt", "srt://{host}:9000?mode=caller")
])
def test_gateway_streams(kind: str, url: str) -> None:
    assert FfmpegNetworkSource(cam(kind=kind, url=url))._input_url() == url
    for bad in ("file:///local", "rtmp://other/live", "srt://{host}:9000?mode=listener"):
        with pytest.raises(ValueError):
            cam(kind=kind, url=bad)


def test_usb_capture_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    released = []

    class Capture:
        def __init__(self, index: int, backend: int) -> None:
            assert index == 2

        def isOpened(self) -> bool:
            return True

        def read(self) -> tuple[bool, Any]:
            return True, np.zeros((12, 16, 3), dtype=np.uint8)

        def release(self) -> None:
            released.append(True)

    monkeypatch.setattr(cv2, "VideoCapture", Capture)
    source = build_source(cam(kind="usb", channel=2))
    source.open()
    frame = source.read()
    assert frame is not None and frame.seq == 1 and source.info.width == 16
    source.close()
    source.close()
    assert released == [True]


def _soap_reply(body: str) -> requests.Response:
    reply = requests.Response()
    reply.status_code = 200
    reply._content = body.encode()
    reply._content_consumed = True
    return reply


@pytest.mark.parametrize("available", [True, False])
def test_max_fps_is_only_from_matching_encoder_options(monkeypatch, available):
    def post(url: str, **kwargs: Any) -> requests.Response:
        data = kwargs["data"]
        if b"GetProfiles" in data:
            return _soap_reply('<Profiles token="cam"><VideoEncoderConfiguration>'
                               '<Encoding>H264</Encoding><RateControl>'
                               '<FrameRateLimit>25</FrameRateLimit></RateControl>'
                               '</VideoEncoderConfiguration></Profiles>')
        if b"GetStreamUri" in data:
            return _soap_reply("<Uri>rtsp://10.0.0.5/live</Uri>")
        assert b"GetVideoEncoderConfigurationOptions" in data and b">cam<" in data
        if not available:
            raise requests.Timeout()
        return _soap_reply('<Options xmlns="urn:test"><JPEG><FrameRateRange><Max>90</Max>'
                           '</FrameRateRange></JPEG><H264><FrameRateRange><Max>60</Max>'
                           '</FrameRateRange></H264></Options>')

    monkeypatch.setattr(onvif_mod.requests, "post", post)
    source = OnvifSource(cam(kind="onvif"))
    assert source._resolve_rtsp() == "rtsp://10.0.0.5/live"
    assert source._rates["encoder_limit_fps"] == 25
    assert source._rates.get("max_fps") == (60 if available else None)


def test_onvif_profiles_and_camera_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    def post(url: str, **kwargs: Any) -> requests.Response:
        assert not kwargs["allow_redirects"]
        if b"GetProfiles" in kwargs["data"]:
            return _soap_reply('<Profiles token="vendor_02"/>')
        assert b"vendor_02" in kwargs["data"]
        return _soap_reply("<Uri>" + uri + "</Uri>")

    monkeypatch.setattr(onvif_mod.requests, "post", post)
    uri = "rtsp://10.0.0.5/live?a=1&amp;b=2"
    assert OnvifSource(cam(kind="onvif"))._resolve_rtsp().endswith("?a=1&b=2")
    uri = "rtsp://other.invalid/live"
    with pytest.raises(CameraConnectError):
        OnvifSource(cam(kind="onvif"))._resolve_rtsp()
