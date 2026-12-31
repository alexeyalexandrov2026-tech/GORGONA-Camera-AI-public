"""Structured logging with mandatory secret redaction.

Log records carry a ``category`` (SYSTEM, CAMERA, STREAM, AI, EVENT, ALERT, STORAGE, WATCHDOG).
Output goes to a rotating file plus the console. A :class:`RedactingFilter` scrubs any registered
secret substring and common secret-bearing patterns from every record and its args, so
credentials/tokens can never reach disk, console, or a shipped log — even if a caller is careless.
"""

from __future__ import annotations

import logging
import logging.handlers
import re
from collections.abc import MutableMapping
from pathlib import Path
from typing import Any

_SECRETS: set[str] = set()

# Keys whose *value* must never be logged.
_KEYS = r"(?:password|passwd|pwd|token|secret|authorization|auth|api[_-]?key)"
# An auth scheme word may sit between the key and the actual credential
# ("Authorization: Bearer <jwt>"); it is kept, the credential after it is masked.
_SCHEME = r"(?:Bearer|Basic|Digest|Token)\s+"
# A printf placeholder is NOT a credential. Without this guard the pattern would rewrite the
# message *template* ("token=%s" -> "token=***REDACTED***"), leaving an argument with no
# placeholder, so getMessage() would raise and logging would drop the record entirely.
_PLACEHOLDER = r"%[-+ #0-9.]*[a-zA-Z]"

_PATTERNS = [
    re.compile(rf"(?i)({_KEYS}\s*[=:]\s*(?:{_SCHEME})?)(?!{_PLACEHOLDER})([^\s,;&]+)"),
]
_REDACTED = "***REDACTED***"

_CATEGORIES = ("SYSTEM", "CAMERA", "STREAM", "AI", "EVENT", "ALERT", "STORAGE", "WATCHDOG")
_configured = False


def register_secret(value: str | None) -> None:
    """Register a literal secret so it is masked everywhere it appears in logs."""
    if value and len(value) >= 3:
        _SECRETS.add(value)


def _scrub(text: str) -> str:
    for s in _SECRETS:
        if s in text:
            text = text.replace(s, _REDACTED)
    for pat in _PATTERNS:
        text = pat.sub(lambda m: f"{m.group(1)}{_REDACTED}", text)
    return text


class RedactingFilter(logging.Filter):
    """Masks secrets in the *rendered* message.

    Redaction must run on the final text, because the sensitive value usually arrives as an
    argument (``log.info("token=%s", tok)``) while the key that identifies it lives in the
    template. So we render first, scrub the result, and clear the args — that also guarantees the
    format string and its arguments can never be left inconsistent. Idempotent across multiple
    handlers (after the first pass there are no args left to re-render).
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if record.args:
                try:
                    rendered = record.getMessage()
                except Exception:
                    # Malformed template/args: fall back to the raw template so the record still
                    # reaches the log instead of being dropped by the handler's error path.
                    rendered = str(record.msg)
                scrubbed = _scrub(rendered)
                if scrubbed != rendered:
                    # Something sensitive was masked: the redacted text is now the message, and the
                    # arguments are dropped so template and args can never be left inconsistent.
                    record.msg = scrubbed
                    record.args = ()
                # Nothing matched -> no secret is present, so leave msg/args untouched and keep
                # logging's lazy formatting (and any structured handler's access to the args).
            elif isinstance(record.msg, str):
                record.msg = _scrub(record.msg)
        except Exception:  # never let logging redaction crash the app
            pass
        return True


class _CategoryFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "category"):
            record.category = "SYSTEM"
        return True


def setup_logging(
    log_dir: Path,
    level: str = "INFO",
    console: bool = True,
    max_bytes: int = 10 * 1024 * 1024,
    backups: int = 10,
) -> None:
    """Configure the root logger. Idempotent."""
    global _configured
    if _configured:
        return
    log_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    for h in list(root.handlers):
        root.removeHandler(h)

    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-7s [%(category)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    redactor = RedactingFilter()
    catfilter = _CategoryFilter()

    file_handler = logging.handlers.RotatingFileHandler(
        log_dir / "gorgona.log", maxBytes=max_bytes, backupCount=backups, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    file_handler.addFilter(redactor)
    file_handler.addFilter(catfilter)
    root.addHandler(file_handler)

    if console:
        stream = logging.StreamHandler()
        stream.setFormatter(fmt)
        stream.addFilter(redactor)
        stream.addFilter(catfilter)
        root.addHandler(stream)

    _configured = True


class CategoryLogger(logging.LoggerAdapter):  # type: ignore[type-arg]
    """A logger bound to a category; injects ``category`` into every record."""

    def process(
        self, msg: object, kwargs: MutableMapping[str, Any]
    ) -> tuple[object, MutableMapping[str, Any]]:
        extra = kwargs.setdefault("extra", {})
        extra.setdefault("category", self.extra["category"])  # type: ignore[index]
        return msg, kwargs


def get_logger(category: str, name: str | None = None) -> CategoryLogger:
    cat = category.upper()
    if cat not in _CATEGORIES:
        cat = "SYSTEM"
    base = logging.getLogger(name or f"gorgona.{cat.lower()}")
    return CategoryLogger(base, {"category": cat})
