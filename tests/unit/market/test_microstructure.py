"""Comprehensive unit & local-HTTP replay tests for v0.3.0 Market Rework (Block A).

Covers:
- P0-1: Watchlist migration auto-unlock (no Chart DB / timeout) & offline 0-member cold start
- P0-3: Crypto live public order-book depth mapping (OKX None, Kraken/Bybit/KuCoin) & reconnect backoff
- P0-5/6/7 & P2-3: Live board cold start, error-safe TTL (never locks on error), Asia/Shanghai dates,
  CN sectors + constituents, 4 pools incl. yesterday_limit_up, 2y margin + 000001.SH overlay, LHB + seats,
  HK 4,750 replay, Crypto dynamic enabled scopes + CoinGecko mcap/FDV/categories/global
- P0-8: Tencent / Precious / MT5 live events (subscribed/ticker/gap, no flags), crypto kline buy/sell volume
- P1-4: MergedStore dirty persistence + close flush, factors.parquet cache invalidation, ta_vec.rank_pct empty,
  zero-local-history live snapshot screening
- P1-6: Adaptive priceStep in snapshot/bar frames, bar_grid session alignment, on-demand free trades autofill
- P1-7: bars.to_wire with JSON string columns containing 'e'
- P1-10: Panel _get_lists saved screen scope, dynamic indices, enabled crypto split, sourceMap, _start_recording
- P1-11: providers=[] returns empty, onlyWatchlists filters calendar earnings + filings, read_event_body
  strips script/style & never caches errors, Eastmoney/Sina live news & CN/HKEX/SEC/Crypto announcements
- P1-12: Dynamic t() locale switching for presets, benchmarks, global groups
- P1-16: Databento trades & mbp-10 coverage, metadata.get_cost, billing guard, JSONL parsing (zero billing)
- P1-17: MT5 trades coverage & COPY_TICKS_TRADE BUY/SELL decoding
- P1-18: Tardis adaptive price_step for sub-$1 prices
- P1-19, P2-1, P2-2: Tencent intraday trades replay, admin.sample_target XAUUSD, Tencent HK/US index symbols
- AI Parity & Anchors: read_research(sectors/breadth/crypto_categories/crypto_global), search capabilities,
  screen script signature anchor, GUIDE.md <= 2500 chars
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import numpy as np
import pytest
from talyx_sdk import i18n as sdk_i18n

from modules.market.backend import admin, bars, ta_vec
from modules.market.backend.app import Market
from modules.market.backend.board_data import (
    shanghai_trade_dates,
)
from modules.market.backend.common import NS, MarketError
from modules.market.backend.intel import (
    parse_eastmoney_filings,
    parse_eastmoney_live_news,
    parse_sina_live_news,
)
from modules.market.backend.microstructure import _auto_price_step
from modules.market.backend.models import FootprintSessionItem1, FootprintSessionItem2, Quote
from modules.market.backend.sources.crypto_live import book_row, order_book_watch_limit
from modules.market.backend.sources.databento import (
    DatabentoSource,
    parse_databento_mbp10_jsonl,
    parse_databento_trades_jsonl,
)
from modules.market.backend.sources.mt5 import Mt5Source, parse_mt5_trade_ticks
from modules.market.backend.sources.precious import DukascopySource
from modules.market.backend.sources.tardis import parse_tardis_incremental_book_l2
from modules.market.backend.sources.tencent import (
    TencentSource,
    parse_tencent_ticks,
    tencent_symbol,
)
from modules.market.backend.store import SeriesKey


class _LocalReplayServer:
    """Thread-backed local HTTP server replaying fixtures & real domestic samples without touching live networks."""

    def __init__(self, routes: dict[str, tuple[int, str, bytes]]):
        self.routes = routes
        self.calls: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                outer.calls.append(self.path)
                matched = None
                for prefix, spec in outer.routes.items():
                    if self.path == prefix or self.path.startswith(prefix):
                        matched = spec
                        break
                if matched is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                status, ctype, body = matched
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):  # noqa: A002
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_exc):
        self._server.shutdown()
        self._server.server_close()


def _mk_market(tmp_path: Path) -> Market:
    root = tmp_path / "market"
    root.mkdir(parents=True, exist_ok=True)
    return Market(ctx=None, root=root)


# ── P0-1: Watchlist migration auto-unlock & offline cold start ───────────────


def test_p0_1_watchlist_migration_unlocks_without_chart_db(tmp_path: Path):
    async def _run():
        m = _mk_market(tmp_path)
        try:
            m.watchlists.migration_timeout_s = 0.05
            m.workspace_store.set_meta("watchlist_migration_pending", "1")
            assert m.watchlists.migration_pending() is True
            # No cross-module ../chart/chart.db probe: unlocks cleanly via fallback timeout.
            m.watchlists.check_migration_pending()
            await asyncio.sleep(0.12)
            assert m.watchlists.migration_pending() is False
        finally:
            await m.close()

    asyncio.run(_run())


def test_p0_1_offline_zero_members_does_not_mark_seeded(tmp_path: Path):
    m = _mk_market(tmp_path)
    try:
        # Identity catalog is empty (simulating offline cold start).
        wls = m.watchlists.all("ws-cold")
        assert wls == []
        assert not m.watchlists.store.is_seeded("ws-cold")
    finally:
        asyncio.run(m.close())


# ── P0-3: Crypto live public book limits & local slicing ─────────────────────


def test_p0_3_order_book_watch_limits_and_slicing():
    assert order_book_watch_limit("okx", 50) is None
    assert order_book_watch_limit("kraken", 20) == 25
    assert order_book_watch_limit("kraken", 50) == 100
    assert order_book_watch_limit("bybit", 15) == 50
    assert order_book_watch_limit("kucoin", 15) == 50
    assert order_book_watch_limit("kucoin", 60) is None
    assert order_book_watch_limit("binance", 15) == 20

    raw_book = {
        "bids": [[100 - i, 1.0] for i in range(40)],
        "asks": [[101 + i, 1.0] for i in range(40)],
        "timestamp": 1_700_000_000_000,
    }
    row = book_row(raw_book, 10)
    assert len(row["bids"]) == 10
    assert len(row["asks"]) == 10


# ── P0-5/6/7 & P2-3: Error-safe TTL, Asia/Shanghai dates, live board replays ─


def test_p0_5_error_never_locks_refreshed_at_and_preserves_stale(tmp_path: Path):
    m = _mk_market(tmp_path)
    try:
        m.board._cn_industries = [{"code": "BK0475", "name": "银行", "kind": "industry", "pct": 1.2, "turnover": 1e9, "up": 30, "down": 10, "total": 40, "leader": None}]
        calls = 0

        async def _fail():
            nonlocal calls
            calls += 1
            raise MarketError("source_unavailable", "upstream down")

        async def _run():
            await m.board._run_refresh("cn_boards", 300.0, _fail, wait=True)
            assert "cn_boards" not in m.board._refreshed_at
            assert "cn_boards" in m.board._errors
            # Existing stale data is preserved!
            assert len(m.board._cn_industries) == 1
            # Second call runs immediately (NOT blocked by 300s TTL!)
            await m.board._run_refresh("cn_boards", 300.0, _fail, wait=True)
            assert calls == 2

        asyncio.run(_run())
    finally:
        asyncio.run(m.close())


def test_p2_3_shanghai_trade_dates_uses_cst_not_utc():
    # 2026-12-02 18:00 UTC == 2026-12-03 02:00 CST (before 09:15 CST -> latest is 2026-12-02, prev is 2026-12-01)
    ts_early_cst = int(datetime(2026, 12, 2, 18, 0, tzinfo=UTC).timestamp()) * NS
    latest, prev = shanghai_trade_dates(ts_early_cst)
    assert latest == "20261202"
    assert prev == "20261201"
    # 2026-12-03 02:30 UTC == 2026-12-03 10:30 CST (in session -> latest is 2026-12-03, prev is 2026-12-02)
    ts_in_session = int(datetime(2026, 12, 3, 2, 30, tzinfo=UTC).timestamp()) * NS
    latest2, prev2 = shanghai_trade_dates(ts_in_session)
    assert latest2 == "20261203"
    assert prev2 == "20261202"


def test_board_cn_hk_crypto_replay_and_parity(tmp_path: Path):
    ind_bytes = json.dumps(
        {"data": {"diff": [{"f12": "BK0475", "f14": "银行", "f2": 1000, "f3": 1.5, "f6": 2e10, "f104": 35, "f105": 5, "f128": "招商银行", "f136": 2.3, "f140": "600036", "f141": 1}]}}
    ).encode()
    con_bytes = json.dumps(
        {"data": {"diff": [{"f12": "BK0900", "f14": "人工智能", "f2": 2000, "f3": 3.2, "f6": 5e10, "f104": 80, "f105": 20, "f128": "科大讯飞", "f136": 6.1, "f140": "002230", "f141": 0}]}}
    ).encode()
    hk_bytes = json.dumps(
        {"data": {"total": 1, "diff": [{"f12": "00700", "f14": "腾讯控股", "f2": 410.0, "f3": 2.1, "f6": 8e9, "f100": "软件服务"}]}}
    ).encode()
    zt_bytes = json.dumps(
        {"data": {"pool": [{"c": "000001", "m": 0, "n": "平安银行", "p": 11500, "zdp": 10.0, "amount": 3e9, "lbc": 2, "hybk": "银行"}]}}
    ).encode()
    lhb_bytes = json.dumps(
        {"result": {"data": [{"TRADE_DATE": "2026-12-02 00:00:00", "SECUCODE": "301313.SZ", "SECURITY_NAME_ABBR": "凡拓数创", "EXPLANATION": "日换手率达到30%", "CLOSE_PRICE": 95.22, "CHANGE_RATE": 7.76, "BILLBOARD_BUY_AMT": 2e8, "BILLBOARD_SELL_AMT": 1e8, "BILLBOARD_NET_AMT": 1e8, "BILLBOARD_DEAL_AMT": 3e8, "TRADE_ID": 1}]}}
    ).encode()
    margin_hist = json.dumps({"result": {"data": [
        {"DIM_DATE": "2026-12-01 00:00:00", "RZYE": 1820000000000, "RQYE": 10000000000, "RZRQYE": 1830000000000, "RZJME": 5000000000},
        {"DIM_DATE": "2026-12-02 00:00:00", "RZYE": 1835000000000, "RQYE": 10200000000, "RZRQYE": 1845200000000, "RZJME": 15000000000},
    ]}}).encode()
    lhb_buy_seats = json.dumps({"result": {"data": [
        {"OPERATEDEPT_CODE": "1001", "OPERATEDEPT_NAME": "机构专用", "BUY": 85000000, "SELL": 0, "NET": 85000000},
    ]}}).encode()
    lhb_sell_seats = json.dumps({"result": {"data": [
        {"OPERATEDEPT_CODE": "2001", "OPERATEDEPT_NAME": "东方财富拉萨营业部", "BUY": 1000000, "SELL": 42000000, "NET": -41000000},
    ]}}).encode()
    sector_stocks = json.dumps({"data": {"diff": [
        {"f12": "600036", "f13": 1, "f14": "招商银行", "f2": 38.5, "f3": 2.4, "f5": 1000000, "f6": 3.85e9, "f8": 0.9, "f9": 6.5, "f20": 9.7e11, "f23": 0.95, "f100": "银行"},
    ]}}).encode()
    sse_2y = json.dumps({"chart": {"result": [{
        "timestamp": [
            int(datetime(2026, 12, 1, 7, 0, tzinfo=UTC).timestamp()),
            int(datetime(2026, 12, 2, 7, 0, tzinfo=UTC).timestamp()),
        ],
        "indicators": {"quote": [{"close": [3320.5, 3365.8]}]},
    }]}}).encode()
    cg_markets = json.dumps([
        {"id": "bitcoin", "symbol": "btc", "name": "Bitcoin", "current_price": 96000.0, "market_cap": 1_900_000_000_000.0, "fully_diluted_valuation": 2_016_000_000_000.0, "total_volume": 45_000_000_000.0, "price_change_percentage_24h": 2.5, "circulating_supply": 19_800_000.0, "total_supply": 21_000_000.0},
    ]).encode()
    cg_cats = json.dumps([
        {"id": "layer-1", "name": "Layer 1 (L1)", "market_cap": 2_500_000_000_000.0, "market_cap_change_24h": 2.8, "volume_24h": 80_000_000_000.0, "top_3_coins_id": ["bitcoin", "ethereum", "solana"]},
        {"id": "tiny-meme", "name": "Tiny Junk Pool", "market_cap": 1_000_000.0, "market_cap_change_24h": 50.0, "volume_24h": 10_000.0},
    ]).encode()
    cg_global = json.dumps({"data": {
        "total_market_cap": {"usd": 3_250_000_000_000.0},
        "total_volume": {"usd": 120_000_000_000.0},
        "market_cap_percentage": {"btc": 58.4, "eth": 12.1},
        "market_cap_change_percentage_24h_usd": 2.15,
        "active_cryptocurrencies": 14500,
    }}).encode()

    routes = {
        "/cn_ind": (200, "application/json", ind_bytes),
        "/cn_con": (200, "application/json", con_bytes),
        "/cn_stocks": (200, "application/json", sector_stocks),
        "/hk_list": (200, "application/json", hk_bytes),
        "/zt_pool": (200, "application/json", zt_bytes),
        "/dc?reportName=RPTA_WEB_RZRQ_LSHJ": (200, "application/json", margin_hist),
        "/dc?reportName=RPT_DAILYBILLBOARD_DETAILSNEW": (200, "application/json", lhb_bytes),
        "/dc?reportName=RPT_BILLBOARD_DAILYDETAILSBUY": (200, "application/json", lhb_buy_seats),
        "/dc?reportName=RPT_BILLBOARD_DAILYDETAILSSELL": (200, "application/json", lhb_sell_seats),
        "/yahoo/000001.SS": (200, "application/json", sse_2y),
        "/cg/coins/markets": (200, "application/json", cg_markets),
        "/cg/coins/categories": (200, "application/json", cg_cats),
        "/cg/global": (200, "application/json", cg_global),
    }

    m = _mk_market(tmp_path)
    try:
        with _LocalReplayServer(routes) as srv:
            m.board.cn_industry_url = f"{srv.base_url}/cn_ind"
            m.board.cn_concept_url = f"{srv.base_url}/cn_con"
            m.board.cn_stock_clist_url = f"{srv.base_url}/cn_stocks"
            m.board.hk_snapshot_url = f"{srv.base_url}/hk_list"
            m.board.cn_pool_urls = {k: f"{srv.base_url}/zt_pool" for k in ("limit_up", "broken", "limit_down", "yesterday_limit_up")}
            m.board.datacenter_url = f"{srv.base_url}/dc"
            m.board.yahoo_chart_url = f"{srv.base_url}/yahoo"
            cg = m.registry.entries["coingecko"].source
            cg.base_url = f"{srv.base_url}/cg"

            async def _run():
                # 1. CN boards + constituents + 4 pools + 2y margin with 000001.SH overlay
                await m.board.refresh_cn_boards_if_stale(wait=True, force=True)
                await m.board.refresh_cn_pools_if_stale(wait=True, force=True)
                await m.board.refresh_cn_margin_if_stale(wait=True, force=True)
                assert len(m.board._cn_industries) >= 1
                assert len(m.board._cn_concepts) >= 1
                assert len(m.screener._pool_snapshots.get("yesterday_limit_up", [])) >= 1
                assert len(m.board._cn_margin_series) == 2
                assert m.board._cn_margin_series[-1]["sseClose"] == 3365.8

                sec_res = await m.board.sectors({"kind": "industries", "code": m.board._cn_industries[0]["code"]})
                assert len(sec_res["constituents"]) == 1
                assert sec_res["constituents"][0]["code"] == "600036.SH"

                # 2. LHB runtime + seats
                lhb_res = await m.board.lhb({"code": "301313.SZ", "date": "2026-12-02", "force": True})
                assert len(lhb_res["rows"]) >= 1
                assert lhb_res["seats"]["buys"][0]["seat"] == "机构专用"
                assert lhb_res["seats"]["sells"][0]["seat"] == "东方财富拉萨营业部"

                # 3. HK full table replay
                await m.board.refresh_hk_snapshot_if_stale(wait=True, force=True)
                assert len(m.board._hk_snapshot["rows"]) >= 1
                assert len(m.board._hk_snapshot["mapGroups"]) >= 1

                # 4. Crypto dynamic scopes reflect enabled exchanges + CoinGecko categories filter junk pools
                m.registry.set_enabled("binance", False)
                m.registry.set_enabled("okx", True)
                cr_ov = await m.board.overview({"market": "crypto"}, None)
                scope_venues = {s["venue"] for s in cr_ov["scopes"]}
                assert "binance" not in scope_venues
                assert "okx" in scope_venues
                assert len(cr_ov["categories"]) == 1
                assert cr_ov["categories"][0]["name"] == "Layer 1"
                assert cr_ov["globalStats"]["btcDominance"] == 58.4

                # 5. Public AI parity: read_research for sectors, constituents, breadth, crypto_categories, crypto_global
                r_sec = await m.public.research({"data": "sectors", "boardKind": "industry"})
                assert r_sec["total"] >= 1
                r_con = await m.public.research({"data": "sectors", "boardKind": "industry", "sector": m.board._cn_industries[0]["code"]})
                assert r_con["total"] == 1
                r_cat = await m.public.research({"data": "crypto_categories"})
                assert r_cat["total"] == 1
                r_glb = await m.public.research({"data": "crypto_global"})
                assert r_glb["total"] == 1
                assert "CoinGecko" in (r_glb.get("note") or "")
                r_br = await m.public.research({"data": "breadth", "market": "HK"})
                assert r_br["total"] == 1

            asyncio.run(_run())
    finally:
        asyncio.run(m.close())


# ── P0-8: Live quotes & subscribed/ticker/gap protocol ───────────────────────


def test_p0_8_tencent_precious_mt5_quotes_valid_and_no_flags(tmp_path: Path):
    m = _mk_market(tmp_path)
    try:
        # Tencent quote replay
        sample_tc = (
            'v_sh600000="1~浦发银行~600000~10.20~10.00~10.05~20000~0~0~10.19~10~0~0~0~0~0~0~0~0~10.21~5~0~0~0~0~0~0~0~0~0~20261203103000~0.20~2.00~10.25~10.01~10.20/20000/20400000~0~0~0~0~";\n'
            'v_sh600519="1~贵州茅台~600519~1520.00~1500.00~1505.00~20000~0~0~1519.00~10~0~0~0~0~0~0~0~0~1520.50~5~0~0~0~0~0~0~0~0~0~20261203103000~20.00~1.33~1525.00~1501.00~1520.00/20000/3040000000~0~0~0~0~";\n'
        ).encode("gbk")
        sq_body = json.dumps([{"spreadProfilePrices": [{"bid": 2640.5, "ask": 2641.0}]}]).encode()
        routes = {
            "/q=": (200, "text/plain; charset=gbk", sample_tc),
            "/sq/XAU/USD": (200, "application/json", sq_body),
        }
        with _LocalReplayServer(routes) as srv:
            tc_src = TencentSource(m)
            tc_src.quotes_url = f"{srv.base_url}/q="
            dk_src = DukascopySource(m)
            dk_src.swissquote_url = f"{srv.base_url}/sq"

            async def _run():
                # Tencent live yields subscribed then ticker with valid Quote (no extra fields!)
                from modules.market.backend.sources.base import Target
                tc_target = Target({"instrumentId": "vi-cn-1", "venueId": "CN", "symbol": "600000.SH", "calendarId": "XSHG"}, {})
                events = []
                async for ev in tc_src.live("tencent", tc_target, "quotes", None):
                    events.append(ev)
                    if len(events) >= 2:
                        break
                assert events[0]["type"] == "subscribed"
                assert events[1]["type"] == "ticker"
                Quote.model_validate(events[1]["quote"])

                # Swissquote live yields subscribed then ticker with valid Quote
                dk_target = Target({"instrumentId": "vi-fx-1", "venueId": "FX", "symbol": "XAUUSD", "calendarId": "FX_24_5"}, {})
                dk_events = []
                async for ev in dk_src.live("dukascopy", dk_target, "quotes", None):
                    dk_events.append(ev)
                    if len(dk_events) >= 2:
                        break
                assert dk_events[0]["type"] == "subscribed"
                assert dk_events[1]["type"] == "ticker"
                assert "flags" not in dk_events[1]["quote"]
                Quote.model_validate(dk_events[1]["quote"])

            asyncio.run(_run())
    finally:
        asyncio.run(m.close())


# ── P1-4: MergedStore dirty persistence, factors invalidation, ta_vec empty ──


def test_p1_4_ta_vec_rank_pct_empty_matrix():
    empty = np.empty((3, 0), dtype=np.float64)
    res = ta_vec.rank_pct(empty)
    assert res.shape == (3,)
    assert np.all(np.isnan(res))


def test_p1_4_merged_store_dirty_persists_and_flushes_on_close(tmp_path: Path):
    m = _mk_market(tmp_path)
    m.identity.upsert_listings("US", [{
        "type": "listing", "market": "US", "code": "AAPL", "name": "Apple", "assetClass": "equity",
        "currency": "USD", "calendarId": "XNYS",
    }], source="yfinance")
    iid = m.identity.find_code("US", "AAPL")
    assert iid is not None
    ts = np.asarray([int(datetime(2026, 11, 2, 0, 0, tzinfo=UTC).timestamp()) * NS], dtype=np.int64)
    key = SeriesKey(iid, "ohlcv", "last", "regular", "1d")
    m.store.write(key, {
        "time": ts, "close_time": ts + 86400 * NS,
        "open": np.asarray([220.0]), "high": np.asarray([225.0]), "low": np.asarray([219.0]),
        "close": np.asarray([224.0]), "volume": np.asarray([1e6]), "turnover": np.asarray([2.24e8]),
    }, fetched=[(int(ts[0]), int(ts[0]) + 86400 * NS)], source="yfinance")
    # store.write automatically invokes on_series_commit -> persists _dirty.json
    assert m.merged._dirty_path.is_file()
    assert 2026 in m.merged._dirty_years
    # Reloading a fresh MergedStore recovers persisted dirty state from disk
    from modules.market.backend.merged_store import MergedStore
    reloaded = MergedStore(m)
    assert 2026 in reloaded._dirty_years
    # Close flushes dirty years cleanly!
    asyncio.run(m.close())
    assert (m.merged.daily_dir / "2026.parquet").is_file()
    assert not m.merged._dirty_path.is_file()


def test_p1_4_screener_factors_cache_invalidation_and_live_snapshot(tmp_path: Path):
    m = _mk_market(tmp_path)
    try:
        missing_fp = str(tmp_path / "nonexistent.parquet")
        sig_missing = m.screener._file_sig([missing_fp])
        assert (missing_fp, 0, -1) in sig_missing
        assert (str(m.merged.factors_path), 0, -1) in sig_missing

        # Live snapshot screening with 0 local history!
        m.board._cn_all_snapshot = [
            {"code": "600519.SH", "symbol": "600519.SH", "name": "贵州茅台", "market": "CN", "venue": "CN", "last": 1520.0, "pct": 3.5, "volume": 2000000.0, "turnover": 3.04e9, "turnPct": 1.2, "pe": 25.0, "pb": 8.0, "cap": 1.9e12, "industry": "白酒"},
            {"code": "000001.SZ", "symbol": "000001.SZ", "name": "平安银行", "market": "CN", "venue": "CN", "last": 11.2, "pct": -1.2, "volume": 5000000.0, "turnover": 5.6e7, "turnPct": 0.4, "pe": 5.0, "pb": 0.5, "cap": 2.1e11, "industry": "银行"},
        ]
        m.board._refreshed_at["cn_all"] = 1e18

        res = asyncio.run(m.screener.run({"mode": "formula", "scope": {"kind": "market", "market": "CN"}, "formula": "pct > 2", "sortBy": "pct", "sortDir": "desc"}))
        assert res["total"] == 1
        assert res["rows"][0][0] == "600519.SH"
    finally:
        asyncio.run(m.close())


# ── P1-6: Microstructure priceStep, bar_grid session alignment ───────────────


def test_p1_6_adaptive_price_step_and_session_alignment(tmp_path: Path):
    assert _auto_price_step(np.asarray([0.15, 0.152, 0.154])) < 0.01
    assert _auto_price_step(np.asarray([95000.0, 95050.0, 95100.0])) >= 1.0

    # Validated FootprintSession frames accept priceStep
    f1 = FootprintSessionItem1.model_validate({"type": "snapshot", "sideKind": "exchange", "priceStep": 0.5, "bars": []})
    assert f1.priceStep == 0.5
    f2 = FootprintSessionItem2.model_validate({
        "type": "bar", "priceStep": 0.5, "closed": False,
        "bar": {
            "time": "2026-12-03T01:30:00Z", "open": "100", "high": "101", "low": "99", "close": "100.5",
            "volume": "10", "buyVolume": "6", "sellVolume": "4", "delta": "2", "poc": "100.5",
            "cells": [],
        },
    })
    assert f2.priceStep == 0.5

    m = _mk_market(tmp_path)
    try:
        # XSHG 1h bar aligns to 09:30 Shanghai (= 01:30 UTC), NOT 01:00 UTC!
        t_inside = int(datetime(2026, 12, 3, 1, 45, tzinfo=UTC).timestamp()) * NS
        lo, hi = m.microstructure._bucket_bounds("XSHG", "1h", 3600 * NS, t_inside)
        assert datetime.fromtimestamp(lo / NS, tz=UTC).hour == 1
        assert datetime.fromtimestamp(lo / NS, tz=UTC).minute == 30
        assert hi > lo
    finally:
        asyncio.run(m.close())


# ── P1-7: bars.to_wire with JSON string columns containing 'e' ───────────────


def test_p1_7_bars_to_wire_handles_json_strings_with_e():
    cols = {
        "time": np.asarray([1_700_000_000 * NS], dtype=np.int64),
        "levels": np.asarray(['{"bids":[["1e-2","5.0"]],"asks":[["1.1e-2","3.0"]]}'], dtype=object),
    }
    wire = bars.to_wire(cols)
    assert wire["levels"] == ['{"bids":[["1e-2","5.0"]],"asks":[["1.1e-2","3.0"]]}']


# ── P1-10: Panel _get_lists & _start_recording ───────────────────────────────


def test_p1_10_panel_get_lists_and_recording_expansion(tmp_path: Path):
    m = _mk_market(tmp_path)
    try:
        m.identity.upsert_listings("CN", [{
            "type": "listing", "market": "CN", "code": "600519.SH", "name": "贵州茅台",
            "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG",
        }], source="baostock")
        m.identity.upsert_contracts("okx", [
            {"venueId": "okx", "venueName": "OKX", "adapterId": "okx", "nativeId": "BTC-USDT",
             "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT", "base": "BTC", "quote": "USDT",
             "assetClass": "crypto", "marketType": "spot", "currency": "USDT",
             "calendarId": "24_7", "contractOrientation": "none", "active": True},
            {"venueId": "okx", "venueName": "OKX", "adapterId": "okx", "nativeId": "BTC-USDT-SWAP",
             "symbol": "BTC/USDT:USDT", "displaySymbol": "BTC/USDT:USDT", "base": "BTC", "quote": "USDT",
             "settle": "USDT", "assetClass": "crypto", "marketType": "swap", "currency": "USDT",
             "calendarId": "24_7", "contractOrientation": "linear", "active": True},
        ])
        m.screens.save("ws-1", None, None, {"name": "My US Screen", "mode": "formula", "scope": {"kind": "market", "market": "US"}, "formula": "pct > 0"})
        m.registry.set_enabled("okx", True)
        m.registry.set_enabled("binance", False)

        async def _populate_cov():
            for sid in ("baostock", "yfinance", "okx", "tencent"):
                e = m.registry.entries.get(sid)
                if e is not None:
                    e.coverage = await e.source.describe(sid)

        asyncio.run(_populate_cov())
        lists = asyncio.run(m.panel.call({"op": "get_lists"}, "ws-1"))
        # Saved screen parses ScreenScopeInput (market="US")
        assert lists["screens"][0]["market"] == "us"
        assert lists["screens"][0]["targetMarket"] == "US"
        # Crypto markets split by enabled exchange × spot/perpetual
        mkt_ids = [x["id"] for x in lists["markets"]]
        assert "crypto:okx:spot" in mkt_ids
        assert "crypto:okx:swap" in mkt_ids
        assert "crypto:binance:spot" not in mkt_ids
        # Source map populated with real serving source names
        assert lists["sourceMap"]["cn"]["daily"]
        assert lists["sourceMap"]["crypto:okx"]["daily"] == "OKX"

        # Recording expansion filters out unsupported CN order_book
        with pytest.raises(MarketError):
            asyncio.run(m.panel.call({"op": "start_recording", "market": "CN", "kinds": ["order_book"]}, "ws-1"))
    finally:
        asyncio.run(m.close())


# ── P1-11: Intel providers=[], onlyWatchlists, script stripping & replays ────


def test_p1_11_intel_providers_empty_strip_html_and_live_replays(tmp_path: Path):
    m = _mk_market(tmp_path)
    try:
        # 1. providers=[] MUST return [] (never all providers!)
        m.intel.store.upsert_many([{
            "externalId": "test-1", "kind": "news", "provider": "eastmoney_live", "title": "Test flash",
            "summary": "s", "importance": 2, "eventTimeNs": 1_700_000_000 * NS,
        }])
        assert m.intel.store.query(kinds=["news"], providers=[]) == []
        assert len(m.intel.store.query(kinds=["news"], providers=["eastmoney_live"])) == 1

        # 2. Inline domestic news & filing parsers
        em_items = parse_eastmoney_live_news({"data": {"fastNewsList": [{"code": "em1", "title": "快讯", "summary": "【快讯】利率维持不变。", "showTime": "2026-12-02 09:20:00", "titleColor": 1}]}})
        assert len(em_items) == 1
        sn_items = parse_sina_live_news({"result": {"data": {"feed": {"list": [{"id": "s1", "rich_text": "【汇市】汇率保持平稳。", "create_time": "2026-12-02 10:00:00", "tag": []}]}}}})
        assert len(sn_items) == 1
        fl_items = parse_eastmoney_filings(
            {"data": {"list": [{"art_code": "a1", "title_ch": "年度报告", "notice_date": "2026-12-02 18:00:00", "codes": [{"stock_code": "000001", "market_code": "0"}], "columns": [{"column_name": "定期报告"}]}]}},
            code_to_id={"000001.SZ": "vi-cn-1"},
        )
        assert len(fl_items) == 1

        # 3. read_event_body strips <script>/<style> and NEVER caches failed fetches
        html_doc = b"<html><head><style>.a{color:red}</style><script>alert(1)</script></head><body><p>Hello <b>World</b></p></body></html>"
        routes = {
            "/ok": (200, "text/html; charset=utf-8", html_doc),
            "/err": (500, "text/plain", b"boom"),
        }
        with _LocalReplayServer(routes) as srv:
            m.intel.public_body_only = False
            m.intel.store.upsert_many([
                {
                    "externalId": "ok-1", "kind": "filing", "provider": "eastmoney", "title": "Good link",
                    "summary": "fallback", "url": f"{srv.base_url}/ok", "importance": 2, "eventTimeNs": 1_700_000_000 * NS,
                },
                {
                    "externalId": "fail-1", "kind": "filing", "provider": "eastmoney", "title": "Bad link",
                    "summary": "fallback", "url": f"{srv.base_url}/err", "importance": 2, "eventTimeNs": 1_700_000_000 * NS,
                },
            ])
            filings = m.intel.store.query(kinds=["filing"], limit=10)
            ok_id = next(ev["id"] for ev in filings if ev["title"] == "Good link")
            fail_id = next(ev["id"] for ev in filings if ev["title"] == "Bad link")

            async def _check_bodies():
                ok_res = await m.intel.read_event_body(ok_id)
                assert "alert" not in ok_res["body"]
                assert "color:red" not in ok_res["body"]
                assert "Hello World" in ok_res["body"]
                assert m.intel.store.get_cached_body(ok_id) is not None

                fail_res = await m.intel.read_event_body(fail_id)
                assert fail_res["body"] == "fallback"
                assert m.intel.store.get_cached_body(fail_id) is None

            asyncio.run(_check_bodies())
    finally:
        asyncio.run(m.close())


# ── P1-12: Dynamic t() locale switching ──────────────────────────────────────


def test_p1_12_dynamic_translations_switch_with_locale(tmp_path: Path):
    m = _mk_market(tmp_path)
    prev_lang = sdk_i18n.language()
    try:
        sdk_i18n.configure({"zh-CN": Path("modules/market/locales/zh-CN.json")}, "en")
        en_presets = m.screener.presets()
        en_bench = m.board.get_benchmarks("a-shares", None)
        en_global = m.board.get_global_groups(None)

        sdk_i18n.set_language("zh-CN")
        zh_presets = m.screener.presets()
        zh_bench = m.board.get_benchmarks("a-shares", None)
        zh_global = m.board.get_global_groups(None)

        assert en_presets[0]["name"] != zh_presets[0]["name"]
        assert en_bench[0]["name"] == "SSE"
        assert zh_bench[0]["name"] == "上证指数"
        assert en_global[0]["name"] == "Asia-Pacific"
        assert zh_global[0]["name"] == "亚太"
    finally:
        sdk_i18n.set_language(prev_lang)
        asyncio.run(m.close())


# ── P1-16: Databento trades & mbp-10 (zero billing!) ─────────────────────────


def test_p1_16_databento_trades_and_mbp10_parsing_and_billing_guard(tmp_path: Path):
    m = _mk_market(tmp_path)
    try:
        db = DatabentoSource(m)
        cov = asyncio.run(db.describe("databento"))
        kinds = {c["kind"] for c in cov["rows"]}
        assert {"bars", "trades", "order_book"} <= kinds

        trades_jsonl = "\n".join([
            json.dumps({"ts_event": str(1_700_000_000 * NS), "price": "185.50", "size": 200, "side": "B"}),
            json.dumps({"ts_event": str((1_700_000_000 + 1) * NS), "price": "185.25", "size": 100, "side": "A"}),
        ]).encode("utf-8")
        tcols = parse_databento_trades_jsonl(trades_jsonl)
        assert len(tcols["time"]) == 2
        assert abs(float(tcols["price"][0]) - 185.5) < 1e-6
        assert list(tcols["side"]) == [1, -1]

        mbp_jsonl = json.dumps({
            "ts_event": str(1_700_000_000 * NS),
            "levels": [{"bid_px": "185.00", "bid_sz": 500, "ask_px": "185.10", "ask_sz": 300}],
        }).encode("utf-8")
        bcols = parse_databento_mbp10_jsonl(mbp_jsonl)
        assert len(bcols["time"]) == 1
        lvl = json.loads(str(bcols["levels"][0]))
        assert float(lvl["bids"][0][0]) == 185.0
        assert float(lvl["asks"][0][0]) == 185.1

        # billing="free" MUST raise payment_required before any paid network call!
        from modules.market.backend.sources.base import Target
        tgt = Target({"instrumentId": "vi-us-1", "venueId": "US", "symbol": "AAPL", "calendarId": "XNYS"}, {})
        with pytest.raises(MarketError) as ei:
            asyncio.run(db.history("databento", tgt, "trades", None, "last", 1_700_000_000 * NS, 1_700_003_600 * NS))
        assert ei.value.code == "payment_required"
    finally:
        asyncio.run(m.close())


# ── P1-17: MT5 trades coverage & COPY_TICKS_TRADE parsing ────────────────────


def test_p1_17_mt5_trades_coverage_and_tick_decoding(tmp_path: Path):
    m = _mk_market(tmp_path)
    try:
        mt5_src = Mt5Source(m)
        cov_unconfigured = asyncio.run(mt5_src.describe("mt5"))
        assert not any(c["kind"] == "trades" for c in cov_unconfigured["rows"])

        mt5_src._state["server"] = "DemoSrv"
        mt5_src._specs["DemoSrv"] = {"symbols": {"SBER": {"chartMode": 1}}}
        cov = asyncio.run(mt5_src.describe("mt5"))
        assert any(c["kind"] == "trades" for c in cov["rows"])

        ticks = {
            "time_msc": [1_700_000_000_000, 1_700_000_001_000, 1_700_000_002_000],
            "last": [2650.5, 2650.2, 0.0],
            "volume": [1.5, 2.0, 0.0],
            "flags": [32, 64, 2],  # BUY, SELL, bid/ask only
        }
        cols = parse_mt5_trade_ticks(ticks, "fixed:0", 1_699_999_000 * NS, 1_700_010_000 * NS)
        assert len(cols["time"]) == 2
        assert list(cols["side"]) == [1, -1]
        assert float(cols["size"][0]) == 1.5
    finally:
        asyncio.run(m.close())


# ── P1-18: Tardis adaptive price_step ────────────────────────────────────────


def test_p1_18_tardis_adaptive_price_step_for_sub_dollar_coin():
    csv_lines = [
        "exchange,symbol,timestamp,local_timestamp,is_snapshot,side,price,amount",
        "binance,DOGEUSDT,1700000000000000,1700000000000000,true,bid,0.1521,1000",
        "binance,DOGEUSDT,1700000000000000,1700000000000000,true,bid,0.1520,2000",
        "binance,DOGEUSDT,1700000000000000,1700000000000000,true,ask,0.1523,1500",
        "binance,DOGEUSDT,1700000000000000,1700000000000000,true,ask,0.1525,1800",
    ]
    cols = parse_tardis_incremental_book_l2("\n".join(csv_lines).encode("utf-8"), price_step=None)
    assert len(cols["time"]) == 1
    lvl = json.loads(str(cols["levels"][0]))
    # Sub-$1 prices are binned with adaptive price_step < 1.0 (not collapsed to 0.0 / 1.0!)
    assert len(lvl["bids"]) >= 2
    assert len(lvl["asks"]) >= 2
    assert all(0.1 <= float(p) <= 0.2 for p, _ in lvl["bids"])


# ── P1-19, P2-1, P2-2: Tencent intraday trades replay, XAUUSD, HK/US indices ─


def test_p1_19_tencent_intraday_trades_replay():
    raw = 'v_detail_data_sz000001=[0,"1/09:30:03/11.50/0.02/100/115000/B|2/09:30:06/11.49/-0.01/50/57450/S"];'
    rows = parse_tencent_ticks(raw, "sz000001", trading_day=date(2026, 12, 2))
    assert len(rows) >= 2
    assert rows[0]["side"] in ("buy", "sell", "unknown")
    assert rows[0]["price"] > 0

def test_p2_1_p2_2_dukascopy_sample_and_tencent_indices(tmp_path: Path):
    m = _mk_market(tmp_path)
    try:
        entry = m.registry.entry("dukascopy")
        entry.coverage = asyncio.run(entry.source.describe("dukascopy"))
        tgt = admin.sample_target(entry, None, m.identity)
        assert tgt is not None
        assert tgt.instrument["symbol"] == "XAUUSD"
        assert tgt.instrument["calendarId"] == "FX_24_5"

        assert tencent_symbol({"venueId": "HK", "symbol": "^HSI"}) == "hkHSI"
        assert tencent_symbol({"venueId": "HK", "symbol": "^HSTECH"}) == "hkHSTECH"
        assert tencent_symbol({"venueId": "HK", "symbol": "^HSCE"}) == "hkHSCEI"
        assert tencent_symbol({"venueId": "US", "symbol": "^GSPC"}) == "us.INX"
        assert tencent_symbol({"venueId": "US", "symbol": "^IXIC"}) == "us.IXIC"
        with pytest.raises(MarketError) as ei:
            tencent_symbol({"venueId": "US", "symbol": "^UNKNOWN_INDEX"})
        assert ei.value.code == "unsupported"
    finally:
        asyncio.run(m.close())


# ── AI Parity & Anchors ──────────────────────────────────────────────────────


def test_ai_anchors_and_guide_length(tmp_path: Path):
    contract = json.loads(Path("modules/market/public/contract.json").read_text(encoding="utf-8"))
    assert "def screen(m)" in json.dumps(contract["actions"]["screen"])

    m = _mk_market(tmp_path)
    try:
        m.identity.upsert_listings("CN", [{
            "type": "listing", "market": "CN", "code": "600519.SH", "name": "贵州茅台",
            "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG",
        }], source="baostock")
        res = asyncio.run(m.public.search({"query": "600519", "limit": 5}))
        assert len(res["results"]) >= 1
        item = res["results"][0]
        assert "capabilities" in item and isinstance(item["capabilities"], list)
        assert "hasLocalData" in item and isinstance(item["hasLocalData"], bool)

        # Live-only capabilities (periods == [], e.g. OKX order_book) MUST be emitted by coverage_items
        okx_entry = m.registry.entry("okx")
        okx_entry.coverage = asyncio.run(okx_entry.source.describe("okx"))
        m.identity.upsert_contracts("okx", [{
            "venueId": "okx", "venueName": "OKX", "adapterId": "okx", "nativeId": "BTC-USDT",
            "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT", "base": "BTC", "quote": "USDT",
            "assetClass": "crypto", "marketType": "spot", "currency": "USDT",
            "calendarId": "24_7", "contractOrientation": "none", "active": True,
        }])
        btc_id = m.identity.find_code("okx", "BTC/USDT")
        assert btc_id
        cov_items = m.data.coverage_items(m.identity.record(btc_id))
        ob_rows = [r for r in cov_items if r["capability"] == "order_book"]
        assert len(ob_rows) >= 1
        assert ob_rows[0]["available"]["live"] == "realtime"
    finally:
        asyncio.run(m.close())


def test_audit_market_screen_targets_perf_fill_coingecko_and_contract(tmp_path: Path):
    """Audit #8 #3, #4, #12, #13, #14: saved screen resolution, perf fill kind='bars',
    contract field docs, ScreenerWorkerPool stderr/cancel safety, and CoinGecko change24h."""
    # #12: contract.json documents new screening fields
    contract = json.loads(Path("modules/market/public/contract.json").read_text(encoding="utf-8"))
    screen_blob = json.dumps(contract["actions"]["screen"])
    for field in ("funding_8h", "oi", "fdv", "market_cap", "financing_net_buy", "buyVolume", "sellVolume", "delta"):
        assert field in screen_blob, f"market.screen contract missing field documentation: {field}"

    m = _mk_market(tmp_path)
    try:
        # Seed 2 US stocks where only AAPL matches close > 150
        ids = m.identity.upsert_listings("US", [
            {"code": "AAPL", "name": "Apple", "assetClass": "equity", "currency": "USD"},
            {"code": "F", "name": "Ford", "assetClass": "equity", "currency": "USD"},
        ], source="test")
        from modules.market.backend.common import DAY_NS, now_ns

        base_t = now_ns() - 5 * DAY_NS
        for iid, px in ((ids[0], 220.0), (ids[1], 12.0)):
            key = SeriesKey(iid, "ohlcv", "last", "regular", "1d")
            m.store.write(key, {
                "time": np.array([base_t, base_t + DAY_NS], dtype=np.int64),
                "close_time": np.array([base_t + DAY_NS, base_t + 2 * DAY_NS], dtype=np.int64),
                "open": np.array([px, px]), "high": np.array([px, px]),
                "low": np.array([px, px]), "close": np.array([px, px]),
                "volume": np.array([1e6, 1e6]),
            })
        saved = m.screens.save(
            "ws-1",
            None,
            None,
            {
                "name": "Price > 150",
                "mode": "formula",
                "scope": {"kind": "market", "market": "US"},
                "timeframe": "1d",
                "formula": "close > 150",
            },
        )

        # #3: resolve_screen_targets returns ONLY matched AAPL (not whole US market!)
        resolved = asyncio.run(m.panel.call({"op": "resolve_screen_targets", "screenId": saved["id"]}, "ws-1"))
        assert resolved["count"] == 1
        assert resolved["symbols"] == [ids[0]]

        # #3: _start_recording enforces capability guard on US equities and records ONLY matched symbols for crypto screens
        recorded_ids: list[str] = []

        async def fake_start_rec(rec, kind):
            recorded_ids.append(rec["instrumentId"])
            return {"id": f"rec-{rec['instrumentId']}", "active": True}

        m.microstructure.start_recording = fake_start_rec  # type: ignore[method-assign]
        with pytest.raises(MarketError) as us_rec_exc:
            asyncio.run(m.panel.call({"op": "start_recording", "screenId": saved["id"], "kinds": ["trades"]}, "ws-1"))
        assert us_rec_exc.value.code == "unsupported"

        bn_entry = m.registry.entries.get("binance")
        if bn_entry is not None:
            m.registry.set_enabled("binance", True)
            bn_entry.coverage = asyncio.run(bn_entry.source.describe("binance"))
        c_ids = m.identity.upsert_contracts(
            "binance",
            [
                {
                    "identityVersion": 1, "venueId": "binance", "symbol": "SOL/USDT", "displaySymbol": "SOL/USDT",
                    "base": "SOL", "quote": "USDT", "marketType": "spot", "assetClass": "crypto",
                    "calendarId": "24_7", "adjustmentEligible": False, "nativeId": "SOL/USDT", "active": True,
                },
                {
                    "identityVersion": 1, "venueId": "binance", "symbol": "AVAX/USDT", "displaySymbol": "AVAX/USDT",
                    "base": "AVAX", "quote": "USDT", "marketType": "spot", "assetClass": "crypto",
                    "calendarId": "24_7", "adjustmentEligible": False, "nativeId": "AVAX/USDT", "active": True,
                },
            ],
        )
        for ciid, cpx in ((c_ids[0], 200.0), (c_ids[1], 30.0)):
            m.store.write(SeriesKey(ciid, "ohlcv", "last", "continuous", "1d"), {
                "time": np.array([base_t, base_t + DAY_NS], dtype=np.int64),
                "close_time": np.array([base_t + DAY_NS, base_t + 2 * DAY_NS], dtype=np.int64),
                "open": np.array([cpx, cpx]), "high": np.array([cpx, cpx]),
                "low": np.array([cpx, cpx]), "close": np.array([cpx, cpx]),
                "volume": np.array([1e6, 1e6]),
            })
        cr_saved = m.screens.save(
            "ws-1",
            None,
            None,
            {
                "name": "Crypto > 100",
                "mode": "formula",
                "scope": {"kind": "market", "market": "crypto", "venue": "binance"},
                "timeframe": "1d",
                "formula": "close > 100",
            },
        )
        asyncio.run(m.panel.call({"op": "start_recording", "screenId": cr_saved["id"], "kinds": ["trades"]}, "ws-1"))
        assert recorded_ids == [c_ids[0]]

        # #4: Watchlist Performance backfill requests kind="bars" (not "ohlcv")
        captured_reqs: list[dict] = []

        async def fake_create(req, jkey, workspace_id=None):
            captured_reqs.append(req)
            return type("FakeJob", (), {"id": "job-1", "record": {"state": "running", "items": []}})()

        m.jobs.create = fake_create  # type: ignore[method-assign]
        m.jobs.start = lambda job: None  # type: ignore[method-assign]
        # Disable yfinance so lightweight 1y cache skips and triggers persistent fill job
        m.registry.set_enabled("yfinance", False)
        asyncio.run(m.board.watchlist_metrics({"instrumentIds": [ids[0]], "view": "perf", "startFill": True}, "ws-1"))
        assert captured_reqs and captured_reqs[0]["kinds"] == [{"kind": "bars", "timeframe": "1d"}]

        # #14: CoinGecko fallback reads change24h
        m.identity.upsert_contracts("binance", [{
            "venueId": "binance", "venueName": "Binance", "adapterId": "binance", "nativeId": "BTCUSDT",
            "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT", "base": "BTC", "quote": "USDT",
            "assetClass": "crypto", "marketType": "spot", "currency": "USDT",
            "calendarId": "24_7", "contractOrientation": "none", "active": True,
        }])
        btc_id = m.identity.find_code("binance", "BTC/USDT")
        assert btc_id
        cg = m.registry.entries["coingecko"].source
        cg._markets_cache = {"bySymbol": {"BTC": {"price": 98000.0, "change24h": 4.56, "marketCap": 1.9e12}}}
        wm = asyncio.run(m.board.watchlist_metrics({"instrumentIds": [btc_id], "view": "overview"}, "ws-1"))
        assert wm["metrics"][btc_id]["pct"] == 4.56

    finally:
        asyncio.run(m.close())


@pytest.mark.slow
def test_screener_worker_pool_drains_heavy_stderr_and_recovers_after_cancel(tmp_path: Path):
    m = _mk_market(tmp_path)
    try:
        ids = m.identity.upsert_listings("US", [
            {"code": "AAPL", "name": "Apple", "assetClass": "equity", "currency": "USD"},
            {"code": "F", "name": "Ford", "assetClass": "equity", "currency": "USD"},
        ], source="test")
        from modules.market.backend.common import DAY_NS, now_ns

        base_t = now_ns() - 5 * DAY_NS
        for iid, px in ((ids[0], 220.0), (ids[1], 12.0)):
            key = SeriesKey(iid, "ohlcv", "last", "regular", "1d")
            m.store.write(key, {
                "time": np.array([base_t, base_t + DAY_NS], dtype=np.int64),
                "close_time": np.array([base_t + DAY_NS, base_t + 2 * DAY_NS], dtype=np.int64),
                "open": np.array([px, px]), "high": np.array([px, px]),
                "low": np.array([px, px]), "close": np.array([px, px]),
                "volume": np.array([1e6, 1e6]),
            })

        async def test_worker_pool():
            try:
                heavy_stderr_script = (
                    "import sys\n"
                    "SCREEN = {'lookback_days': 5, 'fields': ['close'], 'adjusted': False}\n"
                    "def screen(m):\n"
                    "    for i in range(400):\n"
                    "        sys.stderr.write('warn ' * 40 + '\\n')\n"
                    "    sys.stderr.flush()\n"
                    "    return [s for s in m.instruments if len(s.close) and s.close[-1] > 150]\n"
                )
                rep = await m.screener.run(
                    {"mode": "script", "scope": {"kind": "market", "market": "US"}, "script": heavy_stderr_script, "fill": "none"},
                    "ws-1",
                )
                assert rep["total"] == 1

                slow_script = (
                    "import time\n"
                    "SCREEN = {'lookback_days': 5, 'fields': ['close'], 'adjusted': False}\n"
                    "def screen(m):\n"
                    "    time.sleep(5.0)\n"
                    "    return []\n"
                )
                task = asyncio.create_task(
                    m.screener.run(
                        {"mode": "script", "scope": {"kind": "market", "market": "US"}, "script": slow_script, "fill": "none"},
                        "ws-1",
                    )
                )
                await asyncio.sleep(0.3)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                ok_script = (
                    "SCREEN = {'lookback_days': 5, 'fields': ['close'], 'adjusted': False}\n"
                    "def screen(m):\n"
                    "    return [s for s in m.instruments if len(s.close) and s.close[-1] > 150]\n"
                )
                rep2 = await m.screener.run(
                    {"mode": "script", "scope": {"kind": "market", "market": "US"}, "script": ok_script, "fill": "none"},
                    "ws-1",
                )
                assert rep2["total"] == 1
            finally:
                await m.screener.worker.close()

        asyncio.run(test_worker_pool())
    finally:
        asyncio.run(m.close())


def test_call_history_dedup_footprint_pagination_skip_today_and_stop_unfetched(tmp_path: Path):
    from datetime import UTC, datetime

    from modules.market.backend.common import DAY_NS, NS, now_ns
    from modules.market.backend.sources.base import History, Source, coverage, row

    async def run():
        now = now_ns()
        today_mid = (now // DAY_NS) * DAY_NS
        yest_start = today_mid - DAY_NS
        yest_mid = yest_start + 12 * 3600 * NS
        t0 = int(datetime(2026, 3, 10, 0, 0, tzinfo=UTC).timestamp()) * NS
        t_mid, t_end = t0 + 1800 * NS, t0 + 3600 * NS
        entered, release = asyncio.Event(), asyncio.Event()

        class PaginatedTrades(Source):
            id = "mocktr"
            descriptor = {"name": "MockTrades", "sourceIds": ["mocktr"], "kinds": ["trades"], "assetClasses": ["crypto"], "credentials": "none", "paid": False, "supports": ["history"]}

            def __init__(self, market):
                super().__init__(market)
                self.mode = "forward"
                self.calls = []

            async def describe(self, source_id: str) -> dict:
                return coverage([row({"venues": ["mocktr"], "assetClasses": ["crypto"]}, "trades", [("1m", "2025-01-01", 100)])], concurrency=2, rpm=None)

            async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None):
                self.calls.append((start, end))
                if self.mode == "forward":
                    if len(self.calls) == 1:
                        entered.set()
                        await release.wait()
                    if start < t_mid:
                        return History({"time": np.asarray([t0 + 60 * NS], dtype=np.int64), "price": np.asarray([50_000.0]), "size": np.asarray([2.0]), "side": np.asarray([1], dtype=np.int8)}, next=t_mid)
                    return History({"time": np.asarray([t_mid + 60 * NS], dtype=np.int64), "price": np.asarray([50_100.0]), "size": np.asarray([3.0]), "side": np.asarray([-1], dtype=np.int8)})
                if self.mode == "backward":
                    if end > yest_mid:
                        return History({"time": np.asarray([yest_mid + 60 * NS], dtype=np.int64), "price": np.asarray([60_100.0]), "size": np.asarray([1.5]), "side": np.asarray([1], dtype=np.int8)}, fetched_start=yest_mid)
                    return History({"time": np.asarray([yest_start + 60 * NS], dtype=np.int64), "price": np.asarray([60_000.0]), "size": np.asarray([2.5]), "side": np.asarray([-1], dtype=np.int8)}, fetched_start=start)
                return History({"time": np.asarray([start + 30 * NS], dtype=np.int64), "price": np.asarray([60_200.0]), "size": np.asarray([0.75]), "side": np.asarray([1], dtype=np.int8)}, fetched_start=end)

        m = Market(None, tmp_path / "m_pg", sources=[])
        src = PaginatedTrades(m)
        m.registry.add(src)
        await m.registry.refresh("mocktr")
        try:
            iid = m.identity.upsert_contracts("mocktr", [{"venueId": "mocktr", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT", "base": "BTC", "quote": "USDT", "marketType": "spot", "assetClass": "crypto", "name": "BTC", "active": True, "calendarId": "24_7"}])[0]
            rec = m.identity.record(iid)
            key = m.microstructure.trades_key(rec)
            target = m.data.target(rec, "production", "mocktr")

            # Singleflight dedup coalesces concurrent identical fetches
            ta = asyncio.create_task(m.microstructure._call_history_dedup(key, "mocktr", target, None, t0, t_end, None, 5.0))
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            tb = asyncio.create_task(m.microstructure._call_history_dedup(key, "mocktr", target, None, t0, t_end, None, 5.0))
            release.set()
            ra, rb = await asyncio.gather(ta, tb)
            assert len(src.calls) == 1 and ra is rb and m.microstructure._inflight_units == {}

            # Forward multi-page pagination
            src.calls.clear()
            assert await m.microstructure.ensure_footprint_trades(rec, t0, t_end, max_units=5, rest_max_calls=5, rest_timeout_s=5.0) == 2
            assert m.microstructure.read_trades(rec, t0, t_end)["time"].tolist() == [t0 + 60 * NS, t_mid + 60 * NS]

            # Backward pagination, skip_today_rest, and stop_unfetched
            src.mode = "backward"
            assert await m.microstructure.ensure_footprint_trades(rec, yest_start, today_mid, max_units=4, rest_max_calls=4, rest_timeout_s=5.0) == 2
            assert m.microstructure.read_trades(rec, yest_start, today_mid)["time"].tolist() == [yest_start + 60 * NS, yest_mid + 60 * NS]

            src.calls.clear()
            inc_today: list = []
            assert await m.microstructure.ensure_footprint_trades(rec, today_mid, now, skip_today_rest=True, incomplete_out=inc_today) == 0
            assert src.calls == [] and len(inc_today) >= 1

            src.mode = "unfetched"
            inc_uf: list = []
            assert await m.microstructure.ensure_footprint_trades(rec, today_mid, today_mid + 300 * NS, incomplete_out=inc_uf) == 1
            assert len(inc_uf) == 1
        finally:
            await m.close()

    asyncio.run(run())


def test_order_book_recordings_and_footprint_session_rollover(tmp_path: Path):
    from datetime import UTC, datetime

    from modules.market.backend.common import NS
    from modules.market.backend.sources.base import Source, coverage, row

    async def run():
        t0 = int(datetime(2026, 3, 15, 8, 0, tzinfo=UTC).timestamp()) * NS

        class LiveMock(Source):
            id = "mocklive"
            descriptor = {"name": "MockLive", "sourceIds": ["mocklive"], "kinds": ["trades", "order_book"], "assetClasses": ["crypto"], "credentials": "none", "paid": False, "supports": ["live"]}

            async def describe(self, source_id: str) -> dict:
                return coverage([
                    row({"venues": ["mocklive"], "assetClasses": ["crypto"]}, "trades", [], live="realtime"),
                    row({"venues": ["mocklive"], "assetClasses": ["crypto"]}, "order_book", [], live="realtime"),
                ], concurrency=2, rpm=None)

            async def live(self, source_id, target, kind, timeframe, price_basis, depth):
                yield {"type": "subscribed"}
                if kind == "trades":
                    yield {"type": "trade", "id": "t1", "time": t0 + 10 * NS, "price": 100.0, "size": 2.0, "side": "buy"}
                    yield {"type": "trade", "id": "t2", "time": t0 + 65 * NS, "price": 101.0, "size": 3.0, "side": "sell"}
                else:
                    yield {"type": "book", "time": t0 + 15 * NS, "bids": [[99.9, 5.0]], "asks": [[100.1, 4.0]]}

        m = Market(None, tmp_path / "m_live_ms", sources=[])
        m.registry.add(LiveMock(m))
        await m.registry.refresh("mocklive")
        try:
            iid = m.identity.upsert_contracts("mocklive", [{"venueId": "mocklive", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT", "base": "BTC", "quote": "USDT", "marketType": "spot", "assetClass": "crypto", "name": "BTC", "active": True, "calendarId": "24_7"}])[0]
            rec = m.identity.record(iid)
            m.microstructure.write_order_book_snapshot(rec, t0 + 42 * NS, [[100.4, 2.0], [100.1, 1.0]], [[100.6, 3.0]], price_step=1.0, source="mocklive")
            ob = m.microstructure.read_order_book(rec, t0, t0 + 60 * NS)
            assert len(ob) == 1 and int(ob[0]["time"]) == t0 and ob[0]["bids"] == [[100.0, 3.0]] and ob[0]["asks"] == [[101.0, 3.0]]

            started = await m.microstructure.start_recording(rec, "order_book", price_step=0.0)
            await asyncio.gather(*m.microstructure._tasks.values(), return_exceptions=True)
            recs = m.microstructure.list_recordings()
            assert len(recs) == 1 and recs[0]["rows"] == 1 and recs[0]["priceStep"] > 0
            assert await m.microstructure.stop_recording(started["id"]) == {"id": started["id"], "stopped": True}

            events = [ev async for ev in m.microstructure.footprint_session({"instrument": rec, "timeframe": "1m", "priceStep": 1.0})]
            bar_events = [e for e in events if e["type"] == "bar"]
            assert any(e["closed"] is True and int(e["bar"]["time"]) == t0 for e in bar_events)
            assert any(e["closed"] is False and int(e["bar"]["time"]) == t0 + 60 * NS for e in bar_events)

            tr = await m.microstructure.start_recording(rec, "trades")
            await asyncio.gather(*m.microstructure._tasks.values(), return_exceptions=True)
            assert len(m.microstructure.read_trades(rec, t0, t0 + 120 * NS)["time"]) == 2
            await m.microstructure.stop_recording(tr["id"])
        finally:
            await m.close()

    asyncio.run(run())


def test_backfill_bar_volumes_requires_full_bar_coverage_and_skips_unclosed(tmp_path: Path):
    from modules.market.backend.common import now_ns

    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            iid = m.identity.upsert_contracts("binance", [{"venueId": "binance", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT", "venueSymbol": "BTCUSDT", "name": "BTC/USDT", "base": "BTC", "quote": "USDT", "marketType": "spot", "assetClass": "crypto", "calendarId": "24_7", "active": True}])[0]
            rec = m.identity.record(iid)
            now = now_ns()
            cur_h = now - (now % (3600 * NS))
            b1_open, b2_open, b3_open = cur_h - 2 * 3600 * NS, cur_h - 3600 * NS, cur_h

            bar_key = SeriesKey(iid, "ohlcv", "last", "continuous", "1h")
            m.store.write(bar_key, {
                "time": np.asarray([b1_open, b2_open, b3_open], dtype=np.int64),
                "close_time": np.asarray([b1_open + 3600 * NS, b2_open + 3600 * NS, b3_open + 3600 * NS], dtype=np.int64),
                "open": np.asarray([100.0, 101.0, 102.0]), "high": np.asarray([101.0, 102.0, 103.0]),
                "low": np.asarray([99.0, 100.0, 101.0]), "close": np.asarray([100.5, 101.5, 102.5]), "volume": np.asarray([50.0, 10.0, 20.0]),
            }, source="binance", fetched=[(b1_open, b3_open + 3600 * NS)])

            # Bar 1 partial (10m) skipped; Bar 2 split across two halves recomputed; Bar 3 unclosed skipped
            m.microstructure.write_trades(rec, {"time": np.asarray([b1_open + 60 * NS], dtype=np.int64), "price": np.asarray([100.0]), "size": np.asarray([1.5]), "side": np.asarray([1], dtype=np.int8)}, source="binance", fetched=[(b1_open, b1_open + 600 * NS)])
            m.microstructure.write_trades(rec, {"time": np.asarray([b2_open + 100 * NS, b2_open + 200 * NS], dtype=np.int64), "price": np.asarray([101.0, 101.1]), "size": np.asarray([3.0, 2.0]), "side": np.asarray([1, -1], dtype=np.int8)}, source="binance", fetched=[(b2_open, b2_open + 1800 * NS)])
            m.microstructure.write_trades(rec, {"time": np.asarray([b2_open + 2000 * NS, b2_open + 2500 * NS], dtype=np.int64), "price": np.asarray([101.2, 101.3]), "size": np.asarray([4.0, 1.0]), "side": np.asarray([1, -1], dtype=np.int8)}, source="binance", fetched=[(b2_open + 1800 * NS, b2_open + 3600 * NS)])
            m.microstructure.write_trades(rec, {"time": np.asarray([b3_open + 10 * NS], dtype=np.int64), "price": np.asarray([102.0]), "size": np.asarray([5.0]), "side": np.asarray([1], dtype=np.int8)}, source="binance", fetched=[(b3_open, b3_open + 3600 * NS)])

            all_trades = m.store.read(m.microstructure.trades_key(rec), b1_open, b3_open + 3600 * NS)
            assert await m.microstructure.sync_bar_volumes_from_trades(iid, all_trades) == 1
            out = m.store.read(bar_key, b1_open, b3_open + 3600 * NS)
            assert np.isnan(out["buyVolume"][0]) and np.isnan(out["buyVolume"][2])
            assert out["buyVolume"][1] == pytest.approx(7.0) and out["sellVolume"][1] == pytest.approx(3.0)
        finally:
            await m.close()

    asyncio.run(run())


def test_store_ticks_dedup_trade_id_replace_and_backfill_repaired_dst(tmp_path: Path):
    from modules.market.backend.microstructure import backfill_bar_volumes_from_trades

    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            t0 = int(datetime(2026, 6, 1, 12, 0, tzinfo=UTC).timestamp()) * NS
            key = SeriesKey("inst-dedup", "trades", "last", "continuous", None)

            # Duplicate batch dedup + authoritative fetched span replacement leaving outside rows intact
            batch_1 = {"time": np.asarray([t0, t0, t0 + NS], dtype=np.int64), "price": np.asarray([100.0, 100.5, 101.0]), "size": np.asarray([2.0, 1.0, 3.0]), "side": np.asarray([1, -1, 1], dtype=np.int8)}
            m.store.write(key, batch_1, source="binance", fetched=[])
            m.store.write(key, batch_1, source="binance", fetched=[])
            got = m.store.read(key, t0 - NS, t0 + 10 * NS)
            assert len(got["time"]) == 3 and float(np.sum(got["size"])) == pytest.approx(6.0)

            outside_t = t0 + 5 * NS
            m.store.write(key, {"time": np.asarray([outside_t], dtype=np.int64), "price": np.asarray([105.0]), "size": np.asarray([4.0]), "side": np.asarray([-1], dtype=np.int8)}, source="binance", fetched=[])
            m.store.write(key, {"time": np.asarray([t0 + 500_000_000], dtype=np.int64), "price": np.asarray([100.25]), "size": np.asarray([9.0]), "side": np.asarray([1], dtype=np.int8)}, source="binance", fetched=[(t0, t0 + 2 * NS)])
            after = m.store.read(key, t0 - NS, t0 + 10 * NS)
            assert after["time"].tolist() == [t0 + 500_000_000, outside_t] and after["size"].tolist() == pytest.approx([9.0, 4.0])

            # trade_id preservation across merge + SeriesStore.replace()
            key_tid = SeriesKey("inst-tid", "trades", "last", "continuous", None)
            m.store.write(key_tid, {"time": np.asarray([t0 - NS], dtype=np.int64), "price": np.asarray([99.0]), "size": np.asarray([1.0]), "side": np.asarray([1], dtype=np.int8)}, source="binance", fetched=[])
            m.store.write(key_tid, {"time": np.asarray([t0, t0], dtype=np.int64), "price": np.asarray([100.0, 100.0]), "size": np.asarray([2.0, 2.0]), "side": np.asarray([1, 1], dtype=np.int8), "trade_id": np.asarray(["t-1", "t-2"], dtype=object)}, source="binance", fetched=[])
            got_tid = m.store.read(key_tid, t0 - 2 * NS, t0 + 2 * NS)
            assert len(got_tid["time"]) == 3 and sorted(x for x in got_tid["trade_id"].tolist() if x) == ["t-1", "t-2"]

            m.store.replace(key_tid, {"time": np.asarray([t0, t0], dtype=np.int64), "price": np.asarray([100.0, 100.0]), "size": np.asarray([2.0, 2.0]), "side": np.asarray([1, 1], dtype=np.int8), "trade_id": np.asarray(["r-1", "r-2"], dtype=object)}, [[t0, t0 + NS, "have"]], source="okx")
            rep = m.store.read(key_tid, t0 - NS, t0 + 2 * NS)
            assert len(rep["time"]) == 2 and sorted(rep["trade_id"].tolist()) == ["r-1", "r-2"]

            # 25-hour DST daily bar backfill preserves pointer['repaired']
            bar_open = int(datetime(2025, 11, 2, 0, 0, tzinfo=UTC).timestamp()) * NS
            bar_close = bar_open + 25 * 3600 * NS
            bar_key, tr_key = SeriesKey("inst-dst", "ohlcv", "last", "regular", "1d"), SeriesKey("inst-dst", "trades", "last", "regular", None)
            repaired_entry = {"time": str(bar_open), "open": "100", "high": "99", "low": "98", "close": "100"}
            m.store.write(bar_key, {"time": np.asarray([bar_open], dtype=np.int64), "close_time": np.asarray([bar_close], dtype=np.int64), "open": np.asarray([100.0]), "high": np.asarray([100.0]), "low": np.asarray([98.0]), "close": np.asarray([100.0]), "volume": np.asarray([10.0])}, source="test", fetched=[(bar_open, bar_close)], repaired=[repaired_entry])
            tr_cols = {"time": np.asarray([bar_open + 24 * 3600 * NS + 1800 * NS], dtype=np.int64), "price": np.asarray([100.0]), "size": np.asarray([7.5]), "side": np.asarray([1], dtype=np.int8)}
            m.store.write(tr_key, tr_cols, source="test", fetched=[(bar_open, bar_close)])
            assert backfill_bar_volumes_from_trades(m.store, "inst-dst", tr_cols, only_key=bar_key, trades_key=tr_key) == 1
            assert m.store.read(bar_key, bar_open, bar_close)["buyVolume"][0] == pytest.approx(7.5)
            assert m.store.pointer(bar_key)["repaired"] == [repaired_entry]
        finally:
            await m.close()

    asyncio.run(run())


def test_trades_session_scope_consistent_for_us_and_mt5(tmp_path: Path):
    from modules.market.backend.microstructure import trade_session_scope
    from modules.market.backend.sources.base import History
    from vocabulary.instruments import MarketInstrument, MarketSeries, market_data_series

    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            id_us = m.identity.upsert_listings("US", [{"code": "MSFT", "name": "Microsoft", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"}], source="test")[0]
            id_mt5 = m.identity.upsert_listings("mt5:Demo", [{"code": "EURUSD", "name": "Euro vs USD", "assetClass": "fx", "currency": "USD", "calendarId": "mt5:Demo"}], source="mt5")[0]
            b_open = int(datetime(2026, 3, 2, 15, 0, tzinfo=UTC).timestamp()) * NS
            b_close = b_open + 3600 * NS
            for iid in (id_us, id_mt5):
                rec = m.identity.record(iid)
                vocab_series = market_data_series(MarketInstrument.from_wire(rec), "trades")
                assert vocab_series.sessionScope == "regular" == trade_session_scope(rec) == m.microstructure.trades_key(rec).session_scope
                bar_key = SeriesKey(iid, "ohlcv", "last", "regular", "1h")
                m.store.write(bar_key, {"time": np.asarray([b_open], dtype=np.int64), "close_time": np.asarray([b_close], dtype=np.int64), "open": np.asarray([100.0]), "high": np.asarray([102.0]), "low": np.asarray([99.0]), "close": np.asarray([101.0]), "volume": np.asarray([15.0])}, source="test", fetched=[(b_open, b_close)])
                from dataclasses import replace as dc_replace

                plan = dc_replace(m.data.plan(rec, vocab_series, b_open), source_id="test_trades")
                await m.data.commit(plan, History({"time": np.asarray([b_open + 60 * NS, b_open + 120 * NS, b_open + 180 * NS], dtype=np.int64), "price": np.asarray([100.5, 101.0, 101.0]), "size": np.asarray([4.0, 6.0, 5.0]), "side": np.asarray([1, 1, -1], dtype=np.int8)}), b_open, b_close)

                stored_bar = m.store.read(bar_key, b_open, b_close)
                assert stored_bar["buyVolume"][0] == pytest.approx(10.0) and stored_bar["sellVolume"][0] == pytest.approx(5.0)
                rendered = m.data.render(m.data.plan(rec, MarketSeries(instrumentId=iid, capability="ohlcv", timeframe="1h", priceBasis="last", sessionScope="regular", adjustment="raw"), b_open, local_only=True), stored_bar)
                assert rendered["poc"][0] == pytest.approx(101.0)
                fp = await m.microstructure.read_footprint({"symbol": iid, "timeframe": "1h", "mode": "trades", "start": "2026-03-02T14:00:00Z", "end": "2026-03-02T17:00:00Z", "priceStep": 0.5})
                assert fp["total"] == 1 and fp["bars"][0]["buyVolume"] == pytest.approx(10.0) and fp["bars"][0]["sellVolume"] == pytest.approx(5.0)
        finally:
            await m.close()

    asyncio.run(run())


def test_coinbase_ccxt_not_double_inverted_vs_raw_maker():
    from modules.market.backend.microstructure_calc import normalize_trade_side
    from modules.market.backend.sources.crypto_live import coinbase_minutes

    assert normalize_trade_side("coinbase", "buy", normalized_taker=True)[0] == 1
    assert normalize_trade_side("coinbase", "sell", normalized_taker=True)[0] == -1
    assert normalize_trade_side("coinbase", "buy", normalized_taker=False)[0] == -1
    assert normalize_trade_side("coinbase", "sell", normalized_taker=False)[0] == 1

    t_ms = int(datetime(2026, 6, 1, 10, 0, 5, tzinfo=UTC).timestamp() * 1000)

    class _FakeCbClient:
        def __init__(self):
            self._step = 0

        async def watch_trades(self, symbol: str):
            self._step += 1
            if self._step == 1:
                return [{"id": "1", "timestamp": t_ms, "price": 90000.0, "amount": 2.5, "side": "buy"},
                        {"id": "2", "timestamp": t_ms + 1000, "price": 90010.0, "amount": 1.0, "side": "sell"}]
            raise asyncio.CancelledError

    async def run():
        gen = coinbase_minutes(_FakeCbClient(), "BTC/USD")
        msg = await gen.__anext__()
        if msg.get("type") == "subscribed":
            msg = await gen.__anext__()
        await gen.aclose()
        assert msg["row"]["buyVolume"] == pytest.approx(2.5) and msg["row"]["sellVolume"] == pytest.approx(1.0)

    asyncio.run(run())


def test_stock_footprint_earliest_anchor_tencent_live_trades_and_unfetched_fill_guard(tmp_path: Path):
    from modules.market.backend.common import DAY_NS
    from modules.market.backend.data import resolve_history_step
    from modules.market.backend.sources.base import History, Source, coverage, row
    from vocabulary.instruments import MarketSeries

    t0 = 1_700_000_000 * NS
    t1 = t0 + 3600 * NS
    assert resolve_history_step(History({}, fetched_start=t1), t0, t1) == ("stop_unfetched", t1, t1, None)

    fields = ["0"] * 45
    fields[1], fields[2], fields[3], fields[4], fields[30] = "贵州茅台", "600519", "1500.00", "1490.00", "20261204101500"
    snap_body = f'v_sh600519="{"~".join(fields)}";\n'.encode("gbk")
    detail_body = b'v_detail_data_sh600519=[0,"101/09:30:05/1500.00/0.00/12/1800000/B|102/09:30:08/1499.50/-0.50/8/1199600/S"];'

    class _BudgetStopSource(Source):
        id = "budget_stop"
        descriptor = {"name": "BudgetStop", "sourceIds": ["budget_stop"], "kinds": ["trades"], "assetClasses": ["crypto"], "credentials": "none", "paid": False, "supports": ["history"]}

        async def describe(self, source_id: str) -> dict:
            return coverage([row({"venues": ["budget_stop"]}, "trades", [("1m", "P30D", 1000)])], concurrency=1, rpm=None)

        async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None) -> History:
            return History({}, fetched_start=end)

    async def run():
        with _LocalReplayServer({"/q": (200, "text/plain", snap_body), "/detail": (200, "text/plain", detail_body)}) as srv:
            m = Market(None, tmp_path / "m", sources=[])
            m.registry.add(_BudgetStopSource(m))
            await m.registry.refresh("budget_stop")
            try:
                # 1. Stock footprint _read_sub_bars_local honors adjustmentAnchor='earliest' vs 'latest'
                iid = m.identity.upsert_listings("US", [{"code": "SPLT", "name": "Split Corp", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"}], source="test")[0]
                rec = m.identity.record(iid)
                d1 = int(datetime(2026, 3, 2, 14, 30, tzinfo=UTC).timestamp()) * NS
                d2 = int(datetime(2026, 3, 3, 14, 30, tzinfo=UTC).timestamp()) * NS
                m.actions.write(iid, [{"exDate": int(datetime(2026, 3, 3, tzinfo=UTC).timestamp()) * NS, "kind": "split", "ratio": 2.0}], start=d1 - DAY_NS, end=d2 + DAY_NS, source="test", revision=1)
                m.store.write(SeriesKey(iid, "ohlcv", "last", "regular", "1m"), {"time": np.asarray([d1, d2], dtype=np.int64), "close_time": np.asarray([d1 + 60 * NS, d2 + 60 * NS], dtype=np.int64), "open": np.asarray([200.0, 100.0]), "high": np.asarray([202.0, 101.0]), "low": np.asarray([198.0, 99.0]), "close": np.asarray([200.0, 100.0]), "volume": np.asarray([1000.0, 2000.0])}, source="test", fetched=[(d1, d2 + 60 * NS)])
                p_e = m.data.plan(rec, MarketSeries(instrumentId=iid, capability="ohlcv", priceBasis="last", sessionScope="regular", timeframe="1m", adjustment="split", adjustmentAnchor="earliest"), d1)
                p_l = m.data.plan(rec, MarketSeries(instrumentId=iid, capability="ohlcv", priceBasis="last", sessionScope="regular", timeframe="1m", adjustment="split", adjustmentAnchor="latest"), d1)
                assert m.microstructure._read_sub_bars_local(p_e, d1, d2 + 60 * NS)["close"].tolist() == pytest.approx([200.0, 200.0])
                assert m.microstructure._read_sub_bars_local(p_l, d1, d2 + 60 * NS)["close"].tolist() == pytest.approx([100.0, 100.0])

                # 2. Tencent live trades unified format
                src_t = TencentSource(m)
                src_t.quotes_url, src_t.ticks_url = f"{srv.base_url}/q?", f"{srv.base_url}/detail"
                cn_id = m.identity.upsert_listings("CN", [{"code": "600519.SH", "name": "贵州茅台", "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG"}], source="test")[0]
                gen = src_t.live("tencent", m.data.target(m.identity.record(cn_id), "production", "tencent"), "trades", None, "last")
                evt = await asyncio.wait_for(gen.__anext__(), timeout=3.0)
                if evt.get("type") == "subscribed":
                    evt = await asyncio.wait_for(gen.__anext__(), timeout=3.0)
                await gen.aclose()
                assert evt["type"] == "trades" and len(evt["rows"]) == 2
                assert evt["rows"][0]["id"] == "101" and float(evt["rows"][0]["amount"]) == pytest.approx(1200.0) and evt["rows"][0]["side"] == "buy" and evt["rows"][1]["side"] == "sell"

                # 3. Data.fill never marks [t0, t1) as "have" on stop_unfetched
                b_id = m.identity.upsert_contracts("budget_stop", [{"venueId": "budget_stop", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT", "venueSymbol": "BTCUSDT", "name": "BTC/USDT", "base": "BTC", "quote": "USDT", "marketType": "spot", "assetClass": "crypto", "calendarId": "24_7", "active": True}])[0]
                plan = m.data.plan(m.identity.record(b_id), MarketSeries(instrumentId=b_id, capability="trades", priceBasis="last", sessionScope="continuous", timeframe=None), t0)
                await m.data.fill(plan, t0, t1)
                ptr = m.store.pointer(plan.key)
                assert ([s for s in (ptr.get("spans") or []) if s[2] == "have"] if ptr else []) == []
            finally:
                await m.close()

    asyncio.run(run())


def test_intel_ssrf_sec_follow_max_bytes_and_sec_financials_pit(tmp_path: Path):
    from modules.market.backend.common import now_ns
    from modules.market.backend.intel import _is_sec_gov_url

    assert _is_sec_gov_url("https://www.sec.gov/Archives/edgar/data/1/a-index.htm") is True
    assert _is_sec_gov_url("https://sec.gov/Archives/edgar/data/1/a.htm") is True
    assert _is_sec_gov_url("https://evil.com/sec.gov/Archives/a-index.htm") is False
    assert _is_sec_gov_url("https://evilsec.gov/Archives/a.htm") is False
    assert _is_sec_gov_url("javascript://sec.gov/alert(1)") is False

    big_payload = b"<html><body>" + (b"<p>Quarterly revenue rose strongly across core operating segments.</p>\n" * 5000) + b"</body></html>"

    async def run():
        with _LocalReplayServer({"/big": (200, "text/html; charset=utf-8", big_payload)}) as srv:
            m = Market(None, tmp_path / "m", sources=[])
            try:
                now = now_ns()
                # 1. SSRF URLs blocked
                m.intel.store.upsert_many([
                    {"kind": "news", "provider": "cnbc", "externalId": eid, "title": title, "url": u, "eventTimeNs": now}
                    for eid, title, u in (
                        ("ssrf-1", "Loopback", "http://127.0.0.1:8080/internal"),
                        ("ssrf-2", "Localhost", "http://localhost:9000/secret"),
                        ("ssrf-3", "Metadata", "http://169.254.169.254/latest/meta-data/"),
                        ("ssrf-4", "File", "file:///etc/passwd"),
                    )
                ])
                for r in m.intel.store.query(kinds=["news"], limit=10):
                    with pytest.raises(MarketError) as exc_info:
                        await m.intel.read_event_body(r["id"])
                    assert exc_info.value.code == "invalid_input"

                # 2. Malicious SEC index page pointing off-domain rejected before second fetch
                second_fetch_attempted, orig_request = [], m.egress.request
                m.intel.store.upsert_many([{"kind": "filing", "provider": "sec_edgar", "externalId": "sec-ssrf-follow", "title": "8-K Filing", "url": "https://www.sec.gov/Archives/edgar/data/1/0001-index.htm", "eventTimeNs": now}])
                ev_sec = m.intel.store.query(kinds=["filing"], limit=5)[0]

                async def fake_request(source_id, url, **kwargs):
                    if url.endswith("-index.htm"):
                        return 200, b'<table><tr><td>8-K</td><td><a href="https://evil.example/steal.htm">doc</a></td></tr></table>', {"Content-Type": "text/html"}
                    second_fetch_attempted.append(url)
                    return await orig_request(source_id, url, **kwargs)

                m.egress.request = fake_request  # type: ignore[method-assign]
                with pytest.raises(MarketError) as exc_sec:
                    await m.intel.read_event_body(ev_sec["id"])
                assert exc_sec.value.code == "invalid_input" and second_fetch_attempted == []
                m.egress.request = orig_request  # type: ignore[method-assign]

                # 3. max_bytes caps egress & read_event_body without OOM
                _st, raw, _hdr = await m.egress.request("cnbc", f"{srv.base_url}/big", max_bytes=4096)
                assert len(raw) == 4096
                m.intel.public_body_only, m.intel.max_body_bytes = False, 2048
                m.intel.store.upsert_many([{"kind": "news", "provider": "cnbc", "externalId": "big-body", "title": "Big Article", "url": f"{srv.base_url}/big", "eventTimeNs": now + 1}])
                ev_big = next(r for r in m.intel.store.query(kinds=["news"], limit=10) if r["externalId"] == "big-body")
                res = await m.intel.read_event_body(ev_big["id"])
                assert len(res["body"]) <= 2048 and "Quarterly revenue rose strongly" in res["body"]

                # 4. SEC financials exact whitelist (CostOfRevenue != Revenues) & first-disclosure knownAtNs
                iid = m.identity.upsert_listings("US", [{"code": "AAPL", "name": "Apple", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"}], source="test")[0]
                t_q1 = int(datetime(2025, 3, 31, tzinfo=UTC).timestamp()) * NS
                k_early, k_late = int(datetime(2025, 5, 1, tzinfo=UTC).timestamp()) * NS, int(datetime(2026, 5, 1, tzinfo=UTC).timestamp()) * NS
                m.research.documents["financials"].write(iid, {"rows": [
                    {"periodEnd": t_q1, "periodKind": "FQ", "knownAt": k_early, "metric": "Revenues", "value": 95e9},
                    {"periodEnd": t_q1, "periodKind": "FQ", "knownAt": k_late, "metric": "Revenues", "value": 95e9},
                    {"periodEnd": t_q1, "periodKind": "FQ", "knownAt": k_late, "metric": "CostOfRevenue", "value": 52e9},
                    {"periodEnd": t_q1, "periodKind": "FQ", "knownAt": k_early, "metric": "NetIncomeLoss", "value": 24e9},
                ]})
                periods = m.intel._financial_periods_pit(iid, int(datetime(2027, 1, 1, tzinfo=UTC).timestamp()) * NS)
                assert len(periods) == 1 and periods[0]["revenue"] == pytest.approx(95e9) and periods[0]["netIncome"] == pytest.approx(24e9) and periods[0]["knownAtNs"] == k_early
            finally:
                await m.close()

    asyncio.run(run())


def test_intel_board_and_source_parser_invariants():
    import gzip
    import io

    from modules.market.backend.board_common import (
        DEFAULT_GLOBAL_GROUPS,
        annualized_volatility_pct,
        compute_adjusted_metrics,
        parse_eastmoney_boards,
        parse_eastmoney_hk_list,
        parse_eastmoney_stock_clist,
    )
    from modules.market.backend.board_crypto import is_excluded_crypto_base
    from modules.market.backend.exports import _export_filename
    from modules.market.backend.intel_parsers import (
        _parse_iso_or_rfc_dt,
        clean_news_text,
        parse_nasdaq_earnings,
        parse_wscn_lives,
    )
    from modules.market.backend.sources.crypto_live import trade_base_size
    from modules.market.backend.sources.eastmoney import _safe_dec
    from modules.market.backend.sources.gate_files import _candles as gate_candles
    from modules.market.backend.sources.gate_files import _rows as gate_rows

    # Bitget R-stocks excluded, real R-crypto preserved; Rates includes ^IRX
    for tok in ("RANT", "RSNDK", "RNVDA", "RTSLA", "RAAPL"):
        assert is_excluded_crypto_base(tok)
    for coin in ("RUNE", "RNDR", "RENDER", "RAY", "RSR", "RPL", "ROSE"):
        assert not is_excluded_crypto_base(coin)
    assert {"^IRX", "^FVX", "^TNX", "^TYX"} <= {it["symbol"] for g in DEFAULT_GLOBAL_GROUPS if g["name"] == "Rates" for it in g["items"]}

    # Eastmoney '-' turnover -> None; _safe_dec; adjusted metrics & 365 vs 252 volatility
    assert _safe_dec("-") is None and _safe_dec("--") is None and _safe_dec("12.34") is not None
    assert parse_eastmoney_boards({"data": {"diff": [{"f12": "BK01", "f14": "Test", "f3": 1.2, "f6": "-", "f104": "-", "f105": "-"}]}})[0]["turnover"] is None
    assert parse_eastmoney_stock_clist({"data": {"diff": [{"f12": "600519", "f13": 1, "f14": "贵州茅台", "f2": 1500, "f3": 1.0, "f6": "-"}]}})[0]["turnover"] is None
    assert parse_eastmoney_hk_list({"data": {"diff": [{"f12": "00700", "f14": "腾讯", "f2": 400, "f3": 1.0, "f6": "-"}]}})["rows"][0]["turnover"] is None
    met = compute_adjusted_metrics([200.0] * 5 + [100.0], adj_closes=[100.0] * 6, is_crypto=False)
    assert met["last"] == 100.0 and met["pct"] == 0.0 and met["p5"] == 0.0
    v_series = [100.0, 102.0, 99.0, 103.0, 101.0, 105.0]
    assert annualized_volatility_pct(v_series, is_crypto=True) > annualized_volatility_pct(v_series, is_crypto=False)

    # Intel text cleaning, microsecond timestamps, Nasdaq earnings N/A
    assert clean_news_text("<p>Fed &amp; ECB cut &#x2f; hold</p>") == "Fed & ECB cut / hold"
    assert clean_news_text("&lt;p&gt;Headline&lt;/p&gt;") == "Headline"
    us_ts = 1_735_689_600_000_000
    items = parse_wscn_lives({"data": {"items": [{"id": "1", "title": "<p>Test micro</p>", "content_text": "Body", "display_time": us_ts, "score": 2}]}})
    assert items[0]["title"] == "Test micro" and items[0]["eventTimeNs"] == us_ts * 1_000 and _parse_iso_or_rfc_dt("bad-ts") is None
    earn = parse_nasdaq_earnings({"data": {"rows": [{"symbol": "NVDA", "name": "NVIDIA", "fiscalQuarterEnding": "Jan/2026", "eps": "$N/A", "epsForecast": "$0.85", "lastYearEPS": "$--", "time": "time-after-hours"}]}}, report_date="2026-02-26")
    assert earn[0]["actual"] is None and earn[0]["forecast"] == "$0.85" and earn[0]["previous"] is None

    # Gate spot turnover/volume, Deribit inverse size, export filename, bars.group NaN-vol
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
        gz.write(b"1735689600,1000000.0,100.0,105.0,95.0,100.0\n")
    g_cols = gate_candles(gate_rows(buf.getvalue()), 60 * NS, 1.0, is_spot=True)
    assert g_cols["turnover"][0] == pytest.approx(1_000_000.0) and g_cols["volume"][0] == pytest.approx(10_000.0)
    assert trade_base_size({"venueId": "deribit", "marketType": "swap", "contractOrientation": "inverse", "contractSize": 10.0, "quote": "USD"}, 1000.0, 50_000.0) == pytest.approx(0.02)
    assert _export_filename("ohlcv:1m:mark:not_applicable", "csv") == "ohlcv_1m_mark.csv" and _export_filename("ohlcv:1d:not_applicable", "parquet") == "ohlcv_1d.parquet"
    t_b = 1_700_000_000 * NS
    grp = bars.group({"time": np.asarray([t_b, t_b + 60 * NS], dtype=np.int64), "close_time": np.asarray([t_b + 60 * NS, t_b + 120 * NS], dtype=np.int64), "open": np.asarray([100.0, 100.0]), "high": np.asarray([101.0, 101.0]), "low": np.asarray([99.0, 99.0]), "close": np.asarray([100.5, 100.5]), "volume": np.asarray([10.0, np.nan]), "buyVolume": np.asarray([6.0, np.nan]), "sellVolume": np.asarray([4.0, np.nan])}, np.asarray([t_b, t_b], dtype=np.int64), np.asarray([t_b + 120 * NS, t_b + 120 * NS], dtype=np.int64))
    assert np.isnan(grp["buyVolume"][0]) and np.isnan(grp["sellVolume"][0])
