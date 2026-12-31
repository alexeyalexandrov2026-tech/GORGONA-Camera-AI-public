"""The cloud feed: what the outbox keeps, what leaves the PC, and how the sender retries.

Nothing here touches the network: the sender is driven through ``run_once`` with a fake post.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from pathlib import Path
from typing import Any

import pytest

from gorgona.brain.records import CorrectionRecord, decision_id
from gorgona.cloud.config import CloudSyncConfig
from gorgona.cloud.sync import CloudSync, create_token, fingerprint, read_token
from gorgona.core.types import BBox, Event, EventType, Severity
from gorgona.obs.health import HEALTH
from gorgona.storage.db import EventStore

ENDPOINT = "https://feed.example.org"
PRIVATE = ("C:\\Users", "clip.mp4", "full.jpg", "ai_summary", "plate", "Cam One", "gate zone",
           "red", "A man in a red jacket")


def _event(**kw: Any) -> Event:
    fields: dict[str, Any] = {
        "camera_id": "cam1", "camera_name": "Cam One", "type": EventType.PERSON_DETECTED,
        "severity": Severity.WARNING, "started_wall_ms": 1_000, "confidence": 0.91,
        "object_class": "person", "zone": "gate zone", "bbox": BBox(1, 2, 30, 40),
        "metadata": {"summary": "A man in a red jacket", "ai_summary": "A man in a red jacket",
                     "plate": "ABC123",
                     "full_path": "C:\\Users\\Example\\data\\full.jpg",
                     "objects": [{"label": "person", "confidence": 0.91, "upper": "red",
                                  "box": [1, 2, 30, 40]},
                                 {"label": "licence plate", "confidence": 0.8, "text": "ABC123"},
                                 {"label": "car", "confidence": float("nan")}]}}
    fields.update(kw)
    return Event(**fields)


@pytest.fixture
def cloud_store(tmp_path: Path) -> EventStore:
    store = EventStore(tmp_path / "events.db", cloud_sync=True)
    yield store
    store.close()


def _pending(store: EventStore) -> list[dict[str, Any]]:
    return store.cloud_pending(100)


# -- the outbox ------------------------------------------------------------------------
def test_a_new_event_is_queued_with_nothing_private(cloud_store: EventStore) -> None:
    ev = _event()
    cloud_store.insert(ev, created_wall_ms=1_000)
    cloud_store.update_paths(ev.event_id, snapshot="C:\\Users\\Example\\snap.jpg",
                             clip="C:\\Users\\Example\\clip.mp4")
    [item] = _pending(cloud_store)
    assert item["event_id"] == ev.event_id and item["deleted"] is False
    payload = item["payload"]
    assert payload["camera_id"] == "cam1" and payload["type"] == "person_detected"
    assert payload["object_class"] == "person" and payload["status"] == "active"
    assert payload["has_snapshot"] is True and payload["has_clip"] is True
    # Only detector labels with a clean confidence; no colours, boxes, OCR or NaN.
    assert payload["objects"] == [{"label": "person", "confidence": 0.91},
                                  {"label": "car", "confidence": 0.0}]
    text = json.dumps(item)
    for secret in PRIVATE:
        assert secret not in text, secret


def test_later_changes_merge_into_one_newer_version(cloud_store: EventStore) -> None:
    ev = _event()
    cloud_store.insert(ev, created_wall_ms=1_000)
    first = _pending(cloud_store)[0]["revision"]
    cloud_store.update_metadata(ev.event_id, {"objects": [{"label": "dog", "confidence": 0.5}]})
    cloud_store.update_assessment(ev.event_id, "high", "high", {"objects": []})
    [item] = _pending(cloud_store)
    assert item["revision"] > first
    assert item["payload"]["threat_level"] == "high" and item["payload"]["severity"] == "high"


def test_an_acknowledged_old_version_does_not_drop_a_newer_one(cloud_store: EventStore) -> None:
    ev = _event()
    cloud_store.insert(ev, created_wall_ms=1_000)
    in_flight = _pending(cloud_store)
    cloud_store.update_metadata(ev.event_id, {"objects": []})  # enrichment during the upload
    removed = cloud_store.cloud_ack([{"event_id": i["event_id"], "revision": i["revision"]}
                                     for i in in_flight])
    assert removed == 0
    [item] = _pending(cloud_store)
    assert item["revision"] > in_flight[0]["revision"]
    assert cloud_store.cloud_ack([{"event_id": ev.event_id, "revision": item["revision"]}]) == 1
    assert _pending(cloud_store) == []


def test_deletions_are_queued_as_tombstones(cloud_store: EventStore) -> None:
    kept, old = _event(started_wall_ms=5_000), _event(started_wall_ms=10)
    for ev in (kept, old):
        cloud_store.insert(ev, created_wall_ms=ev.started_wall_ms)
    cloud_store.cloud_ack([{"event_id": i["event_id"], "revision": i["revision"]}
                           for i in _pending(cloud_store)])
    cloud_store.delete_older_than(100, ["warning"])
    cloud_store.delete_event(kept.event_id)
    items = {i["event_id"]: i for i in _pending(cloud_store)}
    assert set(items) == {kept.event_id, old.event_id}
    for item in items.values():
        assert item["deleted"] is True and item["payload"] == {"camera_id": "cam1"}


def test_the_queue_survives_a_restart(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "events.db", cloud_sync=True)
    ev = _event()
    store.insert(ev, created_wall_ms=1_000)
    store.close()
    again = EventStore(tmp_path / "events.db", cloud_sync=True)
    try:
        assert [i["event_id"] for i in again.cloud_pending()] == [ev.event_id]
        assert again.cloud_backlog()["pending"] == 1
    finally:
        again.close()


def test_off_means_no_outbox_at_all(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "events.db")
    try:
        store.insert(_event(), created_wall_ms=1_000)
        assert store.cloud_pending() == [] and store.cloud_backfill() == 0
        tables = {r[0] for r in store._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "cloud_outbox" not in tables
    finally:
        store.close()


def test_history_is_exported_only_when_asked(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "events.db")
    for n in range(3):
        store.insert(_event(started_wall_ms=n + 1), created_wall_ms=n + 1)
    store.close()
    mirrored = EventStore(tmp_path / "events.db", cloud_sync=True)
    try:
        assert mirrored.cloud_pending() == [], "turning the feed on exports nothing by itself"
        assert mirrored.cloud_backfill() == 3
        assert len(mirrored.cloud_pending()) == 3
    finally:
        mirrored.close()


# -- the sender ------------------------------------------------------------------------
class FakeCloud:
    """Answers like the Worker; records what it was sent."""

    def __init__(self, code: int = 200, status: str = "applied") -> None:
        self.code = code
        self.status = status
        self.calls: list[dict[str, Any]] = []
        self.during: Any = None
        self.raise_exc: Exception | None = None

    def __call__(self, url: str, body: bytes, headers: dict[str, str],
                 timeout: float) -> tuple[int, bytes]:
        request = json.loads(body)
        self.calls.append({"url": url, "headers": headers, "body": request, "raw": body})
        if self.during:
            self.during()
        if self.raise_exc:
            raise self.raise_exc
        results = [{"event_id": i["event_id"], "revision": i["revision"], "status": self.status}
                   for i in request["items"]]
        return self.code, json.dumps({"results": results}).encode()


@pytest.fixture
def token_root(tmp_path: Path) -> Path:
    create_token(tmp_path, "secrets/cloud-node.token")
    return tmp_path


def _sync(store: EventStore, root: Path, fake: FakeCloud, **cfg: Any) -> CloudSync:
    config = CloudSyncConfig(enabled=True, endpoint=ENDPOINT, **cfg)
    return CloudSync(store, config, root, post=fake)


def _health() -> dict[str, Any]:
    return next(c for c in HEALTH.snapshot()["components"] if c["name"] == "cloud:sync")


def test_a_batch_is_sent_with_the_credential_and_acknowledged(
        cloud_store: EventStore, token_root: Path) -> None:
    for n in range(3):
        cloud_store.insert(_event(started_wall_ms=n + 1), created_wall_ms=n + 1)
    fake = FakeCloud()
    sync = _sync(cloud_store, token_root, fake)
    sync.run_once()
    [call] = fake.calls
    token = read_token(token_root, "secrets/cloud-node.token")
    assert call["url"] == ENDPOINT + "/v1/sync"
    assert call["headers"]["Authorization"] == f"Bearer {token}"
    assert len(call["body"]["items"]) == 3 and call["body"]["backlog"]["pending"] == 3
    assert cloud_store.cloud_pending() == []
    assert sync.status["state"] == "ok" and sync.status["sent_total"] == 3
    assert token not in json.dumps(sync.status)
    assert _health()["status"] == "ok"


def _queue_crop(store: EventStore) -> str:
    ev = _event()
    store.insert(ev, created_wall_ms=1)
    jpeg = b"\xff\xd8\xff\xd9"
    identifier = str(uuid.uuid4())
    assert store.decisions.append_correction(CorrectionRecord(
        identifier, decision_id(ev.event_id, "event"), "animal", "dog", "owner", True,
        1790000000000, hashlib.sha256(jpeg).hexdigest()), jpeg)
    return identifier


def test_consented_correction_is_delivered_once_without_leaking_into_event_metadata(
        cloud_store: EventStore, token_root: Path) -> None:
    identifier = _queue_crop(cloud_store)
    calls: list[dict[str, Any]] = []

    def post(url: str, body: bytes, headers: dict[str, str], timeout: float
             ) -> tuple[int, bytes]:
        payload = json.loads(body)
        calls.append({"url": url, "body": payload})
        return 200, json.dumps({"results": [
            {"correction_id": identifier, "status": "applied"}]}).encode()

    sync = CloudSync(cloud_store, CloudSyncConfig(enabled=True, endpoint=ENDPOINT),
                     token_root, post=post)
    sync.run_once()
    assert calls[0]["url"] == ENDPOINT + "/v1/corrections"
    assert calls[0]["body"]["items"][0]["crop_jpeg_b64"] == "/9j/2Q=="
    assert len(cloud_store.decisions.pending_for_cloud()) == 0
    assert len(cloud_store.cloud_pending()) == 1, "event metadata has a separate outbox"
    assert sync.status["requests_today"] == 1


def test_correction_refusal_keeps_media_and_request_budget_survives_restart(
        cloud_store: EventStore, token_root: Path) -> None:
    identifier = _queue_crop(cloud_store)
    calls = 0

    def post(url: str, body: bytes, headers: dict[str, str], timeout: float
             ) -> tuple[int, bytes]:
        nonlocal calls
        calls += 1
        return 200, json.dumps({"results": [
            {"correction_id": identifier, "status": "quota"}]}).encode()

    config = CloudSyncConfig(enabled=True, endpoint=ENDPOINT, daily_request_limit=1)
    first = CloudSync(cloud_store, config, token_root, post=post)
    assert first.run_once() == config.interval_s
    assert len(cloud_store.decisions.pending_for_cloud()) == 1
    assert first.status["state"] == "correction"
    assert first.run_once() == config.max_backoff_s
    assert calls == 1, "quota pauses further correction uploads today"
    second = CloudSync(cloud_store, config, token_root, post=post)
    assert second.run_once() == config.max_backoff_s
    assert second.status["state"] == "quota"
    assert calls == 1 and len(cloud_store.cloud_pending()) == 1


def test_correction_storage_quota_does_not_block_event_metadata(
        cloud_store: EventStore, token_root: Path) -> None:
    identifier = _queue_crop(cloud_store)
    calls: list[str] = []

    def post(url: str, body: bytes, headers: dict[str, str], timeout: float
             ) -> tuple[int, bytes]:
        calls.append(url)
        if url.endswith("/v1/corrections"):
            result = {"correction_id": identifier, "status": "quota"}
        else:
            item = json.loads(body)["items"][0]
            result = {"event_id": item["event_id"], "revision": item["revision"],
                      "status": "applied"}
        return 200, json.dumps({"results": [result]}).encode()

    sync = CloudSync(cloud_store, CloudSyncConfig(enabled=True, endpoint=ENDPOINT),
                     token_root, post=post)
    sync.run_once()
    sync.run_once()
    assert calls == [ENDPOINT + "/v1/corrections", ENDPOINT + "/v1/sync"]
    assert len(cloud_store.decisions.pending_for_cloud()) == 1
    assert cloud_store.cloud_pending() == []
    assert sync.status["corrections_pending"] == 1
    assert sync.status["correction_buffer_bytes"] == 4


def test_permanent_correction_refusal_is_retained_without_blocking_next_crop(
        cloud_store: EventStore, token_root: Path) -> None:
    _queue_crop(cloud_store)
    _queue_crop(cloud_store)
    queued = cloud_store.decisions.pending_for_cloud(2)
    refused, accepted = (row["correction_id"] for row in queued)
    calls: list[str] = []

    def post(url: str, body: bytes, headers: dict[str, str], timeout: float
             ) -> tuple[int, bytes]:
        calls.append(url)
        if url.endswith("/v1/corrections"):
            identifier = json.loads(body)["items"][0]["correction_id"]
            status = "invalid" if identifier == refused else "applied"
            result = {"correction_id": identifier, "status": status}
        else:
            item = json.loads(body)["items"][0]
            result = {"event_id": item["event_id"], "revision": item["revision"],
                      "status": "applied"}
        return 200, json.dumps({"results": [result]}).encode()

    sync = CloudSync(cloud_store, CloudSyncConfig(enabled=True, endpoint=ENDPOINT),
                     token_root, post=post)
    sync.run_once()  # permanent refusal is quarantined, media remains
    assert [row["correction_id"] for row in cloud_store.decisions.pending_for_cloud()] == [accepted]
    assert sync.status["corrections_rejected"] == 1
    assert sync.status["correction_buffer_bytes"] == 8
    sync.run_once()  # independent event metadata still synchronizes
    sync.run_once()  # next crop can be sent
    assert calls == [ENDPOINT + "/v1/corrections", ENDPOINT + "/v1/sync",
                     ENDPOINT + "/v1/corrections"]
    assert cloud_store.decisions.pending_for_cloud() == []
    assert sync.status["corrections_rejected"] == 1
    assert sync.status["correction_buffer_bytes"] == 4
    assert sync.status["state"] == "correction"


def test_an_unreachable_cloud_keeps_everything_and_backs_off(
        cloud_store: EventStore, token_root: Path) -> None:
    cloud_store.insert(_event(), created_wall_ms=1)
    fake = FakeCloud()
    fake.raise_exc = TimeoutError("slow")
    sync = _sync(cloud_store, token_root, fake, interval_s=5.0, max_backoff_s=300.0)
    first = sync.run_once()
    second = sync.run_once()
    assert 5.0 <= first <= 10.0 and second >= first / 2, "doubles, with jitter"
    assert len(cloud_store.cloud_pending()) == 1
    assert sync.status["state"] == "retrying" and _health()["status"] == "degraded"
    fake.raise_exc = None
    fake.code = 503
    assert sync.run_once() > 0 and len(cloud_store.cloud_pending()) == 1


def test_database_failure_retries_the_same_revision_without_quarantine(
        cloud_store: EventStore, token_root: Path) -> None:
    cloud_store.insert(_event(), created_wall_ms=1)
    sent = cloud_store.cloud_pending()
    fake = FakeCloud(code=502)
    sync = _sync(cloud_store, token_root, fake)
    assert sync.run_once() > 0
    assert sync.status["events_rejected"] == 0
    assert cloud_store.cloud_pending() == sent
    fake.code = 200
    sync.run_once()
    assert cloud_store.cloud_pending() == []
    assert sync.status["sent_total"] == 1


def test_a_refused_credential_waits_and_is_read_again(
        cloud_store: EventStore, token_root: Path, caplog: pytest.LogCaptureFixture) -> None:
    cloud_store.insert(_event(), created_wall_ms=1)
    fake = FakeCloud(code=401)
    sync = _sync(cloud_store, token_root, fake, max_backoff_s=120.0)
    with caplog.at_level(logging.DEBUG):
        assert sync.run_once() == 120.0
    token = read_token(token_root, "secrets/cloud-node.token")
    assert token not in caplog.text
    assert sync.status["state"] == "credential" and _health()["status"] == "down"
    assert len(cloud_store.cloud_pending()) == 1
    fake.code = 200
    sync.run_once()
    assert cloud_store.cloud_pending() == []


def test_no_credential_no_request(cloud_store: EventStore, tmp_path: Path) -> None:
    cloud_store.insert(_event(), created_wall_ms=1)
    fake = FakeCloud()
    sync = _sync(cloud_store, tmp_path, fake)
    sync.run_once()
    assert fake.calls == [] and "cloud-token" in sync.status["detail"]


def test_only_answered_items_leave_the_queue(cloud_store: EventStore, token_root: Path) -> None:
    for n in range(2):
        cloud_store.insert(_event(started_wall_ms=n + 1), created_wall_ms=n + 1)

    def half(url: str, body: bytes, headers: dict[str, str], timeout: float
             ) -> tuple[int, bytes]:
        first = json.loads(body)["items"][0]
        answer = [{"event_id": first["event_id"], "revision": first["revision"],
                   "status": "stale"},
                  {"event_id": "someone-else", "revision": 1, "status": "applied"}]
        return 200, json.dumps({"results": answer}).encode()

    sync = CloudSync(cloud_store, CloudSyncConfig(enabled=True, endpoint=ENDPOINT),
                     token_root, post=half)
    sync.run_once()
    assert len(cloud_store.cloud_pending()) == 1


def test_an_invalid_item_is_retained_and_counted(cloud_store: EventStore,
                                                 token_root: Path) -> None:
    ev = _event()
    cloud_store.insert(ev, created_wall_ms=1)
    sync = _sync(cloud_store, token_root, FakeCloud(status="invalid"))
    sync.run_once()
    assert cloud_store.cloud_pending() == [] and sync.status["invalid_total"] == 1
    assert sync.status["events_rejected"] == 1 and sync.status["state"] == "event"
    row = cloud_store._conn.execute(
        "SELECT revision, payload, reason FROM cloud_rejections WHERE event_id = ?",
        (ev.event_id,)).fetchone()
    assert row is not None and row["reason"] == "invalid"
    assert json.loads(row["payload"])["camera_id"] == "cam1"
    for secret in PRIVATE:
        assert secret not in row["payload"]
    assert cloud_store.cloud_retry_rejected(ev.event_id)
    assert cloud_store.cloud_backlog()["rejected"] == 0
    assert cloud_store.cloud_pending()[0]["revision"] == row["revision"]
    sync._post = FakeCloud(status="invalid")
    sync.run_once()
    cloud_store.update_metadata(ev.event_id, {"objects": []})
    assert cloud_store.cloud_reject([{"event_id": ev.event_id,
                                      "revision": row["revision"]}], "invalid") == 0
    assert not cloud_store.cloud_retry_rejected(ev.event_id)
    sync._post = FakeCloud()
    sync.run_once()
    assert sync.status["events_rejected"] == 0 and sync.status["state"] == "ok"


def test_refused_deletion_survives_restart_and_can_be_retried(tmp_path: Path) -> None:
    path = tmp_path / "events.db"
    store = EventStore(path, cloud_sync=True)
    ev = _event()
    store.insert(ev, created_wall_ms=1)
    store.delete_event(ev.event_id)
    [tombstone] = store.cloud_pending()
    assert tombstone["deleted"] is True
    assert store.cloud_reject([tombstone], "http_413") == 1
    store.close()
    again = EventStore(path, cloud_sync=True)
    try:
        assert again.cloud_backlog()["rejected"] == 1
        assert again.cloud_retry_rejected(ev.event_id)
        assert again.cloud_pending() == [tombstone]
        assert again.cloud_backlog()["rejected"] == 0
    finally:
        again.close()


def test_overflow_rebuilds_mirror_and_replays_changes_during_snapshot(
        tmp_path: Path, token_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("gorgona.storage.db.MAX_CLOUD_PENDING", 2)
    store = EventStore(tmp_path / "bounded.db", cloud_sync=True)
    first = "aaaaaaaaaaaa0001"
    added = "aaaaaaaaaaaa0000"  # inserted behind the scanner's cursor
    phantom = "aaaaaaaaaaaa9999"  # present only in the old cloud mirror
    remote: dict[str, bool] = {phantom: False}
    seen: set[str] = set()
    changed = False
    try:
        for suffix in ("0001", "0002", "0003"):
            store.insert(_event(event_id=f"aaaaaaaaaaaa{suffix}"), created_wall_ms=1)
        assert store.cloud_backlog()["mode"] == "overflow"
        assert store.cloud_backlog()["pending"] == 0
        assert store.total_count() == 3, "recording is independent of the cloud cap"

        def post(url: str, body: bytes, headers: dict[str, str], timeout: float
                 ) -> tuple[int, bytes]:
            nonlocal changed
            request = json.loads(body)
            if url.endswith("/begin"):
                answer: dict[str, Any] = {"state": "snapshot"}
            elif url.endswith("/page"):
                for item in request["items"]:
                    remote[item["event_id"]] = False
                    seen.add(item["event_id"])
                if not changed:
                    changed = True
                    store.insert(_event(event_id=added), created_wall_ms=2)
                    store.delete_event(first)
                answer = {"results": [{"event_id": item["event_id"],
                                       "revision": item["revision"], "status": "applied"}
                                      for item in request["items"]]}
            elif url.endswith("/finish"):
                for event_id in set(remote) - seen:
                    remote[event_id] = True
                answer = {"state": "normal"}
            else:
                assert url.endswith("/v1/sync")
                for item in request["items"]:
                    remote[item["event_id"]] = item["deleted"]
                answer = {"results": [{"event_id": item["event_id"],
                                       "revision": item["revision"], "status": "applied"}
                                      for item in request["items"]]}
            return 200, json.dumps(answer).encode()

        sync = _sync(store, token_root, post, batch_size=1)
        for _ in range(20):
            sync.run_once()
            if store.cloud_backlog()["mode"] == "normal" and not store.cloud_pending():
                break
        assert store.cloud_backlog()["mode"] == "normal"
        assert store.cloud_pending() == []
        assert remote[phantom] is True and remote[first] is True
        assert remote[added] is False
        assert sync.status["queue_mode"] == "normal"
    finally:
        store.close()


def test_snapshot_cursor_survives_restart_and_a_second_overflow_starts_new_epoch(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("gorgona.storage.db.MAX_CLOUD_PENDING", 2)
    path = tmp_path / "events.db"
    store = EventStore(path, cloud_sync=True)
    for suffix in ("0001", "0002", "0003"):
        store.insert(_event(event_id=f"aaaaaaaaaaaa{suffix}"), created_wall_ms=1)
    first = store.cloud_reconcile_start()
    assert first is not None and first["begun"] is False
    assert store.cloud_reconcile_mark_begun(first["epoch"])
    page, cursor = store.cloud_snapshot_page(first["epoch"], 1)
    assert page[0]["event_id"] == cursor
    assert store.cloud_snapshot_advance(first["epoch"], cursor)
    store.close()

    again = EventStore(path, cloud_sync=True)
    try:
        resumed = again.cloud_reconcile_start()
        assert resumed is not None and resumed["epoch"] == first["epoch"]
        assert resumed["begun"] is True and resumed["cursor"] == cursor
        for suffix in ("0004", "0005", "0006"):
            again.insert(_event(event_id=f"aaaaaaaaaaaa{suffix}"), created_wall_ms=2)
        assert again.cloud_backlog()["mode"] == "overflow"
        assert again.total_count() == 6
        replacement = again.cloud_reconcile_start()
        assert replacement is not None and replacement["epoch"] != first["epoch"]
        assert replacement["floor"] > first["floor"] and replacement["cursor"] == ""
    finally:
        again.close()


def test_a_refused_request_is_narrowed_to_the_item_that_causes_it(
        cloud_store: EventStore, token_root: Path) -> None:
    for n in range(4):
        cloud_store.insert(_event(started_wall_ms=n + 1), created_wall_ms=n + 1)
    fake = FakeCloud(code=400)
    sync = _sync(cloud_store, token_root, fake, batch_size=4)
    sizes = []
    for _ in range(8):
        sync.run_once()
        sizes.append(len(fake.calls[-1]["body"]["items"]))
        if not cloud_store.cloud_pending():
            break
    assert sizes[:3] == [4, 2, 1], sizes
    assert cloud_store.cloud_pending() == [] and sync.status["invalid_total"] == 4
    assert sync.status["events_rejected"] == 4 and sync.status["state"] == "event"
    assert cloud_store._conn.execute("SELECT COUNT(*) FROM cloud_rejections").fetchone()[0] == 4


def test_enrichment_during_the_upload_goes_next(cloud_store: EventStore, token_root: Path) -> None:
    ev = _event()
    cloud_store.insert(ev, created_wall_ms=1)
    fake = FakeCloud()
    fake.during = lambda: cloud_store.update_metadata(
        ev.event_id, {"objects": [{"label": "dog", "confidence": 0.7}]})
    sync = _sync(cloud_store, token_root, fake)
    sync.run_once()
    [left] = cloud_store.cloud_pending()
    assert left["payload"]["objects"] == [{"label": "dog", "confidence": 0.7}]
    fake.during = None
    sync.run_once()
    assert cloud_store.cloud_pending() == []


def test_a_quiet_pc_still_says_it_is_alive(cloud_store: EventStore, token_root: Path) -> None:
    fake = FakeCloud()
    sync = _sync(cloud_store, token_root, fake)
    sync.run_once()
    sync.run_once()
    assert len(fake.calls) == 1, "one heartbeat, then quiet until it is due again"
    assert fake.calls[0]["body"]["items"] == []


def test_the_credential_file_is_created_once(tmp_path: Path) -> None:
    path, created = create_token(tmp_path, "secrets/cloud-node.token")
    again, created_again = create_token(tmp_path, "secrets/cloud-node.token")
    assert created and not created_again and path == again
    token = read_token(tmp_path, "secrets/cloud-node.token")
    assert len(token) >= 32 and len(fingerprint(token)) == 64 and token not in fingerprint(token)


def test_redirects_are_never_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    import requests

    from gorgona.cloud import sync as sync_module

    seen: dict[str, Any] = {}

    class Answer:
        status_code = 200
        content = b'{"results": []}'

    def fake_post(self: Any, url: str, **kwargs: Any) -> Answer:
        seen.update(kwargs, url=url, trust_env=self.trust_env)
        return Answer()

    monkeypatch.setattr(requests.Session, "post", fake_post)
    post = sync_module._requests_post()
    assert post(ENDPOINT + "/v1/sync", b"{}", {}, 3.0) == (200, b'{"results": []}')
    assert seen["allow_redirects"] is False and seen["trust_env"] is False
    assert seen["timeout"] == 3.0


def test_reenable_reconciles_deleted_rows_without_publishing_offline_history(
        tmp_path: Path) -> None:
    path = tmp_path / "events.db"
    store = EventStore(path, cloud_sync=True)
    old = [_event() for _ in range(3)]
    for ev in old:
        store.insert(ev, created_wall_ms=1)
    store.cloud_ack(store.cloud_pending()[:1])
    store.close()
    disabled = EventStore(path)
    disabled.delete_event(old[0].event_id)
    disabled.delete_event(old[1].event_id)
    private = _event()
    disabled.insert(private, created_wall_ms=2)
    disabled.close()
    resumed = EventStore(path, cloud_sync=True)
    try:
        assert resumed.cloud_pending() == []
        state = resumed.cloud_reconcile_start()
        assert state and state["floor"] > 3
        resumed.cloud_reconcile_mark_begun(state["epoch"])
        rows, _ = resumed.cloud_snapshot_page(state["epoch"])
        assert [row["event_id"] for row in rows] == [old[2].event_id]
        assert resumed.cloud_reconcile_done(state["epoch"])
        resumed.update_metadata(private.event_id, {"objects": []})
        assert resumed.cloud_pending() == []
        assert resumed.cloud_backfill() == 2
        assert len(resumed.cloud_pending()) == 2
    finally:
        resumed.close()


def test_replaced_snapshot_never_sends_finish(
        cloud_store: EventStore, token_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("gorgona.storage.db.MAX_CLOUD_PENDING", 2)
    for _ in range(3):
        cloud_store.insert(_event(), created_wall_ms=1)
    old = cloud_store.cloud_reconcile_start()
    assert old and cloud_store.cloud_reconcile_mark_begun(old["epoch"])
    old["begun"] = True
    for _ in range(3):
        cloud_store.insert(_event(), created_wall_ms=2)
    posts: list[str] = []

    def post(url: str, *_: Any) -> tuple[int, bytes]:
        posts.append(url)
        return 200, b'{"state":"normal"}'

    sender = _sync(cloud_store, token_root, post)
    sender._reconcile_once(old, "unused")
    assert posts == []
    assert cloud_store.cloud_backlog()["mode"] == "overflow"


@pytest.mark.parametrize("phase", ["page", "after_page", "finish"])
def test_overflow_never_advances_or_completes_a_replaced_epoch(
        phase: str, cloud_store: EventStore, token_root: Path,
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("gorgona.storage.db.MAX_CLOUD_PENDING", 1)

    def overflow() -> None:
        for _ in range(2):
            cloud_store.insert(_event(), created_wall_ms=1)

    overflow()
    original = cloud_store.cloud_reconcile_start()
    assert original
    finished: list[int] = []

    def post(url: str, body: bytes, *_: Any) -> tuple[int, bytes]:
        request = json.loads(body)
        if url.endswith("/begin"):
            return 200, b'{"state":"snapshot"}'
        if url.endswith("/page"):
            if phase == "page":
                overflow()
            return 200, json.dumps({"results": [{"event_id": item["event_id"],
                "revision": item["revision"], "status": "applied"}
                for item in request["items"]]}).encode()
        finished.append(request["expected"])
        overflow()
        return 200, b'{"state":"normal"}'

    sender = _sync(cloud_store, token_root, post, batch_size=2)
    sender.run_once()
    sender.run_once()
    if phase == "after_page":
        overflow()
    if phase == "finish":
        sender.run_once()
    assert finished == ([2] if phase == "finish" else [])
    assert cloud_store.cloud_backlog()["mode"] == "overflow"
    replacement = cloud_store.cloud_reconcile_start()
    assert replacement and replacement["epoch"] != original["epoch"]
    assert replacement["cursor"] == "" and replacement["floor"] > original["floor"]


def test_lost_page_receipt_with_concurrent_delete_restarts_fenced_snapshot(
        cloud_store: EventStore, token_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("gorgona.storage.db.MAX_CLOUD_PENDING", 1)
    first, second = "aaaaaaaaaaaa0001", "aaaaaaaaaaaa0002"
    for key in (first, second):
        cloud_store.insert(_event(event_id=key), created_wall_ms=1)
    seen: set[str] = set()
    epochs: list[tuple[str, int]] = []
    finished: list[set[str]] = []

    def post(url: str, body: bytes, *_: Any) -> tuple[int, bytes]:
        request = json.loads(body)
        if url.endswith("/begin"):
            epochs.append((request["epoch"], request["floor"]))
            seen.clear()
            return 200, b'{"state":"snapshot"}'
        if url.endswith("/page"):
            item = request["items"][0]
            seen.add(item["event_id"])
            if item["event_id"] == first:
                cloud_store.delete_event(first)
                raise TimeoutError
            return 200, json.dumps({"results": [{"event_id": item["event_id"],
                "revision": item["revision"], "status": "applied"}]}).encode()
        if url.endswith("/finish") and request["expected"] != len(seen):
            return 200, b'{"state":"incomplete"}'
        finished.append(seen.copy())
        return 200, b'{"state":"normal"}'

    sender = _sync(cloud_store, token_root, post, batch_size=1)
    for _ in range(10):
        sender.run_once()
        if cloud_store.cloud_backlog()["mode"] == "normal":
            break
    assert len(epochs) == 2
    assert epochs[0][0] != epochs[1][0] and epochs[0][1] < epochs[1][1]
    assert finished == [{second}]
    assert cloud_store.cloud_backlog()["mode"] == "normal"


def test_partial_or_empty_ack_is_not_success(cloud_store: EventStore, token_root: Path) -> None:
    cloud_store.insert(_event(), created_wall_ms=1)
    sender = _sync(cloud_store, token_root, FakeCloud(), batch_size=1)
    assert sender._answered(cloud_store.cloud_pending(), b'{"results":[]}') > 0
    assert sender.status["state"] == "retrying"
    assert sender.status["last_success_wall_ms"] is None
    assert len(cloud_store.cloud_pending()) == 1


def test_partial_ack_retries_only_missing_items(cloud_store: EventStore, token_root: Path) -> None:
    for _ in range(2):
        cloud_store.insert(_event(), created_wall_ms=1)
    sender = _sync(cloud_store, token_root, FakeCloud(), batch_size=2)
    a, b = cloud_store.cloud_pending()
    response = {"results": [{"event_id": a["event_id"], "revision": a["revision"],
                             "status": "applied"}]}
    assert sender._answered([a, b], json.dumps(response).encode()) > 0
    assert sender.status["last_success_wall_ms"] is None
    assert sender.status["state"] == "retrying"
    assert cloud_store.cloud_pending() == [b]


def test_daily_correction_quota_resumes_at_utc_midnight(
        cloud_store: EventStore, token_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    identifier = _queue_crop(cloud_store)
    replies = iter(["quota_daily", "applied"])
    fake = FakeCloud()

    def post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
        if url.endswith("corrections"):
            return 200, json.dumps({"results": [
                {"correction_id": identifier, "status": next(replies)}]}).encode()
        return fake(url, body, headers, timeout)

    sender = _sync(cloud_store, token_root, post)
    sender.run_once()
    sender.run_once()
    assert sender.status["correction_quota"] == "daily"
    assert sender.status["state"] == "correction"
    monkeypatch.setattr(sender, "_utc_day", lambda: "2099-01-01")
    sender.run_once()
    assert sender.status["correction_quota"] is None
    assert sender.status["corrections_pending"] == 0


def test_total_correction_quota_survives_event_ack_and_midnight(
        cloud_store: EventStore, token_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    identifier = _queue_crop(cloud_store)
    calls: list[str] = []
    fake = FakeCloud()

    def post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
        calls.append(url)
        if url.endswith("corrections"):
            return 200, json.dumps({"results": [
                {"correction_id": identifier, "status": "quota_total"}]}).encode()
        return fake(url, body, headers, timeout)

    sender = _sync(cloud_store, token_root, post)
    sender.run_once()
    sender.run_once()
    monkeypatch.setattr(sender, "_utc_day", lambda: "2099-01-01")
    sender.run_once()
    assert len(calls) == 2
    assert sender.status["state"] == "correction"
    assert sender.status["correction_quota"] == "total"
    assert sender.status["corrections_pending"] == 1 and sender.status["pending"] == 0


@pytest.mark.parametrize(("ended", "expected"), [
    (900, None), (None, None), (1000, 1000), (1250, 1250),
])
def test_clock_rollback_does_not_export_negative_duration(
        cloud_store: EventStore, ended: int | None, expected: int | None) -> None:
    cloud_store.insert(_event(ended_wall_ms=ended, status="closed"), created_wall_ms=1)
    assert cloud_store.cloud_pending()[0]["payload"]["ended_wall_ms"] == expected


@pytest.mark.parametrize("endpoint", [
    "http://feed.example.org", "https://user:pw@feed.example.org", "https://feed.example.org/x",
    "https://feed.example.org?q=1", "https:///nohost"])
def test_the_endpoint_must_be_a_plain_https_origin(endpoint: str) -> None:
    with pytest.raises(ValueError):
        CloudSyncConfig(enabled=True, endpoint=endpoint)


def test_enabled_needs_an_endpoint() -> None:
    with pytest.raises(ValueError):
        CloudSyncConfig(enabled=True)
    assert CloudSyncConfig(enabled=True, endpoint=ENDPOINT + "/").endpoint == ENDPOINT


def test_pre_consent_schema_preserves_queue_without_auto_export(
        tmp_path: Path, token_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "legacy.db"
    initial = EventStore(path, cloud_sync=True)
    retained, pending = _event(), _event()
    initial.insert(retained, created_wall_ms=1)
    initial.cloud_ack(initial.cloud_pending())
    initial.insert(pending, created_wall_ms=2)
    # Simulate the previous release, which kept no per-event export consent.
    initial._conn.executescript(
        "DROP TABLE cloud_local_only; DROP TABLE cloud_snapshot_progress;")
    initial.close()
    resumed = EventStore(path, cloud_sync=True)
    try:
        assert [item["event_id"] for item in resumed.cloud_pending()] == [pending.event_id]
        monkeypatch.setattr("gorgona.storage.db.MAX_CLOUD_PENDING", 1)
        resumed.insert(_event(), created_wall_ms=3)
        fake = FakeCloud()
        sender = _sync(resumed, token_root, fake)
        assert sender.run_once() > 0
        assert not fake.calls
        assert "consent" in sender.status["detail"]
        assert resumed.cloud_backfill() == 3
        state = resumed.cloud_reconcile_start()
        assert state is not None and not state.get("requires_consent")
        assert resumed.total_count() == 3
    finally:
        resumed.close()


def test_read_only_offline_open_does_not_rebuild_the_mirror(tmp_path: Path) -> None:
    path = tmp_path / "mirror.db"
    store = EventStore(path, cloud_sync=True)
    store.insert(_event(), created_wall_ms=1)
    store.close()
    EventStore(path).close()
    reopened = EventStore(path, cloud_sync=True)
    try:
        assert reopened.cloud_reconcile_start() is None
        assert len(reopened.cloud_pending()) == 1
    finally:
        reopened.close()
