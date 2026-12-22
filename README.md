# mcp-server-qnap-qvs

[![PyPI](https://img.shields.io/pypi/v/mcp-server-qnap-qvs)](https://pypi.org/project/mcp-server-qnap-qvs/)
[![Python](https://img.shields.io/pypi/pyversions/mcp-server-qnap-qvs)](https://pypi.org/project/mcp-server-qnap-qvs/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

MCP server for [QNAP Virtualization Station (QVS)](https://www.qnap.com/en/software/virtualization-station) — manage virtual machines, snapshots, disks, and more on your QNAP NAS via the QVS REST API.

> **Note:** This is not an official QNAP product. The QVS REST API is undocumented — this project is based on reverse-engineering the web UI and the [qnap-qvs-sdk-for-go](https://github.com/tmeckel/qnap-qvs-sdk-for-go) project.

## Prerequisites

Before you start, you need:

1. **QNAP NAS** with an x86 CPU (Intel or AMD with VT-x/AMD-V). ARM models do not support Virtualization Station.
2. **Virtualization Station** installed from the QNAP App Center.
3. **An administrator account without 2-step verification**: a QTS user in the **administrators** group, with 2-step verification turned off for that account. The server logs in to QTS with it, and Virtualization Station accepts only administrators' QTS sessions. A dedicated account for the server is a good idea.
4. **Network access** — the machine running the server needs HTTPS access to your NAS (port 443 by default).
5. **Python 3.10+** on the machine running the server.

### Optional: QEMU Guest Agent

If you want the server to report VM IP addresses (via `get_vm_ips` and `get_overview`), install the QEMU guest agent **inside each VM**:

```bash
# For Ubuntu/Debian VMs:
sudo apt install qemu-guest-agent
sudo systemctl enable --now qemu-guest-agent
```

Without the guest agent, IP-related tools will return a helpful message explaining what's needed. Everything else works without it.

## Compatibility

| Component | Tested | Expected |
|-----------|--------|----------|
| QTS | — | 5.1.0+ |
| QuTS hero | h5.2.8 | h5.1.0+ |
| Virtualization Station | 4.1.x | 3.x+ |
| NAS hardware | x86 (AMD Ryzen) | x86 with VT-x/AMD-V |

## Features

**34 tools** across 7 categories:

- **VM lifecycle** — start, shutdown, force-stop, reset, suspend, resume
- **VM management** — create, update settings (CPU, memory, name, auto-start), delete, clone, export, import
- **VM info** — details, state, IPs, adapters, graphics/VNC, CD-ROMs, USBs
- **Disk & ISO** — list disks, resize, delete, mount/unmount ISOs, scan for ISOs
- **Snapshots** — list, create, revert, delete
- **Analysis** — resource overview dashboard (host CPU/RAM utilization, per-VM summary with networking), QVS audit logs, shutdown progress
- **Safety** — all destructive operations require explicit `confirm=true`, and every argument is checked before anything reaches the NAS (see [Input rules](#input-rules))

## Install

```bash
# Via uvx (recommended)
uvx mcp-server-qnap-qvs

# Or via pip
pip install mcp-server-qnap-qvs

# Or via Docker (for remote/NAS deployment)
docker pull ghcr.io/arnstarn/mcp-server-qnap-qvs:latest
```

## How Authentication Works

There are two separate authentication layers:

### 1. Server ↔ QNAP NAS (required)

The server logs in to your NAS with a QTS account that you provide through environment variables:

| Variable | Description | Required |
|----------|-------------|----------|
| `QNAP_HOST` | NAS hostname or IP address | Yes |
| `QNAP_PORT` | HTTPS port (default: `443`) | No |
| `QNAP_USERNAME` | QTS user in the administrators group, without 2-step verification | Yes |
| `QNAP_PASSWORD` | That user's QTS password | Yes |
| `QNAP_CA_FILE` | PEM file with the NAS certificate or its CA (see [TLS](#tls)) | No |
| `QNAP_TLS_FINGERPRINT` | SHA-256 fingerprint of the NAS certificate (see [TLS](#tls)) | No |
| `QNAP_STATE_DIR` | Directory for the login pause files (see [Login pause](#login-pause)) | No |

The NAS certificate is always verified. Most QNAP devices use self-signed certificates: set `QNAP_CA_FILE` or `QNAP_TLS_FINGERPRINT` for those, as described in [TLS](#tls).

How the login works:

1. **QTS login**: `POST /cgi-bin/authLogin.cgi` with the user name and the base64-encoded password in the form body. The password is never put in a URL. QTS answers with a session id, which the server keeps as the `NAS_SID` cookie.
2. **QVS session**: Virtualization Station signs QTS administrators in from that cookie on its own. The server calls `GET /qvs/auth/check` to confirm it, and keeps the session cookies QVS sets (`sessionid`, `csrftoken`). Write calls send the `csrftoken` value as `X-CSRFToken`.

The server never calls QVS's own `/qvs/auth/login`: it accepts only the account literally named `admin`, and every other attempt is logged on the NAS as a failed login.

If QTS asks for a 2-step verification code, or QVS does not accept the QTS session (the account is not an administrator), the login fails with a message that says so. When the QVS session expires, the server logs in again once and repeats the request once.

### Login pause

QNAP blocks a source IP address after a few failed logins. So after the NAS **refuses** a login (wrong user name or password, 2-step verification required, QVS refused the session, or an HTTP 4xx answer to the login), the server makes no new login attempt for 15 minutes. Tool calls fail at once with `Not logging in again for <N>s after a refused login (...)` and do not contact the NAS. Network and TLS errors do not start a pause.

Each MCP client session starts its own server process, so the pause is kept in a file that all of them read before they log in:

- **Where**: `$QNAP_STATE_DIR` if set, else `$XDG_STATE_HOME/mcp-server-qnap-qvs`, else `~/.local/state/mcp-server-qnap-qvs`.
- **What**: one file per NAS account, named by a SHA-256 hash of `host:port:username`. It holds only the time the pause ends and a short reason code, never the password or a session id. A successful login removes it.
- **Permissions**: the directory is created with mode `0700` and the file with `0600`. If the directory or the file belongs to another user, or group or others can write to it, the server does not log in at all and says so. Fix the owner or the mode to continue.

To end a pause early after fixing the account, delete the file (or the whole directory) and start a new session.

### 2. MCP Client ↔ Server (SSE mode only)

When running in **SSE mode** (remote/Docker), the server requires a Bearer token so only authorized MCP clients can connect:

| Variable | Description | Required |
|----------|-------------|----------|
| `MCP_AUTH_TOKEN` | A secret string you choose (like a password) | No |

- **If you set `MCP_AUTH_TOKEN`**: use that same value as the Bearer token in your MCP client config.
- **If you don't set it**: the server generates a random token on startup and prints it to the log. Copy it from there.
- **Stdio mode** (local, default): no token needed — the MCP client runs the server as a local process.

## TLS

The server checks the NAS's TLS certificate before it sends anything, the login included. This cannot be turned off: `QNAP_VERIFY_SSL` was removed, and the server refuses to start if it is set to `false`. Choose how the NAS is trusted, with at most one of these settings:

| Setting | Use it when | What is checked |
|---------|-------------|-----------------|
| neither | The NAS has a certificate from a public CA (e.g. Let's Encrypt) for the name in `QNAP_HOST` | System/certifi trust store, and the hostname |
| `QNAP_CA_FILE` | You have the NAS certificate, or the CA that issued it, as a PEM file, and the certificate names `QNAP_HOST` | Only the certificates in that file, and the hostname |
| `QNAP_TLS_FINGERPRINT` | The NAS has a self-signed certificate, whatever names it carries | That exact certificate, by its SHA-256 fingerprint |

Get the NAS certificate (use your `QNAP_HOST` and `QNAP_PORT`):

```bash
openssl s_client -connect nas.example.test:443 </dev/null 2>/dev/null | openssl x509 -outform PEM > nas.pem
```

Its SHA-256 fingerprint, for `QNAP_TLS_FINGERPRINT` (colons and letter case don't matter):

```bash
openssl x509 -in nas.pem -noout -fingerprint -sha256 | cut -d= -f2
```

These commands trust whatever answers, so run them over a network you trust, ideally over SSH on the NAS itself (`-connect localhost:443`), or compare the fingerprint with the one the QTS web UI shows for its certificate. Never take it over an untrusted network.

- With `QNAP_TLS_FINGERPRINT`, the server first reads the certificate in a TLS handshake that sends no data and compares it with the fingerprint. On a match it trusts exactly that certificate for every connection, so a different certificate fails the handshake before any request is sent.
- In Docker, put the PEM file in the mounted `./config` folder and set `QNAP_CA_FILE=/config/nas.pem`.
- When the NAS certificate is renewed or replaced, update the setting: until then the server won't connect. An expired certificate is refused in every mode.
- If the NAS certificate is renewed regularly (for example by an ACME client or your own CA), use `QNAP_CA_FILE` with the issuing CA rather than a fingerprint: every renewal breaks a pin.

## Configuration

### Option A: Local Mode (stdio)

The server runs on your machine. Claude Code spawns it as a subprocess — no network, no token needed.

**Claude Code** (`~/.claude.json`):

```json
{
  "mcpServers": {
    "qnap-qvs": {
      "command": "uvx",
      "args": ["mcp-server-qnap-qvs"],
      "env": {
        "QNAP_HOST": "your-nas.local",
        "QNAP_USERNAME": "admin",
        "QNAP_PASSWORD": "your-password",
        "QNAP_TLS_FINGERPRINT": "AB:CD:EF:...:89"
      }
    }
  }
}
```

**Claude Desktop** (`claude_desktop_config.json`): same format as above.

### Option B: Remote Mode (SSE)

The server runs on the NAS (or any Docker host) and MCP clients connect over the network.

**Start the server:**

```bash
# Via Docker (recommended for NAS deployment)
docker run -d \
  -p 8445:8445 \
  -e QNAP_HOST=localhost \
  -e QNAP_USERNAME=admin \
  -e QNAP_PASSWORD=your-password \
  -e QNAP_TLS_FINGERPRINT=AB:CD:EF:...:89 \
  -e MCP_AUTH_TOKEN=your-secret-token \
  ghcr.io/arnstarn/mcp-server-qnap-qvs:latest

# Or via Docker Compose
cp .env.example .env  # Edit .env with your credentials, then: chmod 600 .env
mkdir -p config && sudo chown 10001 config  # the container runs as uid 10001, not root
docker-compose up -d

# Or directly with env vars
MCP_TRANSPORT=sse MCP_AUTH_TOKEN=your-secret-token mcp-server-qnap-qvs
```

When running on the NAS itself, set `QNAP_HOST=localhost` since the server and the API are on the same machine.

**Connect your MCP client:**

```json
{
  "mcpServers": {
    "qnap-qvs": {
      "url": "http://your-nas.local:8445/sse",
      "headers": {
        "Authorization": "Bearer your-secret-token"
      },
      "transportType": "sse"
    }
  }
}
```

### Option C: QNAP Container Station

1. Open Container Station on your QNAP NAS
2. Pull `ghcr.io/arnstarn/mcp-server-qnap-qvs:latest` or import the `docker-compose.yml`
3. Set environment variables (`QNAP_HOST=localhost`, `QNAP_USERNAME`, `QNAP_PASSWORD`, `MCP_AUTH_TOKEN`, and `QNAP_TLS_FINGERPRINT` or `QNAP_CA_FILE`: see [TLS](#tls))
4. The server runs on port 8445 — connect from any MCP client on your network

## Environment Variables Reference

| Variable | Description | Default | Used In |
|----------|-------------|---------|---------|
| `QNAP_HOST` | NAS hostname or IP | — | Both modes |
| `QNAP_PORT` | NAS HTTPS port | `443` | Both modes |
| `QNAP_USERNAME` | QTS user in the administrators group, without 2-step verification | — | Both modes |
| `QNAP_PASSWORD` | That user's QTS password | — | Both modes |
| `QNAP_CA_FILE` | PEM file to trust for the NAS certificate ([TLS](#tls)) | — | Both modes |
| `QNAP_TLS_FINGERPRINT` | SHA-256 fingerprint of the NAS certificate ([TLS](#tls)) | — | Both modes |
| `QNAP_STATE_DIR` | Directory for the login pause files ([Login pause](#login-pause)) | `~/.local/state/mcp-server-qnap-qvs` | Both modes |
| `MCP_TRANSPORT` | Transport mode: `stdio` or `sse` | `stdio` | — |
| `MCP_HOST` | SSE listen address | `0.0.0.0` | SSE only |
| `MCP_PORT` | SSE listen port | `8445` | SSE only |
| `MCP_AUTH_TOKEN` | Bearer token for SSE auth | (auto-generated) | SSE only |

## Available Tools

### Read-Only (13 tools)

| Tool | Description |
|------|-------------|
| `list_vms` | List all VMs with full details |
| `get_vm` | Get detailed info for a single VM |
| `get_vm_states` | Lightweight status overview of all VMs |
| `get_vm_ips` | Get VM IP addresses (requires QEMU guest agent in the VM) |
| `list_vm_disks` | List disks attached to a VM |
| `get_vm_adapters` | Network interfaces — MAC, model, bridge |
| `get_vm_graphics` | VNC console info — port, password status |
| `get_vm_cdroms` | CD-ROM drives and mounted ISOs |
| `get_vm_usbs` | USB passthrough devices |
| `list_images` | Available ISO images on the NAS |
| `get_qvs_logs` | QVS audit/event logs (paginated) |
| `get_overview` | Dashboard — VM count, host resources, utilization %, per-VM summary with networking |
| `get_stopping_progress` | Monitor bulk shutdown operations |

### VM Lifecycle (6 tools)

| Tool | Description | Confirm? |
|------|-------------|----------|
| `start_vm` | Start a stopped VM | No |
| `shutdown_vm` | Graceful ACPI shutdown | Yes |
| `force_shutdown_vm` | Immediate force stop | Yes |
| `reset_vm` | Hard restart | Yes |
| `suspend_vm` | Suspend to memory | No |
| `resume_vm` | Resume suspended VM | No |

### VM Management (6 tools)

| Tool | Description | Confirm? |
|------|-------------|----------|
| `create_vm` | Create a new VM with CPU, memory, disk, OS type | Yes |
| `update_vm` | Change name, CPU, memory, auto-start, description | Yes |
| `delete_vm` | Permanently destroy a VM and its disks | Yes |
| `clone_vm` | Clone a VM with a new name | Yes |
| `export_vm` | Export a VM to a NAS path | Yes |
| `import_vm_file` | Import a VM from an OVA/OVF file on the NAS | Yes |

### Disks & ISOs (5 tools)

| Tool | Description | Confirm? |
|------|-------------|----------|
| `resize_disk` | Expand a virtual disk | Yes |
| `delete_disk` | Remove and delete a disk | Yes |
| `mount_iso` | Mount an ISO to a VM's CD-ROM | Yes |
| `unmount_iso` | Eject an ISO from a VM's CD-ROM | Yes |
| `check_iso` | Scan a shared folder for available ISO files | — |

### Snapshots (4 tools)

| Tool | Description | Confirm? |
|------|-------------|----------|
| `list_snapshots` | List snapshots for a VM | — |
| `create_snapshot` | Create a VM snapshot | Yes |
| `revert_snapshot` | Revert VM to a snapshot | Yes |
| `delete_snapshot` | Delete a snapshot | Yes |

## Safety

All destructive operations require `confirm=true`. Without it, the tool returns a preview of what it would do — no changes are made. This prevents accidental VM deletions, shutdowns, or snapshot reverts.

## Input rules

Every tool checks all its arguments first, before it builds a preview or sends anything to the NAS. A value that breaks a rule is refused with an error that names the parameter; the error does not repeat the value.

| Arguments | Rule |
|-----------|------|
| `vm_id`, `disk_id`, `cdrom_id`, `snapshot_id` | A number: 1 to 12 digits `0-9` and nothing else (no spaces, signs, `/`, `?`, `#`). Get them from `list_vms`, `list_vm_disks`, `get_vm_cdroms` and `list_snapshots`. |
| `path`, `image_path` | Starts with `shared://` (e.g. `shared://ISO/ubuntu-24.04.iso`) or `app_volume://`, at most 1024 characters. No `.` or `..` folders, no `//` after the scheme, no backslash, `?`, `#`, control characters or stray `%`, also after URL-decoding. Plain paths such as `/share/ISO/x.iso` are refused. |
| `name` (VM, clone, snapshot, import) | 1 to 32 characters from `A-Z a-z 0-9`, space, `_ . -`; starts with a letter, digit or `_` and does not end with a space. Optional names may be left empty. |
| `description` | Up to 512 characters from `A-Z a-z 0-9`, space, `_ . - , : ( )`. |
| `cores`, `memory_mb`, `disk_size_gb` / `size_gb`, `limit`, `page`, `auto_start_delay` | JSON integers: 1–64, 128–1048576, 1–65536, 1–500, 1–100000, 0–3600 seconds. In `update_vm`, 0 (or -1 for the delay) still means "keep the current value". |
| `os_type`, `bios`, `auto_start` | One of `ubuntujammy`, `ubuntunoble`, `debian12`, `centos9`, `win11`, `win2022`, `generic`; `ovmf`, `seabios`; `on`, `off`, `last`. |

## Troubleshooting

### "QEMU guest agent is not installed or not running"

The `get_vm_ips` tool and the IP section of `get_overview` require the QEMU guest agent running inside the VM. Install it:

```bash
# Ubuntu/Debian
sudo apt install qemu-guest-agent && sudo systemctl enable --now qemu-guest-agent

# CentOS/RHEL
sudo yum install qemu-guest-agent && sudo systemctl enable --now qemu-guest-agent
```

All other tools work without the guest agent.

### "VM is not running"

IP addresses can only be retrieved from running VMs. Start the VM first with `start_vm`.

### Connection refused / timeout

- Verify the NAS is reachable: `curl -k https://your-nas.local:443`
- Check that Virtualization Station is installed and running in the QNAP App Center
- If using a non-default HTTPS port, set `QNAP_PORT` accordingly

### Login failed

- `QTS login failed: invalid credentials`: check the user name and password on the QNAP web UI.
- `... needs 2-step verification`: turn 2-step verification off for this account, or use another administrator account without it.
- `QVS did not accept the QTS session`: add the account to the QTS **administrators** group.
- `Not logging in again for <N>s after a refused login`: the NAS refused a login a short while ago (see [Login pause](#login-pause)). Fix the cause, then wait, or delete the pause file and start a new session.
- `Not logging in: the login pause directory or file ...`: the pause directory or file belongs to another user or can be written by others. Make it yours with mode `0700` (directory) and `0600` (file).

## Development

```bash
git clone https://github.com/arnstarn/mcp-server-qnap-qvs.git
cd mcp-server-qnap-qvs
pip install -e ".[dev]"

# Run tests
pytest

# Lint
ruff check src/ tests/

```

## API Reference

The QVS REST API is not officially documented. This project's API knowledge comes from:

- [tmeckel/qnap-qvs-sdk-for-go](https://github.com/tmeckel/qnap-qvs-sdk-for-go) — Go SDK auto-generated from QNAP's internal OpenAPI specs
- [QTS HTTP API Authentication v5.1.0](https://eu1.qnap.com/dev/QTS_HTTP_API-Authentication_v5.1.0.pdf) — Official QNAP auth docs
- Browser DevTools inspection of the Virtualization Station web UI

## License

MIT
