"""Unit tests for Quant D1 Fundamentals storage, cursor, capabilities, and strict PIT guards."""
from __future__ import annotations

import asyncio
import errno
import json
import math
import os
import pickle
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from talyx_sdk import ContractError

from modules.quant.backend.adapters.signal import SignalAdapter
from modules.quant.backend.adapters.signal_fields import signal_field_specs
from modules.quant.backend.freeze_extras import (
    _freeze_financials_extra,
    _freeze_stock_research_extras,
)
from modules.quant.backend.freeze_store import DataFreezeStore, strip_volatile_meta
from modules.quant.backend.market_precheck import _apply_run_data_overrides, precheck_object_run
from modules.quant.backend.run_data_plan import build_run_data_plan
from modules.quant.native import capabilities as CAP
from modules.quant.native.formula import FUNDAMENTAL_FIELDS, leaves, parse
from modules.quant.native.fundamentals import (
    FundamentalsCursor,
    FundamentalsDataset,
    ShareObservation,
    SplitEvent,
    SymbolFundamentals,
    align_fundamentals_panel,
    build_fundamentals_dataset,
    effective_pit_shares,
    is_stale,
)
from modules.quant.native.market_facts import instant_ms
from modules.quant.native.signal_engine.panel import SignalPanel, parse_shares_extra
from modules.quant.native.strategy_engine.clock import ClockEngine
from modules.quant.native.strategy_engine.market_data import build_market_data
from modules.quant.native.strategy_engine.runtime import RustClockEngine
from modules.quant.native.strategy_engine.types import CorporateAction, EngineConfig, InstrumentSpec
from modules.quant.quant_api.notebook import _InMemoryFreezeStore

DAY_NS = 86_400_000_000_000
NS = 1_000_000_000


def _ts(y: int, m: int, d: int) -> int:
    return int(datetime(y, m, d, tzinfo=UTC).timestamp()) * NS


def test_freeze_store_zero_copy_parquet_hardlink_and_deterministic_keyhash(tmp_path: Path):
    """Hard-linked Parquet extras strip volatile fetchedAt/asOf so identical data yields identical keyHash."""
    store = DataFreezeStore(tmp_path / "qstore")
    src_pq = tmp_path / "source_fin.parquet"
    tbl = pa.table({
        "instrumentId": ["US:AAPL"],
        "sourceId": ["sec"],
        "metric": ["roe_ttm"],
        "periodEnd": [_ts(2024, 3, 31)],
        "periodKind": ["TTM"],
        "value": [0.35],
        "unit": ["ratio"],
        "currency": [None],
        "knownAt": [_ts(2024, 5, 1)],
        "revision": [0],
        "scope": ["standard"],
    })
    pq.write_table(tbl, src_pq)
    bars = pd.DataFrame({
        "time": [1717372800000],
        "openAt": [1717372800000],
        "closeAt": [1717394400000],
        "knownAt": [1717394400000],
        "sessionDate": ["2024-06-03"],
        "label": [1717372800000],
        "instrumentId": ["US:AAPL"],
        "column": ["US:AAPL"],
        "open": [200.0],
        "high": [201.0],
        "low": [199.0],
        "close": [200.0],
        "volume": [1000.0],
        "mp": [1.0],
        "mv": [1.0],
        "isMember": [True],
    })
    base_info = {
        "timeframe": "1d",
        "instruments": [{"instrumentId": "US:AAPL", "column": "US:AAPL"}],
        "revisions": {
            "US:AAPL": {
                "financials": {
                    "sourceId": "sec",
                    "revision": 1,
                    "filingDateMode": "strict",
                    "fetchedAt": "2024-06-04T01:00:00Z",
                    "asOf": "2024-06-04T01:00:00Z",
                }
            }
        },
    }
    alt_info = json.loads(json.dumps(base_info))
    alt_info["revisions"]["US:AAPL"]["financials"]["fetchedAt"] = "2025-01-01T00:00:00Z"
    alt_info["revisions"]["US:AAPL"]["financials"]["asOf"] = "2025-01-01T00:00:00Z"

    extra_payload = {
        "financials": {
            "__parquet_extra__": True,
            "srcPath": str(src_pq),
            "meta": {"filingDateMode": "strict", "rawSpecs": []},
        }
    }
    fp = {"symbols": ["US:AAPL"], "timeframe": "1d", "start": "2024-06-03", "filingDateMode": "strict"}
    c1 = store.write_freeze(
        fingerprint_payload=fp, timeframe="1d", start_date="2024-06-03", end_date="2024-06-03",
        bars=bars, info=base_info, extras=extra_payload, export=False,
    )
    c2 = store.write_freeze(
        fingerprint_payload=fp, timeframe="1d", start_date="2024-06-03", end_date="2024-06-03",
        bars=bars, info=alt_info, extras=extra_payload, export=False,
    )
    assert c1["freezeId"] == c2["freezeId"]
    assert strip_volatile_meta(base_info) == strip_volatile_meta(alt_info)

    # read_extra returns None for Parquet extras; read_extra_table returns exact Arrow Table
    assert store.read_extra(c1["freezeId"], "financials") is None
    loaded = store.read_extra_table(c1["freezeId"], "financials")
    assert loaded is not None
    assert loaded.num_rows == 1
    assert loaded.column("metric").to_pylist() == ["roe_ttm"]
    assert math.isclose(loaded.column("value").to_pylist()[0], 0.35, rel_tol=1e-12)


def test_freeze_financials_rejects_non_pit_source_in_strict_mode(tmp_path: Path):
    """Any financial source reporting pointInTime=False must be rejected under strict mode."""
    pq_path = tmp_path / "nonpit.parquet"
    meta_bytes = json.dumps({
        "coverage": [{
            "instrumentId": "CN:600519.SH",
            "sourceId": "eastmoney",
            "pointInTime": False,
            "filingDateMode": "statutory_lag",
        }]
    }).encode("utf-8")
    tbl = pa.table({"instrumentId": pa.array([], type=pa.string())})
    tbl = tbl.replace_schema_metadata({b"talyx.research.meta": meta_bytes})
    pq.write_table(tbl, pq_path)

    class _FakeCtx:
        async def call(self, action: str, payload: dict):
            assert action == "market.read_research"
            return {"file": {"path": str(pq_path), "sha256": "deadbeef"}}

    info = {"instruments": [{"instrumentId": "CN:600519.SH", "currency": "CNY"}], "revisions": {"CN:600519.SH": {}}}
    with pytest.raises(ContractError) as exc:
        asyncio.run(
            _freeze_financials_extra(
                _FakeCtx(),
                ["CN:600519.SH"],
                info,
                {"asOf": "2024-06-14T23:59:59Z", "end": "2024-06-14"},
                filing_date_mode="strict",
            )
        )
    assert exc.value.code == "unsupported"


def test_fundamentals_cursor_o1_advance_and_backward_seek_safety():
    """FundamentalsCursor advances O(1) forward, resets cleanly on backward seek, and handles stale/splits."""
    k1 = _ts(2024, 5, 1)
    p1 = _ts(2024, 3, 31)
    k2 = _ts(2024, 8, 1)
    p2 = _ts(2024, 6, 30)
    sym = SymbolFundamentals(
        instrument_id="US:AAPL",
        symbol="AAPL",
        trade_currency="USD",
        reporting_currency="USD",
        reporting_cadence="quarterly",
        facts_by_metric={
            "net_income_ttm": ((k1, p1, 0, 100e9), (k2, p2, 0, 120e9)),
            "roe_ttm": ((k1, p1, 0, 0.30), (k2, p2, 0, 0.36)),
        },
        shares=(ShareObservation(date_ns=p1, shares=10e9, kind="total", known_at_ns=k1),),
        splits=(SplitEvent(ex_date_ns=_ts(2024, 6, 10), ratio=2.0, known_at_ns=_ts(2024, 5, 20)),),
    )
    ds = FundamentalsDataset(by_id={"US:AAPL": sym}, aliases={"AAPL": "US:AAPL"}, fx_usd_per_ccy={})
    cur = FundamentalsCursor(ds)

    assert math.isnan(cur.get("AAPL", "roe_ttm", _ts(2024, 4, 30), 200.0))
    assert math.isclose(cur.get("AAPL", "roe_ttm", _ts(2024, 6, 1), 200.0), 0.30, rel_tol=1e-12)
    assert math.isclose(cur.get("AAPL", "pe_ttm", _ts(2024, 6, 1), 200.0), 20.0, rel_tol=1e-12)
    # After 2-for-1 split on 2024-06-10, raw_close halves to 100 -> market_cap & pe_ttm unchanged
    assert math.isclose(cur.get("AAPL", "pe_ttm", _ts(2024, 6, 10), 100.0), 20.0, rel_tol=1e-12)
    # After Q2 release
    assert math.isclose(cur.get("AAPL", "roe_ttm", _ts(2024, 8, 5), 100.0), 0.36, rel_tol=1e-12)
    # Backward seek resets cleanly
    assert math.isclose(cur.get("AAPL", "roe_ttm", _ts(2024, 6, 1), 200.0), 0.30, rel_tol=1e-12)
    # Stale decay (>195d from k2)
    assert math.isnan(cur.get("AAPL", "roe_ttm", k2 + 196 * DAY_NS, 100.0))


def test_formula_and_signal_capabilities_cover_all_37_fields_and_raw_fin():
    """All 37 canonical $fields + $raw_fin.<alias> parse cleanly and request required extras."""
    assert len(FUNDAMENTAL_FIELDS) == 37
    specs = signal_field_specs()
    fin_specs = [s for s in specs if s["group"] == "fundamentals"]
    assert len(fin_specs) == 37
    # Explicitly distinguishes $market_cap vs USD $size and US dividends_paid_ttm vs CN dividend_yield
    by_name = {s["name"]: s for s in specs}
    assert "trading currency" in by_name["$market_cap"]["help"].lower()
    assert "usd" in by_name["$size"]["help"].lower()
    assert "corporate actions" in by_name["$dividends_paid_ttm"]["help"].lower()

    # Parse all 37 fields + raw_fin without adding any new operators
    for name in FUNDAMENTAL_FIELDS:
        parsed = parse(f"CSRank({name})")
        assert name in leaves(parsed)
    parsed_raw = parse("CSRank($raw_fin.deferred_rev / $revenue_ttm)")
    assert "$raw_fin.deferred_rev" in leaves(parsed_raw)

    # required_signal_extras: stored-only needs financials; dynamic needs financials+shares+corporate_actions+fx
    ex_stored = CAP.required_signal_extras({"formula": "CSRank($roe_ttm)"})
    assert "financials" in ex_stored
    assert "shares" not in ex_stored

    ex_dyn = CAP.required_signal_extras({"formula": "CSRank(-$pe_ttm)"})
    assert set(ex_dyn) == {"financials", "shares", "corporate_actions"}

    ex_custom = CAP.required_signal_extras({
        "params": {"customFormulas": [{"name": "val", "formula": "$ev_ebitda"}]},
    })
    assert set(ex_custom) == {"financials", "shares", "corporate_actions"}

    ex_code = CAP.required_signal_extras(
        {}, code_text="def compute(data, params):\n    return data.fundamentals['pe_ttm']\n"
    )
    assert set(ex_code) == {"financials", "shares", "corporate_actions"}

    # SignalAdapter.read_options exposes fieldSpecs
    opts = asyncio.run(SignalAdapter().read_options({}, None))
    assert len(opts["fieldSpecs"]) >= 37 + 12
    assert len(opts["operators"]) == 47


def test_stale_and_float_shares_edge_cases():
    k = _ts(2024, 5, 1)
    p = _ts(2024, 3, 31)
    assert is_stale(k + 195 * DAY_NS, k, p, "quarterly") is False
    assert is_stale(k + 196 * DAY_NS, k, p, "quarterly") is True
    assert is_stale(p + 230 * DAY_NS, p + 100 * DAY_NS, p, "quarterly") is False
    assert is_stale(p + 231 * DAY_NS, p + 100 * DAY_NS, p, "quarterly") is True
    assert is_stale(k + 400 * DAY_NS, k, p, "annual") is False
    assert is_stale(k + 401 * DAY_NS, k, p, "annual") is True
    assert is_stale(p + 510 * DAY_NS, p + 150 * DAY_NS, p, "annual") is False
    assert is_stale(p + 511 * DAY_NS, p + 150 * DAY_NS, p, "annual") is True

    # Float-only shares must never be used as total shares for market_cap
    float_only = [ShareObservation(date_ns=p, shares=5e8, kind="float", known_at_ns=k)]
    assert math.isnan(effective_pit_shares(k + DAY_NS, float_only, []))
    mixed = [
        ShareObservation(date_ns=p, shares=10e8, kind="total", known_at_ns=k),
        ShareObservation(date_ns=p + 10 * DAY_NS, shares=5e8, kind="float", known_at_ns=k + 10 * DAY_NS),
    ]
    assert math.isclose(effective_pit_shares(k + 20 * DAY_NS, mixed, []), 10e8, rel_tol=1e-12)


def test_parquet_shares_int64_ns_timestamps_and_inmemory_store_parity():
    """Parquet int64 ns shares timestamps and tidy DataFrames parse causally into panel.shares (P0 fix)."""
    assert instant_ms(_ts(2024, 5, 1)) == _ts(2024, 5, 1) // 1_000_000
    assert instant_ms(1714521600000) == 1714521600000

    dates = pd.DatetimeIndex(["2024-04-30", "2024-05-02", "2024-06-03"], tz="UTC")
    close_ms = (dates.as_unit("ns").asi8 // 1_000_000) + 16 * 3600 * 1000
    info = {"instruments": [{"instrumentId": "US:AAPL", "column": "US:AAPL", "symbol": "AAPL"}]}

    shares_tbl = pa.table({
        "instrumentId": pa.array(["US:AAPL", "US:AAPL"], type=pa.string()),
        "sourceId": pa.array(["sec", "sec"], type=pa.string()),
        "date": pa.array([_ts(2024, 3, 31), _ts(2024, 3, 31)], type=pa.int64()),
        "shares": pa.array([15_000_000_000.0, 12_000_000_000.0], type=pa.float64()),
        "kind": pa.array(["total", "float"], type=pa.string()),
        "knownAt": pa.array([_ts(2024, 5, 1), _ts(2024, 5, 1)], type=pa.int64()),
    })
    arr_from_tbl = parse_shares_extra(shares_tbl, dates, ["US:AAPL"], info, close_times=close_ms)
    assert arr_from_tbl is not None
    assert math.isnan(arr_from_tbl[0, 0])
    assert math.isclose(arr_from_tbl[1, 0], 15_000_000_000.0, rel_tol=1e-12)
    assert math.isclose(arr_from_tbl[2, 0], 15_000_000_000.0, rel_tol=1e-12)

    # Tidy long shares DataFrame (as stored in ResearchData._extras['shares']) must match Arrow Table
    shares_df = shares_tbl.to_pandas()
    arr_from_df = parse_shares_extra(shares_df, dates, ["US:AAPL"], info, close_times=close_ms)
    assert arr_from_df is not None
    assert np.allclose(arr_from_df, arr_from_tbl, equal_nan=True)

    # _InMemoryFreezeStore.read_extra returns None for Parquet-backed shares (matching DataFreezeStore)
    mem_store = _InMemoryFreezeStore(
        pd.DataFrame(),
        info,
        extras={"shares": shares_df, "__table__:shares": shares_tbl},
    )
    assert mem_store.read_extra("mem", "shares") is None
    assert mem_store.read_extra_table("mem", "shares") is shares_tbl


def test_post_t_10_for_1_split_valuation_parity_across_signal_and_strategy():
    """Post-t 10:1 split must NEVER shrink pre-split market_cap/pe_ttm in split_dividend or raw modes."""
    # Pre-split day t0 (2024-06-03): raw_close=1000, shares=1e9 -> mcap=1e12, ni=50e9 -> pe_ttm=20.
    # Post-split day t1 (2024-06-10): 10:1 split -> raw_close=100, eff_shares=10e9 -> mcap=1e12, pe_ttm=20.
    # Under split_dividend adjustment, bwd_close at t0 is 100 (10x smaller than raw_close=1000)!
    t0_open = _ts(2024, 6, 3) + 13 * 3600 * NS
    t0_close = _ts(2024, 6, 3) + 20 * 3600 * NS
    t1_open = _ts(2024, 6, 10) + 13 * 3600 * NS
    t1_close = _ts(2024, 6, 10) + 20 * 3600 * NS
    split_ex_ns = _ts(2024, 6, 10)
    split_known_ns = _ts(2024, 5, 25)
    k_q1 = _ts(2024, 5, 1)
    p_q1 = _ts(2024, 3, 31)

    sym = SymbolFundamentals(
        instrument_id="US:NVDA",
        symbol="NVDA",
        trade_currency="USD",
        reporting_currency="USD",
        reporting_cadence="quarterly",
        facts_by_metric={"net_income_ttm": ((k_q1, p_q1, 0, 50e9),)},
        shares=(ShareObservation(date_ns=p_q1, shares=1e9, kind="total", known_at_ns=k_q1),),
        splits=(SplitEvent(ex_date_ns=split_ex_ns, ratio=10.0, known_at_ns=split_known_ns),),
    )
    ds = FundamentalsDataset(
        by_id={"US:NVDA": sym},
        aliases={"NVDA": "US:NVDA", "US:NVDA": "US:NVDA"},
        fx_usd_per_ccy={},
    )

    bars = pd.DataFrame({
        "time": [t0_open // 1_000_000, t1_open // 1_000_000],
        "openAt": [t0_open // 1_000_000, t1_open // 1_000_000],
        "closeAt": [t0_close // 1_000_000, t1_close // 1_000_000],
        "knownAt": [t0_close // 1_000_000, t1_close // 1_000_000],
        "sessionDate": ["2024-06-03", "2024-06-10"],
        "label": [t0_open // 1_000_000, t1_open // 1_000_000],
        "instrumentId": ["US:NVDA", "US:NVDA"],
        "column": ["NVDA", "NVDA"],
        "open": [1000.0, 100.0],
        "high": [1010.0, 101.0],
        "low": [990.0, 99.0],
        "close": [1000.0, 100.0],
        "volume": [1e6, 1e7],
        "mp": [0.1, 1.0],
        "mv": [0.1, 1.0],
        "isMember": [True, True],
    })
    info = {
        "timeframe": "1d",
        "instruments": [{"instrumentId": "US:NVDA", "column": "NVDA", "symbol": "NVDA", "currency": "USD"}],
    }

    # 1. SignalPanel under BOTH split_dividend and raw adjustments
    for adj in ("split_dividend", "raw"):
        panel = SignalPanel.from_bars(bars, info, adjustment=adj)
        ref_close = panel.formula("Ref($close, 1)")
        if adj == "split_dividend":
            # SignalPanel uses causal price blocks: at post-split bar 1, Ref($close, 1) is split-adjusted to 100
            assert math.isclose(ref_close[1, 0], 100.0, rel_tol=1e-12)
        else:
            assert math.isclose(ref_close[1, 0], 1000.0, rel_tol=1e-12)
        grids, _ = align_fundamentals_panel(
            ds,
            columns=panel.columns,
            bar_closes_ms=panel.bar_closes,
            close_times_ms=panel.close_times,
            raw_close=panel.fields["raw_close"],
        )
        panel.fields.update(grids)
        mcap_res = panel.formula("$market_cap")
        pe_res = panel.formula("$pe_ttm")
        ref_mcap = panel.formula("Ref($market_cap, 1)")
        assert np.allclose(mcap_res[:, 0], [1e12, 1e12], rtol=1e-12)
        assert np.allclose(pe_res[:, 0], [20.0, 20.0], rtol=1e-12)
        assert math.isclose(ref_mcap[1, 0], 1e12, rel_tol=1e-12)

    # 2. Strategy bar mode (ClockEngine) under BOTH split_dividend and raw adjustments
    spec = InstrumentSpec(symbol="NVDA", instrument_id="US:NVDA", market="US", currency="USD", timezone="America/New_York")
    ca = CorporateAction(
        symbol_idx=0,
        ex_date="2024-06-10",
        ex_session_id=datetime(2024, 6, 10).date().toordinal(),
        ex_time_ns=split_ex_ns,
        split_ratio=10.0,
        cash_dividend=0.0,
    )
    for mp_col in (np.array([[0.1], [1.0]]), np.array([[1.0], [1.0]])):
        md = build_market_data(
            specs=[spec],
            open_times_ns=np.array([t0_open, t1_open], dtype=np.int64),
            close_times_ns=np.array([t0_close, t1_close], dtype=np.int64),
            raw_open=np.array([[1000.0], [100.0]]),
            raw_high=np.array([[1010.0], [101.0]]),
            raw_low=np.array([[990.0], [99.0]]),
            raw_close=np.array([[1000.0], [100.0]]),
            raw_volume=np.array([[1e6], [1e7]]),
            mp=mp_col,
            mv=mp_col,
            corporate_actions=[[ca]],
            fundamentals=ds,
        )
        observed: list[tuple[float, float]] = []

        class _CheckStrat:
            def on_bars(self, ctx, _bars):
                observed.append((
                    ctx.fundamentals.get("NVDA", "market_cap"),
                    ctx.fundamentals.get("US:NVDA", "pe_ttm"),
                ))

        eng = ClockEngine(md, _CheckStrat(), EngineConfig(currency="USD"))
        try:
            eng.run()
        finally:
            eng.dispose()
        assert len(observed) == 2
        for mcap_v, pe_v in observed:
            assert math.isclose(mcap_v, 1e12, rel_tol=1e-12)
            assert math.isclose(pe_v, 20.0, rel_tol=1e-12)


def test_intraday_and_tick_eod_known_at_blocks_same_day_lookahead_and_tick_instrument_id(tmp_path: Path):
    """Exchange EOD knownAt (23:59:59.999999999) is invisible to same-day intraday/ticks and visible next day."""
    ny = ZoneInfo("America/New_York")
    eod_may1 = int(datetime(2024, 5, 2, 0, 0, 0, tzinfo=ny).timestamp()) * NS - 1
    p_q1 = _ts(2024, 3, 31)
    sym = SymbolFundamentals(
        instrument_id="US:AAPL",
        symbol="AAPL",
        trade_currency="USD",
        reporting_currency="USD",
        reporting_cadence="quarterly",
        facts_by_metric={"net_income_ttm": ((eod_may1, p_q1, 0, 100e9),)},
        shares=(ShareObservation(date_ns=p_q1, shares=10e9, kind="total", known_at_ns=eod_may1),),
    )
    ds = FundamentalsDataset(
        by_id={"US:AAPL": sym},
        aliases={"AAPL": "US:AAPL", "US:AAPL": "US:AAPL"},
        fx_usd_per_ccy={},
    )
    t_same_10 = int(datetime(2024, 5, 1, 10, 0, tzinfo=ny).timestamp()) * NS
    t_same_15 = int(datetime(2024, 5, 1, 15, 0, tzinfo=ny).timestamp()) * NS
    t_next_0930 = int(datetime(2024, 5, 2, 9, 30, tzinfo=ny).timestamp()) * NS

    cur = FundamentalsCursor(ds)
    assert math.isnan(cur.get("AAPL", "pe_ttm", t_same_10, 200.0))
    assert math.isnan(cur.get("AAPL", "pe_ttm", t_same_15, 200.0))
    assert math.isclose(cur.get("AAPL", "pe_ttm", t_next_0930, 200.0), 20.0, rel_tol=1e-12)

    # Tick-mode RustClockEngine: both display symbol AND instrumentId ('US:AAPL') resolve raw tick price cleanly
    tick_pq = tmp_path / "aapl_trades.parquet"
    pq.write_table(
        pa.table({
            "time": pa.array([t_same_10, t_same_15, t_next_0930], type=pa.int64()),
            "price": pa.array([200.0, 200.0, 200.0], type=pa.float64()),
            "size": pa.array([10.0, 10.0, 10.0], type=pa.float64()),
            "side": pa.array([1, 1, 1], type=pa.int8()),
        }),
        tick_pq,
    )
    spec = InstrumentSpec(symbol="AAPL", instrument_id="US:AAPL", market="US", currency="USD", timezone="America/New_York")
    seen_tick: list[tuple[int, float, float]] = []

    class _TickStrat:
        def on_trade(self, ctx, trade):
            seen_tick.append((
                int(trade.time_ms),
                ctx.fundamentals.get("AAPL", "pe_ttm"),
                ctx.fundamentals.get("US:AAPL", "pe_ttm"),
            ))

    eng = RustClockEngine(
        None,
        _TickStrat(),
        EngineConfig(currency="USD", event_mode="trades", tick_kind="trades"),
        specs=[spec],
        fundamentals=ds,
    )
    try:
        eng.run_tick_parquet([(str(tick_pq), 0)], is_trade=True)
    finally:
        eng.dispose()
    assert len(seen_tick) == 3
    assert math.isnan(seen_tick[0][1]) and math.isnan(seen_tick[0][2])
    assert math.isnan(seen_tick[1][1]) and math.isnan(seen_tick[1][2])
    assert math.isclose(seen_tick[2][1], 20.0, rel_tol=1e-12)
    assert math.isclose(seen_tick[2][2], 20.0, rel_tol=1e-12)


def test_fundamentals_cursor_and_dataset_pickling_roundtrip():
    """FundamentalsDataset and warmed FundamentalsCursor survive pickle roundtrip for multiprocessing sweeps."""
    k1 = _ts(2024, 5, 1)
    p1 = _ts(2024, 3, 31)
    sym = SymbolFundamentals(
        instrument_id="US:MSFT",
        symbol="MSFT",
        trade_currency="USD",
        reporting_currency="USD",
        reporting_cadence="quarterly",
        facts_by_metric={"roe_ttm": ((k1, p1, 0, 0.38),)},
    )
    ds = FundamentalsDataset(by_id={"US:MSFT": sym}, aliases={"MSFT": "US:MSFT"}, fx_usd_per_ccy={})
    cur = FundamentalsCursor(ds)
    assert math.isclose(cur.get("MSFT", "roe_ttm", _ts(2024, 6, 1), 400.0), 0.38, rel_tol=1e-12)

    ds2 = pickle.loads(pickle.dumps(ds, protocol=pickle.HIGHEST_PROTOCOL))
    cur2 = pickle.loads(pickle.dumps(cur, protocol=pickle.HIGHEST_PROTOCOL))
    assert math.isclose(FundamentalsCursor(ds2).get("MSFT", "roe_ttm", _ts(2024, 6, 1), 400.0), 0.38, rel_tol=1e-12)
    assert math.isclose(cur2.get("MSFT", "roe_ttm", _ts(2024, 6, 1), 400.0), 0.38, rel_tol=1e-12)


def test_freeze_store_hardlink_oserror_fallback_and_keyhash_mode_separation(tmp_path: Path, monkeypatch):
    """Cross-volume OSError falls back to atomic copy; filingDateMode & rawFinancials change keyHash."""
    store = DataFreezeStore(tmp_path / "qstore")
    src_pq = tmp_path / "fin.parquet"
    pq.write_table(
        pa.table({
            "instrumentId": ["US:AAPL"],
            "sourceId": ["sec"],
            "metric": ["roe_ttm"],
            "periodEnd": [_ts(2024, 3, 31)],
            "periodKind": ["TTM"],
            "value": [0.35],
            "unit": ["ratio"],
            "currency": [None],
            "knownAt": [_ts(2024, 5, 1)],
            "revision": [0],
            "scope": ["standard"],
        }),
        src_pq,
    )
    bars = pd.DataFrame({
        "time": [1717372800000],
        "openAt": [1717372800000],
        "closeAt": [1717394400000],
        "knownAt": [1717394400000],
        "sessionDate": ["2024-06-03"],
        "label": [1717372800000],
        "instrumentId": ["US:AAPL"],
        "column": ["US:AAPL"],
        "open": [200.0],
        "high": [201.0],
        "low": [199.0],
        "close": [200.0],
        "volume": [1000.0],
        "mp": [1.0],
        "mv": [1.0],
        "isMember": [True],
    })
    info = {"timeframe": "1d", "instruments": [{"instrumentId": "US:AAPL", "column": "US:AAPL"}], "revisions": {}}

    def _fail_link(_src, _dst):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(os, "link", _fail_link)
    c_strict = store.write_freeze(
        fingerprint_payload={"symbols": ["US:AAPL"], "filingDateMode": "strict", "rawFinancials": []},
        timeframe="1d", start_date="2024-06-03", end_date="2024-06-03",
        bars=bars, info=info,
        extras={"financials": {"__parquet_extra__": True, "srcPath": str(src_pq), "meta": {"filingDateMode": "strict"}}},
        export=False,
    )
    c_stat = store.write_freeze(
        fingerprint_payload={"symbols": ["US:AAPL"], "filingDateMode": "statutory_lag", "rawFinancials": []},
        timeframe="1d", start_date="2024-06-03", end_date="2024-06-03",
        bars=bars, info=info,
        extras={"financials": {"__parquet_extra__": True, "srcPath": str(src_pq), "meta": {"filingDateMode": "statutory_lag"}}},
        export=False,
    )
    c_raw = store.write_freeze(
        fingerprint_payload={
            "symbols": ["US:AAPL"],
            "filingDateMode": "strict",
            "rawFinancials": [{"alias": "def_rev", "metric": "raw:sec:us-gaap:DeferredRevenue"}],
        },
        timeframe="1d", start_date="2024-06-03", end_date="2024-06-03",
        bars=bars, info=info,
        extras={"financials": {"__parquet_extra__": True, "srcPath": str(src_pq), "meta": {"filingDateMode": "strict"}}},
        export=False,
    )
    assert len({c_strict["freezeId"], c_stat["freezeId"], c_raw["freezeId"]}) == 3
    loaded = store.read_extra_table(c_strict["freezeId"], "financials")
    assert loaded is not None and loaded.num_rows == 1


def test_precheck_overrides_and_non_equity_signal_filtering():
    """Run overrides propagate filingDateMode/rawFinancials; non-equity Signal universes never precheck financials."""
    merged = _apply_run_data_overrides(
        {"symbols": ["CN:600519.SH"], "timeframe": "1d", "start": "2024-01-01"},
        {"filingDateMode": "statutory_lag", "rawFinancials": [{"alias": "def_rev", "metric": "raw:sec:x"}]},
    )
    assert merged["filingDateMode"] == "statutory_lag"
    assert merged["rawFinancials"] == [{"alias": "def_rev", "metric": "raw:sec:x"}]

    # Non-equity symbol strings & resolved instruments are excluded from equity_symbols
    plan_str = build_run_data_plan(
        data_cfg={"symbols": ["BINANCE:BTC/USDT", "FX:EURUSD", "MT5:XAUUSD", "CL=F", "^GSPC", "US:AAPL"], "extras": ["financials"]},
        run_cfg={},
        object_kind="signal",
    )
    assert plan_str.equity_symbols == ("US:AAPL",)
    plan_inst = build_run_data_plan(
        data_cfg={"symbols": ["FX:EURUSD", "US:AAPL"], "extras": ["financials"]},
        run_cfg={},
        object_kind="signal",
        instruments=[
            {"instrumentId": "FX:EURUSD", "symbol": "EURUSD", "assetClass": "fx", "venueId": "FX", "adjustmentEligible": False},
            {"instrumentId": "US:AAPL", "symbol": "AAPL", "assetClass": "equity", "venueId": "US", "adjustmentEligible": True},
        ],
    )
    assert plan_inst.equity_symbols == ("US:AAPL",)

    # End-to-end precheck_object_run: crypto Signal mentioning $pe_ttm must NOT send financials estimate
    estimate_calls: list[dict] = []

    class _MockCtx:
        actions = {"market.estimate_fetch": True}

        async def call(self, action: str, payload: dict):
            if action == "market.estimate_fetch":
                estimate_calls.append(payload)
                return {"estimatedBytes": 0, "estimatedSeconds": 0.0, "paidRequired": False, "conflicts": []}
            return {}

    class _Services:
        ctx = _MockCtx()
        freeze = None
        lists = None

    crypto_signal = {
        "id": "sig_crypto",
        "kind": "signal",
        "settings": {
            "mode": "formula",
            "formula": "CSRank(-$pe_ttm)",
            "data": {"symbols": ["BINANCE:BTC/USDT", "FX:EURUSD"], "timeframe": "1d", "start": "2024-01-01"},
            "run": {},
        },
    }
    asyncio.run(precheck_object_run(crypto_signal, {}, _Services(), None))
    assert estimate_calls
    for req in estimate_calls:
        kinds = [d.get("kind") for d in req.get("data") or ()]
        assert "financials" not in kinds
        assert "shares" not in kinds

    # Stock Signal with start_run override filingDateMode="statutory_lag" sends pitMode="statutory_lag"
    estimate_calls.clear()
    cn_signal = {
        "id": "sig_cn",
        "kind": "signal",
        "settings": {
            "mode": "formula",
            "formula": "CSRank($roe_ttm)",
            "data": {"symbols": ["CN:600519.SH"], "timeframe": "1d", "start": "2024-01-01"},
            "run": {},
        },
    }
    asyncio.run(precheck_object_run(cn_signal, {"filingDateMode": "statutory_lag"}, _Services(), None))
    fin_reqs = [r for r in estimate_calls if any(d.get("kind") == "financials" for d in r.get("data") or ())]
    assert fin_reqs and fin_reqs[0].get("pitMode") == "statutory_lag"


def test_freeze_shares_rejects_non_pit_in_strict_mode_and_raw_filter_guards(tmp_path: Path):
    """Defense-in-depth rejects non-PIT shares in strict mode; raw filter rejects blank source/periodKind; functionalCurrency wins."""
    sh_pq = tmp_path / "nonpit_shares.parquet"
    meta_bytes = json.dumps({
        "coverage": [{
            "instrumentId": "CN:600519.SH",
            "sourceId": "eastmoney",
            "pointInTime": False,
            "filingDateMode": "statutory_lag",
        }]
    }).encode("utf-8")
    sh_tbl = pa.table({
        "instrumentId": pa.array([], type=pa.string()),
        "sourceId": pa.array([], type=pa.string()),
        "date": pa.array([], type=pa.int64()),
        "shares": pa.array([], type=pa.float64()),
        "kind": pa.array([], type=pa.string()),
        "knownAt": pa.array([], type=pa.int64()),
    }).replace_schema_metadata({b"talyx.research.meta": meta_bytes})
    pq.write_table(sh_tbl, sh_pq)

    fin_pq = tmp_path / "pit_fin.parquet"
    fin_tbl = pa.table({"instrumentId": pa.array([], type=pa.string())}).replace_schema_metadata({
        b"talyx.research.meta": json.dumps({"coverage": []}).encode("utf-8")
    })
    pq.write_table(fin_tbl, fin_pq)

    class _FakeCtx:
        async def call(self, action: str, payload: dict):
            assert action == "market.read_research"
            if payload.get("data") == "financials":
                return {"file": {"path": str(fin_pq), "sha256": "aaa"}}
            if payload.get("data") == "shares":
                return {"file": {"path": str(sh_pq), "sha256": "bbb"}}
            return {"columns": [], "rows": [], "coverage": [], "nextCursor": None}

    info = {"instruments": [{"instrumentId": "CN:600519.SH", "currency": "CNY"}], "revisions": {"CN:600519.SH": {}}, "factors": {}}
    with pytest.raises(ContractError) as exc:
        asyncio.run(
            _freeze_stock_research_extras(
                _FakeCtx(),
                {"financials": {}, "shares": {}},
                ["CN:600519.SH"],
                info,
                {"asOf": "2024-06-14T23:59:59Z", "end": "2024-06-14"},
                filing_date_mode="strict",
            )
        )
    assert exc.value.code == "unsupported"

    # build_fundamentals_dataset: empty sourceId/periodKind must NOT bypass explicit filter; functionalCurrency takes precedence
    raw_tbl = pa.table({
        "instrumentId": ["US:BABA", "US:BABA", "US:BABA"],
        "sourceId": ["", "sec", "sec"],
        "metric": ["raw:sec:CustomMetric", "raw:sec:CustomMetric", "revenue_ttm"],
        "periodEnd": [_ts(2024, 3, 31), _ts(2024, 3, 31), _ts(2024, 3, 31)],
        "periodKind": ["", "FQ", "TTM"],
        "value": [999.0, 42.0, 100e9],
        "unit": ["USD", "USD", "EUR"],
        "currency": ["USD", "USD", "EUR"],
        "knownAt": [_ts(2024, 5, 1), _ts(2024, 5, 1), _ts(2024, 5, 1)],
        "revision": [0, 0, 0],
        "scope": ["raw", "raw", "standard"],
    })
    ds_info = {
        "instruments": [{"instrumentId": "US:BABA", "column": "BABA", "symbol": "BABA", "currency": "USD"}],
        "extras": {
            "financials": {
                "format": "parquet",
                "filingDateMode": "strict",
                "rawSpecs": [{"alias": "custom_q", "metric": "raw:sec:CustomMetric", "source": "sec", "periodKind": "FQ"}],
            }
        },
        "revisions": {
            "US:BABA": {
                "financials": {"sourceId": "sec", "pointInTime": True, "functionalCurrency": "CNY"}
            }
        },
    }
    ds = build_fundamentals_dataset(financials_table=raw_tbl, info=ds_info)
    assert ds.by_id["US:BABA"].reporting_currency == "CNY"
    cur = FundamentalsCursor(ds)
    assert math.isclose(cur.raw("BABA", "custom_q", _ts(2024, 5, 10)), 42.0, rel_tol=1e-12)
