# Base image pinned by digest (python:3.12-slim); bump the digest deliberately.
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/
COPY docker-entrypoint.sh ./

RUN pip install --no-cache-dir . \
    && chmod 0755 docker-entrypoint.sh \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin mcp \
    && mkdir -p /config && chown mcp:mcp /config && chmod 0700 /config

# SSE mode by default when running in Docker
ENV MCP_TRANSPORT=sse
ENV MCP_HOST=0.0.0.0
ENV MCP_PORT=8445
ENV ENV_FILE=/config/.env
ENV QNAP_HOST=""
ENV QNAP_PORT=443
ENV QNAP_USERNAME=""
ENV QNAP_PASSWORD=""

EXPOSE 8445

VOLUME /config

# Run as an unprivileged user. A mounted ./config must be readable by uid 10001.
USER mcp

ENTRYPOINT ["./docker-entrypoint.sh"]
