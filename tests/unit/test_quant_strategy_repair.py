"""Independent causal and cash-flow cases from the strategy repair specification."""
import asyncio
from datetime import date

import numpy as np
import pandas as pd
import pytest
from talyx_sdk import ContractError

from modules.market.backend.sources.precious import precious_fx_terms
from modules.quant.backend import strategy_settings
from modules.quant.backend.strategy_inputs import (
    _spec_from_instrument,
    load_market_data_from_freeze,
)
from modules.quant.native import metrics
from modules.quant.native.strategy_engine.analysis import run_cost_sensitivity, run_lookahead_check
from modules.quant.native.strategy_engine.clock import ClockEngine
from modules.quant.native.strategy_engine.market_data import build_market_data
from modules.quant.native.strategy_engine.report import build_report
from modules.quant.native.strategy_engine.rules import (
    HKStockRules,
    USStockRules,
    fx_spec_from_terms,
)
from modules.quant.native.strategy_engine.sweep import _compute_walk_windows, run_walk_forward
from modules.quant.native.strategy_engine.types import (
    CorporateAction,
    EngineConfig,
    FundingEvent,
    InstrumentSpec,
    OrderSide,
    OrderStatus,
)
from tests.unit.test_quant_b2_strategy_adapter import _make_us_stock_data, _seed_freeze
from tests.unit.test_quant_edit_protection import research

DAY = 86_400_000_000_000
FIRST_SESSION = date(2024, 1, 1).toordinal()
START = (FIRST_SESSION - date(1970, 1, 1).toordinal()) * DAY


def sample(close, *, spec=None, opening=None, low=None, high=None, interval=DAY, **kwargs):
    close = np.asarray(close, float)
    opened = START + np.arange(len(close), dtype=np.int64) * interval
    opening = close if opening is None else np.asarray(opening, float)
    return build_market_data(
        session_calendar=list(range(FIRST_SESSION, FIRST_SESSION + len(close) + 1)),
        specs=[spec or InstrumentSpec("A")], open_times_ns=opened, close_times_ns=opened + interval - 1_000_000,
        raw_open=opening, raw_high=np.maximum(opening, close) if high is None else np.asarray(high),
        raw_low=np.minimum(opening, close) if low is None else np.asarray(low),
        raw_close=close, raw_volume=np.full(len(close), 50.), **kwargs)


def config(**kw):
    return EngineConfig(initial_capital=1000, **kw)


@pytest.mark.parametrize("final,close", [(100, 93), (180, 107)])
def test_visibility_and_callback_stop(final, close):
    class Strategy:
        def on_start(self, ctx):
            ctx.indicators.sma("mean", 2)
            assert np.isnan(ctx.indicator("mean"))
            assert np.isnan(ctx.indicator_row("mean")[0])
            assert np.isnan(ctx.indicators.row_at("mean", -1)[0])
            assert np.isnan(ctx.indicators.value_at("mean", 9, 0))
            assert ctx.broker.target_weight("A", .8) is None
            ctx.broker.bracket("A", "buy", 1, stop_loss=95)

        def on_fill(self, ctx, fill):
            if fill.side == OrderSide.BUY:
                assert ctx.now_ns == START
                assert ctx.portfolio.equity == 1000
                assert ctx.history.closes("A", 1).size == 0
                assert np.isnan(ctx.indicator("mean"))
                assert np.isnan(ctx.indicators.value_at("mean", 0, 0))

    data = sample([close] + [100]*8 + [final], opening=[100]*10, low=[90]+[100]*9)
    result = ClockEngine(data, Strategy(), config()).run()
    assert [f.price for f in result.fills] == [100, 95]


@pytest.mark.parametrize("side,opening,expected", [
    ("buy", 100, 95), ("buy", 108, 108), ("sell", 100, 105), ("sell", 92, 92)])
def test_gaps_precede_conservative_double_touch(side, opening, expected):
    class Strategy:
        def on_start(self, ctx):
            stop, target = (95, 105) if side == "buy" else (105, 95)
            ctx.broker.bracket("A", side, 1, stop_loss=stop, take_profit=target)

    result = ClockEngine(sample([100, 100], opening=[100, opening], low=[100, 90], high=[100, 110]),
                         Strategy(), config()).run()
    assert [f.price for f in result.fills] == [100, expected]
    assert sum(w.get("stopFirst", 0) for w in result.warnings) == int(opening == 100)


def test_children_only_see_remaining_path_and_position_lifetime():
    class Limit:
        def on_start(self, ctx):
            ctx.broker.bracket("A", "buy", 1, limit_price=98, stop_loss=94)

    result = ClockEngine(sample([91, 91], opening=[100, 91], low=[90, 91]), Limit(), config()).run()
    assert [(f.price, f.bar_idx) for f in result.fills] == [(98, 0), (94, 0)]

    class Reopen:
        def on_start(self, ctx):
            ctx.broker.bracket("A", "buy", 1, stop_loss=94)

        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.close("A")
            if ctx.bar_index == 1:
                ctx.broker.buy("A", 1)

    result = ClockEngine(sample([100]*4, low=[100, 100, 100, 90]), Reopen(), config()).run()
    assert len(result.fills) == 3
    assert result.orders[1].status == OrderStatus.CANCELLED


def test_volume_shared_fill_time_and_limit_quote():
    class Pair:
        def on_start(self, ctx):
            ctx.broker.buy("A", 8)
            ctx.broker.buy("A", 8)

    md = sample([100]*3, spec=InstrumentSpec("A", volume_cap_pct=10))
    res = ClockEngine(md, Pair(), config()).run()
    assert [(f.qty, f.fill_time_ns) for f in res.fills] == [(5, md.close_times_ns[0])]
    assert res.orders[0].status == OrderStatus.PARTIALLY_FILLED
    assert res.orders[0].remaining_qty == 3
    assert res.orders[1].reason == "volume_cap"

    class Limit:
        def on_start(self, ctx):
            ctx.broker.limit("FX:XAUUSD", "buy", 1, 100)

    md = sample([100]*2, spec=fx_spec_from_terms("FX:XAUUSD", precious_fx_terms("XAUUSD")))
    assert not ClockEngine(md, Limit(), config()).run().fills
    md.specs[0].half_spread_abs = 0
    assert ClockEngine(md, Limit(), config()).run().fills[0].price == 100


@pytest.mark.parametrize("interval", [DAY, DAY//2])
def test_session_close_before_decision(interval):
    class Strategy:
        def on_start(self, ctx):
            ctx.broker.sell("A", 5)

        def on_bars(self, ctx, bars):
            if ctx.bar_index == DAY // interval - 1:
                assert ctx.portfolio.equity == pytest.approx(999.5)
                ctx.broker.limit("A", "buy", 5, 100, tif="GFD")

    data = sample([100]*4, interval=interval, spec=InstrumentSpec("A", borrow_rate_annual=.365))
    res = ClockEngine(data, Strategy(), config()).run()
    assert res.daily_equity[1] == pytest.approx(999.5)
    assert [f.bar_idx for f in res.fills] == [0, DAY // interval]


def test_position_cap_all_entry_paths_and_reductions():
    class Strategy:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.target_weight("A", .8)
            elif ctx.bar_index == 1:
                ctx.broker.buy("A", 1)
            elif ctx.bar_index == 2:
                ctx.broker.rebalance_weights({"A": -.8})
            elif ctx.bar_index == 3:
                ctx.broker.close("A")

    md = sample([100, 100, 100, 100, 110], spec=InstrumentSpec("A", borrow_rate_annual=0))
    full, light = [ClockEngine(md, Strategy(), config(max_position=.1, lightweight=light)).run() for light in (False, True)]
    assert [f.qty for f in full.fills] == [1, 2, 1]
    assert full.orders[1].reason == "max_position"
    assert full.final_equity == 990
    np.testing.assert_array_equal(full.daily_equity, light.daily_equity)


def test_first_margin_crossing_precedes_lower_stop():
    class Strategy:
        def on_start(self, ctx):
            ctx.broker.bracket("A", "buy", 50, stop_loss=70, take_profit=110)

    spec = InstrumentSpec("A", market="CRYPTO_PERP", currency="USDT", leverage=10)
    md = sample([100, 70], spec=spec, opening=[100, 100], low=[100, 65], high=[100, 111])
    cfg = config(currency="USDT", max_position=10, funding_enabled=False)
    res = ClockEngine(md, Strategy(), cfg).run()
    assert res.trades[0].exit_by == "liquidation"
    assert res.fills[-1].price == pytest.approx(80.41)
    assert res.final_equity == pytest.approx(20.5)


def test_funding_debit_checks_margin_immediately():
    class Strategy:
        def on_start(self, ctx):
            ctx.broker.buy("A", 50)

    events = [FundingEvent(0, START + h*DAY//24, .2, 100) for h in (0, 8, 16)]
    md = sample([100, 100], spec=InstrumentSpec("A", market="CRYPTO_PERP", currency="USDT", leverage=10),
                funding_events=[events])
    res = ClockEngine(md, Strategy(), config(currency="USDT", max_position=10)).run()
    assert res.bankrupt and res.final_equity == 0
    assert res.fills[-1].fill_time_ns == START + DAY//3
    assert len(res.ledger) == 1


@pytest.mark.parametrize("reverse", [False, True])
def test_combined_actions_and_trade_denominator(reverse):
    class Buy:
        def on_start(self, ctx):
            ctx.broker.buy("A", 3)

    args = (0, "2024-01-02", date(2024, 1, 2).toordinal(), START + DAY)
    actions = [CorporateAction(*args, split_ratio=1.5), CorporateAction(*args, cash_dividend=2)]
    data = sample([100, 98/1.5], corporate_actions=[actions[::-1] if reverse else actions])
    res = ClockEngine(data, Buy(), config()).run()
    assert res.final_equity == pytest.approx(1000)
    assert res.trades[0].dividends == 6
    assert res.trades[0].cash_in_lieu == pytest.approx(98/3)
    assert res.trades[0].qty == 4

    class Close:
        def on_start(self, ctx):
            ctx.broker.buy("A", 8, fill_on="nextClose")

        def on_bars(self, ctx, bars):
            if ctx.bar_index < 2:
                ctx.broker.sell("A", 4, fill_on="nextClose")

    data = sample([100, 110, 110])
    trade = ClockEngine(data, Close(), config()).run().trades[0]
    assert trade.pnl == 80 and trade.ret == pytest.approx(.1)
    assert (trade.entry_time_ns, trade.exit_time_ns) == (data.close_times_ns[0], data.close_times_ns[-1])


def test_stamp_per_note_and_us_default_vs_override():
    spec = InstrumentSpec(
        "A",
        market="HK",
        currency="HKD",
        tax_rounding=1.0,
        tax_schedule=(
            ("2001-09-01", "2021-07-31", 0.001, 0.001, 1.0),
            ("2021-08-01", "2023-11-16", 0.0013, 0.0013, 1.0),
            ("2023-11-17", None, 0.001, 0.001, 1.0),
        ),
    )
    for side in (OrderSide.BUY, OrderSide.SELL):
        assert HKStockRules().commission_and_tax(spec, side, 100, 10.50, "2025-02-10")[1] == 2
        assert HKStockRules().commission_and_tax(spec, side, 100, 20, "2022-02-10")[1] == 3
    spec.stamp_duty_enabled = False
    assert HKStockRules().commission_and_tax(spec, OrderSide.SELL, 100, 10.5, "2025-02-10")[1] == 0

    inst = {"column": "US:A", "symbol": "US:A", "market": "US", "currency": "USD"}
    for costs, expected in [({}, 2), ({"commissionBps": 5}, 20)]:
        us = _spec_from_instrument(inst, strategy_settings.effective("US", {"costs": costs}))
        assert USStockRules().commission_and_tax(us, OrderSide.BUY, 400, 100, "2025-02-10")[0] == expected


def test_truncation_order_state_benchmark_and_capital():
    class Strategy:
        def on_start(self, ctx):
            ctx.broker.buy("A", 1)

        def on_bars(self, ctx, bars):
            if ctx.bar_index == 1:
                ctx.broker.stop_limit("A", "sell", 1, 90, 89)

    data = sample([100]*9+[86])
    assert run_lookahead_check(data, lambda p: Strategy(), config())["status"] == "clean"
    res = ClockEngine(data, Strategy(), config()).run()
    rep = build_report(res, data, config(), benchmark_label="US:SPY", benchmark_mode="symbol")
    assert rep["work"]["benchmark"] == []
    assert rep["work"]["stats"]["overBenchmark"] is None
    scenarios = run_cost_sensitivity(data, lambda p: Strategy(), config())
    assert len(scenarios["capitals"]) == 3


@pytest.mark.parametrize("kind", ["rolling", "anchored"])
def test_month_end_and_observable_rate_windows(kind):
    times = START + (30 + np.arange(185, dtype=np.int64))*DAY
    windows = _compute_walk_windows(times, window_type=kind, train_months=1, test_months=1)
    assert windows[0][2] == 29 and windows[-1][3] == len(times)
    assert all(a[3] == b[2] for a, b in zip(windows, windows[1:]))

    class Buy:
        def on_start(self, ctx):
            ctx.broker.buy("A", ctx.params["n"])

    data = sample(np.linspace(100, 130, 320)+.2*np.sin(np.arange(320)))

    def run(rf, train):
        return run_walk_forward(data, [{"name": "n", "values": [1, 6]}], config(risk_free_per_day=rf),
                                strategy_factory=lambda p: Buy(), window_type=kind, train_months=train, test_months=1)
    first_res = run(np.zeros(320), 6)
    first = first_res["windows"][0]
    w1_end_bar = _compute_walk_windows(data.open_times_ns, window_type=kind, train_months=6, test_months=1)[0][3]
    # Mutate risk-free strictly AFTER window 1 ends -> window 1 must be bit-for-bit identical (zero lookahead).
    rf_later = np.r_[np.zeros(w1_end_bar), np.full(320 - w1_end_bar, .0005)]
    changed = run(rf_later, 6)["windows"][0]
    assert first == changed
    # Short 1-month window now produces real comparable metrics (v0.3.9 removes 60-day blanking).
    short_wf = run(0, 1)
    assert len(short_wf["windows"]) >= 1
    warm = ClockEngine(sample([100, 100, 120, 120, 120]), Buy(), config(trade_from_bar=3, params={"n": 5})).run()
    assert warm.final_equity == 1000 and warm.fills[0].bar_idx == 3


def test_identical_and_failed_dsr_trials():
    returns = np.linspace(-.01, .02, 60)
    matrix = np.column_stack([returns]*10 + [np.zeros(60), np.full(60, np.nan)])
    dsr = metrics.sweep_deflated_sharpe(matrix, 8)
    assert dsr["nEffective"] == dsr["nValid"] == 1
    assert dsr["nDropped"] == 11
    assert dsr["srStar"] == 0

def test_selected_sweep_and_walk_publish_and_replay(tmp_path, monkeypatch):
    from modules.quant.backend import execution

    code = """
import talyx_quant as q
SIZE = q.param("size", 1, min=1, max=10, step=1)
class Strategy:
    def on_bars(self, ctx, bars):
        if ctx.bar_index == 0:
            ctx.broker.buy(ctx.instruments[0], SIZE)
        elif ctx.bar_index == 3:
            ctx.broker.close(ctx.instruments[0])
"""
    with research(tmp_path) as app:
        def call(action, **kwargs):
            return asyncio.run(app.ctx.handlers[action](kwargs, None))

        md, _ = _make_us_stock_data(n_bars=165, n_syms=1)
        freeze_id = _seed_freeze(app.freeze_store, md)
        obj = app.store.create({"kind": "strategy", "name": "Size", "code": code,
                                "params": {"size": 1}, "data": {"freezeId": freeze_id},
                                "run": {"capital": 1000}}, workspace_id="A")
        axes = [{"name": "size", "values": [1, 4]}]
        for bad in ({"name": "typo", "values": [1, 4]}, {"name": "size", "values": [1, 11]}):
            with pytest.raises(ContractError):
                call("validate_object", objectId=obj["id"], mode="sweep", axes=[bad])
        sweep = call("start_run", objectId=obj["id"], mode="sweep", axes=axes, metric="totalReturn")
        rid = sweep["runId"]
        small, large = [call("read_run", runId=rid, part="summary", cell=i) for i in (0, 1)]
        assert small["settings"]["params"]["size"] == 1
        assert large["settings"]["params"]["size"] == 4
        for rec in (small, large):
            assert rec["metrics"]["totalReturn"] == rec["cellSummary"]["totalReturn"]
        assert small["metrics"]["totalReturn"] != large["metrics"]["totalReturn"]
        with pytest.raises(ContractError):
            call("manage_run", op="apply", runId=rid, expectedVersion=1)
        with pytest.raises(ContractError):
            call("publish_snapshot", source="from_run", runId=rid, cell=1)

        async def expand_together():
            return await asyncio.gather(*(app.ctx.handlers["analyze_run"](
                {"runId": rid, "kind": "expand_cell", "cell": 1}, None) for _ in range(4)))

        launches = 0
        launch = execution._launch

        async def count_launch(*args, **kwargs):
            nonlocal launches
            launches += 1
            return await launch(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(execution, "_launch", count_launch)
            answer, *others = asyncio.run(expand_together())
        assert launches == 1 and all(result == answer for result in others)
        assert answer["cell"] == 1
        for metric in ("sharpe", "totalReturn"):
            assert answer["data"]["metrics"][metric] == pytest.approx(large["metrics"][metric])
        report = app.run_store.cell_dir(rid, 1) / "report.json"
        saved = report.stat().st_mtime_ns
        assert call("analyze_run", runId=rid, kind="expand_cell", cell=1) == answer
        assert report.stat().st_mtime_ns == saved
        costs = call("analyze_run", runId=rid, kind="strategy_cost_sensitivity", cell=1)["data"]
        assert costs["costMultiples"][1]["totalReturn"] == pytest.approx(large["metrics"]["totalReturn"])
        call("manage_run", op="apply", runId=rid, expectedVersion=1, cell=1)
        assert app.store.get(obj["id"])["settings"]["params"]["size"] == 4
        single = call("start_run", objectId=obj["id"], mode="single")
        assert single["metrics"]["totalReturn"] == large["metrics"]["totalReturn"]
        first = call("publish_snapshot", source="from_run", runId=rid, cell=1, name="Four")
        second = call("publish_snapshot", source="rerun", itemId=first["itemId"], baseVersionId=first["versionId"])
        read = app.library.store.read_values_frame
        pd.testing.assert_frame_equal(read(first["versionId"]), read(second["versionId"]))
        assert len(read(first["versionId"])) == 165
        walk = call("start_run", objectId=obj["id"], mode="walk_forward", axes=axes,
                    trainMonths=3, testMonths=1, windowType="anchored")
        v1 = call("publish_snapshot", source="from_run", runId=walk["runId"], name="Windows")
        v2 = call("publish_snapshot", source="rerun", itemId=v1["itemId"], baseVersionId=v1["versionId"])
        pd.testing.assert_frame_equal(read(v1["versionId"]), read(v2["versionId"]))
        assert len(read(v2["versionId"])) == 101
        assert app.run_store.get(v2["runId"])["runKind"] == "walk_forward"


def test_snapshot_preset_both_routes_observe_first_known_signal(tmp_path):
    with research(tmp_path) as app:
        md, _ = _make_us_stock_data(n_bars=20, n_syms=2)
        freeze_id = _seed_freeze(app.freeze_store, md)
        timestamps = pd.to_datetime(md.close_times_ns, unit="ns", utc=True)
        frame = pd.DataFrame({"date": [timestamps[1].date().isoformat()], "instrument": [md.specs[1].instrument_id],
                              "availableAt": [timestamps[2]], "validUntil": [timestamps[4]], "value": [2.]})
        version = app.library.publish_from_frame(name="Ranking", kind="signal", values=frame,
                                                 source_kind="run", workspace_id="A")["versionId"]
        routes = [{"fromVersion": version}, {"preset": "strategy_signal_long_only",
                                             "params": {"signal": {"versionId": version}}}]
        for route in routes:
            obj = app.store.create({"kind": "strategy", "data": {"freezeId": freeze_id}, **route}, workspace_id="A")
            rid = asyncio.run(app.ctx.handlers["start_run"]({"mode": "single", "objectId": obj["id"]}, None))["runId"]
            assert [version, "pick:signal"] in app.run_store.get(rid)["bindings"]
            fills = pd.read_parquet(app.run_store.run_dir(rid) / "tables" / "fills.parquet")
            assert fills["barIdx"].tolist() == [3]
            assert fills["instrumentId"].tolist() == [md.specs[1].instrument_id]

def test_hk_partial_fills_pay_incremental_stamp_only():
    class Buy:
        def on_start(self, ctx):
            ctx.broker.limit("A", "buy", 10, 10.50)

    spec = InstrumentSpec(
        "A",
        market="HK",
        currency="HKD",
        tax_rounding=1.0,
        tax_schedule=(("2023-11-17", None, 0.001, 0.001, 1.0),),
        volume_cap_pct=10,
    )
    res = ClockEngine(sample([10.5]*4, spec=spec, interval=DAY//2), Buy(), config(currency="HKD")).run()
    assert [(f.qty, f.tax) for f in res.fills] == [(5, 1), (5, 0)]


def test_reference_trigger_never_compares_prices_on_different_bases():
    class Strategy:
        def on_start(self, ctx):
            ctx.broker.bracket("A", "buy", 1, stop_loss=95, trigger_basis=ctx.params["basis"])

    ref = tuple(np.array([100, x]) for x in (100, 101, 99, 100))
    spec = InstrumentSpec("A", market="CRYPTO_PERP", currency="USDT")
    data = sample([100]*2, low=[100, 90], spec=spec, mark_ohlc=ref, index_ohlc=ref)
    for basis in ("last", "mark", "index"):
        cfg = config(currency="USDT", params={"basis": basis}, funding_enabled=False)
        res = ClockEngine(data, Strategy(), cfg).run()
        assert len(res.fills) == (2 if basis == "last" else 1)


@pytest.mark.parametrize("limited", [0, 1])
def test_frozen_interest_calendar_independent_of_last_symbol_stock_terms(tmp_path, limited):
    with research(tmp_path) as app:
        friday = date(2025, 3, 7)
        data, _ = _make_us_stock_data(n_bars=3, n_syms=2, start=friday)
        freeze = _seed_freeze(app.freeze_store, data)
        row = {"sessionDate": friday.isoformat(), "rawLower": 91, "rawUpper": 112}
        terms = {data.specs[limited].instrument_id: {"stock": {"sessions": [row]}}}
        md, _, _ = load_market_data_from_freeze(app.freeze_store, freeze, {}, terms_by_id=terms)
        assert md.interest_days == {friday.toordinal(): 3, friday.toordinal() + 3: 1}
        assert md.lower_limit[0, limited] == 91 and md.upper_limit[0, limited] == 112
        assert np.isnan(md.lower_limit[:, 1 - limited]).all()
        assert np.isnan(md.upper_limit[1:, limited]).all()


def test_account_interest_and_trade_costs_reconcile():
    class Buy:
        def on_start(self, ctx):
            ctx.broker.buy("A", 15)

    spec = InstrumentSpec("A", leverage=2, margin_interest_rate_annual=.365)
    data = sample([100,100], spec=spec)
    cfg = config(max_position=2)
    result = ClockEngine(data, Buy(), cfg).run()
    sectors = build_report(result, data, cfg)["sections"]["sectors"]
    assert sectors["account"]["marginInterest"] == pytest.approx(1.0005)
    assert sum(row["net"] for row in sectors["sectors"]) - sectors["account"]["marginInterest"] == pytest.approx(result.final_equity - 1000)


@pytest.mark.parametrize("side,kind", [("sell", "borrow"), ("buy", "margin_interest")])
def test_interest_uses_next_scheduled_session_even_without_next_bar(side, kind):
    class Hold:
        def on_start(self, ctx):
            ctx.broker.market("A", side, 5 if side == "sell" else 15)

    spec = InstrumentSpec("A", leverage=2, borrow_rate_annual=.365, margin_interest_rate_annual=.365)
    cfg = config(shorting="allowed", max_position=2)
    close = np.array([100.])

    def run(calendar):
        data = build_market_data(
            specs=[spec], open_times_ns=np.array([START]), close_times_ns=np.array([START + DAY - 1]),
            raw_open=close, raw_high=close, raw_low=close, raw_close=close, raw_volume=np.array([1000.]),
            session_calendar=calendar,
        )
        return ClockEngine(data, Hold(), cfg).run()

    result = run([FIRST_SESSION, FIRST_SESSION + 4])
    assert [row.amount for row in result.ledger if row.kind == kind] == pytest.approx([-2.0])
    with pytest.raises(ValueError, match="metadata"):
        run([FIRST_SESSION])


def test_resumed_quotes_do_not_recharge_waived_borrow_interest():
    class Sell:
        def on_start(self, ctx):
            ctx.broker.sell("A", 5)

    data = sample([100, *([np.nan] * 20), 100], spec=InstrumentSpec("A", leverage=2, borrow_rate_annual=.365))
    result = ClockEngine(data, Sell(), config(shorting="allowed")).run()
    debits = [r for r in result.ledger if r.kind == "borrow"]
    assert any(w["code"] == "stale_feed_interest_halted" for w in result.warnings)
    assert debits[-1].bar_idx == 21
    assert debits[-1].amount == pytest.approx(-.5)


def test_perp_intraday_funding_liquidation_uses_mark_price_and_is_order_independent():
    hour = DAY // 24

    # (a) 08:00 funding liquidation executes at settlement mark 90 (not stale 00:00 open 100)
    class BuyOne:
        def on_start(self, ctx):
            ctx.broker.buy("A", 50)

    spec = InstrumentSpec("A", market="CRYPTO_PERP", currency="USDT", leverage=10, maintenance_margin_rate=0.005)
    # Buy 50 @ 100, cash=1000. At 08:00 mark=90, rate=0.11 -> funding debit = 50*90*0.11 = 495 -> cash=505.
    # Equity at mark 90 = 505 + 50*(90-100) = 5 <= MMR(50*90*0.005=22.5) -> liquidated at 90 -> final equity = 5.
    events = [FundingEvent(0, START + 8 * hour, 0.11, 90.0)]
    md = sample([90.0, 90.0], spec=spec, opening=[100.0, 90.0], low=[85.0, 90.0], high=[100.0, 90.0],
                funding_events=[events])
    res = ClockEngine(md, BuyOne(), config(currency="USDT", max_position=10)).run()
    assert not res.bankrupt
    assert res.trades[0].exit_by == "liquidation"
    assert res.fills[-1].fill_time_ns == START + 8 * hour
    assert res.fills[-1].price == pytest.approx(90.0)
    assert res.final_equity == pytest.approx(5.0)

    # (b) Simultaneous multi-symbol debit + credit at 08:00 yields identical outcome in either symbol order
    def run_pair(reverse: bool):
        names = ["B", "A"] if reverse else ["A", "B"]
        specs = [
            InstrumentSpec(name, market="CRYPTO_PERP", currency="USDT", leverage=10, maintenance_margin_rate=0.005)
            for name in names
        ]
        # A pays +0.20 (debit 1000 alone would breach margin); B receives -0.15 (credit 750 -> net debit 250 -> equity 750 > MMR 50)
        rates = {"A": 0.20, "B": -0.15}
        fe = [[FundingEvent(i, START + 8 * hour, rates[name], 100.0)] for i, name in enumerate(names)]
        opened = START + np.arange(2, dtype=np.int64) * DAY
        px = np.full((2, 2), 100.0)
        data = build_market_data(
            session_calendar=[FIRST_SESSION, FIRST_SESSION + 1, FIRST_SESSION + 2],
            specs=specs, open_times_ns=opened, close_times_ns=opened + DAY - 1_000_000,
            raw_open=px, raw_high=px, raw_low=px, raw_close=px, raw_volume=np.full((2, 2), 1000.0),
            funding_events=fe,
        )

        class BuyBoth:
            def on_start(self, ctx):
                ctx.broker.buy("A", 50)
                ctx.broker.buy("B", 50)

        return ClockEngine(data, BuyBoth(), config(currency="USDT", max_position=10)).run()

    fwd, rev = run_pair(False), run_pair(True)
    for out in (fwd, rev):
        assert not out.bankrupt
        assert all(tr.exit_by != "liquidation" for tr in out.trades)
        assert out.final_equity == pytest.approx(750.0)
        assert out.costs["funding"] == pytest.approx(250.0)


def test_partially_filled_limit_preserves_status_across_max_position_and_delisting():
    class LimitBuy:
        def on_start(self, ctx):
            ctx.broker.limit("A", "buy", 8, 100.0)

    # Bar 0 fills 1 due to max_position=0.1; subsequent bars hit allowed==0 and MUST keep PARTIALLY_FILLED (never REJECTED).
    data = sample([100.0, 100.0, 100.0])
    cfg = config(max_position=0.1)
    res = ClockEngine(data, LimitBuy(), cfg).run()
    assert res.orders[0].filled_qty == pytest.approx(1.0)
    assert res.orders[0].status == OrderStatus.PARTIALLY_FILLED
    assert res.orders[0].reason == "max_position"
    rep = build_report(res, data, cfg)
    assert rep["work"]["stats"]["rejected"] == 0

    # If a partially-filled resting order later encounters delisting, it is removed from open orders while preserving PARTIALLY_FILLED.
    spec_dl = InstrumentSpec("A", delisted_at_ns=START + 2 * DAY)
    data_dl = sample([100.0, 100.0, 100.0], spec=spec_dl)
    eng_dl = ClockEngine(data_dl, LimitBuy(), cfg)
    res_dl = eng_dl.run()
    assert res_dl.orders[0].filled_qty == pytest.approx(1.0)
    assert res_dl.orders[0].status == OrderStatus.PARTIALLY_FILLED
    assert res_dl.orders[0].reason == "delisted"
    assert res_dl.orders[0] not in eng_dl.open_orders


def test_build_report_supports_trade_from_bar_warmup_multi_symbol():
    n = 10
    opened = START + np.arange(n, dtype=np.int64) * DAY
    close = np.column_stack([np.linspace(100.0, 118.0, n), np.linspace(50.0, 59.0, n)])
    specs = [InstrumentSpec("A"), InstrumentSpec("B")]
    data = build_market_data(
        session_calendar=list(range(FIRST_SESSION, FIRST_SESSION + n + 1)),
        specs=specs, open_times_ns=opened, close_times_ns=opened + DAY - 1_000_000,
        raw_open=close, raw_high=close, raw_low=close, raw_close=close, raw_volume=np.full((n, 2), 1000.0),
    )

    class BuyBoth:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 4:
                ctx.broker.buy("A", 2)
                ctx.broker.buy("B", 2)

    cfg = config(trade_from_bar=4)
    res = ClockEngine(data, BuyBoth(), cfg).run()
    rep = build_report(res, data, cfg)
    assert len(rep["tables"]["daily"]) == n - 4
    assert len(rep["work"]["benchmark"]) == n - 4
    assert "unavailable" not in rep["sections"]["longShort"]["figures"]["legs"]


def test_hk_tax_rounding_by_date_default_aggregation_and_multiplier():
    # Active historical schedule: Period 1 unrounded (roundUpTo=None), Period 2 rounded up to HK$1
    inst = {"column": "HK:0700", "symbol": "HK:0700", "market": "HK", "currency": "HKD"}
    terms = {
        "stock": {
            "taxes": [
                {"effectiveFrom": "2001-01-01", "effectiveUntil": "2020-12-31", "buyRate": "0.001", "sellRate": "0.001", "roundUpTo": None, "taxCurrency": "HKD"},
                {"effectiveFrom": "2021-01-01", "effectiveUntil": None, "buyRate": "0.001", "sellRate": "0.001", "roundUpTo": "1", "taxCurrency": "HKD"},
            ]
        }
    }
    spec = _spec_from_instrument(inst, strategy_settings.effective("HK", {}), terms)
    rules = HKStockRules()
    assert rules.commission_and_tax(spec, OrderSide.BUY, 100, 10.50, "2020-06-01")[1] == pytest.approx(1.05)
    assert rules.commission_and_tax(spec, OrderSide.BUY, 100, 10.50, "2025-02-10")[1] == pytest.approx(2.0)

    # Default tax_rounding=None on HK still aggregates same-day contract note duty & honors contract_multiplier
    class BuyTen:
        def on_start(self, ctx):
            ctx.broker.limit("A", "buy", 10, 80.0)

    # 2 intraday bars of same day, volume=50, cap=10% -> 5 shares/bar.
    # contract_multiplier=2 -> Fill 1 notional = 5*2*80 = 800 (duty 1.0); Fill 2 cum notional = 1600 (duty 2.0, incremental 1.0).
    hk_mult = InstrumentSpec(
        "A",
        market="HK",
        currency="HKD",
        contract_multiplier=2.0,
        volume_cap_pct=10,
        tax_schedule=(("2023-11-17", None, 0.001, 0.001, 1.0),),
    )
    assert hk_mult.tax_rounding is None
    res = ClockEngine(
        sample([80.0] * 4, spec=hk_mult, interval=DAY // 2),
        BuyTen(),
        EngineConfig(initial_capital=10_000, currency="HKD"),
    ).run()
    assert [(f.qty, f.tax) for f in res.fills] == [(5.0, 1.0), (5.0, 1.0)]

    # Smaller notional (cum = 210 -> total duty 1.0) -> Fill 2 pays 0 incremental duty even with tax_rounding=None
    class BuySmall:
        def on_start(self, ctx):
            ctx.broker.limit("A", "buy", 10, 10.50)

    hk_small = InstrumentSpec(
        "A",
        market="HK",
        currency="HKD",
        contract_multiplier=2.0,
        volume_cap_pct=10,
        tax_schedule=(("2023-11-17", None, 0.001, 0.001, 1.0),),
    )
    res_small = ClockEngine(
        sample([10.50] * 4, spec=hk_small, interval=DAY // 2),
        BuySmall(),
        EngineConfig(initial_capital=10_000, currency="HKD"),
    ).run()
    assert [(f.qty, f.tax) for f in res_small.fills] == [(5.0, 1.0), (5.0, 0.0)]


def test_short_borrow_debit_does_not_trigger_same_day_margin_interest():
    opened = START + np.arange(2, dtype=np.int64) * DAY
    px = np.full((2, 2), 100.0)
    specs = [
        InstrumentSpec("A", market="US", leverage=2.0, borrow_rate_annual=0.365, margin_interest_rate_annual=0.365),
        InstrumentSpec("B", market="US", leverage=2.0, borrow_rate_annual=0.365, margin_interest_rate_annual=0.365),
    ]
    data = build_market_data(
        session_calendar=[FIRST_SESSION, FIRST_SESSION + 1, FIRST_SESSION + 2],
        specs=specs, open_times_ns=opened, close_times_ns=opened + DAY - 1_000_000,
        raw_open=px, raw_high=px, raw_low=px, raw_close=px, raw_volume=np.full((2, 2), 1000.0),
    )

    class ZeroFreeCashLongShort:
        def on_start(self, ctx):
            ctx.broker.buy("A", 10)   # spends all 1000 free cash -> free cash == 0.0
            ctx.broker.sell("B", 5)   # 500 short proceeds locked -> free cash STILL 0.0

    res = ClockEngine(data, ZeroFreeCashLongShort(), config(shorting="allowed", max_position=2.0)).run()
    day0_margin = [e for e in res.ledger if e.kind == "margin_interest" and e.bar_idx == 0]
    day0_borrow = [e for e in res.ledger if e.kind == "borrow" and e.bar_idx == 0]
    day1_margin = [e for e in res.ledger if e.kind == "margin_interest" and e.bar_idx == 1]
    assert len(day0_borrow) == 1 and day0_borrow[0].amount == pytest.approx(-0.5)
    assert day0_margin == []
    assert len(day1_margin) == 1 and day1_margin[0].amount == pytest.approx(-0.0005)


def test_intraday_gfd_expires_when_final_session_bar_invalid():
    class GfdLimit:
        def on_start(self, ctx):
            ctx.broker.limit("A", "buy", 1, 50.0, tif="GFD")

    # Day 0: bar 0 valid @ 100 (unfilled), bar 1 invalid (NaN) -> session occurred -> GFD MUST expire at bar 1!
    # Day 1: bar 2 valid @ 50 -> must NOT fill because GFD expired on Day 0.
    data = sample([100.0, np.nan, 50.0, 50.0], interval=DAY // 2)
    res = ClockEngine(data, GfdLimit(), config()).run()
    assert res.orders[0].status == OrderStatus.EXPIRED
    assert res.orders[0].reason == "gfd_session_close"
    assert res.fills == []

    # Contrast: Day 0 entirely invalid (session never occurred) -> GFD survives and fills on Day 1 bar 2 @ 50.
    data_halt = sample([np.nan, np.nan, 50.0, 50.0], interval=DAY // 2)
    res_halt = ClockEngine(data_halt, GfdLimit(), config()).run()
    assert res_halt.orders[0].status == OrderStatus.FILLED
    assert [(f.bar_idx, f.price) for f in res_halt.fills] == [(2, 50.0)]


def test_publish_from_run_unexpanded_cell_message(tmp_path):
    from types import SimpleNamespace

    from modules.quant.backend.adapters.strategy import StrategyAdapter

    cell_dir = tmp_path / "run1" / "cells" / "0"
    (cell_dir / "tables").mkdir(parents=True)
    pd.DataFrame({"date": ["2025-01-02"], "return": [0.01], "equity": [1010.0], "closeTime": [1_735_850_400_000]}).to_parquet(
        cell_dir / "tables" / "daily.parquet", index=False
    )
    run_store = SimpleNamespace(run_dir=lambda _rid: tmp_path / "run1", cell_dir=lambda _rid, _c: cell_dir)
    services = SimpleNamespace(run_store=run_store)
    with pytest.raises(ContractError, match="Expand this cell before publishing"):
        asyncio.run(StrategyAdapter().publish_from_run({"id": "run1", "state": "completed"}, {"cell": 0}, services))
