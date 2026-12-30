"""Wave 2C real integration & regression tests for Quant M4A liquidations cleanup.

Covers:
1. Real Rust ClockEngine + StrategyContext backtests (single-calendar AND multi-calendar BTC + US:SPY).
2. SignalPanel.truncate(cut_len) per-symbol clipping preventing cross-market leakage.
3. Bar `source` override NOT forwarded into `_freeze_liquidations_extra`.
4. End-to-end `liquidations_partial_coverage` warning propagation into Signal & Strategy run results.
5. `verify_on_ticks` precheck + `_replay_bar_strategy_on_ticks` guard + `evaluate_formulas` precheck +
   `_precheck_liquidations_coverage` fixes (unresolved non-perp, `"latest"` boundary alignment, partial local -> probe).
6. Non-uniform calendar bars (`1mo` February leap/non-leap, 23h DST `1d`) & empty-string guard & hot-path no-lookup.
7. Market Pydantic contract validation (`SeriesPage`, `CoverageItem`, `CoverageResult`).
"""
from __future__ import annotations

import asyncio
import json
import math
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from talyx_sdk import ContractError

from modules.market.backend.models.core import CoverageItem, SeriesPage
from modules.market.backend.public_results import CoverageResult
from modules.quant.backend import execution, formula_screen, market_inputs, strategy_compute
from modules.quant.backend.data_freeze import FreezeService
from modules.quant.backend.freeze_extras import _infer_liq_close_ms, _parse_nonneg_float
from modules.quant.backend.freeze_store import DataFreezeStore
from modules.quant.backend.market_precheck import (
    _precheck_liquidations_coverage,
    precheck_object_run,
    precheck_verify_on_ticks,
)
from modules.quant.backend.signal_runs import _persist_signal_artifacts, compute_signal
from modules.quant.backend.strategy_inputs import load_market_data_from_freeze
from modules.quant.native.signal_engine.liquidations import (
    align_causal_flow_matrix,
    calendar_bar_close_ms,
)
from modules.quant.native.signal_engine.panel import SignalPanel, attach_panel_extras
from modules.quant.native.strategy_engine.clock import ClockEngine
from modules.quant.quant_api import notebook as q_notebook
from modules.quant.quant_api.research import ResearchData
from vocabulary.instruments import MarketInstrument, market_data_series

HOUR_MS = 3_600_000
DAY_MS = 86_400_000
BASE_MS = 1_704_153_600_000  # 2024-01-02T00:00:00Z (Tuesday, US market open)


def _ns(ms_val: int) -> str:
    return str(int(ms_val) * 1_000_000)


def _time_range_ns(start_ms: int, end_ms: int) -> dict[str, str]:
    return {"start": _ns(start_ms), "end": _ns(end_ms), "unit": "ns", "bounds": "[)"}


def _perp_inst(symbol: str = "BTC/USDT:USDT", venue: str = "binance") -> dict[str, Any]:
    inst = MarketInstrument(
        venueId=venue,
        symbol=symbol,
        displaySymbol=symbol,
        marketType="swap",
        assetClass="crypto",
        base=symbol.split("/")[0],
        quote="USDT",
        settle="USDT",
        contractOrientation="linear",
        contractSize="1",
        calendarId="24_7",
        currency="USDT",
    ).wire_dict()
    inst["column"] = f"{venue}:{symbol}"
    inst["timezone"] = "UTC"
    inst["dayStart"] = "00:00"
    return inst


def _us_equity_inst(symbol: str = "SPY", venue: str = "US") -> dict[str, Any]:
    inst = MarketInstrument(
        venueId=venue,
        symbol=symbol,
        displaySymbol=symbol,
        marketType="spot",
        assetClass="fund",
        calendarId="XNYS",
        currency="USD",
    ).wire_dict()
    inst["column"] = f"{venue}:{symbol}"
    inst["timezone"] = "America/New_York"
    inst["dayStart"] = "00:00"
    return inst


def _liq_parquet_bytes(
    *,
    timeframe: str,
    by_inst_meta: dict[str, dict[str, Any]],
    rows: list[tuple[str, int, int, float, float, float]],
) -> bytes:
    schema = pa.schema(
        [
            pa.field("instrumentId", pa.string()),
            pa.field("openMs", pa.int64()),
            pa.field("closeMs", pa.int64()),
            pa.field("longUsd", pa.float64()),
            pa.field("shortUsd", pa.float64()),
            pa.field("count", pa.float64()),
        ],
        metadata={
            b"talyx.liquidations.meta": json.dumps(
                {"timeframe": timeframe, "byInstrument": by_inst_meta},
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8"),
        },
    )
    table = pa.table(
        {
            "instrumentId": pa.array([r[0] for r in rows], type=pa.string()),
            "openMs": pa.array([r[1] for r in rows], type=pa.int64()),
            "closeMs": pa.array([r[2] for r in rows], type=pa.int64()),
            "longUsd": pa.array([r[3] for r in rows], type=pa.float64()),
            "shortUsd": pa.array([r[4] for r in rows], type=pa.float64()),
            "count": pa.array([r[5] for r in rows], type=pa.float64()),
        },
        schema=schema,
    )
    sink = pa.BufferOutputStream()
    pq.write_table(table, sink)
    return sink.getvalue().to_pybytes()


def _make_validated_series_page(
    *,
    instrument_id: str,
    series_id: str,
    columns: dict[str, list[Any]],
    range_bounds: tuple[int, int] | None,
    source_id: str | None = "coinalyze",
    covered_spans: list[dict[str, str]] | None = None,
    tick_covered_spans: list[dict[str, str]] | None = None,
    mixed_sources: bool | None = None,
    source_segments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a mock `market.read_series` payload and strictly validate it with Market's real `SeriesPage` Pydantic model."""
    times = columns.get("time") or []
    eff_range = (
        {"start": str(times[0]), "end": str(int(times[-1]) + 1), "unit": "ns", "bounds": "[)"}
        if times
        else (_time_range_ns(*range_bounds) if range_bounds is not None else None)
    )
    payload: dict[str, Any] = {
        "instrumentId": instrument_id,
        "seriesId": series_id,
        "columns": columns,
        "forming": None,
        "range": eff_range,
        "gaps": [],
        "hasMoreBefore": False,
        "nextBefore": None,
        "source": {"sourceId": source_id, "name": source_id.title()} if source_id else None,
        "fill": {"state": "done", "problem": None},
        "revision": 1,
        "coveredSpans": covered_spans,
        "tickCoveredSpans": tick_covered_spans,
        "mixedSources": mixed_sources,
        "sourceSegments": source_segments,
    }
    SeriesPage.model_validate(payload)
    return payload


def _make_validated_coverage_page(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Validate each coverage item against Market's real `CoverageItem` & `CoverageResult` Pydantic models."""
    for row in rows:
        item_fields = {
            k: v
            for k, v in row.items()
            if k in CoverageItem.model_fields
        }
        CoverageItem.model_validate(item_fields)
    cols = list(rows[0].keys()) if rows else [
        "symbol", "instrumentId", "data", "capability", "timeframe", "source",
        "local", "available", "status", "problem", "revision", "publishDelay", "publishedThrough",
    ]
    result_payload = {
        "columns": [{"name": k, "unit": None} for k in cols],
        "rows": [[r.get(k) for k in cols] for r in rows],
        "total": len(rows),
        "meta": [],
        "nextCursor": None,
        "capabilities": None,
    }
    CoverageResult.model_validate(result_payload)
    return result_payload


def _coverage_row_wire(
    inst: dict[str, Any],
    *,
    timeframe: str | None = None,
    source_id: str | None = None,
    local_start_ms: int | None = None,
    local_end_ms: int | None = None,
    available_periods: list[str] | None = None,
    available_earliest_ms: int | None = None,
    published_through_ms: int = BASE_MS + 24 * HOUR_MS,
) -> dict[str, Any]:
    local = None
    if local_start_ms is not None and local_end_ms is not None:
        local = {
            "range": _time_range_ns(local_start_ms, local_end_ms),
            "rows": 12,
            "bytes": 1024,
            "gaps": [],
            "repaired": [],
        }
    return {
        "symbol": inst["displaySymbol"],
        "instrumentId": inst["instrumentId"],
        "data": "liquidations",
        "capability": "liquidations",
        "timeframe": timeframe,
        "source": {"sourceId": source_id, "name": source_id.title()} if source_id else None,
        "local": local,
        "available": {
            "periods": list(available_periods or ()),
            "earliest": _ns(available_earliest_ms) if available_earliest_ms is not None else None,
            "live": "none",
        },
        "status": "current" if local else "not_stored",
        "problem": None,
        "revision": 1,
        "publishDelay": None,
        "publishedThrough": _ns(published_through_ms),
    }


def _make_24_7_calendar(start_ms: int, n_days: int = 3) -> dict[str, Any]:
    sessions: dict[str, list[int]] = {}
    for d in range(n_days):
        o = start_ms + d * DAY_MS
        sessions[pd.Timestamp(o, unit="ms", tz="UTC").strftime("%Y-%m-%d")] = [o, o + DAY_MS]
    return {"timezone": "UTC", "dayStart": "00:00", "sessions": sessions, "breaks": {}}


def _make_xnys_calendar(start_ms: int, n_days: int = 3) -> dict[str, Any]:
    # US regular session: 14:30 UTC - 21:00 UTC in January (EST = UTC-5)
    sessions: dict[str, list[int]] = {}
    for d in range(n_days):
        day_0 = start_ms + d * DAY_MS
        day_s = pd.Timestamp(day_0, unit="ms", tz="UTC").strftime("%Y-%m-%d")
        sessions[day_s] = [day_0 + 14 * HOUR_MS + 1_800_000, day_0 + 21 * HOUR_MS]
    return {"timezone": "America/New_York", "dayStart": "00:00", "sessions": sessions, "breaks": {}}


def test_real_rust_clock_engine_single_and_multicalendar_no_liquidation_stealing(tmp_path: Path) -> None:
    """QT-C1 + QT-L12: Real Rust ClockEngine backtest on single-calendar AND multi-calendar (BTC + US:SPY)."""
    btc = _perp_inst("BTC/USDT:USDT", "binance")
    spy = _us_equity_inst("SPY", "US")
    btc_col = btc["column"]
    spy_col = spy["column"]

    # Build 6 hourly BTC bars starting 18:00 UTC on 2024-01-02 (18-19, 19-20, 20-21, 21-22, 22-23, 23-24)
    # Plus 2 US:SPY bars closing at 19:30 UTC and 20:30 UTC (strictly BETWEEN BTC bar closes so
    # multi-calendar forward-filled bar_open_2d would form [18:00, 19:30) and [19:00, 20:30) that
    # previously stole BTC's [18:00, 19:00) and [19:00, 20:00) liquidations!).
    t0 = BASE_MS + 18 * HOUR_MS
    bar_rows: list[dict[str, Any]] = []
    for i in range(6):
        o = t0 + i * HOUR_MS
        c = o + HOUR_MS
        px = 42_000.0 + i * 50.0
        bar_rows.append({
            "time": o, "openAt": o, "closeAt": c, "knownAt": c,
            "sessionDate": "2024-01-02", "label": o,
            "instrumentId": btc["instrumentId"], "column": btc_col,
            "open": px, "high": px + 20.0, "low": px - 20.0, "close": px + 5.0,
            "volume": 100.0, "turnover": px * 100.0, "mp": 1.0, "mv": 1.0,
        })
    for o_spy, c_spy, px_spy in (
        (t0 + 1_800_000, t0 + 1 * HOUR_MS + 1_800_000, 470.0),  # 18:30 -> 19:30 UTC (between BTC bar 0 & 1!)
        (t0 + 1 * HOUR_MS + 1_800_000, t0 + 2 * HOUR_MS + 1_800_000, 471.0),  # 19:30 -> 20:30 UTC (between BTC bar 1 & 2!)
    ):
        bar_rows.append({
            "time": o_spy, "openAt": o_spy, "closeAt": c_spy, "knownAt": c_spy,
            "sessionDate": "2024-01-02", "label": o_spy,
            "instrumentId": spy["instrumentId"], "column": spy_col,
            "open": px_spy, "high": px_spy + 1.0, "low": px_spy - 1.0, "close": px_spy + 0.5,
            "volume": 1000.0, "turnover": px_spy * 1000.0, "mp": 1.0, "mv": 1.0,
        })
    bars_df = pd.DataFrame(bar_rows)

    # BTC liquidations:
    # Bar 0 [18:00, 19:00): long=100k, short=25k, count=4
    # Bar 1 [19:00, 20:00): quiet covered -> 0.0
    # Bar 2 [20:00, 21:00): long=50k, short=150k, count=7
    # Bar 3..5: uncovered -> NaN
    liq_bytes = _liq_parquet_bytes(
        timeframe="1h",
        by_inst_meta={
            btc["instrumentId"]: {
                "timeframe": "1h",
                "coveredSpans": [[t0, t0 + 3 * HOUR_MS]],
                "tickCoveredSpans": [[t0, t0 + 3 * HOUR_MS]],
            },
        },
        rows=[
            (btc["instrumentId"], t0, t0 + HOUR_MS, 100_000.0, 25_000.0, 4.0),
            (btc["instrumentId"], t0 + 2 * HOUR_MS, t0 + 3 * HOUR_MS, 50_000.0, 150_000.0, 7.0),
        ],
    )

    store = DataFreezeStore(tmp_path / "freezes")
    info = {
        "timeframe": "1h",
        "start": "2024-01-02",
        "end": "2024-01-02",
        "annualization": 365,
        "dailyAnnualization": 365,
        "instruments": [btc, spy],
        "calendars": {
            "24_7": _make_24_7_calendar(BASE_MS, n_days=2),
            "XNYS": _make_xnys_calendar(BASE_MS, n_days=2),
        },
        "extras": {"liquidations": {"format": "parquet", "timeframe": "1h"}},
        "revisions": {},
    }
    # Commit multi-calendar freeze with mark + liquidations (mark required when perp liquidation enabled or disable it)
    fid_multi = store.write_freeze(
        fingerprint_payload={"symbols": [btc_col, spy_col], "timeframe": "1h", "start": "2024-01-02", "end": "2024-01-02"},
        timeframe="1h",
        start_date="2024-01-02",
        end_date="2024-01-02",
        bars=bars_df,
        info=info,
        extras={"liquidations": {"__parquet_extra__": True, "bytes": liq_bytes}},
    )["freezeId"]

    md_multi, cfg_multi, _ = load_market_data_from_freeze(
        store,
        fid_multi,
        {"capital": 100_000.0, "currency": "USD", "exchange": {"liquidation": False, "stopTrigger": "last"}},
        data_extras=["liquidations"],
    )

    # Verify raw aligned MarketData arrays BEFORE running Rust engine:
    # SPY-only rows (valid_ohlc[:, 0] == False) MUST stay NaN for BTC and NEVER steal BTC's buckets!
    btc_valid = np.isfinite(md_multi.raw_close[:, 0])
    spy_only_rows = np.flatnonzero(~btc_valid)
    btc_real_rows = np.flatnonzero(btc_valid)
    assert len(spy_only_rows) == 2
    assert len(btc_real_rows) == 6
    assert np.all(np.isnan(md_multi.liq_long[spy_only_rows, 0]))
    assert np.all(np.isnan(md_multi.liq_short[spy_only_rows, 0]))
    assert np.all(np.isnan(md_multi.liq_total[spy_only_rows, 0]))
    assert np.all(np.isnan(md_multi.liq_count[spy_only_rows, 0]))
    assert md_multi.liq_long[btc_real_rows[0], 0] == pytest.approx(100_000.0)
    assert md_multi.liq_short[btc_real_rows[0], 0] == pytest.approx(25_000.0)
    assert md_multi.liq_long[btc_real_rows[1], 0] == pytest.approx(0.0)
    assert md_multi.liq_long[btc_real_rows[2], 0] == pytest.approx(50_000.0)
    assert md_multi.liq_short[btc_real_rows[2], 0] == pytest.approx(150_000.0)
    assert math.isnan(md_multi.liq_long[btc_real_rows[3], 0])

    # Run REAL Rust ClockEngine on multi-calendar universe!
    observed: list[tuple[int, bool, float, float, float, float]] = []

    class MultiCalLiqStrategy:
        def on_bars(self, ctx, bars):
            has_btc = btc_col in bars
            observed.append((
                ctx.bar_index,
                has_btc,
                ctx.liq_long(btc_col),
                ctx.liq_short(btc_col),
                ctx.liquidations(btc_col),
                ctx.liquidations(spy_col),
            ))

    eng = ClockEngine(md_multi, MultiCalLiqStrategy(), cfg_multi)
    try:
        res = eng.run()
    finally:
        eng.dispose()

    assert len(res.equity_curve) == md_multi.n_bars
    assert len(observed) == 8
    btc_obs = [row for row in observed if row[1]]
    spy_only_obs = [row for row in observed if not row[1]]
    assert len(btc_obs) == 6
    assert len(spy_only_obs) == 2
    # On BTC bar 0: exact 100k / 25k / 125k (NOT stolen!)
    assert btc_obs[0][2] == pytest.approx(100_000.0)
    assert btc_obs[0][3] == pytest.approx(25_000.0)
    assert btc_obs[0][4]["total_usd"] == pytest.approx(125_000.0)
    assert btc_obs[0][4]["net_usd"] == pytest.approx(-75_000.0)
    assert btc_obs[0][4]["covered_bars"] == 1
    # On BTC bar 1: quiet covered 0.0
    assert btc_obs[1][2] == pytest.approx(0.0)
    assert btc_obs[1][4]["total_usd"] == pytest.approx(0.0)
    assert btc_obs[1][4]["covered_bars"] == 1
    # On BTC bar 2: exact 50k / 150k / 200k
    assert btc_obs[2][2] == pytest.approx(50_000.0)
    assert btc_obs[2][3] == pytest.approx(150_000.0)
    assert btc_obs[2][4]["total_usd"] == pytest.approx(200_000.0)
    assert btc_obs[2][4]["covered_bars"] == 1
    # On BTC bar 3+: uncovered NaN
    assert math.isnan(btc_obs[3][4]["total_usd"])
    assert btc_obs[3][4]["covered_bars"] == 0
    # On SPY-only rows: BTC liquidation is NaN & covered_bars == 0 (never stolen!), SPY is always NaN
    for _, _, bl, bs, bt, st in spy_only_obs:
        assert math.isnan(bl) and math.isnan(bs)
        assert math.isnan(bt["total_usd"]) and bt["covered_bars"] == 0
        assert math.isnan(st["total_usd"]) and st["covered_bars"] == 0

    # Also test REAL Rust ClockEngine on single-calendar BTC perpetual with window=2 & count!
    btc_only_df = bars_df[bars_df["column"] == btc_col].reset_index(drop=True)
    info_single = {
        **info,
        "instruments": [btc],
        "calendars": {"24_7": _make_24_7_calendar(BASE_MS, n_days=2)},
    }
    fid_single = store.write_freeze(
        fingerprint_payload={"symbols": [btc_col], "timeframe": "1h", "start": "2024-01-02", "end": "2024-01-02"},
        timeframe="1h",
        start_date="2024-01-02",
        end_date="2024-01-02",
        bars=btc_only_df,
        info=info_single,
        extras={"liquidations": {"__parquet_extra__": True, "bytes": liq_bytes}},
    )["freezeId"]
    md_single, cfg_single, _ = load_market_data_from_freeze(
        store,
        fid_single,
        {"capital": 100_000.0, "currency": "USDT", "exchange": {"liquidation": False, "stopTrigger": "last"}},
        data_extras=["liquidations"],
    )
    single_obs: list[tuple[float, float, float, float]] = []

    class SingleCalLiqStrategy:
        def on_bars(self, ctx, bars):
            liq_w1 = ctx.liquidations(btc_col)
            liq_w2 = ctx.liquidations(btc_col, window=2)
            single_obs.append((
                ctx.liq_long(btc_col),
                ctx.liq_short(btc_col),
                liq_w2["total_usd"],
                liq_w1["count"],
            ))

    eng_s = ClockEngine(md_single, SingleCalLiqStrategy(), cfg_single)
    try:
        eng_s.run()
    finally:
        eng_s.dispose()

    assert len(single_obs) == 6
    assert single_obs[0][0] == pytest.approx(100_000.0)
    assert single_obs[0][1] == pytest.approx(25_000.0)
    assert math.isnan(single_obs[0][2])  # window=2 needs 2 bars
    assert single_obs[0][3] == pytest.approx(4.0)
    assert single_obs[1] == (pytest.approx(0.0), pytest.approx(0.0), pytest.approx(125_000.0), pytest.approx(0.0))
    assert single_obs[2] == (pytest.approx(50_000.0), pytest.approx(150_000.0), pytest.approx(200_000.0), pytest.approx(7.0))
    assert math.isnan(single_obs[3][0]) and math.isnan(single_obs[3][3])

    # QT-L12: non-liquidation run MUST NOT touch freeze_store.read_liquidations_extra!
    info_noliq = {**info_single, "extras": {}}
    fid_noliq = store.write_freeze(
        fingerprint_payload={"symbols": [btc_col], "timeframe": "1h", "start": "2024-01-02", "end": "2024-01-02", "tag": "noliq"},
        timeframe="1h",
        start_date="2024-01-02",
        end_date="2024-01-02",
        bars=btc_only_df,
        info=info_noliq,
        extras={},
    )["freezeId"]

    class _SpyStore:
        def __init__(self, inner: DataFreezeStore) -> None:
            self._inner = inner
            self.liq_reads = 0

        def read_liquidations_extra(self, fid: str):
            self.liq_reads += 1
            return self._inner.read_liquidations_extra(fid)

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    spy_store = _SpyStore(store)
    md_noliq, _, _ = load_market_data_from_freeze(
        spy_store,
        fid_noliq,
        {"capital": 100_000.0, "currency": "USDT", "exchange": {"liquidation": False, "stopTrigger": "last"}},
    )
    assert spy_store.liq_reads == 0
    assert md_noliq.liq_long is None


def test_signal_panel_truncate_clips_liquidations_per_symbol_bar_close() -> None:
    """QT-M8: SignalPanel.truncate(cut) MUST clip raw_extras['liquidations'] by symbol's own bar_closes, not max close_times."""
    btc = _perp_inst("BTC/USDT:USDT", "binance")
    spy = _us_equity_inst("SPY", "US")
    day0 = BASE_MS  # 2024-01-02T00:00:00Z
    day1 = BASE_MS + DAY_MS  # 2024-01-03T00:00:00Z

    # On row 0 (2024-01-02): BTC daily bar closes at 2024-01-02T00:00:00Z (e.g. previous day's close),
    # while US:SPY closes at 2024-01-02T21:00:00Z -> panel.close_times[0] = 2024-01-02T21:00:00Z!
    bars = pd.DataFrame([
        {
            "label": day0, "openAt": day0 - DAY_MS, "closeAt": day0, "knownAt": day0,
            "sessionDate": "2024-01-02", "column": btc["column"],
            "open": 40_000.0, "high": 40_500.0, "low": 39_500.0, "close": 40_100.0, "volume": 100.0, "mp": 1.0, "mv": 1.0,
        },
        {
            "label": day0, "openAt": day0 + 14 * HOUR_MS, "closeAt": day0 + 21 * HOUR_MS, "knownAt": day0 + 21 * HOUR_MS,
            "sessionDate": "2024-01-02", "column": spy["column"],
            "open": 470.0, "high": 472.0, "low": 469.0, "close": 471.0, "volume": 1000.0, "mp": 1.0, "mv": 1.0,
        },
        {
            "label": day1, "openAt": day0, "closeAt": day1, "knownAt": day1,
            "sessionDate": "2024-01-03", "column": btc["column"],
            "open": 40_100.0, "high": 40_600.0, "low": 39_800.0, "close": 40_400.0, "volume": 100.0, "mp": 1.0, "mv": 1.0,
        },
        {
            "label": day1, "openAt": day1 + 14 * HOUR_MS, "closeAt": day1 + 21 * HOUR_MS, "knownAt": day1 + 21 * HOUR_MS,
            "sessionDate": "2024-01-03", "column": spy["column"],
            "open": 471.0, "high": 473.0, "low": 470.0, "close": 472.0, "volume": 1000.0, "mp": 1.0, "mv": 1.0,
        },
    ])
    info = {
        "timeframe": "1d",
        "instruments": [btc, spy],
        "calendars": {
            "24_7": _make_24_7_calendar(day0 - DAY_MS, n_days=4),
            "XNYS": _make_xnys_calendar(day0, n_days=3),
        },
    }
    panel = SignalPanel.from_bars(bars, info)
    liq_extra = {
        "kind": "liquidations",
        "timeframe": "1h",
        "byInstrument": {
            btc["instrumentId"]: {
                "timeframe": "1h",
                "coveredSpans": [[day0 - DAY_MS, day1]],
                "tickCoveredSpans": [],
                "rows": [
                    # Inside BTC bar 0 [day0 - 24h, day0) -> MUST be kept on truncate(1)
                    {"openMs": day0 - 2 * HOUR_MS, "closeMs": day0 - HOUR_MS, "longUsd": 10_000.0, "shortUsd": 5_000.0},
                    # Inside BTC bar 1 [day0, day1) at day0+12h -> <= SPY's close (day0+21h), MUST be clipped on truncate(1)!
                    {"openMs": day0 + 11 * HOUR_MS, "closeMs": day0 + 12 * HOUR_MS, "longUsd": 999_000.0, "shortUsd": 0.0},
                ],
            },
        },
    }
    attach_panel_extras(panel, {"liquidations": liq_extra})

    trunc = panel.truncate(1)
    btc_trunc = trunc.raw_extras["liquidations"]["byInstrument"][btc["instrumentId"]]
    assert len(btc_trunc["rows"]) == 1
    assert btc_trunc["rows"][0]["longUsd"] == 10_000.0
    assert btc_trunc["coveredSpans"] == [[day0 - DAY_MS, day0]]


def test_freeze_liquidations_does_not_forward_bar_source_override_and_propagates_warnings_end_to_end(
    tmp_path: Path,
) -> None:
    """QT-H1 + QT-H2 + Pydantic validation: bar source='binance' is NOT forwarded to liquidations; partial coverage warnings persist in BOTH Signal and Strategy."""
    btc = _perp_inst("BTC/USDT:USDT", "binance")
    eth = _perp_inst("ETH/USDT:USDT", "binance")
    seen_series: list[dict[str, Any]] = []

    class _ContractValidatedMarketCtx:
        async def call(self, action: str, req: dict[str, Any]) -> dict[str, Any]:
            if action == "market.instruments.get":
                by_id = {x["instrumentId"]: x for x in (btc, eth)}
                by_col = {x["column"]: x for x in (btc, eth)}
                items = []
                for sym in req["symbols"]:
                    inst = by_id.get(sym) or by_col.get(sym)
                    wire = {k: v for k, v in inst.items() if k not in ("column", "timezone", "dayStart")}
                    items.append({"status": "ok", "instrument": wire, "codes": []})
                return {"items": items, "nextCursor": None}
            if action == "market.calendar.sessions":
                from datetime import date, timedelta

                d0 = date.fromisoformat(req["startDate"])
                d1 = date.fromisoformat(req["endDate"])
                days = []
                cur = d0
                while cur <= d1:
                    iso = cur.isoformat()
                    nxt = (cur + timedelta(days=1)).isoformat()
                    days.append({
                        "date": iso,
                        "open": f"{iso}T00:00:00+00:00",
                        "close": f"{nxt}T00:00:00+00:00",
                        "breaks": [],
                    })
                    cur += timedelta(days=1)
                return {
                    "calendarId": "24_7",
                    "timezone": "UTC",
                    "dayStart": "00:00",
                    "evidence": "verified",
                    "sessions": days,
                    "nextCursor": None,
                }
            if action == "market.read_series":
                seen_series.append(dict(req))
                series = req["series"]
                iid = req["instrumentId"]
                cap = series["capability"]
                if cap == "ohlcv":
                    n = 12
                    times = [_ns(BASE_MS + i * HOUR_MS) for i in range(n)]
                    closes = [_ns(BASE_MS + (i + 1) * HOUR_MS) for i in range(n)]
                    base_px = 40_000.0 if iid == btc["instrumentId"] else 2_200.0
                    px = [str(base_px + i * 10.0) for i in range(n)]
                    return _make_validated_series_page(
                        instrument_id=iid,
                        series_id=series["seriesId"],
                        columns={
                            "time": times, "closeTime": closes,
                            "open": px, "high": px, "low": px, "close": px, "volume": ["100"] * n,
                        },
                        range_bounds=(BASE_MS, BASE_MS + n * HOUR_MS),
                        source_id="binance",
                    )
                if cap == "liquidations":
                    # Simulate real Market rule: forwarding source="binance" for periodic liquidations fails!
                    if req.get("source") == "binance":
                        raise ContractError("unsupported", "binance does not provide periodic liquidations")
                    # Partial coverage: BTC covered for first 6 hours only (half of the 12h window), ETH uncovered
                    if iid == btc["instrumentId"]:
                        return _make_validated_series_page(
                            instrument_id=iid,
                            series_id=series["seriesId"],
                            columns={
                                "time": [_ns(BASE_MS + i * HOUR_MS) for i in range(6)],
                                "longUsd": ["10000", "20000", "15000", "5000", "30000", "12000"],
                                "shortUsd": ["5000", "8000", "25000", "1000", "4000", "9000"],
                                "count": [None] * 6,
                            },
                            range_bounds=(BASE_MS, BASE_MS + 6 * HOUR_MS),
                            source_id="coinalyze",
                            covered_spans=[_time_range_ns(BASE_MS, BASE_MS + 6 * HOUR_MS)],
                            tick_covered_spans=[],
                            mixed_sources=False,
                        )
                    return _make_validated_series_page(
                        instrument_id=iid,
                        series_id=series["seriesId"],
                        columns={"time": [], "longUsd": [], "shortUsd": [], "count": []},
                        range_bounds=None,
                        source_id=None,
                        covered_spans=[],
                        tick_covered_spans=[],
                    )
            raise AssertionError(f"Unexpected action: {action}")

    store = DataFreezeStore(tmp_path / "freezes")
    svc = FreezeService(_ContractValidatedMarketCtx(), store, None)
    res = asyncio.run(svc.freeze_bars(
        symbols=[btc["column"], eth["column"]],
        timeframe="1h",
        start="2024-01-02",
        end="2024-01-02",
        extras=["liquidations"],
        source="binance",  # Explicit bar source override!
        export=False,
    ))
    fid = res["freezeId"]

    # Verify bar requests kept source="binance", while liquidations requests omitted source!
    bar_reqs = [r for r in seen_series if r["series"]["capability"] == "ohlcv"]
    liq_reqs = [r for r in seen_series if r["series"]["capability"] == "liquidations"]
    assert bar_reqs and all(r.get("source") == "binance" for r in bar_reqs)
    assert liq_reqs and all(r.get("source") is None for r in liq_reqs)

    # Verify _merge_precheck_args preserves liquidationsWarning
    merged_args = execution._merge_precheck_args(
        {"mode": "single"},
        {"liquidationsWarning": "Partial liquidation coverage"},
    )
    assert merged_args["liquidationsWarning"] == "Partial liquidation coverage"

    # Verify Signal run persists liquidations_partial_coverage in run warnings!
    sig_run_dir = tmp_path / "signal_run"
    sig_services = SimpleNamespace(
        freeze_store=store,
        run_store=SimpleNamespace(run_dir=lambda _rid: sig_run_dir),
        root=tmp_path,
        library=SimpleNamespace(store=None),
    )
    sig_record = {
        "id": "sig_run_1",
        "freezeId": fid,
        "entry": "signal.py",
        "settings": {
            "mode": "formula",
            "formula": "$liq_long",
            "data": {"symbols": [btc["column"], eth["column"]], "timeframe": "1h", "adjustment": "raw", "extras": ["liquidations"]},
            "run": {"holding": 1, "delay": 1, "groups": 2, "includeFunding": False, "filters": {"newListingDays": 0, "illiquidPercentile": 0}},
        },
    }
    sig_out = asyncio.run(compute_signal(sig_record, merged_args, sig_services))
    assert any(
        w.get("code") == "liquidations_partial_coverage" or w.get("kind") == "liquidations_partial_coverage"
        for w in sig_out["warnings"]
    )

    # Verify _persist_signal_artifacts also falls back to precheck_args["liquidationsWarning"] if info has none
    _, precheck_only_warnings = _persist_signal_artifacts(
        tmp_path / "sig_fallback",
        {
            "panel": SignalPanel.from_bars(
                store.read_bars(fid)[0],
                {**store.read_bars(fid)[1], "warnings": []},
            ),
            "generator": {"signal": np.ones((12, 2))},
            "forward": np.zeros((12, 2)),
            "evaluation": {
                "dailyTable": pd.DataFrame({"date": ["2024-01-02"], "ic": [0.1]}),
                "metrics": {},
                "tabs": {"ic": {}, "returns": {}},
            },
        },
        precheck_args={"liquidationsWarning": "Precheck partial warning"},
    )
    assert any(w.get("code") == "liquidations_partial_coverage" for w in precheck_only_warnings)

    # Verify Strategy compute_strategy_run (real Rust ClockEngine!) persists liquidations_partial_coverage in warnings!
    strat_src_dir = tmp_path / "strat_src"
    strat_src_dir.mkdir(parents=True)
    (strat_src_dir / "strategy.py").write_text(
        "class S:\n"
        "    def on_bars(self, ctx, bars):\n"
        "        _ = ctx.liquidations()\n",
        encoding="utf-8",
    )
    strat_run_dir = tmp_path / "strat_run"
    strat_services = SimpleNamespace(
        source=strat_src_dir,
        common=tmp_path,
        root=tmp_path,
        freeze_store=store,
        run_store=SimpleNamespace(run_dir=lambda _rid: strat_run_dir),
        entry=lambda rec: (strat_src_dir / rec["entry"]).read_text(encoding="utf-8"),
        progress=lambda _p: None,
    )
    strat_record = {
        "id": "strat_run_1",
        "number": 1,
        "runKind": "single",
        "entry": "strategy.py",
        "freezeId": fid,
        "bindings": [],
        "untilLatest": False,
        "resolvedUntil": "2024-01-02",
        "settings": {
            "data": {"symbols": [btc["column"], eth["column"]], "timeframe": "1h", "extras": ["liquidations"]},
            "run": {"capital": 100_000.0, "currency": "USDT", "exchange": {"liquidation": False, "stopTrigger": "last"}},
            "params": {},
        },
    }
    strat_out = asyncio.run(
        strategy_compute.compute_strategy_run(strat_record, merged_args, strat_services)
    )
    assert any(
        isinstance(w, dict) and w.get("code") == "liquidations_partial_coverage"
        for w in strat_out["warnings"]
    )


def test_verify_on_ticks_and_evaluate_formulas_prechecks_and_coverage_edge_cases(tmp_path: Path) -> None:
    """QT-H3 + QT-M2: verify_on_ticks block (precheck + replay guard), evaluate_formulas precheck, and _precheck_liquidations_coverage fixes."""
    btc = _perp_inst("BTC/USDT:USDT", "binance")
    spy = _us_equity_inst("SPY", "US")
    store = DataFreezeStore(tmp_path / "freezes")
    bars_df = pd.DataFrame([
        {
            "time": BASE_MS, "openAt": BASE_MS, "closeAt": BASE_MS + HOUR_MS, "knownAt": BASE_MS + HOUR_MS,
            "sessionDate": "2024-01-02", "label": BASE_MS,
            "instrumentId": btc["instrumentId"], "column": btc["column"],
            "open": 40_000.0, "high": 40_100.0, "low": 39_900.0, "close": 40_050.0, "volume": 10.0, "mp": 1.0, "mv": 1.0,
        },
    ])
    fid = store.write_freeze(
        fingerprint_payload={"symbols": [btc["column"]], "timeframe": "1h", "start": "2024-01-02", "end": "2024-01-02"},
        timeframe="1h",
        start_date="2024-01-02",
        end_date="2024-01-02",
        bars=bars_df,
        info={
            "timeframe": "1h", "start": "2024-01-02", "end": "2024-01-02",
            "instruments": [btc], "calendars": {"24_7": _make_24_7_calendar(BASE_MS, n_days=2)},
        },
        extras={
            "liquidations": {
                "__parquet_extra__": True,
                "bytes": _liq_parquet_bytes(
                    timeframe="1h",
                    by_inst_meta={btc["instrumentId"]: {"timeframe": "1h", "coveredSpans": [[BASE_MS, BASE_MS + HOUR_MS]], "tickCoveredSpans": []}},
                    rows=[],
                ),
            },
        },
    )["freezeId"]

    # 1. precheck_verify_on_ticks rejects cleanly even if only freeze meta["extras"] records liquidations
    run_rec = {
        "id": "r1",
        "freezeId": fid,
        "resolvedUntil": "2024-01-02",
        "settings": {"data": {"symbols": [btc["column"]], "timeframe": "1h"}, "run": {"eventMode": "bars"}},
    }
    with pytest.raises(ContractError) as exc_verify:
        asyncio.run(precheck_verify_on_ticks(
            run_rec,
            {"tickKind": "trades"},
            SimpleNamespace(freeze_store=store, ctx=None),
            None,
        ))
    assert exc_verify.value.code == "unsupported"
    assert exc_verify.value.details["code"] == "liquidations_unsupported_in_tick_mode"

    # 2. _replay_bar_strategy_on_ticks rejects even when verifyFreezeId is directly supplied!
    with pytest.raises(ContractError) as exc_replay:
        asyncio.run(strategy_compute._replay_bar_strategy_on_ticks(
            args={"verifyFreezeId": "frz_existing_ticks"},
            run=run_rec,
            services=SimpleNamespace(freeze_store=store),
            settings=run_rec["settings"],
            params={},
            freeze_id=fid,
            verify_freeze_id="frz_existing_ticks",
            tick_kind="trades",
            source_code="class S:\n    def on_bars(self, ctx, bars): pass\n",
            entry_name="strategy.py",
            common_dir=str(tmp_path),
        ))
    assert exc_replay.value.code == "unsupported"
    assert exc_replay.value.details["code"] == "liquidations_unsupported_in_tick_mode"

    # 3. Unresolved non-perp universe (["US:AAPL"], instruments=None) -> liquidations_unsupported_universe
    with pytest.raises(ContractError) as exc_nonperp:
        asyncio.run(_precheck_liquidations_coverage(
            SimpleNamespace(actions={"market.read_coverage": True}),
            symbols=["US:AAPL"],
            instruments=None,
            data_cfg={"timeframe": "1h", "extras": ["liquidations"]},
            start="2024-01-02",
            end="2024-01-02",
        ))
    assert exc_nonperp.value.code == "unsupported"
    assert exc_nonperp.value.details["code"] == "liquidations_unsupported_universe"

    # 4. Partial local_spans with cache_only=False MUST probe read_series and discover 100% exchange_spans!
    probed: list[dict[str, Any]] = []

    class _ExchangeSpanCtx:
        actions = {"market.read_coverage": True, "market.read_series": True}

        async def call(self, action: str, req: dict[str, Any]) -> dict[str, Any]:
            if action == "market.read_coverage":
                # Only a partial 2-hour local span (from 1 event), no remote source
                return _make_validated_coverage_page([
                    _coverage_row_wire(
                        btc,
                        timeframe=None,
                        source_id=None,
                        local_start_ms=BASE_MS + 2 * HOUR_MS,
                        local_end_ms=BASE_MS + 4 * HOUR_MS,
                    ),
                ])
            if action == "market.read_series":
                probed.append(dict(req))
                # Quiet exchange_spans covers the ENTIRE 2024-01-02 day!
                return _make_validated_series_page(
                    instrument_id=btc["instrumentId"],
                    series_id=req["series"]["seriesId"],
                    columns={"time": [], "longUsd": [], "shortUsd": [], "count": []},
                    range_bounds=None,
                    source_id=None,
                    covered_spans=[_time_range_ns(BASE_MS, BASE_MS + DAY_MS)],
                    tick_covered_spans=[_time_range_ns(BASE_MS, BASE_MS + DAY_MS)],
                )
            raise AssertionError(action)

    res_probe = asyncio.run(_precheck_liquidations_coverage(
        _ExchangeSpanCtx(),
        symbols=[btc["instrumentId"]],
        instruments=[btc],
        data_cfg={"timeframe": "1h", "extras": ["liquidations"]},
        start="2024-01-02",
        end="2024-01-02",
        cache_only=False,
    ))
    assert len(probed) == 1
    assert res_probe == {"liquidationsPartialCoverage": False}

    # 5. Open-ended end=None ("latest") aligns req_end_ns to last closed bar boundary (no false partial warning!)
    now_utc = datetime.now(UTC)
    last_closed_hour_ms = (int(now_utc.timestamp() * 1000) // HOUR_MS) * HOUR_MS
    start_ms_latest = last_closed_hour_ms - 4 * HOUR_MS
    start_day_str = datetime.fromtimestamp(start_ms_latest / 1000.0, tz=UTC).strftime("%Y-%m-%d")
    day_floor_ms = int(datetime.fromisoformat(f"{start_day_str}T00:00:00+00:00").timestamp() * 1000)

    class _LatestCtx:
        actions = {"market.read_coverage": True}

        async def call(self, action: str, req: dict[str, Any]) -> dict[str, Any]:
            assert action == "market.read_coverage"
            # Local coverage ends at EXACT last closed hour (not mid-bar now!)
            return _make_validated_coverage_page([
                _coverage_row_wire(
                    btc,
                    timeframe="1h",
                    source_id="coinalyze",
                    local_start_ms=day_floor_ms,
                    local_end_ms=last_closed_hour_ms,
                    published_through_ms=last_closed_hour_ms,
                ),
            ])

    res_latest = asyncio.run(_precheck_liquidations_coverage(
        _LatestCtx(),
        symbols=[btc["instrumentId"]],
        instruments=[btc],
        data_cfg={"timeframe": "1h", "extras": ["liquidations"]},
        start=start_day_str,
        end=None,
        cache_only=True,
    ))
    assert res_latest == {"liquidationsPartialCoverage": False}

    # 6. evaluate_formulas calls _precheck_liquidations_coverage (blocks non-perp with liquidations_unsupported_universe)
    class _EvalNonPerpCtx:
        actions = {"market.instruments.get": True, "market.read_coverage": True}

        async def call(self, action: str, req: dict[str, Any]) -> dict[str, Any]:
            if action == "market.instruments.get":
                wire = {k: v for k, v in spy.items() if k not in ("column", "timezone", "dayStart")}
                return {"items": [{"status": "ok", "instrument": wire, "codes": []}], "nextCursor": None}
            raise AssertionError(f"Should fail before calling {action}")

    with pytest.raises(ContractError) as exc_eval:
        asyncio.run(formula_screen.handle_evaluate_formulas(
            {
                "formulas": ["$liq_long"],
                "data": {"symbols": [spy["column"]], "timeframe": "1h", "start": "2024-01-02", "end": "2024-01-02", "cacheOnly": True},
            },
            SimpleNamespace(ctx=_EvalNonPerpCtx(), freeze_store=store, lists=None),
            None,
        ))
    assert exc_eval.value.code == "unsupported"
    assert exc_eval.value.details["code"] == "liquidations_unsupported_universe"


def test_non_uniform_calendar_bars_february_and_dst_and_blank_value_guard() -> None:
    """QT-M1: 1mo February (28d/29d) & 23h DST 1d bars align cleanly without false coarser_blocked, and '' values don't crash."""
    btc = _perp_inst("BTC/USDT:USDT", "binance")
    iid = btc["instrumentId"]
    col = btc["column"]

    feb_2024_open = int(datetime(2024, 2, 1, tzinfo=UTC).timestamp() * 1000)
    mar_2024_open = int(datetime(2024, 3, 1, tzinfo=UTC).timestamp() * 1000)
    feb_2023_open = int(datetime(2023, 2, 1, tzinfo=UTC).timestamp() * 1000)
    mar_2023_open = int(datetime(2023, 3, 1, tzinfo=UTC).timestamp() * 1000)

    # Exact calendar month boundaries (29d in 2024 leap year, 28d in 2023 non-leap year)
    assert calendar_bar_close_ms(feb_2024_open, "1mo") == mar_2024_open
    assert calendar_bar_close_ms(feb_2023_open, "1mo") == mar_2023_open
    assert _infer_liq_close_ms({}, feb_2024_open, 30 * DAY_MS, [], timeframe="1mo") == mar_2024_open
    assert _infer_liq_close_ms({}, feb_2023_open, 30 * DAY_MS, [], timeframe="1mo") == mar_2023_open

    # Align a 1mo February bar (28d in 2023) without false coarser_blocked!
    apr_2023_open = int(datetime(2023, 4, 1, tzinfo=UTC).timestamp() * 1000)
    grids_mo = align_causal_flow_matrix(
        {
            "kind": "liquidations",
            "timeframe": "1mo",
            "byInstrument": {
                iid: {
                    "timeframe": "1mo",
                    "coveredSpans": [[feb_2023_open, apr_2023_open]],
                    "tickCoveredSpans": [],
                    "rows": [
                        {"openMs": feb_2023_open, "longUsd": 123_456.0, "shortUsd": 65_432.0},
                        {"openMs": mar_2023_open, "longUsd": "", "shortUsd": "nan"},
                    ],
                },
            },
        },
        np.array([feb_2023_open, mar_2023_open], dtype=np.int64),
        np.array([mar_2023_open, apr_2023_open], dtype=np.int64),
        [col],
        {"timeframe": "1mo", "instruments": [btc]},
    )
    assert grids_mo is not None
    assert grids_mo["liq_long"][0, 0] == pytest.approx(123_456.0)
    assert grids_mo["liq_short"][0, 0] == pytest.approx(65_432.0)
    assert grids_mo["liq_total"][0, 0] == pytest.approx(188_888.0)
    # Row 1 had "" / "nan" -> safely ignored, covered bar stays 0.0 without ValueError
    assert grids_mo["liq_long"][1, 0] == pytest.approx(0.0)

    # 23-hour DST day with 1d timeframe (even when info omits timeframe!) must NOT be falsely blocked
    dst_open = int(datetime(2024, 3, 10, 5, 0, tzinfo=UTC).timestamp() * 1000)
    dst_close = dst_open + 23 * HOUR_MS
    grids_dst = align_causal_flow_matrix(
        {
            "kind": "liquidations",
            "timeframe": "1d",
            "byInstrument": {
                iid: {
                    "timeframe": "1d",
                    "coveredSpans": [[dst_open, dst_close]],
                    "tickCoveredSpans": [],
                    "rows": [{"openMs": dst_open, "closeMs": dst_close, "longUsd": 42_000.0, "shortUsd": 8_000.0}],
                },
            },
        },
        np.array([dst_open], dtype=np.int64),
        np.array([dst_close], dtype=np.int64),
        [col],
        {"instruments": [btc]},
    )
    assert grids_dst is not None
    assert grids_dst["liq_total"][0, 0] == pytest.approx(50_000.0)

    # Genuine coarser 4h bucket on 1h bars MUST still be blocked to NaN
    grids_coarse = align_causal_flow_matrix(
        {
            "kind": "liquidations",
            "timeframe": "4h",
            "byInstrument": {
                iid: {
                    "timeframe": "4h",
                    "coveredSpans": [[BASE_MS, BASE_MS + 4 * HOUR_MS]],
                    "tickCoveredSpans": [],
                    "rows": [{"openMs": BASE_MS, "closeMs": BASE_MS + 4 * HOUR_MS, "longUsd": 999.0, "shortUsd": 1.0}],
                },
            },
        },
        np.array([BASE_MS + i * HOUR_MS for i in range(4)], dtype=np.int64),
        np.array([BASE_MS + (i + 1) * HOUR_MS for i in range(4)], dtype=np.int64),
        [col],
        {"timeframe": "1h", "instruments": [btc]},
    )
    assert grids_coarse is not None
    assert np.all(np.isnan(grids_coarse["liq_total"]))

    # _parse_nonneg_float guards "" / NaN / Inf / negative / bool
    assert _parse_nonneg_float("", default=0.0) == 0.0
    assert _parse_nonneg_float("nan", default=0.0) == 0.0
    assert _parse_nonneg_float(float("inf"), default=0.0) == 0.0
    assert _parse_nonneg_float(-5.0, default=0.0) == 0.0
    assert _parse_nonneg_float(True, default=0.0) == 0.0
    assert _parse_nonneg_float("12.5", default=0.0) == 12.5


# ── XHigh Review Regressions (Multi-calendar window>1, local.gaps + paid precheck, warnings, multi-page mixedSources) ─

def test_multicalendar_rust_clock_engine_liquidations_window_gt_1(tmp_path: Path) -> None:
    """Real Rust ClockEngine multi-calendar (BTC + US:SPY) ctx.liquidations(window=2) skips interleaved SPY rows."""
    btc = _perp_inst("BTC/USDT:USDT", "binance")
    spy = _us_equity_inst("SPY", "US")
    btc_col = btc["column"]
    spy_col = spy["column"]

    t0 = BASE_MS + 18 * HOUR_MS
    bar_rows: list[dict[str, Any]] = []
    for i in range(4):
        o = t0 + i * HOUR_MS
        c = o + HOUR_MS
        px = 42_000.0 + i * 50.0
        bar_rows.append({
            "time": o, "openAt": o, "closeAt": c, "knownAt": c,
            "sessionDate": "2024-01-02", "label": o,
            "instrumentId": btc["instrumentId"], "column": btc_col,
            "open": px, "high": px + 20.0, "low": px - 20.0, "close": px + 5.0,
            "volume": 100.0, "turnover": px * 100.0, "mp": 1.0, "mv": 1.0,
        })
    # Interleave 2 US:SPY bars strictly between BTC bar 0/1 and BTC bar 1/2
    for o_spy, c_spy, px_spy in (
        (t0 + 1_800_000, t0 + 1 * HOUR_MS + 1_800_000, 470.0),
        (t0 + 1 * HOUR_MS + 1_800_000, t0 + 2 * HOUR_MS + 1_800_000, 471.0),
    ):
        bar_rows.append({
            "time": o_spy, "openAt": o_spy, "closeAt": c_spy, "knownAt": c_spy,
            "sessionDate": "2024-01-02", "label": o_spy,
            "instrumentId": spy["instrumentId"], "column": spy_col,
            "open": px_spy, "high": px_spy + 1.0, "low": px_spy - 1.0, "close": px_spy + 0.5,
            "volume": 1000.0, "turnover": px_spy * 1000.0, "mp": 1.0, "mv": 1.0,
        })
    bars_df = pd.DataFrame(bar_rows)

    # BTC bar 0: 100k / 25k / cnt=4; bar 1: 60k / 15k / cnt=2; bar 2: 50k / 150k / cnt=7; bar 3: uncovered (NaN)
    liq_bytes = _liq_parquet_bytes(
        timeframe="1h",
        by_inst_meta={
            btc["instrumentId"]: {
                "timeframe": "1h",
                "coveredSpans": [[t0, t0 + 3 * HOUR_MS]],
                "tickCoveredSpans": [[t0, t0 + 3 * HOUR_MS]],
            },
        },
        rows=[
            (btc["instrumentId"], t0, t0 + HOUR_MS, 100_000.0, 25_000.0, 4.0),
            (btc["instrumentId"], t0 + HOUR_MS, t0 + 2 * HOUR_MS, 60_000.0, 15_000.0, 2.0),
            (btc["instrumentId"], t0 + 2 * HOUR_MS, t0 + 3 * HOUR_MS, 50_000.0, 150_000.0, 7.0),
        ],
    )
    store = DataFreezeStore(tmp_path / "freezes_mc_w2")
    fid = store.write_freeze(
        fingerprint_payload={"symbols": [btc_col, spy_col], "timeframe": "1h", "start": "2024-01-02", "end": "2024-01-02"},
        timeframe="1h",
        start_date="2024-01-02",
        end_date="2024-01-02",
        bars=bars_df,
        info={
            "timeframe": "1h",
            "start": "2024-01-02",
            "end": "2024-01-02",
            "annualization": 365,
            "dailyAnnualization": 365,
            "instruments": [btc, spy],
            "calendars": {
                "24_7": _make_24_7_calendar(BASE_MS, n_days=2),
                "XNYS": _make_xnys_calendar(BASE_MS, n_days=2),
            },
            "extras": {"liquidations": {"format": "parquet", "timeframe": "1h"}},
            "revisions": {},
        },
        extras={"liquidations": {"__parquet_extra__": True, "bytes": liq_bytes}},
    )["freezeId"]

    md, cfg, _ = load_market_data_from_freeze(
        store,
        fid,
        {"capital": 100_000.0, "currency": "USD", "exchange": {"liquidation": False, "stopTrigger": "last"}},
        data_extras=["liquidations"],
    )

    observed: list[dict[str, Any]] = []

    class _MultiCalWindowStrategy:
        def on_bars(self, ctx, bars) -> None:
            observed.append({
                "has_btc": btc_col in bars,
                "has_spy": spy_col in bars,
                "w1": ctx.liquidations(btc_col, window=1),
                "w2": ctx.liquidations(btc_col, window=2),
                "l2": ctx.liq_long(btc_col, window=2),
                "s2": ctx.liq_short(btc_col, window=2),
            })

    engine = ClockEngine(md, _MultiCalWindowStrategy(), cfg)
    assert getattr(engine, "_rust_active", False) or hasattr(engine, "run")
    engine.run()

    # Exact union timeline order:
    # 0: BTC 0 (19:00), 1: SPY 0 (19:30), 2: BTC 1 (20:00), 3: SPY 1 (20:30), 4: BTC 2 (21:00), 5: BTC 3 (22:00)
    assert len(observed) == 6
    assert [r["has_btc"] for r in observed] == [True, False, True, False, True, True]

    # Row 0 (BTC 0): w1 covered, w2 only 1 valid bar -> NaN
    assert observed[0]["w1"]["covered_bars"] == 1
    assert observed[0]["w1"]["long_usd"] == pytest.approx(100_000.0)
    assert observed[0]["w2"]["covered_bars"] == 1
    assert math.isnan(observed[0]["w2"]["long_usd"])
    assert math.isnan(observed[0]["l2"])

    # Row 1 (SPY-only): w1 MUST return covered_bars=0 & NaN; w2 only 1 BTC valid bar so far -> NaN
    assert observed[1]["w1"]["covered_bars"] == 0
    assert math.isnan(observed[1]["w1"]["long_usd"])
    assert observed[1]["w2"]["covered_bars"] == 1
    assert math.isnan(observed[1]["w2"]["long_usd"])

    # Row 2 (BTC 1, right after interleaved SPY row!): w2 MUST sum BTC 0 + BTC 1 cleanly!
    assert observed[2]["w2"]["covered_bars"] == 2
    assert observed[2]["w2"]["window_bars"] == 2
    assert observed[2]["w2"]["long_usd"] == pytest.approx(160_000.0)
    assert observed[2]["w2"]["short_usd"] == pytest.approx(40_000.0)
    assert observed[2]["w2"]["total_usd"] == pytest.approx(200_000.0)
    assert observed[2]["w2"]["net_usd"] == pytest.approx(-120_000.0)
    assert observed[2]["w2"]["count"] == pytest.approx(6.0)
    assert observed[2]["l2"] == pytest.approx(160_000.0)
    assert observed[2]["s2"] == pytest.approx(40_000.0)

    # Row 3 (SPY-only): w1 has no BTC bar -> covered_bars=0 & NaN; w2 sums last 2 causal BTC bars (0+1)
    assert observed[3]["w1"]["covered_bars"] == 0
    assert math.isnan(observed[3]["w1"]["long_usd"])
    assert observed[3]["w2"]["covered_bars"] == 2
    assert observed[3]["l2"] == pytest.approx(160_000.0)

    # Row 4 (BTC 2, right after interleaved SPY row!): w2 sums BTC 1 + BTC 2
    assert observed[4]["w2"]["covered_bars"] == 2
    assert observed[4]["w2"]["long_usd"] == pytest.approx(110_000.0)
    assert observed[4]["w2"]["short_usd"] == pytest.approx(165_000.0)
    assert observed[4]["w2"]["count"] == pytest.approx(9.0)
    assert observed[4]["l2"] == pytest.approx(110_000.0)
    assert observed[4]["s2"] == pytest.approx(165_000.0)

    # Row 5 (BTC 3, uncovered): w2 has 1 covered (BTC 2) + 1 uncovered (BTC 3) -> strict NaN!
    assert observed[5]["w2"]["covered_bars"] == 1
    assert math.isnan(observed[5]["w2"]["long_usd"])
    assert math.isnan(observed[5]["l2"])


def test_precheck_liquidations_local_gaps_and_paid_source_cost_estimate() -> None:
    """local.gaps inside local.range triggers partial-coverage probe+warning; paid remote periodic source invokes estimate_fetch."""
    btc = _perp_inst("BTC/USDT:USDT", "binance")
    jan_1_ms = int(datetime(2024, 1, 1, tzinfo=UTC).timestamp() * 1000)
    jan_10_ms = int(datetime(2024, 1, 10, tzinfo=UTC).timestamp() * 1000)
    jan_20_ms = int(datetime(2024, 1, 20, tzinfo=UTC).timestamp() * 1000)
    feb_1_ms = int(datetime(2024, 2, 1, tzinfo=UTC).timestamp() * 1000)

    # 1. Recording gap [Jan 10..Jan 20) inside local.range [Jan 1..Feb 1) -> MUST probe read_series and emit partial warning!
    probed: list[dict[str, Any]] = []
    gap_row = _coverage_row_wire(
        btc,
        timeframe=None,
        source_id="binance",
        local_start_ms=jan_1_ms,
        local_end_ms=feb_1_ms,
        published_through_ms=feb_1_ms,
    )
    gap_row["local"]["gaps"] = [{"start": _ns(jan_10_ms), "end": _ns(jan_20_ms), "reason": "not_fetched"}]

    class _GapLocalCtx:
        actions = {"market.read_coverage": True, "market.read_series": True, "market.estimate_fetch": True}

        async def call(self, action: str, req: dict[str, Any]) -> dict[str, Any]:
            if action == "market.read_coverage":
                return _make_validated_coverage_page([gap_row])
            if action == "market.read_series":
                probed.append(dict(req))
                return _make_validated_series_page(
                    instrument_id=btc["instrumentId"],
                    series_id=req["series"]["seriesId"],
                    columns={"time": [], "longUsd": [], "shortUsd": [], "count": []},
                    range_bounds=None,
                    source_id="binance",
                    covered_spans=[
                        _time_range_ns(jan_1_ms, jan_10_ms),
                        _time_range_ns(jan_20_ms, feb_1_ms),
                    ],
                    tick_covered_spans=[
                        _time_range_ns(jan_1_ms, jan_10_ms),
                        _time_range_ns(jan_20_ms, feb_1_ms),
                    ],
                )
            if action == "market.estimate_fetch":
                raise AssertionError("Tick-recorded-only universe must NOT trigger liquidation estimate_fetch!")
            raise AssertionError(action)

    res_gap = asyncio.run(_precheck_liquidations_coverage(
        _GapLocalCtx(),
        symbols=[btc["instrumentId"]],
        instruments=[btc],
        data_cfg={"timeframe": "1h", "extras": ["liquidations"]},
        start="2024-01-01",
        end="2024-01-31",
        cache_only=False,
    ))
    assert len(probed) == 1
    assert res_gap["liquidationsPartialCoverage"] is True
    assert "BTC/USDT:USDT" in (res_gap.get("liquidationsWarning") or "")

    # 2. Active paid remote periodic source with uncovered local gap -> precheck_object_run raises 402 payment_required!
    est_calls: list[dict[str, Any]] = []
    paid_row = _coverage_row_wire(
        btc,
        timeframe="1h",
        source_id="coinglass",
        local_start_ms=jan_1_ms,
        local_end_ms=feb_1_ms,
        available_periods=["1h", "4h"],
        available_earliest_ms=jan_1_ms - 30 * DAY_MS,
        published_through_ms=feb_1_ms,
    )
    paid_row["local"]["gaps"] = [{"start": _ns(jan_10_ms), "end": _ns(jan_20_ms), "reason": "not_fetched"}]

    class _PaidLiqCtx:
        actions = {
            "market.instruments.get": True,
            "market.read_coverage": True,
            "market.estimate_fetch": True,
        }

        async def call(self, action: str, req: dict[str, Any]) -> dict[str, Any]:
            if action == "market.instruments.get":
                wire = {k: v for k, v in btc.items() if k not in ("column", "timezone", "dayStart")}
                return {"items": [{"status": "ok", "instrument": wire, "codes": []}], "nextCursor": None}
            if action == "market.read_coverage":
                return _make_validated_coverage_page([paid_row])
            if action == "market.estimate_fetch":
                est_calls.append(dict(req))
                kinds = [d.get("kind") for d in (req.get("data") or [])]
                if "liquidations" in kinds:
                    return {
                        "paidRequired": True,
                        "paidSources": ["coinglass"],
                        "estimatedBytes": 4096,
                        "estimatedSeconds": 2.5,
                        "conflicts": [],
                    }
                return {"paidRequired": False, "paidSources": [], "estimatedBytes": 1024, "estimatedSeconds": 0.5, "conflicts": []}
            raise AssertionError(action)

    obj_sig = {
        "kind": "signal",
        "settings": {
            "mode": "formula",
            "formula": "$liq_long",
            "data": {
                "symbols": [btc["column"]],
                "timeframe": "1h",
                "start": "2024-01-01",
                "end": "2024-01-31",
                "extras": ["liquidations"],
            },
            "run": {},
        },
    }
    with pytest.raises(ContractError) as exc_paid:
        asyncio.run(precheck_object_run(obj_sig, {}, SimpleNamespace(ctx=_PaidLiqCtx(), freeze=None, lists=None), None))
    assert exc_paid.value.code == "payment_required"
    assert exc_paid.value.details["paidSources"] == ["coinglass"]
    assert exc_paid.value.details["remedy"]["view"] == "market.fetch_confirm"
    assert any(
        any(d.get("kind") == "liquidations" and d.get("timeframe") == "1h" for d in (call.get("data") or []))
        for call in est_calls
    )

    # 3. Same paid remote source when local coverage has NO gaps covering full window -> NO liquidation estimate_fetch!
    est_calls_cached: list[dict[str, Any]] = []
    full_local_row = _coverage_row_wire(
        btc,
        timeframe="1h",
        source_id="coinglass",
        local_start_ms=jan_1_ms,
        local_end_ms=feb_1_ms,
        available_periods=["1h", "4h"],
        available_earliest_ms=jan_1_ms - 30 * DAY_MS,
        published_through_ms=feb_1_ms,
    )

    class _FullLocalPaidSourceCtx(_PaidLiqCtx):
        async def call(self, action: str, req: dict[str, Any]) -> dict[str, Any]:
            if action == "market.read_coverage":
                return _make_validated_coverage_page([full_local_row])
            if action == "market.estimate_fetch":
                est_calls_cached.append(dict(req))
                kinds = [d.get("kind") for d in (req.get("data") or [])]
                if "liquidations" in kinds:
                    raise AssertionError("Fully locally cached liquidations must NOT invoke paid estimate_fetch!")
                return {"paidRequired": False, "paidSources": [], "estimatedBytes": 1024, "estimatedSeconds": 0.5, "conflicts": []}
            return await super().call(action, req)

    res_cached = asyncio.run(precheck_object_run(
        obj_sig, {}, SimpleNamespace(ctx=_FullLocalPaidSourceCtx(), freeze=None, lists=None), None,
    ))
    assert res_cached["liquidationsPartialCoverage"] is False
    assert est_calls_cached and all(
        not any(d.get("kind") == "liquidations" for d in (c.get("data") or []))
        for c in est_calls_cached
    )


def test_formula_screen_and_notebook_inprocess_backtest_preserve_liquidations_warnings(tmp_path: Path) -> None:
    """handle_evaluate_formulas and notebook._run_inprocess_strategy both expose liquidations_partial_coverage warnings."""
    btc = _perp_inst("BTC/USDT:USDT", "binance")
    eth = _perp_inst("ETH/USDT:USDT", "binance")
    n_bars = 8
    bars_rows: list[dict[str, Any]] = []
    for inst_idx, inst in enumerate((btc, eth)):
        for i in range(n_bars):
            o = BASE_MS + i * HOUR_MS
            c = o + HOUR_MS
            px = (40_000.0 if inst_idx == 0 else 2_500.0) * (1.0 + 0.002 * i)
            bars_rows.append({
                "time": o, "openAt": o, "closeAt": c, "knownAt": c,
                "sessionDate": "2024-01-02", "label": o,
                "instrumentId": inst["instrumentId"], "column": inst["column"],
                "open": px, "high": px * 1.005, "low": px * 0.995, "close": px * 1.001,
                "volume": 100.0, "turnover": px * 100.0, "mp": 1.0, "mv": 1.0,
            })
    bars_df = pd.DataFrame(bars_rows)
    liq_warn = {
        "code": "liquidations_partial_coverage",
        "symbols": ["ETH/USDT:USDT"],
        "count": 1,
        "message": "Liquidation coverage is incomplete for 1 instrument(s) (e.g. ETH/USDT:USDT); uncovered bars remain NaN.",
    }
    liq_bytes = _liq_parquet_bytes(
        timeframe="1h",
        by_inst_meta={
            btc["instrumentId"]: {
                "timeframe": "1h",
                "coveredSpans": [[BASE_MS, BASE_MS + n_bars * HOUR_MS]],
                "tickCoveredSpans": [],
            },
            eth["instrumentId"]: {
                "timeframe": "1h",
                "coveredSpans": [[BASE_MS, BASE_MS + 4 * HOUR_MS]],
                "tickCoveredSpans": [],
            },
        },
        rows=[
            (btc["instrumentId"], BASE_MS + i * HOUR_MS, BASE_MS + (i + 1) * HOUR_MS, 10_000.0 * (i + 1), 2_000.0, 2.0)
            for i in range(n_bars)
        ] + [
            (eth["instrumentId"], BASE_MS + i * HOUR_MS, BASE_MS + (i + 1) * HOUR_MS, 3_000.0 * (i + 1), 1_000.0, 1.0)
            for i in range(4)
        ],
    )
    info = {
        "timeframe": "1h",
        "start": "2024-01-02",
        "end": "2024-01-02",
        "annualization": 365,
        "dailyAnnualization": 365,
        "instruments": [btc, eth],
        "calendars": {"24_7": _make_24_7_calendar(BASE_MS, n_days=2)},
        "extras": {"liquidations": {"format": "parquet", "timeframe": "1h"}},
        "revisions": {},
        "warnings": [liq_warn],
    }
    store = DataFreezeStore(tmp_path / "freezes_warn")
    fid = store.write_freeze(
        fingerprint_payload={"symbols": [btc["column"], eth["column"]], "timeframe": "1h", "start": "2024-01-02", "end": "2024-01-02"},
        timeframe="1h",
        start_date="2024-01-02",
        end_date="2024-01-02",
        bars=bars_df,
        info=info,
        extras={"liquidations": {"__parquet_extra__": True, "bytes": liq_bytes}},
    )["freezeId"]

    # 1. handle_evaluate_formulas via freezeId propagates panel.info["warnings"]
    eval_res = asyncio.run(formula_screen.handle_evaluate_formulas(
        {"freezeId": fid, "formulas": ["$liq_long"], "holding": 1, "delay": 1, "nGroups": 2, "includeFunding": False},
        SimpleNamespace(freeze_store=store, root=tmp_path, lists=None),
        None,
    ))
    assert any(w.get("code") == "liquidations_partial_coverage" for w in (eval_res.get("warnings") or []))

    # 2. handle_evaluate_formulas via live data propagates & deduplicates precheck liquidationsWarning + freeze info warning
    class _PartialEvalCtx:
        actions = {
            "market.instruments.get": True,
            "market.read_coverage": True,
            "market.calendar.sessions": True,
            "market.read_series": True,
        }

        async def call(self, action: str, req: dict[str, Any]) -> dict[str, Any]:
            if action == "market.instruments.get":
                items = []
                by_sym = {k: inst for inst in (btc, eth) for k in (inst["instrumentId"], inst["column"], inst["symbol"])}
                for sym in req.get("symbols") or []:
                    inst = by_sym[sym]
                    wire = {k: v for k, v in inst.items() if k not in ("column", "timezone", "dayStart")}
                    items.append({"status": "ok", "instrument": wire, "codes": []})
                return {"items": items, "nextCursor": None}
            if action == "market.read_coverage":
                return _make_validated_coverage_page([
                    _coverage_row_wire(btc, timeframe="1h", source_id="coinalyze", local_start_ms=BASE_MS, local_end_ms=BASE_MS + 24 * HOUR_MS),
                    _coverage_row_wire(eth, timeframe="1h", source_id="coinalyze", local_start_ms=BASE_MS, local_end_ms=BASE_MS + 4 * HOUR_MS),
                ])
            if action == "market.calendar.sessions":
                return {
                    "calendarId": req["calendarId"],
                    "timezone": "UTC",
                    "dayStart": "00:00",
                    "evidence": "verified",
                    "sessions": [{"date": "2024-01-02", "open": "2024-01-02T00:00:00+00:00", "close": "2024-01-03T00:00:00+00:00", "breaks": []}],
                    "nextCursor": None,
                }
            if action == "market.read_series":
                iid = req["instrumentId"]
                cap = req["series"]["capability"]
                if cap == "ohlcv":
                    sub = bars_df[bars_df["instrumentId"] == iid]
                    return _make_validated_series_page(
                        instrument_id=iid,
                        series_id=req["series"]["seriesId"],
                        columns={
                            "time": [_ns(int(v)) for v in sub["openAt"]],
                            "closeTime": [_ns(int(v)) for v in sub["closeAt"]],
                            "open": [str(v) for v in sub["open"]],
                            "high": [str(v) for v in sub["high"]],
                            "low": [str(v) for v in sub["low"]],
                            "close": [str(v) for v in sub["close"]],
                            "volume": [str(v) for v in sub["volume"]],
                        },
                        range_bounds=None,
                        source_id="binance",
                    )
                if cap == "liquidations":
                    cov_end = BASE_MS + (n_bars if iid == btc["instrumentId"] else 4) * HOUR_MS
                    cnt = n_bars if iid == btc["instrumentId"] else 4
                    return _make_validated_series_page(
                        instrument_id=iid,
                        series_id=req["series"]["seriesId"],
                        columns={
                            "time": [_ns(BASE_MS + i * HOUR_MS) for i in range(cnt)],
                            "longUsd": [str(5000.0 * (i + 1)) for i in range(cnt)],
                            "shortUsd": ["1000.0"] * cnt,
                            "count": ["2"] * cnt,
                        },
                        range_bounds=None,
                        source_id="coinalyze",
                        covered_spans=[_time_range_ns(BASE_MS, cov_end)],
                        tick_covered_spans=[],
                    )
            raise AssertionError(action)

    eval_ctx = _PartialEvalCtx()
    live_store = DataFreezeStore(tmp_path / "freezes_live_warn")
    live_res = asyncio.run(formula_screen.handle_evaluate_formulas(
        {
            "formulas": ["$liq_long"],
            "data": {
                "symbols": [btc["column"], eth["column"]],
                "timeframe": "1h",
                "start": "2024-01-02",
                "end": "2024-01-02",
                "cacheOnly": True,
            },
            "holding": 1,
            "delay": 1,
            "nGroups": 2,
            "includeFunding": False,
        },
        SimpleNamespace(
            ctx=eval_ctx,
            freeze_store=live_store,
            freeze=FreezeService(eval_ctx, live_store, lists=None),
            root=tmp_path,
            lists=None,
        ),
        None,
    ))
    live_liq_warns = [w for w in (live_res.get("warnings") or []) if w.get("code") == "liquidations_partial_coverage"]
    assert len(live_liq_warns) == 1
    assert "ETH/USDT:USDT" in live_liq_warns[0]["message"]

    # 3. notebook._run_inprocess_strategy exposes research_data.info["warnings"] in run.warnings (deduplicated)
    liq_table = pq.read_table(pa.BufferReader(liq_bytes))
    rd = ResearchData(
        bars_df,
        info={**info, "freezeId": fid},
        adjustment="raw",
        extras={"liquidations": liq_table},
    )

    class _NoopPerpStrat:
        def on_bars(self, ctx, bars) -> None:
            ctx.liquidations(btc["column"], window=1)

    run_handle = q_notebook._run_inprocess_strategy(
        _NoopPerpStrat,
        research_data=rd,
        run_settings={"capital": 100_000.0, "currency": "USDT", "exchange": {"liquidation": False, "stopTrigger": "last"}},
    )
    nb_liq_warns = [w for w in run_handle.warnings if isinstance(w, dict) and w.get("code") == "liquidations_partial_coverage"]
    assert len(nb_liq_warns) == 1
    assert "ETH/USDT:USDT" in nb_liq_warns[0]["message"]


def test_market_inputs_read_window_multipage_mixed_sources_derivation() -> None:
    """Multi-page market_inputs.read_window derives mixedSources=True across pages when distinct (sourceId, granularity) appear."""
    btc = _perp_inst("BTC/USDT:USDT", "binance")
    series = market_data_series(
        MarketInstrument.from_wire({k: v for k, v in btc.items() if k not in ("column", "timezone", "dayStart")}),
        "liquidations",
        timeframe="1h",
    ).to_dict()
    t0 = BASE_MS
    t1 = BASE_MS + HOUR_MS
    t2 = BASE_MS + 2 * HOUR_MS
    t3 = BASE_MS + 3 * HOUR_MS

    class _TwoPageMixedCtx:
        def __init__(self, same_source: bool = False) -> None:
            self.same_source = same_source
            self.calls = 0

        async def call(self, action: str, req: dict[str, Any]) -> dict[str, Any]:
            assert action == "market.read_series"
            self.calls += 1
            if self.calls == 1:
                # Newer page: binance tick, mixedSources=False on this single page!
                page = {
                    "instrumentId": btc["instrumentId"],
                    "seriesId": series["seriesId"],
                    "columns": {
                        "time": [_ns(t2)],
                        "longUsd": ["2000.0"],
                        "shortUsd": ["500.0"],
                        "count": ["3"],
                    },
                    "forming": None,
                    "range": {"start": _ns(t2), "end": str(int(_ns(t2)) + 1), "unit": "ns", "bounds": "[)"},
                    "gaps": [],
                    "hasMoreBefore": True,
                    "nextBefore": _ns(t2),
                    "source": {"sourceId": "binance", "name": "Binance"},
                    "fill": {"state": "done", "problem": None},
                    "revision": 7,
                    "coveredSpans": [_time_range_ns(t2, t3)],
                    "tickCoveredSpans": [_time_range_ns(t2, t3)],
                    "mixedSources": False,
                    "sourceSegments": [{
                        "start": _ns(t2),
                        "end": _ns(t3),
                        "sourceId": "binance",
                        "granularity": "tick",
                        "sourceTimeframe": None,
                    }],
                }
                SeriesPage.model_validate(page)
                return page
            # Older page: coinalyze periodic (or same binance tick), mixedSources=False on this single page!
            seg = (
                {
                    "start": _ns(t0),
                    "end": _ns(t2),
                    "sourceId": "binance",
                    "granularity": "tick",
                    "sourceTimeframe": None,
                }
                if self.same_source
                else {
                    "start": _ns(t0),
                    "end": _ns(t2),
                    "sourceId": "coinalyze",
                    "granularity": "periodic",
                    "sourceTimeframe": "1h",
                }
            )
            page = {
                "instrumentId": btc["instrumentId"],
                "seriesId": series["seriesId"],
                "columns": {
                    "time": [_ns(t0), _ns(t1)],
                    "longUsd": ["1000.0", "1500.0"],
                    "shortUsd": ["100.0", "200.0"],
                    "count": [None, None],
                },
                "forming": None,
                "range": {"start": _ns(t0), "end": str(int(_ns(t1)) + 1), "unit": "ns", "bounds": "[)"},
                "gaps": [],
                "hasMoreBefore": False,
                "nextBefore": None,
                "source": {"sourceId": "binance", "name": "Binance"},
                "fill": {"state": "done", "problem": None},
                "revision": 7,
                "coveredSpans": [_time_range_ns(t0, t2)],
                "tickCoveredSpans": [_time_range_ns(t0, t2)] if self.same_source else [],
                "mixedSources": False,
                "sourceSegments": [seg],
            }
            SeriesPage.model_validate(page)
            return page

    df_mixed, meta_mixed = asyncio.run(market_inputs.read_window(
        _TwoPageMixedCtx(same_source=False),
        series,
        t0 * 1_000_000,
        t3 * 1_000_000,
    ))
    assert len(df_mixed) == 3
    assert meta_mixed["mixedSources"] is True
    assert len(meta_mixed["sourceSegments"]) == 2
    assert {(s["sourceId"], s["granularity"]) for s in meta_mixed["sourceSegments"]} == {
        ("binance", "tick"),
        ("coinalyze", "periodic"),
    }

    df_same, meta_same = asyncio.run(market_inputs.read_window(
        _TwoPageMixedCtx(same_source=True),
        series,
        t0 * 1_000_000,
        t3 * 1_000_000,
    ))
    assert len(df_same) == 3
    assert meta_same["mixedSources"] is False


def test_perpetual_strategy_presets_use_canonical_okx_symbol() -> None:
    """Built-in perpetual presets must use canonical Market symbol 'okx:BTC/USDT:USDT', not legacy 'OKX:BTC-USDT-SWAP'."""
    from modules.quant.native.strategy_presets import PRESETS

    assert PRESETS["strategy_funding_carry"]["data"]["symbols"] == ["okx:BTC/USDT:USDT"]
    assert PRESETS["strategy_trade_flow_momentum"]["data"]["symbols"] == ["okx:BTC/USDT:USDT"]
