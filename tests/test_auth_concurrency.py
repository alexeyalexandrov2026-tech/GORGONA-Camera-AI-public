"""DashboardAuth under concurrent use: guest lookups never race the guest list's mutations."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from gorgona.api import auth as auth_mod
from gorgona.api.auth import DashboardAuth


def _request(bearer: str) -> Request:
    return Request({
        "type": "http", "method": "GET", "path": "/api/status", "query_string": b"",
        "headers": [(b"authorization", f"Bearer {bearer}".encode())],
        "client": ("192.0.2.10", 5000), "server": ("testserver", 80), "scheme": "http",
    })


def test_guest_lookups_do_not_race_create_and_revoke(tmp_path: Path) -> None:
    auth = DashboardAuth("master-key", tmp_path)
    _, secret = auth.create_guest_token("phone")
    errors: list[BaseException] = []
    stop = threading.Event()

    def churn() -> None:
        try:
            while not stop.is_set():
                ids = [auth.create_guest_token(f"d{i}")[0] for i in range(20)]
                for token_id in ids:
                    auth.revoke_guest_token(token_id)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    def look_up() -> None:
        try:
            while not stop.is_set():
                auth.require(_request(secret))  # the phone's own, valid code
                with pytest.raises(HTTPException):
                    auth.require(_request("not-a-code"))
        except BaseException as exc:
            errors.append(exc)

    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)  # switch threads as often as possible to expose the race
    try:
        threads = [threading.Thread(target=churn) for _ in range(2)]
        threads += [threading.Thread(target=look_up) for _ in range(4)]
        for t in threads:
            t.start()
        time.sleep(1.5)
        stop.set()
        for t in threads:
            t.join(10)
    finally:
        sys.setswitchinterval(old)
    assert errors == []


def test_failed_attempt_book_evicts_quiet_peers_instead_of_forgetting_everyone(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth_mod, "MAX_FAILED_PEERS", 3)
    auth = DashboardAuth("master-key")
    auth._failed = {"guesser": [time.monotonic()] * 4}
    for i in range(5):
        auth._failed[f"quiet{i}"] = [time.monotonic() - 50 + i]
    # One more failure from the guesser pushes the book over the limit.
    request = Request({
        "type": "http", "method": "POST", "path": "/api/session", "query_string": b"",
        "headers": [], "client": ("guesser", 1), "server": ("testserver", 80), "scheme": "http",
    })
    from fastapi import Response

    with pytest.raises(HTTPException) as err:
        auth.login(request, Response(), "wrong")
    assert err.value.status_code == 401
    assert len(auth._failed) == 3
    assert len(auth._failed["guesser"]) == 5, "the active guesser keeps its count"
    with pytest.raises(HTTPException) as blocked:
        auth.login(request, Response(), "master-key")
    assert blocked.value.status_code == 429
