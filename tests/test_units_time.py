from datetime import datetime, timedelta

import pytest

from nightscout_mcp import timeutil as tu
from nightscout_mcp.units import MMOL, in_bg, normalize_units, out_bg

from conftest import NOW, TZ, UTC


def test_relative_and_keywords():
    assert tu.parse_time("-3h", TZ, NOW) == NOW - timedelta(hours=3)
    assert tu.parse_time("-2w", TZ, NOW) == NOW - timedelta(weeks=2)
    assert tu.parse_time("now", TZ, NOW) == NOW
    today = tu.parse_time("today", TZ, NOW)
    assert today.astimezone(TZ).hour == 0 and today.astimezone(TZ).date().isoformat() == "2026-11-20"
    y = tu.parse_time("yesterday", TZ, NOW)
    assert y.astimezone(TZ).date().isoformat() == "2026-11-19"
    assert tu.parse_time("yesterday", TZ, NOW, is_end=True) == today


def test_bare_date_end_includes_whole_day():
    s, e = tu.resolve_range("2026-11-10", "2026-11-10", TZ, NOW)
    assert (e - s) == timedelta(days=1)
    assert s.astimezone(TZ).hour == 0


def test_offsetless_datetime_is_local():
    t = tu.parse_time("2026-11-10T06:30", TZ, NOW)
    assert t.astimezone(TZ).hour == 6 and t.astimezone(TZ).minute == 30


def test_range_errors():
    with pytest.raises(ValueError):
        tu.resolve_range("-1d", "-2d", TZ, NOW)
    with pytest.raises(ValueError):
        tu.resolve_range("-500d", None, TZ, NOW)
    with pytest.raises(ValueError):
        tu.parse_time("last tuesday", TZ, NOW)


def test_end_capped_at_now():
    s, e = tu.resolve_range("-1d", "2030-01-01", TZ, NOW)
    assert e == NOW


def test_dst_day_is_25_hours():
    s, e = tu.resolve_range("2026-11-01", "2026-11-01", TZ, NOW)
    assert (e - s) == timedelta(hours=25)
    assert len(tu.local_day_starts(s, e, TZ)) == 1


def test_bucket_alignment_local():
    t = datetime(2026, 11, 10, 15, 47, tzinfo=UTC)  # 10:47 EST
    b = tu.bucket_start(t, TZ, 60)
    assert b.astimezone(TZ).strftime("%H:%M") == "10:00"
    d = tu.bucket_start(t, TZ, 1440)
    assert d.astimezone(TZ).strftime("%H:%M") == "00:00"


def test_ns_time_formats():
    a = tu.parse_ns_time("2026-11-10T15:00:00.000Z")
    b = tu.parse_ns_time("2026-11-10T10:00:00-05:00")
    c = tu.parse_ns_time(int(a.timestamp() * 1000))
    d = tu.parse_ns_time("2026-11-10T15:00:00")  # no offset: UTC by Nightscout convention
    assert a == b == c == d


def test_units():
    assert normalize_units("mg/dl") == "mg/dL"
    assert normalize_units("mmol") == MMOL
    assert out_bg(180, MMOL) == 10.0
    assert out_bg(123.4, "mg/dL") == 123
    assert in_bg(3.9, MMOL) == pytest.approx(70.2)
    with pytest.raises(ValueError):
        normalize_units("furlongs")
