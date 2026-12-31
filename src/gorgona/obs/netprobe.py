"""Small, read-only probes of this PC's network and power, straight from Windows.

No child processes and no administrator rights: ICMP echo through iphlpapi (what ping.exe
uses), the Wi-Fi link through the WLAN API (what "netsh wlan show interfaces" prints) and the
routing table through iphlpapi. Everything returns None when it cannot tell - on another system,
without a Wi-Fi adapter, or when Windows refuses - and never raises.
"""

from __future__ import annotations

import ctypes
import socket
import struct
import sys
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any

from .logging import get_logger

log = get_logger("SYSTEM", "gorgona.netprobe")


@dataclass(frozen=True, slots=True)
class WifiLink:
    connected: bool
    ssid: str = ""
    signal_pct: int = 0  # Windows' link quality, 0-100 (the "Signal" of netsh)
    rx_mbps: float = 0.0
    tx_mbps: float = 0.0
    channel: int = 0

    @property
    def band(self) -> str:
        if not self.channel:
            return ""
        return "2.4 GHz" if self.channel <= 14 else "5 GHz"


@dataclass(frozen=True, slots=True)
class PowerState:
    plugged: bool
    percent: float | None = None  # None: a desktop, no battery
    seconds_left: int | None = None


def _address(host: str) -> int | None:
    """An IPv4 address as Windows' IPAddr (network byte order in a little-endian ULONG)."""
    try:
        packed = socket.inet_aton(socket.gethostbyname(host))
    except OSError:
        return None
    return int(struct.unpack("<L", packed)[0])


# -- ICMP echo -------------------------------------------------------------------------------------
class IcmpPinger:
    """One echo at a time; keep one per thread. ``ping`` returns milliseconds or None."""

    def __init__(self) -> None:
        self._handle: int | None = None
        self._lib: Any = None
        if sys.platform != "win32":
            return
        try:
            lib = ctypes.WinDLL("iphlpapi", use_last_error=True)
            lib.IcmpCreateFile.restype = wintypes.HANDLE
            lib.IcmpSendEcho.argtypes = [wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p,
                                         wintypes.WORD, ctypes.c_void_p, ctypes.c_void_p,
                                         wintypes.DWORD, wintypes.DWORD]
            lib.IcmpSendEcho.restype = wintypes.DWORD
            lib.IcmpCloseHandle.argtypes = [wintypes.HANDLE]
            handle = lib.IcmpCreateFile()
            if handle and handle != wintypes.HANDLE(-1).value:
                self._lib, self._handle = lib, handle
        except (OSError, AttributeError) as exc:
            log.debug("ICMP not available: %s", exc)

    def ping(self, host: str, timeout_ms: int = 800) -> float | None:
        if self._handle is None:
            return None
        address = _address(host)
        if address is None:
            return None
        payload = b"gorgona-probe"
        reply = ctypes.create_string_buffer(256)
        count = self._lib.IcmpSendEcho(self._handle, address, payload, len(payload), None,
                                       reply, len(reply), timeout_ms)
        if not count:
            return None
        # ICMP_ECHO_REPLY: Address (ULONG), Status (ULONG), RoundTripTime (ULONG), ...
        _addr, status, rtt = struct.unpack_from("<LLL", reply.raw)
        return float(rtt) if status == 0 else None

    def close(self) -> None:
        if self._handle is not None:
            self._lib.IcmpCloseHandle(self._handle)
            self._handle = None


# -- the Wi-Fi link --------------------------------------------------------------------------------
class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


class _InterfaceInfo(ctypes.Structure):
    _fields_ = [("InterfaceGuid", _GUID), ("strInterfaceDescription", ctypes.c_wchar * 256),
                ("isState", wintypes.DWORD)]


class _InterfaceList(ctypes.Structure):
    _fields_ = [("dwNumberOfItems", wintypes.DWORD), ("dwIndex", wintypes.DWORD),
                ("InterfaceInfo", _InterfaceInfo * 1)]


class _Ssid(ctypes.Structure):
    _fields_ = [("uSSIDLength", wintypes.ULONG), ("ucSSID", ctypes.c_ubyte * 32)]


class _Association(ctypes.Structure):
    _fields_ = [("dot11Ssid", _Ssid), ("dot11BssType", wintypes.DWORD),
                ("dot11Bssid", ctypes.c_ubyte * 6), ("dot11PhyType", wintypes.DWORD),
                ("uDot11PhyIndex", wintypes.ULONG), ("wlanSignalQuality", wintypes.ULONG),
                ("ulRxRate", wintypes.ULONG), ("ulTxRate", wintypes.ULONG)]


class _Security(ctypes.Structure):
    _fields_ = [("bSecurityEnabled", wintypes.BOOL), ("bOneXEnabled", wintypes.BOOL),
                ("dot11AuthAlgorithm", wintypes.DWORD), ("dot11CipherAlgorithm", wintypes.DWORD)]


class _Connection(ctypes.Structure):
    _fields_ = [("isState", wintypes.DWORD), ("wlanConnectionMode", wintypes.DWORD),
                ("strProfileName", ctypes.c_wchar * 256),
                ("wlanAssociationAttributes", _Association),
                ("wlanSecurityAttributes", _Security)]


_CONNECTED = 1  # wlan_interface_state_connected
_OPCODE_CURRENT_CONNECTION = 7
_OPCODE_CHANNEL_NUMBER = 8


class WifiReader:
    """The connected Wi-Fi link, or WifiLink(connected=False), or None without a WLAN adapter."""

    def __init__(self) -> None:
        self._lib: Any = None
        self._handle = wintypes.HANDLE()
        if sys.platform != "win32":
            return
        try:
            lib = ctypes.WinDLL("wlanapi", use_last_error=True)
            negotiated = wintypes.DWORD()
            if lib.WlanOpenHandle(2, None, ctypes.byref(negotiated),
                                  ctypes.byref(self._handle)) == 0:
                self._lib = lib
        except OSError as exc:  # no WLAN service: a desktop on a cable
            log.debug("WLAN API not available: %s", exc)

    def read(self) -> WifiLink | None:
        if self._lib is None:
            return None
        lib = self._lib
        listing = ctypes.POINTER(_InterfaceList)()
        if lib.WlanEnumInterfaces(self._handle, None, ctypes.byref(listing)) != 0:
            return None
        try:
            count = listing.contents.dwNumberOfItems
            if not count:
                return None
            infos = ctypes.cast(ctypes.byref(listing.contents.InterfaceInfo),
                                ctypes.POINTER(_InterfaceInfo * count)).contents
            for info in infos:
                if info.isState == _CONNECTED:
                    return self._connection(info.InterfaceGuid)
            return WifiLink(connected=False)
        finally:
            lib.WlanFreeMemory(listing)

    def _connection(self, guid: _GUID) -> WifiLink:
        lib = self._lib
        size = wintypes.DWORD()
        data = ctypes.c_void_p()
        kind = wintypes.DWORD()
        if lib.WlanQueryInterface(self._handle, ctypes.byref(guid), _OPCODE_CURRENT_CONNECTION,
                                  None, ctypes.byref(size), ctypes.byref(data),
                                  ctypes.byref(kind)) != 0 or not data.value:
            return WifiLink(connected=True)
        try:
            conn = ctypes.cast(data, ctypes.POINTER(_Connection)).contents
            assoc = conn.wlanAssociationAttributes
            length = min(int(assoc.dot11Ssid.uSSIDLength), 32)
            ssid = bytes(assoc.dot11Ssid.ucSSID[:length]).decode("utf-8", "replace")
            link = WifiLink(connected=conn.isState == _CONNECTED, ssid=ssid,
                            signal_pct=int(assoc.wlanSignalQuality),
                            rx_mbps=round(assoc.ulRxRate / 1000, 1),
                            tx_mbps=round(assoc.ulTxRate / 1000, 1))
        finally:
            lib.WlanFreeMemory(data)
        channel = 0
        if lib.WlanQueryInterface(self._handle, ctypes.byref(guid), _OPCODE_CHANNEL_NUMBER, None,
                                  ctypes.byref(size), ctypes.byref(data),
                                  ctypes.byref(kind)) == 0 and data.value:
            channel = int(ctypes.cast(data, ctypes.POINTER(wintypes.ULONG)).contents.value)
            lib.WlanFreeMemory(data)
        return WifiLink(link.connected, link.ssid, link.signal_pct, link.rx_mbps, link.tx_mbps,
                        channel)

    def close(self) -> None:
        if self._lib is not None:
            self._lib.WlanCloseHandle(self._handle, None)
            self._lib = None


# -- the router in front of a host -----------------------------------------------------------------
class _ForwardRow(ctypes.Structure):
    _fields_ = [(name, wintypes.DWORD) for name in (
        "dest", "mask", "policy", "next_hop", "if_index", "type", "proto", "age", "next_hop_as",
        "metric1", "metric2", "metric3", "metric4", "metric5")]


def lan_gateway(host: str) -> str | None:
    """The default gateway on the interface this PC uses to reach ``host`` (the router)."""
    if sys.platform != "win32":
        return None
    address = _address(host)
    if address is None:
        return None
    try:
        lib = ctypes.WinDLL("iphlpapi")
        index = wintypes.DWORD()
        if lib.GetBestInterface(wintypes.DWORD(address), ctypes.byref(index)) != 0:
            return None
        size = wintypes.ULONG(0)
        lib.GetIpForwardTable(None, ctypes.byref(size), False)
        if not size.value:
            return None
        buffer = ctypes.create_string_buffer(size.value)
        if lib.GetIpForwardTable(buffer, ctypes.byref(size), False) != 0:
            return None
        (entries,) = struct.unpack_from("<L", buffer.raw)
        rows = (_ForwardRow * entries).from_buffer_copy(buffer.raw, 4)
    except (OSError, ValueError) as exc:
        log.debug("routing table not available: %s", exc)
        return None
    defaults = [r for r in rows if r.dest == 0 and r.mask == 0 and r.if_index == index.value
                and r.next_hop]
    if not defaults:
        return None
    best = min(defaults, key=lambda r: r.metric1)
    return socket.inet_ntoa(struct.pack("<L", best.next_hop))


# -- power -----------------------------------------------------------------------------------------
def power_state() -> PowerState | None:
    try:
        import psutil

        battery = psutil.sensors_battery()
    except (ImportError, OSError, RuntimeError):
        return None
    if battery is None:
        return PowerState(plugged=True)
    left = battery.secsleft
    known = isinstance(left, int) and left >= 0
    return PowerState(plugged=bool(battery.power_plugged), percent=float(battery.percent),
                      seconds_left=int(left) if known else None)
