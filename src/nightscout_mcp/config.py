"""Settings from the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo


@dataclass
class Settings:
    url: str
    token: str | None
    tz: ZoneInfo
    units: str | None = None          # override; default comes from the Nightscout site
    host: str = "0.0.0.0"
    port: int = 8080
    transport: str = "http"           # http (streamable HTTP) or stdio
    allowed_hosts: list[str] = field(default_factory=list)
    prefer_device: str | None = None
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        env = dict(os.environ if env is None else env)
        url = (env.get("NIGHTSCOUT_URL") or "").strip()
        if not url:
            raise SystemExit("NIGHTSCOUT_URL is not set")
        if not url.startswith(("http://", "https://")):
            raise SystemExit("NIGHTSCOUT_URL must start with http:// or https://")
        hosts = [h.strip() for h in (env.get("MCP_ALLOWED_HOSTS") or "").split(",") if h.strip()]
        return cls(
            url=url.rstrip("/"),
            token=(env.get("NIGHTSCOUT_TOKEN") or "").strip() or None,
            tz=ZoneInfo(env.get("TZ") or "America/New_York"),
            units=(env.get("NIGHTSCOUT_UNITS") or "").strip() or None,
            host=env.get("MCP_HOST") or "0.0.0.0",
            port=int(env.get("MCP_PORT") or 8080),
            transport=(env.get("MCP_TRANSPORT") or "http").strip().lower(),
            allowed_hosts=hosts,
            prefer_device=(env.get("NIGHTSCOUT_PREFER_DEVICE") or "").strip() or None,
            log_level=(env.get("LOG_LEVEL") or "INFO").upper(),
        )
