"""Comprehensive behavioral regression suite for Quant v0.4.0 Wave 2 Block 5 remediation.

Covers:
1. Q-04 + Q2: AST static callback detection, /strategy/capabilities intersection, run admission,
   and end-to-end execution of both new built-in pure-tick presets (`strategy_quote_spread_scalper`
   and `strategy_trade_flow_momentum`).
2. Q-02 (P0): Crypto perp 1s-30s default crash fix (causal 1m mark/index + 5m ratios), vectorized
   `load_market_data_from_freeze`, Chart marker sidecar `row_group_size=50_000`, and pure-tick full window.
3. Q-03 (P0): Symbol switch pruning (`stopTrigger`, `positionMode`, `hedgedMarginMode`, empty `next_run`
   persistence, Research List & Index universes, unchecking last extra), dynamic `magnifier` disable on `1s`
   & daily-only instruments, 18 timeframes, and MT5 `cfd_margin_hedged` wiring.
4. Q-05 & Q-07 (P0/P1): Real-tick gap precheck before `_admit()` (0 failed runs), `until="latest"`
   trailing gap detection & multi-symbol `suggestedStart=None`, one-time run overrides, and `verify_on_ticks`
   depth-conflict non-looping + `resolvedSource` forwarding + `freeze_store.add_ref` + Walk-Forward support.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from talyx_sdk import ContractError

from modules.quant.backend import (
    data_freeze,
    object_store,
    run_data_plan,
    run_store,
    strategy_capabilities,
    strategy_chart_layer,
    strategy_compute,
    strategy_inputs,
    strategy_settings,
    strategy_specs,
)
from modules.quant.backend.adapters.strategy import StrategyAdapter
from modules.quant.backend.freeze_store import DataFreezeStore
from modules.quant.backend.work_records import WorkRecords
from modules.quant.native import capabilities as CAP
from modules.quant.native.strategy_engine import (
    ClockEngine,
    EngineConfig,
    InstrumentSpec,
    RustClockEngine,
)
from modules.quant.native.strategy_engine.loader import instantiate_strategy_from_source
from modules.quant.native.strategy_presets import preset_by_id, preset_source

NS_SEC = 1_000_000_000
NS_MIN = 60 * NS_SEC
NS_DAY = 86_400 * NS_SEC


def _write_quote_parquet(
    path: Path,
    times_ns: np.ndarray,
    bid: np.ndarray,
    ask: np.ndarray,
    bid_size: np.ndarray,
    ask_size: np.ndarray,
) -> Path:
    pq.write_table(
        pa.table({
            "time_ns": pa.array(times_ns, type=pa.int64()),
            "bid": pa.array(bid, type=pa.float64()),
            "ask": pa.array(ask, type=pa.float64()),
            "bid_size": pa.array(bid_size, type=pa.float64()),
            "ask_size": pa.array(ask_size, type=pa.float64()),
        }),
        path,
    )
    return path


def _write_trade_parquet(
    path: Path,
    times_ns: np.ndarray,
    price: np.ndarray,
    size: np.ndarray,
    side: np.ndarray,
) -> Path:
    pq.write_table(
        pa.table({
            "time_ns": pa.array(times_ns, type=pa.int64()),
            "price": pa.array(price, type=pa.float64()),
            "size": pa.array(size, type=pa.float64()),
            "side": pa.array(side, type=pa.int8()),
        }),
        path,
    )
    return path


# ── 1. Q-04 + Q2: AST Callback Detection & Pure-Tick Presets ─────────────────


def test_ast_callback_detection_intersection_and_run_admission():
    bar_only = "class Strategy:\n    def on_bars(self, ctx, bars):\n        pass\n"
    tick_only = "class Strategy:\n    def on_tick(self, ctx, tick):\n        pass\n    def on_aggregated_bar(self, ctx, rank, bar):\n        pass\n"
    trade_only = "class Strategy:\n    def on_trade(self, ctx, trade):\n        pass\n"
    dual_mode = "class Strategy:\n    def on_bars(self, ctx, bars): pass\n    def on_tick(self, ctx, tick): pass\n    def on_trade(self, ctx, trade): pass\n"
    timer_only = "class Strategy:\n    def on_timer(self, ctx, ts): pass\n"
    inherited = "class Base:\n    def on_tick(self, ctx, tick): pass\nclass Strategy(Base):\n    def on_start(self, ctx): pass\n"
    broken = "class Strategy:\n    def on_bars(self, ctx\n"

    c_bar = CAP.inspect_strategy_callbacks(bar_only)
    assert c_bar["parsed"] is True
    assert c_bar["supportedEventModes"] == ["bars"]
    assert c_bar["recommendedEventMode"] == "bars"
    assert "Intrabar precision -> Real ticks" in c_bar["eventModeReasons"]["quotes"]
    assert "Intrabar precision -> Real ticks" in c_bar["eventModeReasons"]["trades"]

    c_tick = CAP.inspect_strategy_callbacks(tick_only)
    assert c_tick["supportedEventModes"] == ["quotes"]
    assert c_tick["recommendedEventMode"] == "quotes"
    assert "on_aggregated_bar" in c_tick["callbacks"]

    c_trade = CAP.inspect_strategy_callbacks(trade_only)
    assert c_trade["supportedEventModes"] == ["trades"]
    assert c_trade["recommendedEventMode"] == "trades"

    c_dual = CAP.inspect_strategy_callbacks(dual_mode)
    assert c_dual["supportedEventModes"] == ["bars", "quotes", "trades"]

    c_timer = CAP.inspect_strategy_callbacks(timer_only)
    assert c_timer["supportedEventModes"] == ["bars", "quotes", "trades"]
    assert c_timer["recommendedEventMode"] == "bars"

    c_inh = CAP.inspect_strategy_callbacks(inherited)
    assert c_inh["supportedEventModes"] == ["quotes"]
    assert "on_tick" in c_inh["callbacks"]

    c_err = CAP.inspect_strategy_callbacks(broken)
    assert c_err["parsed"] is False
    assert c_err["parseError"] is not None
    assert c_err["supportedEventModes"] == ["bars", "quotes", "trades"]

    # Capability intersection: bar-only strategy on FX disables quotes/trades eventModes via code,
    # while keeping intrabarModes['tick'] enabled and marketEventModes.quotes=True!
    fx_inst = {
        "instrumentId": "vi2_eurusd",
        "symbol": "FX:EURUSD",
        "venueId": "FX",
        "assetClass": "fx",
        "marketType": "spot",
        "calendarId": "FX_24_5",
    }
    cov = {
        "vi2_eurusd": {
            "supportsSubMinute": True,
            "supportsQuotesHistory": True,
            "supportsTradesHistory": False,
            "barTimeframes": ["1m", "5m", "15m", "1h", "1d"],
            "subMinuteTimeframes": ["1s", "5s", "15s", "30s"],
        }
    }
    caps = strategy_capabilities.build_strategy_capabilities(
        [fx_inst], coverage_capabilities=cov, timeframe="1h", source=bar_only
    )
    ev = {m["id"]: m for m in caps["eventModes"]}
    ib = {m["id"]: m for m in caps["intrabarModes"]}
    assert ev["bars"]["enabled"] is True
    assert ev["quotes"]["enabled"] is False
    assert "Intrabar precision -> Real ticks" in (ev["quotes"]["reason"] or "")
    assert caps["marketEventModes"] == {"quotes": True, "trades": False}
    assert ib["tick"]["enabled"] is True
    assert "dukascopyFxCodes" in caps["admissionRules"]["strategy"]

    # Run admission rejects running bar-only strategy in quotes/trades mode with clear invalid_input
    with pytest.raises(ContractError) as exc_info:
        strategy_settings.validate_event_mode_against_code(bar_only, "quotes")
    assert exc_info.value.code == "invalid_input"
    assert "Intrabar precision -> Real ticks" in exc_info.value.message

    # Tick-only strategy accepted in quotes mode, rejected in bars/trades mode
    strategy_settings.validate_event_mode_against_code(tick_only, "quotes")
    with pytest.raises(ContractError) as exc_bars:
        strategy_settings.validate_event_mode_against_code(tick_only, "bars")
    assert exc_bars.value.code == "invalid_input"


def test_both_builtin_tick_presets_execute_real_trades_end_to_end(tmp_path: Path):
    # 1) Quote Tick Spread Scalper (on_tick + on_aggregated_bar + real ask_size imbalance)
    quote_preset = preset_by_id("strategy_quote_spread_scalper")
    assert quote_preset is not None
    assert quote_preset["run"]["eventMode"] == "quotes"
    assert CAP.inspect_strategy_callbacks(quote_preset["code"])["supportedEventModes"] == ["quotes"]

    n = 360
    t0 = 1_704_067_200 * NS_SEC
    times_q = t0 + np.arange(n, dtype=np.int64) * 500_000_000  # 2 ticks/sec -> 3 minutes -> triggers 1m BarAggregator
    mids = 1.1000 + np.linspace(0.0, 0.0060, n)
    bid = mids - 0.00003
    ask = mids + 0.00003
    bid_size = np.full(n, 80.0)
    ask_size = np.full(n, 20.0)  # strong positive book imbalance = (80 - 20) / 100 = 0.60
    q_path = _write_quote_parquet(tmp_path / "eurusd_quotes.parquet", times_q, bid, ask, bid_size, ask_size)

    fx_spec = InstrumentSpec(
        symbol="FX:EURUSD",
        instrument_id="FX:EURUSD",
        market="FX",
        asset_class="fx",
        currency="USD",
        min_qty=1000.0,
        qty_step=1000.0,
        price_tick=0.00001,
        leverage=20.0,
    )
    q_strat = instantiate_strategy_from_source(preset_source("strategy_quote_spread_scalper"), {"fast_ema": 5, "slow_ema": 15, "imbalance_min": 0.2})
    q_cfg = EngineConfig(initial_capital=100_000.0, currency="USD", event_mode="quotes", shorting="allowed", max_position=10.0)
    q_res = RustClockEngine(None, q_strat, q_cfg, specs=[fx_spec]).run_tick_parquet([(q_path, 0)])
    assert np.isfinite(q_res.final_equity)
    assert len(q_res.fills) >= 1, "Quote Tick Spread Scalper should execute real bracket fills on imbalanced rising quotes"

    # 2) Trade Tick Order-Flow Momentum (on_trade + on_aggregated_bar + aggressor side flow)
    trade_preset = preset_by_id("strategy_trade_flow_momentum")
    assert trade_preset is not None
    assert trade_preset["run"]["eventMode"] == "trades"
    assert CAP.inspect_strategy_callbacks(trade_preset["code"])["supportedEventModes"] == ["trades"]

    times_t = t0 + np.arange(n, dtype=np.int64) * 500_000_000
    prices = 50_000.0 + np.linspace(0.0, 600.0, n)
    sizes = np.full(n, 2.0)
    sides = np.ones(n, dtype=np.int8)  # 100% buyer-initiated aggressor flow
    sides[-60:] = -1  # late reversal triggers flow_reversal exit!
    t_path = _write_trade_parquet(tmp_path / "btc_trades.parquet", times_t, prices, sizes, sides)

    perp_spec = InstrumentSpec(
        symbol="OKX:BTC-USDT-SWAP",
        instrument_id="OKX:BTC-USDT-SWAP",
        market="CRYPTO_PERP",
        asset_class="swap",
        currency="USDT",
        min_qty=0.001,
        qty_step=0.001,
        price_tick=0.1,
        leverage=3.0,
        taker_fee=0.0005,
    )
    t_strat = instantiate_strategy_from_source(preset_source("strategy_trade_flow_momentum"), {"flow_window": 20, "imbalance_entry": 0.4})
    t_cfg = EngineConfig(initial_capital=100_000.0, currency="USDT", event_mode="trades", shorting="allowed", max_position=3.0)
    t_res = RustClockEngine(None, t_strat, t_cfg, specs=[perp_spec]).run_tick_parquet([(t_path, 0)], is_trade=True)
    assert np.isfinite(t_res.final_equity)
    assert len(t_res.fills) >= 1, "Trade Tick Order-Flow Momentum should execute real fills on strong aggressor flow"


# ── 2. Q-02: Crypto Perp 1s-30s Sub-Minute + Vectorized Inputs + Chart ──────


def test_crypto_perp_subminute_1s_liquidation_mark_and_ratios_causal_alignment(tmp_path: Path):
    assert run_data_plan.resolve_mark_index_timeframe("1s") == "1m"
    assert run_data_plan.resolve_mark_index_timeframe("30s") == "1m"
    assert run_data_plan.resolve_mark_index_timeframe("5m") == "5m"
    assert run_data_plan.resolve_ratio_timeframe("1s") == "5m"
    assert run_data_plan.resolve_ratio_timeframe("1m") == "5m"
    assert run_data_plan.resolve_ratio_timeframe("1h") == "1h"

    plan = run_data_plan.build_run_data_plan(
        object_kind="strategy",
        data_cfg={"symbols": ["OKX:BTC-USDT-SWAP"], "timeframe": "1s", "start": "2025-01-01", "extras": ["open_interest", "long_short_account_ratio"]},
        run_cfg={"eventMode": "bars", "exchange": {"liquidation": True, "stopTrigger": "mark"}},
        end="2025-01-02",
    )
    assert plan.aux_timeframe == "1m"
    assert plan.ratio_timeframe == "5m"
    reqs = run_data_plan.required_market_specs(plan)
    assert len(reqs) >= 1
    spec_tuples = {(s.get("kind"), s.get("priceBasis"), s.get("timeframe")) for s in reqs[0]["data"]}
    assert ("bars", "last", "1s") in spec_tuples
    assert ("bars", "mark", "1m") in spec_tuples
    assert ("bars", "mark", "1s") not in spec_tuples
    assert ("open_interest", None, None) in spec_tuples
    assert ("long_short_account_ratio", None, "5m") in spec_tuples
    assert ("long_short_account_ratio", None, "1s") not in spec_tuples

    # Build a real 1s freeze with 1m mark bars and verify causal forward-alignment (zero lookahead!)
    store = DataFreezeStore(tmp_path / "freeze")
    t0_ms = 1_735_689_600_000  # 2025-01-01T00:00:00Z
    n_sec = 120  # 2 minutes of 1s bars: [00:00:00..00:01:59]
    sec_times = t0_ms + np.arange(n_sec, dtype=np.int64) * 1000
    bars_df = pd.DataFrame({
        "instrumentId": ["vi2_btc"] * n_sec,
        "column": ["OKX:BTC-USDT-SWAP"] * n_sec,
        "symbol": ["OKX:BTC-USDT-SWAP"] * n_sec,
        "time": sec_times,
        "label": sec_times,
        "openAt": sec_times,
        "closeAt": sec_times + 1000,
        "knownAt": sec_times + 1000,
        "sessionDate": ["2025-01-01"] * n_sec,
        "open": np.full(n_sec, 50_000.0),
        "high": np.full(n_sec, 50_010.0),
        "low": np.full(n_sec, 49_990.0),
        "close": np.full(n_sec, 50_000.0),
        "volume": np.full(n_sec, 1.5),
        "mp": np.ones(n_sec),
        "mv": np.ones(n_sec),
        "buyVolume": np.full(n_sec, 0.8),
        "sellVolume": np.full(n_sec, 0.7),
    })
    # Two 1m mark bars:
    # Minute 0: [t0_ms, t0_ms+60_000] open=49_900, close=50_100
    # Minute 1: [t0_ms+60_000, t0_ms+120_000] open=50_100, close=50_500
    mark_records = [
        {"time": t0_ms, "closeTime": t0_ms + 60_000, "open": 49_900.0, "high": 50_120.0, "low": 49_880.0, "close": 50_100.0},
        {"time": t0_ms + 60_000, "closeTime": t0_ms + 120_000, "open": 50_100.0, "high": 50_550.0, "low": 50_080.0, "close": 50_500.0},
    ]
    inst = {
        "instrumentId": "vi2_btc",
        "symbol": "OKX:BTC-USDT-SWAP",
        "displaySymbol": "BTC-USDT-SWAP",
        "column": "OKX:BTC-USDT-SWAP",
        "venueId": "OKX",
        "assetClass": "crypto",
        "marketType": "swap",
        "contractOrientation": "linear",
        "quote": "USDT",
        "settle": "USDT",
        "contractSize": "1",
        "currency": "USDT",
        "calendarId": "24_7",
        "timezone": "UTC",
        "dayStart": "00:00",
    }
    fid = store.write_freeze(
        fingerprint_payload={"submin_mark_test": True},
        timeframe="1s",
        start_date="2025-01-01",
        end_date="2025-01-01",
        bars=bars_df,
        info={
            "instruments": [inst],
            "dailyAnnualization": 365,
            "calendars": {
                "24_7": {
                    "timezone": "UTC",
                    "dayStart": "00:00",
                    "sessions": {"2025-01-01": [t0_ms, t0_ms + 86_400_000]},
                    "breaks": [],
                }
            },
        },
        extras={
            "mark": {"byInstrument": {"vi2_btc": mark_records}},
            "funding": {"byInstrument": {"vi2_btc": []}},
        },
    )["freezeId"]
    run_rec = {
        "id": "r_1s_perp",
        "freezeId": fid,
        "settings": {
            "data": {"symbols": ["OKX:BTC-USDT-SWAP"], "timeframe": "1s"},
            "run": {"capital": 100_000.0, "currency": "USDT", "exchange": {"leverage": 3.0, "liquidation": True, "stopTrigger": "mark"}},
        },
    }
    md, cfg, _ = strategy_inputs.load_market_data_from_freeze(store, fid, run_rec["settings"]["run"])
    assert md.n_bars == n_sec
    assert md.mark_close is not None
    # Causal check:
    # - Before minute 0 closes (t = 0..58s, bar_close = 1s..59s < 60s): MUST NOT see minute 0 close (50_100); uses causal open (49_900).
    assert md.mark_close[0, 0] == pytest.approx(49_900.0)
    assert md.mark_close[58, 0] == pytest.approx(49_900.0)
    # - At bar 59 (close = t0+60s): minute 0 is closed -> sees 50_100.0!
    assert md.mark_close[59, 0] == pytest.approx(50_100.0)
    # - Inside minute 1 (t = 60..118s): still sees closed minute 0 mark (50_100.0), NEVER future 50_500.0!
    assert md.mark_close[90, 0] == pytest.approx(50_100.0)
    assert md.mark_close[118, 0] == pytest.approx(50_100.0)
    # - At bar 119 (close = t0+120s): minute 1 is closed -> sees 50_500.0!
    assert md.mark_close[119, 0] == pytest.approx(50_500.0)

    # Runs cleanly through ClockEngine with liquidation=True and stopTrigger="mark"
    from modules.quant.native.strategy_engine.types import TriggerBasis

    assert md.specs[0].liquidation_enabled is True
    assert cfg.default_trigger_basis == TriggerBasis.MARK
    strat = instantiate_strategy_from_source(preset_source("strategy_ma_cross"), {"fast": 5, "slow": 15})
    res = ClockEngine(md, strat, cfg).run()
    assert np.isfinite(res.final_equity)


def test_chart_layer_marker_row_group_size_50k_and_pure_tick_full_window(tmp_path: Path):
    # 1) Marker Parquet uses row_group_size=50_000 -> 60,000 markers produce 2 row groups
    t0_ms = 1_735_689_600_000
    n_markers = 60_000
    fills_df = pd.DataFrame({
        "time": t0_ms + np.arange(n_markers, dtype=np.int64) * 1000,
        "barOpenTime": t0_ms + np.arange(n_markers, dtype=np.int64) * 1000,
        "side": ["buy"] * n_markers,
        "price": np.full(n_markers, 100.0),
        "quantity": np.full(n_markers, 1.0),
    })
    out_pq = tmp_path / "markers.parquet"
    strategy_chart_layer._write_marker_parquet(fills_df, {}, out_pq)
    pf = pq.ParquetFile(out_pq)
    assert pf.num_row_groups == 2
    assert pf.metadata.row_group(0).num_rows == 50_000
    assert pf.metadata.row_group(1).num_rows == 10_000

    # 2) Pure-tick run Chart window spans full tested 5-day range [day1, day5], NOT cropped to day2 single fill!
    store = DataFreezeStore(tmp_path / "freeze")
    records = WorkRecords(tmp_path / "records")
    try:
        rstore = run_store.RunStore(records)
        day1_ns = 1_735_689_600 * NS_SEC  # 2025-01-01T00:00:00Z
        day5_ns = day1_ns + 4 * NS_DAY    # 2025-01-05T00:00:00Z
        day2_ms = (day1_ns + NS_DAY) // 1_000_000
        q_pq = _write_quote_parquet(
            tmp_path / "ticks.parquet",
            np.array([day1_ns, day5_ns], dtype=np.int64),
            np.array([1.10, 1.11]),
            np.array([1.1002, 1.1102]),
            np.array([10.0, 10.0]),
            np.array([10.0, 10.0]),
        )
        inst = {
            "instrumentId": "vi2_eur",
            "symbol": "FX:EURUSD",
            "displaySymbol": "EURUSD",
            "venueId": "FX",
            "assetClass": "fx",
            "marketType": "spot",
            "currency": "USD",
        }
        fid = store.write_freeze_v3(
            fingerprint_payload={"pure_tick_window": True},
            timeframe="quotes",
            start_date="2025-01-01",
            end_date="2025-01-05",
            info={"eventMode": "quotes", "instruments": [inst]},
            streams={"quotes": [{"instrumentId": "vi2_eur", "srcPath": str(q_pq), "rows": 2, "startNs": day1_ns, "endNs": day5_ns}]},
        )["freezeId"]
        run_dir = rstore.run_dir("r_tick_win")
        (run_dir / "tables").mkdir(parents=True, exist_ok=True)
        pd.DataFrame({
            "instrumentId": ["vi2_eur"],
            "time": [day2_ms],
            "barOpenTime": [day2_ms],
            "side": ["buy"],
            "price": [1.105],
            "quantity": [1000.0],
        }).to_parquet(run_dir / "tables" / "fills.parquet")
        run_rec = {
            "id": "r_tick_win",
            "name": "TickWin",
            "freezeId": fid,
            "symbols": {"instruments": [inst]},
            "data": {"sources": [{"instrument": inst, "series": {"timeframe": "quotes"}}]},
            "settings": {"data": {"symbols": ["FX:EURUSD"], "start": "2025-01-01", "end": "2025-01-05"}, "run": {"eventMode": "quotes"}},
        }
        res = asyncio.run(
            strategy_chart_layer.build_strategy_chart_layer(
                run_rec, {}, SimpleNamespace(run_store=rstore, freeze_store=store, ctx=None)
            )
        )
        win = res["data"]["layer"]["window"]
        assert win["from"] == "2025-01-01T00:00:00Z"
        assert win["to"] == "2025-01-05T00:00:00Z"
    finally:
        records.close()


# ── 3. Q-03: Symbol Switch Pruning, Magnifier, 18 TFs, MT5 marginHedged ─────


def test_symbol_switch_pruning_empty_run_research_list_index_and_last_extra(tmp_path: Path):
    # stopTrigger MUST exist ONLY in CRYPTO_PERP
    for mkt in ("CN", "HK", "US", "CRYPTO_SPOT", "FX", "MT5_CFD"):
        assert "stopTrigger" not in CAP.allowed_run_keys_for_markets([mkt])["exchange"]
    assert "stopTrigger" in CAP.allowed_run_keys_for_markets(["CRYPTO_PERP"])["exchange"]

    records = WorkRecords(tmp_path / "records")
    try:
        from modules.quant.backend.domain_registry import AdapterRegistry
        registry = AdapterRegistry()
        registry.register(StrategyAdapter())
        store = object_store.ObjectStore(SimpleNamespace(publish=lambda *_a, **_k: None), records, registry)

        # 1) Create a CRYPTO_PERP strategy with perp-only run/data settings
        created = store.create(
            {
                "kind": "strategy",
                "preset": "strategy_funding_carry",
                "data": {
                    "symbols": ["OKX:BTC-USDT-SWAP"],
                    "timeframe": "1h",
                    "since": "2024-01-01",
                    "until": "latest",
                    "extras": ["open_interest"],
                    "source": "okx",
                    "autoFillTicks": True,
                    "depthConflictResolution": "use_deeper_free_source",
                },
                "run": {
                    "positionMode": "dual_side",
                    "hedgedMarginMode": "both_legs",
                    "exchange": {"stopTrigger": "mark"},
                    "costs": {"funding": True},
                },
            },
            workspace_id="ws1",
        )
        oid = created["id"]

        # 2) Switch to US:SPY -> ALL perp-only keys pruned, positionMode reset to 'net', stale data keys cleared!
        updated = store.update(oid, {"data": {"symbols": ["US:SPY"], "timeframe": "1d"}})
        u_run = updated["settings"]["run"]
        u_data = updated["settings"]["data"]
        assert u_run.get("positionMode", "net") == "net"
        assert "hedgedMarginMode" not in u_run
        assert "exchange" not in u_run
        assert "costs" not in u_run
        assert "extras" not in u_data
        assert "source" not in u_data
        assert "autoFillTicks" not in u_data
        assert "depthConflictResolution" not in u_data

        # 3) Empty next_run ({}) persistence regression test (when ONLY stopTrigger was in run!)
        o2 = store.create(
            {
                "kind": "strategy",
                "data": {"symbols": ["OKX:BTC-USDT-SWAP"], "timeframe": "1h", "since": "2024-01-01"},
                "run": {"exchange": {"stopTrigger": "mark"}},
            },
            workspace_id="ws1",
        )
        # Strip capital/riskFree directly to simulate a run dict whose ONLY keys get pruned to {}
        rec2 = records.find("qobject", o2["id"])
        rec2["settings"]["run"] = {"exchange": {"stopTrigger": "mark"}}
        records.put("qobject", rec2)
        u2 = store.update(o2["id"], {"data": {"symbols": ["US:SPY"], "timeframe": "1d"}})
        assert u2["settings"]["run"] == {}, "Empty pruned next_run={} MUST be persisted instead of leaving stale stopTrigger!"

        # 4) Switching to a Research List (`qlist`) of US stocks prunes perp settings even when symbols is empty!
        records.put("qlist", {"id": "list_us", "name": "US Core", "members": [{"instrument": {"instrumentId": "vi2_spy", "symbol": "US:SPY", "venueId": "US", "assetClass": "equity", "marketType": "spot"}}], "deleted": False})
        o3 = store.create(
            {
                "kind": "strategy",
                "data": {"symbols": ["OKX:BTC-USDT-SWAP"], "timeframe": "1h", "since": "2024-01-01"},
                "run": {"positionMode": "dual_side", "hedgedMarginMode": "both_legs", "exchange": {"stopTrigger": "mark"}},
            },
            workspace_id="ws1",
        )
        u3 = store.update(o3["id"], {"data": {"symbols": None, "list": "list_us", "timeframe": "1d"}})
        assert u3["settings"]["run"].get("positionMode") == "net"
        assert "hedgedMarginMode" not in u3["settings"]["run"]
        assert "stopTrigger" not in (u3["settings"]["run"].get("exchange") or {})

        # 5) Switching to an Index (`^GSPC`) also prunes perp settings!
        o4 = store.create(
            {
                "kind": "strategy",
                "data": {"symbols": ["OKX:BTC-USDT-SWAP"], "timeframe": "1h", "since": "2024-01-01"},
                "run": {"positionMode": "dual_side", "exchange": {"stopTrigger": "mark"}},
            },
            workspace_id="ws1",
        )
        u4 = store.update(o4["id"], {"data": {"symbols": None, "index": {"instrument": {"instrumentId": "vi2_spx", "symbol": "^GSPC", "venueId": "US"}}, "timeframe": "1d"}})
        assert u4["settings"]["run"].get("positionMode") == "net"
        assert "stopTrigger" not in (u4["settings"]["run"].get("exchange") or {})

        # 6) Unchecking LAST extra or derivedSeries via null deletes the key cleanly!
        o5 = store.create(
            {
                "kind": "strategy",
                "data": {"symbols": ["OKX:BTC-USDT-SWAP"], "timeframe": "1h", "since": "2024-01-01", "extras": ["open_interest"], "derivedSeries": [{"provider": "fred", "key": "DGS10"}]},
            },
            workspace_id="ws1",
        )
        u5 = store.update(o5["id"], {"data": {"extras": None, "derivedSeries": None}})
        assert "extras" not in u5["settings"]["data"]
        assert "derivedSeries" not in u5["settings"]["data"]
    finally:
        records.close()


def test_dynamic_magnifier_18_timeframes_and_mt5_cfd_margin_hedged():
    # 1) All 18 timeframes are accepted by validate_settings
    for tf in CAP.ALL_STRATEGY_TIMEFRAMES:
        validated = strategy_settings.validate_settings({"data": {"timeframe": tf}})
        assert validated["data"]["timeframe"] == tf
    assert set(("10s", "2m", "10m", "20m", "6h", "8h", "12h")).issubset(CAP.ALL_STRATEGY_TIMEFRAMES)

    # 2) Dynamic magnifier disabled on 1s and on daily-only instruments
    btc_inst = {"instrumentId": "vi2_btc", "symbol": "OKX:BTC-USDT-SWAP", "venueId": "OKX", "assetClass": "crypto", "marketType": "swap", "contractOrientation": "linear", "quote": "USDT", "settle": "USDT", "contractSize": "1", "calendarId": "24_7"}
    btc_cov = {"vi2_btc": {"supportsSubMinute": True, "supportsQuotesHistory": False, "supportsTradesHistory": True, "barTimeframes": ["1m", "5m", "1h", "1d"], "subMinuteTimeframes": ["1s", "5s"]}}
    caps_1s = strategy_capabilities.build_strategy_capabilities([btc_inst], coverage_capabilities=btc_cov, timeframe="1s")
    ib_1s = {m["id"]: m for m in caps_1s["intrabarModes"]}
    assert ib_1s["magnifier"]["enabled"] is False
    assert ib_1s["magnifier"]["reason"]
    # Also verify newly added derived timeframes (10s, 2m, 10m, 20m, 6h, 8h, 12h) are unlocked while Market-excluded 15s stays disabled!
    tfs_1s = {item["id"]: item for item in caps_1s["timeframes"]}
    assert tfs_1s["10s"]["enabled"] is True
    assert tfs_1s["2m"]["enabled"] is True
    assert tfs_1s["6h"]["enabled"] is True
    assert tfs_1s["15s"]["enabled"] is False

    daily_only_inst = {"instrumentId": "vi2_daily", "symbol": "US:SPY", "venueId": "US", "assetClass": "equity", "marketType": "spot", "calendarId": "XNYS"}
    daily_cov = {"vi2_daily": {"supportsSubMinute": False, "supportsQuotesHistory": False, "supportsTradesHistory": False, "barTimeframes": ["1d"], "subMinuteTimeframes": []}}
    caps_daily = strategy_capabilities.build_strategy_capabilities([daily_only_inst], coverage_capabilities=daily_cov, timeframe="1d")
    ib_daily = {m["id"]: m for m in caps_daily["intrabarModes"]}
    assert ib_daily["magnifier"]["enabled"] is False

    # 3) validate_settings rejects magnifier on 1s and coarser/equal magnifierTimeframe
    with pytest.raises(ContractError) as e_1s:
        strategy_settings.validate_settings({"data": {"timeframe": "1s"}, "run": {"eventMode": "bars", "intrabar": "magnifier"}})
    assert e_1s.value.code == "invalid_input"
    with pytest.raises(ContractError) as e_eq:
        strategy_settings.validate_settings({"data": {"timeframe": "5m"}, "run": {"eventMode": "bars", "intrabar": "magnifier", "magnifierTimeframe": "5m"}})
    assert e_eq.value.code == "invalid_input"
    with pytest.raises(ContractError) as e_coarse:
        strategy_settings.validate_settings({"data": {"timeframe": "1m"}, "run": {"eventMode": "bars", "intrabar": "magnifier", "magnifierTimeframe": "5m"}})
    assert e_coarse.value.code == "invalid_input"

    # 4) MT5 cfd['marginHedged'] wired into InstrumentSpec.cfd_margin_hedged
    mt5_inst = {"instrumentId": "vi2_mt5", "symbol": "MT5:EURUSD", "venueId": "MT5:ICMarkets", "assetClass": "fx", "marketType": "cfd", "currency": "USD"}
    spec = strategy_specs._build_cfd_spec(
        mt5_inst,
        "MT5:EURUSD",
        "vi2_mt5",
        {"currency": "USD", "exchange": {"leverage": 100}, "costs": {}},
        {"cfd": {"contractSize": 100_000.0, "marginHedged": 50_000.0}},
    )
    assert spec.cfd_margin_hedged == pytest.approx(50_000.0)


# ── 4. Q-05 & Q-07: Precheck Before _admit(), Tick Gaps, & verify_on_ticks ───


def test_tick_gap_precheck_runs_before_admit_and_handles_latest_and_multisymbol(tmp_path: Path):
    # 1) _evaluate_tick_gaps with end="latest" detects trailing gaps & multi-symbol zero-tick disables suggestedStart
    t_2024_start_ns = 1_704_067_200 * NS_SEC  # 2024-01-01
    t_2024_end_ns = t_2024_start_ns + NS_DAY  # only 1 day in 2024!
    t_2026_now_ns = 1_767_225_600 * NS_SEC    # 2026-01-01

    class _GapCtx:
        async def call(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            assert action == "market.read_coverage"
            syms = payload["symbols"]
            rows = []
            for sym in syms:
                if sym == "vi2_a":
                    rows.append([sym, "quotes", {"range": {"start": t_2024_start_ns, "end": t_2024_end_ns}, "rows": 5000}])
                elif sym == "vi2_b":
                    rows.append([sym, "quotes", None])  # zero local ticks!
            return {
                "columns": [{"name": "instrumentId"}, {"name": "capability"}, {"name": "local"}],
                "rows": rows,
                "nextCursor": None,
            }

    # Trailing gap detection when end="latest"
    with pytest.raises(ContractError) as exc_latest:
        asyncio.run(
            data_freeze.validate_real_tick_coverage(
                _GapCtx(),
                [{"instrumentId": "vi2_a", "symbol": "FX:EURUSD"}],
                tick_kind="quotes",
                start="2024-01-01",
                end="latest",
                allow_auto_fill=False,
                now_ns=t_2026_now_ns,
            )
        )
    assert exc_latest.value.code == "no_data"
    assert exc_latest.value.details["code"] == "tick_coverage_gap"
    assert exc_latest.value.details["gaps"][0]["reason"] == "early_tick_end"
    assert exc_latest.value.details["suggestedStart"] is None

    # Multi-symbol: Symbol A starts late (2024-01-01 -> 2026-01-01), Symbol B has 0 ticks -> suggestedStart MUST be None!
    class _MultiGapCtx:
        async def call(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            return {
                "columns": [{"name": "instrumentId"}, {"name": "capability"}, {"name": "local"}],
                "rows": [
                    ["vi2_a", "quotes", {"range": {"start": t_2024_start_ns + 10 * NS_DAY, "end": t_2026_now_ns}, "rows": 1000}],
                    ["vi2_b", "quotes", None],
                ],
                "nextCursor": None,
            }

    with pytest.raises(ContractError) as exc_multi:
        asyncio.run(
            data_freeze.validate_real_tick_coverage(
                _MultiGapCtx(),
                [{"instrumentId": "vi2_a", "symbol": "FX:EURUSD"}, {"instrumentId": "vi2_b", "symbol": "FX:GBPUSD"}],
                tick_kind="quotes",
                start="2024-01-01",
                end="latest",
                allow_auto_fill=False,
                now_ns=t_2026_now_ns,
            )
        )
    assert exc_multi.value.details["suggestedStart"] is None

    # 2) RunController.start runs tick gap precheck BEFORE _admit() -> 0 qrun rows created, execution='not_started', effects='none'!
    records = WorkRecords(tmp_path / "records")
    try:
        rstore = run_store.RunStore(records)
        ctrl = rstore.jobs
        src_dir = tmp_path / "strat_src"
        src_dir.mkdir()
        (src_dir / "strategy.py").write_text(preset_source("strategy_quote_spread_scalper"), encoding="utf-8")

        class _PrecheckCtx:
            async def call(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
                if action == "market.estimate_fetch":
                    return {"estimatedBytes": 100, "estimatedSeconds": 0.1, "paidRequired": False, "paidSources": [], "conflicts": []}
                if action == "market.read_coverage":
                    return {
                        "columns": [{"name": "instrumentId"}, {"name": "capability"}, {"name": "local"}],
                        "rows": [["vi2_eur", "quotes", None]],
                        "nextCursor": None,
                    }
                raise AssertionError(f"Unexpected action {action}")

        class _FakeFreezeSvc:
            async def _universe(self, *_a, **_k):
                return [{"instrumentId": "vi2_eur", "symbol": "FX:EURUSD", "venueId": "FX", "assetClass": "fx", "marketType": "spot"}], None

        obj = {
            "id": "obj_tick_1",
            "kind": "strategy",
            "name": "TickStrat",
            "workspaceId": "ws1",
            "version": 1,
            "directory": str(src_dir),
            "entry": "strategy.py",
            "settings": {
                "data": {"symbols": ["FX:EURUSD"], "timeframe": "1m", "since": "2025-01-01", "until": "2025-01-05"},
                "run": {"eventMode": "quotes"},
                "params": {},
            },
        }
        services = SimpleNamespace(
            ctx=_PrecheckCtx(),
            freeze=_FakeFreezeSvc(),
            freeze_store=DataFreezeStore(tmp_path / "fstore"),
            lists=None,
            run_store=rstore,
            store=SimpleNamespace(bindings=lambda _o: []),
            common_root=tmp_path / "common",
        )
        with pytest.raises(ContractError) as exc_start:
            asyncio.run(ctrl.start(StrategyAdapter(), "single", {"objectId": "obj_tick_1"}, obj, services, None))
        assert exc_start.value.code == "no_data"
        assert exc_start.value.details["code"] == "tick_coverage_gap"
        assert exc_start.value.execution == "not_started"
        assert exc_start.value.effects == "none"
        # CRITICAL: ZERO failed qrun rows created in RunsDock!
        assert [r for r in records.list("qrun") if r.get("objectId") == "obj_tick_1"] == []
    finally:
        records.close()


def test_verify_on_ticks_depth_conflict_override_resolved_source_add_ref_and_wf(tmp_path: Path):
    store = DataFreezeStore(tmp_path / "freeze")
    t0_ms = 1_735_689_600_000
    inst = {
        "instrumentId": "vi2_eur",
        "symbol": "FX:EURUSD",
        "displaySymbol": "EURUSD",
        "venueId": "FX",
        "assetClass": "fx",
        "marketType": "spot",
        "currency": "USD",
    }
    bars_df = pd.DataFrame({
        "instrumentId": ["vi2_eur", "vi2_eur"],
        "column": ["FX:EURUSD", "FX:EURUSD"],
        "symbol": ["FX:EURUSD", "FX:EURUSD"],
        "time": [t0_ms, t0_ms + 86_400_000],
        "label": [t0_ms, t0_ms + 86_400_000],
        "openAt": [t0_ms, t0_ms + 86_400_000],
        "closeAt": [t0_ms + 86_400_000, t0_ms + 2 * 86_400_000],
        "knownAt": [t0_ms + 86_400_000, t0_ms + 2 * 86_400_000],
        "sessionDate": ["2025-01-01", "2025-01-02"],
        "open": [1.10, 1.11],
        "high": [1.12, 1.13],
        "low": [1.09, 1.10],
        "close": [1.11, 1.12],
        "volume": [100.0, 100.0],
        "mp": [1.0, 1.0],
        "mv": [1.0, 1.0],
    })
    bar_fid = store.write_freeze(
        fingerprint_payload={"bar_base": True},
        timeframe="1d",
        start_date="2025-01-01",
        end_date="2025-01-02",
        bars=bars_df,
        info={"instruments": [inst]},
    )["freezeId"]

    # 1) Precheck raises source_depth_conflict on first attempt, then resolves cleanly with depthConflictResolution override!
    class _DepthCtx:
        async def call(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            if action == "market.estimate_fetch":
                return {
                    "estimatedBytes": 1000,
                    "estimatedSeconds": 0.5,
                    "paidRequired": False,
                    "paidSources": [],
                    "conflicts": [
                        {
                            "symbol": "FX:EURUSD",
                            "preferredSource": {"sourceId": "mt5_paid", "name": "MT5", "earliest": "2025-01-02"},
                            "deeperSource": {"sourceId": "dukascopy", "name": "Dukascopy", "earliest": "2010-01-01"},
                        }
                    ],
                }
            if action == "market.read_coverage":
                return {
                    "columns": [{"name": "instrumentId"}, {"name": "capability"}, {"name": "local"}],
                    "rows": [["vi2_eur", "quotes", {"range": {"start": t0_ms * 1_000_000, "end": (t0_ms + 2 * 86_400_000) * 1_000_000}}]],
                    "nextCursor": None,
                    "capabilities": {"vi2_eur": {"supportsQuotesHistory": True, "supportsTradesHistory": False}},
                }
            raise AssertionError(f"Unexpected action {action}")

    # Real tick freeze persisted into freeze_store so add_ref registers it!
    q_pq = _write_quote_parquet(
        tmp_path / "vt_quotes.parquet",
        np.array([t0_ms * 1_000_000, (t0_ms + 86_400_000) * 1_000_000], dtype=np.int64),
        np.array([1.10, 1.11]),
        np.array([1.1002, 1.1102]),
        np.array([10.0, 10.0]),
        np.array([10.0, 10.0]),
    )
    recorded_freeze_kwargs: dict[str, Any] = {}

    class _RealLikeFreeze:
        async def freeze_ticks(self, **kwargs):
            recorded_freeze_kwargs.update(kwargs)
            vfid = store.write_freeze_v3(
                fingerprint_payload={"verify_ticks_ref": True},
                timeframe="quotes",
                start_date="2025-01-01",
                end_date="2025-01-02",
                info={"eventMode": "quotes", "instruments": [inst]},
                streams={"quotes": [{"instrumentId": "vi2_eur", "srcPath": str(q_pq), "rows": 2, "startNs": t0_ms * 1_000_000, "endNs": (t0_ms + 86_400_000) * 1_000_000}]},
            )["freezeId"]
            return {"freezeId": vfid}

    run_rec = {
        "id": "run_wf_1",
        "workspaceId": "ws1",
        "runKind": "walk_forward",
        "freezeId": bar_fid,
        "settings": {"data": {"symbols": ["FX:EURUSD"], "timeframe": "1d", "start": "2025-01-01", "end": "2025-01-02"}, "run": {"eventMode": "bars"}},
    }
    services = SimpleNamespace(ctx=_DepthCtx(), freeze=_RealLikeFreeze(), freeze_store=store)
    adapter = StrategyAdapter()

    # First call without override -> raises source_depth_conflict
    with pytest.raises(ContractError) as exc_conf:
        asyncio.run(adapter.prepare_analysis("verify_on_ticks", {}, run_rec, services, None))
    assert exc_conf.value.code == "conflict"
    assert exc_conf.value.details["code"] == "source_depth_conflict"

    # Retry with depthConflictResolution="use_deeper_free_source" -> breaks loop, forwards resolvedSource & replace_source=True, AND adds freeze ref!
    prepared = asyncio.run(
        adapter.prepare_analysis(
            "verify_on_ticks",
            {"depthConflictResolution": "use_deeper_free_source"},
            run_rec,
            services,
            None,
        )
    )
    assert prepared["tickKind"] == "quotes"
    assert recorded_freeze_kwargs["source"] == "dukascopy"
    assert recorded_freeze_kwargs["replace_source"] is True
    vfid = prepared["verifyFreezeId"]
    assert vfid in store.active_ref_ids()

    # 2) Verify walk-forward replay on real ticks via analyze_strategy_run("verify_on_ticks")
    records = WorkRecords(tmp_path / "wf_records")
    try:
        rstore = run_store.RunStore(records)
        wf_n = 12
        wf_times = np.array([t0_ms + i * 86_400_000 for i in range(wf_n)], dtype=np.int64)
        wf_prices = 1.10 + np.linspace(0.0, 0.02, wf_n)
        wf_bars = pd.DataFrame({
            "instrumentId": ["vi2_eur"] * wf_n,
            "column": ["FX:EURUSD"] * wf_n,
            "symbol": ["FX:EURUSD"] * wf_n,
            "time": wf_times,
            "label": wf_times,
            "openAt": wf_times,
            "closeAt": wf_times + 86_400_000,
            "knownAt": wf_times + 86_400_000,
            "sessionDate": [pd.Timestamp(int(t), unit="ms", tz="UTC").date().isoformat() for t in wf_times],
            "open": wf_prices,
            "high": wf_prices + 0.002,
            "low": wf_prices - 0.002,
            "close": wf_prices + 0.001,
            "volume": np.full(wf_n, 100.0),
            "mp": np.ones(wf_n),
            "mv": np.ones(wf_n),
        })
        wf_inst = {**inst, "column": "FX:EURUSD", "calendarId": "FX_24_5", "timezone": "UTC", "dayStart": "00:00"}
        wf_sessions = {
            pd.Timestamp(int(t), unit="ms", tz="UTC").date().isoformat(): [int(t), int(t) + 86_400_000]
            for t in wf_times
        }
        wf_bar_fid = store.write_freeze(
            fingerprint_payload={"wf_bar_base": True},
            timeframe="1d",
            start_date="2025-01-01",
            end_date="2025-01-12",
            bars=wf_bars,
            info={
                "instruments": [wf_inst],
                "dailyAnnualization": 260,
                "calendars": {"FX_24_5": {"timezone": "UTC", "dayStart": "00:00", "sessions": wf_sessions, "breaks": []}},
            },
        )["freezeId"]
        wf_tick_ts = np.array([int(t) * 1_000_000 + 1_000_000_000 for t in wf_times], dtype=np.int64)
        wf_q_pq = _write_quote_parquet(
            tmp_path / "wf_ticks.parquet",
            wf_tick_ts,
            wf_prices,
            wf_prices + 0.0002,
            np.full(wf_n, 50.0),
            np.full(wf_n, 50.0),
        )
        wf_tick_fid = store.write_freeze_v3(
            fingerprint_payload={"wf_tick_verify": True},
            timeframe="quotes",
            start_date="2025-01-01",
            end_date="2025-01-12",
            info={"eventMode": "quotes", "instruments": [wf_inst]},
            streams={"quotes": [{"instrumentId": "vi2_eur", "srcPath": str(wf_q_pq), "rows": wf_n, "startNs": int(wf_tick_ts[0]), "endNs": int(wf_tick_ts[-1])}]},
        )["freezeId"]
        src_dir = tmp_path / "wf_src"
        src_dir.mkdir()
        (src_dir / "strategy.py").write_text(
            "import talyx_quant as q\nN = q.param('n', 2, min=1, max=5)\nclass Strategy:\n    def on_bars(self, ctx, bars):\n        if ctx.portfolio.position_qty('FX:EURUSD') == 0:\n            ctx.broker.buy('FX:EURUSD', 1000)\n",
            encoding="utf-8",
        )
        wf_run_dir = rstore.run_dir("run_wf_verify")
        wf_run_dir.mkdir(parents=True, exist_ok=True)
        wf_run = {
            "id": "run_wf_verify",
            "workspaceId": "ws1",
            "runKind": "walk_forward",
            "freezeId": wf_bar_fid,
            "entry": "strategy.py",
            "metrics": {"totalReturn": 0.01, "sharpe": 1.0, "trades": 1},
            "settings": {"data": {"symbols": ["FX:EURUSD"], "timeframe": "1d"}, "run": {"eventMode": "bars", "capital": 100_000.0}, "params": {"n": 2}},
            "effectiveSettings": {
                "data": {"symbols": ["FX:EURUSD"], "timeframe": "1d"},
                "run": {"eventMode": "bars", "capital": 100_000.0},
                "params": {"n": 2},
                "walkForward": {"axes": [{"name": "n", "values": [2, 3]}], "windowType": "rolling", "unit": "day", "trainLength": 4, "testLength": 4, "pickBy": "sharpe"},
            },
        }
        wf_services = SimpleNamespace(
            root=tmp_path,
            source=src_dir,
            common=tmp_path / "common",
            run_store=rstore,
            freeze_store=store,
            entry=lambda r: (src_dir / r["entry"]).read_text(encoding="utf-8"),
        )
        vt_res = asyncio.run(
            strategy_compute.analyze_strategy_run(
                "verify_on_ticks",
                {"verifyFreezeId": wf_tick_fid, "tickKind": "quotes"},
                wf_run,
                wf_services,
            )
        )
        assert vt_res["data"]["tickKind"] == "quotes"
        # 2 OOS windows (days 4..7 and 8..11) process the 8 OOS ticks (excluding the first 4 train-only days)
        assert vt_res["data"]["ticksProcessed"] == 8
        assert "verifiedMetrics" in vt_res["data"]
        assert "baselineMetrics" in vt_res["data"]
    finally:
        records.close()


def test_review_verify_on_ticks_trimmed_start_legacy_start_merge_and_null_byte_ast(tmp_path: Path):
    """verify_on_ticks honors args['start'] trimming; _merge_data_settings supersedes legacy start; null-byte AST never 500s."""
    # 1) Null-byte source never raises ValueError from inspect_strategy_callbacks
    bad = CAP.inspect_strategy_callbacks("class S:\x00\n    def on_tick(self, ctx, tick): pass\n")
    assert bad["parsed"] is False
    assert bad["parseError"] is not None

    # 2) _merge_data_settings supersedes legacy `start` / `end` when canonical `since` / `until` is patched
    merged = object_store._merge_data_settings(
        {"symbols": ["US:AAPL"], "start": "2020-01-01", "since": "2020-01-01", "end": "2024-01-01", "until": "2024-01-01"},
        {"since": "2023-06-01", "until": "latest"},
    )
    assert merged["since"] == "2023-06-01"
    assert merged["until"] == "latest"
    assert "start" not in merged
    assert "end" not in merged

    # 3) _replay_bar_strategy_on_ticks slices bar MarketData when verify_on_ticks uses trimmed `args['start']`
    store = DataFreezeStore(tmp_path / "trim_freeze")
    records = WorkRecords(tmp_path / "trim_records")
    try:
        rstore = run_store.RunStore(records)
        t0_ms = 1_735_689_600_000  # 2025-01-01T00:00:00Z
        n_bars = 8
        times = np.array([t0_ms + i * 86_400_000 for i in range(n_bars)], dtype=np.int64)
        prices = 1.10 + np.linspace(0.0, 0.01, n_bars)
        inst = {
            "instrumentId": "vi2_eur",
            "symbol": "FX:EURUSD",
            "displaySymbol": "EURUSD",
            "column": "FX:EURUSD",
            "venueId": "FX",
            "assetClass": "fx",
            "marketType": "spot",
            "currency": "USD",
            "calendarId": "FX_24_5",
            "timezone": "UTC",
            "dayStart": "00:00",
        }
        sessions = {
            pd.Timestamp(int(t), unit="ms", tz="UTC").date().isoformat(): [int(t), int(t) + 86_400_000]
            for t in times
        }
        bars_df = pd.DataFrame({
            "instrumentId": ["vi2_eur"] * n_bars,
            "column": ["FX:EURUSD"] * n_bars,
            "symbol": ["FX:EURUSD"] * n_bars,
            "time": times,
            "label": times,
            "openAt": times,
            "closeAt": times + 86_400_000,
            "knownAt": times + 86_400_000,
            "sessionDate": [pd.Timestamp(int(t), unit="ms", tz="UTC").date().isoformat() for t in times],
            "open": prices,
            "high": prices + 0.002,
            "low": prices - 0.002,
            "close": prices + 0.001,
            "volume": np.full(n_bars, 100.0),
            "mp": np.ones(n_bars),
            "mv": np.ones(n_bars),
        })
        bar_fid = store.write_freeze(
            fingerprint_payload={"trim_bar_base": True},
            timeframe="1d",
            start_date="2025-01-01",
            end_date="2025-01-08",
            bars=bars_df,
            info={
                "instruments": [inst],
                "dailyAnnualization": 260,
                "calendars": {"FX_24_5": {"timezone": "UTC", "dayStart": "00:00", "sessions": sessions, "breaks": []}},
            },
        )["freezeId"]
        # Ticks only exist from 2025-01-05 onward (days 4..7) — previously crashed with intrabar gap error!
        trim_times = times[4:]
        trim_prices = prices[4:]
        tick_ts = np.array([int(t) * 1_000_000 + 1_000_000_000 for t in trim_times], dtype=np.int64)
        q_pq = _write_quote_parquet(
            tmp_path / "trim_ticks.parquet",
            tick_ts,
            trim_prices,
            trim_prices + 0.0002,
            np.full(len(trim_times), 50.0),
            np.full(len(trim_times), 50.0),
        )
        tick_fid = store.write_freeze_v3(
            fingerprint_payload={"trim_tick_verify": True},
            timeframe="quotes",
            start_date="2025-01-05",
            end_date="2025-01-08",
            info={"eventMode": "quotes", "instruments": [inst]},
            streams={"quotes": [{"instrumentId": "vi2_eur", "srcPath": str(q_pq), "rows": len(trim_times), "startNs": int(tick_ts[0]), "endNs": int(tick_ts[-1])}]},
        )["freezeId"]
        src_dir = tmp_path / "trim_src"
        src_dir.mkdir()
        (src_dir / "strategy.py").write_text(
            "class Strategy:\n    def on_bars(self, ctx, bars):\n        if ctx.portfolio.position_qty('FX:EURUSD') == 0:\n            ctx.broker.buy('FX:EURUSD', 1000)\n",
            encoding="utf-8",
        )
        run_dir = rstore.run_dir("run_trim_verify")
        run_dir.mkdir(parents=True, exist_ok=True)
        run_rec = {
            "id": "run_trim_verify",
            "workspaceId": "ws1",
            "runKind": "single",
            "freezeId": bar_fid,
            "entry": "strategy.py",
            "metrics": {"totalReturn": 0.01, "trades": 1},
            "settings": {"data": {"symbols": ["FX:EURUSD"], "timeframe": "1d"}, "run": {"eventMode": "bars", "capital": 100_000.0}, "params": {}},
        }
        services = SimpleNamespace(
            root=tmp_path,
            source=src_dir,
            common=tmp_path / "common",
            run_store=rstore,
            freeze_store=store,
            entry=lambda r: (src_dir / r["entry"]).read_text(encoding="utf-8"),
        )
        res = asyncio.run(
            strategy_compute.analyze_strategy_run(
                "verify_on_ticks",
                {"verifyFreezeId": tick_fid, "tickKind": "quotes", "start": "2025-01-05"},
                run_rec,
                services,
            )
        )
        assert res["data"]["computed"] is True
        assert res["data"]["ticksProcessed"] == 4
    finally:
        records.close()
