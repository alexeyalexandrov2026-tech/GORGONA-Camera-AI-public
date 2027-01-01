"""Local Windows direct-cable setup. No subnet sweep, authentication or adapter from HTTP."""
from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from uuid import UUID

from ..core.errors import ConfigError
from .hd import protocol

_LOCK = threading.Lock()
_LAN = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
_PS = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0"
_SCRIPT = Path(__file__).with_name("direct_link.ps1")
_SCRIPT_HASH = "87a3ef6959899d40ba6e423377943f4e0b7c392aeceb0e0fc12d5acc61cd31e4"


def _helper() -> str:
    text = _SCRIPT.read_text(encoding="ascii")
    if hashlib.sha256(text.encode("ascii")).hexdigest() != _SCRIPT_HASH:
        raise ConfigError("Cable setup helper changed. Repair the installation.")
    return text


@dataclass(frozen=True)
class Link:
    name: str
    guid: UUID
    local: str
    prefix: int
    peers: tuple[str, ...]
    routes: tuple[str, ...]

    @property
    def isolated(self) -> bool:
        return not self.local or IPv4Address(self.local).is_link_local


def plan(peer: str, routes: list[str]) -> tuple[str, int]:
    """Smallest ordinary subnet where both ends have distinct usable addresses."""
    try:
        ip = IPv4Address(peer)
        if any(ip in block for block in _LAN):
            for bits in range(30, 23, -1):
                net = IPv4Network((ip, bits), strict=False)
                if ip in (net.network_address, net.broadcast_address):
                    continue
                if any(net.overlaps(IPv4Network(route)) for route in routes):
                    raise ConfigError("Address overlaps another network. No changes made.")
                return str(ip + 1 if int(ip) % 4 < 2 else ip - 1), bits
    except ValueError:
        pass
    raise ConfigError("No usable private address on this cable. No changes made.")


def is_hd(packet: bytes) -> bool:
    try:
        _, cmd, _, size = protocol.parse_header(packet)
        return (cmd == protocol.CMD_MEDIA_HELLO and size == 4
                and protocol.parse_result(packet) == protocol.RESULT_OK
                and len(packet) == protocol.HEADER_SIZE + size)
    except ValueError:
        return False


def greeting(local: str, peer: str) -> bool:
    """Only read a bounded unsolicited media hello on the paired wire."""
    deadline = time.monotonic() + 1.6
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((local, 0))
            sock.settimeout(1.2)
            sock.connect((peer, 6002))
            data = bytearray()
            while len(data) < protocol.HEADER_SIZE + 4:
                sock.settimeout(max(0.01, deadline - time.monotonic()))
                chunk = sock.recv(protocol.HEADER_SIZE + 4 - len(data))
                if not chunk:
                    return False
                data.extend(chunk)
            return is_hd(bytes(data))
    except OSError:
        return False


def run_ps(command: str, timeout: int) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [str(_PS / "powershell.exe"), "-NoProfile", "-NonInteractive", "-Command", command],
        cwd=_PS, capture_output=True, creationflags=0x08000000, timeout=timeout,
    )


def links() -> list[Link]:
    if sys.platform != "win32":
        return []
    result = run_ps(_helper().split("# ELEVATED")[0], 10)
    if result.returncode:
        raise ConfigError("Windows adapter information unavailable.")
    try:
        return [Link(str(row["name"]), UUID(row["guid"]), str(row["local"]),
                     int(row["prefix"]), tuple(row["peers"]), tuple(row["routes"]))
                for row in json.loads(result.stdout)]
    except (KeyError, TypeError, ValueError) as exc:
        raise ConfigError("Could not read Windows network settings.") from exc


def candidate(link: Link) -> str | None:
    if link.isolated or len(link.peers) > 1:
        return None
    local = IPv4Address(link.local)
    net = IPv4Network((local, link.prefix), strict=False)
    if not any(net.subnet_of(block) for block in _LAN):
        return None
    if any(net.overlaps(IPv4Network(route)) for route in link.routes):
        return None
    if link.peers:
        peer = IPv4Address(link.peers[0])
    elif link.prefix == 30:
        peer = IPv4Address(int(local) ^ 3)
    else:
        return None
    if peer not in net or peer in (local, net.network_address, net.broadcast_address):
        return None
    return str(peer)


def find() -> tuple[list[str], str]:
    """Only one unambiguous gateway-free physical Ethernet interface is eligible."""
    ports = links()
    if len(ports) != 1:
        return [], ""
    link = ports[0]
    if link.isolated and len(link.peers) <= 1:
        return [], str(link.guid)
    peer = candidate(link)
    return ([peer] if peer and greeting(link.local, peer) else []), ""


def elevate(guid: UUID, action: str) -> int:
    # Only canonical UUIDs and server-generated constants enter the elevated command.
    script = _helper().split("# ELEVATED")[1]
    body = f"$guid=[guid]'{guid}'\n$until={int(time.time()) + 70}\n{action}\n{script}"
    if '"' in body or "\n'@" in body:
        raise ConfigError("Invalid cable helper.")
    wrapper = ("$ErrorActionPreference='Stop'\n$body=@'\n" + body + "\n'@\n"
               "$p=Start-Process -FilePath ($PSHOME+'\\powershell.exe') -WindowStyle Hidden "
               "-Verb RunAs -ArgumentList @('-NoProfile','-NonInteractive','-Command',"
               "('\"'+$body+'\"')) -Wait -PassThru\nexit $p.ExitCode")
    completed = run_ps(wrapper, 110)
    if completed.returncode == 1 and completed.stderr:
        raise ConfigError("Windows permission was not granted. No cable settings applied.")
    return completed.returncode & 0xFFFFFFFF


@dataclass(frozen=True)
class Proposal:
    guid: UUID
    peer: str
    local: str
    prefix: int
    expires: float


_pending: Proposal | None = None


def setup(guid: UUID, apply: bool) -> dict[str, str | int]:
    global _pending
    if not _LOCK.acquire(blocking=False):
        raise ConfigError("Cable setup is already running.")
    try:
        ports = links()
        if (len(ports) != 1 or ports[0].guid != guid or not ports[0].isolated
                or len(ports[0].peers) > 1):
            raise ConfigError("Cable or network changed. Search again.")
        link = ports[0]
        if not apply:
            _pending = None
            code = elevate(guid, "$listen=$true")
            if code < 0x0A000000:
                raise ConfigError("No unique recorder address. Check the direct cable, approve "
                                  "Windows access and retry with the recorder powered on.")
            peer = str(IPv4Address(code))
            local, bits = plan(peer, list(link.routes))
            _pending = Proposal(guid, peer, local, bits, time.monotonic() + 120)
            return {"host": peer, "local": local, "prefix": bits, "adapter": link.name}
        item, _pending = _pending, None
        if (not item or item.guid != guid or item.expires <= time.monotonic()
                or (link.peers and link.peers != (item.peer,))
                or plan(item.peer, list(link.routes)) != (item.local, item.prefix)):
            raise ConfigError("Network changed or approval expired. Search again.")
        code = elevate(guid, f"$listen=$false\n$local='{item.local}'\n"
                       f"$peer='{item.peer}'\n$bits={item.prefix}")
        if code == 8:
            raise ConfigError("Connection failed. Check Ethernet settings in Windows.")
        if code:
            raise ConfigError("HD recorder not confirmed or Windows access denied. "
                              "Check the cable and try again.")
        return {"host": item.peer}
    finally:
        _LOCK.release()
