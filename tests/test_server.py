"""Every tool through the MCP layer, on made-up data."""

import json
from datetime import timedelta

import pytest

from nightscout_mcp.server import Tools, build_server

from conftest import NOW, START, FakeFetcher, iso, make_entries, make_source, profile_doc


def treatments():
    out = []
    t = START
    i = 0
    while t < NOW:
        out.append({"_id": f"tb{i}", "eventType": "Temp Basal", "absolute": 0.9, "duration": 30,
                    "created_at": iso(t), "enteredBy": "Trio"})
        if i % 6 == 0:
            out.append({"_id": f"smb{i}", "eventType": "Correction Bolus", "insulin": 0.2, "isSMB": True,
                        "created_at": iso(t + timedelta(seconds=20)), "enteredBy": "Trio"})
        if i % 288 == 144:
            out.append({"_id": f"m{i}", "eventType": "Meal Bolus", "insulin": 3.0, "carbs": 30,
                        "created_at": iso(t + timedelta(seconds=40)), "enteredBy": "Trio"})
        t += timedelta(minutes=5)
        i += 1
    out.append({"_id": "site", "eventType": "Site Change", "created_at": iso(NOW - timedelta(hours=30))})
    out.append({"_id": "ov", "eventType": "Exercise", "notes": "Walk", "duration": 90,
                "created_at": iso(NOW - timedelta(minutes=30))})
    return out


def devicestatus():
    out = []
    t = NOW - timedelta(hours=8)
    i = 0
    while t < NOW:
        if not (NOW - timedelta(hours=5) <= t < NOW - timedelta(hours=4)):  # a 1 h loop gap
            out.append({"_id": f"ds{i}", "created_at": iso(t), "device": "Trio",
                        "openaps": {"iob": {"iob": 1.5}, "suggested": {"COB": 10, "eventualBG": 120,
                                    "sensitivityRatio": 1.0, "reason": "made up",
                                    "predBGs": {"IOB": [120, 118, 116]}, "timestamp": iso(t)},
                                    "enacted": {"rate": 0.9, "duration": 30, "units": 0.1, "received": True,
                                                "timestamp": iso(t)}},
                        "pump": {"reservoir": 80, "battery": {"percent": 70}, "status": {"suspended": False}}})
        t += timedelta(minutes=5)
        i += 1
    return out


@pytest.fixture
def fetcher():
    return FakeFetcher(entries=make_entries(gap=(NOW - timedelta(days=3, hours=4), NOW - timedelta(days=3, hours=2))),
                       treatments=treatments(), devicestatus=devicestatus(), profiles=[profile_doc()])


@pytest.fixture
def mcp(fetcher):
    return build_server(Tools(make_source(fetcher)), allowed_hosts=["localhost"])


async def call(mcp, name, args=None):
    res = await mcp.call_tool(name, args or {})
    assert not res.isError, res.content
    structured = res.structuredContent
    assert isinstance(structured, dict), structured
    # The text content is the same data as compact JSON (no pretty-printing).
    text = res.content[0].text
    assert "\n" not in text and json.loads(text) == structured
    return structured


async def test_tool_list_is_read_only(mcp):
    tools = await mcp.list_tools()
    names = sorted(t.name for t in tools)
    assert names == sorted(["get_current", "get_glucose", "get_glucose_stats", "get_agp", "get_glucose_events",
                            "get_treatments", "get_insulin_summary", "get_daily_summary", "get_loop_history",
                            "get_profile", "compare_periods", "get_server_status", "query"])
    for t in tools:
        assert t.annotations.readOnlyHint is True
        assert t.annotations.destructiveHint is False
        assert t.outputSchema is not None


async def test_get_current(mcp):
    r = await call(mcp, "get_current")
    assert r["glucose"]["age_min"] < 10
    assert r["loop"]["status"] in ("enacted", "looping")
    assert r["pump"]["reservoir_u"] == 80
    assert r["active"]["override"]["name"] == "Walk"
    assert r["ages"]["site_h"] == pytest.approx(30, abs=0.1)
    assert r["active"]["profile"] == "Default"


async def test_get_glucose_auto_resamples(mcp):
    r = await call(mcp, "get_glucose", {"start": "-30d"})
    assert r["meta"]["resolution"] in ("2h", "4h")
    assert len(r["rows"]) <= 300
    assert r["columns"] == ["t", "bg", "min", "max", "n"]
    r = await call(mcp, "get_glucose", {"start": "-2h", "resolution": "raw"})
    assert r["columns"] == ["t", "bg", "trend"] and 20 <= len(r["rows"]) <= 25
    assert len(r["rows"][0][0]) == 16  # YYYY-MM-DDTHH:MM


async def test_stats_groups_and_gaps(mcp):
    r = await call(mcp, "get_glucose_stats", {"start": "-28d", "group_by": "none"})
    g = r["groups"][0]
    assert g["gmi_pct"] is not None and 90 < g["coverage_pct"] <= 100
    assert any("no CGM data" in w for w in r["meta"]["warnings"])
    r = await call(mcp, "get_glucose_stats", {"start": "-14d", "group_by": "weekday", "units": "mmol/L"})
    assert [x["label"] for x in r["groups"]][:1] == ["Mon"] or len(r["groups"]) == 7
    assert r["meta"]["units"] == "mmol/L" and isinstance(r["groups"][0]["mean"], float)
    r = await call(mcp, "get_glucose_stats", {"start": "2026-11-01", "end": "2026-11-01", "group_by": "hour_of_day"})
    assert len(r["groups"]) == 24


async def test_history_beyond_four_days(mcp):
    r = await call(mcp, "get_insulin_summary", {"start": "2026-10-21", "end": "2026-10-23"})
    days = [g["label"] for g in r["groups"]]
    assert days == ["2026-10-21", "2026-10-22", "2026-10-23"]
    d = r["groups"][1]
    assert d["basal_u"] == pytest.approx(0.9 * 24, abs=0.05)
    assert d["bolus_auto_u"] == pytest.approx(0.2 * 48, abs=0.01)
    assert d["carbs_g"] == 30 and d["basal_estimated"] is False


async def test_daily_summary_dst(mcp):
    r = await call(mcp, "get_daily_summary", {"start": "2026-10-31", "end": "2026-11-02"})
    assert [row[0] for row in r["rows"]] == ["2026-10-31", "2026-11-01", "2026-11-02"]
    cols = r["columns"]
    dst = dict(zip(cols, r["rows"][1]))
    assert dst["basal_u"] == pytest.approx(0.9 * 25, abs=0.05)


async def test_events_agp_treatments(mcp):
    r = await call(mcp, "get_glucose_events", {"start": "-7d"})
    assert "lows" in r and "highs" in r
    r = await call(mcp, "get_agp", {"start": "-14d"})
    assert len(r["rows"]) == 48
    r = await call(mcp, "get_treatments", {"start": "-1d"})
    assert {row[1] for row in r["rows"]} <= {"smb", "bolus", "override", "site_change"}
    assert any("temp_basal" in w for w in r["meta"]["warnings"])
    r = await call(mcp, "get_treatments", {"start": "-1h", "types": ["temp_basal"]})
    assert all(row[1] == "temp_basal" for row in r["rows"]) and r["rows"]


async def test_loop_history(mcp):
    r = await call(mcp, "get_loop_history", {"start": "-8h"})
    assert r["uptime_pct"] < 95
    assert any(g["minutes"] >= 60 for g in r["gaps"])
    assert "predictions" not in r
    r = await call(mcp, "get_loop_history", {"start": "-1h", "include_predictions": True})
    assert r["predictions"]
    with pytest.raises(Exception):
        await call(mcp, "get_loop_history", {"start": "-1d", "include_predictions": True})


async def test_profile_compare_status_query(mcp):
    r = await call(mcp, "get_profile")
    assert r["profile"]["total_daily_basal_u"] == 24.0
    r = await call(mcp, "get_profile", {"include_changes": True, "start": "-30d"})
    assert r["changes"] == []
    r = await call(mcp, "compare_periods", {"a_start": "-28d", "a_end": "-14d", "b_start": "-14d", "b_end": "now"})
    assert "mean" in r["delta"]
    r = await call(mcp, "get_server_status")
    assert r["server"]["version"] == "15.0.2"
    assert r["uploaders"]["entries_7d"][0]["device"] == "share2"
    r = await call(mcp, "query", {"collection": "treatments", "start": "-1d", "fields": ["eventType", "notes"],
                                  "find": {"eventType": "Exercise"}})
    assert r["rows"] and r["rows"][0][1] == "Exercise"


async def test_bad_input_is_a_tool_error(mcp):
    with pytest.raises(Exception, match="start must be before end"):
        await mcp.call_tool("get_glucose_stats", {"start": "-1d", "end": "-2d"})
    with pytest.raises(Exception, match="invalid field"):
        await mcp.call_tool("query", {"collection": "entries", "start": "-1d", "fields": ["$where"]})
