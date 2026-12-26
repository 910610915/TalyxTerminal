"""Round 2 Stage 1 + Stage 2 end-to-end regression suite against the real compiled Rust `.pyd`.

Exercises the live compiled `_talyx_quant_engine` extension (zero mocking of core logic) across:
- Stage 1 core accounting/rounding/matching: full-close dust (`32.648`/`32.615`/`32.0`), TrailingStop
  monotonic/pullback without lookahead, MarginWallet dividend & reverse-split, fractional CFD split &
  hedged SL, OCO partial fill, bracket partial fill + StopLimit SL, Tick/OHLC limit/PostOnly/IOC,
  `modify_order`, hedged `check_affordability`, 1x HK buy stamp duty, multi-calendar margin interest
  dedup, HK dual-counter USD ETF stamp duty, MT5 `half_spread_abs` sentinel (`0.0` vs unset `None`/`NaN`).
- Stage 2 tick/intrabar/magnifier/WF: `intrabar="tick"` open-at-end conservation & `exit_at_end` real
  quote & interleaved mid-bar funding (both `intrabar="tick"` and `intrabar="magnifier"`), multi-symbol
  magnifier missing sub-bars OHLC fallback, Parquet `"timestamp"` s/ms/us/ns scaling & null rejection,
  pure-tick `mark_events`/`index_events`, factor-only ETF corporate actions (`dividend_factor`),
  base-currency MT5 CFD `margin_fx_cache` live refresh, implicit UTC day-roll & 00:00 timer ordering,
  WF `PortfolioSnapshot` (`peak_bar_equity`, `intradayMaxDrawdown`), restore-before-`on_start` + warmup
  isolation, timer clearing between WF segments, and `run_continuous_segments` equity tail.
- Locked Decision D-05: 23/23 streaming vs batch indicator parity, flat RSI == 50.0, EMA warmup NaN,
  unified `ctx.indicators` & `ctx.indicator_row()` in tick mode, causal `ctx.signals` in tick mode,
  `ctx.funding_rate()` dict support, and CN/HK odd-lot protective stop/limit/OCO orders.
- Locked Decision D-06: `list_active_positions()` full cost/tag/bar fields, `ctx.broker.modify_position`,
  `ctx.broker.order()` (active + terminal + `reject_reason`, including streaming sink), `bracket`
  trailing stops (`trail_offset`/`trail_pct`), and mode-invariant `ctx.portfolio.positions() -> list`.
"""
from __future__ import annotations

import math
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from modules.quant.native.strategy_engine import native_bridge
from modules.quant.native.strategy_engine.indicators import SUPPORTED_INDICATORS, IndicatorRegistry
from modules.quant.native.strategy_engine.market_data import build_market_data
from modules.quant.native.strategy_engine.rules import cfd_spec_from_terms
from modules.quant.native.strategy_engine.runtime import RustClockEngine
from modules.quant.native.strategy_engine.sweep import run_tick_mmap_sweep
from modules.quant.native.strategy_engine.types import (
    CorporateAction,
    EngineConfig,
    FundingEvent,
    InstrumentSpec,
    OrderStatus,
    OrderType,
    Position,
    PositionSide,
)

DAY_NS = 86_400_000_000_000
SEC_NS = 1_000_000_000
BASE_TS_NS = int(datetime(2025, 1, 2, 0, 0, tzinfo=UTC).timestamp()) * 1_000_000_000


def _ca(
    ex_date: str,
    *,
    symbol_idx: int = 0,
    split_ratio: float = 1.0,
    cash_dividend: float = 0.0,
    dividend_factor: float = 1.0,
    source: str = "test",
) -> CorporateAction:
    d = date.fromisoformat(ex_date)
    ex_ns = int(datetime(d.year, d.month, d.day, 0, 0, tzinfo=UTC).timestamp()) * 1_000_000_000
    return CorporateAction(
        symbol_idx=symbol_idx,
        ex_date=ex_date,
        ex_session_id=d.toordinal(),
        ex_time_ns=ex_ns,
        split_ratio=split_ratio,
        cash_dividend=cash_dividend,
        dividend_factor=dividend_factor,
        source=source,
    )


def _bar_rows(
    n: int,
    *,
    start_ns: int = BASE_TS_NS,
    step_ns: int = DAY_NS,
    o: list[float] | None = None,
    h: list[float] | None = None,
    lo: list[float] | None = None,
    c: list[float] | None = None,
    v: list[float] | None = None,
) -> list[dict[str, Any]]:
    rows = []
    for i in range(n):
        t_open = start_ns + i * step_ns
        t_close = t_open + step_ns
        co = 100.0 if o is None else o[i]
        ch = (co + 2.0) if h is None else h[i]
        cl = (co - 2.0) if lo is None else lo[i]
        cc = co if c is None else c[i]
        cv = 10_000.0 if v is None else v[i]
        rows.append(
            {
                "open_time_ns": t_open,
                "close_time_ns": t_close,
                "open": co,
                "high": ch,
                "low": cl,
                "close": cc,
                "volume": cv,
            }
        )
    return rows


def _make_md(specs: list[InstrumentSpec], sym_rows: list[list[dict[str, Any]]], **kwargs: Any) -> Any:
    """Build a MarketData matrix from per-symbol row lists (supports aligned or staggered timestamps)."""
    n_sym = len(specs)
    slots = sorted({(int(r["open_time_ns"]), int(r["close_time_ns"])) for rows in sym_rows for r in rows})
    slot_idx = {slot: i for i, slot in enumerate(slots)}
    n_bars = len(slots)
    open_ns = np.array([s[0] for s in slots], dtype=np.int64)
    close_ns = np.array([s[1] for s in slots], dtype=np.int64)
    ro = np.full((n_bars, n_sym), np.nan, dtype=np.float64)
    rh = np.full((n_bars, n_sym), np.nan, dtype=np.float64)
    rl = np.full((n_bars, n_sym), np.nan, dtype=np.float64)
    rc = np.full((n_bars, n_sym), np.nan, dtype=np.float64)
    rv = np.full((n_bars, n_sym), np.nan, dtype=np.float64)
    for s_idx, rows in enumerate(sym_rows):
        for r in rows:
            t = slot_idx[(int(r["open_time_ns"]), int(r["close_time_ns"]))]
            ro[t, s_idx] = float(r["open"])
            rh[t, s_idx] = float(r["high"])
            rl[t, s_idx] = float(r["low"])
            rc[t, s_idx] = float(r["close"])
            rv[t, s_idx] = float(r["volume"])
    return build_market_data(
        specs=specs,
        open_times_ns=open_ns,
        close_times_ns=close_ns,
        raw_open=ro,
        raw_high=rh,
        raw_low=rl,
        raw_close=rc,
        raw_volume=rv,
        **kwargs,
    )


def _us_spec(symbol: str = "AAPL", **overrides: Any) -> InstrumentSpec:
    kw: dict[str, Any] = {
        "symbol": symbol,
        "instrument_id": f"US:{symbol}",
        "market": "US",
        "asset_class": "equity",
        "currency": "USD",
        "timezone": "UTC",
        "day_start": "00:00",
        "calendar_id": "US",
        "min_qty": 1.0,
        "qty_step": 1.0,
        "price_tick": 0.01,
        "contract_multiplier": 1.0,
        "leverage": 1.0,
        "commission_rate": 0.0,
        "commission_min": 0.0,
        "half_spread_bps": 0.0,
        "half_spread_abs": 0.0,
        "slippage_bps": 0.0,
    }
    kw.update(overrides)
    return InstrumentSpec(**kw)


def _perp_spec(symbol: str = "BTCUSDT", **overrides: Any) -> InstrumentSpec:
    kw: dict[str, Any] = {
        "symbol": symbol,
        "instrument_id": f"CRYPTO_PERP:{symbol}",
        "market": "CRYPTO_PERP",
        "asset_class": "crypto",
        "currency": "USDT",
        "timezone": "UTC",
        "day_start": "00:00",
        "calendar_id": "24_7",
        "min_qty": 0.01,
        "qty_step": 0.01,
        "price_tick": 0.01,
        "contract_multiplier": 1.0,
        "leverage": 10.0,
        "maintenance_margin_rate": 0.05,
        "maker_fee": 0.0,
        "taker_fee": 0.0,
        "half_spread_bps": 0.0,
        "half_spread_abs": 0.0,
        "slippage_bps": 0.0,
    }
    kw.update(overrides)
    return InstrumentSpec(**kw)


def _cfd_gold_spec(**overrides: Any) -> InstrumentSpec:
    kw: dict[str, Any] = {
        "symbol": "XAUUSD",
        "instrument_id": "MT5_CFD:XAUUSD",
        "market": "MT5_CFD",
        "asset_class": "cfd",
        "currency": "USD",
        "timezone": "UTC",
        "day_start": "00:00",
        "calendar_id": "FX_24_5",
        "min_qty": 0.01,
        "qty_step": 0.01,
        "price_tick": 0.01,
        "contract_multiplier": 100.0,
        "leverage": 20.0,
        "maintenance_margin_rate": 0.025,
        "half_spread_abs": 0.0,
        "cfd_point": 0.01,
        "cfd_calc_mode": 4,
        "cfd_margin_rate": 0.05,
        "cfd_margin_hedged": 50.0,
        "cfd_currency_profit": "USD",
        "cfd_currency_margin": "USD",
        "cfd_currency_base": "XAU",
        "cfd_swap_enabled": False,
    }
    kw.update(overrides)
    return InstrumentSpec(**kw)


# ── 1. Stage 1 Core Fixes End-to-End Through Compiled `.pyd` ──────────────────


def test_stage1_full_close_dust_and_mt5_spread_sentinel() -> None:
    """Verify full-close dust (32.648/32.615/32.0 -> 0.0) and MT5 half_spread_abs=0.0 vs None sentinel."""
    # A) 32.648 / 32.615 / 32.0 exact zero-dust close on fractional qty_step=0.01
    for target_qty in (32.648, 32.615, 32.0):
        sp = _perp_spec(min_qty=0.001, qty_step=0.001)
        md = _make_md([sp], [_bar_rows(3, o=[100.0, 100.0, 100.0], c=[100.0, 100.0, 100.0])])

        class _DustStrat:
            def on_bar(self, ctx: Any, bar: Any) -> None:
                if bar.bar_idx == 0:
                    ctx.broker.buy("BTCUSDT", target_qty)
                elif bar.bar_idx == 1:
                    pos = ctx.portfolio.position("BTCUSDT")
                    ctx.broker.close("BTCUSDT")
                    assert pos.qty > 0.0

        cfg = EngineConfig(initial_capital=100_000.0, currency="USDT", max_position=10.0)
        eng = RustClockEngine(md, _DustStrat(), cfg)
        res = eng.run()
        assert len(res.trades) == 1
        assert res.trades[0].exit_time_ns is not None
        assert res.trades[0].qty == pytest.approx(round(target_qty, 3), abs=1e-9)
        assert eng.position_qty(0) == 0.0

    # B) MT5 half_spread_abs sentinel: explicit 0.0 is authoritative, None/NaN falls back to cfd_spread_points
    terms_cfd = {
        "contractSize": 100.0,
        "point": 0.01,
        "tickSize": 0.01,
        "volumeMin": 0.01,
        "volumeStep": 0.01,
        "spread": 40.0,  # 0.40 full spread -> 0.20 half spread
        "marginRate": 0.05,
        "calcMode": "cfd",
        "chartMode": "bid",
        "currencyProfit": "USD",
        "currencyMargin": "USD",
    }
    sp_zero = cfd_spec_from_terms("XAUUSD", terms_cfd, half_spread_abs=0.0, swap_enabled=False)
    sp_default = cfd_spec_from_terms("XAUUSD", terms_cfd, half_spread_abs=None, swap_enabled=False)
    sp_none = _cfd_gold_spec(half_spread_abs=None, cfd_spread_points=40.0)
    assert sp_zero.half_spread_abs == 0.0
    assert sp_default.half_spread_abs == pytest.approx(0.20)

    for sp_case, expected_buy_px in ((sp_zero, 2000.0), (sp_default, 2000.40), (sp_none, 2000.40)):
        md = _make_md([sp_case], [_bar_rows(2, o=[2000.0, 2000.0], h=[2005.0, 2005.0], lo=[1995.0, 1995.0], c=[2000.0, 2000.0])])

        class _BuyOnce:
            def on_bar(self, ctx: Any, bar: Any) -> None:
                if bar.bar_idx == 0:
                    ctx.broker.buy("XAUUSD", 0.1)

        res = RustClockEngine(md, _BuyOnce(), EngineConfig(initial_capital=100_000.0, currency="USD", max_position=10.0)).run()
        assert len(res.fills) == 1
        assert res.fills[0].price == pytest.approx(expected_buy_px, abs=1e-9)


def test_stage1_trailing_stop_margin_wallet_ca_cfd_split_and_oco_bracket() -> None:
    """Verify TrailingStop no lookahead, MarginWallet CA, fractional CFD split/hedged SL, OCO & bracket partial fills."""
    # 1) TrailingStop monotonic without intrabar lookahead:
    # Bar 1: open=100, low=94, high=110, close=105. Long 10 shares with trailing offset=5.0.
    # Starting from open=100, adverse leg goes 100 -> 94 (hits initial stop 95!), must fill at 95 (NOT 105 from lookahead high=110!).
    sp = _us_spec()
    md = _make_md(
        [sp],
        [
            _bar_rows(
                3,
                o=[100.0, 100.0, 105.0],
                h=[101.0, 110.0, 106.0],
                lo=[99.0, 94.0, 104.0],
                c=[100.0, 105.0, 105.0],
            )
        ],
    )

    class _TrailStrat:
        def on_bar(self, ctx: Any, bar: Any) -> None:
            if bar.bar_idx == 0:
                ctx.broker.bracket("AAPL", "buy", 10.0, trail_offset=5.0)

    res = RustClockEngine(md, _TrailStrat(), EngineConfig(initial_capital=100_000.0)).run()
    assert len(res.fills) == 2
    assert res.fills[1].price == pytest.approx(95.0, abs=1e-9)

    # 2) MarginWallet cash dividend & reverse-split cash-in-lieu conservation
    sp_cfd = _cfd_gold_spec(contract_multiplier=1.0, min_qty=1.0, qty_step=1.0)
    ca_div = _ca("2025-01-04", split_ratio=1.0, cash_dividend=5.0)
    ca_rev = _ca("2025-01-05", split_ratio=0.5, cash_dividend=0.0)
    md_ca = _make_md(
        [sp_cfd],
        [
            _bar_rows(
                5,
                o=[100.0, 100.0, 95.0, 190.0, 190.0],
                h=[101.0, 101.0, 96.0, 191.0, 191.0],
                lo=[99.0, 99.0, 94.0, 189.0, 189.0],
                c=[100.0, 100.0, 95.0, 190.0, 190.0],
            )
        ],
        corporate_actions=[[ca_div, ca_rev]],
    )

    class _Hold3:
        def on_bar(self, ctx: Any, bar: Any) -> None:
            if bar.bar_idx == 0:
                ctx.broker.buy("XAUUSD", 3.0)

    res_ca = RustClockEngine(
        md_ca, _Hold3(), EngineConfig(initial_capital=10_000.0, currency="USD", max_position=10.0)
    ).run()
    # Entry 3 @ 100. Day 2 dividend $5 -> +$15 cash, price drops to 95 (avg_entry stays 100, unrealized = 3*(95-100) = -15 -> flat equity 10,000!).
    # Day 3 reverse split 0.5 -> raw 1.5 -> floor 1 share @ avg_entry=200 + 0.5 fractional CIL realized PnL = 0.5*(190-200) = -$5.
    # Remaining 1 share @ 190 vs 200 -> unrealized -$10. Total PnL = +15 - 5 - 10 = 0!
    assert res_ca.final_equity == pytest.approx(10_000.0, abs=1e-6)
    assert sum(t.pnl for t in res_ca.trades) == pytest.approx(0.0, abs=1e-6)

    # 3) Fractional CFD 2:1 split + hedged TICKET SL adjusted against each leg's OWN qty
    sp_h = _cfd_gold_spec(contract_multiplier=1.0, min_qty=0.01, qty_step=0.01)
    ca_spl = _ca("2025-01-04", split_ratio=2.0, cash_dividend=0.0)
    md_h = _make_md(
        [sp_h],
        [_bar_rows(4, o=[100.0, 100.0, 50.0, 50.0], h=[101.0, 101.0, 51.0, 51.0], lo=[99.0, 99.0, 49.0, 49.0], c=[100.0, 100.0, 50.0, 50.0])],
        corporate_actions=[[ca_spl]],
    )

    class _HedgedStrat:
        def __init__(self) -> None:
            self.sl_qty_after = 0.0

        def on_bar(self, ctx: Any, bar: Any) -> None:
            if bar.bar_idx == 0:
                ctx.broker.bracket("XAUUSD", "buy", 0.25, stop_loss=90.0)
                ctx.broker.bracket("XAUUSD", "sell", 0.10, stop_loss=110.0)
            elif bar.bar_idx == 2:
                oo = ctx.broker.open_orders("XAUUSD")
                long_sl = [o for o in oo if o.side == -1][0]
                short_sl = [o for o in oo if o.side == 1][0]
                assert long_sl.qty == pytest.approx(0.50, abs=1e-9)
                assert short_sl.qty == pytest.approx(0.20, abs=1e-9)
                self.sl_qty_after = long_sl.qty

    st_h = _HedgedStrat()
    RustClockEngine(
        md_h, st_h, EngineConfig(initial_capital=10_000.0, currency="USD", position_mode="ticket", max_position=10.0)
    ).run()
    assert st_h.sl_qty_after == pytest.approx(0.50, abs=1e-9)

    # 4) OCO partial fill resizes sibling + bracket partial entry fill increments single SL/TP + StopLimit SL
    sp_vc = _us_spec(volume_cap_pct=50.0)
    md_vc = _make_md(
        [sp_vc],
        [
            _bar_rows(
                5,
                o=[100.0, 100.0, 100.0, 90.0, 100.0],
                h=[101.0, 101.0, 101.0, 101.0, 101.0],
                lo=[99.0, 99.0, 99.0, 88.0, 99.0],
                c=[100.0, 100.0, 100.0, 90.0, 100.0],
                v=[100.0, 12.0, 12.0, 100.0, 100.0],
            )
        ],
    )

    class _PartialBracket:
        def __init__(self) -> None:
            self.children_after_bar2: list[Any] = []

        def on_bar(self, ctx: Any, bar: Any) -> None:
            if bar.bar_idx == 0:
                # 10 shares with vol cap 50% on vol=12 -> fills 6 on bar 1, 4 on bar 2
                ctx.broker.bracket("AAPL", "buy", 10.0, limit_price=100.5, stop_loss=92.0, stop_limit_price=89.0, take_profit=120.0)
            elif bar.bar_idx == 2:
                self.children_after_bar2 = ctx.broker.open_orders("AAPL")

    pb = _PartialBracket()
    res_pb = RustClockEngine(md_vc, pb, EngineConfig(initial_capital=100_000.0)).run()
    # Exactly 2 children (1 StopLimit SL + 1 TP), both incremented to qty=10 (NOT duplicated!)
    assert len(pb.children_after_bar2) == 2
    assert sorted(o.order_type for o in pb.children_after_bar2) == [OrderType.TAKE_PROFIT, OrderType.STOP_LIMIT]
    assert all(o.qty == pytest.approx(10.0, abs=1e-9) for o in pb.children_after_bar2)
    # Bar 3 triggers StopLimit SL @ 92 with limit @ 89 and closes position cleanly
    assert len(res_pb.trades) == 1 and res_pb.trades[0].exit_time_ns is not None


def test_stage1_postonly_ioc_modify_hedged_affordability_hk_and_multical_interest() -> None:
    """Verify PostOnly/IOC/modify, hedged affordability, 1x HK buy stamp duty, multi-calendar interest, HK dual-counter."""
    # 1) Tick PostOnly crossing rejection, IOC expiry, and modify_order validation
    sp = _perp_spec()
    ts = np.array([BASE_TS_NS + i * 1_000_000 for i in range(4)], dtype=np.int64)
    bids = np.array([100.0, 100.0, 99.0, 98.0], dtype=np.float64)
    asks = np.array([100.5, 100.5, 99.5, 98.5], dtype=np.float64)

    class _TickOrders:
        def __init__(self) -> None:
            self.po_id = 0
            self.ioc_id = 0
            self.lim_id = 0
            self.step = 0

        def on_tick(self, ctx: Any, tick: Any) -> None:
            self.step += 1
            if self.step == 1:
                o_po = ctx.broker.limit("BTCUSDT", "buy", 1.0, 101.0, post_only=True)
                o_ioc = ctx.broker.limit("BTCUSDT", "buy", 1.0, 95.0, tif="IOC")
                o_lim = ctx.broker.limit("BTCUSDT", "buy", 1.0, 95.0)
                assert o_po and o_ioc and o_lim
                self.po_id, self.ioc_id, self.lim_id = o_po.order_id, o_ioc.order_id, o_lim.order_id
            elif self.step == 2:
                po = ctx.broker.order(self.po_id)
                ioc = ctx.broker.order(self.ioc_id)
                assert po is not None and po.status == OrderStatus.REJECTED
                assert po.reject_reason == "post_only_would_cross"
                assert ioc is not None and ioc.status == OrderStatus.EXPIRED
                assert ctx.broker.modify(self.lim_id, limit_price=99.0)

    to = _TickOrders()
    res_to = RustClockEngine(
        None, to, EngineConfig(initial_capital=100_000.0, currency="USDT", event_mode="quotes"), specs=[sp]
    ).run_tick_arrays(ts, bids, asks)
    assert any(o.order_id == to.lim_id and o.status == OrderStatus.FILLED for o in res_to.orders)

    # 2) Hedged check_affordability allows opposite-side hedge near IM cap (MT5 ticket hedging)
    sp_h = _cfd_gold_spec(contract_multiplier=1.0, leverage=10.0, cfd_margin_rate=0.10, cfd_margin_hedged=0.0)
    md_h = _make_md([sp_h], [_bar_rows(3, o=[100.0, 100.0, 100.0], c=[100.0, 100.0, 100.0])])

    class _HedgeAfford:
        def on_bar(self, ctx: Any, bar: Any) -> None:
            if bar.bar_idx == 0:
                ctx.broker.buy("XAUUSD", 95.0)
            elif bar.bar_idx == 1:
                ctx.broker.sell("XAUUSD", 95.0)

    res_ha = RustClockEngine(
        md_h, _HedgeAfford(), EngineConfig(initial_capital=1_000.0, currency="USD", position_mode="ticket", max_position=100.0)
    ).run()
    assert len(res_ha.fills) == 2 and res_ha.fills[1].qty == pytest.approx(95.0, abs=1e-9)

    # 3) 1x HK buy stamp duty affordability + HK dual-counter USD ETF stamp duty (HKD ceil before USD conversion)
    hk_usd = InstrumentSpec(
        symbol="09801.HK",
        instrument_id="HK:09801",
        market="HK",
        asset_class="etf",
        currency="USD",
        timezone="UTC",
        day_start="00:00",
        calendar_id="HK",
        min_qty=100.0,
        qty_step=100.0,
        price_tick=0.01,
        stamp_duty_enabled=True,
        tax_currency="HKD",
        tax_rounding=1.0,
        tax_schedule=(("2023-11-17", None, 0.001, 0.001, 1.0),),
        commission_rate=0.0,
        commission_min=0.0,
    )
    md_hk = _make_md(
        [hk_usd],
        [_bar_rows(2, o=[100.01, 100.01], c=[100.01, 100.01])],
        fx_rates=np.ones((2, 1), dtype=np.float64),
        tax_fx_rates=np.full((2, 1), 1.0 / 7.8, dtype=np.float64),
    )

    class _BuyHk:
        def on_bar(self, ctx: Any, bar: Any) -> None:
            if bar.bar_idx == 0:
                ctx.broker.buy("09801.HK", 100.0)

    res_hk = RustClockEngine(md_hk, _BuyHk(), EngineConfig(initial_capital=20_000.0, currency="USD", shorting="off")).run()
    # $10,001 USD = 78,007.8 HKD -> 0.1% stamp = 78.0078 -> ceil 79 HKD -> 79/7.8 USD!
    assert res_hk.fills[0].tax == pytest.approx(79.0, abs=1e-9)
    assert res_hk.costs["tax"] == pytest.approx(79.0 / 7.8, abs=1e-9)

    # 4) Multi-calendar margin loan interest dedup (staggered HK + US closes on same day charge ONCE)
    sp_hk_m = _us_spec("0700.HK", market="HK", calendar_id="HK", currency="USD", leverage=2.0, margin_interest_rate_annual=0.365)
    sp_us_m = _us_spec("AAPL", market="US", calendar_id="US", currency="USD", leverage=2.0, margin_interest_rate_annual=0.365)
    t_base = BASE_TS_NS
    # Two staggered bars on SAME UTC day: bar 0 HK closes at 08:00, bar 1 US closes at 21:00; next day bar 2
    hk_rows = [
        {"open_time_ns": t_base, "close_time_ns": t_base + 8 * 3600 * 10**9, "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1000.0},
        {"open_time_ns": t_base + DAY_NS, "close_time_ns": t_base + DAY_NS + 8 * 3600 * 10**9, "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1000.0},
    ]
    us_rows = [
        {"open_time_ns": t_base + 14 * 3600 * 10**9, "close_time_ns": t_base + 21 * 3600 * 10**9, "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1000.0},
        {"open_time_ns": t_base + DAY_NS + 14 * 3600 * 10**9, "close_time_ns": t_base + DAY_NS + 21 * 3600 * 10**9, "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1000.0},
    ]
    d0_ord = date(2025, 1, 2).toordinal()
    md_mc = _make_md(
        [sp_hk_m, sp_us_m],
        [hk_rows, us_rows],
        session_calendar=[d0_ord, d0_ord + 1, d0_ord + 2],
    )

    class _BorrowBoth:
        def on_start(self, ctx: Any) -> None:
            ctx.broker.buy("AAPL", 150.0)  # $15,000 on $10,000 cash -> $5,000 margin loan

    res_mc = RustClockEngine(md_mc, _BorrowBoth(), EngineConfig(initial_capital=10_000.0, max_position=2.0)).run()
    mi_entries = [e for e in res_mc.ledger if e.kind == "margin_interest"]
    assert len(mi_entries) >= 1
    # Exactly 1 margin_interest charge per calendar day (never double-charged across staggered HK + US closes!)
    days_charged = [e.time_ns // DAY_NS for e in mi_entries]
    assert len(days_charged) == len(set(days_charged))


# ── 2. Stage 2 Q2-07 & Q2-14: Intrabar Tick, Mid-Bar Funding & Multi-Sym Magnifier ─


def test_stage2_intrabar_tick_conservation_exit_at_end_midbar_funding_and_magnifier(tmp_path: Path) -> None:
    """Verify Q2-07 conservation, exit_at_end real quote, mid-bar funding order, and multi-sym magnifier fallback."""
    sp = _cfd_gold_spec(half_spread_abs=5.0, cfd_spread_points=0.0)
    md = _make_md(
        [sp],
        [_bar_rows(2, o=[2000.0, 2000.0], h=[2010.0, 2010.0], lo=[1990.0, 1990.0], c=[2005.0, 2005.0])],
    )
    pq_path = tmp_path / "quotes.parquet"
    pq.write_table(
        pa.table(
            {
                "ts_ns": pa.array([BASE_TS_NS + 1_000, BASE_TS_NS + DAY_NS + 1_000], type=pa.int64()),
                "bid": pa.array([1999.5, 2004.0], type=pa.float64()),
                "ask": pa.array([2000.0, 2005.0], type=pa.float64()),
            }
        ),
        pq_path,
    )

    class _BuyBar0:
        def on_bar(self, ctx: Any, bar: Any) -> None:
            if bar.bar_idx == 0:
                ctx.broker.buy("XAUUSD", 1.0)

    for exit_at_end in (False, True):
        cfg = EngineConfig(
            initial_capital=100_000.0,
            currency="USD",
            max_position=10.0,
            event_mode="bars",
            intrabar="tick",
            tick_kind="quotes",
            exit_at_end=exit_at_end,
        )
        res = RustClockEngine(md, _BuyBar0(), cfg).run(tick_parquet_files=[(str(pq_path), 0)])
        assert len(res.trades) == 1
        assert res.final_equity - 100_000.0 == pytest.approx(res.trades[0].pnl, abs=1e-9)
        assert res.trades[0].pnl == pytest.approx(-100.0, abs=1e-9)
        assert res.costs["spread"] == pytest.approx(0.0, abs=1e-9)

    # Interleaved mid-bar funding in intrabar="tick" (Parquet) AND intrabar="magnifier"
    perp = _perp_spec()
    fe = FundingEvent(symbol_idx=0, time_ns=BASE_TS_NS + 12 * 3600 * 10**9, rate=0.01, mark_price=100.0)
    md_f = _make_md(
        [perp],
        [_bar_rows(2, o=[100.0, 100.0], h=[100.0, 100.0], lo=[90.0, 90.0], c=[91.0, 91.0])],
        funding_events=[[fe]],
    )
    pq_f = tmp_path / "perp_fund_ticks.parquet"
    pq.write_table(
        pa.table(
            {
                "ts_ns": pa.array(
                    [
                        BASE_TS_NS + 1_000,
                        BASE_TS_NS + DAY_NS + 6 * 3600 * 10**9,   # before funding? Wait: funding is on bar 0 at +12h!
                        BASE_TS_NS + 6 * 3600 * 10**9,
                        BASE_TS_NS + 18 * 3600 * 10**9,
                    ],
                    type=pa.int64(),
                ),
                "bid": pa.array([100.0, 91.0, 95.0, 90.0], type=pa.float64()),
                "ask": pa.array([100.0, 91.0, 95.0, 90.0], type=pa.float64()),
            }
        ).sort_by("ts_ns"),
        pq_f,
    )
    mag_bars = [
        [
            (BASE_TS_NS + 1 * 3600 * 10**9, BASE_TS_NS + 6 * 3600 * 10**9, 100.0, 100.0, 95.0, 96.0, 100.0),
            (BASE_TS_NS + 14 * 3600 * 10**9, BASE_TS_NS + 18 * 3600 * 10**9, 96.0, 96.0, 90.0, 91.0, 100.0),
        ]
    ]
    for buy_before, limit_px in ((True, 95.0), (False, 90.0)):
        class _StartLim:
            def __init__(self, lp: float = limit_px) -> None:
                self.lp = lp

            def on_start(self, ctx: Any) -> None:
                ctx.broker.limit("BTCUSDT", "buy", 10.0, self.lp)

        # Intrabar tick Parquet
        res_it = RustClockEngine(
            md_f,
            _StartLim(),
            EngineConfig(initial_capital=100_000.0, currency="USDT", intrabar="tick", tick_kind="quotes"),
        ).run(tick_parquet_files=[(str(pq_f), 0)])
        assert res_it.costs["funding"] == pytest.approx(10.0 if buy_before else 0.0, abs=1e-9)

        # Intrabar magnifier
        res_mg = RustClockEngine(
            md_f,
            _StartLim(),
            EngineConfig(initial_capital=100_000.0, currency="USDT", intrabar="magnifier"),
            magnifier_bars=mag_bars,
        ).run()
        assert res_mg.costs["funding"] == pytest.approx(10.0 if buy_before else 0.0, abs=1e-9)

    # Multi-symbol magnifier: Symbol A has sub-bars, Symbol B has none -> Symbol B still executes via OHLC fallback
    sp_a, sp_b = _us_spec("AAA"), _us_spec("BBB")
    md_ms = _make_md(
        [sp_a, sp_b],
        [
            _bar_rows(2, o=[100.0, 100.0], h=[102.0, 102.0], lo=[99.0, 99.0], c=[101.0, 101.0]),
            _bar_rows(2, o=[50.0, 50.0], h=[52.0, 52.0], lo=[45.0, 45.0], c=[51.0, 51.0]),
        ],
    )

    class _BuyB:
        def on_start(self, ctx: Any) -> None:
            ctx.broker.limit("BBB", "buy", 10.0, 46.0)

    res_ms = RustClockEngine(
        md_ms,
        _BuyB(),
        EngineConfig(initial_capital=100_000.0, intrabar="magnifier"),
        magnifier_bars=[
            [(BASE_TS_NS + 100, BASE_TS_NS + 500, 100.0, 102.0, 99.0, 101.0, 500.0)],
            [],
        ],
    ).run()
    assert len(res_ms.fills) == 1 and res_ms.fills[0].symbol == "BBB"


# ── 3. Stage 2 Q2-12: Timestamp Scaling/Nulls, Pure-Tick Mark/Index, ETF, Base FX, Day-Roll ─


def test_stage2_parquet_timestamp_units_and_null_rejection(tmp_path: Path) -> None:
    """Verify event_clock.rs & _runtime_results.py handle `"timestamp"` s/ms/us/ns and reject nulls."""
    sp = _us_spec()
    base_sec = 1_735_689_600  # 2025-01-01T00:00:00Z
    for label, mult in (("s", 1), ("ms", 1_000), ("us", 1_000_000), ("ns", 1_000_000_000)):
        p = tmp_path / f"ticks_{label}.parquet"
        pq.write_table(
            pa.table(
                {
                    "timestamp": pa.array([base_sec * mult, (base_sec + 60) * mult], type=pa.int64()),
                    "bid": pa.array([100.0, 101.0], type=pa.float64()),
                    "ask": pa.array([100.5, 101.5], type=pa.float64()),
                }
            ),
            p,
        )
        seen_ts: list[int] = []

        class _CapTs:
            def on_tick(self, ctx: Any, tick: Any) -> None:
                seen_ts.append(int(tick.ts_ns))

        RustClockEngine(None, _CapTs(), EngineConfig(event_mode="quotes"), specs=[sp]).run_tick_parquet([(str(p), 0)])
        assert seen_ts == [base_sec * 1_000_000_000, (base_sec + 60) * 1_000_000_000], label

    # Null timestamps MUST raise ValueError (never silently become 1970-01-01!)
    p_null = tmp_path / "ticks_null.parquet"
    pq.write_table(
        pa.table(
            {
                "timestamp": pa.array([base_sec * 1_000, None], type=pa.int64()),
                "bid": pa.array([100.0, 101.0], type=pa.float64()),
                "ask": pa.array([100.5, 101.5], type=pa.float64()),
            }
        ),
        p_null,
    )

    class _Noop:
        def on_tick(self, ctx: Any, tick: Any) -> None:
            pass

    with pytest.raises(ValueError, match="null"):
        RustClockEngine(None, _Noop(), EngineConfig(event_mode="quotes"), specs=[sp]).run_tick_parquet([(str(p_null), 0)])


def test_stage2_pure_tick_mark_index_etf_base_margin_fx_and_dayroll_timer(tmp_path: Path) -> None:
    """Verify pure-tick mark/index channels, factor-only ETF CA, base-ccy CFD margin FX, and day-roll/timer order."""
    # 1) Pure-tick mark_events liquidation + index_events stop (zero fallback warning)
    perp = _perp_spec(leverage=10.0, maintenance_margin_rate=0.05)
    t0 = BASE_TS_NS
    ts = np.array([t0 + 1_000, t0 + 3_000, t0 + 5_000], dtype=np.int64)
    bids = np.array([100.0, 99.0, 99.0], dtype=np.float64)
    asks = np.array([100.0, 100.0, 100.0], dtype=np.float64)

    class _IndexStopStrat:
        def __init__(self) -> None:
            self.step = 0

        def on_tick(self, ctx: Any, tick: Any) -> None:
            self.step += 1
            if self.step == 1:
                ctx.broker.bracket("BTCUSDT", "buy", 10.0, stop_loss=95.0, trigger_basis="index")

    res_mi = RustClockEngine(
        None,
        _IndexStopStrat(),
        EngineConfig(initial_capital=10_000.0, currency="USDT", event_mode="quotes"),
        specs=[perp],
        mark_events=[{"symbol_idx": 0, "time_ns": t0 + 500, "price": 100.0}],
        index_events=[
            {"symbol_idx": 0, "time_ns": t0 + 500, "price": 100.0},
            {"symbol_idx": 0, "time_ns": t0 + 4_000, "price": 94.0},
        ],
    ).run_tick_arrays(ts, bids, asks)
    assert len(res_mi.trades) == 1 and res_mi.trades[0].exit_time_ns is not None
    assert all(w.get("code") != "tick_stop_trigger_bar_fallback" for w in res_mi.warnings)

    # 2) Pure-tick factor-only ETF corporate action (`dividend_factor = 0.98`)
    etf = _us_spec("SPY")
    ts_e = np.array([t0 + 1_000, t0 + 2_000, t0 + DAY_NS + 1_000], dtype=np.int64)
    px_e = np.array([100.0, 100.0, 98.0], dtype=np.float64)

    class _BuyEtf:
        def __init__(self) -> None:
            self.done = False

        def on_tick(self, ctx: Any, tick: Any) -> None:
            if not self.done:
                self.done = True
                ctx.broker.buy("SPY", 100.0)

    res_etf = RustClockEngine(
        None,
        _BuyEtf(),
        EngineConfig(initial_capital=100_000.0, event_mode="quotes"),
        specs=[etf],
        corporate_actions=[
            {"symbol_idx": 0, "ex_date": "2025-01-03", "ex_time_ns": t0 + DAY_NS, "dividend_factor": 0.98, "source": "etf"}
        ],
    ).run_tick_arrays(ts_e, px_e, px_e)
    assert any(w.get("code") == "etf_inferred_dividend" for w in res_etf.warnings)
    assert res_etf.final_equity == pytest.approx(100_000.0, abs=1e-6)

    # 3) Base-currency MT5 CFD `margin_fx_cache` live refresh (`EURUSD` margin in EUR on USD account)
    eurusd = _cfd_gold_spec(
        symbol="EURUSD",
        instrument_id="MT5_CFD:EURUSD",
        contract_multiplier=100_000.0,
        leverage=10.0,
        cfd_margin_rate=0.10,
        cfd_currency_base="EUR",
        cfd_currency_margin="EUR",
        cfd_currency_profit="USD",
        currency="USD",
    )
    # 1.0 lot EURUSD -> margin = 100,000 EUR * 10% = 10,000 EUR.
    # At EURUSD = 2.00, 10,000 EUR = $20,000 USD! With $15,000 capital, 1.0 lot MUST be unaffordable (capped <= 0.75 lots)!
    # Without dynamic base-ccy refresh (`margin_fx = 1.0`), it would think IM = $10,000 and allow full 1.0 lot!
    ts_fx = np.array([t0 + 1_000, t0 + 2_000], dtype=np.int64)
    p_fx = np.array([2.0, 2.0], dtype=np.float64)

    class _BuyEur:
        def __init__(self) -> None:
            self.done = False

        def on_tick(self, ctx: Any, tick: Any) -> None:
            if not self.done:
                self.done = True
                ctx.broker.buy("EURUSD", 1.0)

    res_fx = RustClockEngine(
        None,
        _BuyEur(),
        EngineConfig(initial_capital=15_000.0, currency="USD", event_mode="quotes", max_position=100.0),
        specs=[eurusd],
    ).run_tick_arrays(ts_fx, p_fx, p_fx)
    assert len(res_fx.fills) == 1
    assert res_fx.fills[0].qty <= 0.75 + 1e-9

    # 4) Implicit UTC day-roll & 00:00 Day 2 timer ordering
    day2 = t0 + DAY_NS
    ts_d = np.array([t0 + 10_000, day2 + 10_000], dtype=np.int64)
    px_d = np.array([100.0, 100.0], dtype=np.float64)

    class _TimerDayRoll:
        def __init__(self) -> None:
            self.gfd_id = 0
            self.alive_on_day2 = False

        def on_start(self, ctx: Any) -> None:
            ctx.schedule_timer(1, DAY_NS, first_fire_ns=day2)

        def on_timer(self, ctx: Any, timer_id: int, fire_ns: int) -> None:
            o = ctx.broker.limit("AAPL", "buy", 1.0, 90.0, tif="GFD")
            assert o is not None
            self.gfd_id = o.order_id

        def on_tick(self, ctx: Any, tick: Any) -> None:
            if tick.ts_ns >= day2 and self.gfd_id:
                ord_v = ctx.broker.order(self.gfd_id)
                self.alive_on_day2 = ord_v is not None and ord_v.status == OrderStatus.OPEN

    td = _TimerDayRoll()
    res_td = RustClockEngine(
        None, td, EngineConfig(initial_capital=100_000.0, event_mode="quotes"), specs=[_us_spec()]
    ).run_tick_arrays(ts_d, px_d, px_d)
    assert td.alive_on_day2 is True
    assert int(res_td.daily_times_ns[0]) == t0 + 10_000


# ── 4. Locked Decision D-05: 23/23 Indicator Parity, Unified Tick Indicators/Signals/Funding, Odd-Lot ─


def test_d05_all_23_streaming_vs_batch_indicator_parity() -> None:
    """Assert 100% (23/23) numerical parity between Rust StreamingIndicatorEngine and batch IndicatorRegistry."""
    mod = native_bridge.load_rust_engine()
    n_bars = 80
    rng = np.random.default_rng(20250401)
    rets = rng.normal(0.001, 0.02, size=n_bars)
    closes = 100.0 * np.cumprod(1.0 + rets)
    opens = closes * (1.0 + rng.normal(0.0, 0.003, size=n_bars))
    highs = np.maximum(opens, closes) * (1.0 + rng.uniform(0.001, 0.015, size=n_bars))
    lows = np.minimum(opens, closes) * (1.0 - rng.uniform(0.001, 0.015, size=n_bars))
    vols = rng.uniform(100.0, 5_000.0, size=n_bars)

    sp = _us_spec()
    rows = _bar_rows(n_bars, o=opens.tolist(), h=highs.tolist(), lo=lows.tolist(), c=closes.tolist(), v=vols.tolist())
    md = _make_md([sp], [rows])
    batch = IndicatorRegistry(md)
    stream = mod.StreamingIndicatorEngine(1)

    assert len(SUPPORTED_INDICATORS) == 23
    for kind in SUPPORTED_INDICATORS:
        kwargs: dict[str, Any] = {"window": 7}
        if kind in ("macd", "macd_signal", "macd_hist"):
            kwargs = {"fast": 5, "slow": 11, "signal": 4}
        elif kind == "obv":
            kwargs = {"window": 1}
        batch.register(kind, kind, **kwargs)
        stream.register(kind, kind, **kwargs)

    # Also test `field="high"` on sma/ema/wma/slope
    for kind in ("sma", "ema", "wma", "slope"):
        nm = f"{kind}_high"
        batch.register(nm, kind, 6, field="high")
        stream.register(nm, kind, 6, field="high")

    all_names = list(SUPPORTED_INDICATORS) + ["sma_high", "ema_high", "wma_high", "slope_high"]
    for t in range(n_bars):
        stream.update_ohlcv(
            0,
            float(opens[t]),
            float(highs[t]),
            float(lows[t]),
            float(closes[t]),
            float(vols[t]),
            float(md.raw_turnover[t, 0]),
        )
        for name in all_names:
            b_val = batch.value_at(name, t, 0)
            s_val = stream.value(name, 0)
            if math.isnan(b_val):
                assert math.isnan(s_val), f"{name} at bar {t}: batch=NaN, stream={s_val}"
            else:
                assert s_val == pytest.approx(b_val, rel=1e-9, abs=1e-9), f"{name} at bar {t}: {s_val} != {b_val}"

    # Flat-price RSI == 50.0 in BOTH batch and streaming; EMA warmup non-finite == NaN
    md_flat = _make_md([sp], [_bar_rows(10, o=[50.0] * 10, h=[50.0] * 10, lo=[50.0] * 10, c=[50.0] * 10)])
    b_flat = IndicatorRegistry(md_flat)
    b_flat.rsi("r", 4)
    assert b_flat.value_at("r", 9, 0) == pytest.approx(50.0, abs=1e-12)
    s_flat = mod.StreamingIndicatorEngine(1)
    s_flat.register("r", "rsi", 4)
    s_flat.register("e", "ema", 4)
    s_flat.update_price(0, 50.0, 1.0)
    s_flat.update_price(0, float("nan"), 1.0)
    assert math.isnan(s_flat.value("e", 0))
    for _ in range(5):
        s_flat.update_price(0, 50.0, 1.0)
    assert s_flat.value("r", 0) == pytest.approx(50.0, abs=1e-12)


def test_d05_tick_unified_indicators_signals_funding_dict_and_oddlot_stops(tmp_path: Path) -> None:
    """Verify unified ctx.indicators/indicator_row, causal ctx.signals, dict funding_rate, and CN odd-lot stops."""
    # 1) Unified ctx.indicators + ctx.indicator_row() + causal ctx.signals + dict funding_events in pure-tick mode
    sp0 = _perp_spec("BTCUSDT")
    sp1 = _perp_spec("ETHUSDT")
    t0 = BASE_TS_NS
    pq0 = tmp_path / "btc.parquet"
    pq1 = tmp_path / "eth.parquet"
    pq.write_table(
        pa.table(
            {
                "ts_ns": pa.array([t0 + i * 1_000 for i in range(1, 7)], type=pa.int64()),
                "bid": pa.array([100.0, 102.0, 104.0, 106.0, 108.0, 110.0], type=pa.float64()),
                "ask": pa.array([100.0, 102.0, 104.0, 106.0, 108.0, 110.0], type=pa.float64()),
            }
        ),
        pq0,
    )
    pq.write_table(
        pa.table(
            {
                "ts_ns": pa.array([t0 + i * 1_000 + 100 for i in range(1, 7)], type=pa.int64()),
                "bid": pa.array([50.0, 51.0, 52.0, 53.0, 54.0, 55.0], type=pa.float64()),
                "ask": pa.array([50.0, 51.0, 52.0, 53.0, 54.0, 55.0], type=pa.float64()),
            }
        ),
        pq1,
    )
    signals_tbl = {
        "alpha": {
            "times_ns": np.array([t0 + 2_500, t0 + 5_500], dtype=np.int64),
            "values": {"score": np.array([[1.5, -0.5], [2.5, 0.5]], dtype=np.float64)},
            "available": {"score": np.array([[t0 + 2_500, t0 + 2_500], [t0 + 5_500, t0 + 5_500]], dtype=np.int64)},
        }
    }
    funding_dicts = [
        {"symbol_idx": 0, "time_ns": t0 + 2_000, "rate": 0.0003, "mark_price": 102.0},
        {"symbol_idx": 0, "time_ns": t0 + 5_000, "rate": 0.0007, "mark_price": 108.0},
    ]

    class _TickUnified:
        def __init__(self) -> None:
            self.sig_log: list[tuple[int, float | None]] = []
            self.fr_log: list[tuple[int, float | None]] = []
            self.last_row: np.ndarray | None = None
            self.last_wma = float("nan")
            self.last_slope = float("nan")

        def on_start(self, ctx: Any) -> None:
            ctx.indicators.wma("wma3", 3)
            ctx.indicators.slope("sl3", 3)
            assert ctx.indicators.max_lookback == 3

        def on_tick(self, ctx: Any, tick: Any) -> None:
            if tick.symbol == "BTCUSDT":
                self.sig_log.append((tick.ts_ns, ctx.signals.get("alpha", "BTCUSDT", "score")))
                self.fr_log.append((tick.ts_ns, ctx.funding_rate("BTCUSDT")))
                self.last_wma = ctx.indicator("wma3", "BTCUSDT")
                self.last_slope = ctx.indicator("sl3", "BTCUSDT")
                self.last_row = ctx.indicator_row("wma3")

    tu = _TickUnified()
    RustClockEngine(
        None,
        tu,
        EngineConfig(initial_capital=100_000.0, currency="USDT", event_mode="quotes"),
        specs=[sp0, sp1],
        funding_events=funding_dicts,
        signals=signals_tbl,
    ).run_tick_parquet([(str(pq0), 0), (str(pq1), 1)])
    # Causal signals: None at t+1000/2000, 1.5 at t+3000/4000/5000, 2.5 at t+6000!
    assert [v for _, v in tu.sig_log] == [None, None, 1.5, 1.5, 1.5, 2.5]
    # Dict funding_rate: None at t+1000, 0.0003 at t+2000..4000, 0.0007 at t+5000..6000!
    assert [v for _, v in tu.fr_log] == [None, 0.0003, 0.0003, 0.0003, 0.0007, 0.0007]
    # Streaming wma3 on [106, 108, 110] = (106 + 216 + 330)/6 = 652/6; slope3 = 2.0
    assert tu.last_wma == pytest.approx(652.0 / 6.0, abs=1e-9)
    assert tu.last_slope == pytest.approx(2.0, abs=1e-9)
    assert tu.last_row is not None and tu.last_row.shape == (2,)
    assert tu.last_row[0] == pytest.approx(652.0 / 6.0, abs=1e-9)

    # Also verify pure-tick sweep worker accepts `signals` & `ctx.indicators` cleanly without numpy import regressions
    sweep_src = """
class Strategy:
    def on_start(self, ctx):
        ctx.indicators.sma("s2", 2)
    def on_tick(self, ctx, tick):
        if tick.symbol == "BTCUSDT":
            sig = ctx.signals.get("alpha", "BTCUSDT", "score")
            if sig is not None and sig > 1.0 and ctx.portfolio.position_qty("BTCUSDT") == 0.0:
                ctx.broker.buy("BTCUSDT", 1.0)
"""
    sw = run_tick_mmap_sweep(
        [sp0, sp1],
        [{"name": "k", "values": [1]}],
        EngineConfig(initial_capital=100_000.0, currency="USDT", event_mode="quotes"),
        parquet_files=[(pq0, 0), (pq1, 1)],
        scratch_root=tmp_path / "sw_sig",
        source=sweep_src,
        signals=signals_tbl,
        max_workers=1,
    )
    assert sw["completed"] == 1 and sw["failed"] == 0, sw["cells"]

    # 2) CN A-Share odd-lot protective stop/OCO (150 shares after 1.5x split -> full-close stop sell 150 succeeds!)
    cn = InstrumentSpec(
        symbol="600519.SH",
        instrument_id="CN:600519",
        market="CN",
        asset_class="equity",
        currency="CNY",
        timezone="UTC",
        day_start="00:00",
        calendar_id="CN",
        min_qty=100.0,
        qty_step=100.0,
        odd_lot_sell_only=True,
        odd_lot_sell_all=True,
        price_tick=0.01,
        commission_rate=0.0,
        commission_min=0.0,
    )
    ca_cn = _ca("2025-01-04", split_ratio=1.5, cash_dividend=0.0)
    md_cn = _make_md(
        [cn],
        [
            _bar_rows(
                5,
                o=[150.0, 150.0, 100.0, 100.0, 90.0],
                h=[151.0, 151.0, 101.0, 101.0, 91.0],
                lo=[149.0, 149.0, 99.0, 88.0, 89.0],
                c=[150.0, 150.0, 100.0, 90.0, 90.0],
            )
        ],
        corporate_actions=[[ca_cn]],
    )

    class _OddLotStop:
        def __init__(self) -> None:
            self.stop_ord: Any = None

        def on_bar(self, ctx: Any, bar: Any) -> None:
            if bar.bar_idx == 0:
                ctx.broker.buy("600519.SH", 100.0)
            elif bar.bar_idx == 2:
                # Now holding 150 shares (odd lot!). Place reduce_only stop_market for full 150 shares!
                assert ctx.portfolio.position_qty("600519.SH") == pytest.approx(150.0)
                self.stop_ord = ctx.broker.stop_market("600519.SH", "sell", 150.0, 92.0)

    ols = _OddLotStop()
    res_cn = RustClockEngine(
        md_cn, ols, EngineConfig(initial_capital=100_000.0, currency="CNY", shorting="off")
    ).run()
    assert ols.stop_ord is not None and ols.stop_ord.qty == pytest.approx(150.0)
    assert len(res_cn.trades) == 1 and res_cn.trades[0].exit_time_ns is not None
    assert res_cn.trades[0].qty == pytest.approx(150.0)


# ── 5. Locked Decision D-06 & Q2-14: Ergonomics + Walk-Forward Fixes ──────────


def test_d06_positions_fields_modify_position_broker_order_and_mode_invariance(tmp_path: Path) -> None:
    """Verify list_active_positions fields, modify_position, broker.order (with sink), and positions() list contract."""
    # 1) Full fields in list_active_positions() + modify_position() + broker.order() (including streaming Parquet sink!)
    sp = _us_spec(commission_rate=0.001, half_spread_bps=5.0)
    md = _make_md(
        [sp],
        [
            _bar_rows(
                5,
                o=[100.0, 100.0, 105.0, 108.0, 112.0],
                h=[101.0, 106.0, 109.0, 115.0, 115.0],
                lo=[99.0, 99.0, 103.0, 106.0, 110.0],
                c=[100.0, 105.0, 108.0, 112.0, 112.0],
            )
        ],
    )

    class _ErgonomicsStrat:
        def __init__(self) -> None:
            self.buy_id = 0
            self.rej_id = 0
            self.checked_pos = False
            self.checked_terminal_order = False
            self.checked_modify_pos = False

        def on_bar(self, ctx: Any, bar: Any) -> None:
            if bar.bar_idx == 0:
                o = ctx.broker.buy("AAPL", 10.0, tag="entry:alpha")
                assert o is not None
                self.buy_id = o.order_id
            elif bar.bar_idx == 1:
                # 1. list_active_positions / positions() must populate entry_tag, entry_bar_open_ns, trade_*!
                plist = ctx.portfolio.positions()
                assert isinstance(plist, list) and len(plist) == 1
                p = plist[0]
                assert isinstance(p, Position)
                assert p.entry_tag == "entry:alpha"
                assert p.entry_bar_open_ns == int(md.open_times_ns[1])
                assert p.trade_fees > 0.0 and p.trade_spread > 0.0
                self.checked_pos = True

                # 2. broker.order() finds FILLED terminal order even with Parquet streaming sink enabled!
                filled = ctx.broker.order(self.buy_id)
                assert filled is not None and filled.status == OrderStatus.FILLED
                self.checked_terminal_order = True

                # 3. modify_position atomically attaches SL + TP as linked OCO!
                assert ctx.broker.modify_position("AAPL", stop_loss=95.0, take_profit=113.0)
            elif bar.bar_idx == 2:
                oo = ctx.broker.open_orders("AAPL")
                assert len(oo) == 2
                assert oo[0].oco_group > 0 and oo[0].oco_group == oo[1].oco_group
                # Modify TP down to 111.0 (so bar 3 hits TP and auto-cancels SL via OCO!)
                assert ctx.broker.modify_position("AAPL", take_profit=111.0)
                self.checked_modify_pos = True

    es = _ErgonomicsStrat()
    sink_dir = tmp_path / "g6_tables"
    res_es = RustClockEngine(
        md,
        es,
        EngineConfig(initial_capital=100_000.0, output_tables_dir=str(sink_dir)),
    ).run()
    assert es.checked_pos and es.checked_terminal_order and es.checked_modify_pos
    assert res_es.trades_total == 1

    # 2) Mode-invariant ctx.portfolio.positions(symbol=None) -> list[Position] across net, dual_side, ticket
    for pmode in ("net", "dual_side", "ticket"):
        if pmode == "dual_side":
            sp_m = _perp_spec("BTCUSDT")
            sym_m, ccy_m = "BTCUSDT", "USDT"
        else:
            sp_m = _cfd_gold_spec(contract_multiplier=1.0)
            sym_m, ccy_m = "XAUUSD", "USD"
        md_m = _make_md([sp_m], [_bar_rows(3, o=[100.0, 100.0, 100.0], c=[100.0, 100.0, 100.0])])
        observed: list[Any] = []

        class _ModePos:
            def __init__(self, sym: str = sym_m, mode: str = pmode) -> None:
                self.sym = sym
                self.mode = mode

            def on_bar(self, ctx: Any, bar: Any) -> None:
                if bar.bar_idx == 0:
                    if self.mode == "net":
                        ctx.broker.buy(self.sym, 1.0)
                    elif self.mode == "dual_side":
                        ctx.broker.buy(self.sym, 1.0, position_side=PositionSide.LONG)
                        ctx.broker.sell(self.sym, 1.0, position_side=PositionSide.SHORT)
                    else:
                        ctx.broker.buy(self.sym, 1.0)
                        ctx.broker.buy(self.sym, 2.0)
                elif bar.bar_idx == 1:
                    ps = ctx.portfolio.positions()
                    ps_sym = ctx.portfolio.positions(self.sym)
                    assert isinstance(ps, list) and isinstance(ps_sym, list)
                    assert len(ps) == len(ps_sym)
                    observed.append(len(ps))

        RustClockEngine(
            md_m,
            _ModePos(),
            EngineConfig(initial_capital=100_000.0, currency=ccy_m, position_mode=pmode, max_position=10.0),
        ).run()
        assert observed == [1 if pmode == "net" else 2], pmode


def test_stage2_q2_14_wf_snapshot_peak_dd_restore_order_timers_and_equity_tail(tmp_path: Path) -> None:
    """Verify WF snapshot peak_bar_equity, restore-before-on_start + warmup isolation, timer clearing, and equity tail."""
    # 1) Bar continuous segments: timers cleared between segments + equity_curve tail carried forward when last_te_e < n_bars
    sp = _us_spec()
    md = _make_md(
        [sp],
        [_bar_rows(10, o=[100.0 + i * 2.0 for i in range(10)], c=[102.0 + i * 2.0 for i in range(10)])],
    )
    timer_fires: list[tuple[int, int]] = []

    class _Seg0:
        def on_start(self, ctx: Any) -> None:
            ctx.schedule_timer(77, DAY_NS, first_fire_ns=int(md.known_times_ns[2]))

        def on_timer(self, ctx: Any, timer_id: int, fire_ns: int) -> None:
            timer_fires.append((0, timer_id))

        def on_bar(self, ctx: Any, bar: Any) -> None:
            if bar.bar_idx == 2:
                ctx.broker.buy("AAPL", 10.0)

    class _Seg1:
        def on_timer(self, ctx: Any, timer_id: int, fire_ns: int) -> None:
            timer_fires.append((1, timer_id))

        def on_bar(self, ctx: Any, bar: Any) -> None:
            pass

    eng = RustClockEngine(md, _Seg0(), EngineConfig(initial_capital=10_000.0))
    res = eng.run_continuous_segments(
        [(2, 5, _Seg0(), {}, 0), (5, 8, _Seg1(), {}, 0)],  # Ends at bar 8 < n_bars=10!
        warmup_bars=0,
    )
    # Segment 0's timer MUST NOT leak into Segment 1!
    assert all(seg == 0 for seg, _ in timer_fires)
    # Equity tail [8..10) MUST equal final_equity (NOT stale initial_capital=10_000!)
    assert float(res.equity_curve[-1]) == pytest.approx(res.final_equity, abs=1e-9)
    assert res.final_equity > 10_000.0

    # 2) Tick WF snapshot: peak_bar_equity / intradayMaxDrawdown carries across windows,
    #    restore happens BEFORE on_start, and warmup isolates carried portfolio/orders!
    pq_wf = tmp_path / "wf_ticks.parquet"
    t0 = BASE_TS_NS
    hr_ns = 3_600 * SEC_NS
    # Window 1 [t0, t0+4h): buy 100 @ 100, rises to 105 (+500 -> eq=10,500 peak!), drops to 102 (eq=10,200)
    # Window 2 [t0+4h, t0+8h) with warmup [t0+2h, t0+4h): drops to 96 (eq=9,600 -> true DD from 10,500 = -900/10,500!)
    pq.write_table(
        pa.table(
            {
                "ts_ns": pa.array(
                    [t0 + 100, t0 + hr_ns, t0 + 2 * hr_ns, t0 + 3 * hr_ns, t0 + 5 * hr_ns, t0 + 7 * hr_ns],
                    type=pa.int64(),
                ),
                "bid": pa.array([100.0, 100.0, 105.0, 102.0, 100.0, 96.0], type=pa.float64()),
                "ask": pa.array([100.0, 100.0, 105.0, 102.0, 100.0, 96.0], type=pa.float64()),
            }
        ),
        pq_wf,
    )

    class _W1:
        def __init__(self) -> None:
            self.bought = False

        def on_tick(self, ctx: Any, tick: Any) -> None:
            if not self.bought:
                self.bought = True
                ctx.broker.buy("AAPL", 100.0)

    e1 = RustClockEngine(None, _W1(), EngineConfig(initial_capital=10_000.0, event_mode="quotes", max_position=5.0), specs=[sp])
    r1 = e1.run_tick_parquet([(str(pq_wf), 0)], start_ns=t0, end_ns=t0 + 4 * hr_ns, subdaily_bucket_ns=hr_ns)
    snap = e1.snapshot_json()
    e1.dispose()

    seen_on_start_qty: list[float] = []
    seen_warmup_qty: list[float] = []
    seen_oos_qty: list[float] = []

    class _W2:
        def on_start(self, ctx: Any) -> None:
            # Snapshot restored BEFORE on_start -> strategy sees carried 100 shares!
            seen_on_start_qty.append(ctx.portfolio.position_qty("AAPL"))
            # Orders placed in on_start MUST survive snapshot restore & warmup!
            ctx.broker.limit("AAPL", "buy", 1.0, 50.0)

        def on_tick(self, ctx: Any, tick: Any) -> None:
            if ctx.is_warmup:
                seen_warmup_qty.append(ctx.portfolio.position_qty("AAPL"))
            else:
                seen_oos_qty.append(ctx.portfolio.position_qty("AAPL"))

    e2 = RustClockEngine(
        None,
        _W2(),
        EngineConfig(initial_capital=r1.final_equity, event_mode="quotes", max_position=5.0),
        specs=[sp],
    )
    r2 = e2.run_tick_parquet(
        [(str(pq_wf), 0)],
        start_ns=t0 + 4 * hr_ns,
        end_ns=t0 + 8 * hr_ns,
        warmup_start_ns=t0 + 2 * hr_ns,
        carry_snapshot=snap,
        subdaily_bucket_ns=hr_ns,
    )
    e2.dispose()
    assert seen_on_start_qty == [100.0]
    # During warmup isolation, carried position is hidden (0.0)
    assert seen_warmup_qty and all(q == 0.0 for q in seen_warmup_qty)
    # After warmup isolation ends, carried 100 shares AND on_start limit order are both active!
    assert seen_oos_qty and all(q == 100.0 for q in seen_oos_qty)
    assert any(o.limit_price == pytest.approx(50.0) for o in r2.orders)
    # True multi-window intradayMaxDrawdown from Window 1's 10,500 peak to Window 2's 9,600 trough = -900/10,500!
    assert r2.intraday_metrics["maxDrawdown"] == pytest.approx((9_600.0 - 10_500.0) / 10_500.0, abs=1e-6)


def test_rev1_mt5_default_sentinel_ticket_full_close_and_tick_wf_warmup_isolation(tmp_path: Path) -> None:
    """Rev1 remediation checks: MT5 default half_spread_abs sentinel, TICKET multi-ticket full-close, and tick WF warmup."""
    # 1) Direct InstrumentSpec for MT5_CFD defaults half_spread_abs=None -> uses cfd_spread_points;
    #    explicit half_spread_abs=0.0 overrides to zero; non-MT5 defaults to 0.0.
    sp_us = InstrumentSpec(symbol="AAPL", market="US", currency="USD")
    assert sp_us.half_spread_abs == 0.0

    sp_mt5_default = InstrumentSpec(
        symbol="XAUUSD",
        market="MT5_CFD",
        currency="USD",
        contract_multiplier=100.0,
        min_qty=0.01,
        qty_step=0.01,
        price_tick=0.01,
        cfd_point=0.01,
        cfd_spread_points=40.0,
        cfd_chart_mode="bid",
        leverage=20.0,
    )
    assert sp_mt5_default.half_spread_abs is None
    sp_mt5_zero = InstrumentSpec(
        symbol="XAUUSD",
        market="MT5_CFD",
        currency="USD",
        contract_multiplier=100.0,
        min_qty=0.01,
        qty_step=0.01,
        price_tick=0.01,
        cfd_point=0.01,
        cfd_spread_points=40.0,
        half_spread_abs=0.0,
        cfd_chart_mode="bid",
        leverage=20.0,
    )
    assert sp_mt5_zero.half_spread_abs == 0.0

    class _BuyBar0:
        def on_bar(self, ctx: Any, bar: Any) -> None:
            if ctx.bar_index == 0:
                ctx.broker.buy("XAUUSD", 0.10)

    bars2 = _bar_rows(2, o=[2000.0, 2000.0], h=[2001.0, 2001.0], lo=[1999.0, 1999.0], c=[2000.0, 2000.0])
    md_def = _make_md([sp_mt5_default], [bars2])
    r_def = RustClockEngine(md_def, _BuyBar0(), EngineConfig(initial_capital=100_000.0, max_position=10.0)).run()
    assert r_def.fills[0].price == pytest.approx(2000.40, abs=1e-9)

    md_zero = _make_md([sp_mt5_zero], [bars2])
    r_zero = RustClockEngine(md_zero, _BuyBar0(), EngineConfig(initial_capital=100_000.0, max_position=10.0)).run()
    assert r_zero.fills[0].price == pytest.approx(2000.0, abs=1e-9)

    # 2) TICKET mode multi-ticket `_resolve_is_full_close` with position_id=0 must sum ALL opposite tickets
    sp_tkt = InstrumentSpec(
        symbol="XAUUSD",
        market="MT5_CFD",
        currency="USD",
        contract_multiplier=100.0,
        min_qty=0.01,
        qty_step=0.01,
        volume_max=0.60,
        half_spread_abs=0.0,
        cfd_chart_mode="bid",
        leverage=20.0,
    )
    observed_flags: list[tuple[str, bool]] = []

    class _TicketPartialReduce:
        def on_bar(self, ctx: Any, bar: Any) -> None:
            if ctx.bar_index == 0:
                ctx.broker.buy("XAUUSD", 0.50)
                ctx.broker.buy("XAUUSD", 0.50)
            elif ctx.bar_index == 1:
                assert len(ctx.portfolio.positions("XAUUSD")) == 2
                # Closing 0.50 across 2x0.50 tickets (total=1.0) with position_id=0 is NOT full close!
                o_part = ctx.broker.stop_market("XAUUSD", "sell", 0.50, 1900.0, reduce_only=True)
                o_full = ctx.broker.stop_market("XAUUSD", "sell", 1.00, 1890.0, reduce_only=True)
                assert o_part is not None and o_full is not None
                observed_flags.append(("part", o_part.is_full_close))
                observed_flags.append(("full", o_full.is_full_close))

    bars3 = _bar_rows(3, o=[2000.0] * 3, h=[2005.0] * 3, lo=[1995.0] * 3, c=[2000.0] * 3)
    md_tkt = _make_md([sp_tkt], [bars3])
    RustClockEngine(
        md_tkt,
        _TicketPartialReduce(),
        EngineConfig(initial_capital=100_000.0, position_mode="ticket", max_position=10.0),
    ).run()
    assert observed_flags == [("part", False), ("full", True)]

    # 3) Pure-tick WF carry_snapshot + warmup_start_ns + timer: zero warmup timers & zero duplicate MT5 rollover swap
    day_ns = 86_400_000_000_000
    t0 = 1_735_689_600_000_000_000  # 2025-01-01T00:00:00Z
    pq_swap = tmp_path / "mt5_wf_swap.parquet"
    pq.write_table(
        pa.table({
            "ts_ns": pa.array([t0 + 1_000, t0 + day_ns + 1_000, t0 + 2 * day_ns + 1_000], type=pa.int64()),
            "bid": pa.array([2000.0, 2000.0, 2000.0], type=pa.float64()),
            "ask": pa.array([2000.0, 2000.0, 2000.0], type=pa.float64()),
        }),
        pq_swap,
    )
    sp_sw = InstrumentSpec(
        symbol="XAUUSD",
        market="MT5_CFD",
        currency="USD",
        contract_multiplier=100.0,
        min_qty=0.01,
        qty_step=0.01,
        price_tick=0.01,
        cfd_point=0.01,
        half_spread_abs=0.0,
        cfd_swap_mode=1,
        cfd_swap_long=-10.0,
        cfd_swap_rollover_3days=3,
        leverage=20.0,
    )

    class _BuyOnce:
        def __init__(self) -> None:
            self.done = False

        def on_tick(self, ctx: Any, tick: Any) -> None:
            if not self.done:
                self.done = True
                ctx.broker.buy("XAUUSD", 1.0)

    e1 = RustClockEngine(
        None,
        _BuyOnce(),
        EngineConfig(initial_capital=100_000.0, event_mode="quotes", max_position=10.0, swap_enabled=True),
        specs=[sp_sw],
    )
    r1 = e1.run_tick_parquet([(str(pq_swap), 0)], start_ns=t0, end_ns=t0 + day_ns + 5_000)
    snap = e1.snapshot_json()
    e1.dispose()

    timer_fires: list[int] = []

    class _HoldWithTimer:
        def on_start(self, ctx: Any) -> None:
            ctx.schedule_timer(1, day_ns, first_fire_ns=t0 + 5_000)

        def on_timer(self, ctx: Any, timer_id: int, fire_ns: int) -> None:
            timer_fires.append(fire_ns)

    e2 = RustClockEngine(
        None,
        _HoldWithTimer(),
        EngineConfig(initial_capital=r1.final_equity, event_mode="quotes", max_position=10.0, swap_enabled=True),
        specs=[sp_sw],
    )
    r2 = e2.run_tick_parquet(
        [(str(pq_swap), 0)],
        start_ns=t0 + day_ns,
        end_ns=t0 + 3 * day_ns,
        warmup_start_ns=t0,
        carry_snapshot=snap,
    )
    e2.dispose()
    # Timer MUST NOT fire during warmup [t0, t0+day_ns), aligns to OOS window start, and adds exactly 1 day swap (10.0)
    assert timer_fires == [t0 + day_ns + 5_000]
    swap_delta = r2.costs["swap"] - r1.costs["swap"]
    assert swap_delta == pytest.approx(10.0, abs=1e-9)
