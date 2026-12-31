"""Notifier protocol and the shared alert payload."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from ..core.types import Event


class PermanentDeliveryError(RuntimeError):
    """The provider refused this alert in a way retrying cannot fix (bad credentials, rejected
    request, refused recipient). The delivery ends as ``failed`` at once instead of retrying for
    a day. Anything else a notifier raises is taken as transient and retried."""


def permanent_http(status: int) -> bool:
    """A client error that the same request will meet again (not timeouts or rate limits)."""
    return 400 <= status < 500 and status not in (408, 425, 429)


@dataclass(slots=True)
class AlertPayload:
    event: Event
    snapshot_jpeg: bytes | None
    title: str
    body: str


class Notifier(Protocol):
    name: str

    def enabled(self) -> bool: ...

    def send(self, payload: AlertPayload) -> None:
        """Deliver the alert. Raise on transient failure so the dispatcher can retry."""
        ...
