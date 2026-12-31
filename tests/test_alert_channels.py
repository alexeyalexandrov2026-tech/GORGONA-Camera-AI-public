"""Email, webhook and Telegram alerts, and the LAN helpers of the network service.

Settings come from the environment (config\\.env), so they are set with monkeypatch.setenv. The
SMTP server, the HTTP endpoints and PowerShell are replaced at their call sites - nothing leaves
the machine.
"""

from __future__ import annotations

import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gorgona.alerting import email_webhook, telegram
from gorgona.alerting.base import AlertPayload
from gorgona.alerting.email_webhook import EmailNotifier, WebhookNotifier
from gorgona.alerting.telegram import TelegramNotifier, _md
from gorgona.core.types import Event, EventType, Severity
from gorgona.service import network


def payload(snapshot: bytes | None = None) -> AlertPayload:
    ev = Event(camera_id="drive", camera_name="Driveway", type=EventType.PERSON_DETECTED,
               severity=Severity.HIGH, started_wall_ms=1_700_000_000_000)
    return AlertPayload(event=ev, snapshot_jpeg=snapshot, title="Person on Driveway",
                        body="a person in a red top")


class _Answer:
    def __init__(self, status: int = 200, text: str = "ok") -> None:
        self.status_code, self.text = status, text


# -- email ---------------------------------------------------------------------------------------
class _Smtp:
    instances: list[_Smtp] = []

    def __init__(self, host: str, port: int, timeout: float) -> None:
        self.address, self.calls, self.sent = (host, port), [], []
        self.fail_tls = False
        _Smtp.instances.append(self)

    def __enter__(self) -> _Smtp:
        return self

    def __exit__(self, *exc: object) -> None:
        self.calls.append("quit")

    def ehlo(self) -> None:
        self.calls.append("ehlo")

    def starttls(self, *, context=None) -> None:
        if self.fail_tls:
            import smtplib
            raise smtplib.SMTPException("no TLS")
        self.calls.append("starttls")

    def login(self, user: str, password: str) -> None:
        self.calls.append(f"login:{user}")

    def send_message(self, message: Any) -> None:
        self.sent.append(message)


@pytest.fixture
def smtp(monkeypatch: pytest.MonkeyPatch) -> type[_Smtp]:
    _Smtp.instances = []
    monkeypatch.setattr(email_webhook.smtplib, "SMTP", _Smtp)
    for key, value in {"SMTP_HOST": "mail.example", "SMTP_PORT": "2525",
                       "SMTP_USERNAME": "me@example", "SMTP_PASSWORD": "pw",
                       "SMTP_TO": "owner@example"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("SMTP_FROM", raising=False)
    return _Smtp


def test_email_needs_to_be_switched_on_and_to_know_where_to_send(
    smtp: type[_Smtp], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert EmailNotifier(enabled=True).enabled()
    assert not EmailNotifier(enabled=False).enabled()
    monkeypatch.delenv("SMTP_TO")
    assert not EmailNotifier(enabled=True).enabled()


def test_an_email_carries_the_alert_and_its_picture(smtp: type[_Smtp]) -> None:
    EmailNotifier(enabled=True).send(payload(snapshot=b"\xff\xd8jpeg"))
    server = smtp.instances[0]
    assert server.address == ("mail.example", 2525)
    assert server.calls == ["ehlo", "starttls", "ehlo", "login:me@example", "quit"]
    message = server.sent[0]
    assert message["Subject"] == "Person on Driveway"
    assert message["From"] == "me@example", "the sender defaults to the login"
    assert message["To"] == "owner@example"
    attachments = list(message.iter_attachments())
    assert [a.get_filename() for a in attachments] == ["event.jpg"]


def test_a_server_without_tls_gets_no_credentials_or_email(smtp: type[_Smtp],
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    original = _Smtp.__init__

    def no_tls(self: _Smtp, *args: Any, **kwargs: Any) -> None:
        original(self, *args, **kwargs)
        self.fail_tls = True

    monkeypatch.setattr(_Smtp, "__init__", no_tls)
    with pytest.raises(email_webhook.smtplib.SMTPException):
        EmailNotifier(enabled=True).send(payload())
    server = smtp.instances[0]
    assert "starttls" not in server.calls
    assert not any(c.startswith("login") for c in server.calls), "no password, no login"
    assert server.sent == []


# -- webhook -------------------------------------------------------------------------------------
def test_a_webhook_gets_the_alert_as_json(monkeypatch: pytest.MonkeyPatch) -> None:
    posted: list[dict[str, Any]] = []
    monkeypatch.setenv("WEBHOOK_URL", "https://hooks.example/abc")
    monkeypatch.setattr(email_webhook.requests, "post",
                        lambda url, json, timeout, allow_redirects:
                        posted.append({"url": url, **json})
                        or _Answer())
    hook = WebhookNotifier(enabled=True)
    assert hook.enabled()
    hook.send(payload())
    assert posted[0]["url"] == "https://hooks.example/abc"
    assert posted[0]["title"] == "Person on Driveway"
    assert posted[0]["event"]["camera_id"] == "drive"


def test_a_webhook_that_answers_an_error_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WEBHOOK_URL", "https://hooks.example/abc")
    monkeypatch.setattr(email_webhook.requests, "post",
                        lambda url, json, timeout, allow_redirects: _Answer(502))
    with pytest.raises(RuntimeError, match="502"):
        WebhookNotifier(enabled=True).send(payload())


def test_a_webhook_without_an_address_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WEBHOOK_URL", raising=False)
    assert not WebhookNotifier(enabled=True).enabled()


# -- Telegram ------------------------------------------------------------------------------------
@pytest.fixture
def bot(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    posted: list[dict[str, Any]] = []
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")

    def post(url: str, data: dict[str, Any], timeout: float,
             files: dict[str, Any] | None = None) -> _Answer:
        posted.append({"url": url, "data": data, "files": files})
        return _Answer()

    monkeypatch.setattr(telegram.requests, "post", post)
    return posted


def test_telegram_sends_a_photo_when_there_is_one(bot: list[dict[str, Any]]) -> None:
    TelegramNotifier(enabled=True).send(payload(snapshot=b"jpeg"))
    assert bot[0]["url"] == "https://api.telegram.org/bot123:abc/sendPhoto"
    assert bot[0]["data"]["chat_id"] == "42"
    assert bot[0]["files"]["photo"][1] == b"jpeg"


def test_telegram_sends_text_otherwise(bot: list[dict[str, Any]]) -> None:
    TelegramNotifier(enabled=True).send(payload())
    assert bot[0]["url"].endswith("/sendMessage")
    assert bot[0]["data"]["text"].startswith("*Person on Driveway*")


def test_telegram_refusing_raises(bot: list[dict[str, Any]],
                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telegram.requests, "post", lambda *a, **k: _Answer(403, "Forbidden"))
    with pytest.raises(RuntimeError, match="403"):
        TelegramNotifier(enabled=True).send(payload())


def test_telegram_needs_a_token_and_a_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    assert not TelegramNotifier(enabled=True).enabled()


def test_markdown_characters_in_a_message_are_escaped() -> None:
    """A camera called back_yard must not turn the rest of the alert italic."""
    assert _md("back_yard *car* `x` [a]") == "back\\_yard \\*car\\* \\`x\\` \\[a]"


# -- the network service ---------------------------------------------------------------------------
def test_only_private_addresses_of_working_interfaces_are_offered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def addr(ip: str, family: int = socket.AF_INET) -> SimpleNamespace:
        return SimpleNamespace(family=family, address=ip)

    monkeypatch.setattr(network.psutil, "net_if_stats", lambda: {
        "Wi-Fi": SimpleNamespace(isup=True), "Ethernet": SimpleNamespace(isup=False),
        "Loopback": SimpleNamespace(isup=True), "VPN": SimpleNamespace(isup=True)})
    monkeypatch.setattr(network.psutil, "net_if_addrs", lambda: {
        "Wi-Fi": [addr("10.0.0.21"), addr("fe80::1", socket.AF_INET6)],
        "Ethernet": [addr("192.168.1.5")],        # down
        "Loopback": [addr("127.0.0.1")],
        "VPN": [addr("169.254.3.3"), addr("8.8.8.8")],  # link-local, public
        "Ghost": [addr("10.9.9.9")],               # no stats: skipped
    })
    assert network.lan_addresses() == [{"interface": "Wi-Fi", "address": "10.0.0.21"}]


def test_the_firewall_rule_is_asked_of_powershell_for_this_install(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ran: list[list[str]] = []

    def run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        ran.append(cmd)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(network.subprocess, "run", run)
    network.configure_firewall(tmp_path, 8765, True)
    cmd = ran[0]
    assert cmd[0] == "powershell.exe"
    assert cmd[cmd.index("-Mode") + 1] == "enable"
    assert cmd[cmd.index("-Port") + 1] == "8765"
    assert cmd[cmd.index("-Program") + 1] == str(tmp_path / "runtime/pythonw.exe")
    network.configure_firewall(tmp_path, 8765, False)
    assert ran[1][ran[1].index("-Mode") + 1] == "disable"


def test_a_refused_firewall_change_is_an_error(monkeypatch: pytest.MonkeyPatch,
                                               tmp_path: Path) -> None:
    monkeypatch.setattr(network.subprocess, "run",
                        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 1))
    with pytest.raises(OSError, match="Administrator"):
        network.configure_firewall(tmp_path, 8765, True)


@pytest.mark.parametrize("recipient", [True, False])
@pytest.mark.parametrize("code", [450, 550])
def test_smtp_retries_only_temporary_errors(smtp, monkeypatch, recipient, code) -> None:
    import smtplib

    def refuse(*args):
        if recipient:
            raise smtplib.SMTPRecipientsRefused({"owner@example": (code, b"refused")})
        raise smtplib.SMTPSenderRefused(code, b"refused", "sender@example")

    monkeypatch.setattr(smtp, "send_message", refuse)
    expected = smtplib.SMTPException if code == 450 else email_webhook.PermanentDeliveryError
    with pytest.raises(expected):
        EmailNotifier(enabled=True).send(payload(snapshot=None))
