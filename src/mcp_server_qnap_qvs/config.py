"""Configuration for QNAP QVS MCP server."""

from __future__ import annotations

import os
from dataclasses import dataclass

from . import tls

# Fixed error texts: they never contain a URL, a query string or a secret.
VERIFY_SSL_REMOVED = (
    "QNAP_VERIFY_SSL was removed: the NAS certificate is now always verified and cannot be turned off. "
    "Remove QNAP_VERIFY_SSL from the configuration. For a NAS with a self-signed certificate, set "
    "QNAP_CA_FILE (PEM file with the NAS certificate or its CA) or QNAP_TLS_FINGERPRINT (SHA-256 "
    "fingerprint of the NAS certificate); see the TLS section of the README."
)
TLS_OPTIONS_CONFLICT = "Set only one of QNAP_CA_FILE and QNAP_TLS_FINGERPRINT, not both"
BAD_TLS_FINGERPRINT = (
    "QNAP_TLS_FINGERPRINT must be the SHA-256 fingerprint of the NAS certificate: 64 hex digits, colons allowed"
)
BAD_CA_FILE = "QNAP_CA_FILE could not be loaded as a PEM certificate file"

_TRUE_VALUES = ("true", "1", "yes", "on")

ALLOWED_SHARES_ENV = "QNAP_ALLOWED_SHARES"


def _load_env_file() -> None:
    """Load variables from ENV_FILE into os.environ if they're not already set."""
    env_file = os.environ.get("ENV_FILE", "")
    if not env_file:
        return
    try:
        with open(env_file) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, _, val = line.partition("=")
                    key, val = key.strip(), val.strip()
                    if key not in os.environ or not os.environ[key]:
                        os.environ[key] = val
    except FileNotFoundError:
        pass


@dataclass(frozen=True)
class TLSSettings:
    """How the NAS certificate is trusted. Neither set: the certifi/system trust store."""

    ca_file: str | None = None
    fingerprint: bytes | None = None  # SHA-256 digest of the NAS certificate


def load_tls_settings() -> TLSSettings:
    """Read and check the TLS options from the environment (and ENV_FILE).

    Raises ValueError with a fixed message if QNAP_VERIFY_SSL asks for verification to be off,
    if both QNAP_CA_FILE and QNAP_TLS_FINGERPRINT are set, or if either one is unusable.
    """
    _load_env_file()

    verify_ssl = os.environ.get("QNAP_VERIFY_SSL", "").strip().lower()
    if verify_ssl and verify_ssl not in _TRUE_VALUES:
        raise ValueError(VERIFY_SSL_REMOVED)

    ca_file = os.environ.get("QNAP_CA_FILE", "").strip()
    fingerprint_text = os.environ.get("QNAP_TLS_FINGERPRINT", "").strip()
    if ca_file and fingerprint_text:
        raise ValueError(TLS_OPTIONS_CONFLICT)

    if fingerprint_text:
        fingerprint = tls.parse_fingerprint(fingerprint_text)
        if fingerprint is None:
            raise ValueError(BAD_TLS_FINGERPRINT)
        return TLSSettings(fingerprint=fingerprint)

    if ca_file:
        try:
            tls.ca_file_context(ca_file)
        except (OSError, ValueError) as e:
            raise ValueError(BAD_CA_FILE) from e
        return TLSSettings(ca_file=ca_file)

    return TLSSettings()


def load_allowed_shares() -> frozenset[str] | None:
    """The shares that path arguments are limited to, from QNAP_ALLOWED_SHARES (environment or ENV_FILE).

    A comma-separated list of share names, e.g. ``ISO,VM-Exports``, matched case-sensitively;
    ``app_volume`` stands for ``app_volume://`` paths. Space around a name and blank entries are
    ignored. None (no limit) when the variable is unset or names no share. Never taken from a tool
    argument.
    """
    _load_env_file()
    raw = os.environ.get(ALLOWED_SHARES_ENV, "")
    names = frozenset(entry.strip() for entry in raw.split(",") if entry.strip())
    return names or None


class QVSConfig:
    """Configuration loaded from environment variables."""

    def __init__(self) -> None:
        _load_env_file()

        self.host = os.environ.get("QNAP_HOST", "")
        self.port = int(os.environ.get("QNAP_PORT", "443"))
        self.username = os.environ.get("QNAP_USERNAME", "")
        self.password = os.environ.get("QNAP_PASSWORD", "")
        self.tls = load_tls_settings()

        if not self.host:
            raise ValueError("QNAP_HOST environment variable is required")
        if not self.username:
            raise ValueError("QNAP_USERNAME environment variable is required")
        if not self.password:
            raise ValueError("QNAP_PASSWORD environment variable is required")

    @property
    def base_url(self) -> str:
        return f"https://{self.host}:{self.port}"
