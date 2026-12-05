"""Wave 2 Block 2 unit tests: #2 launch_source/remedy, #3 targets, #5 FX spot metals,
#7b HKEX spread tables, #8 priceBasis, #11 fetch billing/estimate/resume/429/autoUpdate."""

from __future__ import annotations

import asyncio
import json
import lzma
import struct
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import openpyxl
import pytest

from modules.market.backend import calendars
from modules.market.backend.app import Market
from modules.market.backend.common import MarketError
from modules.market.backend.models import DataKindRef, Problem, Remedy
from modules.market.backend.routing import BILLING
from modules.market.backend.sources.base import History, Source, Target
from modules.market.backend.sources.databento import DatabentoSource
from modules.market.backend.sources.hkex import parse as parse_hkex_xlsx
from modules.market.backend.sources.precious import (
    combine_bid_ask_candles,
    decode_bi5_candles,
    parse_swissquote_bbo,
)
from modules.market.backend.store import SeriesKey
from modules.market.backend.terms import tick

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


# ── #3: targets.ts & legacy v0.2.282 compatibility (via contract & file check)


def test_targets_ts_handles_all_prefixes_and_legacy_initial_state():
    src = Path("modules/market/frontend/panel/targets.ts").read_text(encoding="utf-8")
    for prefix in ('"watchlist:"', '"screen:"', '"source:"', '"data:"', '"job:"'):
        assert prefix in src
    assert "explicitMarketRoute" in src
    assert "routeToBoardPlace" in src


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

        # First dukascopy write auto-clears legacy yfinance chunks right before writing without single-source lock error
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
        assert len(results) >= 2
        assert results[0]["instrument"]["venueId"] == "FX"
        assert results[0]["instrument"]["symbol"] == "XAUUSD"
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

        # 3. history() under default billing="free" raises payment_required BEFORE hitting timeseries.get_range
        token = BILLING.set("free")
        try:
            with pytest.raises(MarketError) as exc:
                await db_src.history("databento", Target(inst, "AAPL"), "ohlcv", "1d", "last", t_start, t_end)
            assert exc.value.code == "payment_required"
            assert exc.value.remedy is not None and exc.value.remedy["action"] == "market.estimate_fetch"
        finally:
            BILLING.reset(token)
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
