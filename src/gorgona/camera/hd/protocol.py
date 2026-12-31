"""Wire protocol for the Anko / "HD" HiSilicon-NVR family (board hh_hi3536d_nvr).

Header: fixed 32-byte little-endian, 8x uint32::
    +0x00 magic  = 0x55AA5A5A
    +0x04 seq    (per-connection incrementing counter)
    +0x08 cmd
    +0x0C field3 (0 for control requests)
    +0x10 login  (login id in post-login requests; 0xFFFFFFFF on the login request itself)
    +0x14 index  (stream / sub-index selector on some requests)
    +0x18 result (in REPLIES: 0 = OK; request-side 0)
    +0x1C payload_len
Command bodies are a UTF-8 ``<Message Version="1"><Header> ... </Header></Message>`` envelope with a
single self-closing request element carrying attributes; the buffer is NUL-terminated. Media
payloads on the data port are H.264 Annex-B.
"""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass

MAGIC = 0x55AA5A5A
HEADER_FMT = "<8I"
HEADER_SIZE = 32
MAX_PAYLOAD = 0x100000
NO_LOGIN = 0xFFFFFFFF  # header +0x10 value on the login request (no id assigned yet)

# Command ids CONFIRMED from the live device (captured from the vendor DLL's own send()).
CMD_LOGIN = 0x0064  # login_request -> login_reply(login_id, data_port)
CMD_DEV_INFO = 0x044C  # -> dev_info
CMD_STREAM_CH = 0x0454  # -> stream_ch (per-channel stream layout)
CMD_MEDIA_HELLO = 0x0320  # unsolicited hello on the data port (payload = session id)
CMD_OPEN_CHANNEL = 0x00C8
CMD_HEARTBEAT = 0x0321
MEDIA_HEADER_SIZE = 44
MAX_MEDIA_PAYLOAD = 4 * 1024 * 1024
RESULT_OFFSET = 0x18
RESULT_OK = 0


@dataclass(slots=True)
class Packet:
    seq: int
    cmd: int
    field3: int
    payload: bytes
    result: int = 0
    login: int = 0
    index: int = 0

    @property
    def length(self) -> int:
        return len(self.payload)


def pack(
    cmd: int, payload: bytes = b"", *, seq: int = 0, field3: int = 0, login: int = 0, index: int = 0
) -> bytes:
    if len(payload) > MAX_PAYLOAD:
        raise ValueError("payload exceeds device maximum")
    header = struct.pack(HEADER_FMT, MAGIC, seq, cmd, field3, login, index, 0, len(payload))
    return header + payload


def parse_header(buf: bytes) -> tuple[int, int, int, int]:
    """Return (seq, cmd, field3, payload_len). Raises on bad magic/size."""
    if len(buf) < HEADER_SIZE:
        raise ValueError("short header")
    magic, seq, cmd, field3, _login, _idx, _res, length = struct.unpack(
        HEADER_FMT, buf[:HEADER_SIZE]
    )
    if magic != MAGIC:
        raise ValueError(f"bad magic {magic:#010x}")
    if length < 0 or length > MAX_PAYLOAD:
        raise ValueError(f"implausible payload length {length}")
    return seq, cmd, field3, length


def parse_result(buf: bytes) -> int:
    if len(buf) < HEADER_SIZE:
        return -1
    return int(struct.unpack("<I", buf[RESULT_OFFSET : RESULT_OFFSET + 4])[0])


def _envelope(inner: str) -> bytes:
    """Wrap a request element in the device's Message/Header envelope (NUL-terminated)."""
    xml = (
        '<?xml version="1.0" ?>\n<Message Version="1">\n    <Header>\n        '
        f"{inner}\n    </Header>\n</Message>\n"
    )
    return xml.encode("utf-8") + b"\x00"


def build_login_xml(username: str, password: str) -> bytes:
    return _envelope(f'<login_request username="{_esc(username)}" password="{_esc(password)}" />')


def build_open_channel_xml(channel: int, stream_type: int, login_id: int = 0) -> bytes:
    return _envelope(
        f'<open_channel_request login_id="{login_id}" channel="{channel}" '
        f'stream_type="{stream_type}" />'
    )


def build_live_open_xml(session: int, stream_type: int) -> bytes:
    """Vendor serializer uses socket=session and stream, with channel mask in the header."""
    if not 0 <= session <= 0xFFFFFFFF or stream_type not in (0, 1):
        raise ValueError("invalid live stream parameters")
    return _envelope(f'<open_channel_request socket="{session}" stream="{stream_type}" />')


@dataclass(frozen=True, slots=True)
class MediaHeader:
    sequence: int
    width: int
    height: int
    codec: str
    payload_length: int
    keyframe: bool = False
    # Capture time stamped by the recorder, in microseconds since the Unix epoch. Frames reach us
    # in network clumps; this is when each one was actually taken.
    capture_us: int = 0


def parse_media_header(buf: bytes) -> MediaHeader:
    """44-byte video framing, verified on the physical HEVC camera (not control framing).

    Fields (little-endian u32), as observed on 16 September on both the H.264 sub stream and the
    HEVC main stream: 0 magic, 2 frame type (0 = key frame, 1 = predicted), 3 stream,
    4 codec, 5 frame number (+1 per frame), 6 width, 7 height, 8 capture time in seconds,
    9 its microseconds, 10 payload length. Every payload holds exactly one frame.
    """
    if len(buf) != MEDIA_HEADER_SIZE:
        raise ValueError("invalid media header size")
    fields = struct.unpack("<11I", buf)
    if fields[0] != MAGIC:
        raise ValueError("bad media magic")
    width, height, length = fields[6], fields[7], fields[10]
    if not 0 < length <= MAX_MEDIA_PAYLOAD:
        raise ValueError("invalid media payload length")
    if not 0 < width <= 8192 or not 0 < height <= 8192 or width * height > 33554432:
        raise ValueError("invalid video dimensions")
    # Confirmed with real main/sub streams and ffprobe; reject unknown codecs.
    codecs = {1: "h264", 2: "hevc"}
    if fields[4] not in codecs:
        raise ValueError(f"unsupported HD media codec {fields[4]}")
    capture_us = fields[8] * 1_000_000 + min(fields[9], 999_999)
    return MediaHeader(
        fields[5], width, height, codecs[fields[4]], length,
        keyframe=fields[2] == 0, capture_us=capture_us,
    )


def extract_attr(payload: bytes, attr: str) -> str | None:
    m = re.search(rf'{attr}="([^"]*)"'.encode(), payload)
    return m.group(1).decode("utf-8", "replace") if m else None


def _esc(s: str) -> str:
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def find_h264_start(payload: bytes) -> int:
    i4 = payload.find(b"\x00\x00\x00\x01")
    i3 = payload.find(b"\x00\x00\x01")
    cands = [i for i in (i4, i3) if i >= 0]
    return min(cands) if cands else -1
