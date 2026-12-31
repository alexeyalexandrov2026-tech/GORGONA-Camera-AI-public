"""Fragmented MP4 for a browser's MediaSource, written by hand.

The recorder sends one H.264 frame per packet, stamped with its capture time. A browser can play
that stream natively - hardware decoding, at full quality, without a single JPEG - if it arrives
as fragmented MP4: one *initialization segment* describing the track, then one *media segment*
(``moof`` + ``mdat``) per frame. That container is simple enough to write directly, which spares
a second ffmpeg process per camera and keeps each frame's real timestamp.

Only what MediaSource needs is written. References: ISO/IEC 14496-12 (boxes) and 14496-15
(``avcC``).
"""

from __future__ import annotations

import struct

TIMESCALE = 90_000  # ticks per second, the usual choice for video

NAL_IDR = 5
NAL_SPS = 7
NAL_PPS = 8
NAL_AUD = 9

_MATRIX = struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000)

# Sample flags (14496-12 8.8.3.1): a key frame depends on nothing; any other frame depends on
# earlier ones and is not a sync sample.
_KEY_SAMPLE = 0x02000000
_DELTA_SAMPLE = 0x01010000


def box(kind: bytes, *parts: bytes) -> bytes:
    body = b"".join(parts)
    return struct.pack(">I", 8 + len(body)) + kind + body


def full_box(kind: bytes, version: int, flags: int, *parts: bytes) -> bytes:
    return box(kind, struct.pack(">I", (version << 24) | flags), *parts)


def split_annexb(data: bytes) -> list[bytes]:
    """The NAL units of an Annex-B byte stream, without their start codes."""
    nals: list[bytes] = []
    start = data.find(b"\x00\x00\x01")
    while start >= 0:
        begin = start + 3
        nxt = data.find(b"\x00\x00\x01", begin)
        end = len(data) if nxt < 0 else nxt
        nal = data[begin:end].rstrip(b"\x00")  # trailing zeros belong to the next start code
        if nal:
            nals.append(nal)
        start = nxt
    return nals


def nal_type(nal: bytes) -> int:
    return nal[0] & 0x1F


class _Bits:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    def u(self, n: int) -> int:
        value = 0
        for _ in range(n):
            byte = self.data[self.pos >> 3]  # IndexError past the end: caller treats as unparsable
            value = (value << 1) | ((byte >> (7 - self.pos % 8)) & 1)
            self.pos += 1
        return value

    def ue(self) -> int:
        zeros = 0
        while self.u(1) == 0:
            zeros += 1
            if zeros > 31:
                raise ValueError("bad exp-Golomb code")
        return (1 << zeros) - 1 + self.u(zeros)

    def se(self) -> int:
        k = self.ue()
        return (k + 1) // 2 if k % 2 else -(k // 2)


_HIGH_PROFILES = {100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135}


def sps_decoding_key(sps: bytes) -> bytes:
    """The part of an SPS that decoding depends on: everything before the VUI.

    Recorders rewrite the VUI's timing fields when the camera changes its frame rate (dusk, for
    instance) without changing anything a decoder needs. Restarting the player for that would
    blank the picture every few seconds; comparing this key avoids it. Anything unparsable is
    returned whole, so an unexpected change still restarts the player.
    """
    rbsp = sps.replace(b"\x00\x00\x03", b"\x00\x00")
    bits = _Bits(rbsp)
    try:
        bits.u(8)  # NAL header
        profile = bits.u(8)
        bits.u(16)  # constraint flags, level
        bits.ue()  # seq_parameter_set_id
        if profile in _HIGH_PROFILES:
            chroma_format = bits.ue()
            if chroma_format == 3:
                bits.u(1)
            bits.ue()
            bits.ue()
            bits.u(1)
            if bits.u(1):  # seq_scaling_matrix_present_flag
                for i in range(12 if chroma_format == 3 else 8):
                    if bits.u(1):
                        last = nxt = 8
                        for _ in range(16 if i < 6 else 64):
                            if nxt:
                                nxt = (last + bits.se()) % 256
                            last = nxt or last
        bits.ue()  # log2_max_frame_num_minus4
        poc_type = bits.ue()
        if poc_type == 0:
            bits.ue()
        elif poc_type == 1:
            bits.u(1)
            bits.se()
            bits.se()
            for _ in range(bits.ue()):
                bits.se()
        bits.ue()  # max_num_ref_frames
        bits.u(1)
        bits.ue()  # width in macroblocks
        bits.ue()  # height in map units
        if not bits.u(1):  # frame_mbs_only_flag
            bits.u(1)
        bits.u(1)
        if bits.u(1):  # frame_cropping_flag
            for _ in range(4):
                bits.ue()
        bits.u(1)  # vui_parameters_present_flag
    except (IndexError, ValueError):
        return sps
    whole, rest = divmod(bits.pos, 8)
    tail = rbsp[whole] >> (8 - rest) if rest else 0
    return rbsp[:whole] + bytes([rest, tail])


def codec_string(sps: bytes) -> str:
    """RFC 6381 codec parameter, e.g. ``avc1.4d401e`` for Main profile, level 3.0."""
    return f"avc1.{sps[1]:02x}{sps[2]:02x}{sps[3]:02x}"


def _avcc(sps: bytes, pps: bytes) -> bytes:
    return box(
        b"avcC",
        # version, profile, compatibility, level, 4-byte NAL lengths, one SPS
        bytes([1, sps[1], sps[2], sps[3], 0xFF, 0xE1]),
        struct.pack(">H", len(sps)), sps,
        b"\x01", struct.pack(">H", len(pps)), pps,
    )


def init_segment(sps: bytes, pps: bytes, width: int, height: int) -> bytes:
    """``ftyp`` + ``moov`` for a single H.264 track with no samples of its own."""
    ftyp = box(b"ftyp", b"isom", struct.pack(">I", 0x200), b"isomiso2avc1mp41")
    mvhd = full_box(
        b"mvhd", 0, 0,
        struct.pack(">IIII", 0, 0, TIMESCALE, 0),
        struct.pack(">IH", 0x00010000, 0x0100), bytes(10),
        _MATRIX, bytes(24), struct.pack(">I", 2),
    )
    tkhd = full_box(
        b"tkhd", 0, 0x000003,  # enabled, in movie
        struct.pack(">IIIII", 0, 0, 1, 0, 0), bytes(8),
        struct.pack(">hhhH", 0, 0, 0, 0), _MATRIX,
        struct.pack(">II", width << 16, height << 16),
    )
    mdhd = full_box(b"mdhd", 0, 0, struct.pack(">IIIIHH", 0, 0, TIMESCALE, 0, 0x55C4, 0))
    hdlr = full_box(b"hdlr", 0, 0, bytes(4), b"vide", bytes(12), b"GORGONA live\x00")
    vmhd = full_box(b"vmhd", 0, 1, bytes(8))
    dinf = box(b"dinf", full_box(b"dref", 0, 0, struct.pack(">I", 1), full_box(b"url ", 0, 1)))
    avc1 = box(
        b"avc1",
        bytes(6), struct.pack(">H", 1),  # reserved, data_reference_index
        bytes(16),  # pre_defined / reserved
        struct.pack(">HH", width, height),
        struct.pack(">II", 0x00480000, 0x00480000),  # 72 dpi
        bytes(4), struct.pack(">H", 1), bytes(32),  # reserved, frame_count, compressor name
        struct.pack(">Hh", 0x0018, -1),  # depth, pre_defined
        _avcc(sps, pps),
    )
    stsd = full_box(b"stsd", 0, 0, struct.pack(">I", 1), avc1)
    empty = struct.pack(">I", 0)
    stbl = box(
        b"stbl", stsd,
        full_box(b"stts", 0, 0, empty), full_box(b"stsc", 0, 0, empty),
        full_box(b"stsz", 0, 0, empty, empty), full_box(b"stco", 0, 0, empty),
    )
    trak = box(b"trak", tkhd, box(b"mdia", mdhd, hdlr, box(b"minf", vmhd, dinf, stbl)))
    trex = full_box(b"trex", 0, 0, struct.pack(">IIIII", 1, 1, 0, 0, 0))
    return ftyp + box(b"moov", mvhd, trak, box(b"mvex", trex))


def sample_from_nals(nals: list[bytes]) -> bytes:
    """Length-prefixed NAL units, as MP4 stores them. Parameter sets live in ``avcC`` instead."""
    return b"".join(
        struct.pack(">I", len(n)) + n
        for n in nals
        if nal_type(n) not in (NAL_SPS, NAL_PPS, NAL_AUD)
    )


def media_segment(sequence: int, decode_time: int, duration: int, sample: bytes,
                  keyframe: bool) -> bytes:
    """One ``moof`` + ``mdat`` carrying a single frame."""

    def moof(data_offset: int) -> bytes:
        mfhd = full_box(b"mfhd", 0, 0, struct.pack(">I", sequence))
        tfhd = full_box(b"tfhd", 0, 0x020000, struct.pack(">I", 1))  # default-base-is-moof
        tfdt = full_box(b"tfdt", 1, 0, struct.pack(">Q", decode_time))
        trun = full_box(
            b"trun", 0, 0x000001 | 0x000100 | 0x000200 | 0x000400,
            struct.pack(">Ii", 1, data_offset),
            struct.pack(">III", duration, len(sample), _KEY_SAMPLE if keyframe else _DELTA_SAMPLE),
        )
        return box(b"moof", mfhd, box(b"traf", tfhd, tfdt, trun))

    size = len(moof(0))
    return moof(size + 8) + box(b"mdat", sample)
