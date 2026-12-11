"""Synthetic Nightscout data. Every value here is made up; no real data in this repo."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from nightscout_mcp.source import DataSource
from nightscout_mcp.timeutil import doc_time

UTC = timezone.utc
TZ = ZoneInfo("America/New_York")
# 2026-11-01 is a DST change day in New York (25 hours long).
NOW = datetime(2026, 11, 20, 17, 0, tzinfo=UTC)
START = datetime(2026, 10, 20, 4, 0, tzinfo=UTC)  # local midnight Oct 20 (EDT)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def make_entries(start=START, end=NOW, gap=None, second_uploader_day=None):
    """A smooth made-up glucose curve every 5 minutes from one uploader."""
    out = []
    t = start
    i = 0
    while t < end:
        if gap and gap[0] <= t < gap[1]:
            t += timedelta(minutes=5)
            continue
        v = 140 + 60 * math.sin(i / 40.0)
        out.append({"_id": f"e{i}", "type": "sgv", "sgv": int(round(v)), "date": int(t.timestamp() * 1000),
                    "dateString": iso(t), "direction": "Flat", "device": "share2"})
        if second_uploader_day and second_uploader_day[0] <= t < second_uploader_day[1]:
            t2 = t + timedelta(seconds=40)
            out.append({"_id": f"x{i}", "type": "sgv", "sgv": int(round(v)) + 1, "date": int(t2.timestamp() * 1000),
                        "dateString": iso(t2), "direction": "Flat", "device": "xDrip-DexcomG7"})
        t += timedelta(minutes=5)
        i += 1
    return out


def profile_doc(start=datetime(2026, 1, 1, tzinfo=UTC), basal=1.0, name="Default"):
    return {
        "_id": f"p{start.timestamp():.0f}",
        "defaultProfile": name,
        "startDate": iso(start),
        "created_at": iso(start),
        "store": {
            name: {
                "dia": 6,
                "units": "mg/dl",
                "timezone": "America/New_York",
                "basal": [{"time": "00:00", "value": basal, "timeAsSeconds": 0}],
                "sens": [{"time": "00:00", "value": 50, "timeAsSeconds": 0}],
                "carbratio": [{"time": "00:00", "value": 10, "timeAsSeconds": 0}],
                "target_low": [{"time": "00:00", "value": 100, "timeAsSeconds": 0}],
                "target_high": [{"time": "00:00", "value": 110, "timeAsSeconds": 0}],
            }
        },
    }


class FakeFetcher:
    """Implements the NightscoutFetcher interface over in-memory documents."""

    def __init__(self, entries=None, treatments=None, devicestatus=None, profiles=None, status=None):
        self.data = {
            "entries": entries or [],
            "treatments": treatments or [],
            "devicestatus": devicestatus or [],
            "profile": profiles or [],
            "food": [],
        }
        self._status = status or {"name": "nightscout", "version": "15.0.2",
                                  "settings": {"units": "mg/dl", "thresholds": {"bgLow": 55, "bgHigh": 260,
                                                                                 "bgTargetBottom": 80, "bgTargetTop": 180}}}
        self.calls: list[tuple] = []

    async def fetch(self, coll, start, end):
        self.calls.append(("fetch", coll, start, end))
        return [d for d in self.data[coll] if (t := doc_time(d)) and start <= t < end]

    async def latest(self, coll, count, since, equals=None):
        self.calls.append(("latest", coll))
        docs = [d for d in self.data[coll] if (t := doc_time(d)) and t >= since
                and all(str(d.get(k)) == str(v) for k, v in (equals or {}).items())]
        docs.sort(key=lambda d: doc_time(d), reverse=True)
        return docs[:count]

    async def status(self):
        self.calls.append(("status",))
        return self._status

    async def profiles(self):
        self.calls.append(("profiles",))
        return self.data["profile"]

    async def raw(self, coll, params):
        self.calls.append(("raw", coll, tuple(params)))
        docs = list(self.data[coll])
        for k, v in params:
            if k.startswith("find[") and k.count("[") == 1:
                field = k[5:-1]
                docs = [d for d in docs if str(d.get(field)) == str(v)]
        docs.sort(key=lambda d: doc_time(d) or NOW, reverse=True)
        count = dict(params).get("count", 100)
        return docs[: int(count)]

    async def extent(self, coll):
        times = [doc_time(d) for d in self.data[coll] if doc_time(d)]
        return (min(times), max(times)) if times else (None, None)


@pytest.fixture
def now():
    return NOW


def make_source(fetcher, now=NOW):
    return DataSource(fetcher, TZ, now_fn=lambda: now)
