"""Async HTTP client for the QNAP Virtualization Station (QVS) REST API.

The QVS API lives at /qvs on the QNAP NAS. Logging in takes two requests:
1. QTS login: POST /cgi-bin/authLogin.cgi with the user name and the base64 password in the form
   body (never in the URL). QTS answers with an XML document that holds the session id (authSid),
   which becomes the NAS_SID cookie.
2. QVS session check: GET /qvs/auth/check. QVS signs QTS administrators in from NAS_SID on its
   own and sets its sessionid and csrftoken cookies; status 0 means the session is valid.

The login does not ask QTS to remember it (no ``remme``), and a ``qtoken`` in the reply is never
read, kept or logged. The cookies live in the HTTP client's cookie jar. Write calls also send the
csrftoken cookie as X-CSRFToken, with a Referer on the QVS app. QVS's own /qvs/auth/login is never
used: it accepts only the literal "admin" account, and every other attempt counts as a failed login
on the NAS.

POST /qvs/auth/logout ends the QVS session and, on QVS 4.2, the QTS session it came from. It is
sent, best-effort, when the client closes and before it logs in again, so no old session is left
behind on the NAS. The session ids go only in cookies, never in its URL.

A refused login starts a pause (LOGIN_RETRY_COOLDOWN_SECONDS) that every server process of this
user on this machine honours, through a file kept by ``login_pause``. A cross-process lock beside
that file makes processes that start together log in one at a time.

Tested on: QuTS hero h5.x with Virtualization Station 4.1.x
API reference: https://github.com/tmeckel/qnap-qvs-sdk-for-go (auto-generated from QNAP OpenAPI specs)
"""

from __future__ import annotations

import asyncio
import base64
import logging
import math
import re
import ssl
import time
from string import Formatter
from typing import Any
from urllib.parse import quote

import httpx

from . import login_pause, tls, validate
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


class _LoginRefused(QVSError):
    """The NAS refused the login itself (not a network or TLS failure): this starts the pause."""

    def __init__(self, message: str, reason: str, status_code: int | None = None) -> None:
        super().__init__(message, status_code)
        self.reason = reason


# QVS answers HTTP 200 with {"status": 5, "detail": "need login"} once its session has expired
# (issue #1), and to a request that carries no valid session.
QVS_STATUS_NOT_AUTHENTICATED = 5

# After a refused login, don't try again for this long, in this process or any other of this user
# (see login_pause). QNAP blocks a source IP after a few failed logins, so a wrong password must not
# turn every tool call, or every new MCP session, into another attempt.
LOGIN_RETRY_COOLDOWN_SECONDS = 900.0

_LOGOUT_PATH = "/qvs/auth/logout"
_AUTH_PATHS = ("/qvs/auth/check", _LOGOUT_PATH)  # never answered with a new login and a retry
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# QNAP_TLS_FINGERPRINT: how long the certificate check may take before the first connection.
TLS_PROBE_TIMEOUT_SECONDS = 30.0

# How long a login waits for another process of this user that is logging in to the same NAS account.
LOGIN_LOCK_TIMEOUT_SECONDS = 30.0

# Fixed error texts: no URL, no query string, no body, no cookie, no secret.
TLS_PROBE_FAILED = "Could not read the NAS TLS certificate to check it against QNAP_TLS_FINGERPRINT"
TLS_FINGERPRINT_MISMATCH = "The NAS TLS certificate does not match QNAP_TLS_FINGERPRINT; no request was sent"
LOGIN_REFUSED = "QTS login failed: invalid credentials"
LOGIN_NEEDS_2SV = (
    "QTS login failed: the account needs 2-step verification; "
    "use an account in the administrators group without 2-step verification"
)
LOGIN_NO_SID = "QTS login failed: no session ID returned"
QVS_SESSION_REFUSED = (
    "QVS did not accept the QTS session; "
    "the account must be in the QTS administrators group"
)
QVS_CHECK_UNEXPECTED = "QVS session check failed: unexpected reply"
QVS_NO_CSRF = "QVS session check passed but no CSRF token was received"
LOGIN_STATE_UNSAFE = (
    "Not logging in: the login pause directory or file (see QNAP_STATE_DIR in the README) is owned "
    "by another user, writable by group or others, or unreadable; make it this user's own, with "
    "mode 0700 for the directory and 0600 for the file"
)
LOGIN_LOCK_BUSY = "another process is logging in to this NAS; try again shortly"

# What the pause message says about the refusal that started it, by the reason code in the file.
_PAUSE_REASONS = {
    login_pause.REASON_REFUSED: "QTS refused the user name or password",
    login_pause.REASON_2SV: "the account needs 2-step verification",
    login_pause.REASON_QVS_REFUSED: "QVS did not accept the QTS session",
    login_pause.REASON_HTTP: "QTS answered the login with an HTTP 4xx error",
}

# A QTS session id goes into a cookie: RFC 6265 cookie-octets only.
_SID_CHARS = re.compile(r"[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]{1,256}")


def _network_error(e: httpx.RequestError) -> QVSError:
    """A QVSError with a fixed message for a request that got no HTTP response.

    httpx messages can hold the full URL, and some URLs carry the QTS session id in their query
    string, so nothing from the httpx exception is passed on.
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


def _xml_value(text: str, tag: str) -> str | None:
    """The text of <tag>, with or without a CDATA wrapper, or None if the tag is missing."""
    name = re.escape(tag)
    match = re.search(rf"<{name}>\s*(?:<!\[CDATA\[(.*?)\]\]>|([^<]*?))\s*</{name}>", text, re.S)
    if not match:
        return None
    value = match.group(1) if match.group(1) is not None else match.group(2)
    return value.strip()


def _paused_message(remaining: float, reason: str | None) -> str:
    why = _PAUSE_REASONS.get(reason or "", "reason not recorded")
    return (
        f"Not logging in again for {max(1, math.ceil(remaining))}s after a refused login ({why}); "
        "fix the account or wait, to avoid a QNAP IP block"
    )


def _api_path(template: str, **ids: str | int) -> str:
    """Build a QVS API path from a fixed template and its id segments.

    Every ``{name}`` in the template is filled from the keyword argument of that name. Each
    one is checked here again, whatever the caller checked before: it must be a numeric id
    (1 to 12 ASCII digits with no leading zero, or an int >= 1), and it is percent-encoded
    with nothing kept safe, so a segment can never add a path part, a query or a fragment. A bad id raises
    QVSError with a fixed message before any request. Query parameters go through httpx
    ``params=``, never into this path.
    """
    fields = {field for _, field, _, _ in Formatter().parse(template) if field is not None}
    if not template.startswith("/qvs/") or fields != set(ids):
        raise ValueError("QVS API path template and segments do not match")  # a bug in this module
    segments: dict[str, str] = {}
    for field, value in ids.items():
        try:
            segments[field] = quote(validate.object_id(value, field), safe="")
        except validate.InvalidArgument as e:
            raise QVSError(str(e)) from None
    return template.format(**segments)


class QVSClient:
    """Async client for QNAP Virtualization Station REST API.

    Logs in to QTS, then lets QVS take over the QTS session. When the QVS session expires, the
    next request logs in again once and is retried once.
    """

    def __init__(self, config: QVSConfig) -> None:
        self._config = config
        self._client: httpx.AsyncClient | None = None
        self._login_lock = asyncio.Lock()
        self._http_lock = asyncio.Lock()
        self._session_generation = 0
        # In-process pause: a fast path, kept equal to the shared pause file.
        self._login_blocked_until = 0.0  # time.monotonic()
        self._pause_reason: str | None = None
        self._pause_file = login_pause.PauseFile(
            login_pause.state_dir(), config.host, config.port, config.username
        )

    async def __aenter__(self) -> QVSClient:
        await self._login()  # creates the HTTP client, unless a login pause stops it first
        return self

    async def __aexit__(self, exc_type: type | None, exc_val: Exception | None, exc_tb: Any) -> None:
        await self.close()

    async def close(self) -> None:
        """End the session on the NAS (best-effort), then close the HTTP client, whatever happens."""
        client = self._client
        if client is None:
            return
        try:
            if self._has_session():
                await self._logout()
        finally:
            self._client = None
            await client.aclose()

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

    def _cookie(self, name: str) -> str | None:
        """The current value of a cookie in the client's jar (the last one, if there are several)."""
        value = None
        if self._client is not None:
            for cookie in self._client.cookies.jar:
                if cookie.name == name:
                    value = cookie.value
        return value

    def _has_session(self) -> bool:
        """True if the cookie jar holds a QTS or QVS session that a logout should end."""
        return bool(self._cookie("NAS_SID") or self._cookie("sessionid"))

    async def _login(self) -> None:
        """Log in, unless a login pause is in force (then raise without contacting the NAS).

        From reading the pause file to writing or clearing it, this holds the cross-process login
        lock, so processes that start together don't each make a failed login before any of them
        has recorded the pause.
        """
        remaining = self._login_blocked_until - time.monotonic()
        if remaining > 0:
            raise QVSError(_paused_message(remaining, self._pause_reason))
        self._raise_if_paused()  # a pause on record: fail now, without waiting for the lock

        lock = await self._take_login_lock()
        try:
            self._raise_if_paused()  # again: the process that held the lock may just have been refused
            try:
                await self._do_login()
            except _LoginRefused as e:
                self._start_pause(e.reason)
                raise
            except httpx.RequestError as e:
                # No answer from the NAS (network or TLS): no pause, and none of the httpx text.
                logger.debug("QVS login request failed: %s", type(e).__name__)
                raise _network_error(e) from None
            self._login_blocked_until = 0.0
            self._pause_reason = None
            self._pause_file.clear()
            self._session_generation += 1
        finally:
            if lock is not None:
                lock.close()

    def _raise_if_paused(self) -> None:
        """Raise QVSError if the pause file holds a pause (adopting it here), or can't be trusted."""
        try:
            pause = self._pause_file.read(time.time(), LOGIN_RETRY_COOLDOWN_SECONDS)
        except login_pause.UnsafeStateError as e:
            logger.warning(
                "Login pause state in %s is not safe to use (%s); not logging in", self._pause_file.directory, e
            )
            raise QVSError(LOGIN_STATE_UNSAFE) from None
        if pause is not None:
            # Another process (or an earlier run) was refused: adopt its pause in this process too.
            remaining = pause.until - time.time()
            self._login_blocked_until = time.monotonic() + remaining
            self._pause_reason = pause.reason
            raise QVSError(_paused_message(remaining, pause.reason))

    async def _take_login_lock(self) -> login_pause.LoginLock | None:
        """Take the cross-process login lock for this NAS account, waiting up to LOGIN_LOCK_TIMEOUT_SECONDS.

        Returns the held lock, or None where logins go ahead without one (no fcntl, a state
        directory that can't be created, a file system that can't lock). The wait polls in a worker
        thread, so the event loop never blocks.
        """
        try:
            lock = self._pause_file.open_lock()
        except login_pause.UnsafeStateError as e:
            logger.warning(
                "Login lock in %s is not safe to use (%s); not logging in", self._pause_file.directory, e
            )
            raise QVSError(LOGIN_STATE_UNSAFE) from None
        if lock is None:
            return None

        waiting = asyncio.ensure_future(asyncio.to_thread(lock.wait, LOGIN_LOCK_TIMEOUT_SECONDS))
        try:
            acquired = await asyncio.shield(waiting)
        except OSError as e:  # raised by the worker thread, which has finished
            lock.close()
            logger.warning(
                "Could not lock the login lock file in %s (%s); logging in without it",
                self._pause_file.directory, type(e).__name__,
            )
            return None
        except BaseException:
            # Cancelled (or worse) while the worker thread may still be polling with the file: stop
            # it, and close the file (releasing the lock if it got it after all) once it has finished.
            lock.cancel()
            waiting.add_done_callback(lambda _: lock.close())
            raise
        if not acquired:
            lock.close()
            raise QVSError(LOGIN_LOCK_BUSY)
        return lock

    def _start_pause(self, reason: str) -> None:
        """Pause logins here and, through the pause file, in every other process of this user."""
        self._login_blocked_until = time.monotonic() + LOGIN_RETRY_COOLDOWN_SECONDS
        self._pause_reason = reason
        logger.warning(
            "Login for user %s refused (%s); no new login for %ds",
            self._config.username, reason, LOGIN_RETRY_COOLDOWN_SECONDS,
        )
        try:
            self._pause_file.write(time.time() + LOGIN_RETRY_COOLDOWN_SECONDS, reason)
        except (OSError, login_pause.UnsafeStateError) as e:
            logger.warning(
                "Could not record the login pause in %s (%s); other server processes won't see it",
                self._pause_file.directory, type(e).__name__,
            )

    async def _relogin(self, seen_generation: int) -> None:
        """Replace an expired session. Concurrent callers share one new login.

        A session still in the cookie jar is logged out first (best-effort), so the QTS session
        behind it isn't left open on the NAS.
        """
        async with self._login_lock:
            if self._session_generation != seen_generation:
                return  # another request already logged in again
            logger.info("QVS session expired; logging in again")
            if self._has_session():
                await self._logout()
            await self._login()

    async def _do_login(self) -> None:
        """QTS login, then the QVS session check. Raises _LoginRefused when the NAS says no."""
        client = await self._http()
        client.cookies.clear()  # no cookie of an old session goes with the new login

        password_b64 = base64.b64encode(self._config.password.encode("utf-8")).decode("ascii")
        # No "remme": QTS must not hand out a remember-me qtoken. Should it send one anyway, it is
        # never read from the reply below and a qtoken cookie is dropped, so it is neither kept nor logged.
        qts_response = await client.post(
            "/cgi-bin/authLogin.cgi",
            data={"user": self._config.username, "pwd": password_b64, "serviceKey": "1"},
        )
        code = qts_response.status_code
        if 400 <= code < 500:
            raise _LoginRefused(f"QTS login failed with status {code}", login_pause.REASON_HTTP, code)
        if code != 200:
            raise QVSError(f"QTS login failed with status {code}", code)

        text = qts_response.text
        need_2sv = _xml_value(text, "need_2sv")
        if need_2sv not in (None, "", "0"):
            raise _LoginRefused(LOGIN_NEEDS_2SV, login_pause.REASON_2SV)
        if _xml_value(text, "authPassed") != "1":
            raise _LoginRefused(LOGIN_REFUSED, login_pause.REASON_REFUSED)
        sid = _xml_value(text, "authSid")
        if not sid or not _SID_CHARS.fullmatch(sid):
            raise QVSError(LOGIN_NO_SID)
        client.cookies.delete("NAS_SID")  # in case QTS set one itself: exactly one NAS_SID is sent
        client.cookies.delete("qtoken")  # a remember-me token is never kept, even one QTS sets as a cookie
        client.cookies.set("NAS_SID", sid)
        logger.debug("QTS login accepted")

        # QVS signs QTS administrators in from NAS_SID and sets sessionid and csrftoken.
        check = await client.get("/qvs/auth/check")
        if check.status_code in (401, 403):
            raise _LoginRefused(QVS_SESSION_REFUSED, login_pause.REASON_QVS_REFUSED, check.status_code)
        if check.status_code != 200:
            raise QVSError(f"QVS session check failed (HTTP {check.status_code})", check.status_code)
        try:
            data = check.json()
        except ValueError:
            data = None
        if not isinstance(data, dict) or "status" not in data:
            raise QVSError(QVS_CHECK_UNEXPECTED)
        if data["status"] != 0:
            raise _LoginRefused(QVS_SESSION_REFUSED, login_pause.REASON_QVS_REFUSED)
        if not self._cookie("csrftoken"):
            raise QVSError(QVS_NO_CSRF)
        logger.info("QVS session ready for user %s", self._config.username)

    async def _logout(self) -> None:
        """End the QVS session and, on QVS 4.2, the QTS session it came from. Best-effort: never raises.

        Sent through _send, not _request, so no answer to it (status 5, HTTP 401/403) can start a
        new login and a retry. The session ids travel only as cookies from the jar, never in the
        URL. Afterwards the jar is cleared: the session is over, or can't be ended from here.
        """
        try:
            response, data = await self._send("POST", _LOGOUT_PATH, {})
        except Exception as e:
            logger.debug("QVS logout failed: %s", type(e).__name__)
        else:
            if response.status_code >= 400:
                logger.debug("QVS logout answered HTTP %d", response.status_code)
            elif isinstance(data, dict) and data.get("status") not in (None, 0):
                logger.debug("QVS logout was not confirmed (QVS status not 0)")
        finally:
            if self._client is not None:
                self._client.cookies.clear()

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        """Make an authenticated request to the QVS API.

        If QVS says the session is gone (status 5 in the body, or HTTP 401/403), log in
        again once and repeat the request once; if that fails too, raise QVSError.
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
        if method.upper() in _WRITE_METHODS:
            # Django's CSRF check: the current csrftoken cookie (QVS rotates it) and a same-origin Referer.
            csrf = self._cookie("csrftoken")
            if csrf:
                headers["X-CSRFToken"] = csrf
            headers["Referer"] = f"{self._config.base_url}/qvs/"

        try:
            response = await client.request(method, path, headers=headers, **call_kwargs)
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
                params={"sid": self._cookie("NAS_SID") or "", "subfunc": "sysinfo"},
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
        return await self._request("GET", _api_path("/qvs/vms"))

    async def create_vm(self, **fields: Any) -> dict[str, Any]:
        """Create a new VM."""
        return await self._request("POST", _api_path("/qvs/vms"), json=fields)

    async def get_vm(self, vm_id: str) -> dict[str, Any]:
        """Get details of a specific VM."""
        return await self._request("GET", _api_path("/qvs/vms/{vm_id}", vm_id=vm_id))

    async def get_vm_states(self) -> dict[str, Any]:
        """Get lightweight state info for all VMs."""
        return await self._request("GET", _api_path("/qvs/vms/states"))

    async def start_vm(self, vm_id: str) -> dict[str, Any]:
        """Start a VM."""
        return await self._request("POST", _api_path("/qvs/vms/{vm_id}/start", vm_id=vm_id))

    async def shutdown_vm(self, vm_id: str) -> dict[str, Any]:
        """Graceful shutdown of a VM."""
        return await self._request("POST", _api_path("/qvs/vms/{vm_id}/shutdown", vm_id=vm_id))

    async def force_shutdown_vm(self, vm_id: str) -> dict[str, Any]:
        """Force shutdown a VM immediately."""
        return await self._request("POST", _api_path("/qvs/vms/{vm_id}/forceshutdown", vm_id=vm_id))

    async def reset_vm(self, vm_id: str) -> dict[str, Any]:
        """Reset/restart a VM."""
        return await self._request("POST", _api_path("/qvs/vms/{vm_id}/reset", vm_id=vm_id))

    async def suspend_vm(self, vm_id: str) -> dict[str, Any]:
        """Suspend a VM."""
        return await self._request("POST", _api_path("/qvs/vms/{vm_id}/suspend", vm_id=vm_id))

    async def resume_vm(self, vm_id: str) -> dict[str, Any]:
        """Resume a suspended VM."""
        return await self._request("POST", _api_path("/qvs/vms/{vm_id}/resume", vm_id=vm_id))

    async def get_vm_ips(self, vm_id: str) -> dict[str, Any]:
        """Get IP addresses assigned to a VM."""
        return await self._request("GET", _api_path("/qvs/vms/{vm_id}/ips", vm_id=vm_id))

    # ── Disk Operations ───────────────────────────────────────────

    async def list_vm_disks(self, vm_id: str) -> dict[str, Any]:
        """List disks attached to a VM."""
        return await self._request("GET", _api_path("/qvs/vms/{vm_id}/disks", vm_id=vm_id))

    # ── VM Hardware Info ──────────────────────────────────────────

    async def get_vm_adapters(self, vm_id: str) -> dict[str, Any]:
        """Get network adapters (interfaces) for a VM."""
        return await self._request("GET", _api_path("/qvs/vms/{vm_id}/adapters", vm_id=vm_id))

    async def get_vm_graphics(self, vm_id: str) -> dict[str, Any]:
        """Get graphics/VNC console info for a VM."""
        return await self._request("GET", _api_path("/qvs/vms/{vm_id}/graphics", vm_id=vm_id))

    async def get_vm_cdroms(self, vm_id: str) -> dict[str, Any]:
        """Get CD-ROM drives for a VM."""
        return await self._request("GET", _api_path("/qvs/vms/{vm_id}/cdroms", vm_id=vm_id))

    async def get_vm_usbs(self, vm_id: str) -> dict[str, Any]:
        """Get USB passthrough devices for a VM."""
        return await self._request("GET", _api_path("/qvs/vms/{vm_id}/usbs", vm_id=vm_id))

    # ── Images / ISOs ─────────────────────────────────────────────

    async def list_images(self) -> dict[str, Any]:
        """List available ISO images on the NAS."""
        return await self._request("GET", _api_path("/qvs/images"))

    async def check_iso(self, iso_path: str) -> dict[str, Any]:
        """Check for available ISOs at a shared folder path."""
        return await self._request(
            "POST", _api_path("/qvs/vms/check_iso"), json={"isoPath": iso_path}
        )

    # ── VM Import ─────────────────────────────────────────────────

    async def import_check(self, path: str) -> dict[str, Any]:
        """Check an import source (OVA/OVF/VMDK)."""
        return await self._request(
            "POST", _api_path("/qvs/vms/import_check"), json={"path": path}
        )

    async def import_config(self, path: str) -> dict[str, Any]:
        """Get import configuration for a VM file."""
        return await self._request(
            "POST", _api_path("/qvs/vms/import_config"), json={"path": path}
        )

    async def import_vm(self, **fields: Any) -> dict[str, Any]:
        """Import a VM from an OVA/OVF file."""
        return await self._request("POST", _api_path("/qvs/vms/import_vm"), json=fields)

    # ── Logs ──────────────────────────────────────────────────────

    async def get_logs(self, limit: int = 50, page: int = 1) -> dict[str, Any]:
        """Get QVS event/audit logs."""
        return await self._request("GET", _api_path("/qvs/logs"), params={"limit": limit, "page": page})

    # ── VM CRUD ────────────────────────────────────────────────────

    async def update_vm(self, vm_id: str, **fields: Any) -> dict[str, Any]:
        """Update VM settings (PATCH). VM should be stopped for most changes."""
        return await self._request("PATCH", _api_path("/qvs/vms/{vm_id}", vm_id=vm_id), json=fields)

    async def delete_vm(self, vm_id: str) -> dict[str, Any]:
        """Delete/destroy a VM permanently."""
        return await self._request("DELETE", _api_path("/qvs/vms/{vm_id}", vm_id=vm_id))

    async def clone_vm(self, vm_id: str, name: str) -> dict[str, Any]:
        """Clone a VM."""
        return await self._request("POST", _api_path("/qvs/vms/{vm_id}/clone", vm_id=vm_id), json={"name": name})

    async def export_vm(self, vm_id: str, path: str) -> dict[str, Any]:
        """Export a VM to a path on the NAS."""
        return await self._request("POST", _api_path("/qvs/vms/{vm_id}/export", vm_id=vm_id), json={"path": path})

    # ── Disk CRUD ─────────────────────────────────────────────────

    async def update_disk(self, vm_id: str, disk_id: str, **fields: Any) -> dict[str, Any]:
        """Update a disk (e.g. resize). VM should be stopped."""
        path = _api_path("/qvs/vms/{vm_id}/disks/{disk_id}", vm_id=vm_id, disk_id=disk_id)
        return await self._request("PATCH", path, json=fields)

    async def delete_disk(self, vm_id: str, disk_id: str) -> dict[str, Any]:
        """Delete/detach a disk from a VM."""
        path = _api_path("/qvs/vms/{vm_id}/disks/{disk_id}", vm_id=vm_id, disk_id=disk_id)
        return await self._request("DELETE", path)

    # ── Network Adapter CRUD ──────────────────────────────────────

    async def add_adapter(self, vm_id: str, **fields: Any) -> dict[str, Any]:
        """Add a network adapter to a VM."""
        return await self._request("POST", _api_path("/qvs/vms/{vm_id}/adapters", vm_id=vm_id), json=fields)

    async def update_adapter(self, vm_id: str, adapter_id: str, **fields: Any) -> dict[str, Any]:
        """Update a network adapter on a VM."""
        path = _api_path("/qvs/vms/{vm_id}/adapters/{adapter_id}", vm_id=vm_id, adapter_id=adapter_id)
        return await self._request("PATCH", path, json=fields)

    async def delete_adapter(self, vm_id: str, adapter_id: str) -> dict[str, Any]:
        """Remove a network adapter from a VM."""
        path = _api_path("/qvs/vms/{vm_id}/adapters/{adapter_id}", vm_id=vm_id, adapter_id=adapter_id)
        return await self._request("DELETE", path)

    # ── CDROM Operations ──────────────────────────────────────────

    async def update_cdrom(self, vm_id: str, cdrom_id: str, **fields: Any) -> dict[str, Any]:
        """Update a CD-ROM (mount/unmount ISO)."""
        path = _api_path("/qvs/vms/{vm_id}/cdroms/{cdrom_id}", vm_id=vm_id, cdrom_id=cdrom_id)
        return await self._request("PATCH", path, json=fields)

    # ── Shutdown Progress ─────────────────────────────────────────

    async def get_stopping_progress(self) -> dict[str, Any]:
        """Get shutdown progress for all VMs."""
        return await self._request("GET", _api_path("/qvs/vms/stopping_progress"))

    # ── Snapshot Operations ───────────────────────────────────────

    async def list_snapshots(self, vm_id: str) -> dict[str, Any]:
        """List snapshots for a VM."""
        return await self._request("GET", _api_path("/qvs/vms/{vm_id}/snapshots", vm_id=vm_id))

    async def create_snapshot(self, vm_id: str, name: str | None = None) -> dict[str, Any]:
        """Create a snapshot of a VM."""
        data: dict[str, Any] = {}
        if name:
            data["name"] = name
        return await self._request("POST", _api_path("/qvs/vms/{vm_id}/snapshots", vm_id=vm_id), json=data)

    async def get_snapshot(self, vm_id: str, snapshot_id: str) -> dict[str, Any]:
        """Get details of a specific snapshot."""
        path = _api_path("/qvs/vms/{vm_id}/snapshots/{snapshot_id}", vm_id=vm_id, snapshot_id=snapshot_id)
        return await self._request("GET", path)

    async def revert_snapshot(self, vm_id: str, snapshot_id: str) -> dict[str, Any]:
        """Revert a VM to a snapshot."""
        path = _api_path("/qvs/vms/{vm_id}/snapshots/{snapshot_id}/revert", vm_id=vm_id, snapshot_id=snapshot_id)
        return await self._request("POST", path)

    async def delete_snapshot(self, vm_id: str, snapshot_id: str) -> dict[str, Any]:
        """Delete a snapshot."""
        path = _api_path("/qvs/vms/{vm_id}/snapshots/{snapshot_id}", vm_id=vm_id, snapshot_id=snapshot_id)
        return await self._request("DELETE", path)
