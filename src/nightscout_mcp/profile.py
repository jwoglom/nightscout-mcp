"""Therapy profiles: which schedule was active when, and what changed.

A profile document holds a `store` of named profiles and a `defaultProfile`.
Profile Switch treatments (AAPS, Loop, some Trio setups) can select another
stored profile, scale it by a percentage and shift it in time, for a
duration or until the next switch.
"""

from __future__ import annotations

import copy
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .timeutil import UTC, doc_time, parse_ns_time
from .treatments import Treatment
from .units import MGDL, normalize_units, out_bg, to_mgdl

SCHEDULES = ("basal", "sens", "carbratio", "target_low", "target_high")


def _secs(entry: dict) -> int:
    if isinstance(entry.get("timeAsSeconds"), (int, float)):
        return int(entry["timeAsSeconds"])
    t = str(entry.get("time") or "00:00")
    try:
        h, m = t.split(":")[:2]
        return int(h) * 3600 + int(m) * 60
    except ValueError:
        return 0


def schedule(raw) -> list[tuple[int, float]]:
    if isinstance(raw, (int, float)):
        return [(0, float(raw))]
    out = []
    for e in raw or []:
        try:
            out.append((_secs(e), float(e.get("value"))))
        except (TypeError, ValueError):
            continue
    out.sort()
    if out and out[0][0] != 0:
        out.insert(0, (0, out[-1][1]))
    return out or [(0, 0.0)]


def value_at(sched: list[tuple[int, float]], sec: int) -> float:
    i = bisect_right([s for s, _ in sched], sec) - 1
    return sched[max(i, 0)][1]


def _shift(sched: list[tuple[int, float]], hours: float) -> list[tuple[int, float]]:
    if not hours:
        return sched
    # timeshift +h means the schedule runs h hours later (value for 06:00 applies at 06:00+h).
    secs = int(hours * 3600)
    shifted = sorted(((s + secs) % 86400, v) for s, v in sched)
    if shifted[0][0] != 0:
        # value in force at midnight after shifting
        shifted.insert(0, (0, value_at(shifted, 86399)))
    return shifted


@dataclass
class Profile:
    name: str
    units: str  # of sens and targets
    tz: ZoneInfo
    dia: float | None
    basal: list[tuple[int, float]]
    sens: list[tuple[int, float]]
    carbratio: list[tuple[int, float]]
    target_low: list[tuple[int, float]]
    target_high: list[tuple[int, float]]
    percentage: float = 100.0
    timeshift_h: float = 0.0
    source: str = "stored"
    since: datetime | None = None

    def basal_at(self, t: datetime) -> float:
        local = t.astimezone(self.tz)
        return value_at(self.basal, local.hour * 3600 + local.minute * 60 + local.second)

    def total_daily_basal(self) -> float:
        total = 0.0
        pts = self.basal + [(86400, 0.0)]
        for (s, v), (n, _) in zip(pts, pts[1:]):
            total += v * (n - s) / 3600
        return total

    def compact(self, units: str) -> dict:
        def hm(s: int) -> str:
            return f"{s // 3600:02d}:{(s % 3600) // 60:02d}"

        def bg(v: float) -> float | int | None:
            return out_bg(to_mgdl(v, self.units), units)

        targets = []
        lows, highs = self.target_low, self.target_high
        for s in sorted({x for x, _ in lows} | {x for x, _ in highs}):
            targets.append([hm(s), bg(value_at(lows, s)), bg(value_at(highs, s))])
        isf = [[hm(s), bg(v)] for s, v in self.sens]
        return {
            "name": self.name,
            "source": self.source,
            "since": None,  # filled by caller in local time
            "percentage": self.percentage,
            "timeshift_h": self.timeshift_h,
            "dia_h": self.dia,
            "timezone": self.tz.key,
            "units": units,
            "basal": [[hm(s), round(v, 3)] for s, v in self.basal],
            "isf": isf,
            "isf_units": f"{units}/U",
            "cr": [[hm(s), round(v, 2)] for s, v in self.carbratio],
            "cr_units": "g/U",
            "targets": targets,
            "total_daily_basal_u": round(self.total_daily_basal(), 2),
        }


def _zone(name, fallback: ZoneInfo) -> ZoneInfo:
    if not name:
        return fallback
    try:
        return ZoneInfo(str(name))
    except (ZoneInfoNotFoundError, ValueError):
        return fallback


def build(store_entry: dict, name: str, fallback_tz: ZoneInfo, default_units: str = MGDL) -> Profile:
    try:
        units = normalize_units(store_entry.get("units"), default=default_units)
    except ValueError:
        units = default_units
    dia = store_entry.get("dia")
    return Profile(
        name=name,
        units=units,
        tz=_zone(store_entry.get("timezone"), fallback_tz),
        dia=float(dia) if isinstance(dia, (int, float)) else None,
        basal=schedule(store_entry.get("basal")),
        sens=schedule(store_entry.get("sens")),
        carbratio=schedule(store_entry.get("carbratio")),
        target_low=schedule(store_entry.get("target_low")),
        target_high=schedule(store_entry.get("target_high")),
    )


def apply_switch(p: Profile, pct: float | None, shift_h: float | None) -> Profile:
    q = copy.copy(p)
    f = (pct or 100.0) / 100.0
    if f != 1.0:
        q.basal = [(s, v * f) for s, v in p.basal]
        q.sens = [(s, v / f) for s, v in p.sens]
        q.carbratio = [(s, v / f) for s, v in p.carbratio]
    if shift_h:
        q.basal, q.sens, q.carbratio = _shift(q.basal, shift_h), _shift(q.sens, shift_h), _shift(q.carbratio, shift_h)
        q.target_low, q.target_high = _shift(q.target_low, shift_h), _shift(q.target_high, shift_h)
    q.percentage = round(f * 100, 1)
    q.timeshift_h = shift_h or 0.0
    return q


def doc_start(doc: dict) -> datetime | None:
    return parse_ns_time(doc.get("startDate")) or doc_time(doc)


class Timeline:
    """Which profile was active at any time."""

    def __init__(self, docs: list[dict], switches: list[Treatment], tz: ZoneInfo, default_units: str = MGDL):
        self.tz = tz
        self.default_units = default_units
        self.docs = sorted((d for d in docs if isinstance(d.get("store"), dict) and doc_start(d)),
                           key=lambda d: doc_start(d))
        self.doc_starts = [doc_start(d) for d in self.docs]
        self.switches = sorted((s for s in switches if s.type == "profile_switch"), key=lambda s: s.t)
        self.switch_starts = [s.t for s in self.switches]
        self._cache: dict[tuple, Profile] = {}

    def _doc_at(self, t: datetime) -> tuple[dict | None, datetime | None]:
        if not self.docs:
            return None, None
        i = bisect_right(self.doc_starts, t) - 1
        if i < 0:
            return self.docs[0], self.doc_starts[0]
        return self.docs[i], self.doc_starts[i]

    def at(self, t: datetime) -> Profile | None:
        doc, dstart = self._doc_at(t)
        if doc is None:
            return None
        store = doc["store"]
        default = doc.get("defaultProfile") or next(iter(store), None)
        sw = None
        i = bisect_right(self.switch_starts, t) - 1
        if i >= 0:
            cand = self.switches[i]
            dur = cand.duration_min
            active = not dur or t < cand.t + timedelta(minutes=dur)
            if active and (dstart is None or cand.t >= dstart):
                sw = cand
        key = (id(doc), id(sw))
        if key in self._cache:
            return self._cache[key]
        if sw is not None:
            raw = sw.raw
            pname = raw.get("profile") or default
            entry = store.get(pname)
            if entry is None and isinstance(raw.get("profileJson"), str):
                import json
                try:
                    entry = json.loads(raw["profileJson"])
                except ValueError:
                    entry = None
            if entry is None:
                entry = store.get(default)
                pname = default
            p = build(entry or {}, str(pname), self.tz, self.default_units)
            p = apply_switch(p, _f(raw.get("percentage")), _f(raw.get("timeshift")))
            p.source = "profile_switch"
            p.since = sw.t
        else:
            p = build(store.get(default) or {}, str(default), self.tz, self.default_units)
            p.since = dstart
        self._cache[key] = p
        return p

    def boundaries(self, start: datetime, end: datetime) -> list[datetime]:
        """Times inside (start, end) at which the active profile may change."""
        pts = set()
        for s in self.doc_starts:
            if start < s < end:
                pts.add(s)
        for sw in self.switches:
            if start < sw.t < end:
                pts.add(sw.t)
            if sw.duration_min:
                e = sw.t + timedelta(minutes=sw.duration_min)
                if start < e < end:
                    pts.add(e)
        return sorted(pts)


def _f(v) -> float | None:
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def diff(a: dict, b: dict) -> list[str]:
    """Human-readable differences between two compact profiles."""
    out = []
    if a.get("name") != b.get("name"):
        out.append(f"profile {a.get('name')}->{b.get('name')}")
    if a.get("dia_h") != b.get("dia_h"):
        out.append(f"dia {a.get('dia_h')}->{b.get('dia_h')}")
    for key in ("basal", "isf", "cr", "targets"):
        av = {row[0]: row[1:] for row in a.get(key, [])}
        bv = {row[0]: row[1:] for row in b.get(key, [])}
        for tm in sorted(set(av) | set(bv)):
            x, y = av.get(tm), bv.get(tm)
            if x == y:
                continue

            def f(v):
                return "-" if v is None else "/".join(str(z) for z in v)

            if x is None:
                out.append(f"{key} {tm} added {f(y)}")
            elif y is None:
                out.append(f"{key} {tm} removed (was {f(x)})")
            else:
                out.append(f"{key} {tm} {f(x)}->{f(y)}")
    return out
