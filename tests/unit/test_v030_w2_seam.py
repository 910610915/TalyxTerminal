"""Wave 2 Audit (#8) cross-module seam tests across Market <-> Quant."""
from __future__ import annotations

import asyncio
import datetime as dt
import gzip
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
from talyx_sdk import ContractError

ROOT = Path(__file__).resolve().parents[2]


def _make_market(tmp_path: Path):
    from modules.market.backend.app import Market

    return Market(None, tmp_path / "market")


def _seed_mt5_symbols(market, server: str = "MetaQuotes-Demo"):
    """Register MT5 symbols via Market's real cold-start mt5:* catalog path."""
    mt5_src = market.registry.entries["mt5"].source
    mt5_src._state["server"] = server
    mt5_src._state["inferredByServer"][server] = "eu"
    mt5_src._restore_cached_calendar()
    market_key = f"mt5:{server}"

    async def fake_catalog(_source_id, _scope, _environment, _cursor):
        return ([
            {
                "type": "listing",
                "market": market_key,
                "code": "EURUSD",
                "displaySymbol": "EURUSD",
                "nativeId": "EURUSD",
                "base": "EUR",
                "quote": "USD",
                "currency": "USD",
                "marketType": "cfd",
                "assetClass": "fx",
                "name": "Euro vs US Dollar",
                "calendarId": market_key,
            },
            {
                "type": "listing",
                "market": market_key,
                "code": "EURUSD.raw",
                "displaySymbol": "EURUSD.raw",
                "nativeId": "EURUSD.raw",
                "base": "EUR",
                "quote": "USD",
                "currency": "USD",
                "marketType": "cfd",
                "assetClass": "fx",
                "name": "Euro vs US Dollar Raw",
                "calendarId": market_key,
            },
            {
                "type": "listing",
                "market": market_key,
                "code": "USDJPY",
                "displaySymbol": "USDJPY",
                "nativeId": "USDJPY",
                "base": "USD",
                "quote": "JPY",
                "currency": "JPY",
                "marketType": "cfd",
                "assetClass": "fx",
                "name": "US Dollar vs Japanese Yen",
                "calendarId": market_key,
            },
        ], None)

    mt5_src.catalog = fake_catalog
    return mt5_src


# --------------------------------------------------------------------------- #1 & #4: MT5 resolution, cold-start catalog, calendar dayStart & per-server TZ
def test_mt5_cold_start_resolve_case_preserving_and_per_server_tz(tmp_path):
    from modules.market.backend import calendars
    from modules.market.backend.public_inputs import Search
    from modules.quant.backend import object_data, research_calendar

    market = _make_market(tmp_path)
    mt5_src = _seed_mt5_symbols(market, "MetaQuotes-Demo")

    async def run():
        await market.registry.refresh("mt5")
        # Cold start: DB has zero mt5 rows; resolve must discover mt5:* catalog and match case-insensitively
        rec = (await market.instruments.resolve({"text": "mt5:MetaQuotes-Demo:EURUSD"}))["instrument"]
        assert rec["venueId"] == "mt5:MetaQuotes-Demo"
        assert rec["symbol"] == "EURUSD"

        # Mixed-case lookup preserves exact broker symbol casing ("EURUSD.raw")
        raw_rec = (await market.instruments.resolve({"text": "mt5:metaquotes-demo:eurusd.raw"}))["instrument"]
        assert raw_rec["symbol"] == "EURUSD.raw"

        # Real Pydantic validation of Search input used by Quant's resolve_cfd_fx_pairs
        validated = Search.model_validate({"query": "mt5:MetaQuotes-Demo:USDJPY", "limit": 20}).model_dump(exclude_none=True)
        found = await market.instruments.search(validated)
        syms = [r["instrument"]["symbol"] for r in found["results"]]
        assert "USDJPY" in syms

        # #4: Calendar sessions expose dayStart; FX_24_5 is 17:00 America/New_York
        fx_sess = calendars.sessions("FX_24_5", dt.date(2024, 1, 2), dt.date(2024, 1, 3))
        assert fx_sess["timezone"] == "America/New_York"
        assert fx_sess["dayStart"] == "17:00"

        # Quant date_window & label_of honor FX_24_5 dayStart="17:00"
        class _CalCtx:
            async def call(self, action, args):
                assert action == "market.calendar.sessions"
                return calendars.sessions(
                    args["calendarId"],
                    dt.date.fromisoformat(args["startDate"]),
                    dt.date.fromisoformat(args["endDate"]),
                )

        t_start, _t_end = await research_calendar.date_window(
            _CalCtx(), "FX_24_5", "1d",
            object_data.day_ms("2024-01-02", False),
            object_data.day_ms("2024-01-02", True),
        )
        # 2024-01-02 FX_24_5 starts on 2024-01-01 17:00 EST = 2024-01-01 22:00 UTC
        expected_start = int(dt.datetime(2024, 1, 1, 22, 0, tzinfo=dt.UTC).timestamp() * 1000)
        assert t_start == expected_start
        # Sunday 2024-01-07 22:30 UTC (17:30 NY) belongs to trading day Monday 2024-01-08
        sun_evening_ms = int(dt.datetime(2024, 1, 7, 22, 30, tzinfo=dt.UTC).timestamp() * 1000)
        mon_label = research_calendar.label_of(sun_evening_ms, "1d", "America/New_York", day_start="17:00")
        assert dt.datetime.fromtimestamp(mon_label / 1000, dt.UTC).date() == dt.date(2024, 1, 8)

        # #4: Per-server inferredByServer persisted independently across servers
        from modules.market.backend.sources.mt5 import (
            calendar_spec_for_rule,
            symbol_to_cfd_material,
        )

        mt5_src._state["inferredByServer"]["Broker-A"] = "fixed:2"
        mt5_src._state["inferredByServer"]["Broker-B"] = "fixed:3"
        mt5_src._save_state()
        assert mt5_src._effective_rule("Broker-A") == "fixed:2"
        assert mt5_src._effective_rule("Broker-B") == "fixed:3"
        tz_a, ds_a = calendar_spec_for_rule(mt5_src._effective_rule("Broker-A"))
        cfd_a = symbol_to_cfd_material(
            {"contractSize": 100_000, "point": 0.00001, "digits": 5, "volumeMin": 0.01, "volumeMax": 100, "volumeStep": 0.01},
            "2024-01-01T00:00:00Z",
            timezone=tz_a,
            day_start=ds_a or "00:00",
        )
        assert cfd_a["timezone"] == "Etc/GMT-2"
        assert cfd_a["dayStart"] == "00:00"
        dummy = pd.DataFrame({"open": [1.1], "high": [1.2], "low": [1.0], "close": [1.15], "volume": [100]})
        terms, _venue = object_data.instrument_terms(rec, dummy, {"priceIncrement": "0.00001", "cfd": cfd_a})
        assert terms["timezone"] == "Etc/GMT-2"
        assert terms["dayStart"] == "00:00"
        assert abs(terms["referencePrice"] - 1.1) < 1e-12

    asyncio.run(run())


# --------------------------------------------------------------------------- #2, #3, #5, #6: Market <-> Quant CFD export, FX pairs, cache reuse & margins
def test_market_quant_cfd_export_fx_pairs_cache_and_margins(tmp_path):
    from modules.market.backend.public_inputs import Export, Search
    from modules.market.backend.store import SeriesKey
    from modules.quant.backend import object_data, strategy_settings
    from modules.quant.backend.work_records import digest
    from modules.quant.native.cfd_execution import CALC_CFD, effective_nautilus_margin_init

    market = _make_market(tmp_path)
    _seed_mt5_symbols(market, "MetaQuotes-Demo")

    async def run():
        await market.registry.refresh("mt5")
        eurusd = (await market.instruments.resolve({"text": "mt5:MetaQuotes-Demo:EURUSD"}))["instrument"]
        usdjpy = (await market.instruments.resolve({"text": "mt5:MetaQuotes-Demo:USDJPY"}))["instrument"]

        # Write two monthly quote partitions for EURUSD into Market's real SeriesStore
        q_key = SeriesKey(eurusd["instrumentId"], "quotes", "last", "regular", None, None, "production")
        jan_t = int(dt.datetime(2024, 1, 15, 10, 0, tzinfo=dt.UTC).timestamp() * 1e9)
        feb_t = int(dt.datetime(2024, 2, 15, 10, 0, tzinfo=dt.UTC).timestamp() * 1e9)
        market.store.write(q_key, {
            "time": np.array([jan_t, jan_t + 1_000_000_000], dtype=np.int64),
            "bid": np.array([1.0900, 1.0901], dtype=np.float64),
            "ask": np.array([1.0902, 1.0903], dtype=np.float64),
            "flags": np.array([6, 6], dtype=np.int32),
        }, source="mt5", revision=1)
        market.store.write(q_key, {
            "time": np.array([feb_t, feb_t + 1_000_000_000], dtype=np.int64),
            "bid": np.array([1.0800, 1.0801], dtype=np.float64),
            "ask": np.array([1.0802, 1.0803], dtype=np.float64),
            "flags": np.array([6, 6], dtype=np.int32),
        }, source="mt5", revision=2)

        # Write daily bars for USDJPY so freeze_cfd_fx_rates can read them via market.read_series
        jpy_key = SeriesKey(usdjpy["instrumentId"], "ohlcv", "last", "regular", "1d", None, "production")
        day_t = int(dt.datetime(2024, 1, 15, 0, 0, tzinfo=dt.UTC).timestamp() * 1e9)
        market.store.write(jpy_key, {
            "time": np.array([day_t, day_t + 86_400_000_000_000], dtype=np.int64),
            "close_time": np.array([day_t + 86_400_000_000_000, day_t + 2 * 86_400_000_000_000], dtype=np.int64),
            "open": np.array([145.0, 146.0], dtype=np.float64),
            "high": np.array([146.5, 147.0], dtype=np.float64),
            "low": np.array([144.5, 145.5], dtype=np.float64),
            "close": np.array([146.0, 146.8], dtype=np.float64),
            "volume": np.array([1000.0, 1100.0], dtype=np.float64),
            "spread": np.array([12.0, 14.0], dtype=np.float64),
        }, source="mt5", revision=1)

        # Real-schema ctx bridge: validates Search/Export inputs via Market's Pydantic models + executes task=True via platform.tasks.get
        tasks = {}
        kept_files = {}

        class _BridgeCtx:
            async def call(self, action, args):
                if action == "market.instruments.search":
                    validated = Search.model_validate(args).model_dump(exclude_none=True)
                    return await market.instruments.search(validated)
                if action == "market.instruments.get":
                    return {"items": [{"status": "ok", "instrument": usdjpy}], "nextCursor": None}
                if action == "market.fetch":
                    tid = f"t-{len(tasks) + 1}"
                    tasks[tid] = {"state": "completed", "result": {"failures": []}}
                    return {"taskId": tid}
                if action == "market.read_series":
                    return {
                        "columns": {
                            "time": [str(day_t), str(day_t + 86_400_000_000_000)],
                            "close": ["146.0", "146.8"],
                        },
                        "hasMoreBefore": False,
                        "nextBefore": None,
                        "revision": 1,
                        "source": None,
                    }
                if action == "market.export":
                    Export.model_validate(args)
                    # Convert symbols + data="quotes" -> selections as PublicActions.export does
                    from vocabulary.instruments import MarketInstrument, market_data_series

                    sel_series = market_data_series(MarketInstrument.from_wire(eurusd), "quotes").to_dict()
                    res = await market.exports.export({
                        "selections": [{"instrument": eurusd, "series": sel_series}],
                        "start": str(jan_t - 86_400_000_000_000),
                        "end": str(feb_t + 86_400_000_000_000),
                        "fill": "none",
                        "format": "parquet",
                    })
                    # Deliberately reverse files order to verify chronological range.start sorting
                    res["files"] = list(reversed(res["files"]))
                    tid = f"t-{len(tasks) + 1}"
                    tasks[tid] = {"state": "completed", "result": res}
                    return {"taskId": tid}
                if action == "platform.tasks.get":
                    return tasks[args["taskId"]]
                raise AssertionError(f"Unexpected action {action}")

            async def keep(self, ref, owner):
                p = market.handoff.path(ref["digest"])
                kept_files[(ref["digest"], owner)] = p
                return {**ref, "path": str(p)}

            def let_go(self, ref, owner):
                kept_files.pop((ref["digest"], owner), None)

        ctx = _BridgeCtx()
        since_ms = object_data.day_ms("2024-01-01", False)
        until_ms = object_data.day_ms("2024-02-28", True)

        # #2: freeze_quote_files via run_task + ISO Moment + range.start sorting + FileRef acquire/release
        run1_dir = tmp_path / "run1"
        sources = [{
            "instrument": eurusd,
            "nativeInstrument": "EURUSD.MT5_METAQUOTES-DEMO",
            "cfd": {"currencyBase": "EUR", "currencyProfit": "USD", "currencyMargin": "EUR"},
        }]
        frozen_q = await object_data.freeze_quote_files(ctx, sources, since_ms, until_ms, run1_dir, owner="r1")
        q_paths = frozen_q["EURUSD.MT5_METAQUOTES-DEMO"]
        assert len(q_paths) == 2
        assert "2024-01" in Path(q_paths[0]).name and "2024-02" in Path(q_paths[1]).name
        assert kept_files == {}  # FileRefs cleanly released after hardlinking

        # #3: resolve_cfd_fx_pairs + freeze_cfd_fx_rates for cross-currency CFD (USDJPY on USD account, currencyProfit=JPY)
        jpy_sources = [{
            "instrument": usdjpy,
            "nativeInstrument": "USDJPY.MT5_METAQUOTES-DEMO",
            "cfd": {"currencyBase": "USD", "currencyProfit": "JPY", "currencyMargin": "USD"},
        }]
        fx_pairs = await object_data.resolve_cfd_fx_pairs(ctx, jpy_sources, "USD")
        assert ("mt5:MetaQuotes-Demo", "JPY") in fx_pairs
        assert fx_pairs[("mt5:MetaQuotes-Demo", "JPY")]["symbol"] == "USDJPY"
        assert fx_pairs[("mt5:MetaQuotes-Demo", "JPY")]["invert"] is True

        fx_frozen = await object_data.freeze_cfd_fx_rates(ctx, fx_pairs, sources, since_ms, until_ms, run1_dir)
        assert fx_frozen is not None
        assert Path(fx_frozen["path"]).is_file()
        assert abs(fx_frozen["latest"]["USDJPY"] - 146.8) < 1e-9

        # #2: Execution mode changes cache key digest
        d_ticks = digest({"data": {"s": 1}, "account": {"c": 1}, "executionMode": "ticks"})
        d_m1 = digest({"data": {"s": 1}, "account": {"c": 1}, "executionMode": "m1"})
        assert d_ticks != d_m1

        # #5: strategy_settings.native_instrument preserves CFD effective_nautilus_margin_init & marginMaint == marginInit
        cfd_spec = {
            "calcMode": CALC_CFD, "contractSize": 100.0, "marginRate": 0.05,
            "currencyBase": "XAU", "currencyProfit": "USD", "currencyMargin": "USD",
        }
        expected_mi = str(effective_nautilus_margin_init(cfd_spec, 2400.0, leverage=100.0, account_currency="USD"))
        ni = strategy_settings.native_instrument(
            {"id": "XAUUSD.MT5", "type": "cfd", "referencePrice": 2400.0, "cfd": cfd_spec},
            {"exchange": {"leverage": 100.0}, "costs": {"commissionPerLot": 3.5}, "currency": "USD"},
            "cfd",
        )
        assert ni["marginInit"] == expected_mi
        assert ni["marginMaint"] == expected_mi  # Never 0.5 / leverage!

    asyncio.run(run())


# --------------------------------------------------------------------------- #7: q.can_short, Strategy cross-currency CFD accounting, talyx_quant.pyi
def test_talyx_quant_cfd_shorting_cross_currency_equity_and_pyi(monkeypatch):
    import sys
    from types import ModuleType

    from modules.quant import talyx_quant as q

    class Cfd:
        pass

    q._run_settings.clear()
    assert q.can_short(Cfd()) is True
    q._run_settings["shorting"] = "off"
    assert q.can_short(Cfd()) is False
    q._run_settings.clear()

    # Cross-currency Strategy._balance / equity / affordable on a USD account trading USDJPY (quote=JPY, base_currency=USD)
    class _Money:
        def __init__(self, v):
            self._v = float(v)

        def as_double(self):
            return self._v

        def as_decimal(self):
            return Decimal(str(self._v))

    class _Account:
        base_currency = "USD"
        account_type = "MARGIN"

        def balance_total(self, ccy):
            return _Money(10_000.0) if str(ccy) == "USD" else None

        def balance_free(self, ccy):
            return _Money(8_000.0) if str(ccy) == "USD" else None

    class _CfdInst:
        id = SimpleNamespace(venue="MT5")
        quote_currency = "JPY"
        settlement_currency = None
        raw_symbol = "USDJPY"
        margin_init = Decimal("0.01")
        info = {
            "cfd": {
                "currencyBase": "USD",
                "currencyProfit": "JPY",
                "currencyMargin": "USD",
                "contractSize": 100_000.0,
            }
        }

    _CfdInst.__name__ = "Cfd"

    # Build Strategy class with lightweight Nautilus Strategy stub so we test real Strategy methods in-process
    nt_mod = ModuleType("nautilus_trader")
    nt_mod.__path__ = []
    nt_model = ModuleType("nautilus_trader.model")
    nt_model.StrategyId = type("StrategyId", (), {})
    nt_trading = ModuleType("nautilus_trader.trading")
    nt_trading.__path__ = []
    nt_trading.Strategy = type("Strategy", (), {})
    nt_trading.StrategyConfig = type("StrategyConfig", (), {})
    nt_strat = ModuleType("nautilus_trader.trading.strategy")
    nt_strat.Strategy = nt_trading.Strategy
    monkeypatch.setitem(sys.modules, "nautilus_trader", nt_mod)
    monkeypatch.setitem(sys.modules, "nautilus_trader.model", nt_model)
    monkeypatch.setitem(sys.modules, "nautilus_trader.trading", nt_trading)
    monkeypatch.setitem(sys.modules, "nautilus_trader.trading.strategy", nt_strat)
    monkeypatch.syspath_prepend(str(ROOT / "modules" / "quant"))
    q.__dict__.pop("Strategy", None)
    try:
        StrategyCls = q.Strategy
        strat = object.__new__(StrategyCls)
        inst = _CfdInst()
        pos = SimpleNamespace(signed_qty="100000", avg_px_open=149.0)
        strat.instrument_ids = ["USDJPY.MT5"]
        strat.bar_types = []
        strat._ledger = SimpleNamespace(entries=[], _cfd_fx=lambda _ts: {"USDJPY": 150.0})
        strat._balances = {}
        strat._entries_seen = 0
        strat._balance_changed = -1
        strat.clock = SimpleNamespace(timestamp_ns=lambda: 1_700_000_000_000_000_000)
        strat.cache = SimpleNamespace(
            instrument=lambda _i: inst,
            account_for_venue=lambda _v: _Account(),
            positions_open=lambda instrument_id=None: [pos],
            quote=lambda _i: SimpleNamespace(bid_price=_Money(150.0), ask_price=_Money(150.02)),
        )

        # Open PnL = 100,000 * (150 - 149) = 100,000 JPY / 150 = 666.6667 USD
        eq = strat.equity()
        assert abs(eq - (10_000.0 + 100_000.0 / 150.0)) < 1e-4
        # Affordable must read USD free balance (8,000 USD) and convert JPY unit price (150 JPY -> 1 USD)
        aff = strat.affordable("USDJPY.MT5", 150.0)
        assert aff > 700_000.0  # ~8,000 / (1.0 * 1.01 * 0.01)
    finally:
        q.__dict__.pop("Strategy", None)

    # Verify talyx_quant.pyi has unit on all 4 param overloads + trading_day + rebalance_period_key
    pyi = (ROOT / "modules" / "quant" / "talyx_quant.pyi").read_text(encoding="utf-8")
    assert pyi.count("unit: str | None = None") == 4
    assert "def trading_day(" in pyi
    assert "def rebalance_period_key(" in pyi


# --------------------------------------------------------------------------- #8: Allocation inverse FX pair fallback (USDCNY=X with invert=True)
def test_allocation_runs_inverse_fx_fallback():
    from modules.quant.backend import allocation_runs

    cny_asset = {"instrumentId": "cn:000001", "displaySymbol": "000001", "currency": "CNY"}
    usdcny = {"instrumentId": "fx:USDCNY", "displaySymbol": "USDCNY=X", "symbol": "USDCNY=X", "currency": "CNY"}

    async def fake_resolve(_ctx, text):
        if text == "CNYUSD=X":
            raise ContractError("not_found", "CNYUSD=X not found")
        if text == "USDCNY=X":
            return usdcny
        raise AssertionError(f"Unexpected resolve {text}")

    async def fake_prepare(data):
        return {
            "info": {
                "instruments": [
                    {"instrumentId": item["instrument"]["instrumentId"], "column": item["instrument"]["displaySymbol"]}
                    for item in data["symbols"]
                ]
            }
        }

    orig = allocation_runs.resolve_text
    allocation_runs.resolve_text = fake_resolve
    try:
        ready, extras = asyncio.run(allocation_runs.with_pool_market(
            None,
            {"symbols": [{"instrument": cny_asset}]},
            {"currency": "USD"},
            [{"instrumentId": "cn:000001", "ticker": "000001", "currency": "CNY"}],
            fake_prepare,
        ))
    finally:
        allocation_runs.resolve_text = orig

    assert ready is not None
    assert extras["fxColumns"]["000001"] == {"column": "USDCNY=X", "invert": True}


# --------------------------------------------------------------------------- #9 & free crypto trades routing: Microstructure live shapes + resume + free routing
def test_microstructure_live_shapes_dedup_resume_and_free_crypto_trades_routing(tmp_path):
    market = _make_market(tmp_path)

    # Seed binance & okx BTC/USDT instruments for microstructure live & routing tests
    market.identity.upsert_contracts("binance", [{
        "venueId": "binance", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT", "base": "BTC", "quote": "USDT",
        "marketType": "spot", "assetClass": "crypto", "name": "BTC/USDT", "active": True,
        "calendarId": "24_7", "adjustmentEligible": False, "contractOrientation": "none",
    }])
    market.identity.upsert_contracts("okx", [{
        "venueId": "okx", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT", "base": "BTC", "quote": "USDT",
        "marketType": "spot", "assetClass": "crypto", "name": "BTC/USDT", "active": True,
        "calendarId": "24_7", "adjustmentEligible": False, "contractOrientation": "none",
    }])

    live_calls = []
    t0 = 1_704_067_200_000_000_000  # 2024-01-01 00:00:00 UTC

    async def fake_live(_source_id, _target, kind, _tf, price_basis="last", depth=None):
        live_calls.append((kind, price_basis, depth))
        if kind == "trades":
            # Emit exact ccxt_observations shape: "trades" with "rows" containing "amount" + duplicate trade id
            yield {"type": "subscribed", "mode": "live"}
            yield {"type": "trades", "rows": [
                {"id": "tx-1", "time": str(t0 + 1_000_000_000), "price": "42000.0", "amount": "0.5", "side": "buy"},
                {"id": "tx-2", "time": str(t0 + 2_000_000_000), "price": "42001.0", "amount": "0.25", "side": "sell"},
            ]}
            yield {"type": "trades", "rows": [
                {"id": "tx-1", "time": str(t0 + 1_000_000_000), "price": "42000.0", "amount": "0.5", "side": "buy"},  # duplicate!
                {"id": "tx-3", "time": str(t0 + 3_000_000_000), "price": "42002.0", "amount": "0.1", "side": "buy"},
            ]}
        elif kind == "order_book":
            # Emit ccxt_observations shape: "observation" with "row"
            yield {"type": "observation", "row": {
                "time": t0 + 5_000_000_000,
                "bids": [[42000.0, 1.5]],
                "asks": [[42001.0, 2.0]],
            }}

    from modules.market.backend.sources.base import History

    async def fake_history(*_args, **_kwargs):
        return History({}, empty_reason="source_has_none")

    ccxt_src = market.registry.entries["binance"].source
    ccxt_src.live = fake_live
    ccxt_src.history = fake_history

    async def run():
        # Populate coverage descriptors for trades routing check (no network needed)
        for sid in ("binance_files", "binance", "okx", "tardis"):
            if sid in market.registry.entries:
                await market.registry.refresh(sid)
        rec = (await market.instruments.resolve({"text": "binance:BTC/USDT"}))["instrument"]
        okx_rec = (await market.instruments.resolve({"text": "okx:BTC/USDT"}))["instrument"]

        # Free crypto trades routing: without Tardis key, binance trades chooses free binance (with BinanceFiles aggTrades archives); okx chooses free okx
        ranked_bn = market.registry.rank(rec, "trades")
        ranked_okx = market.registry.rank(okx_rec, "trades")
        assert ranked_bn and ranked_bn[0][0] == "binance"
        assert ranked_bn[0][1]["periods"][0].get("archives"), "binance trades row must declare BinanceFiles aggTrades archives"
        assert ranked_okx and ranked_okx[0][0] == "okx"

        # 1. Footprint session handles "trades" batches with "amount", deduplicates tx-1, and passes ("last", None)
        events = []
        async for ev in market.microstructure.footprint_session({
            "instrument": rec, "timeframe": "1m", "priceStep": 1.0,
        }):
            events.append(ev)
        updates = [e for e in events if e["type"] == "bar"]
        assert updates, "footprint_session must emit bar updates from ccxt 'trades' events"
        last_bar = updates[-1]["bar"]
        # 0.5 + 0.25 + 0.1 = 0.85 (tx-1 duplicate must NOT be double counted!)
        assert abs(last_bar["volume"] - 0.85) < 1e-9
        assert live_calls[0] == ("trades", "last", None)

        # 2. Recording loop handles "observation" (order_book) with ("last", 200) AND "trades" with dedup
        await market.microstructure._record_loop("rec-1", rec, "order_book", 0.0, "production")
        assert ("order_book", "last", 200) in live_calls
        ob_rows = market.microstructure.read_order_book(rec, t0, t0 + 10_000_000_000)
        assert len(ob_rows) == 1
        assert ob_rows[0]["bids"] and ob_rows[0]["asks"]

        # 3. Persisted recordings_doc entry is resumed on Market.start() (resume_recordings)
        market.microstructure.recordings_doc.write("rec-persisted", {
            "id": "rec-persisted",
            "instrumentId": rec["instrumentId"],
            "symbol": rec["displaySymbol"],
            "venue": rec["venueId"],
            "kind": "trades",
            "priceStep": 0.0,
            "environment": "production",
        })
        resumed = await market.microstructure.resume_recordings()
        assert resumed == 1
        assert "rec-persisted" in market.microstructure._tasks
        await asyncio.gather(*market.microstructure._tasks.values(), return_exceptions=True)
        await market.close()

    asyncio.run(run())


# --------------------------------------------------------------------------- #10 & #11: Panel priceBasis, crypto jobs expand, MT5 status, Gate auto-step, MergedStore
def test_panel_jobs_mt5_status_gate_autostep_and_merged_store(tmp_path, monkeypatch):
    from modules.market.backend.jobs import item_id
    from modules.market.backend.merged_store import MergedStore
    from modules.market.backend.panel import dataset_of
    from modules.market.backend.sources import mt5 as mt5_mod
    from modules.market.backend.sources.gate_files import parse_gate_orderbook_gz
    from modules.market.backend.store import SeriesKey

    market = _make_market(tmp_path)

    # #10 / R2-P1#8: dataset_of and item_id both distinguish non-last priceBasis
    assert dataset_of({"venue": "binance", "kind": "ohlcv", "timeframe": "1h", "priceBasis": "mark"}) == "binance|ohlcv|1h|mark"
    assert dataset_of({"venue": "binance", "kind": "ohlcv", "timeframe": "1h", "priceBasis": "last"}) == "binance|ohlcv|1h"
    assert item_id("binance:BTC/USDT", {"kind": "bars", "timeframe": "1h", "priceBasis": "mark"}) != item_id(
        "binance:BTC/USDT", {"kind": "bars", "timeframe": "1h", "priceBasis": "last"}
    )

    # #10: jobs.expand("crypto") expands distinct contract markets
    market.identity.upsert_contracts("binance", [{
        "venueId": "binance", "symbol": "ETH/USDT", "displaySymbol": "ETH/USDT", "base": "ETH", "quote": "USDT",
        "marketType": "spot", "assetClass": "crypto", "name": "ETH/USDT", "active": True,
        "calendarId": "24_7", "adjustmentEligible": False, "contractOrientation": "none",
    }])
    expanded, _unmapped, _failures = asyncio.run(market.jobs.expand([{"market": "crypto"}], None, None, "production"))
    assert any(r["venueId"] == "binance" and r["symbol"] == "ETH/USDT" for _lbl, r in expanded)

    # #10: MT5 cached_status exposes timezoneInferred, timezoneLabel, effectiveTimezoneRule & terminals with server/account/folder
    monkeypatch.setattr(mt5_mod, "discover_terminals", lambda: [{
        "label": "MetaTrader 5",
        "path": r"C:\MT5\terminal64.exe",
        "running": True,
    }])
    mt5_src = _seed_mt5_symbols(market, "ICMarkets-Demo")
    mt5_src._state["terminalPath"] = r"C:\MT5\terminal64.exe"
    mt5_src._state["account"] = {"login": 123456}
    status = mt5_src.cached_status()
    assert status["effectiveTimezoneRule"] == "eu"
    assert status["timezoneInferred"] is True
    assert status["timezoneLabel"]
    assert status["terminals"][0]["account"] == "123456"
    assert status["terminals"][0]["server"] == "ICMarkets-Demo"
    assert status["terminals"][0]["folder"] == "MetaTrader 5"

    # #11e: gate_files auto-derives price_step for sub-$1 pairs (e.g. DOGE $0.08)
    gz = tmp_path / "doge_ob.gz"
    rows_txt = "\n".join([
        json.dumps({"t": 1704067200000, "bids": [["0.08123", "100"]], "asks": [["0.08125", "200"]]}),
    ])
    gz.write_bytes(gzip.compress(rows_txt.encode("utf-8")))
    cols = parse_gate_orderbook_gz(gz.read_bytes())
    assert len(cols["time"]) == 1
    snap = json.loads(cols["levels"][0])
    assert snap["bids"] and snap["asks"]
    assert abs(snap["bids"][0][0] - 0.08123) < 0.001
    assert abs(snap["asks"][0][0] - 0.08125) < 0.001

    # #11g: MergedStore ignores non-production keys and marks years dirty on SeriesStore.delete
    merged = MergedStore(market)
    demo_key = SeriesKey("vi2_demo_eurusd", "ohlcv", "last", "regular", "1d", None, "demo")
    prod_key = SeriesKey("vi2_demo_eurusd", "ohlcv", "last", "regular", "1d", None, "production")
    assert merged._eligible(demo_key) is False
    assert merged._eligible(prod_key) is True
    t_ns = int(dt.datetime(2024, 6, 1, tzinfo=dt.UTC).timestamp() * 1e9)
    market.store.write(prod_key, {
        "time": np.array([t_ns], dtype=np.int64),
        "close_time": np.array([t_ns + 86_400_000_000_000], dtype=np.int64),
        "open": np.array([1.1]), "high": np.array([1.2]), "low": np.array([1.0]), "close": np.array([1.15]), "volume": np.array([10.0]),
    }, source="mt5", revision=1)
    market.merged._dirty_years.clear()
    market.store.delete(prod_key)
    assert 2024 in market.merged._dirty_years
