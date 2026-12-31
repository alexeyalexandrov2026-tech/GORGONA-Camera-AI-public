"""Telegram alert provider (bot API). Sends a photo with caption when a snapshot is available,
otherwise a text message. Token/chat id come from the environment (never logged).
"""

from __future__ import annotations

import requests

from ..config.secrets import get_secret
from ..obs.logging import get_logger
from .base import AlertPayload, PermanentDeliveryError, permanent_http

log = get_logger("ALERT", "gorgona.alert.telegram")


class TelegramNotifier:
    name = "telegram"

    def __init__(self, enabled: bool = False) -> None:
        self._enabled = enabled
        self._token = get_secret("TELEGRAM_BOT_TOKEN")
        self._chat = get_secret("TELEGRAM_CHAT_ID")

    def enabled(self) -> bool:
        return self._enabled and bool(self._token) and bool(self._chat)

    def send(self, payload: AlertPayload) -> None:
        base = f"https://api.telegram.org/bot{self._token}"
        text = f"*{_md(payload.title)}*\n{_md(payload.body)}"
        if payload.snapshot_jpeg:
            r = requests.post(
                f"{base}/sendPhoto",
                data={"chat_id": self._chat, "caption": text, "parse_mode": "Markdown"},
                files={"photo": ("event.jpg", payload.snapshot_jpeg, "image/jpeg")},
                timeout=15,
            )
        else:
            r = requests.post(
                f"{base}/sendMessage",
                data={"chat_id": self._chat, "text": text, "parse_mode": "Markdown"},
                timeout=15,
            )
        if r.status_code != 200:
            # A wrong token or chat stays wrong; a timeout or rate limit is worth another try.
            error = PermanentDeliveryError if permanent_http(r.status_code) else RuntimeError
            raise error(f"telegram HTTP {r.status_code}")


def _md(s: str) -> str:
    for ch in ("_", "*", "`", "["):
        s = s.replace(ch, "\\" + ch)
    return s
