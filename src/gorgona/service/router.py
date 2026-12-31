"""Narrow UPnP IGD control for GORGONA's own ports; never replace another mapping."""

from __future__ import annotations

import ipaddress
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlsplit

import requests


class GatewayError(RuntimeError):
    pass


class Gateway:
    def __init__(self, description_url: str, local_address: str) -> None:
        parts = urlsplit(description_url)
        if parts.scheme != "http" or not parts.hostname:
            raise ValueError("Gateway description must use a local HTTP address")
        host = ipaddress.ip_address(parts.hostname)
        local = ipaddress.ip_address(local_address)
        if not host.is_private or host.is_loopback or not local.is_private or local.is_loopback:
            raise ValueError("Gateway and client must be on the private network")
        self.local_address = str(local)
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers["Connection"] = "close"
        response = self.session.get(description_url, timeout=8, allow_redirects=False)
        self.session.close()
        response.raise_for_status()
        if len(response.content) > 256_000:
            raise GatewayError("Oversized gateway description")
        tree = ET.fromstring(response.content)
        ns = {"d": "urn:schemas-upnp-org:device-1-0"}
        for item in tree.findall(".//d:service", ns):
            kind = item.findtext("d:serviceType", "", ns)
            if kind == "urn:schemas-upnp-org:service:WANIPConnection:1":
                self.service = kind
                self.control = urljoin(description_url, item.findtext("d:controlURL", "", ns))
                if urlsplit(self.control).netloc != parts.netloc:
                    raise GatewayError("Gateway control URL changed origin")
                break
        else:
            raise GatewayError("Gateway does not provide WANIPConnection")

    def call(self, action: str, values: dict[str, str]) -> dict[str, str]:
        envelope = ET.Element("{http://schemas.xmlsoap.org/soap/envelope/}Envelope")
        body = ET.SubElement(envelope, "{http://schemas.xmlsoap.org/soap/envelope/}Body")
        command = ET.SubElement(body, f"{{{self.service}}}{action}")
        for key, value in values.items():
            ET.SubElement(command, key).text = value
        response = self.session.post(
            self.control, data=ET.tostring(envelope, encoding="utf-8", xml_declaration=True),
            headers={"SOAPAction": f'"{self.service}#{action}"', "Content-Type": "text/xml"},
            timeout=8, allow_redirects=False,
        )
        # Some IGDs advertise keep-alive but close after SOAP faults (e.g. no mapping).
        # Clear the pool so the next operation cannot reuse that half-closed socket.
        self.session.close()
        if len(response.content) > 256_000:
            raise GatewayError("Oversized gateway response")
        tree = ET.fromstring(response.content)
        result = {node.tag.rsplit("}", 1)[-1]: node.text or "" for node in tree.iter()}
        if "errorCode" in result:
            raise GatewayError(f"UPnP {result['errorCode']}: {result.get('errorDescription', '')}")
        response.raise_for_status()
        return result

    def external_ip(self) -> str:
        result = self.call("GetExternalIPAddress", {})
        address = ipaddress.ip_address(result["NewExternalIPAddress"])
        if not address.is_global:
            raise GatewayError("Internet provider does not supply a public address (CGNAT)")
        return str(address)

    def mapping(self, port: int) -> dict[str, str] | None:
        try:
            return self.call("GetSpecificPortMappingEntry", {
                "NewRemoteHost": "", "NewExternalPort": str(port), "NewProtocol": "TCP",
            })
        except GatewayError as exc:
            if "UPnP 714:" in str(exc):
                return None
            raise

    def ensure_mapping(self, external: int, internal: int, label: str) -> None:
        previous = self.mapping(external)
        if previous and not self.owned(previous, internal, label):
            if not self.left_behind(previous, internal, label):
                raise GatewayError(f"External port {external} is already used; left unchanged")
            # Ours, but for the address this PC had before: after the restart of 23 September
            # DHCP moved it, and the router went on forwarding phones to an address nobody had.
            self.call("DeletePortMapping", {
                "NewRemoteHost": "", "NewExternalPort": str(external), "NewProtocol": "TCP",
            })
        self.call("AddPortMapping", {
            "NewRemoteHost": "", "NewExternalPort": str(external), "NewProtocol": "TCP",
            "NewInternalPort": str(internal), "NewInternalClient": self.local_address,
            "NewEnabled": "1", "NewPortMappingDescription": label, "NewLeaseDuration": "0",
        })
        current = self.mapping(external)
        if current is None or not self.owned(current, internal, label):
            raise GatewayError("Gateway did not confirm the requested mapping")

    def owned(self, mapping: dict[str, str], internal: int, label: str) -> bool:
        return (mapping.get("NewInternalClient") == self.local_address
                and mapping.get("NewInternalPort") == str(internal)
                and mapping.get("NewPortMappingDescription") == label)

    def left_behind(self, mapping: dict[str, str], internal: int, label: str) -> bool:
        """GORGONA's own mapping, pointing at this PC's previous address."""
        return (mapping.get("NewPortMappingDescription") == label
                and mapping.get("NewInternalPort") == str(internal)
                and mapping.get("NewInternalClient") != self.local_address)

    def remove_mapping(self, external: int, internal: int, label: str) -> None:
        current = self.mapping(external)
        if current and self.owned(current, internal, label):
            self.call("DeletePortMapping", {
                "NewRemoteHost": "", "NewExternalPort": str(external), "NewProtocol": "TCP",
            })
