"""Local discovery contracts. No external interfaces, camera login or capture."""

import socket
import struct
from unittest.mock import Mock

import pytest

from gorgona.camera import discovery, mdns
from gorgona.core.errors import ConfigError


def name(value: str) -> bytes:
    return b"".join(bytes([len(part)]) + part.encode() for part in value.split(".")) + b"\0"


def answer(host="192.168.1.3", path=b"/live/ch1", service="_rtsp._tcp.local"):
    def record(owner, kind, data):
        return owner + struct.pack("!HHIH", kind, 1, 60, len(data)) + data

    key = name(service)
    instance = b"\x04Hall\xc0\x0c"
    target = name("recorder.local")
    prop = b"path=" + path
    return (
        struct.pack("!6H", 42, 0x8400, 0, 1, 0, 3)
        + record(key, 12, instance)
        + record(instance, 33, struct.pack("!3H", 0, 0, 8554) + target)
        + record(instance, 16, bytes([len(prop)]) + prop)
        + record(target, 1, socket.inet_aton(host))
    )


def test_mdns_advertised_rtsp_and_recorder():
    host = "192.168.1.3"
    [result] = mdns.parse(answer(), host, 42, "_rtsp._tcp.local")
    assert (result.host, result.port, result.path) == (host, 8554, "/live/ch1")
    [nvr] = mdns.parse(answer(service="_nvr._tcp.local"), host, 42, "_nvr._tcp.local")
    assert nvr.service == "_nvr._tcp.local" and not nvr.path
    assert not mdns.parse(answer(), "192.168.1.4", 42, "_rtsp._tcp.local")
    assert not mdns.parse(answer(), host, 43, "_rtsp._tcp.local")
    assert not mdns.parse(answer(), host, 42, "_onvif._tcp.local")
    assert not mdns.parse(answer("8.8.8.8"), "8.8.8.8", 42, "_rtsp._tcp.local")


def test_mdns_never_imports_authority_or_credentials():
    for bad in (b"//other", b"/{password}", b"/?token=test", b"/a\nb", b"/../login"):
        [result] = mdns.parse(answer(path=bad), "192.168.1.3", 42, "_rtsp._tcp.local")
        assert not result.path


def test_invalid_dns_input_is_ignored():
    packet = answer()
    for bad in [packet[:i] for i in range(len(packet))] + [
        packet[:12] + b"\xc0\x0c" + packet[14:], packet * 1000
    ]:
        assert not mdns.parse(bad, "192.168.1.3", 42, "_rtsp._tcp.local")


def test_local_devices_do_not_include_audio_or_device_ids():
    raw = (
        "Auto-detected sources for dshow:\n"
        "  @device_pnp_secret [HD Webcam] (none)\n"
        "  @device_cm_secret [Mic] (audio)\n"
        "  @device_cm_secret [HDMI] (video)\n"
    )
    found = discovery.capture_devices(raw)
    assert [(d.name, d.channel) for d in found] == [("HD Webcam", 0), ("HDMI", 1)]
    assert all(d.kind == "usb" and "secret" not in repr(d) for d in found)


def test_sources_survive_failure_and_report_it(monkeypatch):
    monkeypatch.setattr(discovery, "interfaces", lambda: ["192.168.1.2"])
    monkeypatch.setattr(discovery, "local_devices", lambda: [discovery.Source("usb", "HD", "USB")])
    monkeypatch.setattr(discovery, "onvif_devices", lambda address: [])
    monkeypatch.setattr(discovery, "network_devices", Mock(side_effect=OSError))
    result = discovery.find_sources()
    assert result.unavailable and [d.kind for d in result.devices] == ["usb"]
    with discovery.SEARCH, pytest.raises(ConfigError):
        discovery.find_sources()


def test_camera_services_only_no_location_or_device_requests(monkeypatch):
    from unittest.mock import MagicMock

    sock = MagicMock()
    sock.__enter__.return_value = sock
    sender = ("192.168.1.3", 5353)
    camera = (b"HTTP/1.1 200 OK\r\nST: " + discovery._CAMERA +
              b"\r\nLocation: http://example.invalid/private\r\n\r\n")
    sock.recvfrom.side_effect = [
        (answer(), sender), (answer(), sender), (camera, ("192.168.1.9", 1900)),
        (camera.replace(discovery._CAMERA, b"upnp:rootdevice"), ("192.168.1.8", 1900)),
        TimeoutError(),
    ]
    monkeypatch.setattr(discovery.socket, "socket", lambda *args: sock)
    monkeypatch.setattr(discovery.secrets, "randbelow", lambda n: 41)
    devices = discovery.network_devices("192.168.1.2")
    assert [(d.kind, d.host) for d in devices] == [("rtsp", sender[0]), ("camera", "192.168.1.9")]
    assert "example.invalid" not in repr(devices)
    assert sock.sendto.call_count == 5
    for call in sock.sendto.call_args_list:
        assert call.args[1] in {("224.0.0.251", 5353), ("239.255.255.250", 1900)}
    sock.bind.assert_called_once_with(("192.168.1.2", 0))


def test_two_interfaces_preserve_different_streams_but_not_duplicates(monkeypatch):
    host = "192.168.1.3"
    monkeypatch.setattr(discovery, "interfaces", lambda: ["192.168.1.2", "10.0.0.2"])
    monkeypatch.setattr(discovery, "local_devices", lambda: [])
    monkeypatch.setattr(discovery, "onvif_devices", lambda addr: [
        discovery.Source("onvif", "Lobby", "ONVIF", host, 80)
    ])
    monkeypatch.setattr(discovery, "network_devices", lambda addr: [
        discovery.Source("onvif", "Camera", "DNS-SD", host, 80),
        discovery.Source("recorder", "NVR", "DNS-SD", host),
        discovery.Source("rtsp", "RTSP", "DNS-SD", host, 8554, path="/live"),
    ])
    result = discovery.find_sources()
    assert result.interfaces == 2 and not result.unavailable
    assert [d.name for d in result.devices] == ["Lobby", "RTSP"]
