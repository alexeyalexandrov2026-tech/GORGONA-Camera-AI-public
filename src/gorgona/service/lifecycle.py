"""Bounded, installation-scoped shutdown for a Windows installer.

The installer never kills a recorder. An older worker that does not understand
the request causes the upgrade to abort; its previous monitoring keeps running.
This module is also executable directly from Inno's temporary extraction dir,
before the new application files have been installed.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import psutil

REQUEST_NAME = ".gorgona-install-stop.json"
RESUME_NAME = ".gorgona-install-resume.json"


def requested(root: Path, data_dir: Path) -> bool:
    """A root-specific request lets only this installation stop itself."""
    try:
        body = json.loads((data_dir / REQUEST_NAME).read_text(encoding="utf-8"))
        return (body.get("version") == 1 and body.get("root") == str(root.resolve())
                and isinstance(body.get("id"), str)
                and uuid.UUID(body["id"]).version == 4)
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _data_dir(root: Path) -> Path:
    # The installed loader resolves the same configured location as the worker.
    sys.path.insert(0, str(root / "src"))
    from gorgona.config.loader import load_config

    cfg = load_config(root=root)
    path = Path(cfg.storage.data_dir)
    result = (path if path.is_absolute() else root / path).resolve()
    if not result.is_relative_to(root.resolve()):
        raise ValueError("Installer cannot manage data outside its installation")
    return result


def _owned_processes(root: Path) -> list[psutil.Process]:
    pythonw = os.path.normcase(str((root / "runtime" / "pythonw.exe").resolve()))
    runner = os.path.normcase(str((root / "scripts" / "run_service.py").resolve()))
    owned = []
    for proc in psutil.process_iter(["exe", "cmdline"]):
        try:
            info = proc.info
            args = info["cmdline"] or []
            if (os.path.normcase(str(Path(info["exe"]).resolve())) == pythonw
                    and len(args) in (2, 3)
                    and os.path.normcase(str(Path(args[1]).resolve())) == runner
                    and (len(args) == 2 or args[2] == "--worker")):
                owned.append(proc)
        except (OSError, TypeError, psutil.Error):
            continue
    return owned


def prepare(root: Path, timeout: float = 30.0) -> bool:
    root = root.resolve()
    # Setup backs up and removes only real managed directories, never a linked
    # tree that could lead outside the selected installation.
    for name in ("runtime", "src", "scripts", "desktop", "models", "third_party", "source"):
        base = root / name
        if base.is_symlink() or base.is_junction():
            return False
        for directory, children, _files in os.walk(base, followlinks=False):
            if any((Path(directory) / child).is_symlink()
                   or (Path(directory) / child).is_junction() for child in children):
                return False
    data_dir = _data_dir(root)
    data_dir.mkdir(parents=True, exist_ok=True)
    marker = data_dir / REQUEST_NAME
    if (data_dir / RESUME_NAME).exists():
        return False  # Recover a pending restart before beginning a new operation.
    active = bool(_owned_processes(root))
    body = {"version": 1, "root": str(root), "id": str(uuid.uuid4()),
            "was_running": active}
    try:
        with marker.open("x", encoding="utf-8") as stream:
            json.dump(body, stream)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        return False  # Existing operation or stale request: never take ownership.
    deadline = time.monotonic() + timeout
    while _owned_processes(root) and time.monotonic() < deadline:
        time.sleep(0.25)
    if _owned_processes(root):
        marker.unlink(missing_ok=True)
        return False
    return True


def _ready(root: Path, data: Path, started: float, guardian_pid: int | None) -> bool:
    """Only trust a new live heartbeat from the locked worker of this installation."""
    try:
        pulse = json.loads((data / "heartbeat.json").read_text(encoding="utf-8"))
        pid = int((data / "gorgona.lock").read_text(encoding="ascii"))
        if not (pulse["pid"] == pid and started <= pulse["time"] <= time.time()
                and time.time() - pulse["time"] <= 15 and 0 <= pulse["analysis_age"] < 60):
            return False
        owned = {proc.pid: proc for proc in _owned_processes(root)}
        worker = owned[pid]
        parent = owned[worker.ppid()]
        return (worker.cmdline()[-1] == "--worker" and len(parent.cmdline()) == 2
                and (guardian_pid is None or parent.pid == guardian_pid)
                and parent.is_running() and worker.is_running())
    except (OSError, KeyError, TypeError, ValueError, psutil.Error):
        return False


def pause_restart(root: Path, timeout: float = 30.0) -> bool:
    """Stop an unsuccessful restart before rollback touches any program file."""
    root = root.resolve()
    data = _data_dir(root)
    marker, pending = data / REQUEST_NAME, data / RESUME_NAME
    if pending.exists() and not marker.exists():
        pending.rename(marker)
    if not requested(root, data):
        return False
    deadline = time.monotonic() + timeout
    while _owned_processes(root) and time.monotonic() < deadline:
        time.sleep(0.25)
    return not _owned_processes(root)


def finish(root: Path, *, restart: bool, timeout: float = 300.0) -> bool:
    root = root.resolve()
    data = _data_dir(root)
    marker, pending = data / REQUEST_NAME, data / RESUME_NAME
    if marker.exists() == pending.exists():
        return False
    try:
        journal = marker if marker.exists() else pending
        body = json.loads(journal.read_text(encoding="utf-8"))
        if (body.get("version") != 1 or body.get("root") != str(root)
                or type(body.get("was_running")) is not bool
                or uuid.UUID(body.get("id", "")).version != 4):
            return False
        if not restart or not body["was_running"]:
            journal.unlink()
            return True
        # A rename releases the stop request without losing restart intent. If
        # setup or Popen fails, the same finish operation can safely be retried.
        if journal == marker:
            marker.rename(pending)
        started = time.time()
        child = None
        if not _owned_processes(root):
            child = subprocess.Popen([str(root / "runtime" / "pythonw.exe"),
                                      str(root / "scripts" / "run_service.py")],
                                     cwd=root, creationflags=0x08000000,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if child is not None and child.poll() is not None:
                return False
            if _ready(root, data, started, child.pid if child else None):
                pending.unlink()
                return True
            time.sleep(0.5)
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    return False


def remove_owned_autostart(root: Path) -> bool:
    sys.path.insert(0, str(root / "src"))
    from gorgona.service import autostart

    task, registry = autostart.owned_status(root)
    if task or registry:
        autostart.uninstall(root)
    return not any(autostart.owned_status(root))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("prepare", "finish", "pause", "uninstall"))
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    root = args.root.resolve()
    try:
        if args.action == "prepare":
            return 0 if prepare(root) else 2
        if args.action == "pause":
            return 0 if pause_restart(root) else 2
        if args.action == "finish":
            return 0 if finish(root, restart=True) else 2
        if args.action == "uninstall":
            if not prepare(root):
                return 2
            if not remove_owned_autostart(root):
                finish(root, restart=True)
                return 2
            return 0 if finish(root, restart=False) else 2
        return 2
    except Exception as exc:
        print(f"Installation lifecycle failed: {type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
