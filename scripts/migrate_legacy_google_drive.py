"""Bounded import of Dropbox-only historical evidence into the Google Drive archive.

Dry-run is the default. The legacy folder is never modified; run this before switching
the service to Google Drive so the receipt database remains single-writer.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from gorgona.storage.google_drive import GoogleDriveArchive  # noqa: E402

MEDIA_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".mp4"})


def _healthy(path: Path) -> bool:
    try:
        heartbeat = json.loads(path.read_text(encoding="utf-8"))
        return (0 <= time.time() - float(heartbeat["time"]) < 15
                and 0 <= float(heartbeat["analysis_age"]) < 10)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _new_critical_error(path: Path, position: int) -> tuple[bool, int]:
    try:
        with path.open("rb") as handle:
            handle.seek(position if path.stat().st_size >= position else 0)
            content = handle.read()
            position = handle.tell()
    except OSError:
        return True, position
    return any(b" ERROR " in line or b" CRITICAL " in line
               for line in content.splitlines()), position


def _supervise(args: argparse.Namespace) -> int:
    log_file = args.data / "logs" / "gorgona.log"
    if args.heartbeat and (not _healthy(args.heartbeat) or not log_file.is_file()):
        print("STOP: live monitoring health is unavailable", file=sys.stderr)
        return 2
    position = log_file.stat().st_size if args.heartbeat else 0
    command = [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]]
    start = time.monotonic()
    process = subprocess.Popen(command, env={**os.environ, "GORGONA_IMPORT_CHILD": "1"},
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    reason = ""
    try:
        while True:
            if args.heartbeat:
                error, position = _new_critical_error(log_file, position)
                if error:
                    reason = "new critical live-service log entry"
                elif not _healthy(args.heartbeat):
                    reason = "live analysis heartbeat is stale"
            remaining = start + args.max_runtime_s - time.monotonic()
            if remaining <= 0:
                reason = "migration time limit reached"
            if reason:
                break
            try:
                output, errors = process.communicate(timeout=min(1, remaining))
                if output:
                    print(output, end="")
                if errors:
                    print(errors, end="", file=sys.stderr)
                break
            except subprocess.TimeoutExpired:
                continue
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
    if reason:
        print(f"STOP: {reason}", file=sys.stderr)
        return 2
    return int(process.returncode or 0)


def _walk(root: Path, cursor: tuple[str, ...]) -> Iterator[Path]:
    """Stable, component-wise order for a frozen source. Skip entire completed subtrees."""
    def visit(directory: Path, prefix: tuple[str, ...]) -> Iterator[Path]:
        for child in sorted(directory.iterdir(), key=lambda p: p.name):
            key = (*prefix, child.name)
            if key <= cursor and key != cursor[:len(key)]:
                continue
            if child.is_symlink() or child.is_junction():
                raise OSError("Legacy archive contains a linked entry")
            if child.is_dir():
                yield from visit(child, key)
            elif key > cursor:
                yield child

    yield from visit(root, ())


def main(*, worker: bool = False) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--legacy", type=Path, required=True)
    parser.add_argument("--local", type=Path, required=True)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--token", type=Path, required=True)
    parser.add_argument("--heartbeat", type=Path)
    parser.add_argument("--max-files", type=int, default=25)
    parser.add_argument("--max-bytes", type=int, default=50_000_000)
    parser.add_argument("--max-runtime-s", type=int, default=120)
    parser.add_argument("--media-only", action="store_true",
                        help="Import historical photos and clips before small JSON records")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--execute", action="store_true")
    mode.add_argument("--verify-only", action="store_true",
                      help="Read back imported files from Drive and compare every byte")
    parser.add_argument("--restart-pass", action="store_true",
                        help="Recheck the entire source after a change to the frozen archive")
    args = parser.parse_args()
    if args.max_files <= 0 or args.max_bytes <= 0 or args.max_runtime_s <= 0:
        parser.error("limits must be positive")
    if not worker:
        return _supervise(args)
    deadline = time.monotonic() + args.max_runtime_s
    legacy = args.legacy.resolve(strict=True)
    local = args.local.resolve(strict=True)
    if (not legacy.is_dir() or not local.is_dir()
            or legacy.is_relative_to(local) or local.is_relative_to(legacy)):
        parser.error("legacy and local must be separate existing directories")
    online = args.execute or args.verify_only
    if online and (args.data.resolve().is_relative_to(legacy)
                   or args.token.resolve().is_relative_to(legacy)):
        parser.error("keep the migration ledger and token outside the legacy archive")
    if online and (not args.data.is_dir() or not args.token.is_file()):
        parser.error("data directory and OAuth token must exist for Drive operations")
    if args.verify_only and not (args.data / "drive_archive.sqlite3").is_file():
        parser.error("verification requires an existing receipt database")
    archive = (GoogleDriveArchive(local, args.data, args.token, upload_enabled=args.execute)
               if online else None)
    if archive is None:
        return _transfer(args, legacy, local, deadline, None, None)
    with closing(sqlite3.connect(archive.manifest)) as db:
        return _transfer(args, legacy, local, deadline, archive, db)


def _transfer(args: argparse.Namespace, legacy: Path, local: Path, deadline: float,
              archive: GoogleDriveArchive | None, db: sqlite3.Connection | None) -> int:
    key = hashlib.sha256(json.dumps([str(legacy), str(local), args.media_only,
                                     str(args.token.resolve())]).encode()).hexdigest()
    if args.verify_only:
        key = "verify:" + key
    cursor: tuple[str, ...] = ()
    if db is not None:
        db.execute("CREATE TABLE IF NOT EXISTS legacy_progress ("
                   "source TEXT PRIMARY KEY, last_file TEXT NOT NULL)")
        saved = db.execute("SELECT last_file FROM legacy_progress WHERE source=?",
                           (key,)).fetchone()
        if args.restart_pass:
            with db:
                db.execute("DELETE FROM legacy_progress WHERE source=?", (key,))
        elif saved:
            cursor = Path(saved[0]).parts
            print("Resuming a partial pass on the same frozen legacy archive")

    def checkpoint(relative: Path) -> None:
        if db is not None:
            with db:
                db.execute("INSERT OR REPLACE INTO legacy_progress VALUES (?, ?)",
                           (key, relative.as_posix()))

    candidates = total_bytes = uploaded = uploaded_bytes = 0
    deferred = False
    for path in _walk(legacy, cursor):
        if time.monotonic() >= deadline:
            print("STOP: migration time limit reached, rerun to resume from receipts",
                  file=sys.stderr)
            return 2
        if not path.is_file() or path.is_symlink():
            continue
        if not path.resolve().is_relative_to(legacy):
            raise OSError("Legacy archive contains an unsafe linked path")
        relative = path.relative_to(legacy)
        if args.media_only and path.suffix.lower() not in MEDIA_SUFFIXES:
            continue
        target = local / relative
        if target.is_symlink() or not target.resolve().is_relative_to(local):
            raise OSError("Local event path contains an unsafe link")
        if target.is_file():
            continue
        stat = path.stat()
        size = stat.st_size
        if candidates >= args.max_files:
            deferred = True
            break
        if total_bytes + size > args.max_bytes:
            if size > args.max_bytes:
                print("Next file exceeds the byte limit. Increase --max-bytes to resume.",
                      file=sys.stderr)
            deferred = True
            break
        candidates += 1
        total_bytes += size
        if archive is None:
            continue
        if args.heartbeat and not _healthy(args.heartbeat):
            print("STOP: live analysis heartbeat is stale")
            return 2
        if args.verify_only:
            archive.verify_import(path, relative)
        elif archive.import_file(path, relative):
            uploaded += 1
            uploaded_bytes += size
        checkpoint(relative)
    if db is not None and not deferred:
        with db:
            db.execute("DELETE FROM legacy_progress WHERE source=?", (key,))
    mode = "verify-only" if args.verify_only else "execute" if args.execute else "dry-run"
    print(f"Dropbox-only: {candidates} files / {total_bytes} bytes; "
          f"new Drive receipts: {uploaded} files / {uploaded_bytes} bytes; mode: {mode}")
    if deferred:
        print("PARTIAL: file or byte limit reached. Resume from receipts and check "
              "for files larger than the byte limit.", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(worker=os.environ.pop("GORGONA_IMPORT_CHILD", "") == "1"))
    except Exception as error:
        print(f"FAIL: {type(error).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
