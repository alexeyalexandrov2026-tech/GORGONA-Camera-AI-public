"""Local ONVIF discovery and owner-initiated device administration."""

from __future__ import annotations

import json
import socket
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from io import StringIO
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

import requests

from ..core.errors import ConfigError
from .onvif import _ws_security

_NETWORKS = tuple(
    IPv4Network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16")
)
_DISCOVERY = threading.Lock()
_AUDIT = threading.Lock()
_DEVICE = "http://www.onvif.org/ver10/device/wsdl"
_NETWORK = "http://www.onvif.org/ver10/network/wsdl"


@dataclass(frozen=True)
class Device:
    host: str
    port: int
    name: str
    model: str
    secure: bool


def _local(host: str) -> bool:
    try:
        ip = IPv4Address(host)
        return any(ip in n for n in _NETWORKS)
    except ValueError:
        return False


def _xml_text(data: bytes) -> str:
    text = data.decode("utf-8-sig")
    if "\x00" in text or "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        raise ValueError("Unsupported XML")
    return text


def _discovery_xml(data: bytes) -> tuple[ET.Element, set[ET.Element]]:
    # Types contains QNames in text. Their namespace bindings can be local to Types.
    bindings: dict[str, list[str]] = {}
    prefixes: list[str] = []
    supported: set[ET.Element] = set()
    root: ET.Element | None = None
    parser = ET.iterparse(StringIO(_xml_text(data)), events=("start-ns", "end-ns", "end"))
    for event, node in parser:
        if event == "start-ns":
            prefix, uri = node
            prefixes.append(prefix)
            bindings.setdefault(prefix, []).append(uri)
        elif event == "end-ns":
            bindings[prefixes.pop()].pop()
        else:
            root = node  # The final end event closes the envelope.
            if node.tag.split("}")[-1] != "Types":
                continue
            for token in (node.text or "").split():
                prefix, _, name = token.rpartition(":")
                stack = bindings.get(prefix)
                namespace = stack[-1] if stack else ""
                if (name == "Device" and namespace == _DEVICE) or (
                    name == "NetworkVideoTransmitter" and namespace in ("", _NETWORK)
                ):
                    supported.add(node)
                    break
    if root is None:
        raise ValueError("Missing discovery envelope")
    return root, supported


def _value(node: ET.Element, field: str) -> str:
    return (node.findtext(".//{*}" + field) or "").strip()


def parse_match(data: bytes, sender: str, message_id: str, *other_ids: str) -> Device | None:
    if len(data) > 32768 or not _local(sender):
        return None
    try:
        root, supported = _discovery_xml(data)
        if _value(root, "RelatesTo") not in (message_id, *other_ids):
            return None
        for match in root.iter():
            if match.tag.split("}")[-1] != "ProbeMatch":
                continue
            if match.find("{*}Types") not in supported:
                continue
            scopes = {}
            for item in _value(match, "Scopes").split():
                if item.startswith("onvif://www.onvif.org/"):
                    key, _, value = item.removeprefix("onvif://www.onvif.org/").partition("/")
                    scopes[key] = " ".join(unquote(value).split())[:80]
            for url in _value(match, "XAddrs").split():
                try:
                    addr = urlsplit(url)
                    port = addr.port
                except ValueError:
                    # Some devices include an invalid alternate before the usable address.
                    continue
                if (
                    addr.scheme in ("http", "https")
                    and addr.hostname == sender
                    and addr.username is None
                    and port != 0
                ):
                    secure = addr.scheme == "https"
                    return Device(
                        sender,
                        port or (443 if secure else 80),
                        scopes.get("name", ""),
                        scopes.get("hardware", ""),
                        secure,
                    )
    except (ET.ParseError, ValueError):
        return None
    return None


def _probe(ident: str, kind: str) -> bytes:
    return f"""<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
          xmlns:a="http://schemas.xmlsoap.org/ws/2004/08/addressing"
          xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery"
          xmlns:dn="{_NETWORK}" xmlns:tds="{_DEVICE}">
          <s:Header><a:MessageID>{ident}</a:MessageID>
          <a:To>urn:schemas-xmlsoap-org:ws:2005:04:discovery</a:To>
          <a:Action>http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</a:Action>
          </s:Header><s:Body><d:Probe><d:Types>{kind}</d:Types>
          </d:Probe></s:Body></s:Envelope>""".encode()


def discover() -> list[Device]:
    """Two typed link-local probes share one deadline. Never follow advertised addresses."""
    if not _DISCOVERY.acquire(blocking=False):
        raise ConfigError("Discovery is already running. Please wait.")
    try:
        return discover_on_interface("")
    except OSError:
        raise ConfigError("Discovery unavailable. Enter the camera address manually.") from None
    finally:
        _DISCOVERY.release()


def discover_on_interface(address: str) -> list[Device]:
    """The caller holds the discovery lock for the entire batch."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        if address:
            sock.bind((address, 0))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(address))
        video_id, device_id = f"uuid:{uuid.uuid4()}", f"uuid:{uuid.uuid4()}"
        found: dict[str, Device] = {}
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        group = ("239.255.255.250", 3702)
        probes = (_probe(video_id, "dn:NetworkVideoTransmitter"), _probe(device_id, "tds:Device"))
        for packet in probes:
            sock.sendto(packet, group)
        started = time.monotonic()
        deadline = started + 3
        retry_at = started + 0.5
        for _ in range(256):
            now = time.monotonic()
            if now >= deadline or len(found) >= 64:
                break
            # One retransmission on a quiet link, with the original message IDs and deadline.
            if not found and now >= retry_at:
                for packet in probes:
                    sock.sendto(packet, group)
                retry_at = deadline
            sock.settimeout((deadline if found else retry_at) - now)
            try:
                data, peer = sock.recvfrom(65535)
            except TimeoutError:
                if not found and retry_at < deadline:
                    continue
                break
            device = parse_match(data, peer[0], video_id, device_id)
            if device:
                found.setdefault(device.host, device)
        return list(found.values())


def _request(
    host: str, port: int, secure: bool, user: str, password: str, action: str, content: str = ""
) -> ET.Element:
    if not _local(host) or not 1 <= port <= 65535:
        raise ConfigError("Enter the camera's private IPv4 address and service port.")
    if not secure and action != "GetDeviceInformation":
        raise ConfigError("Account changes require trusted HTTPS.")
    auth = _ws_security(user, password) if user else ""
    body = (
        f'<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
        f'xmlns:t="{_DEVICE}" xmlns:tt="http://www.onvif.org/ver10/schema">'
        f"{auth}<s:Body><t:{action}>{content}</t:{action}></s:Body></s:Envelope>"
    )
    url = f"{'https' if secure else 'http'}://{host}:{port}/onvif/device_service"
    try:
        with requests.Session() as session:
            session.trust_env = False
            headers = {
                "Content-Type": f'application/soap+xml; charset=utf-8; action="{_DEVICE}/{action}"'
            }
            deadline = time.monotonic() + 8
            with session.post(
                url,
                data=body.encode(),
                headers=headers,
                allow_redirects=False,
                timeout=(3, 5),
                stream=True,
                verify=True,
            ) as response:
                if response.status_code != 200:
                    raise ValueError()
                buf = bytearray()
                for chunk in response.iter_content(8192):
                    buf.extend(chunk)
                    if len(buf) > 131072 or time.monotonic() > deadline:
                        raise ValueError()
                root = ET.fromstring(_xml_text(bytes(buf)))
                result = root.find(f".//{{*}}Body/{{{_DEVICE}}}{action}Response")
                if result is None:
                    raise ValueError()
                return result
    except requests.exceptions.SSLError:
        raise ConfigError("Certificate not trusted. Use the manufacturer's app.") from None
    except (requests.RequestException, ValueError, ET.ParseError):
        if action == "SetUser":
            raise ConfigError(
                "Change unconfirmed. Verify the login on the device before retrying."
            ) from None
        raise ConfigError("Check the ONVIF port, credentials and device permissions.") from None


def identify(host: str, port: int, secure: bool, user: str, password: str) -> dict[str, str]:
    result = _request(host, port, secure, user, password, "GetDeviceInformation")
    return {key.lower(): _value(result, key)[:96] for key in ("Manufacturer", "Model")}


def change_password(
    host: str, port: int, admin: str, secret: str, account: str, replacement: str
) -> None:
    users = _request(host, port, True, admin, secret, "GetUsers")
    roles = [
        _value(u, "UserLevel") for u in users.findall("{*}User") if _value(u, "Username") == account
    ]
    if len(roles) != 1 or roles[0] not in ("Administrator", "Operator", "User"):
        raise ConfigError("Could not confirm the existing camera account and its role.")
    content = (
        f"<t:User><tt:Username>{escape(account)}</tt:Username>"
        f"<tt:Password>{escape(replacement)}</tt:Password>"
        f"<tt:UserLevel>{roles[0]}</tt:UserLevel></t:User>"
    )
    _request(host, port, True, admin, secret, "SetUser", content)


def audit(
    folder: Path,
    camera_id: str,
    action: Literal["create", "edit", "delete", "rotate"],
    result: Literal["requested", "saved", "unconfirmed", "reconnect_required"],
) -> None:
    entry = {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "camera_id": camera_id,
        "action": action,
        "result": result,
        "version": 1,
    }
    with _AUDIT:
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / "camera-actions.jsonl").open("a", encoding="utf8") as fp:
            fp.write(json.dumps(entry, ensure_ascii=True) + "\n")
