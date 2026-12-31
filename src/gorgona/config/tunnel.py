"""Optional Cloudflare control ingress; contains no connector credentials."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator, model_validator


class TunnelConfig(BaseModel):
    model_config = {"extra": "forbid"}

    enabled: bool = False
    listen_port: int = Field(8766, ge=1024, le=65535)
    public_origin: str = ""
    # cloudflared as a child of the monitor (service/tunnel.py, TunnelConnector): no Windows
    # service and no administrator rights. Both paths are relative to the install root; the
    # connector config names the tunnel and its credentials file, never a token.
    run_connector: bool = False
    cloudflared_path: str = "third_party/cloudflared/cloudflared.exe"
    connector_config: str = "config/cloudflared.yml"
    # The panel over port 443 when cloudflared cannot reach Cloudflare (service/relay.py and
    # cloud/relay): wss://<relay Worker>/v1/relay/connect, signed with the cloud node credential.
    relay_url: str = ""

    @field_validator("relay_url")
    @classmethod
    def _relay(cls, value: str) -> str:
        if not value:
            return value
        parts = urlsplit(value)
        if (parts.scheme != "wss" or not parts.hostname or parts.username is not None
                or parts.password is not None or parts.path != "/v1/relay/connect"
                or value != f"wss://{parts.netloc}{parts.path}"
                or "\\" in value or any(c.isspace() for c in value)):
            raise ValueError("Tunnel relay_url must be wss://<host>/v1/relay/connect")
        return value

    @field_validator("public_origin")
    @classmethod
    def _origin(cls, value: str) -> str:
        if not value:
            return value
        parts = urlsplit(value)
        host = parts.hostname or ""
        # A named Tunnel uses a DNS hostname. Reject URL decorations, local names,
        # credentials, IP literals and ambiguous authorities rather than normalizing them.
        labels = host.split(".")
        if (parts.scheme != "https" or value != f"https://{parts.netloc}"
                or parts.username is not None or parts.password is not None
                or len(labels) < 2 or len(host) > 253
                or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                           for label in labels)
                or not re.fullmatch(r"[a-z]{2,63}", labels[-1])
                or host.endswith((".localhost", ".local"))
                or parts.netloc != host + (f":{parts.port}" if parts.port is not None else "")):
            raise ValueError("Tunnel public_origin must be an exact HTTPS DNS origin")
        if parts.port is not None and not 1 <= parts.port <= 65535:
            raise ValueError("Tunnel public_origin has an invalid port")
        return value

    @model_validator(mode="after")
    def _enabled_origin(self) -> TunnelConfig:
        if self.enabled and not self.public_origin:
            raise ValueError("Enabled tunnel requires public_origin")
        return self
