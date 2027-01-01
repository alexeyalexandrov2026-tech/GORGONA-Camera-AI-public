"""Local-owner source picker. Only camera-specific announcements and local capture names."""

from __future__ import annotations

import re
import secrets
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Literal

import psutil

from ..core.errors import ConfigError, DecodeError
from . import mdns, onboarding
from .ffmpeg import find_ffmpeg

SEARCH = onboarding._DISCOVERY
_CAMERA = b"urn:schemas-upnp-org:device:DigitalSecurityCamera:1"
_SSDP = (
    b"M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n"
    b'MAN: "ssdp:discover"\r\nMX: 2\r\nST: ' + _CAMERA + b"\r\n\r\n"
)


@dataclass(frozen=True)
class Source:
    kind: Literal["onvif", "rtsp", "usb", "recorder", "camera"]
    name: str
    via: str
    host: str = ""
    port: int = 0
    secure: bool = False
    channel: int = 0
    path: str = ""
    model: str = ""


@dataclass(frozen=True)
class Results:
    devices: list[Source]
    unavailable: list[str]
    interfaces: int


def interfaces() -> list[str]:
    stats = psutil.net_if_stats()
    found: list[str] = []
    for name, addresses in psutil.net_if_addrs().items():
        if name not in stats or not stats[name].isup:
            continue
        if name.casefold().startswith(("vethernet (wsl", "docker", "loopback ")):
            continue
        for addr in addresses:
            if addr.family == socket.AF_INET and onboarding._local(addr.address):
                found.append(addr.address)
    return list(dict.fromkeys(found))


def capture_devices(output: str) -> list[Source]:
    """Preserve DirectShow order, never expose the PnP path, audio endpoint or device ID."""
    found: list[Source] = []
    for line in output.splitlines():
        match = re.fullmatch(r"\s*@device_(pnp|cm|sw)_.*? \[(.+)] \(([^)]+)\)\s*", line)
        if not match:
            continue
        category, name, media = match.groups()
        # Some Windows drivers report no media type until opened.
        if "video" in media or (media == "none" and category == "pnp"):
            found.append(Source("usb", name[:100], "DirectShow", channel=len(found)))
            if len(found) == 32:
                break
    return found


def local_devices() -> list[Source]:
    if sys.platform != "win32":
        return []
    process = subprocess.run(
        [find_ffmpeg(), "-nostdin", "-hide_banner", "-sources", "dshow"],
        capture_output=True, creationflags=0x08000000, timeout=8, check=True,
    )
    return capture_devices((process.stdout + process.stderr).decode("utf8", "replace"))


def onvif_devices(address: str) -> list[Source]:
    return [
        Source("onvif", d.name or d.model or "ONVIF device", "ONVIF", d.host, d.port,
               d.secure, model=d.model)
        for d in onboarding.discover_on_interface(address)
    ]


def _ssdp_match(packet: bytes) -> bool:
    lines = packet.split(b"\r\n")
    return (
        lines[0].startswith(b"HTTP/1.1 200 ")
        and any(x.partition(b":")[0].lower() == b"st"
                and x.partition(b":")[2].strip() == _CAMERA for x in lines[1:])
    )


def network_devices(address: str) -> list[Source]:
    """Use ephemeral source ports for legacy unicast replies. Never fetch SSDP LOCATION."""
    found: dict[Source, None] = {}
    first = secrets.randbelow(65535 - len(mdns.SERVICES)) + 1
    requests = dict(enumerate(mdns.SERVICES, start=first))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind((address, 0))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(address))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        sock.sendto(_SSDP, ("239.255.255.250", 1900))
        for ident, service in requests.items():
            sock.sendto(mdns.query(ident, service), ("224.0.0.251", 5353))
        deadline = time.monotonic() + 3
        for _ in range(256):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or len(found) >= 64:
                break
            sock.settimeout(remaining)
            try:
                packet, (host, port) = sock.recvfrom(65535)
            except TimeoutError:
                break
            if not onboarding._local(host) or len(packet) > 9000 or host == address:
                continue
            if _ssdp_match(packet):
                found[Source("camera", "Network camera", "UPnP", host)] = None
                continue
            txid = int.from_bytes(packet[:2])
            if port != 5353 or txid not in requests:
                continue
            for desc in mdns.parse(packet, host, txid, requests[txid]):
                if desc.service.startswith("_nvr."):
                    source = Source("recorder", "Network recorder", "DNS-SD", host)
                elif desc.service.startswith("_onvif."):
                    source = Source("onvif", "ONVIF device", "DNS-SD", host, desc.port)
                else:
                    secure = desc.service.startswith("_rtsps.")
                    source = Source("rtsp", "RTSPS" if secure else "RTSP", "DNS-SD", host,
                                    desc.port, secure, path=desc.path)
                found[source] = None
    return list(found)[:64]


def find_sources() -> Results:
    if not SEARCH.acquire(blocking=False):
        raise ConfigError("Discovery is already running. Please wait.")
    try:
        unavailable = []
        try:
            addresses = interfaces()
        except (OSError, psutil.Error):
            addresses = []
        if not addresses:
            unavailable.append("LAN")
        if len(addresses) > 8:
            unavailable.append("Additional interfaces")
        devices: dict[tuple[str, str, int, bool, int, str], Source] = {}
        with ThreadPoolExecutor(max_workers=17) as pool:
            jobs = [("Local video", pool.submit(local_devices))]
            for address in addresses[:8]:
                jobs.append(("ONVIF", pool.submit(onvif_devices, address)))
                jobs.append(("DNS-SD / UPnP", pool.submit(network_devices, address)))
            for label, job in jobs:
                try:
                    results = job.result()
                except (OSError, subprocess.SubprocessError, DecodeError):
                    unavailable.append(label)
                    continue
                for d in results:
                    key = d.host, d.kind, d.port, d.secure, d.channel, d.path
                    if key not in devices or d.via == "ONVIF":
                        devices[key] = d
        resolved = {d.host for d in devices.values() if d.kind in ("onvif", "rtsp")}
        listed = [d for d in devices.values()
                  if d.kind not in ("recorder", "camera") or d.host not in resolved]
        listed.sort(key=lambda d: (d.kind == "usb", d.host, d.kind, d.port, d.channel))
        if len(listed) > 96:
            unavailable.append("Further results beyond 96 sources")
        return Results(listed[:96], list(dict.fromkeys(unavailable)), min(len(addresses), 8))
    finally:
        SEARCH.release()
