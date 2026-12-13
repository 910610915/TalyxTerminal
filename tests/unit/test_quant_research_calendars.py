"""Multi-calendar freezes keep each instrument's own sessions and compute accurate annual counts."""
from __future__ import annotations

import asyncio

import numpy as np
import pandas as pd

from modules.market.backend import calendars
from modules.quant.backend import research_calendar
from modules.quant.backend.data_freeze import DataFreezeStore, FreezeService
from tests.unit.test_quant_freeze_repair import LocalMarket


def _clocks_2024():
    days = pd.date_range("2024-01-01", "2024-12-31", freq="D")
    xnys_sessions = {
        day.strftime("%Y-%m-%d"): [
            int(pd.Timestamp(f"{day.date()} 09:30", tz="America/New_York").value // 1_000_000),
            int(pd.Timestamp(f"{day.date()} 16:00", tz="America/New_York").value // 1_000_000),
        ]
        for day in days
        if day.weekday() < 5
    }
    crypto_sessions = {
        day.strftime("%Y-%m-%d"): [
            int(day.tz_localize("UTC").value // 1_000_000),
            int((day + pd.Timedelta(days=1)).tz_localize("UTC").value // 1_000_000),
        ]
        for day in days
    }
    return (
        {"timezone": "America/New_York", "dayStart": "00:00", "sessions": xnys_sessions, "breaks": {}},
        {"timezone": "UTC", "dayStart": "00:00", "sessions": crypto_sessions, "breaks": {}},
    )


def test_annual_counts_reflect_real_sessions_for_single_and_mixed_calendars():
    xnys, crypto = _clocks_2024()
    xnys_days, xnys_bars = research_calendar.annual_counts([xnys], "1h", "2024-12-31")
    crypto_days, crypto_bars = research_calendar.annual_counts([crypto], "1h", "2024-12-31")
    mixed_days, mixed_bars = research_calendar.annual_counts([xnys, crypto], "1h", "2024-12-31")
    # 2024-01-02..2024-12-31 (365-day window excluding 2024-01-01): 261 weekdays, 365 calendar days.
    assert xnys_days == 261 and xnys_bars == 261 * 7  # 09:30..16:00 yields 7 hourly bar starts
    assert crypto_days == 365 and crypto_bars == 365 * 24
    assert mixed_days == 365 and mixed_bars >= crypto_bars


def test_freeze_service_supports_multi_calendar_pool_keeping_both_clocks(tmp_path):
    async def scenario():
        ctx = LocalMarket(tmp_path / "market")
        store = DataFreezeStore(tmp_path / "freeze")
        try:
            service = FreezeService(ctx, store, None)
            spy = ctx.listing(1, symbol="SPY", assetClass="fund")
            btc = ctx.spot("binance", symbol="BTC/USDT", displaySymbol="BTC/USDT")
            us_days = np.array(["2025-02-03", "2025-02-04", "2025-02-05"], dtype="datetime64[D]")
            ctx.seed(spy, calendars.local_midnight("XNYS", us_days), "1d", price=500)
            btc_times = pd.date_range("2025-02-01", periods=5, freq="D", tz="UTC").as_unit("ns").asi8
            ctx.seed(btc, btc_times, "1d", price=90_000)

            res = await service.freeze_bars(
                symbols=[spy.instrumentId, btc.instrumentId],
                timeframe="1d",
                start="2025-02-01",
                end="2025-02-05",
                export=False,
            )
            bars, info = store.read_bars(res["freezeId"])
            assert set(info["calendars"]) == {"XNYS", "24_7"}
            assert info["annualization"] == 365  # mixed with 24_7 calendar
            spy_days = bars.loc[bars["instrumentId"] == spy.instrumentId, "sessionDate"].tolist()
            btc_days = bars.loc[bars["instrumentId"] == btc.instrumentId, "sessionDate"].tolist()
            assert spy_days == ["2025-02-03", "2025-02-04", "2025-02-05"]
            assert btc_days == ["2025-02-01", "2025-02-02", "2025-02-03", "2025-02-04", "2025-02-05"]
        finally:
            store.close()
            await ctx.market.close()

    asyncio.run(scenario())
