"""Explicit, per-install LAN firewall rule; no router or global firewall changes."""

from __future__ import annotations

import ipaddress
import socket
import subprocess
from pathlib import Path

import psutil


def lan_addresses() -> list[dict[str, str]]:
    result = []
    stats = psutil.net_if_stats()
    for name, addresses in psutil.net_if_addrs().items():
        if name not in stats or not stats[name].isup:
            continue
        for address in addresses:
            if address.family != socket.AF_INET:
                continue
            ip = ipaddress.ip_address(address.address)
            if ip.is_private and not ip.is_loopback and not ip.is_link_local:
                result.append({"interface": name, "address": str(ip)})
    return result


def configure_firewall(root: Path, port: int, enabled: bool) -> None:
    result = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(root / "scripts/configure_firewall.ps1"),
            "-Mode",
            "enable" if enabled else "disable",
            "-Port",
            str(port),
            "-Program",
            str(root / "runtime/pythonw.exe"),
        ],
        capture_output=True,
        timeout=60,
        creationflags=0x08000000,
    )
    if result.returncode:
        raise OSError(
            "Windows did not apply the firewall rule. Administrator approval is required."
        )
