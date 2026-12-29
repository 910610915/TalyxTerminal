"""Comprehensive Quant Liquidations tests."""
from __future__ import annotations

import asyncio
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pytest
from talyx_sdk import ContractError

from modules.quant.backend import market_inputs as M
from modules.quant.backend.adapters.signal import SIGNAL_FIELDS, _check_formula_syntax
from modules.quant.backend.adapters.signal_fields import signal_field_specs
from modules.quant.backend.data_freeze import EXTRA_KINDS, FreezeService
from modules.quant.backend.freeze_extras import _infer_liq_close_ms, _spans_fully_cover_window
from modules.quant.backend.freeze_store import DataFreezeStore
from modules.quant.backend.market_precheck import precheck_object_run, reject_tick_liquidations
from modules.quant.backend.public_inputs import FreezeResearchBars
from modules.quant.backend.run_data_plan import build_run_data_plan, required_market_specs
from modules.quant.backend.signal_runs import _load_freeze_panel
from modules.quant.backend.strategy_capabilities import (
    SUPPORTED_MARKET_EXTRAS,
    build_strategy_capabilities,
)
from modules.quant.backend.strategy_inputs import load_market_data_from_freeze
from modules.quant.native import capabilities as CAP
from modules.quant.native.signal_engine.generators import SignalCodeData
from modules.quant.native.signal_engine.panel import (
    ALIGNED_EXTRA_FIELDS,
    LIQUIDATION_FIELDS,
    SignalPanel,
    align_causal_flow_matrix,
    attach_panel_extras,
)
from modules.quant.native.strategy_engine.context import StrategyContext
from modules.quant.native.strategy_engine.market_data import (
    _SHM_ARRAY_FIELDS,
    build_market_data,
    market_data_arrays,
    market_data_from_shared,
    market_data_meta,
)
from modules.quant.native.strategy_engine.sweep.walk_forward import slice_market_data
from modules.quant.native.strategy_engine.types import EngineConfig, InstrumentSpec
from modules.quant.quant_api.notebook import _InMemoryFreezeStore
from modules.quant.quant_api.research import ResearchData
from vocabulary.instruments import MarketInstrument

HOUR_MS = 3_600_000
FIFTEEN_MIN_MS = 900_000
BASE_MS = 1_704_067_200_000  # 2024-01-01T00:00:00Z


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


def _make_bars_df(
    inst: dict[str, Any],
    n_bars: int,
    *,
    start_ms: int = BASE_MS,
    step_ms: int = HOUR_MS,
) -> pd.DataFrame:
    rows = []
    for i in range(n_bars):
        o_ms = start_ms + i * step_ms
        c_ms = o_ms + step_ms
        day_s = pd.Timestamp(o_ms, unit="ms", tz="UTC").strftime("%Y-%m-%d")
        px = 40_000.0 + i * 100.0
        rows.append({
            "time": o_ms,
            "openAt": o_ms,
            "closeAt": c_ms,
            "knownAt": c_ms,
            "sessionDate": day_s,
            "label": o_ms,
            "instrumentId": inst["instrumentId"],
            "column": inst["column"],
            "open": px,
            "high": px + 50.0,
            "low": px - 50.0,
            "close": px + 10.0,
            "volume": 100.0,
            "turnover": px * 100.0,
            "mp": 1.0,
            "mv": 1.0,
        })
    return pd.DataFrame(rows)


def _make_24_7_calendar(start_ms: int, n_days: int = 3) -> dict[str, Any]:
    sessions: dict[str, list[int]] = {}
    for d in range(n_days):
        day_open = start_ms + d * 86_400_000
        day_s = pd.Timestamp(day_open, unit="ms", tz="UTC").strftime("%Y-%m-%d")
        sessions[day_s] = [day_open, day_open + 86_400_000]
    return {"timezone": "UTC", "dayStart": "00:00", "sessions": sessions, "breaks": {}}


def _iso(ms_val: int) -> str:
    return pd.Timestamp(ms_val, unit="ms", tz="UTC").isoformat().replace("+00:00", "Z")


def _coverage_item(
    inst: dict[str, Any],
    *,
    timeframe: str | None = None,
    source_id: str | None = None,
    local_start_ms: int | None = None,
    local_end_ms: int | None = None,
    available_periods: list[str] | None = None,
    available_earliest_ms: int | None = None,
    live: str = "none",
) -> dict[str, Any]:
    """Build a row conforming strictly to Market's real ``read_coverage`` wire contract (ISO clocks, no coveredSpans)."""
    local = None
    if local_start_ms is not None and local_end_ms is not None:
        local = {
            "range": {"start": _iso(local_start_ms), "end": _iso(local_end_ms), "unit": "ns", "bounds": "[)"},
            "rows": 10,
            "bytes": 1024,
            "gaps": [],
            "repaired": [],
        }
    return {
        "symbol": inst.get("displaySymbol") or inst.get("symbol") or inst["instrumentId"],
        "instrumentId": inst["instrumentId"],
        "data": "liquidations",
        "capability": "liquidations",
        "timeframe": timeframe,
        "source": {"sourceId": source_id, "name": source_id} if source_id else None,
        "local": local,
        "available": {
            "periods": list(available_periods or ()),
            "earliest": _iso(available_earliest_ms) if available_earliest_ms is not None else None,
            "live": live,
        },
        "status": "current" if local else "not_stored",
        "problem": None,
        "revision": 1,
        "publishDelay": None,
        "publishedThrough": _iso(BASE_MS + 24 * HOUR_MS),
    }


class _MockMarketCtx:
    """Minimal Market action mock conforming to Market's real CoverageItem & SeriesPage wire schemas."""

    def __init__(
        self,
        instruments: list[dict[str, Any]],
        *,
        bar_step_ms: int = HOUR_MS,
        n_bars: int = 6,
        liq_responses: dict[str, dict[str, Any]] | None = None,
        coverage_rows: list[dict[str, Any]] | None = None,
    ) -> None:
        self.instruments = instruments
        self.by_sym: dict[str, dict[str, Any]] = {}
        for inst in instruments:
            for k in (inst["instrumentId"], inst["symbol"], inst["column"]):
                self.by_sym[k] = inst
        self.bar_step_ms = bar_step_ms
        self.n_bars = n_bars
        self.liq_responses = liq_responses or {}
        self.coverage_rows = coverage_rows
        self.seen_series_requests: list[dict[str, Any]] = []
        self.seen_coverage_requests: list[dict[str, Any]] = []
        self.actions: dict[str, Any] = {
            "market.instruments.get": True,
            "market.calendar.sessions": True,
            "market.read_series": True,
        }
        if coverage_rows is not None:
            self.actions["market.read_coverage"] = True

    async def call(self, action: str, req: dict[str, Any]) -> dict[str, Any]:
        if action == "market.instruments.get":
            items = []
            for sym in req.get("symbols") or []:
                inst = self.by_sym.get(sym)
                if inst is None:
                    items.append({"status": "not_found", "symbol": sym})
                else:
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
                "calendarId": req["calendarId"],
                "timezone": "UTC",
                "dayStart": "00:00",
                "evidence": "verified",
                "sessions": days,
                "nextCursor": None,
            }

        if action == "market.read_coverage":
            self.seen_coverage_requests.append(dict(req))
            rows = self.coverage_rows or []
            if req.get("data"):
                rows = [r for r in rows if (r.get("data") or r.get("capability")) == req["data"]]
            if req.get("timeframe"):
                rows = [r for r in rows if r.get("timeframe") == req["timeframe"]]
            cols = list(rows[0].keys()) if rows else [
                "symbol", "instrumentId", "data", "capability", "timeframe", "source", "local", "available",
            ]
            return {
                "columns": [{"name": k} for k in cols],
                "rows": [[r.get(k) for k in cols] for r in rows],
                "nextCursor": None,
            }

        if action == "market.read_series":
            self.seen_series_requests.append(dict(req))
            series = req["series"]
            iid = req["instrumentId"]
            cap = series["capability"]
            if cap == "ohlcv":
                times = [_ns(BASE_MS + i * self.bar_step_ms) for i in range(self.n_bars)]
                closes = [_ns(BASE_MS + (i + 1) * self.bar_step_ms) for i in range(self.n_bars)]
                px = [str(40_000.0 + i * 100.0) for i in range(self.n_bars)]
                return {
                    "instrumentId": iid,
                    "seriesId": series["seriesId"],
                    "columns": {
                        "time": times,
                        "closeTime": closes,
                        "open": px,
                        "high": px,
                        "low": px,
                        "close": px,
                        "volume": ["100"] * self.n_bars,
                    },
                    "range": {"start": times[0], "end": str(int(times[-1]) + 1), "unit": "ns", "bounds": "[)"},
                    "gaps": [],
                    "hasMoreBefore": False,
                    "nextBefore": None,
                    "source": {"sourceId": "binance", "name": "Binance"},
                    "revision": 1,
                }
            if cap == "liquidations":
                resp = self.liq_responses.get(iid)
                if resp is None:
                    return {
                        "instrumentId": iid,
                        "seriesId": series["seriesId"],
                        "columns": {"time": [], "longUsd": [], "shortUsd": [], "count": []},
                        "range": None,
                        "gaps": [],
                        "hasMoreBefore": False,
                        "nextBefore": None,
                        "source": {"sourceId": "binance", "name": "Binance"},
                        "revision": 1,
                        "coveredSpans": [],
                        "tickCoveredSpans": [],
                    }
                return {
                    "instrumentId": iid,
                    "seriesId": series["seriesId"],
                    "gaps": [],
                    "hasMoreBefore": False,
                    "nextBefore": None,
                    "source": {"sourceId": "coinalyze", "name": "Coinalyze"},
                    "revision": 1,
                    **resp,
                }
        raise AssertionError(f"Unexpected action: {action} {req}")


# ── 1. Market inputs hardening: duplicate tick timestamps & ns->ms spans ──────

def test_market_inputs_window_page_allows_duplicate_tick_timestamps_and_converts_spans() -> None:
    t0 = BASE_MS * 1_000_000
    t1 = t0 + 1_000_000
    # Two tick liquidations sharing exact same nanosecond timestamp t0
    page = {
        "instrumentId": "perp1",
        "seriesId": "ser_tick_liq",
        "columns": {
            "time": [str(t0), str(t0), str(t1)],
            "price": ["40000", "40001", "40002"],
            "size": ["1", "2", "3"],
            "notionalUsd": ["40000", "80002", "120006"],
            "side": ["long", "short", "long"],
            "eventId": ["e1", "e2", "e3"],
        },
        "range": {"start": str(t0), "end": str(t1 + 1), "unit": "ns", "bounds": "[)"},
        "gaps": [],
        "hasMoreBefore": False,
        "nextBefore": None,
        "source": {"sourceId": "binance", "name": "Binance"},
        "revision": 1,
        # Include sub-ms boundaries to test conservative inner-containment rounding
        "coveredSpans": [
            {"start": str(BASE_MS * 1_000_000 + 1), "end": str((BASE_MS + HOUR_MS) * 1_000_000 - 1), "unit": "ns", "bounds": "[)"},
        ],
        "tickCoveredSpans": [
            _time_range_ns(BASE_MS, BASE_MS + HOUR_MS),
        ],
        "mixedSources": True,
        "sourceSegments": [
            {"start": _ns(BASE_MS), "end": _ns(BASE_MS + HOUR_MS), "sourceId": "binance", "granularity": "tick", "sourceTimeframe": None},
        ],
    }

    # Bar mode (allow_duplicate_times=False) still rejects duplicate timestamps
    with pytest.raises(ContractError) as exc_dup:
        M._window_page(page, t0, t1 + 10_000_000, allow_duplicate_times=False)
    assert exc_dup.value.code == "conflict"

    # Tick mode (allow_duplicate_times=True) accepts duplicate timestamps
    frame = M._window_page(page, t0, t1 + 10_000_000, allow_duplicate_times=True)
    assert len(frame) == 3

    # Truly out-of-order timestamps are ALWAYS rejected even with allow_duplicate_times=True
    bad_page = {**page, "columns": {**page["columns"], "time": [str(t1), str(t0), str(t1)]}}
    with pytest.raises(ContractError) as exc_ord:
        M._window_page(bad_page, t0, t1 + 10_000_000, allow_duplicate_times=True)
    assert exc_ord.value.code == "conflict"

    # read_window auto-enables allow_duplicate_times for tick liquidations & preserves ms spans
    class _TickCtx:
        async def call(self, action: str, req: dict[str, Any]) -> dict[str, Any]:
            assert action == "market.read_series"
            return page

    tick_series = {"instrumentId": "perp1", "seriesId": "ser_tick_liq", "capability": "liquidations", "timeframe": None}
    df, meta = asyncio.run(M.read_window(_TickCtx(), tick_series, t0, t1 + 10_000_000))
    assert len(df) == 3
    # Conservative inner rounding: start ceiled to BASE_MS + 1, end floored to BASE_MS + HOUR_MS - 1
    assert meta["coveredSpans"] == [[BASE_MS + 1, BASE_MS + HOUR_MS - 1]]
    assert meta["tickCoveredSpans"] == [[BASE_MS, BASE_MS + HOUR_MS]]
    assert meta["mixedSources"] is True
    assert meta["sourceSegments"][0]["sourceId"] == "binance"


# ── 2. Empty-row full-coverage Parquet freeze -> 0.0 (NOT NaN!) ──────────────

def test_empty_row_full_coverage_freeze_persists_parquet_and_aligns_to_zero(tmp_path: Path) -> None:
    assert "liquidations" in EXTRA_KINDS
    # Public input model accepts "liquidations"
    req_model = FreezeResearchBars(symbols=["binance:BTC/USDT:USDT"], timeframe="1h", start="2024-01-01", extras=["liquidations"])
    assert req_model.extras == ["liquidations"]

    inst = _perp_inst()
    iid = inst["instrumentId"]
    n_bars = 4
    full_span = _time_range_ns(BASE_MS, BASE_MS + n_bars * HOUR_MS)

    ctx = _MockMarketCtx(
        [inst],
        bar_step_ms=HOUR_MS,
        n_bars=n_bars,
        liq_responses={
            iid: {
                "columns": {"time": [], "longUsd": [], "shortUsd": [], "count": []},
                "range": None,
                "coveredSpans": [full_span],
                "tickCoveredSpans": [full_span],
            }
        },
    )
    store = DataFreezeStore(tmp_path / "freeze")
    svc = FreezeService(ctx, store, lists=None)
    res = asyncio.run(svc.freeze_bars(
        symbols=[inst["column"]],
        timeframe="1h",
        start="2024-01-01",
        end="2024-01-01",
        extras=["liquidations"],
        export=False,
    ))
    fid = res["freezeId"]

    # Confirm bar-aligned timeframe="1h" was requested (never raw ticks timeframe=None)
    liq_reqs = [r for r in ctx.seen_series_requests if r["series"]["capability"] == "liquidations"]
    assert len(liq_reqs) == 1
    assert liq_reqs[0]["series"]["timeframe"] == "1h"

    # Confirm Parquet sidecar exists on disk EVEN WHEN rows == []
    liq_parquet_path = store.freeze_dir(fid) / "liquidations.parquet"
    assert liq_parquet_path.is_file()
    tbl = pq.read_table(liq_parquet_path)
    assert tbl.num_rows == 0
    assert b"talyx.liquidations.meta" in (tbl.schema.metadata or {})

    # Load into SignalPanel via real _load_freeze_panel
    services = SimpleNamespace(freeze_store=store)
    panel = _load_freeze_panel(services, fid, adjustment="raw")
    for fname in LIQUIDATION_FIELDS:
        assert fname in panel.fields
        assert np.all(panel.fields[fname] == 0.0), f"Expected 0.0 (not NaN) for {fname} on quiet full-coverage bars"


# ── 3. Aggregator coveredSpans without tickCoveredSpans -> valid USD + NaN count ─

def test_aggregator_covered_without_tick_spans_yields_valid_usd_and_nan_count() -> None:
    inst = _perp_inst()
    iid = inst["instrumentId"]
    bars = _make_bars_df(inst, 4, step_ms=HOUR_MS)
    info = {"timeframe": "1h", "instruments": [inst], "calendars": {"24_7": _make_24_7_calendar(BASE_MS)}}
    panel = SignalPanel.from_bars(bars, info, adjustment="raw")

    # Bars 0, 1, 2 covered by aggregator (Coinalyze), bar 3 uncovered; NO tickCoveredSpans
    liq_extra = {
        "kind": "liquidations",
        "timeframe": "1h",
        "byInstrument": {
            iid: {
                "timeframe": "1h",
                "coveredSpans": [[BASE_MS, BASE_MS + 3 * HOUR_MS]],
                "tickCoveredSpans": [],
                "rows": [
                    {"openMs": BASE_MS, "closeMs": BASE_MS + HOUR_MS, "longUsd": 120_000.0, "shortUsd": 45_000.0, "count": None},
                    # Bar 1 intentionally quiet (no row) -> must be 0.0 USD, NaN count
                    {"openMs": BASE_MS + 2 * HOUR_MS, "closeMs": BASE_MS + 3 * HOUR_MS, "longUsd": 10_000.0, "shortUsd": 35_000.0, "count": 99.0},
                ],
            }
        },
    }
    attach_panel_extras(panel, {"liquidations": liq_extra})

    # Bar 0: active
    assert panel.fields["liq_long"][0, 0] == pytest.approx(120_000.0)
    assert panel.fields["liq_short"][0, 0] == pytest.approx(45_000.0)
    assert panel.fields["liq_total"][0, 0] == pytest.approx(165_000.0)
    assert panel.fields["liq_net"][0, 0] == pytest.approx(45_000.0 - 120_000.0)
    assert math.isnan(panel.fields["liq_count"][0, 0])

    # Bar 1: quiet inside coveredSpans -> 0.0 USD, strictly NaN count
    assert panel.fields["liq_long"][1, 0] == 0.0
    assert panel.fields["liq_short"][1, 0] == 0.0
    assert panel.fields["liq_total"][1, 0] == 0.0
    assert panel.fields["liq_net"][1, 0] == 0.0
    assert math.isnan(panel.fields["liq_count"][1, 0])

    # Bar 2: even if row carried a count, without tickCoveredSpans count stays strictly NaN
    assert panel.fields["liq_long"][2, 0] == pytest.approx(10_000.0)
    assert panel.fields["liq_short"][2, 0] == pytest.approx(35_000.0)
    assert panel.fields["liq_net"][2, 0] == pytest.approx(25_000.0)
    assert math.isnan(panel.fields["liq_count"][2, 0])

    # Bar 3: outside coveredSpans -> strictly NaN for all 5 fields
    for fname in LIQUIDATION_FIELDS:
        assert math.isnan(panel.fields[fname][3, 0])


# ── 4. Coarser 4h periodic bucket on 15m/1h bars -> strictly NaN (zero lookahead!) ─

@pytest.mark.parametrize("bar_tf,step_ms,n_bars", [("15m", FIFTEEN_MIN_MS, 16), ("1h", HOUR_MS, 4)])
def test_coarser_4h_bucket_never_leaks_onto_finer_bars(bar_tf: str, step_ms: int, n_bars: int) -> None:
    inst = _perp_inst()
    iid = inst["instrumentId"]
    bars = _make_bars_df(inst, n_bars, step_ms=step_ms)
    info = {"timeframe": bar_tf, "instruments": [inst], "calendars": {"24_7": _make_24_7_calendar(BASE_MS)}}
    panel = SignalPanel.from_bars(bars, info, adjustment="raw")

    # CoinGlass 4h bucket spanning [00:00, 04:00)
    four_h_ms = 4 * HOUR_MS
    liq_extra_4h = {
        "kind": "liquidations",
        "timeframe": "4h",
        "byInstrument": {
            iid: {
                "timeframe": "4h",
                "coveredSpans": [[BASE_MS, BASE_MS + four_h_ms]],
                "tickCoveredSpans": [],
                "rows": [
                    {"openMs": BASE_MS, "closeMs": BASE_MS + four_h_ms, "longUsd": 5_000_000.0, "shortUsd": 2_000_000.0, "count": None},
                ],
            }
        },
    }
    grids = align_causal_flow_matrix(liq_extra_4h, panel.bar_opens, panel.bar_closes, panel.columns, info)
    assert grids is not None
    for fname in LIQUIDATION_FIELDS:
        assert np.all(np.isnan(grids[fname])), f"4h bucket leaked or turned into 0.0 on {bar_tf} bars for {fname}!"

    # Also test when payload timeframe claims bar_tf, but a single row carries a 4h (openMs, closeMs) span
    liq_extra_misaligned_row = {
        "kind": "liquidations",
        "timeframe": bar_tf,
        "byInstrument": {
            iid: {
                "timeframe": bar_tf,
                "coveredSpans": [[BASE_MS, BASE_MS + four_h_ms]],
                "tickCoveredSpans": [],
                "rows": [
                    {"openMs": BASE_MS, "closeMs": BASE_MS + four_h_ms, "longUsd": 5_000_000.0, "shortUsd": 2_000_000.0, "count": None},
                ],
            }
        },
    }
    grids2 = align_causal_flow_matrix(liq_extra_misaligned_row, panel.bar_opens, panel.bar_closes, panel.columns, info)
    assert grids2 is not None
    for fname in LIQUIDATION_FIELDS:
        assert np.all(np.isnan(grids2[fname])), f"Straddling 4h row leaked onto {bar_tf} bars for {fname}!"


def test_finer_5m_buckets_aggregate_causally_into_1h_bars() -> None:
    inst = _perp_inst()
    iid = inst["instrumentId"]
    bars = _make_bars_df(inst, 2, step_ms=HOUR_MS)
    info = {"timeframe": "1h", "instruments": [inst], "calendars": {"24_7": _make_24_7_calendar(BASE_MS)}}
    panel = SignalPanel.from_bars(bars, info, adjustment="raw")

    five_m = 300_000
    liq_extra = {
        "kind": "liquidations",
        "timeframe": "5m",
        "byInstrument": {
            iid: {
                "timeframe": "5m",
                "coveredSpans": [[BASE_MS, BASE_MS + 2 * HOUR_MS]],
                "tickCoveredSpans": [[BASE_MS, BASE_MS + HOUR_MS]],
                "rows": [
                    {"openMs": BASE_MS, "closeMs": BASE_MS + five_m, "longUsd": 100.0, "shortUsd": 50.0, "count": 2.0},
                    {"openMs": BASE_MS + 5 * five_m, "closeMs": BASE_MS + 6 * five_m, "longUsd": 250.0, "shortUsd": 10.0, "count": 3.0},
                    # Bar 1: covered by coveredSpans only (not tickCoveredSpans)
                    {"openMs": BASE_MS + HOUR_MS, "closeMs": BASE_MS + HOUR_MS + five_m, "longUsd": 400.0, "shortUsd": 100.0, "count": 5.0},
                ],
            }
        },
    }
    grids = align_causal_flow_matrix(liq_extra, panel.bar_opens, panel.bar_closes, panel.columns, info)
    assert grids is not None
    assert grids["liq_long"][0, 0] == pytest.approx(350.0)
    assert grids["liq_short"][0, 0] == pytest.approx(60.0)
    assert grids["liq_total"][0, 0] == pytest.approx(410.0)
    assert grids["liq_net"][0, 0] == pytest.approx(-290.0)
    assert grids["liq_count"][0, 0] == pytest.approx(5.0)
    assert grids["liq_long"][1, 0] == pytest.approx(400.0)
    assert math.isnan(grids["liq_count"][1, 0])


# ── 5. SignalPanel.truncate(cut_len) filters by close_ms <= cutoff_ms & clips spans ─

def test_signal_panel_truncate_filters_by_close_ms_and_clips_both_spans() -> None:
    inst = _perp_inst()
    iid = inst["instrumentId"]
    bars = _make_bars_df(inst, 5, step_ms=HOUR_MS)
    info = {"timeframe": "1h", "instruments": [inst], "calendars": {"24_7": _make_24_7_calendar(BASE_MS)}}
    panel = SignalPanel.from_bars(bars, info, adjustment="raw")

    # Cutoff at bar index 2 (cut_len=2 => bars 0, 1; cutoff_ms = BASE_MS + 2*HOUR_MS)
    cutoff_ms = BASE_MS + 2 * HOUR_MS
    # 5a. Row with openMs < cutoff_ms < closeMs is filtered out by close_ms <= cutoff_ms (NOT open_ms)
    liq_extra_straddle = {
        "kind": "liquidations",
        "timeframe": "1h",
        "byInstrument": {
            iid: {
                "timeframe": "1h",
                "coveredSpans": [[BASE_MS, BASE_MS + 5 * HOUR_MS], [BASE_MS + 6 * HOUR_MS, BASE_MS + 8 * HOUR_MS]],
                "tickCoveredSpans": [[BASE_MS, BASE_MS + 4 * HOUR_MS]],
                "rows": [
                    {"openMs": BASE_MS, "closeMs": BASE_MS + HOUR_MS, "longUsd": 100.0, "shortUsd": 20.0, "count": 1.0},
                    {"openMs": BASE_MS + HOUR_MS, "closeMs": cutoff_ms, "longUsd": 200.0, "shortUsd": 50.0, "count": 2.0},
                    # Row starts BEFORE cutoff_ms but closes AFTER cutoff_ms -> MUST be filtered out!
                    {"openMs": cutoff_ms - 60_000, "closeMs": cutoff_ms + 60_000, "longUsd": 999_999.0, "shortUsd": 0.0, "count": 99.0},
                    {"openMs": cutoff_ms, "closeMs": cutoff_ms + HOUR_MS, "longUsd": 300.0, "shortUsd": 10.0, "count": 3.0},
                ],
            }
        },
    }
    attach_panel_extras(panel, {"liquidations": liq_extra_straddle})

    trunc = panel.truncate(2)
    raw_liq = trunc.raw_extras["liquidations"]["byInstrument"][iid]
    assert len(raw_liq["rows"]) == 2
    assert all(r["closeMs"] <= cutoff_ms for r in raw_liq["rows"])
    assert raw_liq["coveredSpans"] == [[BASE_MS, cutoff_ms]]
    assert raw_liq["tickCoveredSpans"] == [[BASE_MS, cutoff_ms]]

    # 5b. For bar-aligned rows, re-aligning truncated raw_extras matches full panel prefix bit-for-bit (zero lookahead)
    panel_clean = SignalPanel.from_bars(bars, info, adjustment="raw")
    liq_extra_clean = {
        "kind": "liquidations",
        "timeframe": "1h",
        "byInstrument": {
            iid: {
                "timeframe": "1h",
                "coveredSpans": [[BASE_MS, BASE_MS + 5 * HOUR_MS]],
                "tickCoveredSpans": [[BASE_MS, BASE_MS + 4 * HOUR_MS]],
                "rows": [
                    {"openMs": BASE_MS, "closeMs": BASE_MS + HOUR_MS, "longUsd": 100.0, "shortUsd": 20.0, "count": 1.0},
                    {"openMs": BASE_MS + HOUR_MS, "closeMs": cutoff_ms, "longUsd": 200.0, "shortUsd": 50.0, "count": 2.0},
                    {"openMs": cutoff_ms, "closeMs": cutoff_ms + HOUR_MS, "longUsd": 300.0, "shortUsd": 10.0, "count": 3.0},
                ],
            }
        },
    }
    attach_panel_extras(panel_clean, {"liquidations": liq_extra_clean})
    trunc_clean = panel_clean.truncate(2)
    realigned = align_causal_flow_matrix(trunc_clean.raw_extras["liquidations"], trunc_clean.bar_opens, trunc_clean.bar_closes, trunc_clean.columns, info)
    assert realigned is not None
    for fname in LIQUIDATION_FIELDS:
        np.testing.assert_allclose(realigned[fname], trunc_clean.fields[fname], equal_nan=True)


# ── 6. Signal fields registration, formula syntax & market gating ─────────────

def test_signal_fields_formula_syntax_and_perp_gating() -> None:
    for fname in LIQUIDATION_FIELDS:
        assert fname in ALIGNED_EXTRA_FIELDS
        assert f"${fname}" in SIGNAL_FIELDS
        assert _check_formula_syntax(f"CSRank(${fname})")["valid"] is True
        assert hasattr(SignalCodeData, fname)

    # required_signal_extras auto-adds "liquidations" for formula & code on CRYPTO_PERP
    assert "liquidations" in CAP.required_signal_extras({"mode": "formula", "formula": "CSRank($liq_net / ($liq_total + 1))"})
    assert "liquidations" in CAP.required_signal_extras({"mode": "code"}, code_text="def compute(data): return data.liq_long")
    assert "liquidations" in CAP.required_signal_extras({"mode": "code"}, code_text="def compute(data): return data.extra('liquidations')")

    us_cap = CAP.classify_instrument({"symbol": "US:AAPL", "venueId": "US", "assetClass": "equity", "marketType": "spot"})
    assert "liquidations" not in CAP.required_signal_extras(
        {"mode": "formula", "formula": "$liq_long"}, capabilities=[us_cap]
    )
    issues = CAP.check_formula_capabilities("$liq_long - $liq_short", [us_cap])
    assert any(iss["code"] == "unsupported_perpetual_field" for iss in issues)

    # signal_field_specs strictly gates all 5 fields on CRYPTO_PERP
    perp_names = {s["name"] for s in signal_field_specs(markets=["CRYPTO_PERP"])}
    us_names = {s["name"] for s in signal_field_specs(markets=["US"])}
    fx_names = {s["name"] for s in signal_field_specs(markets=["FX"])}
    for fname in LIQUIDATION_FIELDS:
        assert f"${fname}" in perp_names
        assert f"${fname}" not in us_names
        assert f"${fname}" not in fx_names


# ── 7. Precheck & Freeze coverage blocking + pure-tick / intrabar-tick block ─

def test_precheck_blocks_tick_modes_and_empty_universe_coverage_while_allowing_partial(tmp_path: Path) -> None:
    inst_a = _perp_inst("BTC/USDT:USDT")
    inst_b = _perp_inst("ETH/USDT:USDT")
    iid_a, iid_b = inst_a["instrumentId"], inst_b["instrumentId"]

    # 7a. Pure-tick & intrabar-tick modes explicitly blocked when liquidations extra requested
    for bad_run in (
        {"eventMode": "quotes"},
        {"eventMode": "trades"},
        {"eventMode": "bars", "intrabar": "tick", "tickKind": "quotes"},
        {"eventMode": "bars", "intrabar": "tick", "tickKind": "trades"},
    ):
        with pytest.raises(ContractError) as exc_tick:
            reject_tick_liquidations({"extras": ["liquidations"]}, bad_run)
        assert exc_tick.value.code == "unsupported"
        assert exc_tick.value.details["code"] == "liquidations_unsupported_in_tick_mode"

    # Bar OHLC and bar magnifier modes are allowed
    reject_tick_liquidations({"extras": ["liquidations"]}, {"eventMode": "bars", "intrabar": "ohlc"})
    reject_tick_liquidations({"extras": ["liquidations"]}, {"eventMode": "bars", "intrabar": "magnifier"})

    # run_data_plan omits periodic liquidations from required_market_specs so tick-recorded-only universes
    # never trigger spurious estimate_fetch failures (liquidations coverage is validated by _precheck_liquidations_coverage).
    plan = build_run_data_plan(
        data_cfg={"symbols": [inst_a["column"]], "timeframe": "1h", "start": "2024-01-01", "extras": ["liquidations"]},
        run_cfg={"eventMode": "bars"},
        object_kind="strategy",
        instruments=[inst_a],
    )
    reqs = required_market_specs(plan)
    all_specs = [spec for r in reqs for spec in r.get("data") or []]
    assert not any(spec.get("kind") == "liquidations" for spec in all_specs)

    # 7b. precheck_object_run blocks pure-tick strategy before run admission
    obj_tick = {
        "kind": "strategy",
        "settings": {
            "data": {"symbols": [inst_a["column"]], "timeframe": "1h", "start": "2024-01-01", "extras": ["liquidations"]},
            "run": {"eventMode": "trades"},
        },
    }
    with pytest.raises(ContractError) as exc_pre_tick:
        asyncio.run(precheck_object_run(obj_tick, {}, SimpleNamespace(ctx=None, freeze=None), None))
    assert exc_pre_tick.value.details["code"] == "liquidations_unsupported_in_tick_mode"

    # 7c. Empty coverage across entire universe blocks in precheck_object_run (using real CoverageItem wire schema)
    empty_cov_ctx = _MockMarketCtx(
        [inst_a, inst_b],
        coverage_rows=[
            _coverage_item(inst_a, timeframe=None, source_id=None),
            _coverage_item(inst_b, timeframe=None, source_id=None),
        ],
    )
    obj_bar = {
        "kind": "signal",
        "settings": {
            "mode": "formula",
            "formula": "$liq_long",
            "data": {"symbols": [inst_a["column"], inst_b["column"]], "timeframe": "1h", "start": "2024-01-01", "end": "2024-01-01", "extras": ["liquidations"]},
            "run": {},
        },
    }
    with pytest.raises(ContractError) as exc_empty_pre:
        asyncio.run(precheck_object_run(obj_bar, {}, SimpleNamespace(ctx=empty_cov_ctx, freeze=None, lists=None), None))
    assert exc_empty_pre.value.code == "no_data"
    assert exc_empty_pre.value.details["code"] == "liquidations_no_coverage"
    # Precheck MUST omit timeframe in read_coverage so tick & finer periodic rows are returned
    assert empty_cov_ctx.seen_coverage_requests
    assert "timeframe" not in empty_cov_ctx.seen_coverage_requests[0]
    # And MUST probe read_series(limit=1, fill="none") to check quiet exchange_spans before rejecting
    assert any(
        r["series"]["capability"] == "liquidations" and r.get("fill") == "none" and r.get("limit") == 1
        for r in empty_cov_ctx.seen_series_requests
    )

    # 7d. Partial coverage proceeds in precheck with partial flag + human-readable symbol warning (ZERO raw vi1_ IDs!)
    partial_cov_ctx = _MockMarketCtx(
        [inst_a, inst_b],
        bar_step_ms=HOUR_MS,
        n_bars=4,
        coverage_rows=[
            # Tick-level local coverage for inst_a (timeframe=None, ISO local.range), nothing for inst_b
            _coverage_item(inst_a, timeframe=None, source_id="binance", local_start_ms=BASE_MS, local_end_ms=BASE_MS + 2 * HOUR_MS),
            _coverage_item(inst_b, timeframe=None, source_id=None),
        ],
        liq_responses={
            iid_a: {
                "columns": {"time": [_ns(BASE_MS)], "longUsd": ["5000"], "shortUsd": ["1000"], "count": [None]},
                "range": {"start": _ns(BASE_MS), "end": str(int(_ns(BASE_MS)) + 1), "unit": "ns", "bounds": "[)"},
                "coveredSpans": [_time_range_ns(BASE_MS, BASE_MS + 2 * HOUR_MS)],
                "tickCoveredSpans": [],
            },
            iid_b: {
                "columns": {"time": [], "longUsd": [], "shortUsd": [], "count": []},
                "range": None,
                "coveredSpans": [],
                "tickCoveredSpans": [],
            },
        },
    )
    pre_res = asyncio.run(precheck_object_run(obj_bar, {}, SimpleNamespace(ctx=partial_cov_ctx, freeze=None, lists=None), None))
    assert pre_res["liquidationsPartialCoverage"] is True
    warning_text = pre_res.get("liquidationsWarning") or ""
    assert warning_text
    assert "vi1_" not in warning_text
    assert "BTC/USDT:USDT" in warning_text or "ETH/USDT:USDT" in warning_text

    store = DataFreezeStore(tmp_path / "freeze_partial")
    svc = FreezeService(partial_cov_ctx, store, lists=None)
    frz = asyncio.run(svc.freeze_bars(
        symbols=[inst_a["column"], inst_b["column"]],
        timeframe="1h",
        start="2024-01-01",
        end="2024-01-01",
        extras=["liquidations"],
        export=False,
    ))
    panel = _load_freeze_panel(SimpleNamespace(freeze_store=store), frz["freezeId"], adjustment="raw")
    # Partial coverage warning persisted in info
    assert any(w.get("code") == "liquidations_partial_coverage" for w in (panel.info.get("warnings") or []))
    # inst_a bars 0..1 covered, bars 2..3 NaN; inst_b all NaN
    col_by_iid = {item["instrumentId"]: panel.columns.index(item["column"]) for item in panel.info["instruments"]}
    col_a = col_by_iid[iid_a]
    col_b = col_by_iid[iid_b]
    assert panel.fields["liq_long"][0, col_a] == pytest.approx(5000.0)
    assert panel.fields["liq_long"][1, col_a] == 0.0
    assert math.isnan(panel.fields["liq_long"][2, col_a])
    assert np.all(np.isnan(panel.fields["liq_long"][:, col_b]))

    # 7e. Freeze also blocks when entire universe has empty coveredSpans
    empty_freeze_ctx = _MockMarketCtx([inst_a], bar_step_ms=HOUR_MS, n_bars=4, liq_responses={})
    svc_empty = FreezeService(empty_freeze_ctx, DataFreezeStore(tmp_path / "freeze_empty"), lists=None)
    with pytest.raises(ContractError) as exc_frz_empty:
        asyncio.run(svc_empty.freeze_bars(
            symbols=[inst_a["column"]],
            timeframe="1h",
            start="2024-01-01",
            end="2024-01-01",
            extras=["liquidations"],
            export=False,
        ))
    assert exc_frz_empty.value.code == "no_data"
    assert exc_frz_empty.value.details["code"] == "liquidations_no_coverage"


# ── 8. Strategy MarketData SHM, slice_market_data & ctx.liquidations(window) ─

def test_strategy_market_data_shm_slicing_and_causal_window_context() -> None:
    assert "liquidations" in SUPPORTED_MARKET_EXTRAS
    for fname in LIQUIDATION_FIELDS:
        assert fname in _SHM_ARRAY_FIELDS

    perp_caps = build_strategy_capabilities([_perp_inst()])
    assert perp_caps["derivatives"]["liquidations"] is True
    us_caps = build_strategy_capabilities([{"symbol": "US:AAPL", "venueId": "US", "assetClass": "equity", "marketType": "spot"}])
    assert us_caps["derivatives"]["liquidations"] is False

    spec = InstrumentSpec(symbol="binance:BTC/USDT:USDT", instrument_id="perp1", market="CRYPTO_PERP", currency="USDT")
    n = 5
    o_ns = np.array([(BASE_MS + i * HOUR_MS) * 1_000_000 for i in range(n)], dtype=np.int64)
    c_ns = o_ns + HOUR_MS * 1_000_000
    px = np.full((n, 1), 40_000.0, dtype=np.float64)
    vol = np.full((n, 1), 10.0, dtype=np.float64)

    # Bars: 0=covered(100,40,cnt=2), 1=covered(0,0,cnt=0), 2=covered(250,50,cnt=3), 3=UNCOVERED(NaN), 4=covered(500,100,cnt=NaN)
    l_long = np.array([[100.0], [0.0], [250.0], [np.nan], [500.0]], dtype=np.float64)
    l_short = np.array([[40.0], [0.0], [50.0], [np.nan], [100.0]], dtype=np.float64)
    l_total = l_long + l_short
    l_net = l_short - l_long
    l_count = np.array([[2.0], [0.0], [3.0], [np.nan], [np.nan]], dtype=np.float64)

    md = build_market_data(
        specs=[spec],
        open_times_ns=o_ns,
        close_times_ns=c_ns,
        raw_open=px,
        raw_high=px,
        raw_low=px,
        raw_close=px,
        raw_volume=vol,
        liq_long=l_long,
        liq_short=l_short,
        liq_total=l_total,
        liq_net=l_net,
        liq_count=l_count,
    )

    # Zero-copy shared-memory round-trip preserves all 5 liquidation arrays
    shm_arrays = market_data_arrays(md)
    shm_meta = market_data_meta(md)
    rebuilt = market_data_from_shared(shm_meta, shm_arrays)
    for fname in LIQUIDATION_FIELDS:
        assert fname in shm_arrays
        np.testing.assert_allclose(getattr(rebuilt, fname), getattr(md, fname), equal_nan=True)

    # Walk-forward slice_market_data slices all 5 arrays
    sliced = slice_market_data(rebuilt, 1, 4)
    assert sliced.liq_long is not None and sliced.liq_long.shape == (3, 1)
    np.testing.assert_allclose(sliced.liq_long, l_long[1:4], equal_nan=True)

    # StrategyContext causal window semantics
    stub_engine = SimpleNamespace(
        data=rebuilt,
        specs=[spec],
        symbol_to_idx={spec.symbol: 0, spec.instrument_id: 0},
        extra_series={},
        signals_tables={},
        config=EngineConfig(),
        current_bar=0,
        visible_bar=0,
        event_ns=int(c_ns[0]),
        is_warmup=False,
    )
    ctx = StrategyContext(stub_engine, {})  # type: ignore[arg-type]

    # Bar 0 with window=1: covered
    w1_b0 = ctx.liquidations(spec.symbol, window=1)
    assert w1_b0 is not None
    assert w1_b0 == {
        "long_usd": 100.0,
        "short_usd": 40.0,
        "total_usd": 140.0,
        "net_usd": -60.0,
        "count": 2.0,
        "covered_bars": 1,
        "window_bars": 1,
    }
    assert ctx.liq_long(spec.symbol) == pytest.approx(100.0)
    assert ctx.liq_short(spec.symbol) == pytest.approx(40.0)

    # Bar 0 with window=3: fewer than 3 bars elapsed -> NaN totals, covered_bars=1 < 3
    w3_b0 = ctx.liquidations(spec.symbol, window=3)
    assert w3_b0 is not None
    assert w3_b0["covered_bars"] == 1
    assert w3_b0["window_bars"] == 3
    assert math.isnan(w3_b0["long_usd"])
    assert math.isnan(ctx.liq_long(spec.symbol, window=3))

    # Bar 2 with window=3: all 3 bars [0, 1, 2] covered -> exact sums
    stub_engine.current_bar = stub_engine.visible_bar = 2
    w3_b2 = ctx.liquidations(spec.symbol, window=3)
    assert w3_b2 is not None
    assert w3_b2["covered_bars"] == 3
    assert w3_b2["window_bars"] == 3
    assert w3_b2["long_usd"] == pytest.approx(350.0)
    assert w3_b2["short_usd"] == pytest.approx(90.0)
    assert w3_b2["total_usd"] == pytest.approx(440.0)
    assert w3_b2["net_usd"] == pytest.approx(-260.0)
    assert w3_b2["count"] == pytest.approx(5.0)
    assert ctx.liq_long(spec.symbol, window=3) == pytest.approx(350.0)
    assert ctx.liq_short(spec.symbol, window=3) == pytest.approx(90.0)

    # Bar 4 with window=3: bars [2, 3(NaN), 4] -> STRICT NaN totals, covered_bars=2 < 3!
    stub_engine.current_bar = stub_engine.visible_bar = 4
    w3_b4 = ctx.liquidations(spec.symbol, window=3)
    assert w3_b4 is not None
    assert w3_b4["covered_bars"] == 2
    assert w3_b4["window_bars"] == 3
    for k in ("long_usd", "short_usd", "total_usd", "net_usd", "count"):
        assert math.isnan(w3_b4[k]), f"Partial window MUST return NaN for {k}, never silently sum!"
    assert math.isnan(ctx.liq_long(spec.symbol, window=3))
    assert math.isnan(ctx.liq_short(spec.symbol, window=3))

    # Bar 4 with window=1: covered USD, NaN count (aggregator-like bar)
    w1_b4 = ctx.liquidations(spec.symbol, window=1)
    assert w1_b4 is not None
    assert w1_b4["long_usd"] == pytest.approx(500.0)
    assert w1_b4["short_usd"] == pytest.approx(100.0)
    assert math.isnan(w1_b4["count"])
    assert w1_b4["covered_bars"] == 1


# ── 9. Notebook ResearchData properties & q.backtest in-process flow ─────────

def test_notebook_research_data_properties_and_inprocess_strategy_flow(tmp_path: Path) -> None:
    inst = _perp_inst()
    iid = inst["instrumentId"]
    n_bars = 3
    full_span = _time_range_ns(BASE_MS, BASE_MS + n_bars * HOUR_MS)

    ctx = _MockMarketCtx(
        [inst],
        bar_step_ms=HOUR_MS,
        n_bars=n_bars,
        liq_responses={
            iid: {
                "columns": {
                    "time": [_ns(BASE_MS), _ns(BASE_MS + 2 * HOUR_MS)],
                    "longUsd": ["10000", "20000"],
                    "shortUsd": ["3000", "50000"],
                    "count": ["4", "7"],
                },
                "range": {"start": _ns(BASE_MS), "end": str(int(_ns(BASE_MS + 2 * HOUR_MS)) + 1), "unit": "ns", "bounds": "[)"},
                "coveredSpans": [full_span],
                "tickCoveredSpans": [full_span],
            }
        },
    )
    store = DataFreezeStore(tmp_path / "nb_freeze")
    svc = FreezeService(ctx, store, lists=None)
    frz = asyncio.run(svc.freeze_bars(
        symbols=[inst["column"]],
        timeframe="1h",
        start="2024-01-01",
        end="2024-01-01",
        extras=["liquidations"],
        export=False,
    ))
    fid = frz["freezeId"]
    bars_df, info = store.read_bars(fid)
    liq_tbl = store.read_extra_table(fid, "liquidations")
    assert liq_tbl is not None

    # Construct ResearchData identically to q.data(..., extras=["liquidations"])
    rd = ResearchData(
        bars_df,
        info,
        extras={"__table__:liquidations": liq_tbl, "liquidations": liq_tbl.to_pandas()},
        adjustment="raw",
    )
    assert list(rd.liq_long.iloc[:, 0]) == [pytest.approx(10_000.0), pytest.approx(0.0), pytest.approx(20_000.0)]
    assert list(rd.liq_short.iloc[:, 0]) == [pytest.approx(3_000.0), pytest.approx(0.0), pytest.approx(50_000.0)]
    assert list(rd.liq_total.iloc[:, 0]) == [pytest.approx(13_000.0), pytest.approx(0.0), pytest.approx(70_000.0)]
    assert list(rd.liq_net.iloc[:, 0]) == [pytest.approx(-7_000.0), pytest.approx(0.0), pytest.approx(30_000.0)]
    assert list(rd.liq_count.iloc[:, 0]) == [pytest.approx(4.0), pytest.approx(0.0), pytest.approx(7.0)]

    # Verify _InMemoryFreezeStore + load_market_data_from_freeze (used by q.backtest) flows liquidations cleanly
    mem_store = _InMemoryFreezeStore(bars_df, info, rd._extras)
    md, _cfg, _info = load_market_data_from_freeze(mem_store, "inprocess", {"exchange": {"liquidation": False}}, adjustment="raw")
    assert md.liq_long is not None
    assert md.liq_short is not None
    assert md.liq_count is not None
    np.testing.assert_allclose(md.liq_long[:, 0], [10_000.0, 0.0, 20_000.0])
    np.testing.assert_allclose(md.liq_net[:, 0], [-7_000.0, 0.0, 30_000.0])
    np.testing.assert_allclose(md.liq_count[:, 0], [4.0, 0.0, 7.0])


# ── 10. Gate 2 Q1 / Q2 / P2 #8 regressions ──────────────────────────────────

def test_precheck_real_coverage_contract_coinglass_hobbyist_iso_earliest_and_exchange_spans() -> None:
    inst = _perp_inst("BTC/USDT:USDT")
    iid = inst["instrumentId"]
    obj_15m = {
        "kind": "signal",
        "settings": {
            "mode": "formula",
            "formula": "$liq_long",
            "data": {"symbols": [inst["column"]], "timeframe": "15m", "start": "2024-01-01", "end": "2024-01-01", "extras": ["liquidations"]},
            "run": {},
        },
    }

    # 10a. CoinGlass Hobbyist 4h-only MUST be rejected on a 15m run (even with ISO earliest before start!)
    hobbyist_ctx = _MockMarketCtx(
        [inst],
        coverage_rows=[
            _coverage_item(
                inst,
                timeframe="4h",
                source_id="coinglass",
                available_periods=["4h", "1d"],
                available_earliest_ms=BASE_MS - 30 * 86_400_000,
            ),
        ],
    )
    with pytest.raises(ContractError) as exc_hobby:
        asyncio.run(precheck_object_run(obj_15m, {}, SimpleNamespace(ctx=hobbyist_ctx, freeze=None, lists=None), None))
    assert exc_hobby.value.code == "no_data"
    assert exc_hobby.value.details["code"] == "liquidations_no_coverage"

    # 10b. Finer dividing periodic (5m) with ISO-8601 available.earliest before start -> FULL coverage (no partial warning)
    coinalyze_full_ctx = _MockMarketCtx(
        [inst],
        coverage_rows=[
            _coverage_item(
                inst,
                timeframe="5m",
                source_id="coinalyze",
                available_periods=["5m", "15m", "1h"],
                available_earliest_ms=BASE_MS - 7 * 86_400_000,
            ),
        ],
    )
    res_full = asyncio.run(precheck_object_run(obj_15m, {}, SimpleNamespace(ctx=coinalyze_full_ctx, freeze=None, lists=None), None))
    assert res_full["liquidationsPartialCoverage"] is False

    # 10c. ISO-8601 available.earliest in the middle of the window -> partial coverage (NEVER crashes on int()!)
    mid_day_ms = BASE_MS + 12 * HOUR_MS
    coinalyze_mid_ctx = _MockMarketCtx(
        [inst],
        coverage_rows=[
            _coverage_item(
                inst,
                timeframe="15m",
                source_id="coinalyze",
                available_periods=["15m"],
                available_earliest_ms=mid_day_ms,
            ),
        ],
    )
    res_mid = asyncio.run(precheck_object_run(obj_15m, {}, SimpleNamespace(ctx=coinalyze_mid_ctx, freeze=None, lists=None), None))
    assert res_mid["liquidationsPartialCoverage"] is True
    assert "vi1_" not in res_mid["liquidationsWarning"]
    assert "BTC/USDT:USDT" in res_mid["liquidationsWarning"]

    # 10d. ISO-8601 available.earliest AFTER window end -> rejected as no_data
    future_ctx = _MockMarketCtx(
        [inst],
        coverage_rows=[
            _coverage_item(
                inst,
                timeframe="15m",
                source_id="coinalyze",
                available_periods=["15m"],
                available_earliest_ms=BASE_MS + 5 * 86_400_000,
            ),
        ],
    )
    with pytest.raises(ContractError) as exc_future:
        asyncio.run(precheck_object_run(obj_15m, {}, SimpleNamespace(ctx=future_ctx, freeze=None, lists=None), None))
    assert exc_future.value.code == "no_data"

    # 10e. Quiet exchange-wide recording (local=None, source=None in read_coverage) ->
    #      probe read_series(limit=1, fill="none") picks up exchange_spans in coveredSpans!
    bars_15m_row = {
        **_coverage_item(inst, timeframe="15m", source_id="binance", local_start_ms=BASE_MS, local_end_ms=BASE_MS + 24 * HOUR_MS),
        "data": "bars",
        "capability": "ohlcv",
    }
    bars_1h_row = {
        **_coverage_item(inst, timeframe="1h", source_id="binance", local_start_ms=BASE_MS, local_end_ms=BASE_MS + 24 * HOUR_MS),
        "data": "bars",
        "capability": "ohlcv",
    }
    quiet_span_ctx = _MockMarketCtx(
        [inst],
        coverage_rows=[bars_15m_row, bars_1h_row, _coverage_item(inst, timeframe=None, source_id=None)],
        liq_responses={
            iid: {
                "columns": {"time": [], "longUsd": [], "shortUsd": [], "count": []},
                "range": None,
                "coveredSpans": [_time_range_ns(BASE_MS, BASE_MS + 24 * HOUR_MS)],
                "tickCoveredSpans": [_time_range_ns(BASE_MS, BASE_MS + 24 * HOUR_MS)],
            }
        },
    )
    res_quiet = asyncio.run(precheck_object_run(obj_15m, {"cacheOnly": True}, SimpleNamespace(ctx=quiet_span_ctx, freeze=None, lists=None), None))
    assert res_quiet["liquidationsPartialCoverage"] is False
    assert any(
        r["series"]["capability"] == "liquidations" and r.get("fill") == "none" and r.get("limit") == 1
        for r in quiet_span_ctx.seen_series_requests
    )

    # 10f. Gate 2 R2 #2: Full recording [T0, T0+24h] with >=2 liquidation bars concentrated in [T0+4h, T0+16h]:
    #      read_coverage returns local.range=[T0+4h, T0+16h+15m]; Market end+limit=1 clips coveredSpans to silent head
    #      [T0, T0+4h+15m]; precheck MUST follow up with before+limit=1 (no end) to recover silent tail [T0+16h, T0+24h]!
    t_b1 = BASE_MS + 4 * HOUR_MS
    t_b2 = BASE_MS + 16 * HOUR_MS
    t_end = BASE_MS + 24 * HOUR_MS

    class _ClippingMarketCtx(_MockMarketCtx):
        async def call(self, action: str, payload: dict[str, Any]):
            if action == "market.read_series" and payload["series"]["capability"] == "liquidations":
                self.seen_series_requests.append(payload)
                if payload.get("end") is not None:
                    return {
                        "columns": {"time": [_ns(t_b1)], "longUsd": ["1000"], "shortUsd": ["0"], "count": ["1"]},
                        "coveredSpans": [_time_range_ns(BASE_MS, t_b1 + FIFTEEN_MIN_MS)],
                    }
                if payload.get("before") is not None:
                    return {
                        "columns": {"time": [_ns(t_b2)], "longUsd": ["2000"], "shortUsd": ["0"], "count": ["1"]},
                        "coveredSpans": [_time_range_ns(t_b2, t_end)],
                    }
            return await super().call(action, payload)

    clip_ctx = _ClippingMarketCtx(
        [inst],
        coverage_rows=[
            bars_15m_row,
            bars_1h_row,
            _coverage_item(inst, timeframe=None, source_id="binance", local_start_ms=t_b1, local_end_ms=t_b2 + FIFTEEN_MIN_MS),
        ],
    )
    res_clip = asyncio.run(precheck_object_run(obj_15m, {"cacheOnly": True}, SimpleNamespace(ctx=clip_ctx, freeze=None, lists=None), None))
    assert res_clip["liquidationsPartialCoverage"] is False
    assert any(r.get("end") is not None and r.get("limit") == 1 for r in clip_ctx.seen_series_requests)
    assert any(r.get("before") is not None and "end" not in r and r.get("limit") == 1 for r in clip_ctx.seen_series_requests)


def test_infer_liq_close_ms_preserves_rollup_duration_and_spans_fully_cover_open_ended_window(tmp_path: Path) -> None:
    # Q2: Tier-2 fine-to-coarse rollup (5m segment rolled into 1h bar) MUST NOT shrink closeMs below 1h!
    segs_fine = [{"startMs": BASE_MS, "endMs": BASE_MS + 6 * HOUR_MS, "sourceId": "gate", "sourceTimeframe": "5m"}]
    assert _infer_liq_close_ms({}, BASE_MS, HOUR_MS, segs_fine) == BASE_MS + HOUR_MS

    # Coarser segment (4h segment on 15m bar) MUST expand closeMs to 4h so align_causal_flow_matrix rejects it!
    segs_coarse = [{"startMs": BASE_MS, "endMs": BASE_MS + 8 * HOUR_MS, "sourceId": "coinglass", "sourceTimeframe": "4h"}]
    assert _infer_liq_close_ms({}, BASE_MS, FIFTEEN_MIN_MS, segs_coarse) == BASE_MS + 4 * HOUR_MS

    # P2 #8: _spans_fully_cover_window with win_end_ms=None compares against fallback_end_ms (bars' max closeAt)
    assert _spans_fully_cover_window([[BASE_MS, BASE_MS + HOUR_MS]], BASE_MS, None, fallback_end_ms=BASE_MS + 4 * HOUR_MS) is False
    assert _spans_fully_cover_window([[BASE_MS, BASE_MS + 4 * HOUR_MS]], BASE_MS, None, fallback_end_ms=BASE_MS + 4 * HOUR_MS) is True

    # End-to-end open-ended freeze (end=None): span covering only bar 0 of 4 bars MUST emit partial coverage warning!
    inst = _perp_inst()
    iid = inst["instrumentId"]
    ctx = _MockMarketCtx(
        [inst],
        bar_step_ms=HOUR_MS,
        n_bars=4,
        liq_responses={
            iid: {
                "columns": {"time": [_ns(BASE_MS)], "longUsd": ["1000"], "shortUsd": ["500"], "count": [None]},
                "range": {"start": _ns(BASE_MS), "end": str(int(_ns(BASE_MS)) + 1), "unit": "ns", "bounds": "[)"},
                "coveredSpans": [_time_range_ns(BASE_MS, BASE_MS + HOUR_MS)],
                "tickCoveredSpans": [],
            }
        },
    )
    store = DataFreezeStore(tmp_path / "open_ended")
    svc = FreezeService(ctx, store, lists=None)
    frz = asyncio.run(svc.freeze_bars(
        symbols=[inst["column"]],
        timeframe="1h",
        start="2024-01-01",
        end=None,
        extras=["liquidations"],
        export=False,
    ))
    _, info = store.read_bars(frz["freezeId"])
    assert any(w.get("code") == "liquidations_partial_coverage" for w in (info.get("warnings") or []))
