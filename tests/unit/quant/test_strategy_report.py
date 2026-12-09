"""Quant strategy execution rules, presets, rebalance schedules, reports, views, and object storage tests."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import sqlite3
import sys
from dataclasses import asdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from talyx_sdk import ContractError

ROOT = Path(__file__).resolve().parents[3]
QUANT = ROOT / "modules" / "quant"
if str(QUANT) not in sys.path:
    sys.path.insert(0, str(QUANT))

from modules.quant import talyx_quant
from modules.quant.backend import (
    changes,
    chart_layers,
    notebook_file,
    object_data,
    object_history,
    strategy_ai,
    strategy_checks,
    strategy_inputs,
    strategy_settings,
    strategy_views,
)
from modules.quant.backend.object_params import read_parameters
from modules.quant.backend.object_store import ObjectStore
from modules.quant.native import (
    stock_execution,
    strategy_costs,
    strategy_report,
    strategy_research,
)
from modules.quant.native.strategy_costs import Ledger, Prices
from modules.quant.native.strategy_presets import PRESETS
from modules.quant.native.strategy_report import Report
from vocabulary.instruments import MarketInstrument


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


def test_stock_execution_allow_short_and_share_scale():
    us_item = _stock_item("US", sell_after=0, minimum=1, increment=1, share_ratio=40.0)
    cond_us_margin = stock_execution.conditions(us_item, raw=False, allow_short=True)
    assert cond_us_margin["rules"]["allowShort"] is True
    assert Decimal(cond_us_margin["rules"]["sessions"][0]["shareScale"]) == Decimal("0.025")

    cond_us_raw = stock_execution.conditions(us_item, raw=True, allow_short=False)
    assert cond_us_raw["rules"]["allowShort"] is False
    assert cond_us_raw["rules"]["sessions"][0]["shareScale"] == "1"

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


def test_sized_preserves_quantity_increment_when_precision_is_positive():
    assert object_data.sized(6, 10, 2) == (2, "10.00")
    assert object_data.sized(6, 0.001, 3) == (3, "0.001")
    assert object_data.sized(6, 100, 0) == (0, "100")


def test_terms_series_for_forces_daily_for_intraday_stocks():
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

    talyx_quant._lot_rules.pop("000001.XSHE", None)
    rev = SimpleNamespace(
        id="000001.XSHE",
        info={"execution_conditions": json.dumps({"rules": {"minimum": "100", "increment": "100", "oddLotSellAll": True}})},
        size_increment=SimpleNamespace(as_double=lambda: 1.0),
        make_qty=lambda amount, *, round_down=False: amount,
    )
    assert talyx_quant._order_quantity(rev, 15.0, 0.0, share_scale=Decimal("10")) == 10.0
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


def test_strategy_checks_deflated_probability_bounded():
    inputs = {"perPeriod": 0.12, "skew": 0.0, "kurtosis": 3.0, "observations": 75}
    prob = strategy_checks.deflated(inputs, [1.5, None, None, -0.2], 4, 252)
    assert prob is not None and 0.0 <= prob <= 1.0


def test_chart_layers_empty_opens_does_not_crash():
    bars = pd.DataFrame({"time": [1704153600000], "open": [10.0], "high": [11.0], "low": [9.0], "close": [10.5], "volume": [100.0]})
    trades = pd.DataFrame(columns=strategy_report.TRADE_COLUMNS)
    markers = chart_layers._trade_markers(trades, bars, "US:AAPL") if hasattr(chart_layers, "_trade_markers") else []
    assert markers == []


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


def test_strategy_results_failed_run_raises_not_found_instead_of_unavailable():
    class FakeRuns:
        def read(self, run_id):
            return {
                "id": run_id,
                "objectId": "obj-1",
                "state": "failed",
                "message": "Engine crashed",
                "error": {"message": "ModuleNotFoundError: something"},
            }

    views = object.__new__(strategy_views.StrategyViews)
    views.object_runs = FakeRuns()
    views.shown = lambda rec: rec
    views.report = lambda rec, name: None

    with pytest.raises(ContractError) as exc_info:
        views.results("run-failed")
    assert exc_info.value.code == "not_found"
    assert "ModuleNotFoundError" in exc_info.value.message


def test_risk_free_tbill_enforces_timeout_and_cancels_hanging_fetch(monkeypatch):
    """When Market's ^IRX fetch hangs, risk_free cancels it via timeout and returns unavailable."""
    irx = MarketInstrument(
        venueId="US", symbol="^IRX", displaySymbol="^IRX",
        assetClass="rate", marketType="spot", calendarId="XNYS",
        adjustmentEligible=False, contractOrientation="none",
    ).wire_dict()

    async def fake_resolve(_ctx, text):
        assert text == "^IRX"
        return irx

    cancelled = False

    async def hanging_daily_closes(_ctx, _inst, _series, _since, _until, _owner, *, clock="time", fill="missing"):
        nonlocal cancelled
        if fill == "none":
            return []
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled = True
            raise
        return []

    monkeypatch.setattr(strategy_inputs.M, "resolve", fake_resolve)
    monkeypatch.setattr(strategy_inputs, "daily_closes", hanging_daily_closes)

    async def scenario():
        return await asyncio.wait_for(
            strategy_inputs.risk_free(None, {"basis": "irx"}, 1_700_000_000_000, 1_710_000_000_000, "test", timeout=0.05),
            timeout=5.0,
        )

    result = asyncio.run(scenario())
    assert cancelled is True
    assert result["basis"] == "irx"
    assert result["rows"] == []
    assert "unavailable" in result


def test_preset_rebalance_params_and_calendar_schedule_deferral():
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

    ts_ns = int(dt.datetime(2024, 1, 31, 18, 0, tzinfo=dt.UTC).timestamp() * 1_000_000_000)
    sh_day = talyx_quant.trading_day(ts_ns, timezone="Asia/Shanghai")
    ny_day = talyx_quant.trading_day(ts_ns, timezone="America/New_York")
    assert talyx_quant.rebalance_period_key(sh_day, "month") == (2024, 2)
    assert talyx_quant.rebalance_period_key(ny_day, "month") == (2024, 1)
    assert talyx_quant.rebalance_period_key(sh_day, "quarter") == (2024, 1)
    assert talyx_quant.rebalance_period_key(sh_day, "year") == 2024


def test_rebalance_schedule_defers_on_skip_and_weight_rebalance_ignores_carry_forward(monkeypatch):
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
    assert len(r.rebalance_calls) == 1
    r.settle(d2, _sec(d2, {"A": 2.0, "B": 1.0}))
    assert len(r.rebalance_calls) == 1
    r._block_open = True
    r.settle(d3, _sec(d3, {"A": 2.0, "B": 1.0}))
    assert len(r.rebalance_calls) == 1
    r._block_open = False
    r.settle(d4, _sec(d4, {"A": 2.0, "B": 1.0}))
    assert len(r.rebalance_calls) == 2
    r.settle(d5, _sec(d5, {"A": 2.0, "B": 1.0}))
    assert len(r.rebalance_calls) == 2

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
    assert len(w.rebalance_calls) == 1
    _feed_weight(d4, {"A": 0.5, "B": 0.5})
    assert len(w.rebalance_calls) == 2


def test_report_equity_series_triangular_usd_fx_and_early_anchor(tmp_path):
    d0 = pd.Timestamp("2024-05-01T00:00:00Z")
    d1 = pd.Timestamp("2024-05-02T00:00:00Z")
    d2 = pd.Timestamp("2024-05-03T00:00:00Z")
    fx_path = tmp_path / "cfd-fx-rates.parquet"
    pq.write_table(pa.table({
        "symbol": pa.array(["EURUSD", "USDJPY"], type=pa.string()),
        "ts_ns": pa.array([int(d2.value), int(d2.value)], type=pa.int64()),
        "rate": pa.array([1.10, 150.0], type=pa.float64()),
    }), fx_path)

    frame = pd.DataFrame({
        "instrument": ["DE40.MT5", "DE40.MT5", "DE40.MT5"],
        "ts_event": [
            int((d0 + pd.Timedelta(hours=12)).value),
            int((d1 + pd.Timedelta(hours=12)).value),
            int((d2 + pd.Timedelta(hours=12)).value),
        ],
        "close": [18000.0, 18100.0, 18200.0],
    })
    equity_df = pd.DataFrame({
        "timestampNs": [int((d0 + pd.Timedelta(hours=12)).value), int((d1 + pd.Timedelta(hours=12)).value), int((d2 + pd.Timedelta(hours=12)).value)],
        "account": ["MT5-001", "MT5-001", "MT5-001"],
        "currency": ["EUR", "EUR", "EUR"],
        "equityNumeric": [1000.0, 1010.0, 1020.0],
        "valuation": ["complete", "complete", "complete"],
    })
    config = {
        "instruments": [{"id": "DE40.MT5", "type": "cfd", "currency": "EUR", "cfd": {"currencyProfit": "EUR", "currencyMargin": "EUR"}}],
        "venues": [{"name": "MT5", "balances": ["1000 EUR"]}],
    }
    invocation = {
        "accounts": {"reportCurrency": "JPY"},
        "fxRates": {"path": str(fx_path), "first": {"EURUSD": 1.10, "USDJPY": 150.0}, "latest": {"EURUSD": 1.10, "USDJPY": 150.0}},
    }
    report = Report(SimpleNamespace(), None, config, invocation, frame, {"Account equity": equity_df}, SimpleNamespace(entries=[]), SimpleNamespace(by={}), 252, {})
    daily = report.equity_series()
    assert report.rate("EUR", d0) == pytest.approx(165.0)
    assert report.capital == pytest.approx(165_000.0)
    assert float(daily.loc[d0]) == pytest.approx(165_000.0)
    assert float(daily.loc[d2]) == pytest.approx(1020.0 * 165.0)


def test_report_trade_rows_netting_reversal_same_timestamp_no_swap_double_count():
    t1 = 1_714_521_600_000_000_000
    t_swap = t1 + 86_400_000_000_000
    t_end = t_swap + 3_600_000_000_000

    positions_df = pd.DataFrame([
        {
            "instrument_id": "EURUSD.MT5",
            "position_id": "EURUSD.MT5-TALYX-001-snap1",
            "ts_opened": t1,
            "ts_closed": t_swap,
            "avg_px_open": 1.1000,
            "avg_px_close": 1.1010,
            "peak_qty": 10000.0,
            "quantity": 0.0,
            "entry": "BUY",
            "realized_pnl": "10.0 USD",
            "opening_order_id": "O-1",
            "closing_order_id": "O-2",
            "events": [],
        },
        {
            "instrument_id": "EURUSD.MT5",
            "position_id": "EURUSD.MT5-TALYX-001",
            "ts_opened": t_swap,
            "ts_closed": None,
            "avg_px_open": 1.1010,
            "avg_px_close": None,
            "peak_qty": 10000.0,
            "quantity": 10000.0,
            "entry": "SELL",
            "realized_pnl": "0.0 USD",
            "opening_order_id": "O-2",
            "closing_order_id": None,
            "events": [],
        },
    ])
    fake_engine = SimpleNamespace(
        generate_positions_report=lambda: positions_df,
        generate_fills_report=lambda: pd.DataFrame(),
        cache=SimpleNamespace(orders=lambda: []),
    )
    frame = pd.DataFrame({"instrument": ["EURUSD.MT5", "EURUSD.MT5"], "ts_event": [t1, t_end], "close": [1.1000, 1.1010]})
    config = {"instruments": [{"id": "EURUSD.MT5", "type": "cfd", "currency": "USD"}]}
    ledger = SimpleNamespace(
        entries=[{
            "kind": "swap",
            "instrument": "EURUSD.MT5",
            "t": t_swap,
            "amount": 3.5,
            "currency": "USD",
            "position_id": "EURUSD.MT5-TALYX-001",
            "ts_opened": t1,
        }],
        order_costs=lambda _fills: [],
        moments={},
    )
    prices = SimpleNamespace(by={}, close=lambda *_a: 1.1010)
    report = Report(fake_engine, None, config, {"accounts": {"reportCurrency": "USD"}}, frame, {}, ledger, prices, 252, {})
    report.currency = "USD"
    rows = report.trade_rows()
    assert len(rows) == 2
    assert rows[0]["funding"] == pytest.approx(3.5)
    assert rows[1]["funding"] == pytest.approx(0.0)


def test_strategy_report_single_broker_cross_currency_without_accounts_section(tmp_path):
    days = pd.date_range("2024-05-01", periods=3, tz="UTC")
    ts_ns = [int((d + pd.Timedelta(hours=12)).value) for d in days]
    fx_path = tmp_path / "cfd-fx-rates.parquet"
    pq.write_table(pa.table({
        "symbol": ["USDJPY", "USDJPY", "GBPUSD", "GBPUSD", "EURUSD", "EURUSD"],
        "ts_ns": [ts_ns[0] - 86_400_000_000_000, ts_ns[2], ts_ns[0] - 86_400_000_000_000, ts_ns[2], ts_ns[0] - 86_400_000_000_000, ts_ns[2]],
        "rate": [150.0, 150.0, 1.25, 1.25, 1.10, 1.10],
    }), fx_path)

    for acct_ccy, inst_id, base_ccy, quote_ccy, open_px, close_px, qty, pnl_native, expected_pnl_acct in [
        ("USD", "USDJPY.MT5_DEMO", "USD", "JPY", 150.0, 151.5, 10_000.0, "15000 JPY", 100.0),
        ("USD", "EURGBP.MT5_DEMO", "EUR", "GBP", 0.86, 0.87, 10_000.0, "100 GBP", 125.0),
        ("EUR", "XAUUSD.MT5_DEMO", "XAU", "USD", 2400.0, 2411.0, 10.0, "110 USD", 100.0),
    ]:
        frame = pd.DataFrame({
            "instrument": [inst_id] * 3,
            "barType": [f"{inst_id}-1-DAY-LAST-EXTERNAL"] * 3,
            "ts_event": ts_ns,
            "ts_init": ts_ns,
            "open": [open_px, open_px, close_px],
            "high": [close_px, close_px, close_px],
            "low": [open_px, open_px, open_px],
            "close": [open_px, close_px, close_px],
            "volume": [100.0, 100.0, 100.0],
        })
        eq_df = pd.DataFrame([
            {"timestampNs": str(t), "account": "MT5_DEMO-001", "currency": acct_ccy, "equityNumeric": 10_000.0 + (expected_pnl_acct if idx == 2 else 0.0), "valuation": "complete"}
            for idx, t in enumerate(ts_ns)
        ])
        pos_df = pd.DataFrame([{
            "position_id": "P-1", "instrument_id": inst_id, "entry": "BUY",
            "ts_opened": ts_ns[0], "ts_closed": ts_ns[2],
            "avg_px_open": open_px, "avg_px_close": close_px,
            "peak_qty": qty, "quantity": qty, "realized_pnl": pnl_native,
            "opening_order_id": "O-1", "closing_order_id": "O-2", "events": [],
        }])
        fills_df = pd.DataFrame([
            {"instrument_id": inst_id, "client_order_id": "O-1", "order_side": "BUY", "last_px": open_px, "last_qty": qty, "ts_event": ts_ns[0], "commission": f"0 {acct_ccy}"},
            {"instrument_id": inst_id, "client_order_id": "O-2", "order_side": "SELL", "last_px": close_px, "last_qty": qty, "ts_event": ts_ns[2], "commission": f"0 {acct_ccy}"},
        ])
        engine = SimpleNamespace(
            generate_positions_report=lambda _p=pos_df: _p,
            generate_fills_report=lambda _f=fills_df: _f,
            cache=SimpleNamespace(orders=lambda: []),
        )
        config = {
            "venues": [{"name": "MT5_DEMO", "balances": [f"10000 {acct_ccy}"], "baseCurrency": acct_ccy}],
            "instruments": [{"id": inst_id, "type": "cfd", "currency": quote_ccy, "baseCurrency": base_ccy}],
        }
        invocation = {"fxRates": {"path": str(fx_path)}}
        rep = Report(engine, None, config, invocation, frame, {"Account equity": eq_df}, Ledger(), Prices(frame, 252), 252, {inst_id: inst_id})
        eq = rep.equity_series()
        assert float(eq.iloc[-1]) == pytest.approx(10_000.0 + expected_pnl_acct)
        trades = rep.trade_rows()
        assert len(trades) == 1
        assert trades[0]["pnl"] == pytest.approx(expected_pnl_acct, rel=1e-6)


def test_cold_start_default_data_graceful_gspc_fallback():
    class _UnavailableCtx:
        async def call(self, action, params):
            raise ContractError("not_found", "Unknown symbol ^GSPC")

    store = object.__new__(ObjectStore)
    store.ctx = _UnavailableCtx()
    data = asyncio.run(store.default_data(default_universe=True))
    assert "index" not in data and data["timeframe"] == "1d"
    sdata = asyncio.run(store.strategy_data({"symbols": [{"symbol": "okx:BTC/USDT:USDT"}], "timeframe": "1h", "years": 1}))
    assert sdata["symbols"] == [] and sdata["timeframe"] == "1h"


def test_cfd_shorting_margin_fallback_and_account_section():
    from modules.quant.backend.strategy_settings import native_instrument
    from modules.quant.native.cfd_execution import (
        CALC_CFD,
        CALC_CFDINDEX,
        CALC_CFDLEVERAGE,
        CALC_FOREX,
        CALC_FUTURES,
        effective_nautilus_margin_init,
        fallback_nautilus_margin_init,
    )

    store = object.__new__(ObjectStore)
    cfd_fx = {"instrument": {"displaySymbol": "EURUSD", "marketType": "cfd", "assetClass": "fx"}}
    cfd_gold = {"instrument": {"displaySymbol": "XAUUSD", "marketType": "cfd", "assetClass": "precious_metal"}}
    record = {"preset": "crossover", "settings": {"run": {}}}
    store.check_short(record, {"shorts": True}, {"symbols": [cfd_fx, cfd_gold]})

    eur_stock_cfd = {
        "calcMode": CALC_CFD, "contractSize": 1.0, "marginRate": 0.20,
        "currencyBase": "EUR", "currencyProfit": "EUR", "currencyMargin": "EUR",
    }
    assert effective_nautilus_margin_init(eur_stock_cfd, 150.0, leverage=100.0, account_currency="USD") == Decimal("0.20000000")
    assert fallback_nautilus_margin_init(eur_stock_cfd, leverage=100.0) == "0.20000000"

    idx_cfd = {
        "calcMode": CALC_CFDINDEX, "contractSize": 1.0, "marginRate": 0.05,
        "currencyBase": "EUR", "currencyProfit": "EUR", "currencyMargin": "EUR",
    }
    assert effective_nautilus_margin_init(idx_cfd, 18000.0, leverage=100.0, account_currency="USD") == Decimal("0.05000000")
    assert fallback_nautilus_margin_init(idx_cfd, leverage=100.0) == "0.05000000"

    fut_cfd = {
        "calcMode": CALC_FUTURES, "contractSize": 100.0, "marginInitial": 2500.0, "marginRate": 1.0,
        "currencyBase": "EUR", "currencyProfit": "EUR", "currencyMargin": "EUR",
    }
    assert effective_nautilus_margin_init(fut_cfd, 50.0, leverage=100.0, account_currency="USD") == Decimal("0.50000000")
    assert fallback_nautilus_margin_init(fut_cfd, leverage=100.0) == "1.00000000"

    fx_lev = {"calcMode": CALC_FOREX, "marginRate": 1.0}
    cfd_lev = {"calcMode": CALC_CFDLEVERAGE, "marginRate": 0.5}
    assert fallback_nautilus_margin_init(fx_lev, leverage=100.0) == "0.01000000"
    assert fallback_nautilus_margin_init(cfd_lev, leverage=100.0) == "0.00500000"

    ni = native_instrument(
        {"type": "cfd", "cfd": eur_stock_cfd, "referencePrice": 0.0},
        {"currency": "USD", "exchange": {"leverage": 100}, "costs": {"commissionPerLot": 0.0}},
        "cfd",
    )
    assert ni["marginInit"] == "0.20000000" and ni["marginMaint"] == "0.20000000"

    day = pd.Timestamp("2026-01-02T00:00:00Z")
    acct_df = pd.DataFrame(
        {"currency": ["USD"], "total": ["10000 USD"], "locked": ["1000 USD"]},
        index=pd.DatetimeIndex([day + pd.Timedelta(hours=12)]),
    )
    fake_engine = SimpleNamespace(
        list_venues=lambda: ["MT5"],
        generate_account_report=lambda venue: acct_df,
        cache=SimpleNamespace(account_for_venue=lambda venue: SimpleNamespace(account_type="MARGIN")),
    )
    report = object.__new__(Report)
    report.engine = fake_engine
    report.currency = "USD"
    report.rates = {}
    report.days = pd.DatetimeIndex([day])
    report.closing_rates = lambda unit, days: pd.Series(1.0, index=days)
    report.run_settings = {"exchange": {"leverage": 100, "maintenancePct": 50.0, "liquidation": True}}
    report.config = {"instruments": [{"type": "cfd"}]}
    report.crypto = True
    report.missing = {}
    report.trades_cache = []
    report.order_rows = lambda: []

    sec = report.account_section(
        pd.Series([10000.0], index=report.days),
        {"gross": pd.Series([10.0], index=report.days)},
    )
    pt = sec["points"][0]
    assert pt["marginUsed"] == pytest.approx(1000.0)
    assert pt["marginMaint"] == pytest.approx(500.0)
    assert sec["marginEvents"] == []


def test_open_trade_uses_native_snapshot_mark_and_end_timestamp():
    day_close_ns = int(pd.Timestamp("2026-11-30T22:00:00Z").value)
    m1_end_ns = int(pd.Timestamp("2026-11-30T23:59:59Z").value)
    open_ns = int(pd.Timestamp("2026-11-12T22:00:00Z").value)
    late_swap_ns = int(pd.Timestamp("2026-11-30T23:00:00Z").value)
    inst = "XAUUSD.MT5_METAQUOTES_DEMO"

    positions_df = pd.DataFrame([
        {
            "position_id": "P-OPEN-1",
            "instrument_id": inst,
            "ts_opened": open_ns,
            "ts_closed": pd.NaT,
            "avg_px_open": 3874.70,
            "avg_px_close": None,
            "peak_qty": 2.0,
            "quantity": 2.0,
            "entry": "SELL",
            "realized_pnl": "0.00 USD",
            "opening_order_id": "O-1",
            "closing_order_id": None,
            "events": [],
        }
    ])
    snap_df = pd.DataFrame([
        {
            "positionId": "P-OPEN-1",
            "instrument": inst,
            "state": "completed",
            "markPriceNumeric": 3620.04,
            "unrealizedPnLNumeric": 509.32,
            "currency": "USD",
            "snapshotAtNs": str(m1_end_ns),
            "quoteAvailableAtNs": str(m1_end_ns),
        }
    ])

    def _make_report(*, with_snap: bool, cut_ns=None):
        rep = object.__new__(Report)
        rep.engine = SimpleNamespace(
            generate_positions_report=lambda: positions_df,
            generate_fills_report=lambda: pd.DataFrame(),
            cache=SimpleNamespace(orders=lambda: []),
        )
        rep.frame = pd.DataFrame({"ts_event": [day_close_ns]})
        rep.prices = SimpleNamespace(close=lambda name, ns: 3625.55, by={})
        rep.ledger = SimpleNamespace(
            entries=[
                {"kind": "swap", "instrument": inst, "t": late_swap_ns, "amount": 1.472, "currency": "USD", "position_id": "P-OPEN-1", "ts_opened": open_ns}
            ],
            order_costs=lambda fills: [],
            moments={},
        )
        rep.instruments = {inst: {"id": inst, "currency": "USD", "settlementCurrency": "USD"}}
        rep.display = {inst: "XAUUSD"}
        rep.currency = "USD"
        rep.rates = {}
        rep.cut_ns = cut_ns
        rep.reports = {"Native position unrealized PnL": snap_df} if with_snap else {}
        return rep

    rows = _make_report(with_snap=True).trade_rows()
    assert len(rows) == 1
    assert rows[0]["markPrice"] == pytest.approx(3620.04)
    assert rows[0]["funding"] == pytest.approx(1.472)
    assert rows[0]["pnl"] == pytest.approx(509.32 - 1.472, abs=1e-4)

    fallback_rows = _make_report(with_snap=True, cut_ns=day_close_ns).trade_rows()
    assert fallback_rows[0]["markPrice"] == pytest.approx(3625.55)
    assert fallback_rows[0]["pnl"] == pytest.approx((3874.70 - 3625.55) * 2.0, abs=1e-4)


def test_plotly_label_native_bdata_common_helpers_and_freeze_cache(tmp_path):
    import base64

    from modules.quant.backend.object_data_freeze import restore_cached_freeze, store_cached_freeze
    from modules.quant.native.strategy_report_common import (
        AT_END,
        LIQUIDATION_STOP,
        TRADE_COLUMNS,
        clock_ns,
        day_of_ns,
        figures_in,
        label_native,
        money,
        native_bdata,
        order_counts,
        order_status,
        scored_stats,
        write,
    )

    arr_1d = np.array([1.25, np.nan, 3.5], dtype="<f8")
    arr_2d = np.array([[1.0, np.inf], [-2.0, 4.0]], dtype="<f8")
    raw_fig = {
        "data": [
            {"type": "scatter", "x": ["2024-01-01", "2024-01-02", "2024-01-03"],
             "y": {"bdata": base64.b64encode(arr_1d.tobytes()).decode("ascii"), "dtype": "f8"},
             "line": {"color": "#ff0000", "width": 2}, "marker": {"color": "#00ff00"}, "fillcolor": "rgba(0,0,0,0.1)"},
            {"type": "heatmap", "z": {"bdata": base64.b64encode(arr_2d.tobytes()).decode("ascii"), "dtype": "f8", "shape": "2,2"},
             "colorscale": "RdBu", "showscale": True},
            {"type": "scatter", "y": [10.0, float("nan")]},
        ],
        "layout": {"title": "Drop", "template": "plotly_dark", "paper_bgcolor": "#000", "font": {"color": "#fff"}, "yaxis": {"tickformat": ".0%"}},
    }
    labeled = native_bdata(label_native(raw_fig, "strategy.test", [("main", "equity"), ("benchmark", "bench")]))
    assert labeled["layout"]["meta"] == {"key": "strategy.test"} and labeled["layout"]["showlegend"] is False
    assert "title" not in labeled["layout"] and "template" not in labeled["layout"] and labeled["layout"]["yaxis"] == {"tickformat": ".0%"}
    t0, t1, t2 = labeled["data"]
    assert t0["line"] == {"width": 2} and "marker" not in t0 and t0["y"] == [1.25, None, 3.5]
    assert "colorscale" not in t1 and t1["z"] == [[1.0, None], [-2.0, 4.0]]
    assert t2["meta"] == {"role": "benchmark", "key": "bench"} and t2["y"] == [10.0, None]
    assert len(list(figures_in({"section": {"figures": {"a": labeled}, "nested": [labeled]}}))) == 2

    midnight = int(pd.Timestamp("2025-11-07T00:00:00Z").value)
    assert day_of_ns([midnight])[0] == pd.Timestamp("2025-11-06T00:00:00Z")
    assert money(["10.5 USD", SimpleNamespace(as_double=lambda: 2.5), None]) == pytest.approx(13.0)
    assert money("[1.25 EUR, -0.25 EUR]") == pytest.approx(1.0)
    assert clock_ns("1700000000000000000") == 1_700_000_000_000_000_000 and clock_ns(pd.NaT) is None
    assert order_status("ACCEPTED", False) == AT_END and order_status("REJECTED", True) == AT_END and order_status("REJECTED", False) == "Rejected"
    assert order_counts([{"status": "Filled", "tags": []}, {"status": "Rejected", "tags": ["entry:sig"]},
                         {"status": "Rejected", "tags": ["LIQUIDATION_STOP"]}, {"status": AT_END, "tags": []}]) == {
        "Filled": 1, "Rejected": 1, AT_END: 1, LIQUIDATION_STOP: 1
    }
    assert scored_stats({"stats": {"sharpe": 1.0}, "heldOut": {"heldOut": {"sharpe": 2.0, "beta": 0.5, "from": 1, "to": 2}}}) == {"sharpe": 2.0}
    folder = write(tmp_path / "rep", {"stats": {"trades": 0}}, {"sections": {}}, [], extra={"orders": []})
    assert list(pd.read_parquet(folder / "trades.parquet").columns) == list(TRADE_COLUMNS)

    # Freeze cache round-trip and missing-file invalidation
    run_dir, kept, run2 = tmp_path / "run1", tmp_path / "kept", tmp_path / "run2"
    run_dir.mkdir()
    for name, body in (("bars.parquet", b"b"), ("prices.parquet", b"p"), ("m1-bars.parquet", b"m"), ("cfd-fx-rates.parquet", b"f")):
        (run_dir / name).write_bytes(body)
    q_src = run_dir / "quotes" / "EURUSD.MT5" / "2024-05.parquet"
    q_src.parent.mkdir(parents=True)
    q_src.write_bytes(b"quote-ticks")
    prepared = {"stockSessions": None, "quoteFiles": {"EURUSD.MT5": [str(q_src)]},
                "m1BarsPath": str(run_dir / "m1-bars.parquet"), "fxRates": {"path": str(run_dir / "cfd-fx-rates.parquet"), "first": {"EURUSD": 1.1}}}
    store_cached_freeze(prepared, run_dir, kept, "prepared-v7.pickle")
    restored = restore_cached_freeze(prepared, kept, run2)
    assert restored is not None and restored["reused"] is True and Path(restored["quoteFiles"]["EURUSD.MT5"][0]).read_bytes() == b"quote-ticks"
    (kept / "quotes" / "EURUSD.MT5" / "2024-05.parquet").unlink()
    assert restore_cached_freeze(prepared, kept, tmp_path / "run3") is None


def test_strategy_helpers_step_orders_staged_rebalance_liquidation_and_lifecycle(monkeypatch):
    import datetime as dt
    import sys
    import types
    from decimal import Decimal

    nt_pkg = types.ModuleType("nautilus_trader"); nt_pkg.__path__ = []
    nt_model = types.ModuleType("nautilus_trader.model")
    nt_model.StrategyId = lambda s: s
    nt_model.OrderSide = SimpleNamespace(BUY="BUY", SELL="SELL")
    nt_model.OrderType = SimpleNamespace(MARKET="MARKET", LIMIT="LIMIT", STOP_MARKET="STOP_MARKET")
    nt_model.TriggerType = SimpleNamespace(LAST_PRICE="LAST_PRICE", MARK_PRICE="MARK_PRICE", INDEX_PRICE="INDEX_PRICE")
    nt_trading = types.ModuleType("nautilus_trader.trading"); nt_trading.__path__ = []

    class _BaseStrategy:
        def __init__(self, _cfg=None):
            self.strategy_id = "TALYX-001"

        def submit_order(self, order, *args, **kwargs):
            self._submitted.append((order, kwargs))
            return order

        def modify_order(self, *args, **kwargs):
            self._modified.append(args)

        @property
        def order_factory(self):
            return self._native_order_factory

    nt_trading.Strategy, nt_trading.StrategyConfig = _BaseStrategy, lambda **kw: SimpleNamespace(**kw)
    monkeypatch.setitem(sys.modules, "nautilus_trader", nt_pkg)
    monkeypatch.setitem(sys.modules, "nautilus_trader.model", nt_model)
    monkeypatch.setitem(sys.modules, "nautilus_trader.trading", nt_trading)

    from modules.quant.strategy_base import build_strategy_class
    from modules.quant.strategy_helpers.rebalance import _StepOrders

    _money = lambda v: SimpleNamespace(as_double=lambda: float(v), as_decimal=lambda: Decimal(str(v)))

    # 1. _StepOrders rounds every order type and flips bracket exit sides
    step_calls = []
    factory = _StepOrders(
        SimpleNamespace(on_step=lambda iid, px, buy, kind: step_calls.append((iid, px, buy, kind)) or round(px, 2)),
        SimpleNamespace(
            market=lambda *a, **kw: ("market", a), limit=lambda _i, _s, _q, p: p,
            stop_market=lambda _i, _s, _q, t: t, stop_limit=lambda _i, _s, _q, p, t: (p, t),
            market_if_touched=lambda _i, _s, _q, t: t, limit_if_touched=lambda _i, _s, _q, p, t: (p, t),
            bracket=lambda _i, _s, _q, **kw: kw,
        ),
    )
    assert factory.limit("A", "BUY", 1, 10.129) == 10.13 and factory.stop_market("A", "SELL", 1, 9.876) == 9.88
    assert factory.stop_limit("A", "BUY", 1, 10.123, 10.234) == (10.12, 10.23)
    res = factory.bracket("A", "BUY", 1, entry_order_type="MARKET_IF_TOUCHED", entry_price=10.119, entry_trigger_price=10.229, tp_price=12.349, tp_trigger_price=12.339, sl_trigger_price=8.999)
    assert res["entry_price"] == 10.12 and res["sl_trigger_price"] == 9.0
    assert {("A", 10.229, True, "touch"), ("A", 12.349, False, "limit"), ("A", 12.339, False, "touch"), ("A", 8.999, False, "stop")} <= set(step_calls)

    def _qmod(run_settings):
        def _qty(inst, change, held=0.0, *, share_scale=Decimal(1)):
            step = float(inst.size_increment.as_double()) if getattr(inst, "size_increment", None) is not None else 0.01
            return None if abs(change) < step else SimpleNamespace(as_double=lambda v=round(abs(change), 6): v)
        return SimpleNamespace(
            _run_settings=dict(run_settings), _strategy=None, _rebalances=[], _rebalance_continuations={},
            _rebalance_origins={}, _entry_bar_stops={}, _delisted_exits={}, _built={}, _trade_from=None,
            _skipped=[], _accounts={"reportCurrency": "USD", "conversions": []}, _rates={}, _index=None,
            _instrument_calendars={}, _now_ms=lambda: 1_700_000_000_000, _period_name=lambda text: text,
            _order_quantity=_qty, fit_size=lambda free, px, m, f: free / (px * 1.01 * (m + f)) if free > 0 and px > 0 else 0.0,
            log=lambda *a, **kw: None, trading_day=lambda ts, timezone="UTC", day_start="00:00": dt.datetime.fromtimestamp(ts / 1e9, tz=dt.UTC).date(),
        )

    # 2. Staged rebalance splits flips, defers next-day bars, cash-scales buys, and replays on resume
    qmod = _qmod({"costs": {"feePct": 0.1}})

    class Demo(build_strategy_class(qmod)):
        def __init__(self):
            super().__init__()
            self.seen_bars, self.seen_data = [], []

        def on_bar(self, bar):
            self.seen_bars.append(bar)

        def on_data(self, data):
            self.seen_data.append(data)

    strat = Demo()
    strat.instrument_ids = ["AAA.SIM", "BBB.SIM"]
    now_ns, alerts = [1_000_000_000], {}
    strat.clock = SimpleNamespace(timestamp_ns=lambda: now_ns[0], timer_names=lambda: list(alerts), set_time_alert_ns=lambda n, ts, callback, allow_past=False: alerts.__setitem__(n, callback))
    inst = SimpleNamespace(id=SimpleNamespace(venue="SIM"), size_increment=_money(1.0), quote_currency="USD", settlement_currency="USD")
    acct = SimpleNamespace(account_type="CASH", base_currency="USD", balance_free=lambda _c: _money(400.0), balance_total=lambda _c: _money(1000.0))
    strat.cache = SimpleNamespace(instrument=lambda _i: inst, account_for_venue=lambda _v: acct,
                                  positions_open=lambda instrument_id=None: [SimpleNamespace(id="P-A", signed_qty="10.0", ts_opened=0)] if instrument_id == "AAA.SIM" else [],
                                  quote=lambda _i: None, orders_inflight=lambda **_kw: [], orders_open=lambda **_kw: [], order=lambda _c: None)
    strat.last_close, strat.equity, strat._submitted = (lambda _i: 100.0), (lambda: 1000.0), []
    oid = [0]
    strat._native_order_factory = SimpleNamespace(market=lambda i, s, q, reduce_only=False, tags=None: (oid.__setitem__(0, oid[0] + 1) or SimpleNamespace(client_order_id=f"O-{oid[0]}", instrument_id=i, side=s, qty=q.as_double(), reduce_only=reduce_only, tags=tags)))
    orders = strat.rebalance_to({"AAA.SIM": -0.2, "BBB.SIM": 0.8})
    assert len(orders) == 1 and orders[0].reduce_only is True and len(strat._staged_rebalance["increasing"]) == 2
    now_ns[0] = 2_000_000_000
    bar_next = SimpleNamespace(bar_type=SimpleNamespace(instrument_id="AAA.SIM"), ts_event=now_ns[0], high=101.0, low=99.0)
    strat.on_bar(bar_next); strat.on_data("D-1")
    assert strat.seen_bars == [] and len(alerts) == 3
    alerts[f"talyx-rebalance-open-{now_ns[0]}"]()
    bbb = next(o for o, _ in strat._submitted if o.instrument_id == "BBB.SIM")
    assert 3.9 <= bbb.qty <= 4.0 and bbb.client_order_id in qmod._rebalance_continuations
    alerts[f"talyx-rebalance-resume-{now_ns[0] + 2}"]()
    assert strat.seen_bars == [bar_next] and strat.seen_data == ["D-1"] and qmod._rebalance_continuations == {}

    # 3. Balance cache invalidation on _filled()/ledger change + halted/delisted close
    q2 = _qmod({"halted": "close", "costs": {"feePct": 0.0, "commissionPerLot": 10.0}})
    s2 = build_strategy_class(q2)()
    s2.instrument_ids = ["HALT.SIM", "DEL.SIM"]
    now2, reads, bval = [100], [0], [10_000.0]
    s2.clock = SimpleNamespace(timestamp_ns=lambda: now2[0])
    acct2 = SimpleNamespace(base_currency="USD", account_type="MARGIN", balance_total=lambda _c: (reads.__setitem__(0, reads[0] + 1) or _money(bval[0])), balance_free=lambda _c: _money(5000.0))
    class Cfd(SimpleNamespace):
        pass

    cfd = Cfd(id=SimpleNamespace(venue="SIM"), quote_currency="USD", raw_symbol="HALT", margin_init=Decimal("0.01"), info={"cfd": {"contractSize": 100.0, "currencyBase": "XAU", "currencyProfit": "USD", "currencyMargin": "USD"}}, make_qty=lambda v: v)
    s2._ledger = SimpleNamespace(entries=[])
    s2.cache = SimpleNamespace(instrument=lambda _i: cfd, account_for_venue=lambda _v: acct2,
                               positions_open=lambda instrument_id=None: [SimpleNamespace(id="PH", instrument_id="HALT.SIM", signed_qty="10"), SimpleNamespace(id="PD", instrument_id="DEL.SIM", signed_qty="-5")] if instrument_id is None else [],
                               order=lambda _c: None, quote=lambda _i: None)
    s2._submitted = []
    s2._native_order_factory = SimpleNamespace(market=lambda i, s, q, reduce_only=False, tags=None: SimpleNamespace(client_order_id=f"C-{i}", instrument_id=i, side=s, qty=q, tags=tags, is_closed=False))
    assert s2._balance(cfd) == 10_000.0
    now2[0], bval[0] = 200, 10_500.0
    assert s2._balance(cfd) == 10_000.0 and reads[0] == 1
    s2._filled()
    assert s2._balance(cfd) == 10_500.0 and reads[0] == 2
    now2[0], bval[0] = 300, 10_490.0
    s2._ledger.entries.append({"kind": "swap", "amount": 10.0})
    assert s2._balance(cfd) == 10_490.0 and reads[0] == 3
    assert s2.affordable("HALT.SIM", 2000.0) == pytest.approx(5000.0 / (2000.0 * 1.01 * 0.01 + 10.0 / 100.0))
    halted_set = set()
    s2._halted = (SimpleNamespace(ended=lambda n: 0 if n == "DEL.SIM" else None, by={"DEL.SIM": {"known": [150], "times": [140]}}, halted_at=lambda n, ts: n == "HALT.SIM" and ts == 300), halted_set)
    s2._close_delisted(); s2._close_halted()
    assert [o.tags for o, _ in s2._submitted] == [["exit:delisted"], ["exit:halted"]] and q2._delisted_exits["C-DEL.SIM"] == 140 and "C-HALT.SIM" in halted_set
