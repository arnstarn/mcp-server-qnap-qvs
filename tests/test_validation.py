"""Tool arguments are checked before they reach a URL, a JSON body or a preview.

Every registered tool is called with attack strings in every string and integer parameter,
with confirm=true and confirm=false: each call must fail, and not a single HTTP request may
reach the (mocked) NAS. Valid input still works and produces the expected request.
No real NAS and no network: respx answers everything.
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import respx
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.fastmcp.tools import Tool
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult, TextContent

from mcp_server_qnap_qvs import qvs_client, server, validate
from mcp_server_qnap_qvs.config import QVSConfig, load_allowed_shares
from mcp_server_qnap_qvs.qvs_client import QVSClient, QVSError, _api_path

BASE = "https://nas.example.test:443"
QTS_OK = (
    "<QDocRoot><authPassed><![CDATA[1]]></authPassed>"
    "<authSid><![CDATA[sid123]]></authSid></QDocRoot>"
)

ATTACKS: list[str] = [
    # Path and query injection into an id
    "7/forceshutdown?x=", "7?x=1", "7#a", "../7", "7/../8",
    # Encoded, double-encoded and Windows-style traversal
    "%2e%2e%2f", "%252e%252e%252f", "%2f", "..\\x",
    # Control characters, padding, signs, exponents
    "7\x00", "7\n", " 7", "7 ", "-1", "1e3",
    # Zero and leading zeros: ids start at 1
    "0", "007",
    # Unicode digits: fullwidth seven, Arabic-Indic seven
    "７", "٧",
    # Paths outside the allowed forms
    "shared://ISO/../etc/passwd", "shared://ISO/%2e%2e/x", "shared:///etc", "file:///etc/passwd",
    "/share/ISO/x.iso",
    # Size extremes
    "A" * 5000, "",
]

# A valid value for every tool parameter, by name (the same name means the same kind everywhere).
VALID: dict[str, Any] = {
    "vm_id": "7",
    "disk_id": "2",
    "cdrom_id": "3",
    "snapshot_id": "1766275200",
    "path": "shared://VMs/web-01.ova",
    "image_path": "shared://ISO/ubuntu-24.04.iso",
    "name": "web-01",
    "description": "Web server (prod): tier 1, v2.0",
    "cores": 2,
    "memory_mb": 2048,
    "disk_size_gb": 20,
    "size_gb": 40,
    "limit": 50,
    "page": 1,
    "auto_start_delay": 30,
    "os_type": "ubuntujammy",
    "bios": "ovmf",
    "auto_start": "on",
}

RANGES: dict[str, tuple[int, int]] = {
    "cores": validate.CORES,
    "memory_mb": validate.MEMORY_MB,
    "disk_size_gb": validate.DISK_GB,
    "size_gb": validate.DISK_GB,
    "limit": validate.LOG_LIMIT,
    "page": validate.LOG_PAGE,
    "auto_start_delay": validate.AUTO_START_DELAY_S,
}
# Numbers a tool reads as "leave unchanged".
KEEP: dict[tuple[str, str], int] = {
    ("update_vm", "cores"): 0,
    ("update_vm", "memory_mb"): 0,
    ("update_vm", "auto_start_delay"): -1,
}

# Attack strings that are ordinary text for a free-text parameter. Such values only ever go
# into a JSON body, never into a URL: test_free_text_never_changes_the_url checks that.
LEGITIMATE_TEXT: dict[str, set[str]] = {
    "name": {"1e3", "0", "007"},
    "description": {" 7", "7 ", "-1", "1e3", "0", "007", ""},
}
# Parameters where "" means "keep the current value" or "let QVS choose".
EMPTY_MEANS_DEFAULT = {
    ("import_vm_file", "name"),
    ("update_vm", "name"),
    ("update_vm", "auto_start"),
    ("create_snapshot", "name"),
}

NO_ARGUMENT_TOOLS = {"list_vms", "get_vm_states", "list_images", "get_overview", "get_stopping_progress"}

# The request each tool sends for VALID arguments (and confirm=true), logins left out.
EXPECTED_REQUESTS: dict[str, list[tuple[str, str]]] = {
    "list_vms": [("GET", "/qvs/vms")],
    "get_vm": [("GET", "/qvs/vms/7")],
    "get_vm_states": [("GET", "/qvs/vms/states")],
    "get_vm_ips": [("GET", "/qvs/vms/7/ips")],
    "list_vm_disks": [("GET", "/qvs/vms/7/disks")],
    "get_vm_adapters": [("GET", "/qvs/vms/7/adapters")],
    "get_vm_graphics": [("GET", "/qvs/vms/7/graphics")],
    "get_vm_cdroms": [("GET", "/qvs/vms/7/cdroms")],
    "get_vm_usbs": [("GET", "/qvs/vms/7/usbs")],
    "list_images": [("GET", "/qvs/images")],
    "check_iso": [("POST", "/qvs/vms/check_iso")],
    "import_vm_file": [("POST", "/qvs/vms/import_vm")],
    "get_qvs_logs": [("GET", "/qvs/logs?limit=50&page=1")],
    "clone_vm": [("POST", "/qvs/vms/7/clone")],
    "export_vm": [("POST", "/qvs/vms/7/export")],
    "create_vm": [("POST", "/qvs/vms")],
    "update_vm": [("PATCH", "/qvs/vms/7")],
    "delete_vm": [("DELETE", "/qvs/vms/7")],
    "resize_disk": [("PATCH", "/qvs/vms/7/disks/2")],
    "delete_disk": [("DELETE", "/qvs/vms/7/disks/2")],
    "mount_iso": [("PATCH", "/qvs/vms/7/cdroms/3")],
    "unmount_iso": [("PATCH", "/qvs/vms/7/cdroms/3")],
    "get_overview": [("GET", "/qvs/vms"), ("GET", "/cgi-bin/management/manaRequest.cgi?sid=sid123&subfunc=sysinfo")],
    "get_stopping_progress": [("GET", "/qvs/vms/stopping_progress")],
    "start_vm": [("POST", "/qvs/vms/7/start")],
    "shutdown_vm": [("POST", "/qvs/vms/7/shutdown")],
    "force_shutdown_vm": [("POST", "/qvs/vms/7/forceshutdown")],
    "reset_vm": [("POST", "/qvs/vms/7/reset")],
    "suspend_vm": [("POST", "/qvs/vms/7/suspend")],
    "resume_vm": [("POST", "/qvs/vms/7/resume")],
    "list_snapshots": [("GET", "/qvs/vms/7/snapshots")],
    "create_snapshot": [("POST", "/qvs/vms/7/snapshots")],
    "revert_snapshot": [("POST", "/qvs/vms/7/snapshots/1766275200/revert")],
    "delete_snapshot": [("DELETE", "/qvs/vms/7/snapshots/1766275200")],
}
# Bodies worth pinning down: paths and names arrive in JSON exactly as given.
EXPECTED_BODIES: dict[str, Any] = {
    "check_iso": {"isoPath": "shared://VMs/web-01.ova"},
    "import_vm_file": {"path": "shared://VMs/web-01.ova", "name": "web-01"},
    "clone_vm": {"name": "web-01"},
    "export_vm": {"path": "shared://VMs/web-01.ova"},
    "mount_iso": {"path": "shared://ISO/ubuntu-24.04.iso"},
    "unmount_iso": {"path": None},
    "create_snapshot": {"name": "web-01"},
    "resize_disk": {"size": 40 * 1024**3},
    "update_vm": {
        "name": "web-01",
        "cores": 2,
        "memory": 2048 * 1024**2,
        "description": "Web server (prod): tier 1, v2.0",
        "auto_start": "on",
        "auto_start_delay": 30,
    },
}


# ── Helpers and fixtures ─────────────────────────────────────────


def _tools() -> list[Tool]:
    return server.mcp._tool_manager.list_tools()


def _params(tool: Tool) -> dict[str, str]:
    """Parameter name -> JSON schema type."""
    return {name: schema.get("type", "") for name, schema in tool.parameters.get("properties", {}).items()}


def _valid_args(tool: Tool, confirm: bool | None = True) -> dict[str, Any]:
    args = {name: VALID[name] for name in _params(tool) if name != "confirm"}
    if "confirm" in _params(tool) and confirm is not None:
        args["confirm"] = confirm
    return args


def _bad_numbers(tool: str, param: str) -> list[Any]:
    low, high = RANGES[param]
    keep = KEEP.get((tool, param))
    values: list[Any] = [low - 1, high + 1, -2, 10**13, 2.0, True, False]
    return [v for v in values if isinstance(v, bool) or v != keep]


def _legitimate(tool: str, param: str, value: Any) -> bool:
    if value == "" and (tool, param) in EMPTY_MEANS_DEFAULT:
        return True
    return value in LEGITIMATE_TEXT.get(param, set())


def _attack_cases(tool: Tool) -> list[tuple[str, Any, bool | None]]:
    """(parameter, bad value, confirm) for every string and integer parameter of the tool."""
    params = _params(tool)
    confirms: list[bool | None] = [True, False] if "confirm" in params else [None]
    cases = []
    for param, kind in params.items():
        if kind not in ("string", "integer"):
            continue
        values: list[Any] = list(ATTACKS) + (_bad_numbers(tool.name, param) if kind == "integer" else [])
        for value in values:
            if kind == "string" and _legitimate(tool.name, param, value):
                continue
            cases += [(param, value, confirm) for confirm in confirms]
    return cases


def _with(tool: Tool, param: str, value: Any, confirm: bool | None) -> dict[str, Any]:
    args = _valid_args(tool, confirm)
    args[param] = value
    return args


def _text(result: CallToolResult) -> str:
    return "\n".join(c.text for c in result.content if isinstance(c, TextContent))


def _configure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QNAP_HOST", "nas.example.test")
    monkeypatch.setenv("QNAP_PORT", "443")
    monkeypatch.setenv("QNAP_USERNAME", "user")
    monkeypatch.setenv("QNAP_PASSWORD", "made-up-password")
    monkeypatch.setattr(server, "_client", None)


@pytest.fixture
def no_nas(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[httpx.Request]]:
    """A mocked NAS that must never be reached: any request at all fails the test.

    The server is fully configured, so without the argument checks an attack would get as
    far as this mock (test_valid_input_sends_the_expected_request shows that path works).
    """
    _configure(monkeypatch)
    reached: list[httpx.Request] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        reached.append(request)
        return httpx.Response(599)

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.route().mock(side_effect=refuse)
        yield reached
    assert reached == [], f"{len(reached)} request(s) reached the NAS"


@pytest.fixture
def nas(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, str, Any]]]:
    """A mocked NAS that answers everything; yields (method, path with query, JSON body) per QVS request."""
    _configure(monkeypatch)
    seen: list[tuple[str, str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.raw_path.decode(), body))
        return httpx.Response(200, json={"status": 0, "data": []})

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.post(f"{BASE}/cgi-bin/authLogin.cgi").mock(return_value=httpx.Response(200, text=QTS_OK))
        router.get(f"{BASE}/qvs/auth/check").mock(
            return_value=httpx.Response(200, json={"status": 0}, headers={"set-cookie": "csrftoken=tok; Path=/"})
        )
        router.route().mock(side_effect=answer)
        yield seen


# ── Every tool, every parameter, every attack ─────────────────────

TOOLS_WITH_ARGUMENTS = sorted(t.name for t in _tools() if any(k in ("string", "integer") for k in _params(t).values()))


def test_every_tool_is_covered() -> None:
    """New tools or parameters fail here until they have a valid value and a known kind."""
    tools = _tools()
    assert len(tools) == 34
    for tool in tools:
        params = _params(tool)
        assert set(params.values()) <= {"string", "integer", "boolean"}, tool.name
        assert set(params) - {"confirm"} <= set(VALID), f"{tool.name}: no valid value for {set(params) - set(VALID)}"
        assert all(params[p] == "integer" for p in params if p in RANGES), tool.name
        assert tool.name in EXPECTED_REQUESTS
    assert {t.name for t in tools} - set(TOOLS_WITH_ARGUMENTS) == NO_ARGUMENT_TOOLS


@pytest.mark.parametrize("tool_name", TOOLS_WITH_ARGUMENTS)
async def test_attack_values_fail_over_mcp_without_any_request(tool_name: str, no_nas: list[httpx.Request]) -> None:
    """Through an MCP client session, as a client would call it: isError, and nothing sent."""
    tool = server.mcp._tool_manager.get_tool(tool_name)
    assert tool is not None
    cases = _attack_cases(tool)
    assert cases
    async with create_connected_server_and_client_session(server.mcp._mcp_server) as session:
        for param, value, confirm in cases:
            result = await session.call_tool(tool_name, _with(tool, param, value, confirm))
            where = f"{tool_name}({param}={value!r:.40}, confirm={confirm})"
            assert result.isError is True, f"{where} was accepted: {_text(result)[:200]}"
            assert no_nas == [], f"{where} reached the NAS"
            if _params(tool)[param] == "string" or type(value) is int:
                # Our own check answered. Anything but a real int in an integer field (strings,
                # floats, bools) already stops at the MCP layer, which declares them StrictInt.
                assert f"{param} must " in _text(result), where


@pytest.mark.parametrize("tool_name", TOOLS_WITH_ARGUMENTS)
async def test_attack_values_raise_fixed_tool_errors(tool_name: str, no_nas: list[httpx.Request]) -> None:
    """Calling the tool function itself (no MCP type checks): our checks alone stop every value."""
    tool = server.mcp._tool_manager.get_tool(tool_name)
    assert tool is not None
    for param, value, confirm in _attack_cases(tool):
        where = f"{tool_name}({param}={value!r:.40}, confirm={confirm})"
        with pytest.raises(ToolError) as excinfo:
            await tool.fn(**_with(tool, param, value, confirm))
        message = str(excinfo.value)
        assert message.startswith(f"{param} must "), f"{where}: {message[:200]}"
        assert len(message) < 300, where
        if isinstance(value, str) and len(value) >= 3:
            assert value not in message, f"{where}: the value is repeated in the error"
        assert no_nas == [], f"{where} reached the NAS"


def test_free_text_exemptions_are_exactly_the_harmless_ones() -> None:
    """The attack strings let through for free-text fields really are valid there, and only those."""
    for tool in _tools():
        for param, kind in _params(tool).items():
            if kind != "string":
                continue
            for value in ATTACKS:
                if _legitimate(tool.name, param, value):
                    assert param in ("name", "description", "auto_start"), (tool.name, param, value)


@pytest.mark.parametrize(
    ("tool_name", "param", "value"),
    [
        (t.name, p, v)
        for t in _tools()
        for p, kind in _params(t).items()
        if kind == "string"
        for v in ATTACKS
        if _legitimate(t.name, p, v)
    ],
)
async def test_free_text_never_changes_the_url(
    tool_name: str, param: str, value: str, nas: list[tuple[str, str, Any]]
) -> None:
    tool = server.mcp._tool_manager.get_tool(tool_name)
    assert tool is not None
    await tool.fn(**_with(tool, param, value, True))
    assert [(method, path) for method, path, _ in nas] == EXPECTED_REQUESTS[tool_name]


# ── Valid input still works ───────────────────────────────────────


@pytest.mark.parametrize("tool_name", sorted(EXPECTED_REQUESTS))
async def test_valid_input_sends_the_expected_request(tool_name: str, nas: list[tuple[str, str, Any]]) -> None:
    tool = server.mcp._tool_manager.get_tool(tool_name)
    assert tool is not None
    async with create_connected_server_and_client_session(server.mcp._mcp_server) as session:
        result = await session.call_tool(tool_name, _valid_args(tool))
    assert result.isError is False, _text(result)
    assert [(method, path) for method, path, _ in nas] == EXPECTED_REQUESTS[tool_name]
    if tool_name in EXPECTED_BODIES:
        assert nas[0][2] == EXPECTED_BODIES[tool_name]


@pytest.mark.parametrize("tool_name", sorted(t.name for t in _tools() if "confirm" in _params(t)))
async def test_valid_preview_sends_nothing(tool_name: str, no_nas: list[httpx.Request]) -> None:
    tool = server.mcp._tool_manager.get_tool(tool_name)
    assert tool is not None
    preview = json.loads(await tool.fn(**_valid_args(tool, confirm=False)))
    assert "warning" in preview


async def test_preview_text_is_unchanged(no_nas: list[httpx.Request]) -> None:
    preview = await server.force_shutdown_vm(vm_id="7")
    assert json.loads(preview) == {
        "warning": "This will FORCE STOP VM 7 immediately. Risk of data loss. Set confirm=true to proceed.",
        "action": "force_shutdown",
        "vm_id": "7",
    }
    preview = await server.mount_iso(vm_id="7", cdrom_id="3", image_path="shared://ISO/ubuntu-24.04.iso")
    assert json.loads(preview)["warning"] == (
        "This will mount 'shared://ISO/ubuntu-24.04.iso' to CD-ROM 3 on VM 7. Set confirm=true."
    )


async def test_headline_attack_is_refused(no_nas: list[httpx.Request]) -> None:
    """start_vm has no confirm guard; a crafted id must not turn it into a force-shutdown."""
    with pytest.raises(ToolError, match="^vm_id must be a numeric id"):
        await server.start_vm(vm_id="7/forceshutdown?x=")
    with pytest.raises(ToolError, match="^snapshot_id must be a numeric id"):
        await server.delete_snapshot(vm_id="7", snapshot_id="1766275200/../../../9", confirm=True)


# ── validate.py ───────────────────────────────────────────────────


@pytest.mark.parametrize("value", ["1", "7", "10", "1766275200", "999999999999", 1, 7, 1766275200, 999999999999])
def test_id_valid(value: Any) -> None:
    assert validate.object_id(value, "vm_id") == str(value)


@pytest.mark.parametrize(
    "value",
    [
        "", " 7", "7 ", "7\n", "+7", "-7", "0x7", "7.0", "1e3", "1_000", "1234567890123", "７", "٧",
        "²", "7​", -1, 10**12, True, False, 7.0, None, b"7",
        # Ids start at 1: no zero, no leading zeros
        "0", "00", "07", "000000000007", "0" * 12, 0,
    ],
)
def test_id_invalid(value: Any) -> None:
    with pytest.raises(validate.InvalidArgument) as excinfo:
        validate.object_id(value, "disk_id")
    assert str(excinfo.value) == "disk_id must be a numeric id: 1 to 12 digits 0-9, no leading zero, nothing else"
    assert isinstance(excinfo.value, ValueError)


@pytest.mark.parametrize(
    "value",
    [
        "shared://ISO/",
        "shared://ISO/ubuntu-24.04.iso",
        "shared://VMs/exports/",
        "shared://ISO/My File (1).iso",
        "shared://ISO/a%20b.iso",
        "shared://ISO/Übersicht.iso",
        "shared://ISO/.hidden/x.iso",
        "shared://ISO/x...y/z",
        "app_volume://Application Volume/vm/disk.qcow2",
        "shared://" + "x" * (validate.PATH_MAX - len("shared://")),
    ],
)
def test_path_valid(value: str) -> None:
    assert validate.nas_path(value, "path") == value


@pytest.mark.parametrize(
    "value",
    [
        "", "shared://", "app_volume://", "shared:///etc", "shared://ISO//x", "shared://ISO/../x", "shared://ISO/./x",
        "shared://ISO/..", "shared://..", "shared://.", "shared://ISO/%2e%2e/x", "shared://ISO/%2E%2E/x",
        "shared://ISO/%252e%252e/x", "shared://ISO/%25252e%25252e/x", "shared://ISO%2f..%2fx", "shared://ISO/x?y",
        "shared://ISO/x#y", "shared://ISO/x%3fy", "shared://ISO/x%23y", "shared://ISO\\x", "shared://ISO/x%5c..",
        "shared://ISO/x\x00", "shared://ISO/x%00", "shared://ISO/x\n", "shared://ISO/x\x7f", "shared://ISO/x\u0085",
        "shared://ISO/x‮", "shared://ISO/x ", "shared://ISO/100%", "shared://ISO/%ff",
        "shared://ISO/%zz", "shared://ISO/．．/x", "shared://ISO／／x", "SHARED://ISO/x",
        "shared:/ISO/x", " shared://ISO/x", "smb://nas/ISO", "file:///etc/passwd", "/share/ISO/x.iso",
        "app_volume:///etc", "shared://" + "x" * validate.PATH_MAX, None, 7,
    ],
)
def test_path_invalid(value: Any) -> None:
    with pytest.raises(validate.InvalidArgument) as excinfo:
        validate.nas_path(value, "image_path")
    message = str(excinfo.value)
    assert message.startswith("image_path must be a NAS path starting with shared:// or app_volume://")
    with pytest.raises(validate.InvalidArgument) as reference:
        validate.nas_path(None, "image_path")
    assert message == str(reference.value)  # one fixed text, whatever the input


@pytest.mark.parametrize("value", ["web-01", "Web Server 1", "_template", "a", "x" * 32, "v1.2", "db_01.old", "1e3"])
def test_name_valid(value: str) -> None:
    assert validate.name(value, "name") == value


@pytest.mark.parametrize(
    "value",
    [
        "", " ", " web", "web ", "-rf", ".", "..", ".hidden", "x" * 33, "web/01", "web;01", "web$(id)", "wéb",
        "web\n", "web\t01", "名前", "web​", "web%2f", "web'01", None, 7,
    ],
)
def test_name_invalid(value: Any) -> None:
    with pytest.raises(validate.InvalidArgument) as excinfo:
        validate.name(value, "name")
    assert str(excinfo.value).startswith("name must be 1 to 32 characters")


def test_name_optional_accepts_empty_only_when_asked() -> None:
    assert validate.name("", "name", optional=True) == ""
    with pytest.raises(validate.InvalidArgument):
        validate.name("", "name")
    with pytest.raises(validate.InvalidArgument):
        validate.name(" ", "name", optional=True)


@pytest.mark.parametrize("value", ["", "Web server (prod): tier 1, v2.0", "x" * validate.DESCRIPTION_MAX])
def test_description_valid(value: str) -> None:
    assert validate.description(value, "description") == value


@pytest.mark.parametrize(
    "value",
    ["x" * (validate.DESCRIPTION_MAX + 1), "a\nb", "<b>x</b>", "a;b", "a/b", "a'b", 'a"b', "naïve", "a%b", None],
)
def test_description_invalid(value: Any) -> None:
    with pytest.raises(validate.InvalidArgument) as excinfo:
        validate.description(value, "description")
    assert str(excinfo.value).startswith("description must be at most 512 characters")


def test_number_ranges() -> None:
    assert validate.number(1, "cores", validate.CORES) == 1
    assert validate.number(64, "cores", validate.CORES) == 64
    assert validate.number(0, "cores", validate.CORES, keep=0) == 0
    assert validate.number(-1, "auto_start_delay", validate.AUTO_START_DELAY_S, keep=-1) == -1
    for bad in (0, 65, -1, True, False, 2.0, "2", None):
        with pytest.raises(validate.InvalidArgument) as excinfo:
            validate.number(bad, "cores", validate.CORES)
        assert str(excinfo.value) == "cores must be a whole number from 1 to 64"
    with pytest.raises(validate.InvalidArgument) as excinfo:
        validate.number(-2, "auto_start_delay", validate.AUTO_START_DELAY_S, keep=-1)
    assert str(excinfo.value) == (
        "auto_start_delay must be a whole number from 0 to 3600, or -1 to keep the current value"
    )
    with pytest.raises(validate.InvalidArgument):
        validate.number(False, "cores", validate.CORES, keep=0)  # a bool is not the 0 sentinel


def test_choice() -> None:
    assert validate.choice("ovmf", "bios", validate.BIOS_TYPES) == "ovmf"
    assert validate.choice("", "auto_start", validate.AUTO_START, optional=True) == ""
    for bad in ("OVMF", " ovmf", "ovmf\n", "", "uefi", None):
        with pytest.raises(validate.InvalidArgument) as excinfo:
            validate.choice(bad, "bios", validate.BIOS_TYPES)
        assert str(excinfo.value) == "bios must be one of: ovmf, seabios"


# ── qvs_client.py: one path builder, checked again ────────────────


def test_api_path_builds_and_encodes() -> None:
    assert _api_path("/qvs/vms") == "/qvs/vms"
    assert _api_path("/qvs/vms/{vm_id}/start", vm_id="7") == "/qvs/vms/7/start"
    assert _api_path("/qvs/vms/{vm_id}/start", vm_id=7) == "/qvs/vms/7/start"
    path = _api_path("/qvs/vms/{vm_id}/snapshots/{snapshot_id}/revert", vm_id="7", snapshot_id="1766275200")
    assert path == "/qvs/vms/7/snapshots/1766275200/revert"


@pytest.mark.parametrize("value", [*ATTACKS, True, 0, -1, 10**12, None])
def test_api_path_refuses_bad_segments(value: Any) -> None:
    with pytest.raises(QVSError) as excinfo:
        _api_path("/qvs/vms/{vm_id}/start", vm_id=value)
    assert str(excinfo.value) == "vm_id must be a numeric id: 1 to 12 digits 0-9, no leading zero, nothing else"


def test_api_path_template_must_match_segments() -> None:
    with pytest.raises(ValueError):
        _api_path("/qvs/vms/{vm_id}")
    with pytest.raises(ValueError):
        _api_path("/qvs/vms", vm_id="7")
    with pytest.raises(ValueError):
        _api_path("/cgi-bin/x.cgi")


def test_no_path_is_built_by_string_formatting() -> None:
    source = inspect.getsource(qvs_client)
    for needle in ('f"/qvs', "f'/qvs", '"/qvs/" +', "'/qvs/' +", "?limit=", "?page="):
        assert needle not in source


def _client_methods_with_ids() -> list[tuple[str, str]]:
    out = []
    for name, fn in inspect.getmembers(QVSClient, inspect.iscoroutinefunction):
        if name.startswith("_"):
            continue
        out += [(name, p) for p in inspect.signature(fn).parameters if p.endswith("_id")]
    return out


def test_every_client_method_with_an_id_is_covered() -> None:
    methods = {name for name, _ in _client_methods_with_ids()}
    assert len(methods) >= 25
    assert {"start_vm", "force_shutdown_vm", "update_cdrom", "revert_snapshot", "delete_adapter"} <= methods


@pytest.mark.parametrize(("method", "param"), _client_methods_with_ids())
async def test_client_refuses_bad_ids_without_a_request(method: str, param: str, no_nas: list[httpx.Request]) -> None:
    """Defence in depth: the client checks ids again, whoever calls it."""
    client = QVSClient(QVSConfig())
    fn = getattr(client, method)
    params = [p for p in inspect.signature(fn).parameters.values() if p.kind is p.POSITIONAL_OR_KEYWORD]
    for value in ("7/forceshutdown?x=", "../8", "7#a", "７", " 7", "", "0", "07"):
        args = {p.name: VALID.get(p.name, "7") for p in params}
        args[param] = value
        with pytest.raises(QVSError) as excinfo:
            await fn(**args)
        assert str(excinfo.value).startswith(f"{param} must be a numeric id")
    assert no_nas == []


# ── Share allow-list (QNAP_ALLOWED_SHARES) ────────────────────────

ALLOW_LIST_REFUSED = "must be in a share listed in QNAP_ALLOWED_SHARES"
PATH_PARAMS = {"path", "image_path"}
PATH_TOOLS = sorted(t.name for t in _tools() if PATH_PARAMS & set(_params(t)))


def test_every_path_parameter_goes_through_the_allow_list_tests() -> None:
    """A new parameter that names a file or folder fails here until the allow-list tests cover it."""
    assert PATH_TOOLS == ["check_iso", "export_vm", "import_vm_file", "mount_iso"]
    for tool in _tools():
        for param in _params(tool):
            if any(word in param for word in ("path", "file", "folder", "dir", "share", "iso", "image")):
                assert param in PATH_PARAMS, (tool.name, param)
            assert "allow" not in param, f"{tool.name} takes {param}: the allow-list comes from the configuration only"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),  # unset: no allow-list
        ("", None),
        (" , ,, ", None),  # only blank entries: no allow-list
        ("ISO,VM-Exports", {"ISO", "VM-Exports"}),
        (" ISO ,, VM-Exports ,", {"ISO", "VM-Exports"}),  # blank entries and surrounding spaces ignored
        ("ISO,app_volume", {"ISO", "app_volume"}),
        ("My Share", {"My Share"}),  # a space inside a name is kept
    ],
)
def test_load_allowed_shares(monkeypatch: pytest.MonkeyPatch, value: str | None, expected: set[str] | None) -> None:
    if value is not None:
        monkeypatch.setenv("QNAP_ALLOWED_SHARES", value)
    result = load_allowed_shares()
    assert result == (None if expected is None else frozenset(expected))


def test_allowed_shares_from_env_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("QNAP_ALLOWED_SHARES=ISO,VM-Exports\n")
    monkeypatch.setenv("ENV_FILE", str(env_file))
    monkeypatch.setenv("QNAP_ALLOWED_SHARES", "")  # empty: the file fills it in (and monkeypatch restores it)
    assert load_allowed_shares() == frozenset({"ISO", "VM-Exports"})


LISTED = frozenset({"ISO", "VM-Exports"})


@pytest.mark.parametrize(
    ("allowed", "path", "ok"),
    [
        (None, "shared://Anything/x.iso", True),
        (None, "app_volume://Application Volume/vm/disk.qcow2", True),
        (LISTED, "shared://ISO/ubuntu-24.04.iso", True),
        (LISTED, "shared://ISO/", True),
        (LISTED, "shared://ISO", True),
        (LISTED, "shared://VM-Exports/web-01/", True),
        (LISTED, "shared://ISO/a%20b.iso", True),  # encoding after the share is fine
        (LISTED, "shared://Public/x.iso", False),
        (LISTED, "shared://iso/x.iso", False),  # case-sensitive
        (LISTED, "shared://ISO2/x.iso", False),
        (LISTED, "shared://IS/x.iso", False),
        (LISTED, "shared://VM-Exports-old/x", False),
        (LISTED, "app_volume://Application Volume/vm/disk.qcow2", False),  # not listed
        (LISTED | {"app_volume"}, "app_volume://Application Volume/vm/disk.qcow2", True),
        (LISTED, "shared://app_volume/x", False),
        (LISTED, "shared://IS%4F/x.iso", False),  # decodes to ISO, but is not given as ISO
        (LISTED, "shared://ISO%2Fx.iso", False),  # the share would be "ISO/x.iso" decoded
        (LISTED, "shared://ＩＳＯ/x.iso", False),  # fullwidth: NFKC makes it ISO
        (frozenset({"ＩＳＯ"}), "shared://ＩＳＯ/x.iso", False),  # listed, but its NFKC form is another share
        (frozenset({"%49SO"}), "shared://%49SO/x.iso", False),  # listed, but it decodes to another share
    ],
)
def test_share_allowed(allowed: frozenset[str] | None, path: str, ok: bool) -> None:
    assert validate.nas_path(path, "path") == path  # every case passes the path rules first
    if ok:
        assert validate.share_allowed(path, "path", allowed) == path
    else:
        with pytest.raises(validate.InvalidArgument) as excinfo:
            validate.share_allowed(path, "image_path", allowed)
        assert str(excinfo.value) == f"image_path {ALLOW_LIST_REFUSED}"  # fixed: the path is not repeated


@pytest.mark.parametrize("confirm", [True, False])
@pytest.mark.parametrize("tool_name", PATH_TOOLS)
async def test_allow_list_refuses_other_shares_over_mcp(
    tool_name: str, confirm: bool, no_nas: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QNAP_ALLOWED_SHARES", "Other, More")
    tool = server.mcp._tool_manager.get_tool(tool_name)
    assert tool is not None
    args = _valid_args(tool, confirm)
    async with create_connected_server_and_client_session(server.mcp._mcp_server) as session:
        result = await session.call_tool(tool_name, args)
    assert result.isError is True
    text = _text(result)
    assert ALLOW_LIST_REFUSED in text
    for param in PATH_PARAMS & set(args):
        assert args[param] not in text and "shared://" not in text
    # no_nas: nothing reached the NAS, not even a preview's worth


@pytest.mark.parametrize("tool_name", PATH_TOOLS)
async def test_allow_list_lets_listed_shares_through(
    tool_name: str, nas: list[tuple[str, str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QNAP_ALLOWED_SHARES", " VMs, ,ISO,")
    tool = server.mcp._tool_manager.get_tool(tool_name)
    assert tool is not None
    async with create_connected_server_and_client_session(server.mcp._mcp_server) as session:
        result = await session.call_tool(tool_name, _valid_args(tool))
    assert result.isError is False, _text(result)
    assert [(method, path) for method, path, _ in nas] == EXPECTED_REQUESTS[tool_name]


async def test_allow_list_covers_app_volume_paths(no_nas: list[httpx.Request], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QNAP_ALLOWED_SHARES", "ISO")
    with pytest.raises(ToolError, match=f"^path {ALLOW_LIST_REFUSED}$"):
        await server.check_iso(path="app_volume://Application Volume/")
    monkeypatch.setenv("QNAP_ALLOWED_SHARES", "ISO,app_volume")
    preview = json.loads(await server.export_vm(vm_id="7", path="app_volume://Application Volume/exports/"))
    assert preview["path"] == "app_volume://Application Volume/exports/"
