"""Entry point: python -m nightscout_mcp (or the nightscout-mcp script)."""

from __future__ import annotations

import logging

from .client import NightscoutFetcher, NightscoutHTTP
from .config import Settings
from .server import Tools, build_server
from .source import DataSource


def main() -> None:
    settings = Settings.from_env()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    http = NightscoutHTTP(settings.url, settings.token)
    source = DataSource(NightscoutFetcher(http), settings.tz)
    tools = Tools(source, units_override=settings.units, prefer_device=settings.prefer_device)
    mcp = build_server(tools, host=settings.host, port=settings.port, allowed_hosts=settings.allowed_hosts)
    logging.getLogger("nightscout_mcp").info(
        "starting (%s transport, tz %s, auth %s)", settings.transport, settings.tz.key,
        "token" if settings.token else "anonymous")
    if settings.transport == "stdio":
        mcp.run("stdio")
    else:
        mcp.run("streamable-http")


if __name__ == "__main__":
    main()
