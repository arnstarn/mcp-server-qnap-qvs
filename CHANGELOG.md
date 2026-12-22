# Changelog

## 0.9.3 — security release

Upgrade from any earlier version. See the security advisory for 0.9.2 and earlier.

### Security
- **Every tool argument is checked before any preview or request.**
  - ids are positive whole numbers with no leading zero;
  - paths must start with `shared://` or `app_volume://` and are checked after decoding;
  - names and descriptions use allow-lists with length limits;
  - numbers are bounded.
  One helper builds every API path from encoded numeric segments. Before, an id such as `7/forceshutdown?x=` could steer a request past the `confirm` preview.
- **Removed `download_iso`, `install_guest_agent_ssh` and `install_guest_agent_virsh`.** They ran `wget`, or shell commands over SSH, on the machine running the server.
- **Removed the QNAP app package (QPKG) and the web configuration page** (`mcp-qvs-config-ui`). The QPKG stored the NAS administrator password in a `.env` file with default permissions, and it replaced `/etc/app_proxy.conf`. If you installed it, see the advisory.
- **TLS verification is always on.**
  - For self-signed NAS certificates, use `QNAP_CA_FILE` or `QNAP_TLS_FINGERPRINT` (a SHA-256 pin, checked before anything is sent).
  - `QNAP_VERIFY_SSL=false` now stops the server.
- **New login.** The QTS login uses POST, so the password is no longer in a URL. The server then signs in to Virtualization Station through the QTS session. It no longer calls `/qvs/auth/login`, which on QVS 4.2 always fails for non-`admin` users and was logged as a failed login.
- **Login hygiene.** The QTS login no longer asks to be remembered (`remme`), and a returned `qtoken` is never kept. The client logs out when it closes and before logging in again, sending the session id only as a cookie.
- **One login pause for all processes.** After a refused login, every server process on the machine waits 15 minutes before trying again, to stay clear of QNAP's IP block. A lock stops several processes from trying at the same moment.
- **Clean errors and logs.**
  - Errors are fixed texts, with no URLs, response bodies, session ids or passwords.
  - Tool failures are flagged as errors.
  - Query strings are removed from HTTP library log lines.
  - Any unexpected failure reads "QVS returned an unexpected response".
- **Remote (SSE) mode:** the bearer token is compared in constant time.
- **Container image.** The base image is pinned by digest, and the server runs as uid 10001.

### Changed
- The NAS account must be in the QTS administrators group, without 2-step verification. QVS 4.2 signs such users in from their QTS session.
- Tools carry MCP annotations (read-only, destructive).
- An optional `QNAP_ALLOWED_SHARES` limits which shares path arguments may use.
- An expired session is renewed once and the call retried once.
- Write tools are tested against a mocked NAS. Only read-only tools are checked against a real NAS before release.
- 34 tools (the README used to say 39).
- From this release on, PyPI releases are published only through trusted publishing (GitHub OIDC), with no API token.
