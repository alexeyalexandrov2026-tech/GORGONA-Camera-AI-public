from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

import pytest

from gorgona.core.types import Event, EventType, Severity
from gorgona.service.autostart import task_xml
from gorgona.service.guardian import unhealthy
from gorgona.storage.backup import EventBackup
from gorgona.storage.db import EventStore


def test_heartbeat_grace_stale_and_analysis_stall(tmp_path: Path) -> None:
    assert not unhealthy(tmp_path, 42, 100, 219)
    assert not unhealthy(tmp_path, 42, 100, 221)  # initial model load can take minutes
    assert unhealthy(tmp_path, 42, 100, 400)
    path = tmp_path / "heartbeat.json"
    path.write_text(json.dumps({"pid": 42, "time": 220, "analysis_age": 0}))
    assert not unhealthy(tmp_path, 42, 100, 221)
    assert unhealthy(tmp_path, 42, 100, 311)
    path.write_text(json.dumps({"pid": 42, "time": 220, "analysis_age": 91}))
    assert unhealthy(tmp_path, 42, 100, 221)


def test_task_has_unlimited_runtime_and_battery_recovery(tmp_path: Path) -> None:
    root = ElementTree.fromstring(task_xml(tmp_path / "A & B", "S-1-5-21-123"))
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    assert root.findtext("t:Settings/t:ExecutionTimeLimit", namespaces=ns) == "PT0S"
    assert root.findtext("t:Settings/t:StopIfGoingOnBatteries", namespaces=ns) == "false"
    assert root.findtext("t:Settings/t:MultipleInstancesPolicy", namespaces=ns) == "IgnoreNew"
    assert root.findtext("t:Settings/t:RestartOnFailure/t:Count", namespaces=ns) == "999"
    interval = root.findtext("t:Triggers/t:TimeTrigger/t:Repetition/t:Interval", namespaces=ns)
    assert interval == "PT1M"


def archive(tmp_path: Path) -> tuple[EventBackup, Path, Path]:
    source = tmp_path / "events"
    source.mkdir()
    destination = tmp_path / "Dropbox" / "GORGONA" / "Events"
    destination.parent.mkdir(parents=True)
    return EventBackup(source, destination, min_free_gb=0), source, destination


def test_archive_copies_and_retains_after_original_removed(tmp_path: Path) -> None:
    backup, source, target = archive(tmp_path)
    (source / "event.json").write_text('{"status":"closed"}')
    (source / "clip.mp4").write_bytes(b"video evidence")
    assert backup.run_once()
    assert (target / "clip.mp4").read_bytes() == b"video evidence"
    timestamp = (target / "clip.mp4").stat().st_mtime_ns
    assert backup.run_once()
    assert (target / "clip.mp4").stat().st_mtime_ns == timestamp
    shutil.rmtree(source)
    assert backup.run_once()
    assert (target / "clip.mp4").read_bytes() == b"video evidence"


def test_partial_copy_failure_retries_without_losing_original(tmp_path: Path) -> None:
    backup, source, target = archive(tmp_path)
    (source / "event.json").write_text("{}")
    with patch("gorgona.storage.backup.shutil.copy2", side_effect=OSError("offline")):
        assert not backup.run_once()
    assert (source / "event.json").exists()
    assert not list(target.glob("*.tmp"))
    assert backup.run_once()
    assert (target / "event.json").read_text() == "{}"


def test_crash_fragments_eventually_archived(tmp_path: Path) -> None:
    backup, source, target = archive(tmp_path)
    clip = source / "clip.mp4"
    clip.write_bytes(b"fragment")
    assert not backup.run_once()
    assert not (target / "clip.mp4").exists()
    os.utime(clip, (100, 100))
    assert backup.run_once()
    assert (target / "clip.mp4").read_bytes() == b"fragment"


def test_backup_cannot_be_inside_evidence(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        EventBackup(tmp_path, tmp_path / "backup")


def test_missing_dropbox_parent_is_not_recreated(tmp_path: Path) -> None:
    backup = EventBackup(tmp_path / "events", tmp_path / "absent" / "Events")
    assert not backup.run_once()
    assert not (tmp_path / "absent").exists()


def test_events_without_video_are_archived(tmp_path: Path) -> None:
    backup, _, target = archive(tmp_path)
    store = EventStore(tmp_path / "events.db")
    event = Event(camera_id="cam", camera_name="Cam", type=EventType.CAMERA_OFFLINE,
                  severity=Severity.CRITICAL, started_wall_ms=100, confidence=0)
    store.insert(event, created_wall_ms=100)
    backup.store = store
    assert backup.run_once()
    record = json.loads((target / "records" / f"{event.event_id}.json").read_text())
    assert record["type"] == "camera_offline"
    store.close()


def test_quota_deletion_does_not_delete_other_rows_at_same_timestamp(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "events.db")
    for ident, ts in [("old", 10), ("a", 100), ("b", 100)]:
        event = Event(event_id=ident, camera_id="cam", camera_name="Cam",
                      type=EventType.CAMERA_OFFLINE, severity=Severity.INFO,
                      started_wall_ms=ts, confidence=0)
        store.insert(event, created_wall_ms=ts)
    assert store.list(limit=1, oldest_first=True)[0]["event_id"] == "old"
    store.delete_event("a")
    assert store.get("old") is not None
    assert store.get("b") is not None
    store.close()


# --- incremental passes -------------------------------------------------------------------
# A pass every 30 s used to re-walk and re-verify every file and record; with ~4000 files that
# was a third of the worker's time and froze the live video.
def test_a_second_pass_skips_files_already_archived(tmp_path: Path) -> None:
    backup, source, _ = archive(tmp_path)
    (source / "event.json").write_text("{}")
    (source / "clip.mp4").write_bytes(b"video")
    assert backup.run_once()
    with patch.object(backup, "_copy", wraps=backup._copy) as copy:
        assert backup.run_once()
    assert copy.call_count == 0, "unchanged files must not be examined again"


def test_a_changed_file_is_copied_again_between_full_passes(tmp_path: Path) -> None:
    backup, source, target = archive(tmp_path)
    (source / "event.json").write_text('{"status":"open"}')
    assert backup.run_once()
    (source / "event.json").write_text('{"status":"closed"}')
    os.utime(source / "event.json", (200, 200))
    assert backup.run_once()
    assert (target / "event.json").read_text() == '{"status":"closed"}'


def test_a_file_lost_from_the_archive_is_restored_by_the_next_full_pass(tmp_path: Path) -> None:
    backup, source, target = archive(tmp_path)
    (source / "event.json").write_text("{}")
    (source / "clip.mp4").write_bytes(b"video")
    assert backup.run_once()
    (target / "clip.mp4").unlink()

    assert backup.run_once()
    assert not (target / "clip.mp4").exists(), "between full passes the cache is trusted"

    backup._last_full = float("-inf")  # the ten-minute full pass comes round
    assert backup.run_once()
    assert (target / "clip.mp4").read_bytes() == b"video"


def test_unchanged_records_are_not_rewritten(tmp_path: Path) -> None:
    backup, _, target = archive(tmp_path)
    store = EventStore(tmp_path / "events.db")
    event = Event(camera_id="cam", camera_name="Cam", type=EventType.CAMERA_OFFLINE,
                  severity=Severity.CRITICAL, started_wall_ms=100, confidence=0)
    store.insert(event, created_wall_ms=100)
    backup.store = store
    assert backup.run_once()
    record = target / "records" / f"{event.event_id}.json"
    stamp = record.stat().st_mtime_ns
    assert backup.run_once()
    assert record.stat().st_mtime_ns == stamp
    store.close()


# ---------------------------------------------------------------------------------------
# Clean-up must not wait for the archive to be idle
# ---------------------------------------------------------------------------------------
# On five busy cameras there is always a file being copied right now. Treating that as
# "the archive has not caught up" stopped clean-up 46 times in two days (19 September)
# while the disk kept filling; only a failing archive may defer it.
def test_a_busy_archive_still_reports_itself_healthy(tmp_path: Path) -> None:
    backup, source, _ = archive(tmp_path)
    fragment = source / "2024-01-01" / "event_live"
    fragment.mkdir(parents=True)
    (fragment / "clip.mp4").write_bytes(b"still being written")  # no event.json yet

    settled = backup.run_once()

    assert settled is False, "the fresh fragment is still pending"
    assert backup.last_pass_ok is True, "but the archive itself is working"


def test_a_failing_archive_is_reported(tmp_path: Path) -> None:
    backup, _, destination = archive(tmp_path)
    shutil.rmtree(destination.parent)  # the Dropbox folder is gone

    assert backup.run_once() is False
    assert backup.last_pass_ok is False


def test_retention_only_defers_when_the_archive_fails(tmp_path: Path) -> None:
    from gorgona.config.schema import StorageConfig
    from gorgona.storage.paths import DataPaths
    from gorgona.storage.retention import RetentionManager

    healthy = {"ok": True}
    passes: list[bool] = []

    def gate() -> bool:
        passes.append(healthy["ok"])
        return healthy["ok"]

    paths = DataPaths.create(tmp_path, "data")
    store = EventStore(paths.db_path)
    try:
        manager = RetentionManager(StorageConfig(), paths, store, before_cleanup=gate)
        manager.run_once()
        healthy["ok"] = False
        manager.run_once()
    finally:
        store.close()
    assert passes == [True, False], "the archive runs first, every pass"


# ---------------------------------------------------------------------------------------
# The guardian must not kill a healthy worker
# ---------------------------------------------------------------------------------------
def heartbeat(data_dir: Path, *, pid: int, age: float = 0.0, analysis: float = 0.0) -> None:
    (data_dir / "heartbeat.json").write_text(
        json.dumps({"pid": pid, "time": __import__("time").time() - age,
                    "analysis_age": analysis}), encoding="utf-8")


def test_a_worker_slow_to_start_is_left_alone(tmp_path: Path) -> None:
    """Killing one that is still loading its models means the monitor never runs at all."""
    path = tmp_path / "heartbeat.json"
    path.write_text(json.dumps({"pid": 7, "time": 220, "analysis_age": 0}))  # the one before
    assert not unhealthy(tmp_path, 42, 100, 380), "four minutes in, still starting"
    assert unhealthy(tmp_path, 42, 100, 520), "seven minutes and never a heartbeat: stuck"
    path.write_text(json.dumps({"pid": 42, "time": 500, "analysis_age": 0}))
    assert not unhealthy(tmp_path, 42, 100, 520), "it got there in the end"


def test_a_healthy_heartbeat_is_no_problem(tmp_path: Path) -> None:
    import time

    from gorgona.service.guardian import health_problem

    heartbeat(tmp_path, pid=42)
    assert health_problem(tmp_path, 42, started=0.0, now=time.time()) is None


def test_each_kind_of_trouble_is_named(tmp_path: Path) -> None:
    """The log has to say why a worker was recovered; "exited or stalled" explained nothing."""
    import time

    from gorgona.service.guardian import health_problem

    now = time.time()
    heartbeat(tmp_path, pid=42, age=200)
    assert "heartbeat" in (health_problem(tmp_path, 42, 0.0, now) or "")
    heartbeat(tmp_path, pid=42, analysis=200)
    assert "analysis" in (health_problem(tmp_path, 42, 0.0, now) or "")
    heartbeat(tmp_path, pid=7)
    assert "pid 7" in (health_problem(tmp_path, 42, 0.0, now) or "")
    (tmp_path / "heartbeat.json").write_text("not json", encoding="utf-8")
    assert "unreadable" in (health_problem(tmp_path, 42, 0.0, now) or "")


def test_the_heartbeat_survives_a_locked_file(tmp_path: Path, monkeypatch) -> None:
    """Windows denies the rename while the guardian reads the file; retry rather than miss."""
    from gorgona.service import guardian

    attempts = {"n": 0}
    real_replace = os.replace

    def flaky(src, dst):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise PermissionError(5, "Access is denied")
        real_replace(src, dst)

    monkeypatch.setattr(guardian.os, "replace", flaky)
    guardian.write_heartbeat(tmp_path, analysis_age=1.0)
    assert attempts["n"] == 3
    assert json.loads((tmp_path / "heartbeat.json").read_text())["analysis_age"] == 1.0


# ---------------------------------------------------------------------------------------
# Does the archive reach the Dropbox cloud? Checked, not assumed.
# ---------------------------------------------------------------------------------------
def _cloud_health() -> tuple[str, str]:
    from gorgona.obs.health import HEALTH

    component = next(c for c in HEALTH.snapshot()["components"] if c["name"] == "backup:dropbox")
    return component["status"], component["detail"]


def _aged(backup: EventBackup, tmp_path: Path, *ages_s: float) -> list[Path]:
    """Pretend files were copied this many seconds ago."""
    now = time.time()
    files = []
    for i, age in enumerate(ages_s):
        path = tmp_path / f"f{i}.jpg"
        path.write_bytes(b"x")
        backup._copied.append((now - age, path))
        files.append(path)
    return files


def test_dropbox_not_running_is_reported_but_does_not_hold_up_clean_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gorgona.storage import backup as backup_mod

    monkeypatch.setattr(backup_mod, "dropbox_running", lambda: False)
    backup, source, _ = archive(tmp_path)
    (source / "event.json").write_text('{"status":"closed"}')
    assert backup.run_once() is True
    assert backup.last_pass_ok is True, "the local archive is complete; retention may proceed"
    status, detail = _cloud_health()
    assert status == "degraded"
    assert "Dropbox is not running" in detail


def test_a_stopped_dropbox_is_started_again_but_not_in_a_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gorgona.obs.health import Status
    from gorgona.storage import backup as backup_mod

    starts: list[int] = []
    monkeypatch.setattr(backup_mod, "dropbox_running", lambda: False)
    monkeypatch.setattr(backup_mod, "start_dropbox", lambda: starts.append(1) or True)
    backup, _, _ = archive(tmp_path)
    assert backup._check_cloud(time.time())[0] == Status.DEGRADED
    assert starts == [], "off unless the service asks for it: a test never starts Dropbox"

    backup.restart_dropbox = True
    status, note = backup._check_cloud(time.time())
    assert (status, starts) == (Status.OK, [1])
    assert "started it again" in note
    status, note = backup._check_cloud(time.time())  # it exited again at once
    assert (status, starts) == (Status.DEGRADED, [1])
    assert "Dropbox is not running" in note


def test_dropbox_that_cannot_be_started_is_still_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gorgona.obs.health import Status
    from gorgona.storage import backup as backup_mod

    monkeypatch.setattr(backup_mod, "dropbox_running", lambda: False)
    monkeypatch.setattr(backup_mod, "start_dropbox", lambda: False)
    backup, _, _ = archive(tmp_path)
    backup.restart_dropbox = True
    status, note = backup._check_cloud(time.time())
    assert status == Status.DEGRADED and "Dropbox is not running" in note


@pytest.mark.parametrize(("ages", "states", "status", "words"), [
    ((60.0,), None, "ok", "not verified yet"),  # too fresh to judge
    ((1800.0, 1900.0), ["synced", "synced"], "ok", "confirmed in the Dropbox cloud (2)"),
    ((1800.0,), ["uploading"], "ok", "Dropbox is uploading"),
    ((1800.0,), ["local"], "ok", "Dropbox is uploading"),  # behind, not yet stuck
    ((3 * 3600.0,), ["local"], "degraded", "not uploaded files archived 3 h ago"),
    ((1800.0,), ["unknown"], "ok", "cannot be verified here"),
])
def test_what_the_cloud_check_concludes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ages: tuple[float, ...],
    states: list[str] | None, status: str, words: str,
) -> None:
    from gorgona.obs.health import Status
    from gorgona.storage import backup as backup_mod

    monkeypatch.setattr(backup_mod, "dropbox_running", lambda: True)
    answers = iter(states or [])
    monkeypatch.setattr(backup_mod, "cloud_state", lambda path: next(answers))
    backup, _, _ = archive(tmp_path)
    _aged(backup, tmp_path, *ages)
    got_status, note = backup._check_cloud(time.time())
    assert got_status == Status(status)
    assert words in note


def test_the_cloud_is_looked_at_only_every_few_minutes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gorgona.storage import backup as backup_mod

    looks: list[int] = []
    monkeypatch.setattr(backup_mod, "dropbox_running", lambda: looks.append(1) or True)
    backup, _, _ = archive(tmp_path)
    backup._cloud()
    backup._cloud()
    assert len(looks) == 1


def test_only_the_newest_due_files_are_checked(tmp_path: Path,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    from gorgona.storage import backup as backup_mod

    checked: list[Path] = []
    monkeypatch.setattr(backup_mod, "dropbox_running", lambda: True)
    monkeypatch.setattr(backup_mod, "cloud_state",
                        lambda path: checked.append(path) or "synced")
    backup, _, _ = archive(tmp_path)
    files = _aged(backup, tmp_path, *[4000.0 - i for i in range(8)], 10.0)
    backup._check_cloud(time.time())
    assert checked == files[3:8], "five, the newest old enough; the fresh one waits"


def test_copied_files_are_remembered_for_the_check(tmp_path: Path) -> None:
    backup, source, destination = archive(tmp_path)
    (source / "event.json").write_text('{"status":"closed"}')
    (source / "clip.mp4").write_bytes(b"video")
    backup.run_once()
    assert {p.name for _, p in backup._copied} == {"event.json", "clip.mp4"}
    backup.run_once()  # nothing new to copy
    assert len(backup._copied) == 2


def test_a_file_outside_any_cloud_folder_is_local(tmp_path: Path) -> None:
    """The real Cloud Files call: the test folder is no Dropbox, so the file is not taken over."""
    import sys

    from gorgona.storage.backup import cloud_state

    path = tmp_path / "plain.jpg"
    path.write_bytes(b"x")
    expected = "local" if sys.platform == "win32" else "unknown"
    assert cloud_state(path) in (expected, "unknown")
    assert cloud_state(tmp_path / "missing.jpg") == "unknown"


def test_the_cloud_is_not_asked_about_on_other_systems(tmp_path: Path,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    from gorgona.storage import backup as backup_mod

    monkeypatch.setattr(backup_mod.sys, "platform", "linux")
    assert backup_mod.cloud_state(tmp_path) == "unknown"
    assert backup_mod.dropbox_running() is None


class _Journal:
    def __init__(self) -> None:
        self.entries: list[tuple[str, dict[str, object]]] = []

    def journal(self, kind: str, payload: dict[str, object]) -> None:
        self.entries.append((kind, payload))


def _offload_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str,
                   age_h: float, copy_bytes: bytes = b"video") -> tuple[EventBackup, Path, Path,
                                                                        list[Path], _Journal]:
    import os

    from gorgona.storage import backup as backup_mod

    backup, source, destination = archive(tmp_path)
    backup.keep_local_s = 72 * 3600
    journal = _Journal()
    backup.store = journal  # type: ignore[assignment]
    unpinned: list[Path] = []
    monkeypatch.setattr(backup_mod, "cloud_state", lambda path: state)
    monkeypatch.setattr(backup_mod, "make_online_only",
                        lambda path: unpinned.append(path) or True)
    (source / "ev1").mkdir()
    original = source / "ev1" / "clip.mp4"
    original.write_bytes(b"video")
    (source / "ev1" / "event.json").write_text('{"status":"closed"}')
    old = time.time() - age_h * 3600
    os.utime(original, (old, old))
    (destination / "ev1").mkdir(parents=True)
    (destination / "ev1" / "clip.mp4").write_bytes(copy_bytes)
    (destination / "ev1" / "event.json").write_text('{"status":"closed"}')
    return backup, original, destination / "ev1" / "clip.mp4", unpinned, journal


def test_old_media_confirmed_in_dropbox_leave_the_pc(tmp_path: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    backup, original, copy, unpinned, journal = _offload_setup(tmp_path, monkeypatch,
                                                               "synced", 73)
    backup._offload(time.time())
    assert not original.exists(), "older than 72 h and confirmed in the cloud"
    assert copy.exists() and unpinned == [copy], "the Dropbox copy stays, online-only"
    assert (original.parent / "event.json").exists(), "only media leave"
    assert journal.entries and journal.entries[0][0] == "evidence_offloaded"
    assert journal.entries[0][1]["files"] == 1


@pytest.mark.parametrize(("state", "age_h", "copy_bytes", "why"), [
    ("uploading", 73, b"video", "not confirmed in the cloud yet"),
    ("local", 500, b"video", "Dropbox has not taken it over"),
    ("unknown", 73, b"video", "the state cannot be read"),
    ("synced", 71, b"video", "younger than 72 h"),
    ("synced", 73, b"vid", "the copy is not the same size"),
])
def test_media_stay_on_the_pc_unless_everything_is_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, age_h: float,
    copy_bytes: bytes, why: str,
) -> None:
    backup, original, copy, _, journal = _offload_setup(tmp_path, monkeypatch, state, age_h,
                                                        copy_bytes)
    backup._offload(time.time())
    assert original.exists(), why
    assert copy.exists() and journal.entries == []


def test_changed_source_survives_dropbox_offload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    backup, original, copy, _, _ = _offload_setup(tmp_path, monkeypatch, "synced", 73)
    stamp = original.stat().st_mtime_ns

    def unpin(_path: Path) -> bool:
        original.write_bytes(b"other")
        os.utime(original, ns=(stamp, stamp))
        return True

    monkeypatch.setattr("gorgona.storage.backup.make_online_only", unpin)
    backup._offload(time.time())
    assert original.read_bytes() == b"other"
    assert copy.read_bytes() == b"video"
    assert not backup.can_remove(original)


def test_offloading_is_off_unless_configured(tmp_path: Path,
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    backup, original, _, unpinned, _ = _offload_setup(tmp_path, monkeypatch, "synced", 500)
    backup.keep_local_s = None
    monkeypatch.setattr(time, "monotonic", lambda: 1e9)
    backup.run_once()
    assert original.exists() and unpinned == []


def test_offload_does_not_trust_equal_size(tmp_path, monkeypatch):
    backup, original, copy, _, _ = _offload_setup(tmp_path, monkeypatch, "synced", 73, b"other")
    backup._offload(time.time())
    assert original.read_bytes() == b"video"
    assert not backup.can_remove(original)
    import os
    os.utime(copy, ns=(original.stat().st_atime_ns, original.stat().st_mtime_ns))
    assert backup._copy(original, copy)
    assert backup.can_remove(original)
