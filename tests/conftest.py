"""Shared test setup."""

from __future__ import annotations

import pytest

# Settings from the developer's shell must not leak into the tests.
_ISOLATED_ENV = (
    "ENV_FILE",
    "QNAP_VERIFY_SSL",
    "QNAP_CA_FILE",
    "QNAP_TLS_FINGERPRINT",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
)


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ISOLATED_ENV:
        monkeypatch.delenv(name, raising=False)
