"""Changing who gets alerted is a write, not a read.

At read level any guest token - the kind handed out by QR code to a visitor - could silently
unsubscribe the owner's phone from notifications, and the owner would learn about it only by
never being alerted again.
"""

from __future__ import annotations

import inspect

from gorgona.api import server as server_mod


def route_source(name: str) -> str:
    src = inspect.getsource(server_mod.create_app)
    marker = f"def {name}("
    start = src.index(marker)
    rest = src[start:]
    # Up to the next decorator, i.e. the end of this handler.
    end = rest.find("    @app.")
    return rest if end == -1 else rest[:end]


def test_subscribe_requires_write_permission() -> None:
    assert "auth.require_write(" in route_source("push_subscribe")


def test_unsubscribe_requires_write_permission() -> None:
    body = route_source("push_unsubscribe")
    assert "auth.require_write(" in body
    assert "auth.require(request)" not in body


def test_a_paired_guest_may_manage_their_own_phone() -> None:
    """Subscribing is self-scoped, so a visitor can enable alerts on their own device.

    The CSRF and same-origin checks still run; what is relaxed is only the owner-rights
    requirement, without which nobody but the owner could ever receive notifications.
    """
    for name in ("push_subscribe", "push_unsubscribe"):
        assert "allow_guest=True" in route_source(name)


def test_reading_the_public_key_stays_at_read_level() -> None:
    """The VAPID public key is public by definition; it must not demand write rights."""
    body = route_source("push_vapid_key")
    assert "auth.require(request)" in body
    assert "require_write" not in body


def test_remote_phones_can_reach_the_pairing_routes() -> None:
    """A phone outside the house must be able to turn notifications on.

    A service worker only registers on a secure origin, and the HTTPS listener is the only
    one, so blocking these at the remote boundary made the feature unreachable by design.
    """
    from gorgona.service import remote

    source = inspect.getsource(remote)
    for route in ("/api/push/vapid-key", "/api/push/subscribe", "/api/push/unsubscribe"):
        assert route in source, f"{route} must pass the remote boundary"


def test_the_api_can_store_its_notifier() -> None:
    """ApiState uses slots, so the notifier needs a declared field.

    The earlier code assigned state._webpush on the fly, which raised AttributeError on the
    first request and made every push endpoint return 500.
    """
    from gorgona.api.state import ApiState

    state = ApiState(config=None, paths=None, store=None, hub=None)
    state.webpush = object()  # must not raise
    assert state.webpush is not None
