"""MCP server for QNAP Virtualization Station (QVS).

Provides tools to manage virtual machines, snapshots, and disks on a QNAP NAS
running Virtualization Station via its REST API.

Tested on: QTS 5.x with Virtualization Station 3.x+
"""

from __future__ import annotations

import functools
import json
import logging
import os
import secrets
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any, TypeVar

from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import StrictInt

from . import validate
from .config import QVSConfig, load_allowed_shares, load_tls_settings
from .qvs_client import QVSClient, QVSError

logger = logging.getLogger(__name__)


class BearerTokenVerifier:
    """Simple Bearer token verifier for SSE mode.

    Reads the expected token from MCP_AUTH_TOKEN env var. If not set,
    generates a random token and prints it on startup.
    """

    def __init__(self) -> None:
        self.token = os.environ.get("MCP_AUTH_TOKEN", "")
        if not self.token:
            self.token = secrets.token_urlsafe(48)
            self._generated = True
        else:
            self._generated = False

    async def verify_token(self, token: str) -> AccessToken | None:
        if secrets.compare_digest(token.encode("utf-8"), self.token.encode("utf-8")):
            return AccessToken(
                token=token,
                client_id="mcp-client",
                scopes=["qvs:read", "qvs:write"],
            )
        return None

    def log_token(self) -> None:
        if self._generated:
            masked = self.token[:4] + "••••" + self.token[-4:] if len(self.token) > 8 else "••••"
            logger.info("Generated auth token: %s (view full token in config UI)", masked)
            logger.info("Set MCP_AUTH_TOKEN env var to use a fixed token instead")
        else:
            logger.info("Using auth token from MCP_AUTH_TOKEN env var")


def _build_mcp() -> tuple[FastMCP, BearerTokenVerifier | None]:
    """Build the FastMCP instance with transport-aware settings."""
    # Load env file early so MCP_AUTH_TOKEN is available
    from .config import _load_env_file
    _load_env_file()

    transport = os.environ.get("MCP_TRANSPORT", "stdio").lower()
    if transport == "sse":
        host = os.environ.get("MCP_HOST", "0.0.0.0")
        port = int(os.environ.get("MCP_PORT", "8445"))
        verifier = BearerTokenVerifier()
        base_url = f"http://{host}:{port}"
        auth = AuthSettings(
            issuer_url=base_url,  # type: ignore[arg-type]
            resource_server_url=base_url,  # type: ignore[arg-type]
        )
        return FastMCP(
            "qnap-qvs", host=host, port=port,
            auth=auth, token_verifier=verifier,
        ), verifier
    return FastMCP("qnap-qvs"), None


mcp, _token_verifier = _build_mcp()

_client: QVSClient | None = None


async def _get_client() -> QVSClient:
    """Lazy-initialize and return the QVS client singleton."""
    global _client
    if _client is None:
        try:
            config = QVSConfig()
        except ValueError as e:
            # Config messages are fixed texts naming the setting; they hold no secret.
            raise QVSError(f"Configuration error: {e}") from None
        _client = QVSClient(config)
        await _client.__aenter__()
    return _client


UNEXPECTED_RESPONSE = "QVS returned an unexpected response"

_F = TypeVar("_F", bound=Callable[..., Awaitable[Any]])


def _safe(fn: _F) -> _F:
    """Let only clean errors leave a tool.

    ToolError passes through, QVSError (already a fixed text) becomes a ToolError, and anything
    else (a parser error, a missing key in a NAS reply) becomes one fixed text. The original
    exception's text can quote NAS output, so it is logged by type name only.
    """

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except ToolError:
            raise
        except QVSError as e:
            raise ToolError(str(e)) from None
        except Exception as e:
            logger.debug("tool %s failed: %s", fn.__name__, type(e).__name__)
            raise ToolError(UNEXPECTED_RESPONSE) from None

    return wrapper  # type: ignore[return-value]


def _tool(title: str, *, read_only: bool = False, destructive: bool | None = None) -> Callable[[_F], _F]:
    """Register a tool, wrapped by _safe, with a title and MCP tool annotations.

    Every tool talks only to the one NAS in the configuration, so openWorldHint is False. A
    read-only tool (read_only=True) is also idempotent; every other tool must say whether it can
    destroy or disrupt something (destructive=True or False). MCP clients use these hints to decide
    when to ask the user before a call; the confirm=true preview is no such approval, because the
    model sets it itself.
    """
    if read_only == (destructive is not None):
        raise ValueError("a tool is either read_only=True or says destructive=True/False")  # a bug here
    annotations = ToolAnnotations(
        title=title,
        readOnlyHint=read_only,
        destructiveHint=bool(destructive),
        idempotentHint=True if read_only else None,
        openWorldHint=False,
    )

    def register(fn: _F) -> _F:
        mcp.tool(title=title, annotations=annotations)(_safe(fn))
        return fn

    return register


def _json(data: object) -> str:
    return json.dumps(data, indent=2, default=str)


@contextmanager
def _checked_arguments() -> Iterator[None]:
    """Turn a failed argument check (validate.InvalidArgument) into a ToolError.

    Every tool checks all its arguments in this block first: before the confirm preview
    and before any request, so a bad value reaches neither the NAS nor a preview. The
    message is the check's fixed text, which names the parameter but never repeats the
    value. Numbers are declared StrictInt, so the MCP layer passes only real integers
    (no strings such as " 7" or "1e3", no booleans) to these checks.
    """
    try:
        yield
    except validate.InvalidArgument as e:
        raise ToolError(str(e)) from None


def _nas_path(value: str, param: str) -> str:
    """validate.nas_path, then the share allow-list if QNAP_ALLOWED_SHARES is set.

    Every path argument of every tool goes through here. The allow-list comes from the
    environment or ENV_FILE only, never from a tool argument.
    """
    path = validate.nas_path(value, param)
    return validate.share_allowed(path, param, load_allowed_shares())


# ── Read-Only Tools ───────────────────────────────────────────────


@_tool("List VMs", read_only=True)
async def list_vms() -> str:
    """List all virtual machines on the QNAP NAS with their status.

    Returns VM names, IDs, states (running/stopped/suspended), and basic resource info.
    """
    try:
        client = await _get_client()
        result = await client.list_vms()
        return _json(result)
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("Get VM details", read_only=True)
async def get_vm(vm_id: str) -> str:
    """Get detailed information about a specific virtual machine.

    Args:
        vm_id: The VM identifier (numeric ID from list_vms)
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
    try:
        client = await _get_client()
        result = await client.get_vm(vm_id)
        return _json(result)
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("Get VM states", read_only=True)
async def get_vm_states() -> str:
    """Get a lightweight status overview of all VMs.

    Faster than list_vms — returns only VM IDs and their current state
    (running, stopped, suspended, etc.).
    """
    try:
        client = await _get_client()
        result = await client.get_vm_states()
        return _json(result)
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("Get VM IP addresses", read_only=True)
async def get_vm_ips(vm_id: str) -> str:
    """Get the IP addresses assigned to a virtual machine.

    Requires the QEMU guest agent to be installed and running inside the VM.
    Install it with: sudo apt install qemu-guest-agent && sudo systemctl enable --now qemu-guest-agent

    Args:
        vm_id: The VM identifier
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
    try:
        client = await _get_client()
        result = await client.get_vm_ips(vm_id)
        status = result.get("status", 0)
        if status == 241:
            return _json({
                "error": "QEMU guest agent is not installed or not running in this VM.",
                "hint": "Install it inside the VM: sudo apt install qemu-guest-agent "
                "&& sudo systemctl enable --now qemu-guest-agent",
                "status": status,
            })
        if status == 240:
            return _json({
                "error": "VM is not running. Start the VM first to retrieve IP addresses.",
                "status": status,
            })
        return _json(result)
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("List VM disks", read_only=True)
async def list_vm_disks(vm_id: str) -> str:
    """List all disks attached to a virtual machine.

    Args:
        vm_id: The VM identifier
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
    try:
        client = await _get_client()
        result = await client.list_vm_disks(vm_id)
        return _json(result)
    except QVSError as e:
        raise ToolError(str(e)) from None


# ── VM Hardware Info Tools ────────────────────────────────────────


@_tool("Get VM network adapters", read_only=True)
async def get_vm_adapters(vm_id: str) -> str:
    """Get network adapters for a virtual machine.

    Returns MAC addresses, bridge assignments, NIC model (virtio/e1000), and queue config.

    Args:
        vm_id: The VM identifier
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
    try:
        client = await _get_client()
        result = await client.get_vm_adapters(vm_id)
        return _json(result)
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("Get VM console (VNC) info", read_only=True)
async def get_vm_graphics(vm_id: str) -> str:
    """Get graphics/VNC console info for a virtual machine.

    Returns VNC port, type, and whether password protection is enabled.

    Args:
        vm_id: The VM identifier
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
    try:
        client = await _get_client()
        result = await client.get_vm_graphics(vm_id)
        return _json(result)
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("Get VM CD-ROM drives", read_only=True)
async def get_vm_cdroms(vm_id: str) -> str:
    """Get CD-ROM drives and mounted ISOs for a virtual machine.

    Args:
        vm_id: The VM identifier
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
    try:
        client = await _get_client()
        result = await client.get_vm_cdroms(vm_id)
        return _json(result)
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("Get VM USB devices", read_only=True)
async def get_vm_usbs(vm_id: str) -> str:
    """Get USB passthrough devices attached to a virtual machine.

    Args:
        vm_id: The VM identifier
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
    try:
        client = await _get_client()
        result = await client.get_vm_usbs(vm_id)
        return _json(result)
    except QVSError as e:
        raise ToolError(str(e)) from None


# ── Images / ISOs ────────────────────────────────────────────────


@_tool("List ISO images", read_only=True)
async def list_images() -> str:
    """List ISO images available on the QNAP NAS for mounting to VMs."""
    try:
        client = await _get_client()
        result = await client.list_images()
        return _json(result)
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("Scan a folder for ISO files", read_only=True)
async def check_iso(path: str = "shared://ISO/") -> str:
    """Scan a shared folder for available ISO files.

    Returns a list of ISO files found at the specified path.
    Common paths: 'shared://ISO/', 'shared://VMs/', 'shared://Public/'.

    Args:
        path: Folder to scan, starting with shared:// or app_volume:// (default: shared://ISO/)
    """
    with _checked_arguments():
        path = _nas_path(path, "path")
    try:
        client = await _get_client()
        result = await client.check_iso(path)
        return _json(result)
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("Import VM from file", destructive=True)
async def import_vm_file(
    path: str,
    name: str = "",
    confirm: bool = False,
) -> str:
    """DESTRUCTIVE: Import a virtual machine from an OVA/OVF file on the NAS.

    The file must already be on a NAS shared folder. Use the QVS shared path
    format: 'shared://VMs/myvm.ova' or 'shared://Public/exported-vm.ovf'.

    Args:
        path: Path to the OVA/OVF file on the NAS (shared:// or app_volume:// format)
        name: Optional name for the imported VM (1-32 characters: letters, digits, space, _ . -)
        confirm: Must be true to execute. Returns a preview otherwise.
    """
    with _checked_arguments():
        path = _nas_path(path, "path")
        name = validate.name(name, "name", optional=True)
    if not confirm:
        return _json({
            "warning": (
                f"This will import a VM from '{path}'. "
                "Set confirm=true to proceed."
            ),
            "action": "import_vm",
            "path": path,
            "name": name or "(from file)",
        })

    try:
        client = await _get_client()
        fields: dict = {"path": path}
        if name:
            fields["name"] = name
        result = await client.import_vm(**fields)
        return _json({"action": "import_vm", "path": path, "result": result})
    except QVSError as e:
        raise ToolError(str(e)) from None


# ── Logs ─────────────────────────────────────────────────────────


@_tool("Get Virtualization Station logs", read_only=True)
async def get_qvs_logs(limit: StrictInt = 50, page: StrictInt = 1) -> str:
    """Get Virtualization Station event and audit logs.

    Shows VM starts, stops, resets, config changes, login events, errors, etc.

    Args:
        limit: Number of log entries to return, 1-500 (default 50)
        page: Page number for pagination, 1-100000 (default 1)
    """
    with _checked_arguments():
        limit = validate.number(limit, "limit", validate.LOG_LIMIT)
        page = validate.number(page, "page", validate.LOG_PAGE)
    try:
        client = await _get_client()
        result = await client.get_logs(limit=limit, page=page)
        return _json(result)
    except QVSError as e:
        raise ToolError(str(e)) from None


# ── Clone / Export ───────────────────────────────────────────────


@_tool("Clone VM", destructive=False)
async def clone_vm(vm_id: str, name: str, confirm: bool = False) -> str:
    """CHANGES THE NAS (confirm=true): Clone a virtual machine.

    Creates a full copy of the VM with a new name. The source VM should
    ideally be stopped for a consistent clone.

    Args:
        vm_id: The source VM identifier
        name: Name for the cloned VM (1-32 characters: letters, digits, space, _ . -)
        confirm: Must be true to execute. Returns a preview otherwise.
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
        name = validate.name(name, "name")
    if not confirm:
        return _json({
            "warning": f"This will clone VM {vm_id} as '{name}'. Set confirm=true to proceed.",
            "action": "clone_vm",
            "vm_id": vm_id,
            "clone_name": name,
        })
    try:
        client = await _get_client()
        result = await client.clone_vm(vm_id, name)
        return _json({"action": "clone_vm", "vm_id": vm_id, "clone_name": name, "result": result})
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("Export VM", destructive=True)
async def export_vm(vm_id: str, path: str, confirm: bool = False) -> str:
    """DESTRUCTIVE: Export a virtual machine to a path on the NAS.

    Exports the VM disk images and configuration to the specified shared folder path.

    Args:
        vm_id: The VM identifier
        path: Destination path on the NAS, shared:// or app_volume:// (e.g. 'shared://VMs/exports/')
        confirm: Must be true to execute. Returns a preview otherwise.
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
        path = _nas_path(path, "path")
    if not confirm:
        return _json({
            "warning": f"This will export VM {vm_id} to '{path}'. Set confirm=true to proceed.",
            "action": "export_vm",
            "vm_id": vm_id,
            "path": path,
        })
    try:
        client = await _get_client()
        result = await client.export_vm(vm_id, path)
        return _json({"action": "export_vm", "vm_id": vm_id, "path": path, "result": result})
    except QVSError as e:
        raise ToolError(str(e)) from None


# ── VM Create / Update / Delete ───────────────────────────────────


@_tool("Create VM", destructive=False)
async def create_vm(
    name: str,
    cores: StrictInt = 2,
    memory_mb: StrictInt = 2048,
    disk_size_gb: StrictInt = 20,
    os_type: str = "ubuntujammy",
    bios: str = "ovmf",
    auto_start: str = "off",
    confirm: bool = False,
) -> str:
    """CHANGES THE NAS (confirm=true): Create a new virtual machine.

    Creates a VM with the specified resources. os_type is one of:
    ubuntujammy, ubuntunoble, debian12, centos9, win11, win2022, generic.

    BIOS options: 'ovmf' (UEFI, recommended) or 'seabios' (legacy).

    Args:
        name: Name for the new VM (1-32 characters: letters, digits, space, _ . -)
        cores: Number of vCPU cores, 1-64 (default 2)
        memory_mb: Memory in MB, 128-1048576 (default 2048)
        disk_size_gb: Disk size in GB, 1-65536 (default 20)
        os_type: Guest OS type (default ubuntujammy)
        bios: BIOS type — 'ovmf' (UEFI) or 'seabios' (legacy). Default ovmf.
        auto_start: Auto-start policy — 'on', 'off', or 'last'. Default off.
        confirm: Must be true to execute. Returns a preview otherwise.
    """
    with _checked_arguments():
        name = validate.name(name, "name")
        cores = validate.number(cores, "cores", validate.CORES)
        memory_mb = validate.number(memory_mb, "memory_mb", validate.MEMORY_MB)
        disk_size_gb = validate.number(disk_size_gb, "disk_size_gb", validate.DISK_GB)
        os_type = validate.choice(os_type, "os_type", validate.OS_TYPES)
        bios = validate.choice(bios, "bios", validate.BIOS_TYPES)
        auto_start = validate.choice(auto_start, "auto_start", validate.AUTO_START)
    memory = memory_mb * 1024 * 1024
    disk_size = disk_size_gb * 1024 * 1024 * 1024

    if not confirm:
        return _json({
            "warning": (
                f"This will create a new VM '{name}' with {cores} cores, "
                f"{memory_mb}MB RAM, {disk_size_gb}GB disk, OS type '{os_type}'. "
                "Set confirm=true to proceed."
            ),
            "action": "create_vm",
            "name": name,
            "cores": cores,
            "memory_mb": memory_mb,
            "disk_size_gb": disk_size_gb,
            "os_type": os_type,
            "bios": bios,
        })
    try:
        client = await _get_client()
        result = await client.create_vm(
            name=name,
            cores=cores,
            memory=memory,
            os_type=os_type,
            bios=bios,
            auto_start=auto_start,
            arch="x86",
            cpu_model="Opteron_G2",
            video_type="qxl",
            boot_order="hd",
            usb="3",
            disks=[{
                "size": disk_size,
                "format": "qcow2",
                "bus": "virtio",
                "cache": "writeback",
            }],
            adapters=[{
                "model": "virtio",
                "type": "bridge",
                "bridge": "qvs0",
            }],
        )
        return _json({"action": "create_vm", "name": name, "result": result})
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("Update VM settings", destructive=True)
async def update_vm(
    vm_id: str,
    name: str = "",
    cores: StrictInt = 0,
    memory_mb: StrictInt = 0,
    description: str = "",
    auto_start: str = "",
    auto_start_delay: StrictInt = -1,
    confirm: bool = False,
) -> str:
    """DESTRUCTIVE: Update virtual machine settings.

    The VM should be stopped before changing CPU or memory. Only non-empty/non-zero
    fields are applied — omit fields you don't want to change.

    Args:
        vm_id: The VM identifier
        name: New VM name, 1-32 characters: letters, digits, space, _ . - (leave empty to keep current)
        cores: Number of vCPU cores, 1-64 (0 to keep current)
        memory_mb: Memory in MB, 128-1048576 (0 to keep current)
        description: New description, up to 512 characters: letters, digits, space, _ . - , : ( )
            (leave empty to keep current)
        auto_start: Auto-start policy: 'on', 'off', or 'last' (leave empty to keep current)
        auto_start_delay: Auto-start delay in seconds, 0-3600 (-1 to keep current)
        confirm: Must be true to execute. Returns a preview otherwise.
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
        name = validate.name(name, "name", optional=True)
        cores = validate.number(cores, "cores", validate.CORES, keep=0)
        memory_mb = validate.number(memory_mb, "memory_mb", validate.MEMORY_MB, keep=0)
        description = validate.description(description, "description")
        auto_start = validate.choice(auto_start, "auto_start", validate.AUTO_START, optional=True)
        auto_start_delay = validate.number(auto_start_delay, "auto_start_delay", validate.AUTO_START_DELAY_S, keep=-1)
    fields: dict = {}
    if name:
        fields["name"] = name
    if cores > 0:
        fields["cores"] = cores
    if memory_mb > 0:
        fields["memory"] = memory_mb * 1024 * 1024
    if description:
        fields["description"] = description
    if auto_start:
        fields["auto_start"] = auto_start
    if auto_start_delay >= 0:
        fields["auto_start_delay"] = auto_start_delay

    if not fields:
        return _json({"error": "No fields to update. Provide at least one field to change."})

    if not confirm:
        return _json({
            "warning": f"This will update VM {vm_id} with: {fields}. Set confirm=true to proceed.",
            "action": "update_vm",
            "vm_id": vm_id,
            "changes": fields,
        })
    try:
        client = await _get_client()
        result = await client.update_vm(vm_id, **fields)
        return _json({"action": "update_vm", "vm_id": vm_id, "changes": fields, "result": result})
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("Delete VM", destructive=True)
async def delete_vm(vm_id: str, confirm: bool = False) -> str:
    """DESTRUCTIVE: Permanently delete a virtual machine and its disk images.

    This cannot be undone. The VM must be stopped first.

    Args:
        vm_id: The VM identifier
        confirm: Must be true to execute. Returns a preview otherwise.
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
    if not confirm:
        return _json({
            "warning": f"This will PERMANENTLY DELETE VM {vm_id} and all its disks. Set confirm=true to proceed.",
            "action": "delete_vm",
            "vm_id": vm_id,
        })
    try:
        client = await _get_client()
        result = await client.delete_vm(vm_id)
        return _json({"action": "delete_vm", "vm_id": vm_id, "result": result})
    except QVSError as e:
        raise ToolError(str(e)) from None


# ── Disk Update / Delete ─────────────────────────────────────────


@_tool("Resize VM disk", destructive=True)
async def resize_disk(vm_id: str, disk_id: str, size_gb: StrictInt, confirm: bool = False) -> str:
    """DESTRUCTIVE: Resize a virtual disk (expand only).

    The VM should be stopped. Disks can only be expanded, not shrunk.

    Args:
        vm_id: The VM identifier
        disk_id: The disk identifier (from list_vm_disks)
        size_gb: New disk size in GB, 1-65536
        confirm: Must be true to execute. Returns a preview otherwise.
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
        disk_id = validate.object_id(disk_id, "disk_id")
        size_gb = validate.number(size_gb, "size_gb", validate.DISK_GB)
    if not confirm:
        return _json({
            "warning": f"This will resize disk {disk_id} on VM {vm_id} to {size_gb}GB. Set confirm=true to proceed.",
            "action": "resize_disk",
            "vm_id": vm_id,
            "disk_id": disk_id,
            "size_gb": size_gb,
        })
    try:
        client = await _get_client()
        result = await client.update_disk(vm_id, disk_id, size=size_gb * 1024 * 1024 * 1024)
        return _json({
            "action": "resize_disk", "vm_id": vm_id, "disk_id": disk_id,
            "size_gb": size_gb, "result": result,
        })
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("Delete VM disk", destructive=True)
async def delete_disk(vm_id: str, disk_id: str, confirm: bool = False) -> str:
    """DESTRUCTIVE: Remove and delete a disk from a virtual machine.

    This permanently deletes the disk image. The VM must be stopped.

    Args:
        vm_id: The VM identifier
        disk_id: The disk identifier
        confirm: Must be true to execute. Returns a preview otherwise.
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
        disk_id = validate.object_id(disk_id, "disk_id")
    if not confirm:
        return _json({
            "warning": (
                f"This will PERMANENTLY DELETE disk {disk_id} from VM {vm_id}. "
                "Set confirm=true to proceed."
            ),
            "action": "delete_disk",
            "vm_id": vm_id,
            "disk_id": disk_id,
        })
    try:
        client = await _get_client()
        result = await client.delete_disk(vm_id, disk_id)
        return _json({"action": "delete_disk", "vm_id": vm_id, "disk_id": disk_id, "result": result})
    except QVSError as e:
        raise ToolError(str(e)) from None


# ── Mount/Unmount ISO ────────────────────────────────────────────


@_tool("Mount ISO on VM", destructive=False)
async def mount_iso(vm_id: str, cdrom_id: str, image_path: str, confirm: bool = False) -> str:
    """CHANGES THE NAS (confirm=true): Mount an ISO image to a VM's CD-ROM drive.

    Args:
        vm_id: The VM identifier
        cdrom_id: The CD-ROM drive identifier (from get_vm_cdroms)
        image_path: Path to ISO on NAS, shared:// or app_volume:// (e.g. 'shared://ISOs/ubuntu.iso')
        confirm: Must be true to execute. Returns a preview otherwise.
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
        cdrom_id = validate.object_id(cdrom_id, "cdrom_id")
        image_path = _nas_path(image_path, "image_path")
    if not confirm:
        return _json({
            "warning": f"This will mount '{image_path}' to CD-ROM {cdrom_id} on VM {vm_id}. Set confirm=true.",
            "action": "mount_iso",
            "vm_id": vm_id,
            "cdrom_id": cdrom_id,
            "image_path": image_path,
        })
    try:
        client = await _get_client()
        result = await client.update_cdrom(vm_id, cdrom_id, path=image_path)
        return _json({"action": "mount_iso", "vm_id": vm_id, "result": result})
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("Eject ISO from VM", destructive=True)
async def unmount_iso(vm_id: str, cdrom_id: str, confirm: bool = False) -> str:
    """DESTRUCTIVE: Unmount/eject an ISO from a VM's CD-ROM drive.

    Args:
        vm_id: The VM identifier
        cdrom_id: The CD-ROM drive identifier
        confirm: Must be true to execute. Returns a preview otherwise.
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
        cdrom_id = validate.object_id(cdrom_id, "cdrom_id")
    if not confirm:
        return _json({
            "warning": f"This will eject the ISO from CD-ROM {cdrom_id} on VM {vm_id}. Set confirm=true.",
            "action": "unmount_iso",
            "vm_id": vm_id,
            "cdrom_id": cdrom_id,
        })
    try:
        client = await _get_client()
        result = await client.update_cdrom(vm_id, cdrom_id, path=None)
        return _json({"action": "unmount_iso", "vm_id": vm_id, "result": result})
    except QVSError as e:
        raise ToolError(str(e)) from None


# ── Analysis / Summary ───────────────────────────────────────────


@_tool("Get VM and host overview", read_only=True)
async def get_overview() -> str:
    """Get a summary dashboard of all VMs and resource usage.

    Returns: VM count, running/stopped breakdown, total vCPUs, memory,
    disk provisioned vs actual usage, per-VM summary with networking
    (adapters, MACs, IPs for running VMs).
    """
    try:
        client = await _get_client()
        result = await client.list_vms()
        vms = result.get("data", [])
        host = await client.get_host_resources()

        running = [v for v in vms if v.get("power_state") == "running"]
        stopped = [v for v in vms if v.get("power_state") == "stop"]
        other = [v for v in vms if v.get("power_state") not in ("running", "stop")]

        total_cores = sum(v.get("cores", 0) for v in vms)
        active_cores = sum(v.get("cores", 0) for v in running)
        total_mem = sum(v.get("memory", 0) for v in vms)
        active_mem = sum(v.get("memory", 0) for v in running)
        total_disk = sum(d.get("size", 0) for v in vms for d in v.get("disks", []))
        actual_disk = sum(d.get("actual_size", 0) for v in vms for d in v.get("disks", []))

        # Fetch IPs for running VMs (best-effort, requires guest agent)
        vm_ips: dict[int, list] = {}
        for v in running:
            try:
                ip_result = await client.get_vm_ips(str(v["id"]))
                if ip_result.get("status") == 0:
                    vm_ips[v["id"]] = ip_result.get("data", [])
            except QVSError:
                pass

        vm_summaries = []
        for v in vms:
            disks = v.get("disks", [])
            disk_total = sum(d.get("size", 0) for d in disks)
            disk_actual = sum(d.get("actual_size", 0) for d in disks)

            # Build network adapter summaries
            adapters = []
            for a in v.get("adapters", []):
                adapters.append({
                    "id": a.get("id"),
                    "mac": a.get("mac"),
                    "model": a.get("model"),
                    "bridge": a.get("bridge"),
                    "type": a.get("type"),
                })

            # Include IPs if available
            ips = vm_ips.get(v["id"])

            summary: dict = {
                "id": v["id"],
                "name": v["name"],
                "state": v.get("power_state"),
                "cores": v.get("cores"),
                "memory_mb": v.get("memory", 0) // 1024 // 1024,
                "os_type": v.get("os_type"),
                "auto_start": v.get("auto_start"),
                "disk_provisioned_gb": round(disk_total / 1024 / 1024 / 1024, 1),
                "disk_actual_gb": round(disk_actual / 1024 / 1024 / 1024, 1),
                "snapshots_size_gb": round(
                    sum(d.get("snapshots_size", 0) for d in disks) / 1024 / 1024 / 1024, 1
                ),
                "network": {
                    "adapters": adapters,
                    "ips": ips if ips else (
                        "VM is not running" if v.get("power_state") != "running"
                        else "QEMU guest agent not installed — run: "
                        "sudo apt install qemu-guest-agent && "
                        "sudo systemctl enable --now qemu-guest-agent"
                    ),
                },
            }
            vm_summaries.append(summary)

        # Build resource summary with host totals and utilization %
        host_threads = host.get("cpu_threads", 0)
        host_mem_mb = host.get("total_memory_mb", 0)
        host_free_mb = host.get("free_memory_mb", 0)
        alloc_mem_mb = total_mem // 1024 // 1024
        active_mem_mb = active_mem // 1024 // 1024

        resources: dict = {
            "vcpus_allocated": total_cores,
            "vcpus_active": active_cores,
            "memory_allocated_mb": alloc_mem_mb,
            "memory_active_mb": active_mem_mb,
            "disk_provisioned_gb": round(total_disk / 1024 / 1024 / 1024, 1),
            "disk_actual_gb": round(actual_disk / 1024 / 1024 / 1024, 1),
        }

        if host:
            resources["host"] = {
                "cpu_model": host.get("cpu_model"),
                "cpu_cores": host.get("cpu_cores"),
                "cpu_threads": host_threads,
                "cpu_usage_percent": host.get("cpu_usage_percent"),
                "total_memory_mb": host_mem_mb,
                "free_memory_mb": host_free_mb,
                "used_memory_mb": host_mem_mb - host_free_mb,
            }
            if host_threads > 0:
                resources["utilization"] = {
                    "vcpu_allocated_pct": round(total_cores / host_threads * 100, 1),
                    "vcpu_active_pct": round(active_cores / host_threads * 100, 1),
                }
            if host_mem_mb > 0:
                resources["utilization"] = resources.get("utilization", {})
                resources["utilization"]["memory_allocated_pct"] = round(
                    alloc_mem_mb / host_mem_mb * 100, 1
                )
                resources["utilization"]["memory_active_pct"] = round(
                    active_mem_mb / host_mem_mb * 100, 1
                )

        overview = {
            "total_vms": len(vms),
            "running": len(running),
            "stopped": len(stopped),
            "other": len(other),
            "resources": resources,
            "vms": vm_summaries,
        }
        return _json(overview)
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("Get VM shutdown progress", read_only=True)
async def get_stopping_progress() -> str:
    """Get the shutdown progress for all VMs.

    Useful during bulk shutdown operations to monitor which VMs are still stopping.
    """
    try:
        client = await _get_client()
        result = await client.get_stopping_progress()
        return _json(result)
    except QVSError as e:
        raise ToolError(str(e)) from None


# ── VM Lifecycle Tools (require confirm=true) ─────────────────────


@_tool("Start VM", destructive=False)
async def start_vm(vm_id: str) -> str:
    """Start a stopped or suspended virtual machine.

    Args:
        vm_id: The VM identifier
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
    try:
        client = await _get_client()
        result = await client.start_vm(vm_id)
        return _json({"action": "start", "vm_id": vm_id, "result": result})
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("Shut down VM", destructive=True)
async def shutdown_vm(vm_id: str, confirm: bool = False) -> str:
    """DESTRUCTIVE: Gracefully shut down a running virtual machine.

    Sends an ACPI shutdown signal to the guest OS. The VM must have guest tools
    or ACPI support for this to work. Use force_shutdown_vm if the guest is unresponsive.

    Args:
        vm_id: The VM identifier
        confirm: Must be true to execute. Returns a preview otherwise.
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
    if not confirm:
        return _json({
            "warning": f"This will gracefully shut down VM {vm_id}. Set confirm=true to proceed.",
            "action": "shutdown",
            "vm_id": vm_id,
        })
    try:
        client = await _get_client()
        result = await client.shutdown_vm(vm_id)
        return _json({"action": "shutdown", "vm_id": vm_id, "result": result})
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("Force-stop VM", destructive=True)
async def force_shutdown_vm(vm_id: str, confirm: bool = False) -> str:
    """DESTRUCTIVE: Immediately force-stop a virtual machine.

    Equivalent to pulling the power cord. May cause data loss or filesystem
    corruption in the guest. Use shutdown_vm for graceful shutdown first.

    Args:
        vm_id: The VM identifier
        confirm: Must be true to execute. Returns a preview otherwise.
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
    if not confirm:
        return _json({
            "warning": f"This will FORCE STOP VM {vm_id} immediately. Risk of data loss. Set confirm=true to proceed.",
            "action": "force_shutdown",
            "vm_id": vm_id,
        })
    try:
        client = await _get_client()
        result = await client.force_shutdown_vm(vm_id)
        return _json({"action": "force_shutdown", "vm_id": vm_id, "result": result})
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("Reset VM", destructive=True)
async def reset_vm(vm_id: str, confirm: bool = False) -> str:
    """DESTRUCTIVE: Reset (hard restart) a virtual machine.

    Equivalent to pressing the reset button. The VM is immediately restarted
    without graceful shutdown. May cause data loss.

    Args:
        vm_id: The VM identifier
        confirm: Must be true to execute. Returns a preview otherwise.
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
    if not confirm:
        return _json({
            "warning": f"This will HARD RESET VM {vm_id}. Risk of data loss. Set confirm=true to proceed.",
            "action": "reset",
            "vm_id": vm_id,
        })
    try:
        client = await _get_client()
        result = await client.reset_vm(vm_id)
        return _json({"action": "reset", "vm_id": vm_id, "result": result})
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("Suspend VM", destructive=True)
async def suspend_vm(vm_id: str) -> str:
    """Suspend a running virtual machine to memory.

    The VM state is saved and can be resumed later with resume_vm.

    Args:
        vm_id: The VM identifier
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
    try:
        client = await _get_client()
        result = await client.suspend_vm(vm_id)
        return _json({"action": "suspend", "vm_id": vm_id, "result": result})
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("Resume VM", destructive=False)
async def resume_vm(vm_id: str) -> str:
    """Resume a suspended virtual machine.

    Args:
        vm_id: The VM identifier
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
    try:
        client = await _get_client()
        result = await client.resume_vm(vm_id)
        return _json({"action": "resume", "vm_id": vm_id, "result": result})
    except QVSError as e:
        raise ToolError(str(e)) from None


# ── Snapshot Tools ────────────────────────────────────────────────


@_tool("List VM snapshots", read_only=True)
async def list_snapshots(vm_id: str) -> str:
    """List all snapshots for a virtual machine.

    Args:
        vm_id: The VM identifier
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
    try:
        client = await _get_client()
        result = await client.list_snapshots(vm_id)
        return _json(result)
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("Create VM snapshot", destructive=False)
async def create_snapshot(vm_id: str, name: str = "", confirm: bool = False) -> str:
    """CHANGES THE NAS (confirm=true): Create a snapshot of a virtual machine.

    Captures the current state of the VM including memory (if running) and disks.

    Args:
        vm_id: The VM identifier
        name: Optional name for the snapshot (1-32 characters: letters, digits, space, _ . -)
        confirm: Must be true to execute. Returns a preview otherwise.
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
        name = validate.name(name, "name", optional=True)
    if not confirm:
        return _json({
            "warning": f"This will create a snapshot of VM {vm_id}. Set confirm=true to proceed.",
            "action": "create_snapshot",
            "vm_id": vm_id,
            "name": name or "(auto-generated)",
        })
    try:
        client = await _get_client()
        result = await client.create_snapshot(vm_id, name=name or None)
        return _json({"action": "create_snapshot", "vm_id": vm_id, "result": result})
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("Revert VM to snapshot", destructive=True)
async def revert_snapshot(vm_id: str, snapshot_id: str, confirm: bool = False) -> str:
    """DESTRUCTIVE: Revert a virtual machine to a previous snapshot.

    All changes since the snapshot was taken will be lost. The VM should be
    stopped before reverting.

    Args:
        vm_id: The VM identifier
        snapshot_id: The snapshot identifier
        confirm: Must be true to execute. Returns a preview otherwise.
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
        snapshot_id = validate.object_id(snapshot_id, "snapshot_id")
    if not confirm:
        return _json({
            "warning": (
                f"This will REVERT VM {vm_id} to snapshot {snapshot_id}. "
                "All changes since will be LOST. Set confirm=true to proceed."
            ),
            "action": "revert_snapshot",
            "vm_id": vm_id,
            "snapshot_id": snapshot_id,
        })
    try:
        client = await _get_client()
        result = await client.revert_snapshot(vm_id, snapshot_id)
        return _json({"action": "revert_snapshot", "vm_id": vm_id, "snapshot_id": snapshot_id, "result": result})
    except QVSError as e:
        raise ToolError(str(e)) from None


@_tool("Delete VM snapshot", destructive=True)
async def delete_snapshot(vm_id: str, snapshot_id: str, confirm: bool = False) -> str:
    """DESTRUCTIVE: Delete a snapshot permanently.

    This cannot be undone.

    Args:
        vm_id: The VM identifier
        snapshot_id: The snapshot identifier
        confirm: Must be true to execute. Returns a preview otherwise.
    """
    with _checked_arguments():
        vm_id = validate.object_id(vm_id, "vm_id")
        snapshot_id = validate.object_id(snapshot_id, "snapshot_id")
    if not confirm:
        return _json({
            "warning": (
                f"This will PERMANENTLY DELETE snapshot {snapshot_id} from VM {vm_id}. "
                "Set confirm=true to proceed."
            ),
            "action": "delete_snapshot",
            "vm_id": vm_id,
            "snapshot_id": snapshot_id,
        })
    try:
        client = await _get_client()
        result = await client.delete_snapshot(vm_id, snapshot_id)
        return _json({"action": "delete_snapshot", "vm_id": vm_id, "snapshot_id": snapshot_id, "result": result})
    except QVSError as e:
        raise ToolError(str(e)) from None


def main() -> None:
    """Entry point for the MCP server.

    Supports two transport modes via MCP_TRANSPORT env var:
    - stdio (default): for local MCP clients (Claude Code, Claude Desktop)
    - sse: for remote MCP clients over HTTP (e.g. running on the QNAP NAS)

    SSE mode configuration:
    - MCP_TRANSPORT=sse
    - MCP_HOST=0.0.0.0 (default)
    - MCP_PORT=8445 (default)
    """
    import os

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    # httpx logs every request URL at INFO. The QTS login is a GET with the password in the
    # query string, so keep the HTTP client libraries at WARNING.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    # Refuse to start on a TLS setting that would weaken or contradict certificate checks.
    try:
        load_tls_settings()
    except ValueError as e:
        logger.error("%s", e)
        raise SystemExit(1) from None

    transport = os.environ.get("MCP_TRANSPORT", "stdio").lower()
    if transport == "sse":
        host = os.environ.get("MCP_HOST", "0.0.0.0")
        port = os.environ.get("MCP_PORT", "8445")
        ssl_cert = os.environ.get("MCP_SSL_CERT", "")
        ssl_port = os.environ.get("MCP_SSL_PORT", "8444")

        logger.info("Starting QNAP QVS MCP server (SSE on %s:%s)", host, port)
        if _token_verifier:
            _token_verifier.log_token()

        # Start HTTPS server in background if cert exists
        if ssl_cert and os.path.exists(ssl_cert):
            import threading

            def run_https() -> None:
                import asyncio

                import uvicorn

                async def serve() -> None:
                    app = mcp.sse_app()
                    config = uvicorn.Config(
                        app, host=host, port=int(ssl_port),
                        ssl_keyfile=ssl_cert, ssl_certfile=ssl_cert,
                        log_level="info",
                    )
                    server = uvicorn.Server(config)
                    await server.serve()

                asyncio.run(serve())

            t = threading.Thread(target=run_https, daemon=True)
            t.start()
            logger.info("HTTPS also available on %s:%s", host, ssl_port)

        mcp.run(transport="sse")
    else:
        logger.info("Starting QNAP QVS MCP server (stdio)")
        mcp.run()


if __name__ == "__main__":
    main()
