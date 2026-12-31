"""Refuse to run a second copy of the monitor against the same data directory.

Two live instances share one event database and one set of cameras, so every detection is
recorded and alerted twice, and each instance opens its own login to the NVR. The dashboard
port alone does not prevent this: the second process fails to bind it but happily keeps its
capture pipelines running, which is exactly how a duplicate goes unnoticed.

The lock is an exclusive, non-blocking lock on ``<data_dir>/gorgona.lock`` held for the life of
the process. The OS releases it if we are killed, so a crash cannot leave a stale lock behind
(unlike a bare PID file). The file also carries the owning PID, purely so the error message can
name the process to look at.
"""

from __future__ import annotations

import contextlib
import os
import sys
from pathlib import Path
from types import TracebackType

from ..core.errors import GorgonaError
from ..obs.logging import get_logger

log = get_logger("SYSTEM", "gorgona.single_instance")

LOCK_NAME = "gorgona.lock"

# The locked byte sits past the PID text so that writing the text never touches the locked
# region: Windows locks a byte range, not the whole file, and a write into a range we hold
# would fight our own lock.
_LOCK_OFFSET = 4096


class AlreadyRunningError(GorgonaError):
    """Another instance already holds the lock for this data directory."""


class SingleInstance:
    """Process-wide guard: ``with SingleInstance(data_dir):`` around the service lifetime."""

    def __init__(self, data_dir: Path) -> None:
        self._path = data_dir / LOCK_NAME
        self._fd: int | None = None

    def acquire(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o644)
        # Take the lock before writing anything: a loser must not clobber the winner's PID text.
        try:
            _lock_exclusive(fd)
        except OSError as exc:
            owner = _read_pid(self._path)
            os.close(fd)
            who = f" (PID {owner})" if owner else ""
            raise AlreadyRunningError(
                f"GORGONA is already running{who}; stop it before starting another copy "
                f"(lock: {self._path})"
            ) from exc
        os.lseek(fd, 0, os.SEEK_SET)
        os.truncate(fd, 0)
        os.write(fd, str(os.getpid()).encode("ascii"))
        # The bytes must reach the file while we still hold the lock, so a second instance can
        # name us in its error; the fd itself stays open to keep the lock.
        os.fsync(fd)
        self._fd = fd
        log.debug("single-instance lock acquired: %s", self._path)

    def release(self) -> None:
        if self._fd is None:
            return
        # Already gone (killed, unmounted): there is nothing left to salvage either way.
        with contextlib.suppress(OSError):
            _unlock(self._fd)
        with contextlib.suppress(OSError):
            os.close(self._fd)
        self._fd = None

    def __enter__(self) -> SingleInstance:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()


def _read_pid(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="ascii").strip()
    except OSError:
        return None
    return int(raw) if raw.isdigit() else None


if sys.platform == "win32":
    import msvcrt

    def _lock_exclusive(fd: int) -> None:
        os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:  # pragma: no cover - the product ships on Windows; kept so tests run anywhere
    import fcntl

    def _lock_exclusive(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)
