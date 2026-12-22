"""Async HTTP client for the QNAP Virtualization Station (QVS) REST API.

The QVS API lives at /qvs on the QNAP NAS. Authentication is a two-step process:
1. QTS login via /cgi-bin/authLogin.cgi → returns NAS_SID session cookie
2. QVS login via /qvs/auth/login with NAS_SID → returns csrftoken + sessionid cookies

All subsequent QVS API calls require all three cookies plus an X-CSRFToken header.

Tested on: QuTS hero h5.x with Virtualization Station 4.1.x
API reference: https://github.com/tmeckel/qnap-qvs-sdk-for-go (auto-generated from QNAP OpenAPI specs)
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import ssl
import time
from typing import Any

import httpx

from . import tls
from .config import BAD_CA_FILE, QVSConfig

logger = logging.getLogger(__name__)

_QUERY = re.compile(r"\?[^\s\"'>]*")


class _RedactQueryFilter(logging.Filter):
    """Drop query strings from httpx/httpcore log records.

    Some NAS URLs carry the QTS session id (and, for older QTS logins, the password) in the
    query string. httpx logs every request URL at INFO, so this filter is installed when the
    module is imported, whatever logging set-up the embedding application uses.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if "?" in message:
            record.msg = _QUERY.sub("?[redacted]", message)
            record.args = ()
        return True


_REDACT_QUERY = _RedactQueryFilter()
# A logger's filters don't see records from its child loggers, so each name is listed.
_HTTP_LOGGERS = (
    "httpx",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
    "httpcore.socks",
)
for _name in _HTTP_LOGGERS:
    _lg = logging.getLogger(_name)
    if not any(isinstance(f, _RedactQueryFilter) for f in _lg.filters):
        _lg.addFilter(_REDACT_QUERY)


class QVSError(Exception):
    """Error from the QVS API."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


# QVS answers HTTP 200 with {"status": 5, "detail": "Authentication credentials were not
# provided."} once its session has expired (issue #1).
QVS_STATUS_NOT_AUTHENTICATED = 5

# After a failed login, don't try again for this long. QNAP blocks a source IP after a few
# failed logins, so a wrong password must not turn every tool call into another attempt.
LOGIN_RETRY_COOLDOWN_SECONDS = 900.0

_AUTH_PATHS = ("/qvs/auth/login", "/qvs/auth/logout")

# QNAP_TLS_FINGERPRINT: how long the certificate check may take before the first connection.
TLS_PROBE_TIMEOUT_SECONDS = 30.0

# Fixed error texts: no URL, no query string, no secret.
TLS_PROBE_FAILED = "Could not read the NAS TLS certificate to check it against QNAP_TLS_FINGERPRINT"
TLS_FINGERPRINT_MISMATCH = "The NAS TLS certificate does not match QNAP_TLS_FINGERPRINT; no request was sent"


def _network_error(e: httpx.RequestError) -> QVSError:
    """A QVSError with a fixed message for a request that got no HTTP response.

    httpx messages can hold the full URL, and some URLs carry the QTS session id or the
    password in their query string, so nothing from the httpx exception is passed on.
    """
    cause: BaseException | None = e
    for _ in range(5):  # the ssl error sits a few links down the exception chain
        if cause is None:
            break
        if isinstance(cause, ssl.SSLError):
            return QVSError("TLS connection to the NAS failed (certificate check)")
        cause = cause.__cause__ or cause.__context__
    if isinstance(e, (httpx.TimeoutException, httpx.NetworkError)):
        return QVSError("NAS unreachable or timed out")
    return QVSError("QVS request failed (network error)")


class QVSClient:
    """Async client for QNAP Virtualization Station REST API.

    Uses two-step auth: QTS session → QVS session with CSRF token. When the QVS session
    expires, the next request logs in again once and is retried.
    """

    def __init__(self, config: QVSConfig) -> None:
        self._config = config
        self._client: httpx.AsyncClient | None = None
        self._csrf_token: str | None = None
        self._cookies: dict[str, str] = {}
        self._login_lock = asyncio.Lock()
        self._http_lock = asyncio.Lock()
        self._session_generation = 0
        self._login_blocked_until = 0.0
        self._last_login_error: str | None = None

    async def __aenter__(self) -> QVSClient:
        await self._http()
        await self._login()
        return self

    async def __aexit__(self, exc_type: type | None, exc_val: Exception | None, exc_tb: Any) -> None:
        if self._client:
            try:
                await self._logout()
            except Exception:
                logger.debug("Logout failed during cleanup", exc_info=True)
            await self._client.aclose()
            self._client = None

    async def _http(self) -> httpx.AsyncClient:
        """Return the HTTP client, creating it first if needed (at start, or after it was closed).

        The NAS certificate check is settled before the client exists, and the client verifies
        every handshake, so no request ever goes to an unverified peer.
        """
        async with self._http_lock:
            if self._client is None:
                verify = await self._tls_verify()
                self._client = httpx.AsyncClient(base_url=self._config.base_url, verify=verify, timeout=30.0)
            return self._client

    async def _tls_verify(self) -> ssl.SSLContext | bool:
        """What httpx checks the NAS certificate against. Verification is never off."""
        settings = self._config.tls
        if settings.ca_file:
            try:
                return tls.ca_file_context(settings.ca_file)
            except (OSError, ValueError) as e:
                raise QVSError(BAD_CA_FILE) from e
        if settings.fingerprint is None:
            return True  # certifi/system trust store, hostname checked

        # Read the certificate in a handshake that sends no data, compare, and on a match trust
        # exactly that certificate. A different certificate later on fails the TLS handshake.
        try:
            der = await asyncio.to_thread(
                tls.read_peer_certificate, self._config.host, self._config.port, TLS_PROBE_TIMEOUT_SECONDS
            )
        except (OSError, ValueError) as e:
            raise QVSError(TLS_PROBE_FAILED) from e
        if not tls.matches_fingerprint(der, settings.fingerprint):
            raise QVSError(TLS_FINGERPRINT_MISMATCH)
        return tls.pinned_context(der)

    async def _login(self) -> None:
        """Log in, unless a recent login failed (then raise without contacting the NAS)."""
        remaining = self._login_blocked_until - time.monotonic()
        if remaining > 0:
            raise QVSError(
                f"Not logging in again for {int(remaining)}s after a failed login "
                f"({self._last_login_error}); fix the credentials or wait, to avoid a QNAP IP block"
            )
        try:
            await self._do_login()
        except QVSError as e:
            self._login_blocked_until = time.monotonic() + LOGIN_RETRY_COOLDOWN_SECONDS
            self._last_login_error = str(e)
            raise
        except httpx.RequestError as e:
            # No answer from the NAS: no cooldown (as before), and none of the httpx text,
            # which can hold the QTS login URL with the password in its query string.
            logger.debug("QVS login request failed: %s", type(e).__name__)
            raise _network_error(e) from None
        self._login_blocked_until = 0.0
        self._last_login_error = None
        self._session_generation += 1

    async def _relogin(self, seen_generation: int) -> None:
        """Replace an expired session. Concurrent callers share one new login."""
        async with self._login_lock:
            if self._session_generation != seen_generation:
                return  # another request already logged in again
            logger.info("QVS session expired; logging in again")
            self._cookies = {}
            self._csrf_token = None
            await self._login()

    async def _do_login(self) -> None:
        """Two-step authentication: QTS login then QVS login."""
        assert self._client is not None

        # Step 1: QTS system login to get NAS_SID
        qts_response = await self._client.get(
            "/cgi-bin/authLogin.cgi",
            params={"user": self._config.username, "plain_pwd": self._config.password},
        )
        if qts_response.status_code != 200:
            raise QVSError(
                f"QTS login failed with status {qts_response.status_code}",
                qts_response.status_code,
            )

        sid_match = re.search(r"<authSid><!\[CDATA\[(.+?)\]\]></authSid>", qts_response.text)
        auth_match = re.search(r"<authPassed><!\[CDATA\[(\d+)\]\]></authPassed>", qts_response.text)

        if not auth_match or auth_match.group(1) != "1":
            raise QVSError("QTS login failed: invalid credentials")
        if not sid_match:
            raise QVSError("QTS login failed: no session ID returned")

        nas_sid = sid_match.group(1)
        self._cookies["NAS_SID"] = nas_sid
        logger.info("QTS login successful, SID obtained")

        # Step 2: QVS login with NAS_SID to get CSRF token + session
        password_b64 = base64.b64encode(self._config.password.encode()).decode()
        qvs_response = await self._client.post(
            "/qvs/auth/login",
            data={"username": self._config.username, "password": password_b64},
            cookies=self._cookies,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )

        if qvs_response.status_code != 200:
            raise QVSError(
                f"QVS login failed with status {qvs_response.status_code}",
                qvs_response.status_code,
            )

        # Collect QVS cookies (csrftoken, sessionid)
        for name, value in qvs_response.cookies.items():
            self._cookies[name] = value

        csrf = self._cookies.get("csrftoken")
        if not csrf:
            raise QVSError("QVS login completed but no CSRF token received")

        self._csrf_token = csrf
        logger.info("QVS login successful for user %s", self._config.username)

    async def _logout(self) -> None:
        """End the QVS session."""
        await self._request("POST", "/qvs/auth/logout")

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        """Make an authenticated request to the QVS API.

        If QVS says the session is gone (status 5 in the body, or HTTP 401/403), log in
        again once and repeat the request; if that fails too, raise QVSError.
        """
        generation = self._session_generation
        response, data = await self._send(method, path, kwargs)
        if not self._is_auth_failure(response, data) or path in _AUTH_PATHS:
            return self._result(method, path, response, data)

        await self._relogin(generation)
        response, data = await self._send(method, path, kwargs)
        if self._is_auth_failure(response, data):
            code = response.status_code
            detail = f"HTTP {code}" if code >= 400 else f"status {QVS_STATUS_NOT_AUTHENTICATED}"
            raise QVSError(f"QVS authentication failed after logging in again ({detail})", code)
        return self._result(method, path, response, data)

    async def _send(self, method: str, path: str, kwargs: dict[str, Any]) -> tuple[httpx.Response, Any]:
        client = await self._http()

        call_kwargs = dict(kwargs)
        headers = dict(call_kwargs.pop("headers", None) or {})
        if self._csrf_token:
            headers["X-CSRFToken"] = self._csrf_token
            headers["Referer"] = f"{self._config.base_url}/qvs/"

        try:
            response = await client.request(
                method, path, headers=headers, cookies=self._cookies, **call_kwargs
            )
        except httpx.RequestError as e:
            logger.debug("QVS %s %s failed: %s", method, path.partition("?")[0], type(e).__name__)
            raise _network_error(e) from None

        data: Any = None
        if response.status_code < 400 and response.content:
            try:
                data = response.json()
            except ValueError:
                data = None
        return response, data

    @staticmethod
    def _is_auth_failure(response: httpx.Response, data: Any) -> bool:
        if response.status_code in (401, 403):
            return True
        return isinstance(data, dict) and data.get("status") == QVS_STATUS_NOT_AUTHENTICATED

    @staticmethod
    def _result(method: str, path: str, response: httpx.Response, data: Any) -> Any:
        if response.status_code >= 400:
            # The body is left out on purpose, here and in the log: error pages can echo
            # cookies, tokens or request details.
            logger.debug("QVS %s %s -> HTTP %d", method, path.partition("?")[0], response.status_code)
            raise QVSError(f"QVS request failed (HTTP {response.status_code})", response.status_code)
        if not response.content:
            return {"status": 0}
        if data is None:
            return response.json()  # raises on a non-JSON body, as before
        return data

    # ── Host Info (QTS API) ─────────────────────────────────────────

    async def get_host_resources(self) -> dict[str, Any]:
        """Get host CPU and memory info from QTS sysinfo API."""
        client = await self._http()
        try:
            response = await client.get(
                "/cgi-bin/management/manaRequest.cgi",
                params={"sid": self._cookies.get("NAS_SID", ""), "subfunc": "sysinfo"},
            )
        except httpx.RequestError as e:
            # The URL carries the QTS session id: keep it out of the error and the log.
            logger.debug("QTS sysinfo request failed: %s", type(e).__name__)
            raise _network_error(e) from None
        if response.status_code != 200:
            return {}

        text = response.text
        result: dict[str, Any] = {}

        patterns = {
            "cpu_model": r"<cpu_model><!\[CDATA\[(.+?)\]\]></cpu_model>",
            "cpu_usage_percent": r"<cpu_usage><!\[CDATA\[(.+?)\]\]></cpu_usage>",
            "total_memory_mb": r"<total_memory><!\[CDATA\[(.+?)\]\]></total_memory>",
            "free_memory_mb": r"<free_memory><!\[CDATA\[(.+?)\]\]></free_memory>",
        }
        for key, pattern in patterns.items():
            match = re.search(pattern, text)
            if match:
                val = match.group(1)
                if key in ("total_memory_mb", "free_memory_mb"):
                    result[key] = round(float(val))
                elif key == "cpu_usage_percent":
                    result[key] = float(val.replace(" %", "").strip())
                else:
                    result[key] = val

        # Extract CPU core count from model string (e.g. "Quad-core" -> 4)
        cpu_model = result.get("cpu_model", "")
        core_words = {"Dual": 2, "Quad": 4, "Hexa": 6, "Octa": 8}
        for word, count in core_words.items():
            if word in cpu_model:
                result["cpu_cores"] = count
                result["cpu_threads"] = count * 2  # SMT
                break

        return result

    # ── VM Operations ─────────────────────────────────────────────

    async def list_vms(self) -> dict[str, Any]:
        """List all virtual machines."""
        return await self._request("GET", "/qvs/vms")

    async def create_vm(self, **fields: Any) -> dict[str, Any]:
        """Create a new VM."""
        return await self._request("POST", "/qvs/vms", json=fields)

    async def get_vm(self, vm_id: str) -> dict[str, Any]:
        """Get details of a specific VM."""
        return await self._request("GET", f"/qvs/vms/{vm_id}")

    async def get_vm_states(self) -> dict[str, Any]:
        """Get lightweight state info for all VMs."""
        return await self._request("GET", "/qvs/vms/states")

    async def start_vm(self, vm_id: str) -> dict[str, Any]:
        """Start a VM."""
        return await self._request("POST", f"/qvs/vms/{vm_id}/start")

    async def shutdown_vm(self, vm_id: str) -> dict[str, Any]:
        """Graceful shutdown of a VM."""
        return await self._request("POST", f"/qvs/vms/{vm_id}/shutdown")

    async def force_shutdown_vm(self, vm_id: str) -> dict[str, Any]:
        """Force shutdown a VM immediately."""
        return await self._request("POST", f"/qvs/vms/{vm_id}/forceshutdown")

    async def reset_vm(self, vm_id: str) -> dict[str, Any]:
        """Reset/restart a VM."""
        return await self._request("POST", f"/qvs/vms/{vm_id}/reset")

    async def suspend_vm(self, vm_id: str) -> dict[str, Any]:
        """Suspend a VM."""
        return await self._request("POST", f"/qvs/vms/{vm_id}/suspend")

    async def resume_vm(self, vm_id: str) -> dict[str, Any]:
        """Resume a suspended VM."""
        return await self._request("POST", f"/qvs/vms/{vm_id}/resume")

    async def get_vm_ips(self, vm_id: str) -> dict[str, Any]:
        """Get IP addresses assigned to a VM."""
        return await self._request("GET", f"/qvs/vms/{vm_id}/ips")

    # ── Disk Operations ───────────────────────────────────────────

    async def list_vm_disks(self, vm_id: str) -> dict[str, Any]:
        """List disks attached to a VM."""
        return await self._request("GET", f"/qvs/vms/{vm_id}/disks")

    # ── VM Hardware Info ──────────────────────────────────────────

    async def get_vm_adapters(self, vm_id: str) -> dict[str, Any]:
        """Get network adapters (interfaces) for a VM."""
        return await self._request("GET", f"/qvs/vms/{vm_id}/adapters")

    async def get_vm_graphics(self, vm_id: str) -> dict[str, Any]:
        """Get graphics/VNC console info for a VM."""
        return await self._request("GET", f"/qvs/vms/{vm_id}/graphics")

    async def get_vm_cdroms(self, vm_id: str) -> dict[str, Any]:
        """Get CD-ROM drives for a VM."""
        return await self._request("GET", f"/qvs/vms/{vm_id}/cdroms")

    async def get_vm_usbs(self, vm_id: str) -> dict[str, Any]:
        """Get USB passthrough devices for a VM."""
        return await self._request("GET", f"/qvs/vms/{vm_id}/usbs")

    # ── Images / ISOs ─────────────────────────────────────────────

    async def list_images(self) -> dict[str, Any]:
        """List available ISO images on the NAS."""
        return await self._request("GET", "/qvs/images")

    async def check_iso(self, iso_path: str) -> dict[str, Any]:
        """Check for available ISOs at a shared folder path."""
        return await self._request(
            "POST", "/qvs/vms/check_iso", json={"isoPath": iso_path}
        )

    # ── VM Import ─────────────────────────────────────────────────

    async def import_check(self, path: str) -> dict[str, Any]:
        """Check an import source (OVA/OVF/VMDK)."""
        return await self._request(
            "POST", "/qvs/vms/import_check", json={"path": path}
        )

    async def import_config(self, path: str) -> dict[str, Any]:
        """Get import configuration for a VM file."""
        return await self._request(
            "POST", "/qvs/vms/import_config", json={"path": path}
        )

    async def import_vm(self, **fields: Any) -> dict[str, Any]:
        """Import a VM from an OVA/OVF file."""
        return await self._request("POST", "/qvs/vms/import_vm", json=fields)

    # ── Logs ──────────────────────────────────────────────────────

    async def get_logs(self, limit: int = 50, page: int = 1) -> dict[str, Any]:
        """Get QVS event/audit logs."""
        return await self._request("GET", "/qvs/logs", params={"limit": limit, "page": page})

    # ── VM CRUD ────────────────────────────────────────────────────

    async def update_vm(self, vm_id: str, **fields: Any) -> dict[str, Any]:
        """Update VM settings (PATCH). VM should be stopped for most changes."""
        return await self._request("PATCH", f"/qvs/vms/{vm_id}", json=fields)

    async def delete_vm(self, vm_id: str) -> dict[str, Any]:
        """Delete/destroy a VM permanently."""
        return await self._request("DELETE", f"/qvs/vms/{vm_id}")

    async def clone_vm(self, vm_id: str, name: str) -> dict[str, Any]:
        """Clone a VM."""
        return await self._request("POST", f"/qvs/vms/{vm_id}/clone", json={"name": name})

    async def export_vm(self, vm_id: str, path: str) -> dict[str, Any]:
        """Export a VM to a path on the NAS."""
        return await self._request("POST", f"/qvs/vms/{vm_id}/export", json={"path": path})

    # ── Disk CRUD ─────────────────────────────────────────────────

    async def update_disk(self, vm_id: str, disk_id: str, **fields: Any) -> dict[str, Any]:
        """Update a disk (e.g. resize). VM should be stopped."""
        return await self._request("PATCH", f"/qvs/vms/{vm_id}/disks/{disk_id}", json=fields)

    async def delete_disk(self, vm_id: str, disk_id: str) -> dict[str, Any]:
        """Delete/detach a disk from a VM."""
        return await self._request("DELETE", f"/qvs/vms/{vm_id}/disks/{disk_id}")

    # ── Network Adapter CRUD ──────────────────────────────────────

    async def add_adapter(self, vm_id: str, **fields: Any) -> dict[str, Any]:
        """Add a network adapter to a VM."""
        return await self._request("POST", f"/qvs/vms/{vm_id}/adapters", json=fields)

    async def update_adapter(self, vm_id: str, adapter_id: str, **fields: Any) -> dict[str, Any]:
        """Update a network adapter on a VM."""
        return await self._request("PATCH", f"/qvs/vms/{vm_id}/adapters/{adapter_id}", json=fields)

    async def delete_adapter(self, vm_id: str, adapter_id: str) -> dict[str, Any]:
        """Remove a network adapter from a VM."""
        return await self._request("DELETE", f"/qvs/vms/{vm_id}/adapters/{adapter_id}")

    # ── CDROM Operations ──────────────────────────────────────────

    async def update_cdrom(self, vm_id: str, cdrom_id: str, **fields: Any) -> dict[str, Any]:
        """Update a CD-ROM (mount/unmount ISO)."""
        return await self._request("PATCH", f"/qvs/vms/{vm_id}/cdroms/{cdrom_id}", json=fields)

    # ── Shutdown Progress ─────────────────────────────────────────

    async def get_stopping_progress(self) -> dict[str, Any]:
        """Get shutdown progress for all VMs."""
        return await self._request("GET", "/qvs/vms/stopping_progress")

    # ── Snapshot Operations ───────────────────────────────────────

    async def list_snapshots(self, vm_id: str) -> dict[str, Any]:
        """List snapshots for a VM."""
        return await self._request("GET", f"/qvs/vms/{vm_id}/snapshots")

    async def create_snapshot(self, vm_id: str, name: str | None = None) -> dict[str, Any]:
        """Create a snapshot of a VM."""
        data: dict[str, Any] = {}
        if name:
            data["name"] = name
        return await self._request("POST", f"/qvs/vms/{vm_id}/snapshots", json=data)

    async def get_snapshot(self, vm_id: str, snapshot_id: str) -> dict[str, Any]:
        """Get details of a specific snapshot."""
        return await self._request("GET", f"/qvs/vms/{vm_id}/snapshots/{snapshot_id}")

    async def revert_snapshot(self, vm_id: str, snapshot_id: str) -> dict[str, Any]:
        """Revert a VM to a snapshot."""
        return await self._request("POST", f"/qvs/vms/{vm_id}/snapshots/{snapshot_id}/revert")

    async def delete_snapshot(self, vm_id: str, snapshot_id: str) -> dict[str, Any]:
        """Delete a snapshot."""
        return await self._request("DELETE", f"/qvs/vms/{vm_id}/snapshots/{snapshot_id}")
