"""Paired devices: one code per phone, revocable one at a time, stored as digests.

A household shares personal access links. The file on disk must not be replayable as a
credential, revoking one phone must not disturb the others, and new links must have no expiry.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

from gorgona.api.auth import MAX_GUEST_TOKENS, DashboardAuth, _digest


@pytest.fixture
def auth(tmp_path: Path) -> DashboardAuth:
    return DashboardAuth("admin-token", tmp_path)


def test_each_device_gets_its_own_code(auth: DashboardAuth) -> None:
    _, first = auth.create_guest_token("Alex phone")
    _, second = auth.create_guest_token("Kids tablet")
    assert first != second
    assert auth._match_guest(first) is not None
    assert auth._match_guest(second) is not None


def test_names_and_dates_are_listed_for_the_owner(auth: DashboardAuth) -> None:
    auth.create_guest_token("Alex phone")
    auth.create_guest_token("Kids tablet")
    listed = auth.list_guest_tokens()
    assert [d["name"] for d in listed] == ["Alex phone", "Kids tablet"]
    assert all(d["created"] and d["expires"] == 0 for d in listed)


def test_revoking_one_device_leaves_the_others_working(auth: DashboardAuth) -> None:
    keep_id, keep = auth.create_guest_token("Alex phone")
    drop_id, drop = auth.create_guest_token("Lost phone")

    assert auth.revoke_guest_token(drop_id) is True
    assert auth._match_guest(drop) is None, "a revoked phone must lose access immediately"
    assert auth._match_guest(keep) is not None, "revoking one must not affect the rest"
    assert [d["id"] for d in auth.list_guest_tokens()] == [keep_id]


def test_revoking_something_that_is_not_there_is_reported(auth: DashboardAuth) -> None:
    assert auth.revoke_guest_token("nope") is False


def test_the_secret_is_never_written_to_disk(auth: DashboardAuth, tmp_path: Path) -> None:
    """The whole point of storing digests: the file must be useless if it leaks."""
    _, secret = auth.create_guest_token("Alex phone")
    stored = (tmp_path / "guest_tokens.json").read_text(encoding="utf-8")
    assert secret not in stored
    assert _digest(secret) in stored


def test_an_expired_code_stops_working_and_disappears(auth: DashboardAuth) -> None:
    _, secret = auth.create_guest_token("Holiday guest", ttl_days=1)
    entry = next(iter(auth.guests.values()))
    entry.expires = time.time() - 1  # yesterday

    assert auth._match_guest(secret) is None
    assert auth.list_guest_tokens() == [], "expired entries should not linger in the list"


def test_using_a_code_records_when_it_was_last_seen(auth: DashboardAuth) -> None:
    _, secret = auth.create_guest_token("Alex phone")
    assert auth.list_guest_tokens()[0]["last_seen"] is None
    auth._match_guest(secret)
    assert auth.list_guest_tokens()[0]["last_seen"] is not None


def test_a_wrong_code_matches_nothing(auth: DashboardAuth) -> None:
    auth.create_guest_token("Alex phone")
    assert auth._match_guest("not-a-real-code") is None
    assert auth._match_guest("") is None


def test_the_list_cannot_grow_without_bound(auth: DashboardAuth) -> None:
    for i in range(MAX_GUEST_TOKENS):
        auth.create_guest_token(f"device {i}")
    with pytest.raises(HTTPException) as err:
        auth.create_guest_token("one too many")
    assert err.value.status_code == 409


def test_devices_paired_by_an_older_build_keep_working(tmp_path: Path) -> None:
    """Older versions stored bare secrets; nobody should have to re-pair their phone."""
    legacy_secret = "legacy-secret-value"
    (tmp_path / "guest_tokens.json").write_text(json.dumps([legacy_secret]), encoding="utf-8")

    auth = DashboardAuth("admin-token", tmp_path)
    assert auth._match_guest(legacy_secret) is not None

    rewritten = (tmp_path / "guest_tokens.json").read_text(encoding="utf-8")
    assert legacy_secret not in rewritten, "migration must not write the plain secret back"


def test_codes_survive_a_restart(auth: DashboardAuth, tmp_path: Path) -> None:
    token_id, secret = auth.create_guest_token("Alex phone")
    reopened = DashboardAuth("admin-token", tmp_path)
    assert reopened._match_guest(secret) is not None
    assert [d["id"] for d in reopened.list_guest_tokens()] == [token_id]


def test_default_link_remains_valid_twenty_years_later(auth, tmp_path, monkeypatch) -> None:
    _, secret = auth.create_guest_token("Permanent link")
    later = time.time() + 20 * 365 * 86400
    monkeypatch.setattr("gorgona.api.auth.time.time", lambda: later)
    reopened = DashboardAuth("admin-token", tmp_path)
    assert reopened._match_guest(secret) is not None
    assert reopened.list_guest_tokens()[0]["expires"] == 0


def test_failed_save_does_not_issue_an_unpersisted_link(auth, monkeypatch) -> None:
    def fail():
        raise OSError("disk unavailable")
    monkeypatch.setattr(auth, "_save_guests", fail)
    with pytest.raises(HTTPException) as error:
        auth.create_guest_token("Never issued")
    assert error.value.status_code == 503
    assert not auth.guests


def test_failed_revoke_preserves_the_credential_and_session(auth, monkeypatch) -> None:
    identifier, secret = auth.create_guest_token("Keep access")
    cookie = _login(auth, secret)
    def fail():
        raise OSError("disk unavailable")
    monkeypatch.setattr(auth, "_save_guests", fail)
    with pytest.raises(HTTPException) as error:
        auth.revoke_guest_token(identifier)
    assert error.value.status_code == 503
    assert auth._match_guest(secret) is not None
    assert cookie in auth.sessions


def _open(auth: DashboardAuth, secret: str) -> tuple[str, dict[str, object]]:
    """Log in like a phone would; returns its session cookie and the answer it was sent."""
    from starlette.requests import Request
    from starlette.responses import Response

    request = Request({"type": "http", "method": "POST", "path": "/api/session", "scheme": "https",
                       "query_string": b"", "server": ("gorgona", 443),
                       "client": ("198.51.100.7", 5000), "headers": [(b"host", b"gorgona")]})
    response = Response()
    answer = auth.login(request, response, secret)
    cookie = response.headers["set-cookie"]
    return cookie.split(";", 1)[0].split("=", 1)[1], answer


def _login(auth: DashboardAuth, secret: str) -> str:
    return _open(auth, secret)[0]


def test_the_phone_is_told_whether_the_key_it_used_is_one_it_may_keep(
    auth: DashboardAuth,
) -> None:
    """A phone remembers its pairing code and signs itself in; the owner's key it forgets."""
    _, secret = auth.create_guest_token("Alex phone")
    assert _open(auth, secret)[1]["guest"] is True
    assert _open(auth, "admin-token")[1]["guest"] is False


def test_a_paired_phone_stays_signed_in_for_a_month(auth: DashboardAuth) -> None:
    """It is carried in a pocket and opened days apart; a daily key prompt is the bug."""
    _, secret = auth.create_guest_token("Alex phone")
    cookie = _login(auth, secret)
    assert auth.sessions[cookie].expires - time.monotonic() > 29 * 86400


def test_revoking_a_code_ends_the_sessions_it_opened(auth: DashboardAuth) -> None:
    drop_id, drop = auth.create_guest_token("Lost phone")
    _, keep = auth.create_guest_token("Alex phone")
    dropped = _login(auth, drop)
    kept = _login(auth, keep)
    admin = _login(auth, "admin-token")
    assert {dropped, kept, admin} <= set(auth.sessions)

    auth.revoke_guest_token(drop_id)

    assert dropped not in auth.sessions, "the revoked phone is cut off at once"
    assert kept in auth.sessions and admin in auth.sessions
    assert auth.sessions[kept].is_admin is False
    assert auth.sessions[admin].guest_id is None
