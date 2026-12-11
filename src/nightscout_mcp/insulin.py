"""Insulin totals: bolus (manual and automatic), basal integrated from temp basals.

Basal delivered = temp basal rates where a temp basal was running, 0 while
suspended, and the scheduled basal of the active profile otherwise. When the
scheduled fill covers more than 20% of a group's time the basal is flagged
as estimated: a missing upload (or a suspend that wasn't recorded) would make
it wrong.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .profile import Timeline
from .timeutil import UTC, group_key, local_day_starts, local_midnight
from .treatments import Treatment

FILL_FLAG = 0.20
MIN = timedelta(minutes=1)


@dataclass
class Totals:
    bolus_manual_u: float = 0.0
    bolus_auto_u: float = 0.0
    basal_u: float = 0.0
    scheduled_basal_u: float = 0.0
    carbs_g: float = 0.0
    carb_entries: int = 0
    fill_min: int = 0
    total_min: int = 0
    no_profile_min: int = 0

    def out(self) -> dict:
        tdd = self.bolus_manual_u + self.bolus_auto_u + self.basal_u
        fill = self.fill_min / self.total_min if self.total_min else 0
        d = {
            "bolus_manual_u": round(self.bolus_manual_u, 2),
            "bolus_auto_u": round(self.bolus_auto_u, 2),
            "basal_u": round(self.basal_u, 2),
            "tdd_u": round(tdd, 2),
            "basal_pct": round(100 * self.basal_u / tdd, 1) if tdd > 0 else None,
            "scheduled_basal_u": round(self.scheduled_basal_u, 2),
            "carbs_g": round(self.carbs_g, 1),
            "carb_entries": self.carb_entries,
            "basal_estimated": fill > FILL_FLAG or self.no_profile_min > 0,
            "scheduled_fill_pct": round(100 * fill, 1),
        }
        return d


@dataclass
class _Interval:
    start: datetime
    end: datetime
    rate: float | None
    percent: float | None = None


def _temp_intervals(treatments: list[Treatment]) -> list[_Interval]:
    temps = [t for t in treatments if t.type == "temp_basal"]
    temps.sort(key=lambda t: t.t)
    out = []
    for i, t in enumerate(temps):
        dur = t.duration_min or 0
        end = t.t + timedelta(minutes=dur)
        if i + 1 < len(temps):
            end = min(end, temps[i + 1].t)
        if end <= t.t:
            continue
        pct = None
        if t.rate is None:
            raw = t.raw.get("percent")
            pct = float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else None
            if pct is None:
                continue
        out.append(_Interval(t.t, end, t.rate, pct))
    return out


def _suspend_intervals(treatments: list[Treatment]) -> list[_Interval]:
    evs = sorted((t for t in treatments if t.type in ("suspend", "resume", "temp_basal")), key=lambda t: t.t)
    out = []
    for i, t in enumerate(evs):
        if t.type != "suspend":
            continue
        end = None
        if t.duration_min:
            end = t.t + timedelta(minutes=t.duration_min)
        for nxt in evs[i + 1:]:
            if nxt.type in ("resume", "temp_basal", "suspend"):
                end = min(end, nxt.t) if end else nxt.t
                break
        if end is None:
            end = t.t + timedelta(hours=2)  # unclosed suspend: assume no longer than 2 h
        out.append(_Interval(t.t, end, 0.0))
    return out


def _find(intervals: list[_Interval], starts: list[datetime], t: datetime) -> _Interval | None:
    i = bisect_right(starts, t) - 1
    if i >= 0 and intervals[i].start <= t < intervals[i].end:
        return intervals[i]
    return None


def summarize(
    start: datetime,
    end: datetime,
    treatments: list[Treatment],
    timeline: Timeline | None,
    tz: ZoneInfo,
    group_by: str,
) -> dict[str, Totals]:
    groups: dict[str, Totals] = defaultdict(Totals)

    for t in treatments:
        if not (start <= t.t < end):
            continue
        g = groups[group_key(t.t, tz, group_by)]
        if t.type in ("bolus", "smb") and t.insulin:
            if t.type == "smb":
                g.bolus_auto_u += t.insulin
            else:
                g.bolus_manual_u += t.insulin
        if t.carbs and t.type in ("bolus", "smb", "carbs"):
            g.carbs_g += t.carbs
            g.carb_entries += 1

    temps = _temp_intervals(treatments)
    tstarts = [x.start for x in temps]
    susp = _suspend_intervals(treatments)
    sstarts = [x.start for x in susp]

    # Walk minute by minute, one local day at a time.
    for day in local_day_starts(start, end, tz):
        nxt = local_midnight(day.astimezone(tz).date() + timedelta(days=1), tz).astimezone(UTC)
        key = group_key(day, tz, group_by)
        g = groups[key]
        m = max(day, start).replace(second=0, microsecond=0)
        stop = min(nxt, end)
        prof = None
        prof_until = m
        bounds = timeline.boundaries(m, stop) if timeline else []
        while m < stop:
            if timeline is not None and (prof is None or m >= prof_until):
                prof = timeline.at(m)
                later = [b for b in bounds if b > m]
                prof_until = later[0] if later else stop
            sched = prof.basal_at(m) if prof is not None else None
            g.total_min += 1
            if sched is not None:
                g.scheduled_basal_u += sched / 60
            if _find(susp, sstarts, m):
                pass  # suspended: nothing delivered
            else:
                tb = _find(temps, tstarts, m)
                if tb is not None:
                    if tb.rate is not None:
                        g.basal_u += tb.rate / 60
                    elif sched is not None:
                        g.basal_u += sched * (100 + (tb.percent or 0)) / 100 / 60
                elif sched is not None:
                    g.basal_u += sched / 60
                    g.fill_min += 1
                else:
                    g.no_profile_min += 1
                    g.fill_min += 1
            m += MIN
    return dict(groups)
