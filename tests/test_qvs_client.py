"""QVSClient session handling and error text, against a mocked NAS (no network)."""

from __future__ import annotations

import json
import logging
import ssl
from typing import Any, Callable

import httpx
import pytest
import respx
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult, TextContent

from mcp_server_qnap_qvs import qvs_client, server
from mcp_server_qnap_qvs.config import QVSConfig
from mcp_server_qnap_qvs.qvs_client import QVSClient, QVSError

BASE = "https://nas.example.test:443"

QTS_OK = (
    "<QDocRoot><authPassed><![CDATA[1]]></authPassed>"
    "<authSid><![CDATA[sid123]]></authSid></QDocRoot>"
)
QTS_BAD = "<QDocRoot><authPassed><![CDATA[0]]></authPassed></QDocRoot>"
EXPIRED = {"status": 5, "detail": "Authentication credentials were not provided."}
VMS = {"status": 0, "data": [{"id": 1, "name": "vm1"}]}


@pytest.fixture
def config(monkeypatch: pytest.MonkeyPatch) -> QVSConfig:
    monkeypatch.delenv("ENV_FILE", raising=False)
    monkeypatch.setenv("QNAP_HOST", "nas.example.test")
    monkeypatch.setenv("QNAP_PORT", "443")
    monkeypatch.setenv("QNAP_USERNAME", "user")
    monkeypatch.setenv("QNAP_PASSWORD", "secret")
    return QVSConfig()


LOGIN_COOKIES = [
    ("set-cookie", "csrftoken=CSRF-COOKIE-1; Path=/"),
    ("set-cookie", "sessionid=SESSION-COOKIE-1; Path=/"),
]


def _mock_logins(router: respx.MockRouter, qts_body: str = QTS_OK) -> tuple[respx.Route, respx.Route]:
    qts = router.get(f"{BASE}/cgi-bin/authLogin.cgi").mock(return_value=httpx.Response(200, text=qts_body))
    qvs = router.post(f"{BASE}/qvs/auth/login").mock(
        return_value=httpx.Response(200, json={"status": 0}, headers=LOGIN_COOKIES)
    )
    return qts, qvs


@respx.mock(assert_all_mocked=True)
async def test_expired_session_logs_in_again_and_retries(respx_mock: respx.MockRouter, config: QVSConfig) -> None:
    qts, _ = _mock_logins(respx_mock)
    vms = respx_mock.get(f"{BASE}/qvs/vms").mock(
        side_effect=[httpx.Response(200, json=VMS), httpx.Response(200, json=EXPIRED), httpx.Response(200, json=VMS)]
    )
    respx_mock.post(f"{BASE}/qvs/auth/logout").mock(return_value=httpx.Response(200, json={"status": 0}))

    async with QVSClient(config) as client:
        assert await client.list_vms() == VMS
        assert await client.list_vms() == VMS  # expired, logged in again, retried

    assert qts.call_count == 2
    assert vms.call_count == 3


@respx.mock(assert_all_mocked=True)
async def test_http_401_also_logs_in_again(respx_mock: respx.MockRouter, config: QVSConfig) -> None:
    qts, _ = _mock_logins(respx_mock)
    respx_mock.get(f"{BASE}/qvs/vms").mock(side_effect=[httpx.Response(401), httpx.Response(200, json=VMS)])

    client = QVSClient(config)
    await client.__aenter__()
    assert await client.list_vms() == VMS
    assert qts.call_count == 2


@respx.mock(assert_all_mocked=True)
async def test_still_expired_after_relogin_raises(respx_mock: respx.MockRouter, config: QVSConfig) -> None:
    qts, _ = _mock_logins(respx_mock)
    respx_mock.get(f"{BASE}/qvs/vms").mock(return_value=httpx.Response(200, json=EXPIRED))

    client = QVSClient(config)
    await client.__aenter__()
    with pytest.raises(QVSError, match="after logging in again"):
        await client.list_vms()
    assert qts.call_count == 2  # one login at start, exactly one more: no loop


@respx.mock(assert_all_mocked=True)
async def test_failed_login_is_not_repeated_during_cooldown(
    respx_mock: respx.MockRouter, config: QVSConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr(qvs_client.time, "monotonic", lambda: now[0])
    qts = respx_mock.get(f"{BASE}/cgi-bin/authLogin.cgi").mock(
        side_effect=[httpx.Response(200, text=body) for body in (QTS_OK, QTS_BAD, QTS_OK)]
    )
    respx_mock.post(f"{BASE}/qvs/auth/login").mock(
        return_value=httpx.Response(200, json={"status": 0}, headers={"set-cookie": "csrftoken=tok; Path=/"})
    )
    respx_mock.get(f"{BASE}/qvs/vms").mock(
        side_effect=[httpx.Response(200, json=EXPIRED)] * 3 + [httpx.Response(200, json=VMS)]
    )

    client = QVSClient(config)
    await client.__aenter__()

    with pytest.raises(QVSError, match="invalid credentials"):
        await client.list_vms()  # session expired, new login refused by the NAS
    assert qts.call_count == 2

    with pytest.raises(QVSError, match="Not logging in again"):
        await client.list_vms()  # inside the cooldown: the NAS is not asked again
    assert qts.call_count == 2

    now[0] += qvs_client.LOGIN_RETRY_COOLDOWN_SECONDS + 1
    assert await client.list_vms() == VMS  # after the cooldown it tries once more
    assert qts.call_count == 3


# ── Error text (SEC-41): nothing from URLs, bodies, cookies or credentials ──────

SECRET_BODY = "SECRET-BODY csrftoken=CSRF-COOKIE-1 sessionid=SESSION-COOKIE-1 NAS_SID=sid123"
# None of these may reach the MCP client or the log.
LEAKS = (
    "nas.example.test", "https://", "sid=", "sid123", "SECRET-BODY", "secret", "plain_pwd",
    "CSRF-COOKIE-1", "SESSION-COOKIE-1",
)


def _url_error(kind: type[httpx.RequestError], path: str) -> httpx.RequestError:
    """A transport error whose text holds the full URL with the QTS sid, as httpx messages can."""
    return kind(f"failed to reach {BASE}{path}?sid=sid123&subfunc=sysinfo")


def _assert_clean(text: str) -> None:
    for leak in LEAKS:
        assert leak not in text, f"{leak!r} leaked into {text!r}"


@respx.mock(assert_all_mocked=True)
async def test_http_error_has_no_body_or_path(respx_mock: respx.MockRouter, config: QVSConfig) -> None:
    _mock_logins(respx_mock)
    respx_mock.get(f"{BASE}/qvs/vms/7").mock(return_value=httpx.Response(500, text=SECRET_BODY))

    client = QVSClient(config)
    await client.__aenter__()
    with pytest.raises(QVSError) as exc:
        await client.get_vm("7")
    assert str(exc.value) == "QVS request failed (HTTP 500)"
    assert exc.value.status_code == 500


@respx.mock(assert_all_mocked=True)
async def test_network_error_has_no_url_or_sid(respx_mock: respx.MockRouter, config: QVSConfig) -> None:
    _mock_logins(respx_mock)
    respx_mock.get(f"{BASE}/qvs/vms").mock(side_effect=_url_error(httpx.ReadTimeout, "/qvs/vms"))

    client = QVSClient(config)
    await client.__aenter__()
    with pytest.raises(QVSError) as exc:
        await client.list_vms()
    assert str(exc.value) == "NAS unreachable or timed out"
    assert exc.value.__cause__ is None and exc.value.__suppress_context__  # httpx text not chained


async def test_tls_failure_is_named_without_details(config: QVSConfig) -> None:
    def tls_failure(request: httpx.Request) -> httpx.Response:
        try:
            raise ssl.SSLCertVerificationError("certificate verify failed for sid123")
        except ssl.SSLError:
            # As in httpx, the ssl error is only the context of the ConnectError.
            raise httpx.ConnectError(f"certificate verify failed on {request.url}?sid=sid123")

    # respx replaces the exception chain when it re-raises, so use a plain mock transport.
    client = QVSClient(config)
    client._client = httpx.AsyncClient(base_url=config.base_url, transport=httpx.MockTransport(tls_failure))
    with pytest.raises(QVSError) as exc:
        await client.list_vms()
    assert str(exc.value).startswith("TLS connection to the NAS failed")
    _assert_clean(str(exc.value))


@respx.mock(assert_all_mocked=True)
async def test_login_network_error_hides_password_and_skips_cooldown(
    respx_mock: respx.MockRouter, config: QVSConfig
) -> None:
    qts = respx_mock.get(f"{BASE}/cgi-bin/authLogin.cgi").mock(
        side_effect=[
            httpx.ConnectTimeout(f"timed out: {BASE}/cgi-bin/authLogin.cgi?user=user&plain_pwd=secret"),
            httpx.Response(200, text=QTS_OK),
        ]
    )
    respx_mock.post(f"{BASE}/qvs/auth/login").mock(
        return_value=httpx.Response(200, json={"status": 0}, headers=LOGIN_COOKIES)
    )

    client = QVSClient(config)
    with pytest.raises(QVSError) as exc:
        await client.__aenter__()
    assert str(exc.value) == "NAS unreachable or timed out"

    await client._login()  # a network error starts no cooldown: the NAS is asked again
    assert qts.call_count == 2


# Each case: tool, arguments, NAS mocks, the fixed text the client should see.
def _vm_500(router: respx.MockRouter) -> None:
    _mock_logins(router)
    router.get(f"{BASE}/qvs/vms").mock(return_value=httpx.Response(500, text=SECRET_BODY))


def _get_vm_404(router: respx.MockRouter) -> None:
    _mock_logins(router)
    router.get(f"{BASE}/qvs/vms/7").mock(return_value=httpx.Response(404, text=SECRET_BODY))


def _start_unreachable(router: respx.MockRouter) -> None:
    _mock_logins(router)
    router.post(f"{BASE}/qvs/vms/7/start").mock(side_effect=_url_error(httpx.ConnectError, "/qvs/vms/7/start"))


def _snapshot_forbidden(router: respx.MockRouter) -> None:
    _mock_logins(router)
    router.delete(f"{BASE}/qvs/vms/7/snapshots/2").mock(return_value=httpx.Response(403, text=SECRET_BODY))


def _sysinfo_unreachable(router: respx.MockRouter) -> None:
    _mock_logins(router)
    router.get(f"{BASE}/qvs/vms").mock(return_value=httpx.Response(200, json=VMS))
    router.get(f"{BASE}/cgi-bin/management/manaRequest.cgi").mock(
        side_effect=_url_error(httpx.ConnectError, "/cgi-bin/management/manaRequest.cgi")
    )


def _login_unreachable(router: respx.MockRouter) -> None:
    router.get(f"{BASE}/cgi-bin/authLogin.cgi").mock(
        side_effect=httpx.ConnectTimeout(f"timed out: {BASE}/cgi-bin/authLogin.cgi?user=user&plain_pwd=secret")
    )


def _login_refused(router: respx.MockRouter) -> None:
    router.get(f"{BASE}/cgi-bin/authLogin.cgi").mock(return_value=httpx.Response(200, text=QTS_BAD))


TOOL_FAILURES: list[tuple[str, dict[str, Any], Callable[[respx.MockRouter], None], str]] = [
    ("list_vms", {}, _vm_500, "QVS request failed (HTTP 500)"),
    ("get_vm", {"vm_id": "7"}, _get_vm_404, "QVS request failed (HTTP 404)"),
    ("start_vm", {"vm_id": "7"}, _start_unreachable, "NAS unreachable or timed out"),
    (
        "delete_snapshot",
        {"vm_id": "7", "snapshot_id": "2", "confirm": True},
        _snapshot_forbidden,
        "QVS authentication failed after logging in again (HTTP 403)",
    ),
    ("get_overview", {}, _sysinfo_unreachable, "NAS unreachable or timed out"),
    ("list_vms", {}, _login_unreachable, "NAS unreachable or timed out"),
    ("get_vm_states", {}, _login_refused, "QTS login failed: invalid credentials"),
]


@pytest.fixture
def fresh_server(monkeypatch: pytest.MonkeyPatch, config: QVSConfig) -> None:
    """Start each tool test without the server's cached QVS client (and its login state)."""
    monkeypatch.setattr(server, "_client", None)


async def _call_tool(name: str, arguments: dict[str, Any]) -> CallToolResult:
    """Call a tool the way an MCP client does, over an in-memory session."""
    async with create_connected_server_and_client_session(server.mcp._mcp_server) as session:
        return await session.call_tool(name, arguments)


def _text(result: CallToolResult) -> str:
    return "\n".join(c.text for c in result.content if isinstance(c, TextContent))


@pytest.mark.parametrize(("tool", "arguments", "mock_nas", "message"), TOOL_FAILURES)
@respx.mock(assert_all_mocked=True)
async def test_tool_failures_are_flagged_and_clean(
    respx_mock: respx.MockRouter,
    fresh_server: None,
    caplog: pytest.LogCaptureFixture,
    tool: str,
    arguments: dict[str, Any],
    mock_nas: Callable[[respx.MockRouter], None],
    message: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    mock_nas(respx_mock)

    result = await _call_tool(tool, arguments)

    assert result.isError is True
    text = _text(result)
    assert message in text
    _assert_clean(text)
    assert "/qvs/" not in text and "/cgi-bin/" not in text
    # Our own and the MCP SDK's log lines; httpx/httpcore are held at WARNING by main().
    for record in caplog.records:
        if not record.name.startswith(("httpx", "httpcore")):
            _assert_clean(record.getMessage())


@respx.mock(assert_all_mocked=True)
async def test_tool_success_output_is_unchanged(respx_mock: respx.MockRouter, fresh_server: None) -> None:
    _mock_logins(respx_mock)
    respx_mock.get(f"{BASE}/qvs/vms").mock(return_value=httpx.Response(200, json=VMS))

    result = await _call_tool("list_vms", {})

    assert result.isError is False
    assert _text(result) == json.dumps(VMS, indent=2)
