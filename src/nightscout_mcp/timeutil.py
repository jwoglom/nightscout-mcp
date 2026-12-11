"""Time parsing and formatting.

Inputs from agents are local-time oriented ("today", "-7d", "2026-11-01"),
Nightscout stores UTC epoch millis (entries) or ISO strings (everything
else). Everything inside the server is an aware datetime in UTC; output is
local wall-clock time at minute precision.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

UTC = timezone.utc

_REL = re.compile(r"^([+-])\s*(\d+(?:\.\d+)?)\s*(m|min|mins|h|hr|hrs|d|day|days|w|wk|wks)$", re.I)
_UNIT_SECONDS = {
    "m": 60, "min": 60, "mins": 60,
    "h": 3600, "hr": 3600, "hrs": 3600,
    "d": 86400, "day": 86400, "days": 86400,
    "w": 604800, "wk": 604800, "wks": 604800,
}
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def local_midnight(d: date, tz: ZoneInfo) -> datetime:
    """Midnight at the start of local day `d`, as an aware datetime."""
    return datetime.combine(d, time(0), tzinfo=tz)


def parse_time(value: str | int | float | None, tz: ZoneInfo, now: datetime, *, is_end: bool = False) -> datetime:
    """Parse an agent-supplied time.

    Accepts: now, today, yesterday, relative (-3h, -7d, -12w, -90m),
    ISO date (local midnight; as an end, the following midnight, so the
    whole day is included), ISO datetime (local if no offset), or epoch
    milliseconds.
    """
    if value is None or (isinstance(value, str) and value.strip() == ""):
        if is_end:
            return now
        raise ValueError("a start time is required, e.g. '-7d', 'today' or '2026-11-01'")

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _from_epoch(value)

    s = str(value).strip()
    low = s.lower()
    today = now.astimezone(tz).date()

    if low == "now":
        return now
    if low == "today":
        return now if is_end else local_midnight(today, tz)
    if low == "yesterday":
        return local_midnight(today if is_end else today - timedelta(days=1), tz)

    m = _REL.match(s)
    if m:
        sign = -1 if m.group(1) == "-" else 1
        secs = float(m.group(2)) * _UNIT_SECONDS[m.group(3).lower()]
        return now + timedelta(seconds=sign * secs)

    if s.isdigit():
        return _from_epoch(int(s))

    if _DATE.match(s):
        d = date.fromisoformat(s)
        return local_midnight(d + timedelta(days=1) if is_end else d, tz)

    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(
            f"can't read time {s!r}; use now, today, yesterday, -3h, -7d, -12w, "
            "2026-11-01 or 2026-11-01T06:30"
        ) from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt


def _from_epoch(v: float) -> datetime:
    # Accept seconds or milliseconds.
    if v < 1e11:
        v *= 1000
    return datetime.fromtimestamp(v / 1000, tz=UTC)


def resolve_range(
    start: Any, end: Any, tz: ZoneInfo, now: datetime, *, max_days: float = 400
) -> tuple[datetime, datetime]:
    s = parse_time(start, tz, now)
    e = parse_time(end, tz, now, is_end=True)
    if e > now:
        e = now
    if s >= e:
        raise ValueError("start must be before end (and before now)")
    if (e - s) > timedelta(days=max_days):
        raise ValueError(f"range is longer than {max_days:g} days; split it into several calls")
    return s.astimezone(UTC), e.astimezone(UTC)


def parse_ns_time(v: Any) -> datetime | None:
    """Parse a timestamp as stored by Nightscout uploaders. Returns UTC."""
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return _from_epoch(v)
    s = str(v).strip()
    if s.isdigit():
        return _from_epoch(int(s))
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        # Nightscout's convention for offset-less strings is UTC.
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def doc_time(doc: dict) -> datetime | None:
    """Best timestamp of a Nightscout document of any collection."""
    for key in ("date", "mills"):
        if isinstance(doc.get(key), (int, float)) and not isinstance(doc.get(key), bool):
            return _from_epoch(doc[key])
    for key in ("created_at", "timestamp", "dateString", "startDate"):
        t = parse_ns_time(doc.get(key))
        if t is not None:
            return t
    return None


def fmt_local(dt: datetime | None, tz: ZoneInfo) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(tz).strftime("%Y-%m-%dT%H:%M")


def fmt_hm(dt: datetime, tz: ZoneInfo) -> str:
    return dt.astimezone(tz).strftime("%H:%M")


def tz_offset_str(dt: datetime, tz: ZoneInfo) -> str:
    off = dt.astimezone(tz).utcoffset() or timedelta(0)
    total = int(off.total_seconds() // 60)
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    return f"{sign}{total // 60:02d}:{total % 60:02d}"


def tz_meta(start: datetime, end: datetime, tz: ZoneInfo) -> str:
    """tz name plus offset; both offsets when the range crosses a DST change."""
    a, b = tz_offset_str(start, tz), tz_offset_str(end, tz)
    return f"{tz.key} ({a})" if a == b else f"{tz.key} ({a} to {b})"


def local_day_starts(start: datetime, end: datetime, tz: ZoneInfo) -> list[datetime]:
    """Local midnights of every local day touching [start, end), as UTC."""
    d = start.astimezone(tz).date()
    last = (end - timedelta(microseconds=1)).astimezone(tz).date()
    out = []
    while d <= last:
        out.append(local_midnight(d, tz).astimezone(UTC))
        d += timedelta(days=1)
    return out


def bucket_start(dt: datetime, tz: ZoneInfo, minutes: int) -> datetime:
    """Start of the local-clock bucket of `minutes` width containing dt (UTC out).

    Buckets are aligned to local midnight, so 1h buckets start on local hours
    and 1d buckets are local days, including on DST-change days.
    """
    local = dt.astimezone(tz)
    midnight = local_midnight(local.date(), tz)
    if minutes >= 1440:
        return midnight.astimezone(UTC)
    # Minutes since local midnight on the wall clock.
    wall = local.hour * 60 + local.minute
    b = (wall // minutes) * minutes
    bt = datetime.combine(local.date(), time(b // 60, b % 60), tzinfo=tz)
    return bt.astimezone(UTC)


def group_key(dt: datetime, tz: ZoneInfo, group_by: str) -> str:
    local = dt.astimezone(tz)
    if group_by == "none":
        return "all"
    if group_by == "day":
        return local.strftime("%Y-%m-%d")
    if group_by == "week":
        monday = local.date() - timedelta(days=local.weekday())
        return f"week of {monday.isoformat()}"
    if group_by == "month":
        return local.strftime("%Y-%m")
    if group_by == "weekday":
        return local.strftime("%a")
    if group_by == "hour_of_day":
        return f"{local.hour:02d}:00"
    raise ValueError("group_by must be one of none, day, week, month, weekday, hour_of_day")


WEEKDAY_ORDER = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
