"""Tests for the Anko/HD proprietary wire protocol (gorgona.camera.hd.protocol).

The login format and framing here are CONFIRMED against the live device (captured from the
vendor DLL's own Winsock send during a successful login), so these tests pin the real
protocol, not a guess.
"""

from __future__ import annotations

import struct

import pytest

from gorgona.camera.hd import protocol as P


def test_pack_header_layout() -> None:
    pkt = P.pack(P.CMD_LOGIN, b"BODY", seq=7, login=0xFFFFFFFF, index=2)
    assert len(pkt) == 32 + 4
    magic, seq, cmd, f3, login, index, res, length = struct.unpack("<8I", pkt[:32])
    assert magic == P.MAGIC == 0x55AA5A5A
    assert seq == 7
    assert cmd == P.CMD_LOGIN == 0x0064
    assert f3 == 0
    assert login == 0xFFFFFFFF          # +0x10 login-id field
    assert index == 2                    # +0x14 stream index field
    assert length == 4
    assert pkt[32:] == b"BODY"


def test_parse_header_roundtrip() -> None:
    pkt = P.pack(0x044C, b"xy", seq=3)
    seq, cmd, f3, length = P.parse_header(pkt)
    assert (seq, cmd, length) == (3, 0x044C, 2)


def test_parse_header_rejects_bad_magic() -> None:
    bad = b"\x00\x00\x00\x00" + b"\x00" * 28
    with pytest.raises(ValueError):
        P.parse_header(bad)


def test_parse_header_rejects_short() -> None:
    with pytest.raises(ValueError):
        P.parse_header(b"\x5a\x5a\xaa\x55")


def test_pack_rejects_oversize_payload() -> None:
    with pytest.raises(ValueError):
        P.pack(0x64, b"\x00" * (P.MAX_PAYLOAD + 1))


def test_parse_result_reads_offset_0x18() -> None:
    # result lives at header +0x18
    hdr = struct.pack("<8I", P.MAGIC, 1, 0x64, 1, 0, 0, 1002, 0)
    assert P.parse_result(hdr) == 1002
    assert P.parse_result(b"short") == -1


def test_login_envelope_is_exact_device_format() -> None:
    body = P.build_login_xml("fixture-user", "fixture-value")
    assert body.endswith(b"\x00")                       # NUL-terminated
    text = body.rstrip(b"\x00").decode()
    assert '<Message Version="1">' in text
    assert "<Header>" in text
    assert '<login_request username="fixture-user" password="fixture-value" />' in text


def test_login_xml_escapes_metacharacters() -> None:
    body = P.build_login_xml('a"b&c<', "p>w").decode("utf-8")
    assert '&quot;' in body and '&amp;' in body and '&lt;' in body and '&gt;' in body
    assert 'a"b&c<' not in body


def test_open_channel_envelope() -> None:
    body = P.build_open_channel_xml(channel=0, stream_type=1, login_id=1).decode("utf-8")
    assert '<open_channel_request' in body
    assert 'channel="0"' in body and 'stream_type="1"' in body and 'login_id="1"' in body


def test_golden_live_device_media_hello() -> None:
    """The exact 36-byte hello captured from the physical device on port 6002:
    cmd 0x320, payload_len 4, payload = session id. Keep this as a regression anchor."""
    hello = bytes.fromhex(
        "5a5aaa5500000000200300000000000000000000000000000000000004000000") + b"\x58\x00\x00\x00"
    seq, cmd, f3, length = P.parse_header(hello)
    assert cmd == P.CMD_MEDIA_HELLO == 0x0320
    assert length == 4
    assert int.from_bytes(hello[32:36], "little") == 0x58


def test_extract_attr() -> None:
    pay = b'<login_reply data_port="6002" login_id="1" />'
    assert P.extract_attr(pay, "login_id") == "1"
    assert P.extract_attr(pay, "data_port") == "6002"
    assert P.extract_attr(pay, "missing") is None


@pytest.mark.parametrize("blob,expected", [
    (b"\x00\x00\x00\x01abc", 0),
    (b"xx\x00\x00\x01yy", 2),
    (b"no start code", -1),
])
def test_find_h264_start(blob: bytes, expected: int) -> None:
    assert P.find_h264_start(blob) == expected
