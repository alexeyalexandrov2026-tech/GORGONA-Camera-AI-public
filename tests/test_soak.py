"""A passive soak must report real cameras, not treat an auth error as zero usage."""

from __future__ import annotations

import json
from typing import Any

import requests
from scripts.soak import poll, verdict


class Session:
    trust_env = False

    def __init__(self, system: dict[str, Any], status: dict[str, Any],
                 *, status_code: int = 200) -> None:
        self.system = system
        self.status = status
        self.status_code = status_code

    def get(self, url: str, timeout: float) -> requests.Response:
        response = requests.Response()
        response.status_code = self.status_code if url.endswith("/api/status") else 200
        response._content = json.dumps(
            self.status if url.endswith("/api/status") else self.system
        ).encode()
        return response


def test_unauthorized_status_is_not_a_zero_metric_sample() -> None:
    session = Session({"host": {}, "gpu": {}, "metrics": {}}, {}, status_code=401)
    assert poll("http://localhost:8765", session=session) is None  # type: ignore[arg-type]


def test_all_cameras_contribute_and_degraded_camera_is_visible() -> None:
    system = {"host": {"proc_rss_mb": 400}, "gpu": {"mem_used_mb": 900},
              "metrics": {"counters": {"events_total": 7}}}
    cameras = [{"state": "streaming", "capture_fps": 9, "inference_fps": 3,
                "last_frame_age": 0.1} for _ in range(4)]
    cameras.append({"state": "reconnecting", "capture_fps": 0, "inference_fps": 0,
                    "last_frame_age": 6})
    sample = poll("http://localhost:8765", session=Session(system, {"cameras": cameras}))  # type: ignore[arg-type]
    assert sample is not None
    assert sample["camera_count"] == 5
    assert sample["active_cameras"] == 4
    assert sample["capture_fps"] == 36
    assert sample["inference_fps"] == 12
    assert sample["max_frame_age_s"] == 6
    assert sample["events_total"] == 7


def test_empty_camera_list_cannot_pass_as_healthy() -> None:
    system = {"host": {}, "gpu": {}, "metrics": {}}
    assert poll("http://localhost:8765", session=Session(system, {"cameras": []})) is None  # type: ignore[arg-type]


def test_reconnect_or_decode_error_growth_fails_an_otherwise_healthy_soak() -> None:
    first = {"active_cameras": 2.0, "camera_count": 2.0, "min_capture_fps": 1.0,
             "max_frame_age_s": 1.0, "reconnects": 101.0, "decode_errors": 91.0}
    rows = [{**first, "frames:front": i, "frames:back": i + 1, "uptime_s": i}
            for i in (2.0, 3.0, 4.0)]
    assert verdict(rows, 0, 0, 0, 0).startswith("STABLE")
    for key, value in (("reconnects", 102.0), ("decode_errors", 92.0), ("frames:back", 4.0),
                       ("min_capture_fps", 0.0), ("max_frame_age_s", 30.0), ("uptime_s", 0.0)):
        failed = [*rows[:2], {**rows[2], key: value}]
        assert verdict(failed, 0, 0, 0, 0).startswith("UNSTABLE")
    assert verdict(rows, 1, 0, 0, 0).startswith("INCOMPLETE")
    assert verdict(rows[:2], 0, 0, 0, 0).startswith("INCOMPLETE")
