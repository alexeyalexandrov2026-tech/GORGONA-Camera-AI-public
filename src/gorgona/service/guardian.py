"""Independent process recovery. Camera disconnects alone never trigger a process restart."""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import subprocess
import time
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path

import psutil

from .single_instance import AlreadyRunningError, SingleInstance


def write_heartbeat(data_dir: Path, analysis_age: float) -> None:
    path = data_dir / "heartbeat.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"pid": os.getpid(), "time": time.time(),
                               "analysis_age": analysis_age, "tick": time.monotonic()}),
                   encoding="utf-8")
    # Windows refuses the rename while the guardian happens to be reading the file
    # ("Access is denied"). It is reading it every five seconds, so collisions happen;
    # a short retry costs nothing and keeps the heartbeat from going stale over nothing.
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except OSError:
            if attempt == 4:
                raise
            time.sleep(0.05)


# Loading a model / resuming Windows gets a generous grace period.
STARTUP_GRACE_S = 120.0
# Longer still while the first heartbeat has yet to appear at all. A worker that has not
# written one is still starting, and on a busy machine starting takes minutes: whole-drive
# file scans held this PC at 99% CPU on 20 September and stretched it past two, so the
# guardian killed one starting worker after another and nothing recorded for half an hour.
# A worker that has exited is still noticed within five seconds; only a worker that hangs
# while starting waits longer to be recovered.
FIRST_HEARTBEAT_GRACE_S = 300.0


@dataclass
class HeartbeatWatch:
    """Reset on each launch. A missing file after confirmation is a real failure."""
    confirmed: bool = False


def health_problem(data_dir: Path, pid: int, started: float, now: float, *,
                   watch: HeartbeatWatch | None = None, timeout_s: float = 90.0,
                   tick: float | None = None) -> str | None:
    """Runtime uses monotonic ticks. Older files only supply a wall-clock timestamp."""
    age = (tick if tick is not None else now) - started
    starting = age < FIRST_HEARTBEAT_GRACE_S and not (watch and watch.confirmed)
    try:
        value = json.loads((data_dir / "heartbeat.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        # Often just a collision with the worker replacing the file; the caller needs several
        # of these in a row before acting, and the reason is worth having in the log.
        return None if starting else f"heartbeat unreadable: {type(exc).__name__}"
    try:
        if value["pid"] != pid:
            if starting:
                return None  # still starting; its first heartbeat has not landed yet
            return f"no heartbeat in {age:.0f}s (the file still names pid {value['pid']})"
        stale = (tick - float(value["tick"]) if tick is not None and "tick" in value
                 else now - float(value["time"]))
        analysis = float(value["analysis_age"])
        if not math.isfinite(stale) or not math.isfinite(analysis):
            raise ValueError
        if watch is not None:
            watch.confirmed = True
        if stale > timeout_s:
            return f"heartbeat {stale:.0f}s old"
        if analysis > timeout_s:
            return f"analysis has not run for {analysis:.0f}s"
    except (KeyError, TypeError, ValueError, OverflowError):
        return None if starting else "heartbeat is malformed"
    return None


def unhealthy(data_dir: Path, pid: int, started: float, now: float) -> bool:
    return health_problem(data_dir, pid, started, now) is not None


def find_worker(root: Path, data_dir: Path) -> psutil.Process | None:
    """Adopt only the locked worker belonging to this installation (never an arbitrary PID)."""
    try:
        pid = int((data_dir / "gorgona.lock").read_text(encoding="ascii"))
        proc = psutil.Process(pid)
        expected = (root / "scripts" / "run_service.py").resolve()
        if any(Path(arg).resolve() == expected for arg in proc.cmdline()[1:]
               if not arg.startswith("-")):
            return proc
    except (OSError, ValueError, psutil.Error):
        pass
    return None


def kill_worker(proc: psutil.Process) -> None:
    # psutil checks PID reuse; kill the worker's decoder children as well.
    with contextlib.suppress(psutil.Error):
        children = proc.children(recursive=True)
        proc.kill()
        for child in children:
            with contextlib.suppress(psutil.Error):
                child.kill()
        psutil.wait_procs([proc, *children], timeout=5)


def run(root: Path) -> int:
    from ..config.loader import load_config
    from ..storage.paths import DataPaths
    from .lifecycle import requested

    # Never pin dashboard-managed .env entries in the long-lived parent process.
    cfg = load_config(root=root, inject_secrets=False)
    paths = DataPaths.create(root, cfg.storage.data_dir)
    logger = logging.getLogger("gorgona.guardian")
    logger.setLevel(logging.INFO)
    handler = RotatingFileHandler(paths.logs_dir / "guardian.log", maxBytes=2_000_000,
                                  backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    try:
        with SingleInstance(paths.data_dir / "guardian"):
            worker = find_worker(root, paths.data_dir)
            started = time.monotonic()
            resumed_until = 0.0
            watch = HeartbeatWatch()
            delay = cfg.watchdog.restart_base_s
            strikes = 0
            last_tick = time.monotonic()
            logger.info("Guardian started; adopted worker=%s", worker.pid if worker else None)
            while True:
                if requested(root, paths.data_dir):
                    return 0
                # An explicit maintenance flag pauses launches/recovery, not just the UI.
                if (paths.data_dir / "maintenance.flag").exists():
                    time.sleep(5)
                    continue
                tick = time.monotonic()
                if tick - last_tick > 30:  # suspend/resume must not look like a deadlock
                    resumed_until = tick + STARTUP_GRACE_S
                    strikes = 0
                last_tick = tick
                if worker is None or not worker.is_running():
                    child = subprocess.Popen(
                        [str(root / "runtime" / "pythonw.exe"),
                         str(root / "scripts" / "run_service.py"), "--worker"],
                        cwd=root, creationflags=0x08000000,
                    )
                    worker = psutil.Process(child.pid)
                    started = time.monotonic()
                    resumed_until = 0.0
                    watch = HeartbeatWatch()
                    strikes = 0
                    logger.info("Worker launched pid=%s", worker.pid)
                time.sleep(5)
                gone = not worker.is_running()
                tick = time.monotonic()
                problem = None if gone or tick < resumed_until else health_problem(
                    paths.data_dir, worker.pid, started, time.time(), watch=watch, tick=tick,
                    timeout_s=cfg.watchdog.heartbeat_timeout_s,
                )
                # One bad reading is usually this process and the worker touching the same
                # file at the same moment. Three in a row, fifteen seconds apart, is a worker
                # that has actually stopped - and killing a healthy one costs a recording.
                strikes = strikes + 1 if problem else 0
                if gone or strikes >= 3:
                    logger.error("Worker %s pid=%s; recovering",
                                 "exited" if gone else problem, worker.pid)
                    strikes = 0
                    kill_worker(worker)
                    worker = None
                    if time.monotonic() - started > 300:
                        delay = cfg.watchdog.restart_base_s
                    time.sleep(delay)
                    delay = min(60.0, delay * 2)
    except AlreadyRunningError:
        return 0
    finally:
        handler.close()
        logger.removeHandler(handler)
