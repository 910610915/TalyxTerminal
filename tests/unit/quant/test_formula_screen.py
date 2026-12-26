"""Real-logic unit tests for Block C batch formula screening and library correlation."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest
from talyx_sdk import ContractError

from modules.quant.backend.formula_screen import handle_evaluate_formulas
from modules.quant.backend.freeze_store import DataFreezeStore
from modules.quant.backend.library_store import LibraryStore
from modules.quant.native.signal_engine.batch_eval import (
    MAX_PAIRWISE_SIGNALS,
    evaluate_formula_batch,
)
from modules.quant.native.signal_engine.evaluator import evaluate_signal
from modules.quant.native.signal_engine.generators import (
    factor_correlation_matrix,
    generate_formula,
)
from modules.quant.native.signal_engine.panel import SignalPanel


def _make_panel(
    n_days: int = 90,
    n_stocks: int = 12,
    *,
    seed: int = 23,
    with_industry: bool = True,
    with_shares: bool = True,
) -> SignalPanel:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2023-01-03", periods=n_days, tz="UTC")
    labels = dates.as_unit("ms").asi8
    open_times = labels + 9 * 3600 * 1000
    close_times = labels + 16 * 3600 * 1000
    cols = [f"S{i:02d}" for i in range(n_stocks)]

    # Inject mild persistent trend so momentum/reversal formulas yield clean non-zero IC.
    drift = np.linspace(-0.0012, 0.0016, n_stocks)[None, :]
    rets = drift + rng.normal(0.0, 0.015, (n_days, n_stocks))
    close = 50.0 * np.exp(np.cumsum(rets, axis=0))
    open_ = close * np.exp(rng.normal(0.0, 0.003, (n_days, n_stocks)))
    high = np.maximum(open_, close) * (1.0 + np.abs(rng.normal(0.0, 0.007, (n_days, n_stocks))))
    low = np.minimum(open_, close) * (1.0 - np.abs(rng.normal(0.0, 0.007, (n_days, n_stocks))))
    volume = np.exp(rng.normal(13.5, 0.5, (n_days, n_stocks)))
    real_vwap = low + rng.uniform(0.3, 0.7, (n_days, n_stocks)) * (high - low)
    turnover = real_vwap * volume

    fields = {
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
        "raw_open": open_.copy(),
        "raw_high": high.copy(),
        "raw_low": low.copy(),
        "raw_close": close.copy(),
        "raw_volume": volume.copy(),
        "turnover": turnover,
        "mp": np.ones((n_days, n_stocks)),
        "mv": np.ones((n_days, n_stocks)),
    }
    member = np.ones((n_days, n_stocks), dtype=bool)
    instruments = [
        {
            "instrumentId": f"US:{col}",
            "displaySymbol": col,
            "symbol": f"US:{col}",
            "column": col,
            "assetClass": "equity",
            "calendarId": "XNYS",
            "currency": "USD",
        }
        for col in cols
    ]
    sessions = {
        ts.strftime("%Y-%m-%d"): [int(open_times[i]), int(close_times[i])]
        for i, ts in enumerate(dates)
    }
    info = {
        "timeframe": "1d",
        "annualization": 252,
        "dailyAnnualization": 252,
        "instruments": instruments,
        "calendars": {"XNYS": {"timezone": "America/New_York", "dayStart": "00:00", "sessions": sessions}},
    }
    industry = (
        pd.Series([["Tech", "Finance", "Health"][i % 3] for i in range(n_stocks)], index=cols)
        if with_industry
        else None
    )
    shares = np.broadcast_to(np.linspace(1e7, 5e7, n_stocks)[None, :], (n_days, n_stocks)).copy() if with_shares else None
    return SignalPanel(
        labels=labels,
        columns=cols,
        fields=fields,
        member=member,
        info=info,
        industry=industry,
        shares=shares,
        open_times=open_times,
        close_times=close_times,
    )


def _panel_to_freeze(store: DataFreezeStore, panel: SignalPanel) -> str:
    rows: list[dict[str, Any]] = []
    dates_str = [ts.strftime("%Y-%m-%d") for ts in panel.dates]
    for t_idx in range(len(panel.labels)):
        for c_idx, col in enumerate(panel.columns):
            rows.append({
                "time": int(panel.open_times[t_idx]),
                "openAt": int(panel.open_times[t_idx]),
                "closeAt": int(panel.close_times[t_idx]),
                "knownAt": int(panel.close_times[t_idx]),
                "sessionDate": dates_str[t_idx],
                "label": int(panel.labels[t_idx]),
                "instrumentId": panel.info["instruments"][c_idx]["instrumentId"],
                "column": col,
                "open": float(panel.fields["open"][t_idx, c_idx]),
                "high": float(panel.fields["high"][t_idx, c_idx]),
                "low": float(panel.fields["low"][t_idx, c_idx]),
                "close": float(panel.fields["close"][t_idx, c_idx]),
                "volume": float(panel.fields["volume"][t_idx, c_idx]),
                "turnover": float(panel.fields["turnover"][t_idx, c_idx]),
                "mp": 1.0,
                "mv": 1.0,
                "isMember": True,
            })
    bars = pd.DataFrame(rows)
    committed = store.write_freeze(
        fingerprint_payload={"symbols": [inst["instrumentId"] for inst in panel.info["instruments"]], "start": dates_str[0]},
        timeframe="1d",
        start_date=dates_str[0],
        end_date=dates_str[-1],
        bars=bars,
        info=panel.info,
        extras={},
        export=False,
    )
    return str(committed["freezeId"])


def _publish_signal_snapshot(lib_store: LibraryStore, panel: SignalPanel, name: str, values_2d: np.ndarray) -> str:
    rows_idx, cols_idx = np.nonzero(np.isfinite(values_2d))
    dates_arr = np.asarray([ts.strftime("%Y-%m-%d") for ts in panel.dates])
    inst_ids = np.asarray([inst["instrumentId"] for inst in panel.info["instruments"]])
    cols_arr = np.asarray(panel.columns)
    frame = pd.DataFrame({
        "date": dates_arr[rows_idx],
        "instrument": inst_ids[cols_idx],
        "symbol": cols_arr[cols_idx],
        "value": values_2d[rows_idx, cols_idx],
        "availableAt": pd.to_datetime(panel.close_times[rows_idx], unit="ms", utc=True),
    })
    _, ver = lib_store.publish_version(
        kind="signal",
        name=name,
        values=frame,
        source_kind="run",
        meta={"note": "unit test snapshot"},
    )
    return str(ver["versionId"])


def test_batch_eval_matches_canonical_evaluate_signal():
    """Core metrics match SignalEngine's canonical generate_formula + evaluate_signal."""
    panel = _make_panel(n_days=80, n_stocks=10, seed=11)
    expr = "CSRank($close / Ref($close, 5) - 1)"

    eligible, _ = panel.filter_mask(min_keep=5)
    fwd, _, _ = panel.forward_returns(holding=5, delay=1, return_clock="close_to_close")
    gen = generate_formula(panel, expr, eligible, extremes="mad3", scale="zscore", neutralize_mode="none")
    ref = evaluate_signal(panel, gen["signal"], fwd, holding=5, delay=1, return_clock="close_to_close", n_groups=5)
    ref_m = ref["metrics"]

    res = evaluate_formula_batch(
        panel,
        [expr],
        names=["mom5"],
        holding=5,
        delay=1,
        return_clock="close_to_close",
        n_groups=5,
        winsorize=3.0,
        standardize=True,
    )
    assert res["evaluated"] == 1
    assert res["succeeded"] == 1
    assert res["failed"] == 0
    row = res["results"][0]
    assert row["ok"] is True
    assert row["name"] == "mom5"
    assert row["validIcDays"] == ref_m["validIcDays"]
    assert row["predictedDays"] == ref_m["predictedDays"]
    assert row["constantPredictionDays"] == ref_m["constantPredictionDays"]
    assert abs(row["rankIc"] - ref_m["rankIc"]) < 1e-5
    assert abs(row["icir"] - ref_m["icir"]) < 1e-4
    assert abs(row["nwT"] - ref_m["neweyWestT"]) < 1e-4
    assert abs(row["icPosRate"] - ref_m["icPositiveRate"]) < 1e-4
    assert abs(row["longShortGross"] - ref_m["longShortGross"]) < 1e-4
    assert abs(row["longShortNet"] - ref_m["longShortNet"]) < 1e-4
    assert abs(row["turnover"] - ref_m["turnover"]) < 1e-4
    # Strictly JSON-serializable without NaN/Inf
    json.dumps(res, allow_nan=False)


def test_batch_eval_isolates_bad_formulas_and_ranks_correctly():
    """Syntax, unknown op, future-lookahead, empty, and all-NaN formulas fail individually without aborting."""
    panel = _make_panel(n_days=75, n_stocks=10, seed=31)
    formulas = [
        "$close / Ref($close, 5) - 1",
        "Ref($close, 10) / $close - 1",
        "CSRank($close + )",
        "UnknownOp($close, 5)",
        "Ref($close, -2)",
        "$open_interest",
        "   ",
        "CSZScore(($high - $low) / $close)",
    ]
    names = ["mom5", "rev10", "bad_syntax", "bad_op", "bad_future", "all_nan_oi", "blank", "range_vol"]

    res = evaluate_formula_batch(panel, formulas, names=names, sort_by="rankIc", top_k=20)
    assert res["evaluated"] == 8
    assert res["succeeded"] == 3
    assert res["failed"] == 5
    assert res["returned"] == 8
    assert res["truncated"] is False

    ok_rows = [r for r in res["results"] if r["ok"]]
    bad_rows = [r for r in res["results"] if not r["ok"]]
    assert len(ok_rows) == 3
    assert len(bad_rows) == 5
    # Successful rows come first, sorted by rankIc descending
    assert [r["ok"] for r in res["results"]] == [True, True, True, False, False, False, False, False]
    rank_ics = [r["rankIc"] for r in ok_rows]
    assert rank_ics == sorted(rank_ics, reverse=True)
    for bad in bad_rows:
        assert isinstance(bad["error"], str) and len(bad["error"]) > 0

    # Verify sort_by="abs_icir" and top_k truncation
    top2 = evaluate_formula_batch(panel, formulas, names=names, sort_by="abs_icir", top_k=2)
    assert top2["returned"] == 2
    assert top2["truncated"] is True
    assert all(r["ok"] for r in top2["results"])
    assert abs(top2["results"][0]["icir"]) >= abs(top2["results"][1]["icir"])


def test_batch_eval_library_dedup_pairwise_and_neutralize():
    """Library correlation detects exact and sign-flipped duplicates; pairwise matrix matches canonical formula."""
    panel = _make_panel(n_days=80, n_stocks=12, seed=42, with_industry=True, with_shares=True)
    eligible, _ = panel.filter_mask(min_keep=5)

    mom5_raw = panel.formula("$close / Ref($close, 5) - 1")
    rng = np.random.default_rng(99)
    ortho = rng.normal(0.0, 1.0, panel.shape)
    lib_signals = {"lib_mom5": mom5_raw, "lib_noise": ortho}

    formulas = [
        "$close / Ref($close, 5) - 1",
        "-($close / Ref($close, 5) - 1)",
        "$volume / Mean($volume, 10)",
    ]
    names = ["same_as_lib", "flipped_lib", "vol_ratio"]

    res = evaluate_formula_batch(
        panel,
        formulas,
        names=names,
        library_signals=lib_signals,
        correlation_threshold=0.7,
        include_pairwise_correlation=True,
        winsorize=0.02,
        standardize=True,
    )
    by_name = {r["name"]: r for r in res["results"]}
    assert by_name["same_as_lib"]["mostCorrelatedLibrary"] == "lib_mom5"
    assert by_name["same_as_lib"]["maxLibraryCorr"] > 0.99
    assert by_name["same_as_lib"]["redundant"] is True
    assert by_name["flipped_lib"]["mostCorrelatedLibrary"] == "lib_mom5"
    assert by_name["flipped_lib"]["maxLibraryCorr"] < -0.99
    assert by_name["flipped_lib"]["redundant"] is True
    assert res["redundantCount"] >= 2

    pw = res["pairwiseCorrelation"]
    assert pw is not None
    assert len(pw["names"]) == 3
    idx_same = pw["names"].index("same_as_lib")
    idx_flip = pw["names"].index("flipped_lib")
    assert pw["matrix"][idx_same][idx_same] == 1.0
    assert pw["matrix"][idx_same][idx_flip] < -0.99

    # Cross-check pairwise values against canonical factor_correlation_matrix
    canon = factor_correlation_matrix(
        {"same_as_lib": mom5_raw, "flipped_lib": -mom5_raw},
        eligible,
    )
    assert abs(pw["matrix"][idx_same][idx_flip] - canon["matrix"][0][1]) < 1e-3

    # Industry + size neutralization succeeds when panel has industry & shares
    neut_res = evaluate_formula_batch(
        panel,
        ["$close / Ref($close, 5) - 1"],
        neutralize="industry+size",
        standardize=True,
    )
    assert neut_res["succeeded"] == 1
    assert neut_res["results"][0]["ok"] is True


def test_batch_eval_size_budget_under_20k_chars():
    """Large batches, pairwise matrices, and adversarial long names stay strictly under 20,000 JSON chars."""
    from modules.quant.native.signal_engine.batch_eval import (
        MAX_RESPONSE_CHARS,
        fit_response_budget,
    )

    panel = _make_panel(n_days=55, n_stocks=8, seed=7)
    formulas = [
        f"CSRank(($close / Ref($close, {(i % 15) + 1}) - 1) + 0.001 * Mean($volume, {(i % 10) + 2}) / (Std($volume, {(i % 10) + 3}) + 1))"
        for i in range(60)
    ]
    res = evaluate_formula_batch(
        panel,
        formulas,
        top_k=50,
        include_pairwise_correlation=True,
    )
    encoded = json.dumps(res, ensure_ascii=False, allow_nan=False)
    assert len(encoded) < 20_000
    assert res["evaluated"] == 60
    assert res["succeeded"] == 60
    if res["pairwiseCorrelation"] is not None:
        assert len(res["pairwiseCorrelation"]["names"]) <= MAX_PAIRWISE_SIGNALS

    # Adversarial huge names + huge libraryCompared list stay strictly <= MAX_RESPONSE_CHARS
    adversarial = {
        "freezeId": "frz_adv",
        "evaluated": 2,
        "succeeded": 2,
        "failed": 0,
        "returned": 2,
        "truncated": False,
        "results": [
            {"name": "N" * 8000, "formula": "$close + " + "1+" * 4000 + "1", "ok": True, "mostCorrelatedLibrary": "L" * 8000},
            {"name": "M" * 8000, "formula": "$close", "ok": True, "mostCorrelatedLibrary": "K" * 8000},
        ],
        "libraryCompared": [{"versionId": f"lv_{i:04d}", "name": "Lib_" + ("X" * 900)} for i in range(40)],
        "libraryComparedCount": 40,
    }
    fitted = fit_response_budget(adversarial, MAX_RESPONSE_CHARS)
    assert len(json.dumps(fitted, ensure_ascii=False, allow_nan=False)) <= MAX_RESPONSE_CHARS


def test_handle_evaluate_formulas_freeze_id_and_real_library_store(tmp_path: Path):
    """End-to-end read-only handler with real DataFreezeStore + LibraryStore (explicit & all-signal modes)."""
    panel = _make_panel(n_days=75, n_stocks=10, seed=55)
    freeze_store = DataFreezeStore(tmp_path / "freezes")
    freeze_id = _panel_to_freeze(freeze_store, panel)

    lib_store = LibraryStore(tmp_path / "library")
    mom5_vals = panel.formula("$close / Ref($close, 5) - 1")
    v_mom5 = _publish_signal_snapshot(lib_store, panel, "saved_mom5", mom5_vals)
    v_noise = _publish_signal_snapshot(
        lib_store,
        panel,
        "saved_noise",
        np.random.default_rng(123).normal(0.0, 1.0, panel.shape),
    )
    # Also publish a non-signal strategy_returns snapshot to ensure compareAllLibrarySignals ignores it
    strat_frame = pd.DataFrame({
        "date": [ts.strftime("%Y-%m-%d") for ts in panel.dates],
        "value": np.zeros(len(panel.dates)),
        "availableAt": pd.to_datetime(panel.close_times, unit="ms", utc=True),
    })
    lib_store.publish_version(
        kind="strategy_returns",
        name="some_strategy",
        values=strat_frame,
        source_kind="run",
        currency="USD",
        calendar_id="XNYS",
        net_of_cost=True,
    )

    progress_events: list[dict[str, Any]] = []
    fake_call = SimpleNamespace(progress=lambda payload: progress_events.append(dict(payload)))

    # Intentionally omit store / run_store to prove handle_evaluate_formulas never writes objects or runs.
    services = SimpleNamespace(
        root=tmp_path,
        freeze_store=freeze_store,
        library=SimpleNamespace(store=lib_store),
        freeze=None,
    )

    try:
        res_all = asyncio.run(
            handle_evaluate_formulas(
                {
                    "freezeId": freeze_id,
                    "formulas": [
                        {"name": "dup_mom5", "formula": "$close / Ref($close, 5) - 1"},
                        {"name": "bad_one", "formula": "Ref($close, -1)"},
                        {"name": "vol_mom", "formula": "$volume / Mean($volume, 10)"},
                    ],
                    "compareAllLibrarySignals": True,
                    "correlationThreshold": 0.7,
                    "includePairwiseCorrelation": True,
                },
                services,
                fake_call,
            )
        )
        assert res_all["freezeId"] == freeze_id
        assert res_all["symbols"] == 10
        assert res_all["bars"] == 75
        assert res_all["evaluated"] == 3
        assert res_all["succeeded"] == 2
        assert res_all["failed"] == 1
        compared_ids = {item["versionId"] for item in res_all["libraryCompared"]}
        assert compared_ids == {v_mom5, v_noise}
        by_name = {r["name"]: r for r in res_all["results"]}
        assert by_name["dup_mom5"]["mostCorrelatedLibrary"] == "saved_mom5"
        assert by_name["dup_mom5"]["redundant"] is True
        assert by_name["bad_one"]["ok"] is False
        assert len(progress_events) >= 3
        assert len(json.dumps(res_all, ensure_ascii=False, allow_nan=False)) < 20_000

        # Explicit compareLibraryVersionIds mode
        res_explicit = asyncio.run(
            handle_evaluate_formulas(
                {
                    "freezeId": freeze_id,
                    "formulas": ["$close / Ref($close, 5) - 1"],
                    "compareLibraryVersionIds": [v_mom5],
                },
                services,
                None,
            )
        )
        assert [item["versionId"] for item in res_explicit["libraryCompared"]] == [v_mom5]
        assert res_explicit["results"][0]["redundant"] is True
    finally:
        lib_store.close()
        freeze_store.close()


def test_handle_evaluate_formulas_data_freeze_cache_only_and_extras(tmp_path: Path):
    """When freezeId is omitted, data triggers freeze_bars with scanned extras and cache_only passthrough."""
    panel = _make_panel(n_days=65, n_stocks=8, seed=77, with_industry=True, with_shares=True)
    freeze_store = DataFreezeStore(tmp_path / "freezes")
    freeze_id = _panel_to_freeze(freeze_store, panel)
    lib_store = LibraryStore(tmp_path / "library")

    captured_calls: list[dict[str, Any]] = []

    class _SpyFreeze:
        async def freeze_bars(
            self,
            *,
            symbols=None,
            list_id=None,
            index=None,
            timeframe="1d",
            start: str = "2023-01-01",
            end=None,
            extras=None,
            call=None,
            export=True,
            by_code=False,
            signal=None,
            derived_series=None,
            source=None,
            replace_source=False,
            cache_only: bool = False,
        ) -> dict[str, Any]:
            captured_calls.append({
                "symbols": symbols,
                "timeframe": timeframe,
                "start": start,
                "end": end,
                "extras": list(extras or []),
                "export": export,
                "cache_only": cache_only,
            })
            return {"freezeId": freeze_id}

    try:
        services = SimpleNamespace(
            root=tmp_path,
            freeze_store=freeze_store,
            library=SimpleNamespace(store=lib_store),
            freeze=_SpyFreeze(),
        )
        res = asyncio.run(
            handle_evaluate_formulas(
                {
                    "data": {
                        "symbols": [f"US:S{i:02d}" for i in range(8)],
                        "timeframe": "1d",
                        "start": "2023-01-03",
                        "end": "2023-04-10",
                    },
                    "cacheOnly": True,
                    "formulas": [
                        "$close / Ref($close, 5) - 1",
                        "IndRank($close) + $size + $open_interest",
                    ],
                },
                services,
                None,
            )
        )
        assert res["freezeId"] == freeze_id
        assert len(captured_calls) == 1
        assert captured_calls[0]["cache_only"] is True
        assert captured_calls[0]["export"] is False
        assert {"industry", "shares", "open_interest"}.issubset(set(captured_calls[0]["extras"]))

        # data.cacheOnly=True inside data dict must also enforce cache_only=True
        res2 = asyncio.run(
            handle_evaluate_formulas(
                {
                    "data": {
                        "symbols": [f"US:S{i:02d}" for i in range(8)],
                        "start": "2023-01-03",
                        "cacheOnly": True,
                    },
                    "formulas": ["$close / Ref($close, 5) - 1"],
                },
                services,
                None,
            )
        )
        assert res2["succeeded"] == 1
        assert captured_calls[-1]["cache_only"] is True
    finally:
        lib_store.close()
        freeze_store.close()


def test_handle_evaluate_formulas_validation_errors(tmp_path: Path):
    """Invalid requests fail cleanly with ContractError instead of raw exceptions."""
    freeze_store = DataFreezeStore(tmp_path / "freezes")
    lib_store = LibraryStore(tmp_path / "library")
    services = SimpleNamespace(
        root=tmp_path,
        freeze_store=freeze_store,
        library=SimpleNamespace(store=lib_store),
        freeze=None,
    )
    try:
        with pytest.raises(ContractError) as exc_empty:
            asyncio.run(handle_evaluate_formulas({"freezeId": "frz_x", "formulas": []}, services, None))
        assert exc_empty.value.code == "invalid_input"

        with pytest.raises(ContractError) as exc_too_many:
            asyncio.run(handle_evaluate_formulas({"freezeId": "frz_x", "formulas": ["$close"] * 201}, services, None))
        assert exc_too_many.value.code == "invalid_input"

        with pytest.raises(ContractError) as exc_missing_freeze:
            asyncio.run(handle_evaluate_formulas({"freezeId": "frz_missing", "formulas": ["$close"]}, services, None))
        assert exc_missing_freeze.value.code == "not_found"

        with pytest.raises(ContractError) as exc_no_data:
            asyncio.run(handle_evaluate_formulas({"formulas": ["$close"]}, services, None))
        assert exc_no_data.value.code == "invalid_input"
    finally:
        lib_store.close()
        freeze_store.close()


def test_evaluate_formulas_public_contract_roundtrip(tmp_path: Path):
    """Public action declaration, Pydantic input/output models, and handler registration align end-to-end."""
    from modules.quant.backend.entry import module
    from modules.quant.backend.public_inputs import EvaluateFormulas
    from modules.quant.backend.public_objects import register_object_actions
    from modules.quant.backend.public_results import EvaluateFormulasResult

    assert "evaluate_formulas" in module.actions
    decl = module.actions["evaluate_formulas"]
    assert list(decl.effects) == ["read"]
    assert decl.task is True

    freeze_store = DataFreezeStore(tmp_path / "freezes")
    lib_store = LibraryStore(tmp_path / "library")
    try:
        panel = _make_panel(n_days=70, n_stocks=10, seed=41)
        fid = _panel_to_freeze(freeze_store, panel)
        services = SimpleNamespace(
            root=tmp_path,
            freeze_store=freeze_store,
            library=SimpleNamespace(store=lib_store),
            freeze=None,
            registry=None,
            objects=None,
            runs=None,
            notebooks=None,
            lists=None,
            packages=None,
        )
        fake_ctx = SimpleNamespace(handlers={}, workspace=lambda: "ws-1")
        register_object_actions(fake_ctx, services)
        assert "evaluate_formulas" in fake_ctx.handlers

        validated_in = EvaluateFormulas.model_validate(
            {
                "freezeId": fid,
                "formulas": [
                    "CSRank($close / Ref($close, 5) - 1)",
                    {"name": "rev3", "formula": "-CSRank($close / Ref($close, 3) - 1)"},
                ],
                "sortBy": "abs_icir",
                "topK": 10,
                "cacheOnly": True,
            }
        )
        raw_out = asyncio.run(
            fake_ctx.handlers["evaluate_formulas"](
                validated_in.model_dump(mode="json", exclude_unset=True, by_alias=True),
                None,
            )
        )
        validated_out = EvaluateFormulasResult.model_validate(raw_out)
        assert validated_out.freezeId == fid
        assert validated_out.evaluated == 2
        assert validated_out.succeeded == 2
        assert validated_out.failed == 0
    finally:
        lib_store.close()
        freeze_store.close()

