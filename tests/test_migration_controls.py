"""Dry-run and bound the importer without a network or live credentials."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from scripts import migrate_legacy_google_drive as importer


def _args(root: Path) -> list[str]:
    for name in ("legacy", "local", "data"):
        (root / name).mkdir()
    (root / "token").touch()
    (root / "legacy/photo.jpg").write_bytes(b"test")
    return ["import", "--legacy", str(root / "legacy"), "--local", str(root / "local"),
            "--token", str(root / "token"), "--data", str(root / "data")]


def test_execute_without_live_heartbeat_still_uses_time_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", [*_args(tmp_path), "--execute"])
    monkeypatch.setattr(importer, "_supervise", lambda args: 17)
    monkeypatch.setattr(importer, "GoogleDriveArchive", lambda *args: pytest.fail("unguarded"))
    assert importer.main() == 17


def test_dry_run_honours_wall_budget(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", _args(tmp_path))
    times = iter([0, 121, 122])
    monkeypatch.setattr(importer.time, "monotonic", lambda: next(times))
    assert importer.main(worker=True) == 2
    assert "time limit" in capsys.readouterr().err
    assert (tmp_path / "legacy/photo.jpg").read_bytes() == b"test"


@pytest.mark.parametrize("option", ["--max-files", "--max-bytes"])
def test_legacy_preview_respects_budget(tmp_path, monkeypatch, option, capsys):
    args = _args(tmp_path)
    (tmp_path / "legacy/second.jpg").write_bytes(b"test")
    monkeypatch.setattr(sys, "argv", [*args, option, "1"])
    assert importer.main(worker=True) == 3
    assert "PARTIAL" in capsys.readouterr().err


def test_archive_must_not_contain_the_active_tree(tmp_path, monkeypatch):
    args = _args(tmp_path)
    target = tmp_path / "legacy/nested"
    target.mkdir()
    args[args.index("--local") + 1] = str(target)
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit, match="2"):
        importer.main(worker=True)


def test_restart_after_batch_skips_earlier_media(tmp_path, monkeypatch):
    import hashlib
    import sqlite3

    args = _args(tmp_path)
    (tmp_path / "legacy/b.jpg").write_bytes(b"part B")
    (tmp_path / "legacy/c.jpg").write_bytes(b"part C")
    monkeypatch.setattr(sys, "argv", [*args, "--execute", "--max-files", "1"])
    uploaded = []

    def upload(self, path, relative):
        uploaded.append(relative.name)
        with sqlite3.connect(self.manifest) as db:
            db.execute("INSERT INTO receipts VALUES (?, 'fixture', ?, ?, ?)",
                       (relative.as_posix(), path.stat().st_size, path.stat().st_mtime_ns,
                        hashlib.md5(path.read_bytes()).hexdigest()))
        return True

    monkeypatch.setattr(importer.GoogleDriveArchive, "import_file", upload)
    assert [importer.main(worker=True) for _ in range(3)] == [3, 3, 0]
    assert uploaded == ["b.jpg", "c.jpg", "photo.jpg"]


@pytest.mark.parametrize("heartbeat", [False, True])
def test_parent_stops_an_actual_stalled_child(tmp_path, monkeypatch, heartbeat):
    import json
    import time
    from types import SimpleNamespace

    pulse = tmp_path / "pulse.json"
    pulse.write_text(json.dumps({"time": time.time(), "analysis_age": 0}))
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs/gorgona.log").touch()
    child = tmp_path / "child.py"
    child.write_text("import time;time.sleep(30)")
    monkeypatch.setattr(importer, "__file__", str(child))
    args = SimpleNamespace(data=tmp_path, heartbeat=pulse if heartbeat else None,
                           max_runtime_s=1)
    started = time.monotonic()
    assert importer._supervise(args) == 2
    assert 0.9 <= time.monotonic() - started < 6


def test_restart_pass_revisits_new_files_before_cursor(tmp_path, monkeypatch):
    args = [*_args(tmp_path), "--execute", "--max-files", "1"]
    source = tmp_path / "legacy"
    (source / "b").mkdir()
    (source / "b/item.jpg").write_bytes(b"first")
    uploaded = []
    monkeypatch.setattr(importer.GoogleDriveArchive, "import_file",
                        lambda self, path, rel: uploaded.append(rel.as_posix()) is None)
    monkeypatch.setattr(sys, "argv", args)
    assert importer.main(worker=True) == 3
    (source / "a.jpg").write_bytes(b"late addition")
    monkeypatch.setattr(sys, "argv", [*args, "--restart-pass"])
    assert importer.main(worker=True) == 3
    assert uploaded == ["b/item.jpg", "a.jpg"]


def test_real_cli_preview_and_execute_show_limit_reason(tmp_path):
    import subprocess

    args = _args(tmp_path)
    for mode in ([], ["--execute"]):
        result = subprocess.run([sys.executable, importer.__file__, *args[1:],
                                 *mode, "--max-bytes", "1"],
                                capture_output=True, text=True, timeout=20)
        assert result.returncode == 3
        assert "PARTIAL" in result.stderr and "--max-bytes" in result.stderr
        if not mode:
            assert not (tmp_path / "data/drive_archive.sqlite3").exists()


def test_verify_only_rechecks_bytes_and_keeps_a_separate_cursor(tmp_path, monkeypatch):
    import io

    import requests

    args = _args(tmp_path)
    (tmp_path / "legacy/a.jpg").write_bytes(b"first")
    remote = {}
    reads = []

    def upload(self, path, relative, size, digest):
        assert self.upload_enabled
        remote[relative.stem] = path.read_bytes()
        return relative.stem

    def request(self, method, url, **options):
        assert method == "GET" and not self.upload_enabled
        file_id = url.rsplit("/", 1)[1]
        reads.append(file_id)
        response = requests.Response()
        response.raw = io.BytesIO(remote[file_id])
        return response

    def run(mode):
        monkeypatch.setattr(sys, "argv", [*args, mode, "--max-files", "1"])
        return importer.main(worker=True)

    monkeypatch.setattr(importer.GoogleDriveArchive, "_upload", upload)
    monkeypatch.setattr(importer.GoogleDriveArchive, "_verify_id", lambda *args: True)
    monkeypatch.setattr(importer.GoogleDriveArchive, "_request", request)
    assert run("--execute") == 3
    assert run("--verify-only") == 3
    assert run("--execute") == 0
    assert reads == ["a"]
    for corrupt in (b"tes", b"tESt", b"test-extra"):
        remote["photo"] = corrupt
        with pytest.raises(OSError, match="content"):
            run("--verify-only")
    remote["photo"] = b"test"
    assert run("--verify-only") == 0
    assert reads == ["a", "photo", "photo", "photo", "photo"]
    assert (tmp_path / "legacy/photo.jpg").read_bytes() == b"test"


def test_resume_cannot_trust_a_local_receipt_alone(tmp_path, monkeypatch):
    args = _args(tmp_path)
    uploads = []

    def upload(self, path, relative, size, digest):
        uploads.append(relative)
        return "example"

    monkeypatch.setattr(importer.GoogleDriveArchive, "_upload", upload)
    monkeypatch.setattr(importer.GoogleDriveArchive, "_verify_id", lambda *args: False)
    monkeypatch.setattr(sys, "argv", [*args, "--execute"])
    assert importer.main(worker=True) == 0
    monkeypatch.setattr(sys, "argv", [*args, "--verify-only"])
    with pytest.raises(OSError, match="stale"):
        importer.main(worker=True)
    monkeypatch.setattr(sys, "argv", [*args, "--execute"])
    assert importer.main(worker=True) == 0
    assert uploads == [Path("photo.jpg")] * 2
    monkeypatch.setattr(importer.GoogleDriveArchive, "_verify_id", lambda *args: True)
    assert importer.main(worker=True) == 0
    assert len(uploads) == 2
