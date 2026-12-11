"""Data access with an in-memory cache of settled history.

Whole local days that ended more than 48 hours ago don't change, so their
documents are kept in an LRU cache. Repeated analyses over the same months
then make no Nightscout requests. Recent days are always fetched fresh.
"""

from __future__ import annotations

import copy
import time as _time
from collections import OrderedDict
from datetime import datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .timeutil import UTC, doc_time, local_day_starts, local_midnight

SETTLED = timedelta(hours=48)
CACHE_DAYS = {"entries": 800, "treatments": 800, "devicestatus": 31}
TTL_SECONDS = 600

_ENTRY_KEYS = ("_id", "date", "sgv", "mbg", "type", "direction", "device")


def slim_entry(d: dict) -> dict:
    out = {k: d[k] for k in _ENTRY_KEYS if k in d}
    if not isinstance(out.get("date"), (int, float)):
        t = doc_time(d)
        if t is not None:
            out["date"] = int(t.timestamp() * 1000)
    return out


def slim_devicestatus(d: dict) -> dict:
    """Drop prediction arrays, which are most of a devicestatus document's size."""
    d = copy.deepcopy(d)
    oa = d.get("openaps")
    if isinstance(oa, dict):
        for k in ("suggested", "enacted"):
            if isinstance(oa.get(k), dict):
                oa[k].pop("predBGs", None)
        if isinstance(oa.get("iob"), list):
            oa["iob"] = oa["iob"][:1]
    lp = d.get("loop")
    if isinstance(lp, dict):
        lp.pop("predicted", None)
    return d


class DataSource:
    def __init__(self, fetcher: Any, tz: ZoneInfo, now_fn: Callable[[], datetime] | None = None):
        self.fetcher = fetcher
        self.tz = tz
        self.now = now_fn or (lambda: datetime.now(UTC))
        self._days: dict[str, OrderedDict[datetime, list[dict]]] = {c: OrderedDict() for c in CACHE_DAYS}
        self._ttl: dict[str, tuple[float, Any]] = {}
        self.requests = 0  # fetches made, for tests and meta

    # -- cached ranges ------------------------------------------------------

    async def entries(self, start: datetime, end: datetime) -> list[dict]:
        docs = await self._ranged("entries", start, end, slim_entry)
        docs.sort(key=lambda d: d.get("date", 0))
        return docs

    async def treatments(self, start: datetime, end: datetime) -> list[dict]:
        docs = await self._ranged("treatments", start, end, lambda d: d)
        docs.sort(key=lambda d: doc_time(d) or start)
        return docs

    async def devicestatus(self, start: datetime, end: datetime, keep_predictions: bool = False) -> list[dict]:
        if keep_predictions:
            self.requests += 1
            docs = await self.fetcher.fetch("devicestatus", start, end)
        else:
            docs = await self._ranged("devicestatus", start, end, slim_devicestatus)
        docs.sort(key=lambda d: doc_time(d) or start)
        return docs

    def _next_day(self, day_start: datetime) -> datetime:
        local = day_start.astimezone(self.tz).date()
        return local_midnight(local + timedelta(days=1), self.tz).astimezone(UTC)

    async def _ranged(self, coll: str, start: datetime, end: datetime, slim: Callable[[dict], dict]) -> list[dict]:
        now = self.now()
        cache = self._days[coll]
        days = local_day_starts(start, end, self.tz)
        collected: list[dict] = []

        # Group consecutive uncached days into one fetch each.
        runs: list[list[datetime]] = []
        for d in days:
            if d in cache:
                cache.move_to_end(d)
                collected.extend(cache[d])
                continue
            if runs and self._next_day(runs[-1][-1]) == d:
                runs[-1].append(d)
            else:
                runs.append([d])

        for run in runs:
            run_start = run[0]
            run_end = min(self._next_day(run[-1]), now)
            # Days we won't cache only need the requested part.
            if not any(self._next_day(d) <= now - SETTLED for d in run):
                run_start, run_end = max(run_start, start), min(run_end, end)
            if run_start >= run_end:
                continue
            self.requests += 1
            fetched = [slim(d) for d in await self.fetcher.fetch(coll, run_start, run_end)]
            by_day: dict[datetime, list[dict]] = {d: [] for d in run}
            for doc in fetched:
                t = doc_time(doc)
                if t is None:
                    continue
                for d in run:
                    if d <= t < self._next_day(d):
                        by_day[d].append(doc)
                        break
            for d, docs in by_day.items():
                if self._next_day(d) <= now - SETTLED and d >= run_start:
                    cache[d] = docs
                    cache.move_to_end(d)
                collected.extend(docs)
            while len(cache) > CACHE_DAYS[coll]:
                cache.popitem(last=False)

        out = []
        for doc in collected:
            t = doc_time(doc)
            if t is not None and start <= t < end:
                out.append(doc)
        return out

    # -- short-lived --------------------------------------------------------

    async def _cached_call(self, key: str, fn: Callable[[], Any]) -> Any:
        hit = self._ttl.get(key)
        if hit and _time.monotonic() - hit[0] < TTL_SECONDS:
            return hit[1]
        self.requests += 1
        val = await fn()
        self._ttl[key] = (_time.monotonic(), val)
        return val

    async def status(self) -> dict:
        return await self._cached_call("status", self.fetcher.status)

    async def profiles(self) -> list[dict]:
        return await self._cached_call("profiles", self.fetcher.profiles)

    # -- passthrough --------------------------------------------------------

    async def latest(self, collection: str, count: int, since: datetime, equals: dict[str, str] | None = None) -> list[dict]:
        self.requests += 1
        return await self.fetcher.latest(collection, count, since, equals)

    async def raw(self, collection: str, params: list[tuple[str, Any]]) -> list[dict]:
        self.requests += 1
        return await self.fetcher.raw(collection, params)

    async def extent(self, collection: str):
        self.requests += 1
        return await self.fetcher.extent(collection)
