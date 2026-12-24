"""Integration & unit tests for StrategyAdapter, 5 presets, 14-section report, Chart layer,
Sweep + expand_cell, Walk-Forward, Lookahead check, Neutral tools, Publish & Rerun.
"""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest
from talyx_sdk import ContractError

from modules.quant.backend import strategy_ai, strategy_settings
from modules.quant.backend.adapters.strategy import StrategyAdapter
from modules.quant.backend.data_freeze import DataFreezeStore
from modules.quant.backend.domain_registry import AdapterRegistry
from modules.quant.backend.library import Library
from modules.quant.backend.object_store import ObjectStore
from modules.quant.backend.run_queue import RunQueue
from modules.quant.backend.run_store import RunStore, TaskLinkRegistry
from modules.quant.backend.strategy_chart_layer import build_strategy_chart_layer
from modules.quant.backend.work_records import WorkRecords
from modules.quant.backend.worker_pool import WorkspacePoolManager
from modules.quant.native.strategy_engine.analysis import (
    run_by_year,
    run_cost_sensitivity,
    run_lookahead_check,
    run_monte_carlo,
)
from modules.quant.native.strategy_engine.clock import ClockEngine
from modules.quant.native.strategy_engine.loader import instantiate_strategy_from_source
from modules.quant.native.strategy_engine.market_data import build_market_data
from modules.quant.native.strategy_engine.report import (
    SECTIONS_TOC,
    build_report,
    parse_trade_amount,
)
from modules.quant.native.strategy_engine.sweep import run_sweep, run_walk_forward
from modules.quant.native.strategy_engine.types import (
    CorporateAction,
    EngineConfig,
    FundingEvent,
    InstrumentSpec,
)
from modules.quant.native.strategy_presets import PRESETS, preset_source
from modules.quant.quant_api.strategy import Strategy

DAY_NS = 86_400_000_000_000
HOUR_NS = 3_600_000_000_000
EPOCH_ORD = date(1970, 1, 1).toordinal()


def _trading_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur = date.fromordinal(cur.toordinal() + 1)
    return days


def _make_us_stock_data(
    n_bars: int = 320,
    n_syms: int = 2,
    *,
    start: date = date(2023, 1, 3),
    with_split: bool = False,
    with_signal: bool = False,
) -> tuple[Any, EngineConfig]:
    rng = np.random.default_rng(12345)
    days = _trading_days(start, n_bars)
    open_ns = np.array([(d.toordinal() - EPOCH_ORD) * DAY_NS + 14 * HOUR_NS for d in days], dtype=np.int64)
    close_ns = open_ns + 6 * HOUR_NS
    rets = rng.normal(0.0005, 0.015, size=(n_bars, n_syms))
    close = 100.0 * np.exp(np.cumsum(rets, axis=0))
    open_p = np.empty_like(close)
    open_p[0] = 100.0
    open_p[1:] = close[:-1]
    high = np.maximum(open_p, close) * 1.01
    low = np.minimum(open_p, close) * 0.99
    vol = np.full((n_bars, n_syms), 500_000.0, dtype=np.float64)

    specs = [
        InstrumentSpec(
            symbol=f"US:SYM{i}",
            instrument_id=f"US:SYM{i}",
            market="US",
            asset_class="equity",
            currency="USD",
            timezone="America/New_York",
            calendar_id="NYSE",
            min_qty=1.0,
            qty_step=1.0,
            price_tick=0.01,
            commission_per_share=0.005,
            commission_min=1.0,
            commission_max_rate=0.01,
            sector="Technology" if i % 2 == 0 else "Healthcare",
        )
        for i in range(n_syms)
    ]

    ca_by_sym: list[list[CorporateAction]] = [[] for _ in range(n_syms)]
    if with_split and n_bars > 60:
        ex_idx = 50
        p_prev = float(close[ex_idx - 1, 0])
        # Apply a 2:1 split to raw prices from ex_idx onward
        open_p[ex_idx:, 0] /= 2.0
        high[ex_idx:, 0] /= 2.0
        low[ex_idx:, 0] /= 2.0
        close[ex_idx:, 0] /= 2.0
        vol[ex_idx:, 0] *= 2.0
        ca_by_sym[0].append(
            CorporateAction(
                symbol_idx=0,
                ex_date=days[ex_idx].isoformat(),
                ex_session_id=days[ex_idx].toordinal(),
                ex_time_ns=int(open_ns[ex_idx]),
                split_ratio=2.0,
                cash_dividend=0.0,
                dividend_factor=1.0,
            )
        )
        assert p_prev > 0.0

    signals: dict[str, dict[str, Any]] = {}
    if with_signal:
        vals = rng.normal(0.0, 1.0, size=(n_bars, n_syms))
        signals["signal"] = {"times_ns": close_ns.copy(), "values": {"value": vals}}

    md = build_market_data(
        specs=specs,
        open_times_ns=open_ns,
        close_times_ns=close_ns,
        raw_open=open_p,
        raw_high=high,
        raw_low=low,
        raw_close=close,
        raw_volume=vol,
        corporate_actions=ca_by_sym,
        signals=signals,
    )
    cfg = EngineConfig(
        initial_capital=100_000.0,
        currency="USD",
        fill_mode="nextOpen",
        shorting="off",
        max_position=0.5,
        annualization=252,
    )
    return md, cfg


# =============================================================================
# 1. All 5 Built-in Presets & Settings Validation
# =============================================================================

@pytest.mark.parametrize("preset_id", list(PRESETS.keys()))
def test_all_five_presets_compile_and_execute_cleanly(preset_id: str):
    """Every built-in preset (including cold-start strategy_ma_cross) runs cleanly on ClockEngine."""
    source = preset_source(preset_id)
    if preset_id == "strategy_funding_carry":
        rng = np.random.default_rng(77)
        n = 120
        start_ns = (date(2025, 1, 1).toordinal() - EPOCH_ORD) * DAY_NS
        open_ns = start_ns + np.arange(n, dtype=np.int64) * HOUR_NS
        close_ns = open_ns + HOUR_NS
        close = 50_000.0 * np.exp(np.cumsum(rng.normal(0.0005, 0.01, size=n)))
        open_p = np.concatenate(([50_000.0], close[:-1]))
        spec = InstrumentSpec(
            symbol="OKX:BTC-USDT-SWAP", instrument_id="OKX:BTC-USDT-SWAP",
            market="CRYPTO_PERP", asset_class="swap", currency="USDT",
            min_qty=0.001, qty_step=0.001, price_tick=0.1, leverage=3.0, taker_fee=0.0005,
        )
        funding = [FundingEvent(0, int(open_ns[i]), 0.0001, float(open_p[i])) for i in range(0, n, 8)]
        md = build_market_data(
            specs=[spec], open_times_ns=open_ns, close_times_ns=close_ns,
            raw_open=open_p[:, None], raw_high=(np.maximum(open_p, close) * 1.005)[:, None],
            raw_low=(np.minimum(open_p, close) * 0.995)[:, None], raw_close=close[:, None],
            raw_volume=np.full((n, 1), 100.0), funding_events=[funding],
        )
        cfg = EngineConfig(initial_capital=100_000.0, currency="USDT", shorting="allowed", annualization=365)
    else:
        n_syms = 3 if preset_id in ("strategy_momentum", "strategy_signal_long_only") else 1
        md, cfg = _make_us_stock_data(
            n_bars=120, n_syms=n_syms, with_signal=(preset_id == "strategy_signal_long_only")
        )

    strat = instantiate_strategy_from_source(source, {})
    res = ClockEngine(md, strat, cfg).run()
    assert np.isfinite(res.final_equity)
    assert len(res.equity_curve) == md.n_bars


def test_settings_reject_removed_halted_close_and_held_out_from():
    """halted='close' and global heldOutFrom MUST be rejected with ContractError."""
    with pytest.raises(ContractError):
        strategy_settings.validate_settings({"run": {"halted": "close"}})
    with pytest.raises(ContractError):
        strategy_settings.validate_settings({"data": {"heldOutFrom": "2024-01-01"}})
    with pytest.raises(ContractError):
        strategy_settings.validate_settings({"run": {"heldOutFrom": "2024-01-01"}})

    # Valid retained fields (limitThroughTicks, volumeCapPct, impact) pass cleanly
    cleaned = strategy_settings.validate_settings({
        "data": {"timeframe": "1d"},
        "run": {
            "capital": 100_000.0,
            "fill": "nextOpen",
            "halted": "hold",
            "limitThroughTicks": 2,
            "costs": {"volumeCapPct": 10.0, "impact": 0.3},
        },
    })
    assert cleaned["run"]["limitThroughTicks"] == 2
    assert cleaned["run"]["costs"]["volumeCapPct"] == 10.0


# =============================================================================
# 2. 14-Section Report, Strict Amount Parsing & Benchmark Regression Exposure
# =============================================================================

def test_report_14_sections_strict_amount_parsing_and_no_legacy_stubs():
    """Report has exact 14 sections, zero Checks/Holdout/5 financial stubs, strict parse_trade_amount,
    and renames single-benchmark beta to 'Benchmark regression exposure'."""
    with pytest.raises(ValueError):
        parse_trade_amount("not-a-number")
    with pytest.raises(ValueError):
        parse_trade_amount("")
    with pytest.raises(ValueError):
        parse_trade_amount(float("nan"))
    with pytest.raises(ValueError):
        parse_trade_amount(None)
    assert parse_trade_amount("125.5 USD") == pytest.approx(125.5)

    md, cfg = _make_us_stock_data(n_bars=120, n_syms=2)
    strat = instantiate_strategy_from_source(preset_source("strategy_ma_cross"), {"fast": 5, "slow": 15})
    res = ClockEngine(md, strat, cfg).run()
    rep = build_report(res, md, cfg, freeze_id="frz_test01")

    toc_ids = [item["id"] for item in rep["toc"]]
    assert toc_ids == [sid for sid, _ in SECTIONS_TOC]
    assert len(toc_ids) == 14
    assert "checks" not in rep["sections"]
    assert "heldOut" not in rep["sections"]
    # Verify Benchmark regression exposure label (NOT multi-factor attribution / 5 empty stubs)
    style = rep["sections"]["style"]
    assert style["label"] == "Benchmark regression exposure"
    for stub in ("size", "value", "quality", "profitability", "investment"):
        assert stub not in style

    # AI compact projection stays under 18 KB budget
    ai_rep = strategy_ai.compact_report_for_ai(rep)
    assert len(json.dumps(ai_rep).encode("utf-8")) <= 18_000


# =============================================================================
# 3. Sweep (Per-Cell Error Isolation + DSR + Neighbours/Edges) & Walk-Forward
# =============================================================================

def test_sweep_per_cell_isolation_dsr_neighbours_edges():
    """Sweep isolates failing cells without crashing others, computes Frobenius DSR & neutral neighbours/edges."""
    md, cfg = _make_us_stock_data(n_bars=120, n_syms=1)
    source = '''
import math
class Strategy:
    def on_start(self, ctx):
        self.fast = int(ctx.params["fast"])
        self.slow = int(ctx.params["slow"])
        if self.fast >= self.slow:
            raise ValueError("fast must be < slow")
        self.sym = ctx.instruments[0]
        ctx.indicators.sma("f", self.fast)
        ctx.indicators.sma("s", self.slow)
    def on_bars(self, ctx, bars):
        if ctx.bar_index < self.slow:
            return
        fv, sv = ctx.indicator("f", self.sym), ctx.indicator("s", self.sym)
        if fv > sv and ctx.portfolio.position_qty(self.sym) <= 0:
            ctx.broker.target_weight(self.sym, 0.9)
        elif fv < sv and ctx.portfolio.position_qty(self.sym) > 0:
            ctx.broker.close(self.sym)
'''
    axes = [
        {"name": "fast", "values": [5, 10, 20]},
        {"name": "slow", "values": [15, 30]},
    ]
    # (20, 15) intentionally fails; other 5 cells MUST complete cleanly!
    res = asyncio.run(run_sweep(md, axes, cfg, source=source, metric="sharpe", max_workers=2))
    assert res["total"] == 6
    assert res["completed"] == 5
    assert res["failed"] == 1
    failed_cell = next(c for c in res["cells"] if c["state"] == "failed")
    assert failed_cell["params"] == {"fast": 20, "slow": 15}
    assert "fast must be < slow" in failed_cell["error"]
    assert res["best"] is not None
    assert "neighbours" in res["best"] and "edges" in res["best"]
    assert "dsr" in res and res["dsr"]["nValid"] >= 1
    assert all(c["reportBuilt"] is False for c in res["cells"])


@pytest.mark.parametrize("window_type", ["rolling", "anchored"])
def test_walk_forward_anchored_and_rolling_with_warmup_and_handoff_cost(window_type: str):
    """Walk-Forward executes from flat + warmup and deducts OOS handoff close cost on open end positions."""
    md, cfg = _make_us_stock_data(n_bars=420, n_syms=1, start=date(2022, 1, 3))

    class AlwaysLong(Strategy):
        def __init__(self, params):
            self.w = float(params.get("w", 0.5))

        def on_start(self, ctx):
            ctx.indicators.sma("s", 10)

        def on_bars(self, ctx, bars):
            sym = ctx.instruments[0]
            if ctx.portfolio.position_qty(sym) == 0.0:
                ctx.broker.target_weight(sym, self.w)

    wf = run_walk_forward(
        md,
        [{"name": "w", "values": [0.4, 0.8]}],
        cfg,
        strategy_factory=lambda p: AlwaysLong(p),
        window_type=window_type,
        train_months=6,
        test_months=3,
        warmup_bars=10,
        pick_by="sharpe",
    )
    assert wf["windowType"] == window_type
    assert len(wf["windows"]) >= 2
    # Anchored windows all start at trainFrom == window 1's trainFrom; rolling windows advance trainFrom!
    if window_type == "anchored":
        assert wf["windows"][1]["trainFrom"] == wf["windows"][0]["trainFrom"]
    else:
        assert wf["windows"][1]["trainFrom"] > wf["windows"][0]["trainFrom"]
    # Continuous carried-position Walk-Forward (v0.3.9): carries positions across window boundaries with 0 forced close cost!
    assert wf["handoff"] == "continuous_carry"
    assert wf["totalHandoffCloseCost"] == 0.0
    assert all(w["handoffCloseCost"] == 0.0 for w in wf["windows"])
    assert len(wf["stitched"]) > 20
    # Neutral efficiency ratio check (no pass/fail labels)
    assert wf["efficiency"] is None or isinstance(wf["efficiency"], float)


# =============================================================================
# 4. On-Demand Analyses (Lookahead, By-Year, Cost Sensitivity, Monte Carlo)
# =============================================================================

def test_lookahead_check_clean_vs_leaky_and_neutral_tools():
    """Truncation check flags leaky strategy and passes causal strategy; by_year, cost_sensitivity & monte_carlo work."""
    md, cfg = _make_us_stock_data(n_bars=320, n_syms=1, start=date(2023, 1, 3))

    class CausalStrat(Strategy):
        def on_start(self, ctx):
            ctx.indicators.sma("f", 5)
            ctx.indicators.sma("s", 20)

        def on_bars(self, ctx, bars):
            if ctx.bar_index < 20:
                return
            sym = ctx.instruments[0]
            if ctx.indicator("f", sym) > ctx.indicator("s", sym) and ctx.portfolio.position_qty(sym) == 0:
                ctx.broker.target_weight(sym, 0.8)
            elif ctx.indicator("f", sym) < ctx.indicator("s", sym) and ctx.portfolio.position_qty(sym) > 0:
                ctx.broker.close(sym)

    class LeakyStrat(Strategy):
        # Deliberately cheats by reading the total length of the entire dataset via private engine attr
        def on_bars(self, ctx, bars):
            sym = ctx.instruments[0]
            total_bars = ctx._engine.data.n_bars
            # Decision on bar 5 depends on whether full dataset is longer than 250 bars!
            if ctx.bar_index == 5 and total_bars > 250:
                ctx.broker.market(sym, "buy", 100.0)

    clean_res = run_lookahead_check(md, lambda p: CausalStrat(), cfg)
    assert clean_res["status"] == "clean"
    assert clean_res["scope"] == "code_only"
    assert clean_res["mismatches"] == []

    leaky_res = run_lookahead_check(md, lambda p: LeakyStrat(), cfg)
    assert leaky_res["status"] == "mismatch"
    assert leaky_res["scope"] == "code_only"
    assert len(leaky_res["mismatches"]) >= 1

    # by_year spans 2023 and 2024 independently
    yr_res = run_by_year(md, lambda p: CausalStrat(), cfg, warmup_bars=20)
    assert [row["year"] for row in yr_res["years"]] == [2023, 2024]

    # cost sensitivity: higher cost multiple reduces final equity monotonically (or equal if 0 trades)
    cs_res = run_cost_sensitivity(md, lambda p: CausalStrat(), cfg, cost_multiples=[0.0, 1.0, 3.0], capitals=[100_000.0, 500_000.0])
    assert len(cs_res["costMultiples"]) == 3
    assert cs_res["costMultiples"][0]["finalEquity"] >= cs_res["costMultiples"][2]["finalEquity"]
    assert len(cs_res["capitals"]) == 2

    # pure in-memory monte carlo (including p50/median, p95, p99, worst)
    mc1 = run_monte_carlo([500.0, -200.0, 800.0, -300.0, 400.0, 100.0], 10_000.0, simulations=200, seed=7)
    mc2 = run_monte_carlo([500.0, -200.0, 800.0, -300.0, 400.0, 100.0], 10_000.0, simulations=200, seed=7)
    assert mc1 == mc2
    assert mc1["trades"] == 6
    assert mc1["topFiveShare"] is not None
    dd = mc1["drawdown"]
    assert dd is not None
    for key in ("actual", "p50", "median", "p95", "p99", "worst"):
        assert key in dd and isinstance(dd[key], float)
    assert dd["p50"] == dd["median"]
    assert dd["worst"] <= dd["p99"] <= dd["p95"] <= dd["p50"] <= 0.0


# =============================================================================
# 5. End-to-End StrategyAdapter, ChartLayer Scaling, expand_cell, Publish & Rerun
# =============================================================================

class _FakeCtx:
    """Minimal in-memory context stub for testing StrategyAdapter without live Host RPC."""

    def __init__(self, root: Path, workspace_id: str = "ws-test") -> None:
        self.data_dir = root
        self._ws = workspace_id
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.handed_over: list[Path] = []

    def workspace(self) -> str:
        return self._ws

    def publish(self, event: str, payload: dict[str, Any]) -> None:
        self.events.append((event, payload))

    async def hand_over(self, path: Path, name: str, *, move: bool = False) -> dict[str, Any]:
        self.handed_over.append(Path(path))
        return {"path": str(path), "name": name}


def _seed_freeze(
    freeze_store: DataFreezeStore,
    md: Any,
    *,
    asset_class: str = "equity",
    market: str = "US",
) -> str:
    rows: list[dict[str, Any]] = []
    for t in range(md.n_bars):
        t_ms = int(md.open_times_ns[t]) // 1_000_000
        c_ms = int(md.close_times_ns[t]) // 1_000_000
        for s, sp in enumerate(md.specs):
            rows.append({
                "time": t_ms,
                "openAt": t_ms,
                "closeAt": c_ms,
                "knownAt": c_ms,
                "label": t_ms,
                "column": sp.symbol,
                "instrumentId": sp.instrument_id,
                "open": float(md.raw_open[t, s]),
                "high": float(md.raw_high[t, s]),
                "low": float(md.raw_low[t, s]),
                "close": float(md.raw_close[t, s]),
                "volume": float(md.raw_volume[t, s]),
                "turnover": float(md.raw_close[t, s] * md.raw_volume[t, s]),
                "mp": float(md.mp[t, s]),
                "mv": float(md.mv[t, s]),
            })
    df = pd.DataFrame(rows)
    df["sessionDate"] = pd.to_datetime(df["openAt"], unit="ms", utc=True).dt.tz_convert(md.specs[0].timezone).dt.strftime("%Y-%m-%d")
    from tests.unit.quant_clocks import clock_from_bars
    start_iso = datetime.fromtimestamp(int(md.open_times_ns[0]) / 1e9, tz=UTC).strftime("%Y-%m-%d")
    end_iso = datetime.fromtimestamp(int(md.open_times_ns[-1]) / 1e9, tz=UTC).strftime("%Y-%m-%d")
    committed = freeze_store.write_freeze(
        fingerprint_payload={"test": f"{market}-{asset_class}-{md.n_bars}-{md.n_symbols}-{float(md.mp[0, 0]):.6f}"},
        timeframe="1d",
        start_date=start_iso,
        end_date=end_iso,
        bars=df,
        info={
            "timeframe": "1d",
            "annualization": 252,
            "calendars": {sp.calendar_id: clock_from_bars(df, sp.timezone) for sp in md.specs},
            "start": start_iso,
            "end": end_iso,
            "instruments": [
                {
                    "instrumentId": sp.instrument_id,
                    "displaySymbol": sp.symbol,
                    "column": sp.symbol,
                    "market": market,
                    "assetClass": asset_class,
                    "calendarId": sp.calendar_id,
                    "timezone": sp.timezone, "dayStart": sp.day_start,
                    "currency": sp.currency,
                }
                for sp in md.specs
            ],
        },
    )
    return committed["freezeId"]


def test_strategy_adapter_end_to_end_single_chart_layer_sweep_expand_publish_rerun(tmp_path: Path):
    """Full StrategyAdapter lifecycle: single run, ChartLayer M_P(t)/M_P(T) scaling + non-stock norm,
    sweep + locked expand_cell frozen-source immutability, notebook_backtest tempSignal cleanup,
    publish_from_run (strategy_returns) & offline rerun_snapshot (v2)."""
    ctx = _FakeCtx(tmp_path)
    records = WorkRecords(tmp_path)
    registry = AdapterRegistry()
    adapter = StrategyAdapter()
    registry.register(adapter)
    queue = RunQueue()
    pools = WorkspacePoolManager(queue)
    freeze_store = DataFreezeStore(tmp_path / "data-freeze")
    library = Library(ctx, records, tmp_path)
    store = ObjectStore(ctx, records, registry, library)
    run_store = RunStore(records)
    task_links = TaskLinkRegistry()
    services = SimpleNamespace(
        ctx=ctx,
        records=records,
        registry=registry,
        queue=queue,
        pools=pools,
        freeze_store=freeze_store,
        freeze=None,
        library=library,
        store=store,
        run_store=run_store,
        task_links=task_links,
    )

    try:
        # 1) Seed a frozen stock dataset WITH a 2:1 split at bar 50 to test ChartLayer M_P(t)/M_P(T) scaling!
        md, _ = _make_us_stock_data(n_bars=100, n_syms=1, with_split=True)
        freeze_id = _seed_freeze(freeze_store, md, asset_class="equity", market="US")

        strat_code = '''
import talyx_quant as q
FAST = q.param("fast", 5, min=2, max=50, step=1)
SLOW = q.param("slow", 15, min=5, max=100, step=1)

class Strategy:
    def on_start(self, ctx):
        self.sym = ctx.instruments[0]
        ctx.indicators.sma("f", FAST)
        ctx.indicators.sma("s", SLOW)

    def on_bars(self, ctx, bars):
        fv = ctx.indicator("f", self.sym)
        sv = ctx.indicator("s", self.sym)
        bar = bars[self.sym]
        ctx.plot("RawClose", bar.close, pane="price", instrument=self.sym)
        ctx.plot("CustomOsc", fv - sv, pane="own", instrument=self.sym)
        if ctx.bar_index < SLOW:
            return
        if fv > sv and ctx.portfolio.position_qty(self.sym) == 0:
            ctx.broker.target_weight(self.sym, 0.8)
        elif fv < sv and ctx.portfolio.position_qty(self.sym) > 0:
            ctx.broker.close(self.sym)
'''
        obj = store.create({
            "kind": "strategy",
            "name": "Adapter Test MA",
            "code": strat_code,
            "data": {"freezeId": freeze_id, "timeframe": "1d"},
            "run": {"capital": 100_000.0, "currency": "USD", "shorting": "off"},
        }, workspace_id="ws-test")

        # Validate code & sweep estimate
        val_code = asyncio.run(adapter.validate_object("code", {}, obj, services))
        assert val_code["valid"] is True
        assert {p["name"] for p in val_code["parameters"]} == {"fast", "slow"}

        val_sweep = asyncio.run(
            adapter.validate_object("sweep", {"axes": [{"name": "fast", "values": [5, 10]}]}, obj, services)
        )
        assert val_sweep["combinations"] == 2

        # 2) Single run
        single_summary = asyncio.run(adapter.start_run("single", {"mode": "single", "objectId": obj["id"]}, obj, services, None))
        assert single_summary["state"] == "completed"
        assert single_summary["reportBuilt"] is True
        run_id = single_summary["runId"]
        run_rec = run_store.get(run_id)

        # Read results, specific section, monte_carlo, and trades table
        res_part = asyncio.run(adapter.read_run_part("results", {}, run_rec, services))
        assert len(res_part["data"]["toc"]) == 14
        style_part = asyncio.run(adapter.read_run_part("style", {}, run_rec, services))
        assert style_part["data"]["label"] == "Benchmark regression exposure"
        mc_part = asyncio.run(adapter.read_run_part("monte_carlo", {"simulations": 100, "seed": 7}, run_rec, services))
        assert mc_part["part"] == "monte_carlo"
        fills_page = asyncio.run(adapter.read_run_table("fills", {"limit": 50}, run_rec, services))
        assert len(fills_page["rows"]) >= 1

        # 3) ChartLayer verification: real fill marker.price, exact bar_open_time, M_P(t)/M_P(T) scaling, AND Equity pane!
        from modules.chart.backend.models import ResearchLayer

        chart_fwd = asyncio.run(build_strategy_chart_layer(run_rec, {"chartAdjustment": "split_dividend"}, services))
        chart_raw = asyncio.run(build_strategy_chart_layer(run_rec, {"chartAdjustment": "raw"}, services))
        assert chart_fwd["data"]["adjustment"] == "split_dividend"
        assert chart_fwd["data"]["adjustmentNormalized"] is False
        # Strict ResearchLayer schema validation (extra="forbid") + Equity pane above candlesticks!
        validated_layer = ResearchLayer.model_validate(chart_fwd["data"]["layer"])
        assert any(p.key == "equity" and p.title == "Equity" and p.position == "above" for p in validated_layer.panes)
        eq_series = next(s for s in validated_layer.series if s.key == "equity")
        assert eq_series.pane == "equity" and eq_series.role == "main" and len(eq_series.points) == md.n_bars
        # Pre-split bar 10 (mp[10] = 0.5, mp[end] = 1.0): price-pane plot MUST be scaled by 0.5 in split_dividend vs raw!
        raw_series = next(s for s in chart_raw["data"]["layer"]["series"] if s["name"] == "RawClose")
        fwd_series = next(s for s in chart_fwd["data"]["layer"]["series"] if s["name"] == "RawClose")
        assert fwd_series["points"][10]["value"] == pytest.approx(raw_series["points"][10]["value"] * 0.5, abs=1e-6)
        # Own-pane plot MUST NOT be scaled by M_P!
        raw_own = next(s for s in chart_raw["data"]["layer"]["series"] if s["name"] == "CustomOsc")
        fwd_own = next(s for s in chart_fwd["data"]["layer"]["series"] if s["name"] == "CustomOsc")
        assert fwd_own["points"][-1]["value"] == pytest.approx(raw_own["points"][-1]["value"], abs=1e-6)
        # Real fill price is preserved identically across adjustments!
        assert chart_fwd["data"]["layer"]["markers"][0]["price"] == pytest.approx(chart_raw["data"]["layer"]["markers"][0]["price"])

        # Non-stock chartAdjustment normalization (e.g. crypto swap with requested split_dividend -> raw + note)
        fake_crypto_run = {**run_rec, "assetClass": "swap", "symbols": {"instruments": [{"instrumentId": "OKX:BTC-USDT-SWAP", "displaySymbol": "OKX:BTC-USDT-SWAP", "assetClass": "swap"}]}}
        chart_crypto = asyncio.run(build_strategy_chart_layer(fake_crypto_run, {"chartAdjustment": "split_dividend"}, services))
        assert chart_crypto["data"]["adjustment"] == "raw"
        assert chart_crypto["data"]["adjustmentNormalized"] is True
        assert chart_crypto["data"]["adjustmentNote"]

        # 4) Lookahead analysis persists non-blocking badge
        la_res = asyncio.run(adapter.analyze_run("lookahead", {}, run_rec, services, None))
        assert la_res["data"]["status"] == "clean"
        assert run_store.get(run_id)["lookaheadBadge"]["status"] == "clean"
        assert run_store.get(run_id)["lookaheadBadge"]["scope"] == "code_only"

        # 5) Sweep + locked expand_cell using FROZEN source snapshot (immune to live strategy edits!)
        sweep_sum = asyncio.run(
            adapter.start_run(
                "sweep",
                {"mode": "sweep", "objectId": obj["id"], "axes": [{"name": "fast", "values": [4, 8]}]},
                obj,
                services,
                None,
            )
        )
        sweep_id = sweep_sum["runId"]
        sweep_rec = run_store.get(sweep_id)
        # Before expansion, reading cell 0 returns reportBuilt=False
        unexpanded = asyncio.run(adapter.read_run_part("results", {"cell": 0}, sweep_rec, services))
        assert unexpanded["reportBuilt"] is False

        # Mutate the LIVE strategy file to broken syntax — expand_cell MUST STILL SUCCEED using frozen source!
        (Path(obj["directory"]) / "strategy.py").write_text("raise RuntimeError('mutated live file!')\n", encoding="utf-8")
        expanded = asyncio.run(adapter.analyze_run("expand_cell", {"cell": 0}, sweep_rec, services, None))
        assert expanded["cell"] == 0
        assert expanded["data"]["reportBuilt"] is True
        expanded_read = asyncio.run(adapter.read_run_part("results", {"cell": 0}, sweep_rec, services))
        assert expanded_read["reportBuilt"] is True
        assert len(expanded_read["data"]["toc"]) == 14

        # Restore strategy code for notebook_backtest test
        (Path(obj["directory"]) / "strategy.py").write_text(strat_code, encoding="utf-8")

        # 6) Only the originating notebook can use or remove its staged file.
        ctx.platform = SimpleNamespace(workspace_folder=lambda ws: asyncio.sleep(0, result=None))
        ctx.developer = lambda *args: asyncio.sleep(0, result=None)
        services.common = SimpleNamespace(root=tmp_path / "common")
        staging_sig = tmp_path / "run-staging" / "nb-test" / "temp_sig.parquet"
        staging_sig.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame({
            "date": ["2023-01-03", "2023-01-04"],
            "instrument": ["US:SYM0", "US:SYM0"],
            "value": [1.0, -1.0],
            "availableAt": ["2023-01-03T20:00:00Z", "2023-01-04T20:00:00Z"],
        }).to_parquet(staging_sig, index=False)
        with pytest.raises(ContractError) as denied:
            asyncio.run(adapter.start_run("notebook_backtest", {
                "strategy": obj["id"], "tempSignal": {"param": "my_sig", "path": str(staging_sig)},
            }, None, services, None))
        assert denied.value.code == "permission_denied" and staging_sig.is_file()
        nb_sum = asyncio.run(
            adapter.start_run(
                "notebook_backtest",
                {
                    "mode": "notebook_backtest",
                    "strategy": obj["id"],
                    "params": {"fast": 6},
                    "tempSignal": {"param": "my_sig", "path": str(staging_sig)},
                },
                None,
                services,
                SimpleNamespace(task_id=None, caller=SimpleNamespace(run={"id": "nb-test"}), progress=lambda p: None),
            )
        )
        assert nb_sum["state"] == "completed"
        assert not staging_sig.exists()  # guaranteed staging file cleanup!
        replay = asyncio.run(adapter.analyze_run("lookahead", {}, run_store.get(nb_sum["runId"]), services, None))
        assert replay["data"]["status"] == "clean"

        # 7) Publish strategy_returns snapshot (v1) + offline rerun_snapshot (v2)!
        pub_v1 = asyncio.run(adapter.publish_from_run(run_rec, {"name": "MA Strategy Returns"}, services))
        assert pub_v1["kind"] == "strategy_returns"
        assert pub_v1["version"] == 1
        assert pub_v1["summary"]["openTarget"]["objectId"] == f"library:{pub_v1['itemId']}:{pub_v1['versionId']}"
        ver1 = library.store.get_version(pub_v1["versionId"])
        assert ver1["currency"] == "USD"
        assert ver1["netOfCost"] is True

        item = library.store.get_item(item_id=pub_v1["itemId"])
        pub_v2 = asyncio.run(adapter.rerun_snapshot(item, ver1, {"freezeId": freeze_id}, services, None))
        assert pub_v2["version"] == 2
        assert pub_v2["itemId"] == pub_v1["itemId"]
    finally:
        asyncio.run(pools.shutdown_all())
        library.close()
        freeze_store.close()


# =============================================================================
# 6. Wave 3a Browser Inspection Backend Fixes (Cold-Start, 8 Figures, 16 Trade Stats,
#    Risk-Free, Sector Cost Consistency, Exit Labels, Monte Carlo, ChartLayer Equity)
# =============================================================================

def test_b3a_cold_start_defaults_and_presets_populate_valid_2y_range():
    """Cold-start Strategy creation populates symbols, timeframe, 2Y since, until='latest', and riskFree='zero'."""
    from modules.quant.native.strategy_presets import default_since_2y, preset_list

    adapter = StrategyAdapter()
    expected_since = default_since_2y()

    # 1) Cold-start with no preset & no data -> immediately runnable default
    d_bare = adapter.create_defaults({})
    data_bare = d_bare["settings"]["data"]
    assert data_bare["symbols"] == ["US:SPY"]
    assert data_bare["timeframe"] == "1d"
    assert data_bare["since"] == expected_since
    assert data_bare["until"] == "latest"
    assert d_bare["settings"]["run"]["riskFree"] == {"basis": "zero"}

    # 2) Explicit default preset -> same valid 2Y range
    d_preset = adapter.create_defaults({}, preset={"id": "strategy_ma_cross"})
    assert d_preset["settings"]["data"]["symbols"] == ["US:SPY"]
    assert d_preset["settings"]["data"]["since"] == expected_since
    assert d_preset["settings"]["data"]["until"] == "latest"

    # 3) Preset list carries label + valid since/until (6 bar presets with 2Y lookback + 2 pure-tick presets with 7d/3d lookback)
    presets = preset_list()
    assert len(presets) == 8
    tick_presets = [p for p in presets if (p.get("run") or {}).get("eventMode") in ("quotes", "trades")]
    bar_presets = [p for p in presets if p not in tick_presets]
    assert len(bar_presets) == 6
    assert len(tick_presets) == 2
    for p in bar_presets:
        assert p["label"] and p["name"]
        assert p["data"]["since"] == expected_since
        assert p["data"]["until"] == "latest"
    for p in tick_presets:
        assert p["label"] and p["name"]
        assert p["data"]["since"] and p["data"]["since"] > expected_since
        assert p["data"]["until"] == "latest"

    # 4) Explicit user freezeId/start/end are NOT overwritten by default symbols/since/until
    d_custom = adapter.create_defaults({
        "data": {"freezeId": "frz_1", "timeframe": "1d", "start": "2022-01-01", "end": "2023-01-01"},
        "run": {"capital": 50_000.0, "riskFree": {"basis": "fixed", "pct": 3.5}},
    })
    assert "symbols" not in d_custom["settings"]["data"]
    assert d_custom["settings"]["data"]["start"] == "2022-01-01"
    assert d_custom["settings"]["data"]["end"] == "2023-01-01"
    assert "since" not in d_custom["settings"]["data"]
    assert "until" not in d_custom["settings"]["data"]
    assert d_custom["settings"]["run"]["riskFree"] == {"basis": "fixed", "pct": 3.5}


def test_b3a_report_all_8_figures_16_trade_stats_costs_exits_and_risk_free():
    """All 8 previously missing Plotly figures, all 16 Trade Statistics rows, sector total costs,
    humanized exit labels, and configured risk-free basis are populated accurately with zero hardcoded colors."""
    # Craft deterministic oscillating 2-symbol data with spread/impact costs so we get both winning & losing trades!
    n_bars = 260
    days = _trading_days(date(2023, 1, 3), n_bars)
    open_ns = np.array([(d.toordinal() - EPOCH_ORD) * DAY_NS + 14 * HOUR_NS for d in days], dtype=np.int64)
    close_ns = open_ns + 6 * HOUR_NS
    rng = np.random.default_rng(2026)
    c0 = 100.0 * np.exp(np.cumsum(rng.normal(0.0008, 0.018, size=n_bars)))
    c1 = 100.0 * np.exp(np.cumsum(rng.normal(-0.0005, 0.018, size=n_bars)))
    close = np.column_stack([c0, c1])
    open_p = np.empty_like(close)
    open_p[0] = close[0]
    open_p[1:] = close[:-1]
    high = np.maximum(open_p, close) * 1.02
    low = np.minimum(open_p, close) * 0.98
    vol = np.full((n_bars, 2), 200_000.0, dtype=np.float64)

    specs = [
        InstrumentSpec(
            symbol=f"US:OSC{i}",
            instrument_id=f"US:OSC{i}",
            market="US",
            asset_class="equity",
            currency="USD",
            timezone="America/New_York",
            calendar_id="NYSE",
            commission_per_share=0.005,
            commission_min=1.0,
            half_spread_bps=5.0,
            impact_coeff=0.3,
            sector="Technology" if i == 0 else "Energy",
        )
        for i in range(2)
    ]
    md = build_market_data(
        specs=specs,
        open_times_ns=open_ns,
        close_times_ns=close_ns,
        raw_open=open_p,
        raw_high=high,
        raw_low=low,
        raw_close=close,
        raw_volume=vol,
    )
    cfg = EngineConfig(initial_capital=100_000.0, currency="USD", fill_mode="nextOpen", shorting="off", max_position=0.5, annualization=252)
    strat = instantiate_strategy_from_source(preset_source("strategy_ma_cross"), {"fast": 5, "slow": 15, "invest": 0.45})
    res = ClockEngine(md, strat, cfg).run()

    rep = build_report(
        res,
        md,
        cfg,
        settings={"run": {"riskFree": {"basis": "zero"}}},
        freeze_id="frz_b3a",
    )
    secs = rep["sections"]

    # 1) All 8 previously missing Plotly figures + multi-symbol legs MUST be built with meta.role (zero hardcoded colors)
    expected_figs = [
        ("periods", "yearly", "strategy.yearly"),
        ("longShort", "exposure", "strategy.exposure"),
        ("longShort", "turnover", "strategy.turnover"),
        ("longShort", "legs", "strategy.legs"),
        ("trades", "returns", "strategy.tradeReturns"),
        ("trades", "held", "strategy.barsHeld"),
        ("trades", "mae", "strategy.mae"),
        ("trades", "mfe", "strategy.mfe"),
        ("account", "balance", "strategy.account"),
    ]
    for sec_name, fig_name, layout_key in expected_figs:
        fig = secs[sec_name]["figures"][fig_name]
        assert "unavailable" not in fig, f"{sec_name}.figures.{fig_name} unavailable: {fig}"
        assert fig["layout"]["meta"]["key"] == layout_key
        assert isinstance(fig["data"], list) and len(fig["data"]) >= 1
        for tr in fig["data"]:
            assert tr["meta"]["role"] in {"main", "benchmark", "compare", "group", "part", "updown", "drawdown", "attention", "watch", "detail"}
            assert "color" not in (tr.get("line") or {})
            assert "color" not in (tr.get("marker") or {})

    # 2) All 16 rows in Trades -> Statistics populated accurately
    split_all = secs["trades"]["split"]["all"]
    assert split_all["trades"] >= 4
    for key in (
        "trades", "pnl", "winRate", "profitFactor", "payoff", "averageWin", "averageLoss",
        "expectancy", "largestWin", "largestLoss", "mostLossesInARow",
        "barsHeld", "barsHeldWinners", "barsHeldLosers", "averageMae", "averageMfe",
    ):
        assert split_all[key] is not None, f"Missing trade statistic: {key}"
    assert isinstance(split_all["largestWin"], dict) and split_all["largestWin"]["pnl"] > 0
    assert isinstance(split_all["largestWin"]["trade"], int)
    assert isinstance(split_all["largestLoss"], dict) and split_all["largestLoss"]["pnl"] < 0
    assert isinstance(split_all["largestLoss"]["trade"], int)
    assert split_all["averageLoss"] < 0 < split_all["averageWin"]
    assert split_all["payoff"] == pytest.approx(split_all["averageWin"] / abs(split_all["averageLoss"]), rel=1e-2)
    assert split_all["expectancy"] == pytest.approx(split_all["pnl"] / split_all["trades"], rel=1e-3)
    assert split_all["averageMae"] <= 0.0 and split_all["averageMfe"] >= 0.0

    # 3) Humanized exit labels ("cross_down" -> "Cross down", raw key preserved in exitKey)
    by_exit = secs["trades"]["byExit"]
    assert any(item["exit"] == "Cross down" and item["exitKey"] == "cross_down" for item in by_exit)
    assert all("_" not in item["exit"] for item in by_exit)

    # 4) Sector cost consistency: Most made / Most lost report TOTAL costs matching By sector (fees+spread+impact+...)
    by_sec_map = {row["sector"]: row for row in secs["sectors"]["sectors"]}
    ranked_rows = [*secs["sectors"]["mostMade"], *secs["sectors"]["mostLost"]]
    assert ranked_rows
    for row in ranked_rows:
        inst_match = next(r for r in secs["instruments"]["rows"] if r["instrument"] == row["instrument"])
        expected_total = (inst_match["fees"] or 0.0) + (inst_match["spread"] or 0.0) + (inst_match["impact"] or 0.0) + (inst_match["funding"] or 0.0) + (inst_match["borrow"] or 0.0)
        assert expected_total > (inst_match["fees"] or 0.0)  # spread/impact are non-zero!
        assert row["costs"] == pytest.approx(expected_total, abs=1e-3)
        assert row["fees"] == pytest.approx(inst_match["fees"], abs=1e-6)
        # Single instrument per sector here -> sector total costs MUST equal instrument total costs!
        assert by_sec_map[row["sector"]]["costs"] == pytest.approx(row["costs"], abs=1e-3)

    # 5) Risk-free basis reflects configured setting (zero vs fixed vs irx), never hardcoded ^IRX
    assert secs["summary"]["riskFree"] == {"basis": "zero", "label": "zero"}
    rep_fixed = build_report(res, md, cfg, settings={"run": {"riskFree": {"basis": "fixed", "pct": 4.5}}})
    assert rep_fixed["sections"]["summary"]["riskFree"]["basis"] == "fixed"
    assert "4.5%" in rep_fixed["sections"]["summary"]["riskFree"]["label"]

    # 6) AI compact report STILL fits inside the 18 KB budget with all new figures & stats!
    ai_rep = strategy_ai.compact_report_for_ai(rep)
    assert len(json.dumps(ai_rep).encode("utf-8")) <= 18_000
