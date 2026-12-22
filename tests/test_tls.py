"""The NAS certificate is always verified (SEC-41).

These tests run a real HTTPS server on 127.0.0.1 with freshly made self-signed certificates.
No real NAS and no network beyond 127.0.0.1.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import ipaddress
import json
import logging
import ssl
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from mcp_server_qnap_qvs import server as server_module
from mcp_server_qnap_qvs import tls
from mcp_server_qnap_qvs.config import (
    BAD_CA_FILE,
    BAD_TLS_FINGERPRINT,
    TLS_OPTIONS_CONFLICT,
    VERIFY_SSL_REMOVED,
    QVSConfig,
    TLSSettings,
)
from mcp_server_qnap_qvs.qvs_client import TLS_FINGERPRINT_MISMATCH, QVSClient, QVSError

PASSWORD = "secret-test-password"
PASSWORD_B64 = base64.b64encode(PASSWORD.encode()).decode()
QTS_OK = (
    "<QDocRoot><authPassed><![CDATA[1]]></authPassed>"
    "<authSid><![CDATA[sid123]]></authSid></QDocRoot>"
)
QTS_BAD = "<QDocRoot><authPassed><![CDATA[0]]></authPassed></QDocRoot>"
VMS = {"status": 0, "data": [{"id": 1, "name": "vm1"}]}


# ── Certificates ─────────────────────────────────────────────────


@dataclass
class Cert:
    pem_file: Path
    key_file: Path
    der: bytes

    @property
    def fingerprint(self) -> str:
        """As `openssl x509 -fingerprint -sha256` prints it: upper case, with colons."""
        return ":".join(f"{b:02X}" for b in hashlib.sha256(self.der).digest())

    def server_context(self) -> ssl.SSLContext:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.pem_file, self.key_file)
        return context


def make_self_signed(directory: Path, name: str, dns: list[str], ips: list[str]) -> Cert:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    alt_names: list[x509.GeneralName] = [x509.DNSName(d) for d in dns]
    alt_names += [x509.IPAddress(ipaddress.ip_address(i)) for i in ips]
    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName(alt_names), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(ski, critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ski), critical=False)
        .sign(key, hashes.SHA256())
    )
    pem_file = directory / f"{name}.pem"
    key_file = directory / f"{name}.key"
    pem_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return Cert(pem_file, key_file, cert.public_bytes(serialization.Encoding.DER))


@pytest.fixture
def nas_cert(tmp_path: Path) -> Cert:
    """The NAS's own self-signed certificate, valid for the address the tests connect to."""
    return make_self_signed(tmp_path, "nas", dns=["nas.example.test"], ips=["127.0.0.1"])


@pytest.fixture
def other_cert(tmp_path: Path) -> Cert:
    """Another self-signed certificate for the same names (an impostor's)."""
    return make_self_signed(tmp_path, "other", dns=["nas.example.test"], ips=["127.0.0.1"])


@pytest.fixture
def name_only_cert(tmp_path: Path) -> Cert:
    """A self-signed certificate that names nas.example.test but not 127.0.0.1."""
    return make_self_signed(tmp_path, "name-only", dns=["nas.example.test"], ips=[])


# ── A fake NAS over real HTTPS ───────────────────────────────────


class FakeNAS(ThreadingHTTPServer):
    """HTTPS server that records every HTTP request line it receives (path only, no query)."""

    daemon_threads = True

    def __init__(self, context: ssl.SSLContext) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.requests: list[str] = []
        self.connections = 0
        self._contexts = [context]

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    def use(self, *contexts: ssl.SSLContext) -> None:
        """The next connection gets contexts[0], the one after contexts[1], ...; the last one stays."""
        self._contexts = list(contexts)

    def get_request(self) -> tuple[ssl.SSLSocket, Any]:
        sock, addr = self.socket.accept()
        sock.settimeout(5)
        self.connections += 1
        context = self._contexts.pop(0) if len(self._contexts) > 1 else self._contexts[0]
        return context.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), addr

    def finish_request(self, request: Any, client_address: Any) -> None:
        try:
            request.do_handshake()
        except OSError:
            return  # the client refused our certificate (or only read it and hung up)
        super().finish_request(request, client_address)

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass  # a client hanging up mid-connection is expected here


class _Handler(BaseHTTPRequestHandler):
    server: FakeNAS

    def log_message(self, format: str, *args: object) -> None:
        pass

    def parse_request(self) -> bool:
        ok = super().parse_request()
        self.server.requests.append(f"{self.command} {urlsplit(self.path).path}" if ok else "unparsable")
        return ok

    def _reply(self, body: str, content_type: str, cookie: str | None = None) -> None:
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/qvs/auth/check":
            # QVS signs a QTS administrator in from the NAS_SID cookie.
            if "NAS_SID=sid123" in (self.headers.get("Cookie") or ""):
                self._reply(json.dumps({"status": 0}), "application/json", "csrftoken=tok; Path=/")
            else:
                self._reply(json.dumps({"status": 5, "detail": "need login"}), "application/json")
        else:
            self._reply(json.dumps(VMS), "application/json")

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        if urlsplit(self.path).path == "/cgi-bin/authLogin.cgi":
            form = parse_qs(body)
            accepted = form.get("user") == ["user"] and form.get("pwd") == [PASSWORD_B64]
            self._reply(QTS_OK if accepted else QTS_BAD, "text/xml")
        else:
            self._reply(json.dumps({"status": 0}), "application/json")


@pytest.fixture
def start_nas() -> Iterator[Callable[[Cert], FakeNAS]]:
    servers: list[FakeNAS] = []

    def start(cert: Cert) -> FakeNAS:
        nas = FakeNAS(cert.server_context())
        threading.Thread(target=nas.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        servers.append(nas)
        return nas

    yield start
    for nas in servers:
        nas.shutdown()
        nas.server_close()


def config_for(monkeypatch: pytest.MonkeyPatch, nas: FakeNAS, **tls_env: str) -> QVSConfig:
    monkeypatch.setenv("QNAP_HOST", "127.0.0.1")
    monkeypatch.setenv("QNAP_PORT", str(nas.port))
    monkeypatch.setenv("QNAP_USERNAME", "user")
    monkeypatch.setenv("QNAP_PASSWORD", PASSWORD)
    for name, value in tls_env.items():
        monkeypatch.setenv(name, value)
    return QVSConfig()


LOGGED_IN = ["POST /cgi-bin/authLogin.cgi", "GET /qvs/auth/check"]


# ── Default: system/certifi trust store ─────────────────────────


async def test_no_option_rejects_self_signed_nas(monkeypatch, start_nas, nas_cert, state_dir) -> None:
    nas = start_nas(nas_cert)
    config = config_for(monkeypatch, nas)

    with pytest.raises(QVSError, match="TLS connection to the NAS failed"):
        await QVSClient(config).__aenter__()
    assert nas.connections >= 1
    assert nas.requests == []  # the login (with the password) was never sent
    assert not list(state_dir.glob("*.json"))  # a TLS failure is not a refused login: no login pause


# ── QNAP_CA_FILE ─────────────────────────────────────────────────


async def test_ca_file_with_the_nas_certificate_is_accepted(monkeypatch, start_nas, nas_cert) -> None:
    nas = start_nas(nas_cert)
    config = config_for(monkeypatch, nas, QNAP_CA_FILE=str(nas_cert.pem_file))

    async with QVSClient(config) as client:
        assert await client.list_vms() == VMS
    assert nas.requests[:3] == [*LOGGED_IN, "GET /qvs/vms"]


async def test_ca_file_with_another_certificate_is_rejected(monkeypatch, start_nas, nas_cert, other_cert) -> None:
    nas = start_nas(nas_cert)
    config = config_for(monkeypatch, nas, QNAP_CA_FILE=str(other_cert.pem_file))

    with pytest.raises(QVSError, match="TLS connection to the NAS failed"):
        await QVSClient(config).__aenter__()
    assert nas.requests == []


async def test_ca_file_keeps_the_hostname_check(monkeypatch, start_nas, name_only_cert) -> None:
    # The right certificate, but it does not name 127.0.0.1, the address in QNAP_HOST.
    nas = start_nas(name_only_cert)
    config = config_for(monkeypatch, nas, QNAP_CA_FILE=str(name_only_cert.pem_file))

    with pytest.raises(QVSError, match="TLS connection to the NAS failed"):
        await QVSClient(config).__aenter__()
    assert nas.requests == []


# ── QNAP_TLS_FINGERPRINT ─────────────────────────────────────────


async def test_fingerprint_of_the_nas_certificate_is_accepted(monkeypatch, start_nas, name_only_cert) -> None:
    # The pin binds the identity, so a certificate that does not name QNAP_HOST is fine.
    nas = start_nas(name_only_cert)
    config = config_for(monkeypatch, nas, QNAP_TLS_FINGERPRINT=name_only_cert.fingerprint)

    async with QVSClient(config) as client:
        assert await client.list_vms() == VMS
    assert nas.requests[:3] == [*LOGGED_IN, "GET /qvs/vms"]


async def test_wrong_fingerprint_is_rejected_before_any_request(
    monkeypatch, start_nas, nas_cert, other_cert
) -> None:
    nas = start_nas(nas_cert)
    config = config_for(monkeypatch, nas, QNAP_TLS_FINGERPRINT=other_cert.fingerprint)

    with pytest.raises(QVSError) as excinfo:
        await QVSClient(config).__aenter__()
    assert str(excinfo.value) == TLS_FINGERPRINT_MISMATCH
    assert nas.connections == 1  # the certificate check connected once ...
    assert nas.requests == []  # ... and sent no HTTP at all


async def test_certificate_swapped_right_after_the_check_is_rejected(
    monkeypatch, start_nas, nas_cert, other_cert
) -> None:
    # The check sees the right certificate; the next connection (the login) gets another one.
    nas = start_nas(nas_cert)
    nas.use(nas_cert.server_context(), other_cert.server_context())
    config = config_for(monkeypatch, nas, QNAP_TLS_FINGERPRINT=nas_cert.fingerprint)

    with pytest.raises(QVSError, match="TLS connection to the NAS failed"):
        await QVSClient(config).__aenter__()
    assert nas.connections == 2
    assert nas.requests == []  # the password never left the client


async def test_certificate_swapped_during_the_session_is_rejected(
    monkeypatch, start_nas, nas_cert, other_cert
) -> None:
    nas = start_nas(nas_cert)
    config = config_for(monkeypatch, nas, QNAP_TLS_FINGERPRINT=nas_cert.fingerprint)

    async with QVSClient(config) as client:
        assert await client.list_vms() == VMS
        seen = len(nas.requests)
        nas.use(other_cert.server_context())
        with pytest.raises(QVSError, match="TLS connection to the NAS failed"):
            await client.list_vms()
    assert nas.requests[seen:] == []  # neither the request nor the logout reached the new certificate


def test_fingerprint_accepts_colons_and_any_case(nas_cert: Cert) -> None:
    digest = hashlib.sha256(nas_cert.der).digest()
    assert tls.parse_fingerprint(nas_cert.fingerprint) == digest
    assert tls.parse_fingerprint(nas_cert.fingerprint.replace(":", "").lower()) == digest
    assert tls.parse_fingerprint(f"  {nas_cert.fingerprint.lower()}\n") == digest


# ── Configuration ────────────────────────────────────────────────


@pytest.fixture
def base_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QNAP_HOST", "nas.example.test")
    monkeypatch.setenv("QNAP_USERNAME", "user")
    monkeypatch.setenv("QNAP_PASSWORD", PASSWORD)


@pytest.mark.parametrize("value", ["false", "False", "0", "no", "off", "anything-else"])
def test_verify_ssl_off_refuses_to_load(monkeypatch, base_env, value: str) -> None:
    monkeypatch.setenv("QNAP_VERIFY_SSL", value)
    with pytest.raises(ValueError) as excinfo:
        QVSConfig()
    message = str(excinfo.value)
    assert message == VERIFY_SSL_REMOVED
    assert "QNAP_CA_FILE" in message and "QNAP_TLS_FINGERPRINT" in message


def test_verify_ssl_off_in_env_file_refuses_to_load(monkeypatch, base_env, tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("QNAP_VERIFY_SSL=false\n")
    monkeypatch.setenv("ENV_FILE", str(env_file))
    with pytest.raises(ValueError, match="QNAP_VERIFY_SSL was removed"):
        QVSConfig()


@pytest.mark.parametrize("value", ["true", "TRUE", "1", "yes"])
def test_verify_ssl_true_is_accepted_and_ignored(monkeypatch, base_env, value: str) -> None:
    monkeypatch.setenv("QNAP_VERIFY_SSL", value)
    assert QVSConfig().tls == TLSSettings()


def test_server_refuses_to_start_with_verify_ssl_off(monkeypatch, caplog) -> None:
    monkeypatch.setenv("QNAP_VERIFY_SSL", "false")
    monkeypatch.setenv("MCP_TRANSPORT", "stdio")

    def must_not_run(*args: object, **kwargs: object) -> None:
        raise AssertionError("the server started")

    monkeypatch.setattr(server_module.mcp, "run", must_not_run)
    with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as excinfo:
        server_module.main()
    assert excinfo.value.code == 1
    assert VERIFY_SSL_REMOVED in caplog.text


def test_both_tls_options_refused(monkeypatch, base_env, nas_cert) -> None:
    monkeypatch.setenv("QNAP_CA_FILE", str(nas_cert.pem_file))
    monkeypatch.setenv("QNAP_TLS_FINGERPRINT", nas_cert.fingerprint)
    with pytest.raises(ValueError) as excinfo:
        QVSConfig()
    assert str(excinfo.value) == TLS_OPTIONS_CONFLICT


@pytest.mark.parametrize("value", ["abc", "zz" * 32, "a" * 63, "a" * 66, "sha256 Fingerprint=AB"])
def test_malformed_fingerprint_refused(monkeypatch, base_env, value: str) -> None:
    monkeypatch.setenv("QNAP_TLS_FINGERPRINT", value)
    with pytest.raises(ValueError) as excinfo:
        QVSConfig()
    assert str(excinfo.value) == BAD_TLS_FINGERPRINT


@pytest.mark.parametrize("content", [None, "not a certificate\n"])
def test_unusable_ca_file_refused(monkeypatch, base_env, tmp_path: Path, content: str | None) -> None:
    path = tmp_path / "nas.pem"
    if content is not None:
        path.write_text(content)
    monkeypatch.setenv("QNAP_CA_FILE", str(path))
    with pytest.raises(ValueError) as excinfo:
        QVSConfig()
    assert str(excinfo.value) == BAD_CA_FILE


def test_no_tool_takes_connection_or_tls_arguments() -> None:
    """Where to connect and what to trust comes from the configuration only, never from a tool call."""
    forbidden = {"host", "port", "base_url", "url_base", "verify", "verify_ssl", "ssl", "ca_file", "fingerprint"}
    for tool in server_module.mcp._tool_manager.list_tools():
        params = set((tool.parameters or {}).get("properties", {}))
        assert not params & forbidden, f"{tool.name} takes {params & forbidden}"
