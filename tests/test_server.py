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
        if "DESTRUCTIVE" in desc:
            param_names = [p.get("name", k) for k, p in (tool.parameters or {}).get("properties", {}).items()]
            assert "confirm" in param_names, f"Tool {tool.name} is DESTRUCTIVE but has no confirm param"
