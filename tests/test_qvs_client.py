"""QVSClient login, session handling and error text, against a mocked NAS (no network)."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import ssl
import stat
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs

import httpx
import pytest
import respx
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult, TextContent

from mcp_server_qnap_qvs import login_pause, qvs_client, server
from mcp_server_qnap_qvs.config import QVSConfig
from mcp_server_qnap_qvs.qvs_client import (
    LOGIN_NEEDS_2SV,
    LOGIN_REFUSED,
    LOGIN_STATE_UNSAFE,
    QVS_SESSION_REFUSED,
    QVSClient,
    QVSError,
)

BASE = "https://nas.example.test:443"
PASSWORD = "secret"
PASSWORD_B64 = base64.b64encode(PASSWORD.encode()).decode()

QTS_OK = (
    "<QDocRoot><authPassed><![CDATA[1]]></authPassed>"
    "<authSid><![CDATA[sid123]]></authSid><need_2sv><![CDATA[0]]></need_2sv></QDocRoot>"
)
QTS_BAD = (
    "<QDocRoot><authPassed><![CDATA[0]]></authPassed><errorValue><![CDATA[-1]]></errorValue>"
    "<authMessageRet><![CDATA[]]></authMessageRet></QDocRoot>"
)
QTS_2SV = "<QDocRoot><authPassed><![CDATA[0]]></authPassed><need_2sv><![CDATA[1]]></need_2sv></QDocRoot>"
CHECK_OK = {"status": 0}
NEED_LOGIN = {"status": 5, "detail": "need login"}
EXPIRED = NEED_LOGIN
VMS = {"status": 0, "data": [{"id": 1, "name": "vm1"}]}
PAUSED = r"^Not logging in again for \d+s after a refused login"


@pytest.fixture
def config(monkeypatch: pytest.MonkeyPatch) -> QVSConfig:
    monkeypatch.delenv("ENV_FILE", raising=False)
    monkeypatch.setenv("QNAP_HOST", "nas.example.test")
    monkeypatch.setenv("QNAP_PORT", "443")
    monkeypatch.setenv("QNAP_USERNAME", "user")
    monkeypatch.setenv("QNAP_PASSWORD", PASSWORD)
    return QVSConfig()


LOGIN_COOKIES = [
    ("set-cookie", "csrftoken=CSRF-COOKIE-1; Path=/"),
    ("set-cookie", "sessionid=SESSION-COOKIE-1; Path=/"),
]


def _reply(reply: str | dict[str, Any] | httpx.Response, headers: Any = None) -> httpx.Response:
    if isinstance(reply, httpx.Response):
        return reply
    if isinstance(reply, str):
        return httpx.Response(200, text=reply, headers=headers)
    return httpx.Response(200, json=reply, headers=headers)


def _mock_logins(
    router: respx.MockRouter,
    qts_reply: str | httpx.Response = QTS_OK,
    check_reply: dict[str, Any] | httpx.Response = CHECK_OK,
) -> tuple[respx.Route, respx.Route]:
    """The QTS login (POST authLogin.cgi) and the QVS session check (GET /qvs/auth/check)."""
    qts = router.post(f"{BASE}/cgi-bin/authLogin.cgi").mock(return_value=_reply(qts_reply))
    check = router.get(f"{BASE}/qvs/auth/check").mock(return_value=_reply(check_reply, LOGIN_COOKIES))
    return qts, check


class FakeClock:
    """Stands in for the time module inside qvs_client: wall clock and monotonic clock move together."""

    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(qvs_client, "time", fake)
    return fake


def _pause_file(state_dir: Path) -> Path:
    return state_dir / login_pause.file_name("nas.example.test", 443, "user")


# ── Login ────────────────────────────────────────────────────────


@respx.mock(assert_all_mocked=True)
async def test_login_posts_a_form_and_keeps_the_password_out_of_urls_and_logs(
    respx_mock: respx.MockRouter, config: QVSConfig, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    qts, check = _mock_logins(respx_mock)

    await QVSClient(config)._login()

    login = qts.calls.last.request
    assert login.method == "POST"
    assert login.url.query == b""
    assert PASSWORD not in str(login.url) and "pwd" not in str(login.url)
    assert login.headers["content-type"] == "application/x-www-form-urlencoded"
    form = parse_qs(login.content.decode())
    assert form == {"user": ["user"], "pwd": [PASSWORD_B64], "serviceKey": ["1"], "remme": ["1"]}
    assert PASSWORD.encode() not in login.content  # only its base64 form is sent

    session_check = check.calls.last.request
    assert session_check.method == "GET"
    assert "NAS_SID=sid123" in session_check.headers["cookie"]

    assert caplog.records  # the login did log
    for record in caplog.records:  # every logger, httpx included
        message = record.getMessage()
        for leak in (PASSWORD, PASSWORD_B64, "plain_pwd", "sid123", "CSRF-COOKIE-1", "SESSION-COOKIE-1"):
            assert leak not in message, f"{leak!r} in log line {message!r}"


@respx.mock(assert_all_mocked=True, assert_all_called=False)
async def test_qvs_auth_login_is_never_called(respx_mock: respx.MockRouter, config: QVSConfig) -> None:
    qvs_login = respx_mock.post(f"{BASE}/qvs/auth/login").mock(return_value=httpx.Response(200, json=CHECK_OK))
    qts, check = _mock_logins(respx_mock)
    respx_mock.get(f"{BASE}/qvs/vms").mock(
        side_effect=[httpx.Response(200, json=EXPIRED), httpx.Response(200, json=VMS)]
    )
    respx_mock.post(f"{BASE}/qvs/vms/7/start").mock(return_value=httpx.Response(200, json=CHECK_OK))
    respx_mock.post(f"{BASE}/qvs/auth/logout").mock(return_value=httpx.Response(200, json=CHECK_OK))

    async with QVSClient(config) as client:
        assert await client.list_vms() == VMS  # expired: logged in again
        await client.start_vm("7")

    qvs_login.calls.assert_not_called()
    assert qts.call_count == 2 and check.call_count == 2


@pytest.mark.filterwarnings("error::DeprecationWarning")  # no per-request cookies= (httpx deprecation)
@respx.mock(assert_all_mocked=True)
async def test_write_calls_send_the_current_csrf_cookie(respx_mock: respx.MockRouter, config: QVSConfig) -> None:
    _mock_logins(respx_mock)
    # QVS rotates csrftoken: the write must carry the newest one.
    vms = respx_mock.get(f"{BASE}/qvs/vms").mock(
        return_value=httpx.Response(200, json=VMS, headers={"set-cookie": "csrftoken=CSRF-COOKIE-2; Path=/"})
    )
    start = respx_mock.post(f"{BASE}/qvs/vms/7/start").mock(return_value=httpx.Response(200, json=CHECK_OK))

    client = QVSClient(config)
    await client._login()
    await client.list_vms()
    await client.start_vm("7")

    read = vms.calls.last.request
    assert "x-csrftoken" not in read.headers
    assert "NAS_SID=sid123" in read.headers["cookie"] and "sessionid=SESSION-COOKIE-1" in read.headers["cookie"]
    write = start.calls.last.request
    assert write.headers["x-csrftoken"] == "CSRF-COOKIE-2"
    assert write.headers["referer"] == f"{BASE}/qvs/"
    assert "csrftoken=CSRF-COOKIE-2" in write.headers["cookie"]
    assert "NAS_SID=sid123" in write.headers["cookie"]


# ── Expired session: one new login, one retry ───────────────────


@respx.mock(assert_all_mocked=True)
async def test_expired_session_logs_in_again_and_retries(respx_mock: respx.MockRouter, config: QVSConfig) -> None:
    qts, check = _mock_logins(respx_mock)
    vms = respx_mock.get(f"{BASE}/qvs/vms").mock(
        side_effect=[httpx.Response(200, json=VMS), httpx.Response(200, json=EXPIRED), httpx.Response(200, json=VMS)]
    )
    respx_mock.post(f"{BASE}/qvs/auth/logout").mock(return_value=httpx.Response(200, json={"status": 0}))

    async with QVSClient(config) as client:
        assert await client.list_vms() == VMS
        assert await client.list_vms() == VMS  # expired, logged in again, retried

    assert qts.call_count == 2 and check.call_count == 2
    assert vms.call_count == 3


@respx.mock(assert_all_mocked=True)
async def test_http_401_also_logs_in_again(respx_mock: respx.MockRouter, config: QVSConfig) -> None:
    qts, check = _mock_logins(respx_mock)
    respx_mock.get(f"{BASE}/qvs/vms").mock(side_effect=[httpx.Response(401), httpx.Response(200, json=VMS)])

    client = QVSClient(config)
    await client.__aenter__()
    assert await client.list_vms() == VMS
    assert qts.call_count == 2 and check.call_count == 2


@respx.mock(assert_all_mocked=True)
async def test_still_expired_after_relogin_raises(respx_mock: respx.MockRouter, config: QVSConfig) -> None:
    qts, check = _mock_logins(respx_mock)
    vms = respx_mock.get(f"{BASE}/qvs/vms").mock(return_value=httpx.Response(200, json=EXPIRED))

    client = QVSClient(config)
    await client.__aenter__()
    with pytest.raises(QVSError) as exc:
        await client.list_vms()
    assert str(exc.value) == "QVS authentication failed after logging in again (status 5)"
    assert qts.call_count == 2 and check.call_count == 2  # one login at start, exactly one more: no loop
    assert vms.call_count == 2  # the request and exactly one retry


@respx.mock(assert_all_mocked=True)
async def test_failed_login_is_not_repeated_during_cooldown(
    respx_mock: respx.MockRouter, config: QVSConfig, clock: FakeClock, state_dir: Path
) -> None:
    qts = respx_mock.post(f"{BASE}/cgi-bin/authLogin.cgi").mock(
        side_effect=[httpx.Response(200, text=body) for body in (QTS_OK, QTS_BAD, QTS_OK)]
    )
    respx_mock.get(f"{BASE}/qvs/auth/check").mock(
        return_value=httpx.Response(200, json=CHECK_OK, headers=LOGIN_COOKIES)
    )
    respx_mock.get(f"{BASE}/qvs/vms").mock(
        side_effect=[httpx.Response(200, json=EXPIRED)] * 3 + [httpx.Response(200, json=VMS)]
    )

    client = QVSClient(config)
    await client.__aenter__()

    with pytest.raises(QVSError, match="invalid credentials"):
        await client.list_vms()  # session expired, new login refused by the NAS
    assert qts.call_count == 2
    assert _pause_file(state_dir).exists()

    with pytest.raises(QVSError, match=PAUSED):
        await client.list_vms()  # inside the cooldown: the NAS is not asked again
    assert qts.call_count == 2

    clock.now += qvs_client.LOGIN_RETRY_COOLDOWN_SECONDS + 1
    assert await client.list_vms() == VMS  # after the cooldown it tries once more
    assert qts.call_count == 3
    assert not _pause_file(state_dir).exists()  # a successful login clears the pause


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
    respx_mock: respx.MockRouter, config: QVSConfig, state_dir: Path
) -> None:
    qts = respx_mock.post(f"{BASE}/cgi-bin/authLogin.cgi").mock(
        side_effect=[
            httpx.ConnectTimeout(f"timed out: {BASE}/cgi-bin/authLogin.cgi?user=user&plain_pwd=secret"),
            httpx.Response(200, text=QTS_OK),
        ]
    )
    respx_mock.get(f"{BASE}/qvs/auth/check").mock(
        return_value=httpx.Response(200, json=CHECK_OK, headers=LOGIN_COOKIES)
    )

    client = QVSClient(config)
    with pytest.raises(QVSError) as exc:
        await client.__aenter__()
    assert str(exc.value) == "NAS unreachable or timed out"
    assert not _pause_file(state_dir).exists()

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
    router.post(f"{BASE}/cgi-bin/authLogin.cgi").mock(
        side_effect=httpx.ConnectTimeout(f"timed out: {BASE}/cgi-bin/authLogin.cgi?user=user&plain_pwd=secret")
    )


def _login_refused(router: respx.MockRouter) -> None:
    router.post(f"{BASE}/cgi-bin/authLogin.cgi").mock(return_value=httpx.Response(200, text=QTS_BAD))


def _login_needs_2sv(router: respx.MockRouter) -> None:
    router.post(f"{BASE}/cgi-bin/authLogin.cgi").mock(return_value=httpx.Response(200, text=QTS_2SV))


def _qvs_refuses_session(router: respx.MockRouter) -> None:
    _mock_logins(router, check_reply={"status": 1})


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
    ("list_vms", {}, _login_needs_2sv, LOGIN_NEEDS_2SV),
    ("list_vms", {}, _qvs_refuses_session, QVS_SESSION_REFUSED),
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


# ── Login pause, shared by every server process of this user ────


def _refused_http(code: int) -> httpx.Response:
    return httpx.Response(code, text="refused")


REFUSALS = [
    pytest.param(QTS_BAD, CHECK_OK, LOGIN_REFUSED, login_pause.REASON_REFUSED, id="authPassed-0"),
    pytest.param(QTS_2SV, CHECK_OK, LOGIN_NEEDS_2SV, login_pause.REASON_2SV, id="need_2sv"),
    pytest.param(
        QTS_OK.replace("<![CDATA[0]]></need_2sv>", "<![CDATA[1]]></need_2sv>"),
        CHECK_OK,
        LOGIN_NEEDS_2SV,
        login_pause.REASON_2SV,
        id="need_2sv-with-authPassed-1",
    ),
    pytest.param(QTS_OK, {"status": 1}, QVS_SESSION_REFUSED, login_pause.REASON_QVS_REFUSED, id="check-status-1"),
    pytest.param(QTS_OK, NEED_LOGIN, QVS_SESSION_REFUSED, login_pause.REASON_QVS_REFUSED, id="check-status-5"),
    pytest.param(
        QTS_OK, _refused_http(403), QVS_SESSION_REFUSED, login_pause.REASON_QVS_REFUSED, id="check-http-403"
    ),
    pytest.param(
        _refused_http(403), CHECK_OK, "QTS login failed with status 403", login_pause.REASON_HTTP, id="login-http-403"
    ),
]


@pytest.mark.parametrize(("qts_reply", "check_reply", "message", "reason"), REFUSALS)
@respx.mock(assert_all_mocked=True, assert_all_called=False)
async def test_refused_login_pauses_a_fresh_client_without_contacting_the_nas(
    respx_mock: respx.MockRouter,
    config: QVSConfig,
    state_dir: Path,
    qts_reply: str | httpx.Response,
    check_reply: dict[str, Any] | httpx.Response,
    message: str,
    reason: str,
) -> None:
    _mock_logins(respx_mock, qts_reply, check_reply)

    with pytest.raises(QVSError) as exc:
        await QVSClient(config).__aenter__()
    assert str(exc.value) == message
    requests = len(respx_mock.calls)

    # A new client with nothing in memory, as in the server process of another MCP session.
    fresh = QVSClient(config)
    assert fresh._login_blocked_until == 0.0
    with pytest.raises(QVSError, match=PAUSED) as exc:
        await fresh.__aenter__()
    assert len(respx_mock.calls) == requests  # no request at all
    assert fresh._client is None  # not even the HTTP client (or a TLS probe)

    record = json.loads(_pause_file(state_dir).read_text())
    assert set(record) == {"blocked_until", "reason"} and record["reason"] == reason


@respx.mock(assert_all_mocked=True)
async def test_pause_file_is_private_and_holds_no_secret(
    respx_mock: respx.MockRouter, config: QVSConfig, state_dir: Path
) -> None:
    _mock_logins(respx_mock, QTS_OK, {"status": 1})
    old_umask = os.umask(0)  # the modes must not depend on the umask
    try:
        with pytest.raises(QVSError):
            await QVSClient(config).__aenter__()
    finally:
        os.umask(old_umask)

    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700
    files = list(state_dir.iterdir())
    assert files == [_pause_file(state_dir)]  # one file, no temp file left behind
    path = files[0]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.name == hashlib.sha256(b"nas.example.test:443:user").hexdigest() + ".json"
    content = path.read_text()
    for secret in (PASSWORD, PASSWORD_B64, "sid123", "CSRF-COOKIE-1", "SESSION-COOKIE-1", "user"):
        assert secret not in content


async def test_pause_is_shared_with_another_process(
    respx_mock: respx.MockRouter, config: QVSConfig, state_dir: Path, tmp_path: Path
) -> None:
    _mock_logins(respx_mock, QTS_BAD)
    with pytest.raises(QVSError, match="invalid credentials"):
        await QVSClient(config).__aenter__()

    # A real second process imports the package and tries to log in; any request it made would
    # fail its own respx mock.
    child = textwrap.dedent(
        """
        import asyncio, json, respx
        from mcp_server_qnap_qvs.config import QVSConfig
        from mcp_server_qnap_qvs.qvs_client import QVSClient, QVSError

        async def main():
            with respx.mock(assert_all_mocked=True) as nas:
                try:
                    await QVSClient(QVSConfig()).__aenter__()
                    outcome = "logged in"
                except QVSError as e:
                    outcome = str(e)
                print(json.dumps({"outcome": outcome, "requests": len(nas.calls)}))

        asyncio.run(main())
        """
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", child],
        env=dict(os.environ),  # QNAP_* and QNAP_STATE_DIR from the fixtures
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report["requests"] == 0
    assert report["outcome"].startswith("Not logging in again for ")
    assert "QTS refused the user name or password" in report["outcome"]


@pytest.mark.parametrize("mode", [0o720, 0o702, 0o777])
@respx.mock(assert_all_mocked=True)
async def test_state_dir_writable_by_others_fails_closed(
    respx_mock: respx.MockRouter, config: QVSConfig, state_dir: Path, mode: int
) -> None:
    state_dir.mkdir(mode=0o700)
    state_dir.chmod(mode)

    with pytest.raises(QVSError) as exc:
        await QVSClient(config).__aenter__()
    assert str(exc.value) == LOGIN_STATE_UNSAFE
    assert len(respx_mock.calls) == 0


@pytest.mark.parametrize("mode", [0o620, 0o602, 0o666])
@respx.mock(assert_all_mocked=True)
async def test_pause_file_writable_by_others_fails_closed(
    respx_mock: respx.MockRouter, config: QVSConfig, state_dir: Path, mode: int
) -> None:
    state_dir.mkdir(mode=0o700)
    path = _pause_file(state_dir)
    path.write_text(json.dumps({"blocked_until": 1, "reason": "refused"}))  # long over: only the mode matters
    path.chmod(mode)

    with pytest.raises(QVSError) as exc:
        await QVSClient(config).__aenter__()
    assert str(exc.value) == LOGIN_STATE_UNSAFE
    assert len(respx_mock.calls) == 0


@respx.mock(assert_all_mocked=True)
async def test_pause_file_of_another_user_fails_closed(
    respx_mock: respx.MockRouter, config: QVSConfig, state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir.mkdir(mode=0o700)
    path = _pause_file(state_dir)
    path.write_text("{}")
    path.chmod(0o600)

    real_fstat = os.fstat

    def foreign_fstat(fd: int) -> os.stat_result:
        """The file looks like it belongs to someone else (chown needs root)."""
        fields = list(real_fstat(fd))
        fields[4] += 1  # st_uid
        return os.stat_result(fields)

    monkeypatch.setattr(login_pause.os, "fstat", foreign_fstat)
    with pytest.raises(QVSError) as exc:
        await QVSClient(config).__aenter__()
    assert str(exc.value) == LOGIN_STATE_UNSAFE
    assert len(respx_mock.calls) == 0


@respx.mock(assert_all_mocked=True)
async def test_state_dir_of_another_user_fails_closed(
    respx_mock: respx.MockRouter, config: QVSConfig, state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir.mkdir(mode=0o700)
    monkeypatch.setattr(login_pause, "_current_uid", lambda: os.getuid() + 1)

    with pytest.raises(QVSError) as exc:
        await QVSClient(config).__aenter__()
    assert str(exc.value) == LOGIN_STATE_UNSAFE
    assert len(respx_mock.calls) == 0


@respx.mock(assert_all_mocked=True)
async def test_pause_file_symlink_fails_closed(
    respx_mock: respx.MockRouter, config: QVSConfig, state_dir: Path, tmp_path: Path
) -> None:
    state_dir.mkdir(mode=0o700)
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text("{}")
    _pause_file(state_dir).symlink_to(elsewhere)

    with pytest.raises(QVSError) as exc:
        await QVSClient(config).__aenter__()
    assert str(exc.value) == LOGIN_STATE_UNSAFE
    assert len(respx_mock.calls) == 0


@pytest.mark.parametrize(
    "content",
    [
        "",
        "not json",
        "[1]",
        "{}",
        '{"blocked_until": "later", "reason": "refused"}',
        '{"blocked_until": true, "reason": "refused"}',
        '{"blocked_until": 1, "reason": "refused"}',  # long over
        '{"blocked_until": 99999999999, "reason": "refused"}',  # further out than any pause we write
        '{"blocked_until": 1' + "0" * 400 + "}",  # too large for a float
        '{"blocked_until": 1e999}',  # infinity
        "[" * 1000,  # deep enough for a RecursionError on Python 3.10
        "x" * 5000,
        b"\xff\xfe{}",  # not UTF-8
    ],
)
@respx.mock(assert_all_mocked=True)
async def test_corrupt_or_stale_pause_file_does_not_block(
    respx_mock: respx.MockRouter, config: QVSConfig, state_dir: Path, content: str | bytes
) -> None:
    qts, _ = _mock_logins(respx_mock)
    state_dir.mkdir(mode=0o700)
    path = _pause_file(state_dir)
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    path.chmod(0o600)

    await QVSClient(config)._login()
    assert qts.call_count == 1
    assert not path.exists()  # the successful login removed it


def _connect_timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectTimeout("timed out")


def _tls_failure(request: httpx.Request) -> httpx.Response:
    try:
        raise ssl.SSLCertVerificationError("certificate verify failed")
    except ssl.SSLError:
        raise httpx.ConnectError("certificate verify failed")


NOT_REFUSALS = [
    pytest.param(_connect_timeout, CHECK_OK, "NAS unreachable or timed out", id="network-error"),
    pytest.param(_tls_failure, CHECK_OK, "TLS connection to the NAS failed (certificate check)", id="tls-error"),
    pytest.param(httpx.Response(503), CHECK_OK, "QTS login failed with status 503", id="login-http-503"),
    pytest.param(
        "<QDocRoot><authPassed><![CDATA[1]]></authPassed></QDocRoot>",
        CHECK_OK,
        "QTS login failed: no session ID returned",
        id="no-sid",
    ),
    pytest.param(QTS_OK, httpx.Response(502), "QVS session check failed (HTTP 502)", id="check-http-502"),
    pytest.param(
        QTS_OK, httpx.Response(200, text="<html>"), "QVS session check failed: unexpected reply", id="check-html"
    ),
]


@pytest.mark.parametrize(("qts_reply", "check_reply", "message"), NOT_REFUSALS)
async def test_errors_that_are_not_refusals_start_no_pause(
    config: QVSConfig,
    state_dir: Path,
    qts_reply: Callable[[httpx.Request], httpx.Response] | str | httpx.Response,
    check_reply: dict[str, Any] | httpx.Response,
    message: str,
) -> None:
    # A plain mock transport: respx replaces the exception chain that names the TLS failure.
    logins = []

    def nas(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/cgi-bin/authLogin.cgi":
            logins.append(request)
            return qts_reply(request) if callable(qts_reply) else _reply(qts_reply)
        assert request.url.path == "/qvs/auth/check"
        return _reply(check_reply, LOGIN_COOKIES)

    client = QVSClient(config)
    client._client = httpx.AsyncClient(base_url=config.base_url, transport=httpx.MockTransport(nas))
    with pytest.raises(QVSError) as exc:
        await client._login()
    assert str(exc.value) == message
    assert not state_dir.exists() or not any(state_dir.iterdir())

    with pytest.raises(QVSError) as exc:
        await client._login()  # no pause in this process either: the NAS is asked again
    assert str(exc.value) == message
    assert len(logins) == 2


def test_state_dir_location() -> None:
    home = os.path.expanduser("~")
    default = os.path.join(home, ".local", "state", "mcp-server-qnap-qvs")
    assert login_pause.state_dir({}) == default
    assert login_pause.state_dir({"XDG_STATE_HOME": "/xdg/state"}) == "/xdg/state/mcp-server-qnap-qvs"
    assert login_pause.state_dir({"XDG_STATE_HOME": "relative/state"}) == default  # ignored, per the XDG spec
    assert login_pause.state_dir({"QNAP_STATE_DIR": "/srv/qnap", "XDG_STATE_HOME": "/xdg/state"}) == "/srv/qnap"
