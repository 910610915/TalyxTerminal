"""Market data sources, precious metals, HKEX spread tables, priceBasis, billing guards,
MT5 worker/quotes/timezone/search, CN Sina/Tencent/Eastmoney, Tardis/Gate/funding, and jobs."""

from __future__ import annotations

import asyncio
import gzip
import io
import json
import lzma
import struct
import threading
import zipfile
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import numpy as np
import openpyxl
import pyarrow.parquet as pq
import pytest
from talyx_sdk import i18n as sdk_i18n

from modules.market.backend import bars, calendars
from modules.market.backend.app import Market
from modules.market.backend.board_global import _daily_date_text
from modules.market.backend.common import DAY_NS, NS, MarketError, now_ns
from modules.market.backend.entry import purge_legacy_yfinance_precious_series
from modules.market.backend.microstructure import (
    bin_order_book,
    build_footprint_bars,
    normalize_trade_side,
)
from modules.market.backend.models import (
    CfdExecutionMaterial,
    DataCoverageOutput,
    DataKindRef,
    Problem,
    Remedy,
)
from modules.market.backend.panel import _dedup_display_coverage, dataset_of
from modules.market.backend.routing import FREE_BILLING
from modules.market.backend.sources.base import History, Source, Target, coverage, row
from modules.market.backend.sources.crypto import (
    FUNDING_VENUES,
    extract_funding_interval_hours,
    extract_funding_rate,
    normalize_funding_8h,
)
from modules.market.backend.sources.databento import DatabentoSource
from modules.market.backend.sources.eastmoney import (
    EastmoneySource,
    parse_dragon_tiger,
    parse_margin,
    summarize_lhb_seats,
)
from modules.market.backend.sources.gate_files import parse_gate_orderbook_gz
from modules.market.backend.sources.hkex import parse as parse_hkex_xlsx
from modules.market.backend.sources.mt5 import (
    TICK_FLAG_BUY,
    Mt5Source,
    _off_error,
    infer_server_timezone,
    symbol_to_cfd_material,
)
from modules.market.backend.sources.mt5_worker import _WorkerState
from modules.market.backend.sources.precious import (
    PRECIOUS_LISTINGS,
    DukascopySource,
    combine_bid_ask_candles,
    decode_bi5_candles,
    parse_swissquote_bbo,
)
from modules.market.backend.sources.sina import SinaSource, parse_sina_daily
from modules.market.backend.sources.tardis import (
    TardisSource,
    parse_binance_agg_trades_csv,
    parse_tardis_trades_csv,
)
from modules.market.backend.sources.tencent import (
    _volume_multiplier,
    parse_tencent_quotes,
    parse_tencent_ticks,
)
from modules.market.backend.store import SeriesKey
from modules.market.backend.terms import cn_limit_pct, cn_price_limits, tick


class _LocalHTTPServer:
    def __init__(self, handler_fn):
        self._handler_fn = handler_fn
        parent = self

        class _H(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                status, ctype, body = parent._handler_fn(self.path)
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):  # noqa: A002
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

# ── #2: launch_source contract + Problem.remedy ─────────────────────────────


def test_launch_source_contract_and_problem_remedy():
    contract = json.loads(Path("modules/market/public/contract.json").read_text(encoding="utf-8"))
    action = contract["actions"]["launch_source"]
    assert action["callers"] == ["user"]
    assert "ai" not in action["callers"]
    assert "external" in action["effects"]

    p1 = Problem(
        code="local_program_off",
        message="Program is off",
        sourceId="mt5",
        status=None,
        retryAt=None,
        remedy=Remedy(label="Start Program", action="market.launch_source", input={"source": "mt5"}),
    )
    assert p1.code == "local_program_off"
    assert p1.remedy is not None and p1.remedy.action == "market.launch_source"

    p2 = Problem(
        code="payment_required",
        message="Needs paid confirmation",
        sourceId="databento",
        status=None,
        retryAt=None,
        remedy=Remedy(label="Estimate cost", action="market.estimate_fetch", input={"source": "databento"}),
    )
    assert p2.code == "payment_required"

    err = MarketError(
        "local_program_off",
        "Program not running",
        remedy={"label": "Start", "action": "market.launch_source", "input": {"source": "demo"}},
    )
    prob = err.problem()
    assert prob["code"] == "local_program_off"
    assert prob["remedy"]["action"] == "market.launch_source"


def test_launch_source_rejects_non_local_source(tmp_path):
    async def run():
        market = Market(None, tmp_path / "m")
        with pytest.raises(MarketError) as exc:
            await market.launch_source("yfinance")
        assert exc.value.code == "unsupported"
    asyncio.run(run())



# ── #5: FX:XAUUSD / FX:XAGUSD precious metals, Dukascopy .bi5, Swissquote, legacy migration


def test_fx_24_5_calendar_ny_17_rollover():
    # Sunday 2026-11-01 22:00 UTC = 17:00 EST (after US DST ended on 2026-11-01 02:00 EDT) -> Monday trading day 2026-11-02
    sun_open = int(datetime(2026, 11, 1, 22, 0, tzinfo=UTC).timestamp() * 1_000_000_000)
    assert str(calendars.trading_day("FX_24_5", np.asarray([sun_open], dtype=np.int64))[0]) == "2026-11-02"
    # Friday 2026-11-06 21:59 UTC = 16:59 EST -> still Friday 2026-11-06
    fri_before_close = int(datetime(2026, 11, 6, 21, 59, tzinfo=UTC).timestamp() * 1_000_000_000)
    assert str(calendars.trading_day("FX_24_5", np.asarray([fri_before_close], dtype=np.int64))[0]) == "2026-11-06"


def test_dukascopy_bi5_mid_and_weekend_zero_volume_filter():
    # 2026-11-01 is Sunday: 21:59 UTC is weekend (vol=0 -> dropped), 22:00 UTC is active (vol>0 -> kept)
    # Build two 1-minute records: sec=0 (vol=0.0 -> filtered on weekend) and sec=60 (vol=5.0 -> kept)
    # Using Saturday 2026-11-07 12:00 UTC (pure weekend) with vol=0 vs Monday 2026-11-02 12:00 UTC
    bid_rec = struct.pack(">5If", 0, 2700000, 2700500, 2699500, 2701000, 12.5)
    ask_rec = struct.pack(">5If", 0, 2700200, 2700700, 2699700, 2701200, 10.0)
    bid_zero = struct.pack(">5If", 0, 2700000, 2700000, 2700000, 2700000, 0.0)
    ask_zero = struct.pack(">5If", 0, 2700200, 2700200, 2700200, 2700200, 0.0)

    sat_ns = int(datetime(2026, 11, 7, 12, 0, tzinfo=UTC).timestamp() * 1_000_000_000)
    out_sat = combine_bid_ask_candles(
        decode_bi5_candles(lzma.compress(bid_zero), sat_ns, point_scale=1000.0),
        decode_bi5_candles(lzma.compress(ask_zero), sat_ns, point_scale=1000.0),
        60_000_000_000,
    )
    assert len(out_sat["time"]) == 0  # weekend vol==0 ghost bar filtered

    mon_ns = int(datetime(2026, 11, 2, 12, 0, tzinfo=UTC).timestamp() * 1_000_000_000)
    out_mon = combine_bid_ask_candles(
        decode_bi5_candles(lzma.compress(bid_rec), mon_ns, point_scale=1000.0),
        decode_bi5_candles(lzma.compress(ask_rec), mon_ns, point_scale=1000.0),
        60_000_000_000,
    )
    assert len(out_mon["time"]) == 1
    assert out_mon["open"][0] == pytest.approx(2700.1)
    assert out_mon["close"][0] == pytest.approx(2700.6)
    assert out_mon["low"][0] == pytest.approx(2699.6)
    assert out_mon["high"][0] == pytest.approx(2701.1)


def test_swissquote_bbo_parser():
    payload = [
        {"topo": {"platform": "MT4"}, "spreadProfilePrices": [
            {"spreadProfile": "standard", "bid": 2650.10, "ask": 2650.40},
            {"spreadProfile": "prime", "bid": 2650.15, "ask": 2650.35},
        ], "ts": 1762000000000}
    ]
    q = parse_swissquote_bbo(payload)
    assert q["bid"] == pytest.approx(2650.15)
    assert q["ask"] == pytest.approx(2650.35)
    assert q["mid"] == pytest.approx(2650.25)


def test_legacy_xauusd_migration_offline_read_and_auto_clear_before_dukascopy(tmp_path):
    async def run():
        market = Market(None, tmp_path / "m")
        await market.start(load_catalogs=False)
        # Simulate legacy v0.2.282 (FX, XAUUSD=X) record with existing yfinance chunks
        legacy_id = market.identity.upsert_listings(
            "FX",
            [{"code": "XAUUSD=X", "name": "Gold Futures Legacy", "assetClass": "commodity", "sourceKey": "XAUUSD=X"}],
            source="yahoo",
        )[0]
        # Re-run built-in precious metal seeder (as happens on upgrade)
        market.identity.seed_builtin_precious_metals()
        rec = market.identity.record(legacy_id)
        assert rec is not None
        assert rec["instrumentId"] == legacy_id  # preserved vi2_* id
        assert rec["symbol"] == "XAUUSD"
        assert rec["assetClass"] == "precious_metal"
        assert rec["calendarId"] == "FX_24_5"
        from vocabulary.instruments import MarketInstrument, ohlcv_series
        s = ohlcv_series(MarketInstrument.from_wire(rec), "1d")
        assert s.sessionScope == "continuous"
        # Alias XAUUSD=X still resolves to the same instrument
        resolved = market.identity.find_code("FX", "XAUUSD=X")
        assert resolved == legacy_id

        # Write old yfinance daily chunk to SeriesStore
        key = SeriesKey(legacy_id, "ohlcv", "last", "continuous", "1d")
        t0 = int(datetime(2026, 1, 5, 0, 0, tzinfo=UTC).timestamp() * 1_000_000_000)
        old_cols = {
            "time": np.asarray([t0], dtype=np.int64),
            "close_time": np.asarray([t0 + 86400_000_000_000], dtype=np.int64),
            "open": np.asarray([2600.0]), "high": np.asarray([2610.0]),
            "low": np.asarray([2590.0]), "close": np.asarray([2605.0]), "volume": np.asarray([100.0]),
        }
        market.store.write(key, old_cols, fetched=[(t0, t0 + 86400_000_000_000)], source="yfinance")
        # Offline read before dukascopy write still reads the old yfinance chunk cleanly
        offline = market.store.read(key, None, None)
        assert len(offline["time"]) == 1 and offline["close"][0] == pytest.approx(2605.0)

        # v8 migration idempotently purges legacy yfinance precious-metal caches so Dukascopy serves cleanly without runtime hooks
        removed = purge_legacy_yfinance_precious_series(market.root, market.store)
        assert removed == 1
        assert purge_legacy_yfinance_precious_series(market.root, market.store) == 0

        t1 = int(datetime(2026, 1, 6, 0, 0, tzinfo=UTC).timestamp() * 1_000_000_000)
        new_cols = {
            "time": np.asarray([t1], dtype=np.int64),
            "close_time": np.asarray([t1 + 86400_000_000_000], dtype=np.int64),
            "open": np.asarray([2615.0]), "high": np.asarray([2625.0]),
            "low": np.asarray([2610.0]), "close": np.asarray([2620.0]), "volume": np.asarray([50.0]),
        }
        plan = market.data.plan(rec, s, None)
        assert plan.source_id == "dukascopy"
        market.data._store_answer(plan, History(columns=new_cols), t1, t1 + 86400_000_000_000, 1)
        ptr = market.store.pointer(key)
        assert ptr["source"] == "dukascopy"
        after = market.store.read(key, None, None)
        assert after["time"].tolist() == [t1]  # old yahoo row was cleared cleanly

        # Search ranks public FX:XAUUSD ahead of mt5:<server>:XAUUSD
        market.identity.upsert_listings(
            "mt5:DemoServer",
            [{"code": "XAUUSD", "name": "Gold vs US Dollar", "assetClass": "precious_metal", "sourceKey": "DemoServer:XAUUSD"}],
            source="mt5",
        )
        results = market.identity.search("XAUUSD", limit=10)
        assert len(results) >= 2 and results[0]["instrument"]["venueId"] == "FX" and results[0]["instrument"]["symbol"] == "XAUUSD"
        # English canonical names and Chinese alias search ("黄金"/"白银")
        names_by_code = {item["code"]: item["name"] for item in PRECIOUS_LISTINGS}
        assert names_by_code["XAUUSD"] == "Gold Spot (XAU/USD)" and names_by_code["XAGUSD"] == "Silver Spot (XAG/USD)"
        assert any(h["instrument"]["symbol"] == "XAUUSD" for h in market.identity.search("黄金", limit=10))
        assert any(h["instrument"]["symbol"] == "XAGUSD" for h in market.identity.search("白银", limit=10))
        await market.close()
    asyncio.run(run())


# ── #7b: HKEX 3-phase & Part B / Part D ETP spread tables ──────────────────


def test_hkex_xlsx_reset_dimensions_and_spread_tables(tmp_path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["List of Securities"])
    ws.append(["Updated: 01/01/2026"])
    ws.append(["Stock Code", "Name of Securities", "Category", "Sub-Category", "Board Lot",
               "C5", "C6", "C7", "C8", "C9", "C10", "C11", "C12", "C13", "C14", "Spread Table"])
    ws.append(["00700", "TENCENT", "Equity", "Main Board", "100",
               "", "", "", "", "", "", "", "", "", "", "01"])
    ws.append(["02800", "TRACKER FUND", "Exchange Traded Products", "ETF", "500",
               "", "", "", "", "", "", "", "", "", "", "05"])
    ws.append(["04200", "HK GOVT BOND", "Equity", "Main Board", "100",
               "", "", "", "", "", "", "", "", "", "", "03"])
    path = tmp_path / "ListOfSecurities.xlsx"
    wb.save(path)
    _listings, parsed = parse_hkex_xlsx(path.read_bytes())
    lots = parsed["listings"]
    assert lots["00700.HK"]["spreadTable"] == "01"
    assert lots["02800.HK"]["spreadTable"] == "05"
    assert lots["04200.HK"]["spreadTable"] == "03"

    # Part A 3-phase date rules
    assert tick("HK", 15.0, "2025-08-01", "01") == Decimal("0.02")   # pre-Phase 1
    assert tick("HK", 15.0, "2025-08-05", "01") == Decimal("0.01")   # Phase 1 (from 2025-08-04)
    assert tick("HK", 5.0, "2025-08-05", "01") == Decimal("0.01")    # before Phase 2
    assert tick("HK", 5.0, "2026-08-04", "01") == Decimal("0.005")   # Phase 2 (from 2026-08-03)
    # Part B (03): flat 0.05
    assert tick("HK", 99.5, "2026-01-01", "03") == Decimal("0.05")
    # Part D (05 ETP): from 2020-06-01 -> 25.0 HKD uses 0.02; before 2020-06-01 falls back to pre-Phase 1 Part A (0.05)
    assert tick("HK", 25.0, "2026-01-01", "05") == Decimal("0.02")
    assert tick("HK", 25.0, "2020-05-01", "05") == Decimal("0.05")


# ── #8: priceBasis 4 fixes ──────────────────────────────────────────────────


def test_price_basis_premium_and_coverage_dimension(tmp_path):
    async def run():
        ref = DataKindRef(kind="bars", timeframe="1d", priceBasis="premium")
        assert ref.priceBasis == "premium"

        market = Market(None, tmp_path / "m")
        await market.start(load_catalogs=False)
        from vocabulary.instruments import MarketInstrument
        rec = MarketInstrument(
            identityVersion=1, venueId="binance",
            symbol="BTC/USDT:USDT", displaySymbol="BTC/USDT:USDT", assetClass="crypto",
            marketType="swap", calendarId="24_7", base="BTC", quote="USDT", settle="USDT",
            contractOrientation="linear",
        ).to_dict()
        market.identity.upsert_contracts("binance", [rec])
        t0 = int(datetime(2026, 1, 5, 0, 0, tzinfo=UTC).timestamp() * 1_000_000_000)
        cols = {
            "time": np.asarray([t0], dtype=np.int64),
            "close_time": np.asarray([t0 + 86400_000_000_000], dtype=np.int64),
            "open": np.asarray([100.0]), "high": np.asarray([101.0]),
            "low": np.asarray([99.0]), "close": np.asarray([100.5]), "volume": np.asarray([10.0]),
        }
        for basis in ("last", "mark", "index", "premium"):
            key = SeriesKey(rec["instrumentId"], "ohlcv", basis, "continuous", "1d")
            market.store.write(key, cols, fetched=[(t0, t0 + 86400_000_000_000)], source="binance")

        items = market.data.coverage_items(rec)
        stored_bases = {s["priceBasis"] for s in items}
        assert stored_bases == {"last", "mark", "index", "premium"}
        # Check crypto source coverage lists priceBases on derivative bars rows
        binance_details = market.admin.details("binance")
        perp_bar_rows = [
            r for r in binance_details["coverage"]["rows"]
            if r["kind"] == "bars" and "swap" in (r["scope"].get("marketTypes") or [])
        ]
        assert perp_bar_rows and "mark" in (perp_bar_rows[0].get("priceBases") or [])

        # Panel dataset_of / library_view isolates priceBasis, _dedup_display_coverage keeps multi-basis rows, DataCoverageOutput validates
        assert dataset_of({"venue": "binance", "kind": "ohlcv", "timeframe": "1h", "priceBasis": "last"}) == "binance|ohlcv|1h"
        assert dataset_of({"venue": "binance", "kind": "ohlcv", "timeframe": "1h", "priceBasis": "mark"}) == "binance|ohlcv|1h|mark"
        assert dataset_of({"venue": "binance", "kind": "ohlcv", "timeframe": "1h", "priceBasis": "index"}) == "binance|ohlcv|1h|index"
        by_id = {d["id"]: d for d in market.panel.library_view()["datasets"]}
        assert {"binance|ohlcv|1d", "binance|ohlcv|1d|mark", "binance|ohlcv|1d|index"} <= set(by_id)
        assert by_id["binance|ohlcv|1d|mark"]["priceBasis"] == "mark"

        deduped = _dedup_display_coverage([
            {"scope": {"venues": ["bitget"], "marketTypes": ["spot"]}, "kind": "bars", "periods": [{"timeframe": "1m", "depth": "P30D"}], "historyRole": "bulk", "live": "realtime", "priceBases": ["last"]},
            {"scope": {"venues": ["bitget"], "marketTypes": ["swap", "future", "option"]}, "kind": "bars", "periods": [{"timeframe": "1m", "depth": "P30D"}], "historyRole": "bulk", "live": "realtime", "priceBases": ["last", "mark", "index"]},
        ])
        assert [r["priceBases"] for r in deduped] == [["last"], ["last", "mark", "index"]]

        validated = DataCoverageOutput.model_validate(await market.data.coverage({"instrument": rec}))
        ohlcv_1d = [it for it in validated.items if it.capability == "ohlcv" and it.timeframe == "1d"]
        assert ohlcv_1d and ohlcv_1d[0].priceBasis == "last" and "mark" in (ohlcv_1d[0].available.priceBases or [])
        ohlcv_1s = [it for it in validated.items if it.capability == "ohlcv" and it.timeframe == "1s"]
        assert ohlcv_1s and ohlcv_1s[0].available.priceBases == ["last"]
        await market.close()
    asyncio.run(run())


# ── #11: Databento free/paid billing, estimate_fetch, 429 pause, autoUpdate ─


def test_databento_free_guard_and_free_probe_and_estimate(tmp_path):
    async def run():
        market = Market(None, tmp_path / "m")
        db_src: DatabentoSource = market.registry.entry("databento").source
        await db_src.configure("databento", {"apiKey": "db-fake-key-for-test"})
        market.registry.entries["databento"].enabled = True

        calls: list[str] = []

        async def fake_request(source_id, url, **kwargs):
            calls.append(url)
            if "metadata.list_datasets" in url:
                return 200, b'["XNAS.ITCH", "GLBX.MDP3"]', {}
            if "metadata.get_cost" in url:
                return 200, b"0.42", {}
            raise AssertionError(f"Paid endpoint MUST NOT be called in free mode: {url}")

        market.egress.request = fake_request

        # 1. write_source(test) / probe() calls ONLY metadata.list_datasets (0 paid requests)
        probe_res = await db_src.probe("databento")
        assert isinstance(probe_res, list) and "XNAS.ITCH" in probe_res
        assert all("metadata.list_datasets" in u for u in calls)

        # 2. estimate_cost calls ONLY metadata.get_cost
        rec = market.identity.upsert_listings(
            "US", [{"code": "AAPL", "name": "Apple", "assetClass": "equity", "sourceKey": "AAPL"}], source="sec"
        )[0]
        inst = market.identity.record(rec)
        t_start = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp() * 1_000_000_000)
        t_end = int(datetime(2026, 1, 10, tzinfo=UTC).timestamp() * 1_000_000_000)
        cost = await db_src.estimate_cost("databento", ["AAPL"], "1d", t_start, t_end)
        assert cost == pytest.approx(0.42)
        assert any("metadata.get_cost" in u for u in calls)

        # 3. history() under default BillingPolicy('free') raises payment_required BEFORE hitting timeseries.get_range
        with pytest.raises(MarketError) as exc:
            await db_src.history("databento", Target(inst, "AAPL"), "bars", "1d", "last", t_start, t_end, billing=FREE_BILLING)
        assert exc.value.code == "payment_required"
        assert exc.value.remedy is not None and exc.value.remedy["action"] == "market.fetch"
        assert not any("timeseries.get_range" in u for u in calls)
    asyncio.run(run())


def test_fetch_estimate_lifecycle_clipping_and_auto_update_setting(tmp_path):
    async def run():
        market = Market(None, tmp_path / "m")
        await market.start(load_catalogs=False)
        # Seed 33 delisted + 11 active instruments with listedFrom / delistedAt
        t_2010 = str(int(datetime(2010, 1, 4, tzinfo=UTC).timestamp() * 1_000_000_000))
        t_2015 = str(int(datetime(2015, 1, 5, tzinfo=UTC).timestamp() * 1_000_000_000))
        t_2020 = str(int(datetime(2020, 6, 30, tzinfo=UTC).timestamp() * 1_000_000_000))
        ids = []
        for i in range(33):
            iid = market.identity.upsert_listings("CN", [{
                "code": f"000{i:03d}.SZ", "name": f"Delisted {i}", "assetClass": "equity", "sourceKey": f"D{i}",
                "listedFrom": t_2010, "delistedAt": t_2020, "active": False,
            }], source="baostock")[0]
            ids.append(iid)
        for i in range(11):
            iid = market.identity.upsert_listings("CN", [{
                "code": f"600{i:03d}.SH", "name": f"Active {i}", "assetClass": "equity", "sourceKey": f"A{i}",
                "listedFrom": t_2015, "active": True,
            }], source="baostock")[0]
            ids.append(iid)

        est = await market.public.estimate_fetch({
            "symbols": ids,
            "data": [{"kind": "bars", "timeframe": "1d"}],
            "start": "2010-01-01",
            "end": "2026-01-01",
        }, SimpleNamespace(workspace_id="ws1"))
        assert est["estimatedBytes"] > 0
        assert est["estimatedSeconds"] is not None and est["estimatedSeconds"] > 0
        # Verify lifecycle clipping: 33 delisted (10.5 yrs) + 11 active (11 yrs) < unclipped 44 * 16 yrs
        unclipped_rows = 44 * 16 * 242
        unclipped_bytes = unclipped_rows * 32 + 44 * 2300
        assert est["estimatedBytes"] < unclipped_bytes * 0.85

        # autoUpdate setting toggle
        market._auto_update_override = False
        assert await market.auto_update_enabled() is False
        updated = await market.auto_update_once()
        assert updated == 0
        market._auto_update_override = True
        assert await market.auto_update_enabled() is True
    asyncio.run(run())


def test_workspace_reopen_auto_resume_and_429_pause(tmp_path):
    async def run():
        class FlakySource(Source):
            id = "flaky"
            calls = 0
            descriptor = {
                "sourceIds": ["flaky"], "name": "Flaky", "credentials": "none", "paid": False,
                "supports": ["history"], "settings": [],
            }

            async def describe(self, source_id):
                from modules.market.backend.sources.base import coverage, row
                return coverage([row({"markets": ["US"]}, "bars", [("1d", "P3650D", 100)])], concurrency=1, rpm=60)

            async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None):
                self.calls += 1
                if self.calls == 1:
                    from modules.market.backend.common import now_ns
                    raise MarketError("rate_limited", "HTTP 429", status=429, retry_at=now_ns() + 50_000_000)
                t0 = int(datetime(2026, 1, 5, tzinfo=UTC).timestamp() * 1_000_000_000)
                cols = {
                    "time": np.asarray([t0], dtype=np.int64),
                    "close_time": np.asarray([t0 + 86400_000_000_000], dtype=np.int64),
                    "open": np.asarray([10.0]), "high": np.asarray([11.0]),
                    "low": np.asarray([9.0]), "close": np.asarray([10.5]), "volume": np.asarray([100.0]),
                }
                return History(columns=cols)

        market = Market(None, tmp_path / "m", sources=[])
        flaky = FlakySource(market)
        market.registry.add(flaky)
        await market.registry.refresh("flaky")
        iid = market.identity.upsert_listings(
            "US", [{"code": "TEST1", "name": "Test 1", "assetClass": "equity", "sourceKey": "TEST1"}], source="flaky"
        )[0]
        # Run fetch: first call hits 429, pauses same source (never switches), then resumes and completes
        req = {
            "targets": [{"instrument": market.identity.record(iid)}],
            "kinds": [{"kind": "bars", "timeframe": "1d"}],
            "start": str(int(datetime(2026, 1, 1, tzinfo=UTC).timestamp() * 1_000_000_000)),
            "end": str(int(datetime(2026, 1, 10, tzinfo=UTC).timestamp() * 1_000_000_000)),
        }
        job = await market.jobs.prepare(req, market.jobs.key(req), workspace_id="ws1")
        await market.jobs.run(job)
        assert job.record["state"] == "completed"
        assert flaky.calls == 2  # 1st hit 429, 2nd succeeded on same source

        # Simulate interrupted job on workspace close and auto-resume on workspace reopen with 0 duplicate requests
        job2 = await market.jobs.prepare(req, market.jobs.key(req) + "-2", workspace_id="ws1")
        job2.record["state"] = "interrupted"
        market.jobs.save(job2)
        before_calls = flaky.calls
        market.jobs.workspace_opened("ws1")
        await asyncio.sleep(0.15)
        # Already fetched span in store -> 0 duplicate requests on resume!
        assert flaky.calls == before_calls
        await market.close()
    asyncio.run(run())


def test_jobs_concurrent_save_never_overwrites_terminal_state(tmp_path: Path, monkeypatch):
    import modules.market.backend.jobs as jobs_mod

    orig_write_atomic = jobs_mod.write_atomic
    slow_entered, release_slow = threading.Event(), threading.Event()

    def slow_first_running_write(path, data: bytes):
        if json.loads(data).get("state") == "running" and not slow_entered.is_set():
            slow_entered.set()
            release_slow.wait(timeout=5.0)
        return orig_write_atomic(path, data)

    monkeypatch.setattr(jobs_mod, "write_atomic", slow_first_running_write)

    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            job = jobs_mod.Job({
                "jobId": "job_race_test", "key": "k-race", "request": {"targets": [], "kinds": []},
                "createdAt": now_ns(), "workspaceId": "ws-1", "state": "running", "start": None, "end": None,
                "environment": "production", "items": [{"id": "i1", "state": "pending", "rows": 0, "bytes": 0, "problem": None}],
                "unmappedMembers": 0, "expansionFailures": [], "waitingFor": None, "waitingUntil": None, "interruption": None,
            })
            m.jobs.jobs[job.id], job.saved_at = job, 0.0
            m.jobs.save_progress(job)
            assert job._save_task is not None
            await asyncio.to_thread(slow_entered.wait, 3.0)
            assert slow_entered.is_set()

            job.record["items"][0]["state"] = "done"
            job.record["items"].append({"id": "i2", "state": "done", "rows": 5, "bytes": 160, "problem": None})
            job.record["state"] = "completed"
            terminal_task = asyncio.create_task(m.jobs.save_async(job))
            await asyncio.sleep(0.05)
            release_slow.set()
            await asyncio.gather(job._save_task, terminal_task)

            on_disk = json.loads((m.jobs.root / f"{job.id}.json").read_text(encoding="utf-8"))
            assert on_disk["state"] == "completed" and len(on_disk["items"]) == 2
        finally:
            release_slow.set()
            await m.close()

    asyncio.run(run())


def test_precious_fetched_start_fx_first_bar_and_board_global_dates(tmp_path: Path):
    def make_bi5(candles: list[tuple[int, float, float, float, float, float]]) -> bytes:
        return lzma.compress(b"".join(
            struct.pack(">5If", off, int(o * 1000), int(c * 1000), int(lo * 1000), int(hi * 1000), vol)
            for off, o, c, lo, hi, vol in candles
        ))

    today_utc = datetime.fromtimestamp(now_ns() // NS, UTC).date()
    ref_day = today_utc - timedelta(days=5)
    while ref_day.weekday() != 2:
        ref_day -= timedelta(days=1)
    prev_day = ref_day - timedelta(days=1)
    tue_bi5 = make_bi5([(23 * 3600, 2500.0, 2510.0, 2490.0, 2515.0, 10.0)])
    wed_bi5 = make_bi5([(10 * 3600, 2520.0, 2580.0, 2515.0, 2600.0, 20.0)])
    routes = {
        f"/XAUUSD/{prev_day.year:04d}/{prev_day.month - 1:02d}/{prev_day.day:02d}/BID_candles_min_1.bi5": (200, "application/octet-stream", tue_bi5),
        f"/XAUUSD/{prev_day.year:04d}/{prev_day.month - 1:02d}/{prev_day.day:02d}/ASK_candles_min_1.bi5": (200, "application/octet-stream", tue_bi5),
        f"/XAUUSD/{ref_day.year:04d}/{ref_day.month - 1:02d}/{ref_day.day:02d}/BID_candles_min_1.bi5": (200, "application/octet-stream", wed_bi5),
        f"/XAUUSD/{ref_day.year:04d}/{ref_day.month - 1:02d}/{ref_day.day:02d}/ASK_candles_min_1.bi5": (200, "application/octet-stream", wed_bi5),
    }

    async def run():
        with _LocalHTTPServer(lambda p: routes.get(p.split("?", 1)[0], (404, "text/plain", b""))) as srv:
            m = Market(None, tmp_path / "m", sources=[])
            try:
                duk = DukascopySource(m)
                duk.dukascopy_url = srv.base_url
                m.registry.add(duk)
                await m.registry.refresh("dukascopy")

                wed_open_ns = int(calendars.local_midnight(calendars.FX_24_5, np.asarray([np.datetime64(ref_day, "D")]))[0])
                h = await duk._daily_history("XAUUSD", 1000.0, wed_open_ns - 20 * DAY_NS, wed_open_ns + DAY_NS, max_synth_days=1)
                assert h.fetched_start is not None and (wed_open_ns - 20 * DAY_NS) < h.fetched_start < (wed_open_ns + DAY_NS)
                assert bars.length(h.columns) == 1
                assert (float(h.columns["open"][0]), float(h.columns["low"][0]), float(h.columns["high"][0]), float(h.columns["close"][0])) == pytest.approx((2500.0, 2490.0, 2600.0, 2580.0))

                iid_cn = m.identity.upsert_listings("CN", [{"code": "600519.SH", "name": "Moutai", "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG"}], source="test")[0]
                cn_o, cn_c = calendars.daily_times("XSHG", np.asarray(["2026-06-09", "2026-06-10"], dtype="datetime64[D]"))
                m.store.write(
                    SeriesKey(iid_cn, "ohlcv", "last", "regular", "1d"),
                    {"time": cn_o, "close_time": cn_c, "open": np.asarray([1500.0, 1520.0]), "high": np.asarray([1530.0, 1540.0]),
                     "low": np.asarray([1495.0, 1510.0]), "close": np.asarray([1515.0, 1535.0]), "volume": np.asarray([1000.0, 1200.0])},
                    source="test", fetched=[(int(cn_o[0]), int(cn_c[-1]))],
                )
                assert [d["t"] for d in (await m.board.instrument_detail({"instrumentId": iid_cn}))["daily"]] == ["2026-06-09", "2026-06-10"]

                m.identity.upsert_listings("FX", list(PRECIOUS_LISTINGS), source="dukascopy")
                fx_o, fx_c = calendars.daily_times(calendars.FX_24_5, np.asarray(["2026-06-09", "2026-06-10"], dtype="datetime64[D]"))
                assert datetime.fromtimestamp(int(fx_o[1]) / NS, tz=UTC).strftime("%Y-%m-%d") == "2026-06-09"

                class _FakeDuk:
                    async def _daily_history(self, code, scale, lo, hi):
                        return History({"time": fx_o, "close_time": fx_c, "open": np.asarray([2600.0, 2620.0]), "high": np.asarray([2630.0, 2650.0]),
                                        "low": np.asarray([2590.0, 2610.0]), "close": np.asarray([2620.0, 2645.0]), "volume": np.asarray([100.0, 50.0])})

                paginated = await m.board._fetch_precious_daily_paginated(_FakeDuk(), "XAUUSD", int(fx_o[0]), int(fx_c[-1]), timeout=5.0)
                assert [d["t"] for d in paginated] == ["2026-06-09", "2026-06-10"]
                today_fx = _daily_date_text(calendars.FX_24_5, int(datetime(2026, 6, 9, 23, 0, tzinfo=UTC).timestamp()) * NS)
                assert today_fx == "2026-06-10" and [r for r in paginated if r["t"] < today_fx][-1]["c"] == pytest.approx(2620.0)
            finally:
                await m.close()

    asyncio.run(run())


# ── MT5 worker, quotes Parquet, offline CFD cache, live trades dedup, probe/i18n/TZ/prefix search ─


def test_mt5_worker_closed_terminal_quotes_parquet_and_offline_cfd_cache(tmp_path):
    fake_exe = tmp_path / "terminal64.exe"
    fake_exe.write_bytes(b"")
    ws = _WorkerState()
    with pytest.raises(Exception) as exc:
        ws.ensure_connected(str(fake_exe))
    assert getattr(exc.value, "code", None) == "local_program_off" and ws.mt5 is None
    assert infer_server_timezone([])["inferred"] is False
    assert "rule" in infer_server_timezone([
        [int(datetime(2026, 1, 9, 22, 0, tzinfo=UTC).timestamp()), 1.0, 1.0, 1.0, 1.0, 50.0, 0.0],
        [int(datetime(2026, 1, 9, 23, 0, tzinfo=UTC).timestamp()), 1.0, 1.0, 1.0, 1.0, 3.0, 0.0],
    ])

    async def run():
        market = Market(None, tmp_path / "m")
        iid = market.identity.upsert_listings(
            "mt5:ICMarkets-Demo",
            [{"code": "XAUUSD", "name": "Gold CFD", "assetClass": "precious_metal", "marketType": "cfd", "sourceKey": "ICMarkets-Demo:XAUUSD"}],
            source="mt5",
        )[0]
        rec = market.identity.record(iid)
        assert rec["venueId"] == "mt5:ICMarkets-Demo"

        t_start = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp() * NS)
        t_end = int(datetime(2026, 3, 2, tzinfo=UTC).timestamp() * NS)
        t_jan = int(datetime(2026, 1, 15, 10, 0, tzinfo=UTC).timestamp() * NS)
        t_feb = int(datetime(2026, 2, 10, 10, 0, tzinfo=UTC).timestamp() * NS)
        market.store.write(
            SeriesKey(iid, "quotes", "last", "continuous", None),
            {"time": np.asarray([t_jan, t_jan, t_feb], dtype=np.int64), "bid": np.asarray([2650.10, 2650.12, 2700.00]),
             "ask": np.asarray([2650.30, 2650.32, 2700.25]), "flags": np.asarray([2, 6, 4], dtype=np.int32)},
            fetched=[(t_start, t_end)], source="mt5",
        )

        exp = await market.public.export({"symbols": [iid], "data": "quotes", "start": "2026-01-01", "end": "2026-03-01", "fill": "none"}, SimpleNamespace(workspace_id="ws1", progress=None))
        assert len(exp["files"]) == 2
        for f in exp["files"]:
            tbl = pq.read_table(f["artifact"]["path"])
            assert tbl.column_names == ["time", "bid", "ask", "flags"]
            assert [str(tbl.schema.field(c).type) for c in tbl.column_names] == ["int64", "double", "double", "int32"]

        rd = await market.public.read({"symbols": [iid], "data": "quotes", "format": "file", "start": "2026-01-01", "end": "2026-03-01", "view": "local"})
        tbl = pq.read_table(rd["file"]["path"])
        assert tbl.column_names == ["symbol", "instrumentId", "time", "bid", "ask", "flags"] and tbl.num_rows == 3

        mt5_src: Mt5Source = market.registry.entry("mt5").source
        mt5_src._state.update({"server": "ICMarkets-Demo", "account": {"login": "12345", "currency": "USD", "leverage": 100}, "maxbars": 100000})
        mt5_src._save_state()
        mt5_src.cache.write("specs-ICMarkets-Demo", {
            "server": "ICMarkets-Demo", "observedAt": "2026-01-15T00:00:00Z",
            "symbols": {"XAUUSD": {"contractSize": 100.0, "point": 0.01, "digits": 2, "volumeMin": 0.01, "volumeStep": 0.01, "volumeMax": 100.0,
                                   "tradeCalcMode": 0, "swapMode": 1, "swapLong": -12.6, "swapShort": 4.2, "swapRollover3Days": 3,
                                   "currencyProfit": "USD", "currencyMargin": "XAU", "stopsLevel": 0, "marginInitial": 0.0, "marginMaintenance": 0.0, "server": "ICMarkets-Demo"}},
        })
        mt5_src._specs.pop("ICMarkets-Demo", None)
        cfd = (await market.terms.read({"instruments": [rec]}))["items"][0]["cfd"]
        assert cfd is not None and float(cfd["contractSize"]) == pytest.approx(100.0) and float(cfd["swapLong"]) == pytest.approx(-12.6) and cfd["swapRollover3Days"] == 3
        await market.close()

    asyncio.run(run())


def test_mt5_probe_i18n_portable_tz_live_trades_dedup_and_prefix_search(tmp_path: Path):
    prev_files, prev_platform, prev_lang = dict(sdk_i18n._files), dict(sdk_i18n._platform_files), sdk_i18n.language()
    try:
        sdk_i18n.configure({"zh-CN": Path("modules/market/locales/zh-CN.json")}, "en")
        assert "mt5_not_running" not in str(_off_error("mt5_not_running")) and "MetaTrader 5" in str(_off_error("mt5_not_running"))
        sdk_i18n.set_language("zh-CN")
        assert "mt5_not_running" not in str(_off_error("mt5_not_running")) and "数据源" in str(_off_error("mt5_not_running"))
    finally:
        sdk_i18n.configure(prev_files, prev_lang, prev_platform)

    mat = symbol_to_cfd_material(
        {"name": "USDJPY", "contractSize": 100000.0, "volumeMin": 0.01, "volumeStep": 0.01, "volumeMax": 100.0,
         "tickSize": 0.001, "tickValue": 100.0, "digits": 3, "spread": 12, "spreadFloat": True,
         "swapLong": -2.5, "swapShort": 1.1, "swapMode": 1, "swapRollover3Days": 0,
         "currencyBase": "USD", "currencyProfit": "JPY", "currencyMargin": "USD", "calcMode": 0, "marginInitial": 0.0},
        "2026-12-04T00:00:00Z", account_currency="JPY",
    )
    validated = CfdExecutionMaterial.model_validate(mat)
    assert validated.swapRollover3Days == 0 and validated.tickValueCurrency == "JPY"

    # 12 full weeks of NY17 H1 server timestamps + incomplete Friday -> infers ny17
    ny_tz, h1_ts, base_mon = ZoneInfo("America/New_York"), [], date(2026, 2, 2)
    for w in range(12):
        mon = base_mon + timedelta(days=7 * w)
        sun_ny = datetime(mon.year, mon.month, mon.day, 17, 0, tzinfo=ny_tz) - timedelta(days=1)
        for h in range(120):
            utc_dt = (sun_ny + timedelta(hours=h)).astimezone(UTC)
            ny_off = int((utc_dt.astimezone(ny_tz).utcoffset() or timedelta()).total_seconds() // 3600)
            h1_ts.append(int(utc_dt.timestamp()) + (ny_off + 7) * 3600)
    inc_fri = base_mon + timedelta(days=7 * 12 + 4)
    h1_ts.extend(int(datetime(inc_fri.year, inc_fri.month, inc_fri.day, h, 0, tzinfo=UTC).timestamp()) for h in range(10))
    h1_rows = [(ts, 1.0, 1.0, 1.0, 1.0, 10) for ts in h1_ts]
    assert infer_server_timezone(h1_rows) == {**infer_server_timezone(h1_rows), "inferred": True, "rule": "ny17"}

    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        mt5 = Mt5Source(m)
        mt5.poll_seconds = 0.0
        m.registry.add(mt5)
        await m.registry.refresh("mt5")
        try:
            portable_exe = tmp_path / "PortableMT5" / "terminal64.exe"
            portable_exe.parent.mkdir(parents=True, exist_ok=True)
            portable_exe.write_bytes(b"MZ")
            mt5.settings = {"terminalPath": str(portable_exe)}
            st = mt5.cached_status()
            assert st["selectedPath"] == str(portable_exe) and any(t_item["path"] == str(portable_exe) for t_item in st["terminals"])
            m.identity.catalog_state("mt5:*", "listings", "failed", {"code": "local_program_off", "message": "mt5_not_running"})

            t_ms = int((now_ns() // NS + 36000) * 1000)
            polls = [
                {"time_msc": [t_ms, t_ms], "last": [100.5, 100.5], "volume": [1.0, 1.0], "flags": [TICK_FLAG_BUY, TICK_FLAG_BUY]},
                {"time_msc": [t_ms, t_ms, t_ms, t_ms + 1], "last": [100.5, 100.5, 100.5, 100.75], "volume": [1.0, 1.0, 1.0, 2.0], "flags": [TICK_FLAG_BUY] * 4},
            ]
            poll_idx = 0

            async def fake_worker_call(method: str, **params):
                nonlocal poll_idx
                term_d = {"name": "MetaTrader 5", "path": str(portable_exe), "maxbars": 100000, "connected": True}
                acct_d = {"server": "MetaQuotes-Demo", "login": 12345, "currency": "JPY", "leverage": 100, "trade_mode": 0}
                if method == "connect":
                    return {"terminal": term_d, "account": acct_d}
                if method == "symbols":
                    return {"terminal": term_d, "account": acct_d, "symbols": [
                        {"name": "EURUSD", "description": "Euro vs US Dollar", "path": "Forex\\EURUSD", "digits": 5, "currencyBase": "EUR", "currencyProfit": "USD", "visible": True},
                        {"name": "XAUUSD", "description": "Gold vs US Dollar", "path": "Metals\\XAUUSD", "digits": 2, "currencyBase": "XAU", "currencyProfit": "USD", "visible": True},
                    ]}
                if method == "rates_range":
                    return {"rows": h1_rows}
                if method == "ticks_from":
                    if poll_idx < len(polls):
                        out = polls[poll_idx]
                        poll_idx += 1
                        return out
                    raise asyncio.CancelledError
                return {}

            mt5.worker.call = fake_worker_call  # type: ignore[method-assign]
            info = await mt5.probe("mt5")
            assert info["account"]["server"] == "MetaQuotes-Demo"
            assert not any(c["venue"] == "mt5:*" and c["family"] == "listings" for c in m.identity.catalogs())
            assert "mt5:MetaQuotes-Demo" in [mk for r in (m.registry.entries["mt5"].coverage or {}).get("rows", []) for mk in (r.get("scope", {}).get("markets") or [])]

            # Prefix search with 250 non-MT5 decoys avoids limit-200 starvation
            m.identity.upsert_listings("US", [{"code": f"XAU{i:03d}", "displaySymbol": f"XAU{i:03d}", "name": f"Gold Decoy {i:03d}", "assetClass": "equity", "calendarId": "XNYS", "currency": "USD", "active": True} for i in range(250)], source="us_decoy")
            assert {r["instrument"]["symbol"] for r in (await m.instruments.search({"query": "mt5:"}))["results"]} == {"XAUUSD", "EURUSD"}
            assert [r["instrument"]["symbol"] for r in (await m.instruments.search({"query": "mt5:XAU"}))["results"]] == ["XAUUSD"]
            assert [r["instrument"]["symbol"] for r in (await m.instruments.search({"query": "mt5:Gold"}))["results"]] == ["XAUUSD"]
            assert {r["instrument"]["symbol"] for r in (await m.instruments.search({"query": "mt5:MetaQuotes-Demo:"}))["results"]} == {"XAUUSD", "EURUSD"}
            assert [r["instrument"]["symbol"] for r in (await m.instruments.search({"query": "mt5:MetaQuotes-Demo:EUR"}))["results"]] == ["EURUSD"]
            assert (await m.instruments.search({"query": "mt5:XAU", "markets": ["US"]}))["results"] == []

            # Live trades multiset tail dedup & stable per-ms sequence IDs
            eur_id = m.identity.find_code("mt5:MetaQuotes-Demo", "EURUSD")
            assert eur_id is not None
            gen = mt5.live("mt5", m.data.target(m.identity.record(eur_id), "production", "mt5"), "trades", None, "last")
            assert (await gen.__anext__())["type"] == "subscribed"
            ev1, ev2 = await gen.__anext__(), await gen.__anext__()
            await gen.aclose()
            assert [r["id"] for r in ev1["rows"]] == [f"{t_ms}:0", f"{t_ms}:1"]
            assert [r["id"] for r in ev2["rows"]] == [f"{t_ms}:2", f"{t_ms + 1}:0"]
            assert float(ev2["rows"][1]["price"]) == pytest.approx(100.75)
        finally:
            await m.close()

    asyncio.run(run())


# ── CN A-share Sina, price limits, Tencent, Eastmoney ────────────────────────


def test_sina_daily_zero_placeholders_and_renamed_code_spans(tmp_path: Path):
    cols = parse_sina_daily([
        {"day": "2019-05-23", "open": "0.000", "high": "0.000", "low": "0.000", "close": "0.000", "volume": "0"},
        {"day": "2019-05-24", "open": "10.200", "high": "10.800", "low": "10.100", "close": "10.500", "volume": "125000"},
        {"day": "2019-05-27", "open": "10.550", "high": "10.900", "low": "10.400", "close": "10.750", "volume": "98000"},
    ])
    cst = ZoneInfo("Asia/Shanghai")
    assert [datetime.fromtimestamp(int(ts) / 1e9, tz=cst).strftime("%Y-%m-%d") for ts in cols["time"]] == ["2019-05-24", "2019-05-27"]

    seen_symbols: list[str] = []

    def handle(path: str):
        sym = (parse_qs(urlsplit(path).query).get("symbol") or [""])[0]
        seen_symbols.append(sym)
        rows = {
            "sh600001": [{"day": "2024-01-02", "open": "10.0", "high": "10.5", "low": "9.9", "close": "10.2", "volume": "1000"},
                         {"day": "2024-01-03", "open": "10.2", "high": "10.8", "low": "10.1", "close": "10.6", "volume": "1200"}],
            "sh600999": [{"day": "2024-01-04", "open": "10.6", "high": "11.0", "low": "10.5", "close": "10.9", "volume": "1500"},
                         {"day": "2024-01-05", "open": "10.9", "high": "11.2", "low": "10.7", "close": "11.1", "volume": "1800"}],
        }.get(sym, [])
        return 200, "application/json", json.dumps(rows).encode("utf-8")

    async def run():
        with _LocalHTTPServer(handle) as srv:
            m = Market(None, tmp_path / "m", sources=[])
            try:
                src = SinaSource(m)
                src.kline_url, src.min_interval_seconds = f"{srv.base_url}/kline", 0.0
                iid = m.identity.upsert_listings("CN", [{"code": "600999.SH", "name": "Renamed CN", "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG"}], source="test")[0]
                rec = m.identity.record(iid)
                t_start, t_cut, t_end = (int(calendars.local_midnight("XSHG", np.asarray([np.datetime64(d, "D")]))[0]) for d in ("2024-01-02", "2024-01-04", "2024-01-06"))

                h1 = await src.history("sina", Target(rec, []), "bars", "1d", "last", t_cut, t_end)
                assert h1.columns["close"].tolist() == pytest.approx([10.9, 11.1])

                seen_symbols.clear()
                h2 = await src.history("sina", Target(rec, [{"code": "600001.SH", "from": None, "until": str(t_cut)}, {"code": "600999.SH", "from": str(t_cut), "until": None}]), "bars", "1d", "last", t_start, t_end)
                assert seen_symbols == ["sh600001", "sh600999"] and h2.columns["close"].tolist() == pytest.approx([10.2, 10.6, 10.9, 11.1]) and np.all(np.diff(h2.columns["time"]) > 0)
            finally:
                await m.close()

    asyncio.run(run())


def test_ashare_price_limits_round_half_up_and_all_boards():
    assert cn_price_limits("600519.SH", "equity", "2024-06-19", Decimal("1490.62"), Decimal("0.01"), is_st=False)[:2] == (Decimal("1341.56"), Decimal("1639.68"))
    assert cn_price_limits("600000.SH", "equity", "2025-05-01", Decimal("10.15"), Decimal("0.01"), is_st=False)[1] == Decimal("11.17")
    assert cn_price_limits("000609.SZ", "equity", "2026-07-03", Decimal("10.00"), Decimal("0.01"), is_st=True)[:2] == (Decimal("9.50"), Decimal("10.50"))
    assert cn_price_limits("000609.SZ", "equity", "2026-07-07", Decimal("10.00"), Decimal("0.01"), is_st=True)[:2] == (Decimal("9.00"), Decimal("11.00"))
    assert cn_price_limits("300750.SZ", "equity", "2020-08-21", Decimal("100.00"), Decimal("0.01"), is_st=False)[1] == Decimal("110.00")
    assert cn_price_limits("300750.SZ", "equity", "2020-08-24", Decimal("100.00"), Decimal("0.01"), is_st=False)[1] == Decimal("120.00")
    assert cn_price_limits("688981.SH", "equity", "2025-01-10", Decimal("100.00"), Decimal("0.01"), is_st=False)[:2] == (Decimal("80.00"), Decimal("120.00"))
    assert cn_price_limits("920000.BJ", "equity", "2024-05-01", Decimal("10.00"), Decimal("0.01"), is_st=False, listed_date="2024-05-01")[:2] == (None, None)
    assert cn_price_limits("920000.BJ", "equity", "2024-05-02", Decimal("10.00"), Decimal("0.01"), is_st=False, listed_date="2024-05-01")[:2] == (Decimal("7.00"), Decimal("13.00"))
    assert cn_price_limits("510300.SH", "fund", "2025-05-01", Decimal("3.500"), Decimal("0.001"), is_st=False)[:2] == (Decimal("3.150"), Decimal("3.850"))
    assert cn_price_limits("600000.SH", "equity", "2025-05-01", Decimal("10.00"), Decimal("0.01"), is_st=None)[:2] == (None, None)


def test_tencent_samples_volume_turnover_and_ticks():
    def _cn_line(tcode: str, name: str, code: str, price: str, raw_vol: int, turnover_yuan: str) -> str:
        fields = ["1", name, code, price, price, price, str(raw_vol)] + ["0"] * 23 + ["20261202150000", "0.10", "1.00", price, price, f"{price}/{raw_vol}/{turnover_yuan}", "0", "0", "0"]
        return f'v_{tcode}="{"~".join(fields)}";\n'

    def _hk_us_line(tcode: str, name: str, code: str, price: str, raw_vol: str, ts_str: str, turnover: str) -> str:
        fields = ["100", name, code, price, price, price, raw_vol] + ["0"] * 23 + [ts_str, "1.00", "0.50", price, price, "0/0/0", "0", turnover, "0"]
        return f'v_{tcode}="{"~".join(fields)}";\n'

    parsed = parse_tencent_quotes(
        _cn_line("sh600000", "浦发银行", "600000", "10.28", 728977, "749426325")
        + _cn_line("sz000001", "平安银行", "000001", "12.10", 1216819, "1472524022")
        + _cn_line("sz300750", "宁德时代", "300750", "211.97", 740387, "15694049694")
        + _cn_line("bj920000", "安徽凤凰", "920000", "10.10", 4632, "4678155")
        + _cn_line("sh688981", "中芯国际", "688981", "132.18", 47300269, "6252385590")
        + _hk_us_line("hk00700", "腾讯控股", "00700", "343.47", "24026461", "2026/12/02 16:08:00", "8252315394.088")
        + _hk_us_line("usAAPL", "Apple", "AAPL", "240.00", "6530677", "2026-12-02 16:00:00", "2293503930")
    )
    assert parsed["sh600000"]["volume"] == 728977 * 100 and parsed["sh600000"]["turnover"] == pytest.approx(749426325.0)
    assert parsed["sz000001"]["volume"] == 1216819 * 100 and parsed["sz300750"]["volume"] == 740387 * 100
    assert parsed["bj920000"]["volume"] == 4632 * 100 and parsed["sh688981"]["volume"] == 47300269
    assert parsed["hk00700"]["volume"] == pytest.approx(24026461.0) and parsed["hk00700"]["turnover"] == pytest.approx(8252315394.088)
    assert parsed["usAAPL"]["volume"] == 6530677 and parsed["usAAPL"]["turnover"] == pytest.approx(2293503930.0)
    assert "bj430047" not in parse_tencent_quotes('v_bj430047="62~诺思兰德~430047~10.0~10.0~10.0~100~0~0~";')

    ticks = parse_tencent_ticks('v_detail_data_sz000001=[0,"1/09:30:03/11.50/0.02/100/115000/B|2/09:30:06/11.49/-0.01/50/57450/S|3/09:30:09/11.50/0.01/20/23000/M"];', "sz000001", datetime(2026, 12, 2).date())
    assert len(ticks) == 3 and {row["side"] for row in ticks} == {"buy", "sell", None}


def test_eastmoney_samples_lhb_margin_known_at_and_rate_limiter(tmp_path, monkeypatch):
    import modules.market.backend.sources.eastmoney as em_mod

    cst = ZoneInfo("Asia/Shanghai")
    lhb_rows = parse_dragon_tiger({"result": {"data": [
        {"TRADE_DATE": "2026-12-02 00:00:00", "SECUCODE": "301313.SZ", "EXPLANATION": "日涨幅达到15%的前5只证券", "TRADE_ID": "t1",
         "BILLBOARD_BUY_AMT": 295689025.29, "BILLBOARD_SELL_AMT": 458665881.94, "BILLBOARD_NET_AMT": -162976856.65,
         "BILLBOARD_DEAL_AMT": 754354907.23, "CLOSE_PRICE": 95.22, "CHANGE_RATE": 16.5, "TURNOVERRATE": 32.1},
        {"TRADE_DATE": "2026-12-02 00:00:00", "SECUCODE": "301313.SZ", "EXPLANATION": "日涨幅达到15%的前5只证券", "TRADE_ID": "t1",
         "BILLBOARD_BUY_AMT": 295689025.29, "BILLBOARD_SELL_AMT": 458665881.94, "BILLBOARD_NET_AMT": -162976856.65},
        {"TRADE_DATE": "2026-12-02 00:00:00", "SECUCODE": "000001.SZ", "EXPLANATION": "日换手率达到20%", "TRADE_ID": "t2",
         "BILLBOARD_BUY_AMT": 100000000.0, "BILLBOARD_SELL_AMT": 50000000.0, "BILLBOARD_NET_AMT": 50000000.0},
    ]}})
    assert len(lhb_rows) == 2 and lhb_rows[0]["code"] == "301313.SZ"
    assert float(lhb_rows[0]["netAmount"]) == pytest.approx(-162976856.65)
    assert datetime.fromtimestamp(int(lhb_rows[0]["knownAt"]) / 1e9, tz=cst).isoformat().startswith("2026-12-03T08:00:00+08:00")

    sz_s = summarize_lhb_seats("SZ", buy_seats=[{"seat": "Inst A", "buy": 100.0, "sell": 20.0}, {"seat": "Seat B", "buy": 50.0, "sell": 0.0}],
                               sell_seats=[{"seat": "Inst A", "buy": 100.0, "sell": 20.0}, {"seat": "Seat C", "buy": 0.0, "sell": 80.0}])
    assert (Decimal(sz_s["buyAmount"]), Decimal(sz_s["sellAmount"]), Decimal(sz_s["netAmount"])) == (Decimal("150.00"), Decimal("100.00"), Decimal("50.00"))
    sh_s = summarize_lhb_seats("SH", buy_seats=[{"seat": "Seat 1", "buy": 100.0, "sell": 0.0}], sell_seats=[{"seat": "Seat 2", "buy": 0.0, "sell": 60.0}])
    assert (Decimal(sh_s["buyAmount"]), Decimal(sh_s["sellAmount"]), Decimal(sh_s["netAmount"])) == (Decimal("100.00"), Decimal("60.00"), Decimal("40.00"))

    margin_rows = parse_margin({"result": {"data": [
        {"DATE": "2026-12-01 00:00:00", "SECUCODE": "688819.SH", "RZYE": 199276331.0, "RZMRE": 12000000.0, "RZCHE": 10000000.0, "RZJME": 2000000.0, "RQYL": 191982.0, "RQYE": 5000000.0, "RZRQYE": 204276331.0},
        {"DATE": "2026-12-01 00:00:00", "SECUCODE": "600519.SH", "RZYE": 15000000000.0, "RQYL": 10000.0},
    ]}})
    assert len(margin_rows) == 2 and float(margin_rows[0]["financingBalance"]) == pytest.approx(199276331.0)
    assert datetime.fromtimestamp(int(margin_rows[0]["knownAt"]) / 1e9, tz=cst).isoformat().startswith("2026-12-02T15:00:00+08:00")

    async def run():
        market = Market(None, tmp_path / "m")
        em: EastmoneySource = market.registry.entry("eastmoney").source
        assert em.datacenter_interval_seconds >= 1.0 and em.margin_timeout_seconds >= 15.0
        clock, sleeps = {"now": 100.0}, []

        async def fake_sleep(seconds: float):
            sleeps.append(seconds)
            clock["now"] += seconds

        monkeypatch.setattr(em_mod.time, "monotonic", lambda: clock["now"])
        monkeypatch.setattr(em_mod.asyncio, "sleep", fake_sleep)
        async def fake_request(source_id, url, **kwargs):
            return 200, b'{"result":{"data":[]}}', {}
        market.egress.request = fake_request
        await em._dc_json({"reportName": "RPT_DAILYBILLBOARD_DETAILSNEW"}, timeout=15.0)
        clock["now"] += 0.1
        await em._dc_json({"reportName": "RPT_DAILYBILLBOARD_DETAILSNEW"}, timeout=15.0)
        assert sleeps == [pytest.approx(em.datacenter_interval_seconds - 0.1)]
        await market.close()

    asyncio.run(run())


# ── Crypto 11 venues, Binance vs Tardis 1440-bar parity, Tardis GET-only, Gate OB, funding ─


def test_binance_agg_trades_vs_tardis_trades_1440_1m_bars_exact_match():
    base_sec = int(datetime(2026, 11, 1, 0, 0, tzinfo=UTC).timestamp())
    bin_lines, tar_lines = [], ["exchange,symbol,timestamp,local_timestamp,id,side,price,amount"]
    for m in range(1440):
        ts_sec, px_base = base_sec + m * 60, 70000.0 + (m % 20) * 10.0
        for idx, (sec, px, sz, side) in enumerate((
            (ts_sec + 1, px_base, 1.0, "sell"), (ts_sec + 5, px_base + 10.0, 5.0, "buy"),
            (ts_sec + 10, px_base + 20.0, 4.0, "buy"), (ts_sec + 15, px_base + 30.0, 4.0, "buy"),
        )):
            tid = m * 10 + idx
            bin_lines.append(f"{tid},{px:.1f},{sz:.4f},{tid},{tid},{sec * 1_000_000},{'true' if side == 'sell' else 'false'},true")
            tar_lines.append(f"binance,BTCUSDT,{sec * 1_000_000},{sec * 1_000_000},{tid},{side},{px:.1f},{sz:.4f}")

    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("BTCUSDT-aggTrades-2026-11-01.csv", "\n".join(bin_lines))
    t_bin = parse_binance_agg_trades_csv(zbuf.getvalue())
    t_tar = parse_tardis_trades_csv(gzip.compress("\n".join(tar_lines).encode("utf-8")), venue="binance")
    opens = np.asarray([(base_sec + m * 60) * NS for m in range(1440)], dtype=np.int64)
    fp_bin = build_footprint_bars(opens, opens + 60 * NS, t_bin, price_step=10.0, imbalance_ratio=3.0, min_run=3)
    fp_tar = build_footprint_bars(opens, opens + 60 * NS, t_tar, price_step=10.0, imbalance_ratio=3.0, min_run=3)
    assert len(fp_bin) == 1440 and fp_bin == fp_tar and fp_bin[0]["poc"] == pytest.approx(70010.0) and fp_bin[0]["delta"] == pytest.approx(12.0)


def test_tardis_get_only_gate_ob_funding_trade_sides_and_cn_ob_refusal(tmp_path):
    venues = ("binance", "okx", "bybit", "gate", "bitget", "kucoin", "htx", "mexc", "kraken", "coinbase", "hyperliquid")
    for venue in venues:
        assert normalize_trade_side(venue, "buy")[0] == (-1 if venue == "coinbase" else 1)
        assert normalize_trade_side(venue, "sell")[0] == (1 if venue == "coinbase" else -1)

    async def run():
        market = Market(None, tmp_path / "m")
        try:
            tardis: TardisSource = market.registry.entry("tardis").source
            methods: list[str] = []
            payload = gzip.compress(
                b"exchange,symbol,timestamp,local_timestamp,id,side,price,amount\n"
                b"binance,BTCUSDT,1793491200000000,1793491200000000,1,buy,70000.0,2.5\n"
            )

            @asynccontextmanager
            async def fake_stream(source_id, url, **kwargs):
                method = kwargs.get("method", "GET")
                methods.append(method)
                assert method != "HEAD", "Tardis returns 404 on HEAD; must use GET!"

                async def _chunks():
                    yield payload

                yield 200, {}, _chunks()

            async def fake_request(source_id, url, **kwargs):
                method = kwargs.get("method", "GET")
                methods.append(method)
                assert method != "HEAD", "Tardis returns 404 on HEAD; must use GET!"
                return 200, payload, {}

            market.egress.stream = fake_stream
            market.egress.request = fake_request
            from vocabulary.instruments import MarketInstrument
            rec = MarketInstrument(identityVersion=1, venueId="binance", symbol="BTC/USDT", displaySymbol="BTC/USDT", assetClass="crypto", marketType="spot", calendarId="24_7", base="BTC", quote="USDT", contractOrientation="none").to_dict()
            market.identity.upsert_contracts("binance", [rec])
            t0 = int(datetime(2026, 11, 1, 0, 0, tzinfo=UTC).timestamp() * NS)
            hist = await tardis.history("tardis", Target(rec, "BTCUSDT"), "trades", None, "last", t0, t0 + 3600 * NS)
            assert methods == ["GET"] and len(hist.columns["time"]) == 1

            ob_payload = "\n".join([json.dumps({"t": 1793491200000, "bids": [["70000", "2.0"], ["69995", "3.0"]], "asks": [["70005", "1.5"]]}),
                                    json.dumps({"t": 1793491260000, "bids": [["70010", "4.0"]], "asks": [["70020", "2.0"]]})])
            assert len(parse_gate_orderbook_gz(gzip.compress(ob_payload.encode("utf-8")), price_step=10.0)["time"]) == 2
            binned = bin_order_book([["70001", "1.0"], ["70004", "2.0"]], [["70011", "3.0"]], price_step=10.0)
            assert binned["bids"][0] == pytest.approx([70000.0, 3.0])

            assert len(FUNDING_VENUES) >= 9 and "kraken" in FUNDING_VENUES
            assert normalize_funding_8h(0.0001, 1.0) == pytest.approx(0.0008) and normalize_funding_8h(0.0004, 4.0) == pytest.approx(0.0008)
            assert extract_funding_rate("kraken", {"relativeFundingRate": 0.00025}) == pytest.approx(0.00025)
            assert extract_funding_interval_hours("hyperliquid", {}) == 1.0 and extract_funding_interval_hours("binance", {"fundingIntervalHours": 4}) == 4.0

            # CN A-share recording refuses order_book
            cn_id = market.identity.upsert_listings("CN", [{"code": "000001.SZ", "name": "Ping An", "assetClass": "equity", "sourceKey": "000001.SZ"}], source="sina")[0]
            with pytest.raises(MarketError) as exc:
                await market.microstructure.start_recording(market.identity.record(cn_id), "order_book")
            assert exc.value.code == "unsupported"
        finally:
            await market.close()

    asyncio.run(run())

# ── HTTP 501 gate cooldown, intraday ranking, and Tencent/CN ETF limits ─────

def test_http_501_does_not_cool_gate_and_intraday_rank_checks_divisibility(tmp_path: Path):
    class _StubSource(Source):
        def __init__(self, market, sid: str, periods: list[tuple], *, fail_status: int | None = None):
            super().__init__(market)
            self.id = sid
            self.descriptor = {
                "name": sid, "sourceIds": [sid], "kinds": ["bars"], "assetClasses": ["equity"],
                "credentials": "none", "paid": False, "supports": ["history"],
            }
            self._periods = periods
            self._fail_status = fail_status

        async def describe(self, source_id: str):
            return coverage([row({"markets": ["CN"], "assetClasses": ["equity"]}, "bars", self._periods)], concurrency=2, rpm=None)

        async def probe_call(self, source_id: str):
            if self._fail_status == 501:
                raise MarketError("unsupported", "Not implemented", source_id=source_id, status=501)
            if self._fail_status == 429:
                raise MarketError("rate_limited", "Too many requests", source_id=source_id, status=429)
            return "ok"

    async def scenario():
        market = Market(None, tmp_path / "m", sources=[])
        deep_5m = _StubSource(market, "deep5m", [("5m", "2000-01-01", 1000), ("1h", "2000-01-01", 1000)], fail_status=501)
        shallow_1m = _StubSource(market, "shallow1m", [("1m", "P30D", 1000), ("5m", "P60D", 1000)], fail_status=429)
        market.registry.add(deep_5m)
        market.registry.add(shallow_1m)
        await market.registry.refresh("deep5m")
        await market.registry.refresh("shallow1m")
        try:
            # HTTP 501 MUST NOT cool down the source gate
            with pytest.raises(MarketError) as e501:
                await market.registry.call("deep5m", "probe_call")
            assert e501.value.status == 501
            assert market.registry.entry("deep5m").gate.cool_until == 0

            # HTTP 429 MUST still cool down the source gate
            with pytest.raises(MarketError) as e429:
                await market.registry.call("shallow1m", "probe_call")
            assert e429.value.status == 429
            assert market.registry.entry("shallow1m").gate.cool_until > now_ns()

            # Intraday ranking: 1m MUST NOT select 5m-only source; 5m & 1h still prefer deeper 5m source
            inst = {"identityVersion": 2, "venueId": "CN", "assetClass": "equity", "marketType": "spot"}
            rank_1m = [sid for sid, _ in market.registry.rank(inst, "bars", "1m")]
            rank_5m = [sid for sid, _ in market.registry.rank(inst, "bars", "5m")]
            rank_1h = [sid for sid, _ in market.registry.rank(inst, "bars", "1h")]
            assert rank_1m == ["shallow1m"]
            assert rank_5m[0] == "deep5m"
            assert rank_1h[0] == "deep5m"
        finally:
            await market.close()

    asyncio.run(scenario())


# ── 5. Tencent volume multiplier & STAR/ChiNext ETF 20% limits ───────────────


def test_tencent_volume_multiplier_bonds_indices_and_cn_20pct_etf_limits():
    # Multiplier rules
    assert _volume_multiplier("hk00700") == 1.0
    assert _volume_multiplier("usAAPL") == 1.0
    assert _volume_multiplier("sh688981") == 1.0
    assert _volume_multiplier("sh689009") == 1.0
    assert _volume_multiplier("sz399001") == 1.0
    assert _volume_multiplier("sz399006") == 1.0
    for bond in ("sh110059", "sh111000", "sh113050", "sh118000", "sz123100", "sz127012", "sz128081"):
        assert _volume_multiplier(bond) == 10.0, bond
    for hands_code in ("sh600519", "sz000001", "sz300750", "bj920000", "sh000001", "sh000300", "bj899050"):
        assert _volume_multiplier(hands_code) == 100.0, hands_code

    def _quote_line(tcode: str, raw_vol: int) -> str:
        fields = ["1", "NAME", tcode[2:], "100.00", "99.00", "99.50", str(raw_vol)] + ["0"] * 23 + [
            "20261203103000", "1.00", "1.01", "101.00", "99.00", f"100.00/{raw_vol}/1000000", "0", "0", "0",
        ]
        return f'v_{tcode}="{"~".join(fields)}";\n'

    parsed = parse_tencent_quotes(
        _quote_line("sh113050", 250) + _quote_line("sz399001", 50000) + _quote_line("sh000001", 50000)
    )
    assert parsed["sh113050"]["volume"] == pytest.approx(2500.0)  # 10 bonds/hand
    assert parsed["sz399001"]["volume"] == pytest.approx(50000.0)  # raw shares
    assert parsed["sh000001"]["volume"] == pytest.approx(5_000_000.0)  # 100 shares/hand

    ticks = parse_tencent_ticks('v_detail_data_sz123100=[0,"1/09:30:03/120.5/0.5/12/14460/B"];', "sz123100")
    assert ticks[0]["size"] == pytest.approx(120.0)  # 12 hands × 10 bonds

    # STAR / ChiNext / Dual-Innovation ETF 20% daily price limits
    assert cn_limit_pct("588000.SH", "fund", "2025-05-01", None)[0] == Decimal("0.20")
    assert cn_limit_pct("589000.SH", "fund", "2025-05-01", None)[0] == Decimal("0.20")
    assert cn_limit_pct("159915.SZ", "fund", "2025-05-01", None)[0] == Decimal("0.20")
    assert cn_limit_pct("159781.SZ", "fund", "2025-05-01", None)[0] == Decimal("0.20")
    assert cn_limit_pct("159500.SZ", "fund", "2025-05-01", None)[0] == Decimal("0.20")
    # Pre-2020-08-24 remains 10%
    assert cn_limit_pct("159915.SZ", "fund", "2020-08-21", None)[0] == Decimal("0.10")
    # Name-based recognition & non-20% ETFs remain 10% (no false positive on 创新药)
    assert cn_limit_pct("159999.SZ", "fund", "2025-05-01", None, name="科创创业50ETF")[0] == Decimal("0.20")
    assert cn_limit_pct("159999.SZ", "fund", "2025-05-01", None, name="创新药ETF")[0] == Decimal("0.10")
    assert cn_limit_pct("510300.SH", "fund", "2025-05-01", None, name="沪深300ETF")[0] == Decimal("0.10")

    lo, hi, _ = cn_price_limits("588000.SH", "fund", "2025-05-01", Decimal("1.000"), Decimal("0.001"), None)
    assert (lo, hi) == (Decimal("0.800"), Decimal("1.200"))
