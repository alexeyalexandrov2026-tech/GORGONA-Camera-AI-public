"""Direct cable enrollment must not scan the LAN or trust an open port."""
from __future__ import annotations

from ipaddress import IPv4Address
from uuid import uuid4

import pytest

from gorgona.camera import cable
from gorgona.camera.hd import protocol
from gorgona.core.errors import ConfigError


def test_only_an_hd_greeting_identifies_a_recorder():
    good = protocol.pack(protocol.CMD_MEDIA_HELLO, b"1234")
    assert cable.is_hd(good)
    for wrong in (b"", good[:-1], good + b"x", b"HTTP" + good[4:],
                  protocol.pack(protocol.CMD_LOGIN, b"1234"),
                  protocol.pack(protocol.CMD_MEDIA_HELLO, b"12345")):
        assert not cable.is_hd(wrong)


@pytest.mark.parametrize(("peer", "local", "bits"), [
    ("10.1.2.73", "10.1.2.74", 30), ("192.168.1.2", "192.168.1.1", 30),
    ("172.16.1.4", "172.16.1.5", 29), ("192.168.0.7", "192.168.0.6", 28),
])
def test_narrow_address(peer, local, bits):
    assert cable.plan(peer, []) == (local, bits)


@pytest.mark.parametrize("peer", ["127.0.0.1", "8.8.8.8", "192.168.1.0", "172.32.0.1",
                                  "192.168.2.255", "169.254.1.8", "10.1.2.3;echo", "::1"])
def test_reject_invalid_or_ambiguous(peer):
    with pytest.raises(ConfigError):
        cable.plan(peer, [])


def test_no_overlap_even_if_other_route_is_only_a_host():
    for route in ("10.0.0.0/8", "10.1.2.74/32", "10.1.2.72/30"):
        with pytest.raises(ConfigError):
            cable.plan("10.1.2.73", [route])


def test_only_one_wired_peer_and_no_gateway_overlap(monkeypatch):
    from dataclasses import replace

    link = cable.Link("LAN", uuid4(), "10.1.1.2", 30, (), ())
    assert cable.candidate(link) == "10.1.1.1"
    assert cable.candidate(replace(link, prefix=24)) is None
    assert cable.candidate(replace(link, peers=("10.1.1.3",))) is None
    assert cable.candidate(replace(link, peers=("10.1.1.1", "10.1.1.4"))) is None
    assert cable.candidate(replace(link, routes=("10.1.1.0/24",))) is None
    assert cable.candidate(replace(link, local="169.254.2.3")) is None
    monkeypatch.setattr(cable, "links", lambda: [link, link])
    assert cable.find() == ([], "")
    monkeypatch.setattr(cable, "links", lambda: [link])
    monkeypatch.setattr(cable, "greeting", lambda *_: False)
    assert cable.find() == ([], "")
    monkeypatch.setattr(cable, "greeting", lambda *_: True)
    assert cable.find() == (["10.1.1.1"], "")


def test_only_apply_current_proposal_once(monkeypatch):
    from dataclasses import replace

    link = cable.Link("LAN", uuid4(), "169.254.2.5", 16, (), ())
    calls = []

    def admin(guid, action):
        assert guid == link.guid
        calls.append(action)
        return int(IPv4Address("192.168.10.21")) if action == "$listen=$true" else 0

    monkeypatch.setattr(cable, "links", lambda: [link])
    monkeypatch.setattr(cable, "elevate", admin)
    monkeypatch.setattr(cable, "_pending", None)
    assert cable.find() == ([], str(link.guid))
    with pytest.raises(ConfigError):
        cable.setup(link.guid, True)
    assert calls == []
    assert cable.setup(link.guid, False)["local"] == "192.168.10.22"
    assert cable.setup(link.guid, True)["host"] == "192.168.10.21"
    assert len(calls) == 2
    with pytest.raises(ConfigError):
        cable.setup(link.guid, True)
    cable.setup(link.guid, False)
    link = replace(link, routes=("192.168.10.0/24",))
    with pytest.raises(ConfigError):
        cable.setup(link.guid, True)
    assert len(calls) == 3
    link = replace(link, routes=(), local="10.0.3.1")
    with pytest.raises(ConfigError):
        cable.setup(link.guid, False)
    assert len(calls) == 3


def test_expiry_and_denied_elevation(monkeypatch):
    port = cable.Link("LAN", uuid4(), "", 0, (), ())
    monkeypatch.setattr(cable, "links", lambda: [port])
    monkeypatch.setattr(cable, "_pending", None)
    monkeypatch.setattr(cable, "elevate", lambda *_: 1)
    with pytest.raises(ConfigError):
        cable.setup(port.guid, False)
    monkeypatch.setattr(cable, "_pending", cable.Proposal(
        port.guid, "192.168.0.1", "192.168.0.2", 30, 0))
    with pytest.raises(ConfigError, match="expired"):
        cable.setup(port.guid, True)


@pytest.mark.windows_only
@pytest.mark.parametrize("ambiguous", [True, False])
def test_windows_header_reader_requires_one_arp_sender(ambiguous):
    import struct

    # Replay the PCAPNG enhanced packet blocks in memory without invoking PktMon or UAC.
    def frame(sender):
        data = bytes.fromhex("ff"*6 + "00112233445508060001080006040001"
                             + "001122334455" + sender + "00"*6 + "c0a80101")
        return struct.pack("<7I", 6, 76, 0, 0, 0, 42, 60) + data + struct.pack("<HI", 0, 76)

    buf = frame("c0a80115") + frame("c0a80116" if ambiguous else "c0a80115")
    source = cable._helper()
    parser = source[source.index("$seen=@{}"):source.index("    } finally {")]
    script = ("$ErrorActionPreference='Stop'\n$mac='00-11-22-33-44-99'\n"
              "$b=[byte[]]@(" + ",".join(map(str, buf)) + ")\n" + parser + "\nexit $result")
    code = cable.run_ps(script, 10).returncode
    assert code == (1 if ambiguous else int(IPv4Address("192.168.1.21")))
