"""Round 2 Stage 3A tests: Quant Strategy Backend, Precheck/Freeze/Rules, Report Diagnostics & AI Contracts."""

from __future__ import annotations

import asyncio
import json
import math
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from pydantic import ValidationError
from talyx_sdk import ContractError

from modules.quant.backend import (
    data_freeze,
    freeze_extras,
    freeze_store,
    market_precheck,
    object_store,
    public_inputs,
    public_pages,
    run_data_plan,
    strategy_capabilities,
    strategy_compute,
    strategy_inputs,
    strategy_read,
    strategy_settings,
    strategy_specs,
)
from modules.quant.backend import entry as quant_entry
from modules.quant.backend.adapters.strategy import StrategyAdapter
from modules.quant.backend.domain_registry import AdapterRegistry
from modules.quant.backend.library import Library
from modules.quant.backend.work_records import WorkRecords
from modules.quant.native import metrics as quant_metrics
from modules.quant.native.strategy_engine import (
    ClockEngine,
    EngineConfig,
    InstrumentSpec,
    RustClockEngine,
    build_market_data,
    build_report,
    indicators,
)
from modules.quant.native.strategy_engine.types import TriggerBasis
from modules.quant.talyx_quant import Strategy


class _FakeCtx:
    """Minimal action dispatcher exercising real quant backend code against controlled Market responses."""

    def __init__(self, actions: dict[str, Any], *, data_dir: Path | None = None, workspace_dir: Path | None = None) -> None:
        self.actions = actions
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.published: list[tuple[str, dict[str, Any]]] = []
        self.data_dir = data_dir
        self.workspace_dir = workspace_dir

    def publish(self, event: str, payload: dict[str, Any]) -> None:
        self.published.append((event, dict(payload)))

    async def call(self, action: str, args: dict[str, Any]) -> Any:
        self.calls.append((action, dict(args)))
        if action not in self.actions:
            raise ContractError("unknown_action", f"Unexpected action: {action}")
        handler = self.actions[action]
        return handler(args) if callable(handler) else handler


# ---------------------------------------------------------------------------
# 1. Precheck <-> Freeze <-> Runtime Parity (Q2-02, Q2-12, Q2-13, Q2-15, Q2-16)
# ---------------------------------------------------------------------------


def test_q2_02_tick_coverage_no_24h_tail_slack_and_bare_end_date() -> None:
    inst = {"instrumentId": "us:AAPL", "symbol": "AAPL", "displaySymbol": "AAPL"}
    start_ns = int(pd.Timestamp("2025-01-02T00:00:00Z").as_unit("ns").value)
    end_eod_ns = int(pd.Timestamp("2025-01-03T23:59:59Z").as_unit("ns").value)
    cov_short_end_ms = (end_eod_ns - 5 * 60 * 1_000_000_000) // 1_000_000
    cov_start_ms = start_ns // 1_000_000

    ctx_short = _FakeCtx({
        "market.read_coverage": lambda _a: {
            "items": [{"instrumentId": "us:AAPL", "start": cov_start_ms, "end": cov_short_end_ms}],
        },
    })

    # Explicit bare date `end="2025-01-03"` must parse as end-of-day, NOT 00:00:00Z.
    with pytest.raises(ContractError) as exc_explicit:
        asyncio.run(
            data_freeze.validate_real_tick_coverage(
                ctx_short,
                [inst],
                tick_kind="quotes",
                start="2025-01-02",
                end="2025-01-03",
                allow_bar_fallback=False,
            )
        )
    assert exc_explicit.value.details["code"] == "tick_coverage_gap"
    assert exc_explicit.value.details["gaps"][0]["reason"] == "early_tick_end"
    exit_ids = {item["id"] for item in exc_explicit.value.details["exits"]}
    assert "switch_to_bars_or_magnifier" not in exit_ids

    # `end=None` ("latest") with `now_ns` 5 minutes after coverage end must ALSO block (no 24h tail slack).
    now_ns = cov_short_end_ms * 1_000_000 + 5 * 60 * 1_000_000_000
    with pytest.raises(ContractError) as exc_latest:
        asyncio.run(
            data_freeze.validate_real_tick_coverage(
                ctx_short,
                [inst],
                tick_kind="quotes",
                start="2025-01-02",
                end=None,
                now_ns=now_ns,
            )
        )
    assert exc_latest.value.details["gaps"][0]["reason"] == "early_tick_end"

    # Full coverage through end-of-day passes cleanly.
    ctx_ok = _FakeCtx({
        "market.read_coverage": lambda _a: {
            "items": [{"instrumentId": "us:AAPL", "start": cov_start_ms, "end": end_eod_ns // 1_000_000}],
        },
    })
    res = asyncio.run(
        data_freeze.validate_real_tick_coverage(
            ctx_ok,
            [inst],
            tick_kind="quotes",
            start="2025-01-02",
            end="2025-01-03",
        )
    )
    assert res["ok"] is True


def test_q2_15_tick_coverage_calendar_skips_weekend_and_holiday() -> None:
    inst = {
        "instrumentId": "us:AAPL",
        "symbol": "AAPL",
        "displaySymbol": "AAPL",
        "calendarId": "XNYS",
    }
    mon_open_ms = int(pd.Timestamp("2025-01-06T14:30:00Z").as_unit("ns").value) // 1_000_000
    fri_close_ms = int(pd.Timestamp("2025-01-10T21:00:00Z").as_unit("ns").value) // 1_000_000

    ctx = _FakeCtx({
        "market.read_coverage": lambda _a: {
            "items": [{"instrumentId": "us:AAPL", "start": mon_open_ms, "end": fri_close_ms}],
        },
        "market.calendar.sessions": lambda _a: {
            "calendarId": "XNYS",
            "timezone": "America/New_York",
            "dayStart": "00:00",
            "evidence": "verified",
            "nextCursor": None,
            "sessions": [
                {"date": "2025-01-06", "open": "2025-01-06T14:30:00+00:00", "close": "2025-01-06T21:00:00+00:00"},
                {"date": "2025-01-10", "open": "2025-01-10T14:30:00+00:00", "close": "2025-01-10T21:00:00+00:00"},
            ],
        },
    })
    # Requested Saturday 2025-01-04 to Sunday 2025-01-12: ticks exist Mon open -> Fri close, so NO false gap.
    res = asyncio.run(
        data_freeze.validate_real_tick_coverage(
            ctx,
            [inst],
            tick_kind="quotes",
            start="2025-01-04",
            end="2025-01-12",
        )
    )
    assert res["ok"] is True


def test_q2_12_column_to_ms_handles_pandas3_units() -> None:
    iso = "2025-06-15T12:30:00Z"
    expected_ms = int(pd.Timestamp(iso).as_unit("ns").value) // 1_000_000
    for unit in ("ns", "us", "ms", "s"):
        s = pd.Series([pd.Timestamp(iso)]).dt.as_unit(unit)
        arr = freeze_store._column_to_ms(s)
        assert int(arr[0]) == expected_ms, f"Corrupted timestamp for unit={unit}: got {arr[0]}"
    arr_str = freeze_store._column_to_ms(pd.Series([iso]))
    assert int(arr_str[0]) == expected_ms


def test_q2_12_subminute_freeze_materializes_pit_is_member(tmp_path: Path) -> None:
    store = freeze_store.DataFreezeStore(tmp_path / "freezes")
    src_path = tmp_path / "submin_part0.parquet"
    t1 = int(pd.Timestamp("2025-01-02T09:30:00Z").as_unit("ns").value)
    t2 = int(pd.Timestamp("2025-01-05T09:30:00Z").as_unit("ns").value)
    t3 = int(pd.Timestamp("2025-01-10T09:30:00Z").as_unit("ns").value)
    pq.write_table(
        pa.table({
            "time": pa.array([t1, t2, t3], type=pa.int64()),
            "open": [10.0, 11.0, 12.0],
            "high": [10.5, 11.5, 12.5],
            "low": [9.5, 10.5, 11.5],
            "close": [10.2, 11.2, 12.2],
            "volume": [100.0, 120.0, 140.0],
        }),
        src_path,
    )
    committed = store.write_freeze_v3(
        fingerprint_payload={"test": "submin_pit"},
        timeframe="1s",
        start_date="2025-01-02",
        end_date="2025-01-10",
        bars=None,
        info={
            "instruments": [
                {
                    "instrumentId": "cn:000001.SZ",
                    "column": "000001.SZ",
                    "symbol": "000001.SZ",
                    "exchange": "SZSE",
                    "timezone": "UTC",
                    "dayStart": "00:00",
                    "calendarId": "24_7",
                }
            ],
            "calendars": {"24_7": {"timezone": "UTC", "dayStart": "00:00", "sessions": {}}},
            "members": {
                "rows": [
                    {
                        "instrumentId": "cn:000001.SZ",
                        "start": "2025-01-03",
                        "end": "2025-01-08",
                        "knownAt": "2025-01-01T00:00:00Z",
                    },
                ],
            },
        },
        streams={
            "bars": [
                {
                    "instrumentId": "cn:000001.SZ",
                    "srcPath": str(src_path),
                    "timeframe": "1s",
                    "rows": 3,
                    "startNs": t1,
                    "endNs": t3,
                }
            ]
        },
    )
    df, _ = store.read_bars(committed["freezeId"])
    assert "isMember" in df.columns
    assert list(df["isMember"].astype(bool)) == [False, True, False]


def test_q2_12_code_universe_rejected_in_pure_tick_mode() -> None:
    with pytest.raises(ContractError) as exc_val:
        strategy_settings.validate_settings({
            "data": {"universe": "code", "timeframe": "1d"},
            "run": {"eventMode": "quotes"},
        })
    assert exc_val.value.code == "unsupported"
    assert exc_val.value.details["code"] == "code_universe_unsupported_in_tick_mode"

    obj = {
        "kind": "strategy",
        "settings": {
            "data": {"universe": "code", "timeframe": "1d", "start": "2025-01-02"},
            "run": {"eventMode": "trades"},
        },
    }
    ctx = _FakeCtx({})
    services = SimpleNamespace(ctx=ctx, freeze=None)
    with pytest.raises(ContractError) as exc_pre:
        asyncio.run(market_precheck.precheck_object_run(obj, {}, services, None))
    assert exc_pre.value.details["code"] == "code_universe_unsupported_in_tick_mode"
    assert ctx.calls == []


def test_q2_12_pure_tick_aux_mark_index_etf_factor_fx_and_signals(tmp_path: Path) -> None:
    # 1. Verify ETF factorOnly corporate actions emit dividend_factor.
    sp_etf = InstrumentSpec(symbol="510300.SH", instrument_id="cn:510300.SH", market="CN", currency="CNY")
    ca_out = strategy_specs._build_tick_corporate_actions(
        {
            "cn:510300.SH": [
                {"exDate": "2025-03-03", "factorOnly": True, "splitFactor": 2.0, "dividendFactor": 1.05},
            ]
        },
        [sp_etf],
        calendars={},
    )
    assert ca_out is not None and len(ca_out[0]) == 1
    assert ca_out[0][0].split_ratio == pytest.approx(2.0)
    assert ca_out[0][0].cash_dividend == pytest.approx(0.0)
    assert ca_out[0][0].dividend_factor == pytest.approx(1.05)

    # 2. Verify MT5_CFD margin FX fallback for cfd_currency_base vs error for missing unrelated third currency.
    fx_by_pair = {
        "FX:EUR_USD": {"rows": [{"close": 1.10, "knownAt": 1_700_000_000_000}], "invert": False},
    }
    base_series = ([0], [1.0])
    sp_base_margin = InstrumentSpec(
        symbol="BTCUSD",
        instrument_id="mt5:BTCUSD",
        market="MT5_CFD",
        currency="USD",
        cfd_currency_base="BTC",
        cfd_currency_margin="BTC",
    )
    ev_base = strategy_specs._build_symbol_fx_events(fx_by_pair, sp_base_margin, "USD", base_series)
    assert ev_base == [{"time_ns": 0, "fx_rate": 1.0}]
    assert "margin_fx_rate" not in ev_base[0]

    sp_third_missing = InstrumentSpec(
        symbol="GER40",
        instrument_id="mt5:GER40",
        market="MT5_CFD",
        currency="EUR",
        cfd_currency_base="GER40",
        cfd_currency_margin="CHF",
    )
    with pytest.raises(ContractError) as exc_fx:
        strategy_specs._build_symbol_fx_events(fx_by_pair, sp_third_missing, "USD", base_series)
    assert exc_fx.value.code == "no_data"

    # 3. Verify load_tick_aux_data_from_freeze loads frozen mark & index streams AND RustClockEngine consumes them + signals.
    fstore = freeze_store.DataFreezeStore(tmp_path / "freezes")
    t0 = int(pd.Timestamp("2025-01-02T00:00:00Z").as_unit("ns").value)
    t1 = t0 + 1_000_000_000
    t2 = t0 + 2_000_000_000
    t3 = t0 + 3_000_000_000
    src_q = tmp_path / "btc_quotes.parquet"
    pq.write_table(
        pa.table({
            "time": pa.array([t0, t1, t2, t3], type=pa.int64()),
            "bid": [100.0, 100.0, 100.0, 100.0],
            "ask": [100.0, 100.0, 100.0, 100.0],
            "bidSize": [10.0, 10.0, 10.0, 10.0],
            "askSize": [10.0, 10.0, 10.0, 10.0],
        }),
        src_q,
    )
    perp_inst = {
        "instrumentId": "perp:BTCUSDT",
        "column": "BTCUSDT",
        "symbol": "BTCUSDT",
        "marketType": "swap",
        "assetClass": "crypto",
        "currency": "USDT",
        "quote": "USDT",
        "venueId": "BINANCE",
        "calendarId": "24_7",
    }
    committed = fstore.write_freeze_v3(
        fingerprint_payload={"test": "tick_aux_mark_index"},
        timeframe="1d",
        start_date="2025-01-02",
        end_date="2025-01-02",
        bars=None,
        info={"instruments": [perp_inst], "calendars": {}},
        extras={
            "mark": {
                "kind": "mark",
                "byInstrument": {
                    "perp:BTCUSDT": [
                        {"time": t0 // 1_000_000, "open": 100.0, "close": 100.0, "closeTime": t0 // 1_000_000},
                        {"time": t2 // 1_000_000, "open": 94.0, "close": 94.0, "closeTime": t2 // 1_000_000},
                    ]
                },
            },
            "index": {
                "kind": "index",
                "byInstrument": {
                    "perp:BTCUSDT": [
                        {"time": t0 // 1_000_000, "open": 99.5, "close": 99.5, "closeTime": t0 // 1_000_000},
                        {"time": t2 // 1_000_000, "open": 93.5, "close": 93.5, "closeTime": t2 // 1_000_000},
                    ]
                },
            },
        },
        streams={
            "quotes": [{"instrumentId": "perp:BTCUSDT", "srcPath": str(src_q), "rows": 4, "startNs": t0, "endNs": t3}],
        },
    )
    fid = committed["freezeId"]
    spec_perp = InstrumentSpec(
        symbol="BTCUSDT",
        instrument_id="perp:BTCUSDT",
        market="CRYPTO_PERP",
        currency="USDT",
        leverage=5.0,
        min_qty=0.001,
        qty_step=0.001,
    )
    aux = strategy_specs.load_tick_aux_data_from_freeze(
        fstore, fid, [spec_perp], {"calendars": {}}, {"currency": "USDT"},
    )
    assert aux["mark_events"] is not None and len(aux["mark_events"][0]) == 2
    assert aux["mark_events"][0][1]["price"] == pytest.approx(94.0)
    assert aux["index_events"] is not None and len(aux["index_events"][0]) == 2
    assert aux["index_events"][0][1]["price"] == pytest.approx(93.5)

    sig_df = pd.DataFrame({
        "instrumentId": ["perp:BTCUSDT", "perp:BTCUSDT"],
        "availableAt": [pd.Timestamp(t0, unit="ns", tz="UTC"), pd.Timestamp(t1, unit="ns", tz="UTC")],
        "field": ["score", "score"],
        "value": [0.2, 0.9],
    })
    tick_signals = strategy_inputs.build_tick_signals({"alpha": sig_df}, [perp_inst], [spec_perp])
    assert "alpha" in tick_signals

    seen_scores: list[float] = []

    class _TickMarkSignalStrat(Strategy):
        def on_tick(self, ctx: Any, tick: Any) -> None:
            val = ctx.signals.get("alpha", tick.symbol, "score")
            if val is not None:
                seen_scores.append(float(val))
            if tick.ts_ns == t0:
                ctx.broker.buy(tick.symbol, 1.0, tag="entry_sig")
                ctx.broker.stop_market(tick.symbol, "sell", 1.0, 95.0, reduce_only=True, tag="mark_sl")

    cfg = EngineConfig(
        initial_capital=10_000.0,
        currency="USDT",
        event_mode="quotes",
        intrabar="tick",
        tick_kind="quotes",
        default_trigger_basis=TriggerBasis.MARK,
    )
    eng = RustClockEngine(
        None,
        _TickMarkSignalStrat(),
        cfg,
        specs=[spec_perp],
        mark_events=aux["mark_events"],
        index_events=aux["index_events"],
        signals=tick_signals,
    )
    try:
        res = eng.run_tick_parquet([(str(src_q), 0)], is_trade=False)
    finally:
        eng.dispose()
    assert seen_scores[0] == pytest.approx(0.2)
    assert seen_scores[-1] == pytest.approx(0.9)
    # Mark price fell to 94.0 <= 95.0 at t2 even though quote bid/ask stayed 100.0 -> stop triggered!
    assert len(res.trades) == 1
    assert res.trades[0].exit_time_ns is not None


def test_q2_13_crypto_currency_falls_back_to_quote() -> None:
    inst_eur = {
        "instrumentId": "spot:BTCEUR",
        "symbol": "BTCEUR",
        "currency": None,
        "quote": "EUR",
        "assetClass": "crypto",
        "adjustmentEligible": False,
    }
    plan = run_data_plan.build_run_data_plan(
        data_cfg={"timeframe": "1d", "start": "2025-01-01"},
        run_cfg={"currency": "USD"},
        object_kind="strategy",
        symbols=["spot:BTCEUR"],
        instruments=[inst_eur],
    )
    assert "EUR" in plan.required_fx_currencies

    inst_usdt = {
        "instrumentId": "spot:ETHUSDT",
        "symbol": "ETHUSDT",
        "currency": None,
        "quote": "USDT",
        "assetClass": "crypto",
        "adjustmentEligible": False,
    }
    # Quote USDT normalizes to USD, which triggers EUR<->USD FX requirement when account is EUR.
    plan2 = run_data_plan.build_run_data_plan(
        data_cfg={"timeframe": "1d", "start": "2025-01-01"},
        run_cfg={"currency": "EUR"},
        object_kind="strategy",
        symbols=["spot:ETHUSDT"],
        instruments=[inst_usdt],
    )
    assert plan2.required_fx_currencies == ("EUR",)


def test_q2_15_run_data_plan_and_precheck_fixes() -> None:
    # 1. Opaque vi2_ IDs use marketType == "swap", not string heuristics.
    swap_inst = {
        "instrumentId": "vi2_opaque_001",
        "symbol": "vi2_opaque_001",
        "marketType": "swap",
        "assetClass": "crypto",
        "currency": "USDT",
        "adjustmentEligible": False,
    }
    stock_inst = {
        "instrumentId": "vi2_opaque_002",
        "symbol": "vi2_opaque_002",
        "marketType": "spot",
        "assetClass": "equity",
        "currency": "HKD",
        "adjustmentEligible": True,
    }
    assert run_data_plan.is_perpetual_symbol("vi2_opaque_001", swap_inst) is True
    assert run_data_plan.is_perpetual_symbol("vi2_opaque_002", stock_inst) is False

    # 2. Mixed stock + perp plan on intraday 1h with stopTrigger="mark", funding extra, benchmark, ^IRX, FX.
    plan = run_data_plan.build_run_data_plan(
        data_cfg={"timeframe": "1h", "extras": ["funding"], "start": "2025-02-01", "end": "2025-03-01"},
        run_cfg={
            "currency": "USD",
            "benchmark": {"kind": "symbol", "symbol": "vi2_opaque_002"},
            "riskFree": {"basis": "irx"},
            "exchange": {"stopTrigger": "mark"},
        },
        object_kind="strategy",
        symbols=["vi2_opaque_001", "vi2_opaque_002"],
        instruments=[swap_inst, stock_inst],
        fx_symbols=["FX:USDHKD"],
    )
    reqs = run_data_plan.required_market_specs(plan)

    funding_reqs = [r for r in reqs if any(d.get("kind") == "funding_rate" for d in r["data"])]
    assert len(funding_reqs) == 1 and funding_reqs[0]["symbols"] == ["vi2_opaque_001"]

    mark_reqs = [r for r in reqs if any(d.get("priceBasis") == "mark" for d in r["data"])]
    assert len(mark_reqs) == 1 and mark_reqs[0]["symbols"] == ["vi2_opaque_001"]

    # Stock 1d bars requested for _materialize_stock_factors AND 1d benchmark from start - 30d.
    daily_stock_reqs = [
        r for r in reqs
        if "vi2_opaque_002" in r["symbols"] and any(d.get("timeframe") == "1d" for d in r["data"])
    ]
    assert daily_stock_reqs
    assert any(r["start"] == "2025-01-02" for r in daily_stock_reqs)

    aux_reqs = [r for r in reqs if "^IRX" in r["symbols"]]
    assert len(aux_reqs) == 1
    assert aux_reqs[0]["start"] == "2025-01-02"
    assert "FX:USDHKD" in aux_reqs[0]["symbols"]

    # 3. Unset `start` must NOT skip precheck — defaults to "2020-01-01".
    obj = {
        "kind": "strategy",
        "settings": {"data": {"symbols": ["AAPL"], "timeframe": "1d"}, "run": {}},
    }
    ctx = _FakeCtx({
        "market.estimate_fetch": lambda args: {"paidRequired": False, "estimatedCostUsd": 0.0},
    })
    services = SimpleNamespace(ctx=ctx, freeze=None)
    pre_res = asyncio.run(market_precheck.precheck_object_run(obj, {}, services, None))
    assert pre_res["checked"] is True
    est_calls = [c for c in ctx.calls if c[0] == "market.estimate_fetch"]
    assert est_calls and est_calls[0][1]["start"] == "2020-01-01"


def test_q2_15_object_store_preserves_non_perp_extras_and_des07_09(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    ctx = _FakeCtx({}, data_dir=data_dir, workspace_dir=tmp_path / "ws")
    records = WorkRecords(data_dir)
    registry = AdapterRegistry()
    registry.register(StrategyAdapter())
    library = Library(ctx, records, data_dir)
    store = object_store.ObjectStore(ctx, records, registry, library)

    created = store.create({
        "kind": "strategy",
        "name": "CN Extras Test",
        "code": "class S:\n    def on_bars(self, ctx, bars):\n        pass\n",
        "data": {
            "symbols": ["000001.SZ"],
            "timeframe": "1d",
            "start": "2024-01-01",
            "end": "2024-12-31",
            "freezeId": "frz_old_1",
            "extras": ["shares", "st", "industry", "derived_value", "funding", "mark"],
        },
        "run": {},
    }, workspace_id="ws-round2")

    # Q2-15 #12 + DES-07 + DES-09: Update with until=None clears both `until` and stale `end`,
    # patching `since` drops stale `start`, clears stale `freezeId`, and prunes ONLY perp extras while preserving stock extras!
    updated = store.update(
        created["id"],
        {
            "expectedVersion": created["version"],
            "data": {
                "until": None,
                "since": "2023-06-01",
            },
        },
    )
    data = updated["settings"]["data"]
    assert data.get("until") is None and "end" not in data
    assert data.get("since") == "2023-06-01" and "start" not in data
    assert "freezeId" not in data
    assert data["extras"] == ["shares", "st", "industry", "derived_value"]

    # Explicitly supplying freezeId in patch keeps it.
    updated2 = store.update(
        created["id"],
        {
            "expectedVersion": updated["version"],
            "data": {"freezeId": "frz_explicit_2"},
        },
    )
    assert updated2["settings"]["data"]["freezeId"] == "frz_explicit_2"


def test_q2_16_multi_timezone_open_at_no_lookahead(tmp_path: Path) -> None:
    fstore = freeze_store.DataFreezeStore(tmp_path / "freezes")
    cn_open = pd.Timestamp("2025-01-06T01:30:00Z")
    cn_close = pd.Timestamp("2025-01-06T07:00:00Z")
    us_open = pd.Timestamp("2025-01-06T14:30:00Z")
    us_close = pd.Timestamp("2025-01-06T21:00:00Z")
    cn_open_ms = int(cn_open.as_unit("ns").value) // 1_000_000
    cn_close_ms = int(cn_close.as_unit("ns").value) // 1_000_000
    us_open_ms = int(us_open.as_unit("ns").value) // 1_000_000
    us_close_ms = int(us_close.as_unit("ns").value) // 1_000_000
    bars_df = pd.DataFrame({
        "time": [cn_open_ms, us_open_ms],
        "label": [cn_open_ms, us_open_ms],
        "instrumentId": ["cn:000001.SZ", "us:AAPL"],
        "column": ["000001.SZ", "AAPL"],
        "openAt": [cn_open_ms, us_open_ms],
        "closeAt": [cn_close_ms, us_close_ms],
        "knownAt": [cn_close_ms, us_close_ms],
        "sessionDate": ["2025-01-06", "2025-01-06"],
        "open": [10.0, 200.0],
        "high": [10.5, 205.0],
        "low": [9.8, 198.0],
        "close": [10.2, 203.0],
        "volume": [1000.0, 2000.0],
    })
    committed = fstore.write_freeze_v3(
        fingerprint_payload={"test": "multi_tz_open_at"},
        timeframe="1d",
        start_date="2025-01-06",
        end_date="2025-01-06",
        bars=bars_df,
        info={
            "instruments": [
                {"instrumentId": "cn:000001.SZ", "column": "000001.SZ", "symbol": "000001.SZ", "timezone": "Asia/Shanghai", "dayStart": "00:00"},
                {"instrumentId": "us:AAPL", "column": "AAPL", "symbol": "AAPL", "timezone": "America/New_York", "dayStart": "00:00"},
            ],
        },
    )

    bounds = strategy_inputs.session_time_bounds_from_freeze(fstore, committed["freezeId"])
    sig_path = tmp_path / "sig.csv"
    pd.DataFrame({
        "symbol": ["000001.SZ", "AAPL"],
        "date": ["2025-01-06", "2025-01-06"],
        "alpha": [1.0, -1.0],
    }).to_csv(sig_path, index=False)

    loaded = strategy_inputs.load_temp_signal_frame(
        {"path": str(sig_path), "timingRule": "openAt"},
        allowed_roots=[tmp_path],
        session_times=bounds,
    )
    cn_avail = pd.Timestamp(loaded.loc[loaded["symbol"] == "000001.SZ", "availableAt"].iloc[0])
    us_avail = pd.Timestamp(loaded.loc[loaded["symbol"] == "AAPL", "availableAt"].iloc[0])
    assert cn_avail == cn_open
    assert us_avail == us_open  # Must NOT leak CN's 01:30Z open onto US symbol!

    # Symbol-less signal waits until the latest exchange open across timezones (US 14:30Z).
    sig_global = tmp_path / "sig_global.csv"
    pd.DataFrame({"date": ["2025-01-06"], "regime": [1.0]}).to_csv(sig_global, index=False)
    loaded_global = strategy_inputs.load_temp_signal_frame(
        {"path": str(sig_global), "timingRule": "openAt"},
        allowed_roots=[tmp_path],
        session_times=bounds,
    )
    assert pd.Timestamp(loaded_global["availableAt"].iloc[0]) == us_open


# ---------------------------------------------------------------------------
# 2. Locked Product Decisions & Middle-Layer Rules (D-07, DES-01..05, 08, 09)
# ---------------------------------------------------------------------------


def test_q2_10_q2_15_mt5_spread_margin_hedged_and_crypto_venue_fees() -> None:
    mt5_inst = {
        "instrumentId": "mt5:EURUSD",
        "column": "EURUSD",
        "symbol": "EURUSD",
        "assetClass": "cfd",
        "venueId": "MT5",
        "currency": "USD",
    }
    mt5_terms = {
        "cfd": {
            "contractSize": 100_000.0,
            "tickSize": 0.00001,
            "tickValue": 1.0,
            "point": 0.00001,
            "spread": 15.0,
            "marginHedged": 50_000.0,
            "swapLong": -2.5,
            "swapShort": 0.5,
        }
    }
    # Default (user did not explicitly set halfSpreadAbs): falls back to broker 0.5 * spread * point = 0.000075!
    eff_mt5 = strategy_settings.effective("MT5_CFD", {})
    sp_default = strategy_specs._spec_from_instrument(
        mt5_inst, eff_mt5, mt5_terms, explicit_costs=set(),
    )
    assert sp_default.half_spread_abs == pytest.approx(0.5 * 15.0 * 0.00001)
    assert sp_default.cfd_spread_points == pytest.approx(15.0)
    assert sp_default.cfd_margin_hedged == pytest.approx(50_000.0)

    # Explicit user halfSpreadAbs = 0.0 is authoritative (overrides broker spread)!
    eff_mt5_zero = strategy_settings.effective("MT5_CFD", {"costs": {"halfSpreadAbs": 0.0}})
    sp_zero = strategy_specs._spec_from_instrument(
        mt5_inst, eff_mt5_zero, mt5_terms, explicit_costs={"halfSpreadAbs"},
    )
    assert sp_zero.half_spread_abs == pytest.approx(0.0)

    # Q2-15 #14: Venue-specific crypto fees apply unless explicitly overridden.
    okx_inst = {
        "instrumentId": "perp:OKX:BTCUSDT",
        "column": "BTCUSDT",
        "symbol": "BTCUSDT",
        "marketType": "swap",
        "assetClass": "crypto",
        "venueId": "OKX",
        "currency": "USDT",
    }
    okx_terms_item = {
        "contractMultiplier": 0.01,
        "fees": {"maker": 0.00015, "taker": 0.00045},
    }
    okx_terms = {"perp:OKX:BTCUSDT": okx_terms_item}
    _, eff_default = strategy_settings.resolve([okx_inst], {}, terms_by_id=okx_terms)
    assert eff_default["costs"]["feePct"] == pytest.approx(0.045)
    assert eff_default["costs"]["makerPct"] == pytest.approx(0.015)

    sp_venue = strategy_specs._spec_from_instrument(
        okx_inst, eff_default, okx_terms_item, explicit_costs=set(),
    )
    assert sp_venue.taker_fee == pytest.approx(0.00045)
    assert sp_venue.maker_fee == pytest.approx(0.00015)

    # Explicit user override wins over venue terms.
    _, eff_override = strategy_settings.resolve([okx_inst], {"costs": {"feePct": 0.08}}, terms_by_id=okx_terms)
    sp_override = strategy_specs._spec_from_instrument(
        okx_inst, eff_override, okx_terms_item, explicit_costs={"feePct"},
    )
    assert sp_override.taker_fee == pytest.approx(0.0008)
    assert sp_override.maker_fee == pytest.approx(0.00015)


def test_d07_missing_terms_hard_block_footnotes_and_des05_hk_min_commission() -> None:
    # 1. freeze_extras._terms preserves `unavailable`.
    from vocabulary.instruments import MarketInstrument

    wire_mt5 = MarketInstrument(
        venueId="mt5",
        symbol="XAUUSD",
        displaySymbol="XAUUSD",
        marketType="cfd",
        assetClass="commodity",
        currency="USD",
    ).to_dict()
    mt5_iid = wire_mt5["instrumentId"]
    ctx_terms = _FakeCtx({
        "market.instruments.terms": lambda _a: {
            "items": [{
                "instrumentId": mt5_iid,
                "cfd": {"point": 0.01},
                "unavailable": {"contractSize": "MT5 disconnected", "tickValue": "MT5 disconnected"},
            }],
            "nextCursor": None,
        }
    })
    mt5_inst = {**wire_mt5, "column": "XAUUSD", "adjustmentEligible": False}
    terms_map = asyncio.run(freeze_extras._terms(ctx_terms, [mt5_inst], "2025-01-01", "2025-01-10"))
    assert terms_map[mt5_iid]["unavailable"]["contractSize"] == "MT5 disconnected"

    # 2. D-07 hard-block: MT5_CFD missing contractSize / tickValue.
    with pytest.raises(ContractError) as exc_mt5:
        strategy_specs._spec_from_instrument(
            mt5_inst, strategy_settings.effective("MT5_CFD", {}), terms_map[mt5_iid],
        )
    assert exc_mt5.value.code == "unavailable"
    assert exc_mt5.value.details["code"] == "missing_instrument_spec"
    assert "contractSize" in exc_mt5.value.details["missingFields"]
    assert "tickValue" in exc_mt5.value.details["missingFields"]

    # 3. D-07 hard-block: CRYPTO_PERP missing contractMultiplier on OKX / unavailable.
    perp_inst = {"instrumentId": "perp:OKX:ETHUSDT", "column": "ETHUSDT", "symbol": "ETHUSDT", "marketType": "swap", "assetClass": "crypto", "venueId": "OKX", "currency": "USDT"}
    with pytest.raises(ContractError) as exc_perp:
        strategy_specs._spec_from_instrument(
            perp_inst,
            strategy_settings.effective("CRYPTO_PERP", {}),
            {"unavailable": {"contractMultiplier": "metadata missing"}},
        )
    assert exc_perp.value.details["code"] == "missing_instrument_spec"
    assert exc_perp.value.details["missingFields"] == ["contractMultiplier"]

    # 4. D-07 hidden non-sidebar spec footnotes (HK boardLot + priceTick; MT5 swap) without blocking.
    hk_inst = {"instrumentId": "hk:0700.HK", "column": "0700.HK", "symbol": "0700.HK", "exchange": "HKEX", "assetClass": "equity", "currency": "HKD"}
    hk_footnotes: list[dict[str, Any]] = []
    strategy_specs._spec_from_instrument(
        hk_inst,
        strategy_settings.effective("HK", {}),
        {"unavailable": {"boardLot": "missing", "priceIncrement": "missing"}},
        footnotes=hk_footnotes,
    )
    assert {f["field"] for f in hk_footnotes} >= {"boardLot", "priceTick"}

    mt5_ok_terms = {"cfd": {"contractSize": 100.0, "tickSize": 0.01, "tickValue": 1.0, "point": 0.01}, "unavailable": {"swap": "broker omitted"}}
    mt5_footnotes: list[dict[str, Any]] = []
    strategy_specs._spec_from_instrument(
        mt5_inst, strategy_settings.effective("MT5_CFD", {}), mt5_ok_terms, footnotes=mt5_footnotes,
    )
    assert any(f["field"] == "swap" for f in mt5_footnotes)

    # 5. DES-05: Currency-aware HK min commission (HKD: 18, CNY: 15, USD: 2.25).
    for ccy, expected_min in (("HKD", 18.0), ("CNY", 15.0), ("USD", 2.25)):
        inst = {"instrumentId": f"hk:test_{ccy}", "column": f"T_{ccy}", "symbol": f"T_{ccy}", "exchange": "HKEX", "assetClass": "equity", "currency": ccy}
        sp = strategy_specs._spec_from_instrument(inst, strategy_settings.effective("HK", {"costs": {"commissionBps": 3.0}}))
        assert sp.commission_min == pytest.approx(expected_min)


def test_des01_02_03_04_settings_and_capabilities() -> None:
    # DES-01: CN auto-enables liquidation on leverage > 1 or shorting == "allowed", respects explicit False.
    eff_default = strategy_settings.effective("CN", {})
    assert eff_default["exchange"]["liquidation"] is False
    eff_lev = strategy_settings.effective("CN", {"exchange": {"leverage": 2.0}})
    assert eff_lev["exchange"]["liquidation"] is True
    eff_short = strategy_settings.effective("CN", {"shorting": "allowed"})
    assert eff_short["exchange"]["liquidation"] is True
    eff_explicit_off = strategy_settings.effective("CN", {"exchange": {"leverage": 2.0, "liquidation": False}})
    assert eff_explicit_off["exchange"]["liquidation"] is False

    # DES-02: latencyMs disabled in pure bars:ohlc (zeroed in effective), enabled in magnifier/quotes.
    eff_ohlc = strategy_settings.effective("US", {"eventMode": "bars", "intrabar": "ohlc", "latencyMs": 250})
    assert eff_ohlc["latencyMs"] == 0
    eff_mag = strategy_settings.effective("US", {"eventMode": "bars", "intrabar": "magnifier", "latencyMs": 250})
    assert eff_mag["latencyMs"] == 250

    eur = {"instrumentId": "fx:EURUSD", "symbol": "EURUSD", "assetClass": "fx", "currency": "USD"}
    xau = {"instrumentId": "fx:XAUUSD", "symbol": "XAUUSD", "assetClass": "fx", "currency": "USD"}
    caps_ohlc = strategy_capabilities.build_strategy_capabilities([eur, xau], run_cfg={"eventMode": "bars", "intrabar": "ohlc"})
    assert caps_ohlc["latencyControl"]["enabled"] is False
    assert caps_ohlc["spreadControl"]["spreadMode"] == "synthetic_fixed"
    assert caps_ohlc["spreadControl"]["isHeterogeneousFxPool"] is True
    assert caps_ohlc["spreadControl"]["halfSpreadAbsEnabled"] is False

    caps_quotes = strategy_capabilities.build_strategy_capabilities([eur], run_cfg={"eventMode": "quotes", "intrabar": "tick"})
    assert caps_quotes["latencyControl"]["enabled"] is True
    assert caps_quotes["spreadControl"]["spreadMode"] == "real_bid_ask"
    assert caps_quotes["spreadControl"]["fixedSpreadEditable"] is False

    # DES-04: preferred_tick_kind checks marketEventModes dict before eventModes list.
    tk = strategy_settings.preferred_tick_kind({
        "marketEventModes": {"quotes": False, "trades": True},
        "eventModes": [
            {"id": "quotes", "enabled": True},
            {"id": "trades", "enabled": False},
        ],
    })
    assert tk == "trades"


def test_q2_03_des08_report_diagnostics_ledger_verify_and_cagr_overflow(tmp_path: Path) -> None:
    # 1. metrics.cagr must not crash with OverflowError on extreme annualization + positive growth.
    val = quant_metrics.cagr([0.1, 0.1, 0.1], 10_000_000.0)
    assert val is None or np.isfinite(val)

    # 2. _resolve_bar_intrabar_inputs must NOT silently switch quotes <-> trades.
    fstore = freeze_store.DataFreezeStore(tmp_path / "freezes")
    src_tr = tmp_path / "aapl_trades.parquet"
    pq.write_table(
        pa.table({"time": pa.array([1_700_000_000_000_000_000], type=pa.int64()), "price": [10.0], "size": [1.0]}),
        src_tr,
    )
    committed = fstore.write_freeze_v3(
        fingerprint_payload={"test": "no_silent_switch"},
        timeframe="1d",
        start_date="2025-01-02",
        end_date="2025-01-02",
        bars=None,
        info={"instruments": [{"instrumentId": "us:AAPL", "column": "AAPL", "symbol": "AAPL"}]},
        streams={"trades": [{"instrumentId": "us:AAPL", "srcPath": str(src_tr), "rows": 1}]},
    )
    sp_aapl = InstrumentSpec(symbol="AAPL", instrument_id="us:AAPL", market="US", currency="USD")
    cfg_quotes = EngineConfig(
        initial_capital=10_000.0,
        currency="USD",
        event_mode="bars",
        intrabar="tick",
        tick_kind="quotes",
    )
    with pytest.raises(ContractError) as exc_no_switch:
        strategy_compute._resolve_bar_intrabar_inputs(
            fstore, committed["freezeId"], cfg_quotes, {"tickKind": "quotes"}, [sp_aapl],
        )
    assert exc_no_switch.value.code == "no_data"

    # 3. DES-08 Report diagnostics + ledger table on real ClockEngine run.
    assert "ledger" in strategy_read.ALLOWED_TABLES
    n = 6
    base_ns = int(pd.Timestamp("2025-01-02T14:30:00Z").as_unit("ns").value)
    day_ns = 86_400_000_000_000
    open_ns = np.array([base_ns + i * day_ns for i in range(n)], dtype=np.int64)
    close_ns = open_ns + 23_400_000_000_000
    prices = np.array([[100.0], [102.0], [105.0], [103.0], [108.0], [110.0]], dtype=np.float64)
    md = build_market_data(
        specs=[sp_aapl],
        open_times_ns=open_ns,
        close_times_ns=close_ns,
        raw_open=prices,
        raw_high=prices + 1.0,
        raw_low=prices - 1.0,
        raw_close=prices,
        raw_volume=np.full((n, 1), 100_000.0, dtype=np.float64),
    )

    class _DiagStrategy(Strategy):
        def on_bars(self, ctx: Any, bars: Any) -> None:
            if ctx.bar_index == 0:
                # Deploy ~99% of capital so next bar's extra buy order is rejected for insufficient cash/max_position!
                ctx.broker.buy("AAPL", 98.0, tag="breakout")
            elif ctx.bar_index == 1:
                ctx.broker.buy("AAPL", 50.0, tag="over_limit")
            elif ctx.bar_index == 3:
                ctx.broker.close("AAPL")

    cfg = EngineConfig(initial_capital=10_000.0, currency="USD", shorting="off", max_position=1.0)
    eng = ClockEngine(md, _DiagStrategy(), cfg)
    try:
        res = eng.run()
    finally:
        eng.dispose()

    footnotes = [{"symbol": "AAPL", "instrumentId": "us:AAPL", "field": "priceTick", "fallback": 0.01, "reason": "defaulted"}]
    report = build_report(
        res,
        md,
        cfg,
        settings={"run": strategy_settings.effective("US", {})},
        freeze_id="frz_diag",
        spec_footnotes=footnotes,
    )
    sections = report["sections"]
    assert sections["summary"]["tiles"]["rejected"] >= 1
    assert sections["orders"]["rejectedByReason"]
    assert all("reason" in row and "count" in row for row in sections["orders"]["rejectedByReason"])
    assert all("symbol" in row for row in report["tables"]["orders"])
    assert "minMarginLevelPct" in sections["account"]
    assert any(row["tag"] == "breakout" for row in sections["trades"]["byEntryTag"])
    sec_set = sections["settings"]
    for key in ("eventMode", "intrabar", "positionMode", "hedgedMarginMode", "latencyMs", "ticksProcessed", "spreadMode", "specFootnotes", "instruments"):
        assert key in sec_set, f"Missing key in sections.settings: {key}"
    assert sec_set["specFootnotes"] == footnotes
    assert sec_set["instruments"][0]["symbol"] == "AAPL"
    assert "takerFee" in sec_set["instruments"][0]
    assert "ledger" in report["tables"]


def test_q2_03_verify_on_ticks_sweep_cell_read_path_alignment(tmp_path: Path) -> None:
    run_dir = tmp_path / "runs" / "qrun_sweep1"
    cell_dir = run_dir / "cells" / "2"
    (cell_dir / "analyses").mkdir(parents=True, exist_ok=True)
    payload = {"computed": True, "cell": 2, "tickKind": "quotes", "ticksProcessed": 1234, "deltas": {"sharpe": -0.05}}
    (cell_dir / "analyses" / "verify_on_ticks.json").write_text(json.dumps(payload), encoding="utf-8")

    @dataclass
    class _FakeRunStore:
        root: Path

        def cell_dir(self, run_id: str, cell: int) -> Path:
            return self.root / run_id / "cells" / str(cell)

    services = SimpleNamespace(run_store=_FakeRunStore(tmp_path / "runs"), ctx=None)
    run = {"id": "qrun_sweep1", "runKind": "sweep", "directory": str(run_dir)}
    out = asyncio.run(
        strategy_read._read_wf_or_analysis_part(
            "verify_on_ticks", {"cell": 2}, run, services, run_dir, 2, True,
        )
    )
    assert out["cell"] == 2
    assert out["data"]["computed"] is True
    assert out["data"]["ticksProcessed"] == 1234


def test_des09_public_inputs_and_list_filters(tmp_path: Path) -> None:
    # 1. Explicit Literal enums on ReadRun.part and ReadRunTable.table.
    assert public_inputs.ReadRun(runId="qrun_1", part="verify_on_ticks").part == "verify_on_ticks"
    assert public_inputs.ReadRunTable(runId="qrun_1", table="ledger").table == "ledger"
    assert public_inputs.ReadRunTable(runId="qrun_1", table="fills").table == "fills"
    with pytest.raises(ValidationError):
        public_inputs.ReadRunTable(runId="qrun_1", table="not_a_real_table")  # type: ignore[arg-type]

    # 2. PublishFromPreview accepts onUnmatched consistently with PublishFromFile.
    p_prev = public_inputs.PublishFromPreview(source="from_import", previewId="prev_1", name="Snap", onUnmatched="skip")
    assert p_prev.onUnmatched == "skip"
    p_file = public_inputs.PublishFromFile(
        source="from_import",
        filePath="a.csv",
        kind="signal",
        columns=public_inputs.ImportColumns(date="date", value="val"),
        name="Snap",
        onUnmatched="skip",
    )
    assert p_file.onUnmatched == "skip"

    # 3. public_pages._filter_frame and _parquet_page support list values (`isin`).
    t0 = pd.Timestamp("2025-01-02T00:00:00Z")
    df = pd.DataFrame({
        "barOpenAt": [t0, t0, t0, t0],
        "date": ["2025-01-02"] * 4,
        "kind": ["order", "fill", "warn", None],
        "msg": ["a", "b", "c", "d"],
    })
    filtered = public_pages._filter_frame(df, {"filter": {"kind": ["order", "fill"]}})
    assert list(filtered["msg"]) == ["a", "b"]

    filtered_null = public_pages._filter_frame(df, {"filter": {"kind": ["warn", None]}})
    assert list(filtered_null["msg"]) == ["c", "d"]

    pq_path = tmp_path / "log.parquet"
    df.to_parquet(pq_path)
    count, page_df = public_pages._parquet_page(pq_path, {"filter": {"kind": ["order", "fill"]}, "limit": 10})
    assert count == 2
    assert list(page_df["msg"]) == ["a", "b"]
    count_null, page_null = public_pages._parquet_page(pq_path, {"filter": {"kind": ["warn", None]}, "limit": 10})
    assert count_null == 2
    assert list(page_null["msg"]) == ["c", "d"]


# ---------------------------------------------------------------------------
# 3. AI <-> Quant Ecosystem, Stubs, Docs & Developer Registration (AIQ-01..03)
# ---------------------------------------------------------------------------


def test_aiq01_02_03_options_stubs_docs_and_developer_registration(tmp_path: Path) -> None:
    # 1. StrategyAdapter.read_options returns all 23 real indicators and real universe markets.
    strat_dir = tmp_path / "strat_obj"
    strat_dir.mkdir(parents=True, exist_ok=True)
    code = (
        "from talyx_quant import Strategy\n"
        "class Demo(Strategy):\n"
        "    def on_bars(self, ctx, bars):\n"
        "        pass\n"
        "    def on_aggregated_bar(self, ctx, timeframe_rank, bar):\n"
        "        pass\n"
    )
    (strat_dir / "strategy.py").write_text(code, encoding="utf-8")
    adapter = StrategyAdapter()
    obj = {
        "id": "obj_1",
        "kind": "strategy",
        "directory": str(strat_dir),
        "entry": "strategy.py",
        "settings": {
            "data": {"symbols": [{"instrumentId": "perp:BTCUSDT", "symbol": "BTCUSDT", "marketType": "swap", "assetClass": "crypto"}], "timeframe": "1h"},
            "run": {"eventMode": "bars", "intrabar": "ohlc"},
        },
    }
    val_res = asyncio.run(adapter.validate_object("code", {}, obj, None))
    assert val_res["valid"] is True

    opts = asyncio.run(adapter.read_options(obj, SimpleNamespace(ctx=None, freeze_store=None, lists=None)))
    assert set(opts["indicators"]) == set(indicators.SUPPORTED_INDICATORS)
    assert len(opts["indicators"]) == 23
    for fake in ("bbands", "donchian", "std", "vwap"):
        assert fake not in opts["indicators"]
    assert opts["markets"] == ["CRYPTO_PERP"]
    assert opts["strategyCapabilities"]["markets"] == ["CRYPTO_PERP"]
    assert opts["strategyCapabilities"]["latencyControl"]["enabled"] is False

    # 2. talyx_quant runtime exports & .pyi stub completeness.
    import modules.quant.talyx_quant as tq

    for sym_name in ("Strategy", "TickView", "TradeTickView", "OrderView", "Position", "Order", "Fill"):
        assert hasattr(tq, sym_name), f"talyx_quant missing export: {sym_name}"
    pyi_text = Path("modules/quant/talyx_quant.pyi").read_text(encoding="utf-8")
    for token in (
        "class Strategy",
        "OrderView = Order",
        "reject_reason",
        "is_warmup",
        "tick_count",
        "fx_rate",
        "def modify_position(",
        "def order(self, order_or_id",
        "def positions(self, symbol: str | None = None) -> list[Position]",
        "class StreamingIndicatorFacade",
    ):
        assert token in pyi_text, f"talyx_quant.pyi missing {token}"

    # 3. All docs <= 19,500 chars and GUIDE.md body <= 2,485 chars.
    docs_dir = Path("modules/quant/docs")
    doc_files = sorted(docs_dir.glob("*.md"))
    assert {p.name for p in doc_files} >= {"strategy.md", "market_rules.md", "research.md", "migration_pine_mql5.md"}
    for p in doc_files:
        text = p.read_text(encoding="utf-8")
        assert len(text) <= 19_500, f"{p.name} exceeds 19,500 chars: {len(text)}"

    guide_raw = Path("modules/quant/GUIDE.md").read_text(encoding="utf-8")
    guide_body = guide_raw.split("---", 2)[2].strip()
    assert len(guide_body) <= 2_485, f"GUIDE.md body exceeds 2,485 chars: {len(guide_body)}"
    for required in (
        "strategy",
        "market-rules",
        "research",
        "migration",
        "read_resources",
        "until:null",
        "ledger",
    ):
        assert required in guide_body, f"GUIDE.md missing required token: {required}"
    from modules.quant.native import strategy_presets
    preset_ids = {p["id"] for p in strategy_presets.preset_list()}
    assert {"strategy_ma_cross", "strategy_trade_flow_momentum"} <= preset_ids

    # 4. talyx.module.json declares developer docs & quant_entry._read_quant_doc serves all 4 topics.
    manifest = json.loads(Path("modules/quant/talyx.module.json").read_text(encoding="utf-8"))
    ai_doc_topics = {d["topic"] for d in manifest["ai"]["docs"]}
    assert {"strategy", "market-rules", "research", "migration"} <= ai_doc_topics
    import re
    for topic in ai_doc_topics:
        assert re.fullmatch(r"[a-z][a-z0-9-]{0,39}", topic), f"invalid ai.docs topic {topic!r}"
    dev_support = manifest["provides"]["developer.development_support"]
    dev_doc_keys = {d["source"]["sourceKey"] for d in dev_support[0]["descriptor"]["documentation"]}
    assert {"strategy", "market-rules", "research", "migration"} <= dev_doc_keys
    for topic in ("strategy", "market-rules", "research", "migration"):
        doc_payload = asyncio.run(quant_entry._read_quant_doc({"sourceKey": topic}))
        assert doc_payload["sourceKey"] == topic
        assert doc_payload["language"] == "markdown"
        assert len(doc_payload["content"]) > 100


def test_rev2a_remediation_seams_precheck_retry_freeze_specs_and_report(tmp_path: Path) -> None:
    from modules.quant.backend import allocation_runs, signal_runs
    from modules.quant.native.strategy_engine import report_sections

    # 1. Signal & Allocation prepare_* forward PrecheckDialogs retry overrides (source + depthConflictResolution).
    recorded_freeze_calls: list[dict[str, Any]] = []

    class _RecordingFreeze:
        async def freeze_bars(self, **kwargs: Any) -> dict[str, Any]:
            recorded_freeze_calls.append(kwargs)
            return {"freezeId": f"frz_{len(recorded_freeze_calls)}"}

    sig_services = SimpleNamespace(freeze=_RecordingFreeze(), freeze_store=None)
    sig_run = {
        "id": "qrun_sig_retry",
        "settings": {
            "mode": "formula",
            "formula": "$close",
            "data": {"symbols": ["US:AAPL"], "timeframe": "1d", "start": "2018-01-01", "end": "2024-01-01"},
            "run": {},
        },
    }
    fid_sig = asyncio.run(
        signal_runs.prepare_signal(
            sig_run,
            {"source": "yahoo", "depthConflictResolution": "use_deeper_free_source"},
            sig_services,
            None,
        )
    )
    assert fid_sig == "frz_1"
    assert recorded_freeze_calls[-1]["source"] == "yahoo"
    assert recorded_freeze_calls[-1]["replace_source"] is True

    alloc_run_dir = tmp_path / "alloc_run"
    alloc_run_dir.mkdir(parents=True, exist_ok=True)
    alloc_services = SimpleNamespace(
        freeze=_RecordingFreeze(),
        freeze_store=None,
        run_store=SimpleNamespace(run_dir=lambda _rid: alloc_run_dir),
    )
    alloc_run = {
        "id": "qrun_alloc_retry",
        "runKind": "single",
        "entry": "allocation.py",
        "dataRequest": {"symbols": ["US:SPY", "US:TLT"], "timeframe": "1d", "start": "2018-01-01", "end": "2024-01-01"},
        "settings": {
            "mode": "standard",
            "params": {
                "currency": "USD",
                "pool": [
                    {"ticker": "US:SPY", "group": "Equity", "currency": "USD"},
                    {"ticker": "US:TLT", "group": "Bond", "currency": "USD"},
                ],
            },
            "run": {},
        },
    }
    fid_alloc = asyncio.run(
        allocation_runs.prepare_allocation(
            alloc_run,
            {"source": "yahoo", "depthConflictResolution": "use_deeper_free_source"},
            alloc_services,
            None,
        )
    )
    assert fid_alloc == "frz_2"
    assert recorded_freeze_calls[-1]["source"] == "yahoo"
    assert recorded_freeze_calls[-1]["replace_source"] is True

    # 2. DES-07: Changing stream-shaping run fields (eventMode / intrabar) clears pinned data.freezeId unless explicitly re-pinned.
    data_dir = tmp_path / "obj_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    ctx = _FakeCtx({}, data_dir=data_dir, workspace_dir=tmp_path / "obj_ws")
    records = WorkRecords(data_dir)
    registry = AdapterRegistry()
    registry.register(StrategyAdapter())
    library = Library(ctx, records, data_dir)
    store = object_store.ObjectStore(ctx, records, registry, library)
    created = store.create({
        "kind": "strategy",
        "name": "Stream Freeze Clear",
        "code": "class S:\n    def on_bars(self, ctx, bars):\n        pass\n",
        "data": {"symbols": ["US:AAPL"], "timeframe": "1d", "start": "2024-01-01", "freezeId": "frz_pinned_bars"},
        "run": {"eventMode": "bars", "intrabar": "ohlc"},
    }, workspace_id="ws-rev2a")
    switched = store.update(
        created["id"],
        {"expectedVersion": created["version"], "run": {"eventMode": "bars", "intrabar": "magnifier", "magnifierTimeframe": "1h"}},
    )
    assert "freezeId" not in switched["settings"]["data"]

    # 3. D-07: HK boardLot footnote surfaces Market's real unavailable["stock"] reason.
    hk_inst = {"instrumentId": "hk:0700.HK", "column": "0700.HK", "symbol": "0700.HK", "exchange": "HKEX", "assetClass": "equity", "currency": "HKD"}
    hk_notes: list[dict[str, Any]] = []
    strategy_specs._spec_from_instrument(
        hk_inst,
        strategy_settings.effective("HK", {}),
        {"unavailable": {"stock": "No HKEX board lot for 0700.HK", "minQuantity": "No HKEX board lot for 0700.HK"}},
        footnotes=hk_notes,
    )
    board_note = next(fn for fn in hk_notes if fn["field"] == "boardLot")
    assert "No HKEX board lot for 0700.HK" in board_note["reason"]

    # 4. Report SettingsSection: MT5 cfd_point precision, commission.perLot export, and explicit half_spread_abs=0.0 clearing cfdSpreadPoints.
    mt5_default_sp = InstrumentSpec(
        symbol="EURUSD", instrument_id="mt5:EURUSD", market="MT5_CFD", currency="USD",
        price_tick=0.0001, cfd_point=0.00001, cfd_spread_points=15.0, half_spread_abs=None, commission_per_lot=7.0,
    )
    mt5_zero_override_sp = InstrumentSpec(
        symbol="XAUUSD", instrument_id="mt5:XAUUSD", market="MT5_CFD", currency="USD",
        price_tick=0.01, cfd_point=0.01, cfd_spread_points=20.0, half_spread_abs=0.0, commission_per_lot=5.0,
    )
    assert report_sections._resolved_half_spread_abs(mt5_default_sp) == pytest.approx(0.5 * 15.0 * 0.00001)
    assert report_sections._effective_cfd_spread_points(mt5_default_sp) == pytest.approx(15.0)
    assert report_sections._resolved_half_spread_abs(mt5_zero_override_sp) == pytest.approx(0.0)
    assert report_sections._effective_cfd_spread_points(mt5_zero_override_sp) == pytest.approx(0.0)
    fake_res = SimpleNamespace(initial_capital=10_000.0, currency="USD", ticks_processed=0)
    fake_md = SimpleNamespace(specs=[mt5_default_sp, mt5_zero_override_sp])
    sec = report_sections._build_settings_section(
        fake_res, fake_md, EngineConfig(initial_capital=10_000.0, currency="USD"),
        ann=252, freeze_id=None, until_latest=False, resolved_until=None, settings={},
    )
    assert sec["instruments"][0]["commission"]["perLot"] == pytest.approx(7.0)
    assert sec["instruments"][0]["cfdSpreadPoints"] == pytest.approx(15.0)
    assert sec["instruments"][1]["commission"]["perLot"] == pytest.approx(5.0)
    assert sec["instruments"][1]["cfdSpreadPoints"] == pytest.approx(0.0)
    assert sec["instruments"][1]["halfSpreadAbs"] == pytest.approx(0.0)

    # 5. MT5 live-verification regressions: canonical hedgedMarginMode and near-zero gross shareOfGross guard.
    sec_larger = report_sections._build_settings_section(
        fake_res, fake_md,
        EngineConfig(initial_capital=10_000.0, currency="USD", position_mode="ticket", hedged_margin_mode="default"),
        ann=252, freeze_id=None, until_latest=False, resolved_until=None, settings={},
    )
    sec_both = report_sections._build_settings_section(
        fake_res, fake_md,
        EngineConfig(initial_capital=10_000.0, currency="USD", position_mode="ticket", hedged_margin_mode="gross"),
        ann=252, freeze_id=None, until_latest=False, resolved_until=None, settings={},
    )
    assert sec_larger["hedgedMarginMode"] == "larger_leg"
    assert sec_both["hedgedMarginMode"] == "both_legs"

    proj = {"hasTax": False, "hasBorrow": False}
    dust_rows = report_sections._cost_breakdown_rows(
        {"gross": -5.820677273504771e-12, "fees": 0.0, "spread": 0.6, "impact": 0.0, "swap": 0.0, "swapIncluded": True, "net": -0.6},
        proj,
        100_000.0,
    )
    by_name = {r["name"]: r for r in dust_rows}
    assert by_name["Spread"]["shareOfGross"] is None
    assert math.copysign(1.0, by_name["Gross P&L"]["amount"]) > 0.0
    assert math.copysign(1.0, by_name["Fees"]["amount"]) > 0.0

    real_rows = report_sections._cost_breakdown_rows(
        {"gross": 100.0, "fees": 2.0, "spread": 5.0, "impact": 0.0, "net": 93.0},
        proj,
        100_000.0,
    )
    assert next(r for r in real_rows if r["name"] == "Spread")["shareOfGross"] == pytest.approx(0.05)

    # 6. Multi-market E2E sweep regressions: string position_side parsing & profitFactor precision consistency.
    from modules.quant.native.strategy_engine.types import PositionSide

    assert PositionSide.parse("long") == PositionSide.LONG
    assert PositionSide.parse("SHORT") == PositionSide.SHORT
    assert PositionSide.parse("net") == PositionSide.NET
    assert PositionSide.parse(PositionSide.LONG) == PositionSide.LONG
    with pytest.raises(ValueError, match="Invalid position_side"):
        PositionSide.parse("sideways")

    side_sum = report_sections._side_summary([
        {"id": 1, "exit": 2, "pnl": 4.6339, "bars": 2, "mae": -0.01, "mfe": 0.01, "ret": 0.001, "days": 1.0},
        {"id": 2, "exit": 3, "pnl": -1000.0, "bars": 2, "mae": -0.02, "mfe": 0.0, "ret": -0.01, "days": 1.0},
    ])
    assert side_sum["profitFactor"] == pytest.approx(0.004634, abs=1e-6)

