"""Per-user autostart via a logon Scheduled Task (no administrator rights required).

Runs ``pythonw.exe scripts\\run_service.py`` at user logon so monitoring starts with Windows,
headless (no console window), independent of any dashboard/terminal being open.
"""

from __future__ import annotations

import ntpath
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path
from xml.sax.saxutils import escape

from ..obs.logging import get_logger

log = get_logger("SYSTEM", "gorgona.autostart")

TASK_NAME = "GORGONA Camera Monitor"
_CREATE_NO_WINDOW = 0x08000000


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, creationflags=_CREATE_NO_WINDOW)


def _target(root: Path) -> str:
    pyw = root / "runtime" / "pythonw.exe"
    script = root / "scripts" / "run_service.py"
    return f'"{pyw}" "{script}"'


_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_VALUE = "GorgonaOneCherubim"


def _install_registry_run(root: Path) -> bool:
    """Fallback autostart: a per-user HKCU\\...\\Run value.

    Needed because Task Scheduler can be blocked by policy ("Access is denied") even for a
    per-user logon task. The Run key is per-user, needs no admin, and starts the app at logon.
    """
    import winreg

    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, _RUN_VALUE, 0, winreg.REG_SZ, _target(root))
        log.info("autostart installed via HKCU Run key")
        return True
    except OSError as exc:
        log.error("registry autostart failed: %s", exc)
        return False


def _remove_registry_run() -> bool:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, _RUN_VALUE)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def _registry_run_target() -> str | None:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as k:
            return str(winreg.QueryValueEx(k, _RUN_VALUE)[0])
    except OSError:
        return None


def _same_path(left: str, right: Path) -> bool:
    def norm(value: str) -> str:
        return ntpath.normcase(ntpath.normpath(value))

    return norm(left.strip('"')) == norm(str(right))


def _task_belongs_to(root: Path) -> bool:
    """Never manage a task that happens to have our fixed name but another target."""
    result = _run(["schtasks", "/Query", "/TN", TASK_NAME, "/XML"])
    if result.returncode:
        return False
    try:
        task = ET.fromstring(result.stdout)
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        command = task.findtext(".//t:Actions/t:Exec/t:Command", "", ns)
        arguments = task.findtext(".//t:Actions/t:Exec/t:Arguments", "", ns)
        return (_same_path(command, root / "runtime" / "pythonw.exe")
                and _same_path(arguments, root / "scripts" / "run_service.py"))
    except ET.ParseError:
        return False


def _registry_belongs_to(root: Path) -> bool:
    target = _registry_run_target()
    return target is not None and ntpath.normcase(target) == ntpath.normcase(_target(root))


def owned_status(root: Path) -> tuple[bool, bool]:
    return _task_belongs_to(root), _registry_belongs_to(root)


def install(root: Path) -> bool:
    """Register logon autostart. Prefers a Scheduled Task, falls back to the HKCU Run key."""
    existing = _run(["schtasks", "/Query", "/TN", TASK_NAME, "/XML"])
    if existing.returncode == 0 and not _task_belongs_to(root):
        log.error("autostart task belongs to another installation")
        return False
    registry = _registry_run_target()
    if registry is not None and not _registry_belongs_to(root):
        log.error("autostart registry value belongs to another installation")
        return False
    identity = _run(["whoami", "/user", "/fo", "csv", "/nh"])
    import csv

    rows = list(csv.reader([identity.stdout.strip()]))
    if identity.returncode or not rows or not rows[0] or not rows[0][-1].startswith("S-1-"):
        return _install_registry_run(root)
    sid = rows[0][-1]
    with tempfile.TemporaryDirectory(prefix="gorgona-task-") as directory:
        xml = Path(directory) / "task.xml"
        xml.write_text(task_xml(root, sid), encoding="utf-16")
        res = _run(["schtasks", "/Create", "/TN", TASK_NAME, "/XML", str(xml), "/F"])
    if res.returncode == 0:
        log.info("autostart task installed")
        return True
    detail = (res.stderr or res.stdout).strip()
    log.warning("scheduled-task autostart unavailable (%s); using HKCU Run key", detail[:120])
    return _install_registry_run(root)


def task_xml(root: Path, sid: str) -> str:
    """No 72-hour/battery stop; repeated logon trigger also recovers guardian termination."""
    next_minute = (datetime.now().replace(second=0, microsecond=0)
                   + timedelta(minutes=1)).isoformat()
    return f'''<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers><LogonTrigger><Repetition><Interval>PT1M</Interval>
  <StopAtDurationEnd>false</StopAtDurationEnd></Repetition><Enabled>true</Enabled>
  <UserId>{escape(sid)}</UserId></LogonTrigger>
  <TimeTrigger><Repetition><Interval>PT1M</Interval>
  <StopAtDurationEnd>false</StopAtDurationEnd></Repetition>
  <StartBoundary>{next_minute}</StartBoundary><Enabled>true</Enabled></TimeTrigger></Triggers>
  <Principals><Principal id="Author"><UserId>{escape(sid)}</UserId>
  <LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel>
  </Principal></Principals>
  <Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
  <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
  <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
  <StartWhenAvailable>true</StartWhenAvailable><ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
  <RestartOnFailure><Interval>PT1M</Interval><Count>999</Count></RestartOnFailure></Settings>
  <Actions Context="Author"><Exec>
  <Command>{escape(str(root / 'runtime' / 'pythonw.exe'))}</Command>
  <Arguments>"{escape(str(root / 'scripts' / 'run_service.py'))}"</Arguments>
  <WorkingDirectory>{escape(str(root))}</WorkingDirectory>
  </Exec></Actions>
</Task>'''


def uninstall(root: Path) -> bool:
    """Remove only autostart entries pointing at this exact installation."""
    task_owned, registry_owned = owned_status(root)
    task_ok = task_owned and _run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"]).returncode == 0
    reg_ok = registry_owned and _remove_registry_run()
    if task_ok or reg_ok:
        log.info("autostart removed (task=%s, registry=%s)", task_ok, reg_ok)
    return task_ok or reg_ok


def status() -> dict[str, str]:
    res = _run(["schtasks", "/Query", "/TN", TASK_NAME, "/FO", "LIST"])
    if res.returncode != 0:
        target = _registry_run_target()
        if target:
            return {"installed": "true", "mechanism": "HKCU Run key", "task_to_run": target}
        return {"installed": "false"}
    info: dict[str, str] = {"installed": "true", "mechanism": "scheduled task"}
    for line in res.stdout.splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            k = k.strip().lower()
            if k in ("status", "next run time", "last run time", "task to run"):
                info[k.replace(" ", "_")] = v.strip()
    return info


def run_now() -> bool:
    return _run(["schtasks", "/Run", "/TN", TASK_NAME]).returncode == 0
