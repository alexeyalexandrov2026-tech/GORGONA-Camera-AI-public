"""Read FFmpeg's video-only copy from its second output, never a second camera login.

The muxer emits one PAT before each video access unit. Keep the tables with the
picture so that a recording can start at any random access point. This parser
is for our fixed local muxer configuration, not arbitrary incoming TS files.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import IO

from ..core.clock import monotonic
from .base import VideoPacket

_BLOCK = 188
_MAX_UNIT = 16 << 20


def _timestamp(block: bytes) -> int:
    # PTS is a 33-bit 90 kHz clock in the PES header.
    start = 5 + block[4] if block[3] & 32 else 4
    if block[start:start + 3] != b"\x00\x00\x01" or len(block) < start + 14:
        raise ValueError("Unexpected video header")
    if not block[start + 7] & 128:
        raise ValueError("Missing PTS")
    a, b, c, d, e = block[start + 9:start + 14]
    return ((a & 14) << 29) | (b << 22) | ((c >> 1) << 15) | (d << 7) | (e >> 1)


def read_mjpeg(pipe: IO[bytes], sink: Callable[[VideoPacket], None]) -> None:
    buffer = bytearray()
    seq = 0
    while chunk := pipe.read(65536):
        buffer.extend(chunk)
        while len(buffer) >= 2:
            if not buffer.startswith(b"\xff\xd8") or len(buffer) > _MAX_UNIT:
                raise ValueError("Invalid MJPEG output")
            end = buffer.find(b"\xff\xd9", 2)
            if end < 0:
                break
            now = monotonic()
            sink(VideoPacket(bytes(buffer[:end + 2]), "mjpeg", True, seq, int(now * 1e6), now))
            del buffer[:end + 2]
            seq += 1
    if buffer:
        raise ValueError("Incomplete MJPEG picture")


def read_packets(pipe: IO[bytes], sink: Callable[[VideoPacket], None]) -> None:
    seq = 0
    key = False
    pts: int | None = None
    unit = bytearray()
    tail = b""
    while data := pipe.read(65536):
        data = tail + data
        end = len(data) - len(data) % _BLOCK
        tail = data[end:]
        for offset in range(0, end, _BLOCK):
            block = data[offset:offset + _BLOCK]
            if block[0] != 0x47:
                raise ValueError("Unexpected muxer output")
            pid = ((block[1] & 31) << 8) | block[2]
            if pid == 17:
                continue
            if pid == 0:
                if unit:
                    if pts is None:
                        raise ValueError("Missing video packet")
                    sink(VideoPacket(bytes(unit), "mpegts", key, seq, pts, monotonic()))
                    seq += 1
                    pts = None
                    unit.clear()
            elif pid == 256 and block[1] & 64:
                if pts is not None:
                    raise ValueError("Missing frame boundary")
                key = bool(block[3] & 32 and block[4] and block[5] & 64)
                pts = _timestamp(block) * 100 // 9
            elif pid not in (256, 4096):
                raise ValueError("Unexpected stream")
            unit.extend(block)
            if len(unit) > _MAX_UNIT:
                raise ValueError("Oversize video packet")
    if tail:
        raise ValueError("Incomplete video packet")
    if unit and pts is not None:
        sink(VideoPacket(bytes(unit), "mpegts", key, seq, pts, monotonic()))
