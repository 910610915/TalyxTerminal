"""Regression tests for all Strategy Engine, Adapter, API/Docs, and Benchmark fixes (Board #40)."""
from __future__ import annotations

import asyncio
import json
import math
import re
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest
from talyx_sdk import ContractError

from modules.market.backend.sources.precious import precious_fx_terms
from modules.quant import talyx_quant as q
from modules.quant.backend.adapters.strategy import (
    StrategyAdapter,
    _safe_unlink_staging,
)
from modules.quant.backend.data_freeze import DataFreezeStore
from modules.quant.backend.domain_registry import AdapterRegistry
from modules.quant.backend.library import Library
from modules.quant.backend.object_store import ObjectStore
from modules.quant.backend.run_queue import RunQueue
from modules.quant.backend.run_store import RunStore, TaskLinkRegistry
from modules.quant.backend.strategy_compute import _write_parquet_rows
from modules.quant.backend.strategy_inputs import (
    load_market_data_from_freeze,
    load_temp_signal_frame,
    resolve_benchmark_for_run,
    resolve_risk_free_for_run,
    session_time_bounds_from_freeze,
)
from modules.quant.backend.strategy_settings import validate_settings
from modules.quant.backend.work_records import WorkRecords
from modules.quant.backend.worker_pool import WorkspacePoolManager
from modules.quant.native.strategy_engine.analysis import run_by_year, run_lookahead_check
from modules.quant.native.strategy_engine.clock import ClockEngine
from modules.quant.native.strategy_engine.loader import instantiate_strategy_from_source
from modules.quant.native.strategy_engine.market_data import build_market_data
from modules.quant.native.strategy_engine.report import build_report
from modules.quant.native.strategy_engine.rules import fx_spec_from_terms
from modules.quant.native.strategy_engine.sweep import run_sweep, run_walk_forward
from modules.quant.native.strategy_engine.types import (
    CorporateAction,
    EngineConfig,
    FundingEvent,
    InstrumentSpec,
    OrderSide,
    OrderStatus,
    TimeInForce,
    TriggerBasis,
)

DAY_NS = 86_400_000_000_000
HOUR_NS = 3_600_000_000_000
EPOCH_ORD = date(1970, 1, 1).toordinal()


def _utc_ns(iso: str) -> int:
    ts = pd.Timestamp(iso)
    ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
    return int(ts.as_unit("ns").value)


def _weekday_dates(start: date, count: int) -> list[date]:
    out: list[date] = []
    cur = start.toordinal()
    while len(out) < count:
        d = date.fromordinal(cur)
        if d.weekday() < 5:
            out.append(d)
        cur += 1
    return out


class _FakeCtx:
    def __init__(self, data_dir: Path, workspace_dir: Path | None = None, user_dir: Path | None = None):
        self.data_dir = data_dir
        self._workspace_dir = workspace_dir
        self.user_dir = user_dir
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.platform = SimpleNamespace(
            workspace_folder=self._get_ws_folder,
            user_dir=user_dir,
        )

    async def _get_ws_folder(self, _ws: str) -> str | None:
        return str(self._workspace_dir) if self._workspace_dir is not None else None

    def workspace(self) -> str:
        return "ws-review"

    def publish(self, event: str, payload: dict[str, Any]) -> None:
        self.events.append((event, payload))


def _seed_freeze(
    store: DataFreezeStore,
    *,
    symbols: list[str],
    open_ns: np.ndarray,
    close_ns: np.ndarray | None,
    raw_open: np.ndarray,
    raw_high: np.ndarray,
    raw_low: np.ndarray,
    raw_close: np.ndarray,
    raw_volume: np.ndarray,
    timeframe: str = "1d",
    asset_class: str = "equity",
    market: str = "US",
    calendar_id: str = "XNYS",
    timezone: str = "America/New_York",
    annualization: int = 252,
    daily_annualization: int | None = None,
    bar_annualization: int | None = None,
    mp: np.ndarray | None = None,
    mv: np.ndarray | None = None,
    extras: dict[str, dict[str, Any]] | None = None,
) -> str:
    n_bars, n_syms = raw_close.shape
    rows: list[dict[str, Any]] = []
    for s, sym in enumerate(symbols):
        for t in range(n_bars):
            row: dict[str, Any] = {
                "column": sym,
                "instrumentId": sym,
                "time": int(open_ns[t]) // 1_000_000,
                "label": int(open_ns[t]) // 1_000_000,
                "openAt": int(open_ns[t]) // 1_000_000,
                "open": float(raw_open[t, s]),
                "high": float(raw_high[t, s]),
                "low": float(raw_low[t, s]),
                "close": float(raw_close[t, s]),
                "volume": float(raw_volume[t, s]),
                "mp": float(mp[t, s]) if mp is not None else 1.0,
                "mv": float(mv[t, s]) if mv is not None else 1.0,
            }
            row["closeAt"] = int(close_ns[t]) // 1_000_000
            rows.append(row)
    df = pd.DataFrame(rows)
    from tests.unit.quant_clocks import clock_from_bars
    df["knownAt"] = df["closeAt"]
    df["sessionDate"] = pd.to_datetime(df["openAt"], unit="ms", utc=True).dt.tz_convert(timezone).dt.strftime("%Y-%m-%d")
    start_iso = pd.Timestamp(int(open_ns[0]), unit="ns", tz="UTC").strftime("%Y-%m-%d")
    end_iso = pd.Timestamp(int(open_ns[-1]), unit="ns", tz="UTC").strftime("%Y-%m-%d")
    info: dict[str, Any] = {
        "timeframe": timeframe,
        "annualization": annualization,
        "calendars": {calendar_id: clock_from_bars(df, timezone)},
        "start": start_iso,
        "end": end_iso,
        "instruments": [
            {
                "column": sym,
                "instrumentId": sym,
                "displaySymbol": sym,
                "symbol": sym,
                "market": market,
                **({"marketType": "swap", "venueId": "OKX", "contractOrientation": "linear",
                    "settle": "USDT", "quote": "USDT", "contractSize": 1} if market == "CRYPTO_PERP" else {}),
                "assetClass": asset_class,
                "calendarId": calendar_id,
                "timezone": timezone,
                "currency": "USDT" if asset_class in ("crypto", "swap") else ("CNY" if market == "CN" else "USD"),
            }
            for sym in symbols
        ],
    }
    if daily_annualization is not None:
        info["dailyAnnualization"] = daily_annualization
    if bar_annualization is not None:
        info["barAnnualization"] = bar_annualization
    committed = store.write_freeze(
        fingerprint_payload={
            "symbols": symbols,
            "start_ns": int(open_ns[0]),
            "timeframe": timeframe,
            "n_bars": n_bars,
            "daily_ann": daily_annualization,
            "has_close": close_ns is not None,
        },
        timeframe=timeframe,
        start_date=start_iso,
        end_date=end_iso,
        bars=df,
        info=info,
        extras=extras,
    )
    return committed["freezeId"]


# ── E1: Intraday daily annualization ──────────────────────────────────────────

def test_e1_intraday_freeze_uses_daily_annualization_not_bar_annualization(tmp_path: Path):
    store = DataFreezeStore(tmp_path / "freeze")
    n = 48
    open_ns = _utc_ns("2025-01-01T00:00:00Z") + np.arange(n, dtype=np.int64) * HOUR_NS
    close_ns = open_ns + HOUR_NS
    px = np.full((n, 1), 100.0)
    vol = np.full((n, 1), 1000.0)

    # New freeze with both barAnnualization=8760 and dailyAnnualization=365
    fid_crypto = _seed_freeze(
        store,
        symbols=["binance:BTC/USDT"],
        open_ns=open_ns,
        close_ns=close_ns,
        raw_open=px, raw_high=px, raw_low=px, raw_close=px, raw_volume=vol,
        timeframe="1h",
        asset_class="crypto",
        market="CRYPTO_SPOT",
        calendar_id="24_7",
        timezone="UTC",
        annualization=8760,
        daily_annualization=365,
        bar_annualization=8760,
    )
    _, cfg_crypto, _ = load_market_data_from_freeze(store, fid_crypto, {"capital": 100_000.0})
    assert cfg_crypto.annualization == 365

    # Legacy intraday freeze without dailyAnnualization (annualization=6552 on US equity)
    us_inputs = dict(
        symbols=["US:AAPL"],
        open_ns=open_ns,
        close_ns=close_ns,
        raw_open=px, raw_high=px, raw_low=px, raw_close=px, raw_volume=vol,
        timeframe="1h",
        asset_class="equity",
        market="US",
        calendar_id="XNYS",
        timezone="America/New_York",
        annualization=6552,
    )
    fid_us = _seed_freeze(store, **us_inputs)
    with pytest.raises(ContractError) as exc:
        load_market_data_from_freeze(store, fid_us, {"capital": 100_000.0})
    assert exc.value.code == "unavailable"
    assert store.read_bars(fid_us)[1]["annualization"] == 6552
    current = _seed_freeze(store, **us_inputs, daily_annualization=252)
    _, cfg_us, _ = load_market_data_from_freeze(store, current, {"capital": 100_000.0})
    assert cfg_us.annualization == 252


# ── E2: Intraday multi-symbol CN T+1 lock ─────────────────────────────────────

def test_e2_cn_intraday_multi_symbol_t_plus_1_lock_not_bypassed():
    # Two CN stocks across 2 days x 3 intraday 15m bars (6 bars total)
    # Day 1: 2025-01-02 09:30, 09:45, 10:00 CST (+08:00)
    # Day 2: 2025-01-03 09:30, 09:45, 10:00 CST (+08:00)
    bar_isos = [
        "2025-01-02T01:30:00Z", "2025-01-02T01:45:00Z", "2025-01-02T02:00:00Z",
        "2025-01-03T01:30:00Z", "2025-01-03T01:45:00Z", "2025-01-03T02:00:00Z",
    ]
    open_ns = np.array([_utc_ns(s) for s in bar_isos], dtype=np.int64)
    close_ns = open_ns + 15 * 60 * 1_000_000_000
    n = len(bar_isos)
    px = np.full((n, 2), 10.0)
    vol = np.full((n, 2), 1_000_000.0)
    specs = [
        InstrumentSpec(
            symbol=f"CN:60000{i}", instrument_id=f"CN:60000{i}", market="CN",
            asset_class="equity", currency="CNY", timezone="Asia/Shanghai", calendar_id="XSHG",
            min_qty=100.0, qty_step=100.0, sell_after_trading_days=1,
        )
        for i in range(2)
    ]
    md = build_market_data(
        specs=specs, open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=px, raw_high=px, raw_low=px, raw_close=px, raw_volume=vol,
    )

    rejected: list[tuple[int, str, str]] = []
    sellable_b_same_day: list[float] = []
    sellable_b_next_day: list[float] = []

    class MultiCnT1:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                # Buy BOTH A and B on Day 1 bar 0 (fills at Day 1 bar 1 open)
                ctx.broker.buy("CN:600000", 100.0)
                ctx.broker.buy("CN:600001", 100.0)
            elif ctx.bar_index == 1:
                # Still Day 1! Both A and B MUST be T+1 locked (sellable == 0)
                sellable_b_same_day.append(ctx.portfolio.sellable_qty("CN:600001"))
                ctx.broker.sell("CN:600001", 100.0, reduce_only=True)
            elif ctx.bar_index == 3:
                # Day 2 bar 0: unlocked!
                sellable_b_next_day.append(ctx.portfolio.sellable_qty("CN:600001"))
                ctx.broker.sell("CN:600001", 100.0, reduce_only=True)

        def on_order_rejected(self, ctx, order):
            rejected.append((ctx.bar_index, order.symbol, order.reason))

    cfg = EngineConfig(initial_capital=100_000.0, currency="CNY", fill_mode="nextOpen", shorting="off")
    res = ClockEngine(md, MultiCnT1(), cfg).run()
    assert sellable_b_same_day == [0.0]
    assert any(sym == "CN:600001" and reason == "t_plus_1_locked" for _, sym, reason in rejected)
    assert sellable_b_next_day == [100.0]
    # Day 2 sell filled on bar 4 open -> B flat at end
    b_fills = [f for f in res.fills if f.symbol == "CN:600001" and f.side == OrderSide.SELL]
    assert len(b_fills) == 1
    assert b_fills[0].bar_idx == 4


# ── E3: Corporate Actions (halted ex-date, CN tz, short split-to-zero, queued/zombie orders, freeze recompute) ──

def test_e3_halted_ex_date_applies_ca_and_no_equity_jump():
    # 5 daily CN bars (2025-01-02 .. 2025-01-08), bar 2 (2025-01-06) is HALTED (NaN) on a 2:1 split ex-date!
    days = _weekday_dates(date(2025, 1, 2), 5)
    # 09:30 Asia/Shanghai = 01:30 UTC (note: 2025-01-06 01:30 UTC is same date; also test 23:00 UTC previous day -> Asia/Shanghai next day!)
    open_ns = np.array([_utc_ns(f"{d.isoformat()}T01:30:00Z") for d in days], dtype=np.int64)
    close_ns = open_ns + 5 * HOUR_NS
    raw = np.array([[20.0], [20.0], [np.nan], [10.0], [10.0]], dtype=np.float64)
    vol = np.array([[1e6], [1e6], [np.nan], [2e6], [2e6]], dtype=np.float64)
    ex_day = days[2]
    ca = CorporateAction(
        symbol_idx=0,
        ex_date=ex_day.isoformat(),
        ex_session_id=ex_day.toordinal(),
        ex_time_ns=int(open_ns[2]),
        split_ratio=2.0,
        cash_dividend=0.0,
    )
    spec = InstrumentSpec(
        symbol="CN:600519", instrument_id="CN:600519", market="CN",
        currency="CNY", timezone="Asia/Shanghai", calendar_id="XSHG",
        min_qty=100.0, qty_step=100.0, commission_rate=0.0, stamp_duty_enabled=False,
    )
    md = build_market_data(
        specs=[spec], open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=raw, raw_high=raw, raw_low=raw, raw_close=raw, raw_volume=vol,
        corporate_actions=[[ca]],
    )

    class HoldAcrossHaltedSplit:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("CN:600519", 100.0)

    cfg = EngineConfig(initial_capital=10_000.0, currency="CNY", fill_mode="nextOpen", shorting="off")
    res = ClockEngine(md, HoldAcrossHaltedSplit(), cfg).run()
    # Bought 100 @ 20 (equity 10,000); split 2:1 on halted bar 2 -> 200 @ 10 on bar 3 -> equity stays 10,000!
    assert abs(res.equity_curve[1] - 10_000.0) < 1e-6
    assert abs(res.equity_curve[3] - 10_000.0) < 1e-6
    assert abs(res.final_equity - 10_000.0) < 1e-6
    # Verify exact mp updated at bar 2 even with NaN bar 2 (scans back to bar 1 close=20)
    assert abs(float(md.mp[0, 0]) - 0.5) < 1e-9
    assert abs(float(md.mp[3, 0]) - 1.0) < 1e-9


def test_e3_cn_utc_midnight_prev_day_session_id_alignment_and_freeze_recompute(tmp_path: Path):
    # Bar open times at 16:30 UTC (next day 00:30 Asia/Shanghai) -> UTC date is 1 day BEHIND Asia/Shanghai session_id!
    open_ns = np.array([
        _utc_ns("2025-01-01T16:30:00Z"),  # CN session 2025-01-02
        _utc_ns("2025-01-02T16:30:00Z"),  # CN session 2025-01-03 (ex-date!)
        _utc_ns("2025-01-05T16:30:00Z"),  # CN session 2025-01-06
    ], dtype=np.int64)
    close_ns = open_ns + 5 * HOUR_NS
    raw = np.array([[20.0], [10.0], [10.0]], dtype=np.float64)
    vol = np.array([[1e6], [2e6], [2e6]], dtype=np.float64)

    store = DataFreezeStore(tmp_path / "freeze")
    fid = _seed_freeze(
        store,
        symbols=["CN:000001"],
        open_ns=open_ns,
        close_ns=close_ns,
        raw_open=raw, raw_high=raw, raw_low=raw, raw_close=raw, raw_volume=vol,
        market="CN", calendar_id="XSHG", timezone="Asia/Shanghai",
        mp=np.ones((3, 1)), mv=np.ones((3, 1)),
    )
    ca_extra = {"CN:000001": [{"exDate": "2025-01-03", "splitRatio": 2.0, "cashDividend": 0.0}]}
    md, _, _ = load_market_data_from_freeze(store, fid, {"capital": 100_000.0}, corporate_actions_payload=ca_extra)
    # Bar 0 (CN 2025-01-02) must have mp == 0.5 and bar 1 (CN 2025-01-03, ex-date) must have mp == 1.0!
    assert abs(float(md.mp[0, 0]) - 0.5) < 1e-9
    assert abs(float(md.mp[1, 0]) - 1.0) < 1e-9
    assert abs(float(md.bwd_close[0, 0]) - 10.0) < 1e-9


def test_e3_short_reverse_split_to_zero_and_queued_and_zombie_order_adjustment():
    days = _weekday_dates(date(2025, 2, 3), 5)
    open_ns = np.array([_utc_ns(f"{d.isoformat()}T14:30:00Z") for d in days], dtype=np.int64)
    close_ns = open_ns + 6 * HOUR_NS
    # Pre-split price 10.0 on bars 0-1, 1-for-5 reverse split (ratio=0.2) on bar 2 -> price 50.0
    raw = np.array([[10.0], [10.0], [50.0], [50.0], [50.0]], dtype=np.float64)
    vol = np.full((5, 1), 1e6)
    ca = CorporateAction(
        symbol_idx=0,
        ex_date=days[2].isoformat(),
        ex_session_id=days[2].toordinal(),
        ex_time_ns=int(open_ns[2]),
        split_ratio=0.2,
        cash_dividend=0.0,
    )
    spec = InstrumentSpec(
        symbol="US:RVS", instrument_id="US:RVS", market="US",
        currency="USD", timezone="America/New_York", calendar_id="XNYS",
        min_qty=1.0, qty_step=1.0, commission_per_share=0.0, commission_min=0.0,
        leverage=2.0, borrow_rate_annual=0.0, margin_interest_rate_annual=0.0,
    )
    md = build_market_data(
        specs=[spec], open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=raw, raw_high=raw, raw_low=raw, raw_close=raw, raw_volume=vol,
        corporate_actions=[[ca]],
    )

    zombie_statuses: list[int] = []

    class ShortReverseSplit:
        def __init__(self):
            self.zombie_order = None
            self.queued_order = None

        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                # Short 2 shares @ 10 (fills bar 1 open -> short proceeds 20 locked)
                ctx.broker.sell("US:RVS", 2.0)
            elif ctx.bar_index == 1:
                # Resting reduce_only stop order AND queued nextOpen buy order across reverse split
                self.zombie_order = ctx.broker.stop_market("US:RVS", "buy", 2.0, 12.0, reduce_only=True)
                self.queued_order = ctx.broker.buy("US:RVS", 5.0, fill_on="nextOpen")
            elif ctx.bar_index == 2:
                zombie_statuses.append(self.zombie_order.status)

    strat = ShortReverseSplit()
    cfg = EngineConfig(initial_capital=10_000.0, currency="USD", fill_mode="nextOpen", shorting="allowed")
    res = ClockEngine(md, strat, cfg).run()

    # Short 2 shares * 0.2 = 0.4 -> rounds to 0 shares! Cash-in-lieu debits 20, locked short proceeds (20) released -> net 0!
    assert abs(res.equity_curve[1] - 10_000.0) < 1e-6
    assert abs(res.equity_curve[2] - 10_000.0) < 1e-6
    # TradeRecord recorded with exit_by == "corporate_action" and closed_pnls non-empty
    assert any(tr.exit_by == "corporate_action" for tr in res.trades)
    assert len(res.closed_pnls) >= 1
    # Zombie reduce_only order cancelled when position collapsed to 0
    assert zombie_statuses == [OrderStatus.CANCELLED]
    # Queued nextOpen order was scaled from 5 -> 1 share on reverse split (0.2)
    assert strat.queued_order.qty == pytest.approx(1.0)


# ── E4: Reversals, 1x short-then-buy, affordability phase price, bankruptcy, fast-bar parity ──

def test_e4_reversal_margin_check_and_fee_proration():
    days = _weekday_dates(date(2025, 3, 3), 5)
    open_ns = np.array([_utc_ns(f"{d.isoformat()}T00:00:00Z") for d in days], dtype=np.int64)
    close_ns = open_ns + 6 * HOUR_NS
    raw = np.full((5, 1), 100.0)
    vol = np.full((5, 1), 1e7)
    spec = InstrumentSpec(
        symbol="OKX:ETH-USDT-SWAP", instrument_id="OKX:ETH-USDT-SWAP", market="CRYPTO_PERP",
        asset_class="swap", currency="USDT", timezone="UTC", calendar_id="24_7",
        min_qty=0.1, qty_step=0.1, leverage=2.0, taker_fee=0.001, maker_fee=0.001,
    )
    md = build_market_data(
        specs=[spec], open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=raw, raw_high=raw, raw_low=raw, raw_close=raw, raw_volume=vol,
    )

    rejects: list[str] = []

    class HugeReversal:
        oversize = True

        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("OKX:ETH-USDT-SWAP", 10.0)  # 1000 notional (IM 500)
            elif ctx.bar_index == 1 and self.oversize:
                # Close +10, then reject the portion that exceeds available initial margin.
                ctx.broker.sell("OKX:ETH-USDT-SWAP", 10_000.0)
            elif ctx.bar_index == 2 and not self.oversize:
                # Valid reversal from +10 to -10 (qty 20 -> 10 closing + 10 opening, IM 500 <= ~1000)
                ctx.broker.sell("OKX:ETH-USDT-SWAP", 20.0)

        def on_order_rejected(self, ctx, order):
            rejects.append(order.reason)

    cfg = EngineConfig(initial_capital=1_000.0, currency="USDT", fill_mode="nextOpen", shorting="allowed")
    cfg.max_position = 10
    oversized = ClockEngine(md, HugeReversal(), cfg).run()
    assert "insufficient_margin" in rejects
    assert oversized.orders[-1].status == OrderStatus.PARTIALLY_FILLED
    # v0.3.9: Margin accounts symmetrically floor-round the opening leg to max affordable qty after closing +10.
    assert oversized.orders[-1].filled_qty > 10.0
    assert oversized.orders[-1].filled_qty < 10_000.0
    assert oversized.holdings_daily[-1, 0] < 0.0
    normal = HugeReversal()
    normal.oversize = False
    res = ClockEngine(md, normal, cfg).run()
    # Closing trade + open-at-end reversed short trade: fees pro-rated 50/50 (each gets half of bar-3 fill fee)
    closed_tr = [tr for tr in res.trades if tr.exit_bar is not None]
    open_tr = [tr for tr in res.trades if tr.exit_bar is None]
    assert len(closed_tr) == 1 and len(open_tr) == 1
    # Bar 1 buy fee = 1.0, Bar 3 sell 20 fee = 2.0 (1.0 closing, 1.0 opening)
    assert closed_tr[0].fees == pytest.approx(2.0, rel=1e-6)
    assert open_tr[0].fees == pytest.approx(1.0, rel=1e-6)


def test_e4_stock_margin_1x_short_then_buy_enforces_free_im():
    days = _weekday_dates(date(2025, 3, 10), 5)
    open_ns = np.array([_utc_ns(f"{d.isoformat()}T14:30:00Z") for d in days], dtype=np.int64)
    close_ns = open_ns + 6 * HOUR_NS
    raw = np.full((5, 2), 100.0)
    vol = np.full((5, 2), 1e7)
    specs = [
        InstrumentSpec(
            symbol=f"US:S{i}", instrument_id=f"US:S{i}", market="US",
            currency="USD", timezone="America/New_York", calendar_id="XNYS",
            min_qty=1.0, qty_step=1.0, leverage=1.0,
            commission_per_share=0.0, commission_min=0.0,
            borrow_rate_annual=0.0, margin_interest_rate_annual=0.0,
        )
        for i in range(2)
    ]
    md = build_market_data(
        specs=specs, open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=raw, raw_high=raw, raw_low=raw, raw_close=raw, raw_volume=vol,
    )
    rejects: list[tuple[str, str]] = []

    class ShortThenBuy:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                # Short 100 shares of S0 ($10,000 notional = 100% of 1x capital -> 0 free_im left!)
                ctx.broker.sell("US:S0", 100.0)
            elif ctx.bar_index == 1:
                # Try buying 50 shares of S1 ($5,000) while short proceeds are locked -> MUST reject!
                ctx.broker.buy("US:S1", 50.0)

        def on_order_rejected(self, ctx, order):
            rejects.append((order.symbol, order.reason))

    cfg = EngineConfig(initial_capital=10_000.0, currency="USD", fill_mode="nextOpen", shorting="allowed")
    ClockEngine(md, ShortThenBuy(), cfg).run()
    assert ("US:S1", "insufficient_margin") in rejects


def test_e4_bankruptcy_without_liquidation_and_fast_bar_parity():
    days = _weekday_dates(date(2025, 4, 1), 6)
    open_ns = np.array([_utc_ns(f"{d.isoformat()}T00:00:00Z") for d in days], dtype=np.int64)
    close_ns = open_ns + 6 * HOUR_NS
    # Long 100 @ 100 with 2x leverage (cash 5,000, notional 10,000); on bar 2 drops to 40 -> equity = 5000 - 6000 = -1000!
    raw_o = np.array([[100.0], [100.0], [40.0], [120.0], [120.0], [120.0]])
    raw_h = np.array([[101.0], [101.0], [45.0], [125.0], [125.0], [125.0]])
    raw_l = np.array([[99.0], [99.0], [35.0], [115.0], [115.0], [115.0]])
    raw_c = np.array([[100.0], [100.0], [40.0], [120.0], [120.0], [120.0]])
    vol = np.full((6, 1), 1e7)
    spec = InstrumentSpec(
        symbol="OKX:SOL-USDT-SWAP", instrument_id="OKX:SOL-USDT-SWAP", market="CRYPTO_PERP",
        asset_class="swap", currency="USDT", timezone="UTC", calendar_id="24_7",
        min_qty=1.0, qty_step=1.0, leverage=2.0, liquidation_enabled=False, taker_fee=0.0, maker_fee=0.0,
    )
    md = build_market_data(
        specs=[spec], open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=raw_o, raw_high=raw_h, raw_low=raw_l, raw_close=raw_c, raw_volume=vol,
    )

    class BuyAndHold:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("OKX:SOL-USDT-SWAP", 100.0)

    cfg_full = EngineConfig(
        initial_capital=5_000.0, currency="USDT", fill_mode="nextOpen",
        shorting="allowed", max_position=2, liquidation_enabled=False, lightweight=False,
    )
    cfg_fast = EngineConfig(
        initial_capital=5_000.0, currency="USDT", fill_mode="nextOpen",
        shorting="allowed", max_position=2, liquidation_enabled=False, lightweight=True,
    )
    res_full = ClockEngine(md, BuyAndHold(), cfg_full).run()
    res_fast = ClockEngine(md, BuyAndHold(), cfg_fast).run()

    assert res_full.bankrupt is True and res_full.bankrupt_bar == 2
    assert res_fast.bankrupt is True and res_fast.bankrupt_bar == 2
    assert res_full.final_equity == 0.0 and res_fast.final_equity == 0.0
    assert np.allclose(res_full.equity_curve, res_fast.equity_curve)
    # Position must have been liquidated on bankruptcy (no dangling open trade)
    assert all(tr.exit_bar is not None for tr in res_full.trades)


def test_e4_trigger_clamping_partial_fill_weighted_avg_and_reduce_only_completion():
    days = _weekday_dates(date(2025, 4, 7), 6)
    open_ns = np.array([_utc_ns(f"{d.isoformat()}T14:30:00Z") for d in days], dtype=np.int64)
    close_ns = open_ns + 6 * HOUR_NS
    # Volume cap 10% of volume=500 -> max 50 shares/bar -> 100-share limit buy fills 50 @ 100 (bar 1) + 50 @ 90 (bar 2)
    raw_o = np.array([[100.0], [100.0], [90.0], [90.0], [80.0], [80.0]])
    raw_h = np.array([[102.0], [102.0], [92.0], [92.0], [82.0], [82.0]])
    raw_l = np.array([[98.0], [98.0], [88.0], [88.0], [78.0], [78.0]])
    raw_c = np.array([[100.0], [100.0], [90.0], [90.0], [80.0], [80.0]])
    vol = np.full((6, 1), 500.0)
    spec = InstrumentSpec(
        symbol="US:CAP", instrument_id="US:CAP", market="US",
        currency="USD", timezone="America/New_York", calendar_id="XNYS",
        min_qty=1.0, qty_step=1.0, volume_cap_pct=10.0,
        commission_per_share=0.0, commission_min=0.0,
    )
    md = build_market_data(
        specs=[spec], open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=raw_o, raw_high=raw_h, raw_low=raw_l, raw_close=raw_c, raw_volume=vol,
    )

    class PartialThenClose:
        def __init__(self):
            self.lim_order = None
            self.ro_order = None

        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                self.lim_order = ctx.broker.limit("US:CAP", "buy", 100.0, 105.0)
            elif ctx.bar_index == 2:
                # Submit reduce_only sell for 200 (position is only 100; vol cap 50/bar -> 50 on bar 3, 50 on bar 4 -> pos==0!)
                self.ro_order = ctx.broker.limit("US:CAP", "sell", 200.0, 75.0, reduce_only=True)

    strat = PartialThenClose()
    cfg = EngineConfig(initial_capital=100_000.0, currency="USD", fill_mode="nextOpen", shorting="off")
    ClockEngine(md, strat, cfg).run()
    # Weighted avg fill price of 50 @ 100 + 50 @ 90 = 95.0!
    assert strat.lim_order.status == OrderStatus.FILLED
    assert strat.lim_order.avg_fill_price == pytest.approx(95.0, rel=1e-6)
    # Reduce-only order of qty 200 completes as FILLED as soon as position reaches 0 (after filling 100)!
    assert strat.ro_order.filled_qty == pytest.approx(100.0)
    assert strat.ro_order.status == OrderStatus.FILLED


# ── E5: DelistedAt, closeTime/calendarId, CN/HK daily dates, causal lookahead check, tempSignal security ──

def test_e5_delisted_at_does_not_fire_before_delisting_and_fires_when_reached():
    days = _weekday_dates(date(2025, 5, 1), 6)
    open_ns = np.array([_utc_ns(f"{d.isoformat()}T14:30:00Z") for d in days], dtype=np.int64)
    close_ns = open_ns + 6 * HOUR_NS
    raw = np.full((6, 1), 50.0)
    vol = np.full((6, 1), 1e6)

    # Future delisting 30 days AFTER dataset ends -> must NOT exit:delisted
    spec_future = InstrumentSpec(
        symbol="US:DL", instrument_id="US:DL", market="US",
        timezone="America/New_York", calendar_id="XNYS",
        delisted_at_ns=_utc_ns("2025-07-01T23:59:59Z"),
        commission_per_share=0.0, commission_min=0.0,
    )
    md_future = build_market_data(
        specs=[spec_future], open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=raw, raw_high=raw, raw_low=raw, raw_close=raw, raw_volume=vol,
    )

    class HoldOnce:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("US:DL", 10.0)

    cfg = EngineConfig(initial_capital=10_000.0, currency="USD", fill_mode="nextOpen", shorting="off")
    res_future = ClockEngine(md_future, HoldOnce(), cfg).run()
    assert not any(tr.exit_by == "delisted" for tr in res_future.trades)
    assert any(tr.exit_bar is None for tr in res_future.trades)

    # Delisting AT bar 4 -> MUST fire exit:delisted at bar 4!
    spec_reached = InstrumentSpec(
        symbol="US:DL", instrument_id="US:DL", market="US",
        timezone="America/New_York", calendar_id="XNYS",
        delisted_at_ns=int(close_ns[4]),
        commission_per_share=0.0, commission_min=0.0,
    )
    md_reached = build_market_data(
        specs=[spec_reached], open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=raw, raw_high=raw, raw_low=raw, raw_close=raw, raw_volume=vol,
    )
    res_reached = ClockEngine(md_reached, HoldOnce(), cfg).run()
    assert any(tr.exit_by == "delisted" and tr.exit_bar == 4 for tr in res_reached.trades)


def test_e5_lookahead_clean_for_us_margin_holidays_and_crypto_1h_funding():
    # (a) US stock margin across Fri->Mon + a 3-day holiday gap (Tue skipped!)
    us_dates = [
        date(2025, 1, 2), date(2025, 1, 3),  # Thu, Fri (Fri->Mon = 3d)
        date(2025, 1, 6), date(2025, 1, 8),  # Mon, Wed (Tue holiday!)
        date(2025, 1, 9), date(2025, 1, 10),
        date(2025, 1, 13), date(2025, 1, 14),
        date(2025, 1, 15), date(2025, 1, 16),
    ]
    open_ns = np.array([_utc_ns(f"{d.isoformat()}T14:30:00Z") for d in us_dates], dtype=np.int64)
    close_ns = open_ns + 6 * HOUR_NS
    n = len(us_dates)
    raw = np.linspace(100.0, 105.0, n)[:, None]
    vol = np.full((n, 1), 1e6)
    us_spec = InstrumentSpec(
        symbol="US:MRG", instrument_id="US:MRG", market="US",
        currency="USD", timezone="America/New_York", calendar_id="XNYS",
        leverage=2.0, borrow_rate_annual=0.05, margin_interest_rate_annual=0.06,
        commission_per_share=0.0, commission_min=0.0,
    )
    md_us = build_market_data(
        specs=[us_spec], open_times_ns=open_ns, close_times_ns=close_ns,
        session_calendar=[day.toordinal() for day in (*us_dates, date(2025, 1, 17))],
        raw_open=raw, raw_high=raw, raw_low=raw, raw_close=raw, raw_volume=vol,
    )
    src_short = """
class Strategy:
    def on_bars(self, ctx, bars):
        if ctx.bar_index == 0:
            ctx.broker.sell("US:MRG", 100.0)
"""
    cfg_us = EngineConfig(initial_capital=10_000.0, currency="USD", fill_mode="nextOpen", shorting="allowed")
    for frac in (0.3, 0.5, 0.7):
        la_us = run_lookahead_check(
            md_us,
            lambda p: instantiate_strategy_from_source(src_short, p),
            cfg_us,
            cut_fraction=frac,
        )
        assert la_us["status"] == "clean", la_us

    # (b) Crypto Perp 1h with funding at exact bar close boundaries (open_ns[i] == close_ns[i-1])
    n_h = 32
    h_open = _utc_ns("2025-01-01T00:00:00Z") + np.arange(n_h, dtype=np.int64) * HOUR_NS
    h_close = h_open + HOUR_NS
    h_raw = np.full((n_h, 1), 50_000.0)
    h_vol = np.full((n_h, 1), 500.0)
    perp_spec = InstrumentSpec(
        symbol="OKX:BTC-USDT-SWAP", instrument_id="OKX:BTC-USDT-SWAP", market="CRYPTO_PERP",
        asset_class="swap", currency="USDT", timezone="UTC", calendar_id="24_7",
        min_qty=0.01, qty_step=0.01, leverage=3.0, taker_fee=0.0, maker_fee=0.0,
    )
    funding = [FundingEvent(0, int(h_open[i]), 0.001, 50_000.0) for i in range(0, n_h, 8)]
    md_perp = build_market_data(
        specs=[perp_spec], open_times_ns=h_open, close_times_ns=h_close,
        raw_open=h_raw, raw_high=h_raw, raw_low=h_raw, raw_close=h_raw, raw_volume=h_vol,
        funding_events=[funding],
    )
    src_perp = """
class Strategy:
    def on_bars(self, ctx, bars):
        if ctx.bar_index == 0:
            ctx.broker.buy("OKX:BTC-USDT-SWAP", 1.0)
"""
    cfg_perp = EngineConfig(initial_capital=100_000.0, currency="USDT", fill_mode="nextOpen", shorting="allowed")
    for frac in (0.25, 0.5, 0.75):
        la_perp = run_lookahead_check(
            md_perp,
            lambda p: instantiate_strategy_from_source(src_perp, p),
            cfg_perp,
            cut_fraction=frac,
        )
        assert la_perp["status"] == "clean", la_perp


def test_e5_cn_daily_dates_no_minus_1d_shift_and_fallback_close_time(tmp_path: Path):
    # Bar opens at 2025-01-01T16:30:00Z = 2025-01-02 00:30 Asia/Shanghai
    open_ns = np.array([
        _utc_ns("2025-01-01T16:30:00Z"),
        _utc_ns("2025-01-02T16:30:00Z"),
        _utc_ns("2025-01-05T16:30:00Z"),
    ], dtype=np.int64)
    raw = np.array([[10.0], [11.0], [12.0]], dtype=np.float64)
    vol = np.full((3, 1), 1e6)
    store = DataFreezeStore(tmp_path / "freeze")
    # This fixture records an end-of-interval close strictly before the next open.
    fid = _seed_freeze(
        store,
        symbols=["CN:600000"],
        open_ns=open_ns,
        close_ns=open_ns + int(14.5 * HOUR_NS),
        raw_open=raw, raw_high=raw, raw_low=raw, raw_close=raw, raw_volume=vol,
        market="CN", calendar_id="XSHG", timezone="Asia/Shanghai",
    )
    md, cfg, _ = load_market_data_from_freeze(store, fid, {"capital": 100_000.0})
    assert int(md.close_times_ns[0]) < int(md.open_times_ns[1])

    class Hold:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("CN:600000", 100.0)

    res = ClockEngine(md, Hold(), cfg).run()
    rep = build_report(res, md, cfg)
    dates = [r["date"] for r in rep["tables"]["daily"]]
    assert dates == ["2025-01-02", "2025-01-03", "2025-01-06"]
    assert rep["sections"]["equity"]["figures"]["equity"]["data"][0]["x"][:3] == ["2025-01-02", "2025-01-03", "2025-01-06"]
    assert rep["tables"]["daily"][0]["closeTime"] == int(md.close_times_ns[0]) // 1_000_000
    bounds = session_time_bounds_from_freeze(store, fid)
    assert "2025-01-02" in bounds and bounds["2025-01-02"][0] == int(open_ns[0])


def test_e5_temp_signal_path_boundary_date_mapping_and_safe_unlink(tmp_path: Path):
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir()
    staging_dir = tmp_path / "data" / "run-staging" / "run-1"
    staging_dir.mkdir(parents=True)
    outside = tmp_path / "outside.csv"
    outside.write_text("date,instrument,value\n2025-01-02,US:AAPL,1.0\n", encoding="utf-8")

    # Outside allowed_roots MUST be rejected
    with pytest.raises(ContractError):
        load_temp_signal_frame({"path": str(outside)}, allowed_roots=[ws_dir, staging_dir])

    # Missing allowed_roots MUST be rejected
    with pytest.raises(ContractError):
        load_temp_signal_frame({"path": str(outside)}, allowed_roots=None)

    # Inside workspace with date-only CSV + session_times -> maps to exchange close/open ns!
    in_ws = ws_dir / "sig.csv"
    in_ws.write_text("date,instrument,value\n2025-01-02,US:AAPL,1.5\n", encoding="utf-8")
    open_t = _utc_ns("2025-01-02T14:30:00Z")
    close_t = _utc_ns("2025-01-02T21:00:00Z")
    with pytest.raises(ContractError, match="timingRule"):
        load_temp_signal_frame({"path": str(in_ws)}, allowed_roots=[ws_dir],
                               session_times={"2025-01-02": (open_t, close_t)})
    df_close = load_temp_signal_frame(
        {"path": str(in_ws), "timingRule": "closeAt"},
        allowed_roots=[ws_dir],
        session_times={"2025-01-02": (open_t, close_t)},
    )
    assert int(df_close["availableAt"].iloc[0].as_unit("ns").value) == close_t

    df_open = load_temp_signal_frame(
        {"path": str(in_ws), "timingRule": "openAt"},
        allowed_roots=[ws_dir],
        session_times={"2025-01-02": (open_t, close_t)},
    )
    assert int(df_open["availableAt"].iloc[0].as_unit("ns").value) == open_t

    # _safe_unlink_staging NEVER deletes outside <data_dir>/run-staging, DOES delete inside it
    data_dir = tmp_path / "data"
    _safe_unlink_staging(in_ws, data_dir)
    assert in_ws.exists()
    staged_file = staging_dir / "temp.parquet"
    staged_file.write_bytes(b"abc")
    _safe_unlink_staging(staged_file, data_dir)
    assert not staged_file.exists()


# ── E6: Walk-Forward, Sweep cancellation, Run-by-Year warmup, TIF, FX, Commission, Settings, API/Docs ──

def test_e6_walk_forward_stats_warmup_errors_last_bar_and_handoff():
    days = _weekday_dates(date(2022, 1, 3), 260)
    open_ns = np.array([_utc_ns(f"{d.isoformat()}T14:30:00Z") for d in days], dtype=np.int64)
    close_ns = open_ns + 6 * HOUR_NS
    n = len(days)
    rng = np.random.default_rng(123)
    close = 100.0 * np.exp(np.cumsum(rng.normal(0.001, 0.012, size=n)))
    open_p = np.concatenate(([100.0], close[:-1]))
    spec = InstrumentSpec(
        symbol="US:WF", instrument_id="US:WF", market="US",
        timezone="America/New_York", calendar_id="XNYS",
        commission_per_share=0.0, commission_min=0.0,
    )
    md = build_market_data(
        specs=[spec], open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=open_p[:, None], raw_high=(np.maximum(open_p, close) * 1.01)[:, None],
        raw_low=(np.minimum(open_p, close) * 0.99)[:, None], raw_close=close[:, None],
        raw_volume=np.full((n, 1), 1e6),
    )
    src = """
class Strategy:
    def on_start(self, ctx):
        self.w = int(ctx.params.get("w", 5))
        if self.w < 0:
            raise RuntimeError("bad_param_combo")
        ctx.indicators.sma("ma", self.w)

    def on_bars(self, ctx, bars):
        v = ctx.indicator("ma", "US:WF")
        if v == v:
            if bars["US:WF"].close > v and ctx.portfolio.position_qty("US:WF") == 0:
                ctx.broker.target_weight("US:WF", 0.9)
            elif bars["US:WF"].close < v and ctx.portfolio.position_qty("US:WF") > 0:
                ctx.broker.close("US:WF")
"""
    cfg = EngineConfig(initial_capital=100_000.0, currency="USD", fill_mode="nextOpen", shorting="off")
    wf = run_walk_forward(
        md,
        axes=[{"name": "w", "values": [-1, 5, 15]}],
        config=cfg,
        strategy_factory=lambda p: instantiate_strategy_from_source(src, p),
        window_type="rolling",
        train_months=4,
        test_months=2,
    )
    assert len(wf["windows"]) >= 2
    assert wf["warmupBars"] == 15
    # Last bar must NOT be dropped
    last_bar_ms = int(open_ns[-1]) // 1_000_000
    assert wf["stitched"][-1][0] == last_bar_ms
    assert len(wf["stitchedDates"]) == len(wf["stitched"])
    assert len(wf["stitchedCloseTimes"]) == len(wf["stitched"])
    # Failed combo w=-1 was recorded instead of silently swallowed!
    assert wf["windows"][0]["trainFailedCount"] == 1
    assert any("bad_param_combo" in e["error"] for e in wf["windows"][0]["trainErrors"])
    # Stitched stats include real OOS trades & turnover (not zeroed!)
    assert (wf["stitchedStats"].get("trades") or 0) > 0
    assert (wf["stitchedStats"].get("turnover") or 0) > 0

    # If ALL combos fail -> must raise ValueError!
    with pytest.raises(ValueError, match="failed"):
        run_walk_forward(
            md,
            axes=[{"name": "w", "values": [-1, -2]}],
            config=cfg,
            strategy_factory=lambda p: instantiate_strategy_from_source(src, p),
            window_type="rolling",
            train_months=4,
            test_months=2,
        )


def test_e6_run_by_year_slices_warmup_and_run_sweep_cancels_tasks_on_error():
    days = _weekday_dates(date(2023, 10, 1), 160)
    open_ns = np.array([_utc_ns(f"{d.isoformat()}T14:30:00Z") for d in days], dtype=np.int64)
    close_ns = open_ns + 6 * HOUR_NS
    n = len(days)
    close = np.linspace(100.0, 150.0, n)
    spec = InstrumentSpec(
        symbol="US:YR", instrument_id="US:YR", market="US",
        timezone="America/New_York", calendar_id="XNYS",
        commission_per_share=0.0, commission_min=0.0,
    )
    md = build_market_data(
        specs=[spec], open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=close[:, None], raw_high=close[:, None], raw_low=close[:, None],
        raw_close=close[:, None], raw_volume=np.full((n, 1), 1e6),
    )
    src = """
class Strategy:
    def on_bars(self, ctx, bars):
        if ctx.portfolio.position_qty("US:YR") == 0:
            ctx.broker.target_weight("US:YR", 0.9)
"""
    cfg = EngineConfig(initial_capital=100_000.0, currency="USD", fill_mode="nextOpen", shorting="off")
    by_year = run_by_year(md, lambda p: instantiate_strategy_from_source(src, p), cfg, warmup_bars=15)
    assert len(by_year["years"]) == 2
    # Each year's bar count excludes warmup bars
    assert all(y["bars"] > 0 for y in by_year["years"])

    # Sweep cancellation safety: fake pool whose 1st task raises and 2nd task waits -> must cancel & release shm!
    class _FailingPool:
        max_workers = 4

        def __init__(self):
            self.released = False
            self.cancelled_count = 0

        def create_shared_arrays(self, _arrays):
            return {"open_times_ns": SimpleNamespace(name="fake-shm")}

        def release_block(self, _name):
            self.released = True

        async def submit(self, _mod, _fn, payload, shared_blocks=None):
            if payload["chunk"][0][0] == 0:
                await asyncio.sleep(0.01)
                raise RuntimeError("boom_chunk")
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                self.cancelled_count += 1
                raise

    pool = _FailingPool()
    with pytest.raises(RuntimeError, match="boom_chunk"):
        asyncio.run(
            run_sweep(
                md,
                axes=[{"name": "x", "values": list(range(20))}],
                config=cfg,
                source=src,
                pool=pool,
            )
        )
    assert pool.released is True
    assert pool.cancelled_count >= 1


def test_e6_gfd_ioc_open_orders_commission_zero_fx_mark_trigger_and_indicators(tmp_path: Path):
    # 1) GFD expires on US session close & IOC expires immediately if unfilled; broker.open_orders() includes queued!
    days = _weekday_dates(date(2025, 6, 2), 5)
    open_ns = np.array([_utc_ns(f"{d.isoformat()}T14:30:00Z") for d in days], dtype=np.int64)
    close_ns = open_ns + 6 * HOUR_NS
    raw = np.full((5, 1), 100.0)
    vol = np.full((5, 1), 1e6)
    spec = InstrumentSpec(
        symbol="US:TIF", instrument_id="US:TIF", market="US",
        timezone="America/New_York", calendar_id="XNYS",
        commission_per_share=0.0, commission_min=0.0,
    )
    md = build_market_data(
        specs=[spec], open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=raw, raw_high=raw, raw_low=raw, raw_close=raw, raw_volume=vol,
    )
    seen_queued_len: list[int] = []

    class TifTester:
        def __init__(self):
            self.gfd = None
            self.ioc = None

        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                self.gfd = ctx.broker.limit("US:TIF", "buy", 10.0, 50.0, tif=TimeInForce.GFD)
                self.ioc = ctx.broker.limit("US:TIF", "buy", 10.0, 50.0, tif=TimeInForce.IOC)
                ctx.broker.buy("US:TIF", 1.0, fill_on="nextOpen")
                seen_queued_len.append(len(ctx.broker.open_orders("US:TIF")))

    strat = TifTester()
    cfg = EngineConfig(initial_capital=10_000.0, currency="USD", fill_mode="nextOpen", shorting="off")
    ClockEngine(md, strat, cfg).run()
    assert seen_queued_len == [3]
    assert strat.gfd.status == OrderStatus.EXPIRED
    assert strat.ioc.status == OrderStatus.EXPIRED and strat.ioc.reason == "ioc_expired"

    # 2) commissionBps: 0.0 -> zero fees (not overridden by default per-share $0.005 / $1 min!)
    store = DataFreezeStore(tmp_path / "freeze")
    fid = _seed_freeze(
        store, symbols=["US:ZERO"], open_ns=open_ns, close_ns=close_ns,
        raw_open=raw, raw_high=raw, raw_low=raw, raw_close=raw, raw_volume=vol,
    )
    md_z, cfg_z, _ = load_market_data_from_freeze(
        store, fid, {"capital": 10_000.0, "costs": {"commissionBps": 0.0}},
    )
    assert md_z.specs[0].commission_rate == 0.0
    assert md_z.specs[0].commission_per_share == 0.0
    assert md_z.specs[0].commission_min == 0.0
    assert cfg_z.default_trigger_basis == TriggerBasis.LAST
    with pytest.raises(ContractError, match="perpetual"):
        load_market_data_from_freeze(store, fid, {"exchange": {"stopTrigger": "mark"}})
    target = "OKX:BTC"
    perp = _seed_freeze(
        store, symbols=[target], open_ns=open_ns, close_ns=close_ns,
        market="CRYPTO_PERP", asset_class="crypto", calendar_id="24_7", timezone="UTC",
        raw_open=raw, raw_high=raw, raw_low=raw, raw_close=raw, raw_volume=vol,
        extras={"mark": {"byInstrument": {target: [
            {"time": int(stamp) // 1_000_000, "open": 101, "high": 102, "low": 99, "close": 100} for stamp in open_ns
        ]}}},
    )
    md_p, cfg_p, _ = load_market_data_from_freeze(store, perp, {"exchange": {"stopTrigger": "mark"}})
    assert cfg_p.default_trigger_basis == TriggerBasis.MARK
    assert md_p.mark_low[0, 0] == 99

    # 3) FX symbol with underscore ("FX:XAU_USD") and full spec overrides
    fx_spec = fx_spec_from_terms("FX:XAU_USD", precious_fx_terms("XAUUSD"), currency="USD")
    assert fx_spec.currency == "USD"
    fid_fx = _seed_freeze(
        store, symbols=["FX:XAU_USD"], open_ns=open_ns, close_ns=close_ns,
        raw_open=raw, raw_high=raw, raw_low=raw, raw_close=raw, raw_volume=vol,
        market="FX", asset_class="metal", calendar_id="24_5", timezone="UTC",
    )
    md_fx, _, _ = load_market_data_from_freeze(
        store, fid_fx,
        {
            "capital": 50_000.0,
            "currency": "USD",
            "costs": {"slippageBps": 3.0, "impact": 0.25, "volumeCapPct": 0.05, "halfSpreadAbs": 0.4},
            "exchange": {"liquidation": False},
        },
        terms_by_id={"FX:XAU_USD": {"delistedAt": "2026-01-01"}},
    )
    assert md_fx.specs[0].slippage_bps == pytest.approx(3.0)
    assert md_fx.specs[0].impact_coeff == pytest.approx(0.25)
    assert md_fx.specs[0].volume_cap_pct == pytest.approx(0.05)
    assert md_fx.specs[0].liquidation_enabled is False
    assert md_fx.specs[0].half_spread_abs == pytest.approx(0.4)
    assert md_fx.specs[0].delisted_at_ns is not None

    # 4) Indicators unknown field raises ValueError & row_at returns defensive copy
    class BadFieldStrat:
        def on_start(self, ctx):
            ctx.indicators.register("bad", "sma", 3, field="vwap_typo")

    with pytest.raises(ValueError, match="Unknown indicator field"):
        ClockEngine(md, BadFieldStrat(), cfg).run()

    mutated_checks: list[float] = []

    class MutateRowStrat:
        def on_start(self, ctx):
            ctx.indicators.sma("ma2", 2)

        def on_bars(self, ctx, bars):
            if ctx.bar_index == 2:
                r1 = ctx.indicator_row("ma2")
                r1[0] = -999999.0
                mutated_checks.append(ctx.indicator("ma2", "US:TIF"))

    ClockEngine(md, MutateRowStrat(), cfg).run()
    assert mutated_checks == [pytest.approx(100.0)]


def test_e6_settings_reject_held_out_none_benchmark_none_riskfree_and_most_lost():
    # heldOutFrom: None must be rejected
    with pytest.raises(ContractError):
        validate_settings({"run": {"heldOutFrom": None}})
    with pytest.raises(ContractError):
        validate_settings({"heldOutFrom": None})

    # Fixed riskFree lowers Sharpe; benchmark={"kind":"none"} suppresses benchmark curve
    days = _weekday_dates(date(2025, 1, 2), 70)
    open_ns = np.array([_utc_ns(f"{d.isoformat()}T14:30:00Z") for d in days], dtype=np.int64)
    close_ns = open_ns + 6 * HOUR_NS
    n = len(days)
    # 2 symbols: S0 rises sharply with variation, S1 falls -> non-zero std AND tests mostLost for <= 10 instruments!
    c0 = np.linspace(100.0, 140.0, n) + np.sin(np.arange(n)) * 3.0
    c1 = np.linspace(100.0, 80.0, n)
    raw = np.column_stack([c0, c1])
    vol = np.full((n, 2), 1e6)
    specs = [
        InstrumentSpec(symbol=f"US:P{i}", instrument_id=f"US:P{i}", market="US", commission_per_share=0.0, commission_min=0.0)
        for i in range(2)
    ]
    md = build_market_data(
        specs=specs, open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=raw, raw_high=raw, raw_low=raw, raw_close=raw, raw_volume=vol,
    )

    class HoldBoth:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("US:P0", 100.0)
                ctx.broker.buy("US:P1", 100.0)

    rf_zero, _ = asyncio.run(resolve_risk_free_for_run(None, {"basis": "zero"}, md, 252, "test"))
    rf_high, _ = asyncio.run(resolve_risk_free_for_run(None, {"basis": "fixed", "pct": 10.0}, md, 252, "test"))
    assert rf_zero == 0.0 and rf_high > 0.0
    _, _, bm_mode = asyncio.run(resolve_benchmark_for_run(None, {"kind": "none"}, md, "test"))
    assert bm_mode == "none"

    cfg0 = EngineConfig(initial_capital=100_000.0, currency="USD", annualization=252, risk_free_per_day=rf_zero)
    cfg1 = EngineConfig(initial_capital=100_000.0, currency="USD", annualization=252, risk_free_per_day=rf_high)
    res0 = ClockEngine(md, HoldBoth(), cfg0).run()
    res1 = ClockEngine(md, HoldBoth(), cfg1).run()
    assert res1.stats["sharpe"] < res0.stats["sharpe"]

    rep = build_report(res0, md, cfg0, benchmark_mode=bm_mode)
    assert rep["work"]["benchmark"] == []
    # mostLost MUST list US:P1 even with only 2 instruments
    sectors_sec = rep["sections"]["sectors"]
    assert any(item["instrument"] == "US:P0" and item["pnl"] > 0 for item in sectors_sec["mostMade"])
    assert any(item["instrument"] == "US:P1" and item["pnl"] < 0 for item in sectors_sec["mostLost"])


def test_c3_api_exports_q_strategy_on_bar_and_docs_example_executes():
    from modules.quant.quant_api.strategy import Strategy as NativeStrategyProtocol

    # Round 2 AIQ-02: talyx_quant exports the native Strategy protocol directly (same class as quant_api.strategy.Strategy).
    assert q.Strategy is NativeStrategyProtocol
    assert "Strategy" in q.__all__
    assert hasattr(q, "IndicatorRegistry")
    assert "IndicatorRegistry" in q.__all__

    # Subclassing NativeStrategyProtocol with ONLY on_bar must actually execute on_bar (not base no-op on_bars!)
    days = _weekday_dates(date(2025, 1, 2), 40)
    open_ns = np.array([_utc_ns(f"{d.isoformat()}T14:30:00Z") for d in days], dtype=np.int64)
    close_ns = open_ns + 6 * HOUR_NS
    n = len(days)
    close = 100.0 + 10.0 * np.sin(np.linspace(0.0, 4.0 * math.pi, n))
    spec = InstrumentSpec(symbol="US:DOC", instrument_id="US:DOC", market="US", commission_per_share=0.0, commission_min=0.0)
    md = build_market_data(
        specs=[spec], open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=close[:, None], raw_high=(close * 1.01)[:, None],
        raw_low=(close * 0.99)[:, None], raw_close=close[:, None],
        raw_volume=np.full((n, 1), 1e6),
    )
    seen_on_bar: list[int] = []

    class OnlyOnBar(NativeStrategyProtocol):
        def on_bar(self, ctx, bar):
            seen_on_bar.append(bar.bar_idx)

    cfg = EngineConfig(initial_capital=100_000.0, currency="USD", fill_mode="nextOpen", shorting="off")
    ClockEngine(md, OnlyOnBar(), cfg).run()
    assert len(seen_on_bar) == n

    # Extract the DualEmaTrend Python code block from modules/quant/docs/strategy.md and run it live on ClockEngine!
    doc_text = Path("modules/quant/docs/strategy.md").read_text(encoding="utf-8")
    m = re.search(r"```python\s*\n(.*?)\n```", doc_text, flags=re.DOTALL)
    assert m is not None
    doc_code = m.group(1)
    strat = instantiate_strategy_from_source(doc_code, {"fast": 3, "slow": 8})
    res = ClockEngine(md, strat, cfg).run()
    assert len(res.fills) > 0
    assert len(res.plots) >= 2


def test_adapter_a12_empty_parquet_read_bounds_table_validation_common_dir_and_publish_closetime(tmp_path: Path):
    # A12: _write_parquet_rows handles [{}] without empty-struct crash
    p = tmp_path / "empty_dict.parquet"
    _write_parquet_rows(p, [{}])
    assert p.exists()

    # Full adapter check: <userDir>/common importable, read_run_table traversal rejected,
    # read_run_part bounded <= 18KB, publish_from_run uses closeTime & calendarId!
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    user_dir = tmp_path / "user"
    common_dir = user_dir / "common"
    common_dir.mkdir(parents=True)
    (common_dir / "my_user_helper.py").write_text("WEIGHT = 0.75\n", encoding="utf-8")

    ctx = _FakeCtx(tmp_path / "data", workspace_dir=ws_dir, user_dir=user_dir)
    ctx.data_dir.mkdir(parents=True)
    records = WorkRecords(ctx.data_dir)
    registry = AdapterRegistry()
    adapter = StrategyAdapter()
    registry.register(adapter)
    queue = RunQueue()
    pools = WorkspacePoolManager(queue)
    freeze_store = DataFreezeStore(ctx.data_dir / "data-freeze")
    library = Library(ctx, records, ctx.data_dir)
    store = ObjectStore(ctx, records, registry, library)
    run_store = RunStore(records, queue=queue, common_root=common_dir)
    task_links = TaskLinkRegistry()

    freeze_calls: list[dict[str, Any]] = []

    days = _weekday_dates(date(2025, 1, 2), 20)
    open_ns = np.array([_utc_ns(f"{d.isoformat()}T01:30:00Z") for d in days], dtype=np.int64)
    close_ns = open_ns + 5 * HOUR_NS
    raw = np.linspace(10.0, 12.0, len(days))[:, None]
    vol = np.full((len(days), 1), 1e6)
    fid = _seed_freeze(
        freeze_store,
        symbols=["CN:600000"],
        open_ns=open_ns,
        close_ns=close_ns,
        raw_open=raw, raw_high=raw, raw_low=raw, raw_close=raw, raw_volume=vol,
        market="CN", calendar_id="XSHG", timezone="Asia/Shanghai",
    )

    class _FakeFreezeService:
        async def freeze_bars(self, **kwargs):
            freeze_calls.append(kwargs)
            return {"freezeId": fid}

    services = SimpleNamespace(
        ctx=ctx,
        records=records,
        registry=registry,
        queue=queue,
        pools=pools,
        freeze_store=freeze_store,
        freeze=_FakeFreezeService(),
        library=library,
        store=store,
        run_store=run_store,
        task_links=task_links,
    )
    try:
        code = """
import my_user_helper

class Strategy:
    def on_bars(self, ctx, bars):
        if ctx.bar_index == 0:
            ctx.broker.target_weight("CN:600000", my_user_helper.WEIGHT)
"""
        obj = store.create({
            "kind": "strategy",
            "name": "Common Helper Test",
            "code": code,
            "data": {"symbols": ["CN:600000"], "timeframe": "1d", "start": "2025-01-02"},
            "run": {"capital": 100_000.0, "currency": "CNY", "shorting": "off"},
        }, workspace_id="ws-review")

        summary = asyncio.run(adapter.start_run("single", {"mode": "single", "objectId": obj["id"]}, obj, services, None))
        assert summary["state"] == "completed"
        # Industry must be frozen for historical attribution alongside all execution inputs.
        assert freeze_calls and set(freeze_calls[0].get("extras") or ()) == {"corporate_actions", "limits", "funding", "industry"}

        run_rec = run_store.get(summary["runId"])
        # read_run_part bounded <= 18KB
        part = asyncio.run(adapter.read_run_part("results", {}, run_rec, services))
        assert len(json.dumps(part, ensure_ascii=False).encode("utf-8")) <= 18_000

        # read_run_table rejects invalid/traversal table names
        with pytest.raises(ContractError):
            asyncio.run(adapter.read_run_table("../report", {}, run_rec, services))

        # read_run_table sanitizes NaN values via dataframe_records (strict JSON safe)
        tables_dir = run_store.run_dir(summary["runId"]) / "tables"
        pd.DataFrame([{"date": "2025-01-02", "equity": 100_000.0, "return": float("nan")}]).to_parquet(
            tables_dir / "daily.parquet", index=False
        )
        page = asyncio.run(adapter.read_run_table("daily", {"limit": 10}, run_rec, services))
        col_keys = [c["name"] if isinstance(c, dict) else c for c in page["columns"]]
        row0 = dict(zip(col_keys, page["rows"][0], strict=True))
        assert row0["return"] is None
        json.dumps(page, allow_nan=False)

        # Restore original daily rows check not needed; publish reads from daily.parquet -> rewrite valid row first
        pd.DataFrame([{"date": "2025-01-02", "time": int(open_ns[0]) // 1_000_000, "closeTime": int(close_ns[0]) // 1_000_000, "equity": 100_000.0, "return": 0.01}]).to_parquet(
            tables_dir / "daily.parquet", index=False
        )

        # publish_from_run preserves calendarId and uses closeTime for availableAt!
        pub = asyncio.run(adapter.publish_from_run(run_rec, {"name": "CN Strat Ret"}, services))
        assert pub["kind"] == "strategy_returns"
        ver = library.store.get_version(pub["versionId"])
        assert ver["calendarId"] == "XSHG"
        vals_df = library.store.read_values_frame(pub["versionId"])
        avail_val = vals_df["availableAt"].iloc[0]
        avail_ms = int(avail_val.as_unit("ns").value) // 1_000_000 if isinstance(avail_val, pd.Timestamp) else int(avail_val)
        assert avail_ms == int(close_ns[0]) // 1_000_000
    finally:
        asyncio.run(pools.shutdown_all())
        records.close()


def test_e4_next_close_affordability_uses_close_price_and_perp_mark_liquidation():
    # (a) Phase 3 nextClose affordability in margin account must value existing positions at raw_close (NOT raw_open!)
    days = _weekday_dates(date(2025, 7, 1), 4)
    open_ns = np.array([_utc_ns(f"{d.isoformat()}T14:30:00Z") for d in days], dtype=np.int64)
    close_ns = open_ns + 6 * HOUR_NS
    # Hold 100 of P0 (entry 100 -> $10k notional on $10k capital, 2x lev).
    # On bar 2: P0 opens at 100 (equity=10k -> plenty of margin for P1!), then drops to 20 at close (equity=2k -> IM on P0=1k, free_im=1k < P1 IM=4k!)
    raw_o = np.array([[100.0, 100.0], [100.0, 100.0], [100.0, 100.0], [100.0, 100.0]])
    raw_c = np.array([[100.0, 100.0], [100.0, 100.0], [20.0, 100.0], [20.0, 100.0]])
    raw_h = np.maximum(raw_o, raw_c)
    raw_l = np.minimum(raw_o, raw_c)
    vol = np.full((4, 2), 1e6)
    specs = [
        InstrumentSpec(
            symbol=f"OKX:P{i}-USDT-SWAP", instrument_id=f"OKX:P{i}-USDT-SWAP", market="CRYPTO_PERP",
            asset_class="swap", currency="USDT", timezone="UTC", calendar_id="24_7",
            min_qty=1.0, qty_step=1.0, leverage=2.0, maintenance_margin_rate=0.005,
            taker_fee=0.0, maker_fee=0.0, liquidation_enabled=False,
        )
        for i in range(2)
    ]
    md = build_market_data(
        specs=specs, open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=raw_o, raw_high=raw_h, raw_low=raw_l, raw_close=raw_c, raw_volume=vol,
    )
    rejects: list[str] = []

    class BuyAtCloseMargin:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("OKX:P0-USDT-SWAP", 100.0, fill_on="nextOpen")
            elif ctx.bar_index == 1:
                # 80 units of P1 @ 100 = 8,000 notional -> IM = 4,000; affordable at bar 2 open (free_im=5,000) but NOT at bar 2 close (free_im=1,000)!
                ctx.broker.buy("OKX:P1-USDT-SWAP", 80.0, fill_on="nextClose")

        def on_order_rejected(self, ctx, order):
            rejects.append(order.reason)

    cfg = EngineConfig(
        initial_capital=10_000.0, currency="USDT", fill_mode="nextClose",
        shorting="allowed", max_position=10, liquidation_enabled=False,
    )
    ClockEngine(md, BuyAtCloseMargin(), cfg).run()
    assert "insufficient_margin" in rejects

    # (b) Perp cross-margin liquidation uses mark_low (hits liquidation while raw_low stays safe!)
    raw_p = np.full((4, 1), 100.0)
    mark_o = np.array([[100.0], [100.0], [100.0], [100.0]])
    mark_h = np.array([[100.0], [100.0], [100.0], [100.0]])
    mark_l = np.array([[100.0], [100.0], [89.0], [100.0]])  # 10x long @ 100 -> mark drops to 89 -> equity < MM!
    mark_c = np.array([[100.0], [100.0], [95.0], [100.0]])
    vol1 = np.full((4, 1), 1e6)
    perp_spec = InstrumentSpec(
        symbol="OKX:MARK-USDT-SWAP", instrument_id="OKX:MARK-USDT-SWAP", market="CRYPTO_PERP",
        asset_class="swap", currency="USDT", timezone="UTC", calendar_id="24_7",
        min_qty=1.0, qty_step=1.0, leverage=10.0, maintenance_margin_rate=0.02,
        taker_fee=0.0, maker_fee=0.0,
    )
    md_perp = build_market_data(
        specs=[perp_spec], open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=raw_p, raw_high=raw_p, raw_low=raw_p, raw_close=raw_p, raw_volume=vol1,
        mark_ohlc=(mark_o, mark_h, mark_l, mark_c),
    )

    class Long10x:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("OKX:MARK-USDT-SWAP", 100.0)  # 10,000 notional on 1,000 capital

    cfg_perp = EngineConfig(
        initial_capital=1_000.0, currency="USDT", fill_mode="nextOpen",
        shorting="allowed", max_position=10, liquidation_enabled=True,
    )
    res_perp = ClockEngine(md_perp, Long10x(), cfg_perp).run()
    assert any(tr.exit_by == "liquidation" for tr in res_perp.trades)
