# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability in this project, please report it responsibly:

1. **Do NOT open a public GitHub issue**
2. Open a [private security advisory](https://github.com/arnstarn/mcp-server-qnap-qvs/security/advisories/new) on this repo
3. Include details of the vulnerability and steps to reproduce

I will respond within 72 hours and work with you on a fix.

## Security Considerations

### Credentials

This MCP server connects to your QNAP NAS using admin credentials. Keep these safe:

- **Never commit `.env` files** — `.env` is in `.gitignore` by default
- **Use environment variables** for credentials, not config files
- **Restrict network access** to the MCP server when running in SSE mode

### Self-Signed TLS

QNAP NAS devices commonly use self-signed certificates. The server always verifies the NAS
certificate before it sends the admin login; there is no setting that turns verification off
(`QNAP_VERIFY_SSL` was removed, and `QNAP_VERIFY_SSL=false` stops the server at startup). For a
self-signed certificate, set `QNAP_CA_FILE` (the NAS certificate or its CA, as PEM) or
`QNAP_TLS_FINGERPRINT` (its SHA-256 fingerprint). See "TLS" in the README.

### Destructive Operations

Most write operations (shutdown, delete, reset, etc.) return a preview unless called with
`confirm=true`. The model sets `confirm=true` itself, so this is not a human approval: only the
MCP client's own permission prompt is. Tools are annotated (`readOnlyHint`, `destructiveHint`);
keep the client's approval on for every tool with `destructiveHint`. `QNAP_ALLOWED_SHARES` can
limit path arguments to chosen shares. It checks the path strings only: a symlink inside an allowed share is resolved by the NAS, beyond the client's reach. See "Safety" in the README.
