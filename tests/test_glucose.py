from datetime import datetime, timedelta

import pytest

from nightscout_mcp import glucose as G

from conftest import TZ, UTC, make_entries

T0 = datetime(2026, 11, 10, 5, 0, tzinfo=UTC)  # local midnight EST


def series(values, start=T0, step=5, device="share2"):
    return [G.Reading(start + timedelta(minutes=step * i), float(v), "Flat", device) for i, v in enumerate(values)]


def test_dedup_two_uploaders_prefers_primary_and_fills_gaps():
    day_end = T0 + timedelta(days=1)
    ents = make_entries(T0, day_end, gap=(T0 + timedelta(hours=3), T0 + timedelta(hours=4)),
                        second_uploader_day=(T0, day_end))
    raw = G.readings_from_entries(ents)
    rs, info = G.dedup(raw)
    assert info.primary == "share2"
    assert set(info.devices) == {"share2", "xDrip-DexcomG7"}
    # The second uploader has nothing in the gap either (same made-up stream), so no fill there,
    # and none of its near-duplicate readings are kept.
    assert info.filled == 0
    assert all(r.device == "share2" for r in rs)


def test_dedup_fills_from_secondary():
    a = series([100] * 12)                      # 00:00-00:55 share2
    b = series([200] * 24, device="xdrip")      # 00:00-01:55 xdrip
    rs, info = G.dedup(a + b, prefer_device="share")
    assert info.primary == "share2"
    assert info.filled == 12
    assert len(rs) == 24


def test_time_weighting_ignores_gaps():
    rs = series([100] * 12) + series([300] * 1, start=T0 + timedelta(hours=5))
    st = G.stats(rs, T0, T0 + timedelta(hours=6))
    # 11 readings x 5 min, the last before the gap counts 6 min (the cap), then 1 x 5 min, out of 6 h
    assert st["coverage_pct"] == pytest.approx(100 * 66 / 360, abs=0.1)
    assert st["mean"] == pytest.approx((100 * 61 + 300 * 5) / 66, rel=1e-3)


def test_bands_and_tight():
    vals = [50] * 2 + [60] * 2 + [100] * 4 + [160] * 4 + [200] * 4 + [300] * 4
    rs = series(vals)
    st = G.stats(rs, T0, rs[-1].t + timedelta(minutes=5))
    b = st["bands_pct"]
    assert b["very_low"] == pytest.approx(10)
    assert b["low"] == pytest.approx(10)
    assert b["in_range"] == pytest.approx(40)
    assert b["high"] == pytest.approx(20)
    assert b["very_high"] == pytest.approx(20)
    assert b["tight"] == pytest.approx(20)


def test_gmi_needs_14_days_and_coverage():
    short = series([150] * 288)
    assert G.stats(short, T0, T0 + timedelta(days=1))["gmi_pct"] is None
    long = series([150] * (288 * 14))
    st = G.stats(long, T0, T0 + timedelta(days=14))
    assert st["gmi_pct"] == pytest.approx(3.31 + 0.02392 * 150, abs=0.05)


def test_low_episodes_consensus():
    # 10 min below 70: not an episode
    rs = series([100] * 6 + [65] * 2 + [100] * 6)
    assert G.episodes(rs, True, 70, 15) == []
    # 20 min below, a 10-minute blip back up, 15 min below, then recovery: one episode
    rs = series([100] * 6 + [65] * 4 + [75] * 2 + [60] * 3 + [100] * 6)
    eps = G.episodes(rs, True, 70, 15)
    assert len(eps) == 1
    assert eps[0]["extreme"] == 60
    # level 2
    rs = series([100] * 6 + [50] * 4 + [100] * 6)
    assert len(G.episodes(rs, True, 54, 15)) == 1


def test_high_episode_needs_two_hours():
    rs = series([150] * 6 + [270] * 20 + [150] * 6)  # 100 minutes high
    assert G.episodes(rs, False, 250, 120) == []
    rs = series([150] * 6 + [270] * 30 + [150] * 6)  # 150 minutes
    eps = G.episodes(rs, False, 250, 120)
    assert len(eps) == 1 and eps[0]["duration_min"] == 150


def test_resample_and_pick_resolution():
    rs = series([100 + i % 10 for i in range(288 * 3)])
    res, from_ = G.pick_resolution(rs, TZ, "raw", 300)
    assert res == "15m" and from_ == "raw"   # 3 days: 864 raw rows, 288 at 15 min
    res, from_ = G.pick_resolution(rs, TZ, "auto", 300)
    assert res == "15m" and from_ is None
    res, from_ = G.pick_resolution(rs, TZ, "auto", 100)
    assert res == "1h"
    rows = G.resample(rs, TZ, 60)
    assert len(rows) == 72
    t, mean, lo, hi, n = rows[0]
    assert n == 12 and lo <= mean <= hi


def test_agp():
    rs = series([100 + (i % 288) / 10 for i in range(288 * 7)])
    out = G.agp(rs, TZ, 60)
    assert len(out) == 24
    assert out[0]["slot"] == "00:00"
    assert out[0]["p5"] <= out[0]["p50"] <= out[0]["p95"]
    assert out[0]["n"] == 12 * 7


def test_invalid_values_dropped():
    ents = [{"type": "sgv", "sgv": 5, "date": int(T0.timestamp() * 1000)},
            {"type": "sgv", "sgv": 39, "date": int(T0.timestamp() * 1000) + 300000},
            {"type": "mbg", "mbg": 100, "date": int(T0.timestamp() * 1000)}]
    rs = G.readings_from_entries(ents)
    assert [r.mgdl for r in rs] == [39]
