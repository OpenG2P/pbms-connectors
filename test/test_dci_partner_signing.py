"""DCI search signs as PBMS and accepts a response only after PM verification."""

import base64
import datetime
import json
import pathlib
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import orjson
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID
from jwt import PyJWS
from openg2p_fastapi_common.config import Settings as CommonSettings
from openg2p_fastapi_common.context import config_registry
from pydantic_settings import SettingsConfigDict

ADAPTERS = (
    pathlib.Path(__file__).resolve().parent.parent
    / "extensions"
    / "registry-adapters"
    / "src"
)
sys.path.insert(0, str(ADAPTERS))

from openg2p_bg_task_registry_adapters import dci, partner_crypto_helper  # noqa: E402
from openg2p_bg_task_registry_adapters.connection import (  # noqa: E402
    RegistryConnection,
)


class _AdapterSettings(CommonSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="allow")

    partner_id: str = "PBMS"
    crypto_backend: str = "partner-mgmt"
    crypto_allowed_algorithms: str = "EdDSA,ES256,RS256"


_SETTINGS = None


def _keypair():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "TEST")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.datetime.utcnow())
        .not_valid_after(datetime.datetime.utcnow() + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    kid = (
        base64.urlsafe_b64encode(cert.fingerprint(hashes.SHA256())).decode().rstrip("=")
    )
    pem = cert.public_bytes(serialization.Encoding.PEM).decode()
    return key, cert, kid, pem


def _write_p12(path, key, cert, password="openg2p"):
    path.write_bytes(
        pkcs12.serialize_key_and_certificates(
            name=b"pbms",
            key=key,
            cert=cert,
            cas=None,
            encryption_algorithm=serialization.BestAvailableEncryption(
                password.encode()
            ),
        )
    )


def _sign(payload, key, kid):
    full = PyJWS().encode(
        orjson.dumps(payload, option=orjson.OPT_SORT_KEYS),
        key,
        algorithm="RS256",
        headers={"kid": kid},
    )
    protected, _payload, signature = full.split(".")
    return f"{protected}..{signature}"


class _Handler(BaseHTTPRequestHandler):
    registry_key = None
    registry_kid = None
    registry_pem = None
    response_signature = "valid"
    captured = {}

    def log_message(self, format, *args):
        return

    def do_GET(self):
        if self.path != "/keys/PARTNER_REGISTRY":
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps(
            {
                "keys": [
                    {
                        "kid": self.registry_kid,
                        "algorithm": "RS256",
                        "public_key": self.registry_pem,
                    }
                ]
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        request = json.loads(self.rfile.read(length).decode())
        self.captured["request"] = request
        header = {
            "version": "1.0.0",
            "message_id": "response",
            "message_ts": "2026-01-01T00:00:00Z",
            "action": "search",
            "sender_id": request["header"]["receiver_id"],
            "receiver_id": request["header"]["sender_id"],
            "total_count": 1,
        }
        message = {
            "transaction_id": "txn",
            "search_response": [
                {
                    "status": "succ",
                    "data": {"reg_records": [{"name": "farmer-1"}]},
                    "pagination": {"total_count": 1},
                }
            ],
        }
        if self.response_signature == "valid":
            signature = _sign(
                {"header": header, "message": message},
                self.registry_key,
                self.registry_kid,
            )
        elif self.response_signature == "disabled":
            signature = "signature_validation_disabled"
        else:
            signature = ""
        body = json.dumps(
            {"signature": signature, "header": header, "message": message}
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def partner_server():
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()


def _configure(monkeypatch, tmp_path, server, response_signature="valid"):
    pbms_key, pbms_cert, pbms_kid, _pem = _keypair()
    registry_key, _cert, registry_kid, registry_pem = _keypair()
    key_path = tmp_path / "pbms.p12"
    _write_p12(key_path, pbms_key, pbms_cert)
    _Handler.registry_key = registry_key
    _Handler.registry_kid = registry_kid
    _Handler.registry_pem = registry_pem
    _Handler.response_signature = response_signature
    _Handler.captured = {}
    monkeypatch.setenv("PBMS_DCI_RECEIVER_ID", "REGISTRY")
    monkeypatch.setenv("CRYPTO_BACKEND", "partner-mgmt")
    monkeypatch.setenv("CRYPTO_SIGNING_KEY_PATH", str(key_path))
    monkeypatch.setenv("CRYPTO_SIGNING_KEY_PASSWORD", "openg2p")
    monkeypatch.setenv("CRYPTO_ALLOWED_ALGORITHMS", "EdDSA,ES256,RS256")
    monkeypatch.setenv(
        "PARTNER_MGMT_API_URL", f"http://127.0.0.1:{server.server_address[1]}"
    )
    settings = _settings()
    settings.partner_id = "PBMS"
    settings.crypto_backend = "partner-mgmt"
    settings.crypto_signing_key_path = str(key_path)
    settings.crypto_signing_key_password = "openg2p"
    settings.crypto_allowed_algorithms = "EdDSA,ES256,RS256"
    settings.partner_mgmt_api_url = f"http://127.0.0.1:{server.server_address[1]}"
    _reset_crypto()
    return pbms_cert, pbms_kid


def _settings():
    global _SETTINGS
    if _SETTINGS is None:
        config_registry.set(None)
        _SETTINGS = _AdapterSettings()
        config_registry.set([_SETTINGS])
    return _SETTINGS


def _reset_crypto():
    partner_crypto_helper.reset_crypto()
    from openg2p_fastapi_common.crypto import factory

    factory._partner_mgmt_key_store = None


def _connection(server):
    return RegistryConnection.parse(
        "farmer",
        "dci",
        f"http://127.0.0.1:{server.server_address[1]}/dci/registry/sync/search",
        "Farmer",
        "Farmer",
    )


def test_dci_search_signs_request_and_verifies_response(
    partner_server, tmp_path, monkeypatch
):
    pbms_cert, pbms_kid = _configure(monkeypatch, tmp_path, partner_server)
    records, total = dci.search(_connection(partner_server), {"id": "FR-0001"})
    assert total == 1
    assert records == [{"name": "farmer-1"}]

    request = _Handler.captured["request"]
    assert request["header"]["sender_id"] == "PBMS"
    assert request["header"]["receiver_id"] == "REGISTRY"
    assert request["signature"]
    protected, detached, signature = request["signature"].split(".")
    assert detached == ""
    header = orjson.loads(
        base64.urlsafe_b64decode(protected + "=" * (-len(protected) % 4))
    )
    assert header["kid"] == pbms_kid
    payload = {"header": request["header"], "message": request["message"]}
    verifiable = (
        f"{protected}."
        f"{base64.urlsafe_b64encode(orjson.dumps(payload, option=orjson.OPT_SORT_KEYS)).decode().rstrip('=')}."
        f"{signature}"
    )
    PyJWS().decode(verifiable, pbms_cert.public_key(), algorithms=["RS256"])


def test_dci_search_rejects_unsigned_response(partner_server, tmp_path, monkeypatch):
    _configure(monkeypatch, tmp_path, partner_server, response_signature="missing")
    with pytest.raises(dci.DciError, match="signature"):
        dci.search(_connection(partner_server), {"id": "FR-0001"})


def test_dci_search_rejects_disabled_signature_marker(
    partner_server, tmp_path, monkeypatch
):
    _configure(monkeypatch, tmp_path, partner_server, response_signature="disabled")
    with pytest.raises(dci.DciError, match="signature"):
        dci.search(_connection(partner_server), {"id": "FR-0001"})


def test_dci_search_fails_closed_without_signing_key(
    partner_server, tmp_path, monkeypatch
):
    _configure(monkeypatch, tmp_path, partner_server)
    _settings().crypto_signing_key_path = ""
    _reset_crypto()
    with pytest.raises(dci.DciError, match="not signed"):
        dci.search(_connection(partner_server), {"id": "FR-0001"})
    assert "request" not in _Handler.captured
