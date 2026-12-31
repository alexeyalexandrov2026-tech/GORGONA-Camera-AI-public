"""A recovered detector must restore honest camera health and current API device labels."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from gorgona.api.hub import EventHub
from gorgona.api.server import create_app
from gorgona.api.state import ApiState
from gorgona.config.schema import AIConfig, AppConfig, CameraConfig
from gorgona.obs.health import HEALTH, Status
from gorgona.pipeline.engine import CameraPipeline
from tests.test_api import _request


@pytest.mark.asyncio
async def test_api_reports_backend_after_recovery(app_config, data_paths, store, monkeypatch):
    monkeypatch.setenv("GORGONA_DASHBOARD_TOKEN", "test-health-token")
    model = SimpleNamespace(provider="CPUExecutionProvider", device="CPU")
    state = ApiState(config=app_config, paths=data_paths, store=store, hub=EventHub(),
                     detector=model, detector_provider="DmlExecutionProvider",
                     detector_device="GPU at startup")
    app = create_app(state)
    headers = {"Authorization": "Bearer test-health-token"}
    response = await _request(app, "/api/status", headers=headers)
    assert response.status_code == 200
    assert response.json()["ai"] == {"provider": "CPUExecutionProvider", "device": "CPU"}
    model.provider, model.device = "DmlExecutionProvider", "GPU restored"
    response = await _request(app, "/api/status", headers=headers)
    assert response.json()["ai"]["device"] == "GPU restored"


def test_camera_clears_failure_only_after_a_successful_inference(monkeypatch, make_frame):
    now = [10.0]
    monkeypatch.setattr("gorgona.pipeline.engine.monotonic", lambda: now[0])
    fail = [True]

    def detect(image):
        if fail[0]:
            raise RuntimeError("GPU device instance has been suspended")
        return []

    cam = CameraConfig(id="recovery-test", name="Recovery", kind="synthetic")
    config = AppConfig(cameras=[cam], ai=AIConfig(enabled=True, motion_gated=False))
    pipe = CameraPipeline(config, cam, SimpleNamespace(detect=detect, device="CPU"),
                          SimpleNamespace(trigger=lambda *args: None))
    pipe._latest = make_frame(camera_id=cam.id)
    pipe._status.ai_active = True
    pipe._status.inference_fps = 4
    component = f"ai:{cam.id}"
    HEALTH.set("ai:detector", Status.DEGRADED, "GPU unavailable; detection continues on CPU")
    thread = threading.Thread(target=pipe._analysis_loop)

    def status():
        return next((c["status"] for c in HEALTH.snapshot()["components"]
                     if c["name"] == component), None)

    def wait_for(expected):
        deadline = time.monotonic() + 2
        while status() != expected and time.monotonic() < deadline:
            time.sleep(0.005)
        assert status() == expected

    try:
        thread.start()
        wait_for("degraded")
        assert not pipe._status.ai_active and pipe._status.inference_fps == 0
        # A loop heartbeat with no new inference cannot falsely clear this failure.
        now[0] = 11
        time.sleep(0.03)
        assert status() == "degraded"
        fail[0] = False
        pipe._latest = make_frame(camera_id=cam.id)
        wait_for("ok")
        assert pipe._status.ai_active
        detector_health = next(c for c in HEALTH.snapshot()["components"]
                               if c["name"] == "ai:detector")
        assert detector_health["status"] == "degraded", "CPU fallback remains visible"
    finally:
        pipe._stop.set()
        thread.join(timeout=2)
        HEALTH.remove(component)
        HEALTH.remove(f"camera:{cam.id}")
        HEALTH.remove("ai:detector")
