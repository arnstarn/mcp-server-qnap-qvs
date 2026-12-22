#!/bin/sh
# Run the MCP server in the foreground; logs go to the container's stdout/stderr.
exec mcp-server-qnap-qvs "$@"
