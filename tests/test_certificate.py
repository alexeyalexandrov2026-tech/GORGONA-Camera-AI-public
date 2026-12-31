from __future__ import annotations

import ipaddress
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import ValidationError

from gorgona.config.schema import RemoteConfig
from gorgona.service.certificate import certificate_valid


@pytest.mark.parametrize(("days", "address", "include_key", "expected"), [
    (6, "8.8.8.8", True, True),
    (1, "8.8.8.8", True, False),
    (6, "1.1.1.1", True, False),
    (6, "8.8.8.8", False, False),
])
def test_certificate_requires_current_address_expiry_and_key(
    tmp_path: Path, days: int, address: str, include_key: bool, expected: bool,
) -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "test")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=days))
            .add_extension(x509.SubjectAlternativeName([
                x509.IPAddress(ipaddress.ip_address("8.8.8.8"))]), critical=False)
            .sign(key, hashes.SHA256()))
    content = cert.public_bytes(serialization.Encoding.PEM)
    if include_key:
        content += key.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    path = tmp_path / "server.pem"
    path.write_bytes(content)
    assert certificate_valid(path, address) is expected


@pytest.mark.parametrize("changes", [
    {"local_address": "127.0.0.1"}, {"gateway_description_url": "https://10.0.0.1/"},
    {"public_port": 80}, {"challenge_port": 8843}, {"local_address": "8.8.8.8"},
])
def test_invalid_direct_settings_rejected(changes: dict[str, object]) -> None:
    values = {"enabled": True, "local_address": "10.0.0.2",
              "gateway_description_url": "http://10.0.0.1:49152/description.xml"}
    values.update(changes)
    with pytest.raises(ValidationError):
        RemoteConfig.model_validate(values)
