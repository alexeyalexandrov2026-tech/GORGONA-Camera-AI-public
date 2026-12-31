"""Install the per-user Start Menu identity required by desktop Windows toasts."""

from __future__ import annotations

import ctypes as C
import os
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

APP_ID = "GORGONA.CameraMonitor"


class GUID(C.Structure):
    _fields_ = [("data", C.c_ubyte * 16)]

    @classmethod
    def parse(cls, value: str) -> GUID:
        return cls((C.c_ubyte * 16).from_buffer_copy(uuid.UUID(value).bytes_le))


class PropertyKey(C.Structure):
    _fields_ = [("fmtid", GUID), ("pid", C.c_ulong)]


class PropVariant(C.Structure):
    # VT_LPWSTR uses the first pointer of the union. Reserve the entire union.
    _fields_ = [("vt", C.c_ushort), ("reserved", C.c_ushort * 3), ("data", C.c_void_p * 2)]


def _method(obj: C.c_void_p, index: int, *args: Any) -> Callable[..., Any]:
    table = C.cast(obj, C.POINTER(C.POINTER(C.c_void_p))).contents
    return C.WINFUNCTYPE(C.c_long, C.c_void_p, *args)(table[index])


def _check(hr: int) -> None:
    if hr < 0:
        raise OSError(f"Windows notification identity registration failed: 0x{hr & 0xFFFFFFFF:08X}")


def ensure_identity() -> Path:
    """Create our own shortcut, with shell property System.AppUserModel.ID.

    No elevation or additional package is needed. All COM objects are owned by
    the calling thread and released before its COM apartment is uninitialized.
    """
    if sys.platform != "win32":
        raise OSError("Windows notifications require Windows")
    programs = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs"
    shortcut = programs / "GORGONA Camera Monitor.lnk"
    root = Path(os.environ.get("GORGONA_ROOT", Path(__file__).resolve().parents[3]))
    target = root / "runtime/pythonw.exe"
    entry = root / "scripts/run_service.py"
    if not target.is_file() or not entry.is_file():
        raise FileNotFoundError("GORGONA runtime or service entry point is missing")
    programs.mkdir(parents=True, exist_ok=True)
    ole = C.WinDLL("ole32")
    ole.CoInitializeEx.argtypes = [C.c_void_p, C.c_ulong]
    ole.CoInitializeEx.restype = C.c_long
    hr = ole.CoInitializeEx(None, 2)
    initialized = hr >= 0
    if hr != -2147417850:  # RPC_E_CHANGED_MODE: caller already has a COM apartment.
        _check(hr)
    link, store, persist = C.c_void_p(), C.c_void_p(), C.c_void_p()
    try:
        clsid = GUID.parse("00021401-0000-0000-C000-000000000046")
        iid = GUID.parse("000214F9-0000-0000-C000-000000000046")
        ole.CoCreateInstance.argtypes = [
            C.POINTER(GUID),
            C.c_void_p,
            C.c_ulong,
            C.POINTER(GUID),
            C.POINTER(C.c_void_p),
        ]
        _check(ole.CoCreateInstance(C.byref(clsid), None, 1, C.byref(iid), C.byref(link)))
        _check(_method(link, 20, C.c_wchar_p)(link, str(target)))
        _check(_method(link, 11, C.c_wchar_p)(link, f'"{entry}"'))
        _check(_method(link, 9, C.c_wchar_p)(link, str(root)))
        _check(_method(link, 7, C.c_wchar_p)(link, "GORGONA Camera Monitor"))
        iid_store = GUID.parse("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99")
        _check(
            _method(link, 0, C.POINTER(GUID), C.POINTER(C.c_void_p))(
                link, C.byref(iid_store), C.byref(store)
            )
        )
        key = PropertyKey(GUID.parse("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"), 5)
        app_id = C.create_unicode_buffer(APP_ID)
        value = PropVariant()
        value.vt = 31  # VT_LPWSTR; app_id retains ownership of this string.
        value.data[0] = C.cast(app_id, C.c_void_p)
        _check(
            _method(store, 6, C.POINTER(PropertyKey), C.POINTER(PropVariant))(
                store, C.byref(key), C.byref(value)
            )
        )
        _check(_method(store, 7)(store))
        iid_persist = GUID.parse("0000010B-0000-0000-C000-000000000046")
        _check(
            _method(link, 0, C.POINTER(GUID), C.POINTER(C.c_void_p))(
                link, C.byref(iid_persist), C.byref(persist)
            )
        )
        _check(_method(persist, 6, C.c_wchar_p, C.c_int)(persist, str(shortcut), 1))
    finally:
        for obj in (persist, store, link):
            if obj:
                _method(obj, 2)(obj)
        if initialized:
            ole.CoUninitialize()
    return shortcut
