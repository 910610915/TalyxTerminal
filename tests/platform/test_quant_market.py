"""Quant's data freeze on the real Market, each in its own process (Market on a local source, nothing goes to the
network): frozen bars and their mp/mv coordinates match what Market reads for the same series, each bar is known at
its close, Shanghai daily bars keep their dates, mixed lists keep each market's own days, and CN ETF vs stock trading
terms preserve exchange ticks and stamp duty."""

from __future__ import annotations

import shutil
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd

from modules.market.backend.common import ns_of_date
from modules.quant.backend import research_calendar, runtime
from modules.quant.backend.data_freeze import DataFreezeStore, FreezeService
from modules.quant.backend.materials import plain
from modules.quant.native.signal_engine.panel import SignalPanel
from tests.platform.harness import FIXTURES, REPO, real_modules, route, run
from vocabulary.instruments import MarketInstrument, ohlcv_series

MS = 1_000_000
CHINESE = MarketInstrument(
    identityVersion=2, instrumentId="vi2_" + "9" * 32, venueId="CN", symbol="600519.SH", displaySymbol="600519.SH",
    marketType="spot", assetClass="equity", securityType="common_stock", calendarId="XSHG", currency="CNY",
    adjustmentEligible=True).to_dict()


def modules_root(tmp_path: Path) -> Path:
    """The local Market under Market's own contract (its declarations are the real Market's)."""
    root = tmp_path / "modules"
    shutil.copytree(FIXTURES / "localmarket", root / "localmarket")
    (root / "localmarket" / "public").mkdir()
    shutil.copyfile(REPO / "modules" / "market" / "public" / "contract.json",
                    root / "localmarket" / "public" / "contract.json")
    return root


class Platform:
    """The SDK as Quant's process holds it: calls go to the Host as module quant, for the workspace."""

    def __init__(self, platform, workspace: str):
        self.platform, self.workspace = platform, workspace

    async def call(self, name, input, *, workspace=None):
        caller = {"origin": "module", "module": "quant", "workspaceId": workspace or self.workspace, "session": None}
        return await self.platform.call(name, input, caller=caller)


def quant(platform, workspace: str, tmp_path: Path) -> runtime.Quant:
    runtime.WORKSPACE.set(workspace)
    folder = tmp_path / "quant"
    return runtime.Quant(Platform(platform, workspace), {"dataDir": folder / "data", "userDir": folder / "user",
                                                         "environmentsDir": folder / "environments"})


def test_quant_freezes_what_market_reads_adjusted_and_raw_and_each_bar_is_known_at_its_close(tmp_path):
    async def scenario():
        async with real_modules(tmp_path, "quant", root=modules_root(tmp_path)) as platform:
            ctx = quant(platform, await platform.workspace(), tmp_path)
            instrument = plain(await ctx.call("market.instruments.get", {"symbols": ["US:MSFT"]}))["items"][0]["instrument"]
            store = DataFreezeStore(tmp_path / "freeze")
            try:
                service = FreezeService(ctx, store, None)
                frozen = await service.freeze_bars(
                    symbols=[instrument["instrumentId"]],
                    timeframe="1d",
                    start="2024-06-03",
                    end="2024-06-05",
                    export=False,
                )
                bars, info = store.read_bars(frozen["freezeId"])
                pages = {}
                for adjustment in ("raw", "split", "split_dividend"):
                    series = ohlcv_series(MarketInstrument.from_wire(instrument), "1d", adjustment=adjustment).to_dict()
                    pages[adjustment] = plain(await ctx.call("market.read_series", {
                        "instrumentId": instrument["instrumentId"], "series": series, "start": str(ns_of_date("2024-06-03")),
                        "end": str(ns_of_date("2024-06-06")), "fill": "none", "limit": 10000}))
                return instrument, bars, info, pages
            finally:
                store.close()

    instrument, bars, info, pages = run(scenario())
    expected, original = pages["split_dividend"]["columns"], pages["raw"]["columns"]
    assert [Decimal(value) for value in expected["close"]] == [Decimal(49)] * 3
    assert [Decimal(value) for value in original["close"]] == [Decimal(100), Decimal(50), Decimal(49)]
    for field in ("open", "high", "low", "close"):
        np.testing.assert_allclose(bars[field], np.asarray(original[field], dtype=float))
        np.testing.assert_allclose(bars[field] * bars["mp"], np.asarray(expected[field], dtype=float))
    np.testing.assert_allclose(bars["volume"], np.asarray(original["volume"], dtype=float))
    np.testing.assert_allclose(bars["volume"] / bars["mv"], np.asarray(expected["volume"], dtype=float))
    adjusted_panel = SignalPanel.from_bars(bars, info, adjustment="split_dividend")
    raw_panel = SignalPanel.from_bars(bars, info, adjustment="raw")
    np.testing.assert_allclose(
        adjusted_panel.fields["raw_close"][:, 0] * (adjusted_panel.fields["mp"][:, 0] / adjusted_panel.fields["mp"][-1, 0]),
        np.asarray(expected["close"], dtype=float),
    )
    np.testing.assert_allclose(adjusted_panel.formula("($close / Ref($close, 1)) - 1")[1:, 0], [0.0, 0.0], atol=1e-12)
    np.testing.assert_allclose(raw_panel.fields["close"][:, 0], np.asarray(original["close"], dtype=float))
    np.testing.assert_allclose(raw_panel.formula("($close / Ref($close, 1)) - 1")[1:, 0], [-0.5, -0.02], atol=1e-12)
    assert bars["time"].tolist() == [int(value) // MS for value in expected["time"]]
    # Known at the close; the 15-minute publish delay only decides when Market fetches the bar.
    assert bars["closeAt"].tolist() == [int(value) // MS for value in expected["closeTime"]]
    assert bars["knownAt"].tolist() == bars["closeAt"].tolist()
    assert pd.to_datetime(bars["time"], unit="ms", utc=True).dt.tz_convert(
        "America/New_York").dt.hour.tolist() == [0, 0, 0]
    assert info["revisions"][instrument["instrumentId"]]["bars"]["revision"] == pages["raw"]["revision"]


def test_shanghai_dates_are_kept_and_a_mixed_list_keeps_each_markets_own_days(tmp_path):
    async def scenario():
        async with real_modules(tmp_path, "quant", root=modules_root(tmp_path)) as platform:
            ctx = quant(platform, await platform.workspace(), tmp_path)
            adopted = plain(await ctx.call("market.instruments.get", {"records": [CHINESE]}))["items"][0]["instrument"]
            store = DataFreezeStore(tmp_path / "freeze")
            try:
                service = FreezeService(ctx, store, None)
                cn_res = await service.freeze_bars(
                    symbols=[adopted["instrumentId"]],
                    timeframe="1d",
                    start="2024-01-02",
                    end="2024-01-03",
                    export=False,
                )
                frame, info = store.read_bars(cn_res["freezeId"])
                assert frame["close"].tolist() == [2.0, 3.0]
                days = ["2024-01-02", "2024-01-03"]
                assert frame["sessionDate"].tolist() == days
                assert pd.to_datetime(frame["label"], unit="ms", utc=True).dt.strftime("%Y-%m-%d").tolist() == days
                assert pd.to_datetime(frame["time"], unit="ms", utc=True).dt.tz_convert(
                    "Asia/Shanghai").dt.strftime("%Y-%m-%d").tolist() == days
                clock = await research_calendar.trading_sessions(ctx, "XSHG", "2024-01-02", "2024-01-03")
                assert sorted(clock["sessions"]) == days

                american = plain(await ctx.call("market.instruments.get", {"symbols": ["US:MSFT"]}))["items"][0]["instrument"]
                mixed_res = await service.freeze_bars(
                    symbols=[adopted["instrumentId"], american["instrumentId"]],
                    timeframe="1d",
                    start="2024-06-03",
                    end="2024-06-04",
                    export=False,
                )
                mixed_bars, mixed_info = store.read_bars(mixed_res["freezeId"])
                for inst in mixed_info["instruments"]:
                    chosen = mixed_bars[mixed_bars["instrumentId"] == inst["instrumentId"]]
                    zone = "Asia/Shanghai" if inst["venueId"] == "CN" else "America/New_York"
                    assert pd.to_datetime(chosen["time"], unit="ms", utc=True).dt.tz_convert(zone).dt.strftime(
                        "%Y-%m-%d").tolist() == ["2024-06-03", "2024-06-04"]
                    assert chosen["sessionDate"].tolist() == ["2024-06-03", "2024-06-04"]
                    assert len(chosen) == 2
            finally:
                store.close()

    run(scenario())


def test_shanghai_etf_and_stock_keep_exchange_ticks_and_stamp_duty(tmp_path):
    async def scenario():
        etf = {**CHINESE, "instrumentId": "vi2_" + "8" * 32, "symbol": "510300.SH", "displaySymbol": "510300.SH",
               "assetClass": "fund", "securityType": "etf"}
        async with real_modules(tmp_path, "quant", root=modules_root(tmp_path)) as platform:
            ctx = quant(platform, await platform.workspace(), tmp_path)
            adopted = [
                item["instrument"]
                for item in plain(await ctx.call("market.instruments.get", {"records": [etf, CHINESE]}))["items"]
            ]
            store = DataFreezeStore(tmp_path / "freeze")
            try:
                service = FreezeService(ctx, store, None)
                frozen = await service.freeze_bars(
                    symbols=[item["instrumentId"] for item in adopted],
                    timeframe="1d",
                    start="2024-01-02",
                    end="2024-01-03",
                    extras=["limits"],
                    export=False,
                )
                bars, info = store.read_bars(frozen["freezeId"])
                limits = store.read_extra(frozen["freezeId"], "limits")["byInstrument"]
                return bars, info, limits
            finally:
                store.close()

    bars, info, limits = run(scenario())
    by_symbol = {inst["symbol"]: inst["instrumentId"] for inst in info["instruments"]}
    etf_prices = bars.loc[bars["instrumentId"] == by_symbol["510300.SH"], ["open", "high", "low", "close"]]
    assert etf_prices.shape == (2, 4) and np.allclose(etf_prices.to_numpy(), 3.12)
    for symbol, step, sell_duty in [("510300.SH", "0.001", Decimal("0")), ("600519.SH", "0.01", Decimal("0.0005"))]:
        term = limits[by_symbol[symbol]]
        assert term["priceIncrement"] == step
        assert [row["sessionDate"] for row in term["stock"]["sessions"]] == ["2024-01-02", "2024-01-03"]
        taxes = term["stock"]["taxes"]
        active_sell_duty = Decimal(str(taxes[-1]["sellRate"])) if taxes else Decimal("0")
        assert active_sell_duty == sell_duty


def test_new_workspace_preflights_and_freezes_cached_spy_for_the_crossover(tmp_path):
    async def scenario():
        async with real_modules(tmp_path, "quant", root=modules_root(tmp_path)) as platform:
            history = await platform.workspace("market-history")
            cached = await platform.call("market.read_data", {
                "symbols": ["SPY"], "timeframe": "1d", "start": "2025-01-02", "end": "2025-01-03", "adjustment": "raw",
            }, workspace=history)
            assert len(cached["rows"]) == 2
            workspace = await platform.workspace("qa-agent")
            obj = await platform.call("quant.create_object", {
                "kind": "strategy", "preset": "strategy_ma_cross", "params": {"fast": 20, "slow": 100},
                "data": {"symbols": ["SPY"], "timeframe": "1d", "start": "2025-01-01", "end": "2025-12-31"},
            }, workspace=workspace)
            assert obj["kind"] == "strategy" and obj["settings"]["data"]["symbols"] == ["SPY"]
            listed = await route(platform, "quant", "GET", f"/objects/{obj['objectId']}", workspace)
            assert listed["objectId"] == obj["objectId"]

    run(scenario())
