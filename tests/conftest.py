"""Shared test setup."""

from __future__ import annotations

from pathlib import Path

import pytest

# Settings from the developer's shell must not leak into the tests.
_ISOLATED_ENV = (
    "ENV_FILE",
    "QNAP_VERIFY_SSL",
    "QNAP_CA_FILE",
    "QNAP_TLS_FINGERPRINT",
    "QNAP_STATE_DIR",
    "QNAP_ALLOWED_SHARES",
    "XDG_STATE_HOME",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
)


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ISOLATED_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def state_dir(_isolated_env: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Each test keeps its login pause files in a directory of its own, never in the real one."""
    path = tmp_path / "qnap-state"
    monkeypatch.setenv("QNAP_STATE_DIR", str(path))
    return path
