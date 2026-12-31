"""The archive only removes local media after a matching Drive receipt."""

from __future__ import annotations

import hashlib
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import requests

from gorgona.config.schema import StorageConfig
from gorgona.storage.google_drive import GoogleDriveArchive


class Reply:
    def __init__(self, body: dict[str, Any], *, location: str | None = None) -> None:
        self.body = body
        self.headers = {"Location": location} if location else {}

    def json(self) -> dict[str, Any]:
        return self.body

    def close(self) -> None:
        pass


def _event(tmp_path: Path) -> tuple[GoogleDriveArchive, Path]:
    source = tmp_path / "events"
    event = source / "2026-09-27" / "event_123"
    event.mkdir(parents=True)
    (event / "event.json").write_text('{"event_id":"123"}', encoding="utf-8")
    image = event / "detection.jpg"
    image.write_bytes(b"actual camera image")
    archive = GoogleDriveArchive(source, tmp_path, tmp_path / "token.json",
                                 max_buffer_gb=0.000001)
    return archive, image


def test_verified_upload_removes_media_and_does_not_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive, image = _event(tmp_path)
    uploads: list[bytes] = []

    def request(method: str, url: str, **kwargs: Any) -> Reply:
        if method == "GET":
            return Reply({"files": [{"id": "folder"}]} if "mimeType" in
                         kwargs.get("params", {}).get("q", "") else {"files": []})
        if method == "POST":
            return Reply({}, location="https://www.googleapis.com/upload/session")
        content = kwargs["data"].read()
        uploads.append(content)
        return Reply({"id": f"file-{len(uploads)}", "size": len(content),
                      "md5Checksum": hashlib.md5(content).hexdigest()})

    monkeypatch.setattr(archive, "_request", request)
    assert archive.run_once()
    assert not image.exists()
    assert (image.parent / "event.json").exists()
    assert len(uploads) == 2
    assert archive.run_once()
    assert len(uploads) == 2
    with closing(sqlite3.connect(archive.manifest)) as db:
        assert db.execute("SELECT count(*) FROM receipts").fetchone()[0] == 2


def test_mismatched_remote_checksum_preserves_local_media(tmp_path: Path,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    archive, image = _event(tmp_path)

    def request(method: str, url: str, **kwargs: Any) -> Reply:
        if method == "GET":
            return Reply({"files": [{"id": "folder"}]} if "mimeType" in
                         kwargs.get("params", {}).get("q", "") else {"files": []})
        if method == "POST":
            return Reply({}, location="https://www.googleapis.com/upload/session")
        content = kwargs["data"].read()
        return Reply({"id": "wrong", "size": len(content), "md5Checksum": "mismatch"})

    monkeypatch.setattr(archive, "_request", request)
    assert not archive.run_once()
    assert image.exists()
    with closing(sqlite3.connect(archive.manifest)) as db:
        assert db.execute("SELECT count(*) FROM receipts").fetchone()[0] == 0


def test_offline_drive_preserves_buffer_and_blocks_new_media(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive, image = _event(tmp_path)
    archive.max_bytes = 1

    def offline() -> str:
        raise OSError("Drive offline")

    monkeypatch.setattr(archive, "_folder", offline)
    assert not archive.run_once()
    assert image.exists()
    assert archive.buffer_full


def test_storage_config_rejects_two_archive_backends() -> None:
    with pytest.raises(ValueError, match="one event archive backend"):
        StorageConfig(backup_dir="C:/Dropbox", google_drive_token_file="token.json")


def test_paused_archive_makes_no_drive_requests_and_keeps_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive, image = _event(tmp_path)
    archive.upload_enabled = False

    def unexpected_request(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("paused archive contacted Google Drive")

    monkeypatch.setattr(archive, "_request", unexpected_request)
    monkeypatch.setattr(archive, "_upload", unexpected_request)
    assert not archive.run_once()
    assert not archive.last_pass_ok
    assert image.read_bytes() == b"actual camera image"
    with closing(sqlite3.connect(archive.manifest)) as db:
        assert db.execute("SELECT count(*) FROM receipts").fetchone()[0] == 0


def test_drive_transport_failure_is_reported_without_url_or_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive, _ = _event(tmp_path)
    monkeypatch.setattr(archive, "_token", lambda: "private-token")

    def failed_request(*_args: Any, **_kwargs: Any) -> None:
        raise requests.ConnectionError("https://secret-upload-session")

    monkeypatch.setattr(requests, "request", failed_request)
    with pytest.raises(OSError, match="ConnectionError") as error:
        archive._request("GET", "https://www.googleapis.com/drive/v3/files")
    assert "secret" not in str(error.value)


def test_new_events_only_skips_existing_backlog(tmp_path: Path) -> None:
    source = tmp_path / "events"
    old = source / "2026-09-27" / "event_old"
    old.mkdir(parents=True)
    (old / "event.json").write_text("{}", encoding="utf-8")
    (old / "detection.jpg").write_bytes(b"old")
    archive = GoogleDriveArchive(source, tmp_path, tmp_path / "token.json",
                                 upload_existing=False)
    fresh = source / "2026-09-28" / "event_new"
    fresh.mkdir(parents=True)
    (fresh / "event.json").write_text("{}", encoding="utf-8")
    (fresh / "detection.jpg").write_bytes(b"new")
    for file in fresh.iterdir():
        os.utime(file, ns=(archive._started_ns + 1_000_000_000,
                           archive._started_ns + 1_000_000_000))
    names = {relative.parts[1] for _, relative in archive._walk()}
    assert names == {"event_new"}

    restarted = GoogleDriveArchive(source, tmp_path, tmp_path / "token.json",
                                   upload_existing=False)
    assert restarted._started_ns == archive._started_ns
    assert {relative.parts[1] for _, relative in restarted._walk()} == {"event_new"}


def test_paused_new_events_archive_sets_cutover_only_when_enabled(tmp_path: Path) -> None:
    source = tmp_path / "events"
    old = source / "2026-09-27" / "event_old"
    old.mkdir(parents=True)
    (old / "event.json").write_text("{}", encoding="utf-8")
    paused = GoogleDriveArchive(source, tmp_path, tmp_path / "token.json",
                                upload_enabled=False, upload_existing=False)
    assert paused._started_ns is None
    assert not paused.run_once()
    enabled = GoogleDriveArchive(source, tmp_path, tmp_path / "token.json",
                                 upload_enabled=True, upload_existing=False)
    assert enabled._started_ns is not None
    assert list(enabled._walk()) == []


def test_legacy_import_keeps_source_and_reuses_verified_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive, _ = _event(tmp_path)
    source = tmp_path / "old.jpg"
    source.write_bytes(b"historical evidence")
    uploads: list[Path] = []

    def upload(path: Path, relative: Path, size: int, md5: str) -> str:
        uploads.append(relative)
        assert path == source
        assert size == len(source.read_bytes())
        assert md5 == hashlib.md5(source.read_bytes()).hexdigest()
        return "legacy-id"

    monkeypatch.setattr(archive, "_upload", upload)
    monkeypatch.setattr(archive, "_verify_id", lambda *args: True)
    relative = Path("2026-09-01/event_old/old.jpg")
    assert archive.import_file(source, relative)
    assert source.read_bytes() == b"historical evidence"
    assert not archive.import_file(source, relative)
    assert uploads == [relative]
    with closing(sqlite3.connect(archive.manifest)) as db:
        assert archive._receipt(db, relative)[0] == "legacy-id"
    with pytest.raises(ValueError, match="Unsafe"):
        archive.import_file(source, Path("../escape.jpg"))


def test_legacy_import_reuploads_changed_content_with_same_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive, _ = _event(tmp_path)
    source = tmp_path / "old.jpg"
    source.write_bytes(b"first")
    relative = Path("2026-09-01/event_old/old.jpg")
    uploaded: list[str] = []

    def upload(path: Path, _relative: Path, _size: int, md5: str) -> str:
        uploaded.append(md5)
        return f"file{len(uploaded)}"

    monkeypatch.setattr(archive, "_upload", upload)
    monkeypatch.setattr(archive, "_verify_id", lambda *args: True)
    assert archive.import_file(source, relative)
    original_mtime = source.stat().st_mtime_ns
    source.write_bytes(b"other")
    os.utime(source, ns=(original_mtime, original_mtime))
    assert archive.import_file(source, relative)
    assert len(set(uploaded)) == 2


def test_live_archive_does_not_delete_changed_media_with_same_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive, image = _event(tmp_path)
    original = image.stat()
    expected = hashlib.md5(image.read_bytes()).hexdigest()
    relative = image.relative_to(archive.source)
    with closing(sqlite3.connect(archive.manifest)) as db:
        db.execute("INSERT INTO receipts(path,file_id,size,mtime_ns,md5) VALUES(?,?,?,?,?)",
                   (relative.as_posix(), "old-id", original.st_size,
                    original.st_mtime_ns, expected))
        db.commit()
    image.write_bytes(b"second camera image")
    assert image.stat().st_size == original.st_size
    os.utime(image, ns=(original.st_mtime_ns, original.st_mtime_ns))
    uploaded: list[str] = []

    def upload(_path: Path, _relative: Path, _size: int, md5: str) -> str:
        if _relative == relative:
            assert image.exists()
        uploaded.append(md5)
        return "new-id"

    monkeypatch.setattr(archive, "_upload", upload)
    monkeypatch.setattr(archive, "_folder", lambda: "folder")
    monkeypatch.setattr(archive, "_request", lambda *args, **kwargs: Reply({"id": "folder"}))
    assert archive.run_once()
    assert not image.exists()
    assert hashlib.md5(b"second camera image").hexdigest() in uploaded


@pytest.mark.parametrize("phase", ["new", "cached", "retention"])
def test_drive_preserves_changes_during_remote_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    archive, image = _event(tmp_path)
    original = image.stat()
    expected = hashlib.md5(image.read_bytes()).hexdigest()
    relative = image.relative_to(archive.source)
    if phase != "new":
        with closing(sqlite3.connect(archive.manifest)) as db:
            db.execute("INSERT INTO receipts(path,file_id,size,mtime_ns,md5) VALUES(?,?,?,?,?)",
                       (relative.as_posix(), "old-id", original.st_size,
                        original.st_mtime_ns, expected))
            db.commit()

    def edit_snapshot(*_args: Any) -> bool:
        image.write_bytes(b"second camera image")
        os.utime(image, ns=(original.st_mtime_ns, original.st_mtime_ns))
        return True

    def upload(path: Path, *_args: Any) -> str:
        if path == image:
            edit_snapshot()
        return "new-id"

    monkeypatch.setattr(archive, "_folder", lambda: "folder")
    monkeypatch.setattr(archive, "_request", lambda *args, **kwargs: Reply({"id": "folder"}))
    monkeypatch.setattr(archive, "_upload", upload)
    monkeypatch.setattr(archive, "_verify_id", edit_snapshot)
    if phase == "retention":
        assert not archive.can_remove(image)
    else:
        assert not archive.run_once()
    assert image.read_bytes() == b"second camera image"


def test_drive_retention_requires_a_live_receipt_and_enabled_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive, image = _event(tmp_path)
    assert not archive.can_remove(image)
    stat = image.stat()
    digest = hashlib.md5(image.read_bytes()).hexdigest()
    with closing(sqlite3.connect(archive.manifest)) as db:
        db.execute("INSERT INTO receipts(path,file_id,size,mtime_ns,md5) VALUES(?,?,?,?,?)",
                   (image.relative_to(archive.source).as_posix(), "file-id", stat.st_size,
                    stat.st_mtime_ns, digest))
        db.commit()
    monkeypatch.setattr(archive, "_verify_id", lambda *args: False)
    assert not archive.can_remove(image)
    monkeypatch.setattr(archive, "_verify_id", lambda *args: True)
    assert archive.can_remove(image)
    archive.upload_enabled = False
    assert not archive.can_remove(image)
