"""The camera-management endpoints as the dashboard calls them - through the real ASGI app.

The controller behind them (service/control.py) has its own tests; these are about what the HTTP
layer adds: who may call what, what reaches the controller, and how its failures become status
codes the dashboard can show.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from gorgona.api.cameras import CameraSpec, _origin_of, _read_guard
from gorgona.api.hub import EventHub
from gorgona.api.server import create_app
from gorgona.api.state import ApiState
from gorgona.config.schema import CameraConfig
from gorgona.core.errors import ConfigError, GorgonaError
from gorgona.service.control import CameraNotFoundError, DuplicateCameraError
from tests.test_api import TOKEN_ENV, _request

OWNER = {"x-gorgona-token": "s3cret", "authorization": "Bearer s3cret"}


class Controller:
    """Records what reached it; raises whatever a test asks it to."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.error: Exception | None = None

    def _maybe_fail(self) -> None:
        if self.error is not None:
            raise self.error

    def list_cameras(self) -> list[dict[str, Any]]:
        return [{"id": "cam1", "name": "Cam One"}]

    def create(self, payload: dict[str, Any], username: str | None, password: str | None) -> str:
        self.calls.append(("create", payload, username, password))
        self._maybe_fail()
        return str(payload.get("id", "new"))

    def update(self, camera_id: str, payload: dict[str, Any]) -> None:
        self.calls.append(("update", camera_id, payload))
        self._maybe_fail()

    def delete(self, camera_id: str) -> None:
        self.calls.append(("delete", camera_id))
        self._maybe_fail()

    def test(self, payload: dict[str, Any], username: str | None,
             password: str | None) -> SimpleNamespace:
        self.calls.append(("test", payload))
        return SimpleNamespace(ok=True, detail="video received", board_name="NVR-8",
                               codec="h264", width=640, height=360)

    def discover(self, host: str, username: str | None, password: str | None, **kw: Any
                 ) -> list[SimpleNamespace]:
        self.calls.append(("discover", host, kw))
        return [SimpleNamespace(channel=c, ok=True, detail="", codec="h264", width=640,
                                height=360, auth_failed=False) for c in (0, 2)]


@pytest.fixture
def api_state(app_config, data_paths, store) -> ApiState:  # type: ignore[no-untyped-def]
    return ApiState(config=app_config, paths=data_paths, store=store, hub=EventHub())


@pytest.fixture
def control(api_state: ApiState) -> Controller:
    ctl = Controller()
    api_state.control = ctl  # type: ignore[assignment]
    return ctl


@pytest.fixture
def api(api_state: ApiState, control: Controller, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv(TOKEN_ENV, "s3cret")
    return create_app(api_state)


# -- reading -------------------------------------------------------------------------------------
async def test_the_camera_list_needs_a_session(api: Any) -> None:
    assert (await _request(api, "/api/cameras")).status_code == 401
    r = await _request(api, "/api/cameras", headers=OWNER)
    assert r.status_code == 200
    assert r.json() == {"cameras": [{"id": "cam1", "name": "Cam One"}]}


async def test_without_a_controller_management_is_unavailable(api_state: ApiState,
                                                              api: Any) -> None:
    api_state.control = None
    r = await _request(api, "/api/cameras", headers=OWNER)
    assert r.status_code == 503


# -- writing -------------------------------------------------------------------------------------
async def test_creating_a_camera_keeps_the_credentials_out_of_the_config(
    api: Any, control: Controller
) -> None:
    r = await _request(api, "/api/cameras", method="POST", headers=OWNER,
                       payload={"id": "drive", "name": "Driveway", "kind": "hd_vendor",
                                "host": "10.0.0.73", "username": "test-operator", "password": "pw"})
    assert r.status_code == 201
    assert r.json() == {"id": "drive"}
    _, payload, username, password = control.calls[0]
    assert (username, password) == ("test-operator", "pw")
    assert "username" not in payload and "password" not in payload
    assert payload == {"id": "drive", "name": "Driveway", "kind": "hd_vendor",
                       "host": "10.0.0.73"}


async def test_a_write_without_the_dashboard_header_is_refused(api: Any,
                                                               control: Controller) -> None:
    r = await _request(api, "/api/cameras", method="POST",
                       headers={"authorization": "Bearer s3cret"},
                       payload={"id": "drive", "name": "Driveway"})
    assert r.status_code in (401, 403)
    assert control.calls == []


async def test_writes_can_be_switched_off_in_the_config(api_state: ApiState, api: Any,
                                                        control: Controller) -> None:
    api_state.config.dashboard.allow_write_api = False
    r = await _request(api, "/api/cameras/cam1", method="DELETE", headers=OWNER)
    assert r.status_code == 403
    assert control.calls == []


@pytest.mark.parametrize(("error", "status"), [
    (DuplicateCameraError("exists"), 409),
    (ConfigError("bad host"), 422),
    (GorgonaError("disk full"), 500),
])
async def test_creation_failures_become_status_codes(api: Any, control: Controller,
                                                     error: Exception, status: int) -> None:
    control.error = error
    r = await _request(api, "/api/cameras", method="POST", headers=OWNER,
                       payload={"id": "drive", "name": "Driveway"})
    assert r.status_code == status
    assert str(error) in r.json()["detail"]


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
async def test_an_unknown_camera_is_a_404(api: Any, control: Controller, method: str) -> None:
    control.error = CameraNotFoundError("gone")
    r = await _request(api, "/api/cameras/ghost", method=method, headers=OWNER,
                       payload={"name": "x"} if method == "PATCH" else None)
    assert r.status_code == 404


async def test_updating_passes_credentials_along_with_the_changes(api: Any,
                                                                  control: Controller) -> None:
    r = await _request(api, "/api/cameras/cam1", method="PATCH", headers=OWNER,
                       payload={"target_fps": 8, "password": "new"})
    assert r.status_code == 200
    assert control.calls == [("update", "cam1", {"target_fps": 8.0, "username": None,
                                                 "password": "new"})]


async def test_deleting_answers_no_content(api: Any, control: Controller) -> None:
    r = await _request(api, "/api/cameras/cam1", method="DELETE", headers=OWNER)
    assert r.status_code == 204
    assert control.calls == [("delete", "cam1")]


async def test_a_video_test_reports_what_the_device_sent(api: Any) -> None:
    r = await _request(api, "/api/cameras/test", method="POST", headers=OWNER,
                       payload={"kind": "hd_vendor", "host": "10.0.0.73", "channel": 0})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "detail": "video received", "board_name": "NVR-8",
                        "codec": "h264", "width": 640, "height": 360}


async def test_preview_only_local_owner_and_explicit_request(
    api_state: ApiState, api: Any, control: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64
    from unittest.mock import Mock

    import cv2
    import numpy as np

    from gorgona.api import cameras
    from gorgona.core.types import Frame
    from gorgona.service.control import ProbeResult

    frame = Frame("probe", 1, np.zeros((480, 960, 3), np.uint8), 0, 0)
    monkeypatch.setattr(control, "test", lambda *args: ProbeResult(True, "ok", frame=frame))
    detector = Mock()
    detector.detect.return_value = []
    api_state.detector = detector

    async def test_frame(preview: bool) -> Any:
        return await _request(api, "/api/cameras/test", method="POST", headers=OWNER,
                              params={"preview": preview}, payload={"kind": "usb"})

    monkeypatch.setattr(cameras, "local_request", lambda request: False)
    assert "preview" not in (await test_frame(True)).json()
    monkeypatch.setattr(cameras, "local_request", lambda request: True)
    monkeypatch.setattr(cameras.DashboardAuth, "is_owner", lambda auth, request: False)
    assert "preview" not in (await test_frame(True)).json()
    monkeypatch.setattr(cameras.DashboardAuth, "is_owner", lambda auth, request: True)
    assert "preview" not in (await test_frame(False)).json()
    detector.detect.assert_not_called()
    data = (await test_frame(True)).json()
    image = cv2.imdecode(np.frombuffer(base64.b64decode(data["preview"]), np.uint8), 1)
    assert image.shape[:2] == (320, 640)
    assert data["ai"] == "checked" and data["objects"] == 0
    detector.detect.side_effect = RuntimeError("private")
    data = (await test_frame(True)).json()
    assert data["ai"] == "failed" and "private" not in str(data)


async def test_discovery_marks_channels_already_in_use(api_state: ApiState, api: Any,
                                                       control: Controller) -> None:
    api_state.config.cameras.append(
        CameraConfig(id="drive", name="Driveway", kind="hd_vendor", host="10.0.0.73", channel=2))
    r = await _request(api, "/api/cameras/discover", method="POST", headers=OWNER,
                       payload={"host": "10.0.0.73", "max_channels": 4})
    assert r.status_code == 200
    channels = {c["channel"]: c["already_configured"] for c in r.json()["channels"]}
    assert channels == {0: False, 2: True}
    assert control.calls[0][2]["max_channels"] == 4


async def test_unknown_fields_are_rejected(api: Any, control: Controller) -> None:
    r = await _request(api, "/api/cameras", method="POST", headers=OWNER,
                       payload={"id": "x", "name": "X", "colour": "blue"})
    assert r.status_code in (400, 422)
    assert control.calls == []


# -- small helpers -----------------------------------------------------------------------------
def test_the_payload_is_only_what_was_sent_without_credentials() -> None:
    spec = CameraSpec(name="Driveway", username="u", password="p", channel=0)
    assert spec.payload() == {"name": "Driveway", "channel": 0}


def _req(headers: dict[str, str] | None = None, query: str = "") -> Any:
    from starlette.requests import Request

    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request({"type": "http", "method": "GET", "path": "/", "headers": raw,
                    "query_string": query.encode()})


def test_the_read_guard_accepts_a_bearer_a_query_or_the_write_header() -> None:
    from fastapi import HTTPException

    _read_guard(_req(), None)  # no token configured: open
    _read_guard(_req({"authorization": "Bearer t"}), "t")
    _read_guard(_req(query="token=t"), "t")
    _read_guard(_req({"x-gorgona-token": "t"}), "t")
    with pytest.raises(HTTPException) as err:
        _read_guard(_req({"authorization": "Bearer wrong"}), "t")
    assert err.value.status_code == 401


def test_an_origin_is_reduced_to_scheme_and_host() -> None:
    assert _origin_of("http://127.0.0.1:8765/dashboard?x=1") == "http://127.0.0.1:8765"
    assert _origin_of("null") == "null"


@pytest.mark.parametrize("action", ["find", "sources"])
async def test_camera_setup_requires_local_owner(
    api: Any, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    from gorgona.api import cameras
    from gorgona.camera import discovery, onboarding

    path = "/api/cameras/setup/" + action
    monkeypatch.setattr(onboarding, "discover", lambda: [])
    monkeypatch.setattr(discovery, "find_sources", lambda: discovery.Results([], [], 1))
    response = await _request(api, path, method="POST", headers=OWNER, payload={})
    assert response.status_code == 403
    monkeypatch.setattr(cameras, "local_request", lambda request: True)
    assert (await _request(api, path, method="POST", headers=OWNER, payload={})).status_code == 403
    monkeypatch.setattr(cameras.DashboardAuth, "is_owner", lambda auth, request: True)
    allowed = await _request(api, path, method="POST", headers=OWNER, payload={})
    expected = {"devices": []} if action == "find" else {
        "devices": [], "interfaces": 1, "unavailable": [], "incomplete": 0, "cable_id": ""
    }
    assert allowed.status_code == 200 and allowed.json() == expected


async def test_direct_cable_requires_local_owner_and_no_client_address(api, monkeypatch):
    from gorgona.api import cameras

    path = "/api/cameras/setup/cable"
    data = {"action": "apply", "confirm": True, "cable_id": "12345678-abcd-abcd-abcd-abcdef012345"}
    calls = []
    monkeypatch.setattr(cameras.cable, "setup", lambda g, a: calls.append(a) or {"host": "test"})

    async def post(body):
        return (await _request(api, path, method="POST", headers=OWNER, payload=body)).status_code

    assert await post(data) == 403
    monkeypatch.setattr(cameras, "local_request", lambda request: True)
    assert await post(data) == 403
    monkeypatch.setattr(cameras.DashboardAuth, "is_owner", lambda auth, request: True)
    for extra in ({"host": "10.0.0.2"}, {"action": "change"}, {"confirm": False},
                  {"cable_id": "1; echo nope"}):
        assert await post({**data, **extra}) in (400, 422)
    assert calls == []
    assert await post(data) == 200 and calls == [True]
    missing = await _request(api, "/api/cameras/entrance/password", method="POST",
                             headers=OWNER, payload={"authorization": "not-in-response"})
    assert missing.status_code == 422
    assert "not-in-response" not in str(missing.json())


async def test_discover_one_slot_and_reject_invalid_range(api: Any, control: Controller) -> None:
    for first, count, status in [(6, 1, 200), (-1, 1, 422), (31, 2, 422)]:
        result = await _request(api, "/api/cameras/discover", method="POST", headers=OWNER,
                                payload={"host": "10.0.0.73", "first_channel": first,
                                         "max_channels": count})
        assert result.status_code == status
    assert len(control.calls) == 1 and control.calls[0][2]["first_channel"] == 6
