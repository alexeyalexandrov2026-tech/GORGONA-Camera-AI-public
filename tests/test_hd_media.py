"""Regression cases derived from the physical device's HEVC stream."""
import struct

import pytest

from gorgona.camera.hd import protocol as P


def test_real_media_header_is_44_bytes_not_control_header():
    raw = bytes.fromhex(
        '5a5aaa5500000000000000000100000002000000d34613008007000038040000'
        '58bfa66a8c7c0e00e0b80000')
    info = P.parse_media_header(raw)
    assert info.payload_length == 47328
    assert (info.width, info.height, info.codec) == (1920, 1080, 'hevc')
    assert info.sequence == 1263315


@pytest.mark.parametrize('field,value', [(0, 0), (10, 0xffffffff), (6, 100000)])
def test_reject_invalid_media_header(field, value):
    fields = [P.MAGIC, 0, 0, 1, 2, 1, 1920, 1080, 1, 0, 123]
    fields[field] = value
    with pytest.raises(ValueError):
        P.parse_media_header(struct.pack('<11I', *fields))


def test_live_open_uses_media_session_and_stream():
    body = P.build_live_open_xml(session=88, stream_type=1)
    assert b'<open_channel_request socket="88" stream="1" />' in body
    assert body.endswith(b'\x00')
    assert P.CMD_OPEN_CHANNEL == 0xc8
