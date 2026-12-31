"""Tests for the storage layer: EventStore, DataPaths and RetentionManager.

Everything runs against ``tmp_path`` (via the ``data_paths`` / ``store`` fixtures); the real
``data/`` tree is never touched. RetentionManager is driven synchronously through ``run_once()``
so no background thread or sleep is involved.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from gorgona.config.schema import RetentionConfig, StorageConfig
from gorgona.core.clock import wall_ms
from gorgona.core.types import BBox, Event, EventType, Severity
from gorgona.storage.db import VALID_SEVERITIES, VALID_TYPES, EventStore
from gorgona.storage.paths import DataPaths
from gorgona.storage.retention import RetentionManager

DAY_MS = 86_400_000


# --------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------
def make_event(
    *,
    camera_id: str = "cam1",
    camera_name: str = "Cam One",
    type: EventType = EventType.PERSON_DETECTED,
    severity: Severity = Severity.INFO,
    started_wall_ms: int | None = None,
    confidence: float = 0.9,
    event_id: str | None = None,
    bbox: BBox | None = None,
    metadata: dict[str, Any] | None = None,
    **kwargs: Any,
) -> Event:
    """Build an :class:`Event` with sensible defaults for storage tests."""
    ev = Event(
        camera_id=camera_id,
        camera_name=camera_name,
        type=type,
        severity=severity,
        started_wall_ms=wall_ms() if started_wall_ms is None else started_wall_ms,
        confidence=confidence,
        bbox=bbox,
        metadata=metadata if metadata is not None else {},
        **kwargs,
    )
    if event_id is not None:
        ev.event_id = event_id
    return ev


def insert(store: EventStore, ev: Event) -> Event:
    store.insert(ev, created_wall_ms=ev.started_wall_ms)
    return ev


def write_evidence(paths: DataPaths, event_id: str, ts: int, size: int = 4096) -> tuple[Path, Path]:
    """Create a date-partitioned evidence dir with one file inside; return (dir, file)."""
    d = paths.event_dir(event_id, ts)
    f = d / "snapshot.jpg"
    f.write_bytes(b"x" * size)
    return d, f


def storage_cfg(data_paths: DataPaths, **kwargs: Any) -> StorageConfig:
    """StorageConfig that keeps quota/free-space checks inert unless overridden."""
    opts: dict[str, Any] = {
        "data_dir": str(data_paths.data_dir),
        "max_disk_gb": 100.0,
        "min_free_gb": 1e-6,
        "retention": RetentionConfig(info_days=0, warning_days=0, high_days=0, critical_days=0),
    }
    opts.update(kwargs)
    return StorageConfig(**opts)


class Recorder:
    """Callback spy for the on_low / on_ok hooks."""

    def __init__(self) -> None:
        self.low: list[float] = []
        self.ok: int = 0

    def on_low(self, free_gb: float) -> None:
        self.low.append(free_gb)

    def on_ok(self) -> None:
        self.ok += 1


# --------------------------------------------------------------------------------------
# EventStore: insert / get
# --------------------------------------------------------------------------------------
def test_insert_then_get_roundtrips_all_fields(store: EventStore) -> None:
    ev = make_event(
        event_id="abcdef0123456789",
        severity=Severity.HIGH,
        type=EventType.VEHICLE_DETECTED,
        confidence=0.75,
        bbox=BBox(x1=1.0, y1=2.0, x2=30.0, y2=40.0),
        metadata={"zone": "gate", "n": 3},
        object_class="car",
        track_id=7,
        zone="driveway",
    )
    insert(store, ev)

    row = store.get("abcdef0123456789")
    assert row is not None
    assert row["camera_id"] == "cam1"
    assert row["camera_name"] == "Cam One"
    assert row["type"] == "vehicle_detected"
    assert row["severity"] == "high"
    assert row["status"] == "active"
    assert row["confidence"] == pytest.approx(0.75)
    assert row["object_class"] == "car"
    assert row["track_id"] == 7
    assert row["zone"] == "driveway"


def test_get_decodes_bbox_and_metadata_json(store: EventStore) -> None:
    ev = insert(store, make_event(bbox=BBox(x1=1.5, y1=2.5, x2=3.5, y2=4.5),
                                  metadata={"k": "v", "count": 2}))
    row = store.get(ev.event_id)
    assert row is not None
    assert row["bbox"] == [1.5, 2.5, 3.5, 4.5]
    assert row["metadata"] == {"k": "v", "count": 2}


def test_get_keeps_null_bbox_as_none(store: EventStore) -> None:
    ev = insert(store, make_event(bbox=None))
    row = store.get(ev.event_id)
    assert row is not None
    assert row["bbox"] is None


def test_get_unknown_event_returns_none(store: EventStore) -> None:
    assert store.get("does-not-exist") is None


def test_insert_same_id_cannot_rebind_alerts(store: EventStore) -> None:
    insert(store, make_event(event_id="dup", confidence=0.1))
    with pytest.raises(ValueError, match="identity"):
        insert(store, make_event(event_id="dup", confidence=0.8, camera_id="cam2"))

    assert store.total_count() == 1
    row = store.get("dup")
    assert row is not None
    assert row["confidence"] == pytest.approx(0.1)
    assert row["camera_id"] == "cam1"


# --------------------------------------------------------------------------------------
# EventStore: list filters
# --------------------------------------------------------------------------------------
def test_list_returns_all_by_default(store: EventStore) -> None:
    for i in range(3):
        insert(store, make_event(started_wall_ms=wall_ms() + i))
    assert len(store.list()) == 3


def test_list_filters_by_camera(store: EventStore) -> None:
    insert(store, make_event(camera_id="cam1", event_id="a"))
    insert(store, make_event(camera_id="cam2", event_id="b"))

    rows = store.list(camera_id="cam2")
    assert [r["event_id"] for r in rows] == ["b"]


def test_list_filters_by_type(store: EventStore) -> None:
    insert(store, make_event(type=EventType.PERSON_DETECTED, event_id="p"))
    insert(store, make_event(type=EventType.MOTION_STARTED, event_id="m"))

    rows = store.list(type=EventType.MOTION_STARTED.value)
    assert [r["event_id"] for r in rows] == ["m"]


def test_list_filters_by_severity(store: EventStore) -> None:
    insert(store, make_event(severity=Severity.INFO, event_id="i"))
    insert(store, make_event(severity=Severity.CRITICAL, event_id="c"))

    rows = store.list(severity=Severity.CRITICAL.value)
    assert [r["event_id"] for r in rows] == ["c"]


def test_list_filters_by_min_confidence(store: EventStore) -> None:
    insert(store, make_event(confidence=0.2, event_id="low"))
    insert(store, make_event(confidence=0.5, event_id="mid"))
    insert(store, make_event(confidence=0.9, event_id="high"))

    ids = {r["event_id"] for r in store.list(min_confidence=0.5)}
    assert ids == {"mid", "high"}


def test_list_combines_filters(store: EventStore) -> None:
    for cam, sev, conf, eid in [
        ("cam1", Severity.HIGH, 0.9, "a"),
        ("cam1", Severity.INFO, 0.9, "b"),
        ("cam2", Severity.HIGH, 0.9, "c"),
        ("cam1", Severity.HIGH, 0.1, "d"),
    ]:
        insert(store, make_event(camera_id=cam, severity=sev, confidence=conf, event_id=eid))

    rows = store.list(camera_id="cam1", severity="high", min_confidence=0.5)
    assert [r["event_id"] for r in rows] == ["a"]


def test_list_filters_by_day(store: EventStore) -> None:
    now = wall_ms()
    old = now - 3 * DAY_MS
    insert(store, make_event(started_wall_ms=now, event_id="today"))
    insert(store, make_event(started_wall_ms=old, event_id="old"))

    today = time.strftime("%Y-%m-%d", time.localtime(now / 1000.0))
    rows = store.list(day=today)
    assert [r["event_id"] for r in rows] == ["today"]


def test_list_orders_newest_first(store: EventStore) -> None:
    base = wall_ms()
    insert(store, make_event(started_wall_ms=base - 2000, event_id="oldest"))
    insert(store, make_event(started_wall_ms=base, event_id="newest"))
    insert(store, make_event(started_wall_ms=base - 1000, event_id="middle"))

    assert [r["event_id"] for r in store.list()] == ["newest", "middle", "oldest"]


def test_list_limit_and_offset_page_through_newest_first(store: EventStore) -> None:
    base = wall_ms()
    for i, name in enumerate(["e0", "e1", "e2", "e3"]):
        insert(store, make_event(started_wall_ms=base + i, event_id=name))

    assert [r["event_id"] for r in store.list(limit=2)] == ["e3", "e2"]
    assert [r["event_id"] for r in store.list(limit=2, offset=2)] == ["e1", "e0"]


def test_list_empty_store_returns_empty_list(store: EventStore) -> None:
    assert store.list() == []


# --------------------------------------------------------------------------------------
# EventStore: update_paths
# --------------------------------------------------------------------------------------
def test_update_paths_sets_clip_after_status_and_ended(store: EventStore) -> None:
    ev = insert(store, make_event(event_id="upd"))
    ended = ev.started_wall_ms + 5_000

    store.update_paths("upd", clip=r"C:\clips\a.mp4", after=r"C:\clips\a_after.jpg",
                       ended_wall_ms=ended, status="closed")

    row = store.get("upd")
    assert row is not None
    assert row["clip_path"] == r"C:\clips\a.mp4"
    assert row["after_path"] == r"C:\clips\a_after.jpg"
    assert row["ended_wall_ms"] == ended
    assert row["status"] == "closed"


def test_update_paths_sets_snapshot_and_before(store: EventStore) -> None:
    insert(store, make_event(event_id="snap"))
    store.update_paths("snap", snapshot="s.jpg", before="b.jpg")

    row = store.get("snap")
    assert row is not None
    assert row["snapshot_path"] == "s.jpg"
    assert row["before_path"] == "b.jpg"


def test_update_paths_leaves_untouched_columns_alone(store: EventStore) -> None:
    insert(store, make_event(event_id="partial", snapshot_path="original.jpg"))
    store.update_paths("partial", clip="clip.mp4")

    row = store.get("partial")
    assert row is not None
    assert row["snapshot_path"] == "original.jpg"
    assert row["clip_path"] == "clip.mp4"
    assert row["status"] == "active"
    assert row["ended_wall_ms"] is None


def test_update_paths_with_no_fields_is_a_noop(store: EventStore) -> None:
    insert(store, make_event(event_id="noop", snapshot_path="keep.jpg"))
    store.update_paths("noop")

    row = store.get("noop")
    assert row is not None
    assert row["snapshot_path"] == "keep.jpg"


def test_update_paths_on_unknown_id_changes_nothing(store: EventStore) -> None:
    insert(store, make_event(event_id="real"))
    store.update_paths("ghost", status="closed")

    row = store.get("real")
    assert row is not None
    assert row["status"] == "active"
    assert store.total_count() == 1


# --------------------------------------------------------------------------------------
# EventStore: counts_today / total_count
# --------------------------------------------------------------------------------------
def test_counts_today_groups_by_type(store: EventStore) -> None:
    now = wall_ms()
    insert(store, make_event(started_wall_ms=now, type=EventType.PERSON_DETECTED, event_id="a"))
    insert(store, make_event(started_wall_ms=now, type=EventType.PERSON_DETECTED, event_id="b"))
    insert(store, make_event(started_wall_ms=now, type=EventType.MOTION_STARTED, event_id="c"))

    assert store.counts_today() == {"person_detected": 2, "motion_started": 1}


def test_counts_today_ignores_older_events(store: EventStore) -> None:
    insert(store, make_event(started_wall_ms=wall_ms() - 3 * DAY_MS, event_id="old"))
    assert store.counts_today() == {}


def test_counts_today_filters_by_camera(store: EventStore) -> None:
    now = wall_ms()
    insert(store, make_event(started_wall_ms=now, camera_id="cam1", event_id="a"))
    insert(store, make_event(started_wall_ms=now, camera_id="cam2", event_id="b"))
    insert(store, make_event(started_wall_ms=now, camera_id="cam2", event_id="c"))

    assert store.counts_today(camera_id="cam2") == {"person_detected": 2}


def test_counts_today_empty_store(store: EventStore) -> None:
    assert store.counts_today() == {}


def test_total_count_tracks_inserts_and_deletes(store: EventStore) -> None:
    assert store.total_count() == 0
    base = wall_ms()
    for i in range(4):
        insert(store, make_event(started_wall_ms=base + i, event_id=f"e{i}"))
    assert store.total_count() == 4

    store.delete_older_than(base + 2, ["info"])
    assert store.total_count() == 2


# --------------------------------------------------------------------------------------
# EventStore: delete_older_than
# --------------------------------------------------------------------------------------
def test_delete_older_than_returns_deleted_rows_and_removes_them(store: EventStore) -> None:
    base = wall_ms()
    insert(store, make_event(started_wall_ms=base - 10_000, event_id="old"))
    insert(store, make_event(started_wall_ms=base, event_id="new"))

    deleted = store.delete_older_than(base - 5_000, ["info"])

    assert [r["event_id"] for r in deleted] == ["old"]
    assert store.get("old") is None
    assert store.get("new") is not None


def test_delete_older_than_only_touches_listed_severities(store: EventStore) -> None:
    base = wall_ms()
    insert(store, make_event(started_wall_ms=base - 10_000, severity=Severity.INFO, event_id="i"))
    insert(store, make_event(started_wall_ms=base - 10_000, severity=Severity.HIGH, event_id="h"))

    deleted = store.delete_older_than(base, ["info"])

    assert [r["event_id"] for r in deleted] == ["i"]
    assert store.get("h") is not None


def test_delete_older_than_accepts_multiple_severities(store: EventStore) -> None:
    base = wall_ms()
    insert(store, make_event(started_wall_ms=base - 1, severity=Severity.INFO, event_id="i"))
    insert(store, make_event(started_wall_ms=base - 1, severity=Severity.WARNING, event_id="w"))
    insert(store, make_event(started_wall_ms=base - 1, severity=Severity.CRITICAL, event_id="c"))

    deleted = store.delete_older_than(base, ["info", "warning"])

    assert {r["event_id"] for r in deleted} == {"i", "w"}
    assert store.total_count() == 1


def test_delete_older_than_returns_empty_when_nothing_matches(store: EventStore) -> None:
    insert(store, make_event(started_wall_ms=wall_ms(), event_id="keep"))
    assert store.delete_older_than(wall_ms() - DAY_MS, ["info"]) == []
    assert store.total_count() == 1


def test_deleted_rows_carry_evidence_paths_for_cleanup(store: EventStore) -> None:
    base = wall_ms()
    insert(store, make_event(started_wall_ms=base - 10_000, event_id="ev",
                             snapshot_path=r"C:\evidence\ev\snapshot.jpg"))

    deleted = store.delete_older_than(base, ["info"])
    assert deleted[0]["snapshot_path"] == r"C:\evidence\ev\snapshot.jpg"


def test_valid_enum_sets_exposed_for_api_validation() -> None:
    assert "person_detected" in VALID_TYPES
    assert {"info", "warning", "high", "critical"} == VALID_SEVERITIES


# --------------------------------------------------------------------------------------
# DataPaths
# --------------------------------------------------------------------------------------
def test_create_makes_all_directories(tmp_path: Path) -> None:
    p = DataPaths.create(tmp_path, "data")

    assert p.data_dir.is_dir()
    assert p.events_dir.is_dir()
    assert p.logs_dir.is_dir()
    assert p.tmp_dir.is_dir()


def test_create_places_subdirs_under_data_dir(tmp_path: Path) -> None:
    p = DataPaths.create(tmp_path, "data")

    assert p.data_dir == tmp_path / "data"
    assert p.events_dir.parent == p.data_dir
    assert p.logs_dir.parent == p.data_dir
    assert p.tmp_dir.parent == p.data_dir
    assert p.db_path == p.data_dir / "gorgona.db"


def test_create_is_idempotent(tmp_path: Path) -> None:
    first = DataPaths.create(tmp_path, "data")
    (first.events_dir / "marker.txt").write_text("keep")

    second = DataPaths.create(tmp_path, "data")

    assert second.data_dir == first.data_dir
    assert (second.events_dir / "marker.txt").read_text() == "keep"


def test_create_honours_absolute_data_dir(tmp_path: Path) -> None:
    absolute = tmp_path / "elsewhere" / "store"
    p = DataPaths.create(tmp_path / "root", str(absolute))

    assert p.data_dir == absolute
    assert p.events_dir.is_dir()


def test_event_dir_is_created_under_events_dir(data_paths: DataPaths) -> None:
    d = data_paths.event_dir("abcdef0123456789", wall_ms())

    assert d.is_dir()
    assert data_paths.events_dir.resolve() in d.resolve().parents


def test_event_dir_is_date_partitioned(data_paths: DataPaths) -> None:
    ts = wall_ms()
    expected_day = time.strftime("%Y-%m-%d", time.localtime(ts / 1000.0))

    d = data_paths.event_dir("abcdef0123456789", ts)

    assert d.parent.name == expected_day
    assert d.parent.parent == data_paths.events_dir


def test_event_dir_uses_day_of_the_given_timestamp(data_paths: DataPaths) -> None:
    ts = wall_ms() - 3 * DAY_MS
    expected_day = time.strftime("%Y-%m-%d", time.localtime(ts / 1000.0))

    d = data_paths.event_dir("deadbeefcafe0000", ts)

    assert d.parent.name == expected_day


def test_event_dir_name_uses_full_id(data_paths: DataPaths) -> None:
    d = data_paths.event_dir("0123456789abcdef", wall_ms())
    assert d.name == "event_0123456789abcdef"


def test_event_dir_is_idempotent(data_paths: DataPaths) -> None:
    ts = wall_ms()
    first = data_paths.event_dir("aaaabbbbcccc1111", ts)
    (first / "snapshot.jpg").write_bytes(b"x")

    second = data_paths.event_dir("aaaabbbbcccc1111", ts)

    assert second == first
    assert (second / "snapshot.jpg").exists()


# --------------------------------------------------------------------------------------
# RetentionManager — age expiry
# --------------------------------------------------------------------------------------
def test_run_once_expires_old_info_event_and_deletes_evidence(
    data_paths: DataPaths, store: EventStore
) -> None:
    old_ts = wall_ms() - 3 * DAY_MS
    ev_dir, snap = write_evidence(data_paths, "oldinfoevent01", old_ts)
    insert(store, make_event(status="closed", event_id="oldinfoevent01", severity=Severity.INFO,
                             started_wall_ms=old_ts, snapshot_path=str(snap)))

    cfg = storage_cfg(data_paths, retention=RetentionConfig(info_days=1))
    RetentionManager(cfg, data_paths, store).run_once()

    assert store.get("oldinfoevent01") is None
    assert not ev_dir.exists()


def test_run_once_keeps_events_inside_the_retention_window(
    data_paths: DataPaths, store: EventStore
) -> None:
    recent = wall_ms() - 3600_000  # one hour old
    ev_dir, snap = write_evidence(data_paths, "recentevent001", recent)
    insert(store, make_event(status="closed", event_id="recentevent001", severity=Severity.INFO,
                             started_wall_ms=recent, snapshot_path=str(snap)))

    cfg = storage_cfg(data_paths, retention=RetentionConfig(info_days=2))
    RetentionManager(cfg, data_paths, store).run_once()

    assert store.get("recentevent001") is not None
    assert ev_dir.exists()


def test_run_once_skips_severities_configured_with_zero_days(
    data_paths: DataPaths, store: EventStore
) -> None:
    old_ts = wall_ms() - 400 * DAY_MS
    ev_dir, snap = write_evidence(data_paths, "keepforever01", old_ts)
    insert(store, make_event(status="closed", event_id="keepforever01", severity=Severity.CRITICAL,
                             started_wall_ms=old_ts, snapshot_path=str(snap)))

    cfg = storage_cfg(data_paths, retention=RetentionConfig(critical_days=0))
    RetentionManager(cfg, data_paths, store).run_once()

    assert store.get("keepforever01") is not None
    assert ev_dir.exists()


def test_run_once_applies_per_severity_windows_independently(
    data_paths: DataPaths, store: EventStore
) -> None:
    ts = wall_ms() - 5 * DAY_MS
    insert(store, make_event(status="closed", event_id="i5", severity=Severity.INFO,
                             started_wall_ms=ts))
    insert(store, make_event(status="closed", event_id="w5", severity=Severity.WARNING,
                             started_wall_ms=ts))

    cfg = storage_cfg(data_paths, retention=RetentionConfig(info_days=2, warning_days=30))
    RetentionManager(cfg, data_paths, store).run_once()

    assert store.get("i5") is None
    assert store.get("w5") is not None


def test_expiry_uses_before_path_when_no_snapshot(
    data_paths: DataPaths, store: EventStore
) -> None:
    old_ts = wall_ms() - 10 * DAY_MS
    ev_dir, snap = write_evidence(data_paths, "beforeonly0001", old_ts)
    insert(store, make_event(status="closed", event_id="beforeonly0001", severity=Severity.INFO,
                             started_wall_ms=old_ts, before_path=str(snap)))

    cfg = storage_cfg(data_paths, retention=RetentionConfig(info_days=1))
    RetentionManager(cfg, data_paths, store).run_once()

    assert not ev_dir.exists()


def test_expiry_never_deletes_directories_outside_events_dir(
    tmp_path: Path, data_paths: DataPaths, store: EventStore
) -> None:
    outside = tmp_path / "not_evidence"
    outside.mkdir()
    stray = outside / "snapshot.jpg"
    stray.write_bytes(b"x" * 32)

    old_ts = wall_ms() - 10 * DAY_MS
    insert(store, make_event(status="closed", event_id="strayevent0001", severity=Severity.INFO,
                             started_wall_ms=old_ts, snapshot_path=str(stray)))

    cfg = storage_cfg(data_paths, retention=RetentionConfig(info_days=1))
    RetentionManager(cfg, data_paths, store).run_once()

    assert store.get("strayevent0001") is None
    assert stray.exists(), "retention must not delete paths outside the events dir"


def test_expiry_tolerates_event_without_any_evidence_paths(
    data_paths: DataPaths, store: EventStore
) -> None:
    insert(store, make_event(status="closed", event_id="nopaths000001", severity=Severity.INFO,
                             started_wall_ms=wall_ms() - 10 * DAY_MS))

    cfg = storage_cfg(data_paths, retention=RetentionConfig(info_days=1))
    RetentionManager(cfg, data_paths, store).run_once()

    assert store.get("nopaths000001") is None


def test_run_once_on_empty_store_is_harmless(data_paths: DataPaths, store: EventStore) -> None:
    RetentionManager(storage_cfg(data_paths), data_paths, store).run_once()
    assert store.total_count() == 0


# --------------------------------------------------------------------------------------
# RetentionManager — quota
# --------------------------------------------------------------------------------------
def test_quota_enforcement_removes_oldest_low_severity_evidence(
    data_paths: DataPaths, store: EventStore
) -> None:
    ts = wall_ms() - 3600_000
    ev_dir, snap = write_evidence(data_paths, "bigevent00001", ts, size=64 * 1024)
    insert(store, make_event(status="closed", event_id="bigevent00001", severity=Severity.INFO,
                             started_wall_ms=ts, snapshot_path=str(snap)))

    # max_disk_gb must be > 0; this is ~1 byte, so the events dir is always over quota.
    cfg = storage_cfg(data_paths, max_disk_gb=1e-9)
    RetentionManager(cfg, data_paths, store).run_once()

    assert not ev_dir.exists()
    assert store.get("bigevent00001") is None


def test_quota_under_limit_leaves_everything_in_place(
    data_paths: DataPaths, store: EventStore
) -> None:
    ts = wall_ms() - 3600_000
    ev_dir, snap = write_evidence(data_paths, "smallevent001", ts)
    insert(store, make_event(event_id="smallevent001", severity=Severity.INFO,
                             started_wall_ms=ts, snapshot_path=str(snap)))

    RetentionManager(storage_cfg(data_paths), data_paths, store).run_once()

    assert ev_dir.exists()
    assert store.get("smallevent001") is not None


# --------------------------------------------------------------------------------------
# RetentionManager — free space callbacks
# --------------------------------------------------------------------------------------
def test_on_low_fires_when_min_free_gb_is_absurdly_high(
    data_paths: DataPaths, store: EventStore
) -> None:
    rec = Recorder()
    cfg = storage_cfg(data_paths, min_free_gb=1e9)

    RetentionManager(cfg, data_paths, store, on_low=rec.on_low, on_ok=rec.on_ok).run_once()

    assert len(rec.low) == 1
    assert rec.low[0] >= 0.0
    assert rec.ok == 0


def test_on_low_does_not_fire_when_min_free_gb_is_tiny(
    data_paths: DataPaths, store: EventStore
) -> None:
    rec = Recorder()
    cfg = storage_cfg(data_paths, min_free_gb=1e-6)

    RetentionManager(cfg, data_paths, store, on_low=rec.on_low, on_ok=rec.on_ok).run_once()

    assert rec.low == []
    assert rec.ok == 1


def test_free_space_callbacks_are_optional(data_paths: DataPaths, store: EventStore) -> None:
    # No on_low / on_ok supplied: run_once must still complete for both outcomes.
    RetentionManager(storage_cfg(data_paths, min_free_gb=1e9), data_paths, store).run_once()
    RetentionManager(storage_cfg(data_paths, min_free_gb=1e-6), data_paths, store).run_once()


def test_run_once_is_repeatable(data_paths: DataPaths, store: EventStore) -> None:
    rec = Recorder()
    old_ts = wall_ms() - 10 * DAY_MS
    ev_dir, snap = write_evidence(data_paths, "repeatevent01", old_ts)
    insert(store, make_event(status="closed", event_id="repeatevent01", severity=Severity.INFO,
                             started_wall_ms=old_ts, snapshot_path=str(snap)))

    cfg = storage_cfg(data_paths, retention=RetentionConfig(info_days=1))
    mgr = RetentionManager(cfg, data_paths, store, on_low=rec.on_low, on_ok=rec.on_ok)
    mgr.run_once()
    mgr.run_once()

    assert store.total_count() == 0
    assert not ev_dir.exists()
    assert rec.ok == 2
    assert rec.low == []


def test_retention_manager_does_not_start_a_thread_for_run_once(
    data_paths: DataPaths, store: EventStore
) -> None:
    mgr = RetentionManager(storage_cfg(data_paths), data_paths, store)
    mgr.run_once()
    assert mgr._thread is None


# ---------------------------------------------------------------------------------------
# Events a restart interrupted
# ---------------------------------------------------------------------------------------
def test_events_a_restart_interrupted_are_closed(store: EventStore) -> None:
    """A clip takes ten seconds; an event still 'active' an hour later never got one."""
    from gorgona.core.clock import wall_ms

    now = wall_ms()
    old = Event(camera_id="driveway", camera_name="Driveway", type=EventType.PERSON_DETECTED,
                severity=Severity.HIGH, started_wall_ms=now - 3_600_000)
    fresh = Event(camera_id="driveway", camera_name="Driveway", type=EventType.PERSON_DETECTED,
                  severity=Severity.HIGH, started_wall_ms=now)
    store.insert(old, created_wall_ms=old.started_wall_ms)
    store.insert(fresh, created_wall_ms=fresh.started_wall_ms)

    closed = store.close_interrupted(now - 300_000)

    assert closed == 1
    assert store.get(old.event_id)["status"] == "closed"
    assert store.get(fresh.event_id)["status"] == "active", "a recording in progress is left alone"


# --------------------------------------------------------------------------------------
# search: what was written about an event, matched by words
# --------------------------------------------------------------------------------------
def test_search_text_gathers_everything_written_about_an_event() -> None:
    from gorgona.storage.db import search_text

    text = search_text("Driveway", "gate", "car", {
        "summary": "a white car, plate 93TGCY",
        "objects": [{"label": "car", "colour": "white", "plate": "93TGCY"},
                    {"label": "person", "upper": "red", "lower": "blue"}],
        "ai_summary": "A courier leaves a parcel.",
        "ai_details": {"people": ["a man in a cap"], "vehicles": ["white van"],
                       "notes": "rain"},
    })
    for word in ("driveway", "gate", "white car", "93tgcy", "red", "blue", "courier",
                 "man in a cap", "white van", "rain"):
        assert word in text
    assert text == text.lower()


def test_search_text_tolerates_odd_metadata() -> None:
    from gorgona.storage.db import search_text

    assert search_text("Cam", None, None, {"objects": ["junk", None], "ai_details": "x"}) == "cam"
    assert search_text(None, None, None, None) == ""


def test_search_finds_events_by_their_words(store: EventStore) -> None:
    car = insert(store, make_event(type=EventType.VEHICLE_DETECTED, object_class="car",
                                   metadata={"summary": "a white car, plate 93TGCY"}))
    insert(store, make_event(type=EventType.VEHICLE_DETECTED, object_class="car",
                             metadata={"summary": "a red car"}))
    found = store.search(terms=[("93tgcy",)])
    assert [e["event_id"] for e in found] == [car.event_id]
    assert "search_text" not in found[0], "the index is not part of the event"


def test_every_group_must_match_and_any_word_in_a_group_will_do(store: EventStore) -> None:
    grey = insert(store, make_event(metadata={"summary": "a grey car"}, object_class="car"))
    silver = insert(store, make_event(metadata={"summary": "a silver car"}, object_class="car"))
    insert(store, make_event(metadata={"summary": "a silver bicycle"}, object_class="bicycle"))
    found = store.search(terms=[("grey", "silver"), ("car",)])
    assert {e["event_id"] for e in found} == {grey.event_id, silver.event_id}


def test_search_words_are_not_wildcards(store: EventStore) -> None:
    """A typed % or _ must not match everything."""
    insert(store, make_event(metadata={"summary": "a white car"}))
    assert store.search(terms=[("%",)]) == []
    assert store.search(terms=[("_",)]) == []


def test_an_event_nothing_was_written_about_is_still_found_by_filters(store: EventStore) -> None:
    offline = insert(store, make_event(camera_id="drive", type=EventType.CAMERA_OFFLINE))
    assert store.search(terms=[("car",)]) == []
    assert [e["event_id"] for e in store.search(camera_id="drive")] == [offline.event_id]


def test_search_between_two_moments(store: EventStore) -> None:
    now = wall_ms()
    old = insert(store, make_event(started_wall_ms=now - 3 * DAY_MS))
    recent = insert(store, make_event(started_wall_ms=now - 1000))
    assert [e["event_id"] for e in store.search(since_ms=now - DAY_MS)] == [recent.event_id]
    assert [e["event_id"] for e in store.search(until_ms=now - DAY_MS)] == [old.event_id]


def test_search_combines_words_with_the_usual_filters(store: EventStore) -> None:
    wanted = insert(store, make_event(camera_id="a", type=EventType.VEHICLE_DETECTED,
                                      severity=Severity.WARNING, metadata={"summary": "red car"}))
    insert(store, make_event(camera_id="b", type=EventType.VEHICLE_DETECTED,
                             severity=Severity.WARNING, metadata={"summary": "red car"}))
    insert(store, make_event(camera_id="a", type=EventType.PERSON_DETECTED,
                             metadata={"summary": "a person in a red top"}))
    found = store.search(terms=[("red",)], camera_id="a", type="vehicle_detected",
                         severity="warning")
    assert [e["event_id"] for e in found] == [wanted.event_id]


def test_a_plate_read_after_the_event_is_searchable(store: EventStore) -> None:
    """The closer look adds the plate seconds later, through update_metadata."""
    ev = insert(store, make_event(object_class="car", metadata={"summary": "a white car"}))
    assert store.search(terms=[("93tgcy",)]) == []
    store.update_metadata(ev.event_id, {"summary": "a white car, plate 93TGCY"})
    assert [e["event_id"] for e in store.search(terms=[("93tgcy",)])] == [ev.event_id]


def test_a_database_from_before_search_is_upgraded_and_indexed(tmp_path: Path) -> None:
    """Existing installations keep their events, and those events become searchable."""
    import json
    import sqlite3

    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE events (
            event_id TEXT PRIMARY KEY, camera_id TEXT NOT NULL, camera_name TEXT NOT NULL,
            type TEXT NOT NULL, severity TEXT NOT NULL, status TEXT NOT NULL,
            started_wall_ms INTEGER NOT NULL, ended_wall_ms INTEGER,
            confidence REAL NOT NULL DEFAULT 0, object_class TEXT, track_id INTEGER, zone TEXT,
            bbox TEXT, snapshot_path TEXT, clip_path TEXT, before_path TEXT, after_path TEXT,
            metadata TEXT, created_wall_ms INTEGER NOT NULL);
    """)
    db.execute(
        "INSERT INTO events (event_id, camera_id, camera_name, type, severity, status, "
        "started_wall_ms, object_class, metadata, created_wall_ms) VALUES "
        "('e1', 'drive', 'Driveway', 'vehicle_detected', 'warning', 'closed', 1, 'car', ?, 1)",
        (json.dumps({"summary": "a white car, plate 93TGCY"}),),
    )
    db.execute(
        "INSERT INTO events (event_id, camera_id, camera_name, type, severity, status, "
        "started_wall_ms, metadata, created_wall_ms) VALUES "
        "('e2', 'drive', 'Driveway', 'camera_offline', 'critical', 'closed', 2, 'not json', 2)")
    db.commit()
    db.close()

    upgraded = EventStore(path)
    try:
        assert [e["event_id"] for e in upgraded.search(terms=[("93tgcy",)])] == ["e1"]
        assert upgraded.get("e2") is not None, "a row with broken metadata survives"
        # New rows keep working after the upgrade.
        insert(upgraded, make_event(metadata={"summary": "a red car"}))
        assert len(upgraded.search(terms=[("red",)])) == 1
    finally:
        upgraded.close()
    # Opening it again finds nothing more to do.
    again = EventStore(path)
    try:
        assert len(again.search(terms=[("car",)])) == 2
    finally:
        again.close()


# --------------------------------------------------------------------------------------
# places marked as false alarms
# --------------------------------------------------------------------------------------
def _rule(rule_id: str = "r1", camera_id: str = "cam1", **extra: Any) -> dict[str, Any]:
    return {"rule_id": rule_id, "camera_id": camera_id, "kind": "vehicle", "label": "car",
            "x1": 0.1, "y1": 0.2, "x2": 0.3, "y2": 0.4, "source_event_id": "ev1",
            "reason": None, "created_wall_ms": 1000, "expires_wall_ms": None, **extra}


def test_suppression_rules_are_kept_listed_and_removed(store: EventStore) -> None:
    store.add_suppression_rule(_rule("r1", "cam1", created_wall_ms=1))
    store.add_suppression_rule(_rule("r2", "cam2", created_wall_ms=2))
    assert [r["rule_id"] for r in store.list_suppression_rules()] == ["r2", "r1"]
    assert [r["rule_id"] for r in store.list_suppression_rules("cam1")] == ["r1"]
    removed = store.delete_suppression_rule("r1")
    assert removed is not None and removed["camera_id"] == "cam1"
    assert store.delete_suppression_rule("r1") is None
    assert [r["rule_id"] for r in store.list_suppression_rules()] == ["r2"]


def test_a_suppression_rule_keeps_only_known_columns(store: EventStore) -> None:
    store.add_suppression_rule(_rule(unexpected="ignored"))
    assert "unexpected" not in store.list_suppression_rules()[0]


def test_age_and_quota_protect_open_or_unconfirmed_files(data_paths, store) -> None:
    old = wall_ms() - 10 * DAY_MS
    cfg = storage_cfg(data_paths, max_disk_gb=1e-9, retention=RetentionConfig(info_days=1))
    for kind in ("active", "closed"):
        _, snap = write_evidence(data_paths, kind, old)
        insert(store, make_event(event_id=kind, started_wall_ms=old,
                                 status=kind, snapshot_path=str(snap)))
    RetentionManager(cfg, data_paths, store, can_remove=lambda path: False).run_once()
    assert store.total_count() == 2 and snap.is_file()
    RetentionManager(cfg, data_paths, store, can_remove=lambda path: True).run_once()
    assert store.total_count() == 1 and store.get("active")
    assert not snap.exists()


def test_locked_directory_retains_row_for_retry(data_paths, store, monkeypatch) -> None:
    import shutil

    def locked(*args, **kwargs):
        raise PermissionError("locked")

    ts = wall_ms()
    _, snap = write_evidence(data_paths, "locked", ts)
    insert(store, make_event(event_id="locked", status="closed", snapshot_path=str(snap)))
    cfg = storage_cfg(data_paths, max_disk_gb=1e-9)
    with monkeypatch.context() as m:
        m.setattr(shutil, "rmtree", locked)
        RetentionManager(cfg, data_paths, store).run_once()
    assert store.get("locked") and snap.exists()
    RetentionManager(cfg, data_paths, store).run_once()
    assert not store.get("locked") and not snap.exists()


def test_quota_crosses_page_before_deleting_critical(data_paths, store) -> None:
    ts = wall_ms()
    for i in range(500):
        insert(store, make_event(event_id=f"a{i}", status="closed", started_wall_ms=ts))
    for sev in (Severity.INFO, Severity.CRITICAL):
        _, snap = write_evidence(data_paths, sev.value, ts)
        insert(store, make_event(event_id=sev.value, status="closed", severity=sev,
                                 started_wall_ms=ts+1, snapshot_path=str(snap)))
    cfg = storage_cfg(data_paths, max_disk_gb=4096 / 1024**3)
    RetentionManager(cfg, data_paths, store).run_once()
    assert snap.exists() and store.get("critical")
    assert not store.get("info")
    assert store.get("a1"), "quota must not purge rows that consume no media space"


def test_restart_closes_fresh_recording_and_preserves_metadata(store, data_paths) -> None:
    previous = EventStore(data_paths.db_path)
    try:
        ev = insert(previous, make_event(metadata={"note": "original"}))
    finally:
        previous.close()
    current = insert(store, make_event())
    assert store.get(current.event_id)["status"] == "active"
    assert store.close_interrupted() == 1
    row = store.get(ev.event_id)
    assert row["status"] == "closed" and row["ended_wall_ms"] >= ev.started_wall_ms
    assert row["metadata"] == {"note": "original", "interrupted": True}
    assert store.close_interrupted() == 0
    assert store.get(current.event_id)["status"] == "active"


def test_delivery_never_claims_expired_work(store, monkeypatch) -> None:
    ev = insert(store, make_event())
    monkeypatch.setattr("gorgona.storage.delivery.wall_ms", lambda: 1000)
    store.delivery.decide(ev.event_id, ev.to_dict(), None, [("smtp", "lab")], ttl_ms=2)
    assert store.delivery.claim("smtp", now_ms=1002) is None
    assert store.delivery.stats()["failed"] == 1


def test_new_directories_never_share_short_ids(data_paths) -> None:
    ts = wall_ms()
    assert data_paths.event_dir("0123456789ab01", ts) != data_paths.event_dir("0123456789ab02", ts)
    with pytest.raises(ValueError):
        data_paths.event_dir("id/child", ts)


@pytest.mark.parametrize("collision", [True, False])
def test_legacy_retention_proves_exclusive_ownership(data_paths, store, collision) -> None:
    ts = wall_ms()
    prefix = "0123456789ab"
    folder = data_paths.event_dir(prefix, ts)
    path = folder / "snapshot.jpg"
    path.write_bytes(b"camera")
    insert(store, make_event(event_id=prefix+"01", status="closed", started_wall_ms=ts,
                             snapshot_path=str(path)))
    if collision:
        insert(store, make_event(event_id=prefix+"02", status="active", started_wall_ms=ts))
    else:
        (folder / "event.json").write_text('{"event_id":"other"}', encoding="utf-8")
    manager = RetentionManager(storage_cfg(data_paths, max_disk_gb=1e-9), data_paths, store)
    manager.run_once()
    assert path.exists() and store.get(prefix+"01")
    if not collision:
        (folder / "event.json").write_text('{"event_id":"0123456789ab01"}', encoding="utf-8")
        manager.run_once()
        assert not path.exists() and store.get(prefix+"01") is None
