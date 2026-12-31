import hashlib
import json

from scripts import shadow as shadow_runner

from gorgona.ai import shadow
from gorgona.core.types import BBox, Detection


def det(label: str, conf: float, box: list[float]) -> Detection:
    return Detection(label, conf, BBox(*box), 0)


def test_same_object_same_place_agrees() -> None:
    got = shadow.judge("person_detected", [10, 10, 50, 100],
                       [det("person", 0.8, [12, 12, 50, 98])], 0.5)
    assert got["outcome"] == "agree" and got["confidence"] == 0.8


def test_same_kind_elsewhere_and_missed() -> None:
    box = [10, 10, 50, 100]
    assert shadow.judge("person_detected", box, [det("person", 0.9, [300, 10, 340, 100])],
                        0.5)["outcome"] == "elsewhere"
    assert shadow.judge("person_detected", box, [det("person", 0.4, box)],
                        0.5)["outcome"] == "missed", "below the challenger's threshold"
    assert shadow.judge("person_detected", box, [det("car", 0.9, box)],
                        0.5)["outcome"] == "missed", "another kind of object is no answer"


def test_any_vehicle_answers_a_vehicle_event() -> None:
    got = shadow.judge("vehicle_detected", [0, 0, 100, 50], [det("truck", 0.7, [0, 0, 100, 50])],
                       0.5)
    assert got["outcome"] == "agree"


def test_the_champion_box_is_scaled_to_the_still() -> None:
    assert shadow.scaled([64, 36, 128, 72], (640, 360), (1920, 1080)) == [192, 108, 384, 216]


def test_summary_counts_what_decides_a_promotion() -> None:
    records = [
        {"outcome": "agree", "verdict": "threat"},
        {"outcome": "missed", "verdict": "threat"},
        {"outcome": "missed", "verdict": "benign"},
        {"outcome": "elsewhere", "verdict": "threat"},
    ]
    s = shadow.summarise(records)
    assert s["events"] == 4 and s["agreement"] == 0.25
    assert s["class_presence"] == 0.5
    assert (s["owner_threats_missed"], s["owner_threats"]) == (2, 3)
    assert (s["owner_false_alarms_avoided"], s["owner_false_alarms"]) == (1, 1)
    assert shadow.summarise([])["agreement"] is None


def test_a_person_who_walked_on_before_the_still_still_agrees() -> None:
    """Driveway, 26 Sep: the same person 45 px to the right in the later still."""
    got = shadow.judge("person_detected", [427, 236, 480, 358],
                       [det("person", 0.73, [472, 243, 524, 369])], 0.5)
    assert got["outcome"] == "agree"


def test_shadow_uses_detection_time_frame_only(tmp_path) -> None:
    snapshot = tmp_path / "detection.jpg"
    snapshot.write_bytes(b"annotated")
    (tmp_path / "full.jpg").write_bytes(b"later")
    assert shadow_runner.raw_still(str(snapshot)) is None
    raw = tmp_path / "detection_raw.jpg"
    raw.write_bytes(b"original")
    assert shadow_runner.raw_still(str(snapshot)) == raw


def test_shadow_report_excludes_older_later_stills(tmp_path, capsys) -> None:
    model = tmp_path / "candidate.onnx"
    model.write_bytes(b"model")
    digest = hashlib.sha256(model.read_bytes()).hexdigest()
    target = shadow_runner.out_dir(tmp_path, model)
    target.mkdir(parents=True)
    records = [{"model_sha256": digest, "source": source, "outcome": "agree",
                "event_id": "a", "threshold": 0.5,
                "verdict": None} for source in ("full.jpg", "detection_raw.jpg")]
    records.extend([{**records[-1], "verdict": "threat", "outcome": "elsewhere"},
                    {**records[-1], "event_id": "b", "threshold": 0.2}])
    (target / "records.jsonl").write_text(
        "\n".join(json.dumps(record) for record in records), encoding="utf-8")
    assert shadow_runner.report(tmp_path, model) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["events"] == 1 and summary["owner_threats_missed"] == 1
