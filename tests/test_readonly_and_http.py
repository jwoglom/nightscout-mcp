"""The server can only read: no non-GET request, token never in a data query or log."""

import logging
import pathlib
import re
from datetime import timedelta

import httpx
import pytest
import respx

from nightscout_mcp.client import NightscoutFetcher, NightscoutHTTP
from nightscout_mcp.server import Tools, build_server
from nightscout_mcp.source import DataSource

from conftest import NOW, TZ, iso, make_entries, profile_doc

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "nightscout_mcp"
BASE = "https://ns.example.test"
TOKEN = "readonly-madeuptoken0001"


def test_no_write_verbs_in_source():
    pattern = re.compile(r"\.(post|put|patch|delete|request|stream|send)\s*\(|method\s*=\s*[\"'](post|put|patch|delete)", re.I)
    hits = []
    for f in SRC.rglob("*.py"):
        for n, line in enumerate(f.read_text().splitlines(), 1):
            if pattern.search(line):
                hits.append(f"{f.name}:{n}: {line.strip()}")
    assert hits == []


@pytest.fixture
def router():
    entries = make_entries(NOW - timedelta(days=2), NOW)
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        r.get(f"/api/v2/authorization/request/{TOKEN}").respond(200, json={"token": "jwt.made.up", "exp": 4102444800})
        r.get("/api/v1/status.json").respond(200, json={"version": "15.0.2", "settings": {"units": "mg/dl"}})
        r.get("/api/v1/profile.json").respond(200, json=[profile_doc()])

        def entries_handler(request):
            q = request.url.params
            lo, hi = int(q["find[date][$gte]"]), int(q.get("find[date][$lt]", 10**15))
            count = int(q["count"])
            docs = sorted((e for e in entries if lo <= e["date"] < hi), key=lambda e: -e["date"])
            if "find[type]" in q:
                docs = [d for d in docs if d["type"] == q["find[type]"]]
            return httpx.Response(200, json=docs[:count])

        r.get("/api/v1/entries.json").mock(side_effect=entries_handler)
        r.get("/api/v1/treatments.json").respond(200, json=[
            {"_id": "a", "eventType": "Meal Bolus", "insulin": 2, "carbs": 20, "created_at": iso(NOW - timedelta(hours=3))}])
        r.get("/api/v1/devicestatus.json").respond(200, json=[])
        r.route(path__regex=r"^/api/v3/").respond(200, json={"status": 200, "result": []})
        yield r


async def test_tools_only_send_get(router, caplog):
    caplog.set_level(logging.DEBUG)
    http = NightscoutHTTP(BASE, TOKEN)
    src = DataSource(NightscoutFetcher(http), TZ, now_fn=lambda: NOW)
    mcp = build_server(Tools(src))
    for name, args in [("get_current", {}), ("get_glucose", {"start": "-1d"}), ("get_glucose_stats", {"start": "-1d"}),
                       ("get_treatments", {"start": "-1d"}), ("get_insulin_summary", {"start": "-1d"}),
                       ("get_server_status", {}), ("get_profile", {}),
                       ("query", {"collection": "entries", "start": "-1h", "fields": ["sgv"]})]:
        await mcp.call_tool(name, args)
    calls = list(router.calls)
    assert calls
    assert {c.request.method for c in calls} == {"GET"}
    for c in calls:
        if "/authorization/" in c.request.url.path:
            continue
        assert TOKEN not in str(c.request.url)
        assert c.request.headers["authorization"] == "Bearer jwt.made.up"
    assert TOKEN not in caplog.text and "jwt.made.up" not in caplog.text
    await http.aclose()


async def test_entries_paging_covers_long_ranges(router):
    http = NightscoutHTTP(BASE, None)
    f = NightscoutFetcher(http)
    import nightscout_mcp.client as client
    old = client.PAGE["entries"]
    client.PAGE["entries"] = 100
    try:
        docs = await f.fetch("entries", NOW - timedelta(days=2), NOW)
    finally:
        client.PAGE["entries"] = old
    assert len(docs) == 576
    assert len({d["_id"] for d in docs}) == 576
    await http.aclose()


async def test_bad_token_message_has_no_secret():
    with respx.mock(base_url=BASE) as r:
        r.get(f"/api/v2/authorization/request/{TOKEN}").respond(401)
        http = NightscoutHTTP(BASE, TOKEN)
        from nightscout_mcp.client import NightscoutError
        with pytest.raises(NightscoutError) as ei:
            await http.get("/api/v1/status.json")
        assert TOKEN not in str(ei.value)
        await http.aclose()
