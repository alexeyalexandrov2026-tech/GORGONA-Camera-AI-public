"""Champion promotion must not hide missing people or compare different episodes."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "examiner.py"
spec = importlib.util.spec_from_file_location("gorgona_examiner_test", SCRIPT)
assert spec and spec.loader
examiner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(examiner)


def row(n: int, label: str, raw: bool = True, now: bool = True) -> dict[str, Any]:
    return {"n": n, "event_id": f"event-{n}", "camera_id": "yard", "night": False,
            "label": label, "type": "person_detected", "raw": raw, "now": now}


def run(rows: list[dict[str, Any]], **changes: Any) -> dict[str, Any]:
    return {"episodes": len(rows), "expected_episodes": len(rows), "limited": False,
            "results": rows, "score": examiner.score(rows), **changes}


def test_new_false_alarm_counts_even_when_raw_rules_saw_nothing() -> None:
    card = examiner.score([row(1, "N", raw=False)])['all']
    assert card["false_kept"] == 1


def test_unreproduced_people_are_visible_separately() -> None:
    card = examiner.score([row(1, "P", raw=False, now=False)])['all']
    assert card["real_not_reproduced"] == 1


def test_missing_and_assumed_cases_do_not_improve_a_score() -> None:
    rows = [row(1, "P"), row(2, "P", raw=False, now=False),
            {**row(3, "N", now=False), "missing": True}, {**row(4, "N"), "part": "face"}]
    card = examiner.score(rows)["all"]
    assert card["false_labelled"] == 0 and card["excluded"] == 2
    assert card["conditional_recall"] == 1 and card["labelled_recall"] == 0.5
    assert examiner.promotion_blockers(run([row(1, "P"), row(2, "N"), rows[3]]), None)


@pytest.mark.parametrize("rows,changes", [
    ([], {}),
    ([row(1, "N")], {}),
    ([row(1, "P"), row(2, "N")], {"limited": True}),
    ([row(1, "P"), row(2, "N")], {"expected_episodes": 3}),
    ([row(1, "P", now=False), row(2, "N")], {}),
    ([row(1, "P", raw=False, now=False), row(2, "N")], {}),
    ([row(1, "P"), {**row(2, "N"), "missing": True}], {}),
    ([row(1, "P"), {**row(2, "N", raw=False, now=False), "frames": 0}], {}),
])
def test_incomplete_or_losing_run_cannot_be_crowned(rows, changes) -> None:
    assert examiner.promotion_blockers(run(rows, **changes), None)


def test_complete_baseline_can_be_crowned() -> None:
    assert examiner.promotion_blockers(run([row(1, "P"), row(2, "N")]), None) == []


@pytest.mark.parametrize("candidate_rows", [
    [row(1, "P"), row(2, "N")],  # no improvement
    [row(1, "P"), row(3, "N", now=False)],  # different data
    [row(1, "P"), row(2, "N", raw=False, now=False)],  # baseline disappeared
])
def test_promotion_requires_improvement_on_the_same_reproduced_set(candidate_rows) -> None:
    champion = run([row(1, "P"), row(2, "N")])
    assert examiner.promotion_blockers(run(candidate_rows), champion)


def test_fewer_false_alarms_with_no_lost_people_can_replace_champion() -> None:
    champion = run([row(1, "P"), row(2, "N")])
    candidate = run([row(1, "P"), row(2, "N", now=False)])
    assert examiner.promotion_blockers(candidate, champion) == []


def test_limited_cli_run_preserves_champion_and_ignores_unlabelled_tiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, app_config,
) -> None:
    base = tmp_path / "data" / "examiner"
    (base / "sheets").mkdir(parents=True)
    episodes = [row(1, "P"), row(2, "N"), row(3, "P")]
    for episode in episodes:
        episode["camera_id"] = "cam1"
    (base / "sheets" / "episodes.json").write_text(json.dumps(episodes), encoding="utf-8")
    (base / "labels_by_tile.json").write_text('{"1":"P","2":"N"}', encoding="utf-8")
    baseline = run(episodes[:2])
    champion = base / "champion.json"
    original = json.dumps(baseline).encode()
    champion.write_bytes(original)
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"test fixture; detector and replay are replaced")
    db = sqlite3.connect(tmp_path / "data" / "gorgona.db")
    try:
        db.execute("CREATE TABLE events(event_id TEXT, clip_path TEXT, object_class TEXT)")
        db.execute("INSERT INTO events VALUES (?, ?, ?)", ("event-1", str(clip), "person"))
        db.commit()
    finally:
        db.close()
    monkeypatch.setattr(examiner, "load_config", lambda *a, **kw: app_config)
    providers = []

    def detector(*args, **kwargs):
        providers.append(kwargs["providers"])
        return object()

    monkeypatch.setattr(examiner, "YoloOnnxDetector", detector)
    monkeypatch.setattr(examiner, "replay", lambda *a: {"old": [True], "new": [True],
                                                      "frames": 12})
    import psutil

    monkeypatch.setattr(psutil, "Process", lambda: SimpleNamespace(nice=lambda value: None))
    monkeypatch.setattr(sys, "argv", ["examiner.py", "--root", str(tmp_path), "--limit", "1",
                                     "--crown", "--no-cache"])

    assert examiner.main() == 2
    assert champion.read_bytes() == original
    reports = list((base / "runs").glob("*.json"))
    assert len(reports) == 1 and not reports[0].name.endswith(".partial.json")
    report = json.loads(reports[0].read_text("utf-8"))
    assert report["expected_episodes"] == 2 and report["episodes"] == 1
    assert report["promotion_blockers"]
    assert providers == [["cpu"]]


def test_a_street_passer_by_is_scored_apart_and_never_blocks() -> None:
    rows = [row(1, "P"), row(2, "N", now=False), row(3, "S", now=False)]
    card = examiner.score(rows)["all"]
    assert card["street_reproduced"] == 1 and card["street_kept"] == 0
    assert card["losses"] == 0 and card["real_reproduced"] == 1
    assert examiner.promotion_blockers(run(rows), None) == []


def test_frame_event_and_provider_evidence_are_distinct():
    with sqlite3.connect(":memory:") as db:
        assert examiner.provider_outcome(db, "a") is None
        db.execute("CREATE TABLE alert_deliveries (event_id TEXT, state TEXT)")
        db.executemany("INSERT INTO alert_deliveries VALUES (?, ?)",
                       [("a", "provider_accepted"), ("a", "failed"), ("b", "queued")])
        assert examiner.provider_outcome(db, "a") == "accepted"
        assert examiner.provider_outcome(db, "b") == "pending"
        assert examiner.provider_outcome(db, "c") is None
    scored = examiner.score([
        dict(row(1, "P"), detector_person_frames=3, inferred_frames=7,
             recorded_provider="accepted"),
        dict(row(2, "P", now=False), detector_person_frames=1, inferred_frames=8,
             recorded_provider="pending"),
        dict(row(3, "N", now=False), detector_person_frames=0, inferred_frames=5),
    ])["all"]
    assert scored["detector_person_frames"] == 4 and scored["inferred_frames"] == 20
    assert scored["replayed_events"] == 1
    assert scored["recorded_provider"] == {"accepted": 1, "pending": 1, "failed": 0,
                                           "unknown": 1}
    assert not scored["alert_delivery_measured"]
