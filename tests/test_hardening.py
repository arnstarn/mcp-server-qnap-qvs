"""Log records and tool errors never carry secrets or raw NAS output (no network)."""

from __future__ import annotations

import logging
from pathlib import Path

import httpx
import pytest
import respx

from mcp_server_qnap_qvs import server
from mcp_server_qnap_qvs.config import QVSConfig
from mcp_server_qnap_qvs.qvs_client import QVSClient

from .test_qvs_client import BASE, VMS, _call_tool, _mock_logins, _text

SECRETS = ("secret", "c2VjcmV0", "sid123", "plain_pwd", "CSRF-COOKIE-1", "SESSION-COOKIE-1")


@pytest.fixture
def config(monkeypatch: pytest.MonkeyPatch) -> QVSConfig:
    monkeypatch.setenv("QNAP_HOST", "nas.example.test")
    monkeypatch.setenv("QNAP_PORT", "443")
    monkeypatch.setenv("QNAP_USERNAME", "user")
    monkeypatch.setenv("QNAP_PASSWORD", "secret")
    return QVSConfig()


@pytest.fixture
def fresh_server(monkeypatch: pytest.MonkeyPatch, config: QVSConfig) -> None:
    monkeypatch.setattr(server, "_client", None)


@respx.mock(assert_all_mocked=True)
async def test_no_secret_in_any_log_record_at_debug(
    respx_mock: respx.MockRouter, config: QVSConfig, caplog: pytest.LogCaptureFixture
) -> None:
    """Every logger, httpx and httpcore included, at DEBUG, without main()'s logging set-up."""
    caplog.set_level(logging.DEBUG)
    # main() (called by other tests) holds the HTTP loggers at WARNING; open them up here.
    for name in ("httpx", "httpcore"):
        caplog.set_level(logging.DEBUG, logger=name)
    _mock_logins(respx_mock)
    respx_mock.get(f"{BASE}/qvs/vms").mock(return_value=httpx.Response(200, json=VMS))
    respx_mock.get(f"{BASE}/cgi-bin/management/manaRequest.cgi").mock(
        return_value=httpx.Response(200, text="<QDocRoot></QDocRoot>")
    )
    respx_mock.post(f"{BASE}/qvs/auth/logout").mock(return_value=httpx.Response(200, json={"status": 0}))

    async with QVSClient(config) as client:
        await client.list_vms()
        await client.get_host_resources()

    httpx_lines = [r for r in caplog.records if r.name.startswith("httpx")]
    assert httpx_lines, "expected httpx request lines at DEBUG"
    for record in caplog.records:
        message = record.getMessage()
        for secret in SECRETS:
            assert secret not in message, f"{secret!r} in a {record.name} log record"


def test_filter_is_installed_on_import() -> None:
    from mcp_server_qnap_qvs.qvs_client import _HTTP_LOGGERS

    assert {"httpx", "httpcore.connection", "httpcore.http11"} <= set(_HTTP_LOGGERS)
    for name in _HTTP_LOGGERS:
        assert any(type(f).__name__ == "_RedactQueryFilter" for f in logging.getLogger(name).filters)


@respx.mock(assert_all_mocked=True)
async def test_unparseable_reply_becomes_fixed_text(respx_mock: respx.MockRouter, fresh_server: None) -> None:
    _mock_logins(respx_mock)
    respx_mock.get(f"{BASE}/qvs/vms").mock(return_value=httpx.Response(200, text="not json SECRET-BODY"))

    result = await _call_tool("list_vms", {})

    assert result.isError is True
    text = _text(result)
    assert server.UNEXPECTED_RESPONSE in text
    assert "SECRET-BODY" not in text and "Expecting value" not in text


async def test_any_other_exception_becomes_fixed_text(
    monkeypatch: pytest.MonkeyPatch, fresh_server: None
) -> None:
    async def broken(self: QVSClient) -> None:
        raise KeyError("SECRET-KEY from a NAS reply")

    async def no_login(self: QVSClient) -> QVSClient:
        return self

    monkeypatch.setattr(QVSClient, "__aenter__", no_login)
    monkeypatch.setattr(QVSClient, "get_vm_states", broken)

    result = await _call_tool("get_vm_states", {})

    assert result.isError is True
    text = _text(result)
    assert server.UNEXPECTED_RESPONSE in text
    assert "SECRET-KEY" not in text


async def test_configuration_error_stays_readable(monkeypatch: pytest.MonkeyPatch, fresh_server: None) -> None:
    monkeypatch.delenv("QNAP_HOST", raising=False)

    result = await _call_tool("list_vms", {})

    assert result.isError is True
    assert "Configuration error: QNAP_HOST environment variable is required" in _text(result)


def test_every_tool_is_wrapped() -> None:
    tools = server.mcp._tool_manager.list_tools()
    assert len(tools) == 34
    for tool in tools:
        assert getattr(tool.fn, "__wrapped__", None) is not None, f"{tool.name} is not wrapped by _safe"


def test_dockerfile_is_pinned_and_unprivileged() -> None:
    dockerfile = (Path(__file__).parent.parent / "Dockerfile").read_text()
    from_lines = [line for line in dockerfile.splitlines() if line.startswith("FROM ")]
    assert from_lines and all("@sha256:" in line for line in from_lines)
    user_lines = [line.split()[1] for line in dockerfile.splitlines() if line.startswith("USER ")]
    assert user_lines and user_lines[-1] not in ("root", "0")


async def test_sse_token_compare_is_constant_time() -> None:
    verifier = server.BearerTokenVerifier.__new__(server.BearerTokenVerifier)
    verifier.token = "right-token"
    assert await verifier.verify_token("right-token") is not None
    assert await verifier.verify_token("wrong-token") is None
    assert await verifier.verify_token("") is None
    import inspect

    assert "compare_digest" in inspect.getsource(server.BearerTokenVerifier.verify_token)
