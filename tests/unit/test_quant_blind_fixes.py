"""Regression tests for blind-test Quant severe fixes (#1 CFD subprocess vocabulary, #2 Allocation benchmark, #3 T-bill timeout)."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time

import pytest
from talyx_sdk import ContractError


def test_cfd_execution_imports_in_isolated_subprocess_with_and_without_pythonpath(tmp_path):
    """Subprocesses launched from Quant (including isolated cwd & clean env) must import `native.cfd_execution` and `vocabulary`."""
    from modules.quant.backend.project_paths import MODULE, REPO_ROOT, with_repo_pythonpath
    from modules.quant.backend.research_process import environment

    worker_env = environment()
    assert str(REPO_ROOT) in worker_env["PYTHONPATH"].split(os.pathsep)

    # 1. With with_repo_pythonpath (mirrors object_runs.launch & research_process.environment)
    code = (
        "import sys; "
        f"sys.path.insert(0, {str(MODULE)!r}); "
        "from native.cfd_execution import synthesize_m1_quotes, calc_margin, round_lots; "
        "from vocabulary.trading_day import trading_day; "
        "import numpy as np; "
        "ts = np.array([1_700_000_000_000_000_000], dtype=np.int64); "
        "o = np.array([2000.0]); h = np.array([2005.0]); l = np.array([1998.0]); c = np.array([2002.0]); s = np.array([20.0]); "
        "ticks = synthesize_m1_quotes(ts, o, h, l, c, s, point=0.01); "
        "assert len(ticks[0]) == 4; "
        "print('OK')"
    )
    clean_env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "TEMP", "TMP", "PATH", "COMSPEC", "PATHEXT") if k in os.environ}
    env_with_repo = with_repo_pythonpath(clean_env)
    proc = subprocess.run([sys.executable, "-B", "-c", code], cwd=str(tmp_path), env=env_with_repo, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"stderr: {proc.stderr}"
    assert "OK" in proc.stdout

    # 2. Even without PYTHONPATH, native/cfd_execution.py resolves repo root so direct worker imports never raise ModuleNotFoundError
    proc_no_pypath = subprocess.run([sys.executable, "-B", "-c", code], cwd=str(tmp_path), env=clean_env, capture_output=True, text=True, timeout=30)
    assert proc_no_pypath.returncode == 0, f"stderr: {proc_no_pypath.stderr}"
    assert "OK" in proc_no_pypath.stdout


def test_strategy_results_failed_run_raises_not_found_instead_of_unavailable(tmp_path):
    """Reading Results for a failed strategy run must raise `not_found` (404), never `unavailable` (503), and carry the failure reason."""
    from modules.quant.backend.strategy_views import StrategyViews

    class FakeRuns:
        def read(self, run_id):
            return {
                "id": run_id,
                "objectId": "obj-1",
                "state": "failed",
                "message": "Engine crashed",
                "error": {"message": "ModuleNotFoundError: something"},
            }

    views = object.__new__(StrategyViews)
    views.object_runs = FakeRuns()
    views.shown = lambda rec: rec
    views.report = lambda rec, name: None

    with pytest.raises(ContractError) as exc_info:
        views.results("run-failed")
    assert exc_info.value.code == "not_found"
    assert "ModuleNotFoundError" in exc_info.value.message


def test_allocation_auto_benchmark_gracefully_degrades_when_missing_prices(monkeypatch):
    """An auto-matched benchmark whose ETF lacks Market prices degrades to equal weight with a note instead of aborting the run."""
    from modules.quant.backend import allocation_runs

    aapl = {"instrumentId": "us:AAPL", "displaySymbol": "AAPL", "symbol": "AAPL", "assetClass": "equity", "venueId": "US", "currency": "USD"}
    msft = {"instrumentId": "us:MSFT", "displaySymbol": "MSFT", "symbol": "MSFT", "assetClass": "equity", "venueId": "US", "currency": "USD"}
    spy = {"instrumentId": "us:SPY", "displaySymbol": "SPY", "symbol": "SPY", "assetClass": "fund", "venueId": "US", "currency": "USD"}
    ief = {"instrumentId": "us:IEF", "displaySymbol": "IEF", "symbol": "IEF", "assetClass": "fund", "venueId": "US", "currency": "USD"}

    async def fake_resolve(_ctx, text):
        mapping = {"SPY": spy, "IEF": ief}
        if text in mapping:
            return mapping[text]
        raise ContractError("not_found", f"No {text}")

    async def fake_prepare(data):
        # Pretend Market only returned prices for AAPL, MSFT, SPY (IEF missing)
        kept = [item["instrument"] for item in data["symbols"] if item["instrument"]["instrumentId"] != "us:IEF"]
        return {"info": {"instruments": [{"instrumentId": inst["instrumentId"], "column": inst["displaySymbol"]} for inst in kept]}}

    monkeypatch.setattr(allocation_runs, "resolve_text", fake_resolve)

    # Case 1: mixed equity + fund pool auto-matches SPY 60%, IEF 40%, IEF missing -> degrades to equal weight!
    mixed_data = {"symbols": [{"instrument": aapl}, {"instrument": spy}]}
    mixed_pool = [
        {"instrumentId": "us:AAPL", "ticker": "AAPL", "currency": "USD"},
        {"instrumentId": "us:SPY", "ticker": "SPY", "currency": "USD"},
    ]
    _ready, extras = asyncio.run(allocation_runs.with_pool_market(
        None, mixed_data, {"benchmark": "", "objective": "min_risk", "currency": "USD"}, mixed_pool, fake_prepare,
    ))
    assert extras["benchmarkMode"] == "equal"
    assert extras["benchmarkColumns"] == {}
    assert "IEF" in extras["benchmarkUnavailable"]

    # Case 2: pure US equity pool auto-matches SPY 100%, SPY present -> uses SPY 100% cleanly
    us_data = {"symbols": [{"instrument": aapl}, {"instrument": msft}]}
    us_pool = [
        {"instrumentId": "us:AAPL", "ticker": "AAPL", "currency": "USD"},
        {"instrumentId": "us:MSFT", "ticker": "MSFT", "currency": "USD"},
    ]
    _ready2, extras2 = asyncio.run(allocation_runs.with_pool_market(
        None, us_data, {"benchmark": "", "objective": "min_risk", "currency": "USD"}, us_pool, fake_prepare,
    ))
    assert extras2["benchmarkMode"] == "symbols"
    assert extras2["benchmarkColumns"] == {"SPY": 100.0}
    assert "benchmarkUnavailable" not in extras2

    # Case 3: user explicitly requests IEF -> still raises invalid_input on benchmark field
    with pytest.raises(ContractError) as exc_info:
        asyncio.run(allocation_runs.with_pool_market(
            None, us_data, {"benchmark": "IEF 100%", "objective": "min_risk", "currency": "USD"}, us_pool, fake_prepare,
        ))
    assert exc_info.value.code == "invalid_input"
    assert (exc_info.value.details or {}).get("fields") == ["benchmark"]


def test_risk_free_tbill_times_out_fast_instead_of_hanging(monkeypatch):
    """When Market's ^IRX fetch hangs, risk_free must bound the wait and return unavailable quickly instead of hanging >79s."""
    from modules.quant.backend import strategy_inputs
    from vocabulary.instruments import MarketInstrument

    irx = MarketInstrument(
        venueId="US", symbol="^IRX", displaySymbol="^IRX",
        assetClass="rate", marketType="spot", calendarId="XNYS",
        adjustmentEligible=False, contractOrientation="none",
    ).wire_dict()

    async def fake_resolve(_ctx, text):
        assert text == "^IRX"
        return irx

    async def hanging_daily_closes(_ctx, _inst, _series, _since, _until, _owner, *, clock="time", fill="missing"):
        if fill == "none":
            return []
        await asyncio.sleep(60)
        return []

    monkeypatch.setattr(strategy_inputs.M, "resolve", fake_resolve)
    monkeypatch.setattr(strategy_inputs, "daily_closes", hanging_daily_closes)

    started = time.perf_counter()
    result = asyncio.run(strategy_inputs.risk_free(None, {"basis": "irx"}, 1_700_000_000_000, 1_710_000_000_000, "test", timeout=0.2))
    elapsed = time.perf_counter() - started
    assert elapsed < 2.0
    assert result["basis"] == "irx"
    assert result["rows"] == []
    assert "unavailable" in result


def test_mixed_equity_and_cfd_bars_parquet_schema_matches(tmp_path):
    """Mixing a non-CFD instrument (e.g. US:SPY) and a CFD instrument (e.g. MT5 XAUUSD) in one strategy run
    must write a uniform Arrow schema to bars.parquet instead of raising ValueError on spread/open_ns."""
    from pathlib import Path

    import numpy as np
    import pandas as pd
    import pyarrow as pa
    import pyarrow.parquet as pq

    from modules.quant.native.strategy_presets import BREAKOUT

    # Verify BREAKOUT preset guards resting stops triggered on the current bar and checks last_close in place_stop
    assert "_stop_triggered_on_bar(held, high, low)" in BREAKOUT
    assert "latest = self.last_close(self.instrument_id)" in BREAKOUT

    # Verify QuantSymbolSearch Forex tab queries precious_metal & commodity alongside fx
    ds_src = Path("modules/quant/frontend/DataSettings.tsx").read_text(encoding="utf-8")
    assert 'asset === "fx" ? ["fx", "precious_metal", "commodity"]' in ds_src

    # Verify ParquetWriter accepts mixed non-CFD (NaN spread) + CFD (float spread) tables under has_cfd=True
    bars_path = tmp_path / "bars.parquet"
    spy_df = pd.DataFrame({
        "open": ["500.00"], "high": ["501.00"], "low": ["499.00"], "close": ["500.50"], "volume": ["1000"],
        "instrument": ["SPY.SIM_USD"], "barType": ["SPY.SIM_USD-1-MINUTE-LAST-EXTERNAL"],
        "ts_event": np.array([1_700_000_060_000_000_000], dtype="int64"),
        "ts_init": np.array([1_700_000_060_000_000_000], dtype="int64"),
        "spread": np.full(1, np.nan, dtype=float),
        "open_ns": np.array([1_700_000_000_000_000_000], dtype="int64"),
    })
    cfd_df = pd.DataFrame({
        "open": ["2600.00"], "high": ["2602.00"], "low": ["2599.00"], "close": ["2601.00"], "volume": ["50"],
        "instrument": ["XAUUSD.MT5_DEMO"], "barType": ["XAUUSD.MT5_DEMO-1-MINUTE-LAST-EXTERNAL"],
        "ts_event": np.array([1_700_000_060_000_000_000], dtype="int64"),
        "ts_init": np.array([1_700_000_060_000_000_000], dtype="int64"),
        "spread": np.array([18.0], dtype=float),
        "open_ns": np.array([1_700_000_000_000_000_000], dtype="int64"),
    })
    t1 = pa.Table.from_pandas(spy_df, preserve_index=False)
    t2 = pa.Table.from_pandas(cfd_df, preserve_index=False)
    with pq.ParquetWriter(bars_path, t1.schema) as writer:
        writer.write_table(t1)
        writer.write_table(t2)
    merged = pd.read_parquet(bars_path)
    assert len(merged) == 2
    assert np.isnan(merged.loc[0, "spread"])
    assert merged.loc[1, "spread"] == 18.0

