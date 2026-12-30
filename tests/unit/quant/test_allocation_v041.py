"""Targeted v0.4.1 Allocation tests: idle-cash interest, short borrow fees, and perpetual funding."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest

from modules.quant.backend import allocation_prep as P
from modules.quant.backend import allocation_runs as AR_BE
from modules.quant.native import allocation_limits as L
from modules.quant.native import allocation_results as R
from modules.quant.native import allocation_run as AR
from modules.quant.native import allocation_work as W
from modules.quant.native.allocation_holdings import (
    PortfolioBook,
    borrow_eligible_mask,
    hold_period,
    is_perpetual_instrument,
)
from modules.quant.native.allocation_prices import aggregate_daily_funding, build_pool_panel

# ── 1. Idle-cash risk-free interest formula ───────────────────────────────────


def test_idle_cash_interest_excludes_short_proceeds():
    """Short proceeds do NOT earn risk-free interest; only own uninvested cash max(0, 1 - long_sum) does."""
    idx = pd.bdate_range("2024-01-02", periods=3)
    rets = pd.DataFrame({"LONG": [0.0, 0.0, 0.0], "SHORT": [0.0, 0.0, 0.0]}, index=idx)
    rf = 0.0002  # 2 bps/day (~5%/yr)

    # Case A: long=0.8, short=-0.5 -> sum=0.3, idle_cash = 1.0 - 0.8 = 0.2 (NOT 0.7!)
    _, gross_a, _ = hold_period(np.array([0.8, -0.5]), rets, cash_rate=rf)
    assert gross_a[0] == pytest.approx(0.2 * rf, rel=1e-12)

    # Case B: long=1.0, short=-0.5 -> sum=0.5, idle_cash = 1.0 - 1.0 = 0.0 (NOT 0.5!)
    _, gross_b, _ = hold_period(np.array([1.0, -0.5]), rets, cash_rate=rf)
    assert gross_b[0] == pytest.approx(0.0, abs=1e-15)

    # Case C: leveraged long=1.3, short=-0.3 -> sum=1.0, idle_cash = max(0, 1 - 1.3) = 0.0
    _, gross_c, _ = hold_period(np.array([1.3, -0.3]), rets, cash_rate=rf)
    assert gross_c[0] == pytest.approx(0.0, abs=1e-15)

    # Case D: long-only long=0.6, 0.0 -> idle_cash = 0.4 (100% identical to prior behavior)
    _, gross_d, _ = hold_period(np.array([0.6, 0.0]), rets, cash_rate=rf)
    assert gross_d[0] == pytest.approx(0.4 * rf, rel=1e-12)


def test_idle_cash_interest_and_drift_non_zero_returns():
    """Verify exact bar-by-bar drift with non-integer returns, idle cash interest, and short positions."""
    idx = pd.bdate_range("2024-03-04", periods=2)
    rets = pd.DataFrame({"A": [0.037, -0.013], "B": [-0.021, 0.019]}, index=idx)
    rf = 0.00017
    w0 = np.array([0.75, -0.45])

    opening, gross, closing = hold_period(w0, rets, cash_rate=rf)

    # Bar 0: idle_cash = 1 - 0.75 = 0.25
    exp_g0 = 0.75 * 0.037 + (-0.45) * (-0.021) + 0.25 * rf
    assert gross[0] == pytest.approx(exp_g0, rel=1e-12)
    w1 = w0 * (1.0 + np.array([0.037, -0.021])) / (1.0 + exp_g0)
    np.testing.assert_allclose(opening[1], w1, rtol=1e-12)

    # Bar 1: idle_cash = max(0, 1 - max(w1[0], 0))
    idle1 = max(0.0, 1.0 - max(w1[0], 0.0))
    exp_g1 = float(w1 @ np.array([-0.013, 0.019])) + idle1 * rf
    assert gross[1] == pytest.approx(exp_g1, rel=1e-12)
    w2 = w1 * (1.0 + np.array([-0.013, 0.019])) / (1.0 + exp_g1)
    np.testing.assert_allclose(closing, w2, rtol=1e-12)


# ── 2. Short borrow fee settings, calendar-day accrual & eligibility ──────────


def test_borrow_pct_validation_and_backward_compatible_defaults():
    """borrow_pct defaults to 0.3 when short_cap > 0, 0.0 when short_cap == 0, and respects explicit 0."""
    # Omitted borrow_pct with short_cap > 0 -> 0.3
    r_short = L.resolve({"objective": "min_risk", "short_cap": 50.0, "net": 100.0})
    assert r_short["borrow_pct"] == pytest.approx(0.3)

    # Explicit borrow_pct=0 disables borrow fee even when short_cap > 0
    r_zero = L.resolve({"objective": "min_risk", "short_cap": 50.0, "borrow_pct": 0.0, "net": 100.0})
    assert r_zero["borrow_pct"] == pytest.approx(0.0)

    # Custom borrow_pct preserved
    r_custom = L.resolve({"objective": "min_risk", "short_cap": 50.0, "borrow_pct": 2.75, "net": 100.0})
    assert r_custom["borrow_pct"] == pytest.approx(2.75)

    # short_cap == 0 -> effective borrow_pct is 0.0 even if omitted or set
    r_long_only = L.resolve({"objective": "min_risk", "short_cap": 0.0})
    assert r_long_only["borrow_pct"] == pytest.approx(0.0)
    r_long_set = L.resolve({"objective": "min_risk", "short_cap": 0.0, "borrow_pct": 1.5})
    assert r_long_set["borrow_pct"] == pytest.approx(0.0)

    # Out-of-bounds rejected
    with pytest.raises(L.SettingsError):
        L.validate_settings({"objective": "min_risk", "short_cap": 50.0, "borrow_pct": -0.1})
    with pytest.raises(L.SettingsError):
        L.validate_settings({"objective": "min_risk", "short_cap": 50.0, "borrow_pct": 100.1})

    # include_funding default True, explicit False allowed, non-bool rejected
    assert L.resolve({"objective": "hrp"})["include_funding"] is True
    assert L.resolve({"objective": "hrp", "include_funding": False})["include_funding"] is False
    with pytest.raises(L.SettingsError):
        L.validate_settings({"objective": "hrp", "include_funding": "yes"})

    # Backend allocation_prep accepts both new fields
    checked = P.validate_allocation_settings(
        {"objective": "min_risk", "short_cap": 40.0, "borrow_pct": 1.25, "include_funding": False},
        expand=True,
    )
    assert checked["borrow_pct"] == pytest.approx(1.25)
    assert checked["include_funding"] is False


def test_borrow_eligible_mask_skips_perps_and_strategies():
    """Equities/ETFs/spot are borrow-eligible; perpetual swaps & strategies are never double-charged."""
    assets = [
        "US:AAPL",
        "BINANCE:BTC/USDT",
        "BINANCE:BTC/USDT:USDT",
        "OKX:ETH-USDT-SWAP",
        "CUSTOM_PERP",
        "strat_obj_1",
        "sv_ver_2",
    ]
    settings = {
        "pool": [
            {"ticker": "US:AAPL", "group": "Stocks"},
            {"ticker": "BINANCE:BTC/USDT", "group": "Crypto", "marketType": "spot"},
            {"ticker": "BINANCE:BTC/USDT:USDT", "group": "Crypto"},
            {"ticker": "OKX:ETH-USDT-SWAP", "group": "Crypto"},
            {"ticker": "CUSTOM_PERP", "group": "Crypto"},
            {"ticker": "strat_obj_1", "group": "Strategies", "strategyObjectId": "strat_obj_1"},
            {"ticker": "sv_ver_2", "group": "Strategies", "versionId": "sv_ver_2"},
        ]
    }
    instruments = [
        {"column": "US:AAPL", "assetClass": "equity", "marketType": "spot"},
        {"column": "BINANCE:BTC/USDT", "assetClass": "crypto", "marketType": "spot"},
        {"column": "BINANCE:BTC/USDT:USDT", "assetClass": "crypto_perp", "marketType": "swap"},
        {"column": "OKX:ETH-USDT-SWAP", "assetClass": "crypto", "marketType": "swap"},
        {"column": "CUSTOM_PERP", "assetClass": "crypto_perp"},
    ]
    mask = borrow_eligible_mask(assets, settings, instruments=instruments)
    assert mask.tolist() == [1.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    assert is_perpetual_instrument("BINANCE:BTC/USDT:USDT") is True
    assert is_perpetual_instrument("OKX:ETH-USDT-SWAP") is True
    assert is_perpetual_instrument("BINANCE:BTC/USDT") is False


def test_short_borrow_accrual_real_calendar_days_across_weekend_and_holiday():
    """Borrow fee accrues exact (date_i - date_{i-1}).days / 365 across weekends, holidays, and rebalance splits."""
    # Thu 2024-03-28 -> Mon 2024-04-01 (Good Friday 4-day gap) -> Tue 2024-04-02 (1d) -> Fri 2024-04-05 (3d) -> Mon 2024-04-08 (3d)
    dates = pd.DatetimeIndex([
        "2024-03-28",
        "2024-04-01",
        "2024-04-02",
        "2024-04-05",
        "2024-04-08",
    ])
    rets = pd.DataFrame(
        {"EQ_LONG": [0.0] * 5, "EQ_SHORT": [0.0] * 5, "PERP_SHORT": [0.0] * 5, "STRAT_SHORT": [0.0] * 5},
        index=dates,
    )
    elig = np.array([1.0, 1.0, 0.0, 0.0])  # Only EQ_SHORT is eligible for borrow fee!
    borrow_pct = 3.65  # 3.65%/yr -> exactly 0.0001 (1 bp) per calendar day per unit short notional!
    book = PortfolioBook(
        rets,
        np.zeros(4),
        cash_rate=0.0,
        borrow_pct=borrow_pct,
        borrow_eligible=elig,
    )
    target = pd.Series({"EQ_LONG": 1.0, "EQ_SHORT": -0.5, "PERP_SHORT": -0.4, "STRAT_SHORT": -0.3})
    book.trade(0, target, pd.Index([]), {}, list(rets.columns))
    # Rebalance again on Tue 2024-04-02 (pos=2) to verify multi-span calendar-day continuity across _settle splits!
    book.trade(2, target, pd.Index([]), {}, list(rets.columns))
    out = book.finish()

    # Day 0 (buy-in): 0 borrow cost
    assert out["borrowCost"].iloc[0] == pytest.approx(0.0, abs=1e-15)
    # Day 1 (Thu -> Mon = 4 calendar days): 0.5 * 0.0365 * 4 / 365 = 0.0002
    assert out["borrowCost"].iloc[1] == pytest.approx(0.5 * 0.0365 * 4.0 / 365.0, rel=1e-12)
    assert out["gross"].iloc[1] == pytest.approx(-out["borrowCost"].iloc[1], rel=1e-12)
    # Day 2 (Mon -> Tue = 1 calendar day, opening drifted slightly because gross[1] < 0):
    drifted_short_2 = abs(out["held"].iloc[2]["EQ_SHORT"])
    assert out["borrowCost"].iloc[2] == pytest.approx(drifted_short_2 * 0.0365 * 1.0 / 365.0, rel=1e-12)
    # Day 3 (Tue -> Fri = 3 calendar days, right after rebalance on pos=2 -> opening EQ_SHORT == -0.5):
    assert out["borrowCost"].iloc[3] == pytest.approx(0.5 * 0.0365 * 3.0 / 365.0, rel=1e-12)
    # Day 4 (Fri -> Mon = 3 calendar days):
    drifted_short_4 = abs(out["held"].iloc[4]["EQ_SHORT"])
    assert out["borrowCost"].iloc[4] == pytest.approx(drifted_short_4 * 0.0365 * 3.0 / 365.0, rel=1e-12)

    # PortfolioBook.visible() and visible_returns() match settled drift & returns under borrow_pct!
    vis_w = book.visible(rets)
    expected_final_w = out["held"].iloc[-1] / (1.0 + out["gross"].iloc[-1])
    np.testing.assert_allclose(vis_w.to_numpy(), expected_final_w.to_numpy(), rtol=1e-12)


def test_brinson_closure_with_short_cash_interest_and_borrow_fee():
    """Brinson attribution matches PortfolioBook netReturn and closes to < 1e-14 with shorts + rf + borrow."""
    dates = pd.bdate_range("2024-01-02", periods=6)
    rets = pd.DataFrame(
        {
            "A": [0.0, 0.012, -0.008, 0.015, -0.004, 0.009],
            "B": [0.0, -0.006, 0.011, -0.009, 0.007, -0.005],
        },
        index=dates,
    )
    rf = 0.00015
    book = PortfolioBook(
        rets,
        np.array([0.001, 0.001]),
        cash_rate=rf,
        borrow_pct=1.8,
        borrow_eligible=np.array([1.0, 1.0]),
    )
    book.trade(0, pd.Series({"A": 0.85, "B": -0.35}), pd.Index([]), {}, ["A", "B"])
    out = book.finish()

    bw = pd.DataFrame({"A": [0.0, 0.5, 0.5, 0.5, 0.5, 0.5], "B": [0.0, 0.5, 0.5, 0.5, 0.5, 0.5]}, index=dates)
    br = R.brinson(
        out["held"],
        rets,
        {"A": "G1", "B": "G2"},
        bench_weights=bw,
        costs_series=out["costsSeries"],
        borrow_costs=out["borrowCost"],
        cash_rate=rf,
    )
    assert br is not None
    expected_net = float(np.prod(1.0 + out["daily"].to_numpy()) - 1.0)
    assert br["total"]["netReturn"] == pytest.approx(expected_net, abs=1e-14)
    assert br["total"]["closureError"] < 1e-14
    assert br["total"]["borrowCostDrag"] < 0.0


# ── 3. Perpetual funding rate total return & causal bucketing ─────────────────


def _make_perp_bars(dates: pd.DatetimeIndex, prices: dict[str, list[float]]) -> pd.DataFrame:
    rows = []
    for i, dt in enumerate(dates):
        lbl = int(dt.tz_localize("UTC").value // 1_000_000)
        close_ms = lbl + 24 * 3600 * 1000  # 24/7 UTC daily bar closes at next 00:00 UTC
        for col, series in prices.items():
            rows.append({
                "label": lbl,
                "sessionDate": dt.strftime("%Y-%m-%d"),
                "openAt": lbl,
                "closeAt": close_ms,
                "knownAt": close_ms,
                "column": col,
                "close": float(series[i]),
                "mp": 1.0,
            })
    return pd.DataFrame(rows)


def test_aggregate_daily_funding_strictly_causal_boundaries():
    """Events fall strictly inside (prev_bar_close_ms, cur_bar_close_ms]; no lookahead or double-count."""
    dates = pd.date_range("2024-05-01", periods=4, freq="D")
    # Daily UTC bars close at 2024-05-02 00:00, 05-03 00:00, 05-04 00:00, 05-05 00:00
    def ms(iso: str) -> int:
        return int(pd.Timestamp(iso, tz="UTC").value // 1_000_000)

    events = {
        "BTC/USDT:USDT": [
            {"time": ms("2024-05-02T00:00:00"), "rate": 0.0010},  # == prev close of 05-02 -> excluded from 05-02!
            {"time": ms("2024-05-02T08:00:00"), "rate": 0.0002},  # inside 05-02
            {"time": ms("2024-05-02T16:00:00"), "rate": 0.0003},  # inside 05-02
            {"time": ms("2024-05-03T00:00:00"), "rate": 0.0004},  # == cur close of 05-02 -> included in 05-02!
            {"time": ms("2024-05-03T08:00:00"), "rate": -0.0005},  # inside 05-03 (not leaked into 05-02!)
            {"time": ms("2024-05-05T08:00:00"), "rate": 0.0099},  # after final bar close -> excluded!
        ]
    }
    funding_df, missing = aggregate_daily_funding(
        dates,
        ["BTC/USDT:USDT", "US:SPY"],
        events,
        perp_columns=["BTC/USDT:USDT"],
    )
    assert missing == []
    assert list(funding_df.index) == list(dates[1:])
    # 2024-05-02 gets 0.0002 + 0.0003 + 0.0004 = 0.0009 (NOT 0.0010, NOT -0.0005!)
    assert funding_df.loc[pd.Timestamp("2024-05-02"), "BTC/USDT:USDT"] == pytest.approx(0.0009, abs=1e-15)
    # 2024-05-03 gets -0.0005
    assert funding_df.loc[pd.Timestamp("2024-05-03"), "BTC/USDT:USDT"] == pytest.approx(-0.0005, abs=1e-15)
    # 2024-05-04 gets 0.0 (no settlements in (05-04 00:00, 05-05 00:00])
    assert funding_df.loc[pd.Timestamp("2024-05-04"), "BTC/USDT:USDT"] == pytest.approx(0.0, abs=1e-15)
    # Non-perp stays 0.0
    assert (funding_df["US:SPY"] == 0.0).all()


def test_perpetual_funding_bidirectional_settlement_and_toggle(tmp_path):
    """Long pays positive / receives negative funding; short receives positive / pays negative; toggle turns it off."""
    dates = pd.date_range("2024-01-01", periods=35, freq="D")
    # Constant flat prices so ALL return comes purely from funding!
    bars = _make_perp_bars(dates, {"BTC/USDT:USDT": [100.0] * len(dates), "ETH/USDT:USDT": [50.0] * len(dates)})
    instruments = [
        {"column": "BTC/USDT:USDT", "instrumentId": "BINANCE:BTC/USDT:USDT", "marketType": "swap", "assetClass": "crypto_perp"},
        {"column": "ETH/USDT:USDT", "instrumentId": "BINANCE:ETH/USDT:USDT", "marketType": "swap", "assetClass": "crypto_perp"},
    ]
    # Positive funding on BTC (+0.001/day), negative funding on ETH (-0.0006/day)
    funding_events: dict[str, list[dict[str, Any]]] = {"BTC/USDT:USDT": [], "ETH/USDT:USDT": []}
    for dt in dates[1:]:
        settle_ms = int((dt.tz_localize("UTC") + pd.Timedelta(hours=8)).value // 1_000_000)
        funding_events["BTC/USDT:USDT"].append({"time": settle_ms, "rate": 0.0010})
        funding_events["ETH/USDT:USDT"].append({"time": settle_ms, "rate": -0.0006})

    code_long_btc_short_eth = """
import pandas as pd
def weights(returns_window, prev_weights, ctx=None):
    return pd.Series({"BTC/USDT:USDT": 0.8, "ETH/USDT:USDT": -0.5})
"""
    code_short_btc_long_eth = """
import pandas as pd
def weights(returns_window, prev_weights, ctx=None):
    return pd.Series({"BTC/USDT:USDT": -0.5, "ETH/USDT:USDT": 0.8})
"""
    base_settings = {
        "pool": [
            {"ticker": "BTC/USDT:USDT", "group": "Crypto", "marketType": "swap"},
            {"ticker": "ETH/USDT:USDT", "group": "Crypto", "marketType": "swap"},
        ],
        "costs": [{"group": "Crypto", "bps": 0.0}],
        "lookback": 20,
        "frequency": "monthly",
        "short_cap": 100.0,
        "long_cap": 100.0,
        "net": 100.0,
        "borrow_pct": 5.0,  # High stock borrow rate — MUST NOT be charged to perpetuals!
        "include_funding": True,
    }
    common_kw = dict(
        bars=bars,
        calendars={"BTC/USDT:USDT": "24_7", "ETH/USDT:USDT": "24_7"},
        funding_events=funding_events,
        instruments=instruments,
    )

    # Case 1: Long BTC (pays +0.001) & Short ETH (pays -0.0006) -> BOTH legs PAY funding!
    res_pay = AR.execute_allocation_run(
        settings=base_settings,
        code_source=code_long_btc_short_eth,
        output_dir=tmp_path / "pay",
        **common_kw,
    )
    assert "borrowCostTotal" not in res_pay["metrics"]
    assert float(res_pay["borrowCost"].abs().sum()) == pytest.approx(0.0, abs=1e-15)
    assert res_pay["metrics"]["fundingPnlTotal"] < 0.0
    assert res_pay["daily"].iloc[-1] < 0.0
    # Verify exact first held bar: -(0.8 * 0.0010 + (-0.5) * (-0.0006)) = -(0.0008 + 0.0003) = -0.0011
    assert res_pay["fundingPnl"].iloc[1] == pytest.approx(-0.0011, rel=1e-12)
    assert res_pay["daily"].iloc[1] == pytest.approx(-0.0011, rel=1e-12)

    # Case 2: Short BTC (receives +0.001) & Long ETH (receives -0.0006) -> BOTH legs RECEIVE funding!
    res_recv = AR.execute_allocation_run(
        settings=base_settings,
        code_source=code_short_btc_long_eth,
        output_dir=tmp_path / "recv",
        **common_kw,
    )
    assert "borrowCostTotal" not in res_recv["metrics"]
    assert float(res_recv["borrowCost"].abs().sum()) == pytest.approx(0.0, abs=1e-15)
    assert res_recv["metrics"]["fundingPnlTotal"] > 0.0
    # Exact first held bar: -((-0.5) * 0.0010 + 0.8 * (-0.0006)) = +0.0005 + 0.00048 = +0.00098
    assert res_recv["fundingPnl"].iloc[1] == pytest.approx(0.00098, rel=1e-12)
    assert res_recv["daily"].iloc[1] == pytest.approx(0.00098, rel=1e-12)

    # Case 3: Toggle include_funding=False -> zero funding P&L, flat 0% return, no warning!
    res_off = AR.execute_allocation_run(
        settings={**base_settings, "include_funding": False},
        code_source=code_long_btc_short_eth,
        output_dir=tmp_path / "off",
        **common_kw,
    )
    assert res_off["metrics"].get("fundingPnlTotal") is None
    assert float(res_off["daily"].abs().sum()) == pytest.approx(0.0, abs=1e-15)
    assert not any(w.get("kind") == "missing_funding" for w in res_off["warnings"])

    # Case 4: Old freeze missing funding extra with include_funding=True -> emits warning, does not crash!
    res_missing = AR.execute_allocation_run(
        settings=base_settings,
        code_source=code_long_btc_short_eth,
        output_dir=tmp_path / "missing",
        bars=bars,
        calendars={"BTC/USDT:USDT": "24_7", "ETH/USDT:USDT": "24_7"},
        funding_events=None,
        instruments=instruments,
    )
    assert any(w.get("kind") == "missing_funding" for w in res_missing["warnings"])
    assert float(res_missing["daily"].abs().sum()) == pytest.approx(0.0, abs=1e-15)


def test_build_pool_panel_funding_propagates_to_weekly_closes():
    """Rebuilt total-return unionCloses preserves funding carry for cross-timezone weekly covariance."""
    dates = pd.date_range("2024-01-01", periods=21, freq="D")
    bars = _make_perp_bars(dates, {"BTC/USDT:USDT": [100.0] * len(dates)})
    funding_events = {
        "BTC/USDT:USDT": [
            {"time": int((dt.tz_localize("UTC") + pd.Timedelta(hours=12)).value // 1_000_000), "rate": 0.001}
            for dt in dates[1:]
        ]
    }
    panel = build_pool_panel(
        bars,
        ["BTC/USDT:USDT"],
        settings={"pool": [{"ticker": "BTC/USDT:USDT", "marketType": "swap"}], "include_funding": True},
        calendars={"BTC/USDT:USDT": "24_7"},
        funding_events=funding_events,
    )
    # Daily return should be -0.001 on every day
    np.testing.assert_allclose(panel["unionReturns"]["BTC/USDT:USDT"].to_numpy(), -0.001, atol=1e-12)
    # unionCloses compounds (1 - 0.001)^20 * 100
    assert panel["unionCloses"]["BTC/USDT:USDT"].iloc[-1] == pytest.approx(100.0 * (0.999 ** 20), rel=1e-12)


def test_freeze_for_allocation_requests_funding_only_for_perp_pools_when_enabled():
    """_freeze_for_allocation auto-adds 'funding' iff pool has a perp and include_funding is True."""
    captured: list[dict[str, Any]] = []

    async def _fake_freeze_bars(**kwargs):
        captured.append(kwargs)
        return {"freezeId": "fz_test"}

    services = SimpleNamespace(
        freeze=SimpleNamespace(freeze_bars=_fake_freeze_bars),
        lists=SimpleNamespace(read=lambda lid: {"members": []}),
    )

    # 1. Perp pool + default include_funding (True) -> requests "funding"
    asyncio.run(
        AR_BE._freeze_for_allocation(
            services,
            {"data": {"timeframe": "1d", "start": "2024-01-01", "end": "2024-06-01"}, "params": {}},
            [{"ticker": "BINANCE:BTC/USDT:USDT", "marketType": "swap", "currency": "USDT"}],
            call=None,
        )
    )
    assert "funding" in (captured[-1]["extras"] or [])

    # 2. Perp pool + include_funding=False -> does NOT request "funding"
    asyncio.run(
        AR_BE._freeze_for_allocation(
            services,
            {"data": {"timeframe": "1d", "start": "2024-01-01", "end": "2024-06-01"}, "params": {"include_funding": False}},
            [{"ticker": "BINANCE:BTC/USDT:USDT", "marketType": "swap", "currency": "USDT"}],
            call=None,
        )
    )
    assert "funding" not in (captured[-1]["extras"] or [])

    # 3. Pure equity pool + default include_funding -> does NOT request "funding"
    asyncio.run(
        AR_BE._freeze_for_allocation(
            services,
            {"data": {"timeframe": "1d", "start": "2024-01-01", "end": "2024-06-01"}, "params": {}},
            [{"ticker": "US:SPY", "assetClass": "fund", "currency": "USD"}],
            call=None,
        )
    )
    assert captured[-1]["extras"] is None
    assert captured[-1]["allocation"]["includeFunding"] is True


def test_allocation_code_mode_backtest_post_delisting_funding_guard_and_precheck_funding():
    """Verify code-mode resolve in backtest, post-delisting funding suppression, and precheck funding enrichment."""
    from modules.quant.backend import market_precheck

    # 1. Delisted perpetual: stale funding events AFTER final valid bar MUST NOT generate phantom returns!
    dates = pd.date_range("2024-01-01", periods=6, freq="D")
    # BTC trades days 0..2 then ends (delisted after 2024-01-03); SPY trades all 6 days.
    rows = []
    for i, dt in enumerate(dates):
        lbl = int(dt.tz_localize("UTC").value // 1_000_000)
        close_ms = lbl + 24 * 3600 * 1000
        rows.append({
            "label": lbl, "sessionDate": dt.strftime("%Y-%m-%d"),
            "openAt": lbl, "closeAt": close_ms, "knownAt": close_ms,
            "column": "US:SPY", "close": 100.0 + i, "mp": 1.0,
        })
        if i <= 2:
            rows.append({
                "label": lbl, "sessionDate": dt.strftime("%Y-%m-%d"),
                "openAt": lbl, "closeAt": close_ms, "knownAt": close_ms,
                "column": "BTC/USDT:USDT", "close": 100.0, "mp": 1.0,
            })
    bars = pd.DataFrame(rows)
    # Include a huge stale funding event on 2024-01-05 (2 days AFTER BTC's final valid bar 2024-01-03!)
    funding_events = {
        "BTC/USDT:USDT": [
            {"time": int(pd.Timestamp("2024-01-02T08:00:00Z").value // 1_000_000), "rate": 0.001},
            {"time": int(pd.Timestamp("2024-01-05T08:00:00Z").value // 1_000_000), "rate": 0.25},
        ]
    }
    panel = build_pool_panel(
        bars,
        ["BTC/USDT:USDT", "US:SPY"],
        {"pool": [{"ticker": "BTC/USDT:USDT", "marketType": "swap"}, {"ticker": "US:SPY"}], "include_funding": True},
        calendars={"BTC/USDT:USDT": "24_7", "US:SPY": "24_7"},
        funding_events=funding_events,
    )
    assert panel["fundingRates"].loc[pd.Timestamp("2024-01-02"), "BTC/USDT:USDT"] == pytest.approx(0.001, abs=1e-12)
    # Post-delisting day 2024-01-05 MUST be zeroed out!
    assert panel["fundingRates"].loc[pd.Timestamp("2024-01-05"), "BTC/USDT:USDT"] == pytest.approx(0.0, abs=1e-12)
    assert panel["unionReturns"].loc[pd.Timestamp("2024-01-05"), "BTC/USDT:USDT"] == pytest.approx(0.0, abs=1e-12)

    # 2. Code-mode W.backtest() resolves settings with code=True (no forced objective injection)
    idx = pd.bdate_range("2024-01-02", periods=45)
    rets = pd.DataFrame({"A": np.linspace(0.001, 0.003, 45), "B": np.linspace(0.002, -0.001, 45)}, index=idx)
    code_cfg = L.resolve({"pool": [{"ticker": "A"}, {"ticker": "B"}], "lookback": 20, "frequency": "monthly", "short_cap": 30.0}, code=True)
    assert "objective" not in code_cfg
    bt = W.backtest(
        rets,
        code_cfg,
        fitter=lambda win, prev, ctx: {
            "weights": pd.Series({"A": 1.0, "B": 0.0}),
            "riskShare": pd.Series({"A": 1.0, "B": 0.0}),
            "bound": {}, "left": [], "status": "optimal", "note": None, "fix": None,
        },
    )
    assert len(bt["periods"]) >= 1

    # 3. market_precheck._enrich_precheck_extras auto-adds 'funding' for Allocation perp pools iff include_funding=True
    alloc_obj = {
        "kind": "allocation",
        "settings": {
            "data": {"symbols": ["BINANCE:BTC/USDT:USDT", "US:SPY"], "start": "2024-01-01"},
            "params": {"pool": [{"ticker": "BINANCE:BTC/USDT:USDT", "marketType": "swap"}, {"ticker": "US:SPY"}]},
        },
    }
    enriched_on = market_precheck._enrich_precheck_extras(
        alloc_obj, alloc_obj["settings"], alloc_obj["settings"]["data"], "allocation",
    )
    assert "funding" in (enriched_on.get("extras") or [])

    alloc_off_settings = {
        **alloc_obj["settings"],
        "params": {**alloc_obj["settings"]["params"], "include_funding": False},
    }
    enriched_off = market_precheck._enrich_precheck_extras(
        alloc_obj, alloc_off_settings, alloc_off_settings["data"], "allocation",
    )
    assert "funding" not in (enriched_off.get("extras") or [])
