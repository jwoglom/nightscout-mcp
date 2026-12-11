"""CGM readings: de-duplication, time weighting, stats, resampling, AGP, episodes.

Definitions follow the international consensus on CGM metrics (Battelino et
al., Diabetes Care 2019 and 2023 update):
  very low  < 54 mg/dL
  low       54-69
  in range  70-180
  high      181-250
  very high > 250
  tight     70-140 (time in tight range)
GMI (%) = 3.31 + 0.02392 x mean mg/dL, reported only for >= 14 days with
>= 70% CGM coverage.
Hypoglycaemia episodes: level 1 < 70, level 2 < 54; an episode starts after
>= 15 minutes below the threshold and ends after >= 15 minutes at or above it.
"""

from __future__ import annotations

import math
import statistics
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .timeutil import UTC, bucket_start, group_key

MIN_VALID = 39   # Dexcom reports values below 40 as 39 ("LOW"); below that are error codes.
MAX_VALID = 401  # 401 is "HIGH"
DUP_WINDOW = timedelta(seconds=150)

BANDS = ("very_low", "low", "in_range", "high", "very_high")


@dataclass(frozen=True)
class Reading:
    t: datetime        # UTC
    mgdl: float
    trend: str | None
    device: str | None


def band(v: float) -> str:
    if v < 54:
        return "very_low"
    if v < 70:
        return "low"
    if v <= 180:
        return "in_range"
    if v <= 250:
        return "high"
    return "very_high"


def readings_from_entries(entries: list[dict]) -> list[Reading]:
    out = []
    for e in entries:
        if e.get("type", "sgv") != "sgv":
            continue
        v = e.get("sgv")
        d = e.get("date")
        if not isinstance(v, (int, float)) or not isinstance(d, (int, float)):
            continue
        if v < MIN_VALID or v > MAX_VALID:
            continue
        out.append(Reading(datetime.fromtimestamp(d / 1000, tz=UTC), float(v), e.get("direction"), e.get("device")))
    out.sort(key=lambda r: r.t)
    return out


def fingersticks_from(entries: list[dict], treatments: list[dict]) -> list[tuple[datetime, float, str]]:
    from .timeutil import doc_time
    from .units import MMOL, normalize_units, to_mgdl

    out = []
    for e in entries:
        if e.get("type") == "mbg" and isinstance(e.get("mbg"), (int, float)):
            out.append((datetime.fromtimestamp(e["date"] / 1000, tz=UTC), float(e["mbg"]), e.get("device") or ""))
    for t in treatments:
        if t.get("eventType") == "BG Check" and isinstance(t.get("glucose"), (int, float)):
            try:
                u = normalize_units(t.get("units"), default="mg/dL")
            except ValueError:
                u = "mg/dL"
            v = to_mgdl(t["glucose"], u)
            if u == "mg/dL" and t["glucose"] < 35:  # unlabelled mmol value
                v = to_mgdl(t["glucose"], MMOL)
            tt = doc_time(t)
            if tt is not None:
                out.append((tt, v, t.get("enteredBy") or ""))
    out.sort(key=lambda x: x[0])
    # The same fingerstick often arrives as both an mbg entry and a BG Check.
    deduped: list[tuple[datetime, float, str]] = []
    for x in out:
        if deduped and abs((x[0] - deduped[-1][0]).total_seconds()) < 300 and abs(x[1] - deduped[-1][1]) < 1.5:
            continue
        deduped.append(x)
    return deduped


@dataclass
class DedupInfo:
    devices: dict[str, int]
    primary: str | None
    filled: int
    dropped: int


def dedup(readings: list[Reading], prefer_device: str | None = None) -> tuple[list[Reading], DedupInfo]:
    """One reading stream from possibly several uploaders.

    The primary device (prefer_device, else the one with most readings) is
    kept as is; readings from other devices only fill times where the primary
    has nothing within 2.5 minutes. Exact repeats are dropped.
    """
    seen = set()
    uniq: list[Reading] = []
    for r in readings:
        key = (r.device, int(r.t.timestamp()))
        if key in seen:
            continue
        seen.add(key)
        uniq.append(r)
    counts = Counter((r.device or "unknown") for r in uniq)
    if not uniq:
        return [], DedupInfo({}, None, 0, len(readings))
    primary = None
    if prefer_device:
        matches = [d for d in counts if prefer_device.lower() in d.lower()]
        if matches:
            primary = max(matches, key=lambda d: counts[d])
    if primary is None:
        primary = counts.most_common(1)[0][0]

    kept = sorted((r for r in uniq if (r.device or "unknown") == primary), key=lambda r: r.t)
    times = [r.t for r in kept]
    filled = 0
    for r in sorted((r for r in uniq if (r.device or "unknown") != primary), key=lambda r: r.t):
        i = bisect_left(times, r.t)
        near = False
        for j in (i - 1, i):
            if 0 <= j < len(times) and abs(times[j] - r.t) < DUP_WINDOW:
                near = True
                break
        if not near:
            times.insert(i, r.t)
            kept.insert(i, r)
            filled += 1
    return kept, DedupInfo(dict(counts), primary, filled, len(readings) - len(kept))


def nominal_interval(readings: list[Reading]) -> timedelta:
    if len(readings) < 3:
        return timedelta(minutes=5)
    gaps = [(b.t - a.t).total_seconds() for a, b in zip(readings, readings[1:]) if b.t > a.t]
    if not gaps:
        return timedelta(minutes=5)
    return timedelta(seconds=max(60.0, statistics.median(gaps)))


def weights(readings: list[Reading], start: datetime, end: datetime) -> list[float]:
    """Seconds of time each reading stands for, clipped to [start, end).

    A reading covers the time until the next one, capped at max(6 min,
    1.2 x the typical interval), so gaps count as missing, not as the last value.
    """
    if not readings:
        return []
    nom = nominal_interval(readings)
    cap = max(timedelta(minutes=6), nom * 1.2)
    out = []
    for i, r in enumerate(readings):
        nxt = readings[i + 1].t if i + 1 < len(readings) else r.t + nom
        span_end = min(nxt, r.t + cap, end)
        span_start = max(r.t, start)
        out.append(max(0.0, (span_end - span_start).total_seconds()))
    return out


def _wquantile(vals: list[float], ws: list[float], q: float) -> float:
    pairs = sorted(zip(vals, ws))
    total = sum(w for _, w in pairs)
    if total <= 0:
        return statistics.median(vals)
    acc = 0.0
    for v, w in pairs:
        acc += w
        if acc >= q * total:
            return v
    return pairs[-1][0]


def episodes(
    readings: list[Reading],
    below: bool,
    threshold: float,
    start_min: float,
    end_min: float = 15,
    max_gap: timedelta = timedelta(minutes=30),
) -> list[dict]:
    """Episodes of glucose below (or above) a threshold.

    Starts once readings stay past the threshold for `start_min` minutes;
    ends once they stay back for `end_min` minutes, or at a data gap.
    Durations count each reading as one nominal interval.
    """
    if not readings:
        return []
    nom = nominal_interval(readings)

    def past(v: float) -> bool:
        return v < threshold if below else v > threshold

    # Split into contiguous runs of past / not-past, breaking at gaps.
    runs: list[tuple[bool, list[Reading]]] = []
    for r in readings:
        p = past(r.mgdl)
        if runs and runs[-1][0] == p and r.t - runs[-1][1][-1].t <= max_gap:
            runs[-1][1].append(r)
        else:
            runs.append((p, [r]))

    def dur(rs: list[Reading]) -> float:
        return ((rs[-1].t - rs[0].t) + nom).total_seconds() / 60

    eps: list[dict] = []
    cur: list[Reading] | None = None
    for i, (p, rs) in enumerate(runs):
        if p:
            if cur is not None:
                cur.extend(rs)
            elif dur(rs) >= start_min:
                cur = list(rs)
        elif cur is not None:
            gap_break = rs[0].t - cur[-1].t > max_gap
            if dur(rs) >= end_min or gap_break or i == len(runs) - 1:
                eps.append(_episode(cur, below, nom))
                cur = None
            # A short excursion back is absorbed into the episode.
    if cur is not None:
        eps.append(_episode(cur, below, nom))
    return eps


def _episode(rs: list[Reading], below: bool, nom: timedelta) -> dict:
    pastvals = rs
    ext = min(pastvals, key=lambda r: r.mgdl) if below else max(pastvals, key=lambda r: r.mgdl)
    s, e = rs[0].t, rs[-1].t + nom
    return {"start": s, "end": e, "duration_min": round((e - s).total_seconds() / 60),
            "extreme": ext.mgdl, "extreme_at": ext.t}


def stats(readings: list[Reading], start: datetime, end: datetime, low: float = 70, high: float = 180) -> dict:
    """Time-weighted stats in mg/dL (caller converts units)."""
    span = (end - start).total_seconds()
    ws = weights(readings, start, end)
    pairs = [(r, w) for r, w in zip(readings, ws) if w > 0]
    covered = sum(w for _, w in pairs)
    res: dict = {"coverage_pct": round(100 * covered / span, 1) if span > 0 else 0.0, "readings": len(pairs)}
    if not pairs:
        res.update({"mean": None})
        return res
    vals = [r.mgdl for r, _ in pairs]
    wts = [w for _, w in pairs]
    mean = sum(v * w for v, w in zip(vals, wts)) / covered
    var = sum(w * (v - mean) ** 2 for v, w in zip(vals, wts)) / covered
    sd = math.sqrt(var)
    bands = defaultdict(float)
    tight = 0.0
    target = 0.0
    for v, w in zip(vals, wts):
        bands[band(v)] += w
        if 70 <= v <= 140:
            tight += w
        if low <= v <= high:
            target += w
    res.update({
        "mean": mean,
        "median": _wquantile(vals, wts, 0.5),
        "sd": sd,
        "cv_pct": round(100 * sd / mean, 1) if mean else None,
        "bands_pct": {b: round(100 * bands[b] / covered, 1) for b in BANDS} | {"tight": round(100 * tight / covered, 1)},
        "pct_in_target": round(100 * target / covered, 1),
        "min": min(vals),
        "max": max(vals),
        "lows": {
            "l1_events": len(episodes(readings, True, 70, 15)),
            "l2_events": len(episodes(readings, True, 54, 15)),
        },
    })
    days = span / 86400
    if days >= 14 and res["coverage_pct"] >= 70:
        res["gmi_pct"] = round(3.31 + 0.02392 * mean, 1)
    else:
        res["gmi_pct"] = None
    return res


def resample(readings: list[Reading], tz: ZoneInfo, minutes: int) -> list[tuple[datetime, float, float, float, int]]:
    """Local-clock buckets: (bucket start, mean, min, max, n)."""
    buckets: dict[datetime, list[float]] = defaultdict(list)
    for r in readings:
        buckets[bucket_start(r.t, tz, minutes)].append(r.mgdl)
    return [(t, sum(v) / len(v), min(v), max(v), len(v)) for t, v in sorted(buckets.items())]


RESOLUTIONS = {"5m": 5, "15m": 15, "30m": 30, "1h": 60, "2h": 120, "4h": 240, "1d": 1440}


def pick_resolution(readings: list[Reading], tz: ZoneInfo, requested: str, max_rows: int) -> tuple[str, str | None]:
    """Return (resolution used, resolution asked for if it had to be coarsened)."""
    order = ["raw"] + list(RESOLUTIONS)
    if requested not in order and requested != "auto":
        raise ValueError(f"resolution must be one of auto, {', '.join(order)}")

    def rows(res: str) -> int:
        if res == "raw":
            return len(readings)
        return len({bucket_start(r.t, tz, RESOLUTIONS[res]) for r in readings})

    start_idx = 0 if requested == "auto" else order.index(requested)
    for res in order[start_idx:]:
        if rows(res) <= max_rows:
            return res, (None if res == requested or requested == "auto" else requested)
    return "1d", (None if requested == "1d" else requested)


def agp(readings: list[Reading], tz: ZoneInfo, bucket_min: int) -> list[dict]:
    slots: dict[int, list[float]] = defaultdict(list)
    for r in readings:
        local = r.t.astimezone(tz)
        m = local.hour * 60 + local.minute
        slots[(m // bucket_min) * bucket_min].append(r.mgdl)
    out = []
    for m in sorted(slots):
        v = sorted(slots[m])
        if len(v) < 2:
            qs = [v[0]] * 5
        else:
            q = statistics.quantiles(v, n=20, method="inclusive")  # 5% steps
            qs = [q[0], q[4], statistics.median(v), q[14], q[18]]
        out.append({"slot": f"{m // 60:02d}:{m % 60:02d}", "p5": qs[0], "p25": qs[1], "p50": qs[2],
                    "p75": qs[3], "p95": qs[4], "n": len(v)})
    return out


def grouped(readings: list[Reading], tz: ZoneInfo, group_by: str) -> dict[str, list[Reading]]:
    g: dict[str, list[Reading]] = defaultdict(list)
    for r in readings:
        g[group_key(r.t, tz, group_by)].append(r)
    return g
