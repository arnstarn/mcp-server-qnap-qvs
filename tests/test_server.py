"""Tests for MCP server tool registration and safety guards."""

from mcp_server_qnap_qvs.server import mcp


def test_tools_registered():
    """Verify all expected tools are registered."""
    tools = {t.name for t in mcp._tool_manager.list_tools()}
    expected = {
        # Read
        "list_vms",
        "get_vm",
        "get_vm_states",
        "get_vm_ips",
        "list_vm_disks",
        "get_vm_adapters",
        "get_vm_graphics",
        "get_vm_cdroms",
        "get_vm_usbs",
        "list_images",
        "get_qvs_logs",
        "get_overview",
        "get_stopping_progress",
        # VM CRUD
        "create_vm",
        "update_vm",
        "delete_vm",
        "clone_vm",
        "export_vm",
        # Disk
        "resize_disk",
        "delete_disk",
        # ISO
        "mount_iso",
        "unmount_iso",
        "check_iso",
        "import_vm_file",
        # Lifecycle
        "start_vm",
        "shutdown_vm",
        "force_shutdown_vm",
        "reset_vm",
        "suspend_vm",
        "resume_vm",
        # Snapshots
        "list_snapshots",
        "create_snapshot",
        "revert_snapshot",
        "delete_snapshot",
    }
    assert expected.issubset(tools), f"Missing tools: {expected - tools}"


def test_removed_tools_absent():
    """Tools that ran wget or SSH on the server's host are gone."""
    tools = {t.name for t in mcp._tool_manager.list_tools()}
    removed = {"download_iso", "install_guest_agent_ssh", "install_guest_agent_virsh"}
    assert not (removed & tools), f"Removed tools still registered: {removed & tools}"
    assert len(tools) == 34


def test_no_subprocess_in_server():
    """No module in the package starts processes (no shell, SSH or downloads on its host)."""
    import importlib
    import inspect
    import pkgutil

    import mcp_server_qnap_qvs

    needles = (
        "subprocess", "create_subprocess", "Popen", "shell=True", "os.system", "os.popen",
        "os.exec", "os.spawn", "pty.", "sshpass", "wget",
    )
    modules = [mcp_server_qnap_qvs] + [
        importlib.import_module(info.name)
        for info in pkgutil.walk_packages(mcp_server_qnap_qvs.__path__, "mcp_server_qnap_qvs.")
    ]
    assert len(modules) >= 4
    for module in modules:
        source = inspect.getsource(module)
        for needle in needles:
            assert needle not in source, f"{needle} found in {module.__name__}"


def test_destructive_tools_have_confirm():
    """All tools marked DESTRUCTIVE must accept a confirm parameter."""
    for tool in mcp._tool_manager.list_tools():
        desc = tool.description or ""
        if "DESTRUCTIVE" in desc or "CHANGES THE NAS" in desc:
            param_names = [p.get("name", k) for k, p in (tool.parameters or {}).get("properties", {}).items()]
            assert "confirm" in param_names, f"Tool {tool.name} is DESTRUCTIVE but has no confirm param"


# MCP tool annotations: what a client may assume about each tool before calling it.
READ_ONLY_TOOLS = {
    "list_vms", "get_vm", "get_vm_states", "get_vm_ips", "list_vm_disks", "get_vm_adapters",
    "get_vm_graphics", "get_vm_cdroms", "get_vm_usbs", "list_images", "check_iso", "get_qvs_logs",
    "get_overview", "get_stopping_progress", "list_snapshots",
}
DESTRUCTIVE_TOOLS = {
    "delete_vm", "delete_disk", "delete_snapshot", "revert_snapshot", "force_shutdown_vm", "reset_vm",
    "shutdown_vm", "suspend_vm", "update_vm", "resize_disk", "import_vm_file", "export_vm", "unmount_iso",
}
NON_DESTRUCTIVE_WRITE_TOOLS = {"start_vm", "resume_vm", "create_vm", "clone_vm", "create_snapshot", "mount_iso"}


async def test_every_tool_has_annotations():
    """Checked as an MCP client sees them, over a session."""
    from mcp.shared.memory import create_connected_server_and_client_session

    async with create_connected_server_and_client_session(mcp._mcp_server) as session:
        tools = (await session.list_tools()).tools

    groups = (READ_ONLY_TOOLS, DESTRUCTIVE_TOOLS, NON_DESTRUCTIVE_WRITE_TOOLS)
    assert sum(len(g) for g in groups) == len(set().union(*groups)) == 34  # each tool in exactly one group
    assert {t.name for t in tools} == set().union(*groups)

    for tool in tools:
        hints = tool.annotations
        assert hints is not None, tool.name
        assert hints.openWorldHint is False, tool.name  # talks only to its own NAS
        assert tool.title and hints.title == tool.title, tool.name
        if tool.name in READ_ONLY_TOOLS:
            assert hints.readOnlyHint is True and hints.idempotentHint is True, tool.name
            assert hints.destructiveHint is False, tool.name
        else:
            assert hints.readOnlyHint is False, tool.name
            assert hints.destructiveHint is (tool.name in DESTRUCTIVE_TOOLS), tool.name
    assert len({t.title for t in tools}) == len(tools)  # titles tell the tools apart


def test_tool_registration_requires_a_choice():
    """A new tool must say read_only=True or destructive=True/False: no silent default."""
    import pytest

    from mcp_server_qnap_qvs.server import _tool

    for kwargs in ({}, {"read_only": True, "destructive": False}, {"read_only": True, "destructive": True}):
        with pytest.raises(ValueError):
            _tool("Title", **kwargs)
