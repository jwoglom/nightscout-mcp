# Read-only Nightscout MCP server (streamable HTTP on :8080, /mcp and /healthz).
# Built and pushed to ghcr.io/jwoglom/nightscout-mcp/nightscout-mcp by
# .github/workflows/docker.yml.
FROM python:3.12-slim

WORKDIR /src
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir . \
 && rm -rf /src

RUN useradd -u 1000 -m -s /usr/sbin/nologin mcp
USER 1000
WORKDIR /home/mcp
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    MCP_TRANSPORT=http MCP_HOST=0.0.0.0 MCP_PORT=8080
EXPOSE 8080
ENTRYPOINT ["nightscout-mcp"]
