"""SMTP email and generic webhook alert providers."""

from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage

import requests

from ..config.secrets import get_plain, get_secret
from ..obs.logging import get_logger
from .base import AlertPayload, PermanentDeliveryError, permanent_http

log = get_logger("ALERT", "gorgona.alert.emailwebhook")


class EmailNotifier:
    name = "email"

    def __init__(self, enabled: bool = False) -> None:
        self._enabled = enabled
        self._host = get_plain("SMTP_HOST")
        self._port = int(get_plain("SMTP_PORT", "587") or "587")
        self._user = get_plain("SMTP_USERNAME")
        self._password = get_secret("SMTP_PASSWORD")
        self._sender = get_plain("SMTP_FROM") or self._user
        self._to = get_plain("SMTP_TO")

    def enabled(self) -> bool:
        return self._enabled and bool(self._host) and bool(self._to)

    def send(self, payload: AlertPayload) -> None:
        msg = EmailMessage()
        msg["Subject"] = payload.title
        msg["From"] = self._sender
        msg["To"] = self._to
        msg.set_content(payload.body)
        if payload.snapshot_jpeg:
            msg.add_attachment(
                payload.snapshot_jpeg, maintype="image", subtype="jpeg", filename="event.jpg"
            )
        try:
            with smtplib.SMTP(self._host, self._port, timeout=20) as s:
                s.ehlo()
                s.starttls(context=ssl.create_default_context())
                s.ehlo()
                if self._user and self._password:
                    s.login(self._user, self._password)
                refused = s.send_message(msg)
        except smtplib.SMTPRecipientsRefused as exc:
            if any(400 <= code < 500 for code, _ in exc.recipients.values()):
                raise  # nobody accepted the message, no duplicates on retry
            raise PermanentDeliveryError(type(exc).__name__) from None
        except smtplib.SMTPResponseException as exc:
            if 400 <= exc.smtp_code < 500:
                raise
            raise PermanentDeliveryError(type(exc).__name__) from None
        if refused:
            # The others have it; resending would repeat it to them and still miss these.
            raise PermanentDeliveryError('SMTP refused a recipient')


class WebhookNotifier:
    name = "webhook"

    def __init__(self, enabled: bool = False) -> None:
        self._enabled = enabled
        self._url = get_secret("WEBHOOK_URL")

    def enabled(self) -> bool:
        return self._enabled and bool(self._url)

    def send(self, payload: AlertPayload) -> None:
        body = {
            "title": payload.title,
            "message": payload.body,
            "event": payload.event.to_dict(),
        }
        r = requests.post(self._url, json=body, timeout=15, allow_redirects=False)  # type: ignore[arg-type]
        if not 200 <= r.status_code < 300:
            error = PermanentDeliveryError if permanent_http(r.status_code) else RuntimeError
            raise error(f"webhook HTTP {r.status_code}")
