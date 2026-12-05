"""Wave 4 Market bug-fix regression tests (Audit #19 + Live Verification #20)."""
from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import numpy as np
import orjson
import pyarrow.parquet as pq
import pytest
from talyx_sdk.errors import ContractError
from talyx_sdk.process import Codec

from modules.market.backend import models as m
from modules.market.backend import public_results as outputs
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, now_ns
from modules.market.backend.entry import upgrade_member_dates
from modules.market.backend.microstructure import normalize_trade_side
from modules.market.backend.screener_worker import MarketView, _normalize_result
from modules.market.backend.screens import parse_script_header
from modules.market.backend.store import DocumentStore, SeriesKey


def _daily_bars(start_day: str, closes: list[float], *, volumes: list[float] | None = None,
                step_ns: int = DAY_NS) -> dict[str, np.ndarray]:
    base = int(datetime.fromisoformat(start_day).replace(tzinfo=UTC).timestamp()) * NS
    n = len(closes)
    t_arr = np.asarray([base + i * step_ns for i in range(n)], dtype=np.int64)
    c_arr = np.asarray(closes, dtype=np.float64)
    v_arr = np.asarray(volumes if volumes is not None else [10_000.0] * n, dtype=np.float64)
    return {
        "time": t_arr,
        "close_time": t_arr + step_ns,
        "open": c_arr * 0.99,
        "high": c_arr * 1.02,
        "low": c_arr * 0.98,
        "close": c_arr,
        "volume": v_arr,
        "turnover": c_arr * v_arr,
    }


def _recent_start_day(count: int) -> str:
    return (datetime.now(UTC) - timedelta(days=max(count, 1) + 3)).date().isoformat()


def _seed_equity(market: Market, market_code: str, code: str, name: str, *, industry: str | None = None,
                 closes: list[float] | None = None, volumes: list[float] | None = None,
                 start_day: str | None = None) -> str:
    row: dict[str, Any] = {
        "code": code,
        "name": name,
        "assetClass": "equity",
        "currency": "CNY" if market_code == "CN" else "HKD" if market_code == "HK" else "USD",
    }
    if industry:
        row["industry"] = industry
    iid = market.identity.upsert_listings(market_code, [row], source="test")[0]
    if closes is not None:
        key = SeriesKey(iid, "ohlcv", "last", "regular", "1d")
        day0 = start_day or _recent_start_day(len(closes))
        market.store.write(key, _daily_bars(day0, closes, volumes=volumes), source="test")
    return iid


def _seed_crypto_perp(market: Market, venue: str, base: str, *, closes: list[float],
                      rate: float | None = None, interval_h: float = 8.0,
                      oi_base: float | None = None, oi_quote: float | None = None) -> str:
    sym = f"{base}/USDT:USDT"
    iid = market.identity.upsert_contracts(venue, [{
        "venueId": venue,
        "symbol": sym,
        "displaySymbol": f"{base}USDT.P",
        "marketType": "swap",
        "assetClass": "crypto",
        "base": base,
        "quote": "USDT",
        "settle": "USDT",
        "contractOrientation": "linear",
        "calendarId": "24_7",
        "adjustmentEligible": False,
    }])[0]
    market.store.write(SeriesKey(iid, "ohlcv", "last", "continuous", "1d"),
                       _daily_bars(_recent_start_day(len(closes)), closes), source=venue)
    ts = now_ns() - DAY_NS
    if rate is not None:
        market.store.write(SeriesKey(iid, "funding_rate", "last", "continuous", None), {
            "time": np.asarray([ts], dtype=np.int64),
            "rate": np.asarray([rate], dtype=np.float64),
            "intervalHours": np.asarray([interval_h], dtype=np.float64),
        }, source=venue)
    if oi_base is not None or oi_quote is not None:
        market.store.write(SeriesKey(iid, "open_interest", "last", "continuous", None), {
            "time": np.asarray([ts], dtype=np.int64),
            "value": np.asarray([oi_base if oi_base is not None else np.nan], dtype=np.float64),
            "valueQuote": np.asarray([oi_quote if oi_quote is not None else np.nan], dtype=np.float64),
        }, source=venue)
    return iid


def _run(coro):
    return asyncio.run(coro)


# ── #20 #1: market.screen wire validation ───────────────────────────────────

def test_screen_wire_validation_rows_and_file(tmp_path: Path):
    async def main():
        market = Market(None, tmp_path / "m", sources=[])
        try:
            _seed_equity(market, "US", "AAPL", "Apple", industry="Technology", closes=[180.0, 185.0, 190.0])
            _seed_equity(market, "US", "MSFT", "Microsoft", industry="Technology", closes=[400.0, 410.0, 420.0])

            rows_res = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "US"},
                "formula": "close > 100",
                "format": "rows",
            })
            validated_rows = outputs.ScreenResult.model_validate(rows_res)
            assert validated_rows.total == 2
            assert all(c.unit is None for c in validated_rows.columns)
            # Strict SDK Codec check (exact wire boundary check used by ModuleProcess)
            codec = Codec(outputs.ScreenResult | outputs.ScreenFileResult)
            assert codec.check(rows_res)

            file_res = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "US"},
                "formula": "close > 100",
                "format": "file",
            })
            validated_file = outputs.ScreenFileResult.model_validate(file_res)
            assert validated_file.total == 2
            assert all(c.unit is None for c in validated_file.columns)
            assert codec.check(file_res)
        finally:
            await market.close()

    _run(main())


# ── #20 #2: autoUpdate setting read & pause ─────────────────────────────────

def test_auto_update_reads_platform_setting_and_pauses(tmp_path: Path):
    async def main():
        calls: list[tuple[str, str]] = []

        class FakePlatform:
            def __init__(self, val: bool):
                self.val = val

            async def setting(self, key: str, *, workspace: str):
                calls.append((key, workspace))
                return self.val

        class FakeCtx:
            def __init__(self, val: bool):
                self.platform = FakePlatform(val)

        ctx = FakeCtx(False)
        market = Market(ctx, tmp_path / "m", sources=[])
        try:
            assert await market.auto_update_enabled() is False
            assert calls[-1] == ("autoUpdate", "global")
            panel_ans = await market.panel.call({"op": "auto_update"})
            assert panel_ans == {"autoUpdate": False}
            assert await market.auto_update_once() == 0

            ctx.platform.val = True
            assert await market.auto_update_enabled() is True
            assert await market.panel.call({"op": "auto_update"}) == {"autoUpdate": True}
        finally:
            await market.close()

    _run(main())


# ── #20 #3: industry persistence + treemap + screener ───────────────────────

def test_identity_industry_persistence_treemap_and_screener(tmp_path: Path):
    async def main():
        market = Market(None, tmp_path / "m", sources=[])
        try:
            id_a = _seed_equity(market, "US", "NVDA", "NVIDIA", industry="Semiconductors", closes=[100.0, 105.0])
            id_b = _seed_equity(market, "US", "JPM", "JPMorgan", closes=[200.0, 202.0])
            # Store research classification fallback for JPM
            market.research.documents["classification"].write(id_b, {
                "source": "test",
                "fetchedAt": now_ns(),
                "revision": 1,
                "rows": [{"scheme": "GICS", "level": "industry", "code": "4010", "name": "Banks", "from": None, "until": None, "knownAt": str(now_ns())}],
            })

            # Instrument record itself MUST remain strictly compliant with extra="forbid"
            rec_a = market.identity.record(id_a)
            assert rec_a is not None
            assert "industry" not in rec_a
            m.Instrument.model_validate(rec_a)
            assert market.identity.industry(id_a) == "Semiconductors"

            # Overview treemap groups by real GICS sectors instead of collapsing into "Equities"
            ov = await market.board.overview({"market": "us"}, workspace_id="w1")
            group_names = {g["name"] for g in ov["mapGroups"]}
            assert "Information Technology" in group_names
            assert "Financials" in group_names
            assert "Equities" not in group_names

            # Screener industry predicate works
            scr = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "US"},
                "formula": "industry == 'Semiconductors'",
                "columns": ["industry"],
            })
            assert scr["total"] == 1
            sym_idx = [c["name"] for c in scr["columns"]].index("symbol")
            ind_idx = [c["name"] for c in scr["columns"]].index("industry")
            assert scr["rows"][0][sym_idx] == "NVDA"
            assert scr["rows"][0][ind_idx] == "Semiconductors"
        finally:
            await market.close()

    _run(main())


# ── #20 #3: runtime refresh wiring via local replay HTTP server ─────────────

def test_board_and_intel_runtime_refresh_wiring_local_replay(tmp_path: Path):
    async def main():
        payloads: dict[str, tuple[int, str, bytes]] = {
            "/cn_ind": (200, "application/json", json.dumps({
                "data": {"diff": [{"f12": "BK0475", "f14": "银行", "f2": 1000.0, "f3": 1.2, "f6": 5e9, "f104": 30, "f105": 5, "f128": "招商银行", "f140": "600036", "f141": 1, "f136": 2.1}]}
            }).encode()),
            "/cn_con": (200, "application/json", json.dumps({
                "data": {"diff": [{"f12": "BK0800", "f14": "人工智能", "f2": 1200.0, "f3": 2.5, "f6": 9e9, "f104": 80, "f105": 10}]}
            }).encode()),
            "/hk_list": (200, "application/json", json.dumps({
                "data": {"total": 1, "diff": [{"f12": "00700", "f14": "腾讯控股", "f2": 420.0, "f3": 1.8, "f6": 8e9, "f100": "软件服务"}]}
            }).encode()),
            "/zt_pool": (200, "application/json", json.dumps({
                "data": {"pool": [{"c": "600519", "m": 1, "n": "贵州茅台", "p": 1500000, "zdp": 10.0, "amount": 2e9, "lbc": 2, "hybk": "银行"}]}
            }).encode()),
            "/fin_summary": (200, "application/json", json.dumps({
                "result": {"data": [{"REPORT_DATE": "2025-09-30 00:00:00", "REPORT_DATE_NAME": "2025三季报", "TOTAL_OPERATE_INCOME": 120e9, "TOTAL_OPERATE_INCOME_YOY": 12.5, "PARENT_NETPROFIT": 60e9, "PARENT_NETPROFIT_YOY": 14.2, "NOTICE_DATE": "2025-10-28"}]}
            }).encode()),
            "/nasdaq": (200, "application/json", json.dumps({
                "data": {"rows": [{"symbol": "AAPL", "name": "Apple Inc.", "fiscalQuarterEnding": "Sep/2025", "epsForecast": "$1.60", "eps": "$1.68", "time": "time-after-hours"}]}
            }).encode()),
            "/ff": (200, "application/json", json.dumps([
                {"title": "US CPI y/y", "country": "USD", "date": datetime.now(UTC).isoformat(), "impact": "High", "forecast": "2.9%", "previous": "3.0%"}
            ]).encode()),
            "/wscn_cal": (200, "application/json", json.dumps({
                "data": {"items": [{"id": "w1", "title": "FOMC Rate Decision", "public_date": int(datetime.now(UTC).timestamp()), "importance": 3, "country_id": "US"}]}
            }).encode()),
            "/wscn_lives": (200, "application/json", json.dumps({
                "data": {"items": [{"id": "l1", "title": "Fed speaks on rates", "content_text": "Fed speaks on rates today.", "display_time": int(datetime.now(UTC).timestamp()), "score": 3}]}
            }).encode()),
            "/rss": (200, "application/xml", b"""<?xml version="1.0"?><rss version="2.0"><channel><item><title>Market wrap</title><guid>g1</guid><description>Stocks rose.</description></item></channel></rss>"""),
            "/hkex_map": (200, "application/json", json.dumps([{"c": "00700", "i": "12345"}]).encode()),
            "/hkex_search": (200, "application/json", json.dumps({
                "result": json.dumps([{"NEWS_ID": "hk1", "STOCK_CODE": "00700", "TITLE": "Interim Results", "DATE_TIME": "01/10/2025 18:00", "FILE_LINK": "/listedco/test.pdf"}])
            }).encode()),
        }

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                path = self.path.split("?", 1)[0]
                if path in payloads:
                    code, ctype, body = payloads[path]
                    self.send_response(code)
                    self.send_header("Content-Type", ctype)
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(503)
                    self.end_headers()

            def log_message(self, format, *args):
                return

        server = HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{port}"

        market = Market(None, tmp_path / "m", sources=[])
        try:
            cn_id = _seed_equity(market, "CN", "600519.SH", "贵州茅台", closes=[1500.0, 1650.0])
            hk_id = _seed_equity(market, "HK", "00700.HK", "腾讯控股", closes=[410.0, 420.0])
            _seed_equity(market, "US", "AAPL", "Apple", closes=[190.0, 195.0])

            market.board.cn_industry_url = f"{base_url}/cn_ind"
            market.board.cn_concept_url = f"{base_url}/cn_con"
            market.board.hk_snapshot_url = f"{base_url}/hk_list"
            market.board.cn_pool_urls = {"limit_up": f"{base_url}/zt_pool", "broken": f"{base_url}/broken_503", "limit_down": f"{base_url}/down_503"}
            market.board.fin_summary_url = f"{base_url}/fin_summary"

            market.intel.nasdaq_earnings_url = f"{base_url}/nasdaq"
            market.intel.forexfactory_url = f"{base_url}/ff"
            market.intel.wscn_calendar_url = f"{base_url}/wscn_cal"
            market.intel.wscn_lives_url = f"{base_url}/wscn_lives"
            market.intel.rss_urls = {"cnbc": f"{base_url}/rss"}
            market.intel.hkex_stock_list_url = f"{base_url}/hkex_map"
            market.intel.hkex_search_url = f"{base_url}/hkex_search"

            await market.board.refresh_cn_boards_if_stale(wait=True)
            await market.board.refresh_hk_snapshot_if_stale(wait=True)
            await market.board.refresh_cn_pools_if_stale(wait=True)
            assert len(market.board._cn_industries) == 1
            assert len(market.board._cn_concepts) == 1
            assert market.identity.industry(hk_id) == "软件服务"
            assert market.identity.industry(cn_id) == "银行"
            assert len(market.screener._pool_snapshots.get("limit_up", [])) == 1

            # Eastmoney financial summary fallback in instrument_detail
            detail = await market.board.instrument_detail({"instrumentId": cn_id})
            assert len(detail["financials"]) == 1
            assert detail["financials"][0]["revenue"] == 120e9

            # Intel calendar, flash/RSS, and HKEX filings refresh
            await market.intel.refresh_calendar_if_stale(wait=True)
            await market.intel.refresh_flashes_if_stale("en", wait=True)
            await market.intel.refresh_instrument_filings_if_stale(market.identity.record(hk_id), wait=True)
            assert market.intel.store.query(kinds=["earnings"], limit=10)
            assert market.intel.store.query(kinds=["macro", "central_bank"], limit=10)
            assert market.intel.store.query(kinds=["news"], limit=10)
            assert market.intel.store.query(kinds=["filing"], instrument_ids=[hk_id], limit=10)
        finally:
            await market.close()
            server.shutdown()
            server.server_close()

    _run(main())


# ── #20 #6 & #19 #3a: read_footprint 20k budget + CN sideKind="inferred" ───

def test_read_footprint_20k_budget_and_cn_inferred_side_kind(tmp_path: Path):
    async def main():
        market = Market(None, tmp_path / "m", sources=[])
        try:
            btc_id = _seed_crypto_perp(market, "binance", "BTC", closes=[60_000.0, 61_000.0])
            btc_rec = market.identity.record(btc_id)
            end_ns = now_ns()
            start_ns = end_ns - 24 * 3600 * NS
            # 1,440 1-minute bars × 3 trades/bar = 4,320 trades across a full 24h day
            t_list, p_list, s_list, side_list = [], [], [], []
            base_min = start_ns - (start_ns % (60 * NS)) + 60 * NS
            for m_idx in range(1440):
                bt = base_min + m_idx * 60 * NS
                if bt >= end_ns:
                    break
                for k in range(3):
                    t_list.append(bt + k * 5 * NS)
                    p_list.append(60_000.0 + k * 10.0)
                    s_list.append(1.5 + k * 0.5)
                    side_list.append(1 if k % 2 == 0 else -1)
            market.microstructure.write_trades(btc_rec, {
                "time": np.asarray(t_list, dtype=np.int64),
                "price": np.asarray(p_list, dtype=np.float64),
                "size": np.asarray(s_list, dtype=np.float64),
                "side": np.asarray(side_list, dtype=np.int8),
            }, source="binance")

            # Default call (start omitted) MUST fit under 20,000 chars and paginate cleanly
            res = await market.microstructure.read_footprint({
                "symbol": "binance:BTC/USDT:USDT",
                "timeframe": "1m",
                "priceStep": 10.0,
            })
            validated = outputs.FootprintResult.model_validate(res)
            wire_bytes = orjson.dumps(res)
            assert len(wire_bytes) < 20_000
            assert validated.total is not None and validated.total > 100
            assert len(validated.bars) > 0
            assert validated.nextCursor is not None

            # Follow nextCursor for earlier bars
            page2 = await market.microstructure.read_footprint({
                "symbol": "binance:BTC/USDT:USDT",
                "timeframe": "1m",
                "priceStep": 10.0,
                "cursor": validated.nextCursor,
            })
            assert len(orjson.dumps(page2)) < 20_000
            assert page2["bars"]
            assert int(page2["bars"][-1]["time"]) < int(res["bars"][0]["time"])

            # CN sideKind MUST be "inferred" (use explicit XSHG session window so test is wall-clock independent)
            assert normalize_trade_side("CN", "B") == (1, "inferred")
            assert normalize_trade_side("CN", "S") == (-1, "inferred")
            cn_id = _seed_equity(market, "CN", "600519.SH", "贵州茅台", closes=[1500.0, 1510.0])
            cn_rec = market.identity.record(cn_id)
            cn_base = 1_704_247_500 * NS  # 2024-01-03 02:05:00 UTC = 10:05 CST (XSHG morning session)
            market.microstructure.write_trades(cn_rec, {
                "time": np.asarray([cn_base + 5 * NS, cn_base + 15 * NS], dtype=np.int64),
                "price": np.asarray([1500.0, 1501.0], dtype=np.float64),
                "size": np.asarray([100.0, 200.0], dtype=np.float64),
                "side": np.asarray([1, -1], dtype=np.int8),
            }, source="tencent")
            cn_fp = await market.microstructure.read_footprint({
                "symbol": cn_id,
                "timeframe": "1m",
                "start": "2024-01-03T02:04:00Z",
                "end": "2024-01-03T02:07:00Z",
                "priceStep": 1.0,
            })
            assert cn_fp["sideKind"] == "inferred"
            assert cn_fp["bars"] and cn_fp["bars"][0]["sideKind"] == "inferred"
        finally:
            await market.close()

    _run(main())


# ── #19 #3b: footprint_session seeds forming bar & reconnects on MarketError ─

def test_footprint_session_seeds_forming_bar_and_reconnects(tmp_path: Path):
    async def main():
        now = now_ns()
        bucket_open = now - (now % (60 * NS))

        class FakeTradesSource:
            id = "binance"
            source_ids = ("binance",)
            descriptor = {"name": "Binance", "sourceIds": ["binance"], "kinds": ["trades"], "assetClasses": ["crypto"], "credentials": "none", "paid": False, "supports": ["live"]}
            key_configured = True

            def __init__(self):
                self.calls = 0
                self.settings: dict[str, Any] = {}

            async def load_secrets(self, source_id: str) -> None:
                return

            async def describe(self, source_id: str) -> dict:
                return {
                    "concurrency": 2,
                    "requestsPerMinute": 120,
                    "rows": [{
                        "scope": {"venues": ["binance"], "assetClasses": ["crypto"]},
                        "kind": "trades",
                        "live": "realtime",
                        "historyRole": "full",
                        "periods": [],
                    }],
                }

            async def live(self, source_id, target, kind, timeframe, price_basis, depth):
                self.calls += 1
                if self.calls == 1:
                    yield {"type": "subscribed"}
                    yield {"type": "trade", "id": "live-1", "time": bucket_open + 20 * NS, "price": 60_010.0, "size": 3.0, "side": "buy"}
                    raise MarketError("source_unavailable", "WS disconnected", source_id=source_id)
                yield {"type": "subscribed"}
                yield {"type": "trade", "id": "live-2", "time": bucket_open + 30 * NS, "price": 60_010.0, "size": 2.0, "side": "sell"}
                await asyncio.sleep(10)

            async def close(self) -> None:
                return

        fake_src = FakeTradesSource()
        market = Market(None, tmp_path / "m", sources=[fake_src])
        market.microstructure._reconnect_backoff = (0.01,)
        try:
            await market.registry.refresh("binance")
            btc_id = _seed_crypto_perp(market, "binance", "BTC", closes=[60_000.0])
            btc_rec = market.identity.record(btc_id)
            # Seed prior stored trade inside the current forming bucket
            market.microstructure.write_trades(btc_rec, {
                "time": np.asarray([bucket_open + 5 * NS], dtype=np.int64),
                "price": np.asarray([60_000.0], dtype=np.float64),
                "size": np.asarray([4.0], dtype=np.float64),
                "side": np.asarray([1], dtype=np.int8),
            }, source="binance")

            seen: list[dict[str, Any]] = []
            stream = market.microstructure.footprint_session({"instrument": btc_rec, "timeframe": "1m", "priceStep": 10.0})
            async for item in stream:
                seen.append(item)
                if len([x for x in seen if x["type"] == "bar"]) >= 2:
                    break
            await stream.aclose()

            bars_seen = [x["bar"] for x in seen if x["type"] == "bar"]
            statuses = [x for x in seen if x["type"] == "status"]
            # First live bar MUST include prior stored trade (4.0) + live-1 (3.0) = 7.0 (not wiped to 3.0!)
            assert bars_seen[0]["volume"] == pytest.approx(7.0)
            assert any(s.get("state") == "degraded" for s in statuses)
            # Second live bar after reconnect MUST retain 7.0 + live-2 (2.0) = 9.0!
            assert bars_seen[1]["volume"] == pytest.approx(9.0)
            assert fake_src.calls == 2
        finally:
            await market.close()

    _run(main())


# ── #19 #4: read_events synthesizes & enriches earnings from research ───────

def test_read_events_synthesizes_and_enriches_earnings_from_research(tmp_path: Path):
    async def main():
        market = Market(None, tmp_path / "m", sources=[])
        try:
            aapl_id = _seed_equity(market, "US", "AAPL", "Apple", closes=[220.0, 225.0])
            q3_24_end = int(datetime(2024, 9, 30, tzinfo=UTC).timestamp()) * NS
            q3_24_known = int(datetime(2024, 11, 1, tzinfo=UTC).timestamp()) * NS
            q3_25_end = int(datetime(2025, 9, 30, tzinfo=UTC).timestamp()) * NS
            q3_25_known = int(datetime(2025, 10, 30, tzinfo=UTC).timestamp()) * NS
            future_known = now_ns() + 30 * DAY_NS

            market.research.write_financials(aapl_id, {
                "source": "sec",
                "fetchedAt": now_ns(),
                "revision": 1,
                "rows": [
                    {"metric": "us-gaap:Revenues", "periodEnd": str(q3_24_end), "periodKind": "FQ", "value": 90e9, "currency": "USD", "knownAt": str(q3_24_known)},
                    {"metric": "us-gaap:NetIncomeLoss", "periodEnd": str(q3_24_end), "periodKind": "FQ", "value": 20e9, "currency": "USD", "knownAt": str(q3_24_known)},
                    {"metric": "us-gaap:Revenues", "periodEnd": str(q3_25_end), "periodKind": "FQ", "value": 99e9, "currency": "USD", "knownAt": str(q3_25_known)},
                    {"metric": "us-gaap:NetIncomeLoss", "periodEnd": str(q3_25_end), "periodKind": "FQ", "value": 24e9, "currency": "USD", "knownAt": str(q3_25_known)},
                    # Future knownAt row MUST NOT leak
                    {"metric": "us-gaap:Revenues", "periodEnd": str(q3_25_end), "periodKind": "FQ", "value": 999e9, "currency": "USD", "knownAt": str(future_known)},
                ],
            })
            market.research.documents["earnings_dates"].write(aapl_id, {
                "source": "yahoo",
                "fetchedAt": now_ns(),
                "revision": 1,
                "rows": [{"date": str(q3_25_known), "epsEstimate": 1.60, "epsActual": 1.72, "knownAt": str(q3_25_known)}],
            })

            page = await market.intel.read_events({
                "instrumentId": aapl_id,
                "kinds": ["earnings"],
                "start": "2025-10-01",
                "end": "2025-11-15",
            })
            validated = outputs.EventsPage.model_validate(page)
            assert validated.total == 1
            ev = validated.events[0]
            assert ev.mark == "E"
            assert ev.details["epsActual"] == 1.72
            assert ev.details["epsEstimate"] == 1.60
            assert ev.details["revenue"] == pytest.approx(99e9)
            assert ev.details["revenueYoY"] == pytest.approx(10.0)
            assert ev.details["netIncome"] == pytest.approx(24e9)
            assert ev.details["netIncomeYoY"] == pytest.approx(20.0)
            assert ev.details["currency"] == "USD"
        finally:
            await market.close()

    _run(main())


# ── #19 #5, #6, #7a-e: Screener & MergedStore edge-case fixes ───────────────

def test_screener_cache_intraday_projection_sortby_stitch_and_validation(tmp_path: Path):
    async def main():
        market = Market(None, tmp_path / "m", sources=[])
        try:
            id_a = _seed_equity(market, "US", "AAA", "Alpha", closes=[10.0, 12.0, 15.0], volumes=[1000.0, 1000.0, 1000.0])
            id_b = _seed_equity(market, "US", "BBB", "Beta", closes=[50.0, 52.0, 55.0], volumes=[1000.0, 1000.0, 1000.0])
            id_c = _seed_equity(market, "US", "CCC", "Gamma", closes=[20.0, 21.0, 22.0], volumes=[1000.0, 1000.0, 0.0])  # halted!
            id_d = _seed_equity(market, "US", "DDD", "Delta", closes=[5.0, 4.0, 3.0], volumes=[1000.0, 1000.0, 1000.0])

            # Write financials for PIT + cache collision + sortBy omitted-from-columns tests
            k_ns = int(datetime(2025, 1, 1, tzinfo=UTC).timestamp()) * NS
            for iid, pe_val in ((id_a, 30.0), (id_b, 10.0), (id_c, 20.0), (id_d, 50.0)):
                market.research.write_financials(iid, {
                    "source": "test", "fetchedAt": now_ns(), "revision": 1,
                    "rows": [{"metric": "pe", "periodEnd": str(k_ns), "periodKind": "FQ", "value": pe_val, "knownAt": str(k_ns)}],
                })

            # #5: Two 3-symbol scopes sharing first (AAA) and last (CCC) must NOT collide in _bar_cache or _fin_cache
            r1 = await market.screener.run({
                "mode": "formula", "scope": {"kind": "instruments", "symbols": [id_a, id_b, id_c]},
                "formula": "close > 40 and pe < 15",
            })
            r2 = await market.screener.run({
                "mode": "formula", "scope": {"kind": "instruments", "symbols": [id_a, id_d, id_c]},
                "formula": "close > 40 and pe < 15",
            })
            assert r1["total"] == 1
            assert r2["total"] == 0

            # #6: Intraday timeframe reads stored 15m bars instead of 1d bars
            key_15m = SeriesKey(id_a, "ohlcv", "last", "regular", "15m")
            market.store.write(key_15m, _daily_bars("2025-01-05", [99.0, 101.0, 105.0], step_ns=15 * 60 * NS), source="test")
            r_15m = await market.screener.run({
                "mode": "formula", "scope": {"kind": "instruments", "symbols": [id_a]},
                "timeframe": "15m", "formula": "close > 100",
            })
            assert r_15m["total"] == 1
            r_1d = await market.screener.run({
                "mode": "formula", "scope": {"kind": "instruments", "symbols": [id_a]},
                "timeframe": "1d", "formula": "close > 100",
            })
            assert r_1d["total"] == 0

            # #7a: not halted filters out volume == 0 even when formula doesn't mention volume
            r_halt = await market.screener.run({
                "mode": "formula", "scope": {"kind": "market", "market": "US"},
                "formula": "close >= highest(close, 2) and not halted",
            })
            matched_syms = {row[0] for row in r_halt["rows"]}
            assert "CCC" not in matched_syms
            assert "AAA" in matched_syms and "BBB" in matched_syms
            vol_idx = [c["name"] for c in r_halt["columns"]].index("volume")
            to_idx = [c["name"] for c in r_halt["columns"]].index("turnover")
            assert all(row[vol_idx] is not None and row[to_idx] is not None for row in r_halt["rows"])

            # #7b: sortBy="pe" works even when "pe" is NOT in columns
            r_sorted = await market.screener.run({
                "mode": "formula", "scope": {"kind": "market", "market": "US"},
                "formula": "close > 0", "sortBy": "pe", "sortDir": "asc",
            })
            assert [row[0] for row in r_sorted["rows"]] == ["BBB", "CCC", "AAA", "DDD"]

            # #7c: _stitch_live_quotes reads q["asOf"] (ns string)
            future_ts = str(now_ns() + DAY_NS)
            r_stitch = await market.screener.run({
                "mode": "formula", "scope": {"kind": "instruments", "symbols": [id_d]},
                "formula": "close > 50",
                "liveQuotes": {id_d: {"price": 75.0, "asOf": future_ts}},
            })
            assert r_stitch["total"] == 1

            # #7d: screens AnnAssign validation + screenId path traversal sanitization
            with pytest.raises(ContractError):
                parse_script_header("SCREEN: dict = {'lookback_days': 99999}\ndef screen(m): return []\n")
            with pytest.raises(ContractError):
                market.screens.script_file("../escape")

            # #7d: screener_worker _normalize_result bool handling
            bdir = tmp_path / "bundle"
            bdir.mkdir()
            np.save(bdir / "lengths.npy", np.asarray([1, 1], dtype=np.int32))
            (bdir / "meta.json").write_text(json.dumps({
                "instrumentIds": [id_a, id_b], "symbols": ["AAA", "BBB"], "names": ["A", "B"],
                "venues": ["US", "US"], "industries": ["", ""], "cols": 1,
            }))
            mv = MarketView(bdir)
            assert _normalize_result([False, True], mv)[0] == [id_b]
            with pytest.raises(TypeError):
                _normalize_result([True], mv)

            # #7e: SeriesStore.replace & SeriesStore.move invalidate MergedStore
            cur_year = datetime.now(UTC).year
            prev_year = cur_year - 1
            market.merged.ensure_synced()
            key_a = SeriesKey(id_a, "ohlcv", "last", "regular", "1d")
            # Replace id_a with prev_year bars only -> cur_year.parquet must drop id_a
            market.store.replace(key_a, _daily_bars(f"{prev_year}-06-01", [11.0, 12.0]), [], "test")
            market.merged.ensure_synced()
            tbl_cur = pq.read_table(market.merged.daily_dir / f"{cur_year}.parquet")
            assert id_a not in set(tbl_cur["instrumentId"].to_pylist())
            # Move id_b -> id_a -> id_b must disappear from cur_year.parquet and id_a must appear
            key_b = SeriesKey(id_b, "ohlcv", "last", "regular", "1d")
            market.store.move(key_b, key_a)
            market.merged.ensure_synced()
            tbl_cur_after = pq.read_table(market.merged.daily_dir / f"{cur_year}.parquet")
            ids_cur = set(tbl_cur_after["instrumentId"].to_pylist())
            assert id_b not in ids_cur
            assert id_a in ids_cur
        finally:
            await market.close()

    _run(main())


# ── #20 #7, #8, #9 & #19 #8a, #8b: Crypto OI/Funding, Events 48h, Board & Watchlists ─

def test_crypto_funding_oi_events_48h_board_and_watchlist_metrics(tmp_path: Path):
    async def main():
        market = Market(None, tmp_path / "m", sources=[])
        try:
            sol_id = _seed_crypto_perp(market, "bybit", "SOL", closes=[90.0, 94.4], rate=0.0001, interval_h=1.0,
                                       oi_base=5_000.0, oi_quote=472_000_000.0)
            _seed_crypto_perp(market, "bybit", "BTC", closes=[60_000.0, 59_000.0], rate=0.0002, interval_h=8.0,
                              oi_base=10_000.0, oi_quote=590_000_000.0)

            # Detail prefers USD valueQuote OI
            det = await market.board.instrument_detail({"instrumentId": sol_id})
            assert det["instrument"]["oi"] == pytest.approx(472_000_000.0)
            assert det["instrument"]["oiUsd"] is True
            assert det["instrument"]["funding8h"] == pytest.approx(0.08)

            # Screener populates funding_8h & oi from stored series
            scr = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "crypto", "marketType": "swap", "venue": "bybit"},
                "formula": "funding_8h > 0 and oi > 1000000",
                "sortBy": "oi",
            })
            assert scr["total"] == 2
            cols = [c["name"] for c in scr["columns"]]
            assert scr["rows"][0][cols.index("oi")] == pytest.approx(590_000_000.0)
            assert scr["rows"][1][cols.index("funding_8h")] == pytest.approx(0.08)

            # Crypto Overview returns real funding, openInterest, capMapGroups, and filters losers strictly < 0
            ov_cr = await market.board.overview({"market": "crypto", "scope": "perp", "venue": "bybit"}, workspace_id="w1")
            assert len(ov_cr["funding"]) == 2
            assert len(ov_cr["openInterest"]) == 2
            assert len(ov_cr["capMapGroups"]) > 0
            assert all(r["pct"] < 0 for r in ov_cr["movers"]["losers"])
            assert all(r["pct"] > 0 for r in ov_cr["movers"]["gainers"])

            # CN Overview marginTop + losers < 0
            cn1 = _seed_equity(market, "CN", "600519.SH", "贵州茅台", industry="白酒", closes=[1500.0, 1550.0])
            market.screener.set_margin_snapshot([{"instrumentId": cn1, "financingNetBuy": 5.5e8, "financingBalance": 1.2e10}])
            ov_cn = await market.board.overview({"market": "a-shares"}, workspace_id="w1")
            assert ov_cn["movers"]["losers"] == []  # positive stock must NOT pad losers!
            assert len(ov_cn["marginTop"]) == 1
            assert ov_cn["marginTop"][0]["financingNetBuy"] == pytest.approx(5.5e8)

            # Events 48h window filtering
            now_dt = datetime.now(UTC)
            old_ns = int((now_dt - timedelta(days=7)).timestamp()) * NS
            in_win_ns = int((now_dt + timedelta(hours=4)).timestamp()) * NS
            market.intel.store.upsert_many([
                {"kind": "macro", "provider": "forexfactory", "externalId": "old", "title": "Old CPI", "importance": 3, "eventTimeNs": old_ns},
                {"kind": "macro", "provider": "forexfactory", "externalId": "now", "title": "Today CPI", "importance": 3, "eventTimeNs": in_win_ns},
            ])
            ev_view = await market.board.events_view({
                "language": "en",
                "start": (now_dt - timedelta(hours=1)).isoformat(),
                "end": (now_dt + timedelta(hours=47)).isoformat(),
            }, workspace_id="w1")
            cal_titles = [e["title"] for e in ev_view["calendar"]]
            assert "Today CPI" in cal_titles
            assert "Old CPI" not in cal_titles

            # board_list_rows supports preset, saved screen, and watchlist
            wl = market.watchlists.create("w1", "Tech", [{"id": "s1", "name": "Core", "members": [{"instrument": market.identity.record(cn1)}]}])
            wl_rows = await market.board.list_rows({"listId": wl["id"]}, workspace_id="w1")
            assert len(wl_rows["rows"]) == 1
            preset_rows = await market.board.list_rows({"listId": "preset:crypto_oi"}, workspace_id="w1")
            assert len(preset_rows["rows"]) == 2

            # board_watchlist_metrics populates Performance & Fundamentals
            id_perf = _seed_equity(market, "US", "AAPL", "Apple", closes=[100.0 + i for i in range(30)])
            market.research.write_financials(id_perf, {
                "source": "test", "fetchedAt": now_ns(), "revision": 1,
                "rows": [
                    {"metric": "pe", "periodEnd": str(now_ns()), "periodKind": "FQ", "value": 28.5, "knownAt": str(now_ns())},
                    {"metric": "pb", "periodEnd": str(now_ns()), "periodKind": "FQ", "value": 42.1, "knownAt": str(now_ns())},
                    {"metric": "roe", "periodEnd": str(now_ns()), "periodKind": "FQ", "value": 145.0, "knownAt": str(now_ns())},
                ],
            })
            met = await market.board.watchlist_metrics({"instrumentIds": [id_perf]})
            m_aapl = met["metrics"][id_perf]
            assert m_aapl["p5"] is not None
            assert m_aapl["p1m"] is not None
            assert m_aapl["pe"] == pytest.approx(28.5)
            assert m_aapl["pb"] == pytest.approx(42.1)
            assert m_aapl["roe"] == pytest.approx(145.0)
        finally:
            await market.close()

    _run(main())


# ── #20 #9: entry.upgrade_member_dates handles missing "source" ─────────────

def test_upgrade_member_dates_handles_missing_source(tmp_path: Path):
    async def main():
        data_dir = tmp_path / "data"
        members = DocumentStore(data_dir / "research", "members")
        members.write("idx_no_source", {"rows": [{"code": "AAPL", "from": "100", "until": None}]})

        class FakePlatform:
            async def storage(self):
                return {"dataDir": str(data_dir)}

        class FakeCtx:
            platform = FakePlatform()

        # Must NOT raise KeyError: 'source'
        await upgrade_member_dates(FakeCtx())

    _run(main())
