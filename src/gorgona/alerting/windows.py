"""Native Windows toast notifications via PowerShell + WinRT (no third-party dependency).

Builds a ToastGeneric XML (title, body, optional hero image = event snapshot) and shows it through
``Windows.UI.Notifications``. Runs PowerShell headless; all dynamic text is XML-escaped, and the
script is passed as a temp file (never string-interpolated into a shell command line).
"""

from __future__ import annotations

import base64
import contextlib
import subprocess
import tempfile
import time
from pathlib import Path
from xml.sax.saxutils import escape

from ..core.clock import wall_ms
from ..obs.logging import get_logger
from .base import AlertPayload
from .windows_identity import APP_ID, ensure_identity

log = get_logger("ALERT", "gorgona.alert.windows")

_CREATE_NO_WINDOW = 0x08000000
_APP_ID = APP_ID

# Windows may not create the per-app setting until the first toast is submitted.
# Only ERROR_NOT_FOUND allows that first attempt. Never ignore a disabled setting.
_PS_SETTING = """
function Read-GorgonaSetting($notifier) {
    try {
        return $notifier.get_Setting().ToString()
    } catch {
        if ($_.Exception.GetBaseException().HResult -ne -2147023728) { throw }
        return 'Unregistered'
    }
}
"""

_PS_TEMPLATE = _PS_SETTING + """
$ErrorActionPreference = 'Stop'
$managerType = 'Windows.UI.Notifications.ToastNotificationManager, ' +
    'Windows.UI.Notifications, ContentType=WindowsRuntime'
$null = [Type]::GetType($managerType)
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom, ContentType=WindowsRuntime] | Out-Null
$xml = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{TOAST_BASE64}'))
$doc = New-Object Windows.Data.Xml.Dom.XmlDocument
$doc.LoadXml($xml)
$toast = New-Object Windows.UI.Notifications.ToastNotification $doc
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{APP_ID}')
$setting = Read-GorgonaSetting $notifier
if ($setting -notin 'Enabled', 'Unregistered') {
    throw ('Windows notifications disabled: ' + $setting)
}
$notifier.Show($toast)
if ($setting -eq 'Unregistered') {
    $fresh = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{APP_ID}')
    if ((Read-GorgonaSetting $fresh) -ne 'Enabled') {
        throw 'Windows notification registration was not confirmed'
    }
}
"""

# The same question the toast script asks before showing anything - and nothing shown.
_PS_PROBE = _PS_SETTING + """
$ErrorActionPreference = 'Stop'
$managerType = 'Windows.UI.Notifications.ToastNotificationManager, ' +
    'Windows.UI.Notifications, ContentType=WindowsRuntime'
$null = [Type]::GetType($managerType)
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{APP_ID}')
Write-Output (Read-GorgonaSetting $notifier)
"""


class WindowsNotifier:
    name = "windows"

    def __init__(self, enabled: bool = True, *, dashboard_port: int = 8765) -> None:
        self._dashboard_port = dashboard_port
        self._enabled = enabled
        self._registered = False
        self._tmp = Path(tempfile.gettempdir()) / "gorgona_toasts"
        self._tmp.mkdir(parents=True, exist_ok=True)

    def enabled(self) -> bool:
        return self._enabled

    def probe(self) -> str | None:
        """What stands in the way of a notification being seen, or None.

        Asked when the dispatcher starts, so "notifications switched off in Windows settings"
        shows on the dashboard at once - on 23 September it had been off for days, surfacing
        only as each alert failed. None also when Windows could not be asked at all.
        """
        try:
            if not self._registered:
                ensure_identity()
                self._registered = True
            ps1 = self._tmp / f"probe_{wall_ms()}.ps1"
            ps1.write_text(_PS_PROBE.replace("{APP_ID}", _APP_ID), encoding="utf-8")
            try:
                proc = subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                     "-File", str(ps1)],
                    capture_output=True, text=True, timeout=15, creationflags=_CREATE_NO_WINDOW,
                )
            finally:
                with contextlib.suppress(OSError):
                    ps1.unlink()
        except Exception as exc:
            log.debug("could not ask Windows about notifications: %s", exc)
            return None
        lines = proc.stdout.strip().splitlines() if proc.returncode == 0 else []
        setting = lines[-1].strip() if lines else ""
        if not setting or setting in {"Enabled", "Unregistered"}:
            return None
        return f"Windows notifications disabled: {setting}"

    def send(self, payload: AlertPayload) -> None:
        import winreg

        if not self._registered:
            ensure_identity()
            self._registered = True
        # Give Windows a readable application name in notification settings.
        with winreg.CreateKey(
            winreg.HKEY_CURRENT_USER, rf"Software\Classes\AppUserModelId\{_APP_ID}"
        ) as key:
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, "GORGONA Camera Monitor")
        for old_image in self._tmp.glob("snap_*.jpg"):
            if old_image.stat().st_mtime < time.time() - 86400:
                old_image.unlink(missing_ok=True)
        image_xml = ""
        if payload.snapshot_jpeg:
            img_path = self._tmp / f"snap_{wall_ms()}.jpg"
            img_path.write_bytes(payload.snapshot_jpeg)
            image_xml = f'<image placement="hero" src="{escape(str(img_path))}"/>'
        toast_xml = (
            f'<toast activationType="protocol" launch="http://127.0.0.1:{self._dashboard_port}/">'
            '<visual><binding template="ToastGeneric">'
            f"{image_xml}"
            f"<text>{escape(payload.title)}</text>"
            f"<text>{escape(payload.body)}</text>"
            "</binding></visual></toast>"
        )
        encoded = base64.b64encode(toast_xml.encode("utf-8")).decode("ascii")
        script = _PS_TEMPLATE.replace("{TOAST_BASE64}", encoded).replace("{APP_ID}", _APP_ID)
        ps1 = self._tmp / f"toast_{wall_ms()}.ps1"
        ps1.write_text(script, encoding="utf-8")
        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(ps1),
                ],
                capture_output=True,
                text=True,
                timeout=15,
                creationflags=_CREATE_NO_WINDOW,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"powershell toast failed: {proc.stderr.strip()[:160]}")
        finally:
            with contextlib.suppress(OSError):
                ps1.unlink()
