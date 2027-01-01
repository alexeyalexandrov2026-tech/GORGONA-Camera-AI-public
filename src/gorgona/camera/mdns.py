"""Bounded DNS-SD legacy unicast replies for camera services (RFC 6762/6763)."""

from __future__ import annotations

import re
import socket
import struct
from dataclasses import dataclass

from .onboarding import _local

SERVICES = ("_rtsp._tcp.local", "_rtsps._tcp.local", "_onvif._tcp.local", "_nvr._tcp.local")
type Name = tuple[bytes, ...]


@dataclass(frozen=True)
class Service:
    service: str
    host: str
    port: int
    path: str


def query(ident: int, service: str) -> bytes:
    if service not in SERVICES:
        raise ValueError("Unexpected service")
    labels = b"".join(bytes([len(s)]) + s.encode("ascii") for s in service.split("."))
    return struct.pack("!6H", ident, 0, 1, 0, 0, 0) + labels + b"\0\0\x0c\0\x01"


def _name(data: bytes, pos: int) -> tuple[Name, int]:
    labels: list[bytes] = []
    resume = 0
    size = 1
    for _ in range(64):
        length = data[pos]
        if not length:
            return tuple(labels), resume or pos + 1
        if length & 0xC0 == 0xC0:
            pointer = ((length & 63) << 8) | data[pos + 1]
            if not 12 <= pointer < pos:
                raise ValueError
            resume = resume or pos + 2
            pos = pointer
            continue
        size += 1 + length
        if length > 63 or size > 255:
            raise ValueError
        labels.append(data[pos + 1:pos + 1 + length].lower())
        pos += 1 + length
    raise ValueError


def _path(raw: bytes) -> str:
    pos = 0
    while pos < len(raw):
        end = pos + 1 + raw[pos]
        if end > len(raw):
            raise ValueError
        key, _, value = raw[pos + 1:end].partition(b"=")
        if (key.lower() == b"path" and re.fullmatch(rb"/[a-zA-Z0-9._~/\-]{0,159}", value)
                and b"//" not in value and b".." not in value):
            return value.decode("ascii")
        pos = end
    return ""


def parse(data: bytes, sender: str, ident: int, service: str) -> list[Service]:
    """Require a complete, self-advertised record chain. Never resolve a supplied hostname."""
    if len(data) > 9000 or service not in SERVICES or not _local(sender):
        return []
    wanted = tuple(service.encode("ascii").split(b"."))
    try:
        tid, flags, qd, an, ns, ar = struct.unpack_from("!6H", data)
        if tid != ident or flags & 0xFA0F != 0x8000 or qd > 1 or an + ns + ar > 96:
            return []
        pos = 12
        if qd:
            question, pos = _name(data, pos)
            if question != wanted or struct.unpack_from("!HH", data, pos) != (12, 1):
                return []
            pos += 4
        instances: set[Name] = set()
        targets: dict[Name, tuple[Name, int]] = {}
        hosts: set[Name] = set()
        paths: dict[Name, str] = {}
        for _ in range(an + ns + ar):
            owner, start = _name(data, pos)
            kind, cls, ttl, size = struct.unpack_from("!HHIH", data, start)
            start += 10
            pos = start + size
            if pos > len(data):
                return []
            if not ttl or cls & 0x7FFF != 1:
                continue
            if kind == 12 and owner == wanted:
                instance, end = _name(data, start)
                if end == pos and instance[1:] == wanted:
                    instances.add(instance)
            elif kind == 33 and size >= 7:
                port = struct.unpack_from("!H", data, start + 4)[0]
                target, end = _name(data, start + 6)
                if end == pos and port and target and target[-1] == b"local":
                    targets[owner] = target, port
            elif kind == 1 and size == 4 and socket.inet_ntoa(data[start:pos]) == sender:
                hosts.add(owner)
            elif kind == 16 and service.startswith(("_rtsp.", "_rtsps.")):
                paths[owner] = _path(data[start:pos])
        return [
            Service(service, sender, port, paths.get(instance, ""))
            for instance, (host, port) in targets.items()
            if instance in instances and host in hosts
        ]
    except (IndexError, ValueError, struct.error):
        return []
