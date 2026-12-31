"""The network and power sensor: which link a frozen picture lost, and the PC's power.

Probes and cameras are stand-ins; the verdicts, incidents, notices and history are the real code.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from gorgona.config.schema import NetSenseConfig
from gorgona.live import hub as live_hub
from gorgona.live.hub import LiveStream
from gorgona.obs.health import HEALTH
from gorgona.obs.netprobe import PowerState, WifiLink
from gorgona.service import netsense as ns
from gorgona.service.netsense import (
    CameraReading,
    CameraSample,
    LinkStats,
    NetworkSensor,
    Probes,
    Sample,
    diagnose,
)

CFG = NetSenseConfig(sample_s=10, ping_every_s=2)
GOOD_WIFI = WifiLink(True, "home", 70, 144.0, 144.0, 149)
AC = PowerState(plugged=True, percent=80.0)


def _link(lost: int = 0, sent: int = 5, rtt: float = 4.0) -> LinkStats:
    return LinkStats(sent, lost, [rtt] * (sent - lost))


def _sample(cams: dict[str, CameraSample], *, wifi: WifiLink | None = GOOD_WIFI,
            rec_lost: int = 0, gw_lost: int = 0) -> Sample:
    return Sample(1, _link(rec_lost), _link(gw_lost), _link(), wifi, AC, cams)


def _cam(fps: float = 9.0, usual: float | None = 9.0, state: str = "streaming",
         gap: float = 0.3, detail: str = "") -> CameraSample:
    return CameraSample(state, fps, 150.0, gap, usual, detail)


# -- the verdicts ----------------------------------------------------------------------------------
def test_nothing_wrong_says_nothing() -> None:
    assert diagnose(_sample({"a": _cam(), "b": _cam()}), CFG) == {}


def test_one_slow_or_silent_camera_is_its_own_wireless_link() -> None:
    verdict = diagnose(_sample({"a": _cam(fps=2.0), "b": _cam(), "c": _cam()}), CFG)
    assert verdict["a"].cause == "camera_link" and "2 fps" in verdict["a"].text
    assert set(verdict) == {"a"}
    verdict = diagnose(_sample({"a": _cam(state="reconnecting"), "b": _cam()}), CFG)
    assert verdict["a"].cause == "camera_link" and "sends no video" in verdict["a"].text
    verdict = diagnose(_sample({"a": _cam(gap=6.0), "b": _cam()}), CFG)
    assert verdict["a"].cause == "camera_link", "a long silence is a freeze"


def test_the_pc_side_is_named_first() -> None:
    cams = {"a": _cam(state="reconnecting"), "b": _cam(state="reconnecting")}
    assert diagnose(_sample(cams, wifi=WifiLink(False)), CFG)["a"].cause == "wifi_down"
    assert diagnose(_sample(cams, gw_lost=5), CFG)["b"].cause == "router_down"
    assert diagnose(_sample(cams, rec_lost=5), CFG)["a"].cause == "recorder_down"


def test_weak_wifi_explains_several_cameras_but_not_one() -> None:
    weak = WifiLink(True, "home", 25, 9.0, 9.0, 149)
    both = diagnose(_sample({"a": _cam(fps=2.0), "b": _cam(fps=3.0)}, wifi=weak), CFG)
    assert both["a"].cause == "wifi_weak" and "signal 25%" in both["a"].text
    one = diagnose(_sample({"a": _cam(fps=2.0), "b": _cam()}, wifi=weak), CFG)
    assert one["a"].cause == "camera_link", "the others stream fine over the same Wi-Fi"
    lossy = diagnose(_sample({"a": _cam(fps=2.0), "b": _cam()}, rec_lost=2), CFG)
    assert lossy["a"].cause == "wifi_weak", "lost pings to the recorder are the PC's side"


def test_every_camera_at_once_with_the_recorder_answering_is_the_recorder() -> None:
    cams = {c: _cam(state="reconnecting") for c in "abc"}
    assert {d.cause for d in diagnose(_sample(cams), CFG).values()} == {"recorder_busy"}


def test_a_refused_password_is_not_the_network() -> None:
    cams = {"a": _cam(state="offline", detail="authentication failed — check credentials"),
            "b": _cam()}
    assert diagnose(_sample(cams), CFG)["a"].cause == "auth"


def test_slow_needs_a_known_usual_rate() -> None:
    assert diagnose(_sample({"a": _cam(fps=1.0, usual=None), "b": _cam()}), CFG) == {}


# -- the sensor ------------------------------------------------------------------------------------
class Fake:
    """Probes and cameras the tests steer."""

    def __init__(self) -> None:
        self.rtt: dict[str, float | None] = {"10.0.0.73": 4.0, "10.0.0.1": 2.0, "1.1.1.1": 20.0}
        self.wifi: WifiLink | None = GOOD_WIFI
        self.power: PowerState | None = AC
        self.cameras: dict[str, CameraReading] = {}
        self.frames = {"a": 0, "b": 0}
        self.notices: list[tuple[str, str, str]] = []

    def probes(self) -> Probes:
        return Probes(ping=lambda host: self.rtt.get(host), wifi=lambda: self.wifi,
                      power=lambda: self.power, gateway=lambda host: "10.0.0.1")

    def deliver(self, camera: str, frames: int, gap: float = 0.2, state: str = "streaming") -> None:
        self.frames[camera] += frames
        self.cameras[camera] = CameraReading(state, (self.frames[camera],
                                                     self.frames[camera] * 2000, gap))


@pytest.fixture
def fake() -> Fake:
    return Fake()


@pytest.fixture(autouse=True)
def _clean_health() -> Any:
    yield
    for name in ("net:recorder", "net:wifi", "net:internet", "power"):
        HEALTH.remove(name)


def _sensor(fake: Fake, tmp_path: Path) -> NetworkSensor:
    return NetworkSensor(CFG, ["10.0.0.73"], lambda: dict(fake.cameras), tmp_path,
                         notify=lambda *a: fake.notices.append(a), probes=fake.probes)


def _prime(sensor: NetworkSensor, fake: Fake, cameras: str = "") -> float:
    """A first full sample at t=0: it only notes what each camera has delivered so far."""
    for cam in cameras:
        fake.deliver(cam, 0)
    sensor._last_sample_at = -CFG.sample_s
    sensor.tick(0.0)
    return 0.0


def _run(sensor: NetworkSensor, fake: Fake, start: float, seconds: float,
         per_sample: dict[str, int] | None = None) -> float:
    """Tick every 2 s for ``seconds``; each full sample delivers ``per_sample`` frames."""
    t = start
    while t < start + seconds:
        t += 2.0
        if per_sample and t - sensor._last_sample_at >= CFG.sample_s:
            for cam, frames in per_sample.items():
                fake.deliver(cam, frames)
        sensor.tick(t)
    return t


def _health(name: str) -> dict[str, Any]:
    return {c["name"]: c for c in HEALTH.snapshot()["components"]}[name]


def test_rates_come_from_what_the_recorder_delivered(fake: Fake, tmp_path: Path) -> None:
    sensor = _sensor(fake, tmp_path)
    t = _run(sensor, fake, _prime(sensor, fake, "a"), 10.0, {"a": 90})
    assert t == 10.0
    cam = sensor.status["now"]["cameras"]["a"]
    assert cam["fps"] == 9.0 and cam["kbps"] == 144.0 and cam["problem"] is None
    now = sensor.status["now"]
    assert now["recorder"]["loss_pct"] == 0.0 and now["gateway"]["host"] == "10.0.0.1"
    assert _health("net:recorder")["status"] == "ok"
    assert _health("net:wifi")["status"] == "ok" and "signal 70%" in _health("net:wifi")["detail"]


def test_an_incident_needs_two_bad_samples_and_closes_after_two_good(
        fake: Fake, tmp_path: Path) -> None:
    sensor = _sensor(fake, tmp_path)
    t = _run(sensor, fake, _prime(sensor, fake, "ab"), 10.0, {"a": 90, "b": 90})
    fake.rtt["10.0.0.73"] = None  # the recorder stops answering
    fake.deliver("a", 0, gap=12.0, state="reconnecting")
    fake.deliver("b", 0, gap=12.0, state="reconnecting")
    t = _run(sensor, fake, t, 10.0)
    assert sensor.status["open"] == [], "one bad sample is not yet an incident"
    assert _health("net:recorder")["status"] == "down"
    t = _run(sensor, fake, t, 10.0)
    assert [i["cause"] for i in sensor.status["open"]] == ["recorder_down"]
    fake.rtt["10.0.0.73"] = 4.0
    t = _run(sensor, fake, t, 20.0, {"a": 90, "b": 90})
    status = sensor.status
    assert status["open"] == [] and status["incidents"][0]["cause"] == "recorder_down"
    assert status["incidents"][0]["scope"] == "all"
    saved = (tmp_path / "logs" / "network-incidents.jsonl").read_text(encoding="utf-8")
    assert json.loads(saved.splitlines()[-1])["cause"] == "recorder_down"


def test_power_is_said_at_once_on_every_change(fake: Fake, tmp_path: Path) -> None:
    sensor = _sensor(fake, tmp_path)
    t = _run(sensor, fake, _prime(sensor, fake), 10.0)
    fake.power = PowerState(plugged=False, percent=64.0, seconds_left=3600)
    t = _run(sensor, fake, t, 10.0)
    assert fake.notices[-1][0] == "PC switched to battery" and fake.notices[-1][2] == "high"
    assert "64%" in fake.notices[-1][1] and _health("power")["status"] == "degraded"
    fake.power = PowerState(plugged=False, percent=20.0)
    t = _run(sensor, fake, t, 20.0)
    low = [n for n in fake.notices if n[0] == "PC battery almost empty"]
    assert len(low) == 1 and low[0][2] == "critical", "warned once, not every sample"
    assert _health("power")["status"] == "down"
    fake.power = PowerState(plugged=True, percent=21.0)
    _run(sensor, fake, t, 10.0)
    assert fake.notices[-1][0] == "PC power restored"


def test_a_sleep_is_an_unguarded_stretch_and_says_why(fake: Fake, tmp_path: Path) -> None:
    sensor = _sensor(fake, tmp_path)
    fake.power = PowerState(plugged=False, percent=6.0)
    t = _run(sensor, fake, _prime(sensor, fake), 10.0)
    sensor.tick(t + 5 * 3600)  # the laptop slept for five hours
    title, text, severity = fake.notices[-1]
    assert title == "PC was not guarding for 5 h 0 min" and severity == "high"
    assert "battery" in text and "cameras were not guarded" in text
    assert sensor.status["incidents"][0]["cause"] == "sleep"


def test_the_day_is_kept_on_disk_and_gives_the_usual_rate(
        fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"ms": 1_790_000_000_000}
    monkeypatch.setattr(ns, "wall_ms", lambda: clock["ms"])
    sensor = _sensor(fake, tmp_path)
    t = _prime(sensor, fake, "a")
    for _ in range(12):  # twelve minutes at 9 fps
        for _ in range(6):
            clock["ms"] += 10_000
            t = _run(sensor, fake, t, 10.0, {"a": 90})
    files = list((tmp_path / "logs").glob("netsense-*.jsonl"))
    assert files and len(files[0].read_text(encoding="utf-8").splitlines()) >= 11
    assert sensor._usual("a") == 9.0
    again = _sensor(fake, tmp_path)
    assert len(again.status["history"]) >= 11, "a restart keeps the day's history"
    assert again._usual("a") == 9.0


# -- what the live stream reports ------------------------------------------------------------------
def test_the_live_stream_reports_bytes_and_its_longest_silence(
        monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"t": 100.0}
    monkeypatch.setattr(live_hub, "monotonic", lambda: clock["t"])
    live = LiveStream("cam")
    frame = b"\x00\x00\x00\x01\x09\x10" + b"x" * 100
    for step in (0.1, 0.1, 2.5, 0.1):
        clock["t"] += step
        live.push(frame, keyframe=False, capture_us=int(clock["t"] * 1e6), width=640, height=360)
    frames, size, gap = live.delivery()
    assert frames == 4 and size == 4 * len(frame) and gap == pytest.approx(2.5)
    clock["t"] += 4.0
    assert live.delivery()[2] == pytest.approx(4.0), "a silence counts while it lasts"


def test_one_lost_echo_on_a_weak_wifi_is_not_an_alarm(fake: Fake, tmp_path: Path) -> None:
    sensor = _sensor(fake, tmp_path)
    t = _run(sensor, fake, _prime(sensor, fake), 50.0)
    fake.rtt["10.0.0.73"] = None
    t = _run(sensor, fake, t, 2.0)  # a single echo lost
    fake.rtt["10.0.0.73"] = 4.0
    t = _run(sensor, fake, t, 8.0)
    assert _health("net:recorder")["status"] == "ok"
    fake.rtt["1.1.1.1"] = None
    t = _run(sensor, fake, t, 20.0)  # two internet samples lost
    assert _health("net:internet")["status"] == "ok"
    t = _run(sensor, fake, t, 10.0)  # the third in a row
    assert _health("net:internet")["status"] == "down"
    assert sensor.status["now"]["internet"]["ping_ms"] is None
