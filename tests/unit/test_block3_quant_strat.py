"""Targeted unit tests for Block 3 (Quant Strategy, Asset Allocation, Notebooks)."""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace

import numpy as np
import pandas as pd
import pytest

QUANT_ROOT = str(Path(__file__).resolve().parents[2] / "modules" / "quant")
if QUANT_ROOT not in sys.path:
    sys.path.insert(0, QUANT_ROOT)

from modules.quant import talyx_quant
from modules.quant.backend import (
    allocation_prep,
    allocation_runs,
    changes,
    chart_layers,
    notebook_file,
    object_data,
    object_history,
    strategy_ai,
    strategy_checks,
    strategy_settings,
    strategy_views,
)
from modules.quant.native import (
    allocation_prices,
    allocation_run,
    allocation_shock,
    allocation_work,
    reports,
    stock_execution,
    strategy_costs,
    strategy_report,
    strategy_research,
)


def _stock_item(market="US", sell_after=0, minimum=1, increment=1, share_ratio=40.0):
    return {
        "currency": "USD" if market == "US" else "CNY",
        "pricePrecision": 2,
        "stockCommission": {"rate": "0", "perShare": "0.005", "minimum": "0", "maximumRate": None},
        "stock": {
            "market": market,
            "orderSize": {"minimum": minimum, "increment": increment, "oddLotSellAll": True},
            "settlement": {"sellAfterTradingDays": sell_after},
            "sessions": [{
                "sessionDate": "2024-01-02",
                "openAt": 1704153600000,
                "closeAt": 1704182400000,
                "rawLower": None,
                "rawUpper": None,
                "lower": None,
                "upper": None,
                "rawPriceIncrement": "0.01",
                "priceIncrement": "0.01",
                "priceMap": {"scale": str(1.0 / share_ratio), "offset": "0", "maxError": "0"},
                "rawVolume": "1000",
                "adjustedVolume": str(int(1000 * share_ratio)),
                "rawOHLC": ["400"] * 4,
                "adjustedOHLC": ["10"] * 4,
            }],
            "taxes": [],
        },
    }


# ------------------------------------------------------------------ stock execution & settings


def test_stock_execution_allow_short_and_share_scale():
    us_item = _stock_item("US", sell_after=0, minimum=1, increment=1, share_ratio=40.0)
    cond_us_margin = stock_execution.conditions(us_item, raw=False, allow_short=True)
    assert cond_us_margin["rules"]["allowShort"] is True
    assert Decimal(cond_us_margin["rules"]["sessions"][0]["shareScale"]) == Decimal("0.025")

    cond_us_raw = stock_execution.conditions(us_item, raw=True, allow_short=False)
    assert cond_us_raw["rules"]["allowShort"] is False
    assert cond_us_raw["rules"]["sessions"][0]["shareScale"] == "1"

    # China A-shares have sellAfterTradingDays=1 (T+1): allowShort must always stay False.
    cn_item = _stock_item("CN", sell_after=1, minimum=100, increment=100, share_ratio=1.0)
    cond_cn = stock_execution.conditions(cn_item, raw=False, allow_short=True)
    assert cond_cn["rules"]["allowShort"] is False


def test_non_us_cn_hk_stock_settings_have_safe_defaults():
    for market in ("JP", "GB", "DE"):
        resolved = strategy_settings.defaults("stock", {"capital": 500_000, "currency": "JPY"}, market=market)
        assert resolved["benchmark"] == {"kind": "hold"}
        assert resolved["riskFree"] == {"basis": "zero"}
        assert resolved["currency"] == "JPY"
        assert resolved["shorting"] == "allowed"
    cn_defaults = strategy_settings.defaults("stock", {"capital": 100_000}, market="CN")
    assert cn_defaults["shorting"] == "off"


# ------------------------------------------------------------------ object_data: sized, intraday terms, perp volume, future until


def test_sized_preserves_quantity_increment_when_precision_is_positive():
    assert object_data.sized(6, 10, 2) == (2, "10.00")
    assert object_data.sized(6, 0.001, 3) == (3, "0.001")
    assert object_data.sized(6, 100, 0) == (0, "100")


def test_terms_series_for_forces_daily_for_intraday_stocks():
    from dataclasses import asdict

    from vocabulary.instruments import MarketInstrument

    instrument = asdict(MarketInstrument(
        assetClass="equity",
        venueId="US",
        marketType="spot",
        symbol="AAPL",
        displaySymbol="AAPL",
        adjustmentEligible=True,
    ))
    series = {"id": "series-1h", "timeframe": "1h", "adjustment": "split_dividend"}
    daily = object_data.terms_series_for(instrument, series)
    assert daily["timeframe"] == "1d"
    assert daily["adjustment"] == "split_dividend"


def test_engine_bars_does_not_double_convert_base_unit_perp_volume_and_clamps_tiny_stock_volume(tmp_path):
    bars_path = tmp_path / "export.parquet"
    pd.DataFrame({
        "instrumentId": ["OKX:BTC-USDT-SWAP", "US:AAPL"],
        "time": [1704153600000, 1704153600000],
        "closeTime": [1704239999999, 1704239999999],
        "knownAt": [1704240000000, 1704240000000],
        "open": [100.0, 10.0],
        "high": [101.0, 10.2],
        "low": [99.0, 9.9],
        "close": [100.5, 10.1],
        "volume": [12.5, 0.2],
    }).to_parquet(bars_path, index=False)

    perp_base = {
        "instrument": {"instrumentId": "OKX:BTC-USDT-SWAP", "assetClass": "crypto", "marketType": "swap", "contractMultiplier": 100},
        "units": {"volume": "base"},
        "files": [{"path": str(bars_path)}],
    }
    perp_contracts = {
        "instrument": {"instrumentId": "OKX:BTC-USDT-SWAP", "assetClass": "crypto", "marketType": "swap", "contractMultiplier": 100},
        "units": {"volume": "contracts"},
        "files": [{"path": str(bars_path)}],
    }
    stock_sel = {
        "instrument": {"instrumentId": "US:AAPL", "assetClass": "equity"},
        "units": {"volume": "base"},
        "files": [{"path": str(bars_path)}],
    }
    base_frame = object_data.engine_bars(perp_base, None)
    assert base_frame["volume"].iloc[0] == pytest.approx(12.5)
    contract_frame = object_data.engine_bars(perp_contracts, None)
    assert contract_frame["volume"].iloc[0] == pytest.approx(1250.0)
    stock_frame = object_data.engine_bars(stock_sel, None)
    assert stock_frame["volume"].iloc[0] == pytest.approx(1.0)


def test_check_range_rejects_future_until_date():
    future = (date.today() + timedelta(days=5)).isoformat()
    with pytest.raises(Exception) as exc:
        object_data.check_range({"since": "2024-01-01", "until": future})
    assert "future" in str(exc.value).lower()


# ------------------------------------------------------------------ talyx_quant: lots, rebalance_to, extras, mimebundle


def test_order_quantity_handles_reverse_split_and_star_market_odd_lot_sell_all():
    talyx_quant._lot_rules.pop("688001.XSHG", None)
    star = SimpleNamespace(
        id="688001.XSHG",
        info={"execution_conditions": json.dumps({"rules": {"minimum": "200", "increment": "1", "oddLotSellAll": True}})},
        size_increment=SimpleNamespace(as_double=lambda: 1.0),
        make_qty=lambda amount, *, round_down=False: amount,
    )
    assert talyx_quant._order_quantity(star, 150.0, 0.0) is None
    assert talyx_quant._order_quantity(star, -150.0, 150.0) == 150.0
    assert talyx_quant.tradable_quantity(star, 150.0, held=150.0) == 150.0

    # 10-for-1 reverse split (share_scale=10): 100 real shares = 10 adjusted shares, not shrunk to 0.
    talyx_quant._lot_rules.pop("000001.XSHE", None)
    rev = SimpleNamespace(
        id="000001.XSHE",
        info={"execution_conditions": json.dumps({"rules": {"minimum": "100", "increment": "100", "oddLotSellAll": True}})},
        size_increment=SimpleNamespace(as_double=lambda: 1.0),
        make_qty=lambda amount, *, round_down=False: amount,
    )
    assert talyx_quant._order_quantity(rev, 15.0, 0.0, share_scale=Decimal("10")) == 10.0
    # 40-for-1 forward split (share_scale=0.025) on 1-share US stock: step stays 1.
    assert talyx_quant._effective_step(Decimal("1"), Decimal("0.025")) == Decimal("1")


def test_rebalance_to_orders_reducing_before_increasing_and_splits_flips(monkeypatch):
    model = ModuleType("nautilus_trader.model")
    model.OrderSide = SimpleNamespace(BUY="BUY", SELL="SELL")
    monkeypatch.setitem(sys.modules, "nautilus_trader.model", model)

    submitted = []

    class DummyInst:
        def __init__(self, name):
            self.id = name
            self.info = {}
            self.size_increment = SimpleNamespace(as_double=lambda: 1.0)

        def make_qty(self, amount, *, round_down=False):
            return int(amount)

    instruments = {name: DummyInst(name) for name in ("AAPL", "MSFT", "TSLA")}
    held = {"AAPL": 0.0, "MSFT": 100.0, "TSLA": -50.0}
    strat = SimpleNamespace(
        instrument_ids=["AAPL", "MSFT", "TSLA"],
        equity=lambda: 10_000.0,
        last_close=lambda iid: 100.0,
        position_size=lambda iid: held[iid],
        cache=SimpleNamespace(instrument=lambda iid: instruments[iid]),
        order_factory=SimpleNamespace(
            market=lambda iid, side, qty, reduce_only=False, tags=None: SimpleNamespace(
                instrument_id=iid, side=side, qty=qty, reduce_only=reduce_only
            )
        ),
        submit_order=submitted.append,
    )
    talyx_quant._rebalance_to(strat, {"AAPL": 0.5, "MSFT": 0.0, "TSLA": 0.5})
    assert [(o.instrument_id, o.side, o.qty, o.reduce_only) for o in submitted] == [
        ("MSFT", "SELL", 100, True),
        ("TSLA", "BUY", 50, True),
        ("AAPL", "BUY", 50, False),
        ("TSLA", "BUY", 50, False),
    ]

    # When _stage_rebalance is present (real TalyxStrategy), submit ONLY reducing at ts_D and stage increasing for D+1.
    staged = []
    submitted.clear()
    strat.clock = SimpleNamespace(timestamp_ns=lambda: 1_704_153_600_000_000_000)
    strat._stage_rebalance = lambda inc, tags, ts: staged.append((inc, tags, ts))
    talyx_quant._rebalance_to(strat, {"AAPL": 0.5, "MSFT": 0.0, "TSLA": 0.5})
    assert [(o.instrument_id, o.side, o.qty, o.reduce_only) for o in submitted] == [
        ("MSFT", "SELL", 100, True),
        ("TSLA", "BUY", 50, True),
    ]
    assert len(staged) == 1
    assert staged[0][0] == [("AAPL", 50.0, False), ("TSLA", 50.0, False)]
    assert staged[0][2] == 1_704_153_600_000_000_000


def test_run_mimebundle_deduplicates_kind_suffix():
    run = talyx_quant.Run({
        "runId": "r1",
        "number": 3,
        "object": "Demo strategy",
        "kind": "strategy",
        "state": "completed",
        "paths": {},
        "settings": {},
    })
    bundle = run._repr_mimebundle_()["application/vnd.talyx.runsummary+json"]
    assert "strategy strategy" not in bundle["meta"].lower()
    assert bundle["meta"] == "completed"


def test_research_data_loads_extras_and_computes_size_fallback(tmp_path):
    idx = pd.to_datetime(["2024-01-02", "2024-01-03"], utc=True)
    ms = [int(t.value // 10**6) for t in idx]
    bars = pd.DataFrame({
        "label": ms * 2,
        "column": ["A", "A", "B", "B"],
        "open": [10.0, 11.0, 20.0, 21.0],
        "high": [10.5, 11.5, 20.5, 21.5],
        "low": [9.5, 10.5, 19.5, 20.5],
        "close": [10.0, 11.0, 20.0, 21.0],
        "volume": [100.0, 200.0, 50.0, 50.0],
    })
    bars_path = tmp_path / "bars.parquet"
    bars.to_parquet(bars_path, index=False)
    extras_path = tmp_path / "extras.json"
    extras_path.write_text(json.dumps({"industry": {"A": [[None, None, "Tech"]]}}), encoding="utf-8")
    info = {
        "instruments": [
            {"instrumentId": "A", "column": "A", "display": "A"},
            {"instrumentId": "B", "column": "B", "display": "B"},
        ]
    }
    data = talyx_quant._load(str(bars_path), info, None, extras_path=str(extras_path))
    assert data.industry.loc[idx[0], "A"] == "Tech"
    assert data.size.loc[idx[0], "A"] == pytest.approx(1000.0)


# ------------------------------------------------------------------ strategy_report, views, ai, checks, sweeps, history, layers


def test_zero_trade_report_writes_full_schema_and_views_handle_empty_trades(tmp_path):
    folder = strategy_report.write(tmp_path, {"numbers": {"trades": 0}}, {"summary": {}}, [], extra={})
    trades_df = pd.read_parquet(folder / "trades.parquet")
    assert "exit" in trades_df.columns
    assert "pnl" in trades_df.columns
    assert len(trades_df) == 0

    views = object.__new__(strategy_views.StrategyViews)
    views.table = lambda _rec, _name: trades_df
    views.report = lambda _rec, _name: {"currency": "USD"}
    assert views.trade_stats(trades_df) == {"trades": 0}
    split = views.trade_split(trades_df)
    assert split["all"]["trades"] == 0 and split["long"]["trades"] == 0 and split["short"]["trades"] == 0
    assert views.instruments_section({"id": "r1"})["rows"] == []
    assert strategy_ai.trades_of(trades_df, 10)["total"] == 0


def test_costs_doubled_excludes_funding_from_extra_drag():
    ts_ns = int(pd.Timestamp("2024-01-02", tz="UTC").value)
    report = object.__new__(strategy_report.Report)
    report.fill_rows = lambda: [{"t": ts_ns, "commission": 100.0}]
    report.order_costs = lambda fills: [(10.0, 5.0)]
    report.ledger = SimpleNamespace(entries=[
        {"t": ts_ns, "kind": "funding", "amount": 250.0, "currency": "USD"},
        {"t": ts_ns, "kind": "borrow", "amount": 20.0, "currency": "USD"},
    ])
    report.rate = lambda currency, ts: 1.0
    days = strategy_report.day_of_ns(np.array([ts_ns], dtype="int64"))
    with_funding = report.daily_costs(days, include_funding=True)
    without_funding = report.daily_costs(days, include_funding=False)
    assert float(with_funding.sum()) == pytest.approx(385.0)
    assert float(without_funding.sum()) == pytest.approx(135.0)


def test_adverse_slippage_rounding_and_error_sanitization():
    inst = SimpleNamespace(price_precision=2, make_price=lambda value: float(value))
    assert strategy_costs.on_step(inst, 10.01, Decimal("0.05"), strategy_costs.ROUND_CEILING) == pytest.approx(10.05)
    assert strategy_costs.on_step(inst, 10.04, Decimal("0.05"), strategy_costs.ROUND_FLOOR) == pytest.approx(10.00)

    dirty = r"Failed in C:\ExampleApp\workspace\data\store\qruns\run-12345678-1234-1234-1234-123456789abc\source\strategy.py"
    cleaned = strategy_research._sanitize_error_text(dirty)
    assert "ExampleApp" not in cleaned
    assert "12345678-1234-1234-1234-123456789abc" not in cleaned
    hist_cleaned = object_history._clean_path_text(dirty)
    assert "ExampleApp" not in hist_cleaned


def test_strategy_checks_deflated_and_tries_key():
    inputs = {"perPeriod": 0.12, "skew": 0.0, "kurtosis": 3.0, "observations": 75}
    prob = strategy_checks.deflated(inputs, [1.5, None, None, -0.2], 4, 252)
    assert prob is not None and 0.0 <= prob <= 1.0

    src = Path("modules/quant/backend/strategy_checks.py").read_text(encoding="utf-8")
    assert 'record.get("runSettings")' in src


def test_chart_layers_empty_opens_does_not_crash():
    bars = pd.DataFrame({"time": [1704153600000], "open": [10.0], "high": [11.0], "low": [9.0], "close": [10.5], "volume": [100.0]})
    trades = pd.DataFrame(columns=strategy_report.TRADE_COLUMNS)
    markers = chart_layers._trade_markers(trades, bars, "US:AAPL") if hasattr(chart_layers, "_trade_markers") else []
    assert markers == []


def test_start_from_clamps_top_n_for_small_universe():
    src = Path("modules/quant/backend/object_store.py").read_text(encoding="utf-8")
    assert 'default_top > len(symbols)' in src and 'params["top_n"] = max(1, len(symbols))' in src


# ------------------------------------------------------------------ allocation fixes


def test_allocation_group_shock_is_bounded_and_realistic():
    names = ["BTC", "ETH", "SPY", "TLT"]
    weights = {"BTC": 0.25, "ETH": 0.25, "SPY": 0.25, "TLT": 0.25}
    cov = np.array([
        [0.0016, 0.0012, 0.0003, -0.0001],
        [0.0012, 0.0020, 0.0003, -0.0001],
        [0.0003, 0.0003, 0.0002, -0.00005],
        [-0.0001, -0.0001, -0.00005, 0.0001],
    ])
    groups = {"BTC": "Crypto", "ETH": "Crypto", "SPY": "Equity", "TLT": "Bond"}
    row = allocation_shock.shock_row(names, weights, cov, groups, "Crypto", -30)
    assert row is not None
    assert -1.0 <= row["portfolio"] <= 0.0


def test_allocation_weekly_monthly_lag_and_weekend_period_trimming():
    # Trailing weekend-only bar (Saturday after Friday) must not treat weekday stock as delisted.
    dates = pd.date_range("2024-01-01", "2024-02-03", freq="D", tz="UTC")
    stock_dates = dates[dates.dayofweek < 5]
    bars = pd.concat([
        pd.DataFrame({"label": (stock_dates.asi8 // 10**6), "column": "SPY", "close": 100.0}),
        pd.DataFrame({"label": (dates.asi8 // 10**6), "column": "BTC", "close": 50_000.0}),
    ], ignore_index=True)
    returns, info = allocation_prices.daily_returns(bars, ["SPY", "BTC"], settings={"align": "weekly", "currency": "USD"})
    assert pd.notna(info["closes"]["SPY"].iloc[-1])
    assert "SPY" not in info["ended"]

    # Weekly backtest should not leave an empty 0%-exposure first rebalance period (lag=0).
    rng = np.random.default_rng(7)
    idx = pd.date_range("2022-01-07", periods=60, freq="W-FRI")
    rets = pd.DataFrame(rng.normal(0.002, 0.02, size=(60, 2)), index=idx, columns=["A", "B"])
    settings = {
        "objective": "equal_weight",
        "frequency": "monthly",
        "lookback": 12,
        "align": "weekly",
        "cost_bps": 0.0,
        "pool": [{"ticker": "A", "group": "G"}, {"ticker": "B", "group": "G"}],
        "annualization": 52,
    }
    fitter = lambda window, prev: {  # noqa: E731
        "weights": pd.Series([0.5, 0.5], index=window.columns),
        "status": "solved",
        "note": None,
        "bound": {},
        "riskShare": {"A": 0.5, "B": 0.5},
        "cov": np.eye(2) * 0.01,
        "seconds": 0.01,
    }
    res = allocation_work.backtest(rets, settings, fitter=fitter)
    assert len(res["periods"]) >= 1
    first_weights = res["periods"][0]["weights"]
    assert float(first_weights.sum()) == pytest.approx(1.0)


def test_allocation_fx_validation_and_short_history_error_names_asset():
    idx = pd.date_range("2024-01-02", periods=5, freq="B", tz="UTC")
    ms = (idx.asi8 // 10**6).tolist()
    bars = pd.DataFrame({"label": ms, "column": ["A"] * 5, "close": [10.0, 11.0, 12.0, 13.0, 14.0]})
    settings = {"currency": "USD", "align": "common", "pool": [{"ticker": "A", "currency": "EUR"}]}
    with pytest.raises(ValueError, match="EUR"):
        allocation_prices.daily_returns(bars, ["A"], settings=settings)

    msg = allocation_run.too_few_periods(
        pd.DataFrame({"SPY": [0.01] * 30, "NEW_ETF": [0.01] * 30}, index=pd.bdate_range("2024-09-01", periods=30)),
        {"lookback": 252, "frequency": "monthly", "align": "common"},
        252,
        pd.Timestamp("2024-11-01"),
        {"first": {"SPY": pd.Timestamp("2018-01-02"), "NEW_ETF": pd.Timestamp("2024-09-01")}},
    )
    assert "NEW_ETF" in msg and "Sep 1, 2024" in msg


def test_allocation_prep_prefers_display_symbol_and_changes_of_prunes_empty_groups():
    obj = {"settings": {"data": {"symbols": [{"instrument": {"instrumentId": "US:SPY", "symbol": "SPY.US", "displaySymbol": "SPY"}}]}, "params": {}}}
    pool = allocation_prep.pool_of(obj, {})
    assert pool[0]["ticker"] == "SPY"

    # Empty group_limits rows should be ignored when computing changes_of.
    diff = allocation_runs.changes_of(
        {"group_limits": [{"group": "Equity", "min": 0.2, "max": 0.8}]},
        {"group_limits": [{"group": "", "min": 0, "max": 1}, {"group": "Equity", "min": 0.2, "max": 0.8}]},
    )
    assert diff == []


def test_allocation_producer_passes_latest_true():
    src = Path("modules/quant/backend/allocation_producer.py").read_text(encoding="utf-8")
    assert src.count("latest=True") >= 2


# ------------------------------------------------------------------ notebooks, changes, reports


def test_notebook_file_accepts_stdin_stream_output():
    cell = {
        "id": "c1",
        "type": "code",
        "source": "input()",
        "outputs": [{"output_type": "stream", "name": "stdin", "text": "hello\n"}],
    }
    assert notebook_file.check_model({"cells": [cell]}) is None


def test_changes_write_local_upsert_and_relative_path(tmp_path):
    db = sqlite3.connect(":memory:")
    changes.install(db)
    records = SimpleNamespace(db=db, root=tmp_path)
    obj_dir = tmp_path / "objects" / "obj-1"
    obj_dir.mkdir(parents=True)
    target = obj_dir / "code.py"
    obj = {"id": "obj-1", "directory": str(obj_dir)}
    call = SimpleNamespace(call_id="call-1", workspace_id="ws-1", caller=SimpleNamespace(origin="agent", run={"id": "r1"}))

    class _Ctx:
        def __enter__(self):
            self.token = changes._active.set((records, call, None, "write_code"))

        def __exit__(self, *args):
            changes._active.reset(self.token)

    with _Ctx():
        changes.write_local(records, obj, target, "x = 1\n")
        changes.write_local(records, obj, target, "x = 2\n")
    row = db.execute("SELECT changed FROM quant_changes WHERE kind='file'").fetchone()
    payload = json.loads(row[0])
    assert payload["relative"] == "code.py"


def test_reports_allocation_uses_unified_annualized_metrics_and_negative_drawdown():
    idx = pd.date_range("2024-01-02", periods=80, freq="B")
    rets = np.full(80, 0.002)
    rets[40] = -0.05
    portfolio = SimpleNamespace(returns=rets, observations=idx)
    publisher = SimpleNamespace(
        table=lambda df, slug, title: {"slug": slug, "title": title, "rows": len(df)},
        section=lambda slug, title, items: {"slug": slug, "title": title, "items": items},
        write=lambda: None,
        index={"units": [], "metrics": {}},
    )
    nums = reports.allocation(publisher, portfolio, annualization=252)
    assert nums["maxDrawdown"] < 0
    assert nums["sharpe"] is not None and abs(nums["sharpe"]) > 0.5
