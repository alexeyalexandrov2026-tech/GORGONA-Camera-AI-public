"""Bounded DNS-SD legacy unicast replies for camera services (RFC 6762/6763)."""

from __future__ import annotations

import re
import socket
import struct
from dataclasses import dataclass, field

from .onboarding import _local

SERVICES = ("_rtsp._tcp.local", "_rtsps._tcp.local", "_onvif._tcp.local", "_nvr._tcp.local")
type Name = tuple[bytes, ...]
_MAX_FOLLOWUPS = 32
_MAX_INSTANCES = 64


@dataclass(frozen=True)
class _Question:
    service: str
    owner: Name
    kind: int
    sender: str = ""

    def encode(self, ident: int) -> bytes:
        labels = b"".join(bytes([len(label)]) + label for label in self.owner)
        return (struct.pack("!6H", ident, 0, 1, 0, 0, 0) + labels + b"\0"
                + struct.pack("!HH", self.kind, 1))


@dataclass(frozen=True)
class Service:
    service: str
    host: str
    port: int
    path: str


def _browse(service: str) -> _Question:
    if service not in SERVICES:
        raise ValueError("Unexpected service")
    return _Question(service, tuple(service.encode("ascii").split(b".")), 12)


def query(ident: int, service: str) -> bytes:
    return _browse(service).encode(ident)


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


@dataclass
class _Records:
    instances: set[Name] = field(default_factory=set)
    targets: dict[Name, tuple[Name, int]] = field(default_factory=dict)
    hosts: set[Name] = field(default_factory=set)
    paths: dict[Name, str] = field(default_factory=dict)

    def resolved(self, service: str, sender: str) -> list[Service]:
        return [
            Service(service, sender, port, self.paths.get(instance, ""))
            for instance, (host, port) in self.targets.items()
            if instance in self.instances and host in self.hosts
        ]


def _records(data: bytes, sender: str, ident: int, request: _Question) -> _Records | None:
    if len(data) > 9000 or not _local(sender) or (request.sender and request.sender != sender):
        return None
    wanted = _browse(request.service).owner
    try:
        tid, flags, qd, an, ns, ar = struct.unpack_from("!6H", data)
        if tid != ident or flags & 0xFA0F != 0x8000 or qd > 1 or an + ns + ar > 96:
            return None
        pos = 12
        if qd:
            question, pos = _name(data, pos)
            if (question != request.owner
                    or struct.unpack_from("!HH", data, pos) != (request.kind, 1)):
                return None
            pos += 4
        records = _Records()
        for _ in range(an + ns + ar):
            owner, start = _name(data, pos)
            kind, cls, ttl, size = struct.unpack_from("!HHIH", data, start)
            start += 10
            pos = start + size
            if pos > len(data):
                return None
            if not ttl or cls & 0x7FFF != 1:
                continue
            if kind == 12 and request.kind == 12 and owner == wanted:
                instance, end = _name(data, start)
                if (end == pos and instance[1:] == wanted
                        and not any(c < 32 or c == 127 for c in instance[0])):
                    records.instances.add(instance)
            elif kind == 33 and size >= 7 and owner[1:] == wanted:
                port = struct.unpack_from("!H", data, start + 4)[0]
                target, end = _name(data, start + 6)
                if (end == pos and port and len(target) >= 2 and target[-1] == b"local"
                        and all(re.fullmatch(rb"[a-z0-9_-]+", label) for label in target[:-1])):
                    records.targets[owner] = target, port
            elif kind == 1 and size == 4 and socket.inet_ntoa(data[start:pos]) == sender:
                records.hosts.add(owner)
            elif kind == 16 and request.service.startswith(("_rtsp.", "_rtsps.")):
                records.paths[owner] = _path(data[start:pos])
        return records
    except (IndexError, ValueError, struct.error):
        return None


def parse(data: bytes, sender: str, ident: int, service: str) -> list[Service]:
    """Compatibility entry point for a complete single-packet announcement."""
    if service not in SERVICES:
        return []
    records = _records(data, sender, ident, _browse(service))
    return records.resolved(service, sender) if records else []


class Browser:
    """One interface, one search. Resolve missing DNS-SD records only over link multicast."""

    def __init__(self, first: int) -> None:
        if not 1 <= first <= 65536 - len(SERVICES):
            raise ValueError("Invalid DNS transaction range")
        self._first = first
        self._requests = {first + i: _browse(s) for i, s in enumerate(SERVICES)}
        self._answers: dict[tuple[str, str], _Records] = {}
        self._count = 0

    def initial(self) -> list[bytes]:
        return [q.encode(i) for i, q in self._requests.items() if q.kind == 12]

    def receive(self, data: bytes, sender: str) -> list[bytes]:
        ident = int.from_bytes(data[:2])
        request = self._requests.get(ident)
        if request is None:
            return []
        packet = _records(data, sender, ident, request)
        if packet is None:
            return []
        service = request.service
        key = sender, service
        if key not in self._answers:
            if not packet.instances or self._count >= _MAX_INSTANCES:
                return []
            self._answers[key] = _Records()
        state = self._answers[key]
        for instance in sorted(packet.instances - state.instances):
            if self._count >= _MAX_INSTANCES:
                break
            state.instances.add(instance)
            self._count += 1

        # Never import another sender's data, unrelated records or arbitrary hostnames.
        missing: list[_Question] = []
        for instance in sorted(state.instances):
            if (request.kind in (12, 33) and (request.kind == 12 or request.owner == instance)
                    and instance in packet.targets):
                state.targets.setdefault(instance, packet.targets[instance])
            if instance in packet.paths and (request.kind == 12 or request.owner == instance):
                state.paths.setdefault(instance, packet.paths[instance])
            if instance not in state.targets:
                missing.append(_Question(service, instance, 33, sender))
            else:
                host, _ = state.targets[instance]
                if host in packet.hosts and (request.kind != 1 or request.owner == host):
                    state.hosts.add(host)
                if host not in state.hosts:
                    missing.append(_Question(service, host, 1, sender))
            if service.startswith(("_rtsp.", "_rtsps.")) and instance not in state.paths:
                missing.append(_Question(service, instance, 16, sender))

        queries = []
        for item in missing:
            if len(self._requests) >= len(SERVICES) + _MAX_FOLLOWUPS:
                break
            if item in self._requests.values():
                continue
            next_id = (self._first - 1 + len(self._requests)) % 65535 + 1
            self._requests[next_id] = item
            queries.append(item.encode(next_id))
        return queries

    def results(self) -> list[Service]:
        return [item for (host, service), records in self._answers.items()
                for item in records.resolved(service, host)]

    def incomplete(self) -> int:
        return self._count - len(self.results())
