"""One-way event archive to a local Dropbox folder; the Dropbox client owns cloud sync.

Original evidence is never moved. Destination deletions are not propagated back to the PC.
Every pass discovers the backlog again, so a crash/offline destination cannot lose a queue.

Whether the Dropbox client actually uploads the archive is checked, not assumed: Windows keeps a
sync state for every file in a cloud folder (the Cloud Files API), and the health line reports
it. On 22 September that check found Dropbox had not been running since 13 September - 13,021
archived files had never left the PC while the dashboard said "cloud sync by Dropbox client".
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterator
from ctypes import wintypes
from pathlib import Path

import psutil

from ..obs.health import HEALTH, Status
from ..obs.logging import get_logger
from .db import EventStore

log = get_logger("STORAGE", "gorgona.backup")

# Between full passes only new or changed files are examined. A full pass still runs this
# often, so a file removed from the archive side or a missed copy is healed within minutes.
FULL_VERIFY_EVERY_S = 600.0
# Hand the interpreter lock back to the video threads this often during a pass.
_YIELD_EVERY = 50
# The Dropbox client is given this long to take a copied file over before its absence counts;
# a file still not uploaded after CLOUD_STUCK_S means the upload is stuck, not merely behind.
CLOUD_GRACE_S = 15 * 60
CLOUD_STUCK_S = 2 * 3600
CLOUD_CHECK_EVERY_S = 300.0
_CLOUD_SAMPLES = 5
# A stopped Dropbox client is started again, at most this often, so one that exits at once is
# not started in a loop. On 26 Sep Windows startup for Dropbox was found disabled: after every
# boot nothing reached the cloud until somebody noticed.
RESTART_EVERY_S = 1800.0
_DROPBOX_EXE = (r"%ProgramFiles(x86)%\Dropbox\Client\Dropbox.exe",
                r"%ProgramFiles%\Dropbox\Client\Dropbox.exe",
                r"%LOCALAPPDATA%\Dropbox\Client\Dropbox.exe")
# Offloading (owner, 26 Sep): once Windows reports a file's Dropbox copy in sync, the copy is
# made online-only, and the original in the events folder is deleted when it is older than
# keep_local_h - so the PC keeps neither a second copy nor old media. Only media go (event.json
# and the records stay: small, and they rebuild the database); only a file whose own copy is
# confirmed in sync and of the same size, so with Dropbox stopped or behind nothing is removed.
# Every pass that deletes anything is written to the security journal.
OFFLOAD_EVERY_S = 600.0
_OFFLOAD_CHECKS = 2000
_MEDIA = frozenset({".jpg", ".jpeg", ".png", ".mp4"})
_PINNED = 0x00080000
_UNPINNED = 0x00100000
_SETTABLE = 0x3127  # read-only, hidden, system, archive, temporary, offline, not indexed
_NOT_A_CLOUD_FILE = 0x80070178
_MORE_DATA = 0x800700EA


def cloud_state(path: Path) -> str:
    """What the Dropbox client says about one file.

    "synced" - uploaded and in sync; "uploading" - taken over, not yet in sync; "local" - not
    taken over at all; "unknown" - not Windows, or the state could not be read. Opening for
    attributes only never downloads an online-only file.
    """
    if sys.platform != "win32":
        return "unknown"
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        cldapi = ctypes.WinDLL("cldapi")
    except OSError:
        return "unknown"
    kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                     ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                     wintypes.HANDLE]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    cldapi.CfGetPlaceholderInfo.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                            wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    cldapi.CfGetPlaceholderInfo.restype = ctypes.c_long
    # FILE_READ_ATTRIBUTES, share everything, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS
    handle = kernel32.CreateFileW(str(path), 0x80, 7, None, 3, 0x02000000, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        return "unknown"
    try:
        info = (ctypes.c_byte * 4200)()  # CF_PLACEHOLDER_BASIC_INFO with the largest identity
        returned = wintypes.DWORD()
        hr = cldapi.CfGetPlaceholderInfo(handle, 0, info, len(info), ctypes.byref(returned))
        hr &= 0xFFFFFFFF
        if hr == _NOT_A_CLOUD_FILE:
            return "local"
        if hr not in (0, _MORE_DATA):
            return "unknown"
        in_sync = int.from_bytes(bytes(info[4:8]), "little")  # after the 4-byte pin state
        return "synced" if in_sync == 1 else "uploading"
    finally:
        kernel32.CloseHandle(handle)


def dropbox_running() -> bool | None:
    """Is the Dropbox client running? None where that cannot be known."""
    if sys.platform != "win32":
        return None
    try:
        return any((p.info.get("name") or "").lower() == "dropbox.exe"
                   for p in psutil.process_iter(["name"]))
    except psutil.Error:
        return None


def make_online_only(path: Path) -> bool:
    """Mark a synced Dropbox file online-only, as ``attrib +U -P`` does. True if it changed."""
    if sys.platform != "win32":
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetFileAttributesW.restype = wintypes.DWORD
    kernel32.SetFileAttributesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    kernel32.SetFileAttributesW.restype = wintypes.BOOL
    attrs = kernel32.GetFileAttributesW(str(path))
    if attrs == 0xFFFFFFFF or (attrs & _UNPINNED and not attrs & _PINNED):
        return False
    return bool(kernel32.SetFileAttributesW(str(path), (attrs & _SETTABLE) | _UNPINNED))


def start_dropbox() -> bool:
    """Start the installed Dropbox client in the tray, as at logon. False when it cannot be."""
    if sys.platform != "win32":
        return False
    for pattern in _DROPBOX_EXE:
        exe = Path(os.path.expandvars(pattern))
        if not exe.is_file():
            continue
        # No console, its own process group, and out of the worker's job where that is allowed,
        # so a GORGONA restart does not end Dropbox with it.
        flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        for breakaway in (0x01000000, 0):  # CREATE_BREAKAWAY_FROM_JOB, then without it
            try:
                subprocess.Popen([str(exe), "/systemstartup"], creationflags=flags | breakaway,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, close_fds=True)
                return True
            except OSError:
                continue
    return False


class EventBackup:
    def __init__(self, source: Path, destination: Path, store: EventStore | None = None,
                 min_free_gb: float = 1.0, restart_dropbox: bool = False,
                 keep_local_h: float | None = None) -> None:
        self.source = source.resolve()
        self.destination = destination.resolve()
        if (self.destination.is_relative_to(self.source)
                or self.source.is_relative_to(self.destination)):
            raise ValueError("Backup must be separate from the event storage directory")
        self.store = store
        self.min_free_bytes = int(min_free_gb * 1024**3)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # What the last passes already confirmed in the archive, so the next pass can skip it.
        # Walking and re-verifying every file and every record every 30 s took about a third
        # of the worker's time with ~4000 files and starved the live video.
        self._archived: dict[str, tuple[int, int]] = {}
        self._records: dict[str, int] = {}
        self._last_full = float("-inf")
        # False only when a pass actually failed. Fresh files still being copied are normal
        # and must not hold up clean-up: what retention deletes is days old and long archived.
        self.last_pass_ok = True
        # Files copied lately, and when - the ones whose upload is checked.
        self._copied: deque[tuple[float, Path]] = deque(maxlen=50)
        self._cloud_checked = float("-inf")
        self._cloud_note: tuple[Status, str] | None = None
        # Only the service turns this on: a test must never start the real client.
        self.restart_dropbox = restart_dropbox
        self._restarted = float("-inf")
        # None: originals stay until retention removes them (see OFFLOAD_EVERY_S).
        self.keep_local_s = None if keep_local_h is None else keep_local_h * 3600
        self._offloaded = float("-inf")
        self._offload_totals = [0, 0]  # files, bytes deleted since start
        HEALTH.register("backup:dropbox", stale_after=120)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="event-backup", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)

    def _run(self) -> None:
        while not self._stop.is_set():
            self.run_once()
            self._stop.wait(30)

    def _target(self, relative: Path) -> Path:
        result = self.destination / relative
        if not result.resolve().is_relative_to(self.destination):
            raise ValueError("Backup destination contains an unsafe link")
        result.parent.mkdir(parents=True, exist_ok=True)
        return result

    def can_remove(self, path: Path) -> bool:
        """Verify the actual bytes before releasing the local copy, even on a cache hit."""
        if path.is_symlink():
            return False
        relative = path.resolve(strict=True).relative_to(self.source)
        target = self.destination / relative
        if (not target.is_file() or target.is_symlink()
                or not target.resolve().is_relative_to(self.destination)
                or path.samefile(target)):
            return False
        before = path.stat()
        archived = target.stat()
        if before.st_size != archived.st_size:
            return False
        # An online-only target may need a slow download. Read the local source last.
        with target.open("rb") as dst:
            digest = hashlib.file_digest(dst, "sha256").digest()
        with path.open("rb") as src:
            if hashlib.file_digest(src, "sha256").digest() != digest:
                return False
        for original, current in ((archived, target.stat(follow_symlinks=False)),
                                  (before, path.stat(follow_symlinks=False))):
            if (not os.path.samestat(original, current)
                    or original.st_size != current.st_size
                    or original.st_mtime_ns != current.st_mtime_ns):
                return False
        return True

    def _copy(self, source: Path, target: Path) -> bool:
        before = source.stat()
        if target.exists():
            existing = target.stat()
            if ((existing.st_size, existing.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
                    and self.can_remove(source)):
                return False
        if shutil.disk_usage(target.parent).free - before.st_size < self.min_free_bytes:
            raise OSError("Insufficient free space for event backup")
        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            shutil.copy2(source, tmp)
            with source.open("rb") as src, tmp.open("rb") as dst:
                if hashlib.file_digest(src, "sha256").digest() != hashlib.file_digest(
                    dst, "sha256"
                ).digest():
                    raise OSError("Event changed while being copied; retrying next pass")
            after = source.stat()
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise OSError("Event is still being written; retrying next pass")
            os.replace(tmp, target)
            return True
        finally:
            tmp.unlink(missing_ok=True)

    def _cloud(self) -> tuple[Status, str]:
        """Whether the archive reaches the Dropbox cloud; looked at every few minutes."""
        if (self._cloud_note is None
                or time.monotonic() - self._cloud_checked >= CLOUD_CHECK_EVERY_S):
            self._cloud_checked = time.monotonic()
            self._cloud_note = self._check_cloud(time.time())
        return self._cloud_note

    def _check_cloud(self, now: float) -> tuple[Status, str]:
        if dropbox_running() is False:
            if (self.restart_dropbox
                    and time.monotonic() - self._restarted >= RESTART_EVERY_S):
                self._restarted = time.monotonic()
                if start_dropbox():
                    log.warning("Dropbox was not running; started it again")
                    return Status.OK, "Dropbox had stopped; GORGONA started it again"
            return Status.DEGRADED, "Dropbox is not running - nothing reaches the cloud"
        due = [(t, p) for t, p in self._copied if now - t >= CLOUD_GRACE_S][-_CLOUD_SAMPLES:]
        if not due:
            return Status.OK, "cloud upload not verified yet"
        states = [(now - t, cloud_state(p)) for t, p in due]
        known = [(age, state) for age, state in states if state != "unknown"]
        if not known:
            return Status.OK, "cloud upload cannot be verified here"
        if all(state == "synced" for _, state in known):
            return Status.OK, f"newest files confirmed in the Dropbox cloud ({len(known)})"
        stuck = [age for age, state in known if state != "synced" and age >= CLOUD_STUCK_S]
        if stuck:
            return (Status.DEGRADED,
                    f"Dropbox has not uploaded files archived {max(stuck) / 3600:.0f} h ago")
        return Status.OK, "Dropbox is uploading"

    def _offload(self, now: float) -> None:
        """Free the PC of media the Dropbox cloud has confirmed (see OFFLOAD_EVERY_S)."""
        assert self.keep_local_s is not None
        checks = unpinned = deleted = freed = 0
        for entry, relative in self._walk(self.destination, Path()):
            if relative.suffix.lower() not in _MEDIA:
                continue
            info = entry.stat()
            original = self.source / relative
            try:
                local = None if original.is_symlink() else original.stat()
            except OSError:
                local = None
            online_only = bool(getattr(info, "st_file_attributes", 0) & _UNPINNED)
            due = local is not None and now - local.st_mtime >= self.keep_local_s
            if online_only and not due:
                continue  # nothing to do for this one yet
            if checks >= _OFFLOAD_CHECKS:
                break  # the rest next time: the video threads come first
            checks += 1
            if checks % _YIELD_EVERY == 0:
                time.sleep(0)
            copy = Path(entry.path)
            if cloud_state(copy) != "synced":
                continue
            if due and local is not None:
                if (local.st_size != info.st_size
                        or not original.resolve().is_relative_to(self.source)
                        or not self.can_remove(original)):
                    continue
                current = original.stat(follow_symlinks=False)
                if (not os.path.samestat(local, current)
                        or local.st_mtime_ns != current.st_mtime_ns
                        or local.st_size != current.st_size):
                    continue
                original.unlink()
                self._archived.pop(str(relative), None)
                deleted += 1
                freed += local.st_size
            # Do not call the sync provider between local verification and removal.
            if not online_only and make_online_only(copy):
                unpinned += 1
        if unpinned or deleted:
            log.info("Offloaded to Dropbox: %d copies made online-only, %d originals deleted "
                     "(%.1f MB)", unpinned, deleted, freed / 1e6)
        if deleted:
            self._offload_totals[0] += deleted
            self._offload_totals[1] += freed
            if self.store:
                self.store.journal("evidence_offloaded", {
                    "files": deleted, "bytes": freed,
                    "keep_local_h": self.keep_local_s / 3600, "archive": str(self.destination)})

    def _walk(self, folder: Path, relative: Path) -> Iterator[tuple[os.DirEntry[str], Path]]:
        """Regular files under ``folder``, skipping links.

        ``os.scandir`` returns size and timestamps with the listing on Windows, so an unchanged
        file costs no extra disk access - unlike ``Path.rglob`` followed by ``stat``.
        """
        try:
            entries = list(os.scandir(folder))
        except OSError:
            return
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                yield from self._walk(Path(entry.path), relative / entry.name)
            elif entry.is_file(follow_symlinks=False):
                yield entry, relative / entry.name

    def run_once(self) -> bool:
        with self._lock:
            try:
                # Do not recreate a missing Dropbox root as an ordinary, unsynced directory.
                if not self.destination.parent.is_dir():
                    raise OSError("Dropbox archive parent folder is unavailable")
                self.destination.mkdir(exist_ok=True)
                full = time.monotonic() - self._last_full >= FULL_VERIFY_EVERY_S
                if full:
                    self._archived.clear()
                    self._records.clear()
                copied = 0
                pending = False
                examined = 0
                for entry, relative in self._walk(self.source, Path()):
                    examined += 1
                    if examined % _YIELD_EVERY == 0:
                        time.sleep(0)
                    info = entry.stat()
                    stamp = (info.st_size, info.st_mtime_ns)
                    key = str(relative)
                    if self._archived.get(key) == stamp:
                        continue
                    source = Path(entry.path)
                    if not source.resolve().is_relative_to(self.source):
                        continue
                    # Finalized events are immediately eligible. Crash fragments become eligible
                    # after two quiet minutes and remain recoverable even without event.json.
                    if (not (source.parent / "event.json").exists()
                            and time.time() - info.st_mtime < 120):
                        pending = True
                        continue
                    target = self._target(relative)
                    if self._copy(source, target):
                        copied += 1
                        self._copied.append((time.time(), target))
                    self._archived[key] = stamp
                if self.store:
                    offset = 0
                    while True:
                        rows = self.store.list(limit=500, offset=offset)
                        for row in rows:
                            event_id = row["event_id"]
                            content = json.dumps(row, ensure_ascii=False, sort_keys=True, indent=2)
                            digest = hash(content)
                            if self._records.get(event_id) == digest:
                                continue
                            # Health / offline events may have no evidence files at all.
                            target = self._target(Path("records") / f"{event_id}.json")
                            if not target.exists() or target.read_text(encoding="utf-8") != content:
                                tmp = target.with_suffix(".tmp")
                                tmp.write_text(content, encoding="utf-8")
                                os.replace(tmp, target)
                            self._records[event_id] = digest
                        if len(rows) < 500:
                            break
                        offset += len(rows)
                if full:
                    self._last_full = time.monotonic()
                # Whether Dropbox uploads it is reported, but never holds up clean-up: the
                # local archive is complete either way.
                status, note = self._cloud()
                if (self.keep_local_s is not None
                        and time.monotonic() - self._offloaded >= OFFLOAD_EVERY_S):
                    self._offloaded = time.monotonic()
                    self._offload(time.time())
                files, freed = self._offload_totals
                if files:
                    note += f"; {files} old files now only in Dropbox ({freed / 1e9:.1f} GB freed)"
                HEALTH.set("backup:dropbox", status, f"Archive updated ({copied} files); {note}")
                self.last_pass_ok = True
                return not pending
            except Exception as exc:
                log.error("Event backup deferred: %s", exc)
                HEALTH.set("backup:dropbox", Status.DEGRADED, str(exc)[:160])
                self.last_pass_ok = False
                return False
