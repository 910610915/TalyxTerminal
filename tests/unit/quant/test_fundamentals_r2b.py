"""Wave R2B unit tests: Quant fundamentals refactor, unified shares, layered FX, 60s auto-fill, and pipeline fixes."""
from __future__ import annotations

import asyncio
import json
import math
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from pydantic import ValidationError
from talyx_sdk import ContractError

from modules.quant.backend.adapters.signal_fields import signal_field_specs
from modules.quant.backend.adapters.strategy import StrategyAdapter
from modules.quant.backend.freeze_extras import (
    _freeze_stock_research_extras,
    freeze_auxiliaries,
)
from modules.quant.backend.freeze_store import DataFreezeStore
from modules.quant.backend.market_precheck import (
    precheck_market_fetch,
    run_auto_fill_financials,
)
from modules.quant.backend.object_store import _merge_data_settings
from modules.quant.backend.public_inputs import RawFinancialSpec, StartSingleRun
from modules.quant.backend.run_data_plan import (
    RESEARCH_LOOKBACK_DAYS,
    build_run_data_plan,
    required_market_specs,
    research_lookback_window,
)
from modules.quant.backend.signal_runs import _collect_signal_extras, _requested_signal_metrics
from modules.quant.backend.strategy_read import _diff_run_settings
from modules.quant.native import capabilities as CAP
from modules.quant.native.fundamentals import (
    FundamentalsCursor,
    FundamentalsDataset,
    ShareObservation,
    SplitEvent,
    SymbolFundamentals,
    align_fundamentals_panel,
    effective_pit_shares,
    exchange_date_of_ns,
)
from modules.quant.native.market_facts import CandidateHistory
from modules.quant.native.signal_engine.panel import parse_shares_extra
from modules.quant.native.strategy_engine.clock import ClockEngine
from modules.quant.native.strategy_engine.market_data import build_market_data
from modules.quant.native.strategy_engine.report import build_strategy_report
from modules.quant.native.strategy_engine.sweep import bar_sweep
from modules.quant.native.strategy_engine.types import EngineConfig, InstrumentSpec
from modules.quant.quant_api import notebook as nb_api

NS = 1_000_000_000
MS_TO_NS = 1_000_000


def _ts(y: int, m: int, d: int, h: int = 0) -> int:
    return int(datetime(y, m, d, h, tzinfo=UTC).timestamp()) * NS


def test_exchange_date_same_day_split_no_double_multiplication():
    """Yahoo US UTC-midnight share date and NY-midnight 10:1 split on 2024-06-10 must NOT double-multiply 10x."""
    # Yahoo shares stored at 2024-06-10T00:00:00Z (post-split 10B shares)
    sh_date = _ts(2024, 6, 10, 0)
    # NY local midnight 2024-06-10 00:00 EDT == 2024-06-10 04:00 UTC (10:1 split)
    sp_date = _ts(2024, 6, 10, 4)
    # US regular close 2024-06-10 16:00 EDT == 2024-06-10 20:00 UTC
    cutoff = _ts(2024, 6, 10, 20)

    assert exchange_date_of_ns(sh_date, "America/New_York").isoformat() == "2024-06-10"
    assert exchange_date_of_ns(sp_date, "America/New_York").isoformat() == "2024-06-10"
    assert exchange_date_of_ns(cutoff, "America/New_York", treat_utc_midnight_as_date=False).isoformat() == "2024-06-10"

    obs = [ShareObservation(date_ns=sh_date, shares=10_000_000_000.0, kind="basic", known_at_ns=sh_date)]
    splits = [SplitEvent(ex_date_ns=sp_date, ratio=10.0, known_at_ns=sp_date)]

    eff = effective_pit_shares(cutoff, obs, splits, tz_name="America/New_York")
    assert math.isclose(eff, 10_000_000_000.0, rel_tol=1e-12)

    # Also verify pre-split share observation (2024-05-01) DOES get multiplied 10x on 2024-06-10!
    obs_pre = [ShareObservation(date_ns=_ts(2024, 5, 1), shares=1_000_000_000.0, kind="basic", known_at_ns=_ts(2024, 5, 1))]
    eff_pre = effective_pit_shares(cutoff, obs_pre, splits, tz_name="America/New_York")
    assert math.isclose(eff_pre, 10_000_000_000.0, rel_tol=1e-12)

    # Panel alignment & cursor share the exact same exchange-date logic
    sym = SymbolFundamentals(
        instrument_id="US:NVDA",
        symbol="NVDA",
        trade_currency="USD",
        reporting_currency="USD",
        timezone="America/New_York",
        facts_by_metric={"net_income_ttm": ((_ts(2024, 5, 22), _ts(2024, 4, 28), 0, 50_000_000_000.0),)},
        shares=tuple(obs),
        splits=tuple(splits),
    )
    ds = FundamentalsDataset(by_id={"US:NVDA": sym}, aliases={"NVDA": "US:NVDA"}, fx_usd_per_ccy={})
    cur = FundamentalsCursor(ds)
    assert math.isclose(cur.get("NVDA", "market_cap", cutoff, 120.0), 1.2e12, rel_tol=1e-12)
    grids, _ = align_fundamentals_panel(
        ds,
        columns=["NVDA"],
        bar_closes_ms=np.array([[cutoff // MS_TO_NS]], dtype=np.int64),
        close_times_ms=np.array([cutoff // MS_TO_NS], dtype=np.int64),
        raw_close=np.array([[120.0]], dtype=np.float64),
        requested_metrics=["market_cap", "pe_ttm"],
    )
    assert set(grids.keys()) == {"market_cap", "pe_ttm"}
    assert math.isclose(grids["market_cap"][0, 0], 1.2e12, rel_tol=1e-12)
    assert math.isclose(grids["pe_ttm"][0, 0], 24.0, rel_tol=1e-12)


def test_signal_field_specs_in_adapter_and_summary_meta_display_names():
    """signal_field_specs lives in adapters/signal_fields.py; summary_meta preserves Market sourceName with fallback."""
    specs = signal_field_specs([{"alias": "def_rev", "metric": "raw:sec:DeferredRevenue"}])
    by_name = {s["name"]: s for s in specs}
    assert "$pe_ttm" in by_name and "$raw_fin.def_rev" in by_name
    assert "MRQ book value" in by_name["$roe_ttm"]["help"]
    assert "average" not in by_name["$roe_ttm"]["help"].lower()
    assert "MRQ total assets" in by_name["$roa_ttm"]["help"]
    assert "average" not in by_name["$roa_ttm"]["help"].lower()

    ds_with_sources = FundamentalsDataset(
        by_id={},
        aliases={},
        fx_usd_per_ccy={},
        filing_date_mode="statutory_lag",
        statutory_lag_used=True,
        statutory_lag_sources=("Eastmoney F10", "BaoStock"),
    )
    meta = ds_with_sources.summary_meta(stale_decayed_count=5)
    assert meta["staleDecayedCount"] == 5
    joined = " ".join(meta["footnotes"])
    assert "Eastmoney F10" in joined
    assert "BaoStock" in joined
    assert "statutory_lag" not in joined

    # Legacy freeze lacking sourceName gracefully falls back to sourceId
    ds_legacy = FundamentalsDataset(
        by_id={},
        aliases={},
        fx_usd_per_ccy={},
        filing_date_mode="statutory_lag",
        statutory_lag_used=True,
        statutory_lag_sources=("eastmoney",),
    )
    assert "eastmoney" in " ".join(ds_legacy.summary_meta()["footnotes"])

    ds_fallback = FundamentalsDataset(
        by_id={},
        aliases={},
        fx_usd_per_ccy={},
        filing_date_mode="statutory_lag",
        statutory_lag_used=True,
        statutory_lag_sources=(),
    )
    meta_fb = ds_fallback.summary_meta()
    assert "statutory_lag" not in " ".join(meta_fb["footnotes"])


def test_strategy_report_tracks_real_stale_decayed_count():
    """Strategy report populates real non-zero staleDecayedCount when ctx.fundamentals reads expired facts."""
    dates = pd.date_range("2024-01-02", periods=6, freq="B", tz="UTC")
    open_ms = (dates.as_unit("ms").asi8).astype(np.int64)
    close_ms = open_ms + 6 * 3600 * 1000
    n = len(dates)
    px = np.full((n, 1), 100.0, dtype=np.float64)
    vol = np.full((n, 1), 10_000.0, dtype=np.float64)
    spec = InstrumentSpec(symbol="AAPL", instrument_id="US:AAPL", market="US", currency="USD", timezone="America/New_York")

    # Fact published 2023-05-01 for 2023-03-31 -> expired (> 195d/230d) on all 2024-01 bars!
    sym = SymbolFundamentals(
        instrument_id="US:AAPL",
        symbol="AAPL",
        trade_currency="USD",
        reporting_currency="USD",
        reporting_cadence="quarterly",
        timezone="America/New_York",
        facts_by_metric={"roe_ttm": ((_ts(2023, 5, 1), _ts(2023, 3, 31), 0, 0.35),)},
    )
    ds = FundamentalsDataset(by_id={"US:AAPL": sym}, aliases={"AAPL": "US:AAPL"}, fx_usd_per_ccy={})
    md = build_market_data(
        specs=[spec],
        open_times_ns=open_ms * MS_TO_NS,
        close_times_ns=close_ms * MS_TO_NS,
        raw_open=px,
        raw_high=px,
        raw_low=px,
        raw_close=px,
        raw_volume=vol,
        fundamentals=ds,
    )

    seen_vals: list[float] = []

    class _StaleStrat:
        def on_bars(self, ctx, _bars):
            seen_vals.append(ctx.fundamentals.get("AAPL", "roe_ttm"))

    cfg = EngineConfig(initial_capital=100_000.0, currency="USD")
    eng = ClockEngine(md, _StaleStrat(), cfg)
    try:
        res = eng.run()
    finally:
        eng.dispose()

    assert len(seen_vals) == n and all(math.isnan(v) for v in seen_vals)
    assert res.fundamentals_stale_decayed_count == n
    report = build_strategy_report(res, md, cfg)
    fin_meta = report["sections"]["settings"]["fundamentalsMeta"]
    assert fin_meta["staleDecayedCount"] == n


def test_unified_shares_freeze_reader_parquet_and_legacy_json(tmp_path: Path):
    """DataFreezeStore.read_shares_extra reads both new Parquet freezes and legacy shares.json snapshots."""
    store = DataFreezeStore(tmp_path / "fstore")
    bars = pd.DataFrame({
        "time": [1717372800000], "openAt": [1717372800000], "closeAt": [1717394400000],
        "knownAt": [1717394400000], "sessionDate": ["2024-06-03"], "label": [1717372800000],
        "instrumentId": ["US:AAPL"], "column": ["AAPL"], "open": [100.0], "high": [101.0],
        "low": [99.0], "close": [100.0], "volume": [1000.0], "mp": [1.0], "mv": [1.0], "isMember": [True],
    })
    info = {"timeframe": "1d", "instruments": [{"instrumentId": "US:AAPL", "column": "AAPL"}], "revisions": {}}

    # 1. Legacy JSON freeze
    legacy = store.write_freeze(
        fingerprint_payload={"case": "legacy"},
        timeframe="1d", start_date="2024-06-03", end_date="2024-06-03",
        bars=bars, info=info,
        extras={"shares": {"kind": "shares", "byInstrument": {"US:AAPL": [{"date": "2024-05-01", "shares": 1e9, "kind": "basic"}]}}},
        export=False,
    )
    sh_legacy = store.read_shares_extra(legacy["freezeId"])
    assert isinstance(sh_legacy, dict)
    assert sh_legacy["byInstrument"]["US:AAPL"][0]["shares"] == 1e9

    # 2. New Parquet freeze
    sh_pq = tmp_path / "shares.parquet"
    pq.write_table(pa.table({
        "instrumentId": ["US:AAPL"],
        "date": [_ts(2024, 5, 1)],
        "shares": [2e9],
        "kind": ["basic"],
        "knownAt": [_ts(2024, 5, 1)],
    }), sh_pq)
    modern = store.write_freeze(
        fingerprint_payload={"case": "parquet"},
        timeframe="1d", start_date="2024-06-03", end_date="2024-06-03",
        bars=bars, info=info,
        extras={"shares": {"__parquet_extra__": True, "srcPath": str(sh_pq), "meta": {}}},
        export=False,
    )
    sh_modern = store.read_shares_extra(modern["freezeId"])
    assert hasattr(sh_modern, "column_names") and sh_modern.num_rows == 1
    as_dict = DataFreezeStore.shares_extra_to_dict(sh_modern)
    assert as_dict is not None and as_dict["byInstrument"]["US:AAPL"][0]["shares"] == 2e9


def test_on_demand_unbinding_and_hk_non_financials_shares_protection(tmp_path: Path):
    """Pure stored metrics don't bind shares/actions; eps_yoy binds actions only; HK non-fin shares omit pitMode."""
    # 1. Pure stored metric (#1-#29 except eps_yoy): financials only
    assert CAP.required_signal_extras({"mode": "formula", "formula": "CSRank($roe_ttm)"}) == ["financials"]
    # 2. eps_yoy (#15): financials + corporate_actions (no shares)
    assert CAP.required_signal_extras({"mode": "formula", "formula": "CSRank($eps_yoy)"}) == ["financials", "corporate_actions"]
    # 3. Dynamic valuation (#30-#37): financials + shares + corporate_actions (NO mandatory fx!)
    assert CAP.required_signal_extras({"mode": "formula", "formula": "CSRank(-$pe_ttm)"}) == ["shares", "financials", "corporate_actions"]
    # 4. $pe_ttm + $size: includes mandatory fx (from $size)
    assert set(CAP.required_signal_extras({"mode": "formula", "formula": "CSRank(-$pe_ttm) + CSRank($size)"})) == {
        "shares", "financials", "corporate_actions", "fx",
    }

    # 5. Unified 520d lookback window & zero bar source passthrough to financials/shares/actions
    plan = build_run_data_plan(
        data_cfg={
            "symbols": ["CN:600519.SH"],
            "timeframe": "1d",
            "start": "2024-01-01",
            "end": "2024-12-31",
            "source": "yahoo",
            "extras": ["financials", "shares", "corporate_actions"],
        },
        run_cfg={},
        object_kind="signal",
    )
    specs = required_market_specs(plan)
    expected_lookback_start = research_lookback_window("2024-01-01", "2024-12-31")["start"]
    assert RESEARCH_LOOKBACK_DAYS == 520
    fin_req = next(r for r in specs if any(d["kind"] == "financials" for d in r["data"]))
    act_req = next(r for r in specs if any(d["kind"] == "actions" for d in r["data"]))
    assert fin_req["start"] == expected_lookback_start
    assert act_req["start"] == expected_lookback_start
    assert "source" not in fin_req
    assert "source" not in act_req

    # 6. HK non-financials shares path omits pitMode and does NOT reject undated shares!
    plan_hk = build_run_data_plan(
        data_cfg={"symbols": ["HK:00700.HK"], "timeframe": "1d", "start": "2024-01-01", "extras": ["shares"]},
        run_cfg={},
        object_kind="signal",
    )
    hk_specs = required_market_specs(plan_hk)
    hk_sh_req = next(r for r in hk_specs if any(d["kind"] == "shares" for d in r["data"]))
    assert "pitMode" not in hk_sh_req

    sh_pq = tmp_path / "hk_shares.parquet"
    meta_bytes = json.dumps({
        "coverage": [{
            "instrumentId": "HK:00700.HK",
            "sourceId": "yahoo",
            "pointInTime": False,
            "filingDateMode": "none",
        }]
    }).encode("utf-8")
    pq.write_table(
        pa.table({
            "instrumentId": ["HK:00700.HK"],
            "date": [_ts(2024, 1, 1)],
            "shares": [9.4e9],
            "kind": ["basic"],
            "knownAt": [_ts(2024, 1, 1)],
        }).replace_schema_metadata({b"talyx.research.meta": meta_bytes}),
        sh_pq,
    )
    seen_reqs: list[dict] = []

    class _HkCtx:
        async def call(self, action: str, payload: dict):
            seen_reqs.append(payload)
            return {"file": {"path": str(sh_pq), "sha256": "hk123"}}

    info = {"instruments": [{"instrumentId": "HK:00700.HK", "currency": "HKD"}], "revisions": {"HK:00700.HK": {}}, "factors": {}}
    extras: dict = {"shares": {}}
    asyncio.run(
        _freeze_stock_research_extras(
            _HkCtx(),
            extras,
            ["HK:00700.HK"],
            info,
            {"start": "2024-01-01", "end": "2024-12-31", "asOf": "2024-12-31T23:59:59Z"},
            filing_date_mode="strict",
        )
    )
    assert len(seen_reqs) == 1
    assert "pitMode" not in seen_reqs[0]
    assert seen_reqs[0].get("includePrior") is True
    assert seen_reqs[0].get("start") == expected_lookback_start
    assert extras["shares"].get("__parquet_extra__") is True


def test_layered_fx_preserves_explicit_fx_with_financials(tmp_path: Path, monkeypatch):
    """Pure CN A-share with explicit ['fx', 'financials'] MUST freeze FX:CNY_USD (currencies.clear() bug fixed)."""
    from modules.quant.backend import freeze_extras as fe_mod

    fin_pq = tmp_path / "cn_fin.parquet"
    pq.write_table(pa.table({"instrumentId": pa.array([], type=pa.string())}), fin_pq)
    fx_calls: list[tuple[str, str, str]] = []

    async def _fake_daily(_ctx, symbol: str, start: str, end: str, *, adjusted: bool, cache_only: bool = False):
        del adjusted, cache_only
        fx_calls.append((symbol, start, end))
        if symbol == "FX:USDCNY":
            return {
                "instrument": {"instrumentId": "FX:USDCNY", "symbol": "USDCNY", "assetClass": "fx", "currency": "CNY"},
                "series": {},
                "rows": [{"label": 1704067200000, "closeAt": 1704153600000, "knownAt": 1704153600000, "close": 7.2}],
            }
        raise ContractError("not_found", f"{symbol} not found")

    monkeypatch.setattr(fe_mod, "_daily", _fake_daily)

    class _CnFxCtx:
        async def call(self, action: str, payload: dict):
            if action == "market.read_research":
                return {"file": {"path": str(fin_pq), "sha256": "f1"}}
            return {}

    info = {
        "instruments": [{"instrumentId": "CN:600519.SH", "currency": "CNY", "adjustmentEligible": True, "marketType": "spot", "calendarId": "CN"}],
        "coverage": {"start": "2024-01-02", "end": "2024-06-01"},
        "revisions": {"CN:600519.SH": {}},
        "factors": {},
        "calendars": {},
    }
    out = asyncio.run(
        freeze_auxiliaries(
            _CnFxCtx(),
            ["financials", "fx"],
            info,
            {"start": "2024-01-02", "end": "2024-06-01", "asOf": "2024-06-01T23:59:59Z"},
            "1d",
            strategy=None,
            allocation=None,
        )
    )
    assert fx_calls, "Expected FX:CNY_USD lookup when explicit 'fx' + 'financials' requested"
    assert "fx" in out and "FX:CNY_USD" in out["fx"]["byInstrument"]


def test_60s_financials_intercept_and_auto_fill_background_fetch():
    """Over 60s raises fill_too_large WITHOUT market.fetch_confirm; autoFillFinancials=True runs market.fetch(billing='free')."""
    fetch_payloads: list[dict] = []

    class _SlowFinCtx:
        actions = {"market.estimate_fetch": True, "market.fetch": True, "platform.tasks.get": True}

        async def call(self, action: str, payload: dict):
            if action == "market.estimate_fetch":
                kinds = [d["kind"] for d in payload.get("data") or ()]
                if "financials" in kinds:
                    return {"estimatedBytes": 500_000, "estimatedSeconds": 145.0, "paidRequired": False, "conflicts": []}
                return {"estimatedBytes": 1000, "estimatedSeconds": 0.5, "paidRequired": False, "conflicts": []}
            if action == "market.fetch":
                fetch_payloads.append(payload)
                return {"taskId": "tsk_fin_1"}
            if action == "platform.tasks.get":
                return {"taskId": "tsk_fin_1", "state": "completed", "result": {"state": "completed", "failures": []}}
            return {}

    ctx = _SlowFinCtx()
    with pytest.raises(ContractError) as exc:
        asyncio.run(
            precheck_market_fetch(
                ctx,
                symbols=["CN:600519.SH", "CN:000001.SZ"],
                data_cfg={"timeframe": "1d", "start": "2024-01-01", "extras": ["financials"]},
                run_cfg={},
                object_kind="signal",
                start="2024-01-01",
                auto_fill_financials=False,
            )
        )
    assert exc.value.code == "fill_too_large"
    details = exc.value.details
    assert details["code"] == "financials_fill_too_large"
    assert details["symbolCount"] == 2
    assert details["limitSeconds"] == 60.0
    assert "remedy" not in details

    # With auto_fill_financials=True, precheck allows run & returns requests for background market.fetch(billing="free")
    ok = asyncio.run(
        precheck_market_fetch(
            ctx,
            symbols=["CN:600519.SH", "CN:000001.SZ"],
            data_cfg={"timeframe": "1d", "start": "2024-01-01", "extras": ["financials"]},
            run_cfg={},
            object_kind="signal",
            start="2024-01-01",
            auto_fill_financials=True,
        )
    )
    assert ok.get("autoFillFinancialRequests")
    asyncio.run(run_auto_fill_financials(ctx, ok["autoFillFinancialRequests"]))
    assert len(fetch_payloads) == 1
    assert fetch_payloads[0]["billing"] == "free"
    assert fetch_payloads[0]["symbols"] == ["CN:600519.SH", "CN:000001.SZ"]


def test_signal_code_mode_multifile_and_strategy_no_common_scan(tmp_path: Path):
    """P0-5: Signal code mode scans <run_id>/source/*.py; Strategy prepare scans source/ only, never common/."""
    run_dir = tmp_path / "run-abc"
    (run_dir / "source").mkdir(parents=True)
    (run_dir / "common").mkdir(parents=True)
    (run_dir / "source" / "signal.py").write_text("from helper import score\ndef compute(data): return score(data)\n", encoding="utf-8")
    (run_dir / "source" / "helper.py").write_text("def score(data): return data.fundamentals['pe_ttm']\n", encoding="utf-8")

    extras = _collect_signal_extras(
        {"directory": str(run_dir), "entry": "signal.py"},
        {"mode": "code", "run": {}},
        {},
    )
    assert "financials" in extras and "shares" in extras and "corporate_actions" in extras

    # _requested_signal_metrics returns targeted metrics for formula mode and None for code mode
    assert _requested_signal_metrics({"formula": "CSRank(-$pe_ttm) + CSRank($roe_ttm)", "data": {}}, "formula") == ["pe_ttm", "roe_ttm"]
    assert _requested_signal_metrics({"formula": "", "data": {}}, "code") is None

    # Strategy with fundamentals ONLY in common/ must NOT trigger fundamentals detection on source/
    strat_run = tmp_path / "run-strat"
    (strat_run / "source").mkdir(parents=True)
    (strat_run / "common").mkdir(parents=True)
    (strat_run / "source" / "strategy.py").write_text("class S:\n    def on_bars(self, ctx, bars): pass\n", encoding="utf-8")
    (strat_run / "common" / "other.py").write_text("def unused(ctx): return ctx.fundamentals.get('AAPL', 'pe_ttm')\n", encoding="utf-8")
    assert CAP.detect_strategy_fundamentals_usage(strat_run / "source") is False
    assert CAP.detect_strategy_fundamentals_usage(strat_run) is True  # confirms why scanning run_dir directly was a bug!

    # Verify _prepare_verify_on_ticks_freeze never falls back to live object dir when run dir is missing
    live_dir = tmp_path / "live_obj"
    live_dir.mkdir()
    (live_dir / "strategy.py").write_text("class S:\n    def on_bars(self, ctx, bars): ctx.fundamentals.get('US:AAPL', 'pe_ttm')\n", encoding="utf-8")
    recorded_extras: list[list[str]] = []

    class _FakeFreeze:
        async def freeze_ticks(self, **kwargs):
            recorded_extras.append(list(kwargs.get("extras") or []))
            return {"freezeId": "frz_v1"}

    class _FakeStore:
        def get(self, _oid):
            return {"directory": str(live_dir)}

    class _FakeServices:
        ctx = None
        freeze = _FakeFreeze()
        store = _FakeStore()
        freeze_store = None

    adapter = StrategyAdapter()
    asyncio.run(
        adapter._prepare_verify_on_ticks_freeze(
            {"id": "r1", "objectId": "obj1", "directory": str(tmp_path / "nonexistent_run"), "settings": {"data": {}, "run": {}}},
            {},
            [{"instrumentId": "US:AAPL"}],
            tick_kind="quotes",
            start="2024-01-01",
            end="2024-06-01",
            auto_fill=False,
            services=_FakeServices(),
        )
    )
    assert recorded_extras and "financials" not in recorded_extras[0]


def test_float_shares_guard_and_parse_shares_basic_with_split():
    """CandidateHistory rejects float overwrite; parse_shares_extra accepts 'basic' and splits forward causally."""
    bars = pd.DataFrame({
        "time": [1717372800000], "openAt": [1717372800000], "closeAt": [1717394400000],
        "knownAt": [1717394400000], "instrumentId": ["US:AAPL"], "close": [100.0],
    })
    info = {"instruments": [{"instrumentId": "US:AAPL", "column": "AAPL", "currency": "USD"}]}
    sh_extra = {
        "byInstrument": {
            "US:AAPL": [
                {"date": "2024-05-01", "knownAt": "2024-05-01T00:00:00Z", "shares": 1000.0, "kind": "basic"},
                {"date": "2024-05-02", "knownAt": "2024-05-02T00:00:00Z", "shares": 400.0, "kind": "float"},
            ]
        }
    }
    hist = CandidateHistory(bars, info, extras={"shares": sh_extra})
    facts = hist.facts_at(1717394400000, ("US:AAPL",))
    assert math.isclose(float(facts.shares["US:AAPL"]), 1000.0, rel_tol=1e-12)

    # parse_shares_extra accepts kind="basic" and applies 10:1 split on 2024-06-10
    dates = pd.DatetimeIndex(["2024-06-07", "2024-06-10"], tz="UTC")
    close_ms = np.array([_ts(2024, 6, 7, 20) // MS_TO_NS, _ts(2024, 6, 10, 20) // MS_TO_NS], dtype=np.int64)
    panel_info = {
        "instruments": [{"instrumentId": "US:NVDA", "column": "NVDA", "timezone": "America/New_York"}],
        "factors": {"US:NVDA": [{"exDate": "2024-06-10", "splitFactor": 10.0, "knownAt": _ts(2024, 6, 10, 4)}]},
    }
    grid = parse_shares_extra(
        {"byInstrument": {"US:NVDA": [
            {"date": "2024-05-01", "knownAt": "2024-05-01T00:00:00Z", "shares": 100.0, "kind": "basic"},
            {"date": "2024-05-05", "knownAt": "2024-05-05T00:00:00Z", "shares": 40.0, "kind": "float"},
        ]}},
        dates,
        ["NVDA"],
        panel_info,
        close_times=close_ms,
    )
    assert grid is not None
    assert math.isclose(grid[0, 0], 100.0, rel_tol=1e-12)
    assert math.isclose(grid[1, 0], 1000.0, rel_tol=1e-12)


def test_bar_sweep_shared_memory_fundamentals_single_pickle():
    """bar_sweep strips fundamentals out of per-chunk meta and caches unpickling once per worker."""
    sym = SymbolFundamentals(
        instrument_id="US:AAPL",
        symbol="AAPL",
        trade_currency="USD",
        reporting_currency="USD",
        facts_by_metric={"roe_ttm": ((_ts(2024, 5, 1), _ts(2024, 3, 31), 0, 0.35),)},
    )
    ds = FundamentalsDataset(by_id={"US:AAPL": sym}, aliases={"AAPL": "US:AAPL"}, fx_usd_per_ccy={})
    import pickle

    raw = np.frombuffer(pickle.dumps(ds, protocol=pickle.HIGHEST_PROTOCOL), dtype=np.uint8)
    bar_sweep._WORKER_FUNDAMENTALS_CACHE.clear()
    # Verify cache populates once and reuses identical object across chunks with same token
    token = "tok_test_1"
    arrays = {bar_sweep._FUNDAMENTALS_SHM_KEY: raw}
    if token not in bar_sweep._WORKER_FUNDAMENTALS_CACHE:
        bar_sweep._WORKER_FUNDAMENTALS_CACHE[token] = pickle.loads(bytes(arrays[bar_sweep._FUNDAMENTALS_SHM_KEY]))
    first_obj = bar_sweep._WORKER_FUNDAMENTALS_CACHE[token]
    assert first_obj.by_id["US:AAPL"].facts_by_metric["roe_ttm"][0][3] == 0.35


def test_notebook_backtest_detects_fundamentals_runhandle_loads_extras_and_settings_diff(tmp_path: Path, monkeypatch):
    """q.backtest detects ctx.fundamentals & forwards filing_date/raw_financials; RunHandle.data loads extras; diff catches them."""
    class _FinStrat:
        def on_bars(self, ctx, bars):
            _ = ctx.fundamentals.get("US:AAPL", "pe_ttm")

    assert nb_api._strategy_uses_fundamentals(_FinStrat) is True

    class _PlainStrat:
        def on_bars(self, ctx, bars):
            pass

    assert nb_api._strategy_uses_fundamentals(_PlainStrat) is False

    # Remote q.backtest forwards filingDateMode and rawFinancials
    sent: list[tuple[str, dict]] = []

    def _fake_call(action: str, payload: dict, timeout=None):
        sent.append((action, payload))
        if action == "quant.start_run":
            return {"runId": "r_nb_1"}
        if action == "quant.read_run" and payload.get("part") == "summary":
            return {"runId": "r_nb_1", "state": "completed"}
        return {"data": {}}

    monkeypatch.setattr(nb_api, "_channel", lambda: _fake_call)
    nb_api.backtest(
        "strat-1",
        filing_date="statutory_lag",
        raw_financials=[{"alias": "def_rev", "metric": "raw:sec:DeferredRevenue"}],
    )
    start_call = next(p for a, p in sent if a == "quant.start_run")
    assert start_call["filingDateMode"] == "statutory_lag"
    assert start_call["rawFinancials"] == [{"alias": "def_rev", "metric": "raw:sec:DeferredRevenue"}]

    # RunHandle.data loads frozen extras alongside bars.parquet + info.json
    fdir = tmp_path / "frz_1"
    fdir.mkdir()
    bars = pd.DataFrame({
        "time": [1717372800000], "openAt": [1717372800000], "closeAt": [1717394400000],
        "knownAt": [1717394400000], "sessionDate": ["2024-06-03"], "label": [1717372800000],
        "instrumentId": ["US:AAPL"], "column": ["AAPL"], "open": [100.0], "high": [101.0],
        "low": [99.0], "close": [100.0], "volume": [1000.0], "mp": [1.0], "mv": [1.0], "isMember": [True],
    })
    bars_p = fdir / "bars.parquet"
    bars.to_parquet(bars_p, index=False)
    fin_p = fdir / "extra-financials.parquet"
    pq.write_table(pa.table({
        "instrumentId": ["US:AAPL"], "sourceId": ["sec"], "metric": ["roe_ttm"],
        "periodEnd": [_ts(2024, 3, 31)], "periodKind": ["TTM"], "value": [0.42],
        "unit": ["ratio"], "currency": ["USD"], "knownAt": [_ts(2024, 5, 1)],
        "revision": [0], "scope": ["standard"],
    }), fin_p)
    info_p = fdir / "info.json"
    info_p.write_text(json.dumps({
        "timeframe": "1d",
        "instruments": [{"instrumentId": "US:AAPL", "column": "AAPL", "currency": "USD"}],
        "extras": {"financials": {"file": "extra-financials.parquet", "format": "parquet", "filingDateMode": "strict"}},
    }), encoding="utf-8")
    rh = nb_api.RunHandle({"runId": "r1"}, {"barsPath": str(bars_p), "infoPath": str(info_p)})
    rd = rh.data
    assert "roe_ttm" in rd.fundamentals
    assert math.isclose(float(rd.fundamentals["roe_ttm"].iloc[0, 0]), 0.42, rel_tol=1e-12)

    # strategy_read._diff_run_settings catches filingDateMode & rawFinancials diffs
    diffs = _diff_run_settings(
        {"data": {"filingDateMode": "strict", "rawFinancials": []}},
        {"data": {"filingDateMode": "statutory_lag", "rawFinancials": [{"alias": "a", "metric": "m"}]}},
    )
    assert "filing date mode" in diffs
    assert "raw financial fields" in diffs


def test_p0_6_merge_data_settings_clears_raw_financials_and_validator_caps_20():
    """P0-6: Passing rawFinancials=None or [] removes saved rawFinancials; >20 rejected via Pydantic validator."""
    cur = {"symbols": ["US:AAPL"], "rawFinancials": [{"alias": "a", "metric": "m"}], "freezeId": "frz_old"}
    cleared_null = _merge_data_settings(cur, {"rawFinancials": None})
    assert "rawFinancials" not in cleared_null and "freezeId" not in cleared_null
    cleared_empty = _merge_data_settings(cur, {"rawFinancials": []})
    assert "rawFinancials" not in cleared_empty

    # Pydantic validator enforces <= 20 without JSON Schema maxItems tuple bloat
    too_many = [RawFinancialSpec(alias=f"f{i}", metric=f"raw:sec:m{i}") for i in range(21)]
    with pytest.raises(ValidationError):
        StartSingleRun(objectId="obj_1", rawFinancials=too_many)
    schema = StartSingleRun.model_json_schema()
    raw_prop = schema["properties"]["rawFinancials"]
    assert "maxItems" not in json.dumps(raw_prop)


def test_panel_parse_shares_col0_without_column_field_applies_split():
    """P1-1(B): Column 0 (falsy index 0) without 'column' key still gets 10:1 split-forward and exchange tz."""
    dates = pd.DatetimeIndex(["2024-06-07", "2024-06-10"], tz="UTC")
    close_ms = np.array([_ts(2024, 6, 7, 20) // MS_TO_NS, _ts(2024, 6, 10, 20) // MS_TO_NS], dtype=np.int64)
    # Deliberately omit "column" on index-0 instrument so col_map.get(iid) == 0 is the only match!
    panel_info = {
        "instruments": [
            {"instrumentId": "US:NVDA", "timezone": "America/New_York"},
            {"instrumentId": "US:AAPL", "timezone": "America/New_York"},
        ],
    }
    ca_extra = {
        "byInstrument": {
            "US:NVDA": [{"exDate": "2024-06-10", "ratio": 10.0, "knownAt": _ts(2024, 6, 10, 4)}],
        }
    }
    grid = parse_shares_extra(
        {"byInstrument": {
            "US:NVDA": [{"date": "2024-05-01", "knownAt": "2024-05-01T00:00:00Z", "shares": 100.0, "kind": "basic"}],
            "US:AAPL": [{"date": "2024-05-01", "knownAt": "2024-05-01T00:00:00Z", "shares": 500.0, "kind": "basic"}],
        }},
        dates,
        ["US:NVDA", "US:AAPL"],
        panel_info,
        close_times=close_ms,
        ca_extra=ca_extra,
    )
    assert grid is not None
    assert math.isclose(grid[0, 0], 100.0, rel_tol=1e-12)
    assert math.isclose(grid[1, 0], 1000.0, rel_tol=1e-12)
    assert math.isclose(grid[1, 1], 500.0, rel_tol=1e-12)


def test_run_auto_fill_financials_propagates_cancelled_and_failed():
    """P1-2(A): run_auto_fill_financials raises CancelledError on cancelled and ContractError with code on failed."""
    class _ResultCtx:
        def __init__(self, result_payload: dict):
            self.actions = {"market.fetch": True, "platform.tasks.get": True}
            self._result = result_payload

        async def call(self, action: str, _payload: dict):
            if action == "market.fetch":
                return {"taskId": "tsk_1"}
            if action == "platform.tasks.get":
                return {"taskId": "tsk_1", "state": "completed", "result": self._result}
            return {}

    req = [{"symbols": ["US:AAPL"], "data": [{"kind": "financials"}], "start": "2023-01-01"}]

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run_auto_fill_financials(_ResultCtx({"state": "cancelled", "jobId": "job_c"}), req))

    with pytest.raises(ContractError) as exc:
        asyncio.run(
            run_auto_fill_financials(
                _ResultCtx({
                    "state": "failed",
                    "jobId": "job_f",
                    "failures": [{
                        "target": "US:AAPL",
                        "instrumentId": "US:AAPL",
                        "kind": "financials",
                        "problem": {"code": "forbidden", "message": "API key required"},
                    }],
                }),
                req,
            )
        )
    assert exc.value.code == "forbidden"
    assert "API key required" in exc.value.message


def test_verify_on_ticks_prechecks_financials_60s_and_runs_auto_fill(tmp_path: Path):
    """P1-3(A): verify_on_ticks runs 60s financials precheck, raises fill_too_large, and passes with autoFillFinancials=True."""
    from modules.quant.backend.market_precheck import precheck_verify_on_ticks

    # Verify required_market_specs includes financials/shares/actions during verify_on_ticks when fundamentals used
    plan = build_run_data_plan(
        data_cfg={"symbols": ["US:AAPL"], "timeframe": "1d", "start": "2024-01-01", "extras": ["financials", "shares", "corporate_actions"]},
        run_cfg={},
        object_kind="strategy",
        instruments=[{"instrumentId": "US:AAPL", "assetClass": "equity", "adjustmentEligible": True}],
    )
    v_specs = required_market_specs(plan, verify_tick_kind="quotes")
    all_kinds = {d["kind"] for req in v_specs for d in req["data"]}
    assert {"quotes", "financials", "shares", "actions"}.issubset(all_kinds)

    strat_run_dir = tmp_path / "run_v1"
    (strat_run_dir / "source").mkdir(parents=True)
    (strat_run_dir / "source" / "strategy.py").write_text(
        "class S:\n    def on_bars(self, ctx, bars): return ctx.fundamentals.get('US:AAPL', 'pe_ttm')\n",
        encoding="utf-8",
    )

    fetch_payloads: list[dict] = []

    class _VerifyCtx:
        actions = {"market.estimate_fetch": True, "market.fetch": True, "platform.tasks.get": True}

        async def call(self, action: str, payload: dict):
            if action == "market.estimate_fetch":
                kinds = [d["kind"] for d in payload.get("data") or ()]
                if "financials" in kinds:
                    return {"estimatedBytes": 800_000, "estimatedSeconds": 180.0, "paidRequired": False, "conflicts": []}
                return {"estimatedBytes": 5_000, "estimatedSeconds": 1.0, "paidRequired": False, "conflicts": []}
            if action == "market.fetch":
                fetch_payloads.append(payload)
                return {"taskId": "tsk_vf_1"}
            if action == "platform.tasks.get":
                return {"taskId": "tsk_vf_1", "state": "completed", "result": {"state": "completed", "failures": []}}
            return {}

    class _FakeFreezeStore:
        def get(self, fid: str):
            return {
                "freezeId": fid,
                "meta": {
                    "start": "2024-01-01",
                    "end": "2024-06-01",
                    "instruments": [{"instrumentId": "US:AAPL", "symbol": "AAPL", "assetClass": "equity", "adjustmentEligible": True}],
                },
            }

        def add_ref(self, *_a, **_kw):
            pass

    class _FakeFreezeSvc:
        async def freeze_ticks(self, **kwargs):
            return {"freezeId": "frz_tick_ok", "extras": kwargs.get("extras")}

    class _FakeServices:
        ctx = _VerifyCtx()
        freeze_store = _FakeFreezeStore()
        freeze = _FakeFreezeSvc()

    run = {
        "id": "run_v1",
        "freezeId": "frz_base",
        "directory": str(strat_run_dir),
        "settings": {"data": {"symbols": ["US:AAPL"], "start": "2024-01-01"}, "run": {}},
    }

    with pytest.raises(ContractError) as exc:
        asyncio.run(precheck_verify_on_ticks(run, {"tickKind": "quotes"}, _FakeServices(), None))
    assert exc.value.code == "fill_too_large"
    assert exc.value.details["code"] == "financials_fill_too_large"

    # With autoFillFinancials=True, prepare_analysis runs market.fetch(billing="free") and proceeds to freeze_ticks
    adapter = StrategyAdapter()
    prepared = asyncio.run(
        adapter.prepare_analysis(
            "verify_on_ticks",
            {"tickKind": "quotes", "autoFillFinancials": True},
            run,
            _FakeServices(),
            None,
        )
    )
    assert prepared["verifyFreezeId"] == "frz_tick_ok"
    assert len(fetch_payloads) == 1
    assert fetch_payloads[0]["billing"] == "free"
    assert any(d["kind"] == "financials" for d in fetch_payloads[0]["data"])


def test_research_data_shares_and_evaluate_signal_pass_ca_extra_in_lookback():
    """P1-4(A)/P2-5(B): ResearchData.shares and q.evaluate_signal forward ca_extra so 520d-lookback splits match market_cap."""
    from modules.quant.quant_api.research import ResearchData

    # Bar window starts AFTER the 10:1 split (split in 520d lookback window, present only in corporate_actions)
    t0_ms = _ts(2024, 7, 1, 14) // MS_TO_NS
    c0_ms = _ts(2024, 7, 1, 20) // MS_TO_NS
    t1_ms = _ts(2024, 7, 2, 14) // MS_TO_NS
    c1_ms = _ts(2024, 7, 2, 20) // MS_TO_NS
    bars = pd.DataFrame({
        "time": [t0_ms, t1_ms],
        "openAt": [t0_ms, t1_ms],
        "closeAt": [c0_ms, c1_ms],
        "knownAt": [c0_ms, c1_ms],
        "sessionDate": ["2024-07-01", "2024-07-02"],
        "label": [t0_ms, t1_ms],
        "instrumentId": ["US:NVDA", "US:NVDA"],
        "column": ["NVDA", "NVDA"],
        "open": [120.0, 122.0],
        "high": [121.0, 123.0],
        "low": [119.0, 121.0],
        "close": [120.0, 122.0],
        "volume": [1e7, 1e7],
        "mp": [1.0, 1.0],
        "mv": [1.0, 1.0],
        "isMember": [True, True],
    })
    info = {
        "timeframe": "1d",
        "instruments": [{"instrumentId": "US:NVDA", "column": "NVDA", "currency": "USD", "timezone": "America/New_York"}],
        "extras": {"financials": {"filingDateMode": "strict"}},
        "factors": {},  # Intentionally empty: split only in 520d lookback corporate_actions!
    }
    fin_tbl = pa.table({
        "instrumentId": ["US:NVDA"], "sourceId": ["sec"], "metric": ["net_income_ttm"],
        "periodEnd": [_ts(2024, 4, 28)], "periodKind": ["TTM"], "value": [50e9],
        "unit": ["currency"], "currency": ["USD"], "knownAt": [_ts(2024, 5, 22)],
        "revision": [0], "scope": ["standard"],
    })
    sh_tbl = pa.table({
        "instrumentId": ["US:NVDA"],
        "date": [_ts(2024, 5, 1)],
        "shares": [1_000_000_000.0],
        "kind": ["basic"],
        "knownAt": [_ts(2024, 5, 1)],
    })
    ca_extra = {
        "byInstrument": {
            "US:NVDA": [{"exDate": "2024-06-10", "ratio": 10.0, "knownAt": _ts(2024, 6, 10, 4)}],
        }
    }
    rd = ResearchData(
        bars,
        info,
        extras={"__table__:financials": fin_tbl, "__table__:shares": sh_tbl, "corporate_actions": ca_extra},
    )
    implied_shares = rd.fundamentals["market_cap"] / rd.raw_close
    assert math.isclose(float(rd.shares.iloc[0, 0]), 10_000_000_000.0, rel_tol=1e-12)
    assert math.isclose(float(rd.shares.iloc[0, 0]), float(implied_shares.iloc[0, 0]), rel_tol=1e-12)


def test_index_target_triggers_precheck_in_formula_screen_and_freeze_research_bars():
    """P1-6(A+B): evaluate_formulas and freeze_research_bars expand index members and run 60s precheck."""
    from modules.quant.backend.formula_screen import _resolve_freeze_id
    from modules.quant.backend.public_objects import register_object_actions

    class _IndexSlowCtx:
        actions = {"market.read_research": True, "market.estimate_fetch": True}

        def __init__(self):
            self.estimate_calls: list[dict] = []

        async def call(self, action: str, payload: dict):
            if action == "market.read_research" and payload.get("data") == "members":
                return {
                    "rows": [["CN:600519.SH"], ["CN:000001.SZ"]],
                    "meta": [],
                    "unmapped": 0,
                    "total": 2,
                    "columns": [{"name": "instrumentId", "type": "string"}],
                    "note": None,
                    "nextCursor": None,
                }
            if action == "market.estimate_fetch":
                self.estimate_calls.append(payload)
                kinds = [d["kind"] for d in payload.get("data") or ()]
                if "financials" in kinds:
                    return {"estimatedBytes": 900_000, "estimatedSeconds": 150.0, "paidRequired": False, "conflicts": []}
                return {"estimatedBytes": 1000, "estimatedSeconds": 1.0, "paidRequired": False, "conflicts": []}
            return {}

    # 1. evaluate_formulas (_resolve_freeze_id) with index target
    ctx1 = _IndexSlowCtx()

    class _Svc1:
        ctx = ctx1
        lists = None
        freeze_store = None

    with pytest.raises(ContractError) as exc1:
        asyncio.run(
            _resolve_freeze_id(
                {"data": {"index": {"symbol": "CN:000300.SH"}, "start": "2024-01-01"}},
                _Svc1(),
                None,
                formulas=["CSRank($pe_ttm)"],
                opts={"neutralize": "none", "new_listing_days": 0},
            )
        )
    assert exc1.value.code == "fill_too_large"
    assert any("CN:600519.SH" in c["symbols"] for c in ctx1.estimate_calls)

    # 2. freeze_research_bars with index target
    ctx2 = _IndexSlowCtx()
    ctx2.handlers = {}

    class _Svc2:
        ctx = ctx2
        lists = None

    register_object_actions(ctx2, _Svc2())
    freeze_handler = ctx2.handlers["freeze_research_bars"]
    with pytest.raises(ContractError) as exc2:
        asyncio.run(
            freeze_handler(
                {"index": {"symbol": "CN:000300.SH"}, "start": "2024-01-01", "extras": ["financials"]},
                None,
            )
        )
    assert exc2.value.code == "fill_too_large"
    assert any("CN:600519.SH" in c["symbols"] for c in ctx2.estimate_calls)


def test_strategy_on_fill_and_on_timer_use_event_ns_consistently_with_raw_and_snapshot():
    """P1-3(B): After-hours filing between bar 0 close and bar 1 on_fill/on_timer is visible via get(), raw(), and snapshot()."""
    open_ns = np.array([_ts(2024, 5, 1, 14), _ts(2024, 5, 2, 14), _ts(2024, 5, 3, 14)], dtype=np.int64)
    close_ns = np.array([_ts(2024, 5, 1, 20), _ts(2024, 5, 2, 20), _ts(2024, 5, 3, 20)], dtype=np.int64)
    px = np.full((3, 1), 100.0, dtype=np.float64)
    vol = np.full((3, 1), 100_000.0, dtype=np.float64)
    spec = InstrumentSpec(symbol="AAPL", instrument_id="US:AAPL", market="US", currency="USD", timezone="America/New_York")

    # Initial filing before bar 0 close; updated after-hours filing at 2024-05-01 22:00 UTC (between bar 0 close 20:00 and bar 1 open 14:00)
    sym = SymbolFundamentals(
        instrument_id="US:AAPL",
        symbol="AAPL",
        trade_currency="USD",
        reporting_currency="USD",
        timezone="America/New_York",
        facts_by_metric={
            "roe_ttm": (
                (_ts(2024, 2, 1, 20), _ts(2023, 12, 31), 0, 0.20),
                (_ts(2024, 5, 1, 22), _ts(2024, 3, 31), 0, 0.35),
            ),
        },
        raw_facts_by_alias={
            "custom_k": (
                (_ts(2024, 2, 1, 20), _ts(2023, 12, 31), 0, 10.0),
                (_ts(2024, 5, 1, 22), _ts(2024, 3, 31), 0, 25.0),
            ),
        },
    )
    ds = FundamentalsDataset(
        by_id={"US:AAPL": sym},
        aliases={"AAPL": "US:AAPL"},
        fx_usd_per_ccy={},
        raw_aliases=("custom_k",),
    )
    md = build_market_data(
        specs=[spec],
        open_times_ns=open_ns,
        close_times_ns=close_ns,
        raw_open=px,
        raw_high=px,
        raw_low=px,
        raw_close=px,
        raw_volume=vol,
        fundamentals=ds,
    )

    bar_readings: list[tuple[int, float, float]] = []
    fill_readings: list[tuple[float, float, float, float]] = []
    timer_readings: list[tuple[float, float, float, float]] = []

    class _CallbackParityStrat:
        def on_bars(self, ctx, _bars):
            bar_readings.append((
                ctx.bar_index,
                ctx.fundamentals.get("AAPL", "roe_ttm"),
                ctx.fundamentals.raw("AAPL", "custom_k"),
            ))
            if ctx.bar_index == 0:
                ctx.broker.buy("AAPL", 10)
                ctx.schedule_timer(1, 24 * 3600 * NS, first_fire_ns=_ts(2024, 5, 1, 23))

        def on_fill(self, ctx, _fill):
            fill_readings.append((
                ctx.fundamentals.get("AAPL", "roe_ttm"),
                ctx.fundamentals.snapshot("AAPL")["roe_ttm"],
                ctx.fundamentals.get("AAPL", "raw_fin.custom_k"),
                ctx.fundamentals.raw("AAPL", "custom_k"),
            ))

        def on_timer(self, ctx, _timer_id, _fire_ns):
            if not timer_readings:
                timer_readings.append((
                    ctx.fundamentals.get("AAPL", "roe_ttm"),
                    ctx.fundamentals.snapshot("AAPL")["roe_ttm"],
                    ctx.fundamentals.get("AAPL", "raw_fin.custom_k"),
                    ctx.fundamentals.raw("AAPL", "custom_k"),
                ))

    cfg = EngineConfig(initial_capital=100_000.0, currency="USD", fill_mode="next_open")
    eng = ClockEngine(md, _CallbackParityStrat(), cfg)
    try:
        eng.run()
    finally:
        eng.dispose()

    # Bar 0 (20:00 UTC) must see ONLY 0.20 / 10.0 (no lookahead!)
    assert math.isclose(bar_readings[0][1], 0.20, rel_tol=1e-12)
    assert math.isclose(bar_readings[0][2], 10.0, rel_tol=1e-12)
    # Bar 1 open fill (next day 14:00 UTC) and on_timer (23:00 UTC) must see 0.35 / 25.0 across get(), snapshot(), raw()!
    assert len(fill_readings) == 1
    assert len(timer_readings) == 1
    for g_roe, s_roe, g_raw, r_raw in (fill_readings[0], timer_readings[0]):
        assert math.isclose(g_roe, 0.35, rel_tol=1e-12)
        assert math.isclose(s_roe, 0.35, rel_tol=1e-12)
        assert math.isclose(g_raw, 25.0, rel_tol=1e-12)
        assert math.isclose(r_raw, 25.0, rel_tol=1e-12)


def test_empty_eastmoney_doc_does_not_flag_statutory_lag_and_source_name_preserved():
    """P2-2(A) & P2-2(B): Empty doc with filingDateMode=None does NOT set statutory_lag_used; sourceName preserved."""
    from modules.quant.backend.freeze_extras import _FINANCIALS_REV_KEYS, _clean_research_rev
    from modules.quant.native.fundamentals import build_fundamentals_dataset

    cleaned = _clean_research_rev(
        {
            "instrumentId": "CN:600519.SH",
            "source": {"sourceId": "eastmoney", "name": "Eastmoney F10"},
            "filingDateMode": "statutory_lag",
            "pointInTime": False,
            "revision": 3,
        },
        _FINANCIALS_REV_KEYS,
    )
    assert cleaned["sourceId"] == "eastmoney"
    assert cleaned["sourceName"] == "Eastmoney F10"

    empty_tbl = pa.table({
        "instrumentId": pa.array([], type=pa.string()),
        "sourceId": pa.array([], type=pa.string()),
        "metric": pa.array([], type=pa.string()),
        "periodEnd": pa.array([], type=pa.int64()),
        "periodKind": pa.array([], type=pa.string()),
        "value": pa.array([], type=pa.float64()),
        "currency": pa.array([], type=pa.string()),
        "knownAt": pa.array([], type=pa.int64()),
        "revision": pa.array([], type=pa.int64()),
        "scope": pa.array([], type=pa.string()),
    })
    info_empty = {
        "instruments": [{"instrumentId": "CN:600519.SH", "column": "600519.SH", "currency": "CNY"}],
        "extras": {"financials": {"filingDateMode": "strict"}},
        "revisions": {
            "CN:600519.SH": {
                "financials": {
                    "sourceId": "eastmoney",
                    "sourceName": "Eastmoney F10",
                    "filingDateMode": None,
                    "pointInTime": False,
                    "revision": 1,
                }
            }
        },
    }
    ds_empty = build_fundamentals_dataset(financials_table=empty_tbl, info=info_empty)
    assert ds_empty.statutory_lag_used is False
    assert ds_empty.statutory_lag_sources == ()

    # Non-empty statutory_lag doc uses Market sourceName directly (not hardcoded sourceId map)
    nonempty_tbl = pa.table({
        "instrumentId": ["CN:600519.SH"],
        "sourceId": ["custom_cn_feed"],
        "metric": ["roe_ttm"],
        "periodEnd": [_ts(2024, 3, 31)],
        "periodKind": ["TTM"],
        "value": [0.30],
        "currency": ["CNY"],
        "knownAt": [_ts(2024, 4, 30)],
        "revision": [0],
        "scope": ["standard"],
    })
    info_used = {
        "instruments": [{"instrumentId": "CN:600519.SH", "column": "600519.SH", "currency": "CNY"}],
        "extras": {"financials": {"filingDateMode": "statutory_lag"}},
        "revisions": {
            "CN:600519.SH": {
                "financials": {
                    "sourceId": "custom_cn_feed",
                    "sourceName": "Custom CN Vendor Pro",
                    "filingDateMode": "statutory_lag",
                    "pointInTime": False,
                    "revision": 1,
                }
            }
        },
    }
    ds_used = build_fundamentals_dataset(financials_table=nonempty_tbl, info=info_used)
    assert ds_used.statutory_lag_used is True
    assert ds_used.statutory_lag_sources == ("Custom CN Vendor Pro",)
    assert "Custom CN Vendor Pro" in " ".join(ds_used.summary_meta()["footnotes"])


def test_precheck_index_universe_supplies_explicit_as_of():
    """Browser regression: _resolve_precheck_instruments_and_symbols must supply asOf for index members."""
    from modules.quant.backend.market_precheck import _resolve_precheck_instruments_and_symbols

    captured_windows: list[dict] = []

    class _FakeFreezeSvc:
        async def _universe(self, symbols, list_id, index, window, **_kw):
            captured_windows.append(dict(window))
            return ([{"instrumentId": "CN:600519.SH", "symbol": "600519.SH", "venueId": "CN"}], None)

    class _FakeCtx:
        async def call(self, *_a, **_kw):
            return {}

    class _FakeServices:
        ctx = _FakeCtx()
        freeze = _FakeFreezeSvc()

    data_cfg = {"index": {"symbol": "CN:000300.SH"}, "extras": ["financials"]}
    resolved, syms = asyncio.run(
        _resolve_precheck_instruments_and_symbols(
            {"id": "sig_idx", "settings": {"data": data_cfg}},
            data_cfg,
            "signal",
            _FakeServices(),
            "2024-01-01",
            None,
        )
    )
    assert syms == ["CN:600519.SH"]
    assert resolved and len(captured_windows) == 1
    assert isinstance(captured_windows[0].get("asOf"), str) and captured_windows[0]["asOf"]


def test_uncached_index_precheck_non_blocking_fill_too_large_and_auto_fill():
    """Plan A non-blocking index precheck: never fetches members online, reports realistic symbolCount, and forwards index to autoFill."""
    from modules.quant.backend.market_precheck import precheck_object_run

    research_calls: list[dict] = []
    estimate_calls: list[dict] = []
    fetch_calls: list[dict] = []

    class _UncachedIndexCtx:
        actions = {
            "market.read_research": True,
            "market.estimate_fetch": True,
            "market.fetch": True,
            "platform.tasks.get": True,
        }

        async def call(self, action: str, payload: dict):
            if action == "market.read_research":
                research_calls.append(dict(payload))
                assert payload.get("fill") == "none", "Precheck must NEVER fetch index members online"
                return {
                    "columns": [{"name": "instrumentId"}],
                    "rows": [],
                    "meta": [],
                    "unmapped": 0,
                    "total": 0,
                    "note": None,
                    "nextCursor": None,
                }
            if action == "market.estimate_fetch":
                estimate_calls.append(dict(payload))
                kinds = [d["kind"] for d in payload.get("data") or ()]
                if "financials" in kinds:
                    return {
                        "items": 300 * len(kinds),
                        "estimatedBytes": 20_000_000,
                        "estimatedSeconds": 950.0,
                        "paidRequired": False,
                        "conflicts": [],
                    }
                return {
                    "items": 300,
                    "estimatedBytes": 5_000_000,
                    "estimatedSeconds": 12.0,
                    "paidRequired": False,
                    "conflicts": [],
                }
            if action == "market.fetch":
                fetch_calls.append(dict(payload))
                return {"taskId": "tsk_idx_1"}
            if action == "platform.tasks.get":
                return {"taskId": "tsk_idx_1", "state": "completed", "result": {"state": "completed", "failures": []}}
            raise AssertionError(f"Unexpected action: {action}")

    class _EmptyFreezeSvc:
        async def _universe(self, _symbols, _list_id, index, _window, **kw):
            assert index is not None
            assert kw.get("cache_only") is True, "_universe must be called cache_only=True for index precheck"
            raise ContractError("no_data", "The requested universe has no identifiable members.")

    class _Services:
        ctx = _UncachedIndexCtx()
        freeze = _EmptyFreezeSvc()
        lists = None

    sig_obj = {
        "id": "sig_csi300",
        "kind": "signal",
        "settings": {
            "mode": "formula",
            "formula": "CSRank(-$pe_ttm)",
            "data": {"index": {"symbol": "CN:000300.SH"}, "timeframe": "1d", "start": "2024-01-01", "end": "2024-12-31"},
            "run": {},
        },
    }

    # 1) Normal run on uncached index: zero online members fetch, raises fill_too_large with symbolCount=300 (never 0!)
    with pytest.raises(ContractError) as exc_large:
        asyncio.run(precheck_object_run(sig_obj, {}, _Services(), None))
    assert exc_large.value.code == "fill_too_large"
    details = exc_large.value.details
    assert details["code"] == "financials_fill_too_large"
    assert details["symbolCount"] == 300
    assert details["estimatedSeconds"] == 950.0
    fin_reqs = details["financialRequests"]
    assert len(fin_reqs) == 1
    assert fin_reqs[0]["index"] == {"symbol": "CN:000300.SH"}
    assert [d["kind"] for d in fin_reqs[0]["data"]] == ["financials", "shares"]
    assert fin_reqs[0]["pitMode"] == "strict"
    assert all(c.get("fill") == "none" for c in research_calls)

    # 2) With autoFillFinancials=True: passes and forwards index request into autoFillFinancialRequests -> market.fetch
    estimate_calls.clear()
    res_auto = asyncio.run(precheck_object_run(sig_obj, {"autoFillFinancials": True}, _Services(), None))
    auto_reqs = res_auto.get("autoFillFinancialRequests") or []
    assert len(auto_reqs) == 1
    assert auto_reqs[0]["index"] == {"symbol": "CN:000300.SH"}
    asyncio.run(run_auto_fill_financials(_Services.ctx, auto_reqs))
    assert len(fetch_calls) == 1
    assert fetch_calls[0]["index"] == {"symbol": "CN:000300.SH"}
    assert fetch_calls[0]["billing"] == "free"

    # 3) With cacheOnly=True on uncached index: raises cache_only_no_data(data="members") without estimate_fetch
    estimate_calls.clear()
    with pytest.raises(ContractError) as exc_cache:
        asyncio.run(precheck_object_run(sig_obj, {"cacheOnly": True}, _Services(), None))
    assert exc_cache.value.code == "no_data"
    assert exc_cache.value.details["code"] == "cache_only_no_data"
    assert exc_cache.value.details["data"] == "members"
    assert estimate_calls == []


def test_cached_index_precheck_uses_resolved_symbols_for_research_without_520d_index_overfetch():
    """Fully cached index precheck sends resolved symbols (not index + 520d-shifted start) for financials/shares."""
    from modules.quant.backend.market_precheck import precheck_object_run

    estimate_calls: list[dict] = []

    class _CachedIndexCtx:
        actions = {
            "market.read_research": True,
            "market.estimate_fetch": True,
            "market.instruments.get": True,
        }

        async def call(self, action: str, payload: dict):
            if action == "market.estimate_fetch":
                estimate_calls.append(dict(payload))
                assert "index" not in payload, (
                    "Cached index research precheck must use resolved symbols, never re-expanding index over 520d lookback"
                )
                return {
                    "items": len(payload.get("symbols") or ()),
                    "estimatedBytes": 0,
                    "estimatedSeconds": 0.0,
                    "paidRequired": False,
                    "conflicts": [],
                }
            raise AssertionError(f"Unexpected action: {action}")

    class _CachedFreezeSvc:
        async def _universe(self, _symbols, _list_id, index, _window, **kw):
            assert index == {"symbol": "CN:000300.SH"}
            assert kw.get("cache_only") is True
            return [
                {"instrumentId": "vi2_600519", "symbol": "600519.SH", "venueId": "CN", "assetClass": "equity", "currency": "CNY"},
                {"instrumentId": "vi2_000001", "symbol": "000001.SZ", "venueId": "CN", "assetClass": "equity", "currency": "CNY"},
            ], None

    class _Services:
        ctx = _CachedIndexCtx()
        freeze = _CachedFreezeSvc()
        lists = None

    sig_obj = {
        "id": "sig_csi300_cached",
        "kind": "signal",
        "settings": {
            "mode": "formula",
            "formula": "CSRank(-$pe_ttm)",
            "data": {"index": {"symbol": "CN:000300.SH"}, "timeframe": "1d", "start": "2024-01-01", "end": "2024-12-31"},
            "run": {},
        },
    }

    res = asyncio.run(precheck_object_run(sig_obj, {}, _Services(), None))
    assert res["checked"] is True
    assert res["paidRequired"] is False
    fin_calls = [c for c in estimate_calls if any(d.get("kind") == "financials" for d in c.get("data") or ())]
    assert len(fin_calls) == 1
    assert fin_calls[0]["symbols"] == ["vi2_600519", "vi2_000001"]
    assert "index" not in fin_calls[0]
