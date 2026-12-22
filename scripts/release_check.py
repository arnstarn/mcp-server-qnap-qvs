"""Read-only release check against a real NAS: one login, no changes.

Run it before a release, with the release commit installed and the usual environment
(QNAP_HOST, QNAP_PORT, QNAP_USERNAME, QNAP_PASSWORD, and QNAP_CA_FILE or QNAP_TLS_FINGERPRINT):

    uv run --with "git+https://github.com/arnstarn/mcp-server-qnap-qvs@<commit>" python -I scripts/release_check.py

It logs in once, calls three read-only tools through an in-memory MCP session, reads the
QTS sysinfo with the session id sent only as a cookie, logs out, and confirms the old QTS
session is refused afterwards. It stops at the first failure and makes no second login.
It prints only step names, statuses and counts: no NAS data, ids, cookies or secrets.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult, TextContent

from mcp_server_qnap_qvs import __version__, server


def report(step: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {step}{('  ' + detail) if detail else ''}", flush=True)
    if not ok:
        raise SystemExit(1)


def text_of(result: CallToolResult) -> str:
    return "\n".join(c.text for c in result.content if isinstance(c, TextContent))


async def main() -> None:
    print(f"mcp-server-qnap-qvs {__version__}: read-only release check", flush=True)

    async with create_connected_server_and_client_session(server.mcp._mcp_server) as session:
        tools = (await session.list_tools()).tools
        read_only = [t for t in tools if t.annotations and t.annotations.readOnlyHint]
        report("tools listed", len(tools) == 34, f"{len(tools)} tools, {len(read_only)} read-only")

        # The first call logs in (QTS POST, then the QVS session check).
        result = await session.call_tool("get_overview", {})
        if result.isError:
            report("get_overview (first login)", False, text_of(result)[:200])
        overview: dict[str, Any] = json.loads(text_of(result))
        report("get_overview (first login)", True, f"keys: {sorted(overview)[:8]}")

        result = await session.call_tool("list_vms", {})
        if result.isError:
            report("list_vms", False, text_of(result)[:200])
        vms = json.loads(text_of(result)).get("data", [])
        report("list_vms", True, f"{len(vms)} VMs")

        if vms:
            result = await session.call_tool("list_snapshots", {"vm_id": str(vms[0]["id"])})
            ok = not result.isError
            report("list_snapshots (first VM)", ok, "" if ok else text_of(result)[:200])
        else:
            print("SKIP  list_snapshots (no VMs)", flush=True)

    client = server._client
    report("client logged in", client is not None)
    assert client is not None
    old_sid = client._cookie("NAS_SID")
    report("QTS session cookie held", bool(old_sid))

    # Does QTS sysinfo accept the session id as a cookie, so it can leave the URL? (Informational.)
    http = await client._http()
    response = await http.get("/cgi-bin/management/manaRequest.cgi", params={"subfunc": "sysinfo"})
    cookie_only = response.status_code == 200 and "<cpu_usage>" in response.text.lower()
    has_data = "yes" if cookie_only else "no"
    print(f"INFO  sysinfo with the sid as a cookie only: HTTP {response.status_code}, data {has_data}", flush=True)

    # Log out (the client's own close), then show that the old QTS session no longer works.
    await client.__aexit__(None, None, None)
    report("logout", client._client is None)

    verify = await client._tls_verify()
    async with httpx.AsyncClient(base_url=client._config.base_url, verify=verify, timeout=30.0) as probe:
        probe.cookies.set("NAS_SID", old_sid or "")
        check = await probe.get("/qvs/auth/check")
        try:
            body = check.json()
            status = body.get("status") if isinstance(body, dict) else None
        except ValueError:
            status = None
        # QVS answers a session it no longer accepts with status 1 (FAILURE) on /qvs/auth/check, or 5
        # (permission denied) elsewhere; 401/403 are also clear refusals. 0 and 8 mean accepted.
        refused = check.status_code in (401, 403) or (check.status_code == 200 and status in (1, 5))
        accepted = check.status_code == 200 and status in (0, 8)
        if accepted:
            # The old session still works: end it before failing, so the check leaves nothing open.
            csrf = probe.cookies.get("csrftoken")
            headers = {"Referer": f"{client._config.base_url}/qvs/"}
            if csrf:
                headers["X-CSRFToken"] = csrf
            try:
                await probe.post("/qvs/auth/logout", headers=headers)
            except httpx.HTTPError:
                pass
    step = "old QTS session refused after logout"
    detail = f"HTTP {check.status_code}, status {status}"
    if refused:
        report(step, True, detail)
    elif accepted:
        report(step, False, f"{detail} (still accepted; probe session logged out)")
    else:
        report(step, False, f"{detail} (inconclusive: expected HTTP 401/403 or status 1 or 5)")
    print("DONE  all checks passed", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
