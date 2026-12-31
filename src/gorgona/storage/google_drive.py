"""Direct, verified Google Drive archive for finalized event evidence.

The event directory is the bounded upload spool. A media file is removed only after
Drive reports its size and MD5, and that receipt is durable in the local manifest.
No Drive for Desktop cache or Dropbox folder is involved.
"""

from __future__ import annotations

import hashlib
import mimetypes
import os
import re
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import requests
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request as AuthRequest
from google.oauth2.credentials import Credentials

from ..obs.health import HEALTH, Status
from ..obs.logging import get_logger

log = get_logger("STORAGE", "gorgona.google_drive")

SCOPE = "https://www.googleapis.com/auth/drive.file"
API = "https://www.googleapis.com/drive/v3/files"
UPLOAD_API = "https://www.googleapis.com/upload/drive/v3/files"
_MEDIA = frozenset({".jpg", ".jpeg", ".png", ".mp4"})
_MAX_PER_PASS = 30


class GoogleDriveArchive:
    """A single background uploader with a durable local receipt ledger."""

    def __init__(self, source: Path, data_dir: Path, token_file: Path,
                 max_buffer_gb: float = 15.0, upload_enabled: bool = True,
                 upload_existing: bool = True) -> None:
        self.source = source.resolve()
        self.token_file = token_file.resolve()
        self.max_bytes = int(max_buffer_gb * 1024**3)
        self.upload_enabled = upload_enabled
        self._upload_existing = upload_existing
        self._started_ns: int | None = None
        self.manifest = data_dir / "drive_archive.sqlite3"
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._credentials: Credentials | None = None
        self._folder_id: str | None = None
        self._pending_bytes = self._local_bytes()
        self.last_pass_ok = False
        HEALTH.register("backup:google_drive", stale_after=120)
        with closing(sqlite3.connect(self.manifest)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS receipts (
                path TEXT PRIMARY KEY, file_id TEXT NOT NULL, size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL, md5 TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS archive_settings (
                name TEXT PRIMARY KEY, value INTEGER NOT NULL)""")
            if not upload_existing and upload_enabled:
                self._started_ns = self._cutover(db)
            db.commit()

    @staticmethod
    def _cutover(db: sqlite3.Connection) -> int:
        db.execute("INSERT OR IGNORE INTO archive_settings(name,value) VALUES(?,?)",
                   ("new_events_cutover_ns", time.time_ns()))
        row = db.execute("SELECT value FROM archive_settings WHERE name=?",
                         ("new_events_cutover_ns",)).fetchone()
        if row is None:
            raise sqlite3.DatabaseError("Google Drive cutover was not stored")
        return int(row[0])

    @property
    def buffer_full(self) -> bool:
        return self._pending_bytes >= self.max_bytes

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="drive-archive", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)

    def _run(self) -> None:
        while not self._stop.is_set():
            self.run_once()
            self._stop.wait(30)

    def _token(self) -> str:
        if self._credentials is None:
            if not self.token_file.is_file():
                raise OSError("Google Drive authorization is missing")
            self._credentials = Credentials.from_authorized_user_file(  # type: ignore[no-untyped-call]
                str(self.token_file), scopes=[SCOPE])
        creds = self._credentials
        if not creds.valid:
            if not creds.refresh_token:
                raise OSError("Google Drive refresh token is missing")
            creds.refresh(AuthRequest())
            temporary = self.token_file.with_suffix(".tmp")
            try:
                temporary.write_text(creds.to_json(), encoding="utf-8")
                os.replace(temporary, self.token_file)
            finally:
                temporary.unlink(missing_ok=True)
        if not creds.token:
            raise OSError("Google Drive access token is missing")
        return str(creds.token)

    def _request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        # Do not log URLs: resumable session URLs contain upload credentials.
        headers = dict(kwargs.pop("headers", {}))
        try:
            headers["Authorization"] = f"Bearer {self._token()}"
            response = requests.request(method, url, headers=headers, timeout=(10, 120), **kwargs)
        except (GoogleAuthError, requests.RequestException, ValueError) as exc:
            raise OSError(f"Google Drive request failed: {type(exc).__name__}") from exc
        if not response.ok:
            code = response.status_code
            response.close()
            raise OSError(f"Google Drive HTTP {code}")
        return response

    def _folder(self) -> str:
        if self._folder_id:
            return self._folder_id
        query = "name = 'GORGONA Camera Archive' and mimeType = " \
                "'application/vnd.google-apps.folder' and trashed = false"
        response = self._request("GET", API, params={"q": query, "fields": "files(id)",
                                                      "pageSize": 10})
        try:
            files = response.json().get("files", [])
        finally:
            response.close()
        if files:
            self._folder_id = str(files[0]["id"])
        else:
            response = self._request("POST", API, json={"name": "GORGONA Camera Archive",
                "mimeType": "application/vnd.google-apps.folder"}, params={"fields": "id"})
            try:
                self._folder_id = str(response.json()["id"])
            finally:
                response.close()
        return self._folder_id

    @staticmethod
    def _digest(path: Path) -> str:
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "md5").hexdigest()

    @staticmethod
    def _key(relative: Path) -> str:
        return hashlib.sha256(relative.as_posix().encode("utf-8")).hexdigest()

    def _remote_receipt(self, relative: Path, size: int, md5: str) -> str | None:
        key = self._key(relative)
        query = (f"'{self._folder()}' in parents and trashed = false and "
                 f"appProperties has {{ key='gorgonaKey' and value='{key}' }}")
        response = self._request("GET", API, params={"q": query,
            "fields": "files(id,size,md5Checksum)", "pageSize": 100})
        try:
            files = response.json().get("files", [])
        finally:
            response.close()
        for entry in files:
            if int(entry.get("size", -1)) == size and entry.get("md5Checksum") == md5:
                return str(entry["id"])
        return None

    def _verify_id(self, file_id: str, size: int, md5: str) -> bool:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", file_id):
            raise OSError("Invalid Google Drive file ID in local receipt")
        response = self._request("GET", f"{API}/{file_id}",
                                 params={"fields": "id,size,md5Checksum,trashed"})
        try:
            receipt = response.json()
        finally:
            response.close()
        return (not receipt.get("trashed", False)
                and int(receipt.get("size", -1)) == size
                and receipt.get("md5Checksum") == md5)

    def _upload(self, path: Path, relative: Path, size: int, md5: str) -> str:
        if not self.upload_enabled:
            raise OSError("Google Drive uploads are paused")
        existing = self._remote_receipt(relative, size, md5)
        if existing:
            return existing
        metadata = {"name": relative.as_posix().replace("/", " — "),
                    "parents": [self._folder()],
                    "appProperties": {"gorgonaKey": self._key(relative)}}
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        response = self._request("POST", UPLOAD_API,
            params={"uploadType": "resumable", "fields": "id,size,md5Checksum"},
            headers={"X-Upload-Content-Type": mime,
                     "X-Upload-Content-Length": str(size)}, json=metadata)
        try:
            session_url = response.headers.get("Location")
        finally:
            response.close()
        if not session_url or not session_url.startswith("https://www.googleapis.com/"):
            raise OSError("Google Drive did not return a trusted upload session")
        # requests streams a file handle; the full clip is never held in memory.
        with path.open("rb") as handle:
            response = self._request("PUT", session_url, headers={"Content-Type": mime,
                "Content-Length": str(size)}, data=handle)
        try:
            receipt = response.json()
        finally:
            response.close()
        if int(receipt.get("size", -1)) != size or receipt.get("md5Checksum") != md5:
            raise OSError("Google Drive size/MD5 verification failed")
        return str(receipt["id"])

    def _receipt(self, db: sqlite3.Connection, relative: Path) -> tuple[str, int, int, str] | None:
        row = db.execute("SELECT file_id,size,mtime_ns,md5 FROM receipts WHERE path=?",
                         (relative.as_posix(),)).fetchone()
        return tuple(row) if row else None

    def verify_import(self, path: Path, relative: Path) -> None:
        """Verify a frozen source against its receipt and an independent Drive read."""
        before = path.stat()
        with closing(sqlite3.connect(self.manifest)) as db:
            row = self._receipt(db, relative)
        if not row or row[1] != before.st_size or not self._verify_id(row[0], row[1], row[3]):
            raise OSError("Missing or stale Google Drive receipt")
        digest = hashlib.md5()
        with closing(self.open_stream(relative)) as response, path.open("rb") as local:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if chunk != local.read(len(chunk)):
                    raise OSError("Google Drive content mismatch")
                digest.update(chunk)
            if local.read(1) or digest.hexdigest() != row[3]:
                raise OSError("Incomplete or invalid Google Drive content")
        after = path.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise OSError("Legacy archive file changed during verification")

    def import_file(self, path: Path, relative: Path) -> bool:
        """Import a legacy archive file without removing or changing the source.

        The receipt uses the same path key as live uploads, so offloaded evidence can be
        served by the normal authenticated API after the backend is switched.
        """
        if (relative.is_absolute() or not relative.parts
                or any(part in (".", "..") for part in relative.parts)
                or path.is_symlink() or not path.is_file()):
            raise ValueError("Unsafe legacy archive path")
        with self._lock:
            before = path.stat()
            with closing(sqlite3.connect(self.manifest)) as db:
                row = self._receipt(db, relative)
                md5 = self._digest(path)
                if (path.stat().st_size, path.stat().st_mtime_ns) != (
                        before.st_size, before.st_mtime_ns):
                    raise OSError("Legacy archive file changed during hashing")
                if (row and (row[1], row[2], row[3]) ==
                        (before.st_size, before.st_mtime_ns, md5)
                        and self._verify_id(row[0], row[1], row[3])):
                    return False
                file_id = self._upload(path, relative, before.st_size, md5)
                if (path.stat().st_size, path.stat().st_mtime_ns) != (
                        before.st_size, before.st_mtime_ns):
                    raise OSError("Legacy archive file changed during upload")
                db.execute("""INSERT INTO receipts(path,file_id,size,mtime_ns,md5)
                    VALUES(?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET
                    file_id=excluded.file_id,size=excluded.size,
                    mtime_ns=excluded.mtime_ns,md5=excluded.md5""",
                    (relative.as_posix(), file_id, before.st_size, before.st_mtime_ns, md5))
                db.commit()
                return True

    def _walk(self) -> Iterator[tuple[Path, Path]]:
        for day in sorted(self.source.iterdir(), reverse=True):
            if not day.is_dir() or day.is_symlink():
                continue
            events = [entry for entry in day.iterdir() if entry.is_dir() and not entry.is_symlink()]
            for event in sorted(events, key=lambda item: item.stat().st_mtime_ns, reverse=True):
                if not event.is_dir() or event.is_symlink():
                    continue
                files = [path for path in event.iterdir()
                         if path.is_file() and not path.is_symlink()]
                if not files or (self._started_ns is not None and
                        min(path.stat().st_mtime_ns for path in files) <= self._started_ns):
                    continue
                # A completed clip writes event.json. No-clip events never do, so accept
                # those only after every file has been quiet for two minutes.
                if not (event / "event.json").is_file() and any(
                    time.time() - path.stat().st_mtime < 120 for path in files
                ):
                    continue
                for path in files:
                    if path.resolve().is_relative_to(self.source):
                        yield path, path.relative_to(self.source)

    def _matches_local(self, path: Path, before: os.stat_result, digest: str) -> bool:
        """Last check after network and disk writes, even if size and mtime were reused."""
        if (not self.upload_enabled or path.is_symlink()
                or not path.resolve(strict=True).is_relative_to(self.source)
                or self._digest(path) != digest):
            return False
        after = path.stat(follow_symlinks=False)
        return (os.path.samestat(before, after)
                and (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns))

    def _remove_verified(self, path: Path, before: os.stat_result, digest: str) -> None:
        if not self._matches_local(path, before, digest):
            raise OSError("Local media changed during Google Drive verification")
        path.unlink()

    def can_remove(self, path: Path) -> bool:
        """Only authorize a local file whose exact bytes have a current Drive receipt."""
        if not self.upload_enabled:
            return False
        relative = path.resolve(strict=True).relative_to(self.source)
        with closing(sqlite3.connect(self.manifest)) as db:
            receipt = self._receipt(db, relative)
        if receipt is None:
            return False
        file_id, size, modified, digest = receipt
        stat = path.stat()
        return ((stat.st_size, stat.st_mtime_ns) == (size, modified)
                and self._verify_id(file_id, size, digest)
                and self._matches_local(path, stat, digest))

    def _local_bytes(self) -> int:
        total = 0
        for root, dirs, files in os.walk(self.source, followlinks=False):
            dirs[:] = [name for name in dirs if not (Path(root) / name).is_symlink()]
            for name in files:
                path = Path(root) / name
                if not path.is_symlink():
                    try:
                        total += path.stat().st_size
                    except OSError:
                        continue
        return total

    def run_once(self) -> bool:
        with self._lock:
            self._pending_bytes = self._local_bytes()
            if not self.upload_enabled:
                self.last_pass_ok = False
                HEALTH.set("backup:google_drive", Status.DEGRADED,
                           "Google Drive uploads paused by owner; local evidence retained")
                return False
            try:
                if not self._upload_existing and self._started_ns is None:
                    with closing(sqlite3.connect(self.manifest)) as db:
                        self._started_ns = self._cutover(db)
                        db.commit()
                folder_id = self._folder()
                # Cached folder IDs alone are not proof that Drive remains reachable.
                self._request("GET", f"{API}/{folder_id}",
                              params={"fields": "id"}).close()
                pending = 0
                uploaded = 0
                with closing(sqlite3.connect(self.manifest)) as db:
                    for path, relative in self._walk():
                        stat = path.stat()
                        row = self._receipt(db, relative)
                        if row and (row[1], row[2]) == (stat.st_size, stat.st_mtime_ns):
                            if path.suffix.lower() not in _MEDIA:
                                continue
                            if row[3] == self._digest(path):
                                if not self._verify_id(row[0], row[1], row[3]):
                                    raise OSError("Google Drive receipt no longer matches")
                                self._remove_verified(path, stat, row[3])
                                continue
                        pending += stat.st_size
                        if uploaded >= _MAX_PER_PASS:
                            continue
                        md5 = self._digest(path)
                        fresh = path.stat()
                        if (fresh.st_size, fresh.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
                            continue
                        file_id = self._upload(path, relative, stat.st_size, md5)
                        fresh = path.stat()
                        if (fresh.st_size, fresh.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
                            continue
                        db.execute("""INSERT INTO receipts(path,file_id,size,mtime_ns,md5)
                            VALUES(?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET
                            file_id=excluded.file_id,size=excluded.size,
                            mtime_ns=excluded.mtime_ns,md5=excluded.md5""",
                            (relative.as_posix(), file_id, stat.st_size, stat.st_mtime_ns, md5))
                        db.commit()  # receipt must survive before local media removal
                        if path.suffix.lower() in _MEDIA:
                            self._remove_verified(path, stat, md5)
                        uploaded += 1
                        pending -= stat.st_size
                self._pending_bytes = self._local_bytes()
                self.last_pass_ok = pending == 0
                status = Status.OK if self.last_pass_ok else Status.DEGRADED
                HEALTH.set("backup:google_drive", status,
                           f"Drive verified {uploaded} files; {pending / 1e9:.2f} GB pending")
                return self.last_pass_ok
            except Exception as exc:
                self.last_pass_ok = False
                HEALTH.set("backup:google_drive", Status.DEGRADED,
                           f"Archive deferred: {type(exc).__name__}")
                log.error("Google Drive archive deferred: %s", type(exc).__name__)
                return False

    def open_stream(self, relative: Path) -> requests.Response:
        with closing(sqlite3.connect(self.manifest)) as db:
            row = self._receipt(db, relative)
        if row is None:
            raise FileNotFoundError(relative)
        if not re.fullmatch(r"[A-Za-z0-9_-]+", row[0]):
            raise OSError("Invalid Google Drive file ID in local receipt")
        return self._request("GET", f"{API}/{row[0]}", params={"alt": "media"}, stream=True)
