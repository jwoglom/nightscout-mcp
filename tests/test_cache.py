from datetime import timedelta

from conftest import NOW, FakeFetcher, make_entries, make_source


async def test_settled_days_are_cached_recent_are_not():
    f = FakeFetcher(entries=make_entries())
    src = make_source(f)
    a = await src.entries(NOW - timedelta(days=20), NOW - timedelta(days=10))
    n = len(f.calls)
    b = await src.entries(NOW - timedelta(days=20), NOW - timedelta(days=10))
    assert a == b and len(f.calls) == n  # all from cache
    await src.entries(NOW - timedelta(days=1), NOW)
    m = len(f.calls)
    await src.entries(NOW - timedelta(days=1), NOW)
    assert len(f.calls) == m + 1  # recent data is fetched again


async def test_partial_overlap_fetches_only_missing_days():
    f = FakeFetcher(entries=make_entries())
    src = make_source(f)
    await src.entries(NOW - timedelta(days=20), NOW - timedelta(days=10))
    f.calls.clear()
    out = await src.entries(NOW - timedelta(days=25), NOW - timedelta(days=10))
    fetches = [c for c in f.calls if c[0] == "fetch"]
    assert len(fetches) == 1
    assert fetches[0][3] <= NOW - timedelta(days=19)
    assert len(out) == 15 * 288
