"""The Start Menu identity Windows needs before it shows a desktop notification.

Only the parts that are logic are tested here: the error check, the GUID packing and the
refusals before any shell object is touched. The shortcut creation itself is COM against the
live shell; it is exercised by the service at start-up, not by the test suite.
"""

from __future__ import annotations

import ctypes
import uuid
from pathlib import Path

import pytest

from gorgona.alerting import windows_identity
from gorgona.alerting.windows_identity import GUID, PropVariant, _check, ensure_identity


def test_a_success_code_passes_and_a_failure_is_named_in_hex() -> None:
    _check(0)
    _check(1)  # S_FALSE is still success
    with pytest.raises(OSError, match="0x80070005"):
        _check(-2147024891)  # E_ACCESSDENIED


def test_a_guid_is_packed_the_way_com_reads_it() -> None:
    text = "886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"
    assert bytes(GUID.parse(text).data) == uuid.UUID(text).bytes_le


def test_the_propvariant_reserves_the_whole_union() -> None:
    """A PROPVARIANT is 16 bytes on 32-bit and 24 on 64-bit Windows; a short one corrupts memory."""
    assert ctypes.sizeof(PropVariant) == 8 + 2 * ctypes.sizeof(ctypes.c_void_p)


def test_other_systems_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows_identity.sys, "platform", "linux")
    with pytest.raises(OSError, match="require Windows"):
        ensure_identity()


@pytest.mark.windows_only
def test_a_missing_runtime_is_refused_before_the_shell_is_touched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("GORGONA_ROOT", str(tmp_path / "empty-install"))
    with pytest.raises(FileNotFoundError, match="runtime or service entry point"):
        ensure_identity()
    assert not (tmp_path / "appdata").exists(), "nothing written for a broken install"
