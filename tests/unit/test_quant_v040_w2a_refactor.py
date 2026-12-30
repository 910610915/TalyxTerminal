"""Comprehensive W2-A regression tests covering Tasks 1–6:
1. ResolvedRunDataPlan + required_market_specs() (source passthrough, index precheck, perp liquidation mark,
   run.eventMode sole truth, canonical paidSources list[str], tightened derivative column mapping).
2. Sub-minute (5s) stock freeze corporate action adjustment factors (mp/mv, exact closeAt=openAt+tf_ms, slice scaling).
3. Pure-tick auxiliary data full wiring (FX, funding, corporate actions, session_boundaries/MT5 swap, extra_series).
4. Explicit ExportFile contract, single-hash ingest_block + GC safety, range-pruned read_stream_bars,
   viewport slice instruments list, and report.json['work']['barCount'].
5. Strategy capabilities backed by real Market read_coverage.capabilities (mixed-universe intersection).
6. Bar + intrabar='tick' streaming Parquet + analyze_strategy_run preserving magnifier/tick & supporting pure-tick.
"""
from __future__ import annotations

import asyncio
import json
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
    freeze_extras,
    freeze_store,
    market_capture,
    market_precheck,
    run_data_plan,
    strategy_capabilities,
    strategy_compute,
    strategy_inputs,
    strategy_read,
)
from modules.quant.backend.adapters.strategy import StrategyAdapter
from modules.quant.backend.data_freeze import DataFreezeStore, FreezeService
from modules.quant.backend.run_store import RunStore
from modules.quant.backend.signal_runs import _load_freeze_panel
from modules.quant.backend.strategy_chart_layer import build_chart_viewport_slice
from modules.quant.backend.work_records import WorkRecords
from modules.quant.native.strategy_engine.clock import ClockEngine

NS_SEC = 1_000_000_000
NS_HOUR = 3_600 * NS_SEC
NS_DAY = 86_400 * NS_SEC


def _write_raw_bars_parquet(path: Path, times_ns: np.ndarray, prices: np.ndarray, *, include_close_time: bool = False) -> Path:
    cols: dict[str, Any] = {
        "time": pa.array(times_ns, type=pa.int64()),
        "open": pa.array(prices, type=pa.float64()),
        "high": pa.array(prices + 0.5, type=pa.float64()),
        "low": pa.array(prices - 0.5, type=pa.float64()),
        "close": pa.array(prices, type=pa.float64()),
        "volume": pa.array(np.full(len(times_ns), 100.0), type=pa.float64()),
    }
    if include_close_time:
        cols["close_time"] = pa.array(times_ns + 5 * NS_SEC, type=pa.int64())
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table(cols), path)
    return path


def _write_quote_parquet(path: Path, times_ns: np.ndarray, bids: np.ndarray, asks: np.ndarray | None = None) -> Path:
    eff_asks = asks if asks is not None else (bids + 0.02)
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(
        pa.table({
            "time": pa.array(times_ns, type=pa.int64()),
            "bid": pa.array(bids, type=pa.float64()),
            "ask": pa.array(eff_asks, type=pa.float64()),
            "bidSize": pa.array(np.full(len(times_ns), 50.0), type=pa.float64()),
            "askSize": pa.array(np.full(len(times_ns), 50.0), type=pa.float64()),
        }),
        path,
    )
    return path


# ── Task 1: ResolvedRunDataPlan + required_market_specs() ────────────────────


def test_task1_data_plan_source_passthrough_index_precheck_perp_mark_and_event_mode():
    # 1. run.eventMode is the sole truth (data.eventMode is ignored)
    plan = run_data_plan.build_run_data_plan(
        data_cfg={
            "symbols": ["OKX:BTC-USDT-SWAP"],
            "timeframe": "15m",
            "start": "2024-01-01",
            "end": "2024-03-01",
            "eventMode": "quotes",
            "source": "okx",
            "depthConflictResolution": "use_deeper_free_source",
        },
        run_cfg={"eventMode": "bars", "intrabar": "ohlc", "exchange": {"liquidation": True}},
        object_kind="strategy",
    )
    assert plan.execution_mode.is_bar_driven is True
    assert plan.source == "okx"
    assert plan.replace_source is True
    batches = run_data_plan.required_market_specs(plan)
    assert len(batches) == 1
    assert batches[0]["source"] == "okx"
    assert batches[0]["replaceSource"] is True
    kinds = {(s["kind"], s.get("timeframe"), s.get("priceBasis")) for s in batches[0]["data"]}
    assert ("bars", "15m", "last") in kinds
    assert ("bars", "15m", "mark") in kinds
    assert ("funding_rate", None, None) in kinds
    assert ("bars", "1h", "mark") in kinds

    # 2. Index constituent resolution in precheck + canonical paidSources list[str]
    seen_calls: list[tuple[str, dict[str, Any]]] = []

    class _IndexPaidCtx:
        async def call(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            seen_calls.append((action, payload))
            if action == "market.read_research":
                assert payload["data"] == "members"
                return {
                    "columns": [{"name": "instrumentId"}],
                    "rows": [["vi2_s1"], ["vi2_s2"]],
                    "nextCursor": None,
                    "meta": [{"instrumentId": "vi2_idx", "revision": 1}],
                    "unmapped": 0,
                    "total": 2,
                    "note": None,
                }
            if action == "market.estimate_fetch":
                return {
                    "estimatedBytes": 1200,
                    "estimatedSeconds": 0.5,
                    "paidRequired": True,
                    "paidSources": [{"sourceId": "databento", "title": "Databento"}, "databento"],
                    "conflicts": [],
                }
            raise AssertionError(f"Unexpected action {action}")

    obj = {
        "kind": "strategy",
        "settings": {
            "data": {"index": {"symbol": "CN:000300.SH"}, "timeframe": "1d", "start": "2024-01-01", "source": "yahoo"},
            "run": {"eventMode": "bars"},
        },
    }
    with pytest.raises(ContractError) as exc_info:
        asyncio.run(market_precheck.precheck_object_run(obj, {}, SimpleNamespace(ctx=_IndexPaidCtx(), lists=None), None))
    assert exc_info.value.code == "payment_required"
    assert exc_info.value.details["paidSources"] == ["databento"]
    assert exc_info.value.details["remedy"]["props"]["paidSources"] == ["databento"]
    est_calls = [p for a, p in seen_calls if a == "market.estimate_fetch"]
    assert len(est_calls) == 1
    assert est_calls[0]["symbols"] == ["vi2_s1", "vi2_s2"]
    assert est_calls[0]["source"] == "yahoo"

    # 3. Headless depth conflict returns resolvedSource for downstream freeze passthrough
    class _DepthCtx:
        async def call(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            assert action == "market.estimate_fetch"
            return {
                "estimatedBytes": 500,
                "estimatedSeconds": 0.1,
                "paidRequired": False,
                "paidSources": [],
                "conflicts": [{"deeperSource": {"sourceId": "yahoo", "name": "Yahoo"}}],
            }

    res = asyncio.run(
        market_precheck.precheck_market_fetch(
            _DepthCtx(),
            symbols=["US:AAPL"],
            data_cfg={"timeframe": "1d"},
            run_cfg={},
            object_kind="strategy",
            start="2015-01-01",
            interactive=False,
        )
    )
    assert res["resolvedSource"] == "yahoo"


def test_task1_source_passthrough_into_freeze_and_tightened_derivatives(tmp_path: Path):
    # 1. Verify FreezeService.freeze_bars forwards source to market.read_series
    t0_ns = 1_704_205_800 * NS_SEC  # 2024-01-02T14:30:00Z (inside XNYS 2024-01-02)
    seen_read_sources: list[str | None] = []
    inst_id = "vi2_" + "a" * 32
    inst = {
        "instrumentId": inst_id,
        "identityVersion": 2,
        "venueId": "US",
        "symbol": "US:AAPL",
        "displaySymbol": "US:AAPL",
        "assetClass": "equity",
        "marketType": "spot",
        "currency": "USD",
        "calendarId": "XNYS",
        "adjustmentEligible": False,
    }

    class _SourceCtx:
        async def call(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            if action == "market.instruments.get":
                return {"items": [{"status": "ok", "instrument": inst, "codes": {}}], "nextCursor": None}
            if action == "market.calendar.sessions":
                return {
                    "calendarId": "XNYS",
                    "timezone": "America/New_York",
                    "dayStart": "00:00",
                    "evidence": "verified",
                    "sessions": [{"date": "2024-01-02", "open": "2024-01-02T14:30:00Z", "close": "2024-01-02T21:00:00Z"}],
                    "nextCursor": None,
                }
            if action == "market.read_series":
                seen_read_sources.append(payload.get("source"))
                if payload.get("before") and int(payload["before"]) <= t0_ns:
                    return {
                        "instrumentId": inst_id,
                        "seriesId": payload["series"]["seriesId"],
                        "revision": 1,
                        "source": {"sourceId": "yahoo"},
                        "gaps": [],
                        "range": None,
                        "nextBefore": None,
                        "hasMoreBefore": False,
                        "columns": {"time": [], "closeTime": [], "open": [], "high": [], "low": [], "close": [], "volume": []},
                    }
                return {
                    "instrumentId": inst_id,
                    "seriesId": payload["series"]["seriesId"],
                    "revision": 1,
                    "source": {"sourceId": "yahoo"},
                    "gaps": [],
                    "range": {"start": str(t0_ns), "end": str(t0_ns + 1), "unit": "ns", "bounds": "[)"},
                    "nextBefore": None,
                    "hasMoreBefore": False,
                    "columns": {
                        "time": [t0_ns],
                        "closeTime": [t0_ns + 6 * NS_HOUR],
                        "open": [100.0],
                        "high": [102.0],
                        "low": [99.0],
                        "close": [101.0],
                        "volume": [1000.0],
                    },
                }
            raise AssertionError(f"Unexpected action: {action}")

    store = DataFreezeStore(tmp_path / "freeze")
    try:
        svc = FreezeService(_SourceCtx(), store, None)
        res = asyncio.run(
            svc.freeze_bars(symbols=["US:AAPL"], timeframe="1d", start="2024-01-02", end="2024-01-02", export=False, source="yahoo")
        )
        assert res["freezeId"].startswith("frz_")
        assert seen_read_sources == ["yahoo"]

        # 2. Tightened derivative column extraction ignores unknown/fuzzy columns
        btc_id = "vi2_" + "b" * 32

        class _DerivCtx:
            async def call(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
                assert action == "market.read_series"
                assert payload.get("source") == "binance"
                return {
                    "instrumentId": btc_id,
                    "seriesId": payload["series"]["seriesId"],
                    "revision": 1,
                    "source": {"sourceId": "binance"},
                    "gaps": [],
                    "range": {"start": str(t0_ns), "end": str(t0_ns + 7_200_000_000_000 + 1), "unit": "ns", "bounds": "[)"},
                    "nextBefore": None,
                    "hasMoreBefore": False,
                    "columns": {
                        "time": [t0_ns, t0_ns + 3_600_000_000_000, t0_ns + 7_200_000_000_000],
                        "value": [12345.0, "118583.084", "NaN"],
                        "valueQuote": [99999.0, "99999.25", True],
                        "bogusGuess": [777.0, "888.0", "999.0"],
                    },
                }

        btc = {
            "instrumentId": btc_id,
            "identityVersion": 2,
            "venueId": "binance",
            "symbol": "binance:BTC/USDT:USDT",
            "displaySymbol": "binance:BTC/USDT:USDT",
            "assetClass": "crypto",
            "marketType": "swap",
            "currency": "USDT",
            "calendarId": "24_7",
            "adjustmentEligible": False,
        }
        revs: dict[str, Any] = {}
        rows = asyncio.run(
            freeze_extras._freeze_derivative_series(
                _DerivCtx(), btc, (t0_ns, t0_ns + NS_DAY), "open_interest", "1h", revs, source="binance"
            )
        )
        assert rows == [
            {"time": t0_ns // 1_000_000, "value": 12345.0, "valueQuote": 99999.0},
            {"time": (t0_ns + 3_600_000_000_000) // 1_000_000, "value": 118583.084, "valueQuote": 99999.25},
            {"time": (t0_ns + 7_200_000_000_000) // 1_000_000},
        ]

        # 3. SignalPanel ignores fuzzy 'oi' / 'sumOpenInterest' keys
        bars = pd.DataFrame({
            "time": [1_704_067_200_000, 1_704_153_600_000],
            "openAt": [1_704_067_200_000, 1_704_153_600_000],
            "closeAt": [1_704_153_600_000, 1_704_240_000_000],
            "knownAt": [1_704_153_600_000, 1_704_240_000_000],
            "sessionDate": ["2024-01-01", "2024-01-02"],
            "label": [1_704_067_200_000, 1_704_153_600_000],
            "instrumentId": [btc_id, btc_id],
            "column": ["binance:BTC/USDT:USDT"] * 2,
            "open": [100.0, 101.0], "high": [102.0, 103.0], "low": [99.0, 100.0],
            "close": [101.0, 102.0], "volume": [10.0, 10.0], "mp": [1.0, 1.0], "mv": [1.0, 1.0],
        })
        fid = store.write_freeze(
            fingerprint_payload={"fuzzy_test": True},
            timeframe="1d",
            start_date="2024-01-01",
            end_date="2024-01-02",
            bars=bars,
            info={
                "annualization": 365,
                "instruments": [{**btc, "column": "binance:BTC/USDT:USDT"}],
                "calendars": {"24_7": {"timezone": "UTC", "dayStart": "00:00", "sessions": {
                    "2024-01-01": [1_704_067_200_000, 1_704_153_600_000],
                    "2024-01-02": [1_704_153_600_000, 1_704_240_000_000],
                }}},
            },
            extras={
                "open_interest": {"kind": "open_interest", "byInstrument": {btc_id: [{"time": 1_704_067_200_000, "oi": 999.0}]}},
            },
        )["freezeId"]
        panel = _load_freeze_panel(SimpleNamespace(freeze_store=store), fid)
        assert "open_interest" not in panel.fields
    finally:
        store.close()


# ── Task 2: Sub-Minute (5s) Stock Corporate Action Adjustment Factors ────────


def test_task2_sub_minute_stock_freeze_applies_split_and_dividend_factors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    d1_ns = 1_704_205_800 * NS_SEC  # 2024-01-02T14:30:00Z
    d2_ns = 1_704_292_200 * NS_SEC  # 2024-01-03T14:30:00Z (ex-date: 2:1 split + $2 cash dividend)
    p1 = _write_raw_bars_parquet(tmp_path / "src" / "d1.parquet", d1_ns + np.arange(4, dtype=np.int64) * 5 * NS_SEC, np.full(4, 200.0))
    p2 = _write_raw_bars_parquet(tmp_path / "src" / "d2.parquet", d2_ns + np.arange(4, dtype=np.int64) * 5 * NS_SEC, np.full(4, 99.0))

    split_id = "vi2_" + "c" * 32
    inst = {
        "instrumentId": split_id,
        "identityVersion": 2,
        "venueId": "US",
        "symbol": "US:SPLT",
        "displaySymbol": "US:SPLT",
        "assetClass": "equity",
        "marketType": "spot",
        "currency": "USD",
        "calendarId": "XNYS",
        "adjustmentEligible": True,
    }
    daily_fetched = False

    class _SubMinStockCtx:
        async def call(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            nonlocal daily_fetched
            if action == "market.instruments.get":
                return {"items": [{"status": "ok", "instrument": inst, "codes": {}}], "nextCursor": None}
            if action == "market.calendar.sessions":
                return {
                    "calendarId": "XNYS",
                    "timezone": "America/New_York",
                    "dayStart": "00:00",
                    "evidence": "verified",
                    "sessions": [
                        {"date": "2024-01-02", "open": "2024-01-02T14:30:00Z", "close": "2024-01-02T21:00:00Z"},
                        {"date": "2024-01-03", "open": "2024-01-03T14:30:00Z", "close": "2024-01-03T21:00:00Z"},
                    ],
                    "nextCursor": None,
                }
            if action == "market.read_series":
                tf = payload["series"].get("timeframe")
                if tf == "1d":
                    daily_fetched = True
                    return {
                        "instrumentId": split_id,
                        "seriesId": payload["series"]["seriesId"],
                        "revision": 1,
                        "source": {"sourceId": "yahoo"},
                        "gaps": [],
                        "range": {"start": str(d1_ns), "end": str(d2_ns + 1), "unit": "ns", "bounds": "[)"},
                        "nextBefore": None,
                        "hasMoreBefore": False,
                        "columns": {
                            "time": [d1_ns, d2_ns],
                            "closeTime": [d1_ns + 6 * NS_HOUR, d2_ns + 6 * NS_HOUR],
                            "open": [200.0, 99.0], "high": [201.0, 100.0], "low": [199.0, 98.0],
                            "close": [200.0, 99.0], "volume": [1000.0, 2000.0],
                        },
                    }
                return {"revision": 1, "source": {"sourceId": "databento"}}
            if action == "market.read_research":
                if payload["data"] == "factors":
                    return {
                        "columns": [
                            {"name": "instrumentId"}, {"name": "exDate"}, {"name": "splitFactor"},
                            {"name": "dividendFactor"}, {"name": "knownAt"}, {"name": "basis"},
                        ],
                        "rows": [[split_id, "2024-01-03", 2.0, 0.99, "2024-01-03T00:00:00Z", "actions"]],
                        "nextCursor": None,
                        "meta": [{"instrumentId": split_id, "revision": 1}],
                        "unmapped": 0,
                        "total": 1,
                        "note": None,
                    }
                if payload["data"] == "actions":
                    return {
                        "columns": [
                            {"name": "instrumentId"}, {"name": "exDate"}, {"name": "ratio"},
                            {"name": "amount"}, {"name": "currency"}, {"name": "knownAt"},
                        ],
                        "rows": [
                            [split_id, "2024-01-03", 2.0, 2.0, "USD", "2024-01-03T00:00:00Z"],
                        ],
                        "nextCursor": None,
                        "meta": [{"instrumentId": split_id, "revision": 1}],
                        "unmapped": 0,
                        "total": 1,
                        "note": None,
                    }
            raise AssertionError(f"Unexpected action {action}")

    async def _fake_run_task(_ctx, action, payload, _progress=None):
        if action == "market.fetch":
            return {"failures": [], "state": "completed"}
        assert action == "market.export"
        sid = payload["series"][0]["series"]["seriesId"]
        return {
            "files": [
                {
                    "content": "ohlcv:5s:2024-01-02",
                    "layout": "raw_partition",
                    "instrumentId": split_id,
                    "timeframe": "5s",
                    "timeUnit": "ns",
                    "series": [sid],
                    "rows": 4,
                    "artifact": {"path": str(p1), "bytes": p1.stat().st_size},
                },
                {
                    "content": "ohlcv:5s:2024-01-03",
                    "layout": "raw_partition",
                    "instrumentId": split_id,
                    "timeframe": "5s",
                    "timeUnit": "ns",
                    "series": [sid],
                    "rows": 4,
                    "artifact": {"path": str(p2), "bytes": p2.stat().st_size},
                },
            ],
            "failures": [],
            "gaps": [],
        }

    monkeypatch.setattr(market_capture, "run_task", _fake_run_task)
    store = DataFreezeStore(tmp_path / "freeze")
    try:
        svc = FreezeService(_SubMinStockCtx(), store, None)
        frozen = asyncio.run(
            svc.freeze_bars(
                symbols=["US:SPLT"],
                timeframe="5s",
                start="2024-01-02",
                end="2024-01-03",
                extras=["corporate_actions"],
                export=False,
            )
        )
        fid = frozen["freezeId"]
        assert daily_fetched is True

        # 1. Full read verifies exact 5s closeAt (= openAt + 5000ms) AND split+dividend mp/mv factors!
        bars_df, info = store.read_bars(fid)
        assert len(bars_df) == 8
        assert (bars_df["closeAt"] - bars_df["openAt"]).tolist() == [5_000] * 8
        d1_rows = bars_df[bars_df["sessionDate"] == "2024-01-02"]
        d2_rows = bars_df[bars_df["sessionDate"] == "2024-01-03"]
        assert np.allclose(d1_rows["mp"].to_numpy(), 0.99 / 2.0)
        assert np.allclose(d1_rows["mv"].to_numpy(), 0.5)
        assert np.allclose(d2_rows["mp"].to_numpy(), 1.0)
        assert np.allclose(d2_rows["mv"].to_numpy(), 1.0)

        # 2. Range-pruned read_stream_bars strictly before ex-date STILL has exact mp/mv AND skips d2 partition!
        orig_read_table = pq.read_table
        read_paths: list[str] = []

        def _spy_read_table(source, *a, **kw):
            read_paths.append(str(source))
            return orig_read_table(source, *a, **kw)

        monkeypatch.setattr(freeze_store.pq, "read_table", _spy_read_table)
        sliced_df, _ = store.read_stream_bars(fid, split_id, from_ms=d1_ns // 1_000_000, to_ms=(d1_ns + 20 * NS_SEC) // 1_000_000)
        assert len(read_paths) == 1
        assert len(sliced_df) == 4
        assert np.allclose(sliced_df["mp"].to_numpy(), 0.99 / 2.0)
        assert np.allclose(sliced_df["mv"].to_numpy(), 0.5)

        # 3. Viewport chart slice applies forward adjustment (200 * 0.99 / 2 = 99.0) + returns instruments list!
        fake_run = {
            "id": "run-submin-1",
            "freezeId": fid,
            "assetClass": "equity",
            "settings": {"data": {"timeframe": "5s", "adjustment": "split_dividend"}, "run": {"eventMode": "bars"}},
            "symbols": {"instruments": info["instruments"]},
        }
        vp = build_chart_viewport_slice(
            fake_run,
            services=SimpleNamespace(freeze_store=store, run_store=None),
            from_ms=d1_ns // 1_000_000,
            to_ms=(d1_ns + 20 * NS_SEC) // 1_000_000,
        )
        assert vp["totalBars"] == 8
        assert vp["returnedBars"] == 4
        assert vp["bars"][0][4] == pytest.approx(99.0)
        assert isinstance(vp["instruments"], list) and len(vp["instruments"]) == 1
        assert vp["instruments"][0]["instrumentId"] == split_id

        # 4. Backtest across split + dividend ex-date doubles shares (10 -> 20) and credits $20 cash dividend!
        ca_extra = store.read_extra(fid, "corporate_actions")
        md, cfg, _ = strategy_inputs.load_market_data_from_freeze(
            store, fid, {"capital": 10_000.0, "costs": {"commissionBps": 0.0, "halfSpreadBps": 0.0, "impact": 0.0}},
            corporate_actions_payload=ca_extra["byInstrument"],
        )

        class _BuyHold:
            def __init__(self):
                self.bought = False
                self.post_split_qty = 0.0

            def on_bars(self, ctx, bars):
                if not self.bought:
                    ctx.broker.buy("US:SPLT", 10.0)
                    self.bought = True
                self.post_split_qty = ctx.portfolio.position_qty("US:SPLT")

        strat = _BuyHold()
        res = ClockEngine(md, strat, cfg).run()
        assert strat.post_split_qty == pytest.approx(20.0)
        div_entries = [row for row in res.ledger if row.kind == "dividend"]
        assert len(div_entries) == 1
        assert div_entries[0].amount == pytest.approx(20.0)
        # Bought 10 @ 200 (-2000 cash -> 8000), +20 dividend (8020), held 20 @ 99 = 1980 -> equity = 10000
        assert res.final_equity == pytest.approx(10_000.0)
    finally:
        store.close()


# ── Task 3: Pure-Tick Auxiliary Data Full Wiring ─────────────────────────────


def test_task3_pure_tick_aux_fx_funding_ca_session_swap_and_extras(tmp_path: Path):
    store = DataFreezeStore(tmp_path / "freeze")
    records = WorkRecords(tmp_path / "records")
    try:
        t0_ns = 1_704_153_600 * NS_SEC  # 2024-01-02T00:00:00Z
        t_d2_ns = t0_ns + NS_DAY        # 2024-01-03T00:00:00Z

        # Case A: Perp pure-tick with funding + open_interest + long_short + taker_volume + derived_value
        perp_times = np.array([t0_ns + 60 * NS_SEC, t0_ns + 2 * NS_HOUR, t0_ns + 9 * NS_HOUR, t0_ns + 10 * NS_HOUR], dtype=np.int64)
        perp_pq = _write_quote_parquet(tmp_path / "q_perp.parquet", perp_times, np.full(4, 100.0), np.full(4, 100.0))
        perp_inst = {
            "instrumentId": "vi2_btc_swap",
            "symbol": "OKX:BTC-USDT-SWAP",
            "column": "OKX:BTC-USDT-SWAP",
            "venueId": "OKX",
            "assetClass": "crypto",
            "marketType": "swap",
            "currency": "USDT",
            "calendarId": "24_7",
        }
        perp_fid = store.write_freeze_v3(
            fingerprint_payload={"tick_aux": "perp"},
            timeframe="quotes",
            start_date="2024-01-02",
            end_date="2024-01-03",
            bars=None,
            info={"eventMode": "quotes", "annualization": 365, "instruments": [perp_inst], "calendars": {}},
            extras={
                "funding": {
                    "kind": "funding",
                    "byInstrument": {
                        "vi2_btc_swap": [{"time": (t0_ns + 8 * NS_HOUR) // 1_000_000, "rate": 0.001, "mark": 100.0}],
                    },
                },
                "open_interest": {
                    "kind": "open_interest",
                    "byInstrument": {"vi2_btc_swap": [{"time": t0_ns // 1_000_000, "knownAt": t0_ns // 1_000_000, "value": 55_000.0}]},
                },
                "long_short_account_ratio": {
                    "kind": "long_short_account_ratio",
                    "byInstrument": {"vi2_btc_swap": [{"time": t0_ns // 1_000_000, "knownAt": t0_ns // 1_000_000, "ratio": 1.45}]},
                },
                "taker_volume": {
                    "kind": "taker_volume",
                    "byInstrument": {"vi2_btc_swap": [{"time": t0_ns // 1_000_000, "knownAt": t0_ns // 1_000_000, "ratio": 1.25}]},
                },
                "derived_value": {
                    "kind": "derived_value",
                    "byInstrument": {
                        "alpha.z": {
                            "provider": "alpha",
                            "key": "z",
                            "byInstrument": {"vi2_btc_swap": [{"time": t0_ns // 1_000_000, "knownAt": t0_ns // 1_000_000, "value": 2.5}]},
                        }
                    },
                },
            },
            streams={"quotes": [{"srcPath": perp_pq, "instrumentId": "vi2_btc_swap", "rows": 4, "startNs": int(perp_times[0]), "endNs": int(perp_times[-1])}]},
        )["freezeId"]

        run_store = RunStore(records)
        src_dir = tmp_path / "src_perp"
        src_dir.mkdir()
        (src_dir / "strategy.py").write_text(
            """class Strategy:
    def __init__(self):
        self.bought = False
    def on_tick(self, ctx, tick):
        if not self.bought:
            ctx.broker.buy(tick.symbol, 10.0)
            self.bought = True
        ctx.stat("oi", float(ctx.open_interest(tick.symbol) or 0.0))
        ctx.stat("ls", float((ctx.long_short_ratio(tick.symbol) or {}).get("ratio") or 0.0))
        ctx.stat("tv", float((ctx.taker_volume(tick.symbol) or {}).get("ratio") or 0.0))
        ctx.stat("dv", float(ctx.derived("alpha", "z", tick.symbol) or 0.0))
        fr = ctx.funding_rate(tick.symbol)
        if fr is not None:
            ctx.stat("fr", float(fr))
""",
            encoding="utf-8",
        )
        run_rec = {
            "id": "run-tick-aux-perp",
            "number": 1,
            "entry": "strategy.py",
            "runKind": "single",
            "freezeId": perp_fid,
            "bindings": [],
            "untilLatest": False,
            "resolvedUntil": "2024-01-03",
            "settings": {
                "data": {"timeframe": "quotes"},
                "params": {},
                "run": {
                    "eventMode": "quotes",
                    "capital": 10_000.0,
                    "costs": {"feePct": 0.0, "makerPct": 0.0, "halfSpreadBps": 0.0, "impact": 0.0, "funding": True},
                    "exchange": {"liquidation": False},
                },
            },
        }
        services = SimpleNamespace(
            root=tmp_path,
            source=src_dir,
            common=tmp_path / "common",
            run_store=run_store,
            freeze_store=store,
            progress=lambda _p: None,
            entry=lambda r: (src_dir / r["entry"]).read_text(encoding="utf-8"),
        )
        out_perp = asyncio.run(strategy_compute.compute_strategy_run(run_rec, {}, services))
        rep_perp = json.loads((run_store.run_dir("run-tick-aux-perp") / "report.json").read_text(encoding="utf-8"))
        user_stats = rep_perp["work"]["userStats"]
        assert user_stats["oi"] == pytest.approx(55_000.0)
        assert user_stats["ls"] == pytest.approx(1.45)
        assert user_stats["tv"] == pytest.approx(1.25)
        assert user_stats["dv"] == pytest.approx(2.5)
        assert user_stats["fr"] == pytest.approx(0.001)
        # Long 10 @ 100, funding rate +0.001 => pays 10 * 100 * 0.001 = 1.0 USDT
        assert rep_perp["work"]["costs"]["funding"] == pytest.approx(1.0)
        assert isinstance(rep_perp["work"]["barCount"], int)
        assert out_perp["reportBuilt"] is True

        # Case B: HK equity pure-tick in USD account -> triggers FX conversion AND split/dividend corporate action!
        hk_times = np.array([t0_ns + 60 * NS_SEC, t0_ns + 120 * NS_SEC, t_d2_ns + 60 * NS_SEC, t_d2_ns + 120 * NS_SEC], dtype=np.int64)
        hk_bids = np.array([100.0, 100.0, 50.0, 50.0])
        hk_pq = _write_quote_parquet(tmp_path / "q_hk.parquet", hk_times, hk_bids, hk_bids)
        hk_inst = {
            "instrumentId": "vi2_hk_0700",
            "symbol": "HK:00700.HK",
            "column": "HK:00700.HK",
            "venueId": "HK",
            "assetClass": "equity",
            "marketType": "spot",
            "currency": "HKD",
            "calendarId": "XHKG",
        }
        hk_fid = store.write_freeze_v3(
            fingerprint_payload={"tick_aux": "hk_fx_ca"},
            timeframe="quotes",
            start_date="2024-01-02",
            end_date="2024-01-03",
            bars=None,
            info={
                "eventMode": "quotes",
                "annualization": 252,
                "instruments": [hk_inst],
                "calendars": {
                    "XHKG": {
                        "timezone": "Asia/Hong_Kong",
                        "dayStart": "00:00",
                        "sessions": {
                            "2024-01-02": [t0_ns // 1_000_000, (t0_ns + 6 * NS_HOUR) // 1_000_000],
                            "2024-01-03": [t_d2_ns // 1_000_000, (t_d2_ns + 6 * NS_HOUR) // 1_000_000],
                        },
                    }
                },
            },
            extras={
                "limits": {
                    "kind": "limits",
                    "byInstrument": {
                        "vi2_hk_0700": {
                            "instrumentId": "vi2_hk_0700",
                            "stock": {
                                "currency": "HKD",
                                "spreadTable": "01",
                                "orderSize": {"minimum": 100, "increment": 100, "oddLotSellOnly": True, "oddLotSellAll": True},
                                "settlement": {"sellAfterTradingDays": 0},
                                "commission": {"rate": "0", "perShare": "0", "minimum": "0", "maximumRate": None},
                                "taxes": [{"effectiveFrom": "2023-11-17", "effectiveUntil": None, "buyRate": "0.001", "sellRate": "0.001", "roundUpTo": "1", "taxCurrency": "HKD"}],
                            },
                        }
                    },
                },
                "fx": {
                    "kind": "fx",
                    "byInstrument": {
                        "FX:HKD_USD": {
                            "invert": True,
                            "rows": [{"knownAt": (t0_ns - NS_DAY) // 1_000_000, "close": 8.0}],
                        }
                    },
                },
                "corporate_actions": {
                    "kind": "corporate_actions",
                    "byInstrument": {
                        "vi2_hk_0700": [
                            {"exDate": "2024-01-03", "ratio": 2.0, "cashDividend": 4.0, "knownAt": t0_ns // 1_000_000}
                        ]
                    },
                },
            },
            streams={"quotes": [{"srcPath": hk_pq, "instrumentId": "vi2_hk_0700", "rows": 4, "startNs": int(hk_times[0]), "endNs": int(hk_times[-1])}]},
        )["freezeId"]

        src_hk = tmp_path / "src_hk"
        src_hk.mkdir()
        (src_hk / "strategy.py").write_text(
            """class Strategy:
    def __init__(self):
        self.bought = False
    def on_tick(self, ctx, tick):
        if not self.bought:
            ctx.broker.buy(tick.symbol, 100.0)
            self.bought = True
        ctx.stat("qty", float(ctx.portfolio.position_qty(tick.symbol)))
""",
            encoding="utf-8",
        )
        hk_rec = {
            **run_rec,
            "id": "run-tick-aux-hk",
            "freezeId": hk_fid,
            "settings": {
                "data": {"timeframe": "quotes"},
                "params": {},
                "run": {
                    "eventMode": "quotes",
                    "capital": 10_000.0,
                    "currency": "USD",
                    "costs": {"commissionBps": 0.0, "halfSpreadBps": 0.0, "impact": 0.0},
                    "exchange": {"liquidation": False},
                },
            },
        }
        services_hk = SimpleNamespace(**{**services.__dict__, "source": src_hk, "entry": lambda r: (src_hk / r["entry"]).read_text(encoding="utf-8")})
        asyncio.run(strategy_compute.compute_strategy_run(hk_rec, {}, services_hk))
        rep_hk = json.loads((run_store.run_dir("run-tick-aux-hk") / "report.json").read_text(encoding="utf-8"))
        # 100 shares @ 100 HKD = 10,000 HKD = 1,250 USD (0.10% statutory HK stamp duty = 1.25 USD).
        # Split 2:1 -> 200 shares @ 50 HKD = 1,250 USD.
        # Dividend 4 HKD * 100 shares = 400 HKD = 50 USD credited -> final equity = 10,000 + 50 - 1.25 = 10,048.75 USD!
        assert rep_hk["work"]["userStats"]["qty"] == pytest.approx(200.0)
        assert rep_hk["work"]["equity"][-1][1] == pytest.approx(10_048.75, abs=0.05)

        # Case C: MT5 CFD pure-tick with session_boundaries triggers overnight swap!
        cfd_times = np.array([t0_ns + 60 * NS_SEC, t0_ns + 2 * NS_HOUR, t_d2_ns + 60 * NS_SEC], dtype=np.int64)
        cfd_pq = _write_quote_parquet(tmp_path / "q_cfd.parquet", cfd_times, np.full(3, 1.1000), np.full(3, 1.1000))
        cfd_inst = {
            "instrumentId": "vi2_mt5_eurusd",
            "symbol": "MT5:EURUSD",
            "column": "MT5:EURUSD",
            "venueId": "mt5:demo",
            "assetClass": "cfd",
            "marketType": "cfd",
            "currency": "USD",
            "calendarId": "24_5",
        }
        cfd_fid = store.write_freeze_v3(
            fingerprint_payload={"tick_aux": "mt5_swap"},
            timeframe="quotes",
            start_date="2024-01-02",
            end_date="2024-01-03",
            bars=None,
            info={
                "eventMode": "quotes",
                "annualization": 252,
                "instruments": [cfd_inst],
                "calendars": {
                    "24_5": {
                        "timezone": "UTC",
                        "dayStart": "00:00",
                        "sessions": {
                            "2024-01-02": [t0_ns // 1_000_000, (t0_ns + 22 * NS_HOUR) // 1_000_000],
                            "2024-01-03": [t_d2_ns // 1_000_000, (t_d2_ns + 22 * NS_HOUR) // 1_000_000],
                        },
                    }
                },
            },
            extras={
                "limits": {
                    "kind": "limits",
                    "byInstrument": {
                        "vi2_mt5_eurusd": {
                            "cfd": {
                                "contractSize": 100_000.0,
                                "point": 0.00001,
                                "tickSize": 0.00001,
                                "tickValue": 1.0,
                                "swapMode": 1,
                                "swapLong": -5.0,
                                "swapShort": 2.0,
                                "swapRollover3Days": 3,
                            }
                        }
                    },
                }
            },
            streams={"quotes": [{"srcPath": cfd_pq, "instrumentId": "vi2_mt5_eurusd", "rows": 3, "startNs": int(cfd_times[0]), "endNs": int(cfd_times[-1])}]},
        )["freezeId"]
        src_cfd = tmp_path / "src_cfd"
        src_cfd.mkdir()
        (src_cfd / "strategy.py").write_text(
            """class Strategy:
    def __init__(self):
        self.bought = False
    def on_tick(self, ctx, tick):
        if not self.bought:
            ctx.broker.buy(tick.symbol, 1.0)
            self.bought = True
""",
            encoding="utf-8",
        )
        cfd_rec = {
            **run_rec,
            "id": "run-tick-aux-cfd",
            "freezeId": cfd_fid,
            "settings": {
                "data": {"timeframe": "quotes"},
                "params": {},
                "run": {
                    "eventMode": "quotes",
                    "capital": 10_000.0,
                    "currency": "USD",
                    "costs": {"commissionPerLot": 0.0, "commissionBps": 0.0, "halfSpreadBps": 0.0, "swap": True},
                    "exchange": {"liquidation": False},
                },
            },
        }
        services_cfd = SimpleNamespace(**{**services.__dict__, "source": src_cfd, "entry": lambda r: (src_cfd / r["entry"]).read_text(encoding="utf-8")})
        asyncio.run(strategy_compute.compute_strategy_run(cfd_rec, {}, services_cfd))
        rep_cfd = json.loads((run_store.run_dir("run-tick-aux-cfd") / "report.json").read_text(encoding="utf-8"))
        assert rep_cfd["work"]["costs"]["swap"] > 0.0
    finally:
        store.close()
        records.close()


# ── Task 4: ExportFile Contract + Single-Hash Ingest + GC Safety ─────────────


def test_task4_export_file_contract_single_hash_and_gc_safety(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = DataFreezeStore(tmp_path / "freeze")
    try:
        t0_ns = 1_704_067_200 * NS_SEC
        p = _write_quote_parquet(tmp_path / "handoff" / "chunk.parquet", t0_ns + np.arange(5, dtype=np.int64) * NS_SEC, np.full(5, 1.1))

        # 1. Explicit layout='raw_partition' + instrumentId + timeUnit='ns' skips pq.read_table & content guessing
        monkeypatch.setattr(pq, "read_table", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Must not scan full table")))
        inv = market_capture.file_inventory(
            [{
                "path": str(p),
                "content": "arbitrary-opaque-label-no-colons",
                "layout": "raw_partition",
                "instrumentId": "vi2_explicit_id",
                "timeframe": None,
                "timeUnit": "ns",
                "series": ["s1"],
            }],
        )
        assert ("arbitrary-opaque-label-no-colons", "vi2_explicit_id") in inv
        assert inv[("arbitrary-opaque-label-no-colons", "vi2_explicit_id")]["rows"] == 5

        # 2. ingest_block + write_freeze_v3 computes SHA-256 ONCE (no double hashing!) & GC protects fresh blocks
        digest_calls = 0
        orig_digest = freeze_store._file_digest

        def _counting_digest(path: Path) -> str:
            nonlocal digest_calls
            digest_calls += 1
            return orig_digest(path)

        monkeypatch.setattr(freeze_store, "_file_digest", _counting_digest)
        ingested = market_capture._ingest_artifact_into_freeze_blocks({"path": str(p), "bytes": p.stat().st_size}, store)
        assert digest_calls == 1
        block_path = Path(ingested["path"])
        assert block_path.parent == store.blocks

        # Simulate handoff temp file deleted so block has st_nlink == 1 before write_freeze_v3 commits
        p.unlink()
        assert block_path.stat().st_nlink == 1
        # Background GC with normal cooldown MUST NOT delete freshly ingested block
        store.sweep_unused(cooldown_seconds=3600.0)
        assert block_path.is_file()

        # Commit v3 freeze referencing the already-ingested block: ZERO second SHA-256 hash!
        v3 = store.write_freeze_v3(
            fingerprint_payload={"single_hash": True},
            timeframe="quotes",
            start_date="2024-01-01",
            end_date="2024-01-01",
            bars=None,
            info={"eventMode": "quotes", "instruments": [{"instrumentId": "vi2_explicit_id", "column": "FX:EURUSD"}]},
            streams={"quotes": [{"srcPath": block_path, "sha256": ingested["sha256"], "instrumentId": "vi2_explicit_id", "rows": 5, "startNs": t0_ns, "endNs": t0_ns + 4 * NS_SEC}]},
        )
        assert digest_calls == 1
        assert v3["freezeId"].startswith("frz_")
    finally:
        store.close()


# ── Task 5: Strategy Capabilities on Market read_coverage.capabilities ───────


def test_task5_strategy_capabilities_real_coverage_intersection():
    cn_inst = {"instrumentId": "vi2_cn", "symbol": "CN:600519.SH", "venueId": "CN", "assetClass": "equity", "currency": "CNY"}
    btc_inst = {"instrumentId": "vi2_btc", "symbol": "OKX:BTC-USDT-SWAP", "venueId": "OKX", "assetClass": "crypto", "marketType": "swap", "currency": "USDT"}

    cov_map = {
        "vi2_cn": {
            "supportsSubMinute": False,
            "supportsQuotesHistory": False,
            "supportsTradesHistory": False,
            "supportsFootprint": False,
            "barTimeframes": ["1m", "5m", "15m", "1d"],
            "subMinuteTimeframes": [],
        },
        "vi2_btc": {
            "supportsSubMinute": True,
            "supportsQuotesHistory": False,
            "supportsTradesHistory": True,
            "supportsFootprint": True,
            "barTimeframes": ["1m", "5m", "15m", "1h", "1d"],
            "subMinuteTimeframes": ["1s", "5s"],
        },
    }

    class _CovCtx:
        async def call(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            if action == "market.instruments.get":
                lookup = {"CN:600519.SH": cn_inst, "OKX:BTC-USDT-SWAP": btc_inst}
                return {"items": [{"status": "ok", "instrument": lookup[s]} for s in payload["symbols"]], "nextCursor": None}
            if action == "market.read_coverage":
                return {"columns": [], "rows": [], "nextCursor": None, "capabilities": {s: cov_map[s] for s in payload["symbols"]}}
            raise AssertionError(f"Unexpected action {action}")

    services = SimpleNamespace(ctx=_CovCtx())

    # 1. BTC alone: enables 1s/5s (not 15s/30s), enables trades, disables quotes, enables intrabar tick
    btc_caps = asyncio.run(strategy_capabilities.capabilities_for_symbols(["OKX:BTC-USDT-SWAP"], services))
    tf_btc = {item["id"]: item for item in btc_caps["timeframes"]}
    assert tf_btc["1s"]["enabled"] is True
    assert tf_btc["5s"]["enabled"] is True
    assert tf_btc["15s"]["enabled"] is False and tf_btc["15s"]["reason"]
    assert tf_btc["1h"]["enabled"] is True
    ev_btc = {item["id"]: item for item in btc_caps["eventModes"]}
    assert ev_btc["trades"]["enabled"] is True
    assert ev_btc["quotes"]["enabled"] is False and ev_btc["quotes"]["reason"]
    ib_btc = {item["id"]: item for item in btc_caps["intrabarModes"]}
    assert ib_btc["tick"]["enabled"] is True

    # 2. Mixed CN + BTC universe: strict intersection disables sub-minute, quotes, trades, 1h, and dual_side!
    mixed_caps = asyncio.run(strategy_capabilities.capabilities_for_symbols(["CN:600519.SH", "OKX:BTC-USDT-SWAP"], services))
    tf_mix = {item["id"]: item for item in mixed_caps["timeframes"]}
    assert tf_mix["1s"]["enabled"] is False and tf_mix["1s"]["reason"]
    assert tf_mix["5s"]["enabled"] is False and tf_mix["5s"]["reason"]
    assert tf_mix["1h"]["enabled"] is False and tf_mix["1h"]["reason"]
    assert tf_mix["1m"]["enabled"] is True
    assert tf_mix["1d"]["enabled"] is True
    ev_mix = {item["id"]: item for item in mixed_caps["eventModes"]}
    assert ev_mix["quotes"]["enabled"] is False and ev_mix["quotes"]["reason"]
    assert ev_mix["trades"]["enabled"] is False and ev_mix["trades"]["reason"]
    ib_mix = {item["id"]: item for item in mixed_caps["intrabarModes"]}
    assert ib_mix["tick"]["enabled"] is False and ib_mix["tick"]["reason"]
    assert mixed_caps["allowedPositionModes"] == ["net"]


# ── Task 6: Bar+Intrabar-Tick Streaming + analyze_strategy_run Fixes ─────────


def test_task6_bar_intrabar_tick_streaming_and_analyses_preserve_intrabar(tmp_path: Path):
    store = DataFreezeStore(tmp_path / "freeze")
    records = WorkRecords(tmp_path / "records")
    try:
        # Build 12 daily bars where each bar has a wide range [95, 105] and intrabar quotes visit 104 before 96
        base_ms = 1_704_067_200_000
        n_bars = 12
        opens_ms = base_ms + np.arange(n_bars, dtype=np.int64) * 86_400_000
        closes_ms = opens_ms + 23_400_000
        dates = pd.to_datetime(opens_ms, unit="ms", utc=True).strftime("%Y-%m-%d").tolist()
        bars = pd.DataFrame({
            "time": opens_ms,
            "openAt": opens_ms,
            "closeAt": closes_ms,
            "knownAt": closes_ms,
            "sessionDate": dates,
            "label": opens_ms,
            "instrumentId": ["vi2_fx"] * n_bars,
            "column": ["FX:EURUSD"] * n_bars,
            "open": np.full(n_bars, 100.0),
            "high": np.full(n_bars, 105.0),
            "low": np.full(n_bars, 95.0),
            "close": np.full(n_bars, 100.0),
            "volume": np.full(n_bars, 1000.0),
            "mp": np.ones(n_bars),
            "mv": np.ones(n_bars),
        })
        # Quotes inside every bar go 100 -> 104 (hits TP=103 FIRST!) -> 96 -> 100
        q_ts_list: list[int] = []
        q_px_list: list[float] = []
        for i in range(n_bars):
            o_ns = int(opens_ms[i]) * 1_000_000
            for offset_s, px in ((60, 100.0), (120, 104.0), (180, 96.0), (240, 100.0)):
                q_ts_list.append(o_ns + offset_s * NS_SEC)
                q_px_list.append(px)
        q_pq = _write_quote_parquet(
            tmp_path / "intrabar_q.parquet",
            np.asarray(q_ts_list, dtype=np.int64),
            np.asarray(q_px_list, dtype=np.float64),
            np.asarray(q_px_list, dtype=np.float64),
        )
        inst = {
            "instrumentId": "vi2_fx",
            "symbol": "FX:EURUSD",
            "column": "FX:EURUSD",
            "venueId": "FX",
            "assetClass": "fx",
            "marketType": "spot",
            "currency": "USD",
            "calendarId": "24_5",
        }
        fid = store.write_freeze_v3(
            fingerprint_payload={"intrabar_tick": True},
            timeframe="1d",
            start_date=dates[0],
            end_date=dates[-1],
            bars=bars,
            info={
                "annualization": 252,
                "instruments": [inst],
                "calendars": {"24_5": {"timezone": "UTC", "dayStart": "00:00", "sessions": {
                    dates[i]: [int(opens_ms[i]), int(closes_ms[i])] for i in range(n_bars)
                }}},
            },
            streams={"quotes": [{"srcPath": q_pq, "instrumentId": "vi2_fx", "rows": len(q_ts_list), "startNs": q_ts_list[0], "endNs": q_ts_list[-1]}]},
        )["freezeId"]

        run_store = RunStore(records)
        src_dir = tmp_path / "src_ib"
        src_dir.mkdir()
        (src_dir / "strategy.py").write_text(
            """class Strategy:
    def __init__(self):
        self.done = False
    def on_bars(self, ctx, bars):
        if not self.done and ctx.portfolio.position_qty("FX:EURUSD") == 0:
            ctx.broker.buy("FX:EURUSD", 1.0, stop_loss=97.0, take_profit=103.0)
            self.done = True
""",
            encoding="utf-8",
        )
        run_rec = {
            "id": "run-bar-ib-tick",
            "number": 1,
            "entry": "strategy.py",
            "runKind": "single",
            "freezeId": fid,
            "bindings": [],
            "untilLatest": False,
            "resolvedUntil": dates[-1],
            "directory": str(run_store.run_dir("run-bar-ib-tick")),
            "settings": {
                "data": {"timeframe": "1d"},
                "params": {},
                "run": {
                    "eventMode": "bars",
                    "intrabar": "tick",
                    "tickKind": "quotes",
                    "capital": 100_000.0,
                    "costs": {"commissionBps": 0.0, "halfSpreadAbs": 0.0, "halfSpreadBps": 0.0},
                    "exchange": {"liquidation": False},
                },
            },
        }
        services = SimpleNamespace(
            root=tmp_path,
            source=src_dir,
            common=tmp_path / "common",
            run_store=run_store,
            freeze_store=store,
            progress=lambda _p: None,
            entry=lambda r: (src_dir / r["entry"]).read_text(encoding="utf-8"),
        )
        res = asyncio.run(strategy_compute.compute_strategy_run(run_rec, {}, services))
        run_dir = run_store.run_dir("run-bar-ib-tick")
        rep = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
        # 1. Bar + intrabar='tick' streams Parquet tables & persists integer barCount
        assert rep["work"]["streamedTablesDir"] == str(run_dir / "tables")
        assert (run_dir / "tables" / "fills.parquet").is_file()
        assert rep["work"]["barCount"] == n_bars
        # Because intrabar ticks hit 104 (TP=103) BEFORE 96 (SL=97), return is POSITIVE (whereas pessimistic OHLC hits SL!)
        assert res["metrics"]["totalReturn"] > 0.0

        # 2. analyze_strategy_run preserves intrabar='tick' across lookahead, by_year, and cost_sensitivity!
        run_rec["effectiveSettings"] = res["effectiveSettings"]
        la = asyncio.run(strategy_compute.analyze_strategy_run("lookahead", {}, run_rec, services))
        assert la["data"]["status"] == "clean"
        by = asyncio.run(strategy_compute.analyze_strategy_run("by_year", {}, run_rec, services))
        assert len(by["data"]["years"]) == 1
        assert by["data"]["years"][0]["stats"]["totalReturn"] > 0.0
        cs = asyncio.run(
            strategy_compute.analyze_strategy_run("strategy_cost_sensitivity", {"costMultiples": [0.0, 1.0], "capitals": [100_000.0]}, run_rec, services)
        )
        assert cs["data"]["costMultiples"][0]["totalReturn"] > 0.0

        # 3. strategy_read backfills/preserves integer barCount
        work_part = asyncio.run(strategy_read.read_strategy_run_part("work", {}, run_rec, services, uncompacted=True))
        assert work_part is not None and work_part["data"]["barCount"] == n_bars
    finally:
        store.close()
        records.close()


def test_task6_bar_intrabar_magnifier_preserved_in_analyses(tmp_path: Path):
    store = DataFreezeStore(tmp_path / "freeze")
    records = WorkRecords(tmp_path / "records")
    try:
        base_ms = 1_704_067_200_000
        n_bars = 8
        opens_ms = base_ms + np.arange(n_bars, dtype=np.int64) * 86_400_000
        closes_ms = opens_ms + 23_400_000
        dates = pd.to_datetime(opens_ms, unit="ms", utc=True).strftime("%Y-%m-%d").tolist()
        bars = pd.DataFrame({
            "time": opens_ms, "openAt": opens_ms, "closeAt": closes_ms, "knownAt": closes_ms,
            "sessionDate": dates, "label": opens_ms, "instrumentId": ["vi2_fxm"] * n_bars,
            "column": ["FX:EURUSD"] * n_bars,
            "open": np.full(n_bars, 100.0), "high": np.full(n_bars, 105.0),
            "low": np.full(n_bars, 95.0), "close": np.full(n_bars, 100.0),
            "volume": np.full(n_bars, 1000.0), "mp": np.ones(n_bars), "mv": np.ones(n_bars),
        })
        sub_t, sub_ct, sub_o, sub_h, sub_l, sub_c, sub_v = [], [], [], [], [], [], []
        for i in range(n_bars):
            for idx, (o, h, low_p, c) in enumerate(((100.0, 104.0, 100.0, 103.5), (103.5, 103.5, 96.0, 100.0))):
                t0 = int(opens_ms[i]) * 1_000_000 + idx * NS_HOUR
                sub_t.append(t0)
                sub_ct.append(t0 + NS_HOUR)
                sub_o.append(o)
                sub_h.append(h)
                sub_l.append(low_p)
                sub_c.append(c)
                sub_v.append(500.0)
        mag_pq = tmp_path / "mag_1h.parquet"
        pq.write_table(
            pa.table({
                "time": pa.array(sub_t, type=pa.int64()),
                "close_time": pa.array(sub_ct, type=pa.int64()),
                "open": pa.array(sub_o, type=pa.float64()),
                "high": pa.array(sub_h, type=pa.float64()),
                "low": pa.array(sub_l, type=pa.float64()),
                "close": pa.array(sub_c, type=pa.float64()),
                "volume": pa.array(sub_v, type=pa.float64()),
            }),
            mag_pq,
        )
        inst = {
            "instrumentId": "vi2_fxm", "symbol": "FX:EURUSD", "column": "FX:EURUSD",
            "venueId": "FX", "assetClass": "fx", "marketType": "spot", "currency": "USD", "calendarId": "24_5",
        }
        fid = store.write_freeze_v3(
            fingerprint_payload={"intrabar_mag": True},
            timeframe="1d", start_date=dates[0], end_date=dates[-1], bars=bars,
            info={
                "annualization": 252,
                "instruments": [inst],
                "calendars": {"24_5": {"timezone": "UTC", "dayStart": "00:00", "sessions": {
                    dates[i]: [int(opens_ms[i]), int(closes_ms[i])] for i in range(n_bars)
                }}},
            },
            streams={"magnifier": [{"srcPath": mag_pq, "instrumentId": "vi2_fxm", "rows": len(sub_t), "startNs": sub_t[0], "endNs": sub_t[-1]}]},
        )["freezeId"]
        run_store = RunStore(records)
        src_dir = tmp_path / "src_mag"
        src_dir.mkdir()
        (src_dir / "strategy.py").write_text(
            'class Strategy:\n    def __init__(self):\n        self.done = False\n'
            '    def on_bars(self, ctx, bars):\n        if not self.done and ctx.portfolio.position_qty("FX:EURUSD") == 0:\n'
            '            ctx.broker.buy("FX:EURUSD", 1.0, stop_loss=97.0, take_profit=103.0)\n            self.done = True\n',
            encoding="utf-8",
        )
        run_rec = {
            "id": "run-bar-ib-mag", "number": 1, "entry": "strategy.py", "runKind": "single",
            "freezeId": fid, "bindings": [], "untilLatest": False, "resolvedUntil": dates[-1],
            "directory": str(run_store.run_dir("run-bar-ib-mag")),
            "settings": {
                "data": {"timeframe": "1d"}, "params": {},
                "run": {
                    "eventMode": "bars", "intrabar": "magnifier", "magnifierTimeframe": "1h",
                    "capital": 100_000.0,
                    "costs": {"commissionBps": 0.0, "halfSpreadAbs": 0.0, "halfSpreadBps": 0.0},
                    "exchange": {"liquidation": False},
                },
            },
        }
        services = SimpleNamespace(
            root=tmp_path, source=src_dir, common=tmp_path / "common", run_store=run_store,
            freeze_store=store, progress=lambda _p: None,
            entry=lambda r: (src_dir / r["entry"]).read_text(encoding="utf-8"),
        )
        res = asyncio.run(strategy_compute.compute_strategy_run(run_rec, {}, services))
        assert res["metrics"]["totalReturn"] > 0.0
        run_rec["effectiveSettings"] = res["effectiveSettings"]
        by = asyncio.run(strategy_compute.analyze_strategy_run("by_year", {}, run_rec, services))
        assert by["data"]["years"][0]["stats"]["totalReturn"] > 0.0
        cs = asyncio.run(
            strategy_compute.analyze_strategy_run("strategy_cost_sensitivity", {"costMultiples": [0.0], "capitals": [100_000.0]}, run_rec, services)
        )
        assert cs["data"]["costMultiples"][0]["totalReturn"] > 0.0
    finally:
        store.close()
        records.close()


def test_task6_pure_tick_sweep_expand_cell_and_analyses(tmp_path: Path):
    store = DataFreezeStore(tmp_path / "freeze")
    records = WorkRecords(tmp_path / "records")
    try:
        t0_ns = 1_704_067_200 * NS_SEC
        n_ticks = 60
        times = t0_ns + np.arange(n_ticks, dtype=np.int64) * 60 * NS_SEC
        bids = 100.0 + np.linspace(0.0, 6.0, n_ticks)
        q_pq = _write_quote_parquet(tmp_path / "tick_sweep.parquet", times, bids, bids + 0.02)
        inst = {
            "instrumentId": "vi2_fx_sw",
            "symbol": "FX:EURUSD",
            "column": "FX:EURUSD",
            "venueId": "FX",
            "assetClass": "fx",
            "marketType": "spot",
            "currency": "USD",
            "calendarId": "24_5",
        }
        fid = store.write_freeze_v3(
            fingerprint_payload={"tick_sweep_analysis": True},
            timeframe="quotes",
            start_date="2024-01-01",
            end_date="2024-01-01",
            bars=None,
            info={"eventMode": "quotes", "annualization": 252, "instruments": [inst], "calendars": {}},
            streams={"quotes": [{"srcPath": q_pq, "instrumentId": "vi2_fx_sw", "rows": n_ticks, "startNs": int(times[0]), "endNs": int(times[-1])}]},
        )["freezeId"]

        run_store = RunStore(records)
        src_dir = tmp_path / "src_tsw"
        src_dir.mkdir()
        (src_dir / "strategy.py").write_text(
            """import talyx_quant as q

EVERY = q.param("every", 10, min=1, max=50, step=1)


class Strategy:
    def __init__(self):
        self.every = int(EVERY)
        self.count = 0
    def on_tick(self, ctx, tick):
        self.count += 1
        if self.count == self.every:
            ctx.broker.buy(tick.symbol, 1.0)
        elif self.count == self.every + 15:
            ctx.broker.sell(tick.symbol, 1.0)
""",
            encoding="utf-8",
        )
        run_id = "run-tick-sweep-1"
        run_rec = {
            "id": run_id,
            "number": 1,
            "entry": "strategy.py",
            "runKind": "sweep",
            "freezeId": fid,
            "bindings": [],
            "untilLatest": False,
            "resolvedUntil": "2024-01-01",
            "directory": str(run_store.run_dir(run_id)),
            "settings": {
                "data": {"timeframe": "quotes"},
                "params": {"every": 10},
                "run": {
                    "eventMode": "quotes",
                    "capital": 10_000.0,
                    "costs": {"commissionBps": 0.0, "halfSpreadAbs": 0.0, "halfSpreadBps": 0.0},
                    "exchange": {"liquidation": False},
                },
            },
        }
        services = SimpleNamespace(
            root=tmp_path,
            source=src_dir,
            common=tmp_path / "common",
            run_store=run_store,
            freeze_store=store,
            progress=lambda _p: None,
            entry=lambda r: (src_dir / r["entry"]).read_text(encoding="utf-8"),
        )
        sweep_out = asyncio.run(
            strategy_compute.compute_strategy_run(
                run_rec, {"axes": [{"name": "every", "values": [5, 10]}], "metric": "totalReturn"}, services
            )
        )
        assert sweep_out["sweepSummary"]["completedCount"] == 2
        run_rec["effectiveSettings"] = sweep_out["effectiveSettings"]

        # 1. expand_cell on pure-tick sweep writes full cell report + daily.parquet + barCount
        exp = asyncio.run(strategy_compute.analyze_strategy_run("expand_cell", {"cell": 0}, run_rec, services))
        assert exp["data"]["reportBuilt"] is True
        assert exp["data"]["params"] == {"every": 5}
        cell_dir = run_store.cell_dir(run_id, 0)
        assert (cell_dir / "report.json").is_file()
        assert (cell_dir / "tables" / "daily.parquet").is_file()
        cell_rep = json.loads((cell_dir / "report.json").read_text(encoding="utf-8"))
        assert isinstance(cell_rep["work"]["barCount"], int)

        # 2. lookahead, by_year, and cost_sensitivity on pure-tick sweep cell succeed cleanly
        la = asyncio.run(strategy_compute.analyze_strategy_run("lookahead", {"cell": 0}, run_rec, services))
        assert la["data"]["status"] == "clean"
        by = asyncio.run(strategy_compute.analyze_strategy_run("by_year", {"cell": 0}, run_rec, services))
        assert len(by["data"]["years"]) == 1 and by["data"]["years"][0]["year"] == 2024
        cs = asyncio.run(
            strategy_compute.analyze_strategy_run(
                "strategy_cost_sensitivity",
                {"cell": 0, "costMultiples": [0.0, 2.0], "capitals": [10_000.0]},
                run_rec,
                services,
            )
        )
        assert len(cs["data"]["costMultiples"]) == 2
        assert len(cs["data"]["capitals"]) == 1
    finally:
        store.close()
        records.close()


def test_task1_strategy_adapter_prepare_forwards_source_and_ignores_data_event_mode():
    recorded: dict[str, Any] = {}

    class _FakeFreeze:
        async def freeze_bars(self, **kwargs):
            recorded.update(kwargs)
            return {"freezeId": "frz_fake123"}

    adapter = StrategyAdapter()
    run = {
        "settings": {
            "data": {
                "symbols": ["US:AAPL"],
                "timeframe": "1d",
                "start": "2024-01-01",
                "eventMode": "quotes",  # Must be ignored in favor of run.eventMode='bars'
                "source": "yahoo",
                "depthConflictResolution": "use_deeper_free_source",
            },
            "run": {"eventMode": "bars", "intrabar": "ohlc"},
        }
    }
    fid = asyncio.run(adapter.prepare(run, {}, SimpleNamespace(freeze=_FakeFreeze()), None))
    assert fid == "frz_fake123"
    assert recorded["source"] == "yahoo"
    assert recorded["replace_source"] is True
    assert recorded["timeframe"] == "1d"


# ── Audit Fix Regressions (A-H1, A-H2, A-H8, A-H9, A-M4, B-M5, A-L3, A-L8, B-L14) ──


def test_audit_ah1_execution_mode_validation_merge_and_trades_only_default():
    from modules.quant.backend import object_store, strategy_settings

    # 1. check() and effective() reject invalid mutually exclusive ExecutionMode combinations with ContractError (never bare ValueError)
    bad_combos = [
        {"eventMode": "bars", "intrabar": "ohlc", "magnifierTimeframe": "1m"},
        {"eventMode": "bars", "intrabar": "ohlc", "tickKind": "quotes"},
        {"eventMode": "bars", "intrabar": "magnifier", "tickKind": "quotes"},
        {"eventMode": "bars", "intrabar": "tick", "magnifierTimeframe": "1m"},
        {"eventMode": "quotes", "intrabar": "magnifier"},
        {"eventMode": "quotes", "magnifierTimeframe": "1m"},
        {"eventMode": "quotes", "tickKind": "trades"},
    ]
    for combo in bad_combos:
        with pytest.raises(ContractError) as exc_check:
            strategy_settings.check(combo)
        assert exc_check.value.code == "invalid_input"
        with pytest.raises(ContractError) as exc_eff:
            strategy_settings.effective("US", combo)
        assert exc_eff.value.code == "invalid_input"

    # 2. _merge_run_settings strips stale sibling keys on mode switch while preserving explicit contradictions
    merged_to_quotes = object_store._merge_run_settings(
        {"eventMode": "bars", "intrabar": "magnifier", "magnifierTimeframe": "1m", "capital": 50_000.0},
        {"eventMode": "quotes"},
    )
    assert merged_to_quotes == {"eventMode": "quotes", "capital": 50_000.0}
    assert strategy_settings.check(merged_to_quotes)["eventMode"] == "quotes"

    merged_to_tick = object_store._merge_run_settings(
        {"eventMode": "bars", "intrabar": "magnifier", "magnifierTimeframe": "1m"},
        {"intrabar": "tick", "tickKind": "trades"},
    )
    assert merged_to_tick == {"eventMode": "bars", "intrabar": "tick", "tickKind": "trades"}

    merged_to_ohlc = object_store._merge_run_settings(
        {"eventMode": "bars", "intrabar": "tick", "tickKind": "trades"},
        {"intrabar": "ohlc"},
    )
    assert merged_to_ohlc == {"eventMode": "bars", "intrabar": "ohlc"}

    # Explicit contradictory patch is preserved so check() raises invalid_input
    bad_patch = object_store._merge_run_settings({"eventMode": "bars"}, {"eventMode": "quotes", "intrabar": "magnifier"})
    with pytest.raises(ContractError) as exc_bad:
        strategy_settings.check(bad_patch)
    assert exc_bad.value.code == "invalid_input"

    # 3. trades-only capabilities default intrabar='tick' to tickKind='trades'
    trades_only_caps = {
        "eventModes": [
            {"id": "bars", "enabled": True},
            {"id": "quotes", "enabled": False},
            {"id": "trades", "enabled": True},
        ]
    }
    eff_crypto = strategy_settings.effective("CRYPTO_PERP", {"eventMode": "bars", "intrabar": "tick"}, capabilities=trades_only_caps)
    assert eff_crypto["tickKind"] == "trades"

    with pytest.raises(ContractError) as exc_unsupported:
        strategy_settings.effective("CRYPTO_PERP", {"eventMode": "bars", "intrabar": "tick", "tickKind": "quotes"}, capabilities=trades_only_caps)
    assert exc_unsupported.value.code == "unsupported"

    # 4. Precheck & StrategyAdapter.prepare resolve trades-only omitted tickKind to 'trades'
    seen_est: list[dict[str, Any]] = []

    class _TradesOnlyCtx:
        async def call(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            if action == "market.read_coverage":
                return {
                    "columns": [], "rows": [], "nextCursor": None,
                    "capabilities": {
                        "OKX:BTC-USDT-SWAP": {
                            "supportsSubMinute": True,
                            "supportsQuotesHistory": False,
                            "supportsTradesHistory": True,
                        }
                    },
                }
            if action == "market.estimate_fetch":
                seen_est.append(payload)
                return {"estimatedBytes": 100, "estimatedSeconds": 0.1, "paidRequired": False, "paidSources": [], "conflicts": []}
            raise AssertionError(f"Unexpected action {action}")

    obj = {
        "kind": "strategy",
        "settings": {
            "data": {"symbols": ["OKX:BTC-USDT-SWAP"], "timeframe": "1h", "start": "2024-01-01"},
            "run": {"eventMode": "bars", "intrabar": "tick"},
        },
    }
    asyncio.run(market_precheck.precheck_object_run(obj, {}, SimpleNamespace(ctx=_TradesOnlyCtx(), lists=None), None))
    assert seen_est
    assert any(spec.get("kind") == "trades" for spec in seen_est[0]["data"])
    assert not any(spec.get("kind") == "quotes" for spec in seen_est[0]["data"])


def test_audit_ah2_pure_tick_chart_layer_does_not_crash_on_empty_bars(tmp_path: Path):
    from modules.quant.backend.strategy_chart_layer import build_strategy_chart_layer

    store = DataFreezeStore(tmp_path / "freeze")
    records = WorkRecords(tmp_path / "records")
    try:
        t0_ns = 1_704_067_200 * NS_SEC
        times = t0_ns + np.arange(10, dtype=np.int64) * 10 * NS_SEC
        q_pq = _write_quote_parquet(tmp_path / "pure_tick_chart.parquet", times, np.full(10, 1.10), np.full(10, 1.1005))
        inst = {
            "instrumentId": "vi2_fx_chart",
            "symbol": "FX:EURUSD",
            "displaySymbol": "FX:EURUSD",
            "column": "FX:EURUSD",
            "venueId": "FX",
            "assetClass": "fx",
            "marketType": "spot",
            "currency": "USD",
            "calendarId": "24_5",
        }
        fid = store.write_freeze_v3(
            fingerprint_payload={"pure_tick_chart": True},
            timeframe="quotes",
            start_date="2024-01-01",
            end_date="2024-01-01",
            bars=None,
            info={"eventMode": "quotes", "annualization": 252, "instruments": [inst], "calendars": {}},
            streams={"quotes": [{"srcPath": q_pq, "instrumentId": "vi2_fx_chart", "rows": 10, "startNs": int(times[0]), "endNs": int(times[-1])}]},
        )["freezeId"]
        run_store = RunStore(records)
        run_id = "run-pure-tick-chart"
        run_dir = run_store.run_dir(run_id)
        (run_dir / "tables").mkdir(parents=True, exist_ok=True)
        pq.write_table(
            pa.table({
                "instrumentId": pa.array(["vi2_fx_chart", "vi2_fx_chart"], type=pa.string()),
                "time": pa.array([int(times[2] // 1_000_000), int(times[8] // 1_000_000)], type=pa.int64()),
                "side": pa.array(["buy", "sell"], type=pa.string()),
                "price": pa.array([1.1005, 1.1010], type=pa.float64()),
                "quantity": pa.array([1000.0, 1000.0], type=pa.float64()),
            }),
            run_dir / "tables" / "fills.parquet",
        )
        (run_dir / "report.json").write_text(
            json.dumps({"work": {"equity": [[int(times[0] // 1_000_000), 10_000.0], [int(times[-1] // 1_000_000), 10_050.0]]}}),
            encoding="utf-8",
        )
        run = {
            "id": run_id,
            "name": "Tick Strat",
            "number": 1,
            "freezeId": fid,
            "assetClass": "fx",
            "symbols": {"instruments": [inst]},
            "settings": {"data": {"timeframe": "quotes", "start": "2024-01-01"}, "run": {"eventMode": "quotes"}},
            "resolvedUntil": "2024-01-01",
        }
        services = SimpleNamespace(run_store=run_store, freeze_store=store, ctx=None)
        res = asyncio.run(build_strategy_chart_layer(run, {}, services))
        assert res["part"] == "chartLayer"
        layer = res["data"]["layer"]
        assert layer["instrumentId"] == "vi2_fx_chart"
        assert layer["timeframe"] == "1s"
        assert len(layer["markers"]) == 2
        assert any(p["key"] == "equity" for p in layer["panes"])
    finally:
        store.close()
        records.close()


def test_audit_ah8_al3_pure_tick_sweep_and_wf_forward_aux_common_dir_and_prefix_params(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = DataFreezeStore(tmp_path / "freeze")
    records = WorkRecords(tmp_path / "records")
    try:
        t0_ns = 1_704_067_200 * NS_SEC
        times = t0_ns + np.arange(20, dtype=np.int64) * 60 * NS_SEC
        q_pq = _write_quote_parquet(tmp_path / "aux_sw.parquet", times, np.full(20, 100.0), np.full(20, 100.1))
        inst = {
            "instrumentId": "vi2_us_sw",
            "symbol": "US:AAPL",
            "column": "US:AAPL",
            "venueId": "US",
            "assetClass": "equity",
            "marketType": "spot",
            "currency": "USD",
            "calendarId": "XNYS",
        }
        fid = store.write_freeze_v3(
            fingerprint_payload={"aux_sweep_wf": True},
            timeframe="quotes",
            start_date="2024-01-02",
            end_date="2024-01-03",
            bars=None,
            info={
                "eventMode": "quotes",
                "annualization": 252,
                "instruments": [inst],
                "calendars": {
                    "XNYS": {
                        "timezone": "America/New_York",
                        "dayStart": "00:00",
                        "sessions": {"2024-01-02": [1_704_205_800_000, 1_704_229_200_000]},
                    }
                },
            },
            extras={
                "corporate_actions": {
                    "kind": "corporate_actions",
                    "byInstrument": {"vi2_us_sw": [{"exDate": "2024-01-02", "ratio": 2.0, "cashDividend": 1.0}]},
                },
                "open_interest": {
                    "kind": "open_interest",
                    "byInstrument": {"vi2_us_sw": [{"time": 1_704_067_200_000, "value": 55.0}]},
                },
            },
            streams={"quotes": [{"srcPath": q_pq, "instrumentId": "vi2_us_sw", "rows": 20, "startNs": int(times[0]), "endNs": int(times[-1])}]},
        )["freezeId"]
        run_store = RunStore(records)
        src_dir = tmp_path / "src_aux"
        src_dir.mkdir()
        (src_dir / "strategy.py").write_text(
            'import talyx_quant as q\nSHARPE = q.param("sharpe", 1, min=1, max=5)\n'
            'class Strategy:\n    def on_tick(self, ctx, tick): pass\n',
            encoding="utf-8",
        )
        captured_sweep: dict[str, Any] = {}
        captured_wf: dict[str, Any] = {}

        def _fake_tick_sweep(specs, axes, cfg, **kwargs):
            captured_sweep.update(kwargs)
            return {
                "total": 2,
                "completed": 2,
                "failed": 0,
                "best": {"index": 0, "value": 1.5, "params": {"sharpe": 1}},
                "cells": [
                    {"index": 0, "state": "completed", "params": {"sharpe": 1}, "metrics": {"sharpe": 1.5, "trades": 2}, "error": None},
                    {"index": 1, "state": "completed", "params": {"sharpe": 2}, "metrics": {"sharpe": 1.2, "trades": 3}, "error": None},
                ],
            }

        def _fake_tick_wf(specs, axes, cfg, **kwargs):
            captured_wf.update(kwargs)
            return {
                "windows": [{"window": 1, "pickedParams": {"sharpe": 1}}],
                "stitchedStats": {"totalReturn": 0.05, "sharpe": 1.1},
                "efficiency": 0.9,
                "runResult": None,
            }

        monkeypatch.setattr(strategy_compute, "run_tick_mmap_sweep", _fake_tick_sweep)
        monkeypatch.setattr(strategy_compute, "run_tick_walk_forward", _fake_tick_wf)

        common_dir = tmp_path / "common"
        common_dir.mkdir()
        services = SimpleNamespace(
            root=tmp_path, source=src_dir, common=common_dir, run_store=run_store,
            freeze_store=store, progress=lambda _p: None,
            entry=lambda r: (src_dir / r["entry"]).read_text(encoding="utf-8"),
        )
        base_rec = {
            "number": 1, "entry": "strategy.py", "freezeId": fid, "bindings": [],
            "untilLatest": False, "resolvedUntil": "2024-01-03",
            "settings": {"data": {"timeframe": "quotes"}, "params": {"sharpe": 1}, "run": {"eventMode": "quotes", "capital": 10_000.0}},
        }

        # 1. Pure-tick sweep passes common_dir + tick_aux and prefixes colliding param name 'sharpe' -> 'param.sharpe'
        sw_rec = {**base_rec, "id": "run-tick-sw-aux", "runKind": "sweep"}
        asyncio.run(strategy_compute.compute_strategy_run(sw_rec, {"axes": [{"name": "sharpe", "values": [1, 2]}]}, services))
        assert captured_sweep["common_dir"] == str(common_dir)
        assert captured_sweep["corporate_actions"] is not None
        assert captured_sweep["session_boundaries"] is not None
        assert "open_interest" in captured_sweep["extra_series"]
        assert "fx_events" in captured_sweep and "funding_events" in captured_sweep
        cells_tbl = pq.read_table(run_store.run_dir("run-tick-sw-aux") / "tables" / "cells.parquet").to_pydict()
        assert "param.sharpe" in cells_tbl
        assert cells_tbl["param.sharpe"] == [1, 2]
        assert cells_tbl["sharpe"] == [1.5, 1.2]

        # 2. Pure-tick walk-forward passes common_dir + tick_aux
        wf_rec = {**base_rec, "id": "run-tick-wf-aux", "runKind": "walk_forward"}
        asyncio.run(strategy_compute.compute_strategy_run(wf_rec, {"axes": [{"name": "sharpe", "values": [1, 2]}], "unit": "hour", "trainLength": 1, "testLength": 1}, services))
        assert captured_wf["common_dir"] == str(common_dir)
        assert captured_wf["corporate_actions"] is not None
        assert captured_wf["session_boundaries"] is not None
        assert "open_interest" in captured_wf["extra_series"]
        assert "fx_events" in captured_wf and "funding_events" in captured_wf
    finally:
        store.close()
        records.close()


def test_audit_ah9_multicalendar_us_crypto_corporate_action_monotonic_alignment(tmp_path: Path):
    store = DataFreezeStore(tmp_path / "freeze")
    try:
        us_id, btc_id = "vi2_us_mc", "vi2_btc_mc"
        us_inst = {
            "instrumentId": us_id, "symbol": "US:AAPL", "column": "US:AAPL", "venueId": "US",
            "assetClass": "equity", "marketType": "spot", "currency": "USD", "calendarId": "XNYS",
            "timezone": "America/New_York", "dayStart": "00:00",
        }
        btc_inst = {
            "instrumentId": btc_id, "symbol": "OKX:BTC-USDT", "column": "OKX:BTC-USDT", "venueId": "OKX",
            "assetClass": "crypto", "marketType": "spot", "currency": "USDT", "calendarId": "24_7",
            "timezone": "UTC", "dayStart": "00:00",
        }
        # Leading Crypto day (2024-01-01) + interleaved US (14:30Z-21:00Z) & Crypto (00:00Z-24:00Z) across 2024-01-02..04
        # Notice closeAt order makes open_ns non-monotonic: US Jan 2 opens 14:30Z (closes 21:00Z) before BTC Jan 2 (opens 00:00Z, closes Jan 3 00:00Z)!
        rows = [
            # BTC 2024-01-01 (leading bar before US starts)
            {"time": 1_704_067_200_000, "openAt": 1_704_067_200_000, "closeAt": 1_704_153_600_000, "knownAt": 1_704_153_600_000, "sessionDate": "2024-01-01", "label": 1_704_067_200_000, "instrumentId": btc_id, "column": "OKX:BTC-USDT", "open": 42000.0, "high": 42500.0, "low": 41800.0, "close": 42200.0, "volume": 100.0, "mp": 1.0, "mv": 1.0},
            # US 2024-01-02 (14:30Z - 21:00Z)
            {"time": 1_704_205_800_000, "openAt": 1_704_205_800_000, "closeAt": 1_704_229_200_000, "knownAt": 1_704_229_200_000, "sessionDate": "2024-01-02", "label": 1_704_205_800_000, "instrumentId": us_id, "column": "US:AAPL", "open": 200.0, "high": 202.0, "low": 198.0, "close": 200.0, "volume": 1000.0, "mp": 1.0, "mv": 1.0},
            # BTC 2024-01-02 (00:00Z - Jan 3 00:00Z)
            {"time": 1_704_153_600_000, "openAt": 1_704_153_600_000, "closeAt": 1_704_240_000_000, "knownAt": 1_704_240_000_000, "sessionDate": "2024-01-02", "label": 1_704_153_600_000, "instrumentId": btc_id, "column": "OKX:BTC-USDT", "open": 42200.0, "high": 43000.0, "low": 42000.0, "close": 42800.0, "volume": 120.0, "mp": 1.0, "mv": 1.0},
            # US 2024-01-03 EX-DATE (2:1 split + $2 cash dividend -> raw drops from 200 to 99)
            {"time": 1_704_292_200_000, "openAt": 1_704_292_200_000, "closeAt": 1_704_315_600_000, "knownAt": 1_704_315_600_000, "sessionDate": "2024-01-03", "label": 1_704_292_200_000, "instrumentId": us_id, "column": "US:AAPL", "open": 99.0, "high": 100.0, "low": 98.0, "close": 99.0, "volume": 2000.0, "mp": 1.0, "mv": 1.0},
            # BTC 2024-01-03 (00:00Z - Jan 4 00:00Z)
            {"time": 1_704_240_000_000, "openAt": 1_704_240_000_000, "closeAt": 1_704_326_400_000, "knownAt": 1_704_326_400_000, "sessionDate": "2024-01-03", "label": 1_704_240_000_000, "instrumentId": btc_id, "column": "OKX:BTC-USDT", "open": 42800.0, "high": 43500.0, "low": 42500.0, "close": 43200.0, "volume": 130.0, "mp": 1.0, "mv": 1.0},
            # US 2024-01-04
            {"time": 1_704_378_600_000, "openAt": 1_704_378_600_000, "closeAt": 1_704_402_000_000, "knownAt": 1_704_402_000_000, "sessionDate": "2024-01-04", "label": 1_704_378_600_000, "instrumentId": us_id, "column": "US:AAPL", "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 1900.0, "mp": 1.0, "mv": 1.0},
        ]
        fid = store.write_freeze(
            fingerprint_payload={"multical_ca": True},
            timeframe="1d",
            start_date="2024-01-01",
            end_date="2024-01-04",
            bars=pd.DataFrame(rows),
            info={
                "annualization": 365,
                "instruments": [us_inst, btc_inst],
                "calendars": {
                    "XNYS": {"timezone": "America/New_York", "dayStart": "00:00", "sessions": {
                        "2024-01-02": [1_704_205_800_000, 1_704_229_200_000],
                        "2024-01-03": [1_704_292_200_000, 1_704_315_600_000],
                        "2024-01-04": [1_704_378_600_000, 1_704_402_000_000],
                    }},
                    "24_7": {"timezone": "UTC", "dayStart": "00:00", "sessions": {
                        "2024-01-01": [1_704_067_200_000, 1_704_153_600_000],
                        "2024-01-02": [1_704_153_600_000, 1_704_240_000_000],
                        "2024-01-03": [1_704_240_000_000, 1_704_326_400_000],
                    }},
                },
            },
        )["freezeId"]

        ca_payload = {
            us_id: [{"exDate": "2024-01-03", "ratio": 2.0, "cashDividend": 2.0, "knownAt": "2024-01-03T00:00:00Z"}]
        }
        md, _, _ = strategy_inputs.load_market_data_from_freeze(
            store, fid, {"capital": 100_000.0, "currency": "USD"}, corporate_actions_payload=ca_payload
        )
        # 1. Every column of md.session_ids MUST be strictly monotonic non-decreasing!
        for s in range(md.n_symbols):
            assert np.all(np.diff(md.session_ids[:, s]) >= 0), f"Non-monotonic session_ids for sym {s}: {md.session_ids[:, s]}"

        # 2. Corporate action aligns to exact US 2024-01-03 bar (row 3 in closeAt timeline)
        assert len(md.corporate_actions[0]) == 1
        act = md.corporate_actions[0][0]
        assert act.ex_time_ns == 1_704_292_200_000 * 1_000_000
        assert act.ex_session_id == md.session_ids[3, 0]

        # 3. Exact multipliers: US Jan 2 bar (row 1) is adjusted by ((200-2)/200)/2 = 0.495; US Jan 3+ (rows 3,5) stay 1.0!
        assert md.mp[1, 0] == pytest.approx(0.495, rel=1e-9)
        assert md.mv[1, 0] == pytest.approx(0.5, rel=1e-9)
        assert md.mp[3, 0] == pytest.approx(1.0)
        assert md.mp[5, 0] == pytest.approx(1.0)
        assert md.bwd_close[1, 0] == pytest.approx(99.0, rel=1e-9)
    finally:
        store.close()


def test_audit_am4_mixed_v3_tick_routing_irx_benchmark_verify_extras_and_tick_wf_analyses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from modules.quant.backend import strategy_validation

    store = DataFreezeStore(tmp_path / "freeze")
    records = WorkRecords(tmp_path / "records")
    try:
        t0_ns = 1_704_205_800 * NS_SEC  # 2024-01-02T14:30:00Z
        # 3 days of quotes so daily returns & benchmark align cleanly
        times = np.concatenate([
            t0_ns + np.arange(5, dtype=np.int64) * 60 * NS_SEC,
            t0_ns + NS_DAY + np.arange(5, dtype=np.int64) * 60 * NS_SEC,
            t0_ns + 2 * NS_DAY + np.arange(5, dtype=np.int64) * 60 * NS_SEC,
        ])
        bids = np.linspace(100.0, 106.0, len(times))
        q_pq = _write_quote_parquet(tmp_path / "mixed_quotes.parquet", times, bids, bids + 0.02)
        us_inst = {
            "instrumentId": "vi2_us_mix", "symbol": "US:AAPL", "column": "US:AAPL", "venueId": "US",
            "assetClass": "equity", "marketType": "spot", "currency": "USD", "calendarId": "XNYS",
            "timezone": "America/New_York", "dayStart": "00:00",
        }
        # Mixed v3 freeze with BOTH bars AND quotes + ^IRX riskFree + US:SPY benchmark
        bars_df = pd.DataFrame({
            "time": [1_704_205_800_000], "openAt": [1_704_205_800_000], "closeAt": [1_704_229_200_000],
            "knownAt": [1_704_229_200_000], "sessionDate": ["2024-01-02"], "label": [1_704_205_800_000],
            "instrumentId": ["vi2_us_mix"], "column": ["US:AAPL"],
            "open": [100.0], "high": [101.0], "low": [99.0], "close": [100.5], "volume": [100.0], "mp": [1.0], "mv": [1.0],
        })
        rf_rows = [
            {"label": 1_704_153_600_000, "closeAt": 1_704_153_600_000, "knownAt": 1_704_153_600_000, "close": 5.0},
            {"label": 1_704_240_000_000, "closeAt": 1_704_240_000_000, "knownAt": 1_704_240_000_000, "close": 5.2},
            {"label": 1_704_326_400_000, "closeAt": 1_704_326_400_000, "knownAt": 1_704_326_400_000, "close": 5.4},
        ]
        bench_rows = [
            {"label": 1_704_153_600_000, "closeAt": 1_704_153_600_000, "knownAt": 1_704_153_600_000, "close": 470.0},
            {"label": 1_704_240_000_000, "closeAt": 1_704_240_000_000, "knownAt": 1_704_240_000_000, "close": 475.0},
            {"label": 1_704_326_400_000, "closeAt": 1_704_326_400_000, "knownAt": 1_704_326_400_000, "close": 480.0},
        ]
        fid = store.write_freeze_v3(
            fingerprint_payload={"mixed_v3_tick": True},
            timeframe="1d",
            start_date="2024-01-02",
            end_date="2024-01-04",
            bars=bars_df,
            info={
                "eventMode": "quotes",
                "annualization": 252,
                "instruments": [us_inst],
                "calendars": {"XNYS": {"timezone": "America/New_York", "dayStart": "00:00", "sessions": {
                    "2024-01-02": [1_704_205_800_000, 1_704_229_200_000],
                    "2024-01-03": [1_704_292_200_000, 1_704_315_600_000],
                    "2024-01-04": [1_704_378_600_000, 1_704_402_000_000],
                }}},
            },
            extras={
                "riskFree": {"kind": "riskFree", "byInstrument": {"^IRX": {"rows": rf_rows}}},
                "benchmark": {"kind": "benchmark", "byInstrument": {"US:SPY": {"rows": bench_rows}}},
            },
            streams={"quotes": [{"srcPath": q_pq, "instrumentId": "vi2_us_mix", "rows": len(times), "startNs": int(times[0]), "endNs": int(times[-1])}]},
        )["freezeId"]

        run_store = RunStore(records)
        src_dir = tmp_path / "src_mix"
        src_dir.mkdir()
        (src_dir / "strategy.py").write_text(
            'class Strategy:\n    def __init__(self):\n        self.n = 0\n'
            '    def on_tick(self, ctx, tick):\n        self.n += 1\n'
            '        if self.n == 1:\n            ctx.broker.buy(tick.symbol, 10.0)\n',
            encoding="utf-8",
        )
        run_rec = {
            "id": "run-mixed-tick", "number": 1, "entry": "strategy.py", "runKind": "single",
            "freezeId": fid, "bindings": [], "untilLatest": False, "resolvedUntil": "2024-01-04",
            "directory": str(run_store.run_dir("run-mixed-tick")),
            "settings": {
                "data": {"timeframe": "quotes", "extras": ["open_interest"], "derivedSeries": [{"provider": "p", "key": "k"}]},
                "params": {},
                "run": {
                    "eventMode": "quotes",
                    "capital": 100_000.0,
                    "riskFree": {"basis": "irx"},
                    "benchmark": {"kind": "symbol", "symbol": "US:SPY"},
                },
            },
        }
        services = SimpleNamespace(
            root=tmp_path, source=src_dir, common=tmp_path / "common", run_store=run_store,
            freeze_store=store, progress=lambda _p: None,
            entry=lambda r: (src_dir / r["entry"]).read_text(encoding="utf-8"),
        )
        # 1. Routes directly to pure-tick (NOT bar mode) even though mixed v3 freeze also has bars!
        res = asyncio.run(strategy_compute.compute_strategy_run(run_rec, {}, services))
        assert res["tested"]["eventMode"] == "quotes"
        assert res["tested"]["ticks"] == len(times)
        rep = json.loads((run_store.run_dir("run-mixed-tick") / "report.json").read_text(encoding="utf-8"))
        # 2. Pure-tick report resolves ^IRX riskFree and US:SPY symbol benchmark
        assert rep["sections"]["summary"]["riskFree"]["basis"] == "irx"
        assert rep["sections"]["summary"]["benchmarkLabel"] == "US:SPY"
        assert len(rep["work"]["benchmark"]) >= 2
        assert rep["work"]["stats"].get("benchmarkCagr") is not None

        # 3. verify_on_ticks prepare_analysis forwards original extras & derivedSeries to freeze_ticks
        recorded_vt: dict[str, Any] = {}

        class _FakeFreezeTicks:
            async def freeze_ticks(self, **kwargs):
                recorded_vt.update(kwargs)
                return {"freezeId": "frz_vt"}

        adapter = StrategyAdapter()
        vt_services = SimpleNamespace(ctx=SimpleNamespace(actions={}), freeze=_FakeFreezeTicks(), freeze_store=store)
        out_vt = asyncio.run(adapter.prepare_analysis("verify_on_ticks", {"tickKind": "quotes"}, run_rec, vt_services, None))
        assert out_vt["verifyFreezeId"] == "frz_vt"
        assert "corporate_actions" in recorded_vt["extras"]
        assert "funding" in recorded_vt["extras"]
        assert "open_interest" in recorded_vt["extras"]
        assert recorded_vt["derived_series"] == [{"provider": "p", "key": "k"}]

        # 4. Pure-tick WF lookahead & by_year dispatch to WF branches (not fixed-param single)
        wf_calls: list[dict[str, Any]] = []
        sample_res = SimpleNamespace(
            fills=[],
            trades=[],
            ledger=[],
            daily_session_ids=np.array([738887, 738888, 738889], dtype=np.int32),
            daily_times_ns=np.array([t0_ns, t0_ns + NS_DAY, t0_ns + 2 * NS_DAY], dtype=np.int64),
            daily_close_times_ns=np.array([t0_ns, t0_ns + NS_DAY, t0_ns + 2 * NS_DAY], dtype=np.int64),
            daily_equity=np.array([100_000.0, 100_500.0, 101_000.0, 101_500.0], dtype=np.float64),
            subdaily_times_ns=np.array([t0_ns, t0_ns + NS_DAY], dtype=np.int64),
            subdaily_equity=np.array([100_000.0, 100_500.0, 101_000.0], dtype=np.float64),
            final_equity=101_500.0,
            stats={"totalReturn": 0.015},
            costs={"total": 0.0},
        )

        def _fake_val_wf(specs, axes, cfg, **kwargs):
            wf_calls.append(kwargs)
            return {
                "windows": [{"window": 1, "pickedParams": {"p": 1}}],
                "stitchedStats": {"totalReturn": 0.015},
                "runResult": sample_res,
            }

        monkeypatch.setattr(strategy_validation, "run_tick_walk_forward", _fake_val_wf)
        wf_run_rec = {
            **run_rec,
            "id": "run-tick-wf-val",
            "runKind": "walk_forward",
            "effectiveSettings": {
                "run": run_rec["settings"]["run"],
                "walkForward": {"axes": [{"name": "p", "values": [1, 2]}], "unit": "hour", "trainLength": 12, "testLength": 6, "windowType": "rolling", "pickBy": "sharpe"},
            },
        }
        la_wf = asyncio.run(strategy_compute.analyze_strategy_run("lookahead", {}, wf_run_rec, services))
        assert la_wf["data"]["scope"] == "walk_forward_selection_and_execution"
        assert la_wf["data"]["status"] == "clean"
        assert len(wf_calls) == 2
        assert all("corporate_actions" in c and "fx_events" in c and "common_dir" in c for c in wf_calls)

        wf_calls.clear()
        by_wf = asyncio.run(strategy_compute.analyze_strategy_run("by_year", {}, wf_run_rec, services))
        assert len(wf_calls) == 1
        assert len(by_wf["data"]["years"]) == 1 and by_wf["data"]["years"][0]["year"] == 2024

        # 5. _replay_bar_strategy_on_ticks resolves frozen ^IRX and drops stale magnifierTimeframe
        (src_dir / "bar_strat.py").write_text(
            'class Strategy:\n    def on_bar(self, ctx, bar):\n        if ctx.portfolio.position(bar.symbol) == 0:\n            ctx.broker.buy(bar.symbol, 10.0)\n',
            encoding="utf-8",
        )
        bar_3d = pd.DataFrame([
            {"time": 1_704_205_800_000, "openAt": 1_704_205_800_000, "closeAt": 1_704_229_200_000, "knownAt": 1_704_229_200_000, "sessionDate": "2024-01-02", "label": 1_704_205_800_000, "instrumentId": "vi2_us_mix", "column": "US:AAPL", "open": 100.0, "high": 101.0, "low": 99.5, "close": 100.8, "volume": 100.0, "mp": 1.0, "mv": 1.0},
            {"time": 1_704_292_200_000, "openAt": 1_704_292_200_000, "closeAt": 1_704_315_600_000, "knownAt": 1_704_315_600_000, "sessionDate": "2024-01-03", "label": 1_704_292_200_000, "instrumentId": "vi2_us_mix", "column": "US:AAPL", "open": 101.0, "high": 103.5, "low": 100.5, "close": 103.0, "volume": 100.0, "mp": 1.0, "mv": 1.0},
            {"time": 1_704_378_600_000, "openAt": 1_704_378_600_000, "closeAt": 1_704_402_000_000, "knownAt": 1_704_402_000_000, "sessionDate": "2024-01-04", "label": 1_704_378_600_000, "instrumentId": "vi2_us_mix", "column": "US:AAPL", "open": 103.0, "high": 106.5, "low": 102.5, "close": 106.0, "volume": 100.0, "mp": 1.0, "mv": 1.0},
        ])
        bar_fid = store.write_freeze_v3(
            fingerprint_payload={"bar_irx_verify": True},
            timeframe="1d",
            start_date="2024-01-02",
            end_date="2024-01-04",
            bars=bar_3d,
            info={
                "annualization": 252,
                "instruments": [us_inst],
                "calendars": {"XNYS": {"timezone": "America/New_York", "dayStart": "00:00", "sessions": {
                    "2024-01-02": [1_704_205_800_000, 1_704_229_200_000],
                    "2024-01-03": [1_704_292_200_000, 1_704_315_600_000],
                    "2024-01-04": [1_704_378_600_000, 1_704_402_000_000],
                }}},
            },
            extras={"riskFree": {"kind": "riskFree", "byInstrument": {"^IRX": {"rows": rf_rows}}}},
            streams={"quotes": [{"srcPath": q_pq, "instrumentId": "vi2_us_mix", "rows": len(times), "startNs": int(times[0]), "endNs": int(times[-1])}]},
        )["freezeId"]
        seen_rf: list[Any] = []
        orig_ce = strategy_compute.ClockEngine

        def _spy_ce(md_arg, strat_arg, cfg_arg):
            seen_rf.append(cfg_arg.risk_free_per_day)
            return orig_ce(md_arg, strat_arg, cfg_arg)

        monkeypatch.setattr(strategy_compute, "ClockEngine", _spy_ce)
        bar_run_rec = {
            "id": "run-bar-mag-verify", "number": 2, "entry": "bar_strat.py", "runKind": "single",
            "freezeId": bar_fid, "bindings": [], "untilLatest": False, "resolvedUntil": "2024-01-04",
            "metrics": {"sharpe": 1.0},
            "settings": {
                "data": {"timeframe": "1d"},
                "params": {},
                "run": {"eventMode": "bars", "intrabar": "magnifier", "magnifierTimeframe": "1m", "capital": 100_000.0, "riskFree": {"basis": "irx"}},
            },
        }
        vt_res = asyncio.run(strategy_compute.analyze_strategy_run("verify_on_ticks", {"verifyFreezeId": bar_fid, "tickKind": "quotes"}, bar_run_rec, services))
        assert vt_res["kind"] == "verify_on_ticks"
        assert vt_res["data"]["computed"] is True
        assert len(seen_rf) == 1
        assert isinstance(seen_rf[0], np.ndarray) and float(np.mean(seen_rf[0])) > 0.0
    finally:
        store.close()
        records.close()


def test_audit_bm5_coverage_batched_by_25_and_al8_fill_and_bl14_multibatch_paid():
    from modules.quant.backend import data_freeze, market_inputs

    # 1. B-M5: 60 symbols batched into 25 + 25 + 10 for capabilities, coverage, and tick coverage
    instruments = [{"instrumentId": f"vi2_s{i:03d}", "symbol": f"US:S{i:03d}"} for i in range(60)]
    cap_batches: list[int] = []
    cov_batches: list[int] = []

    class _BatchCtx:
        async def call(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            assert action == "market.read_coverage"
            syms = payload["symbols"]
            assert len(syms) <= 25
            if payload.get("limit") == 1:
                cap_batches.append(len(syms))
                return {"columns": [], "rows": [], "nextCursor": None, "capabilities": {s: {"supportsSubMinute": False} for s in syms}}
            cov_batches.append(len(syms))
            return {
                "columns": [{"name": "instrumentId"}, {"name": "capability"}, {"name": "local"}],
                "rows": [[s, payload.get("data") or "bars", {"range": {"start": 1_704_067_200_000, "end": 1_704_153_600_000}}] for s in syms],
                "nextCursor": None,
            }

    caps = asyncio.run(strategy_capabilities._fetch_coverage_capabilities(_BatchCtx(), instruments))
    assert cap_batches == [25, 25, 10]
    assert caps is not None and len(caps) == 60

    rows = asyncio.run(market_inputs.coverage(_BatchCtx(), instruments, "bars"))
    assert cov_batches == [25, 25, 10]
    assert len(rows) == 60

    cov_batches.clear()
    tick_map = asyncio.run(data_freeze._fetch_tick_coverage_map(_BatchCtx(), [i["instrumentId"] for i in instruments], "quotes"))
    assert cov_batches == [25, 25, 10]
    assert len(tick_map) == 60

    # 2. A-L8: _prepare_tick_freeze passes fill="none" when autoFillTicks is False and "missing" when True
    recorded_fills: list[str] = []

    class _FakeTickFreeze:
        async def freeze_ticks(self, **kwargs):
            recorded_fills.append(kwargs["fill"])
            return {"freezeId": "frz_tick_fill"}

    adapter = StrategyAdapter()
    svc_fake = SimpleNamespace(ctx=SimpleNamespace(actions={}), freeze=_FakeTickFreeze())
    for auto_fill, expected in ((False, "none"), (True, "missing")):
        run_cfg = {
            "settings": {
                "data": {"symbols": ["FX:EURUSD"], "start": "2024-01-01", "autoFillTicks": auto_fill},
                "run": {"eventMode": "quotes"},
            }
        }
        asyncio.run(adapter.prepare(run_cfg, {}, svc_fake, None))
        assert recorded_fills[-1] == expected

    # 3. B-L14: Multiple paid batches expose paidRequests, batchCount, requiresBatchAuthorization, and batchNote
    class _MultiPaidCtx:
        async def call(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            assert action == "market.estimate_fetch"
            return {
                "estimatedBytes": 1000,
                "estimatedSeconds": 1.0,
                "paidRequired": True,
                "paidSources": ["databento"],
                "conflicts": [],
            }

    with pytest.raises(ContractError) as exc_paid:
        asyncio.run(
            market_precheck.precheck_market_fetch(
                _MultiPaidCtx(),
                symbols=["US:AAPL"],
                data_cfg={"timeframe": "1m"},
                run_cfg={"eventMode": "bars", "benchmark": {"kind": "symbol", "symbol": "US:SPY"}, "riskFree": {"basis": "irx"}},
                object_kind="strategy",
                start="2024-01-01",
            )
        )
    err = exc_paid.value
    assert err.code == "payment_required"
    assert err.details["batchCount"] == 2
    assert err.details["requiresBatchAuthorization"] is True
    assert len(err.details["paidRequests"]) == 2
    assert err.details["paidRequests"] == err.details["requests"]
    assert err.details["batchNote"]
    assert err.details["remedy"]["input"] == err.details["paidRequests"][0]
    assert err.details["remedy"]["props"]["requests"] == err.details["paidRequests"]
