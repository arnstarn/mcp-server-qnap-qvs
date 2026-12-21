"""QVSClient session handling against a mocked NAS (no network)."""

from __future__ import annotations

import httpx
import pytest
import respx

from mcp_server_qnap_qvs import qvs_client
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


def _mock_logins(router: respx.MockRouter, qts_body: str = QTS_OK) -> tuple[respx.Route, respx.Route]:
    qts = router.get(f"{BASE}/cgi-bin/authLogin.cgi").mock(return_value=httpx.Response(200, text=qts_body))
    qvs = router.post(f"{BASE}/qvs/auth/login").mock(
        return_value=httpx.Response(200, json={"status": 0}, headers={"set-cookie": "csrftoken=tok; Path=/"})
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
