"""Free public-IP certificates; only certificate validation contacts the CA, never video."""

from __future__ import annotations

import ipaddress
import os
import ssl
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from ..obs.logging import get_logger
from .router import Gateway

DIRECTORY = "https://acme-v02.api.letsencrypt.org/directory"
CHALLENGE_LABEL = "GORGONA certificate validation"
log = get_logger("SYSTEM", "gorgona.certificate")


def certificate_valid(path: Path, address: str, days: int = 2, *, bundle: bool = True) -> bool:
    try:
        cert = x509.load_pem_x509_certificate(path.read_bytes())
        if bundle:
            ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(str(path))
        addresses = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        return (ipaddress.ip_address(address) in addresses.value.get_values_for_type(x509.IPAddress)
                and cert.not_valid_before_utc <= datetime.now(UTC)
                and cert.not_valid_after_utc > datetime.now(UTC) + timedelta(days=days))
    except (OSError, ValueError, x509.ExtensionNotFound):
        return False


def obtain_certificate(directory: Path, gateway: Gateway, address: str, port: int) -> None:
    from acme import challenges, client, messages
    from josepy.jwk import JWKRSA

    directory.mkdir(parents=True, exist_ok=True)
    account_path = directory / "account.pem"
    if not account_path.exists():
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        account_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    account_key = JWKRSA.load(account_path.read_bytes())
    network = client.ClientNetwork(account_key, user_agent="GORGONA/1.0", timeout=15)
    acme = client.ClientV2(client.ClientV2.get_directory(DIRECTORY, network), network)
    registration = directory / "account.json"
    if registration.exists():
        network.account = messages.RegistrationResource.json_loads(registration.read_text())
    else:
        account = acme.new_account(messages.NewRegistration.from_data(terms_of_service_agreed=True))
        registration.write_text(account.json_dumps(), encoding="utf-8")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    csr = (x509.CertificateSigningRequestBuilder().subject_name(x509.Name([]))
           .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(address))]),
                          critical=False).sign(key, hashes.SHA256()))
    order = acme.new_order(csr.public_bytes(serialization.Encoding.PEM), profile="shortlived")
    challenge = next(item for item in order.authorizations[0].body.challenges
                     if isinstance(item.chall, challenges.HTTP01))
    answer, validation = challenge.response_and_validation(account_key)
    expected_path = challenge.chall.path

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path != expected_path:
                self.send_error(404)
                return
            payload = validation.encode("ascii")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(5)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer((gateway.local_address, port), Handler)
    server.daemon_threads = True
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        gateway.ensure_mapping(80, port, CHALLENGE_LABEL)
        acme.answer_challenge(challenge, answer)
        completed = acme.poll_and_finalize(order, deadline=datetime.now() + timedelta(seconds=90))
        certificate = directory / "fullchain.new.pem"
        certificate.write_text(completed.fullchain_pem, encoding="ascii")
        if not certificate_valid(certificate, address, bundle=False):
            raise RuntimeError("Issued certificate failed address/expiry validation")
        private = key.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        certificate.write_bytes(certificate.read_bytes() + private)
        if not certificate_valid(certificate, address):
            raise RuntimeError("Issued certificate failed private-key validation")
        # One atomic bundle prevents mismatched key/certificate pairs after a power failure.
        os.replace(certificate, directory / "server.pem")
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)
        try:
            gateway.remove_mapping(80, port, CHALLENGE_LABEL)
        except Exception:
            log.exception("Could not remove GORGONA certificate-validation port mapping")
