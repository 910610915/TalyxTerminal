"""Characterization and architectural locking tests for Market Board de-mixin & unified cache refactor."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest

from modules.market.backend import calendars
from modules.market.backend.app import Market
from modules.market.backend.board_common import (
    DEFAULT_BENCHMARKS,
    DEFAULT_GLOBAL_GROUPS,
    _BoundedDict,
    _build_map_groups,
    _to_yahoo_symbol,
    annualized_volatility_pct,
    complete_industry_name,
    compute_adjusted_metrics,
    compute_breadth_buckets,
    filter_liquid_hk_movers,
    filter_liquid_us_movers,
    is_non_theme_concept,
    parse_eastmoney_boards,
    parse_eastmoney_hk_list,
    parse_eastmoney_lhb_seats,
    parse_eastmoney_limit_pool,
    parse_eastmoney_margin_history,
    parse_eastmoney_stock_clist,
    parse_yahoo_spark,
    shanghai_trade_dates,
    x_val,
)
from modules.market.backend.board_crypto import (
    _market_asset_class,
    build_crypto_map_groups,
    clean_crypto_rows,
    crypto_sector_for,
    is_excluded_crypto_base,
)
from modules.market.backend.board_data import BoardService
from modules.market.backend.board_equities import _dedupe_lhb_rows
from modules.market.backend.board_global import _daily_date_text
from modules.market.backend.board_services.cache import SingleflightCache
from modules.market.backend.common import NS, MarketError
from modules.market.backend.store import SeriesKey


def _make_market(tmp_path: Path, name: str = "m", *, sources: list | None = None) -> Market:
    kwargs = {"user_dir": tmp_path / f"{name}_user"}
    if sources is not None:
        kwargs["sources"] = sources
    return Market(None, tmp_path / name, **kwargs)


def _seed_daily_bars(
    market: Market,
    iid: str,
    closes: list[float],
    *,
    session_scope: str = "regular",
    price_basis: str = "last",
    calendar_id: str = "XNYS",
) -> None:
    start_day = np.datetime64("2026-01-05", "D")
    days = np.asarray([start_day + np.timedelta64(i, "D") for i in range(len(closes))], dtype="datetime64[D]")
    if calendars.canonical(calendar_id) == calendars.CONTINUOUS:
        t_open = (days.astype("datetime64[ns]").astype(np.int64))
        t_close = t_open + 86400 * NS
    else:
        t_open, t_close = calendars.daily_times(calendar_id, days)
    arr = np.asarray(closes, dtype=np.float64)
    market.store.write(
        SeriesKey(iid, "ohlcv", price_basis, session_scope, "1d"),
        {
            "time": t_open,
            "close_time": t_close,
            "open": arr * 0.995,
            "high": arr * 1.01,
            "low": arr * 0.99,
            "close": arr,
            "volume": np.full(len(closes), 1_000_000.0, dtype=np.float64),
        },
        source="test",
        fetched=[(int(t_open[0]), int(t_close[-1]))],
    )


def test_refresh_singleflight_dedup_ttl_expiry_stale_on_error_and_bounded_dict(tmp_path: Path):
    # 1. Bounded LRU eviction behavior
    bd = _BoundedDict(max_size=3)
    bd["a"] = 1
    bd["b"] = 2
    bd["c"] = 3
    bd["a"] = 10  # touches "a" so "b" is now oldest
    bd["d"] = 4
    assert list(bd.keys()) == ["c", "a", "d"]
    bd.update({"e": 5, "f": 6})
    assert len(bd) == 3
    assert list(bd.keys()) == ["d", "e", "f"]

    # 2. Singleflight concurrent deduplication, TTL expiry, and stale-on-error fallback
    async def run():
        m = _make_market(tmp_path, "sf", sources=[])
        try:
            calls = 0
            gate = asyncio.Event()

            async def _slow_ok():
                nonlocal calls
                calls += 1
                await gate.wait()
                m.board._cn_industries = [{"code": "BK0475", "name": "银行", "pct": 1.5}]

            t1 = asyncio.create_task(m.board._run_refresh("cn_boards", 60.0, _slow_ok, wait=True))
            t2 = asyncio.create_task(m.board._run_refresh("cn_boards", 60.0, _slow_ok, wait=True))
            await asyncio.sleep(0.02)
            gate.set()
            r1, r2 = await asyncio.gather(t1, t2)
            assert r1 is True and r2 is True
            assert calls == 1, "Concurrent callers for same key must deduplicate into one fetch"
            assert "cn_boards" in m.board._refreshed_at
            assert "cn_boards" not in m.board._errors

            # Within TTL: skips fetch
            ran = await m.board._run_refresh("cn_boards", 60.0, _slow_ok, wait=True)
            assert ran is False
            assert calls == 1

            # Expire TTL and fail -> stale data preserved, _refreshed_at NOT advanced, error recorded
            m.board._refreshed_at["cn_boards"] = time.monotonic() - 120.0
            expired_ts = m.board._refreshed_at["cn_boards"]
            fail_calls = 0

            async def _fail():
                nonlocal fail_calls
                fail_calls += 1
                raise MarketError("source_unavailable", "upstream timeout")

            await m.board._run_refresh("cn_boards", 60.0, _fail, wait=True)
            assert fail_calls == 1
            assert m.board._refreshed_at["cn_boards"] == expired_ts
            assert "cn_boards" in m.board._errors
            assert len(m.board._cn_industries) == 1  # stale data preserved

            # Immediate retry runs because _refreshed_at was not bumped on error
            await m.board._run_refresh("cn_boards", 60.0, _fail, wait=True)
            assert fail_calls == 2
        finally:
            await m.close()

    asyncio.run(run())


def test_instrument_detail_synthetic_rec_and_explicit_last_basis(tmp_path: Path):
    async def run():
        m = _make_market(tmp_path, "det", sources=[])
        try:
            # Missing both instrumentId and symbol
            assert await m.board.instrument_detail({}) == {"found": False, "instrument": None}

            # Synthetic record fallbacks across US / US index / CN / HK / FX / Crypto spot & swap
            cases = [
                ("NVDA", "US", "US", "equity", "USD", False),
                ("^GSPC", "US", "US", "index", "USD", False),
                ("600519.SH", "CN", "CN", "equity", "CNY", False),
                ("899050.BJ", "CN", "CN", "equity", "CNY", False),
                ("00700.HK", "HK", "HK", "equity", "HKD", False),
                ("EURUSD=X", "FX", "FX", "fx", "USD", False),
                ("DX-Y.NYB", "FX", "FX", "index", "USD", False),
                ("FX:EURUSD", "FX", "FX", "fx", "USD", False),
                ("binance:BTC/USDT", "binance", "CR", "spot", "USD", True),
                ("binance:BTC/USDT:USDT", "binance", "CR", "perp", "USD", True),
            ]
            for sym, exp_venue, exp_mkt, exp_kind, exp_ccy, exp_crypto in cases:
                res = await m.board.instrument_detail({"symbol": sym})
                assert res["found"] is True, sym
                inst = res["instrument"]
                assert inst["instrumentId"] is None
                assert inst["venue"] == exp_venue, sym
                assert inst["market"] == exp_mkt, sym
                assert inst["kind"] == exp_kind, sym
                assert inst["ccy"] == exp_ccy, sym
                assert inst["crypto"] is exp_crypto, sym

            # Explicit price_basis="last" isolation: mark basis must never leak into instrument_detail
            iid = m.identity.upsert_contracts(
                "binance",
                [{
                    "venueId": "binance",
                    "symbol": "BTC/USDT:USDT",
                    "displaySymbol": "BTC/USDT:USDT",
                    "name": "BTC/USDT Perp",
                    "base": "BTC",
                    "quote": "USDT",
                    "settle": "USDT",
                    "marketType": "swap",
                    "linear": True,
                    "calendarId": "24_7",
                    "assetClass": "crypto",
                    "currency": "USDT",
                    "active": True,
                }],
            )[0]
            _seed_daily_bars(m, iid, [94000.0, 95000.0], session_scope="continuous", price_basis="last", calendar_id="24_7")
            _seed_daily_bars(m, iid, [99000.0, 99999.0], session_scope="continuous", price_basis="mark", calendar_id="24_7")

            det = await m.board.instrument_detail({"instrumentId": iid})
            assert det["found"] is True
            assert det["instrument"]["last"] == pytest.approx(95000.0)
            assert det["instrument"]["prev"] == pytest.approx(94000.0)
            assert [c["c"] for c in det["daily"]] == [94000.0, 95000.0]
        finally:
            await m.close()

    asyncio.run(run())


def test_board_global_calendar_prev_close_and_overview_fallback(tmp_path: Path):
    # Calendar-aware date formatting (XSHG Beijing midnight vs FX_24_5 21:00Z boundary)
    cn_ts = int(datetime(2026, 6, 9, 16, 0, tzinfo=UTC).timestamp()) * NS  # 2026-06-10 00:00 CST
    assert _daily_date_text("XSHG", cn_ts) == "2026-06-10"
    fx_ts = int(datetime(2026, 6, 9, 23, 0, tzinfo=UTC).timestamp()) * NS  # NY 19:00 -> FX day 2026-06-10
    assert _daily_date_text(calendars.FX_24_5, fx_ts) == "2026-06-10"

    async def run():
        m = _make_market(tmp_path, "glb", sources=[])
        try:
            # Seed Global view caches: Treasury yield (bp math), Precious BBO + context, Crypto spark
            m.board._live_spark["^TNX"] = {"last": 4.35, "prev": 4.20, "pct": 3.57, "spark": [4.20, 4.35]}
            m.board._precious_quotes["XAUUSD"] = {"last": 2650.0, "bid": 2649.5, "ask": 2650.5, "spread": 1.0, "spark": []}
            m.board._precious_context["XAUUSD"] = {"prev": 2600.0, "spark": [2610.0, 2630.0], "_at": 1e12}
            m.board._crypto_sparks["binance:BTC/USDT"] = {
                "last": 96000.0, "prev": 94000.0, "spark": [94000.0, 95000.0, 96000.0], "_at": 1e12,
            }
            gv = await m.board.global_view("ws1", {})
            rows = [r for g in gv["groups"] for r in g["rows"]]
            tnx = next(r for r in rows if r["symbol"] == "^TNX")
            assert tnx["last"] == pytest.approx(4.35)
            assert tnx["bp"] == pytest.approx(15.0)
            xau = next(r for r in rows if r["symbol"] == "FX:XAUUSD")
            assert xau["prev"] == pytest.approx(2600.0)
            assert xau["pct"] == pytest.approx(round((2650.0 / 2600.0 - 1.0) * 100.0, 2))
            assert xau["spark"] == [2610.0, 2630.0, 2650.0]
            btc = next(r for r in rows if r["symbol"].endswith(":BTC/USDT"))
            assert btc["last"] == pytest.approx(96000.0)
            assert btc["spark"] == [94000.0, 95000.0, 96000.0]

            # Local fallback in overview() when live snapshots are empty
            iid_a = m.identity.upsert_listings(
                "CN", [{"code": "600519.SH", "name": "贵州茅台", "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG"}], source="test"
            )[0]
            iid_b = m.identity.upsert_listings(
                "CN", [{"code": "601398.SH", "name": "工商银行", "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG"}], source="test"
            )[0]
            m.identity.set_industries({iid_a: "酿酒行业", iid_b: "银行"})
            _seed_daily_bars(m, iid_a, [1500.0, 1560.0], calendar_id="XSHG")
            _seed_daily_bars(m, iid_b, [6.0, 5.88], calendar_id="XSHG")

            ov = await m.board.overview({"market": "a-shares"}, None)
            assert ov["breadth"]["total"] == 2
            assert ov["breadth"]["up"] == 1
            assert ov["breadth"]["down"] == 1
            assert len(ov["mapGroups"]) == 2
            assert len(ov["sectors"]["industries"]) == 2
        finally:
            await m.close()

    asyncio.run(run())


def test_board_crypto_single_venue_spot_swap_and_enabled_venues(tmp_path: Path):
    async def run():
        m = _make_market(tmp_path, "cr")
        try:
            m.registry.set_enabled("binance", True)
            m.registry.set_enabled("okx", False)
            enabled = m.board._enabled_crypto_venues()
            assert "binance" in enabled
            assert "okx" not in enabled

            scopes = m.board._crypto_scopes()
            scope_ids = {s["id"] for s in scopes}
            assert "spot:binance" in scope_ids
            assert "perp:binance" in scope_ids
            assert "spot:okx" not in scope_ids

            # Independent spot vs swap snapshots for a single venue
            m.board._crypto_snapshots[("binance", "spot")] = [
                {"symbol": "binance:BTC/USDT", "code": "binance:BTC/USDT", "name": "BTC/USDT", "base": "BTC", "venue": "binance", "market": "CR", "kind": "spot", "ccy": "USDT", "last": 95000.0, "pct": 2.0, "turnover": 2e9, "assetClass": "crypto"},
            ]
            m.board._crypto_snapshots[("binance", "swap")] = [
                {"symbol": "binance:ETH/USDT:USDT", "code": "binance:ETH/USDT:USDT", "name": "ETH/USDT:USDT", "base": "ETH", "venue": "binance", "market": "CR", "kind": "perp", "ccy": "USDT", "last": 3400.0, "pct": 4.0, "turnover": 1.5e9, "funding8h": 0.012, "fundingAnnual": 13.14, "oi": 5e8, "assetClass": "crypto"},
            ]
            ov_spot = await m.board.overview({"market": "crypto", "scope": "spot:binance"}, None)
            ov_swap = await m.board.overview({"market": "crypto", "scope": "perp:binance"}, None)

            assert ov_spot["activeScope"] == "spot:binance"
            assert {r["base"] for r in ov_spot["movers"]["gainers"]} == {"BTC"}
            assert ov_spot["funding"] == []

            assert ov_swap["activeScope"] == "perp:binance"
            assert {r["base"] for r in ov_swap["movers"]["gainers"]} == {"ETH"}
            assert len(ov_swap["funding"]) == 1
            assert ov_swap["funding"][0]["base"] == "ETH"
            assert len(ov_swap["openInterest"]) == 1
        finally:
            await m.close()

    asyncio.run(run())


def test_watchlist_metrics_and_screener_live_snapshot_key_isolation(tmp_path: Path):
    async def run():
        m = _make_market(tmp_path, "wl_scr", sources=[])
        try:
            iid_us = m.identity.upsert_listings(
                "US", [{"code": "AAPL", "name": "Apple", "assetClass": "equity", "currency": "USD"}], source="test"
            )[0]
            iid_cn = m.identity.upsert_listings(
                "CN", [{"code": "600519.SH", "name": "贵州茅台", "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG"}], source="test"
            )[0]
            iid_cr = m.identity.upsert_contracts(
                "binance",
                [{
                    "venueId": "binance",
                    "symbol": "BTC/USDT",
                    "displaySymbol": "BTC/USDT",
                    "name": "BTC/USDT",
                    "base": "BTC",
                    "quote": "USDT",
                    "settle": None,
                    "marketType": "spot",
                    "calendarId": "24_7",
                    "assetClass": "crypto",
                    "currency": "USDT",
                    "active": True,
                }],
            )[0]
            _seed_daily_bars(m, iid_us, [200.0 + i for i in range(10)], calendar_id="XNYS")
            _seed_daily_bars(m, iid_cn, [1500.0, 1530.0], calendar_id="XSHG")
            m.board._us_all_snapshot = [
                {"code": "AAPL", "symbol": "AAPL", "name": "Apple", "last": 230.0, "pct": 1.5, "cap": 3.4e12, "turnover": 8e9, "volume": 3.5e7}
            ]
            m.board._us_top_snapshot = list(m.board._us_all_snapshot)
            m.board._crypto_snapshots[("binance", "spot")] = [
                {"instrumentId": iid_cr, "symbol": "binance:BTC/USDT", "code": "binance:BTC/USDT", "name": "BTC/USDT", "base": "BTC", "venue": "binance", "market": "CR", "kind": "spot", "ccy": "USDT", "last": 96000.0, "pct": 3.2, "turnover": 4e9, "assetClass": "crypto"}
            ]
            m.board._crypto_snapshots[("okx", "spot")] = [
                {"instrumentId": None, "symbol": "okx:BTC/USDT", "code": "okx:BTC/USDT", "name": "BTC/USDT", "base": "BTC", "venue": "okx", "market": "CR", "kind": "spot", "ccy": "USDT", "last": 95800.0, "pct": 2.8, "turnover": 1.2e9, "assetClass": "crypto"}
            ]
            m.board._wl_fund_cache[iid_us] = {"pe": 31.2, "pb": 45.0, "roe": 150.0, "_at": 1e12}

            wm = await m.board.watchlist_metrics({"instrumentIds": [iid_us, iid_cn, iid_cr], "view": "overview"}, "ws1")
            assert set(wm["metrics"].keys()) == {iid_us, iid_cn, iid_cr}
            assert wm["metrics"][iid_us]["pe"] == pytest.approx(31.2)
            assert wm["metrics"][iid_us]["cap"] == pytest.approx(3.4e12)
            assert wm["metrics"][iid_cn].get("pe") is None
            assert wm["metrics"][iid_cn]["last"] == pytest.approx(1530.0)
            assert wm["metrics"][iid_cr]["last"] == pytest.approx(96000.0)

            # Screener live snapshot key isolation: US keyed by bare ticker, crypto keyed by venue:pair
            us_recs, us_quotes = await m.board.screener_live_snapshot({"kind": "market", "market": "US"}, None, [], {})
            assert len(us_recs) == 1
            assert "AAPL" in us_quotes
            assert iid_us in us_quotes

            b_recs, b_quotes = await m.board.screener_live_snapshot(
                {"kind": "market", "market": "crypto", "venue": "binance", "marketType": "spot"}, None, [], {}
            )
            o_recs, o_quotes = await m.board.screener_live_snapshot(
                {"kind": "market", "market": "crypto", "venue": "okx", "marketType": "spot"}, None, [], {}
            )
            assert len(b_recs) == 1 and len(o_recs) == 1
            assert "binance:BTC/USDT" in b_quotes and "BTC/USDT" not in b_quotes
            assert "okx:BTC/USDT" in o_quotes and "binance:BTC/USDT" not in o_quotes
            assert b_quotes["binance:BTC/USDT"]["price"] == pytest.approx(96000.0)
            assert o_quotes["okx:BTC/USDT"]["price"] == pytest.approx(95800.0)
        finally:
            await m.close()

    asyncio.run(run())


def test_board_service_and_board_common_backward_compatibility(tmp_path: Path):
    # Verify pure helpers from board_common / board_crypto / board_equities
    assert is_non_theme_concept("昨日涨停") is True
    assert is_non_theme_concept("人工智能") is False
    assert complete_industry_name("酿酒", ["酿酒行业", "银行"]) == "酿酒行业"
    assert len(shanghai_trade_dates()) == 2
    assert annualized_volatility_pct([100.0, 102.0, 101.0, 103.0, 105.0, 104.0]) is not None
    assert compute_adjusted_metrics([100.0, 105.0, 110.0])["last"] == 110.0
    assert compute_breadth_buckets([1.5, -2.0, 0.0], cn_limits=True)["total"] == 3
    assert _to_yahoo_symbol("600519.SH", "CN") == "600519.SS"
    assert _to_yahoo_symbol("BRK.B", "US") == "BRK-B"
    assert x_val("3.5") == 3.5 and x_val(None) == 0.0
    assert crypto_sector_for("BTC", translate=False) == "Layer 1"
    assert is_excluded_crypto_base("USDT") is True
    assert _market_asset_class({"info": {"instCategory": "3"}}) == "tokenized_equity"
    assert len(parse_eastmoney_boards({"data": {"diff": [{"f12": "BK1", "f14": "银行", "f3": 1.2}]}})) == 1
    assert len(parse_eastmoney_limit_pool({"data": {"pool": [{"c": "600519", "m": 1, "n": "茅台", "p": 1500000}]}})) == 1
    assert len(parse_eastmoney_stock_clist({"data": {"diff": [{"f12": "600519", "f13": 1, "f14": "茅台", "f2": 1500.0}]}})) == 1
    assert parse_eastmoney_hk_list({"data": {"diff": [{"f12": "700", "f14": "腾讯", "f2": 400.0, "f3": 1.0, "f6": 1e9}]}})["total"] == 1
    assert len(parse_eastmoney_margin_history({"result": {"data": [{"DIM_DATE": "2026-01-02", "RZYE": 1e12}]}})) == 1
    assert len(parse_eastmoney_lhb_seats({"result": {"data": [{"OPERATEDEPT_NAME": "机构", "BUY": 100.0, "SELL": 10.0}]}})) == 1
    assert "AAPL" in parse_yahoo_spark({"AAPL": {"regularMarketPrice": 230.0, "previousClose": 225.0, "close": [228.0, 230.0]}})
    assert len(_build_map_groups([{"name": "A", "symbol": "A", "last": 10.0, "pct": 1.0, "turnover": 1e8, "industry": "Tech"}], weight_key="turnover", market="us", is_crypto=False)) == 1
    assert len(_dedupe_lhb_rows([{"code": "000001.SZ", "date": "2026-01-02", "reason": "日涨幅", "close": 10.0}])) == 1
    assert filter_liquid_us_movers([{"code": "AAPL", "last": 200.0, "turnover": 1e8}])
    assert filter_liquid_hk_movers([{"code": "00700.HK", "last": 400.0, "turnover": 1e8}])
    assert build_crypto_map_groups([{"symbol": "binance:BTC/USDT", "base": "BTC", "ccy": "USDT", "last": 95000.0, "pct": 2.0, "turnover": 2e9}], weight_key="turnover")
    assert clean_crypto_rows([{"base": "BTC", "ccy": "USDT", "turnover": 2e9, "last": 95000.0}])
    assert "a-shares" in DEFAULT_BENCHMARKS and len(DEFAULT_GLOBAL_GROUPS) > 0

    # Verify BoardService methods & preferences round-trip
    async def run():
        m = _make_market(tmp_path, "compat", sources=[])
        try:
            assert isinstance(m.board, BoardService)
            required_methods = (
                "overview", "sectors", "lhb", "global_view", "instrument_detail", "events_view",
                "list_rows", "watchlist_metrics", "screener_live_snapshot", "cn_sectors",
                "sector_constituents", "market_breadth", "crypto_categories", "crypto_global",
                "get_benchmarks", "set_benchmarks", "get_global_groups", "set_global_groups",
                "clear_source_errors", "resolve_industries", "load_cn_boards", "load_hk_snapshot",
                "load_cn_pool", "_enabled_crypto_venues", "_coingecko_source", "_crypto_scopes",
                "_known_us_tickers", "_fetch_coingecko_bundle", "_fetch_precious_daily_paginated",
                "refresh_cn_boards_if_stale", "refresh_cn_csi300_if_stale", "refresh_cn_all_if_stale",
                "refresh_cn_pools_if_stale", "refresh_cn_margin_if_stale", "refresh_cn_lhb_if_stale",
                "refresh_hk_snapshot_if_stale", "refresh_us_top_if_stale", "refresh_us_breadth_if_stale",
                "refresh_crypto_snapshot_if_stale",
            )
            for name in required_methods:
                assert callable(getattr(m.board, name)), f"Missing callable BoardService.{name}"

            custom_b = [{"symbol": "000001.SH", "name": "MySSE", "code": "000001.SH", "market": "CN", "dp": 2}]
            m.board.set_benchmarks("a-shares", custom_b, "ws-compat")
            assert m.board.get_benchmarks("a-shares", "ws-compat")[0]["name"] == "MySSE"

            custom_g = [{"name": "Custom", "table": 0, "items": [{"symbol": "^GSPC", "name": "MySPX"}]}]
            m.board.set_global_groups(custom_g, "ws-compat")
            assert m.board.get_global_groups("ws-compat")[0]["name"] == "Custom"

            m.board._errors["cn_boards"] = "err"
            m.board.clear_source_errors("eastmoney")
            assert "cn_boards" not in m.board._errors

            br = await m.board.market_breadth("CN")
            assert br["market"] == "a-shares"
            lr = await m.board.list_rows({"listId": ""}, "ws-compat")
            assert lr == {"listId": "", "rows": []}
        finally:
            await m.close()

    asyncio.run(run())


def test_singleflight_cache_value_dedup_ttl_stale_fallback_eviction_and_demixin(tmp_path: Path):
    # 1. Verify BoardService eliminated all 4-Mixin inheritance and uses explicit composition
    assert BoardService.__bases__ == (object,)
    mro_names = {cls.__name__ for cls in BoardService.__mro__}
    for banned in ("BoardEquitiesMixin", "BoardGlobalMixin", "BoardCryptoMixin", "BoardScreenerLiveMixin"):
        assert banned not in mro_names

    # 2. Direct SingleflightCache tests: concurrent dedup, TTL expiry, stale-on-error, bounded eviction, fetch_entry
    async def run():
        cache = SingleflightCache(max_size=2)
        calls = 0
        gate = asyncio.Event()

        async def _load_a():
            nonlocal calls
            calls += 1
            await gate.wait()
            return {"v": calls}

        t1 = asyncio.create_task(cache.get_or_fetch("k1", 30.0, _load_a))
        t2 = asyncio.create_task(cache.get_or_fetch("k1", 30.0, _load_a))
        await asyncio.sleep(0.02)
        gate.set()
        v1, v2 = await asyncio.gather(t1, t2)
        assert v1 == {"v": 1} and v2 == {"v": 1}
        assert calls == 1

        # Fresh hit does not refetch
        assert await cache.get_or_fetch("k1", 30.0, _load_a) == {"v": 1}
        assert calls == 1

        # TTL expired + upstream failure -> returns stale cached value without advancing refreshed_at
        cache.refreshed_at["k1"] = time.monotonic() - 100.0
        old_ts = cache.refreshed_at["k1"]

        async def _boom():
            raise MarketError("source_unavailable", "down")

        stale = await cache.get_or_fetch("k1", 30.0, _boom, stale_on_error=True)
        assert stale == {"v": 1}
        assert cache.refreshed_at["k1"] == old_ts
        assert "k1" in cache.errors

        with pytest.raises(MarketError):
            await cache.get_or_fetch("k_missing", 30.0, _boom, stale_on_error=False)

        # Bounded LRU eviction (max_size=2)
        await cache.get_or_fetch("k2", 30.0, lambda: asyncio.sleep(0, result="two"))
        await cache.get_or_fetch("k3", 30.0, lambda: asyncio.sleep(0, result="three"))
        assert list(cache.values.keys()) == ["k2", "k3"]

        # Per-item timed dict entry singleflight + stale fallback
        store: dict[str, dict] = {}
        entry_calls = 0
        egate = asyncio.Event()

        async def _load_entry():
            nonlocal entry_calls
            entry_calls += 1
            await egate.wait()
            return {"prev": 100.0}

        e1 = asyncio.create_task(cache.fetch_entry(store, "XAU", 60.0, _load_entry, task_namespace="test"))
        e2 = asyncio.create_task(cache.fetch_entry(store, "XAU", 60.0, _load_entry, task_namespace="test"))
        await asyncio.sleep(0.02)
        egate.set()
        r1, r2 = await asyncio.gather(e1, e2)
        assert entry_calls == 1
        assert r1 is not None and r1["prev"] == 100.0 and r2["prev"] == 100.0

        # Expire entry and fail -> preserves stale entry
        store["XAU"]["_at"] = time.monotonic() - 120.0
        r_stale = await cache.fetch_entry(store, "XAU", 60.0, _boom, task_namespace="test")
        assert r_stale is not None and r_stale["prev"] == 100.0

        # Verify composed service attributes exist on real Market.board instance
        m = _make_market(tmp_path, "comp", sources=[])
        try:
            for attr in (
                "_cache", "_transport", "_prefs", "_crypto", "_cn", "_cn_flow", "_hk", "_us",
                "_overview", "_global", "_detail", "_events", "_watchlist_enrichment", "_watchlist", "_screener_live",
            ):
                assert hasattr(m.board, attr), f"Missing composed service BoardService.{attr}"
            assert isinstance(m.board._cache, SingleflightCache)
        finally:
            await m.close()

    asyncio.run(run())


def test_review2_singleflight_leader_waiter_parity_board_rebind_and_monkeypatch(tmp_path: Path):
    """Covers Review #2 findings:
    1. Leader/waiter parity on stale_on_error=False (warm) & stale_on_error=True (cold) + no stale error leak on timeout.
    2. Rebinding BoardService._errors/_refreshed_at stays synchronized with SingleflightCache.
    3. Monkeypatching BoardService methods intercepts internal sub-service calls."""
    async def run():
        cache = SingleflightCache(max_size=4)
        cache.values["warm"] = {"v": "old"}
        cache.refreshed_at["warm"] = time.monotonic() - 100.0

        gate1 = asyncio.Event()

        async def _fail_after_gate():
            await gate1.wait()
            raise MarketError("source_unavailable", "boom")

        # 1a. Warm stale + stale_on_error=False -> BOTH leader and waiter raise MarketError
        t1 = asyncio.create_task(cache.get_or_fetch("warm", 10.0, _fail_after_gate, force=True, stale_on_error=False))
        t2 = asyncio.create_task(cache.get_or_fetch("warm", 10.0, _fail_after_gate, force=True, stale_on_error=False))
        await asyncio.sleep(0.02)
        gate1.set()
        res = await asyncio.gather(t1, t2, return_exceptions=True)
        assert isinstance(res[0], MarketError) and isinstance(res[1], MarketError)

        # 1b. Cold miss + stale_on_error=True -> BOTH leader and waiter raise MarketError
        gate2 = asyncio.Event()

        async def _fail_cold():
            await gate2.wait()
            raise MarketError("source_unavailable", "cold_boom")

        c1 = asyncio.create_task(cache.get_or_fetch("cold", 10.0, _fail_cold, stale_on_error=True))
        c2 = asyncio.create_task(cache.get_or_fetch("cold", 10.0, _fail_cold, stale_on_error=True))
        await asyncio.sleep(0.02)
        gate2.set()
        cres = await asyncio.gather(c1, c2, return_exceptions=True)
        assert isinstance(cres[0], MarketError) and isinstance(cres[1], MarketError)

        # 1c. Waiter timeout while retry is in flight must NOT leak prior run's error_objs
        gate3 = asyncio.Event()

        async def _slow_ok():
            await gate3.wait()
            return {"ok": True}

        w_leader = asyncio.create_task(cache.get_or_fetch("cold", 10.0, _slow_ok, force=True, stale_on_error=False))
        await asyncio.sleep(0.01)
        w_timed = await cache.get_or_fetch("cold", 10.0, _slow_ok, force=True, timeout=0.02, stale_on_error=False)
        assert w_timed is None  # timed out cleanly without raising prior 'cold_boom'
        gate3.set()
        assert await w_leader == {"ok": True}

        # 2 & 3. BoardService property rebind + monkeypatch interception
        m = _make_market(tmp_path, "r2_props", sources=[])
        try:
            m.board._errors = {"x": (1.0, "err")}
            assert m.board._cache.errors == {"x": (1.0, "err")}
            m.board._refreshed_at = {"k": 42.0}
            assert m.board._cache.refreshed_at == {"k": 42.0}

            seen = []
            m.board._source_enabled = lambda sid: (seen.append(sid) or False)
            out = await m.board._dc_json("https://example.invalid")
            assert out == {} and seen == ["eastmoney"]
        finally:
            await m.close()

    asyncio.run(run())

