"""Locking unit tests for the decomposed `strategy_base` / `strategy_helpers` and `native.cfd_*` modules."""
from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
import types
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

ROOT = Path(__file__).resolve().parents[2]
QUANT_DIR = ROOT / "modules" / "quant"


def _install_nautilus_stubs(monkeypatch):
    """Install lightweight nautilus_trader module stubs so strategy_base & cfd_swap can run in unit tests."""
    nt_pkg = types.ModuleType("nautilus_trader")
    nt_pkg.__path__ = []
    nt_model = types.ModuleType("nautilus_trader.model")
    nt_model.StrategyId = lambda s: s
    nt_model.OrderSide = SimpleNamespace(BUY="BUY", SELL="SELL")
    nt_model.OrderType = SimpleNamespace(MARKET="MARKET", LIMIT="LIMIT", STOP_MARKET="STOP_MARKET")
    nt_model.TriggerType = SimpleNamespace(LAST_PRICE="LAST_PRICE", MARK_PRICE="MARK_PRICE", INDEX_PRICE="INDEX_PRICE")

    class _Currency:
        def __init__(self, code):
            self.code = str(code)

        @classmethod
        def from_str(cls, code):
            return cls(code)

        def __str__(self):
            return self.code

    class _Money:
        def __init__(self, amount, currency):
            self.amount = Decimal(str(amount))
            self.currency = currency

        def as_double(self):
            return float(self.amount)

        def as_decimal(self):
            return self.amount

    nt_model.Currency = _Currency
    nt_model.Money = _Money

    nt_trading = types.ModuleType("nautilus_trader.trading")
    nt_trading.__path__ = []

    class _BaseStrategy:
        def __init__(self, _cfg=None):
            self.strategy_id = "TALYX-001"

        def subscribe_bars(self, bar_type, *args, **kwargs):
            return bar_type

        def submit_order(self, order, *args, **kwargs):
            self._submitted.append((order, kwargs))
            return order

        def modify_order(self, client_order_id, quantity=None, price=None, trigger_price=None, *args, **kwargs):
            self._modified.append((client_order_id, quantity, price, trigger_price))

        @property
        def order_factory(self):
            return self._native_order_factory

    nt_trading.Strategy = _BaseStrategy
    nt_trading.StrategyConfig = lambda **kw: SimpleNamespace(**kw)

    nt_backtest = types.ModuleType("nautilus_trader.backtest")

    class _SimulationModule:
        def __init__(self):
            pass

    nt_backtest.SimulationModule = _SimulationModule

    monkeypatch.setitem(sys.modules, "nautilus_trader", nt_pkg)
    monkeypatch.setitem(sys.modules, "nautilus_trader.model", nt_model)
    monkeypatch.setitem(sys.modules, "nautilus_trader.trading", nt_trading)
    monkeypatch.setitem(sys.modules, "nautilus_trader.backtest", nt_backtest)
    return nt_model


def _make_qmod(run_settings=None):
    def _order_qty(inst, change, held=0.0, *, share_scale=Decimal(1)):
        _ = (held, share_scale)
        step = float(inst.size_increment.as_double()) if getattr(inst, "size_increment", None) is not None else 0.01
        if abs(change) < step:
            return None
        val = round(abs(change), 6)
        return SimpleNamespace(as_double=lambda v=val: v, __float__=lambda self, v=val: v)

    return SimpleNamespace(
        _run_settings=dict(run_settings or {}),
        _strategy=None,
        _rebalances=[],
        _rebalance_continuations={},
        _rebalance_origins={},
        _entry_bar_stops={},
        _delisted_exits={},
        _built={},
        _trade_from=None,
        _skipped=[],
        _accounts={"reportCurrency": "USD", "conversions": []},
        _rates={},
        _index=None,
        _instrument_calendars={},
        _now_ms=lambda: 1_700_000_000_000,
        _period_name=lambda text: text,
        _order_quantity=_order_qty,
        fit_size=lambda free, price, margin, fee: free / (price * 1.01 * (margin + fee)) if free > 0 and price > 0 else 0.0,
        log=lambda *args, **kwargs: None,
        trading_day=lambda ts, timezone="UTC", day_start="00:00": dt.datetime.fromtimestamp(ts / 1e9, tz=dt.UTC).date(),
    )


def _money(val: float):
    return SimpleNamespace(as_double=lambda: float(val), as_decimal=lambda: Decimal(str(val)))


# --------------------------------------------------------------------------- 1. Strategy collaborators
def test_step_orders_rounds_all_order_types_and_brackets(monkeypatch):
    _install_nautilus_stubs(monkeypatch)
    from modules.quant.strategy_helpers.rebalance import _StepOrders

    calls = []
    step_calls = []

    class FakeStrategy:
        def on_step(self, iid, price, is_buy, kind):
            step_calls.append((iid, price, is_buy, kind))
            return round(price, 2)

    class NativeFactory:
        def market(self, *args, **kwargs):
            return ("market", args, kwargs)

        def limit(self, iid, side, qty, price):
            calls.append(("limit", price))
            return price

        def stop_market(self, iid, side, qty, trig):
            calls.append(("stop_market", trig))
            return trig

        def stop_limit(self, iid, side, qty, price, trig):
            calls.append(("stop_limit", price, trig))
            return (price, trig)

        def market_if_touched(self, iid, side, qty, trig):
            calls.append(("mit", trig))
            return trig

        def limit_if_touched(self, iid, side, qty, price, trig):
            calls.append(("lit", price, trig))
            return (price, trig)

        def bracket(self, iid, side, qty, **kwargs):
            calls.append(("bracket", kwargs))
            return kwargs

    factory = _StepOrders(FakeStrategy(), NativeFactory())
    assert factory.market("A", "BUY", 1)[0] == "market"
    assert factory.limit("A", "BUY", 1, 10.129) == 10.13
    assert factory.stop_market("A", "SELL", 1, 9.876) == 9.88
    assert factory.stop_limit("A", "BUY", 1, 10.123, 10.234) == (10.12, 10.23)
    assert factory.market_if_touched("A", "SELL", 1, 11.456) == 11.46
    assert factory.limit_if_touched("A", "BUY", 1, 9.111, 9.222) == (9.11, 9.22)
    res = factory.bracket(
        "A", "BUY", 1,
        entry_order_type="MARKET_IF_TOUCHED",
        entry_price=10.119,
        entry_trigger_price=10.229,
        tp_price=12.349,
        tp_trigger_price=12.339,
        sl_trigger_price=8.999,
    )
    assert res["entry_price"] == 10.12 and res["sl_trigger_price"] == 9.0
    # Entry trigger uses "touch" because entry_order_type ends with IF_TOUCHED; exit legs flip side to SELL (is_buy=False)
    assert ("A", 10.229, True, "touch") in step_calls
    assert ("A", 12.349, False, "limit") in step_calls
    assert ("A", 12.339, False, "touch") in step_calls
    assert ("A", 8.999, False, "stop") in step_calls


def test_staged_rebalance_split_defer_cash_scale_and_resume(monkeypatch):
    _install_nautilus_stubs(monkeypatch)
    from modules.quant.strategy_base import build_strategy_class

    qmod = _make_qmod({"costs": {"feePct": 0.1}})
    TalyxStrategy = build_strategy_class(qmod)

    class Demo(TalyxStrategy):
        def __init__(self):
            super().__init__()
            self.seen_bars = []
            self.seen_data = []

        def on_bar(self, bar):
            self.seen_bars.append(bar)

        def on_data(self, data):
            self.seen_data.append(data)

    strat = Demo()
    strat.instrument_ids = ["AAA.SIM", "BBB.SIM"]
    now_ns = [1_000_000_000]
    alerts = {}
    strat.clock = SimpleNamespace(
        timestamp_ns=lambda: now_ns[0],
        timer_names=lambda: list(alerts.keys()),
        set_time_alert_ns=lambda name, ts, callback, allow_past=False: alerts.__setitem__(name, (ts, callback, allow_past)),
    )
    inst_a = SimpleNamespace(id=SimpleNamespace(venue="SIM"), size_increment=_money(1.0), quote_currency="USD", settlement_currency="USD")
    inst_b = SimpleNamespace(id=SimpleNamespace(venue="SIM"), size_increment=_money(1.0), quote_currency="USD", settlement_currency="USD")
    acct = SimpleNamespace(account_type="CASH", base_currency="USD", balance_free=lambda _c: _money(400.0), balance_total=lambda _c: _money(1000.0))
    positions = {"AAA.SIM": [SimpleNamespace(id="P-A", signed_qty="10.0", ts_opened=0)], "BBB.SIM": []}
    strat.cache = SimpleNamespace(
        instrument=lambda iid: inst_a if iid == "AAA.SIM" else inst_b,
        account_for_venue=lambda _v: acct,
        positions_open=lambda instrument_id=None: positions.get(instrument_id, []) if instrument_id else [],
        quote=lambda _i: None,
        orders_inflight=lambda **_kw: [],
        orders_open=lambda **_kw: [],
        order=lambda _cid: None,
    )
    strat.last_close = lambda _iid: 100.0
    strat.equity = lambda: 1000.0
    strat._submitted = []
    next_oid = [1]

    def fake_market(iid, side, qty, reduce_only=False, tags=None):
        oid = f"O-{next_oid[0]}"
        next_oid[0] += 1
        return SimpleNamespace(client_order_id=oid, instrument_id=iid, side=side, qty=qty.as_double(), reduce_only=reduce_only, tags=tags)

    strat._native_order_factory = SimpleNamespace(market=fake_market)

    # Hold +10 AAA ($1000); target AAA=-0.2 (flip: reduce -10, increase -2), BBB=+0.8 (+8 shares = $800 > free $400)
    orders = strat.rebalance_to({"AAA.SIM": -0.2, "BBB.SIM": 0.8})
    assert len(orders) == 1
    assert orders[0].instrument_id == "AAA.SIM" and orders[0].side == "SELL" and orders[0].qty == 10.0 and orders[0].reduce_only is True
    assert strat._staged_rebalance is not None
    assert len(strat._staged_rebalance["increasing"]) == 2

    # Same timestamp bar is NOT deferred
    bar_same = SimpleNamespace(bar_type=SimpleNamespace(instrument_id="AAA.SIM"), ts_event=now_ns[0], high=101.0, low=99.0)
    strat.on_bar(bar_same)
    assert len(strat.seen_bars) == 1 and not alerts

    # Next day bar IS deferred and schedules 3 timers
    now_ns[0] = 2_000_000_000
    bar_next = SimpleNamespace(bar_type=SimpleNamespace(instrument_id="AAA.SIM"), ts_event=now_ns[0], high=101.0, low=99.0)
    strat.on_bar(bar_next)
    strat.on_data("D-1")
    assert len(strat.seen_bars) == 1 and strat.seen_data == []
    assert len(alerts) == 3

    # Fire open timer -> submits staged increasing legs, cash-scaling BBB buy from 8 shares down to fit $400 free cash
    open_cb = alerts[f"talyx-rebalance-open-{now_ns[0]}"][1]
    open_cb()
    assert strat._rebalance_flushing is True
    bbb_order = next(o for o, _kw in strat._submitted if o.instrument_id == "BBB.SIM")
    assert 3.9 <= bbb_order.qty <= 4.0
    assert bbb_order.client_order_id in qmod._rebalance_continuations
    assert qmod._rebalance_origins[bbb_order.client_order_id] == 1_000_000_000

    # Fire resume timer -> clears continuation tracking and replays deferred on_bar & on_data in order
    resume_cb = alerts[f"talyx-rebalance-resume-{now_ns[0] + 2}"][1]
    resume_cb()
    assert strat._rebalance_flushing is False
    assert qmod._rebalance_continuations == {}
    assert strat.seen_bars == [bar_same, bar_next]
    assert strat.seen_data == ["D-1"]


def test_cfd_multi_position_worst_loser_stop_out_leaves_winner_open(monkeypatch):
    _install_nautilus_stubs(monkeypatch)
    from modules.quant.strategy_base import build_strategy_class

    qmod = _make_qmod({"executionMode": "bars", "leverage": 100, "exchange": {"liquidation": True, "maintenancePct": 50}})
    TalyxStrategy = build_strategy_class(qmod)
    strat = TalyxStrategy()
    strat.instrument_ids = ["EURUSD.MT5", "GBPUSD.MT5"]
    strat.clock = SimpleNamespace(timestamp_ns=lambda: 5_000_000)

    class Cfd:
        def __init__(self, sym):
            self.id = SimpleNamespace(venue="MT5")
            self.quote_currency = "USD"
            self.raw_symbol = sym
            self.info = {"cfd": {"calcMode": 0, "contractSize": 100_000.0, "currencyBase": sym[:3], "currencyProfit": "USD", "currencyMargin": sym[:3]}}

        def make_qty(self, val):
            return val

    eur = Cfd("EURUSD")
    gbp = Cfd("GBPUSD")
    # Pos1 (loser): long 1 lot EURUSD @ 1.1070, bid 1.1000 -> pnl = -700, margin = 1100
    # Pos2 (winner): long 0.5 lot GBPUSD @ 1.2480, bid 1.2500 -> pnl = +100, margin = 625
    # Balance = 1300 -> equity = 1300 - 700 + 100 = 700; total_margin = 1725 -> 700 <= 1725 * 0.5 (862.5) -> stop-out!
    # Closing ONLY loser frees 1100 margin -> remaining_margin = 625 -> 700 > 625 * 0.5 (312.5) -> winner MUST stay open!
    pos_loser = SimpleNamespace(id="EUR-1", signed_qty="100000", avg_px_open=1.1070)
    pos_winner = SimpleNamespace(id="GBP-1", signed_qty="50000", avg_px_open=1.2480)
    resting_limit = SimpleNamespace(client_order_id="LIM-1", tags=["entry:sig"], is_closed=False, position_id=None)

    account = SimpleNamespace(
        base_currency="USD",
        balance_total=lambda _c: _money(1300.0),
        is_margin_account=lambda: True,
        total_maintenance_margin=lambda _c: _money(1725.0),
    )
    strat.cache = SimpleNamespace(
        instrument=lambda iid: eur if iid == "EURUSD.MT5" else gbp,
        positions_open=lambda instrument_id=None: [pos_loser] if instrument_id == "EURUSD.MT5" else [pos_winner],
        account_for_venue=lambda _v: account,
        orders_inflight=lambda **_kw: [],
        orders_open=lambda instrument_id=None, **_kw: [resting_limit] if instrument_id == "EURUSD.MT5" else [],
        order=lambda _cid: None,
        quote=lambda _iid: None,
    )
    strat.last_bid = lambda iid: 1.1000 if iid == "EURUSD.MT5" else 1.2500
    strat.last_ask = lambda iid: 1.1002 if iid == "EURUSD.MT5" else 1.2502
    strat.last_close = lambda iid: strat.last_bid(iid)
    canceled, submitted = [], []
    strat.cancel_order = canceled.append
    strat._submitted = []
    strat._native_order_factory = SimpleNamespace(
        market=lambda iid, side, qty, **_kw: SimpleNamespace(client_order_id=f"LIQ-{iid}", instrument_id=iid, side=side, qty=qty, tags=["exit:liquidation"]),
    )
    strat.submit_order = lambda order, position_id=None: submitted.append((order.instrument_id, order.side, position_id))

    strat._sync_cfd_liquidation()
    assert canceled == ["LIM-1"]
    assert submitted == [("EURUSD.MT5", "SELL", "EUR-1")]
    assert list(strat._inflight_cfd_liq.keys()) == ["EUR-1"]

    # Pruned immediately on fill/cancel/expire/deny/reject
    strat.on_order_canceled(SimpleNamespace(client_order_id="LIQ-EURUSD.MT5"))
    assert strat._inflight_cfd_liq == {}


def test_perpetual_liquidation_sync_and_entry_bar_stop(monkeypatch):
    _install_nautilus_stubs(monkeypatch)
    from modules.quant.strategy_base import build_strategy_class

    qmod = _make_qmod({"exchange": {"liquidation": True, "maintenancePct": 0.5, "stopTrigger": "last", "positionMode": "oneway"}})
    TalyxStrategy = build_strategy_class(qmod)
    strat = TalyxStrategy()
    strat.instrument_ids = ["BTC-PERP.OKX"]
    strat.clock = SimpleNamespace(timestamp_ns=lambda: 10_000_000)

    class CryptoPerpetual:
        def __init__(self):
            self.id = SimpleNamespace(venue="OKX")
            self.quote_currency = "USDT"
            self.settlement_currency = "USDT"
            self.price_increment = SimpleNamespace(as_double=lambda: 0.1, as_decimal=lambda: Decimal("0.1"), __float__=lambda self: 0.1)

        def make_qty(self, val):
            return SimpleNamespace(as_double=lambda: float(val), __float__=lambda self: float(val))

    inst = CryptoPerpetual()
    pos = SimpleNamespace(id="POS-1", signed_qty="1.0", avg_px_open=100.0, ts_opened=10_000_000)
    orders_store = {}
    acct = SimpleNamespace(base_currency="USDT", account_type="MARGIN", balance_total=lambda _c: _money(10.0))
    last_px = [99.0]

    strat.cache = SimpleNamespace(
        instrument=lambda _i: inst,
        account_for_venue=lambda _v: acct,
        positions_open=lambda instrument_id=None: [pos],
        orders_inflight=lambda **_kw: list(orders_store.values()),
        orders_open=lambda **_kw: [],
        order=lambda cid: orders_store.get(cid),
        quote=lambda _i: None,
    )
    strat.last_close = lambda _i: last_px[0]
    strat.on_step = lambda _iid, px, _buy, _kind: round(float(px), 1)
    canceled, submitted = [], []
    strat.cancel_order = canceled.append
    strat._submitted = []
    strat._modified = []
    oid = [0]

    def fake_stop_market(iid, side, qty, trig, **_kw):
        oid[0] += 1
        o = SimpleNamespace(
            client_order_id=f"S-{oid[0]}", instrument_id=iid, side=side, quantity=qty,
            trigger_price=SimpleNamespace(as_double=lambda t=trig: float(t), __float__=lambda self, t=trig: float(t)),
            order_type="STOP_MARKET", is_closed=False, is_reduce_only=True, tags=_kw.get("tags", []),
        )
        orders_store[o.client_order_id] = o
        return o

    def fake_market(iid, side, qty, **_kw):
        oid[0] += 1
        o = SimpleNamespace(
            client_order_id=f"M-{oid[0]}", instrument_id=iid, side=side, quantity=qty,
            order_type="MARKET", is_closed=False, is_reduce_only=True, tags=_kw.get("tags", []),
        )
        orders_store[o.client_order_id] = o
        return o

    strat._native_order_factory = SimpleNamespace(stop_market=fake_stop_market, market=fake_market)
    strat.submit_order = lambda order, **kw: submitted.append((order.order_type, order.side, order.tags, kw))

    # 1. Healthy perpetual places a liquidation STOP_MARKET order at (100 - 10) / 0.995 = 90.45 -> 90.5
    assert strat.liquidation_price("BTC-PERP.OKX") == pytest.approx((100.0 - 10.0) / 0.995)
    strat._sync_liquidation()
    assert len(submitted) == 1 and submitted[0][0] == "STOP_MARKET" and submitted[0][2] == ["exit:liquidation"]

    # 2. Entry-bar stop triggered on opening bar cancels user stop and submits market close recorded in _entry_bar_stops
    user_stop = SimpleNamespace(
        client_order_id="U-STOP-1", instrument_id="BTC-PERP.OKX", side="SELL", quantity=inst.make_qty(1.0),
        trigger_price=SimpleNamespace(as_double=lambda: 98.0), order_type="STOP_MARKET",
        is_closed=False, is_reduce_only=True, tags=["exit:stop"],
    )
    orders_store["U-STOP-1"] = user_stop
    bar = SimpleNamespace(bar_type=SimpleNamespace(instrument_id="BTC-PERP.OKX"), ts_event=10_000_000, high=101.0, low=97.5)
    strat._stop_in_entry_bar(bar)
    assert "U-STOP-1" in canceled
    assert len(qmod._entry_bar_stops) == 1
    assert next(iter(qmod._entry_bar_stops.values())) == (98.0, 10_000_000)

    # 3. Under maintenance (price drops to 89.0 -> equity = 10 + (89-100) = -1 <= 0.445) -> cancels liq stop & submits market close
    orders_store.pop("U-STOP-1", None)
    for k in [cid for cid, o in orders_store.items() if o.order_type == "MARKET"]:
        orders_store.pop(k)
    last_px[0] = 89.0
    strat._sync_liquidation()
    assert any(kind == "MARKET" and tags == ["exit:liquidation"] for kind, _s, tags, _kw in submitted)


def test_sizing_balance_cache_invalidation_and_lifecycle_halted_delisted(monkeypatch):
    _install_nautilus_stubs(monkeypatch)
    from modules.quant.strategy_base import build_strategy_class

    qmod = _make_qmod({"halted": "close", "costs": {"feePct": 0.0, "commissionPerLot": 10.0}})
    TalyxStrategy = build_strategy_class(qmod)
    strat = TalyxStrategy()
    strat.instrument_ids = ["HALT.SIM", "DEL.SIM"]
    now_ns = [100]
    strat.clock = SimpleNamespace(timestamp_ns=lambda: now_ns[0])

    bal_reads = [0]
    bal_val = [10_000.0]

    def read_bal(_c):
        bal_reads[0] += 1
        return _money(bal_val[0])

    acct = SimpleNamespace(base_currency="USD", account_type="MARGIN", balance_total=read_bal, balance_free=lambda _c: _money(5000.0))

    class Cfd:
        def __init__(self, name):
            self.id = SimpleNamespace(venue="SIM")
            self.quote_currency = "USD"
            self.raw_symbol = name
            self.margin_init = Decimal("0.01")
            self.info = {"cfd": {"contractSize": 100.0, "currencyBase": "XAU", "currencyProfit": "USD", "currencyMargin": "USD"}}

        def make_qty(self, v):
            return v

    inst_h, inst_d = Cfd("HALT"), Cfd("DEL")
    ledger = SimpleNamespace(entries=[])
    strat._ledger = ledger
    pos_h = SimpleNamespace(id="PH", instrument_id="HALT.SIM", signed_qty="10")
    pos_d = SimpleNamespace(id="PD", instrument_id="DEL.SIM", signed_qty="-5")
    orders_by_id = {}
    strat.cache = SimpleNamespace(
        instrument=lambda iid: inst_h if iid == "HALT.SIM" else inst_d,
        account_for_venue=lambda _v: acct,
        positions_open=lambda instrument_id=None: [pos_h, pos_d] if instrument_id is None else [],
        order=lambda cid: orders_by_id.get(cid),
        quote=lambda _i: None,
    )
    strat._submitted = []
    oid = [0]

    def fake_market(iid, side, qty, reduce_only=False, tags=None):
        oid[0] += 1
        o = SimpleNamespace(client_order_id=f"C-{oid[0]}", instrument_id=iid, side=side, qty=qty, reduce_only=reduce_only, tags=tags, is_closed=False)
        orders_by_id[o.client_order_id] = o
        return o

    strat._native_order_factory = SimpleNamespace(market=fake_market)

    # 1. Balance caching + invalidation on _filled() and ledger entry append
    assert strat._balance(inst_h) == 10_000.0
    now_ns[0] = 200
    bal_val[0] = 10_500.0
    assert strat._balance(inst_h) == 10_000.0  # still cached
    assert bal_reads[0] == 1
    strat._filled()
    assert strat._balance(inst_h) == 10_500.0  # invalidated by fill
    assert bal_reads[0] == 2
    now_ns[0] = 300
    bal_val[0] = 10_490.0
    ledger.entries.append({"kind": "swap", "amount": 10.0})
    assert strat._balance(inst_h) == 10_490.0  # invalidated by ledger change
    assert bal_reads[0] == 3

    # 2. Affordable accounts for CFD per-lot commission
    aff = strat.affordable("HALT.SIM", 2000.0)
    assert aff == pytest.approx(5000.0 / (2000.0 * 1.01 * 0.01 + 10.0 / 100.0))

    # 3. Lifecycle halted & delisted closes
    prices = SimpleNamespace(
        ended=lambda name: 0 if name == "DEL.SIM" else None,
        by={"DEL.SIM": {"known": [150], "times": [140]}},
        halted_at=lambda name, ts: name == "HALT.SIM" and ts == 300,
    )
    halted_set = set()
    strat._halted = (prices, halted_set)
    strat._close_delisted()
    strat._close_halted()
    assert len(strat._submitted) == 2
    assert strat._submitted[0][0].tags == ["exit:delisted"] and strat._submitted[0][0].side == "BUY"
    assert qmod._delisted_exits[strat._submitted[0][0].client_order_id] == 140
    assert strat._submitted[1][0].tags == ["exit:halted"] and strat._submitted[1][0].side == "SELL"
    assert strat._submitted[1][0].client_order_id in halted_set


# --------------------------------------------------------------------------- 2. Strict CFD execution mode dispatch
def test_strict_cfd_execution_mode_dispatch_no_silent_fallback():
    from modules.quant.native.cfd_execution import (
        CFD_EXECUTION_MODES,
        dispatch_cfd_execution_mode,
        resolve_cfd_execution_mode,
    )

    assert CFD_EXECUTION_MODES == ("ticks", "m1", "bars")
    assert resolve_cfd_execution_mode("ticks", quote_files={"EURUSD.MT5": ["a.parquet"]}) == "ticks"
    assert resolve_cfd_execution_mode("m1", m1_bars_path="m1.parquet") == "m1"
    assert resolve_cfd_execution_mode("m1", has_m1_bars=True) == "m1"
    assert resolve_cfd_execution_mode("bars") == "bars"

    # Auto inference priority: ticks > m1 > bars
    assert resolve_cfd_execution_mode(None, quote_files={"A": ["a.parquet"]}, m1_bars_path="m1.parquet", has_bar_execution=True) == "ticks"
    assert resolve_cfd_execution_mode(None, m1_bars_path="m1.parquet", has_bar_execution=True) == "m1"
    assert resolve_cfd_execution_mode(None, has_bar_execution=True) == "bars"

    # NO silent fallback when an explicit mode lacks its required data!
    with pytest.raises(ValueError, match="Real ticks CFD execution requires quote tick data"):
        resolve_cfd_execution_mode("ticks", quote_files={}, m1_bars_path="m1.parquet", has_bar_execution=True)
    with pytest.raises(ValueError, match="1-minute OHLC execution requires 1-minute bar data"):
        resolve_cfd_execution_mode("m1", quote_files={"A": ["a.parquet"]}, m1_bars_path=None, has_m1_bars=False, has_bar_execution=True)
    with pytest.raises(ValueError, match="Unsupported CFD execution mode"):
        resolve_cfd_execution_mode("coarse", has_bar_execution=True)

    called = []
    out = dispatch_cfd_execution_mode(
        "bars",
        on_ticks=lambda: called.append("ticks"),
        on_m1=lambda: called.append("m1"),
        on_bars=lambda: called.append("bars") or "BARS_OK",
    )
    assert out == "BARS_OK" and called == ["bars"]


def test_strategy_research_execute_stream_strict_cfd_modes(monkeypatch):
    from modules.quant.native import strategy_research as sr

    empty_frame = pd.DataFrame(columns=["instrument", "barType", "ts_event", "ts_init", "open", "high", "low", "close", "volume"])
    cfd_config = {"instruments": [{"id": "EURUSD.MT5", "type": "cfd"}], "venues": [{"name": "MT5", "barExecution": True}]}
    dummy_engine = SimpleNamespace()
    monkeypatch.setattr(sr, "_StreamFeeder", lambda *args, **kwargs: SimpleNamespace())

    with pytest.raises(ValueError, match="Real ticks CFD execution requires quote tick data"):
        sr._execute_stream(
            dummy_engine, cfd_config,
            {"runSettings": {"executionMode": "ticks"}, "m1BarsPath": "ignored.parquet"},
            empty_frame, None, {}, lambda _m: None, SimpleNamespace(), SimpleNamespace(),
        )

    with pytest.raises(ValueError, match="1-minute OHLC execution requires 1-minute bar data"):
        sr._execute_stream(
            dummy_engine, cfd_config,
            {"runSettings": {"executionMode": "m1"}},
            empty_frame, None, {}, lambda _m: None, SimpleNamespace(), SimpleNamespace(),
        )

    with pytest.raises(ValueError, match="Unsupported CFD execution mode"):
        sr._execute_stream(
            dummy_engine, cfd_config,
            {"runSettings": {"executionMode": "bogus"}},
            empty_frame, None, {}, lambda _m: None, SimpleNamespace(), SimpleNamespace(),
        )

    bars_calls = []
    monkeypatch.setattr(sr, "_run_bars_streaming", lambda *args, **kwargs: bars_calls.append(kwargs))
    assert sr._execute_stream(
        dummy_engine, cfd_config,
        {"runSettings": {"executionMode": "bars"}},
        empty_frame, None, {}, lambda _m: None, SimpleNamespace(), SimpleNamespace(),
    ) is True
    assert bars_calls == [{"synthesize_cfd_ask": True}]


# --------------------------------------------------------------------------- 3. CALC_CFDINDEX & 4. USD 2-leg triangulation
def test_calc_cfdindex_explicit_vs_unlabeled_tick_value_and_triangulation():
    from modules.quant.native.cfd_execution import (
        CALC_CFDINDEX,
        calc_margin,
        effective_nautilus_margin_init,
    )

    fx = {"EURUSD": 1.10, "USDJPY": 150.0, "GBPUSD": 1.25}
    # Explicit JPY tickValueCurrency on EUR account -> 2-leg triangulation JPY -> USD -> EUR
    spec_jpy_tv = {
        "calcMode": CALC_CFDINDEX,
        "contractSize": 1.0,
        "tickSize": 0.01,
        "tickValue": 1.50,  # 150 JPY per 1.0 index point = 1.0 USD per point
        "tickValueCurrency": "JPY",
        "currencyProfit": "USD",
        "currencyMargin": "USD",
        "marginRate": 0.05,
    }
    # 2 lots * 5000 * (1.50 / 0.01) * 0.05 = 75,000 JPY -> / 150 = 500 USD -> / 1.10 = 454.545454... EUR
    margin_eur = calc_margin(spec_jpy_tv, 2.0, 5000.0, leverage=100.0, account_currency="EUR", fx_rates=fx)
    assert margin_eur == pytest.approx(500.0 / 1.10, rel=1e-9)
    assert effective_nautilus_margin_init(spec_jpy_tv, 5000.0, leverage=100.0, account_currency="EUR", fx_rates=fx) == Decimal("0.05000000")

    # Without tickValueCurrency: ignores unlabeled tickValue and uses contractSize * price * marginRate in currencyProfit
    spec_unlabeled = {
        "calcMode": CALC_CFDINDEX,
        "contractSize": 10.0,
        "tickSize": 0.01,
        "tickValue": 999.0,  # intentionally bogus unlabeled value that MUST NOT be trusted
        "currencyProfit": "GBP",
        "currencyMargin": "GBP",
        "marginRate": 0.10,
    }
    # 1 lot * 10 * 8000 * 0.10 = 8,000 GBP -> * 1.25 = 10,000 USD -> * 150 = 1,500,000 JPY
    assert calc_margin(spec_unlabeled, 1.0, 8000.0, account_currency="JPY", fx_rates=fx) == pytest.approx(1_500_000.0, rel=1e-9)
    assert effective_nautilus_margin_init(spec_unlabeled, 8000.0, account_currency="JPY", fx_rates=fx) == Decimal("0.10000000")


def test_fx_usd_two_leg_triangulation_and_load_fx_rates(tmp_path):
    from modules.quant.native.cfd_fx import fx_convert, fx_rate, load_fx_rates

    rates = {"EURUSD.m": 1.10, "USDJPY.m": 150.0, "GBPUSD": 1.25, "USDCHF": 0.90}
    # EUR -> USD -> JPY: 1.10 * 150 = 165
    assert fx_rate("EUR", "JPY", rates) == pytest.approx(165.0)
    # JPY -> USD -> EUR: (1/150) * (1/1.10)
    assert fx_rate("JPY", "EUR", rates) == pytest.approx(1.0 / 165.0)
    # CHF -> USD -> JPY: (1/0.90) * 150
    assert fx_rate("CHF", "JPY", rates) == pytest.approx(150.0 / 0.90)
    # EUR -> USD -> GBP: 1.10 / 1.25
    assert fx_convert(1000.0, "EUR", "GBP", rates) == pytest.approx(1000.0 * 1.10 / 1.25)

    # Direct pair takes precedence over USD triangulation when present
    assert fx_rate("EUR", "JPY", {**rates, "EURJPY": 168.5}) == pytest.approx(168.5)

    with pytest.raises(ValueError, match="Missing cross-currency conversion pair"):
        fx_rate("EUR", "AUD", rates)
    with pytest.raises(ValueError, match="Invalid FX rate"):
        fx_rate("EUR", "USD", {"EURUSD": 0.0})

    fx_path = tmp_path / "fx.parquet"
    pq.write_table(
        pa.table({
            "symbol": ["EURUSD", "EURUSD"],
            "ts_ns": pa.array([200, 100], type=pa.int64()),
            "rate": pa.array([1.12, 1.08], type=pa.float64()),
        }),
        fx_path,
    )
    series, static, pairs = load_fx_rates({
        "path": str(fx_path),
        "first": {"USDJPY": 149.0},
        "latest": {"USDJPY": 151.0},
        "pairs": [{"symbol": "EURUSD", "base": "EUR", "quote": "USD"}],
        "GBPUSD": 1.26,
    })
    assert list(series["EURUSD"][0]) == [100, 200]
    assert static["EURUSD"] == pytest.approx(1.08)
    assert static["USDJPY"] == pytest.approx(149.0)
    assert static["GBPUSD"] == pytest.approx(1.26)
    assert pairs == [{"symbol": "EURUSD", "base": "EUR", "quote": "USD"}]


# --------------------------------------------------------------------------- 5. NETTING swap dedup
def test_netting_swap_dedup_reopened_position_and_rollover3days(monkeypatch):
    _install_nautilus_stubs(monkeypatch)
    from modules.quant.native.cfd_execution import SWAP_POINTS, cfd_nightly_swap_module

    def _ns(iso_str: str) -> int:
        return int(dt.datetime.fromisoformat(iso_str).replace(tzinfo=dt.UTC).timestamp() * 1_000_000_000)

    eur_spec = {
        "contractSize": 100_000.0,
        "point": 0.00001,
        "currencyBase": "EUR",
        "currencyProfit": "USD",
        "currencyMargin": "EUR",
        "swapMode": SWAP_POINTS,
        "swapLong": -1.0,  # -$1.00 per lot per night
        "swapShort": 0.5,
        "swapRollover3Days": 3,  # Wednesday = 3x
    }
    ledger = SimpleNamespace(entries=[])
    mod = cfd_nightly_swap_module(
        {"EURUSD.MT5": eur_spec},
        {"EURUSD.MT5": ("UTC", "00:00")},
        "USD",
        ledger,
        price_lookup=lambda _name, _ts: 1.10,
    )

    # First tick initializes rollover watermark (Mon 2024-05-06 10:00Z -> next rollover Tue 00:00Z)
    pos_open_mon = SimpleNamespace(id="EURUSD.MT5-TALYX-001", instrument_id="EURUSD.MT5", signed_qty=100_000.0, avg_px_open=1.10, ts_opened=_ns("2024-05-06T10:00:00"))
    assert mod.process(_ns("2024-05-06T10:00:00"), SimpleNamespace(positions=[pos_open_mon])) is None

    # Intraday tick before midnight -> 0
    assert mod.process(_ns("2024-05-06T23:59:59"), SimpleNamespace(positions=[pos_open_mon])) is None

    # Cross Tue 00:00Z rollover -> 1 night (-$1.00)
    res_tue = mod.process(_ns("2024-05-07T00:00:00"), SimpleNamespace(positions=[pos_open_mon]))
    assert len(res_tue) == 1 and res_tue[0].as_double() == pytest.approx(-1.0)
    assert len(ledger.entries) == 1 and ledger.entries[-1]["nights"] == 1

    # Duplicate tick later on Tuesday -> deduped (0)
    assert mod.process(_ns("2024-05-07T06:00:00"), SimpleNamespace(positions=[pos_open_mon])) is None

    # NETTING close & reopen with SAME position.id on Wednesday 10:00Z (different ts_opened!)
    pos_reopen_wed = SimpleNamespace(id="EURUSD.MT5-TALYX-001", instrument_id="EURUSD.MT5", signed_qty=100_000.0, avg_px_open=1.11, ts_opened=_ns("2024-05-08T10:00:00"))
    # Cross Thu 00:00Z (Wednesday night = 3x rollover!) -> must charge 3 nights (-$3.00) and prune stale Mon key
    res_thu = mod.process(_ns("2024-05-09T00:00:00"), SimpleNamespace(positions=[pos_reopen_wed]))
    assert len(res_thu) == 1 and res_thu[0].as_double() == pytest.approx(-3.0)
    assert ledger.entries[-1]["nights"] == 3 and ledger.entries[-1]["ts_opened"] == pos_reopen_wed.ts_opened
    assert list(mod._position_days.keys()) == [("EURUSD.MT5-TALYX-001", pos_reopen_wed.ts_opened)]

    # Cross weekend (Fri 2024-05-10 -> Mon 2024-05-13): Thu night (1) + Fri night (1) = 2 nights (Sat/Sun skipped)
    res_mon = mod.process(_ns("2024-05-13T00:00:00"), SimpleNamespace(positions=[pos_reopen_wed]))
    assert len(res_mon) == 1 and res_mon[0].as_double() == pytest.approx(-2.0)

    # Rejected outcome acknowledgement + reset
    mod.acknowledge([SimpleNamespace(applied=False, error="insufficient")])
    assert ledger.entries[-1]["kind"] == "rejected" and ledger.entries[-1]["error"] == "insufficient"
    mod.reset()
    assert mod._position_days == {} and mod._min_next_ns is None


# --------------------------------------------------------------------------- 6. Facade exports & isolated subprocess import parity
def test_cfd_facade_exports_and_worker_subprocess_imports(tmp_path):
    from modules.quant.native import cfd_execution as ce

    assert not hasattr(ce, "cfd_swap_module")
    for expected in (
        "CALC_FOREX", "CALC_CFDINDEX", "CALC_CFDLEVERAGE", "SWAP_POINTS", "SWAP_REOPEN_BID",
        "round_lots", "lots_to_units", "units_to_lots", "unit_size_precision",
        "find_fx_pair", "fx_rate", "fx_convert", "parse_fx_pair_currencies", "build_fx_instrument", "load_fx_rates",
        "calc_margin", "calc_margin_per_lot", "effective_nautilus_margin_init", "fallback_nautilus_margin_init",
        "build_cfd_instrument", "cfd_fee_model", "cfd_fill_model", "cfd_m1_fill_model",
        "fast_dec128_16", "QuoteWranglerCache", "iter_wrangled_quote_chunks", "matching_row_groups",
        "index_quote_files", "overlapping_quote_rows", "iter_indexed_quote_batches", "iter_quote_parquet_batches",
        "synthesize_m1_quotes", "freeze_quote_file", "resolve_cfd_execution_mode", "dispatch_cfd_execution_mode",
        "mql5_weekday", "rollover_nights", "calc_swap_per_night", "calc_swap", "cfd_nightly_swap_module",
    ):
        assert hasattr(ce, expected), f"Missing facade export {expected}"

    # Verify worker-process sys.path import layout WITHOUT PYTHONPATH
    code = (
        "import sys; "
        f"sys.path.insert(0, {str(QUANT_DIR)!r}); "
        "import strategy_base; "
        "from strategy_helpers import sizing, rebalance, liquidation, lifecycle; "
        "from native import cfd_execution, cfd_specs, cfd_fx, cfd_quotes, cfd_swap; "
        "assert hasattr(strategy_base, 'build_strategy_class'); "
        "assert hasattr(strategy_base, '_StepOrders'); "
        "assert hasattr(strategy_base, '_rebalance_to'); "
        "assert cfd_execution.fx_rate('EUR', 'JPY', {'EURUSD': 1.1, 'USDJPY': 150.0}) == 165.0; "
        "print('WORKER_IMPORT_OK')"
    )
    clean_env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "TEMP", "TMP", "PATH", "COMSPEC", "PATHEXT") if k in os.environ}
    proc = subprocess.run([sys.executable, "-B", "-c", code], cwd=str(tmp_path), env=clean_env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"stderr: {proc.stderr}"
    assert "WORKER_IMPORT_OK" in proc.stdout
