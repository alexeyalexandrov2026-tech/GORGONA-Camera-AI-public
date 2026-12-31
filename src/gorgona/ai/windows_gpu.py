"""Read DXGI adapter order used by DirectML; prefer a physical discrete GPU."""

from __future__ import annotations

import ctypes as C
import sys
import uuid
from collections.abc import Callable
from ctypes import wintypes as W
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Adapter:
    index: int
    name: str
    vendor: int
    vram: int


def adapters() -> list[Adapter]:
    if sys.platform != "win32":
        return []

    class GUID(C.Structure):
        _fields_ = [("bytes", C.c_ubyte * 16)]

    class Desc(C.Structure):
        _fields_ = [
            ("name", W.WCHAR * 128),
            ("vendor", W.UINT),
            ("device", W.UINT),
            ("subsystem", W.UINT),
            ("revision", W.UINT),
            ("vram", C.c_size_t),
            ("system_ram", C.c_size_t),
            ("shared_ram", C.c_size_t),
            ("luid", C.c_byte * 8),
            ("flags", W.UINT),
        ]

    def method(obj: C.c_void_p, index: int, result: Any, *args: Any) -> Callable[..., Any]:
        table = C.cast(obj, C.POINTER(C.POINTER(C.c_void_p))).contents
        return C.WINFUNCTYPE(result, C.c_void_p, *args)(table[index])

    iid = GUID(
        (C.c_ubyte * 16).from_buffer_copy(
            uuid.UUID("770aae78-f26f-4dba-a829-253c83d1b387").bytes_le
        )
    )
    factory = C.c_void_p()
    create = C.WinDLL("dxgi").CreateDXGIFactory1
    create.argtypes = [C.POINTER(GUID), C.POINTER(C.c_void_p)]
    create.restype = C.c_long
    if create(C.byref(iid), C.byref(factory)) != 0:
        raise OSError("DXGI factory unavailable")
    result = []
    try:
        for index in range(16):
            adapter = C.c_void_p()
            hr = method(factory, 12, C.c_long, W.UINT, C.POINTER(C.c_void_p))(
                factory, index, C.byref(adapter)
            )
            if hr != 0:
                break
            try:
                desc = Desc()
                if (
                    method(adapter, 10, C.c_long, C.POINTER(Desc))(adapter, C.byref(desc)) == 0
                    and not desc.flags & 2
                ):
                    result.append(Adapter(index, str(desc.name), int(desc.vendor), int(desc.vram)))
            finally:
                method(adapter, 2, W.ULONG)(adapter)
    finally:
        method(factory, 2, W.ULONG)(factory)
    return result


def preferred_adapter() -> Adapter | None:
    devices = adapters()
    return max(devices, key=lambda a: (a.vram, a.vendor == 0x10DE)) if devices else None
