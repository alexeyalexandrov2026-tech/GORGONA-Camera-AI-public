"""Offline fault-injection checks for service startup, runtime changes and shutdown."""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pydantic import ValidationError

from gorgona.config.loader import load_config
from gorgona.config.schema import (
    AppConfig,
    CameraConfig,
    NetSenseConfig,
    QuietHours,
    SecurityConfig,
)
from gorgona.core.clock import RateEstimator, wall_ms
from gorgona.core.types import Event, EventType, Severity
from gorgona.service.guardian import HeartbeatWatch, health_problem
from gorgona.service.netsense import NetworkSensor
from gorgona.service.security import SecurityState
from gorgona.service.supervisor import rules_version


@pytest.mark.parametrize("fault", ["pathlib.Path.write_text", "os.replace"])
def test_mode_is_not_published_before_commit(tmp_path: Path, fault: str) -> None:
    path = tmp_path / "security.json"
    security = SecurityState(path, SecurityConfig())
    security.set_mode("away")
    original = security.snapshot()
    with patch(fault, side_effect=OSError("read only")), pytest.raises(OSError):
        security.set_mode("off")
    assert security.snapshot() == original
    assert security.effective() == "away"
    assert SecurityState(path, SecurityConfig()).snapshot() == original


@pytest.mark.parametrize("contents", ["[]", "null", '{"mode":"away","changed_wall_ms":1e500}'])
def test_corrupt_security_file_uses_default(tmp_path: Path, contents: str) -> None:
    path = tmp_path / "security.json"
    path.write_text(contents)
    state = SecurityState(path, SecurityConfig(default_mode="home"))
    assert state.mode == "home"
    assert state.snapshot()["load_warning"]
    state.set_mode("away")
    assert state.snapshot()["load_warning"] is None


def test_bad_history_does_not_hide_valid_samples(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    now = wall_ms()
    day = time.strftime("%Y%m%d", time.localtime(now / 1000))
    (logs / f"netsense-{day}.jsonl").write_text(
        '{"t":"NaN"}\n' + json.dumps({"t": now, "cams": {"bad": []}}) + "\n" +
        json.dumps({"t": now, "cams": {"a": [8, 10]}}))
    (logs / "network-incidents.jsonl").write_text(
        "corrupt\n" + json.dumps({"scope": "all", "cause": "power",
                                   "text": "restored", "start_ms": now - 2, "end_ms": now}))
    sensor = NetworkSensor(NetSenseConfig(), [], dict, tmp_path)
    assert sensor.status["history"] == [{"t": now, "cams": {"a": [8, 10]}}]
    assert sensor.status["incidents"][0]["cause"] == "power"


def test_parent_config_does_not_pin_child_settings(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("CAMERA_USERNAME", raising=False)
    d = tmp_path / "config"
    d.mkdir()
    env = d / ".env"
    env.write_text("CAMERA_USERNAME=before")
    load_config(root=tmp_path, inject_secrets=False)
    assert "CAMERA_USERNAME" not in os.environ
    env.write_text("CAMERA_USERNAME=after")
    with patch.dict(os.environ):
        load_config(root=tmp_path)
        assert os.environ["CAMERA_USERNAME"] == "after"
    with patch.dict(os.environ, {"CAMERA_USERNAME": "explicit"}):
        load_config(root=tmp_path)
        assert os.environ["CAMERA_USERNAME"] == "explicit"


def test_first_heartbeat_and_later_loss(tmp_path: Path) -> None:
    assert health_problem(tmp_path, 42, 100, 280) is None
    assert health_problem(tmp_path, 42, 100, 400)
    watch = HeartbeatWatch()
    assert health_problem(tmp_path, 42, 100, 280, watch=watch) is None
    (tmp_path / "heartbeat.json").write_text(
        json.dumps({"pid": 42, "time": 277, "analysis_age": 45}))
    assert health_problem(tmp_path, 42, 100, 280, timeout_s=40)
    assert health_problem(tmp_path, 42, 100, 280, timeout_s=50, watch=watch) is None
    assert watch.confirmed
    (tmp_path / "heartbeat.json").write_text("invalid")
    assert health_problem(tmp_path, 42, 100, 281, watch=watch)


def test_rule_id_includes_camera_role_and_inference_settings() -> None:
    cfg = AppConfig(cameras=[CameraConfig(id="cam", name="test", kind="synthetic")])
    original = rules_version(cfg)
    cfg.cameras[0].role = "private"
    edited = rules_version(cfg)
    assert original != edited
    cfg.ai.conf_threshold = 0.77
    assert edited != rules_version(cfg)


@pytest.mark.parametrize("invalid", ["25:64", "24:00", "8:60", "88:66", "9", "10:0", "-1:00"])
def test_clock_boundary(invalid: str) -> None:
    with pytest.raises(ValidationError):
        SecurityConfig(briefing_at=invalid)
    with pytest.raises(ValidationError):
        QuietHours(start=invalid)
    assert SecurityConfig(night_end="7:00").night_end == "07:00"
    assert QuietHours.model_validate({"start": 1439}).start == "23:59"


def test_replay_clock_ignores_late_tick() -> None:
    rate = RateEstimator(alpha=1)
    assert [rate.tick(t) for t in (10, 10.5, 10.4, 11)] == [0, 2, 2, 2]


def test_metadata_published_by_value() -> None:
    event = Event("cam", "cam", EventType.PERSON_DETECTED, Severity.HIGH, 1,
                  metadata={"extra": [{"number": 1}]})
    published = event.to_dict()
    event.metadata["extra"][0]["number"] = 2
    assert published["metadata"]["extra"][0]["number"] == 1


def test_startup_fences_interrupted_recordings_and_shutdown_is_once(tmp_path: Path) -> None:
    from gorgona.service.supervisor import Supervisor

    cfg = AppConfig(root=tmp_path, cameras=[])
    cfg.ai.enabled = False
    cfg.ai.closer_look = False
    cfg.dashboard.port = 8768
    cfg.cloud.enabled = True
    with patch("gorgona.service.supervisor.setup_logging"):
        sup = Supervisor(cfg)
    now = wall_ms()
    event = Event("cam", "cam", EventType.PERSON_DETECTED, Severity.HIGH, now - 15000)
    from gorgona.storage.db import EventStore

    previous = EventStore(sup.paths.db_path, cloud_sync=True)
    try:
        previous.insert(event, now - 15000)
    finally:
        previous.close()
    # Stop before opening any listeners or interacting with the environment.
    detector = Mock()
    sup._detector = detector
    sup._watchdog_thread = Mock()
    try:
        with patch.object(sup, "_start_api", side_effect=RuntimeError("fence")), \
                pytest.raises(RuntimeError, match="fence"):
            sup.start()
        row = sup._store.get(event.event_id)
        assert row["status"] == "closed" and row["metadata"]["interrupted"]
        assert row["ended_wall_ms"] >= now
        assert sup._store.cloud_pending(1)[0]["payload"]["status"] == "closed"
        new = Event("cam", "cam", EventType.PERSON_DETECTED, Severity.HIGH, now)
        sup._store.insert(new, now)
        assert sup._store.get(new.event_id)["status"] == "active"
        with patch("shutil.disk_usage", return_value=SimpleNamespace(free=0)):
            assert not sup._recorder._can_record()
        with patch("shutil.disk_usage", return_value=SimpleNamespace(free=10**12)):
            assert sup._recorder._can_record()
        assert sup._dispatcher._routes[0].notifier._dashboard_port == 8768
    finally:
        sup.stop()
        sup.stop()
    detector.stop.assert_called_once()
    sup._watchdog_thread.join.assert_called_once()


def test_saved_mjpeg_probe_and_reload_share_the_address(tmp_path: Path, monkeypatch) -> None:
    from gorgona.service.control import CameraController

    folder = tmp_path / "config"
    folder.mkdir()
    monkeypatch.setenv("CAMERA_CAM_USERNAME", "a/b")
    monkeypatch.setenv("CAMERA_CAM_PASSWORD", "пар@#")
    (folder / "gorgona.yaml").write_text(
        'cameras: [{id: cam, name: Cam, kind: mjpeg, host: example.org, http_port: 8899, '
        'url: "http://{user}:{password}@{host}:8899/frame"}]')
    cfg = load_config(root=tmp_path)
    control = CameraController(SimpleNamespace(_cfg=cfg))
    with patch("gorgona.camera.registry.build_source") as build, \
            patch("gorgona.service.control._probe_source"):
        control.test({"id": "cam", "host": "example.org", "kind": "mjpeg"}, None, None)
    probed = build.call_args.args[0]
    assert probed.url == cfg.cameras[0].url
    assert "a%2Fb:" in probed.url and "%40%23@" in probed.url
    assert probed.http_port == 8899
    with pytest.raises(ValidationError):
        CameraConfig(id="a", kind="mjpeg", name="a", host="example.org")


def test_sensor_changes_host_and_clears_old_samples(tmp_path: Path) -> None:
    from gorgona.service.netsense import Probes

    ping = Mock(return_value=2)
    gateway = Mock(return_value=None)
    probes = Probes(ping=ping, wifi=lambda: None, power=lambda: None, gateway=gateway)
    sensor = NetworkSensor(NetSenseConfig(), [], dict, tmp_path, probes=lambda: probes)
    sensor.tick(0)
    sensor.update_hosts(["one", "one"])
    sensor.tick(1)
    ping.assert_called_once_with("one")
    sensor.update_hosts(["two"])
    sensor.tick(2)
    ping.assert_called_with("two")
    gateway.assert_called_with("two")
    assert len(sensor._recent["recorder"]) == 1
    sensor.update_hosts([])
    sensor.tick(3)
    assert ping.call_count == 2
    assert not sensor._recent["recorder"]


async def test_relay_rejects_overload_before_spawning_and_drains_workers() -> None:
    import aiohttp

    from gorgona.service.relay import MAX_CONCURRENT, RelayClient, decode_frame, encode_frame

    client = RelayClient("wss://example.org", lambda: "", 8881, "https://example.org")
    started = stopped = 0

    async def blocked(*args):
        nonlocal started, stopped
        started += 1
        try:
            await asyncio.Event().wait()
        finally:
            stopped += 1

    class Stream:
        send_bytes = AsyncMock()

        async def __aiter__(self):
            for i in range(MAX_CONCURRENT + 4):
                data = encode_frame({"id": str(i), "t": "req"})
                yield SimpleNamespace(data=data, type=aiohttp.WSMsgType.BINARY)
                await asyncio.sleep(0)

    stream = Stream()
    client._wake = asyncio.Event()
    with patch.object(client, "_answer", blocked):
        await client._serve(stream, Mock())
    assert started == stopped == MAX_CONCURRENT
    assert len(stream.send_bytes.call_args_list) == 4
    assert all(decode_frame(c.args[0])[0]["status"] == 503
               for c in stream.send_bytes.call_args_list)
