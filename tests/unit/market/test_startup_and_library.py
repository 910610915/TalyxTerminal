"""Tests for startup optimization (calendar disk cache, static CCXT timeframes) and library caching."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import numpy as np

from modules.market.backend import calendar_cache, calendars
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS
from modules.market.backend.library import time_text
from modules.market.backend.sources import crypto
from modules.market.backend.store import SeriesKey


def test_static_crypto_timeframes_match_ccxt():
    import ccxt.async_support as ccxt_async

    want = crypto.INTRADAY + ("1d",)
    assert set(crypto._STATIC_TIMEFRAMES) == set(crypto.VENUES)
    for venue_id in sorted(crypto.VENUES):
        offered = dict(getattr(ccxt_async, venue_id)().timeframes or {})
        expected = tuple(tf for tf in want if tf in offered)
        assert crypto._STATIC_TIMEFRAMES[venue_id] == expected, venue_id


def test_calendar_disk_cache_roundtrip_and_pre_1970_safety(tmp_path: Path):
    prev_dir = calendar_cache.get_cache_dir()
    try:
        cache_dir = tmp_path / "calendar-cache"
        calendars.set_cache_dir(cache_dir)
        calendars._bundle.cache_clear()
        calendars._schedule.cache_clear()
        calendars._session_midnights.cache_clear()

        calendars.prepare(("XNYS", "XSHG"))
        assert (cache_dir / "XNYS.npz").is_file()
        assert (cache_dir / "XSHG.npz").is_file()

        expected_xnys = calendars._schedule("XNYS")
        expected_cov = calendars.coverage("XNYS")
        expected_tz = calendars.timezone("XNYS")
        sample_days = np.asarray(["1965-06-15", "2024-03-11", "2024-07-04", "2027-01-01"], dtype="datetime64[D]")
        expected_mids = calendars.local_midnight("XNYS", sample_days)
        expected_closes = calendars.session_closes("XNYS", sample_days)

        # Reload purely from disk cache into clean LRU caches.
        calendars._bundle.cache_clear()
        calendars._schedule.cache_clear()
        calendars._session_midnights.cache_clear()

        loaded = calendar_cache.load_cached("XNYS", calendars._fingerprint("XNYS"))
        assert loaded is not None
        assert loaded.timezone == expected_tz
        assert calendars.coverage("XNYS") == expected_cov
        for arr_a, arr_b in zip(calendars._schedule("XNYS"), expected_xnys, strict=True):
            assert np.array_equal(arr_a, arr_b)
        assert np.array_equal(calendars.local_midnight("XNYS", sample_days), expected_mids)
        assert np.array_equal(calendars.session_closes("XNYS", sample_days), expected_closes)

        # Pre-1970 negative timestamps must convert cleanly on Windows without OSError.
        td = calendars.trading_day("XNYS", expected_mids)
        assert np.array_equal(td, sample_days)
        assert calendars.trading_day_iso("XNYS", int(expected_mids[0])) == "1965-06-15"
        assert time_text("XNYS", "1d", int(expected_mids[0])) == "1965-06-15"
        assert expected_cov[0] == calendars.exchange("XNYS").first_session.date()
        assert expected_cov[0] < date(1970, 1, 1)
    finally:
        calendars.set_cache_dir(prev_dir)


def test_batched_identity_queries_and_library_view_cache_invalidation(tmp_path: Path):
    market = Market(None, tmp_path, sources=[])
    try:
        ids = market.identity.upsert_listings(
            "US",
            [
                {"code": "AAA", "name": "Alpha Corp", "assetClass": "equity"},
                {"code": "BBB", "name": "Beta Corp", "assetClass": "equity"},
            ],
            source="yahoo",
        )
        t0 = int(np.datetime64("2024-01-02", "ns").astype(np.int64))
        market.identity.set_code_periods(ids[0], "US", [("AAA_OLD", t0 - 10 * DAY_NS, t0), ("AAA", t0, None)])

        recs = market.identity.records(ids)
        assert set(recs) == set(ids)
        assert recs[ids[0]]["symbol"] == "AAA"
        assert recs[ids[1]]["symbol"] == "BBB"

        cmap = market.identity.codes_map(ids)
        assert any(item["code"] == "AAA_OLD" for item in cmap[ids[0]])

        key_a = SeriesKey(ids[0], "ohlcv", "last", "regular", "1d")
        bars_a = {
            "time": np.asarray([t0], dtype=np.int64),
            "close_time": np.asarray([t0 + 16 * 3600 * NS], dtype=np.int64),
            "open": np.asarray([10.0]),
            "high": np.asarray([11.0]),
            "low": np.asarray([9.0]),
            "close": np.asarray([10.5]),
            "volume": np.asarray([100.0]),
        }
        market.store.write(key_a, bars_a, fetched=[(t0, t0 + DAY_NS)], source="yahoo")

        view1 = market.panel.library_view()
        assert len(view1["datasets"]) == 1
        assert view1["datasets"][0]["instruments"] == 1
        assert market.panel._library_cache is not None

        # Warm cache hit must not leak mutable references into the cached entry.
        view2 = market.panel.library_view()
        view2["datasets"][0]["instruments"] = 999
        view3 = market.panel.library_view()
        assert view3["datasets"][0]["instruments"] == 1

        # Writing a second series bumps store.version and invalidates the cache immediately.
        key_b = SeriesKey(ids[1], "ohlcv", "last", "regular", "1d")
        market.store.write(key_b, bars_a, fetched=[(t0, t0 + DAY_NS)], source="yahoo")
        view4 = market.panel.library_view()
        assert view4["datasets"][0]["instruments"] == 2

        # Deleting a series invalidates again.
        market.store.delete(key_b)
        view5 = market.panel.library_view()
        assert view5["datasets"][0]["instruments"] == 1

        # library_rows uses batched codes_map and finds former code AAA_OLD.
        rows = market.panel.library_rows("US|ohlcv|1d", "AAA_OLD", 0)
        assert len(rows["series"]["rows"]) == 1
        assert rows["series"]["rows"][0][1] == "AAA"
    finally:
        market.identity.close()
        market.workspace_store.close()
        market.intel.close()


def test_corrupted_calendar_npz_rebuilds_and_iso_ns_roundtrip_preserves_nanoseconds(tmp_path: Path):
    from modules.market.backend import common, public_data, public_identity

    # 1) Corrupted .npz (invalid zip bytes) must return None and rebuild cleanly rather than raising BadZipFile.
    prev_dir = calendar_cache.get_cache_dir()
    try:
        cache_dir = tmp_path / "corrupt-cal"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "XNYS.npz").write_bytes(b"not-a-valid-zip-file")
        calendars.set_cache_dir(cache_dir)
        calendars._bundle.cache_clear()
        calendars._schedule.cache_clear()
        calendars._session_midnights.cache_clear()

        assert calendar_cache.load_cached("XNYS", calendars._fingerprint("XNYS")) is None
        calendars.prepare(("XNYS",))
        assert calendar_cache.load_cached("XNYS", calendars._fingerprint("XNYS")) is not None
    finally:
        calendars.set_cache_dir(prev_dir)

    # 2) Zoned ISO-8601 instant with nanosecond precision must not truncate to microseconds.
    ns_val = int(np.datetime64("2025-01-01T00:00:00", "ns").astype(np.int64)) + 123_456_789
    iso_str = public_data.iso(ns_val)
    assert iso_str == "2025-01-01T00:00:00.123456789Z"
    assert public_identity.instant(iso_str, "24_7") == ns_val

    # 3) Back-to-back identity mutations under a frozen clock strictly bump identity.revision.
    common.set_clock(lambda: 1_700_000_000 * NS)
    market = Market(None, tmp_path / "frozen", sources=[])
    try:
        rev0 = market.identity.revision
        market.identity.upsert_listings("US", [{"code": "AAA", "name": "A1", "assetClass": "equity"}], source="yahoo")
        rev1 = market.identity.revision
        market.identity.upsert_listings("US", [{"code": "AAA", "name": "A2", "assetClass": "equity"}], source="yahoo")
        rev2 = market.identity.revision
        assert rev0 < rev1 < rev2
    finally:
        common.set_clock(None)
        market.identity.close()
        market.workspace_store.close()
        market.intel.close()
