"""Per-user Windows protection for camera settings, bound to the variable name."""

from __future__ import annotations

import base64
import ctypes
import sys
from ctypes import wintypes

from ..core.errors import ConfigError

PREFIX = "dpapi:v1:"


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def _transform(key: str, value: bytes, *, encrypt: bool) -> bytes:
    if sys.platform != "win32":
        raise ConfigError("A Windows user profile is required to open protected credentials")
    data = ctypes.create_string_buffer(value)
    context = ctypes.create_string_buffer(("gorgona/camera/v1/" + key).encode())
    incoming = _Blob(len(value), ctypes.addressof(data))
    entropy = _Blob(len(context) - 1, ctypes.addressof(context))
    output = _Blob()
    dll = ctypes.WinDLL("crypt32", use_last_error=True)
    fn = dll.CryptProtectData if encrypt else dll.CryptUnprotectData
    ptr = ctypes.POINTER(_Blob)
    fn.argtypes = [ptr, ctypes.c_void_p, ptr, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ptr]
    fn.restype = wintypes.BOOL
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    try:
        # CRYPTPROTECT_UI_FORBIDDEN. Never use machine-wide scope.
        if not fn(
            ctypes.byref(incoming), None, ctypes.byref(entropy), None, None, 1, ctypes.byref(output)
        ):
            raise ConfigError("Windows could not protect or open camera credentials")
        return ctypes.string_at(output.data, output.size)
    finally:
        ctypes.memset(ctypes.addressof(data), 0, len(data))
        if output.data:
            ctypes.memset(output.data, 0, output.size)
            free(output.data)


def protect(key: str, value: str) -> str:
    if any(c in value for c in "\r\n\x00"):
        raise ConfigError("credentials cannot contain line breaks or NUL")
    if sys.platform != "win32":
        return value
    return PREFIX + base64.b64encode(_transform(key, value.encode(), encrypt=True)).decode()


def reveal(key: str, value: str) -> str:
    if not value.startswith(PREFIX):
        return value
    try:
        data = base64.b64decode(value[len(PREFIX) :], validate=True)
        return _transform(key, data, encrypt=False).decode()
    except ValueError:
        raise ConfigError("Unreadable Windows camera credentials") from None
