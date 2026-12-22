"""TLS trust for the connection to the NAS. The NAS certificate is always verified.

How the NAS is trusted comes from the environment only, never from a tool argument:

- default: the certifi/system trust store, with hostname checks (httpx ``verify=True``);
- ``QNAP_CA_FILE``: a PEM file with a CA or the NAS's own certificate, with hostname checks;
- ``QNAP_TLS_FINGERPRINT``: the SHA-256 fingerprint of the NAS certificate. The certificate is
  read in a TLS handshake that sends no application data, compared with the fingerprint, and on
  a match it becomes the only certificate the HTTP client trusts, so OpenSSL rejects any other
  certificate in every later handshake, before a byte of HTTP is sent.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import socket
import ssl

_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


def parse_fingerprint(value: str) -> bytes | None:
    """Return the 32-byte SHA-256 digest from hex (colons and any case allowed), or None if invalid."""
    cleaned = value.strip().replace(":", "").lower()
    if not _SHA256_HEX.fullmatch(cleaned):
        return None
    return bytes.fromhex(cleaned)


def ca_file_context(path: str) -> ssl.SSLContext:
    """Trust only the certificates in ``path`` (PEM). Hostname checking stays on.

    VERIFY_X509_PARTIAL_CHAIN lets a self-signed or leaf certificate in the file be the trust anchor.
    Raises OSError (ssl.SSLError included) if the file can't be read or holds no certificate.
    """
    context = ssl.create_default_context(cafile=path)
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return context


def read_peer_certificate(host: str, port: int, timeout: float) -> bytes:
    """Do a TLS handshake without verification and return the server certificate (DER).

    Sends nothing but the handshake and closes the connection, so the unverified peer never
    sees a request, a cookie or a credential.
    """
    probe = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    probe.check_hostname = False
    probe.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=timeout) as sock:
        with probe.wrap_socket(sock, server_hostname=host) as tls_sock:
            der = tls_sock.getpeercert(binary_form=True)
    if not der:
        raise ssl.SSLError("the server sent no certificate")
    return der


def matches_fingerprint(der: bytes, fingerprint: bytes) -> bool:
    """Compare the certificate's SHA-256 digest with the expected one in constant time."""
    return hmac.compare_digest(hashlib.sha256(der).digest(), fingerprint)


def pinned_context(der: bytes) -> ssl.SSLContext:
    """An SSL context that trusts exactly this certificate and nothing else.

    No hostname check: the pin binds the identity. Validity dates and the handshake signature are
    still checked by OpenSSL, so only the holder of this certificate's private key gets through.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_verify_locations(cadata=ssl.DER_cert_to_PEM_cert(der))
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return context
