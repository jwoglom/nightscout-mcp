"""Read-only Nightscout HTTP client.

This is the only module that talks to Nightscout, and it can only send GET
requests: there is no method for any other verb, and tests check that no
code in the package sends one.

Auth: a Nightscout access token (Admin Tools > Subjects; give the subject a
read-only role such as `readable`) is exchanged for a short-lived JWT with
GET /api/v2/authorization/request/<token>. The JWT is sent as a Bearer
header, never in a query string. With no token, requests go out anonymously,
which works when the site's AUTH_DEFAULT_ROLES includes `readable`.

Nothing here logs query strings, response bodies, the token or the JWT.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta
from typing import Any

import httpx

from .timeutil import UTC, doc_time

log = logging.getLogger("nightscout_mcp.client")

# httpx logs full URLs (with query strings) at INFO.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

COLLECTIONS = ("entries", "treatments", "devicestatus", "profile", "food")

# Page sizes per collection. devicestatus documents are several KB each.
PAGE = {"entries": 10000, "treatments": 5000, "devicestatus": 1000}

# created_at is compared as a string by Nightscout; uploaders write it in
# different formats and offsets. Pad the server-side window and re-filter
# on the parsed time.
STRING_PAD = timedelta(days=1)


class NightscoutError(Exception):
    """An error safe to show to an agent: no URL query, token or data."""


class NightscoutHTTP:
    """GET-only HTTP access with JWT auth."""

    def __init__(self, base_url: str, token: str | None = None, *, http: httpx.AsyncClient | None = None,
                 timeout: float = 60.0):
        self.base_url = base_url.rstrip("/")
        self._token = token or None
        self._http = http or httpx.AsyncClient(timeout=timeout, follow_redirects=False)
        self._jwt: str | None = None
        self._jwt_exp: float = 0.0
        self._auth_lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _bearer(self, force: bool = False) -> dict[str, str]:
        if not self._token:
            return {}
        async with self._auth_lock:
            if force or not self._jwt or time.time() > self._jwt_exp - 60:
                url = f"{self.base_url}/api/v2/authorization/request/{self._token}"
                try:
                    r = await self._http.get(url, headers={"Accept": "application/json"})
                except httpx.HTTPError as e:
                    raise NightscoutError(f"couldn't reach Nightscout for auth ({type(e).__name__})") from None
                if r.status_code != 200:
                    raise NightscoutError(f"Nightscout rejected the access token (HTTP {r.status_code})")
                body = r.json()
                self._jwt = body.get("token")
                if not self._jwt:
                    raise NightscoutError("Nightscout's auth reply had no token")
                exp = body.get("exp")
                self._jwt_exp = float(exp) if isinstance(exp, (int, float)) else time.time() + 3600
            return {"Authorization": f"Bearer {self._jwt}"}

    async def get(self, path: str, params: list[tuple[str, Any]] | dict[str, Any] | None = None) -> Any:
        """GET a JSON document. `path` must be a fixed endpoint path."""
        url = f"{self.base_url}{path}"
        for attempt in (0, 1):
            headers = {"Accept": "application/json", **(await self._bearer(force=attempt == 1))}
            try:
                r = await self._http.get(url, params=params, headers=headers)
            except httpx.HTTPError as e:
                raise NightscoutError(f"couldn't reach Nightscout for {path} ({type(e).__name__})") from None
            if r.status_code == 401 and self._token and attempt == 0:
                continue
            if r.status_code != 200:
                log.warning("GET %s -> %s", path, r.status_code)
                raise NightscoutError(f"Nightscout returned HTTP {r.status_code} for {path}")
            log.debug("GET %s -> 200", path)
            try:
                return r.json()
            except ValueError:
                raise NightscoutError(f"Nightscout returned something that isn't JSON for {path}") from None
        raise NightscoutError(f"Nightscout rejected the access token for {path}")


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")[:-4] + "Z"


class NightscoutFetcher:
    """Collection-level reads on top of NightscoutHTTP (API v1, plus v3 for extents)."""

    def __init__(self, http: NightscoutHTTP):
        self.http = http

    # -- ranges -------------------------------------------------------------

    async def fetch(self, collection: str, start: datetime, end: datetime) -> list[dict]:
        """Every document of `collection` with time in [start, end), any count."""
        if collection == "entries":
            docs = await self._page_numeric("/api/v1/entries.json", "date", start, end, PAGE["entries"])
        elif collection in ("treatments", "devicestatus"):
            docs = await self._page_string(f"/api/v1/{collection}.json", "created_at", start, end, PAGE[collection])
        else:
            raise ValueError(f"no ranged fetch for {collection}")
        out = []
        for d in docs:
            t = doc_time(d)
            if t is not None and start <= t < end:
                out.append(d)
        return out

    async def _page_numeric(self, path: str, field: str, start: datetime, end: datetime, page: int) -> list[dict]:
        lo = int(start.timestamp() * 1000)
        cursor = int(end.timestamp() * 1000)
        seen: dict[str, dict] = {}
        while True:
            params = [
                (f"find[{field}][$gte]", lo),
                (f"find[{field}][$lt]", cursor),
                ("count", page),
            ]
            batch = await self.http.get(path, params)
            if not isinstance(batch, list):
                raise NightscoutError(f"unexpected reply from {path}")
            before = len(seen)
            for d in batch:
                seen[str(d.get("_id") or (d.get(field), d.get("device"), d.get("sgv")))] = d
            if len(batch) < page or len(seen) == before:
                break
            nums = [d.get(field) for d in batch if isinstance(d.get(field), (int, float))]
            if not nums:
                break
            new_cursor = int(min(nums))
            if new_cursor >= cursor:
                break
            # $lt excludes the boundary; include ties by stepping to boundary + 1
            # on the next page and relying on _id de-duplication.
            cursor = new_cursor + 1 if new_cursor + 1 < cursor else new_cursor
            if cursor <= lo:
                break
        return list(seen.values())

    async def _page_string(self, path: str, field: str, start: datetime, end: datetime, page: int) -> list[dict]:
        lo = _iso(start - STRING_PAD)
        cursor = _iso(end + STRING_PAD)
        seen: dict[str, dict] = {}
        op = "$lt"
        while True:
            params = [
                (f"find[{field}][$gte]", lo),
                (f"find[{field}][{op}]", cursor),
                ("count", page),
            ]
            batch = await self.http.get(path, params)
            if not isinstance(batch, list):
                raise NightscoutError(f"unexpected reply from {path}")
            before = len(seen)
            for d in batch:
                seen[str(d.get("_id") or (d.get(field), d.get("eventType"), d.get("device")))] = d
            if len(batch) < page:
                break
            vals = [str(d[field]) for d in batch if d.get(field)]
            if not vals:
                break
            new_cursor = min(vals)
            if len(seen) == before:
                # A whole page of documents we already had: the boundary
                # value holds more than a page of ties. Stop rather than loop.
                log.warning("paging stopped on %s: too many identical %s values", path, field)
                break
            cursor, op = new_cursor, "$lte"
        return list(seen.values())

    # -- latest -------------------------------------------------------------

    async def latest(self, collection: str, count: int, since: datetime,
                     equals: dict[str, str] | None = None) -> list[dict]:
        """Newest `count` documents since `since` (an explicit bound is always
        sent, because Nightscout otherwise applies a short default window)."""
        if collection == "entries":
            params: list[tuple[str, Any]] = [("find[date][$gte]", int(since.timestamp() * 1000))]
        else:
            params = [("find[created_at][$gte]", _iso(since - STRING_PAD))]
        for k, v in (equals or {}).items():
            params.append((f"find[{k}]", v))
        params.append(("count", count))
        docs = await self.http.get(f"/api/v1/{collection}.json", params)
        if not isinstance(docs, list):
            raise NightscoutError(f"unexpected reply from /api/v1/{collection}.json")
        docs = [d for d in docs if (doc_time(d) or since) >= since]
        docs.sort(key=lambda d: doc_time(d) or since, reverse=True)
        return docs[:count]

    # -- other --------------------------------------------------------------

    async def status(self) -> dict:
        s = await self.http.get("/api/v1/status.json")
        if not isinstance(s, dict):
            raise NightscoutError("unexpected reply from /api/v1/status.json")
        return s

    async def profiles(self) -> list[dict]:
        p = await self.http.get("/api/v1/profile.json", [("count", 10000)])
        if not isinstance(p, list):
            raise NightscoutError("unexpected reply from /api/v1/profile.json")
        return p

    async def raw(self, collection: str, params: list[tuple[str, Any]]) -> list[dict]:
        if collection not in COLLECTIONS:
            raise ValueError(f"collection must be one of {', '.join(COLLECTIONS)}")
        docs = await self.http.get(f"/api/v1/{collection}.json", params)
        if not isinstance(docs, list):
            raise NightscoutError(f"unexpected reply from /api/v1/{collection}.json")
        return docs

    async def extent(self, collection: str) -> tuple[datetime | None, datetime | None]:
        """Earliest and latest document time, via API v3 sorting. None if unavailable."""
        out: list[datetime | None] = []
        for sort in ("sort", "sort$desc"):
            try:
                body = await self.http.get(f"/api/v3/{collection}", [(sort, "date"), ("limit", 1), ("fields", "date,created_at,srvCreated")])
            except NightscoutError:
                out.append(None)
                continue
            docs = body.get("result") if isinstance(body, dict) else body
            if isinstance(docs, list) and docs:
                out.append(doc_time(docs[0]))
            else:
                out.append(None)
        return out[0], out[1]
