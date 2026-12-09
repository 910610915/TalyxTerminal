"""Cross-module seam tests across Market and Quant: MT5 cold-start resolution, calendars, CFD exports, and FX."""
from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path

import numpy as np
import pandas as pd

from modules.market.backend import calendars
from modules.market.backend.app import Market
from modules.market.backend.public_inputs import Export, Search
from modules.market.backend.sources.mt5 import calendar_spec_for_rule, symbol_to_cfd_material
from modules.market.backend.store import SeriesKey
from modules.quant.backend import object_data, research_calendar, strategy_settings
from modules.quant.backend.work_records import digest
from modules.quant.native.cfd_execution import CALC_CFD, effective_nautilus_margin_init
from vocabulary.instruments import MarketInstrument, market_data_series


def _make_market(tmp_path: Path):
    return Market(None, tmp_path / "market")


def _seed_mt5_symbols(market, server: str = "MetaQuotes-Demo"):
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


def test_mt5_cold_start_resolve_case_preserving_and_per_server_tz(tmp_path):
    market = _make_market(tmp_path)
    mt5_src = _seed_mt5_symbols(market, "MetaQuotes-Demo")

    async def run():
        await market.registry.refresh("mt5")
        rec = (await market.instruments.resolve({"text": "mt5:MetaQuotes-Demo:EURUSD"}))["instrument"]
        assert rec["venueId"] == "mt5:MetaQuotes-Demo"
        assert rec["symbol"] == "EURUSD"

        raw_rec = (await market.instruments.resolve({"text": "mt5:metaquotes-demo:eurusd.raw"}))["instrument"]
        assert raw_rec["symbol"] == "EURUSD.raw"

        validated = Search.model_validate({"query": "mt5:MetaQuotes-Demo:USDJPY", "limit": 20}).model_dump(exclude_none=True)
        found = await market.instruments.search(validated)
        syms = [r["instrument"]["symbol"] for r in found["results"]]
        assert "USDJPY" in syms

        fx_sess = calendars.sessions("FX_24_5", dt.date(2024, 1, 2), dt.date(2024, 1, 3))
        assert fx_sess["timezone"] == "America/New_York"
        assert fx_sess["dayStart"] == "17:00"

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
        expected_start = int(dt.datetime(2024, 1, 1, 22, 0, tzinfo=dt.UTC).timestamp() * 1000)
        assert t_start == expected_start
        sun_evening_ms = int(dt.datetime(2024, 1, 7, 22, 30, tzinfo=dt.UTC).timestamp() * 1000)
        mon_label = research_calendar.label_of(sun_evening_ms, "1d", "America/New_York", day_start="17:00")
        assert dt.datetime.fromtimestamp(mon_label / 1000, dt.UTC).date() == dt.date(2024, 1, 8)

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


def test_market_quant_cfd_export_fx_pairs_cache_and_margins(tmp_path):
    market = _make_market(tmp_path)
    _seed_mt5_symbols(market, "MetaQuotes-Demo")

    async def run():
        await market.registry.refresh("mt5")
        eurusd = (await market.instruments.resolve({"text": "mt5:MetaQuotes-Demo:EURUSD"}))["instrument"]
        usdjpy = (await market.instruments.resolve({"text": "mt5:MetaQuotes-Demo:USDJPY"}))["instrument"]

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
                    sel_series = market_data_series(MarketInstrument.from_wire(eurusd), "quotes").to_dict()
                    res = await market.exports.export({
                        "selections": [{"instrument": eurusd, "series": sel_series}],
                        "start": str(jan_t - 86_400_000_000_000),
                        "end": str(feb_t + 86_400_000_000_000),
                        "fill": "none",
                        "format": "parquet",
                    })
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
        assert kept_files == {}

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

        d_ticks = digest({"data": {"s": 1}, "account": {"c": 1}, "executionMode": "ticks"})
        d_m1 = digest({"data": {"s": 1}, "account": {"c": 1}, "executionMode": "m1"})
        assert d_ticks != d_m1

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
        assert ni["marginMaint"] == expected_mi

    asyncio.run(run())
