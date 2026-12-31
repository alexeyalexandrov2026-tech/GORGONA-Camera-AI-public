"""Reviewable event decisions and append-only human corrections."""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest
import requests
import yaml
from scripts.datasets import build_corrections, verify

from gorgona.api.hub import EventHub
from gorgona.api.server import create_app
from gorgona.api.state import ApiState
from gorgona.brain.evidence import selected_crop
from gorgona.brain.records import CorrectionRecord, CorrectionReview, decision_id
from gorgona.config.schema import AppConfig
from gorgona.core.types import BBox, Event, EventType, Severity
from gorgona.storage.db import EventStore
from tests.test_api import TOKEN_ENV, _request

OWNER = {"x-gorgona-token": "s3cret", "authorization": "Bearer s3cret"}


def event() -> Event:
    return Event(camera_id="driveway", camera_name="Driveway",
                 type=EventType.PERSON_DETECTED, severity=Severity.WARNING,
                 started_wall_ms=1_790_000_000_000, confidence=0.91,
                 object_class="person", metadata={"evidence_sha256": "a" * 64,
                                                  "evidence_format": "jpeg"})


def test_decision_is_bound_to_event_and_assessment_transaction(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "events.db", cloud_sync=True,
                       delivery_context={"model_version": "model-sha",
                                         "rules_version": "rules-sha"})
    try:
        ev = event()
        store.insert(ev, created_wall_ms=ev.started_wall_ms)
        store.update_assessment(ev.event_id, "high", "high",
                                {"threat": {"score": 77, "mode": "away"}})
        records = store.decisions.for_event(ev.event_id)
        assert {r["kind"] for r in records} == {"event", "threat"}
        for record in records:
            assert record["evidence_sha256"] == "a" * 64
            assert record["model_version"] == "model-sha"
            assert record["rules_version"] == "rules-sha"
            assert record["raw_confidence"] == 0.91
        assert store.cloud_pending()[0]["payload"].get("evidence_sha256") is None
    finally:
        store.close()


def test_consented_crop_is_bounded_and_removed_only_after_cloud_ack(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "events.db")
    try:
        ev = event()
        store.insert(ev, created_wall_ms=ev.started_wall_ms)
        frame = np.zeros((120, 200, 3), dtype=np.uint8)
        frame[20:100, 40:150] = (0, 150, 200)
        ok, encoded = cv2.imencode(".jpg", frame)
        assert ok
        crop, digest = selected_crop(encoded.tobytes(), [40, 20, 150, 100], [200, 120])
        assert len(crop) <= 96 * 1024
        assert hashlib.sha256(crop).hexdigest() == digest
        identifier = str(uuid.uuid4())
        record = CorrectionRecord(identifier, decision_id(ev.event_id, "event"), "animal",
                                  "dog", "owner", True, 200, digest)
        assert store.decisions.append_correction(record, crop)
        assert not store.decisions.append_correction(record)
        assert len(store.decisions.pending_for_cloud()) == 1
        assert store.decisions.ack_cloud([identifier], 300) == 1
        assert store.decisions.pending_for_cloud() == []
        assert not store.decisions.append_correction(record)
        assert len(store.decisions.corrections_for(record.decision_id)) == 1
    finally:
        store.close()


@pytest.mark.asyncio
async def test_cloud_crop_requires_explicit_consent_and_valid_event_evidence(
    data_paths: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(TOKEN_ENV, "s3cret")
    store = EventStore(tmp_path / "events.db")
    try:
        cfg = AppConfig.model_validate(yaml.safe_load(
            "cameras:\n- {id: driveway, name: Driveway, kind: synthetic}\n"))
        app = create_app(ApiState(config=cfg, paths=data_paths, store=store, hub=EventHub()))
        ev = event()
        ev.bbox = BBox(40, 20, 150, 100)
        ev.metadata["frame_size"] = [200, 120]
        frame = np.zeros((120, 200, 3), dtype=np.uint8)
        frame[20:100, 40:150] = (0, 150, 200)
        ok, encoded = cv2.imencode(".jpg", frame)
        assert ok
        path = data_paths.event_dir(ev.event_id, ev.started_wall_ms) / "snapshot.jpg"
        path.write_bytes(encoded.tobytes())
        ev.snapshot_path = str(path)
        store.insert(ev, created_wall_ms=ev.started_wall_ms)
        identifier = decision_id(ev.event_id, "event")
        endpoint = f"/api/decisions/{identifier}/corrections"
        local = {"correction_id": str(uuid.uuid4()), "corrected_label": "animal",
                 "note": "dog", "share_for_learning": False}
        remote = dict(local, correction_id=str(uuid.uuid4()), share_for_learning=True)
        assert (await _request(app, endpoint, method="POST", headers=OWNER,
                               payload=local)).status_code == 200
        assert store.decisions.pending_for_cloud() == []
        assert (await _request(app, endpoint, method="POST", headers=OWNER,
                               payload=remote)).status_code == 200
        assert len(store.decisions.pending_for_cloud()) == 1
        path.unlink()
        unavailable = dict(remote, correction_id=str(uuid.uuid4()))
        assert (await _request(app, endpoint, method="POST", headers=OWNER,
                               payload=unavailable)).status_code == 409
        assert len(store.decisions.pending_for_cloud()) == 1

        def unavailable_archive(*_args: Any) -> bytes:
            raise requests.ConnectionError("offline")

        monkeypatch.setattr("gorgona.api.server._review_snapshot", unavailable_archive)
        assert (await _request(app, endpoint, method="POST", headers=OWNER,
                               payload=unavailable)).status_code == 503
        assert len(store.decisions.pending_for_cloud()) == 1
    finally:
        store.close()


def test_correction_is_append_only_and_idempotent(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "events.db")
    try:
        ev = event()
        store.insert(ev, created_wall_ms=ev.started_wall_ms)
        identifier = decision_id(ev.event_id, "event")
        correction_id = str(uuid.uuid4())
        first = CorrectionRecord(correction_id, identifier, "animal", "dog, not a person",
                                 "owner", False, 100)
        assert store.decisions.append_correction(first)
        assert not store.decisions.append_correction(
            CorrectionRecord(correction_id, identifier, "animal", "dog, not a person",
                             "owner", False, 101))
        with pytest.raises(ValueError, match="different data"):
            store.decisions.append_correction(CorrectionRecord(
                correction_id, identifier, "person", "", "owner", False, 102))
        assert len(store.decisions.corrections_for(identifier)) == 1
        assert store.get(ev.event_id)["object_class"] == "person"  # type: ignore[index]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_api_lists_decisions_and_accepts_retry_without_new_learning(
    data_paths: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(TOKEN_ENV, "s3cret")
    store = EventStore(tmp_path / "events.db")
    try:
        cfg = AppConfig.model_validate(yaml.safe_load(
            "cameras:\n- {id: driveway, name: Driveway, kind: synthetic}\n"))
        app = create_app(ApiState(config=cfg, paths=data_paths, store=store, hub=EventHub()))
        ev = event()
        store.insert(ev, created_wall_ms=ev.started_wall_ms)
        response = await _request(app, f"/api/events/{ev.event_id}/decisions", headers=OWNER)
        assert response.status_code == 200
        identifier = response.json()["decisions"][0]["decision_id"]
        correction = {"correction_id": str(uuid.uuid4()), "corrected_label": "animal",
                      "note": "dog", "share_for_learning": False}
        endpoint = f"/api/decisions/{identifier}/corrections"
        first = await _request(app, endpoint, method="POST", headers=OWNER, payload=correction)
        retry = await _request(app, endpoint, method="POST", headers=OWNER, payload=correction)
        assert first.status_code == retry.status_code == 200
        assert first.json()["status"] == "applied"
        assert retry.json()["status"] == "duplicate"
        assert len(store.decisions.corrections_for(identifier)) == 1
        assert store.get(ev.event_id)["object_class"] == "person"  # type: ignore[index]
        refused = await _request(app, endpoint, method="POST", payload=correction)
        assert refused.status_code == 401
    finally:
        store.close()


@pytest.mark.asyncio
async def test_owner_reviews_are_append_only_and_idempotent(
    data_paths: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(TOKEN_ENV, "s3cret")
    store = EventStore(tmp_path / "events.db")
    try:
        cfg = AppConfig.model_validate(yaml.safe_load(
            "cameras:\n- {id: driveway, name: Driveway, kind: synthetic}\n"))
        app = create_app(ApiState(config=cfg, paths=data_paths, store=store, hub=EventHub()))
        ev = event()
        store.insert(ev, created_wall_ms=ev.started_wall_ms)
        correction = CorrectionRecord(str(uuid.uuid4()), decision_id(ev.event_id, "event"),
                                      "animal", "dog", "owner", False, 100)
        store.decisions.append_correction(correction)
        endpoint = f"/api/corrections/{correction.correction_id}/reviews"
        payload = {"review_id": str(uuid.uuid4()), "status": "validated", "note": "checked"}
        assert (await _request(app, endpoint, method="POST", payload=payload)).status_code == 401
        first = await _request(app, endpoint, method="POST", headers=OWNER, payload=payload)
        retry = await _request(app, endpoint, method="POST", headers=OWNER, payload=payload)
        assert (first.status_code, first.json()["status"]) == (200, "applied")
        assert (retry.status_code, retry.json()["status"]) == (200, "duplicate")
        conflict = await _request(app, endpoint, method="POST", headers=OWNER,
                                  payload=dict(payload, status="rejected"))
        assert conflict.status_code == 409
        assert len(store.decisions.reviews_for(correction.correction_id)) == 1
        assert len(store.decisions.validated_dataset_rows()) == 1
        changed = CorrectionReview(str(uuid.uuid4()), correction.correction_id,
                                   "rejected", "owner", "mislabelled", 2**63 - 1)
        assert store.decisions.append_review(changed)
        assert store.decisions.validated_dataset_rows() == []
        # A human review appended after the clock was set back supersedes the old one.
        for number, status in [(9, "validated"), (1, "rejected")]:
            review = CorrectionReview(str(uuid.UUID(int=number)), correction.correction_id,
                                      status, "owner", "re-examined", 101)
            assert store.decisions.append_review(review)
            assert bool(store.decisions.validated_dataset_rows()) == (status == "validated")
            assert store.decisions.reviews_for(correction.correction_id)[-1]["status"] == status
    finally:
        store.close()


def test_corrections_dataset_requires_review_and_frozen_local_evidence(tmp_path: Path) -> None:
    root = tmp_path
    (root / "data" / "events").mkdir(parents=True)
    store = EventStore(root / "data" / "gorgona.db")
    ev = event()
    frame = np.zeros((40, 40, 3), dtype=np.uint8)
    ok, encoded = cv2.imencode(".jpg", frame)
    assert ok
    snapshot = root / "data" / "events" / "snapshot.jpg"
    snapshot.write_bytes(encoded.tobytes())
    ev.snapshot_path = str(snapshot)
    try:
        store.insert(ev, created_wall_ms=ev.started_wall_ms)
        record = CorrectionRecord(str(uuid.uuid4()), decision_id(ev.event_id, "event"),
                                  "animal", "reviewed dog", "owner", False, 100)
        store.decisions.append_correction(record)
        assert build_corrections(root, "v1") == 1
        store.decisions.append_review(CorrectionReview(
            str(uuid.uuid4()), record.correction_id, "validated", "owner", "", 200))
    finally:
        store.close()
    assert build_corrections(root, "v1") == 0
    assert verify(root, "corrections@v1") == 0
    assert build_corrections(root, "v1") == 2
    assert build_corrections(root, "../escape") == 2
    frozen = root / "data" / "datasets" / "corrections@v1" / "manifest.json"
    manifest = json.loads(frozen.read_text(encoding="utf-8"))
    assert manifest["items"][0]["label"] == "animal"
    assert manifest["items"][0]["correction_id"] == record.correction_id
