"""Checks for tool arguments before they reach a URL, a JSON body or a preview.

Every function returns the value to use, or raises InvalidArgument (a ValueError) with a
fixed message that names the parameter. The message never contains the input: it can be
text chosen by whoever steers the MCP client.

Rules:

- Ids (VM, disk, CD-ROM, adapter, graphics, USB, snapshot): 1 to 12 ASCII digits with no
  leading zero, so 1 to 999999999999. QVS ids are Django auto-increment integers starting at 1;
  a snapshot id is a Unix time in seconds.
- NAS paths: start with ``shared://`` or ``app_volume://``, at most 1024 characters, no
  ``.`` or ``..`` segment, no ``//`` after the scheme, no backslash, control character,
  ``?``, ``#`` or stray ``%``. Checked as given, after URL-decoding (up to 3 rounds) and after
  Unicode NFKC normalisation.
- Shares (only if QNAP_ALLOWED_SHARES is set): a NAS path must be in a listed share, the first
  component after ``shared://``; ``app_volume`` stands for ``app_volume://`` paths.
- Names (VM, clone, snapshot, import): 1 to 32 of ``A-Z a-z 0-9 space _ . -``, starting
  with a letter, digit or ``_``, not ending with a space.
- Descriptions: 0 to 512 of ``A-Z a-z 0-9 space _ . - , : ( )``.
- Numbers: whole numbers (never a bool) within the ranges below.
- Enumerations: one of a fixed set of values.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection
from urllib.parse import unquote

# Ranges for numeric tool arguments (inclusive).
CORES = (1, 64)  # vCPU cores
MEMORY_MB = (128, 1_048_576)  # 128 MB to 1 TB
DISK_GB = (1, 65_536)  # 1 GB to 64 TB
LOG_LIMIT = (1, 500)  # log entries per page
LOG_PAGE = (1, 100_000)  # log page number
AUTO_START_DELAY_S = (0, 3_600)  # seconds

# Closed sets of values.
OS_TYPES = ("ubuntujammy", "ubuntunoble", "debian12", "centos9", "win11", "win2022", "generic")
BIOS_TYPES = ("ovmf", "seabios")
AUTO_START = ("on", "off", "last")

SHARED_SCHEME = "shared://"
APP_VOLUME_SCHEME = "app_volume://"
PATH_SCHEMES = (SHARED_SCHEME, APP_VOLUME_SCHEME)
APP_VOLUME_SHARE = "app_volume"  # how QNAP_ALLOWED_SHARES names app_volume:// paths
PATH_MAX = 1024
NAME_MAX = 32
DESCRIPTION_MAX = 512
_DECODE_ROUNDS = 3

# re.ASCII and explicit ranges: no Unicode digits, letters or spaces slip through.
_ID = re.compile(r"[1-9][0-9]{0,11}", re.ASCII)
_ID_MAX = 10**12 - 1
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9 _.\-]{0,31}", re.ASCII)
_DESCRIPTION = re.compile(r"[A-Za-z0-9 _.,:()\-]{0,512}", re.ASCII)

# Unicode categories refused in paths: controls, format characters (e.g. bidi overrides),
# surrogates, and line/paragraph separators.
_BAD_PATH_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


class InvalidArgument(ValueError):
    """A tool argument failed its check. The message is fixed and names the parameter."""


def object_id(value: object, param: str) -> str:
    """A QVS object id (VM, disk, CD-ROM, adapter, snapshot ...): 1 to 12 ASCII digits, no leading zero.

    That is a whole number from 1 to 999999999999: QVS ids are auto-increment integers starting
    at 1, and snapshot ids are Unix seconds. A Python int in that range (not a bool) is accepted
    and returned as its decimal string.
    """
    if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= _ID_MAX:
        return str(value)
    if isinstance(value, str) and _ID.fullmatch(value):
        return value
    raise InvalidArgument(f"{param} must be a numeric id: 1 to 12 digits 0-9, no leading zero, nothing else")


def nas_path(value: object, param: str) -> str:
    """A path on the NAS in QVS form: ``shared://<share>/<path>`` or ``app_volume://<path>``.

    Returned unchanged. The value is checked as given, after each round of URL-decoding
    (up to 3, until it stops changing) and in Unicode NFKC form. Refused: ``.`` or ``..``
    segments, ``//`` after the scheme, backslash, control and format characters, ``?``,
    ``#``, and any ``%`` left after decoding. At most 1024 characters.
    """
    message = (
        f"{param} must be a NAS path starting with shared:// or app_volume:// (at most {PATH_MAX} "
        "characters; no '.' or '..' segments, '//', backslash, control characters, '?', '#' or stray '%', "
        "also after URL-decoding)"
    )
    forms = _path_forms(value)
    if not isinstance(value, str) or forms is None or not all(_path_form_ok(form) for form in forms):
        raise InvalidArgument(message)
    return value


def _path_forms(value: object) -> list[str] | None:
    """The forms of a path that are checked: as given, each URL-decoding round, and NFKC of each.

    None if the value is not a string of 1 to PATH_MAX characters, does not URL-decode as
    UTF-8, or still holds a ``%`` after the last round.
    """
    if not isinstance(value, str) or not 0 < len(value) <= PATH_MAX:
        return None
    forms = [value]
    current = value
    for _ in range(_DECODE_ROUNDS):
        try:
            decoded = unquote(current, errors="strict")
        except UnicodeDecodeError:
            return None
        if decoded == current:
            break
        forms.append(decoded)
        current = decoded
    if "%" in current:
        return None
    return forms + [unicodedata.normalize("NFKC", form) for form in forms]


def _path_form_ok(path: str) -> bool:
    scheme = next((s for s in PATH_SCHEMES if path.startswith(s)), None)
    if scheme is None:
        return False
    rest = path[len(scheme):]
    if not rest or rest.startswith("/") or "//" in rest:
        return False
    if any(c in rest for c in "\\?#"):
        return False
    if any(unicodedata.category(c) in _BAD_PATH_CATEGORIES for c in path):
        return False
    return all(segment not in (".", "..") for segment in rest.split("/"))


def share_allowed(value: str, param: str, allowed: Collection[str] | None) -> str:
    """With a share allow-list, a NAS path (already checked by nas_path) must be in a listed share.

    The share is the first path component after ``shared://``; ``app_volume`` stands for every
    ``app_volume://`` path. It is compared case-sensitively, and must be the same share in every
    form nas_path checks (as given, URL-decoded, NFKC), so an encoded or look-alike name can't
    pass for a listed one. ``allowed=None`` means no allow-list: every path passes. Returned
    unchanged; the error does not repeat the path.
    """
    if allowed is None:
        return value
    forms = _path_forms(value) or []
    shares = {_share_of(form) for form in forms}
    if len(shares) == 1 and shares <= set(allowed):
        return value
    raise InvalidArgument(f"{param} must be in a share listed in QNAP_ALLOWED_SHARES")


def _share_of(path: str) -> str | None:
    if path.startswith(APP_VOLUME_SCHEME):
        return APP_VOLUME_SHARE
    if path.startswith(SHARED_SCHEME):
        return path[len(SHARED_SCHEME):].split("/", 1)[0]
    return None


def name(value: object, param: str, *, optional: bool = False) -> str:
    """A VM, clone, snapshot or import name: 1 to 32 of ``A-Z a-z 0-9 space _ . -``.

    It must start with a letter, digit or ``_`` (so not with a space, ``.`` or ``-``) and
    must not end with a space. With ``optional=True`` the empty string is accepted too
    (the tool then keeps or generates the name).
    """
    if optional and value == "":
        return ""
    if isinstance(value, str) and _NAME.fullmatch(value) and not value.endswith(" "):
        return value
    raise InvalidArgument(
        f"{param} must be 1 to {NAME_MAX} characters from A-Z a-z 0-9 space _ . -, "
        "starting with a letter, digit or _ and not ending with a space"
    )


def description(value: object, param: str) -> str:
    """A free-text description: 0 to 512 of ``A-Z a-z 0-9 space _ . - , : ( )``."""
    if isinstance(value, str) and _DESCRIPTION.fullmatch(value):
        return value
    raise InvalidArgument(
        f"{param} must be at most {DESCRIPTION_MAX} characters from A-Z a-z 0-9 space _ . - , : ( )"
    )


def number(value: object, param: str, bounds: tuple[int, int], *, keep: int | None = None) -> int:
    """A whole number within ``bounds`` (inclusive). Bools are refused.

    ``keep`` is a sentinel the tool reads as "leave unchanged" (e.g. 0 or -1); it is
    accepted as well.

    Ranges used by the tools: cores 1-64, memory_mb 128-1048576, disk_size_gb and
    size_gb 1-65536, limit 1-500, page 1-100000, auto_start_delay 0-3600 seconds.
    """
    low, high = bounds
    if isinstance(value, int) and not isinstance(value, bool):
        if low <= value <= high or (keep is not None and value == keep):
            return value
    keep_text = "" if keep is None else f", or {keep} to keep the current value"
    raise InvalidArgument(f"{param} must be a whole number from {low} to {high}{keep_text}")


def choice(value: object, param: str, allowed: Collection[str], *, optional: bool = False) -> str:
    """One of a fixed set of strings (exact match). ``optional=True`` also accepts ""."""
    if isinstance(value, str) and (value in allowed or (optional and value == "")):
        return value
    raise InvalidArgument(f"{param} must be one of: {', '.join(allowed)}")
