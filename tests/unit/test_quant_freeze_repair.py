"""Local Market storage -> public request/response models -> Quant freeze and consumers."""
import asyncio
import hashlib
import time
from contextlib import contextmanager
from types import SimpleNamespace

import numpy as np
import orjson
import pandas as pd
import pytest
from talyx_sdk import ContractError

from modules.market.backend import calendars, models, public_inputs, public_results
from modules.market.backend.app import Market
from modules.market.backend.store import SeriesKey
from modules.quant.backend import allocation_runs, market_inputs, research_inputs, strategy_inputs
from modules.quant.backend.data_freeze import DataFreezeStore, FreezeService, universe_request
from modules.quant.backend.freeze_extras import _daily, _terms
from modules.quant.backend.research_calendar import availability_ms
from modules.quant.native.allocation_prices import build_pool_panel, risk_free_per_bar
from modules.quant.native.market_facts import CandidateHistory
from modules.quant.native.signal_engine.panel import (
    SignalPanel,
    parse_industry_extra,
    parse_shares_extra,
)
from modules.quant.native.signal_values import expiry_ms
from modules.quant.quant_api.research import ResearchData
from vocabulary.instruments import MarketInstrument, ohlcv_series


class LocalMarket:
    """In-process public transport. Market owns all lookup, calculation and paging."""

    def __init__(self, root):
        self.market = Market(None, root, sources=[])
        self.calls = []
        self.actions = {
            "market.instruments.get": (public_inputs.Get, self.market.public.get, public_results.Matches),
            "market.read_series": (public_inputs.ReadSeries, self.market.public.series, models.DataReadOutput),
            "market.read_research": (
                public_inputs.Research,
                self.market.public.research,
                public_results.Research | public_results.ResearchFile,
            ),
            "market.instruments.terms": (public_inputs.Terms, self.market.public.terms, public_results.Terms),
            "market.calendar.sessions": (public_inputs.Sessions, self.market.public.sessions, public_results.Sessions),
            "market.estimate_fetch": (
                public_inputs.EstimateFetch,
                lambda req: self.market.public.estimate_fetch(req, SimpleNamespace(workspace_id="A", progress=None)),
                public_results.FetchEstimate,
            ),
        }

    async def call(self, name, args):
        from pydantic import TypeAdapter

        request, handler, response = self.actions[name]
        data = await handler(request.model_validate(args).model_dump(mode="json", exclude_unset=True))
        if hasattr(response, "model_validate"):
            wire = response.model_validate(data).model_dump_json(exclude_unset=True).encode()
        else:
            wire = TypeAdapter(response).dump_json(TypeAdapter(response).validate_python(data), exclude_unset=True)
        self.calls.append((name, len(wire)))
        assert len(wire) < 16 * 1024 * 1024
        return orjson.loads(wire)

    async def hand_over(self, path, name, *, move):
        return {"path": str(path), "bytes": path.stat().st_size, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

    def spot(self, venue, **overrides):
        inst = MarketInstrument(**{"venueId": venue, "symbol": "BTC/USDT", "displaySymbol": "BTCUSDT",
                                   "assetClass": "crypto", "marketType": "spot", "base": "BTC", "quote": "USDT",
                                   **overrides})
        self.market.identity.upsert_contracts(venue, [inst.to_dict()])
        return inst

    def listing(self, number, **overrides):
        symbol = f"US{number}"
        inst = MarketInstrument(**{"instrumentId": f"vi2_{number:032x}", "identityVersion": 2, "venueId": "US",
                                   "symbol": symbol, "displaySymbol": symbol, "assetClass": "equity", "marketType": "spot",
                                   "calendarId": "XNYS", "currency": "USD", "listedFrom": "1", "adjustmentEligible": True,
                                   **overrides})
        self.market.identity.adopt(inst.to_dict())
        return inst

    def seed(self, inst, times, timeframe="1m", *, basis="last", price=100):
        series = ohlcv_series(inst, timeframe, adjustment="raw" if inst.adjustmentEligible else None, price_basis=basis)
        key = SeriesKey(inst.instrumentId, "ohlcv", basis, series.sessionScope, timeframe)
        times = np.asarray(times, dtype=np.int64)
        closes = (calendars.session_closes(inst.calendarId, calendars.trading_day(inst.calendarId, times))
                  if timeframe == "1d" else times + pd.Timedelta(timeframe).value)
        values = np.arange(len(times), dtype=float) + price
        self.market.store.write(key, {"time": times, "close_time": closes,
                                     **{field: values for field in market_inputs.FIELDS}},
                                fetched=[(int(times[0]), int(closes[-1]))])
        return series.to_dict()


@pytest.mark.parametrize("timeframe,per_day", [("15m", 16), ("1h", 4)])
def test_intraday_sessions_count_lunch_holidays_and_completed_styles(tmp_path, timeframe, per_day):
    async def run():
        ctx = LocalMarket(tmp_path / "market")
        store = DataFreezeStore(tmp_path / "freeze")
        try:
            start, end = "2025-01-27", "2025-03-14"
            lower, upper = (pd.Timestamp(day, tz="Asia/Shanghai").value for day in (start, "2025-03-15"))
            opens, _ = calendars.bar_grid("XSHG", timeframe, lower, upper)
            stock = ctx.listing(1, venueId="CN", calendarId="XSHG", currency="CNY", listedFrom=str(opens[0]))
            ctx.seed(stock, opens, timeframe)
            result = await FreezeService(ctx, store, None).freeze_bars(
                symbols=[stock.instrumentId], start=start, end=end, timeframe=timeframe, export=False,
                signal={"filters": {"newListingDays": 2}})
            bars, info = store.read_bars(result["freezeId"])
            annual, _ = calendars.bar_grid("XSHG", timeframe, upper - 365 * 86_400_000_000_000, upper)
            assert info["barAnnualization"] == len(annual)
            assert info["dailyAnnualization"] == len(annual) // per_day
            assert bars["sessionDate"].unique()[:2].tolist() == ["2025-01-27", "2025-02-05"]
            bars["turnover"] = 1.
            panel = SignalPanel.from_bars(bars, info)
            mask, _ = panel.filter_mask(new_listing_days=2, illiquid_percentile=0)
            assert not mask[:2 * per_day].any() and mask[2 * per_day:, 0].all()
            assert expiry_ms(panel, 0)[per_day // 2 - 1] == bars.closeAt.iloc[per_day // 2]
            assert expiry_ms(panel, 0)[per_day - 1] == bars.closeAt.iloc[per_day]
            style = panel.styles()
            assert np.isnan(style["Liquidity"][:10 * per_day - 1]).all()
            assert style["Liquidity"][10 * per_day - 1, 0] == pytest.approx(np.log(per_day))
            assert np.isnan(style["Reversal"][:22 * per_day - 1]).all()
            assert style["Reversal"][22 * per_day - 1, 0] == pytest.approx(
                1 - bars.close.iloc[22 * per_day - 1] / bars.close.iloc[per_day - 1])
        finally:
            store.close()
            await ctx.market.close()
    asyncio.run(run())


def test_strategy_calendar_continues_past_half_day_without_extending_prices(tmp_path):
    async def run():
        ctx = LocalMarket(tmp_path / "market")
        store = DataFreezeStore(tmp_path / "freeze")
        try:
            inst = ctx.listing(1)
            dates = np.array(["2025-07-03", "2025-07-07"], dtype="datetime64[D]")
            ctx.seed(inst, calendars.local_midnight("XNYS", dates), "1d")
            result = await FreezeService(ctx, store, None).freeze_bars(
                symbols=[inst.instrumentId], start="2025-07-03", end="2025-07-03", export=False,
                strategy={"benchmark": {"kind": "none"}, "riskFree": {"basis": "zero"}})
            bars, info = store.read_bars(result["freezeId"])
            assert bars["sessionDate"].tolist() == ["2025-07-03"]
            assert bars["closeAt"].iat[0] == pd.Timestamp("2025-07-03T17:00Z").value // 1_000_000
            assert sorted(info["calendars"]["XNYS"]["sessions"])[:2] == ["2025-07-03", "2025-07-07"]
        finally:
            store.close()
            await ctx.market.close()
    asyncio.run(run())


def test_daily_observation_records_the_later_publication(tmp_path):
    async def run():
        ctx = LocalMarket(tmp_path)
        try:
            benchmark = ctx.listing(1, symbol="SPY", assetClass="fund")
            times = calendars.local_midnight("XNYS", np.array(["2025-02-03"], dtype="datetime64[D]"))
            ctx.seed(benchmark, times, "1d")
            public = ctx.call

            async def delayed(name, args):
                page = await public(name, args)
                if name == "market.read_series":
                    page["columns"]["knownAt"] = [str(int(t) + 1) for t in page["columns"]["closeTime"]]
                    return models.DataReadOutput.model_validate(page).model_dump(mode="json", exclude_unset=True)
                return page

            ctx.call = delayed
            payload = await _daily(ctx, "US:SPY", "2025-02-03", "2025-02-03", adjusted=True)
            row = payload["rows"][0]
            assert row["knownAt"] == row["closeAt"] + 1
        finally:
            await ctx.market.close()
    asyncio.run(run())


@pytest.mark.parametrize("mixed", [False, True])
def test_auxiliary_release_never_moves_a_portfolio_decision(tmp_path, mixed):
    from tests.unit.quant_clocks import sample_clock

    index = pd.date_range("2025-02-03", periods=3)
    days = index.as_unit("ms").asi8
    deadlines = days + 20 * 3_600_000
    raw = pd.DataFrame({"closeTime": deadlines * 1_000_000, "knownAt": deadlines * 1_000_000})
    raw.loc[1, "knownAt"] += 1
    released = availability_ms(raw, deadlines)
    assert released.tolist() == [deadlines[0], deadlines[1] + 1, deadlines[2]]
    rows = [{"label": int(day), "knownAt": int(at), "close": value}
            for day, at, value in zip(days, released, [1., 3., 2.], strict=True)]
    extra = {"fx": {"byInstrument": {"FX:EUR_USD": {"rows": rows, "invert": False}}},
             "benchmark": {"byInstrument": {"SPY": {"rows": rows, "instrument": {"instrumentId": "b"}}}},
             "riskFree": {"byInstrument": {"^IRX": {"rows": rows}}}}
    bars = pd.DataFrame()
    info = {"instruments": [], "calendars": {"US": sample_clock(index, 14, 20)}}
    if mixed:
        info["calendars"]["CN"] = sample_clock(index, 1, 7)
        info["instruments"].append({"instrumentId": "a", "column": "A", "calendarId": "CN"})
        bars = pd.DataFrame({"label": days, "time": days, "sessionDate": index.strftime("%Y-%m-%d"),
                             "openAt": days + 3_600_000, "closeAt": days + 7 * 3_600_000, "knownAt": deadlines + 5000,
                             "column": "A", "instrumentId": "a", "close": 100.})
    store = DataFreezeStore(tmp_path)
    try:
        fid = store.write_freeze(fingerprint_payload={}, timeframe="1d", start_date="2025-02-03",
                                 end_date="2025-02-05", bars=bars, info=info, extras=extra)["freezeId"]
        material, info = allocation_runs._read_allocation_material(
            store, fid, {"strategy": pd.Series([0., 0., 0.], index=index)}, {"strategy": "US"})
        for name in ("FX:EUR_USD", "benchmark:b"):
            assert material.loc[material.column == name, "close"].tolist() == [1., 1., 2.]
        spec = allocation_runs._risk_free_spec({"risk_free": "tbill"}, info)
        rates = risk_free_per_bar(spec, index, 252, decisions=deadlines)
        assert (rates * 25200).tolist() == pytest.approx([1., 1., 2.])
        # A still older close released after a newer observation must not override it.
        spec["rows"][0][0] = int(deadlines[2])
        late = risk_free_per_bar(spec, index, 252, decisions=deadlines)
        assert late.iloc[:2].isna().all() and late.iloc[2] == pytest.approx(2 / 25200)
        historical = store.write_freeze(
            fingerprint_payload={}, timeframe="1d", start_date="2025-02-03", end_date="2025-02-05",
            bars=bars, info={"instruments": info["instruments"]}, extras=extra)["freezeId"]
        with pytest.raises(ContractError) as exc:
            allocation_runs._read_allocation_material(store, historical, strategy_calendars={"strategy": "US"})
        assert exc.value.code == "unavailable"
        assert store.read_extra(historical, "benchmark") == extra["benchmark"]
    finally:
        store.close()


def test_bounded_and_open_windows_across_pages(tmp_path):
    async def run():
        ctx = LocalMarket(tmp_path)
        try:
            inst = ctx.spot("binance")
            times = pd.date_range("2025-01-01", periods=12000, freq="min", tz="UTC").as_unit("ns").asi8
            series = ctx.seed(inst, times)
            upper = int(times[-1]) + 1
            bounded, _ = await market_inputs.read_window(ctx, series, int(times[0]), upper)
            latest, _ = await market_inputs.read_window(ctx, series, int(times[0]), None)
            pd.testing.assert_frame_equal(bounded, latest)
            assert len(bounded) == 12000
            assert bounded["time"].iloc[[10000, -1]].tolist() == [times[10000], times[-1]]
            empty, _ = await market_inputs.read_window(ctx, series, upper, upper + 1)
            assert empty.empty

            original = ctx.call

            async def revise(name, args):
                result = await original(name, args)
                if len(result["columns"]["time"]) == 10000:
                    ctx.seed(inst, times, price=200)
                return result

            ctx.call = revise
            with pytest.raises(ContractError, match="between pages"):
                await market_inputs.read_window(ctx, series, int(times[0]), upper)
        finally:
            await ctx.market.close()
    asyncio.run(run())


def test_empty_factor_material_has_all_metadata(tmp_path):
    async def run():
        ctx = LocalMarket(tmp_path)
        try:
            ids = [ctx.listing(i).instrumentId for i in range(170)]
            result = await research_inputs.read_pages(ctx, {"symbols": ids, "data": "factors",
                                                           "fill": "none", "asOf": "2025-02-06"})
            assert result["rows"] == []
            assert [entry["instrumentId"] for entry in result["coverage"]] == ids
        finally:
            await ctx.market.close()
    asyncio.run(run())


@pytest.mark.parametrize(("count", "start"), [(31, "2020-01-01"), pytest.param(500, "2015-01-01", marks=pytest.mark.slow)])
def test_market_terms_respect_wire_budget(tmp_path, count, start):
    async def run():
        ctx = LocalMarket(tmp_path)
        try:
            end = "2024-12-31"
            days = calendars.sessions("XNYS", pd.Timestamp(start).date(), pd.Timestamp(end).date())["sessions"]
            times = calendars.local_midnight("XNYS", np.array([d["date"] for d in days], dtype="datetime64[D]"))
            ids = []
            for i in range(count):
                inst = ctx.listing(i)
                ctx.seed(inst, times, "1d")
                ids.append(inst.instrumentId)
            actual = []
            async for items in market_inputs.term_pages(ctx, {"symbols": ids, "start": start, "end": end}):
                for item in items:
                    sessions = item["stock"]["sessions"]
                    assert len(sessions) == len(days)
                    assert sessions[-1]["sessionDate"] == end
                    actual.append(item["instrumentId"])
            assert actual == ids
            assert len(ctx.calls) > 1
            print(count, len(days), len(ctx.calls), sum(size for _, size in ctx.calls), max(size for _, size in ctx.calls))
        finally:
            await ctx.market.close()
    asyncio.run(run())


def test_real_calendar_identity_and_partition_recovery(tmp_path):
    async def run():
        ctx = LocalMarket(tmp_path / "market")
        store = DataFreezeStore(tmp_path / "freeze")
        service = FreezeService(ctx, store, None)
        try:
            times = pd.date_range("2025-02-03", periods=3, freq="D", tz="UTC").as_unit("ns").asi8
            for venue in ("binance", "okx"):
                inst = ctx.spot(venue)
                ctx.seed(inst, times, "1d")
            req = {"symbols": ["binance:BTC/USDT", "okx:BTC/USDT"], "start": "2025-02-03", "end": "2025-02-05"}
            result = await service.freeze_bars(**req)
            fid = result["freezeId"]
            frame, info = store.read_bars(fid)
            assert set(frame["column"]) == {"BTCUSDT@binance", "BTCUSDT@okx"}
            assert frame["instrumentId"].nunique() == len(info["partitions"]) == 2
            with store._conn:
                store._conn.execute("DELETE FROM freezes WHERE freeze_id=?", (fid,))
            again = await service.freeze_bars(**req)
            assert again["freezeId"] == fid and store.get(fid)["meta"] == info
            newer = await service.freeze_bars(**req, extras=["funding"])
            fid2 = newer["freezeId"]
            assert fid2 != fid and store.read_extra(fid, "funding") is None
            assert store.get(fid2)["meta"]["partitions"] == info["partitions"]
            for part in info["partitions"]:
                assert (store.freeze_dir(fid) / part["file"]).samefile(store.freeze_dir(fid2) / part["file"])
            store.add_ref(fid, "run", "a", "A")
            store.add_ref(fid, "run", "b", "B")
            store.remove_workspace_refs("A")
            assert store.sweep_unused(cooldown_seconds=0) == [fid2]
            with store.lease(fid):
                store.remove_workspace_refs("B")
                assert store.sweep_unused(cooldown_seconds=0) == []
                pd.testing.assert_frame_equal(store.read_bars(fid)[0], frame)
            assert store.sweep_unused() == []
            assert store.sweep_unused(cooldown_seconds=0) == [fid]
            assert not list(store.blocks.iterdir())
        finally:
            store.close()
            await ctx.market.close()
    asyncio.run(run())


def test_cn_fx_and_us_times(tmp_path):
    async def run():
        ctx = LocalMarket(tmp_path / "market")
        store = DataFreezeStore(tmp_path / "freeze")
        try:
            service = FreezeService(ctx, store, None)
            for i, (venue, cal, dates, expected) in enumerate((
                ("CN", "XSHG", ["2025-02-05"], ["2025-02-05T01:30Z"]),
                ("FX", "FX_24_5", ["2025-02-03"], ["2025-02-02T22:00Z"]),
                ("US", "XNYS", ["2025-02-05", "2025-06-02"], ["2025-02-05T14:30Z", "2025-06-02T13:30Z"]),
            )):
                inst = ctx.listing(i, venueId=venue, calendarId=cal, adjustmentEligible=venue != "FX",
                                   assetClass="precious_metal" if venue == "FX" else "equity")
                ctx.seed(inst, calendars.local_midnight(cal, np.array(dates, dtype="datetime64[D]")), "1d")
                result = await service.freeze_bars(symbols=[inst.instrumentId], start=dates[0], end=dates[-1])
                frame, info = store.read_bars(result["freezeId"])
                assert frame["sessionDate"].tolist() == dates
                assert frame["openAt"].tolist() == [pd.Timestamp(at).value // 1_000_000 for at in expected]
                assert info["coverage"]["end"] == dates[-1]
        finally:
            store.close()
            await ctx.market.close()
    asyncio.run(run())


def test_single_identity_reaches_all_consumers(tmp_path):
    async def run():
        ctx = LocalMarket(tmp_path / "market")
        store = DataFreezeStore(tmp_path / "freeze")
        try:
            service = FreezeService(ctx, store, None)
            times = pd.date_range("2025-02-03", periods=3, freq="D", tz="UTC").as_unit("ns").asi8
            insts = [ctx.spot("binance"), ctx.spot("okx")]
            for i, inst in enumerate(insts):
                ctx.seed(inst, times, "1d", price=100 + i)
            names = [i.instrumentId for i in insts]
            spec = {"symbols": names, "start": "2025-02-03", "end": "2025-02-05"}
            freeze = await service.freeze_bars(**spec)
            fid = freeze["freezeId"]
            frame, info = store.read_bars(fid)
            expected = {"BTCUSDT@binance", "BTCUSDT@okx"}
            panel = SignalPanel.from_bars(frame, info)
            assert set(panel.columns) == expected
            md, _, _ = strategy_inputs.load_market_data_from_freeze(store, fid, {})
            assert {sp.symbol for sp in md.specs} == expected
            assert md.raw_close[0].tolist() == [100.0, 101.0]
            pool = allocation_runs._reconcile_pool_rows_with_bars([{"instrumentId": i} for i in names], frame, info)
            assert {r["ticker"] for r in pool} == expected
            book = ResearchData(frame, info)
            book.readable = True
            assert set(book.close.columns) == expected
            with pytest.raises(ContractError) as caught:
                await service.freeze_bars(**{**spec, "symbols": names + ["vi2_" + "f" * 32]})
            assert caught.value.code == "not_found" and "vi2_" in caught.value.message
            # v0.3.9 C1: freeze_bars is decoupled from Strategy admission (options remain blocked at freeze;
            # inverse swap, futures, and non-MT5 CFD are blocked at Strategy admission rather than freeze).
            opt = ctx.spot("okx", marketType="option")
            with pytest.raises(ContractError) as caught:
                await service.freeze_bars(**{**spec, "symbols": [opt.instrumentId]})
            assert caught.value.code == "unsupported"
        finally:
            store.close()
            await ctx.market.close()
    asyncio.run(run())


def test_code_timeline_industry_and_membership(tmp_path):
    async def run():
        ctx = LocalMarket(tmp_path / "market")
        store = DataFreezeStore(tmp_path / "freeze")
        try:
            service = FreezeService(ctx, store, None)
            days = np.array(["2025-01-21", "2025-01-22", "2025-01-23", "2025-01-24"], dtype="datetime64[D]")
            times = calendars.local_midnight("XNYS", days)
            index = ctx.listing(2, symbol="INDEX", assetClass="index", adjustmentEligible=False)
            inst = ctx.listing(3, symbol="NEW", displaySymbol="NEW")
            ctx.seed(inst, times, "1d")
            iid = inst.instrumentId
            spec = {"start": "2025-01-21", "end": "2025-01-24"}
            before = await service.freeze_bars(symbols=[iid], **spec)
            ctx.market.identity.set_code_periods(iid, "US", [("TEST", int(times[0]), int(times[2])), ("NEW", int(times[2]), None)])
            after = await service.freeze_bars(symbols=[iid], **spec)
            old_info = store.read_bars(before["freezeId"])[1]
            new_info = store.read_bars(after["freezeId"])[1]
            assert before["freezeId"] != after["freezeId"]
            assert [c["code"] for c in old_info["instruments"][0]["codes"]] == ["NEW"]
            assert [c["code"] for c in new_info["instruments"][0]["codes"]] == ["TEST", "NEW"]
            assert old_info["partitions"] == new_info["partitions"]
            ctx.market.research.documents["members"].write(index.instrumentId, {
                "source": "local", "revision": 1,
                "rows": [{"code": "NEW", "knownAt": str(times[1]), "from": str(times[2]), "until": None}]})
            ctx.market.research.documents["classification"].write(iid, {
                "source": "local", "revision": 2, "rows": [
                    {"scheme": "test", "level": "sector", "code": "T", "name": "Tech", "knownAt": str(times[0]),
                     "from": str(times[1]), "until": str(times[3])}]})
            with pytest.raises(ContractError):
                universe_request({"universe": "code"})
            req = universe_request({"universe": "code", "candidates": {"index": {"symbol": index.instrumentId}}})
            selected = await service.freeze_bars(**req, **spec, extras=["industry"])
            bars, info = store.read_bars(selected["freezeId"])
            assert info["requested"]["byCode"]
            assert bars["isMember"].tolist() == [False, False, True, True]
            panel = SignalPanel.from_bars(bars, info)
            assert panel.member[:, 0].tolist() == [False, False, True, True]
            md, _, _ = strategy_inputs.load_market_data_from_freeze(store, selected["freezeId"], {})
            assert md.membership[:, 0].tolist() == [False, False, True, True]
            history = CandidateHistory(bars, info)
            assert not history.at(int(panel.close_times[1]))
            visible = history.at(int(panel.close_times[2]))
            assert visible[0]["symbol"] == "NEW" and "delistedAt" not in visible[0]
            assert history.select(int(panel.close_times[2]), lambda _at, rows: [r["instrumentId"] for r in rows]) == (iid,)
            with pytest.raises(ValueError):
                history.select(int(panel.close_times[1]), lambda _at, _rows: [iid])
            extra = store.read_extra(selected["freezeId"], "industry")
            industries = parse_industry_extra(extra, panel.dates, panel.columns, info, close_times=panel.close_times)
            assert industries.iloc[:, 0].fillna("absent").tolist() == ["absent", "Tech", "Tech", "absent"]
        finally:
            store.close()
            await ctx.market.close()
    asyncio.run(run())


def test_funding_and_mark_versions_are_independent(tmp_path):
    async def run():
        ctx = LocalMarket(tmp_path / "market")
        store = DataFreezeStore(tmp_path / "freeze")
        try:
            service = FreezeService(ctx, store, None)
            inst = ctx.spot("okx", symbol="BTC/USDT:USDT", marketType="swap", contractOrientation="linear",
                            settle="USDT", contractSize="0.01")
            iid = inst.instrumentId
            times = pd.date_range("2025-02-03", periods=120, freq="h", tz="UTC").as_unit("ns").asi8
            ctx.seed(inst, times, "1h")
            ctx.seed(inst, times, "1h", basis="mark", price=200)
            run = {"exchange": {"stopTrigger": "mark"}}
            req = {"symbols": [iid], "timeframe": "1h", "start": "2025-02-03", "end": "2025-02-07",
                   "extras": ["funding"], "strategy": run, "export": False}
            empty = await service.freeze_bars(**req)
            key = SeriesKey(iid, "funding_rate", "last", "continuous", None)
            manifests = []
            for rate in (0.0001, 0.0009):
                ctx.market.store.write(key, {"time": times[::8], "rate": np.full(15, rate), "intervalHours": np.full(15, 8.0)},
                                       fetched=[(int(times[0]), int(times[-1]) + 1)])
                result = await service.freeze_bars(**req)
                manifests.append(result["freezeId"])
            assert store.read_extra(empty["freezeId"], "funding")["byInstrument"][iid] == []
            assert len(set(manifests + [empty["freezeId"]])) == 3
            for fid, rate in zip(manifests, (0.0001, 0.0009), strict=True):
                funding = store.read_extra(fid, "funding")["byInstrument"]
                assert len(funding[iid]) == 15
                assert funding[iid][1]["rate"] == rate and funding[iid][1]["mark"] == 207.0
                md, _, _ = strategy_inputs.load_market_data_from_freeze(store, fid, run, funding_payload=funding)
                assert md.mark_close[0, 0] == 200 and md.specs[0].contract_multiplier == 0.01
            ctx.seed(inst, times, "1h", basis="mark", price=300)
            revised = await service.freeze_bars(**req)
            assert revised["freezeId"] not in manifests
            assert store.read_extra(manifests[-1], "mark")["byInstrument"][iid][0]["close"] == "200"
            with pytest.raises(ContractError):
                await service.freeze_bars(**{**req, "strategy": {"exchange": {"stopTrigger": "index"}}})
        finally:
            store.close()
            await ctx.market.close()
    asyncio.run(run())


def test_benchmark_rate_actions_and_fx_are_frozen(tmp_path):
    async def run():
        ctx = LocalMarket(tmp_path / "market")
        store = DataFreezeStore(tmp_path / "freeze")
        try:
            service = FreezeService(ctx, store, None)
            stock = ctx.listing(1, symbol="TEST")
            benchmark = ctx.listing(2, symbol="SPY", assetClass="fund")
            rate = ctx.listing(3, symbol="^IRX", assetClass="rate", adjustmentEligible=False)
            fx = ctx.listing(4, symbol="CNY=X", assetClass="fx", calendarId="24_7", venueId="FX", adjustmentEligible=False)
            eur = ctx.listing(5, symbol="EURUSD=X", assetClass="fx", calendarId="24_7", venueId="FX", adjustmentEligible=False)
            dates = np.array(["2025-02-03", "2025-02-04", "2025-02-05"], dtype="datetime64[D]")
            times = calendars.local_midnight("XNYS", dates)
            for inst, price in ((stock, 100), (benchmark, 200), (rate, 4), (fx, 7), (eur, 1.1)):
                ctx.seed(inst, calendars.local_midnight(inst.calendarId, dates), "1d", price=price)
            req = {"symbols": [stock.instrumentId], "start": "2025-02-03", "end": "2025-02-05", "export": False,
                   "extras": ["limits", "corporate_actions"],
                   "allocation": {"base": "USD", "currencies": ["CNY", "EUR"], "benchmark": ["US:SPY"], "irx": True}}
            first = await service.freeze_bars(**req)
            original = first["freezeId"]
            ctx.seed(benchmark, times, "1d", price=300)
            second = await service.freeze_bars(**req)
            ctx.seed(rate, times, "1d", price=9)
            third = await service.freeze_bars(**req)
            ctx.seed(fx, calendars.local_midnight("24_7", dates), "1d", price=9)
            fourth = await service.freeze_bars(**req)
            event = {"exDate": str(times[1]), "knownAt": str(times[2])}
            ctx.market.actions.write(stock.instrumentId, [
                {**event, "kind": "split", "ratio": "1.5"},
                {**event, "kind": "cash_dividend", "amount": "2", "currency": "USD"},
            ], start=int(times[0]), end=int(times[-1])+1, source="local", revision=777)
            fifth = await service.freeze_bars(**req)
            assert len({r["freezeId"] for r in (first, second, third, fourth, fifth)}) == 5
            material, info = allocation_runs._read_allocation_material(store, original)
            assert info["rates"][0]["close"] == 4
            assert material.query("column == 'FX:CNY_USD'").iloc[0]["close"] == pytest.approx(1 / 7)
            assert material.query("column == 'FX:EUR_USD'").iloc[0]["close"] == pytest.approx(1.1)
            assert store.read_extra(original, "benchmark")["byInstrument"]["US:SPY"]["rows"][0]["close"] == 200
            assert not store.read_extra(original, "corporate_actions")["byInstrument"]
            updated = store.read_extra(fifth["freezeId"], "corporate_actions")["byInstrument"][stock.instrumentId]
            assert len(updated) == 1 and updated[0]["cashDividend"] == 2 and updated[0]["ratio"] == 1.5
            bars = store.read_bars(fifth["freezeId"])[0]
            assert bars["mp"].tolist() == pytest.approx([0.98 / 1.5, 0.98 / 1.5, 1.0])
            md_event, _, _ = strategy_inputs.load_market_data_from_freeze(
                store, fifth["freezeId"], {}, corporate_actions_payload={stock.instrumentId: updated})
            assert md_event.corporate_actions[0][0].ex_time_ns == md_event.open_times_ns[2]
            md, _, _ = strategy_inputs.load_market_data_from_freeze(store, original, {})
            values, _ = await strategy_inputs.resolve_risk_free_for_run(store, {"basis": "irx"}, md, 252, original)
            assert values[0] == pytest.approx(0.04 / 252)
            prices, _, _ = await strategy_inputs.resolve_benchmark_for_run(store, {"kind": "symbol", "symbol": "US:SPY"}, md, original)
            assert prices.tolist() == [200, 201, 202]
        finally:
            store.close()
            await ctx.market.close()
    asyncio.run(run())


def test_fx_moves_revalue_a_closed_market_without_making_it_tradable():
    dates = pd.date_range("2025-02-03", periods=4).as_unit("ms").asi8
    bars = pd.DataFrame([{"label": int(d), "column": c, "close": p}
                         for c, prices in {"A": [10, None, 10, 10], "B": [5, 5, 5, 5], "FX:EUR_USD": [1, 1.1, 1.2, 1.3]}.items()
                         for d, p in zip(dates, prices, strict=True) if p is not None])
    settings = {"currency": "USD", "pool": [{"ticker": "A", "currency": "EUR"}, {"ticker": "B", "currency": "USD"}]}
    panel = build_pool_panel(bars, ["A", "B"], settings=settings)
    assert panel["unionReturns"].iloc[0]["A"] == pytest.approx(0.1)
    assert not panel["tradedMask"].iloc[0]["A"]
    with pytest.raises(ValueError, match="Missing FX"):
        build_pool_panel(bars[bars["column"] != "FX:EUR_USD"], ["A", "B"], settings=settings)


def test_collection_rechecks_references_and_recency_across_store_instances(tmp_path):
    store = DataFreezeStore(tmp_path)
    peer = DataFreezeStore(tmp_path)
    try:
        bars = pd.DataFrame({"instrumentId": ["i"], "column": ["s"], "label": [1], "time": [1]})
        inputs = dict(timeframe="1d", start_date="2025-01-02", end_date="2025-01-02", bars=bars, info={})
        fid = store.write_freeze(**inputs, fingerprint_payload={"source": 1})["freezeId"]
        with store._conn:
            store._conn.execute("UPDATE freezes SET last_used_at=0")
        original = store._write
        cutoff = int(time.time() * 1000) - 1000

        @contextmanager
        def update_during_scan():
            peer.touch(fid)
            with original():
                yield

        store._write = update_during_scan
        assert store.sweep_unused(cooldown_seconds=0, now_ms=cutoff) == []
        assert store.get(fid)["lastUsedAt"] > cutoff

        @contextmanager
        def add_during_scan():
            peer.add_ref(fid, "run", "new", "new-user")
            with original():
                yield

        store._write = add_during_scan
        assert store.sweep_unused(cooldown_seconds=0, now_ms=cutoff + 10000) == []
        assert fid in store.active_ref_ids()
        store._write = original
        peer.remove_ref("run", "new")
        with peer.lease(fid):
            assert store.sweep_unused(cooldown_seconds=0, now_ms=cutoff + 10000) == []
        assert not store.leased_ids()
        assert store.sweep_unused(cooldown_seconds=0, now_ms=cutoff + 10000) == [fid]
    finally:
        store.close()
        peer.close()


def test_corrupted_or_old_material_cannot_be_used_as_current(tmp_path):
    store = DataFreezeStore(tmp_path)
    try:
        bars = pd.DataFrame({"instrumentId": ["i"], "column": ["s"], "label": [1], "time": [1]})
        inputs = dict(timeframe="1d", start_date="2025-01-02", end_date="2025-01-02", bars=bars, info={},
                      fingerprint_payload={"source": 1})
        fid = store.write_freeze(**inputs)["freezeId"]
        part = store.get(fid)["meta"]["partitions"][0]
        (store.freeze_dir(fid) / part["file"]).write_bytes(b"broken")
        with pytest.raises(ContractError, match="checksum"):
            store.read_bars(fid)
        with pytest.raises(ContractError, match="checksum"):
            store.write_freeze(**inputs)
        with store._conn:
            store._conn.execute("UPDATE freezes SET meta='{}' WHERE freeze_id=?", (fid,))
        with pytest.raises(ContractError) as old:
            store.read_bars(fid)
        assert old.value.code == "unavailable"
        assert store.get(fid)["meta"] == {}
    finally:
        store.close()


def test_nanosecond_delisting_and_future_settlement(tmp_path):
    async def run():
        ctx = LocalMarket(tmp_path / "market")
        store = DataFreezeStore(tmp_path / "freeze")
        try:
            inst = ctx.listing(7, venueId="CN", calendarId="XSHG", currency="CNY", delistedAt="1738713600000000000")
            times = calendars.local_midnight("XSHG", np.array(["2025-01-24", "2025-01-27"], dtype="datetime64[D]"))
            ctx.seed(inst, times, "1d")
            service = FreezeService(ctx, store, None)
            result = await service.freeze_bars(symbols=[inst.instrumentId], start="2025-01-24", end="2025-01-27")
            fid = result["freezeId"]
            bars, info = store.read_bars(fid)
            assert info["instruments"][0]["delistedAt"] == 1738713600000
            md, _, _ = strategy_inputs.load_market_data_from_freeze(store, fid, {})
            assert md.specs[0].delisted_at_ns == 1738713600000000000
            panel = SignalPanel.from_bars(bars, info)
            assert panel.delisted_ms == [1738713600000] and not panel.delisted_last_bar
            assert np.isnan(panel.forward_returns(holding=5)[0]).all()
            assert allocation_runs._parse_delisted_dates(info) == {"US7": pd.Timestamp("2025-02-05")}
        finally:
            store.close()
            await ctx.market.close()
    asyncio.run(run())


def test_shares_auxiliary_preserves_pre_window_filing_without_future_leak(tmp_path):
    async def run():
        ctx = LocalMarket(tmp_path / "market")
        store = DataFreezeStore(tmp_path / "freeze")
        try:
            service = FreezeService(ctx, store, None)
            days = np.array(["2025-01-21", "2025-01-22", "2025-01-23", "2025-01-24"], dtype="datetime64[D]")
            times = calendars.local_midnight("XNYS", days)
            inst = ctx.listing(10, symbol="SHAR")
            ctx.seed(inst, times, "1d", price=100)
            iid = inst.instrumentId
            pre_date = int(calendars.local_midnight("XNYS", np.array(["2024-12-31"], dtype="datetime64[D]"))[0])
            pre_known = int(pd.Timestamp("2025-01-15T21:00:00Z").value)
            in_date = int(times[2])
            in_known = int(pd.Timestamp("2025-01-23T22:00:00Z").value)  # after 2025-01-23 close (21:00Z)
            future_date = int(calendars.local_midnight("XNYS", np.array(["2025-03-31"], dtype="datetime64[D]"))[0])
            ctx.market.research.documents["shares"].write(iid, {
                "source": "local", "fetchedAt": pre_known, "revision": 1,
                "rows": [
                    {"date": str(pre_date), "shares": "1000000", "kind": "total", "knownAt": str(pre_known)},
                    {"date": str(in_date), "shares": "2000000", "kind": "total", "knownAt": str(in_known)},
                    {"date": str(future_date), "shares": "9999999", "kind": "total", "knownAt": str(pre_known)},
                ],
            })
            res = await service.freeze_bars(
                symbols=[iid], start="2025-01-21", end="2025-01-24", extras=["shares"], export=False,
            )
            fid = res["freezeId"]
            bars, info = store.read_bars(fid)
            extra = store.read_shares_extra(fid, info=info)
            extra_dict = DataFreezeStore.shares_extra_to_dict(extra)
            assert extra_dict is not None
            from modules.quant.native.fundamentals import exchange_date_of_ns

            dates_saved = [
                row["date"] if isinstance(row["date"], str) else exchange_date_of_ns(int(row["date"]), "America/New_York").isoformat()
                for row in extra_dict["byInstrument"][iid]
            ]
            assert dates_saved == ["2024-12-31", "2025-01-23"]
            panel = SignalPanel.from_bars(bars, info)
            shares = parse_shares_extra(extra, panel.dates, panel.columns, info, close_times=panel.close_times)
            assert shares is not None
            assert shares[:, 0].tolist() == pytest.approx([1e6, 1e6, 1e6, 2e6])
            panel.shares = shares
            mcap = panel.fields["raw_close"] * panel.shares
            assert np.isfinite(mcap[0, 0]) and mcap[0, 0] == pytest.approx(100.0 * 1e6)
            assert mcap[3, 0] == pytest.approx(103.0 * 2e6)
        finally:
            store.close()
            await ctx.market.close()
    asyncio.run(run())


def test_terms_accepts_timezone_offset_intraday_window_bounds(tmp_path):
    async def run():
        ctx = LocalMarket(tmp_path / "market")
        try:
            us = ctx.listing(11, symbol="US11", venueId="US", calendarId="XNYS", currency="USD")
            cn = ctx.listing(12, symbol="600000.SH", venueId="CN", calendarId="XSHG", currency="CNY")
            us_days = np.array(["2025-01-21", "2025-01-22", "2025-01-23", "2025-01-24"], dtype="datetime64[D]")
            cn_days = np.array(["2025-01-20", "2025-01-21", "2025-01-22", "2025-01-23", "2025-01-24"], dtype="datetime64[D]")
            ctx.seed(us, calendars.local_midnight("XNYS", us_days), "1d")
            ctx.seed(cn, calendars.local_midnight("XSHG", cn_days), "1d")
            # 2025-01-21T00:00:00-05:00 -> 2025-01-21 13:00+08; 2025-01-21T00:00:00+08:00 -> 2025-01-20 11:00-05 (prior NY day)
            # 2025-01-23T20:00:00-05:00 -> 2025-01-24 09:00+08 (next CN day)
            terms = await _terms(
                ctx,
                [us.to_dict(), cn.to_dict()],
                "2025-01-21T00:00:00+08:00",
                "2025-01-23T20:00:00-05:00",
            )
            us_dates = [s["sessionDate"] for s in terms[us.instrumentId]["stock"]["sessions"]]
            cn_dates = [s["sessionDate"] for s in terms[cn.instrumentId]["stock"]["sessions"]]
            assert "2025-01-21" in us_dates
            assert "2025-01-24" in cn_dates
        finally:
            await ctx.market.close()
    asyncio.run(run())


def test_candidate_history_late_older_bar_never_shadows_newer_bar():
    t1 = int(pd.Timestamp("2025-01-21T05:00:00Z").value // 1_000_000)
    t2 = int(pd.Timestamp("2025-01-22T05:00:00Z").value // 1_000_000)
    k2 = int(pd.Timestamp("2025-01-22T21:00:00Z").value // 1_000_000)
    k1_late = int(pd.Timestamp("2025-01-23T12:00:00Z").value // 1_000_000)
    iid = "vi2_" + "a" * 32
    bars = pd.DataFrame({
        "instrumentId": [iid, iid],
        "time": [t1, t2],
        "knownAt": [k1_late, k2],
        "sessionDate": ["2025-01-21", "2025-01-22"],
        "open": [100.0, 110.0],
        "high": [101.0, 111.0],
        "low": [99.0, 109.0],
        "close": [100.0, 110.0],
        "volume": [1000.0, 2000.0],
    })
    info = {
        "instruments": [{
            "instrumentId": iid, "venueId": "US", "symbol": "LATE",
            "timezone": "America/New_York", "dayStart": "00:00",
            "identityVersion": 1, "codes": [],
        }],
        "members": None,
        "requested": {},
    }
    history = CandidateHistory(bars, info)
    assert history.at(k2 - 1) == ()
    at_day2 = history.at(k2)
    assert len(at_day2) == 1 and at_day2[0]["close"] == 110.0 and at_day2[0]["sessionDate"] == "2025-01-22"
    at_late = history.at(k1_late)
    assert len(at_late) == 1 and at_late[0]["close"] == 110.0 and at_late[0]["sessionDate"] == "2025-01-22"


def test_read_extra_raises_not_found_when_extra_file_missing(tmp_path):
    store = DataFreezeStore(tmp_path)
    try:
        bars = pd.DataFrame({"instrumentId": ["i"], "column": ["s"], "label": [1], "time": [1]})
        fid = store.write_freeze(
            fingerprint_payload={"missing_extra": True}, timeframe="1d",
            start_date="2025-01-02", end_date="2025-01-02", bars=bars, info={},
            extras={"shares": {"kind": "shares", "byInstrument": {}}},
        )["freezeId"]
        (store.freeze_dir(fid) / "shares.json").unlink()
        with pytest.raises(ContractError) as err:
            store.read_extra(fid, "shares")
        assert err.value.code == "not_found"
    finally:
        store.close()
