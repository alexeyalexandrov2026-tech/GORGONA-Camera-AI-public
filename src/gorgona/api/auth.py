"""Local bootstrap, paired browser sessions, and same-origin write protection."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import HTTPException, Request, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..obs.logging import get_logger

log = get_logger("SYSTEM", "gorgona.api.auth")

COOKIE = "gorgona_session"

# The dashboard loads only its own scripts and styles: no inline code, no third-party
# origins. A string that slips past escaping can then add markup but cannot run.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; "
    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
)


class SecurityHeaders:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def secure_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.extend(
                    [
                        (b"cache-control", b"no-store"),
                        (b"content-security-policy", CONTENT_SECURITY_POLICY.encode("ascii")),
                        (b"referrer-policy", b"no-referrer"),
                        (b"x-content-type-options", b"nosniff"),
                        (b"x-frame-options", b"DENY"),
                    ]
                )
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, secure_send)


def local_request(request: Request) -> bool:
    if request.scope.get("gorgona_remote"):
        return False
    try:
        peer = ipaddress.ip_address(request.client.host if request.client else "")
        hostname = request.url.hostname or ""
        return peer.is_loopback and hostname in ("127.0.0.1", "localhost", "::1")
    except ValueError:
        return False


@dataclass
class Session:
    csrf: str
    expires: float
    is_admin: bool = True
    guest_id: str | None = None  # the paired-device code this session was opened with


# A household hands these out one per phone, so the list has to stay readable and prunable:
# names to tell them apart, explicit administrator revocation, and a cap so
# repeated presses of "new code" cannot grow the file without bound.
GUEST_TOKEN_TTL_DAYS = 0  # New access links remain valid until the administrator revokes them.
# A phone must not be asked to sign in again every day; on iOS the app on the Home
# Screen cannot see what Safari remembered. Revoking a code still ends its sessions
# at once (revoke_guest_token).
SESSION_TTL_S = 30 * 86400
MAX_GUEST_TOKENS = 50


@dataclass
class GuestToken:
    """One paired device. The secret itself is never kept - only its digest."""

    token_id: str
    name: str
    digest: str
    created: float
    expires: float
    last_seen: float | None = None
    # The owner's own phone: signs in with the owner's rights, from anywhere. Made only at the
    # computer itself, and revoked like any other code - the master token never leaves the PC.
    owner: bool = False
    connection: Literal["internet", "lan", "control"] | None = None

    def is_valid(self, now: float) -> bool:
        return self.expires == 0 or self.expires > now

    def public(self) -> dict[str, object]:
        """What the dashboard may display: everything except anything that grants access."""
        return {
            "id": self.token_id,
            "name": self.name,
            "created": self.created,
            "expires": self.expires,
            "last_seen": self.last_seen,
            "owner": self.owner,
            "connection": self.connection,
        }


SIGNED_URL_TTL_S = 120
"""Lifetime of a signed media URL: long enough to hand to a player, short enough to be useless
once it has leaked into a history, a log or a Referer."""
MAX_FAILED_PEERS = 256


def _ct_eq(supplied: str | None, expected: str | None) -> bool:
    """Constant-time comparison of two secrets that may hold any Unicode.

    ``secrets.compare_digest`` raises TypeError for ``str`` arguments with non-ASCII characters,
    which turned a mistyped key such as "é" into an HTTP 500 instead of a 401 (and skipped the
    failed-attempt counter). Comparing the UTF-8 bytes has no such restriction.
    """
    if not supplied or not expected:
        return False
    return secrets.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def _digest(secret: str) -> str:
    """Tokens are 32 bytes of randomness, so a plain SHA-256 is the right strength here.

    A password KDF would only add cost: there is no low-entropy secret to protect against
    offline guessing. What matters is that the stored file cannot be replayed as a credential.
    """
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


class DashboardAuth:
    def __init__(self, token: str | None, data_dir: Path | None = None) -> None:
        self.token = token
        self.sessions: dict[str, Session] = {}
        self._lock = threading.Lock()
        self._failed: dict[str, list[float]] = {}
        self.guests: dict[str, GuestToken] = {}
        self.tokens_file = (data_dir / "guest_tokens.json") if data_dir else None
        # Signs short-lived media URLs. Per process on purpose: a restart voids every link.
        self._url_key = secrets.token_bytes(32)
        self._load_guests()

    # -- paired devices ------------------------------------------------------------------
    def _load_guests(self) -> None:
        if not self.tokens_file or not self.tokens_file.exists():
            return
        try:
            raw = json.loads(self.tokens_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.error("could not read paired devices (%s); starting with none", exc)
            return
        if isinstance(raw, list) and raw and isinstance(raw[0], str):
            # Older builds stored bare secrets. Keep those devices working by hashing what is
            # there, so nobody has to re-pair, and never write a plain secret back out.
            now = time.time()
            for secret in raw:
                entry = GuestToken(
                    token_id=secrets.token_hex(8),
                    name="Paired device",
                    digest=_digest(secret),
                    created=now,
                    expires=now + GUEST_TOKEN_TTL_DAYS * 86400 if GUEST_TOKEN_TTL_DAYS else 0,
                )
                self.guests[entry.token_id] = entry
            log.info("migrated %d paired device(s) to hashed storage", len(self.guests))
            self._save_guests()
            return
        for item in raw if isinstance(raw, list) else []:
            try:
                entry = GuestToken(**item)
            except TypeError:
                continue
            self.guests[entry.token_id] = entry

    def _save_guests(self) -> None:
        if not self.tokens_file:
            return
        payload = json.dumps([vars(g) for g in self.guests.values()], indent=2)
        tmp = self.tokens_file.with_suffix(".tmp")
        try:
            tmp.write_text(payload, encoding="utf-8")
            tmp.replace(self.tokens_file)
        except OSError as exc:
            log.error("could not save paired devices: %s", exc)
            raise

    def create_guest_token(
        self, name: str, ttl_days: int = GUEST_TOKEN_TTL_DAYS, *, owner: bool = False,
        connection: Literal["internet", "lan", "control"] | None = None,
    ) -> tuple[str, str]:
        """Pair a new device. Returns ``(token_id, secret)``; the secret is shown only now."""
        clean = (name or "").strip()[:60] or "Paired device"
        secret = secrets.token_urlsafe(32)
        now = time.time()
        entry = GuestToken(
            token_id=secrets.token_hex(8),
            name=clean,
            digest=_digest(secret),
            created=now,
            expires=now + ttl_days * 86400 if ttl_days else 0,
            owner=owner,
            connection=connection,
        )
        with self._lock:
            self._prune_guests(now)
            if connection is not None and any(
                g.name.casefold() == clean.casefold() and g.connection == connection
                for g in self.guests.values()
            ):
                raise HTTPException(409, "A link already exists for this name and connection")
            if len(self.guests) >= MAX_GUEST_TOKENS:
                raise HTTPException(409, f"remove a device first: limit is {MAX_GUEST_TOKENS}")
            self.guests[entry.token_id] = entry
            try:
                self._save_guests()
            except OSError as exc:
                self.guests.pop(entry.token_id, None)
                raise HTTPException(503, "Could not save the access link") from exc
        log.info("paired a new device: %s", clean)
        return entry.token_id, secret

    def list_guest_tokens(self) -> list[dict[str, object]]:
        with self._lock:
            self._prune_guests(time.time())
            return [g.public() for g in sorted(self.guests.values(), key=lambda g: g.created)]

    def revoke_guest_token(self, token_id: str) -> bool:
        """Cut off one device without disturbing the others."""
        with self._lock:
            entry = self.guests.pop(token_id, None)
            if entry is None:
                return False
            try:
                self._save_guests()
            except OSError as exc:
                self.guests[token_id] = entry
                raise HTTPException(503, "Could not revoke the access link") from exc
            # Sessions opened with this code end now, not when they would have expired.
            self.sessions = {k: v for k, v in self.sessions.items() if v.guest_id != token_id}
        log.info("revoked paired device: %s", entry.name)
        return True

    def _prune_guests(self, now: float) -> None:
        """Drop expired entries. Caller holds the lock."""
        stale = [k for k, g in self.guests.items() if not g.is_valid(now)]
        for key in stale:
            del self.guests[key]
        if stale:
            self._save_guests()

    def _match_guest(self, supplied: str) -> GuestToken | None:
        """Constant-time lookup by digest; records the sighting so the owner sees real usage.

        Caller holds ``self._lock``: ``guests`` is changed under it by create/revoke/prune, and
        iterating it unlocked could raise "dictionary changed size during iteration".
        """
        if not supplied:
            return None
        candidate = _digest(supplied)
        now = time.time()
        for entry in self.guests.values():
            if entry.is_valid(now) and _ct_eq(candidate, entry.digest):
                entry.last_seen = now
                return entry
        return None

    def same_origin(self, request: Request) -> None:
        origin = request.headers.get("origin") or request.headers.get("referer")
        if request.headers.get("sec-fetch-site") == "cross-site":
            raise HTTPException(403, "cross-origin request rejected")
        if origin:
            parts = urlsplit(origin)
            if f"{parts.scheme}://{parts.netloc}" != str(request.base_url).rstrip("/"):
                raise HTTPException(403, "cross-origin request rejected")

    def is_owner(self, request: Request) -> bool:
        """Does this request carry a session with the owner's rights?"""
        session = self._session(request)
        return bool(session and session.is_admin)

    def _session(self, request: Request) -> Session | None:
        key = request.cookies.get(COOKIE, "")
        with self._lock:
            session = self.sessions.get(key)
            return session if session and session.expires > time.monotonic() else None

    def issue(
        self, response: Response, *, secure: bool = False, is_admin: bool = True,
        guest_id: str | None = None,
    ) -> dict[str, object]:
        now = time.monotonic()
        with self._lock:
            self.sessions = {k: v for k, v in self.sessions.items() if v.expires > now}
            if len(self.sessions) >= 64:
                self.sessions.pop(next(iter(self.sessions)))
            key = secrets.token_urlsafe(32)
            session = Session(secrets.token_urlsafe(32), now + SESSION_TTL_S, is_admin=is_admin,
                              guest_id=guest_id)
            self.sessions[key] = session
        response.set_cookie(COOKIE, key, max_age=SESSION_TTL_S, httponly=True,
                            samesite="strict", secure=secure)
        response.headers["Cache-Control"] = "no-store"
        # Whether this was a paired-device code, so a phone knows if the key it was given is
        # one it may keep. The owner's own token must never be left in a phone's storage.
        return {"csrf": session.csrf, "guest": guest_id is not None, "owner": is_admin}

    def bootstrap(self, request: Request, response: Response) -> dict[str, object]:
        self.same_origin(request)
        existing = self._session(request)
        if existing:
            return {"csrf": existing.csrf, "guest": existing.guest_id is not None,
                    "owner": existing.is_admin}
        if not local_request(request):
            raise HTTPException(401, "pair this device with the dashboard token")
        return self.issue(response, secure=request.url.scheme == "https", is_admin=True)

    def login(self, request: Request, response: Response,
              supplied: str) -> dict[str, object]:
        self.same_origin(request)
        peer = request.client.host if request.client else "unknown"
        now = time.monotonic()
        is_admin = False
        with self._lock:
            attempts = [v for v in self._failed.get(peer, []) if now - v < 60]
            if len(attempts) >= 5:
                raise HTTPException(429, "wait one minute before trying again")

            valid_admin = _ct_eq(supplied, self.token)
            guest = None if valid_admin else self._match_guest(supplied)
            valid_guest = guest is not None

            if not valid_admin and not valid_guest:
                self._failed[peer] = [*attempts, now]
                if len(self._failed) > MAX_FAILED_PEERS:
                    # Forget the quietest peers only. Clearing everything let a guesser reset
                    # its own counter by spraying attempts from many addresses.
                    by_last = sorted(self._failed, key=lambda k: self._failed[k][-1])
                    for key in by_last[: len(self._failed) - MAX_FAILED_PEERS]:
                        del self._failed[key]
                raise HTTPException(401, "unauthorized")
            self._failed.pop(peer, None)
            is_admin = bool(valid_admin) or bool(guest and guest.owner)
        return self.issue(response, secure=request.url.scheme == "https", is_admin=is_admin,
                          guest_id=guest.token_id if guest else None)

    # -- signed media URLs -----------------------------------------------------------------
    def _url_signature(self, path: str, exp: int) -> str:
        mac = hmac.new(self._url_key, f"{path}\n{exp}".encode(), hashlib.sha256)
        return mac.hexdigest()

    def sign_url(self, path: str, ttl_s: int = SIGNED_URL_TTL_S) -> str:
        """A read-only URL for one media path that works without a cookie for ``ttl_s``.

        Replaces the old ``?token=`` parameter, which put the dashboard key itself into browser
        history, proxy logs and Referer headers. The signature covers the exact path and the
        expiry, and its key lives only in this process.
        """
        exp = int(time.time()) + max(1, min(ttl_s, SIGNED_URL_TTL_S))
        return f"{path}?exp={exp}&sig={self._url_signature(path, exp)}"

    def _valid_signed(self, request: Request) -> bool:
        sig = request.query_params.get("sig")
        exp_raw = request.query_params.get("exp", "")
        if not sig or not exp_raw.isdigit():
            return False
        exp = int(exp_raw)
        if exp < time.time() or exp > time.time() + SIGNED_URL_TTL_S + 5:
            return False
        return _ct_eq(sig, self._url_signature(request.url.path, exp))

    def require(self, request: Request) -> None:
        if self._session(request):
            return
        auth = request.headers.get("authorization", "")
        supplied = auth[7:] if auth.lower().startswith("bearer ") else None

        if self.token:
            if _ct_eq(supplied, self.token) or self._valid_signed(request):
                return
            with self._lock:
                if supplied and self._match_guest(supplied) is not None:
                    return
            raise HTTPException(401, "unauthorized")

        # Compatibility for explicitly unauthenticated loopback-only embeddings/tests.
        if (not request.scope.get("gorgona_remote") and request.client
                and request.client.host in ("127.0.0.1", "::1")):
            return
        raise HTTPException(401, "unauthorized")

    def require_write(self, request: Request, *, allow_guest: bool = False) -> str | None:
        """Guard a state-changing request.

        ``allow_guest`` is for actions that only affect the caller's own device - subscribing
        that phone to notifications, for instance. Those still need the CSRF token and the
        same-origin check, because a hostile page could otherwise register its own push
        endpoint and start receiving the household's alerts; what they do not need is the
        owner's rights, or a visitor could never turn on notifications for their own phone.
        """
        self.same_origin(request)
        supplied = request.headers.get("x-gorgona-token", "")
        session = self._session(request)
        expected: str | None
        if session:
            if not session.is_admin and not allow_guest:
                raise HTTPException(403, "write access denied for this session")
            expected = session.csrf
        else:
            expected = self.token
        if not _ct_eq(supplied, expected):
            raise HTTPException(401, "unauthorized")
        return session.guest_id if session else None
