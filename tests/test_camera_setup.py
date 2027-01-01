"""Offline camera onboarding tests. No physical devices or multicast."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from gorgona.camera import onboarding as setup
from gorgona.config.vault import protect, reveal
from gorgona.core.errors import ConfigError


def reply(address: str, request_id: str = "uuid:one") -> bytes:
    return f"""<Envelope><Header><RelatesTo>{request_id}</RelatesTo></Header>
    <Body><ProbeMatches><ProbeMatch><Types>dn:NetworkVideoTransmitter</Types>
    <Scopes>onvif://www.onvif.org/name/Lobby%20Cam onvif://www.onvif.org/hardware/Model9</Scopes>
    <XAddrs>{address}</XAddrs></ProbeMatch></ProbeMatches></Body></Envelope>""".encode()


def test_discovery_matches_sender_and_request() -> None:
    host = "192.168.1.40"
    addr = f"http://{host}:8080/onvif/device_service"
    result = setup.parse_match(reply(addr), host, "uuid:one")
    assert result and result.host == host and result.port == 8080
    assert result.name == "Lobby Cam" and result.model == "Model9"
    assert not setup.parse_match(reply(addr), host, "uuid:other")
    assert not setup.parse_match(reply(addr), "192.168.1.41", "uuid:one")
    for bad in (
        b"<",
        b"<!DOCTYPE x>" + reply(addr),
        reply("http://example.org"),
        reply("http://me@192.168.1.40/"),
        b"X" * 65000,
    ):
        assert setup.parse_match(bad, host, "uuid:one") is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI")
def test_dpapi_protects_and_binds_credentials() -> None:
    key = "CAMERA_BENCH_PASSWORD"
    value = "space + # привет @ / "
    stored = protect(key, value)
    assert value not in stored and stored != protect(key, value)
    assert reveal(key, stored) == value
    with pytest.raises(ConfigError):
        reveal("CAMERA_OTHER_PASSWORD", stored)
    with pytest.raises(ConfigError):
        reveal(key, stored[:-10])


def test_audit_has_only_permitted_fields(tmp_path: Path) -> None:
    import json

    setup.audit(tmp_path, "lobby", "rotate", "requested")
    entry = json.loads((tmp_path / "camera-actions.jsonl").read_text("utf8"))
    assert set(entry) == {"at", "camera_id", "action", "result", "version"}
    assert entry["version"] == 1 and entry["camera_id"] == "lobby"


def device_reply(host: str, request_id: str = "uuid:two") -> bytes:
    return reply(f"https://{host}/onvif/device_service", request_id).replace(
        b"<Types>dn:NetworkVideoTransmitter",
        b'<Types xmlns:rec="http://www.onvif.org/ver10/device/wsdl">rec:Device',
    )


def test_device_type_uses_its_namespace_and_request() -> None:
    host = "192.168.2.9"
    packet = device_reply(host)
    device = setup.parse_match(packet, host, "uuid:two")
    assert device and device.secure and device.port == 443
    assert not setup.parse_match(packet, host, "uuid:one")
    assert not setup.parse_match(packet, "192.168.2.8", "uuid:two")
    assert not setup.parse_match(packet.replace(b"onvif.org", b"other.org"), host, "uuid:two")
    assert not setup.parse_match(packet.replace(b"rec:Device", b"rec:DeviceX"), host, "uuid:two")


def test_discovery_queries_both_onvif_types_and_deduplicates(monkeypatch):
    from unittest.mock import MagicMock

    host = "192.168.2.9"
    sock = MagicMock()
    sock.__enter__.return_value = sock
    frame = (reply("http://" + host + "/onvif/device_service"), (host, 3702))
    recorder = "192.168.2.10"
    sock.recvfrom.side_effect = [
        frame, (device_reply(host), (host, 3702)),
        (device_reply(recorder), (recorder, 3702)), TimeoutError(),
    ]
    monkeypatch.setattr(setup.socket, "socket", lambda *a: sock)
    monkeypatch.setattr(setup.uuid, "uuid4", iter(["one", "two"]).__next__)
    assert [d.host for d in setup.discover()] == [host, recorder]
    assert sock.sendto.call_count == 2
    for call, kind, ident in zip(
        sock.sendto.call_args_list,
        (b"dn:NetworkVideoTransmitter", b"tds:Device"),
        (b"uuid:one", b"uuid:two"),
        strict=True,
    ):
        packet, destination = call.args
        assert destination == ("239.255.255.250", 3702)
        assert kind in packet and ident in packet
        assert b"Password" not in packet
    assert b'xmlns:tds="http://www.onvif.org/ver10/device/wsdl"' in packet
    sock.setsockopt.assert_called_once_with(
        setup.socket.IPPROTO_IP, setup.socket.IP_MULTICAST_TTL, 1
    )


def test_invalid_alternate_address_does_not_hide_onvif_device():
    host = "192.168.2.9"
    packet = reply(f"http://{host}:bad/ http://[invalid/ https://{host}:8443/onvif/device_service")
    device = setup.parse_match(packet, host, "uuid:one")
    assert device and device.host == host and device.port == 8443 and device.secure


def test_onvif_quiet_link_reuses_probe_ids_and_deadline(monkeypatch):
    from unittest.mock import MagicMock

    host = "192.168.2.9"
    sock = MagicMock()
    sock.__enter__.return_value = sock
    sock.recvfrom.side_effect = [TimeoutError(), (device_reply(host), (host, 3702)), TimeoutError()]
    monkeypatch.setattr(setup.socket, "socket", lambda *a: sock)
    monkeypatch.setattr(setup.uuid, "uuid4", iter(["one", "two"]).__next__)
    monkeypatch.setattr(setup.time, "monotonic", iter([0, 0, 0.5, 0.5, 1]).__next__)
    assert [device.host for device in setup.discover()] == [host]
    sends = sock.sendto.call_args_list
    assert len(sends) == 4 and sends[2:] == sends[:2]
    assert [call.args[0] for call in sock.settimeout.call_args_list] == [0.5, 2.5, 2]


def test_admin_role_preserved_and_unrelated_account_refused(monkeypatch):
    from xml.etree import ElementTree as ET

    calls = []

    def device(host, port, tls, admin, password, action, content=""):
        calls.append((action, content))
        assert tls and port == 443
        return ET.fromstring(
            "<Response><User><Username>viewer</Username>"
            "<UserLevel>User</UserLevel></User></Response>"
        )

    monkeypatch.setattr(setup, "_request", device)
    setup.change_password("192.168.1.2", 443, "manager", "test", "viewer", "abc&123456789")
    assert [action for action, _ in calls] == ["GetUsers", "SetUser"]
    assert "abc&amp;123456789" in calls[1][1] and ">User<" in calls[1][1]
    with pytest.raises(ConfigError):
        setup.change_password("192.168.1.2", 443, "manager", "test", "unknown", "not-used")
    assert len(calls) == 3


@pytest.mark.parametrize("host", ["127.0.0.1", "8.8.8.8", "camera.example", "192.168.1.1:99"])
def test_only_local_device_addresses(host):
    with pytest.raises(ConfigError):
        setup.identify(host, 80, False, "", "")


def test_transport_requires_certificate_and_rejects_redirects(monkeypatch):
    from unittest.mock import MagicMock

    session = MagicMock()
    session.__enter__.return_value = session
    response = session.post.return_value.__enter__.return_value
    response.status_code = 200
    response.iter_content.return_value = [
        b'<Envelope xmlns:t="http://www.onvif.org/ver10/device/wsdl">'
        b"<Body><t:GetDeviceInformationResponse><t:Manufacturer>Maker</t:Manufacturer>"
        b"<t:Model>IPC</t:Model></t:GetDeviceInformationResponse></Body></Envelope>"
    ]
    monkeypatch.setattr(setup.requests, "Session", lambda: session)
    assert setup.identify("10.0.0.1", 443, True, "", "") == {
        "manufacturer": "Maker",
        "model": "IPC",
    }
    assert (
        session.post.call_args.kwargs["verify"]
        and not session.post.call_args.kwargs["allow_redirects"]
    )
    assert session.trust_env is False
    response.status_code = 302
    with pytest.raises(ConfigError):
        setup.identify("10.0.0.1", 443, True, "", "")


@pytest.fixture
def cameras(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from gorgona.config.loader import DEFAULT_YAML, load_config
    from gorgona.service.control import CameraController

    (tmp_path / "config").mkdir()
    (tmp_path / "config/gorgona.yaml").write_text(DEFAULT_YAML, encoding="utf8")
    for name in ("entrance", "side", "usb"):
        for field in ("USERNAME", "PASSWORD"):
            monkeypatch.setenv(f"CAMERA_{name.upper()}_{field}", "")
    monkeypatch.setenv("CAMERA_PASSWORD", "global-ignored")
    cfg = load_config(root=tmp_path)

    def update(cam):
        cfg.cameras[:] = [cam if c.id == cam.id else c for c in cfg.cameras]

    sup = SimpleNamespace(
        _cfg=cfg, _pipelines={}, add_camera=cfg.cameras.append, update_camera=update
    )
    ctl = CameraController(sup)
    for cid in ("entrance", "side"):
        ctl.create(
            {
                "id": cid,
                "kind": "rtsp",
                "name": cid,
                "host": "192.168.1.42",
                "url": "rtsp://{user}:{password}@{host}/live",
            },
            "view",
            "example-fixture",
        )
    return ctl


def test_credential_rotation_changes_selected_channels_only(cameras, monkeypatch, tmp_path):
    from gorgona.config.loader import load_config

    monkeypatch.setattr(setup, "change_password", lambda *args: None)
    ids = cameras.rotate(
        "entrance",
        "192.168.1.42",
        "view",
        443,
        "admin",
        "demo",
        "example-replacement",
        ["entrance"],
    )
    assert ids == ["entrance"]
    loaded = load_config(root=tmp_path)
    assert loaded.camera("entrance").password.get_secret_value() == "example-replacement"
    assert loaded.camera("side").password.get_secret_value() == "example-fixture"
    assert "example-replacement" not in str(cameras.list_cameras())
    if sys.platform == "win32":
        assert "example-replacement" not in cameras.env_path.read_text("utf8")
    audit = (tmp_path / "data/camera-actions.jsonl").read_text("utf8")
    assert "example-replacement" not in audit and "admin" not in audit


def test_rotation_failure_boundaries(cameras, monkeypatch):
    import gorgona.service.control as control

    def fail(*args):
        raise ConfigError("Device declined")

    monkeypatch.setattr(setup, "change_password", fail)
    args = (
        "entrance",
        "192.168.1.42",
        "view",
        443,
        "admin",
        "demo",
        "example-replacement",
        ["entrance"],
    )
    before = cameras.env_path.read_bytes()
    with pytest.raises(ConfigError, match="declined"):
        cameras.rotate(*args)
    assert cameras.env_path.read_bytes() == before
    monkeypatch.setattr(setup, "change_password", lambda *args: None)
    monkeypatch.setattr(control, "upsert_env", fail)
    with pytest.raises(ConfigError, match="Device confirmed"):
        cameras.rotate(*args)
    assert cameras.env_path.read_bytes() == before


def test_camera_login_cannot_be_retargeted(cameras):
    for url in (
        "rtsp://{user}:{password}@other/live",
        "rtsp://{host}/live?password=test",
        "rtsp://{host}/{password}",
        "rtsp://user:clear@{host}/live",
        "file:///stream",
    ):
        with pytest.raises(ConfigError):
            cameras.update("entrance", {"url": url})
        assert not cameras.test(
            {"id": "entrance", "kind": "rtsp", "host": "192.168.1.42", "url": url}, None, None
        ).ok
    cameras.create({"id": "usb", "kind": "usb", "name": "USB"}, None, None)
    assert cameras._cfg.camera("usb").password is None


def test_snapshot_error_has_no_url(monkeypatch):
    from gorgona.camera.standard import SnapshotSource
    from gorgona.config.schema import CameraConfig
    from gorgona.core.errors import CameraConnectError

    source = SnapshotSource(
        CameraConfig(
            id="s",
            name="S",
            kind="snapshot",
            host="10.1.1.1",
            url="http://user:private@10.1.1.1/image",
        )
    )
    monkeypatch.setattr(source, "_fetch", lambda: None)
    with pytest.raises(CameraConnectError) as error:
        source.open()
    assert "private" not in str(error.value)


def test_bad_profile_disables_only_affected_camera(cameras, monkeypatch, tmp_path):
    from gorgona.config.loader import load_config

    monkeypatch.setenv("CAMERA_ENTRANCE_PASSWORD", "dpapi:v1:!!")
    reloaded = load_config(root=tmp_path)
    assert not reloaded.camera("entrance").enabled
    assert reloaded.camera("entrance")._credential_error
    assert reloaded.camera("side").enabled


def test_onvif_early_camera_does_not_cancel_recorder_retry(monkeypatch):
    from unittest.mock import MagicMock

    camera, recorder = "192.168.2.9", "192.168.2.10"
    sock = MagicMock()
    sock.__enter__.return_value = sock
    sock.recvfrom.side_effect = [
        (device_reply(camera), (camera, 3702)), TimeoutError(),
        (device_reply(recorder), (recorder, 3702)), TimeoutError(),
    ]
    monkeypatch.setattr(setup.socket, "socket", lambda *a: sock)
    monkeypatch.setattr(setup.uuid, "uuid4", iter(["one", "two"]).__next__)
    monkeypatch.setattr(setup.time, "monotonic", iter([0, 0, 0.2, 0.5, 0.5, 1]).__next__)
    assert [d.host for d in setup.discover()] == [camera, recorder]
    assert sock.sendto.call_count == 4


def test_hd_sparse_recorder_channels_and_auth_stop(monkeypatch):
    from types import SimpleNamespace

    from gorgona.camera.hd.source import HdVendorSource
    from gorgona.core.errors import CameraAuthError
    from gorgona.service import control

    ctl = control.CameraController(SimpleNamespace(_cfg=SimpleNamespace(cameras=[], root=Path())))
    slots = []

    def channel(*args):
        slots.append(args[-2])
        return control.ProbeResult(slots[-1] in {0, 2, 3, 4, 6}, "fixture")

    with monkeypatch.context() as m:
        m.setattr(control, "_probe_channel", channel)
        found = ctl.discover("192.168.2.9", "viewer", "fixture")
        assert [c.channel + 1 for c in found if c.ok] == [1, 3, 4, 5, 7]
        found = ctl.discover("192.168.2.9", "viewer", "fixture", first_channel=6, max_channels=1)
        assert [c.channel for c in found if c.ok] == [6]

    def reject(self):
        slots.append(-1)
        raise CameraAuthError("private device message")

    monkeypatch.setattr(HdVendorSource, "open", reject)
    found = ctl.discover("192.168.2.9", "viewer", "fixture")
    assert slots.count(-1) == 1
    assert len(found) == 1 and found[0].auth_failed and "private" not in found[0].detail
