"""Wave 2 Block 3 unit tests: #5 spot metal filter & mock removal, #6 unified benchmark & Brinson,
#7a preset rebalance schedule & WeightRebalance continuation fix, #9 CFD math/freeze/M1/rejection, and AI docs.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import random
import sys
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

ROOT = Path(__file__).resolve().parents[2]
QUANT = ROOT / "modules" / "quant"


# --------------------------------------------------------------------------- #5: Spot precious-metal filter & mock removal
def test_no_decided_mockup_or_fixtures_remain():
    assert not (QUANT / "frontend" / "mock").exists()
    manifest = json.loads((QUANT / "talyx.module.json").read_text(encoding="utf-8"))
    panels = manifest.get("panels") or {}
    assert "decided" not in panels
    assert "quant.decided" not in panels

    for path in (QUANT / "frontend").rglob("*"):
        if path.suffix in {".ts", ".tsx", ".css"}:
            text = path.read_text(encoding="utf-8")
            assert "quant.decided" not in text, f"Stale quant.decided reference in {path}"
            assert "./mock/" not in text and "/mock/" not in text, f"Stale mock import in {path}"


def test_data_settings_filters_public_spot_precious_metals_without_disclaimer():
    src = (QUANT / "frontend" / "DataSettings.tsx").read_text(encoding="utf-8")
    assert "isQuantSelectableInstrument" in src
    assert "precious_metal" in src
    assert 'marketType === "cfd"' in src
    assert "XAUUSD" in src and "XAGUSD" in src
    assert "disclaimer" not in src.lower()
    assert "免责" not in src


# --------------------------------------------------------------------------- #6: Allocation unified composite benchmark & daily-drifted Brinson
def test_default_benchmark_matching_and_user_override_preserved():
    from modules.quant.backend.allocation_prep import default_benchmark, resolved_benchmark

    cn_source = {"symbols": [
        {"instrument": {"assetClass": "equity", "venueId": "CN", "calendarId": "XSHG", "currency": "CNY"}},
        {"instrument": {"assetClass": "equity", "venueId": "CN", "calendarId": "XSHE", "currency": "CNY"}},
    ]}
    bm_cn = default_benchmark(cn_source)
    assert bm_cn["mode"] == "symbols"
    assert bm_cn["parts"] == [("CN:000300.SH", 100.0)]

    crypto_source = {"symbols": [
        {"instrument": {"assetClass": "crypto", "venueId": "BINANCE", "currency": "USDT"}},
        {"instrument": {"assetClass": "crypto", "venueId": "BINANCE", "currency": "USDT"}},
    ]}
    assert default_benchmark(crypto_source)["mode"] == "equal"

    us_source = {"symbols": [
        {"instrument": {"assetClass": "equity", "venueId": "US", "currency": "USD"}},
        {"instrument": {"assetClass": "equity", "venueId": "US", "currency": "USD"}},
    ]}
    # Pool containing a strategy run or library item -> equal weight
    strat_pool = [{"ticker": "SPY", "kind": ""}, {"ticker": "Momentum", "kind": "run", "runId": "r1"}]
    assert default_benchmark(us_source, strat_pool)["mode"] == "equal"

    # Pure US equity pool -> SPY 100%
    bm_us = default_benchmark(us_source)
    assert bm_us["mode"] == "symbols"
    assert bm_us["parts"] == [("SPY", 100.0)]

    # Pure HK equity pool -> 2800.HK 100%
    hk_source = {"symbols": [
        {"instrument": {"assetClass": "equity", "venueId": "HK", "currency": "HKD"}},
        {"instrument": {"assetClass": "equity", "venueId": "HK", "currency": "HKD"}},
    ]}
    bm_hk = default_benchmark(hk_source)
    assert bm_hk["mode"] == "symbols"
    assert bm_hk["parts"] == [("HK:2800.HK", 100.0)]

    # Mixed / multi-asset pool -> SPY 60%, IEF 40%
    mixed_source = {"symbols": [
        {"instrument": {"assetClass": "equity", "venueId": "US", "currency": "USD"}},
        {"instrument": {"assetClass": "fund", "venueId": "US", "currency": "USD"}},
    ]}
    bm_mixed = default_benchmark(mixed_source)
    assert bm_mixed["mode"] == "symbols"
    assert bm_mixed["parts"] == [("SPY", 60.0), ("IEF", 40.0)]

    # User-entered benchmark must never be overwritten
    custom = resolved_benchmark(cn_source, {"benchmark": "US:QQQ 50%, US:TLT 50%"})
    assert custom["mode"] == "symbols"
    assert custom["auto"] is False
    assert custom["parts"] == [("US:QQQ", 50.0), ("US:TLT", 50.0)]


def test_composite_benchmark_month_end_reset_and_intra_month_drift_exact():
    from modules.quant.native.allocation_holdings import composite_benchmark_from_closes

    # Spans 3 calendar months: Jan (3 days), Feb (3 days), Mar (2 days)
    dates = pd.to_datetime([
        "2024-01-29", "2024-01-30", "2024-01-31",
        "2024-02-01", "2024-02-15", "2024-02-29",
        "2024-03-01", "2024-03-04",
    ])
    spy = [100.0, 110.0, 121.0, 121.0, 133.1, 146.41, 131.769, 144.9459]
    ief = [100.0, 100.0, 95.0, 96.9, 96.9, 92.055, 92.055, 96.65775]
    closes = pd.DataFrame({"SPY": spy, "IEF": ief}, index=dates)

    # Hand-calculate daily returns with calendar month-end close weight reset & intra-month natural drift, zero cost
    w = {"SPY": 0.6, "IEF": 0.4}
    expected = []
    for i in range(1, len(dates)):
        r_spy = spy[i] / spy[i - 1] - 1.0
        r_ief = ief[i] / ief[i - 1] - 1.0
        r_p = w["SPY"] * r_spy + w["IEF"] * r_ief
        expected.append(r_p)
        g_spy = w["SPY"] * (1.0 + r_spy)
        g_ief = w["IEF"] * (1.0 + r_ief)
        tot = g_spy + g_ief
        w = {"SPY": g_spy / tot, "IEF": g_ief / tot}
        if i + 1 < len(dates) and dates[i].month != dates[i + 1].month:
            w = {"SPY": 0.6, "IEF": 0.4}

    daily, opening = composite_benchmark_from_closes(closes, {"SPY": 0.6, "IEF": 0.4})
    assert daily is not None and opening is not None
    got = daily.to_list()
    assert len(got) == len(expected)
    for g, e in zip(got, expected, strict=True):
        assert abs(g - e) < 1e-12
    # Verify Feb 1 opening weight was reset to exact 0.60 / 0.40 at Jan 31 month-end close
    assert abs(opening.loc[pd.Timestamp("2024-02-01"), "SPY"] - 0.6) < 1e-12
    assert abs(opening.loc[pd.Timestamp("2024-03-01"), "SPY"] - 0.6) < 1e-12


def test_composite_benchmark_late_start_and_fx_conversion():
    from modules.quant.native.allocation_holdings import composite_benchmark_from_closes

    dates = pd.date_range("2024-01-02", periods=10, freq="B")
    # Benchmark starts on day 5 (NaN before) — must not crash
    bm = [np.nan] * 4 + [100.0, 102.0, 101.0, 105.0, 104.0, 108.0]
    closes = pd.DataFrame({"BM": bm}, index=dates)
    daily, _opening = composite_benchmark_from_closes(closes, {"BM": 1.0})
    valid = daily.dropna()
    assert len(valid) == 5
    assert abs(valid.iloc[0] - 0.02) < 1e-12

    # Cross-currency conversion before excess return: USD asset converted to CNY via USDCNY FX
    fx = pd.Series([7.0, 7.07, 7.14, 7.07, 7.14, 7.21], index=dates[4:])
    bm_usd = pd.Series(bm[4:], index=dates[4:])
    bm_cny = (bm_usd * fx).to_frame("BM")
    daily_cny, _ = composite_benchmark_from_closes(bm_cny, {"BM": 1.0})
    expected_r0 = (102.0 * 7.07) / (100.0 * 7.0) - 1.0
    assert abs(daily_cny.dropna().iloc[0] - expected_r0) < 1e-12


def test_brinson_daily_drifted_fixed_and_random_multi_period_closure():
    if str(QUANT) not in sys.path:
        sys.path.insert(0, str(QUANT))
    from native.allocation_results import brinson

    # 1. Fixed multi-day example across 2 sectors with drifting daily weights
    dates = pd.date_range("2024-01-02", periods=5, freq="B")
    asset_r = pd.DataFrame({
        "A": [0.02, -0.01, 0.03, 0.01, -0.02],
        "B": [0.01, 0.02, -0.01, 0.02, 0.01],
        "C": [-0.01, 0.01, 0.02, -0.01, 0.03],
    }, index=dates)
    p_w = pd.DataFrame({
        "A": [0.50, 0.51, 0.50, 0.52, 0.51],
        "B": [0.30, 0.29, 0.30, 0.28, 0.29],
        "C": [0.20, 0.20, 0.20, 0.20, 0.20],
    }, index=dates)
    b_w = pd.DataFrame({
        "A": [0.30, 0.31, 0.30, 0.32, 0.31],
        "B": [0.30, 0.29, 0.30, 0.28, 0.29],
        "C": [0.40, 0.40, 0.40, 0.40, 0.40],
    }, index=dates)
    classes = {"A": "Equity", "B": "Equity", "C": "Bond"}

    port_r = (p_w * asset_r).sum(axis=1)
    bench_r = (b_w * asset_r).sum(axis=1)
    expected_excess = float((1.0 + port_r).prod() - (1.0 + bench_r).prod())

    out = brinson(p_w, asset_r, classes, bench_weights=b_w, bench_returns=bench_r)
    assert out["outOfPool"] is False
    assert abs(out["total"]["excess"] - expected_excess) < 1e-12
    sum_effects = out["total"]["allocation"] + out["total"]["selection"] + out["total"]["interaction"]
    assert abs(sum_effects - expected_excess) < 1e-9
    row_sum = sum(r["allocation"] + r["selection"] + r["interaction"] for r in out["rows"])
    assert abs(row_sum - expected_excess) < 1e-9

    # 2. 20 random multi-period property tests with true intra-month drift & month-end resets
    rng = random.Random(20240301)
    for trial in range(20):
        n_days = rng.randint(15, 65)
        idx = pd.date_range("2024-01-02", periods=n_days, freq="B")
        syms = [f"S{k}" for k in range(rng.randint(3, 6))]
        cls_map = {s: f"G{k % 3}" for k, s in enumerate(syms)}
        r_mat = pd.DataFrame(
            [[rng.uniform(-0.04, 0.045) for _ in syms] for _ in range(n_days)],
            index=idx, columns=syms,
        )
        p_init = [rng.uniform(0.1, 1.0) for _ in syms]
        p_init = [x / sum(p_init) for x in p_init]
        b_init = [rng.uniform(0.1, 1.0) for _ in syms]
        b_init = [x / sum(b_init) for x in b_init]
        pw_rows, bw_rows = [], []
        wp, wb = list(p_init), list(b_init)
        for i in range(n_days):
            pw_rows.append(list(wp))
            bw_rows.append(list(wb))
            row_r = r_mat.iloc[i].to_list()
            wp = [w * (1.0 + r) for w, r in zip(wp, row_r, strict=True)]
            wp = [w / sum(wp) for w in wp]
            wb = [w * (1.0 + r) for w, r in zip(wb, row_r, strict=True)]
            wb = [w / sum(wb) for w in wb]
            if i % 20 == 19:
                wp = list(p_init)
            if i + 1 < n_days and idx[i].month != idx[i + 1].month:
                wb = list(b_init)
        pw_df = pd.DataFrame(pw_rows, index=idx, columns=syms)
        bw_df = pd.DataFrame(bw_rows, index=idx, columns=syms)
        pr = (pw_df * r_mat).sum(axis=1)
        br = (bw_df * r_mat).sum(axis=1)
        tot_excess = float((1.0 + pr).prod() - (1.0 + br).prod())
        res = brinson(pw_df, r_mat, cls_map, bench_weights=bw_df, bench_returns=br)
        got_sum = res["total"]["allocation"] + res["total"]["selection"] + res["total"]["interaction"]
        assert abs(got_sum - tot_excess) < 1e-9, f"Trial {trial}: {got_sum} vs {tot_excess}"

    # 3. Out-of-pool benchmark returns total excess only (empty sector breakdown)
    out_ext = brinson(p_w, asset_r, classes, bench_weights=None, bench_returns=bench_r)
    assert out_ext["outOfPool"] is True
    assert out_ext["rows"] == []
    assert abs(out_ext["total"]["excess"] - expected_excess) < 1e-12


def test_library_after_benchmark_of_and_allocation_parity():
    from modules.quant.backend.library_after import allocation, benchmark_of
    from modules.quant.native.allocation_holdings import composite_benchmark_from_closes

    meta = {"allocation": {"benchmark": {"mode": "symbols", "label": "SPY 60%, IEF 40%", "weights": {"US:SPY": 0.6, "US:IEF": 0.4}}}}
    bm = benchmark_of(meta)
    assert bm["mode"] == "symbols" and bm["key"] == "vsBenchmark"
    assert bm["weights"] == {"US:SPY": 0.6, "US:IEF": 0.4}

    dates = pd.to_datetime([
        "2024-01-29", "2024-01-30", "2024-01-31",
        "2024-02-01", "2024-02-02", "2024-02-29", "2024-03-01",
    ])
    ms = [int(ts.value // 1_000_000) for ts in dates]
    closes = pd.DataFrame({
        "US:SPY": [100.0, 102.0, 105.0, 104.0, 106.0, 110.0, 112.0],
        "US:IEF": [100.0, 99.0, 98.0, 99.5, 99.0, 97.0, 98.0],
    }, index=ms)
    values = pd.DataFrame([
        {"datetime": t, "instrument": sym, "value": w}
        for t in ms for sym, w in (("US:SPY", 0.6), ("US:IEF", 0.4))
    ])
    fig, _pts = allocation(
        values, closes, scheduled=set(ms[1:]), published_through=ms[0],
        published={"value": 0.1, "riskShares": {}}, annualization=252, shares={}, every="month",
        risk_free=0.0, benchmark=bm, settings={},
    )
    assert fig is not None
    # Portfolio itself is 60/40 month-end rebalanced with 0 cost, matching composite_benchmark_from_closes
    core_daily, _ = composite_benchmark_from_closes(closes, {"US:SPY": 0.6, "US:IEF": 0.4})
    assert core_daily is not None
    assert abs(fig["benchmark"]["since"]) < 1e-2


# --------------------------------------------------------------------------- #7a: Preset rebalance schedule & WeightRebalance continuation fix
def test_preset_rebalance_params_and_calendar_schedule_deferral():
    from modules.quant import talyx_quant as q
    from modules.quant.backend.object_params import read_parameters
    from modules.quant.native.strategy_presets import PRESETS

    for key in ("ranked", "rebalance"):
        info = read_parameters(PRESETS[key]["source"])
        assert info["errors"] == []
        params = info["parameters"]
        names = [p["name"] for p in params]
        assert "rebalance_every" in names
        assert "rebalance_schedule" in names
        every = next(p for p in params if p["name"] == "rebalance_every")
        assert every["unit"] == "signals"
        assert every["label"] == "Every N signals"
        assert every["showIf"] == {"rebalance_schedule": "signal"}
        sched = next(p for p in params if p["name"] == "rebalance_schedule")
        assert sched["default"] == "signal"
        assert [c["value"] for c in sched["options"]] == ["signal", "week", "month", "quarter", "year"]

    # Exchange-local calendar boundaries via vocabulary.trading_day:
    # 2024-01-31 18:00 UTC is 2024-02-01 02:00 Asia/Shanghai (Feb!), but 2024-01-31 13:00 America/New_York (Jan!)
    ts_ns = int(dt.datetime(2024, 1, 31, 18, 0, tzinfo=dt.UTC).timestamp() * 1_000_000_000)
    sh_day = q.trading_day(ts_ns, timezone="Asia/Shanghai")
    ny_day = q.trading_day(ts_ns, timezone="America/New_York")
    assert q.rebalance_period_key(sh_day, "month") == (2024, 2)
    assert q.rebalance_period_key(ny_day, "month") == (2024, 1)
    assert q.rebalance_period_key(sh_day, "quarter") == (2024, 1)
    assert q.rebalance_period_key(sh_day, "year") == 2024


def test_rebalance_schedule_defers_on_skip_and_weight_rebalance_ignores_carry_forward(monkeypatch):
    from types import ModuleType, SimpleNamespace

    from modules.quant import talyx_quant
    from modules.quant.native.strategy_presets import PRESETS

    def _build_preset(kind, *, schedule="month", every=1):
        q_mod = ModuleType("talyx_quant")
        q_mod.Strategy = type("Strategy", (), {
            "rebalance_to": lambda self, target, **kw: self.rebalance_calls.append(dict(target)),
            "trading_day": lambda self, ts, inst=None: talyx_quant.trading_day(ts, timezone="UTC"),
            "price_in_account_currency": lambda self, inst, price=None: self.last_close(inst) if price is None else price,
        })
        q_mod.library_param = lambda _name, _default, **_kw: "sig"
        q_mod.param = lambda name, default, **_kw: every if name == "rebalance_every" else (2 if name == "top_n" else default)
        q_mod.choice = lambda name, default, _opts, **_kw: schedule if name == "rebalance_schedule" else default
        q_mod.tradable_quantity = talyx_quant.tradable_quantity
        model = ModuleType("nautilus_trader.model")
        model.OrderSide = SimpleNamespace(BUY="BUY", SELL="SELL")
        monkeypatch.setitem(sys.modules, "talyx_quant", q_mod)
        monkeypatch.setitem(sys.modules, "nautilus_trader.model", model)
        scope = {}
        exec(PRESETS[kind]["source"], scope)
        cls_name = {"ranked": "RankedPortfolio", "rebalance": "WeightRebalance"}[kind]
        strat = scope[cls_name]()
        strat.by_name = {"A": "A", "B": "B"}
        strat.instrument_ids = ["A", "B"]
        strat.universe = lambda _at: ["A", "B"]
        strat.is_tradable = lambda *args: True
        strat.last_close = lambda _inst: 100.0
        strat._block_open = False
        strat.open_orders = lambda: ["pending"] if strat._block_open else []
        strat.rebalance_calls = []
        strat.cache = SimpleNamespace(
            positions_open=lambda: [],
            instrument=lambda _i: SimpleNamespace(id="A", size_increment=SimpleNamespace(as_double=lambda: 1.0)),
        )
        strat.portfolio = SimpleNamespace(net_position=lambda _i: 0.0)
        strat.position_size = lambda _i: 0.0
        strat.equity = lambda: 100_000.0
        strat.average_dollar_volume = lambda _i, _n: 1_000_000.0
        strat.volatility = lambda _i, _n: 0.2
        strat.sector_of = lambda _i: None
        return strat

    def _sec(moment, vals):
        return {k: SimpleNamespace(name="sig", field="v", instrument_id=k, value=v, version="1", ts_init=moment, batch_end=True) for k, v in vals.items()}

    d1 = int(dt.datetime(2024, 1, 2, tzinfo=dt.UTC).timestamp() * 1e9)
    d2 = int(dt.datetime(2024, 1, 15, tzinfo=dt.UTC).timestamp() * 1e9)
    d3 = int(dt.datetime(2024, 2, 1, tzinfo=dt.UTC).timestamp() * 1e9)
    d4 = int(dt.datetime(2024, 2, 2, tzinfo=dt.UTC).timestamp() * 1e9)
    d5 = int(dt.datetime(2024, 2, 10, tzinfo=dt.UTC).timestamp() * 1e9)

    r = _build_preset("ranked", schedule="month")
    r.settle(d1, _sec(d1, {"A": 2.0, "B": 1.0}))
    assert len(r.rebalance_calls) == 1  # Jan executed
    r.settle(d2, _sec(d2, {"A": 2.0, "B": 1.0}))
    assert len(r.rebalance_calls) == 1  # Still Jan -> skipped
    r._block_open = True
    r.settle(d3, _sec(d3, {"A": 2.0, "B": 1.0}))
    assert len(r.rebalance_calls) == 1  # Feb 1 blocked by open order -> eligibility deferred!
    r._block_open = False
    r.settle(d4, _sec(d4, {"A": 2.0, "B": 1.0}))
    assert len(r.rebalance_calls) == 2  # Feb 2 deferred rebalance executes!
    r.settle(d5, _sec(d5, {"A": 2.0, "B": 1.0}))
    assert len(r.rebalance_calls) == 2  # Still Feb -> skipped

    # WeightRebalance post-publication continuation fix (no daily repeat on carried-forward weights)
    w = _build_preset("rebalance", schedule="signal", every=1)

    def _feed_weight(moment, vals):
        items = list(vals.items())
        for idx, (k, v) in enumerate(items):
            w.on_data(SimpleNamespace(data=SimpleNamespace(
                name="sig", field="w", instrument_id=k, value=v, version="1",
                ts_init=moment, batch_end=(idx == len(items) - 1),
            )))

    _feed_weight(d1, {"A": 0.6, "B": 0.4})
    assert len(w.rebalance_calls) == 1
    _feed_weight(d2, {"A": 0.6, "B": 0.4})
    _feed_weight(d3, {"A": 0.6, "B": 0.4})
    assert len(w.rebalance_calls) == 1  # Carried-forward identical weights ignored
    _feed_weight(d4, {"A": 0.5, "B": 0.5})
    assert len(w.rebalance_calls) == 2  # New weights execute immediately


# --------------------------------------------------------------------------- #9: CFD MQL5 Swap, Margin, FX, Volume, Freeze, M1, Last-chart rejection
def test_mql5_all_swap_modes_and_rollover_rules():
    from modules.quant.native.cfd_execution import (
        SWAP_CURRENCY_DEPOSIT,
        SWAP_CURRENCY_MARGIN,
        SWAP_CURRENCY_SYMBOL,
        SWAP_DISABLED,
        SWAP_INTEREST_CURRENT,
        SWAP_INTEREST_OPEN,
        SWAP_POINTS,
        SWAP_REOPEN_BID,
        SWAP_REOPEN_CURRENT,
        calc_swap,
        calc_swap_per_night,
    )

    eurusd = {
        "contractSize": 100_000.0, "point": 0.00001,
        "currencyBase": "EUR", "currencyProfit": "USD", "currencyMargin": "EUR",
        "swapMode": SWAP_POINTS, "swapLong": -0.7, "swapShort": 0.2, "swapRollover3Days": 3,
    }
    xauusd = {
        "contractSize": 100.0, "point": 0.01,
        "currencyBase": "XAU", "currencyProfit": "USD", "currencyMargin": "USD",
        "swapMode": SWAP_POINTS, "swapLong": -12.6, "swapShort": 3.5, "swapRollover3Days": 3,
    }

    assert abs(calc_swap_per_night(eurusd, 1.0, current_price=1.1000) - (-0.70)) < 1e-9
    assert abs(calc_swap_per_night(xauusd, 1.0, current_price=2400.0) - (-12.60)) < 1e-9

    val, nights = calc_swap(eurusd, 1.0, dt.date(2024, 5, 1), dt.date(2024, 5, 1), current_price=1.1000)
    assert val == 0.0 and nights == 0

    val, nights = calc_swap(eurusd, 1.0, dt.date(2024, 4, 30), dt.date(2024, 5, 1), current_price=1.1000)
    assert nights == 1 and abs(val - (-0.70)) < 1e-9

    val, nights = calc_swap(eurusd, 1.0, dt.date(2024, 5, 1), dt.date(2024, 5, 2), current_price=1.1000)
    assert nights == 3 and abs(val - (-2.10)) < 1e-9

    val, nights = calc_swap(eurusd, 1.0, dt.date(2024, 5, 3), dt.date(2024, 5, 6), current_price=1.1000)
    assert nights == 1 and abs(val - (-0.70)) < 1e-9

    assert calc_swap_per_night({**eurusd, "swapMode": SWAP_DISABLED}, 1.0, current_price=1.10) == 0.0
    s2 = calc_swap_per_night({**eurusd, "swapMode": SWAP_CURRENCY_SYMBOL, "swapLong": -5.0}, 1.0, current_price=1.10)
    assert abs(s2 - (-5.50)) < 1e-9
    s3 = calc_swap_per_night({**eurusd, "swapMode": SWAP_CURRENCY_MARGIN, "swapLong": -4.0}, 1.0, current_price=1.10)
    assert abs(s3 - (-4.40)) < 1e-9
    s4 = calc_swap_per_night({**eurusd, "swapMode": SWAP_CURRENCY_DEPOSIT, "swapLong": -3.25}, 2.0, current_price=1.10)
    assert abs(s4 - (-6.50)) < 1e-9
    s5 = calc_swap_per_night({**eurusd, "swapMode": SWAP_INTEREST_CURRENT, "swapLong": -3.6}, 1.0, current_price=1.20, open_price=1.10)
    assert abs(s5 - (-12.0)) < 1e-9
    s6 = calc_swap_per_night({**eurusd, "swapMode": SWAP_INTEREST_OPEN, "swapLong": -3.6}, 1.0, current_price=1.20, open_price=1.10)
    assert abs(s6 - (-11.0)) < 1e-9
    s7 = calc_swap_per_night({**eurusd, "swapMode": SWAP_REOPEN_CURRENT, "swapLong": -0.7}, 1.0, current_price=1.10)
    s8 = calc_swap_per_night({**eurusd, "swapMode": SWAP_REOPEN_BID, "swapLong": -0.7}, 1.0, current_price=1.10, bid_price=1.0999)
    assert abs(s7 - (-0.70)) < 1e-9 and abs(s8 - (-0.70)) < 1e-9


def test_mql5_margin_formulas_cross_fx_and_volume_rounding():
    from modules.quant.native.cfd_execution import (
        CALC_CFD,
        CALC_CFDINDEX,
        CALC_CFDLEVERAGE,
        CALC_FOREX,
        CALC_FOREX_NO_LEVERAGE,
        CALC_FUTURES,
        CALC_SERV_COLLATERAL,
        calc_margin,
        effective_nautilus_margin_init,
        fx_convert,
        round_lots,
        unit_size_precision,
    )

    eurusd = {"calcMode": CALC_FOREX, "contractSize": 100_000.0, "currencyBase": "EUR", "currencyProfit": "USD", "currencyMargin": "EUR"}
    m_eur = calc_margin(eurusd, 1.0, 1.10, leverage=100.0, account_currency="USD")
    assert abs(m_eur - 1100.0) < 1e-9
    assert effective_nautilus_margin_init(eurusd, 1.10, leverage=100.0, account_currency="USD") == Decimal("0.01000000")

    xauusd = {"calcMode": CALC_CFDLEVERAGE, "contractSize": 100.0, "currencyBase": "XAU", "currencyProfit": "USD", "currencyMargin": "USD"}
    assert abs(calc_margin(xauusd, 1.0, 2400.0, leverage=100.0, account_currency="USD") - 2400.0) < 1e-9
    assert abs(calc_margin({**xauusd, "calcMode": CALC_CFD, "marginRate": 0.05}, 1.0, 2400.0, leverage=100.0) - 12000.0) < 1e-9
    assert abs(calc_margin({**eurusd, "calcMode": CALC_FOREX_NO_LEVERAGE}, 1.0, 1.10, leverage=100.0) - 110_000.0) < 1e-9
    idx_spec = {"calcMode": CALC_CFDINDEX, "contractSize": 1.0, "tickSize": 0.25, "tickValue": 0.5, "tickValueCurrency": "USD", "currencyMargin": "USD"}
    assert abs(calc_margin(idx_spec, 2.0, 5000.0, leverage=100.0) - 20_000.0) < 1e-9
    # P0 #2: CALC_CFDINDEX when MetaQuotes-Demo reports JPY tickValue without tickValueCurrency:
    # must stay consistent across USD / JPY / EUR accounts (no 150-160x error).
    fx = {"USDJPY": 150.0, "EURUSD": 1.10}
    us500_no_tv_ccy = {
        "calcMode": CALC_CFDINDEX, "contractSize": 1.0, "tickSize": 0.01, "tickValue": 1.50,
        "currencyProfit": "USD", "currencyMargin": "USD", "marginRate": 0.05,
    }
    m_usd = calc_margin(us500_no_tv_ccy, 2.0, 5000.0, leverage=100.0, account_currency="USD", fx_rates=fx)
    m_jpy = calc_margin(us500_no_tv_ccy, 2.0, 5000.0, leverage=100.0, account_currency="JPY", fx_rates=fx)
    m_eur = calc_margin(us500_no_tv_ccy, 2.0, 5000.0, leverage=100.0, account_currency="EUR", fx_rates=fx)
    assert abs(m_usd - 500.0) < 1e-6
    assert abs(fx_convert(m_jpy, "JPY", "USD", fx) - m_usd) < 1e-6
    assert abs(fx_convert(m_eur, "EUR", "USD", fx) - m_usd) < 1e-6
    r_usd = effective_nautilus_margin_init(us500_no_tv_ccy, 5000.0, leverage=100.0, account_currency="USD", fx_rates=fx)
    r_jpy = effective_nautilus_margin_init(us500_no_tv_ccy, 5000.0, leverage=100.0, account_currency="JPY", fx_rates=fx)
    r_eur = effective_nautilus_margin_init(us500_no_tv_ccy, 5000.0, leverage=100.0, account_currency="EUR", fx_rates=fx)
    assert r_usd == r_jpy == r_eur == Decimal("0.05000000")
    # Explicit tickValueCurrency="JPY" converts accurately to USD / JPY / EUR accounts:
    us500_jpy_tv = {**us500_no_tv_ccy, "tickValueCurrency": "JPY"}
    mt_usd = calc_margin(us500_jpy_tv, 2.0, 5000.0, leverage=100.0, account_currency="USD", fx_rates=fx)
    mt_jpy = calc_margin(us500_jpy_tv, 2.0, 5000.0, leverage=100.0, account_currency="JPY", fx_rates=fx)
    mt_eur = calc_margin(us500_jpy_tv, 2.0, 5000.0, leverage=100.0, account_currency="EUR", fx_rates=fx)
    assert abs(mt_usd - 500.0) < 1e-6
    assert abs(fx_convert(mt_jpy, "JPY", "USD", fx) - mt_usd) < 1e-6
    assert abs(fx_convert(mt_eur, "EUR", "USD", fx) - mt_usd) < 1e-6
    rt_usd = effective_nautilus_margin_init(us500_jpy_tv, 5000.0, leverage=100.0, account_currency="USD", fx_rates=fx)
    rt_jpy = effective_nautilus_margin_init(us500_jpy_tv, 5000.0, leverage=100.0, account_currency="JPY", fx_rates=fx)
    rt_eur = effective_nautilus_margin_init(us500_jpy_tv, 5000.0, leverage=100.0, account_currency="EUR", fx_rates=fx)
    assert abs(float(rt_usd) - 0.05) < 1e-6 and rt_usd == rt_jpy == rt_eur
    assert abs(calc_margin({"calcMode": CALC_FUTURES, "marginInitial": 1500.0, "currencyMargin": "USD"}, 2.0, 100.0) - 3000.0) < 1e-9
    assert calc_margin({"calcMode": CALC_SERV_COLLATERAL, "currencyMargin": "USD"}, 1.0, 100.0) == 0.0

    assert abs(fx_convert(1000.0, "EUR", "USD", {"EURUSD": 1.10}) - 1100.0) < 1e-9
    assert abs(fx_convert(15_000.0, "JPY", "USD", {"USDJPY.m": 150.0}) - 100.0) < 1e-9
    with pytest.raises(ValueError, match="Missing cross-currency conversion pair"):
        fx_convert(1000.0, "CHF", "USD", {"EURUSD": 1.10})

    assert round_lots(0.129, 0.01, 0.01, 10.0) == 0.12
    assert round_lots(0.005, 0.01, 0.01, 10.0) == 0.0
    assert round_lots(15.0, 0.01, 0.01, 10.0) == 10.0
    assert unit_size_precision(0.01, 100_000.0) == (0, "1000")
    assert unit_size_precision(0.01, 100.0) == (0, "1")
    assert unit_size_precision(0.01, 10.0) == (1, "0.1")


def test_last_chart_cfd_rejected_and_hardlink_freeze_and_m1_synthesis(tmp_path):
    from talyx_sdk import ContractError

    from modules.quant.backend.object_data import instrument_terms
    from modules.quant.native.cfd_execution import (
        fast_dec128_16,
        freeze_quote_file,
        iter_quote_parquet_batches,
        synthesize_m1_quotes,
    )

    bad_inst = {
        "instrumentId": "mt5:demo:FUT_LAST", "venueId": "mt5:demo", "symbol": "FUT_LAST", "displaySymbol": "FUT_LAST",
        "marketType": "cfd", "assetClass": "index", "currency": "USD", "calendarId": "UTC",
    }
    dummy_frame = pd.DataFrame({"open": [100.0], "high": [101.0], "low": [99.0], "close": [100.5], "volume": [10]})
    bad_term = {"priceIncrement": "0.01", "cfd": {"chartMode": "last", "contractSize": 1.0, "point": 0.01, "digits": 2, "volumeMin": 0.01, "volumeMax": 100.0, "volumeStep": 0.01}}
    with pytest.raises(ContractError, match="no execution terms"):
        instrument_terms(bad_inst, dummy_frame, bad_term)

    src = tmp_path / "market_quotes_2024-01.parquet"
    tbl = pa.table({
        "time": pa.array([1_704_067_200_000_000_000, 1_704_067_201_000_000_000], type=pa.int64()),
        "bid": pa.array([1.10000, 1.10010], type=pa.float64()),
        "ask": pa.array([1.10020, 1.10030], type=pa.float64()),
        "flags": pa.array([6, 6], type=pa.int32()),
    })
    pq.write_table(tbl, src)
    c1 = freeze_quote_file(src, tmp_path / "cell1" / "q.parquet")
    c2 = freeze_quote_file(src, tmp_path / "cell2" / "q.parquet")
    assert os.stat(src).st_ino == os.stat(c1).st_ino == os.stat(c2).st_ino
    batches = list(iter_quote_parquet_batches([c1]))
    assert len(batches) == 1 and len(batches[0][0]) == 2

    t_arr, b_arr, a_arr = synthesize_m1_quotes(
        np.array([1_704_067_200_000_000_000, 1_704_067_260_000_000_000], dtype=np.int64),
        np.array([1.1000, 1.1010]),
        np.array([1.1020, 1.1015]),
        np.array([1.0990, 1.0980]),
        np.array([1.1010, 1.0990]),
        np.array([15.0, 20.0]),
        point=0.00001,
    )
    assert len(t_arr) == 8
    assert list(b_arr[:4]) == [1.1000, 1.0990, 1.1020, 1.1010]
    assert list(b_arr[4:]) == [1.1010, 1.1015, 1.0980, 1.0990]
    assert abs((a_arr[0] - b_arr[0]) - 0.00015) < 1e-12
    assert abs((a_arr[4] - b_arr[4]) - 0.00020) < 1e-12

    arr = fast_dec128_16(np.array([1.10020, 2345.67]), precision=5)
    assert arr[0].as_py() == Decimal("1.1002000000000000")
    assert arr[1].as_py() == Decimal("2345.6700000000000000")
    with pytest.raises(ValueError, match="precision"):
        fast_dec128_16(np.array([1.0]), precision=-1)
    with pytest.raises(ValueError, match="precision"):
        fast_dec128_16(np.array([1.0]), precision=17)
    with pytest.raises(ValueError, match="negative"):
        fast_dec128_16(np.array([-0.5]), precision=2)
    with pytest.raises(ValueError, match="finite"):
        fast_dec128_16(np.array([np.nan]), precision=2)

    from modules.quant.native.cfd_execution import index_quote_files, overlapping_quote_rows
    wide_src = tmp_path / "wide_quotes.parquet"
    t0 = 1_704_067_200_000_000_000
    n_wide = 10_000
    step_ns = 1_000_000_000
    pq.write_table(pa.table({
        "time": pa.array([t0 + i * step_ns for i in range(n_wide)], type=pa.int64()),
        "bid": pa.array([1.1] * n_wide, type=pa.float64()),
        "ask": pa.array([1.1002] * n_wide, type=pa.float64()),
    }), wide_src)
    indexed = index_quote_files([wide_src])
    full_est = overlapping_quote_rows(indexed, t0, t0 + (n_wide - 1) * step_ns)
    tenth_est = overlapping_quote_rows(indexed, t0, t0 + (n_wide // 10) * step_ns)
    assert full_est == n_wide
    assert 900 <= tenth_est <= 1100
    assert overlapping_quote_rows(indexed, t0 - 10 * step_ns, t0 - step_ns) == 0


# --------------------------------------------------------------------------- AI docs, GUIDE length & parity
def test_quant_guide_length_and_mql5_ai_doc_registered():
    guide = (QUANT / "GUIDE.md").read_text(encoding="utf-8")
    assert len(guide) <= 2500, f"GUIDE.md is {len(guide)} chars (limit 2500)"
    mql5_doc = QUANT / "docs" / "mql5.md"
    assert mql5_doc.is_file()
    text = mql5_doc.read_text(encoding="utf-8")
    assert "lots_to_qty" in text and "margin_per_lot" in text
    manifest = json.loads((QUANT / "talyx.module.json").read_text(encoding="utf-8"))
    topics = (manifest.get("ai") or {}).get("docs") or []
    assert any(d.get("topic") == "mql5" and d.get("file") == "docs/mql5.md" for d in topics)


def test_effective_nautilus_margin_init_guards_missing_profit_ccy_and_mismatch():
    """R1 #10b: effective_nautilus_margin_init falls back to exact FX conversion whenever
    currencyProfit is missing or margin_ccy != profit_ccy across CFD/stocks/index/futures modes."""
    from modules.quant.native.cfd_execution import (
        CALC_CFD,
        CALC_CFDINDEX,
        CALC_CFDLEVERAGE,
        CALC_EXCH_STOCKS,
        CALC_FUTURES,
        calc_margin_per_lot,
        effective_nautilus_margin_init,
        fx_convert,
    )

    fx = {"EURUSD": 1.10}
    price = 100.0
    cs = 10.0
    for mode, margin_rate in (
        (CALC_CFDLEVERAGE, 1.0),
        (CALC_CFD, 0.25),
        (CALC_EXCH_STOCKS, 0.50),
        (CALC_CFDINDEX, 0.10),
        (CALC_FUTURES, 1.0),
    ):
        # currencyProfit omitted, currencyMargin="EUR", account_currency="USD" -> raw margin is in EUR (1.10x USD notional!)
        spec_missing_profit = {
            "calcMode": mode,
            "contractSize": cs,
            "marginRate": margin_rate,
            "marginInitial": 0.0,
            "currencyMargin": "EUR",
        }
        ratio = effective_nautilus_margin_init(spec_missing_profit, price, leverage=100.0, account_currency="USD", fx_rates=fx)
        expected_margin = calc_margin_per_lot(spec_missing_profit, price, leverage=100.0, account_currency="USD", fx_rates=fx)
        nautilus_locked = float(ratio) * fx_convert(cs * price, "USD", "USD", fx)
        assert abs(nautilus_locked - expected_margin) < 1e-4, f"mode={mode}: {nautilus_locked} vs {expected_margin}"
        # Must NOT take the un-converted algebraic shortcut (would be 1/1.10 of expected_margin!)
        assert abs(float(ratio) - expected_margin / (cs * price)) < 1e-6
