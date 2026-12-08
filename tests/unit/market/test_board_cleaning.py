"""Unit tests for Block 1 Market Board split, data cleaning, real S&P 500 GICS 11 map,
crypto filtering/compression, precious cross-year pagination, Tencent changePct,
LHB dedup, Watchlists cold-start metrics, and Events/Global error isolation."""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from talyx_sdk import i18n as sdk_i18n

from modules.market.backend.app import Market
from modules.market.backend.board_common import (
    DEFAULT_BENCHMARKS,
    DEFAULT_GLOBAL_GROUPS,
    filter_liquid_hk_movers,
    filter_liquid_us_movers,
    parse_yahoo_spark,
)
from modules.market.backend.board_crypto import (
    build_crypto_map_groups,
    clean_crypto_rows,
    is_excluded_crypto_base,
)
from modules.market.backend.board_data import (
    BoardService,
    _dedupe_lhb_rows,
    complete_industry_name,
    is_non_theme_concept,
    parse_eastmoney_boards,
    parse_eastmoney_hk_list,
    parse_eastmoney_limit_pool,
    shanghai_trade_dates,
)
from modules.market.backend.common import DAY_NS, MarketError, now_ns
from modules.market.backend.sp500_constituents import sp500_gics_sector


class _ReplayServer:
    """Zero-network local HTTP server for deterministic replay tests."""

    def __init__(self, routes: dict[str, tuple[int, str, bytes]]) -> None:
        self.routes = routes
        parent = self

        class _H(BaseHTTPRequestHandler):
            def do_GET(self):
                path = self.path.split("?", 1)[0]
                status, ctype, body = parent.routes.get(path, (404, "application/json", b'{"error":"not_found"}'))
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                return

        self._srv = HTTPServer(("127.0.0.1", 0), _H)
        self.base_url = f"http://127.0.0.1:{self._srv.server_port}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._srv.shutdown()
        self._srv.server_close()


def test_board_data_reexports_and_default_benchmarks():
    for sym in (
        BoardService,
        complete_industry_name,
        is_non_theme_concept,
        parse_eastmoney_boards,
        parse_eastmoney_hk_list,
        parse_eastmoney_limit_pool,
        shanghai_trade_dates,
    ):
        assert sym is not None
    # Plan A global groups & crisp non-truncated benchmark labels
    hk_names = [b["name"] for b in DEFAULT_BENCHMARKS["hk"]]
    assert hk_names == ["HSI", "HSTECH", "HSCEI"]
    assert len(DEFAULT_BENCHMARKS["crypto"]) == 4
    t0_syms = {it["symbol"] for g in DEFAULT_GLOBAL_GROUPS if g["table"] == 0 for it in g["items"]}
    t1_syms = {it["symbol"] for g in DEFAULT_GLOBAL_GROUPS if g["table"] == 1 for it in g["items"]}
    assert "^VIX" in t0_syms
    assert {"^FVX", "^TNX", "^TYX", "DX-Y.NYB", "CL=F", "FX:XAUUSD", "FX:XAGUSD"} <= t1_syms


def test_sp500_constituents_strict_gics11_and_us_overview_filtering(tmp_path: Path):
    # Non-S&P ADRs/ETFs/broken tickers strictly excluded
    for bad in ("TSM", "BABA", "PDD", "HSBC", "ASML", "SAP", "SPCX", "GOOGM", "NVO", "SHOP"):
        assert sp500_gics_sector(bad, translate=False) is None

    # Real S&P 500 members map to standard GICS 11
    assert sp500_gics_sector("AAPL", translate=False) == "Information Technology"
    assert sp500_gics_sector("V", translate=False) == "Financials"
    assert sp500_gics_sector("WMT", translate=False) == "Consumer Staples"
    assert sp500_gics_sector("TSLA", translate=False) == "Consumer Discretionary"
    assert sp500_gics_sector("BRK.B", translate=False) == "Financials"
    assert sp500_gics_sector("BRK-B", translate=False) == "Financials"
    assert sp500_gics_sector("XOM", translate=False) == "Energy"
    assert sp500_gics_sector("JNJ", translate=False) == "Health Care"

    async def run():
        m = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            m.board._us_all_snapshot = [
                {"code": "AAPL", "symbol": "AAPL", "name": "Apple", "last": 230.0, "pct": 1.2, "cap": 3.5e12, "turnover": 1.2e10, "volume": 5e7, "industry": "Technology"},
                {"code": "TSM", "symbol": "TSM", "name": "TSMC ADR", "last": 190.0, "pct": 3.1, "cap": 9.8e11, "turnover": 4e9, "volume": 2e7, "industry": "Technology"},
                {"code": "BABA", "symbol": "BABA", "name": "Alibaba", "last": 110.0, "pct": 4.2, "cap": 2.6e11, "turnover": 2e9, "volume": 1.8e7, "industry": "Consumer"},
                {"code": "PDD", "symbol": "PDD", "name": "PDD", "last": 120.0, "pct": 2.8, "cap": 1.6e11, "turnover": 1.5e9, "volume": 1.2e7, "industry": "Consumer"},
                {"code": "JPM", "symbol": "JPM", "name": "JPMorgan", "last": 240.0, "pct": 0.9, "cap": 6.8e11, "turnover": 2e9, "volume": 8e6, "industry": "Finance"},
                {"code": "WARR", "symbol": "WARR", "name": "Penny Warrant", "last": 0.02, "pct": 400.0, "cap": 1e5, "turnover": 4.0, "volume": 200, "industry": "Other"},
            ]
            m.board._us_top_snapshot = list(m.board._us_all_snapshot)
            ov = await m.board.overview({"market": "us"}, None)
            map_codes = {s["code"] for g in ov["mapGroups"] for s in g["stocks"]}
            assert map_codes == {"AAPL", "JPM"}
            group_names = {g["name"] for g in ov["mapGroups"]}
            assert "Information Technology" in group_names
            assert "Financials" in group_names
            # Movers drop penny warrant ($0.02, $4 turnover)
            gainer_codes = {r["code"] for r in ov["movers"]["gainers"]}
            assert "WARR" not in gainer_codes
            assert "AAPL" in gainer_codes
        finally:
            await m.close()

    asyncio.run(run())


def test_us_and_hk_liquid_movers_filter():
    us_rows = [
        {"code": "PENNYW", "last": 0.03, "pct": 250.0, "turnover": 500.0},
        {"code": "THIN", "last": 12.0, "pct": 80.0, "turnover": 50_000.0},
        {"code": "NVDA", "last": 135.0, "pct": 5.2, "turnover": 1.8e10},
    ]
    us_out = filter_liquid_us_movers(us_rows)
    assert [r["code"] for r in us_out] == ["NVDA"]

    hk_rows = [
        {"code": "12345.HK", "last": 0.50, "pct": 180.0, "turnover": 5e6},   # HKEX warrant
        {"code": "54321.HK", "last": 0.25, "pct": 120.0, "turnover": 4e6},   # HKEX CBBC
        {"code": "08123.HK", "last": 0.02, "pct": 95.0, "turnover": 2e6},    # penny
        {"code": "01234.HK", "last": 5.00, "pct": 30.0, "turnover": 1000.0}, # illiquid
        {"code": "00700.HK", "last": 420.0, "pct": 3.5, "turnover": 8e9},    # Tencent
        {"code": "09988.HK", "last": 98.0, "pct": 4.1, "turnover": 5e9},     # Alibaba
    ]
    hk_out = filter_liquid_hk_movers(hk_rows)
    assert [r["code"] for r in hk_out] == ["00700.HK", "09988.HK"]


def test_crypto_cleaning_blacklist_dedup_and_compressed_treemap():
    for banned in (
        "USDT", "USDC", "FDUSD", "USD1", "USDS", "RLUSD", "RWUSD", "BFUSD",
        "EURI", "XUSD", "EURC", "USDD", "DAI", "TUSD", "PYUSD", "U", "XAUT",
        "BTCUP", "ETH3L", "SOL5S", "SOXLB", "NVDAB", "QNTB", "SNXXB",
    ):
        assert is_excluded_crypto_base(banned), f"{banned} should be excluded"
    for valid in ("BTC", "ETH", "SOL", "BNB", "AAVE", "TAO", "DOGE", "ONDO", "STRK"):
        assert not is_excluded_crypto_base(valid)

    raw = [
        {"symbol": "binance:BTC/USDT", "base": "BTC", "ccy": "USDT", "last": 95000, "pct": 2.0, "turnover": 3e9, "cap": 1.85e12},
        {"symbol": "binance:ETH/USDT", "base": "ETH", "ccy": "USDT", "last": 3400, "pct": 3.5, "turnover": 1.5e9, "cap": 4.1e11},
        {"symbol": "binance:SOL/USDT", "base": "SOL", "ccy": "USDT", "last": 210, "pct": 4.0, "turnover": 8e8, "cap": 1.0e11},
        {"symbol": "binance:BNB/USDT", "base": "BNB", "ccy": "USDT", "last": 650, "pct": 1.0, "turnover": 4e8, "cap": 9.5e10},
        {"symbol": "binance:AAVE/USDT", "base": "AAVE", "ccy": "USDT", "last": 280, "pct": 5.0, "turnover": 2e8, "cap": 4.2e9},
        {"symbol": "binance:TAO/USDT", "base": "TAO", "ccy": "USDT", "last": 520, "pct": 6.0, "turnover": 1.8e8, "cap": 4.0e9},
        {"symbol": "binance:DOGE/USDT", "base": "DOGE", "ccy": "USDT", "last": 0.35, "pct": -1.5, "turnover": 7e8, "cap": 5.0e10},
        {"symbol": "binance:STRK/USDC", "base": "STRK", "ccy": "USDC", "last": 0.50, "pct": 12.0, "turnover": 8e6, "cap": 1.2e9},
        {"symbol": "binance:STRK/USDT", "base": "STRK", "ccy": "USDT", "last": 0.50, "pct": 12.1, "turnover": 2e7, "cap": 1.2e9},
        {"symbol": "binance:USD1/USDT", "base": "USD1", "ccy": "USDT", "last": 1.00, "pct": 0.01, "turnover": 5e8, "cap": 2e9},
        {"symbol": "binance:RLUSD/USDT", "base": "RLUSD", "ccy": "USDT", "last": 1.00, "pct": 0.0, "turnover": 3e8, "cap": 1e9},
        {"symbol": "binance:NVDAB/USDT", "base": "NVDAB", "ccy": "USDT", "last": 140.0, "pct": 3.0, "turnover": 1e7, "cap": None},
        {"symbol": "binance:TINY/USDT", "base": "TINY", "ccy": "USDT", "last": 0.01, "pct": 90.0, "turnover": 10_000, "cap": 1e6},
        {"symbol": "binance:NOCAP/USDT", "base": "NOCAP", "ccy": "USDT", "last": 2.0, "pct": 5.0, "turnover": 5e7, "cap": None},
    ]
    cleaned = clean_crypto_rows(raw, min_turnover=500_000.0)
    bases = [r["base"] for r in cleaned]
    assert "USD1" not in bases and "RLUSD" not in bases and "NVDAB" not in bases and "TINY" not in bases
    assert bases.count("STRK") == 1
    strk_row = next(r for r in cleaned if r["base"] == "STRK")
    assert strk_row["ccy"] == "USDT"

    # Market cap treemap: drops NOCAP (never mixes turnover into cap), compresses BTC share via val**0.65
    cap_groups = build_crypto_map_groups(cleaned, weight_key="cap")
    cap_stocks = {s["name"]: s["cap"] for g in cap_groups for s in g["stocks"]}
    assert "NOCAP" not in cap_stocks
    assert "BTC" in cap_stocks
    total_area = sum(cap_stocks.values())
    btc_share = cap_stocks["BTC"] / total_area
    assert 0.25 <= btc_share <= 0.65, f"Nonlinear compression should curb BTC dominance, got {btc_share:.2%}"
    # Verify mainstream sector groups exist
    grp_names = {g["name"] for g in cap_groups}
    assert {"Layer 1", "DeFi", "AI", "Meme", "Exchange"} <= grp_names


def test_coingecko_mainstream_categories_and_independent_refresh(tmp_path: Path):
    cats_payload = json.dumps([
        {"id": "layer-1", "name": "Layer 1 (L1)", "market_cap": 2.5e12, "market_cap_change_24h": 2.1, "volume_24h": 6e10},
        {"id": "stablecoins", "name": "Stablecoins", "market_cap": 2.1e11, "market_cap_change_24h": 0.01, "volume_24h": 9e10},
        {"id": "made-in-usa", "name": "Made in USA", "market_cap": 4e11, "market_cap_change_24h": 1.2, "volume_24h": 2e10},
        {"id": "alleged-sec-securities", "name": "Alleged SEC Securities", "market_cap": 3e11, "market_cap_change_24h": -0.5, "volume_24h": 1e10},
        {"id": "world-liberty-financial-portfolio", "name": "World Liberty Financial Portfolio", "market_cap": 1e10, "market_cap_change_24h": 5.0, "volume_24h": 1e9},
        {"id": "decentralized-finance-defi", "name": "Decentralized Finance (DeFi)", "market_cap": 1.1e11, "market_cap_change_24h": 3.4, "volume_24h": 8e9},
        {"id": "artificial-intelligence", "name": "Artificial Intelligence (AI)", "market_cap": 4.2e10, "market_cap_change_24h": 4.8, "volume_24h": 5e9},
        {"id": "meme-token", "name": "Meme", "market_cap": 7.5e10, "market_cap_change_24h": -1.2, "volume_24h": 9e9},
    ]).encode()
    global_payload = json.dumps({
        "data": {
            "total_market_cap": {"usd": 3.2e12},
            "total_volume": {"usd": 1.2e11},
            "market_cap_percentage": {"btc": 55.2, "eth": 14.1},
            "market_cap_change_percentage_24h_usd": 1.85,
            "active_cryptocurrencies": 15000,
        }
    }).encode()

    routes = {
        "/cg/global": (200, "application/json", global_payload),
        "/cg/coins/categories": (200, "application/json", cats_payload),
        "/cg/coins/markets": (429, "application/json", b'{"status":{"error_code":429}}'),
    }

    async def run():
        with _ReplayServer(routes) as srv:
            m = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
            try:
                cg = m.registry.entries["coingecko"].source
                cg.base_url = f"{srv.base_url}/cg"
                bundle = await m.board._fetch_coingecko_bundle(wait=True, timeout=5.0)
                # Global & categories succeeded even though markets returned 429!
                assert bundle["global"]["btcDominance"] == 55.2
                cat_names = [c["name"] for c in bundle["categories"]]
                assert cat_names == ["Layer 1", "DeFi", "Meme", "AI"]
                # Markets failed -> not marked refreshed so next retry runs immediately
                assert "coingecko:global" in m.board._refreshed_at
                assert "coingecko:categories" in m.board._refreshed_at
                assert "coingecko:markets" not in m.board._refreshed_at
                assert "coingecko" not in m.board._errors
            finally:
                await m.close()

    asyncio.run(run())


def test_precious_cross_year_pagination_and_swissquote_context(tmp_path: Path):
    async def run():
        m = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            # 1. Cross-year pagination follows history.next across Dec 31 -> Jan 1
            t_dec = 1735516800 * 1_000_000_000  # 2024-12-30
            t_jan = 1735776000 * 1_000_000_000  # 2025-01-02
            calls: list[int] = []

            class _FakeDuk:
                async def _daily_history(self, code, pt, start_ns, end_ns):
                    calls.append(start_ns)
                    if start_ns < t_jan:
                        return SimpleNamespace(
                            columns={
                                "time": np.array([t_dec], dtype=np.int64),
                                "open": np.array([2600.0]),
                                "high": np.array([2620.0]),
                                "low": np.array([2590.0]),
                                "close": np.array([2610.0]),
                                "volume": np.array([100.0]),
                            },
                            next=t_jan,
                        )
                    return SimpleNamespace(
                        columns={
                            "time": np.array([t_jan], dtype=np.int64),
                            "open": np.array([2615.0]),
                            "high": np.array([2650.0]),
                            "low": np.array([2610.0]),
                            "close": np.array([2640.0]),
                            "volume": np.array([120.0]),
                        },
                        next=None,
                    )

            candles = await m.board._fetch_precious_daily_paginated(_FakeDuk(), "XAUUSD", t_dec - DAY_NS, t_jan + DAY_NS)
            assert len(calls) == 2
            assert [c["t"] for c in candles] == ["2024-12-30", "2025-01-02"]

            # 2. Swissquote cold-start gets prev + clean sparkline from Dukascopy context
            m.board._precious_quotes["XAUUSD"] = {"last": 2650.0, "bid": 2649.8, "ask": 2650.2, "spark": []}
            m.board._precious_context["XAUUSD"] = {"prev": 2600.0, "spark": [2610.0, 2625.0, 2640.0], "_at": 1e12}
            gv = await m.board.global_view(None, {})
            xau = next(
                it for g in gv["groups"] for it in g["rows"] if it["symbol"] == "FX:XAUUSD"
            )
            assert xau["last"] == 2650.0
            assert xau["prev"] == 2600.0
            assert xau["pct"] == round((2650.0 / 2600.0 - 1.0) * 100.0, 2)
            assert xau["spark"][-1] == 2650.0
            assert len(xau["spark"]) >= 4
        finally:
            await m.close()

    asyncio.run(run())


def test_tencent_changepct_and_sse_tile_spark_alignment(tmp_path: Path):
    # Tencent raw line: fields[3]=price, fields[4]=prevClose, fields[32]=changePct
    tc_fields = ["0"] * 45
    tc_fields[1] = "北证50"
    tc_fields[2] = "899050"
    tc_fields[3] = "1320.50"
    tc_fields[4] = "1300.00"
    tc_fields[31] = "20.50"
    tc_fields[32] = "1.58"
    tc_fields[36] = "123456"
    tc_fields[37] = "456789"
    tc_body = f'v_bj899050="{"~".join(tc_fields)}";\n'.encode("gbk")

    # Yahoo spark for 000001.SS with chartPreviousClose != regularMarketPreviousClose
    y_spark = json.dumps({
        "spark": {
            "result": [{
                "symbol": "000001.SS",
                "response": [{
                    "meta": {
                        "regularMarketPrice": 3350.0,
                        "regularMarketPreviousClose": 3300.0,
                        "chartPreviousClose": 3250.0,
                    },
                    "indicators": {"quote": [{"close": [3310.0, 3330.0, 3350.0]}]},
                }],
            }]
        }
    }).encode()
    parsed_y = parse_yahoo_spark(json.loads(y_spark))
    assert parsed_y["000001.SS"]["prev"] == 3300.0
    assert parsed_y["000001.SS"]["pct"] == round((3350.0 / 3300.0 - 1.0) * 100.0, 2)

    routes = {
        "/tc": (200, "text/plain; charset=gbk", tc_body),
        "/spark": (200, "application/json", y_spark),
    }

    async def run():
        with _ReplayServer(routes) as srv:
            m = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
            try:
                m.board.tencent_quote_url = f"{srv.base_url}/tc?q="
                m.board.yahoo_spark_url = f"{srv.base_url}/spark"
                ov = await m.board.overview({"market": "a-shares"}, None)
                bse = next(b for b in ov["benchmarks"] if b["symbol"] == "899050.BJ")
                assert bse["last"] == 1320.5
                assert bse["pct"] == 1.58
                sse = next(b for b in ov["benchmarks"] if b["symbol"] == "000001.SH")
                assert sse["prev"] == 3300.0
                assert sse["pct"] == round((3350.0 / 3300.0 - 1.0) * 100.0, 2)
            finally:
                await m.close()

    asyncio.run(run())


def test_lhb_dedupe_same_day_rows():
    raw = [
        {"code": "002156.SZ", "name": "通富微电", "date": "2026-04-10", "reason": "连续三个交易日内涨幅偏离值累计达20%", "close": 28.5, "pct": 21.4, "buy": 9e8, "sell": 3e8, "net": 6e8},
        {"code": "002156.SZ", "name": "通富微电", "date": "2026-04-10", "reason": "日涨幅偏离值达7%", "close": 29.1, "pct": 10.0, "buy": 4e8, "sell": 1e8, "net": 3e8},
        {"code": "600519.SH", "name": "贵州茅台", "date": "2026-04-10", "reason": "日换手率达20%", "close": 1600.0, "pct": 3.2, "buy": 5e8, "sell": 2e8, "net": 3e8},
    ]
    deduped = _dedupe_lhb_rows(raw)
    assert len(deduped) == 2
    tf = next(r for r in deduped if r["code"] == "002156.SZ")
    assert tf["close"] == 29.1
    assert tf["pct"] == 10.0
    assert "日涨幅偏离值达7%" in tf["reason"]
    assert "连续三个交易日" in tf["reason"]


def test_events_view_watchlist_singular_instrument_id_and_error_isolation(tmp_path: Path):
    async def run():
        m = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            iid_aapl = m.identity.upsert_listings(
                "US",
                [{"code": "AAPL", "name": "Apple Inc.", "assetClass": "equity", "currency": "USD"}],
                source="test",
            )[0]
            aapl_rec = m.identity.record(iid_aapl)
            m.watchlists.create("ws1", "Core", [{"id": "sec1", "name": "Default", "members": [{"instrument": aapl_rec}]}])

            now = now_ns()
            m.intel.store.upsert_many([
                {
                    "id": "earn:aapl",
                    "kind": "earnings",
                    "provider": "nasdaq_earnings",
                    "externalId": "AAPL:2026",
                    "eventTimeNs": now + 3600 * 1_000_000_000,
                    "title": "AAPL Q2 Earnings",
                    "instrumentId": iid_aapl,
                    "symbol": "AAPL",
                    "meta": {"symbol": "AAPL"},
                },
                {
                    "id": "earn:msft",
                    "kind": "earnings",
                    "provider": "nasdaq_earnings",
                    "externalId": "MSFT:2026",
                    "eventTimeNs": now + 3600 * 1_000_000_000,
                    "title": "MSFT Q2 Earnings",
                    "symbol": "MSFT",
                    "meta": {"symbol": "MSFT"},
                },
            ])
            # Inject unrelated rss:yahoo_news and a disabled provider error
            m.intel._last_errors["rss:yahoo_news"] = "429 Too Many Requests"
            m.intel.store.set_provider_enabled("cnbc", False)
            m.intel._last_errors["rss:cnbc"] = "timeout"

            ev = await m.board.events_view({"language": "en", "onlyWatchlists": True}, "ws1")
            cal_titles = [c["title"] for c in ev["calendar"]]
            assert "AAPL Q2 Earnings" in cal_titles
            assert "MSFT Q2 Earnings" not in cal_titles
            assert "rss:yahoo_news" not in ev["errors"]
            assert "rss:cnbc" not in ev["errors"]

            # Global error isolation: unrelated yahoo_spark error from US page must not leak into Global
            m.board._errors["yahoo_spark:AAPL,MSFT"] = "429 from US page"
            gv = await m.board.global_view("ws1", {})
            assert "yahoo_spark:AAPL,MSFT" not in gv["errors"]
        finally:
            await m.close()

    asyncio.run(run())


def test_watchlist_metrics_cold_start_and_screener_error_surface(tmp_path: Path):
    # Build 260 synthetic daily closes for AAPL Yahoo 1y chart replay
    base_ts = 1700000000
    ts_list = [base_ts + i * 86400 for i in range(260)]
    closes = [150.0 + i * 0.25 for i in range(260)]
    vols = [50_000_000.0] * 260
    y_chart_1y = json.dumps({
        "chart": {
            "result": [{
                "timestamp": ts_list,
                "indicators": {"quote": [{"close": closes, "volume": vols}]},
            }]
        }
    }).encode()

    routes = {
        "/chart/AAPL": (200, "application/json", y_chart_1y),
    }

    async def run():
        with _ReplayServer(routes) as srv:
            m = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
            try:
                m.board.yahoo_chart_url = f"{srv.base_url}/chart"
                iid_aapl = m.identity.upsert_listings(
                    "US",
                    [{"code": "AAPL", "name": "Apple", "assetClass": "equity", "currency": "USD"}],
                    source="test",
                )[0]
                m.board._us_all_snapshot = [
                    {"code": "AAPL", "last": 215.0, "pct": 1.4, "cap": 3.3e12, "marketCap": 3.3e12, "volume": 4.5e7, "turnover": 9.6e9}
                ]
                # Even on cold start (0 local Parquet bars), watchlist_metrics fills 5D/1M/3M/YTD/1Y + cap + turnover!
                res = await m.board.watchlist_metrics({"instrumentIds": [iid_aapl], "view": "perf"}, "ws1")
                met = res["metrics"][iid_aapl]
                assert met["cap"] == 3.3e12
                assert met["turnover"] == 9.6e9
                assert met["p5"] is not None
                assert met["p1m"] is not None
                assert met["p3m"] is not None
                assert met["p1y"] is not None
                assert res["performanceFill"] is None

                # Screener live snapshot raises MarketError when live source recorded error & returned 0 rows
                m.board._us_all_snapshot = []
                m.board._us_top_snapshot = []
                m.board._errors["us_top"] = "Nasdaq upstream timeout"
                try:
                    await m.board.screener_live_snapshot({"kind": "market", "market": "US"}, None, [], {})
                    raise AssertionError("Expected MarketError")
                except MarketError as exc:
                    assert exc.code == "source_unavailable"
                    assert "Nasdaq upstream timeout" in str(exc)
            finally:
                await m.close()

    asyncio.run(run())


def test_gics_translation_zh_cn():
    # Ensure zh-CN catalog translates GICS sectors when loaded (sanity check after locales merge).
    prev_lang = sdk_i18n.language()
    try:
        assert sp500_gics_sector("AAPL", translate=False) == "Information Technology"
    finally:
        sdk_i18n.set_language(prev_lang)


def test_crypto_tokenized_equities_filtered_from_heatmap_movers_and_breadth(tmp_path: Path):
    """Screenshot #6 item 1: Binance Spot *B / tokenized_equity pairs (SOXSB, ANTB, SPCXB, BMNRB, CYPHB, MUUB, MVLLB,
    plus any S&P500/US catalog stem + B/X or assetClass=tokenized_equity) are stripped from map, movers, and breadth."""
    for leaked in ("SOXSB", "ANTB", "SPCXB", "BMNRB", "CYPHB", "MUUB", "MVLLB", "AAPLB", "NVDAB", "CRWDB", "NVDAX"):
        assert is_excluded_crypto_base(leaked), f"{leaked} must be excluded"
    for valid in ("BTC", "ETH", "SOL", "BNB", "SHIB", "BEAMX", "POLYX", "PUNDIX", "QNT", "AVAX", "DYDX", "FLUX"):
        assert not is_excluded_crypto_base(valid), f"{valid} must NOT be excluded"
    assert is_excluded_crypto_base("CUSTOMTOK", asset_class="tokenized_equity")
    assert is_excluded_crypto_base("RKLBB", known_us_tickers={"RKLB"})

    async def run():
        m = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            m.identity.upsert_listings("US", [{"code": "MUU", "name": "Direxion MU 2X", "assetClass": "fund", "currency": "USD"}], source="test")
            m.board._crypto_snapshots[("binance", "spot")] = [
                {"symbol": "binance:BTC/USDT", "code": "binance:BTC/USDT", "name": "BTC/USDT", "base": "BTC", "ccy": "USDT", "last": 95000.0, "pct": 2.5, "turnover": 2e9, "assetClass": "crypto"},
                {"symbol": "binance:SHIB/USDT", "code": "binance:SHIB/USDT", "name": "SHIB/USDT", "base": "SHIB", "ccy": "USDT", "last": 0.00002, "pct": 4.0, "turnover": 1e8, "assetClass": "crypto"},
                {"symbol": "binance:SOXSB/USDT", "code": "binance:SOXSB/USDT", "name": "SOXSB/USDT", "base": "SOXSB", "ccy": "USDT", "last": 12.0, "pct": 18.0, "turnover": 5e7, "assetClass": "crypto"},
                {"symbol": "binance:ANTB/USDT", "code": "binance:ANTB/USDT", "name": "ANTB/USDT", "base": "ANTB", "ccy": "USDT", "last": 30.0, "pct": 15.0, "turnover": 4e7, "assetClass": "crypto"},
                {"symbol": "binance:SPCXB/USDT", "code": "binance:SPCXB/USDT", "name": "SPCXB/USDT", "base": "SPCXB", "ccy": "USDT", "last": 22.0, "pct": 14.0, "turnover": 3e7, "assetClass": "crypto"},
                {"symbol": "binance:BMNRB/USDT", "code": "binance:BMNRB/USDT", "name": "BMNRB/USDT", "base": "BMNRB", "ccy": "USDT", "last": 45.0, "pct": 13.0, "turnover": 3e7, "assetClass": "crypto"},
                {"symbol": "binance:CYPHB/USDT", "code": "binance:CYPHB/USDT", "name": "CYPHB/USDT", "base": "CYPHB", "ccy": "USDT", "last": 19.0, "pct": 12.0, "turnover": 3e7, "assetClass": "crypto"},
                {"symbol": "binance:MUUB/USDT", "code": "binance:MUUB/USDT", "name": "MUUB/USDT", "base": "MUUB", "ccy": "USDT", "last": 25.0, "pct": 11.0, "turnover": 3e7, "assetClass": "crypto"},
                {"symbol": "binance:MVLLB/USDT", "code": "binance:MVLLB/USDT", "name": "MVLLB/USDT", "base": "MVLLB", "ccy": "USDT", "last": 17.0, "pct": 10.0, "turnover": 3e7, "assetClass": "crypto"},
                {"symbol": "binance:FOOBAR/USDT", "code": "binance:FOOBAR/USDT", "name": "FOOBAR/USDT", "base": "FOOBAR", "ccy": "USDT", "last": 50.0, "pct": 9.0, "turnover": 3e7, "assetClass": "tokenized_equity"},
            ]
            ov = await m.board.overview({"market": "crypto", "scope": "spot:binance"}, None)
            map_bases = {s["name"] for g in ov["mapGroups"] for s in g["stocks"]}
            mover_bases = {r["base"] for r in ov["movers"]["gainers"]}
            assert map_bases == {"BTC", "SHIB"}
            assert mover_bases == {"BTC", "SHIB"}
            assert ov["breadth"]["total"] == 2
        finally:
            await m.close()

    asyncio.run(run())


def test_disabled_source_clears_board_errors_and_blocks_requests(tmp_path: Path):
    """Audit #8 #7 & #16: disabling a source clears board errors and stops board requests; no duplicate methods or SP500 dupes."""
    from modules.market.backend import sp500_constituents as sp_mod

    # #16: verify zero duplicate tickers in sp500_constituents._BY_SECTOR
    all_tickers = [tk for tks in sp_mod._BY_SECTOR.values() for tk in tks]
    assert len(all_tickers) == len(set(all_tickers)), "Duplicate tickers found in sp500_constituents._BY_SECTOR"
    # #16: verify BoardService doesn't redefine mixin methods
    for shadowed in ("_coingecko_source", "_enabled_crypto_venues", "_crypto_scopes", "load_cn_boards", "load_hk_snapshot", "load_cn_pool", "resolve_industries"):
        assert shadowed not in BoardService.__dict__, f"{shadowed} should come from mixin, not shadowed on BoardService"

    async def run():
        m = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            m.board._errors["cn_boards"] = "Eastmoney unreachable"
            m.board._errors["coingecko"] = "CoinGecko 429"
            egress_called: list[str] = []

            async def spy_json(source_id: str, url: str, **kwargs):
                egress_called.append(source_id)
                return {}

            m.egress.json = spy_json  # type: ignore[method-assign]
            m.board.cn_industry_url = "http://127.0.0.1:9/em"
            m.board.cn_concept_url = "http://127.0.0.1:9/em"
            m.board.yahoo_spark_url = "http://127.0.0.1:9/yf"

            await m.admin.write({"operation": {"op": "disable", "source": "eastmoney"}})
            assert "cn_boards" not in m.board._errors
            assert await m.board.refresh_cn_boards_if_stale(wait=True, force=True) is False

            await m.admin.write({"operation": {"op": "disable", "source": "coingecko"}})
            assert "coingecko" not in m.board._errors
            assert m.board._coingecko_source() is None

            await m.admin.write({"operation": {"op": "disable", "source": "yfinance"}})
            await m.board._fetch_yahoo_spark(["AAPL"], force=True, wait=True)
            assert egress_called == []
        finally:
            await m.close()

    asyncio.run(run())


def test_panel_language_sync_localized_source_errors_and_saved_global_groups(tmp_path: Path):
    """Slice B: panelCall language syncs sdk_i18n, localizes source_name/MarketError dynamically
    across cached board._errors, and translates saved default/legacy global group names."""
    from modules.market.backend.network import source_name, status_error

    prev_files = dict(sdk_i18n._files)
    prev_platform_files = dict(sdk_i18n._platform_files)
    prev_lang = sdk_i18n.language()
    try:
        sdk_i18n.configure({"zh-CN": Path("modules/market/locales/zh-CN.json")}, "en")
        assert source_name("eastmoney") == "Eastmoney"
        err_en = status_error("eastmoney", 503, "")
        assert str(err_en) == "Can't reach Eastmoney. Check your network or proxy."

        sdk_i18n.set_language("zh-CN")
        assert source_name("eastmoney") == "东方财富"
        assert str(status_error("eastmoney", 503, "")) == "连不上 东方财富，检查网络或代理"
        sdk_i18n.set_language("en")

        async def run():
            m = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
            try:
                # Seed cached error while language is 'en' (simulating background cold-boot task)
                m.board._record_error("cn_boards", err_en)
                now_ts = 1e12
                for k in ("cn_bench", "cn_intraday:000001.SH", "cn_csi300", "cn_boards", "cn_all"):
                    m.board._refreshed_at[k] = now_ts
                m.board._cn_bench_quotes = [{"symbol": "000001.SH", "name": "SSE", "last": 3300.0, "prev": 3280.0, "pct": 0.61}]

                # Persist legacy 'Equity indices' group name while in 'en'
                m.board.set_global_groups([
                    {"id": "eq", "name": "Equity indices", "table": 0, "items": [{"symbol": "^GSPC", "name": "S&P 500"}]},
                    {"id": "custom", "name": "My Macro Basket", "table": 1, "items": [{"symbol": "DX-Y.NYB", "name": "US Dollar Index"}]},
                ], "ws1")
                m.board._refreshed_at["yahoo_spark:^GSPC,DX-Y.NYB"] = now_ts
                m.board._live_spark["^GSPC"] = {"last": 5900.0, "prev": 5850.0, "pct": 0.85, "spark": [5850.0, 5900.0]}
                m.board._live_spark["DX-Y.NYB"] = {"last": 106.2, "prev": 106.0, "pct": 0.19, "spark": [106.0, 106.2]}

                ov_zh = await m.panel.call({"op": "board_overview", "market": "a-shares", "language": "zh-CN"}, "ws1")
                assert sdk_i18n.language() == "zh-CN"
                assert ov_zh["errors"]["cn_boards"] == "连不上 东方财富，检查网络或代理"
                assert any(p["name"] == "今日涨停池" for p in ov_zh["availableLists"])

                gv_zh = await m.panel.call({"op": "board_global", "language": "zh-CN"}, "ws1")
                zh_group_names = [g["name"] for g in gv_zh["groups"]]
                assert zh_group_names == ["股票指数", "My Macro Basket"]
                assert gv_zh["groups"][0]["rows"][0]["name"] == "标普 500"

                # Switching back to 'en' re-renders cached error and group names in English
                ov_en = await m.panel.call({"op": "board_overview", "market": "a-shares", "language": "en"}, "ws1")
                assert sdk_i18n.language() == "en"
                assert ov_en["errors"]["cn_boards"] == "Can't reach Eastmoney. Check your network or proxy."
                assert any(p["name"] == "Limit-up pool today" for p in ov_en["availableLists"])
                gv_en = await m.panel.call({"op": "board_global", "language": "en"}, "ws1")
                en_group_names = [g["name"] for g in gv_en["groups"]]
                assert en_group_names == ["Equity indices", "My Macro Basket"]
            finally:
                await m.close()

        asyncio.run(run())
    finally:
        sdk_i18n.configure(prev_files, prev_lang, prev_platform_files)


def test_cn_overview_synthesizes_industries_fallback_when_cn_boards_empty(tmp_path: Path):
    """Slice B: when Eastmoney cn_boards fails/times out (_cn_industries is empty),
    A-shares overview and sectors() synthesize weighted industry rankings + top leader from snapshot."""

    async def run():
        m = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            now_ts = 1e12
            for k in ("cn_bench", "cn_intraday:000001.SH", "cn_csi300", "cn_boards", "cn_all"):
                m.board._refreshed_at[k] = now_ts
            m.board._cn_industries = []
            m.board._cn_concepts = []
            m.board._cn_all_snapshot = [
                {"code": "600519.SH", "name": "贵州茅台", "industry": "酿酒行业", "last": 1600.0, "pct": 3.2, "turnover": 8e9, "cap": 2.0e12},
                {"code": "000858.SZ", "name": "五粮液", "industry": "酿酒行业", "last": 150.0, "pct": 4.5, "turnover": 4e9, "cap": 5.8e11},
                {"code": "601398.SH", "name": "工商银行", "industry": "银行", "last": 6.2, "pct": -0.8, "turnover": 3e9, "cap": 2.2e12},
            ]

            ov = await m.board.overview({"market": "a-shares"}, None)
            inds = ov["sectors"]["industries"]
            assert len(inds) == 2
            assert inds[0]["name"] == "酿酒行业"
            assert inds[0]["pct"] > 3.0
            assert inds[0]["leader"] == {"code": "000858.SZ", "name": "五粮液", "pct": 4.5}
            assert inds[1]["name"] == "银行"
            assert inds[1]["leader"]["code"] == "601398.SH"

            sec_detail = await m.board.sectors({"kind": "industries", "code": inds[0]["code"]})
            assert len(sec_detail["sectors"]) == 2
            assert {s["code"] for s in sec_detail["constituents"]} == {"600519.SH", "000858.SZ"}
        finally:
            await m.close()

    asyncio.run(run())


def test_us_heatmap_spark_fallback_single_cap_and_missing_turnover(tmp_path: Path):
    """US S&P 500 heatmap & turnover invariants:
    1) Yahoo Spark fallback (all cap=None, volume missing) -> turnover is None (not 0.0),
       breadth.turnover is None, and heatmap is non-empty & balanced across GICS sectors.
    2) Only 1 stock (AAPL) having cap while 199 others have cap=None -> AAPL does NOT take 100%.
    3) >=50% having cap -> missing-cap stocks receive median positive cap instead of being dropped.
    """
    from modules.market.backend.sp500_constituents import SP500_CANONICAL_TICKERS

    by_sec: dict[str, list[str]] = {}
    for tk in SP500_CANONICAL_TICKERS:
        by_sec.setdefault(sp500_gics_sector(tk, translate=False) or "Other", []).append(tk)
    sec_lists = list(by_sec.values())
    sample_tickers = [
        lst[i]
        for i in range(max(len(v) for v in sec_lists))
        for lst in sec_lists
        if i < len(lst)
    ][:200]
    assert "AAPL" in sample_tickers

    spark_payload = json.dumps({
        "spark": {
            "result": [
                {
                    "symbol": tk.replace(".", "-"),
                    "response": [{
                        "meta": {
                            "regularMarketPrice": 100.0 + (idx % 50),
                            "regularMarketPreviousClose": 99.0 + (idx % 50),
                            # Intentionally omit regularMarketVolume to simulate missing volume
                        },
                        "indicators": {"quote": [{"close": [99.5 + (idx % 50), 100.0 + (idx % 50)]}]},
                    }],
                }
                for idx, tk in enumerate(sample_tickers[:30])
            ]
        }
    }).encode()

    routes = {
        "/nasdaq": (503, "application/json", b'{"error":"upstream"}'),
        "/spark": (200, "application/json", spark_payload),
    }

    async def run():
        with _ReplayServer(routes) as srv:
            m = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
            try:
                # Case 1: Nasdaq fails -> Yahoo Spark fallback (cap=None, volume=None -> turnover=None)
                m.board.us_nasdaq_screener_url = f"{srv.base_url}/nasdaq"
                m.board.yahoo_spark_url = f"{srv.base_url}/spark"
                await m.board.refresh_us_top_if_stale(wait=True, force=True)
                assert len(m.board._us_all_snapshot) >= 20
                for row in m.board._us_all_snapshot:
                    assert row["cap"] is None
                    assert row["volume"] is None
                    assert row["turnover"] is None
                ov_spark = await m.board.overview({"market": "us"}, None)
                assert ov_spark["breadth"]["turnover"] is None
                assert len(ov_spark["mapGroups"]) >= 3
                spark_codes = {s["code"] for g in ov_spark["mapGroups"] for s in g["stocks"]}
                assert len(spark_codes) >= 20

                # Case 2: Only AAPL has cap while 199 other S&P 500 stocks have cap=None & turnover=None
                m.board._us_breadth_pcts = []
                m.board._us_breadth_turnover = None
                mixed_rows = []
                for idx, tk in enumerate(sample_tickers):
                    is_aapl = tk == "AAPL"
                    mixed_rows.append({
                        "code": tk,
                        "symbol": tk,
                        "name": tk,
                        "last": 150.0,
                        "pct": 1.0 if idx % 2 == 0 else -0.8,
                        "cap": 3.5e12 if is_aapl else None,
                        "marketCap": 3.5e12 if is_aapl else None,
                        "volume": 5e7 if is_aapl else None,
                        "turnover": 7.5e9 if is_aapl else None,
                        "industry": "Other",
                    })
                m.board._us_all_snapshot = mixed_rows
                m.board._us_top_snapshot = mixed_rows
                ov_single = await m.board.overview({"market": "us"}, None)
                all_stocks = [s for g in ov_single["mapGroups"] for s in g["stocks"]]
                assert len(all_stocks) >= 150
                assert len(ov_single["mapGroups"]) >= 8
                total_w = sum(s["cap"] for s in all_stocks)
                aapl_s = next(s for s in all_stocks if s["code"] == "AAPL")
                assert aapl_s["cap"] / total_w < 0.05, "AAPL must not dominate when <50% have cap"

                # Case 3: >=50% have real cap -> missing-cap stocks get median positive cap, not dropped
                partial_cap = [
                    {"code": "AAPL", "symbol": "AAPL", "name": "Apple", "last": 230.0, "pct": 1.2, "cap": 3.5e12, "turnover": None},
                    {"code": "MSFT", "symbol": "MSFT", "name": "Microsoft", "last": 420.0, "pct": 0.8, "cap": 3.0e12, "turnover": None},
                    {"code": "JPM", "symbol": "JPM", "name": "JPMorgan", "last": 240.0, "pct": -0.5, "cap": 6.8e11, "turnover": None},
                    {"code": "XOM", "symbol": "XOM", "name": "Exxon", "last": 115.0, "pct": 0.4, "cap": None, "turnover": None},
                ]
                m.board._us_all_snapshot = partial_cap
                m.board._us_top_snapshot = partial_cap
                ov_partial = await m.board.overview({"market": "us"}, None)
                partial_map = {s["code"]: s["cap"] for g in ov_partial["mapGroups"] for s in g["stocks"]}
                assert set(partial_map.keys()) == {"AAPL", "MSFT", "JPM", "XOM"}
                assert partial_map["XOM"] == 3.0e12
                assert ov_partial["breadth"]["turnover"] is None
            finally:
                await m.close()

    asyncio.run(run())


def test_singleflight_cache_dedup_ttl_stale_eviction_and_waiter_parity(tmp_path: Path):
    import time

    from modules.market.backend.board_common import _BoundedDict
    from modules.market.backend.board_services.cache import SingleflightCache

    bd = _BoundedDict(max_size=3)
    bd["a"], bd["b"], bd["c"] = 1, 2, 3
    bd["a"] = 10  # touches "a" so "b" is oldest
    bd["d"] = 4
    assert list(bd.keys()) == ["c", "a", "d"]

    async def run():
        cache = SingleflightCache(max_size=2)
        calls, gate = 0, asyncio.Event()

        async def _load():
            nonlocal calls
            calls += 1
            await gate.wait()
            return {"v": calls}

        t1 = asyncio.create_task(cache.get_or_fetch("k1", 30.0, _load))
        t2 = asyncio.create_task(cache.get_or_fetch("k1", 30.0, _load))
        await asyncio.sleep(0.02)
        gate.set()
        assert await asyncio.gather(t1, t2) == [{"v": 1}, {"v": 1}] and calls == 1
        assert await cache.get_or_fetch("k1", 30.0, _load) == {"v": 1} and calls == 1

        # TTL expired + error -> stale returned when stale_on_error=True, refreshed_at unchanged
        cache.refreshed_at["k1"] = time.monotonic() - 100.0
        old_ts = cache.refreshed_at["k1"]

        async def _boom():
            raise MarketError("source_unavailable", "down")

        assert await cache.get_or_fetch("k1", 30.0, _boom, stale_on_error=True) == {"v": 1}
        assert cache.refreshed_at["k1"] == old_ts and "k1" in cache.errors

        # Leader/waiter parity on warm stale_on_error=False and cold stale_on_error=True
        gate2 = asyncio.Event()

        async def _fail_after():
            await gate2.wait()
            raise MarketError("source_unavailable", "cold_boom")

        for key, stale_ok, force in (("k1", False, True), ("cold", True, False)):
            gate2.clear()
            a = asyncio.create_task(cache.get_or_fetch(key, 10.0, _fail_after, force=force, stale_on_error=stale_ok))
            b = asyncio.create_task(cache.get_or_fetch(key, 10.0, _fail_after, force=force, stale_on_error=stale_ok))
            await asyncio.sleep(0.02)
            gate2.set()
            r1, r2 = await asyncio.gather(a, b, return_exceptions=True)
            assert isinstance(r1, MarketError) and isinstance(r2, MarketError)

        # Waiter timeout during retry must not leak prior run's error
        gate3 = asyncio.Event()

        async def _slow_ok():
            await gate3.wait()
            return {"ok": True}

        w_leader = asyncio.create_task(cache.get_or_fetch("cold", 10.0, _slow_ok, force=True, stale_on_error=False))
        await asyncio.sleep(0.01)
        assert await cache.get_or_fetch("cold", 10.0, _slow_ok, force=True, timeout=0.02, stale_on_error=False) is None
        gate3.set()
        assert await w_leader == {"ok": True}

        # Bounded LRU eviction (max_size=2)
        await cache.get_or_fetch("k2", 30.0, lambda: asyncio.sleep(0, result="two"))
        await cache.get_or_fetch("k3", 30.0, lambda: asyncio.sleep(0, result="three"))
        assert list(cache.values.keys()) == ["k2", "k3"]

        # BoardService property rebind stays synchronized with SingleflightCache
        m = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            m.board._errors = {"x": (1.0, "err")}
            assert m.board._cache.errors == {"x": (1.0, "err")}
            m.board._refreshed_at = {"k": 42.0}
            assert m.board._cache.refreshed_at == {"k": 42.0}
        finally:
            await m.close()

    asyncio.run(run())


def test_instrument_detail_synthetic_rec_and_explicit_last_basis(tmp_path: Path):
    from modules.market.backend.common import NS
    from modules.market.backend.store import SeriesKey

    async def run():
        m = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            assert await m.board.instrument_detail({}) == {"found": False, "instrument": None}
            for sym, exp_venue, exp_mkt, exp_kind, exp_ccy, exp_crypto in (
                ("NVDA", "US", "US", "equity", "USD", False),
                ("^GSPC", "US", "US", "index", "USD", False),
                ("600519.SH", "CN", "CN", "equity", "CNY", False),
                ("899050.BJ", "CN", "CN", "equity", "CNY", False),
                ("00700.HK", "HK", "HK", "equity", "HKD", False),
                ("EURUSD=X", "FX", "FX", "fx", "USD", False),
                ("DX-Y.NYB", "FX", "FX", "index", "USD", False),
                ("binance:BTC/USDT", "binance", "CR", "spot", "USD", True),
                ("binance:BTC/USDT:USDT", "binance", "CR", "perp", "USD", True),
            ):
                res = await m.board.instrument_detail({"symbol": sym})
                inst = res["instrument"]
                assert res["found"] is True and inst["instrumentId"] is None
                assert (inst["venue"], inst["market"], inst["kind"], inst["ccy"], inst["crypto"]) == (
                    exp_venue, exp_mkt, exp_kind, exp_ccy, exp_crypto
                ), sym

            # Explicit price_basis="last" isolation: mark basis must never leak into instrument_detail
            iid = m.identity.upsert_contracts("binance", [{
                "venueId": "binance", "symbol": "BTC/USDT:USDT", "displaySymbol": "BTC/USDT:USDT",
                "name": "BTC/USDT Perp", "base": "BTC", "quote": "USDT", "settle": "USDT",
                "marketType": "swap", "linear": True, "calendarId": "24_7", "assetClass": "crypto",
                "currency": "USDT", "active": True,
            }])[0]
            days = np.asarray([np.datetime64("2026-01-05", "D"), np.datetime64("2026-01-06", "D")], dtype="datetime64[D]")
            t_open = days.astype("datetime64[ns]").astype(np.int64)
            t_close = t_open + 86400 * NS
            for basis, closes in (("last", [94000.0, 95000.0]), ("mark", [99000.0, 99999.0])):
                arr = np.asarray(closes, dtype=np.float64)
                m.store.write(
                    SeriesKey(iid, "ohlcv", basis, "continuous", "1d"),
                    {"time": t_open, "close_time": t_close, "open": arr, "high": arr, "low": arr, "close": arr, "volume": np.full(2, 1e6)},
                    source="test", fetched=[(int(t_open[0]), int(t_close[-1]))],
                )
            det = await m.board.instrument_detail({"instrumentId": iid})
            assert det["found"] is True and det["instrument"]["last"] == pytest.approx(95000.0)
            assert [c["c"] for c in det["daily"]] == [94000.0, 95000.0]
        finally:
            await m.close()

    asyncio.run(run())
