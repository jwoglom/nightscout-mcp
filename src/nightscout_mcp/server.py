"""The MCP server: 13 read-only tools over a Nightscout site."""


import json
import logging
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from typing_extensions import NotRequired, TypedDict

from . import glucose as G
from . import insulin as I
from . import loop as L
from . import profile as P
from . import treatments as T
from .client import COLLECTIONS, NightscoutError
from .source import DataSource
from .timeutil import (UTC, WEEKDAY_ORDER, doc_time, fmt_hm, fmt_local, group_key, local_day_starts,
                       local_midnight, parse_time, resolve_range, tz_meta)
from .units import MGDL, MMOL, in_bg, normalize_units, out_bg, out_delta

log = logging.getLogger("nightscout_mcp")

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)

INSTRUCTIONS = """\
Read-only access to one person's Nightscout diabetes data (CGM glucose, insulin,
carbs, closed-loop status, therapy profiles). Nothing can be written or changed.

Times: inputs take now, today, yesterday, relative values (-3h, -7d, -12w), ISO
dates (2026-11-01, a whole local day as an end) or ISO datetimes (local time if no
offset). Every range tool needs `start`; `end` defaults to now. History is fully
available: ranges up to 400 days per call. Outputs use local time at minute precision;
meta.tz gives the zone. Glucose is in the site's units unless you pass `units`.

Pick the narrowest tool: get_current for right now; get_glucose_stats or
get_daily_summary for TIR/mean/GMI over periods; get_agp for daily patterns;
get_glucose_events for lows/highs with context; get_insulin_summary for TDD;
get_loop_history for IOB/COB/loop uptime; get_profile for settings and their changes;
compare_periods for before/after. get_glucose returns readings (auto-resampled to fit
max_rows). query is a raw, field-limited escape hatch.

This is personal health data. These numbers describe what happened; they are not
dosing advice."""

Units = Literal["mg/dL", "mmol/L"]
GroupBy = Literal["none", "day", "week", "month", "weekday", "hour_of_day"]


class Meta(TypedDict):
    range: list[str | None]
    tz: str
    units: NotRequired[str]
    source_count: NotRequired[int]
    returned: NotRequired[int]
    resolution: NotRequired[str]
    resampled_from: NotRequired[str]
    coverage_pct: NotRequired[float]
    target: NotRequired[list[Any]]
    warnings: list[str]


class CurrentResult(TypedDict):
    glucose: dict[str, Any] | None
    loop: dict[str, Any] | None
    active: dict[str, Any]
    pump: dict[str, Any] | None
    ages: dict[str, Any]
    meta: Meta


class TableResult(TypedDict):
    columns: list[str]
    rows: list[list[Any]]
    meta: Meta
    fingersticks: NotRequired[list[list[Any]]]


class StatsResult(TypedDict):
    groups: list[dict[str, Any]]
    meta: Meta


class AgpResult(TypedDict):
    columns: list[str]
    rows: list[list[Any]]
    meta: Meta


class EventsResult(TypedDict):
    lows: NotRequired[list[dict[str, Any]]]
    highs: NotRequired[list[dict[str, Any]]]
    meta: Meta


class InsulinResult(TypedDict):
    groups: list[dict[str, Any]]
    meta: Meta


class LoopResult(TypedDict):
    columns: list[str]
    rows: list[list[Any]]
    uptime_pct: float | None
    gaps: list[dict[str, Any]]
    failures: list[dict[str, Any]]
    predictions: NotRequired[list[dict[str, Any]]]
    meta: Meta


class ProfileResult(TypedDict):
    profile: dict[str, Any] | None
    changes: NotRequired[list[dict[str, Any]]]
    meta: Meta


class CompareResult(TypedDict):
    a: dict[str, Any]
    b: dict[str, Any]
    delta: dict[str, Any]
    meta: Meta


class StatusResult(TypedDict):
    server: dict[str, Any]
    data_extent: dict[str, Any]
    uploaders: dict[str, Any]
    meta: Meta


class QueryResult(TypedDict):
    columns: list[str]
    rows: list[list[Any]]
    meta: Meta


_FIELD = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.]*$")
_FIND_OPS = {"$eq", "$ne", "$gt", "$gte", "$lt", "$lte", "$in", "$nin", "$exists"}


class Tools:
    """Tool implementations, independent of the MCP plumbing (and testable)."""

    def __init__(self, source: DataSource, units_override: str | None = None, prefer_device: str | None = None):
        self.src = source
        self.tz = source.tz
        self.units_override = units_override
        self.prefer_device = prefer_device

    # -- helpers ------------------------------------------------------------

    def now(self) -> datetime:
        return self.src.now()

    async def units(self, requested: str | None) -> str:
        if requested:
            return normalize_units(requested)
        if self.units_override:
            return normalize_units(self.units_override)
        try:
            st = await self.src.status()
            return normalize_units((st.get("settings") or {}).get("units"), default=MGDL)
        except (NightscoutError, ValueError):
            return MGDL

    def range(self, start, end, max_days: float = 400) -> tuple[datetime, datetime]:
        try:
            return resolve_range(start, end, self.tz, self.now(), max_days=max_days)
        except ValueError as e:
            raise ToolError(str(e)) from None

    def meta(self, s: datetime | None, e: datetime | None, units: str | None = None, warnings: list[str] | None = None,
             **extra) -> dict:
        m: dict[str, Any] = {
            "range": [fmt_local(s, self.tz), fmt_local(e, self.tz)],
            "tz": tz_meta(s or self.now(), e or self.now(), self.tz),
        }
        if units:
            m["units"] = units
        m.update({k: v for k, v in extra.items() if v is not None})
        m["warnings"] = warnings or []
        return m

    async def readings(self, s: datetime, e: datetime, prefer_device: str | None) -> tuple[list[G.Reading], list[str], int]:
        entries = await self.src.entries(s, e)
        raw = G.readings_from_entries(entries)
        rs, info = G.dedup(raw, prefer_device or self.prefer_device)
        warns = []
        if len(info.devices) > 1:
            devs = ", ".join(f"{d} {n}" for d, n in sorted(info.devices.items(), key=lambda x: -x[1]))
            warns.append(f"{len(info.devices)} CGM uploaders ({devs}); used {info.primary}"
                         + (f", filled {info.filled} gaps from the others" if info.filled else ""))
        big = [(a.t, b.t) for a, b in zip(rs, rs[1:]) if b.t - a.t > timedelta(hours=1)]
        if rs and rs[0].t - s > timedelta(hours=1):
            big.insert(0, (s, rs[0].t))
        if rs and e - rs[-1].t > timedelta(hours=1) and e < self.now() - timedelta(minutes=10):
            big.append((rs[-1].t, e))
        for a, b in sorted(big, key=lambda x: x[0] - x[1])[:3]:
            warns.append(f"no CGM data {fmt_local(a, self.tz)} to {fmt_local(b, self.tz)}")
        if len(big) > 3:
            warns.append(f"{len(big) - 3} more gaps over 1 h")
        if not rs:
            warns.append("no CGM readings in this range")
        return rs, warns, len(raw)

    async def timeline(self, s: datetime, e: datetime, treatments: list[T.Treatment] | None = None) -> P.Timeline:
        docs = await self.src.profiles()
        if treatments is None:
            treatments = T.normalize_all(await self.src.treatments(s - timedelta(days=7), e))
        units_default = await self.units(None)
        return P.Timeline(docs, treatments, self.tz, units_default)

    def bg(self, v, units):
        return out_bg(v, units)

    def stats_out(self, st: dict, units: str, label: str) -> dict:
        if st.get("mean") is None:
            return {"label": label, "coverage_pct": st.get("coverage_pct", 0.0), "readings": 0}
        return {
            "label": label,
            "coverage_pct": st["coverage_pct"],
            "readings": st["readings"],
            "mean": self.bg(st["mean"], units),
            "median": self.bg(st["median"], units),
            "sd": out_delta(st["sd"], units),
            "cv_pct": st["cv_pct"],
            "gmi_pct": st["gmi_pct"],
            "bands_pct": st["bands_pct"],
            "pct_in_target": st["pct_in_target"],
            "lows": st["lows"],
            "min": self.bg(st["min"], units),
            "max": self.bg(st["max"], units),
        }

    def periods(self, s: datetime, e: datetime, group_by: str) -> dict[str, float]:
        """Seconds of the range that fall in each group (for coverage)."""
        out: dict[str, float] = defaultdict(float)
        if group_by == "none":
            out["all"] = (e - s).total_seconds()
            return out
        step = timedelta(hours=1) if group_by == "hour_of_day" else None
        if step:
            t = s
            while t < e:
                local = t.astimezone(self.tz)
                nxt_local = local.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
                nxt = min(nxt_local.astimezone(UTC), e)
                out[group_key(t, self.tz, group_by)] += (nxt - t).total_seconds()
                t = nxt
            return out
        for day in local_day_starts(s, e, self.tz):
            nxt = local_midnight(day.astimezone(self.tz).date() + timedelta(days=1), self.tz).astimezone(UTC)
            a, b = max(day, s), min(nxt, e)
            if b > a:
                out[group_key(a, self.tz, group_by)] += (b - a).total_seconds()
        return out

    def ordered(self, keys, group_by: str) -> list[str]:
        if group_by == "weekday":
            return [k for k in WEEKDAY_ORDER if k in keys]
        return sorted(keys)

    def group_stats(self, rs: list[G.Reading], s: datetime, e: datetime, group_by: str, units: str,
                    low: float, high: float) -> list[dict]:
        spans = self.periods(s, e, group_by)
        groups = G.grouped(rs, self.tz, group_by) if group_by != "none" else {"all": rs}
        out = []
        for k in self.ordered(spans.keys(), group_by):
            g = groups.get(k, [])
            st = G.stats(g, s, e, low, high)
            # Re-base coverage on the time this group covers.
            ws = sum(w for w in G.weights(g, s, e))
            st["coverage_pct"] = round(100 * ws / spans[k], 1) if spans[k] else 0.0
            if st.get("mean") is not None:
                days = spans[k] / 86400
                if group_by in ("none", "week", "month") and days >= 14 and st["coverage_pct"] >= 70:
                    st["gmi_pct"] = round(3.31 + 0.02392 * st["mean"], 1)
                else:
                    st["gmi_pct"] = None
            out.append(self.stats_out(st, units, k))
        return out

    # -- 1 ------------------------------------------------------------------

    async def get_current(self) -> dict:
        now = self.now()
        units = await self.units(None)
        warns: list[str] = []
        ents = await self.src.latest("entries", 4, now - timedelta(hours=6), {"type": "sgv"})
        rs = G.readings_from_entries(ents)
        gl = None
        if rs:
            last = rs[-1]
            delta = None
            for prev in reversed(rs[:-1]):
                gap = (last.t - prev.t).total_seconds()
                if 120 <= gap <= 660:
                    delta = (last.mgdl - prev.mgdl) * 300 / gap
                    break
            gl = {"value": self.bg(last.mgdl, units), "trend": last.trend, "delta_per_5m": out_delta(delta, units),
                  "at": fmt_local(last.t, self.tz), "age_min": round((now - last.t).total_seconds() / 60),
                  "device": last.device}
            if gl["age_min"] > 15:
                warns.append(f"latest CGM reading is {gl['age_min']} min old")
        else:
            warns.append("no CGM reading in the last 6 hours")

        ds = await self.src.latest("devicestatus", 12, now - timedelta(hours=1))
        rows = L.rows_from(ds)
        loop = None
        if rows:
            r = rows[-1]
            last_en = next((x for x in reversed(rows) if x.enacted), None)
            age = round((now - r.t).total_seconds() / 60)
            status = "failure" if r.failure else ("enacted" if r.enacted else "looping")
            if age > 15:
                status = "stale"
            loop = {"at": fmt_local(r.t, self.tz), "age_min": age, "status": status,
                    "iob": _r(r.iob, 2), "cob": _r(r.cob, 0), "eventual_bg": self.bg(r.eventual_bg, units),
                    "sensitivity_ratio": r.sensitivity_ratio,
                    "last_enacted": ({"at": fmt_local(last_en.t, self.tz), "temp_rate": last_en.temp_rate,
                                      "smb_u": last_en.smb_u} if last_en else None)}
            if r.failure:
                loop["failure"] = r.failure
        pump = None
        for d in sorted(ds, key=lambda d: doc_time(d) or now, reverse=True):
            info = L.pump_info(d)
            if info:
                info["at"] = fmt_local(doc_time(d), self.tz)
                pump = info
                break

        tr = T.normalize_all(await self.src.treatments(now - timedelta(days=21), now))
        active: dict[str, Any] = {"override": None, "temp_target": None, "temp_basal": None, "profile": None}

        def latest_of(typ):
            return next((x for x in reversed(tr) if x.type == typ), None)

        ov = latest_of("override")
        if ov and (not ov.duration_min or now < ov.end):
            if ov.duration_min or ov.detail:
                active["override"] = {"name": ov.detail, "since": fmt_local(ov.t, self.tz),
                                      "ends": fmt_local(ov.end, self.tz) if ov.duration_min else None}
        tt = latest_of("temp_target")
        if tt and tt.duration_min and now < tt.end:
            active["temp_target"] = {"target": tt.detail, "ends": fmt_local(tt.end, self.tz)}
        tb = latest_of("temp_basal")
        if tb and tb.duration_min and now < tb.end and tb.rate is not None:
            active["temp_basal"] = {"rate": tb.rate, "remaining_min": round((tb.end - now).total_seconds() / 60)}
        smb = next((x for x in reversed(tr) if x.type in ("smb", "bolus")), None)
        if smb:
            active["last_bolus"] = {"type": smb.type, "units": smb.insulin,
                                    "age_min": round((now - smb.t).total_seconds() / 60)}
        try:
            tl = await self.timeline(now - timedelta(days=1), now, tr)
            p = tl.at(now)
            if p:
                active["profile"] = p.name + (f" {p.percentage:g}%" if p.percentage != 100 else "")
        except NightscoutError:
            warns.append("couldn't read the profile")

        ages = {}
        for key, typ, div in (("site_h", "site_change", 3600), ("sensor_d", "sensor_change", 86400),
                              ("insulin_h", "insulin_change", 3600)):
            x = latest_of(typ)
            ages[key] = round((now - x.t).total_seconds() / div, 1) if x else None
        if any(v is None for v in ages.values()):
            warns.append("ages are null where no change was logged in the last 21 days")
        return {"glucose": gl, "loop": loop, "active": active, "pump": pump, "ages": ages,
                "meta": self.meta(now, now, units, warns)}

    # -- 2 ------------------------------------------------------------------

    async def get_glucose(self, start, end=None, resolution="auto", units=None, prefer_device=None,
                          include_fingersticks=False, max_rows=300) -> dict:
        s, e = self.range(start, end)
        units = await self.units(units)
        max_rows = max(10, min(int(max_rows or 300), 5000))
        rs, warns, n = await self.readings(s, e, prefer_device)
        try:
            res, resampled_from = G.pick_resolution(rs, self.tz, resolution or "auto", max_rows)
        except ValueError as ex:
            raise ToolError(str(ex)) from None
        if res == "raw":
            cols = ["t", "bg", "trend"]
            rows = [[fmt_local(r.t, self.tz), self.bg(r.mgdl, units), r.trend] for r in rs]
        else:
            cols = ["t", "bg", "min", "max", "n"]
            rows = [[fmt_local(t, self.tz), self.bg(m, units), self.bg(lo, units), self.bg(hi, units), k]
                    for t, m, lo, hi, k in G.resample(rs, self.tz, G.RESOLUTIONS[res])]
        if len(rows) > max_rows:
            warns.append(f"{len(rows) - max_rows} oldest rows left out to fit max_rows")
            rows = rows[-max_rows:]
        cov = G.stats(rs, s, e)["coverage_pct"]
        out = {"columns": cols, "rows": rows,
               "meta": self.meta(s, e, units, warns, source_count=n, returned=len(rows), resolution=res,
                                 resampled_from=resampled_from, coverage_pct=cov)}
        if include_fingersticks:
            ents = await self.src.entries(s, e)
            trs = await self.src.treatments(s, e)
            out["fingersticks"] = [[fmt_local(t, self.tz), self.bg(v, units), by]
                                   for t, v, by in G.fingersticks_from(ents, trs)]
        return out

    # -- 3 ------------------------------------------------------------------

    async def get_glucose_stats(self, start, end=None, group_by="none", units=None, low=None, high=None,
                                prefer_device=None) -> dict:
        s, e = self.range(start, end)
        units = await self.units(units)
        lo = in_bg(low, units) if low is not None else 70.0
        hi = in_bg(high, units) if high is not None else 180.0
        rs, warns, n = await self.readings(s, e, prefer_device)
        try:
            groups = self.group_stats(rs, s, e, group_by or "none", units, lo, hi)
        except ValueError as ex:
            raise ToolError(str(ex)) from None
        if group_by == "none" and groups and groups[0].get("gmi_pct") is None and groups[0].get("mean") is not None:
            warns.append("GMI needs at least 14 days with at least 70% CGM coverage")
        cov = G.stats(rs, s, e)["coverage_pct"]
        return {"groups": groups,
                "meta": self.meta(s, e, units, warns, source_count=n, coverage_pct=cov,
                                  target=[self.bg(lo, units), self.bg(hi, units)])}

    # -- 4 ------------------------------------------------------------------

    async def get_agp(self, start, end=None, bucket_min=30, units=None, prefer_device=None) -> dict:
        s, e = self.range(start, end)
        units = await self.units(units)
        bucket_min = int(bucket_min or 30)
        if bucket_min not in (5, 10, 15, 20, 30, 60, 120):
            raise ToolError("bucket_min must be one of 5, 10, 15, 20, 30, 60, 120")
        rs, warns, n = await self.readings(s, e, prefer_device)
        if (e - s) < timedelta(days=7):
            warns.append("an AGP is usually read over 14 days; this range is shorter")
        rows = [[x["slot"], self.bg(x["p5"], units), self.bg(x["p25"], units), self.bg(x["p50"], units),
                 self.bg(x["p75"], units), self.bg(x["p95"], units), x["n"]] for x in G.agp(rs, self.tz, bucket_min)]
        return {"columns": ["slot", "p5", "p25", "p50", "p75", "p95", "n"], "rows": rows,
                "meta": self.meta(s, e, units, warns, source_count=n, returned=len(rows),
                                  coverage_pct=G.stats(rs, s, e)["coverage_pct"])}

    # -- 5 ------------------------------------------------------------------

    async def get_glucose_events(self, start, end=None, kind="both", low=None, high=None, min_duration_min=None,
                                 units=None, prefer_device=None) -> dict:
        s, e = self.range(start, end)
        units = await self.units(units)
        if kind not in ("low", "high", "both"):
            raise ToolError("kind must be low, high or both")
        rs, warns, n = await self.readings(s, e, prefer_device)
        trs = T.normalize_all(await self.src.treatments(s - timedelta(hours=2), e))
        out: dict[str, Any] = {}

        def ctx(ep: dict) -> dict:
            st = ep["start"]
            carbs = sum(t.carbs or 0 for t in trs if t.carbs and st <= t.t <= st + timedelta(minutes=30))
            bolus = sum(t.insulin or 0 for t in trs
                        if t.type in ("bolus", "smb") and st - timedelta(hours=2) <= t.t <= st)
            return {"carbs_within_30m": round(carbs, 1), "bolus_within_2h_before": round(bolus, 2)}

        def fmt(ep: dict, level=None) -> dict:
            d = {"start": fmt_local(ep["start"], self.tz), "end": fmt_local(ep["end"], self.tz),
                 "duration_min": ep["duration_min"], "extreme": self.bg(ep["extreme"], units),
                 "extreme_at": fmt_local(ep["extreme_at"], self.tz)}
            if level is not None:
                d["level"] = level
            d.update(ctx(ep))
            return d

        if kind in ("low", "both"):
            thr = in_bg(low, units) if low is not None else 70.0
            mind = float(min_duration_min) if min_duration_min is not None and kind == "low" else 15.0
            eps = G.episodes(rs, True, thr, mind)
            res = []
            for ep in eps:
                level = None
                if low is None:
                    level = 2 if ep["extreme"] < 54 and any(
                        x["start"] < ep["end"] and x["end"] > ep["start"] for x in G.episodes(rs, True, 54, 15)) else 1
                res.append(fmt(ep, level))
            out["lows"] = res
        if kind in ("high", "both"):
            thr = in_bg(high, units) if high is not None else 250.0
            mind = float(min_duration_min) if min_duration_min is not None and kind == "high" else 120.0
            out["highs"] = [fmt(ep) for ep in G.episodes(rs, False, thr, mind)]
        return {**out, "meta": self.meta(s, e, units, warns, source_count=n,
                                         coverage_pct=G.stats(rs, s, e)["coverage_pct"])}

    # -- 6 ------------------------------------------------------------------

    async def get_treatments(self, start, end=None, types=None, entered_by=None, max_rows=300, include_ids=False,
                             units=None) -> dict:
        s, e = self.range(start, end)
        units = await self.units(units)
        try:
            wanted = T.parse_types(types)
        except ValueError as ex:
            raise ToolError(str(ex)) from None
        raw = await self.src.treatments(s, e)
        trs = T.normalize_all(raw)
        warns = []
        if wanted is None:
            n_tb = sum(1 for t in trs if t.type == "temp_basal")
            if n_tb:
                warns.append(f"{n_tb} temp_basal rows left out by default; pass types including temp_basal to see them")
            trs = [t for t in trs if t.type != "temp_basal"]
        else:
            trs = [t for t in trs if t.type in wanted]
        if entered_by:
            trs = [t for t in trs if entered_by.lower() in (t.by or "").lower()]
        max_rows = max(1, min(int(max_rows or 300), 5000))
        if len(trs) > max_rows:
            warns.append(f"{len(trs) - max_rows} older rows left out to fit max_rows; narrow the range or types")
            trs = trs[-max_rows:]
        cols = ["t", "type", "insulin", "carbs", "rate", "duration_min", "detail", "by"]
        if include_ids:
            cols.append("id")
        rows = []
        for t in trs:
            row = [fmt_local(t.t, self.tz), t.type, _r(t.insulin, 3), _r(t.carbs, 1), _r(t.rate, 3),
                   _r(t.duration_min, 0), t.detail, t.by]
            if include_ids:
                row.append(t.id)
            rows.append(row)
        return {"columns": cols, "rows": rows,
                "meta": self.meta(s, e, units, warns, source_count=len(raw), returned=len(rows))}

    # -- 7 ------------------------------------------------------------------

    async def get_insulin_summary(self, start, end=None, group_by="day") -> dict:
        s, e = self.range(start, end)
        if group_by not in ("day", "week", "month", "none"):
            raise ToolError("group_by must be one of day, week, month, none")
        raw = await self.src.treatments(s - timedelta(days=7), e)
        trs = T.normalize_all(raw)
        warns = []
        tl = await self.timeline(s, e, trs)
        if not tl.docs:
            warns.append("no profile found, so basal outside temp basals can't be counted")
        groups = I.summarize(s, e, trs, tl if tl.docs else None, self.tz, group_by)
        out = []
        for k in sorted(groups):
            d = groups[k].out()
            d = {"label": k, **d}
            out.append(d)
        if any(g["basal_estimated"] for g in out):
            warns.append("basal_estimated: over 20% of the time had no temp basal, so the scheduled basal was assumed")
        return {"groups": out, "meta": self.meta(s, e, None, warns, source_count=sum(1 for t in trs if s <= t.t < e))}

    # -- 8 ------------------------------------------------------------------

    async def get_daily_summary(self, start, end=None, units=None, prefer_device=None) -> dict:
        s, e = self.range(start, end)
        units = await self.units(units)
        rs, warns, n = await self.readings(s, e, prefer_device)
        trs = T.normalize_all(await self.src.treatments(s - timedelta(days=7), e))
        tl = await self.timeline(s, e, trs)
        ins = I.summarize(s, e, trs, tl if tl.docs else None, self.tz, "day")
        by_day = G.grouped(rs, self.tz, "day")
        spans = self.periods(s, e, "day")
        highs = G.episodes(rs, False, 250, 120)
        cols = ["date", "coverage_pct", "mean", "cv_pct", "tir_pct", "tbr_pct", "tar_pct", "lows", "highs",
                "tdd_u", "bolus_u", "basal_u", "carbs_g", "overrides", "basal_estimated"]
        rows = []
        for day in self.ordered(spans.keys(), "day"):
            g = by_day.get(day, [])
            st = G.stats(g, s, e)
            cov = round(100 * sum(G.weights(g, s, e)) / spans[day], 1) if spans[day] else 0.0
            b = st.get("bands_pct") or {}
            it = ins.get(day)
            io = it.out() if it else {}
            n_hi = sum(1 for h in highs if h["start"].astimezone(self.tz).strftime("%Y-%m-%d") == day)
            n_ov = sum(1 for t in trs if t.type == "override" and s <= t.t < e
                       and t.t.astimezone(self.tz).strftime("%Y-%m-%d") == day)
            rows.append([
                day, cov, self.bg(st.get("mean"), units), st.get("cv_pct"),
                b.get("in_range"), _r((b.get("low") or 0) + (b.get("very_low") or 0), 1) if b else None,
                _r((b.get("high") or 0) + (b.get("very_high") or 0), 1) if b else None,
                (st.get("lows") or {}).get("l1_events"), n_hi,
                io.get("tdd_u"), _r((io.get("bolus_manual_u") or 0) + (io.get("bolus_auto_u") or 0), 2) if io else None,
                io.get("basal_u"), io.get("carbs_g"), n_ov, io.get("basal_estimated"),
            ])
        return {"columns": cols, "rows": rows,
                "meta": self.meta(s, e, units, warns, source_count=n, returned=len(rows))}

    # -- 9 ------------------------------------------------------------------

    async def get_loop_history(self, start, end=None, resolution="15m", include_predictions=False, units=None) -> dict:
        s, e = self.range(start, end, max_days=31)
        units = await self.units(units)
        if include_predictions and e - s > timedelta(hours=6):
            raise ToolError("include_predictions only works for ranges of 6 hours or less")
        res = resolution or "15m"
        if res != "raw" and res not in G.RESOLUTIONS:
            raise ToolError(f"resolution must be raw or one of {', '.join(G.RESOLUTIONS)}")
        docs = await self.src.devicestatus(s, e, keep_predictions=bool(include_predictions))
        rows = L.rows_from(docs)
        warns = []
        if not rows:
            warns.append("no loop data (openaps or loop devicestatus) in this range")
        gaps = L.gaps(rows, s, min(e, self.now()))
        gap_s = sum((b - a).total_seconds() for a, b in gaps)
        span = (e - s).total_seconds()
        uptime = round(100 * (1 - gap_s / span), 1) if span else None
        cols = ["t", "iob", "cob", "eventual_bg", "sensitivity_ratio", "temp_rate", "smb_u", "enacted"]
        out_rows = []
        preds = []
        if res == "raw":
            buckets = [(r.t, [r]) for r in rows]
        else:
            from .timeutil import bucket_start
            bk: dict[datetime, list[L.LoopRow]] = defaultdict(list)
            for r in rows:
                bk[bucket_start(r.t, self.tz, G.RESOLUTIONS[res])].append(r)
            buckets = sorted(bk.items())
        for t, rs in buckets:
            def mean(attr):
                v = [getattr(x, attr) for x in rs if getattr(x, attr) is not None]
                return sum(v) / len(v) if v else None
            last_rate = next((x.temp_rate for x in reversed(rs) if x.temp_rate is not None), None)
            smb = sum(x.smb_u or 0 for x in rs)
            out_rows.append([fmt_local(t, self.tz), _r(mean("iob"), 2), _r(mean("cob"), 0),
                             self.bg(mean("eventual_bg"), units), _r(mean("sensitivity_ratio"), 2),
                             last_rate, _r(smb, 2) if smb else None, sum(1 for x in rs if x.enacted)])
            if include_predictions:
                last = next((x for x in reversed(rs) if x.predictions), None)
                if last:
                    preds.append({"t": fmt_local(last.t, self.tz),
                                  "curves": {k: [self.bg(v, units) for v in vals[:48]]
                                             for k, vals in last.predictions.items()}})
        fails = Counter(r.failure for r in rows if r.failure)
        failures = [{"reason": k, "count": c,
                     "last": fmt_local(max(r.t for r in rows if r.failure == k), self.tz)} for k, c in fails.most_common(10)]
        out = {"columns": cols, "rows": out_rows, "uptime_pct": uptime,
               "gaps": [{"start": fmt_local(a, self.tz), "end": fmt_local(b, self.tz),
                         "minutes": round((b - a).total_seconds() / 60)} for a, b in gaps][:50],
               "failures": failures,
               "meta": self.meta(s, e, units, warns, source_count=len(docs), returned=len(out_rows), resolution=res)}
        if len(gaps) > 50:
            out["meta"]["warnings"].append(f"{len(gaps) - 50} more gaps not listed")
        if include_predictions:
            out["predictions"] = preds
        return out

    # -- 10 -----------------------------------------------------------------

    async def get_profile(self, at="now", include_changes=False, start=None, end=None, units=None) -> dict:
        units = await self.units(units)
        now = self.now()
        try:
            t = parse_time(at or "now", self.tz, now)
        except ValueError as ex:
            raise ToolError(str(ex)) from None
        t = t.astimezone(UTC)
        warns = []
        trs = T.normalize_all(await self.src.treatments(t - timedelta(days=7), t + timedelta(seconds=1)))
        tl = await self.timeline(t, t, trs)
        p = tl.at(t)
        prof = None
        if p is None:
            warns.append("no profile stored in Nightscout")
        else:
            prof = p.compact(units)
            prof["since"] = fmt_local(p.since, self.tz)
        out: dict[str, Any] = {"profile": prof}
        if include_changes:
            if start is None:
                raise ToolError("include_changes needs start (and optionally end), e.g. start='-90d'")
            s, e = self.range(start, end)
            trs2 = T.normalize_all(await self.src.treatments(s - timedelta(days=7), e))
            tl2 = P.Timeline(tl.docs, trs2, self.tz, await self.units(None))
            changes = []
            prev = tl2.at(s)
            prev_c = prev.compact(units) if prev else None
            for b in tl2.boundaries(s, e):
                cur = tl2.at(b)
                if cur is None:
                    continue
                cur_c = cur.compact(units)
                what = P.diff(prev_c, cur_c) if prev_c else ["first profile"]
                if cur.source == "profile_switch" and cur.since == b:
                    what = [f"profile switch to {cur.name} {cur.percentage:g}%"
                            + (f" shift {cur.timeshift_h:+g}h" if cur.timeshift_h else "")] + [
                        w for w in what if not w.startswith("profile ")]
                if what:
                    changes.append({"t": fmt_local(b, self.tz), "what_changed": what[:20]})
                prev_c = cur_c
            out["changes"] = changes
            out["meta"] = self.meta(s, e, units, warns)
        else:
            out["meta"] = self.meta(t, t, units, warns)
        return out

    # -- 11 -----------------------------------------------------------------

    async def compare_periods(self, a_start, a_end, b_start, b_end, units=None, prefer_device=None) -> dict:
        units = await self.units(units)
        res = {}
        metas = []
        for key, (s0, e0) in (("a", (a_start, a_end)), ("b", (b_start, b_end))):
            s, e = self.range(s0, e0)
            rs, warns, n = await self.readings(s, e, prefer_device)
            st = self.group_stats(rs, s, e, "none", units, 70, 180)[0]
            trs = T.normalize_all(await self.src.treatments(s - timedelta(days=7), e))
            tl = await self.timeline(s, e, trs)
            ins = I.summarize(s, e, trs, tl if tl.docs else None, self.tz, "none").get("all")
            days = (e - s).total_seconds() / 86400
            io = ins.out() if ins else {}
            per_day = {k: _r(io[k] / days, 2) if isinstance(io.get(k), (int, float)) and days else None
                       for k in ("tdd_u", "bolus_manual_u", "bolus_auto_u", "basal_u", "carbs_g")}
            res[key] = {"range": [fmt_local(s, self.tz), fmt_local(e, self.tz)], "days": round(days, 1),
                        "glucose": {k: v for k, v in st.items() if k != "label"},
                        "insulin_per_day": per_day, "basal_estimated": io.get("basal_estimated"),
                        "warnings": warns}
            metas.append((s, e))
        delta: dict[str, Any] = {}
        ga, gb = res["a"]["glucose"], res["b"]["glucose"]
        for k in ("mean", "median", "sd", "cv_pct", "gmi_pct", "coverage_pct"):
            if isinstance(ga.get(k), (int, float)) and isinstance(gb.get(k), (int, float)):
                delta[k] = _r(gb[k] - ga[k], 1)
        if ga.get("bands_pct") and gb.get("bands_pct"):
            delta["bands_pct"] = {k: _r(gb["bands_pct"][k] - ga["bands_pct"][k], 1) for k in ga["bands_pct"]}
        ia, ib = res["a"]["insulin_per_day"], res["b"]["insulin_per_day"]
        delta["insulin_per_day"] = {k: _r(ib[k] - ia[k], 2) for k in ia
                                    if isinstance(ia.get(k), (int, float)) and isinstance(ib.get(k), (int, float))}
        return {"a": res["a"], "b": res["b"], "delta": delta,
                "meta": self.meta(min(metas[0][0], metas[1][0]), max(metas[0][1], metas[1][1]), units,
                                  ["delta is b minus a"])}

    # -- 12 -----------------------------------------------------------------

    async def get_server_status(self) -> dict:
        now = self.now()
        st = await self.src.status()
        settings = st.get("settings") or {}
        th = settings.get("thresholds") or {}
        server = {
            "name": st.get("name"), "version": st.get("version"),
            "units": settings.get("units"),
            "thresholds": {k: th.get(k) for k in ("bgLow", "bgTargetBottom", "bgTargetTop", "bgHigh") if k in th},
            "enabled_plugins": sorted((settings.get("enable") or [])) if isinstance(settings.get("enable"), list) else None,
            "auth_default_roles": settings.get("authDefaultRoles"),
            "server_time": fmt_local(doc_time({"created_at": st.get("serverTime")}), self.tz) if st.get("serverTime") else None,
        }
        extent = {}
        for c in ("entries", "treatments", "devicestatus"):
            try:
                a, b = await self.src.extent(c)
            except NightscoutError:
                a = b = None
            extent[c] = {"earliest": fmt_local(a, self.tz), "latest": fmt_local(b, self.tz)}
        warns = []
        if all(v["earliest"] is None for v in extent.values()):
            warns.append("API v3 wasn't readable, so the data extent is unknown")
        ents = await self.src.entries(now - timedelta(days=7), now)
        devs: dict[str, list] = {}
        for e in ents:
            d = e.get("device") or "unknown"
            t = e.get("date")
            if d not in devs:
                devs[d] = [0, t]
            devs[d][0] += 1
            devs[d][1] = max(devs[d][1], t)
        trs = await self.src.treatments(now - timedelta(days=7), now)
        by: dict[str, list] = {}
        for t in trs:
            k = t.get("enteredBy") or "unknown"
            tt = doc_time(t)
            if k not in by:
                by[k] = [0, tt]
            by[k][0] += 1
            if tt and (by[k][1] is None or tt > by[k][1]):
                by[k][1] = tt
        ds = await self.src.latest("devicestatus", 200, now - timedelta(hours=24))
        dsd: dict[str, list] = {}
        for d in ds:
            k = d.get("device") or "unknown"
            tt = doc_time(d)
            if k not in dsd:
                dsd[k] = [0, tt]
            dsd[k][0] += 1
            if tt and (dsd[k][1] is None or tt > dsd[k][1]):
                dsd[k][1] = tt

        def last(ms):
            return fmt_local(datetime.fromtimestamp(ms / 1000, tz=UTC), self.tz) if isinstance(ms, (int, float)) else None

        uploaders = {
            "entries_7d": [{"device": k, "count": v[0], "last": last(v[1])} for k, v in sorted(devs.items(), key=lambda x: -x[1][0])],
            "treatments_7d": [{"entered_by": k[:40], "count": v[0], "last": fmt_local(v[1], self.tz)}
                              for k, v in sorted(by.items(), key=lambda x: -x[1][0])][:20],
            "devicestatus_24h": [{"device": k[:60], "count": v[0], "last": fmt_local(v[1], self.tz)}
                                 for k, v in sorted(dsd.items(), key=lambda x: -x[1][0])][:20],
        }
        return {"server": server, "data_extent": extent, "uploaders": uploaders,
                "meta": self.meta(now, now, None, warns)}

    # -- 13 -----------------------------------------------------------------

    async def query(self, collection, start, fields, end=None, find=None, limit=100) -> dict:
        if collection not in COLLECTIONS:
            raise ToolError(f"collection must be one of {', '.join(COLLECTIONS)}")
        if not fields or not isinstance(fields, list):
            raise ToolError("fields is required: a list of dotted paths, e.g. ['created_at', 'eventType']")
        bad = [f for f in fields if not isinstance(f, str) or not _FIELD.match(f)]
        if bad:
            raise ToolError(f"invalid field path(s): {bad}")
        limit = max(1, min(int(limit or 100), 1000))
        s, e = self.range(start, end)
        if collection == "entries":
            params: list[tuple[str, Any]] = [("find[date][$gte]", int(s.timestamp() * 1000)),
                                             ("find[date][$lt]", int(e.timestamp() * 1000))]
        elif collection in ("treatments", "devicestatus", "food"):
            params = [("find[created_at][$gte]", _iso(s - timedelta(days=1))),
                      ("find[created_at][$lt]", _iso(e + timedelta(days=1)))]
        else:  # profile
            params = []
        for k, v in (find or {}).items():
            if not isinstance(k, str) or not _FIELD.match(k):
                raise ToolError(f"invalid find key {k!r}")
            if isinstance(v, dict):
                for op, val in v.items():
                    if op not in _FIND_OPS:
                        raise ToolError(f"find operator {op!r} isn't allowed; use {', '.join(sorted(_FIND_OPS))}")
                    if isinstance(val, list):
                        params.extend((f"find[{k}][{op}][]", _scalar(x)) for x in val)
                    else:
                        params.append((f"find[{k}][{op}]", _scalar(val)))
            else:
                params.append((f"find[{k}]", _scalar(v)))
        params.append(("count", limit if collection != "profile" else 1000))
        docs = await self.src.raw(collection, params)
        warns = []
        if collection != "profile" and collection != "food":
            kept = []
            for d in docs:
                t = doc_time(d)
                if t is not None and s <= t < e:
                    kept.append(d)
            docs = kept
        elif collection == "profile":
            docs = [d for d in docs if (lambda t: t is None or s <= t < e)(P.doc_start(d))]
        docs = docs[:limit]
        if len(docs) == limit:
            warns.append("hit limit; results are the newest first, so older ones may be missing")
        rows = []
        for d in docs:
            row = [fmt_local(doc_time(d), self.tz)]
            for f in fields:
                row.append(_shrink(_dig(d, f)))
            rows.append(row)
        return {"columns": ["t"] + list(fields), "rows": rows,
                "meta": self.meta(s, e, None, warns, returned=len(rows))}


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _scalar(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    return v


def _r(v, nd):
    if v is None:
        return None
    if nd == 0:
        return int(round(v))
    return round(float(v), nd)


def _dig(d: Any, path: str) -> Any:
    cur = d
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
    return cur


def _shrink(v: Any, max_len: int = 400) -> Any:
    """Keep a single field from flooding the context."""
    if isinstance(v, str) and len(v) > max_len:
        return v[: max_len - 1] + "…"
    if isinstance(v, list) and len(v) > 50:
        return v[:50] + [f"… {len(v) - 50} more"]
    if isinstance(v, (dict, list)):
        import json
        s = json.dumps(v, default=str)
        if len(s) > 2000:
            return s[:1999] + "…"
    return v


def build_server(tools: Tools, *, host: str = "0.0.0.0", port: int = 8080, allowed_hosts: list[str] | None = None) -> FastMCP:
    from mcp.server.transport_security import TransportSecuritySettings

    sec = (TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=allowed_hosts, allowed_origins=[])
           if allowed_hosts else TransportSecuritySettings(enable_dns_rebinding_protection=False))
    mcp = FastMCP("nightscout", instructions=INSTRUCTIONS, host=host, port=port, stateless_http=True,
                  json_response=True, transport_security=sec)

    async def wrap(coro) -> CallToolResult:
        try:
            result = await coro
        except NightscoutError as e:
            raise ToolError(str(e)) from None
        # Compact JSON text (FastMCP's default pretty-prints, which multiplies the
        # token cost of columnar rows), plus the same data as structured content.
        text = json.dumps(result, separators=(",", ":"), ensure_ascii=False, default=str)
        return CallToolResult(content=[TextContent(type="text", text=text)], structuredContent=result)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request):  # noqa: ARG001
        from starlette.responses import PlainTextResponse
        return PlainTextResponse("ok")

    @mcp.tool(annotations=READ_ONLY)
    async def get_current() -> Annotated[CallToolResult, CurrentResult]:
        """Right now: latest glucose with trend and 5-minute delta, loop state (IOB, COB,
        eventual BG, last enactment), active override / temp target / temp basal / profile,
        pump reservoir and battery, and site/sensor/insulin ages. One call for a status display."""
        return await wrap(tools.get_current())

    @mcp.tool(annotations=READ_ONLY)
    async def get_glucose(start: str, end: str | None = None,
                          resolution: Literal["auto", "raw", "5m", "15m", "30m", "1h", "2h", "4h", "1d"] = "auto",
                          units: Units | None = None, prefer_device: str | None = None,
                          include_fingersticks: bool = False, max_rows: int = 300) -> Annotated[CallToolResult, TableResult]:
        """CGM readings for a range, de-duplicated across uploaders. Columnar rows.
        raw rows: [t, bg, trend]. Resampled rows: [t (local bucket start), bg mean, min, max, n].
        If the range would exceed max_rows, a coarser resolution is used and meta.resampled_from says so.
        For summaries prefer get_glucose_stats / get_daily_summary; this is for looking at the curve."""
        return await wrap(tools.get_glucose(start, end, resolution, units, prefer_device, include_fingersticks, max_rows))

    @mcp.tool(annotations=READ_ONLY)
    async def get_glucose_stats(start: str, end: str | None = None, group_by: GroupBy = "none",
                                units: Units | None = None, low: float | None = None, high: float | None = None,
                                prefer_device: str | None = None) -> Annotated[CallToolResult, StatsResult]:
        """Time-weighted CGM metrics per group: coverage_pct, mean, median, sd, cv_pct, gmi_pct
        (only for >= 14 days with >= 70% coverage), bands_pct (consensus: very_low <54, low 54-69,
        in_range 70-180, high 181-250, very_high >250, tight 70-140), lows (level 1/2 episodes),
        min, max. low/high only change pct_in_target. group_by day/week/month/weekday/hour_of_day
        uses local time."""
        return await wrap(tools.get_glucose_stats(start, end, group_by, units, low, high, prefer_device))

    @mcp.tool(annotations=READ_ONLY)
    async def get_agp(start: str, end: str | None = None, bucket_min: int = 30, units: Units | None = None,
                      prefer_device: str | None = None) -> Annotated[CallToolResult, AgpResult]:
        """Ambulatory glucose profile: for each time-of-day slot (local), percentiles
        p5/p25/p50/p75/p95 and n across the range. Usually read over 14 days."""
        return await wrap(tools.get_agp(start, end, bucket_min, units, prefer_device))

    @mcp.tool(annotations=READ_ONLY)
    async def get_glucose_events(start: str, end: str | None = None, kind: Literal["low", "high", "both"] = "both",
                                 low: float | None = None, high: float | None = None,
                                 min_duration_min: float | None = None, units: Units | None = None,
                                 prefer_device: str | None = None) -> Annotated[CallToolResult, EventsResult]:
        """Low and high episodes with treatment context. Lows follow consensus rules
        (below 70 for 15 min starts, 15 min back above ends; level 2 if it went below 54).
        Highs default to above 250 for 2 h. Each episode: start, end, duration_min, extreme,
        extreme_at, carbs_within_30m (after start), bolus_within_2h_before (manual + SMB units)."""
        return await wrap(tools.get_glucose_events(start, end, kind, low, high, min_duration_min, units, prefer_device))

    @mcp.tool(annotations=READ_ONLY)
    async def get_treatments(start: str, end: str | None = None, types: list[str] | None = None,
                             entered_by: str | None = None, max_rows: int = 300, include_ids: bool = False) -> Annotated[CallToolResult, TableResult]:
        """Treatments normalized across Trio, Loop, AAPS and tconnectsync. Columns:
        t, type, insulin, carbs, rate, duration_min, detail, by. types: bolus, smb, carbs,
        temp_basal, suspend, resume, temp_target, override, profile_switch, site_change,
        sensor_change, insulin_change, bg_check, note, other. temp_basal rows are left out
        unless asked for (they are most of the volume). entered_by matches a substring."""
        return await wrap(tools.get_treatments(start, end, types, entered_by, max_rows, include_ids))

    @mcp.tool(annotations=READ_ONLY)
    async def get_insulin_summary(start: str, end: str | None = None,
                                  group_by: Literal["day", "week", "month", "none"] = "day") -> Annotated[CallToolResult, InsulinResult]:
        """Insulin and carb totals per local day/week/month: bolus_manual_u, bolus_auto_u (SMB),
        basal_u (temp basals integrated, scheduled basal where none ran, 0 while suspended),
        tdd_u, basal_pct, scheduled_basal_u, carbs_g, carb_entries, basal_estimated (true when
        over 20% of the time relied on the scheduled basal)."""
        return await wrap(tools.get_insulin_summary(start, end, group_by))

    @mcp.tool(annotations=READ_ONLY)
    async def get_daily_summary(start: str, end: str | None = None, units: Units | None = None,
                                prefer_device: str | None = None) -> Annotated[CallToolResult, TableResult]:
        """One row per local day: coverage, mean, CV, TIR/TBR/TAR %, low and high episode
        counts, TDD, bolus, basal, carbs, overrides. The tool for joining with other daily
        data (steps, sleep, exercise) across months."""
        return await wrap(tools.get_daily_summary(start, end, units, prefer_device))

    @mcp.tool(annotations=READ_ONLY)
    async def get_loop_history(start: str, end: str | None = None,
                               resolution: Literal["raw", "5m", "15m", "30m", "1h", "2h", "4h", "1d"] = "15m",
                               include_predictions: bool = False, units: Units | None = None) -> Annotated[CallToolResult, LoopResult]:
        """Closed-loop history from devicestatus (up to 31 days per call): per bucket mean IOB,
        COB, eventual BG and sensitivity ratio, last temp rate, SMB units, enactment count;
        uptime_pct, gaps over 15 minutes, and failure reasons. include_predictions (ranges of
        6 h or less) adds the prediction curves of the last cycle in each bucket."""
        return await wrap(tools.get_loop_history(start, end, resolution, include_predictions, units))

    @mcp.tool(annotations=READ_ONLY)
    async def get_profile(at: str = "now", include_changes: bool = False, start: str | None = None,
                          end: str | None = None, units: Units | None = None) -> Annotated[CallToolResult, ProfileResult]:
        """Therapy settings active at `at`: basal, ISF, carb ratio and target schedules, DIA,
        total daily basal; Profile Switch percentage and timeshift applied. With
        include_changes and a start/end range, lists when the stored profile changed or a switch
        happened, as readable diffs like 'basal 06:00 0.85->0.9'."""
        return await wrap(tools.get_profile(at, include_changes, start, end, units))

    @mcp.tool(annotations=READ_ONLY)
    async def compare_periods(a_start: str, a_end: str, b_start: str, b_end: str, units: Units | None = None,
                              prefer_device: str | None = None) -> Annotated[CallToolResult, CompareResult]:
        """Glucose metrics and per-day insulin for two periods side by side, with deltas (b minus a).
        For before/after a settings change, app release or routine change."""
        return await wrap(tools.compare_periods(a_start, a_end, b_start, b_end, units, prefer_device))

    @mcp.tool(annotations=READ_ONLY)
    async def get_server_status() -> Annotated[CallToolResult, StatusResult]:
        """Nightscout version, units, thresholds and plugins; how far back each collection's data
        goes; and which uploaders sent data recently (CGM devices and treatment sources over 7 days,
        devicestatus devices over 24 h) with last-seen times."""
        return await wrap(tools.get_server_status())

    @mcp.tool(annotations=READ_ONLY)
    async def query(collection: Literal["entries", "treatments", "devicestatus", "profile", "food"],
                    start: str, fields: list[str], end: str | None = None,
                    find: dict[str, Any] | None = None, limit: int = 100) -> Annotated[CallToolResult, QueryResult]:
        """Read-only escape hatch for raw documents. Returns only the listed `fields`
        (dotted paths, e.g. ['eventType', 'openaps.suggested.reason']) for documents in the range,
        newest first. find adds Nightscout filters: {'eventType': 'Note'} or
        {'insulin': {'$gte': 2}} (operators $eq $ne $gt $gte $lt $lte $in $nin $exists).
        limit default 100, max 1000. Use the other tools first."""
        return await wrap(tools.query(collection, start, fields, end, find, limit))

    return mcp
