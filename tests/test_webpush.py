"""Web Push delivery: bounded, shared, and quiet about endpoints the browser threw away.

The failure that motivates most of this: ``send`` runs on the one alert-dispatch thread, so a
push service that accepts a connection and never answers would hold up every later alert -
including the one about a person in the garden.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import gorgona.alerting.webpush as wp_mod
from gorgona.alerting.webpush import (
    MAX_SUBSCRIPTIONS,
    PUSH_TTL_S,
    SEND_TIMEOUT_S,
    WebPushNotifier,
    push_headers,
)
from gorgona.core.types import Event, EventType, Severity


@pytest.fixture
def notifier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WebPushNotifier:
    """A notifier whose key generation is real but whose network calls are not."""
    monkeypatch.setattr(wp_mod, "webpush", lambda **kw: SimpleNamespace(status_code=201))
    return WebPushNotifier(tmp_path)


def payload() -> Any:
    event = SimpleNamespace(event_id="e1", camera_id="backyard")
    return SimpleNamespace(title="HIGH - Person detected", body="Camera: Backyard", event=event)


def sub(endpoint: str) -> dict[str, Any]:
    return {"endpoint": endpoint, "keys": {"p256dh": "x", "auth": "y"}}


# --- delivery is bounded ------------------------------------------------------------------
def test_every_send_carries_a_timeout(notifier: WebPushNotifier, monkeypatch) -> None:
    """Without this, one unresponsive push service stalls all later alerts."""
    seen: list[Any] = []
    monkeypatch.setattr(wp_mod, "webpush",
                        lambda **kw: seen.append(kw) or SimpleNamespace(status_code=201))
    notifier.add_subscription(sub("https://fcm.googleapis.com/1"))

    notifier.send(payload())

    assert seen and seen[0]["timeout"] == SEND_TIMEOUT_S


def test_a_push_waits_for_an_unreachable_phone_and_replaces_its_copy(
        notifier: WebPushNotifier, monkeypatch) -> None:
    """TTL 0 (the library default) let the push service drop an alert for a phone that was
    briefly out of coverage; Topic lets a resent copy replace the first instead of repeating."""
    seen: list[Any] = []
    monkeypatch.setattr(wp_mod, "webpush",
                        lambda **kw: seen.append(kw) or SimpleNamespace(status_code=201))
    notifier.add_subscription(sub("https://fcm.googleapis.com/2"))
    ev = Event("backyard", "Backyard", EventType.PERSON_DETECTED, Severity.HIGH, 1)
    notifier.send(SimpleNamespace(title="t", body="b", event=ev))  # type: ignore[arg-type]
    assert seen[0]["ttl"] == PUSH_TTL_S > 0
    assert seen[0]["headers"]["Urgency"] == "high"
    topic = push_headers(SimpleNamespace(event=ev))["Topic"]  # type: ignore[arg-type]
    assert seen[0]["headers"]["Topic"] == topic and len(topic) <= 32


def test_one_failing_phone_does_not_stop_the_others(notifier: WebPushNotifier, monkeypatch) -> None:
    delivered: list[str] = []

    def flaky(**kw: Any) -> None:
        endpoint = kw["subscription_info"]["endpoint"]
        if endpoint.endswith("broken"):
            raise OSError("timed out")
        delivered.append(endpoint)
        return SimpleNamespace(status_code=201)

    monkeypatch.setattr(wp_mod, "webpush", flaky)
    notifier.add_subscription(sub("https://fcm.googleapis.com/broken"))
    notifier.add_subscription(sub("https://fcm.googleapis.com/good"))

    with pytest.raises(RuntimeError):
        notifier.send(payload())

    assert delivered == ["https://fcm.googleapis.com/good"]


def test_a_subscription_the_browser_discarded_is_dropped(
    notifier: WebPushNotifier, monkeypatch
) -> None:
    class Gone(Exception):
        response = SimpleNamespace(status_code=410)

    monkeypatch.setattr(wp_mod, "WebPushException", Gone)

    def gone(**kw: Any) -> None:
        raise Gone()

    monkeypatch.setattr(wp_mod, "webpush", gone)
    notifier.add_subscription(sub("https://fcm.googleapis.com/stale"))

    with pytest.raises(RuntimeError):
        notifier.send(payload())

    assert notifier.subscriptions == [], "410 means it is never coming back"


def test_a_transient_failure_keeps_the_subscription(notifier: WebPushNotifier, monkeypatch) -> None:
    class Busy(Exception):
        response = SimpleNamespace(status_code=503)

    monkeypatch.setattr(wp_mod, "WebPushException", Busy)

    def busy(**kw: Any) -> None:
        raise Busy()

    monkeypatch.setattr(wp_mod, "webpush", busy)
    notifier.add_subscription(sub("https://fcm.googleapis.com/1"))

    with pytest.raises(RuntimeError):
        notifier.send(payload())

    assert len(notifier.subscriptions) == 1, "a service outage must not unpair the phone"


# --- subscriptions are shared state -------------------------------------------------------
def test_a_phone_subscribing_elsewhere_is_seen_without_a_restart(
    tmp_path: Path, monkeypatch
) -> None:
    """The API and the dispatcher are separate objects over one file."""
    monkeypatch.setattr(wp_mod, "webpush", lambda **kw: SimpleNamespace(status_code=201))
    sender = WebPushNotifier(tmp_path)
    api_side = WebPushNotifier(tmp_path)

    assert sender.enabled() is False
    api_side.add_subscription(sub("https://fcm.googleapis.com/new-phone"))

    assert sender.enabled() is True, "the sender must pick up a subscription made through the API"


def test_neither_side_overwrites_the_other(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(wp_mod, "webpush", lambda **kw: SimpleNamespace(status_code=201))
    first = WebPushNotifier(tmp_path)
    second = WebPushNotifier(tmp_path)

    first.add_subscription(sub("https://fcm.googleapis.com/a"))
    second.add_subscription(sub("https://fcm.googleapis.com/b"))

    stored = json.loads((tmp_path / "webpush_subs.json").read_text(encoding="utf-8"))
    assert {s["endpoint"] for s in stored} == {"https://fcm.googleapis.com/a", "https://fcm.googleapis.com/b"}


def test_the_same_phone_is_not_registered_twice(notifier: WebPushNotifier) -> None:
    notifier.add_subscription(sub("https://fcm.googleapis.com/1"))
    notifier.add_subscription(sub("https://fcm.googleapis.com/1"))
    assert len(notifier.subscriptions) == 1


def test_the_list_cannot_grow_without_bound(notifier: WebPushNotifier) -> None:
    for i in range(MAX_SUBSCRIPTIONS + 5):
        notifier.add_subscription(sub(f"https://fcm.googleapis.com/{i}"))
    assert len(notifier.subscriptions) == MAX_SUBSCRIPTIONS


def test_a_subscription_without_an_endpoint_is_ignored(notifier: WebPushNotifier) -> None:
    notifier.add_subscription({"keys": {}})
    assert notifier.subscriptions == []


# --- keys ---------------------------------------------------------------------------------
def test_the_signing_key_is_generated_once_and_reused(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(wp_mod, "webpush", lambda **kw: SimpleNamespace(status_code=201))
    first = WebPushNotifier(tmp_path)
    second = WebPushNotifier(tmp_path)
    assert first.vapid_public_key == second.vapid_public_key
    assert first.vapid_private_key.startswith("-----BEGIN")


@pytest.mark.parametrize("reload_key", [False, True])
def test_stored_pem_key_signs_with_the_real_push_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reload_key: bool,
) -> None:
    """Exercise real VAPID signing; replace only the outbound transport."""
    import pywebpush
    from py_vapid import Vapid

    delivered: list[dict[str, Any]] = []

    class Transport:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def send(self, data: str, headers: dict[str, str], **kwargs: Any) -> Any:
            assert Vapid.verify(headers["Authorization"])
            delivered.append(json.loads(data))
            return SimpleNamespace(status_code=201)

    monkeypatch.setattr(pywebpush, "WebPusher", Transport)
    monkeypatch.setattr(wp_mod, "webpush", pywebpush.webpush)
    sender = WebPushNotifier(tmp_path)
    original_key = (tmp_path / "vapid.json").read_bytes()
    sender.add_subscription(sub("https://fcm.googleapis.com/phone"))
    if reload_key:
        sender = WebPushNotifier(tmp_path)

    sender.send(payload())

    assert delivered == [{"title": payload().title, "body": payload().body,
                          "event_id": "e1", "camera_id": "backyard"}]
    assert (tmp_path / "vapid.json").read_bytes() == original_key


def test_the_contact_claim_is_a_usable_uri() -> None:
    """Push services reject an unroutable sub claim outright (RFC 8292)."""
    assert wp_mod.VAPID_CONTACT.startswith(("mailto:", "https:"))
    assert "localhost" not in wp_mod.VAPID_CONTACT


def test_nothing_is_sent_when_no_phone_is_paired(notifier: WebPushNotifier, monkeypatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(wp_mod, "webpush", lambda **kw: calls.append(kw))
    with pytest.raises(RuntimeError):
        notifier.send(payload())
    assert calls == []


def test_no_dependency_does_not_claim_to_register(tmp_path, monkeypatch):
    monkeypatch.setattr(wp_mod, "webpush", None)
    phone = WebPushNotifier(tmp_path)
    phone.report_health()
    assert phone.add_subscription(sub("https://fcm.googleapis.com/1")) is False


def test_push_refusal_and_storage_failure_are_visible(notifier, monkeypatch):
    monkeypatch.setattr(wp_mod, "MAX_SUBSCRIPTIONS", 1)
    assert notifier.add_subscription(sub("https://fcm.googleapis.com/1")) is True
    assert notifier.add_subscription(sub("https://fcm.googleapis.com/2")) is False
    monkeypatch.setattr(Path, "replace", lambda *args: (_ for _ in ()).throw(OSError()))
    with pytest.raises(OSError):
        notifier.remove_subscription("https://fcm.googleapis.com/1")
    assert len(notifier.delivery_targets()) == 1


def test_revoked_device_cannot_receive_queued_push(notifier: WebPushNotifier) -> None:
    phone = sub("https://fcm.googleapis.com/phone")
    phone["guest_id"] = "device"
    tokens = notifier.subs_file.with_name("guest_tokens.json")
    tokens.write_text('[{"token_id":"device","expires":0}]', "utf-8")
    assert notifier.add_subscription(phone)
    assert notifier.enabled()
    tokens.write_text("[]", "utf-8")
    assert not notifier.enabled()
    with pytest.raises(ValueError):
        notifier.add_subscription({"endpoint": phone["endpoint"]})


def test_mismatched_vapid_keys_preserve_previous_file(notifier: WebPushNotifier) -> None:
    path = notifier.vapid_file
    keys = json.loads(path.read_text("utf-8"))
    keys["public_key"] = "wrong"
    path.write_text(json.dumps(keys), "utf-8")
    fresh = WebPushNotifier(path.parent)
    assert fresh.vapid_public_key != notifier.vapid_public_key
    saved = next(path.parent.glob("vapid.invalid-*"))
    assert json.loads(saved.read_text("utf-8")) == keys
