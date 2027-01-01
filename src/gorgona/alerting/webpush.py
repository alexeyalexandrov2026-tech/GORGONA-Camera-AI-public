"""Web Push delivery to paired phones.

Two properties matter more than anything else here:

* **A bad endpoint must not silence the rest.** ``send`` runs on the single alert-dispatch
  thread, so a push service that accepts a connection and then never answers would stall every
  notification behind it - including "person detected". Every call is therefore bounded by
  :data:`SEND_TIMEOUT_S`.
* **Subscriptions are shared state.** The dispatcher sends them and the API registers them, and
  those are separate objects over one file. Each re-reads the file when it has changed, so a
  phone that subscribes is visible to the sender immediately instead of after a restart, and
  neither side overwrites the other's additions.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit

import requests

from ..core.types import Severity
from ..obs.logging import get_logger
from .base import AlertPayload, Notifier, PermanentDeliveryError, permanent_http

try:
    from pywebpush import WebPushException, webpush
except ImportError:  # optional dependency; the channel simply stays off
    webpush = None
    WebPushException = Exception

log = get_logger("ALERT", "gorgona.alert.webpush")

# A push service is allowed to be slow, but not to hold the alert thread hostage.
SEND_TIMEOUT_S = 10.0
# How long the push service keeps an alert for a phone that is off or out of coverage (RFC 8030
# TTL). pywebpush's default of 0 lets the service drop it at once if the phone is not reachable.
PUSH_TTL_S = 12 * 3600
# One entry per paired browser. Far above any household's needs, and bounded so a misbehaving
# client cannot grow the file indefinitely.
MAX_SUBSCRIPTIONS = 100
MAX_VIEWERS = 8
# RFC 8292 requires the claim to be a mailto: or https: URI, and push services reject
# unroutable ones. Overridable for operators who want bounce reports to reach them.
PROJECT_CONTACT = "https://github.com/alexeyalexandrov2026-tech/GORGONA-Camera-AI-public"
VAPID_CONTACT = os.environ.get("GORGONA_VAPID_CONTACT") or PROJECT_CONTACT


def push_headers(payload: AlertPayload) -> dict[str, str]:
    """RFC 8030 Urgency and Topic: a second copy of one event replaces the first while queued."""
    digest = hashlib.sha256(payload.event.event_id.encode()).digest()
    topic = base64.urlsafe_b64encode(digest).decode().rstrip("=")[:32]
    severity = getattr(payload.event, "severity", None)
    urgent = isinstance(severity, Severity) and severity.rank >= Severity.HIGH.rank
    return {"Urgency": "high" if urgent else "normal", "Topic": topic}


def valid_push_endpoint(endpoint: object) -> bool:
    if not isinstance(endpoint, str) or len(endpoint) > 4096:
        return False
    try:
        parsed = urlsplit(endpoint)
        host = parsed.hostname or ''
        return (parsed.scheme == 'https' and parsed.port in (None, 443)
                and parsed.username is None and parsed.password is None
                and not parsed.fragment and not any(c.isspace() for c in endpoint)
                and '\\' not in endpoint
                and (host in ('fcm.googleapis.com', 'updates.push.services.mozilla.com')
                     or host.endswith('.push.apple.com')))
    except ValueError:
        return False


class _PushSession(requests.Session):
    def request(self, method: Any, url: Any, *args: Any, **kwargs: Any) -> requests.Response:
        if args:
            raise ValueError('positional push options are not supported')
        if not valid_push_endpoint(url):
            raise ValueError('unsupported push destination')
        kwargs['allow_redirects'] = False
        return super().request(method, url, **kwargs)


# Sender and API share this file within the gateway process.
_SUBSCRIPTIONS_LOCK = threading.RLock()


def _recipient(sub: dict[str, Any]) -> str:
    """A new QR approval never inherits pending alerts from an earlier grant."""
    value = sub["endpoint"]
    if sub.get("phone_id"):
        value = f"phone:{sub['phone_id']}:{value}"
    return hashlib.sha256(value.encode()).hexdigest()


class LiveGrant(NamedTuple):
    key: bytes
    room: str
    history: bool = False


class WebPushNotifier(Notifier):
    name = "webpush"

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = data_dir
        self._enabled = True
        self.vapid_private_key = ""
        self.vapid_public_key = ""
        self.subscriptions: list[dict[str, Any]] = []

        self.vapid_file = Path(data_dir) / "vapid.json"
        self.subs_file = Path(data_dir) / "webpush_subs.json"
        if not webpush:
            log.warning("pywebpush is not installed; Web Push stays disabled")
            self._enabled = False
            return

        with _SUBSCRIPTIONS_LOCK:
            self._load_keys()
            self._reload_subs()

    # -- signing keys --------------------------------------------------------------------
    def _load_keys(self) -> None:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        if self.vapid_file.exists():
            try:
                keys = json.loads(self.vapid_file.read_text("utf-8"))
                private = serialization.load_pem_private_key(
                    keys["private_key"].encode("ascii"), password=None
                )
                if not isinstance(private, ec.EllipticCurvePrivateKey) or not isinstance(
                    private.curve, ec.SECP256R1
                ):
                    raise ValueError("invalid signing key")
                point = private.public_key().public_bytes(
                    serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
                )
                if base64.urlsafe_b64encode(point).decode().rstrip("=") != keys["public_key"]:
                    raise ValueError("VAPID key mismatch")
                self.vapid_private_key = keys["private_key"]
                self.vapid_public_key = keys["public_key"]
                return
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                log.error("invalid VAPID key file (%s); preserving original", type(exc).__name__)
                self.vapid_file.rename(self.vapid_file.with_suffix(f".invalid-{time.time_ns()}"))
            except OSError:
                self._enabled = False
                log.error("Cannot read VAPID keys. Check file permissions.")
                return

        private_key = ec.generate_private_key(ec.SECP256R1())
        numbers = private_key.public_key().public_numbers()

        # Web Push wants the public key as an uncompressed ANSI X9.62 point: 0x04 || x || y.
        pub_bytes = b"\x04" + numbers.x.to_bytes(32, "big") + numbers.y.to_bytes(32, "big")
        self.vapid_public_key = base64.urlsafe_b64encode(pub_bytes).decode("utf-8").rstrip("=")
        self.vapid_private_key = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("utf-8")

        self._write_private_key()

    def _write_private_key(self) -> None:
        """Write the key pair so only its owner can read it.

        This key signs every notification the household receives; anyone who can read the file
        can impersonate the system to those phones.
        """
        payload = json.dumps(
            {"private_key": self.vapid_private_key, "public_key": self.vapid_public_key}
        )
        self.vapid_file.write_text(payload, "utf-8")
        if sys.platform != "win32":
            with contextlib.suppress(OSError):
                self.vapid_file.chmod(0o600)

    # -- subscriptions -------------------------------------------------------------------
    def _authorized(self, sub: dict[str, Any]) -> bool:
        if "guest_id" not in sub:
            return True  # Owner and legacy subscriptions.
        try:
            devices = json.loads(self.subs_file.with_name("guest_tokens.json").read_text("utf-8"))
            return any(isinstance(d, dict) and d.get("token_id") == sub["guest_id"]
                       and (d.get("expires") == 0 or float(d["expires"]) > time.time())
                       for d in devices)
        except (OSError, ValueError, TypeError, KeyError):
            return False

    def _reload_subs(self, *, strict: bool = False) -> None:
        with _SUBSCRIPTIONS_LOCK:
            try:
                loaded = json.loads(self.subs_file.read_text("utf-8"))
                if not isinstance(loaded, list) or not all(isinstance(s, dict) for s in loaded):
                    raise ValueError("invalid subscriptions")
                self.subscriptions = [s for s in loaded if self._authorized(s)]
            except FileNotFoundError:
                self.subscriptions = []
            except (OSError, ValueError) as exc:
                self.subscriptions = []
                if strict:
                    raise OSError("unreadable subscriptions") from exc
                log.error("unreadable Web Push subscriptions (%s)", type(exc).__name__)

    def _save_subs(self) -> None:
        tmp = self.subs_file.with_suffix(".tmp")
        try:
            if sys.platform != "win32":
                tmp.touch(mode=0o600)
                tmp.chmod(0o600)
            tmp.write_text(json.dumps(self.subscriptions), "utf-8")
            tmp.replace(self.subs_file)
        except OSError:
            self._reload_subs()
            raise
        finally:
            tmp.unlink(missing_ok=True)

    def add_subscription(self, sub: dict[str, Any]) -> bool:
        endpoint = sub.get("endpoint")
        if not self._enabled or not endpoint:
            return False
        keys = sub.get("keys")
        if not isinstance(keys, dict) or not all(
            isinstance(keys.get(k), str) and keys[k].strip() for k in ("auth", "p256dh")
        ):
            raise ValueError("missing subscription keys")
        if not valid_push_endpoint(endpoint):
            raise ValueError('unsupported push destination')
        with _SUBSCRIPTIONS_LOCK:
            self._reload_subs(strict=True)
            previous = [s for s in self.subscriptions if s.get("endpoint") != endpoint]
            if sub.get("viewer") and sum(bool(s.get("viewer")) for s in previous) >= MAX_VIEWERS:
                return False
            if len(previous) >= MAX_SUBSCRIPTIONS:
                return False
            self.subscriptions = [*previous, sub]
            self._save_subs()
            return True

    def live_grants(self) -> dict[str, LiveGrant]:
        """Private viewer keys are never part of device listings or push payloads."""
        with _SUBSCRIPTIONS_LOCK:
            self._reload_subs(strict=True)
            result = {}
            for sub in self.subscriptions:
                name, secret = sub.get("phone_id"), sub.get("viewer")
                if ("guest_id" in sub or not isinstance(name, str) or len(name) != 32
                        or not isinstance(secret, str) or len(secret) != 64):
                    continue
                with contextlib.suppress(ValueError):
                    key = bytes.fromhex(secret)
                    room = sub.get("room")
                    if (len(key) == 32 and isinstance(room, str) and len(room) == 64
                            and bytes.fromhex(room).hex() == room):
                        result[name] = LiveGrant(key, room, sub.get("history") is True)
            return result

    def set_phone_history(self, phone_id: str, enabled: bool) -> bool:
        """This grant belongs to this QR pairing only. Never inherit it by endpoint."""
        with _SUBSCRIPTIONS_LOCK:
            if phone_id not in self.live_grants():
                return False
            for sub in self.subscriptions:
                if sub.get("phone_id") == phone_id and "guest_id" not in sub:
                    sub["history"] = enabled
                    self._save_subs()
                    return True
            return False

    def paired_phones(self) -> list[dict[str, Any]]:
        with _SUBSCRIPTIONS_LOCK:
            self._reload_subs(strict=True)
            return [{"id": sub["phone_id"], "created": sub.get("paired_at", 0),
                     "live": bool(sub.get("viewer")), "history": sub.get("history") is True}
                    for sub in self.subscriptions if sub.get("phone_id")]

    def phone_target(self, phone_id: str) -> str | None:
        with _SUBSCRIPTIONS_LOCK:
            self._reload_subs(strict=True)
            return next((_recipient(s)
                         for s in self.subscriptions if s.get("phone_id") == phone_id), None)

    def remove_phone(self, phone_id: str) -> bool:
        with _SUBSCRIPTIONS_LOCK:
            self._reload_subs(strict=True)
            kept = [s for s in self.subscriptions if s.get("phone_id") != phone_id]
            if len(kept) == len(self.subscriptions):
                return False
            self.subscriptions = kept
            self._save_subs()
            return True

    def remove_subscription(self, endpoint: str) -> None:
        with _SUBSCRIPTIONS_LOCK:
            self._reload_subs(strict=True)
            before = len(self.subscriptions)
            self.subscriptions = [s for s in self.subscriptions if s.get("endpoint") != endpoint]
            if len(self.subscriptions) != before:
                self._save_subs()

    def enabled(self) -> bool:
        if not self._enabled:
            return False
        self._reload_subs()
        return bool(self.subscriptions)

    def report_health(self) -> None:
        """Say on the dashboard how many phones receive push.

        "Configured" said nothing: on 23 September no phone was subscribed at all, so no alert
        reached anybody, while the health line read OK. None subscribed is worth a warning.
        """
        from ..obs.health import HEALTH, Status

        if not self._enabled:
            HEALTH.set("alert:webpush", Status.DEGRADED, "Web Push unavailable")
            return
        self._reload_subs()
        count = len(self.subscriptions)
        if count:
            HEALTH.set("alert:webpush", Status.OK, f"{count} phone(s) subscribed")
        else:
            HEALTH.set("alert:webpush", Status.DEGRADED,
                       "no phone is subscribed to push notifications")

    # -- delivery ------------------------------------------------------------------------
    def delivery_targets(self) -> list[str]:
        if not self._enabled:
            return []
        self._reload_subs()
        return [_recipient(s)
                for s in self.subscriptions if isinstance(s, dict)
                and valid_push_endpoint(s.get('endpoint'))]

    def send_to(self, payload: AlertPayload, target: str) -> bool:
        """One immutable recipient identity. False means revoked/gone, not accepted."""
        if not self._enabled or not webpush:
            raise RuntimeError('push unavailable')
        self._reload_subs()
        sub = next((s for s in self.subscriptions if isinstance(s, dict)
                    and valid_push_endpoint(s.get('endpoint'))
                    and _recipient(s) == target), None)
        if sub is None:
            return False
        from py_vapid import Vapid

        signing_key = Vapid.from_pem(self.vapid_private_key.encode('utf-8'))
        # py-vapid 1.9.6 only accepts bare origins. RFC 8292 section 2.1 permits a
        # contact URI with a path. Handle only this exact fixed URI on this instance.
        if VAPID_CONTACT == PROJECT_CONTACT:
            signing_key.conf = {**signing_key.conf, "no-strict": True}
        data = json.dumps({'title': payload.title, 'body': payload.body,
                           'event_id': payload.event.event_id,
                           'camera_id': payload.event.camera_id})
        with _PushSession() as session:
            session.trust_env = False
            try:
                target_sub = {k: v for k, v in sub.items() if k not in ("viewer", "room")}
                response = webpush(subscription_info=target_sub,
                                   data=data, vapid_private_key=signing_key,
                                   vapid_claims={'sub': VAPID_CONTACT}, timeout=SEND_TIMEOUT_S,
                                   ttl=PUSH_TTL_S, headers=push_headers(payload),
                                   requests_session=session)
            except WebPushException as exc:
                response = getattr(exc, 'response', None)
                if response is not None and response.status_code in (404, 410):
                    self.remove_subscription(sub['endpoint'])
                    return False
                if response is not None and permanent_http(response.status_code):
                    # A request the service rejects as malformed or unauthorised stays rejected.
                    raise PermanentDeliveryError('push provider refused the request') from None
                raise RuntimeError('push provider rejected delivery') from None
        if response is None or not 200 <= response.status_code < 300:
            raise RuntimeError('push provider did not accept delivery')
        return True

    def send(self, payload: AlertPayload) -> None:
        accepted, failed = 0, False
        for target in self.delivery_targets():
            try:
                accepted += self.send_to(payload, target)
            except Exception:
                failed = True
        if failed or not accepted:
            raise RuntimeError('push not accepted by all recipients')
