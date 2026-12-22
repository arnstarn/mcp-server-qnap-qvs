"""A pause after a refused login, shared by every server process of this user on this machine.

Each MCP client session starts its own server process, so a pause kept in memory alone would let
every new process try the refused account again, and QNAP blocks a source IP after a few failed
logins. The pause is therefore also kept in a small file:

- directory: ``$QNAP_STATE_DIR`` if set, else ``$XDG_STATE_HOME/mcp-server-qnap-qvs``, else
  ``~/.local/state/mcp-server-qnap-qvs``; created with mode 0700;
- one file per NAS account, named by the SHA-256 of ``host:port:username`` (no user name in the
  name), mode 0600, replaced atomically; it holds the end of the pause (epoch seconds) and a short
  fixed reason code, never the password or a session id.

A directory or file that another user owns, or that group or others can write to, is not trusted:
reading it raises UnsafeStateError and the caller does not log in (fail closed). A missing or
unreadable-as-JSON file means no pause.

Beside each pause file sits a lock file with the same hash and the suffix ``.lock`` (mode 0600,
always left in place, never holds data). A login holds an exclusive ``flock`` on it from reading
the pause file until the pause file is written or removed, so server processes that start at the
same moment log in one at a time, and each one sees a refusal the one before it got. Where there
is no ``fcntl`` (Windows), or the state directory can't be created, logins go ahead without it.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import math
import os
import secrets
import stat
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass

try:
    import fcntl as _fcntl
except ImportError:  # Windows: no flock, so logins are not serialised across processes there
    _fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

STATE_DIR_ENV = "QNAP_STATE_DIR"
APP_DIR_NAME = "mcp-server-qnap-qvs"

# Reason codes stored in the file. Anything else read back is reported as "not recorded".
REASON_REFUSED = "refused"  # QTS answered authPassed != 1
REASON_2SV = "2sv"  # QTS wants a 2-step verification code
REASON_QVS_REFUSED = "qvs-refused"  # QVS did not accept the QTS session
REASON_HTTP = "http-4xx"  # the login was answered with HTTP 4xx
REASONS = frozenset({REASON_REFUSED, REASON_2SV, REASON_QVS_REFUSED, REASON_HTTP})

_MAX_FILE_BYTES = 1024
_SLACK_SECONDS = 2.0  # the stored end is rounded up to a whole second
_POSIX = hasattr(os, "getuid")
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)  # a FIFO planted in place of the file must not hang us
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_LOCK_POLL_SECONDS = 0.05
# Opening the lock file fails with these where the state directory is read-only: log in without it.
_LOCK_READ_ONLY_ERRORS = frozenset({errno.EACCES, errno.EPERM, errno.EROFS})


class UnsafeStateError(Exception):
    """The state directory or file is not private to this user, or cannot be checked."""


@dataclass(frozen=True)
class Pause:
    until: float  # epoch seconds
    reason: str | None  # one of REASONS, or None if the file holds no known code


def state_dir(environ: Mapping[str, str] | None = None) -> str:
    """Where the pause files live, from the environment (never from a tool argument)."""
    env = os.environ if environ is None else environ
    override = env.get(STATE_DIR_ENV, "").strip()
    if override:
        return os.path.abspath(os.path.expanduser(override))
    xdg = env.get("XDG_STATE_HOME", "").strip()
    if xdg and os.path.isabs(xdg):  # the XDG spec says to ignore a relative path
        return os.path.join(xdg, APP_DIR_NAME)
    return os.path.join(os.path.expanduser("~"), ".local", "state", APP_DIR_NAME)


def _account_hash(host: str, port: int, username: str) -> str:
    return hashlib.sha256(f"{host}:{port}:{username}".encode()).hexdigest()


def file_name(host: str, port: int, username: str) -> str:
    """The file for one NAS account: a hash, so the user name does not show in a directory listing."""
    return _account_hash(host, port, username) + ".json"


def lock_name(host: str, port: int, username: str) -> str:
    """The login lock file for one NAS account: the same hash as its pause file."""
    return _account_hash(host, port, username) + ".lock"


def _current_uid() -> int:
    return os.getuid()


def _check_private(st: os.stat_result, *, directory: bool) -> None:
    """Raise UnsafeStateError unless this is a directory/regular file of ours that only we can write."""
    if not (stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode)):
        raise UnsafeStateError("not a directory" if directory else "not a regular file")
    if not _POSIX:
        return  # no POSIX owner or mode bits to check (Windows: the profile folder's ACL applies)
    if st.st_uid != _current_uid():
        raise UnsafeStateError("owned by another user")
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise UnsafeStateError("writable by group or others")


class PauseFile:
    """The pause file for one NAS account."""

    def __init__(self, directory: str, host: str, port: int, username: str) -> None:
        self.directory = directory
        self.name = file_name(host, port, username)
        self.path = os.path.join(directory, self.name)
        self.lock_path = os.path.join(directory, lock_name(host, port, username))

    def read(self, now: float, longest: float) -> Pause | None:
        """The pause in force at ``now`` (epoch seconds), or None.

        A pause ending more than ``longest`` seconds from now was not written by this code at this
        time (the clock moved back, or the file was edited): it is ignored, like a corrupt file.
        Raises UnsafeStateError if the directory or file is not private to this user.
        """
        if not self._directory_ok(create=False):
            return None
        try:
            fd = os.open(self.path, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC)
        except FileNotFoundError:
            return None
        except OSError as e:  # a symlink (ELOOP), no permission, ...
            raise UnsafeStateError("cannot open the pause file") from e
        try:
            _check_private(os.fstat(fd), directory=False)
            raw = os.read(fd, _MAX_FILE_BYTES + 1)
        except OSError as e:
            raise UnsafeStateError("cannot read the pause file") from e
        finally:
            os.close(fd)
        return _parse(raw, now, longest)

    def write(self, until: float, reason: str) -> None:
        """Record a pause until ``until`` (epoch seconds). Atomic: readers see the old or the new file.

        Raises OSError or UnsafeStateError if the pause can't be recorded.
        """
        self._directory_ok(create=True)
        data = json.dumps({"blocked_until": math.ceil(until), "reason": reason}).encode()
        tmp = os.path.join(self.directory, f".{self.name}.{secrets.token_hex(8)}.tmp")
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _O_NOFOLLOW | _O_CLOEXEC, 0o600)
        try:
            try:
                if hasattr(os, "fchmod"):
                    os.fchmod(fd, 0o600)  # exactly 0600, whatever the umask
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view):]
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def clear(self) -> None:
        """Remove the pause (after a successful login). Never raises."""
        try:
            if self._directory_ok(create=False):
                os.unlink(self.path)
        except FileNotFoundError:
            pass
        except (OSError, UnsafeStateError):
            logger.warning("Could not remove the login pause file in %s", self.directory)

    def open_lock(self) -> LoginLock | None:
        """Open this account's login lock file, creating it with mode 0600 if needed.

        Returns None where logins go ahead without the lock: no ``fcntl`` (Windows), or the state
        directory can't be created or written (e.g. a read-only home). Raises UnsafeStateError if
        the directory or the lock file is not private to this user, as for the pause file.
        """
        if _fcntl is None:
            return None
        try:
            self._directory_ok(create=True)
        except OSError as e:
            logger.warning(
                "Could not create the state directory %s (%s); logging in without the login lock",
                self.directory, type(e).__name__,
            )
            return None
        flags = os.O_RDWR | os.O_CREAT | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC
        try:
            fd = os.open(self.lock_path, flags, 0o600)
        except OSError as e:
            if e.errno in _LOCK_READ_ONLY_ERRORS:
                logger.warning(
                    "Could not create the login lock file in %s (%s); logging in without it",
                    self.directory, type(e).__name__,
                )
                return None
            raise UnsafeStateError("cannot open the lock file") from e  # a symlink (ELOOP), ...
        try:
            st = os.fstat(fd)
            _check_private(st, directory=False)
            if _POSIX and stat.S_IMODE(st.st_mode) != 0o600:
                os.fchmod(fd, 0o600)  # exactly 0600, whatever the umask
        except OSError as e:
            os.close(fd)
            raise UnsafeStateError("cannot check the lock file") from e
        except BaseException:
            os.close(fd)
            raise
        return LoginLock(fd)

    def _directory_ok(self, *, create: bool) -> bool:
        """True if the directory exists and is private; False if it is missing and not created.

        Raises UnsafeStateError if it exists but is not private or can't be checked, and OSError if
        it had to be created and that failed.
        """
        try:
            st = os.stat(self.directory)
        except FileNotFoundError:
            if not create:
                return False
            os.makedirs(os.path.dirname(self.directory), exist_ok=True)
            try:
                os.mkdir(self.directory, 0o700)
            except FileExistsError:
                pass  # another process made it at the same moment; checked below
            else:
                os.chmod(self.directory, 0o700)  # exactly 0700, whatever the umask
            st = os.stat(self.directory)
        except OSError as e:
            raise UnsafeStateError("cannot check the state directory") from e
        _check_private(st, directory=True)
        return True


class LoginLock:
    """An open login lock file. ``wait`` takes an exclusive flock on it; ``close`` releases it."""

    def __init__(self, fd: int) -> None:
        self._fd = fd
        self._stop = threading.Event()

    def wait(self, timeout: float) -> bool:
        """Poll for the lock (flock with LOCK_NB) until it is ours (True), or until ``timeout``
        seconds have passed or ``cancel`` was called (False).

        This blocks between polls: run it in a worker thread. Raises OSError if the file system
        can't lock the file at all.
        """
        assert _fcntl is not None  # open_lock returns no LoginLock without fcntl
        deadline = time.monotonic() + timeout
        while True:
            try:
                _fcntl.flock(self._fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                return True
            except BlockingIOError:  # another process (or another login here) holds it
                pass
            left = deadline - time.monotonic()
            if left <= 0 or self._stop.is_set():
                return False
            self._stop.wait(min(_LOCK_POLL_SECONDS, left))

    def cancel(self) -> None:
        """Make a running ``wait`` stop at its next poll. Thread-safe."""
        self._stop.set()

    def close(self) -> None:
        """Close the file, which releases the lock if it is held. Safe to call more than once."""
        fd, self._fd = self._fd, -1
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)


def _parse(raw: bytes, now: float, longest: float) -> Pause | None:
    if len(raw) > _MAX_FILE_BYTES:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):  # bad UTF-8 or JSON, or absurdly deep nesting
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("blocked_until")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        until = float(value)
    except OverflowError:  # an integer too large for a float
        return None
    if not math.isfinite(until) or until <= now or until - now > longest + _SLACK_SECONDS:
        return None
    reason = data.get("reason")
    return Pause(until=until, reason=reason if isinstance(reason, str) and reason in REASONS else None)
