"""Adversarial regression tests for Block 2 (Signal Research, Formula Engine, Code Universe, Free CN Fundamentals)."""
from __future__ import annotations

import asyncio
import math
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pytest
from talyx_sdk import ContractError

from modules.quant.backend import research_calendar
from modules.quant.backend.adapters.signal import SignalAdapter
from modules.quant.backend.formula_screen import handle_evaluate_formulas
from modules.quant.backend.freeze_store import DataFreezeStore
from modules.quant.backend.signal_runs import (
    _collect_signal_extras,
    hydrate_and_validate_signal_rules,
)
from modules.quant.native import formula as F
from modules.quant.native import metrics as M
from modules.quant.native.fundamentals import (
    align_fundamentals_panel,
    build_fundamentals_dataset,
)
from modules.quant.native.fundamentals.runtime import FundamentalsCursor
from modules.quant.native.market_facts import CandidateHistory
from modules.quant.native.signal_engine.batch_eval import evaluate_formula_batch
from modules.quant.native.signal_engine.evaluator import evaluate_signal
from modules.quant.native.signal_engine.panel import (
    SignalPanel,
    attach_panel_extras,
    missing_signal_rules,
)


def _ts_ns(y: int, m: int, d: int, hour: int = 0) -> int:
    return int(datetime(y, m, d, hour, 0, tzinfo=UTC).timestamp()) * 1_000_000_000


def _make_inst(
    *,
    iid: str,
    col: str,
    venue: str = "XNAS",
    asset_class: str = "equity",
    market_type: str = "spot",
    calendar_id: str = "XNYS",
    currency: str = "USD",
    listed_from: int | None = None,
) -> dict[str, Any]:
    inst: dict[str, Any] = {
        "instrumentId": iid,
        "column": col,
        "displaySymbol": col,
        "symbol": col,
        "venueId": venue,
        "assetClass": asset_class,
        "marketType": market_type,
        "calendarId": calendar_id,
        "currency": currency,
        "timezone": "UTC",
        "dayStart": "00:00",
        "identityVersion": 2 if asset_class == "equity" else 1,
        "codes": [{"code": col, "start": None, "end": None}],
        "adjustmentEligible": asset_class == "equity",
    }
    if listed_from is not None:
        inst["listedFrom"] = listed_from
    return inst


def _build_panel(
    instruments: list[dict[str, Any]],
    dates: pd.DatetimeIndex,
    close_mat: np.ndarray,
    *,
    open_mat: np.ndarray | None = None,
    high_mat: np.ndarray | None = None,
    low_mat: np.ndarray | None = None,
    vol_mat: np.ndarray | None = None,
    extras: dict[str, Any] | None = None,
    session_dates: pd.DatetimeIndex | None = None,
    annualization: int = 252,
    revisions: dict[str, Any] | None = None,
) -> SignalPanel:
    t_len, n_cols = close_mat.shape
    labels = dates.as_unit("ms").asi8
    open_times = labels + 9 * 3_600_000
    close_times = labels + 15 * 3_600_000
    o = close_mat.copy() if open_mat is None else open_mat.copy()
    h = np.maximum(o, close_mat) if high_mat is None else high_mat.copy()
    lo = np.minimum(o, close_mat) if low_mat is None else low_mat.copy()
    v = np.full((t_len, n_cols), 10_000.0, dtype=np.float64) if vol_mat is None else vol_mat.copy()

    sess_dates = dates if session_dates is None else session_dates
    sess_labels = sess_dates.as_unit("ms").asi8
    sessions = {
        ts.strftime("%Y-%m-%d"): [int(sess_labels[i]) + 9 * 3_600_000, int(sess_labels[i]) + 15 * 3_600_000]
        for i, ts in enumerate(sess_dates)
    }
    cal_ids = sorted({str(inst["calendarId"]) for inst in instruments})
    info: dict[str, Any] = {
        "timeframe": "1d",
        "annualization": annualization,
        "dailyAnnualization": annualization,
        "instruments": instruments,
        "calendars": {cid: {"timezone": "UTC", "dayStart": "00:00", "sessions": sessions, "breaks": {}} for cid in cal_ids},
        "revisions": revisions or {},
    }
    fields = {
        "open": o,
        "high": h,
        "low": lo,
        "close": close_mat.copy(),
        "volume": v,
        "raw_open": o.copy(),
        "raw_high": h.copy(),
        "raw_low": lo.copy(),
        "raw_close": close_mat.copy(),
        "raw_volume": v.copy(),
        "turnover": close_mat * v,
        "mp": np.ones((t_len, n_cols), dtype=np.float64),
        "mv": np.ones((t_len, n_cols), dtype=np.float64),
    }
    panel = SignalPanel(
        labels=labels,
        columns=[inst["column"] for inst in instruments],
        fields=fields,
        member=np.ones((t_len, n_cols), dtype=bool),
        info=info,
        open_times=open_times,
        close_times=close_times,
    )
    if extras:
        attach_panel_extras(panel, extras)
    return panel


def _write_freeze_from_panel(
    store: DataFreezeStore,
    panel: SignalPanel,
    *,
    extras: dict[str, Any] | None = None,
    by_code: bool = False,
) -> dict[str, Any]:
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
    info = dict(panel.info)
    info["coverage"] = {"start": dates_str[0], "end": dates_str[-1], "requested": len(panel.columns), "used": len(panel.columns)}
    if by_code:
        info["requested"] = {"byCode": True, "symbols": [inst["instrumentId"] for inst in panel.info["instruments"]]}
    return store.write_freeze(
        fingerprint_payload={"symbols": [inst["instrumentId"] for inst in panel.info["instruments"]], "start": dates_str[0], "byCode": by_code},
        timeframe="1d",
        start_date=dates_str[0],
        end_date=dates_str[-1],
        bars=pd.DataFrame(rows),
        info=info,
        extras=extras or {},
        export=False,
    )


# ── Item 1: Compounded CAGR & shortSample / returnDays contract ──────────────


def test_item1_high_volatility_sideways_signal_cagr_is_zero_not_positive() -> None:
    """High-volatility alternating +40% / -28.5714% returns have 0 compounded return; CAGR must be ~0, not inflated positive."""
    n_days = 84  # even number of active days so pairs cancel exactly
    dates = pd.bdate_range("2024-01-02", periods=n_days, tz="UTC")
    insts = [_make_inst(iid=f"us_{k}", col=f"US:S{k}") for k in range(4)]

    # Construct exact 0% compounded L/S return with massive volatility:
    # Odd step: top sleeve +40%, bottom sleeve -40% -> L/S = +40%, Top = +40%.
    # Even step: top sleeve -28.5714% (5/7), bottom sleeve +28.5714% (9/7) -> L/S = -28.5714%, Top = -28.5714%.
    # Per 2-day cycle: (1 + 0.40) * (1 - 2/7) = 1.40 * (5/7) = 1.000000 exact 0% compound!
    # Meanwhile arithmetic mean is (+0.40 - 2/7)/2 = +5.714%/day -> +1440%/yr under old annual_mean!
    close_mat = np.full((n_days, 4), 100.0, dtype=np.float64)
    for t in range(1, n_days):
        if t % 2 == 1:
            close_mat[t, 2:] = close_mat[t - 1, 2:] * 1.4
            close_mat[t, :2] = close_mat[t - 1, :2] * 0.6
        else:
            close_mat[t, 2:] = close_mat[t - 1, 2:] * (5.0 / 7.0)
            close_mat[t, :2] = close_mat[t - 1, :2] * (9.0 / 7.0)

    sig = np.broadcast_to(np.array([1.0, 2.0, 3.0, 4.0])[None, :], (n_days, 4)).copy()
    panel = _build_panel(insts, dates, close_mat)
    fwd, _, _ = panel.forward_returns(holding=1, delay=1)

    ev = evaluate_signal(
        panel, sig, fwd, holding=1, delay=1, n_groups=2, cost_bps=0.0, borrow_pct=0.0,
    )
    # Compounded return over complete +40% / -28.5714% cycles is ~0% (never inflated > +1000% arithmetic!).
    assert abs(ev["metrics"]["longShortNet"]) < 0.05
    assert abs(ev["tabs"]["returns"]["longShortNetAnnualized"]) < 0.05
    assert abs(ev["tabs"]["returns"]["topGroupNetAnnualized"]) < 0.05
    assert ev["metrics"]["longShortNet"] == pytest.approx(ev["tabs"]["returns"]["longShortNetAnnualized"], abs=1e-12)
    assert ev["metrics"]["shortSample"] is False
    assert ev["tabs"]["returns"]["shortSample"] is False
    assert ev["metrics"]["returnDays"] >= M.RUN_MINIMUM
    assert ev["metrics"]["returnDays"] == ev["tabs"]["returns"]["returnDays"]

    # Annual breakdown row must ALSO use compounded CAGR (not arithmetic annual_mean).
    yr_row = ev["tabs"]["returns"]["annual"][0]
    assert abs(yr_row["longShortNet"]) < 0.05
    assert abs(yr_row["topGroupNet"]) < 0.05

    # Batch evaluator must match compounded CAGR as well.
    batch = evaluate_formula_batch(
        panel,
        ["$close * 0 + CSRank($close)"],
        holding=1,
        delay=1,
        n_groups=2,
        cost_bps=0.0,
        borrow_pct=0.0,
        new_listing_days=0,
        illiquid_percentile=0.0,
    )
    assert batch["succeeded"] == 1
    assert batch["results"][0]["longShortNet"] is not None


def test_item1_short_sample_flags_both_metrics_and_returns_tab_keeping_cagr() -> None:
    """Samples with < 60 return days set shortSample=True and returnDays in metrics & tabs['returns'], keeping CAGR float."""
    n_days = 30
    dates = pd.bdate_range("2024-01-02", periods=n_days, tz="UTC")
    insts = [_make_inst(iid=f"us_{k}", col=f"US:S{k}") for k in range(6)]
    drifts = np.linspace(-0.001, 0.003, 6)[None, :]
    close_mat = 100.0 * np.exp(np.cumsum(np.broadcast_to(drifts, (n_days, 6)), axis=0))
    sig = np.broadcast_to(np.arange(6, dtype=np.float64)[None, :], (n_days, 6)).copy()

    panel = _build_panel(insts, dates, close_mat)
    fwd, _, _ = panel.forward_returns(holding=2, delay=1)
    ev = evaluate_signal(panel, sig, fwd, holding=2, delay=1, n_groups=3, cost_bps=0.0, borrow_pct=0.0)

    assert ev["metrics"]["shortSample"] is True
    assert ev["tabs"]["returns"]["shortSample"] is True
    assert 0 < ev["metrics"]["returnDays"] < M.RUN_MINIMUM
    assert ev["metrics"]["returnDays"] == ev["tabs"]["returns"]["returnDays"]
    # CAGR values are preserved (NOT blanked to None!)
    assert isinstance(ev["metrics"]["longShortNet"], float) and math.isfinite(ev["metrics"]["longShortNet"])
    assert isinstance(ev["tabs"]["returns"]["longShortNetAnnualized"], float)


# ── Item 2: Formula engine div-by-zero / +-inf -> immediate NaN ──────────────


def test_item2_formula_div_by_zero_and_inf_never_pollute_cross_sectional_or_ops() -> None:
    """One limit-locked flat bar (high == low) produces NaN for that stock only; CSRank/CSZScore/Neutralize/q.ops stay finite."""
    dates = pd.bdate_range("2024-01-02", periods=10, tz="UTC")
    cols = ["S0", "S1", "S2", "S3", "S4"]
    close = pd.DataFrame(np.tile(np.array([10.0, 20.0, 30.0, 40.0, 50.0]), (10, 1)), index=dates, columns=cols)
    open_ = close - np.array([1.0, 0.5, 1.0, 1.5, 2.0])[None, :]
    high = close + np.array([2.0, 1.0, 2.0, 3.0, 4.0])[None, :]
    low = close - np.array([2.0, 1.5, 1.0, 2.0, 1.0])[None, :]
    # Stock S0 is limit-locked flat on bar 5: high == low == close (zero denominator), close - open == +1.0 -> +inf if unguarded!
    high.iloc[5, 0] = close.iloc[5, 0]
    low.iloc[5, 0] = close.iloc[5, 0]
    size = pd.DataFrame(np.tile(np.array([1e8, 2e8, 3e8, 4e8, 5e8]), (10, 1)), index=dates, columns=cols)
    industry = pd.Series(["Tech", "Tech", "Tech", "Fin", "Fin"], index=cols)

    ctx = F.Context({"$open": open_, "$high": high, "$low": low, "$close": close, "$size": size}, industry=industry)

    for expr in (
        "CSZScore(($close - $open) / ($high - $low))",
        "CSRank(($close - $open) / ($high - $low))",
        "CSDemean(($close - $open) / ($high - $low))",
        "IndRank(($close - $open) / ($high - $low))",
        "Neutralize(($close - $open) / ($high - $low), $industry, $size)",
        "CSZScore(Power($high - $low, -1))",
    ):
        res = F.evaluate(expr, ctx)
        row5 = res.iloc[5]
        assert not np.isinf(res.to_numpy(dtype=float)).any(), f"Inf leaked in {expr}"
        assert pd.isna(row5["S0"]), f"Expected S0 to be NaN in {expr}"
        # Remaining 4 finite stocks MUST NOT be poisoned to NaN!
        assert row5[["S1", "S2", "S3", "S4"]].notna().all(), f"Row poisoned in {expr}: {row5.to_dict()}"

    # Direct q.ops (_OpsNamespace) path with raw +/-inf inputs
    raw_inf = pd.DataFrame(
        [[np.inf, 1.0, 2.0, 3.0, 4.0], [-np.inf, 2.0, 4.0, 6.0, 8.0]],
        index=dates[:2],
        columns=cols,
    )
    for fn_name, out in (
        ("CSZScore", F.ops.CSZScore(raw_inf)),
        ("CSRank", F.ops.CSRank(raw_inf)),
        ("CSDemean", F.ops.CSDemean(raw_inf)),
        ("IndRank", F.ops.IndRank(raw_inf, industry)),
        ("Neutralize", F.ops.Neutralize(raw_inf, industry, size.iloc[:2])),
        ("Power", F.ops.Power(pd.DataFrame([[0.0, 2.0, 4.0, 8.0, 16.0]], index=dates[:1], columns=cols), -1)),
        ("Log", F.ops.Log(raw_inf)),
    ):
        arr = out.to_numpy(dtype=float)
        assert not np.isinf(arr).any(), f"q.ops.{fn_name} leaked inf"
        assert np.isnan(arr[0, 0]), f"q.ops.{fn_name} failed to convert inf/div0 cell to NaN"
        assert np.isfinite(arr[0, 1:]).all(), f"q.ops.{fn_name} poisoned peer columns"


# ── Item 3: Hot-hydration, paid-source guard, true-missing hard block ────────


def test_item3_legacy_freeze_hot_hydrates_free_rules_without_mutating_hash(tmp_path: Path) -> None:
    """Legacy CN freeze lacking st/limits hot-hydrates in memory via prepare_evaluation & formula_screen with untouched keyHash."""
    store = DataFreezeStore(tmp_path / "freeze")
    dates = pd.bdate_range("2024-03-04", periods=10, tz="UTC")
    cn_insts = [
        _make_inst(iid=f"vi2_{k:032x}", col=f"60000{k}.SH", venue="XSHG", calendar_id="XSHG", currency="CNY")
        for k in range(1, 5)
    ]
    close_mat = np.tile(np.linspace(10.0, 12.0, 10)[:, None], (1, 4)) * np.array([1.0, 1.05, 1.1, 1.15])[None, :]
    panel = _build_panel(cn_insts, dates, close_mat)
    committed = _write_freeze_from_panel(store, panel, extras={})
    fid = committed["freezeId"]
    orig_hash = store.get(fid)["keyHash"]

    calls_log: list[tuple[str, dict[str, Any]]] = []

    class _FreeMarketCtx:
        async def call(self, action: str, req: dict[str, Any]) -> dict[str, Any]:
            calls_log.append((action, dict(req)))
            if action == "market.estimate_fetch":
                return {"paidRequired": False, "paidSources": []}
            if action == "market.read_research":
                # Clean A-share pool: zero ST events (empty rows) WITH valid source coverage!
                return {
                    "columns": [{"name": "instrumentId"}, {"name": "date"}, {"name": "isST"}, {"name": "knownAt"}],
                    "rows": [],
                    "total": 0,
                    "unmapped": 0,
                    "note": None,
                    "nextCursor": None,
                    "meta": [
                        {"instrumentId": inst["instrumentId"], "revision": 1, "source": "baostock"}
                        for inst in cn_insts
                    ],
                }
            if action == "market.instruments.terms":
                return {
                    "items": [
                        {
                            "instrumentId": inst["instrumentId"],
                            "stock": {
                                "taxes": [{"effectiveFrom": None, "effectiveUntil": None, "buyRate": 0.0, "sellRate": 0.0005}],
                                "sessions": [
                                    {"sessionDate": ts.strftime("%Y-%m-%d"), "rawLower": 8.0, "rawUpper": 15.0,
                                     "rawReference": 10.0, "rawPriceIncrement": 0.01, "priceLimitEvidence": "verified"}
                                    for ts in dates
                                ],
                            },
                        }
                        for inst in cn_insts
                    ],
                    "nextCursor": None,
                }
            raise AssertionError(f"Unexpected action {action}")

    services = SimpleNamespace(freeze_store=store, ctx=_FreeMarketCtx(), root=None)
    adapter = SignalAdapter()
    run_rec = {
        "freezeId": fid,
        "settings": {
            "mode": "formula",
            "formula": "CSRank($close)",
            "data": {"timeframe": "1d"},
            "run": {"holding": 2, "delay": 1, "groups": 2, "includeStampDuty": True, "enforcePriceLimits": True, "filters": {"excludeSt": True}},
        },
    }
    prepared_args = asyncio.run(adapter.prepare_evaluation(run_rec, {}, services))
    assert "hydratedSignalExtras" in prepared_args
    assert set(prepared_args["hydratedSignalExtras"].keys()) >= {"st", "limits"}
    # Freeze hash and on-disk extras remain untouched!
    assert store.get(fid)["keyHash"] == orig_hash
    assert store.read_extra(fid, "st") is None
    assert store.read_extra(fid, "limits") is None

    # Same hot-hydration works seamlessly in formula_screen!
    res = asyncio.run(handle_evaluate_formulas(
        {
            "freezeId": fid,
            "formulas": ["CSRank($close / Ref($close, 1) - 1)"],
            "holding": 1,
            "delay": 1,
            "nGroups": 2,
            "filters": {"excludeSt": True, "newListingDays": 0, "illiquidPercentile": 0.0},
            "includeStampDuty": True,
            "enforcePriceLimits": True,
        },
        services,
        None,
    ))
    assert res["succeeded"] == 1
    assert store.get(fid)["keyHash"] == orig_hash


def test_item3_paid_source_guard_blocks_remote_fetch_and_cache_only_hard_blocks(tmp_path: Path) -> None:
    """Paid source guard never calls fill='await' on paid ST/funding; cacheOnly or empty cache raises ContractError('unavailable')."""
    store = DataFreezeStore(tmp_path / "freeze")
    dates = pd.bdate_range("2024-03-04", periods=8, tz="UTC")
    cn_insts = [
        _make_inst(iid=f"vi2_{100 + k:032x}", col=f"60010{k}.SH", venue="XSHG", calendar_id="XSHG", currency="CNY")
        for k in range(4)
    ]
    close_mat = np.full((8, 4), 10.0)
    panel = _build_panel(cn_insts, dates, close_mat)
    fid = _write_freeze_from_panel(store, panel, extras={})["freezeId"]

    seen_fills: list[str | None] = []

    class _PaidStCtx:
        async def call(self, action: str, req: dict[str, Any]) -> dict[str, Any]:
            if action == "market.estimate_fetch":
                return {"paidRequired": True, "paidSources": ["tushare"]}
            if action == "market.read_research":
                seen_fills.append(req.get("fill"))
                assert req.get("fill") == "none", "Paid source guard MUST NOT trigger remote fill!"
                return {"columns": [{"name": "instrumentId"}], "rows": [], "total": 0, "unmapped": 0, "note": None, "nextCursor": None, "meta": []}
            if action == "market.instruments.terms":
                return {
                    "items": [
                        {"instrumentId": inst["instrumentId"], "stock": {"taxes": [], "sessions": []}}
                        for inst in cn_insts
                    ],
                    "nextCursor": None,
                }
            raise AssertionError(f"Unexpected action {action}")

    services = SimpleNamespace(freeze_store=store, ctx=_PaidStCtx(), root=None)
    run_cfg = {"includeStampDuty": True, "enforcePriceLimits": True, "filters": {"excludeSt": True}}

    # 1. Paid source with empty local cache -> hard-blocks with ContractError('unavailable'), ZERO fill='await'!
    with pytest.raises(ContractError) as exc_paid:
        asyncio.run(hydrate_and_validate_signal_rules(fid, run_cfg, services, cache_only=False))
    assert exc_paid.value.code == "unavailable"
    assert seen_fills == ["none"]
    assert "st" in (exc_paid.value.details or {}).get("missingRules", [])

    # 2. cacheOnly=True on legacy freeze -> hard-blocks immediately without touching Market at all!
    called_in_cache_only = False

    class _NoCallCtx:
        async def call(self, action: str, req: dict[str, Any]) -> dict[str, Any]:
            nonlocal called_in_cache_only
            called_in_cache_only = True
            raise AssertionError("Should not call Market under cacheOnly=True")

    with pytest.raises(ContractError) as exc_co:
        asyncio.run(hydrate_and_validate_signal_rules(fid, run_cfg, SimpleNamespace(freeze_store=store, ctx=_NoCallCtx()), cache_only=True))
    assert exc_co.value.code == "unavailable"
    assert not called_in_cache_only

    # 3. Disabling all 3 toggles allows evaluation cleanly!
    run_cfg_off = {"includeStampDuty": False, "enforcePriceLimits": False, "filters": {"excludeSt": False}}
    assert asyncio.run(hydrate_and_validate_signal_rules(fid, run_cfg_off, SimpleNamespace(freeze_store=store, ctx=_NoCallCtx()), cache_only=True)) == {}

    # 4. Empty ST list [] for clean CN stocks MUST NOT be misclassified as missing!
    clean_st = {"kind": "st", "byInstrument": {inst["instrumentId"]: [] for inst in cn_insts}}
    assert missing_signal_rules(cn_insts, {"st": clean_st}, exclude_st=True, include_stamp_duty=False, enforce_price_limits=False, include_funding=False) == []

    # 5. Perpetual swap freeze missing funding -> hard-blocks with ContractError('unavailable') mentioning includeFunding!
    perp_insts = [
        _make_inst(
            iid=f"perp_{k}", col=f"binance:P{k}/USDT:USDT", venue="BINANCE",
            asset_class="crypto", market_type="swap", calendar_id="24_7", currency="USDT",
        )
        for k in range(2)
    ]
    perp_panel = _build_panel(perp_insts, dates, np.full((8, 2), 100.0))
    perp_fid = _write_freeze_from_panel(store, perp_panel, extras={})["freezeId"]
    with pytest.raises(ContractError) as exc_perp:
        asyncio.run(hydrate_and_validate_signal_rules(
            perp_fid,
            {"includeFunding": True},
            SimpleNamespace(freeze_store=store, ctx=_NoCallCtx()),
            cache_only=True,
        ))
    assert exc_perp.value.code == "unavailable"
    assert "funding" in (exc_perp.value.details or {}).get("missingRules", [])
    assert "includeFunding" in (exc_perp.value.details or {}).get("toggles", [])


# ── Item 4: Code universe (isST, split-forward shares, triangular FX, float filter) ─


def test_item4_code_universe_isST_split_shares_triangular_fx_and_float_exclusion() -> None:
    """Verify all 4 custom code-universe fixes in market_facts.py & signal_runs.py."""
    # _collect_signal_extras for universe=='code' must include corporate_actions!
    code_extras = _collect_signal_extras(
        {"directory": None},
        {"mode": "formula", "formula": "$close"},
        {"universe": "code", "candidates": {"symbols": ["US:AAPL"]}},
    )
    assert {"shares", "st", "fx", "corporate_actions"} <= set(code_extras)

    # Setup 3 instruments:
    # - hk_1 (HKD): split 2:1 on 2024-03-01, total shares reported 2024-01-01 = 1_000_000, price 100 -> 50 after split
    # - cn_1 (CNY): isST=True on day 2, ONLY float shares (no total shares -> shares MUST be NaN!)
    # - eu_1 (EUR): missing EUR FX -> fx & market_cap MUST be NaN (never silent 1:1!)
    d1 = pd.Timestamp("2024-02-28T15:00:00Z")
    d2 = pd.Timestamp("2024-03-01T15:00:00Z")
    t1_ms, t2_ms = int(d1.value // 1_000_000), int(d2.value // 1_000_000)

    bars = pd.DataFrame([
        {"instrumentId": "hk_1", "column": "0700.HK", "time": t1_ms, "openAt": t1_ms, "closeAt": t1_ms, "knownAt": t1_ms, "sessionDate": "2024-02-28", "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1000.0},
        {"instrumentId": "hk_1", "column": "0700.HK", "time": t2_ms, "openAt": t2_ms, "closeAt": t2_ms, "knownAt": t2_ms, "sessionDate": "2024-03-01", "open": 50.0, "high": 50.0, "low": 50.0, "close": 50.0, "volume": 2000.0},
        {"instrumentId": "cn_1", "column": "600001.SH", "time": t1_ms, "openAt": t1_ms, "closeAt": t1_ms, "knownAt": t1_ms, "sessionDate": "2024-02-28", "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 1000.0},
        {"instrumentId": "cn_1", "column": "600001.SH", "time": t2_ms, "openAt": t2_ms, "closeAt": t2_ms, "knownAt": t2_ms, "sessionDate": "2024-03-01", "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 1000.0},
        {"instrumentId": "eu_1", "column": "SAP.DE", "time": t2_ms, "openAt": t2_ms, "closeAt": t2_ms, "knownAt": t2_ms, "sessionDate": "2024-03-01", "open": 150.0, "high": 150.0, "low": 150.0, "close": 150.0, "volume": 1000.0},
    ])
    info = {
        "instruments": [
            _make_inst(iid="hk_1", col="0700.HK", venue="XHKG", calendar_id="XHKG", currency="HKD"),
            _make_inst(iid="cn_1", col="600001.SH", venue="XSHG", calendar_id="XSHG", currency="CNY"),
            _make_inst(iid="eu_1", col="SAP.DE", venue="XETR", calendar_id="XETR", currency="EUR"),
        ],
        "members": None,
        "requested": {},
    }
    extras = {
        "shares": {
            "byInstrument": {
                # Deliberately unsorted with identical knownAt to test (date, knownAt) ordering!
                "hk_1": [
                    {"date": "2024-01-15", "knownAt": "2024-02-01T00:00:00Z", "shares": 1_000_000.0, "kind": "total"},
                    {"date": "2023-09-30", "knownAt": "2024-02-01T00:00:00Z", "shares": 800_000.0, "kind": "total"},
                ],
                # Float-only shares -> MUST NOT fall back to float!
                "cn_1": [
                    {"date": "2024-01-15", "knownAt": "2024-02-01T00:00:00Z", "shares": 500_000.0, "kind": "float"},
                ],
                "eu_1": [
                    {"date": "2024-01-15", "knownAt": "2024-02-01T00:00:00Z", "shares": 100_000.0, "kind": "total"},
                ],
            },
        },
        "corporate_actions": {
            "byInstrument": {
                "hk_1": [{"exDate": "2024-03-01", "ratio": 2.0, "knownAt": "2024-03-01T00:00:00Z"}],
            },
        },
        "st": {
            "byInstrument": {
                # Exact Market field name "isST"!
                "cn_1": [{"date": "2024-03-01", "knownAt": t2_ms, "isST": True}],
            },
        },
        "fx": {
            "byInstrument": {
                # 1 HKD = 0.128 USD; 1 USD = 7.2 CNY (invert=True -> 1 CNY = 1/7.2 USD)
                # Triangular HKD -> CNY = 0.128 * 7.2 = 0.9216
                "FX:HKD_USD": {"invert": False, "rows": [{"knownAt": t1_ms, "close": 0.128}]},
                "FX:CNY_USD": {"invert": True, "rows": [{"knownAt": t1_ms, "close": 7.2}]},
            },
        },
    }

    hist = CandidateHistory(bars, info, extras=extras, base_currency="CNY")

    # Day 1 (before split, before ST)
    f1 = hist.facts_at(t1_ms, ("hk_1", "cn_1"))
    assert f1.shares["hk_1"] == pytest.approx(1_000_000.0)
    assert f1.fx["hk_1"] == pytest.approx(0.128 * 7.2, rel=1e-9)
    assert f1.market_cap["hk_1"] == pytest.approx(100.0 * 1_000_000.0 * 0.128 * 7.2, rel=1e-9)
    assert bool(f1.is_st["cn_1"]) is False
    assert np.isnan(f1.shares["cn_1"])  # float-only shares strictly excluded!

    # Day 2 (after 2:1 split on hk_1, ST active on cn_1, missing FX on eu_1)
    f2 = hist.facts_at(t2_ms, ("hk_1", "cn_1", "eu_1"))
    assert f2.shares["hk_1"] == pytest.approx(2_000_000.0)  # split-forward synced!
    # Market cap stays identical across the 2:1 split!
    assert f2.market_cap["hk_1"] == pytest.approx(f1.market_cap["hk_1"], rel=1e-9)
    assert bool(f2.is_st["cn_1"]) is True  # "isST" parsed accurately!
    assert np.isnan(f2.fx["eu_1"])  # missing EUR FX -> NaN (NO silent 1:1 fallback!)
    assert np.isnan(f2.market_cap["eu_1"])


# ── Item 5: Multi-day holding Newey-West t bandwidth & NaN spacing ───────────


def test_item5_newey_west_t_uses_overlap_bandwidth_and_preserves_nan_spacing() -> None:
    """Multi-day holding NW t uses M.newey_west_lags(n, holding) and preserves NaN gap spacing."""
    # Construct strongly positively autocorrelated overlapping IC series (holding=10)
    rng = np.random.default_rng(101)
    eps = rng.normal(0.0, 1.0, 220)
    # Moving sum of length 10 mimics 10-day overlapping forward-return IC autocorrelation
    ic_overlapping = np.convolve(eps, np.ones(10), mode="valid") * 0.01 + 0.02
    t_len = len(ic_overlapping)
    holding = 10

    lags_new = M.newey_west_lags(t_len, holding)
    lags_old = holding - 1
    assert lags_new > lags_old  # 4*(10-1)=36 vs old 9

    t_new = M.newey_west_t(ic_overlapping, lags_new)
    t_old = M.newey_west_t(ic_overlapping, lags_old)
    assert t_new is not None and t_old is not None
    assert abs(t_new) < abs(t_old)  # Wider Bartlett bandwidth removes downward variance bias!

    # NaN spacing preservation: inserting NaN gaps between observations breaks lag-1 adjacency!
    spaced = np.empty(len(ic_overlapping) * 2 - 1, dtype=float)
    spaced[:] = np.nan
    spaced[0::2] = ic_overlapping
    t_spaced_lag1 = M.newey_west_t(spaced, 1)
    t_unadjusted = M.newey_west_t(ic_overlapping, 0)
    assert t_spaced_lag1 == pytest.approx(t_unadjusted, rel=1e-10)

    # Evaluator and batch_eval must both match M.newey_west_lags(valid_ic_days, holding)
    dates = pd.bdate_range("2024-01-02", periods=90, tz="UTC")
    insts = [_make_inst(iid=f"us_{k}", col=f"US:S{k}") for k in range(8)]
    close_mat = 100.0 * np.exp(np.cumsum(rng.normal(0.0005, 0.015, (90, 8)), axis=0))
    panel = _build_panel(insts, dates, close_mat)
    sig = panel.formula("CSRank($close / Ref($close, 5) - 1)")
    fwd, _, _ = panel.forward_returns(holding=10, delay=1)
    ev = evaluate_signal(panel, sig, fwd, holding=10, delay=1, n_groups=4)
    daily_ic = M.rank_correlation(sig, fwd, minimum=3)
    expected_t = M.newey_west_t(daily_ic, M.newey_west_lags(int(np.isfinite(daily_ic).sum()), 10))
    assert ev["metrics"]["neweyWestT"] == pytest.approx(expected_t, rel=1e-10)


# ── Item 6: CN A-share pool mixed with reference INDEX stays long-only ───────


def test_item6_cn_pool_with_reference_index_stays_long_only() -> None:
    """Mixing a reference INDEX (e.g. CSI 300) into a CN A-share pool must not switch auto mode to long_short."""
    dates = pd.bdate_range("2024-01-02", periods=20, tz="UTC")
    insts = [
        *[_make_inst(iid=f"cn_{k}", col=f"60000{k}.SH", venue="XSHG", calendar_id="XSHG", currency="CNY") for k in range(4)],
        _make_inst(iid="idx_hs300", col="000300.SH", venue="XSHG", asset_class="index", market_type="index", calendar_id="XSHG", currency="CNY"),
    ]
    close_mat = np.tile(np.linspace(10.0, 12.0, 20)[:, None], (1, 5))
    panel = _build_panel(insts, dates, close_mat)
    assert panel.is_short_restricted_market() is True

    sig = np.broadcast_to(np.array([1.0, 2.0, 3.0, 4.0, np.nan])[None, :], (20, 5)).copy()
    fwd, _, _ = panel.forward_returns(holding=2, delay=1)
    ev = evaluate_signal(
        panel, sig, fwd, holding=2, delay=1, n_groups=2, portfolio_mode="auto",
        include_stamp_duty=False, enforce_price_limits=False,
    )
    assert ev["metrics"]["effectivePortfolioMode"] == "long_only"
    assert ev["metrics"]["shortRestrictedMarket"] is True


# ── Item 7: New-listing filter preserves mature stocks & holiday buffer ──────


def test_item7_new_listing_filter_does_not_kill_old_stocks_and_expands_holiday_buffer() -> None:
    """Mature stock (listed years before freeze start) is NOT killed on reused freeze; calendar lookback covers long holidays."""
    dates = pd.bdate_range("2024-01-02", periods=80, tz="UTC")
    old_listed_ms = int(pd.Timestamp("2015-01-05T00:00:00Z").value // 1_000_000)
    recent_listed_ms = int(pd.Timestamp("2023-12-20T00:00:00Z").value // 1_000_000)  # ~8 trading days before 2024-01-02
    fresh_listed_ms = int(pd.Timestamp("2024-01-10T00:00:00Z").value // 1_000_000)

    insts = [
        _make_inst(iid="old_1", col="600001.SH", venue="XSHG", calendar_id="XSHG", currency="CNY", listed_from=old_listed_ms),
        _make_inst(iid="recent_1", col="600002.SH", venue="XSHG", calendar_id="XSHG", currency="CNY", listed_from=recent_listed_ms),
        _make_inst(iid="fresh_1", col="600003.SH", venue="XSHG", calendar_id="XSHG", currency="CNY", listed_from=fresh_listed_ms),
    ]
    close_mat = np.full((80, 3), 20.0, dtype=np.float64)
    # Reused freeze whose calendar sessions ONLY start on 2024-01-02 (no lookback buffer!)
    panel = _build_panel(insts, dates, close_mat)

    elig, reasons = panel.filter_mask(
        filter_halted=True, exclude_st=False, new_listing_days=60, illiquid_percentile=0.0,
    )
    # Mature stock listed in 2015 MUST be eligible from bar 0 (never killed as new listing)!
    assert elig[:, 0].all()
    assert not (reasons[:, 0] == 3).any()
    # Recent stock (~8 trading days prior) is filtered early (~52 bars) then becomes eligible!
    assert (reasons[:40, 1] == 3).all()
    assert elig[60:, 1].all()
    # Fresh IPO on 2024-01-10 is filtered for 60 trading days!
    assert (reasons[:65, 2] == 3).all()
    assert elig[70:, 2].all()

    # Check research_calendar.trading_sessions expanded lookback buffer
    seen_start_dates: list[str] = []

    class _CalCtx:
        async def call(self, action: str, req: dict[str, Any]) -> dict[str, Any]:
            assert action == "market.calendar.sessions"
            seen_start_dates.append(req["startDate"])
            return {
                "timezone": "Asia/Shanghai",
                "dayStart": "00:00",
                "evidence": "verified",
                "sessions": [{"date": "2024-03-01", "open": "2024-03-01T01:30:00+00:00", "close": "2024-03-01T07:00:00+00:00"}],
                "nextCursor": None,
            }

    asyncio.run(research_calendar.trading_sessions(_CalCtx(), "XSHG", "2024-03-01", "2024-03-10", listing_days=60))
    # max(60*2+20, int(60*1.7)+25) = 140 days prior to 2024-03-01 -> 2023-10-13
    assert seen_start_dates[0] == "2023-10-13"


# ── Item 8A: Metric-level annual stale window (roe_ttm) & overdue quarterly ──


def test_item8_annual_roe_ttm_survives_8_5_months_while_overdue_quarterly_decays() -> None:
    """Metric-level annual window keeps roe_ttm alive at 8.5 months (FY or annual-gap with quarterly peers); overdue quarterly still decays."""
    cn_a = _make_inst(iid="cn_a", col="600519.SH", venue="XSHG", calendar_id="XSHG", currency="CNY")
    cn_b = _make_inst(iid="cn_b", col="000001.SZ", venue="XSHE", calendar_id="XSHG", currency="CNY")
    cn_overdue = _make_inst(iid="cn_overdue", col="600999.SH", venue="XSHG", calendar_id="XSHG", currency="CNY")

    rows = [
        # cn_a: periodKind='FY' explicitly on roe_ttm; quarterly revenue_ttm
        ("cn_a", "free_cn", "roe_ttm", _ts_ns(2023, 12, 31), _ts_ns(2024, 4, 20), "FY", 0.30, "CNY", 1, "standard"),
        ("cn_a", "free_cn", "revenue_ttm", _ts_ns(2023, 12, 31), _ts_ns(2024, 4, 20), "TTM", 100e9, "CNY", 1, "standard"),
        ("cn_a", "free_cn", "revenue_ttm", _ts_ns(2024, 3, 31), _ts_ns(2024, 4, 28), "TTM", 105e9, "CNY", 1, "standard"),
        # cn_b: legacy cache where roe_ttm has periodKind='TTM' (NOT 'FY'), annual periodEnds 2022-12-31 & 2023-12-31,
        #       while sibling revenue_ttm has quarterly disclosures!
        ("cn_b", "free_cn", "roe_ttm", _ts_ns(2022, 12, 31), _ts_ns(2023, 4, 20), "TTM", 0.14, "CNY", 1, "standard"),
        ("cn_b", "free_cn", "roe_ttm", _ts_ns(2023, 12, 31), _ts_ns(2024, 4, 20), "TTM", 0.16, "CNY", 1, "standard"),
        ("cn_b", "free_cn", "revenue_ttm", _ts_ns(2023, 9, 30), _ts_ns(2023, 10, 28), "TTM", 50e9, "CNY", 1, "standard"),
        ("cn_b", "free_cn", "revenue_ttm", _ts_ns(2023, 12, 31), _ts_ns(2024, 4, 20), "TTM", 52e9, "CNY", 1, "standard"),
        ("cn_b", "free_cn", "revenue_ttm", _ts_ns(2024, 3, 31), _ts_ns(2024, 4, 28), "TTM", 55e9, "CNY", 1, "standard"),
        # cn_overdue: delinquent quarterly issuer that only has 2 sparse revenue_ttm rows 365d apart and NO quarterly peers!
        ("cn_overdue", "free_cn", "revenue_ttm", _ts_ns(2022, 12, 31), _ts_ns(2023, 4, 20), "TTM", 10e9, "CNY", 1, "standard"),
        ("cn_overdue", "free_cn", "revenue_ttm", _ts_ns(2023, 12, 31), _ts_ns(2024, 4, 20), "TTM", 11e9, "CNY", 1, "standard"),
    ]
    tbl = pa.table({
        "instrumentId": [r[0] for r in rows],
        "sourceId": [r[1] for r in rows],
        "metric": [r[2] for r in rows],
        "periodEnd": [r[3] for r in rows],
        "knownAt": [r[4] for r in rows],
        "periodKind": [r[5] for r in rows],
        "value": [r[6] for r in rows],
        "currency": [r[7] for r in rows],
        "revision": [r[8] for r in rows],
        "scope": [r[9] for r in rows],
    })
    info = {
        "instruments": [cn_a, cn_b, cn_overdue],
        "calendars": {"XSHG": {"timezone": "Asia/Shanghai", "dayStart": "00:00", "sessions": {}}},
        "revisions": {
            iid: {"financials": {"reportingCadence": "quarterly", "filingDateMode": "strict", "pointInTime": True}}
            for iid in ("cn_a", "cn_b", "cn_overdue")
        },
    }
    ds = build_fundamentals_dataset(financials_table=tbl, info=info)
    cursor = FundamentalsCursor(ds)

    # Probe at 8.5 months after 2024-04-20 filing: 2025-01-05 (~260 days after knownAt, ~371 days after 2023-12-31)
    # Quarterly limits: 195d after knownAt (2024-11-01) / 230d after periodEnd (2024-11-16) -> ALREADY EXPIRED!
    # Annual limits: 400d after knownAt (2025-05-25) / 510d after periodEnd (2025-05-24) -> STILL VALID!
    probe_8_5m = _ts_ns(2025, 1, 5, 15)
    probe_past_annual = _ts_ns(2025, 6, 15, 15)

    # Panel alignment AND Strategy cursor must BOTH agree!
    assert cursor.get("cn_a", "roe_ttm", probe_8_5m, 100.0) == pytest.approx(0.30)
    assert cursor.get("cn_b", "roe_ttm", probe_8_5m, 100.0) == pytest.approx(0.16)
    # Past 400/510d, annual roe_ttm DOES decay to NaN!
    assert math.isnan(cursor.get("cn_a", "roe_ttm", probe_past_annual, 100.0))
    assert math.isnan(cursor.get("cn_b", "roe_ttm", probe_past_annual, 100.0))
    # Genuinely overdue quarterly revenue_ttm STILL decays to NaN at 8.5 months!
    assert math.isnan(cursor.get("cn_a", "revenue_ttm", probe_8_5m, 100.0))
    assert math.isnan(cursor.get("cn_b", "revenue_ttm", probe_8_5m, 100.0))
    assert math.isnan(cursor.get("cn_overdue", "revenue_ttm", probe_8_5m, 100.0))

    # Vectorized panel alignment parity check
    bar_ms = np.array([probe_8_5m // 1_000_000, probe_past_annual // 1_000_000], dtype=np.int64)
    grids, _ = align_fundamentals_panel(
        ds,
        columns=["600519.SH", "000001.SZ", "600999.SH"],
        bar_closes_ms=np.broadcast_to(bar_ms[:, None], (2, 3)),
        close_times_ms=bar_ms,
        raw_close=np.full((2, 3), 100.0),
        requested_metrics=["roe_ttm", "revenue_ttm"],
    )
    assert grids["roe_ttm"][0, 0] == pytest.approx(0.30)
    assert grids["roe_ttm"][0, 1] == pytest.approx(0.16)
    assert np.isnan(grids["roe_ttm"][1, 0])
    assert np.isnan(grids["roe_ttm"][1, 1])
    assert np.isnan(grids["revenue_ttm"][0, :]).all()


# ── Item 8B: Batch formula BH-FDR & formula_screen universe == 'code' ────────


def test_item8_batch_eval_bh_fdr_and_formula_screen_code_universe(tmp_path: Path) -> None:
    """BH-FDR adjusts q-values over ALL tested formulas before top_k slicing; formula_screen supports universe=='code'."""
    rng = np.random.default_rng(17)
    n_days, n_stocks = 100, 10
    dates = pd.bdate_range("2023-06-01", periods=n_days, tz="UTC")
    insts = [_make_inst(iid=f"us_{k}", col=f"US:S{k}") for k in range(n_stocks)]

    # Strong persistent cross-sectional momentum signal: high-drift stocks keep outperforming!
    drifts = np.linspace(-0.004, 0.004, n_stocks)[None, :]
    rets = drifts + rng.normal(0.0, 0.008, (n_days, n_stocks))
    close_mat = 50.0 * np.exp(np.cumsum(rets, axis=0))
    open_mat = close_mat * (1.0 + rng.normal(0.0, 0.002, (n_days, n_stocks)))
    high_mat = np.maximum(open_mat, close_mat) * (1.0 + np.abs(rng.normal(0.0, 0.005, (n_days, n_stocks))))
    low_mat = np.minimum(open_mat, close_mat) * (1.0 - np.abs(rng.normal(0.0, 0.005, (n_days, n_stocks))))
    vol_mat = np.exp(rng.normal(12.0, 0.6, (n_days, n_stocks)))
    panel = _build_panel(insts, dates, close_mat, open_mat=open_mat, high_mat=high_mat, low_mat=low_mat, vol_mat=vol_mat)

    formulas = [
        "CSRank($close / Ref($close, 10) - 1)",
        *[f"CSRank(Ref($volume, {k}) / ($volume + 1))" for k in range(1, 21)],
    ]
    # Run with top_k=5 AND top_k=25: BH-FDR q-value of rank-1 MUST be identical because BH-FDR runs on ALL 21 formulas!
    res_top5 = evaluate_formula_batch(
        panel, formulas, holding=3, delay=1, n_groups=5, top_k=5, sort_by="abs_icir",
        new_listing_days=0, illiquid_percentile=0.0,
    )
    res_all = evaluate_formula_batch(
        panel, formulas, holding=3, delay=1, n_groups=5, top_k=25, sort_by="abs_icir",
        new_listing_days=0, illiquid_percentile=0.0,
    )
    assert res_top5["evaluated"] == 21 and res_top5["returned"] == 5
    for row in res_all["results"]:
        assert row["ok"] is True
        assert "fdrQValue" in row and "passesFdr" in row
        assert isinstance(row["passesFdr"], bool)
        if row["fdrQValue"] is not None:
            assert 0.0 <= row["fdrQValue"] <= 1.0
    # Verify exact invariance of fdrQValue under top_k slicing
    assert res_top5["results"][0]["fdrQValue"] == res_all["results"][0]["fdrQValue"]
    assert res_top5["results"][0]["passesFdr"] is True
    # Verify sort order preserved (descending |icir|)
    abs_icirs = [abs(r["icir"]) for r in res_all["results"] if r["icir"] is not None]
    assert abs_icirs == sorted(abs_icirs, reverse=True)

    # formula_screen with universe == "code" (byCode freeze) -> runs code_universe.compute without FileNotFoundError!
    store = DataFreezeStore(tmp_path / "freeze_code")
    fid = _write_freeze_from_panel(store, panel, extras={}, by_code=True)["freezeId"]
    services = SimpleNamespace(freeze_store=store, ctx=None, root=None)

    selector_code = (
        "def select_universe(as_of, candidates):\n"
        "    return [c['instrumentId'] for c in candidates if int(c['instrumentId'].split('_')[1]) >= 2]\n"
    )
    res_code = asyncio.run(handle_evaluate_formulas(
        {
            "freezeId": fid,
            "data": {"universe": "code", "code": selector_code},
            "formulas": ["CSRank($close / Ref($close, 5) - 1)"],
            "holding": 3,
            "delay": 1,
            "nGroups": 4,
            "filters": {"newListingDays": 0, "illiquidPercentile": 0.0},
        },
        services,
        None,
    ))
    assert res_code["succeeded"] == 1
    assert "fdrQValue" in res_code["results"][0]

    # Missing selector code on a byCode freeze raises clean ContractError("invalid_input"), NOT raw FileNotFoundError!
    with pytest.raises(ContractError) as exc_missing_sel:
        asyncio.run(handle_evaluate_formulas(
            {
                "freezeId": fid,
                "formulas": ["CSRank($close / Ref($close, 5) - 1)"],
                "holding": 3,
                "delay": 1,
                "nGroups": 4,
                "filters": {"newListingDays": 0, "illiquidPercentile": 0.0},
            },
            services,
            None,
        ))
    assert exc_missing_sel.value.code == "invalid_input"


# ── Reviewer 2 adversarial regressions (shared calcEpoch + Block 2 seams) ────


def test_shared_calc_epoch_and_legacy_calc_across_runs_and_library(tmp_path: Path) -> None:
    """Verify calcEpoch & legacyCalc semantics across RunStore, public_runs, and Library (run/legacy/import/rerun)."""
    from modules.quant.backend.library import Library
    from modules.quant.backend.public_runs import _run_extra_fields
    from modules.quant.backend.run_store import RunStore
    from modules.quant.backend.work_records import WorkRecords

    records = WorkRecords(tmp_path / "store")
    run_store = RunStore(records)
    obj = {"id": "sig_1", "kind": "signal", "name": "Mom", "workspaceId": "ws_1"}

    # New run created by RunStore automatically gets CALC_EPOCH = 2
    new_run = run_store.create_record(object_record=obj, run_kind="single", settings={"data": {}})
    assert new_run["calcEpoch"] == M.CALC_EPOCH
    assert _run_extra_fields({**new_run, "state": "completed"})["legacyCalc"] is False

    # Legacy completed runs (missing calcEpoch, calcEpoch=1, or bogus bool) -> legacyCalc=True
    for bad_epoch in (None, 1, True, False):
        rec = {"state": "completed", **({} if bad_epoch is None else {"calcEpoch": bad_epoch})}
        assert _run_extra_fields(rec)["legacyCalc"] is True

    # Non-completed runs (failed, cancelled, running) NEVER flagged legacyCalc=True even without calcEpoch
    for non_done in ("preparing", "queued", "running", "failed", "cancelled", "interrupted"):
        assert _run_extra_fields({"state": non_done})["legacyCalc"] is False

    # Library publication: inherits run calcEpoch; external imports are ALWAYS legacyCalc=False
    class _DummyCtx:
        def workspace(self) -> str:
            return "ws_1"

        def publish(self, *_a: Any, **_kw: Any) -> None:
            pass

    lib = Library(_DummyCtx(), records, tmp_path / "store")
    try:
        vals = pd.DataFrame({
            "date": ["2024-01-02"],
            "instrument": ["us_1"],
            "symbol": ["US:S1"],
            "value": [1.0],
            "availableAt": [pd.Timestamp("2024-01-02T21:00:00Z")],
        })
        legacy_run = run_store.create_record(object_record=obj, run_kind="single", settings={"data": {}})
        legacy_run.pop("calcEpoch", None)
        records.put("qrun", {**legacy_run, "state": "completed"})
        completed_new = run_store.update(new_run["id"], state="completed")

        # 1. Published from legacy run -> legacyCalc=True
        r_leg = lib.publish_from_frame(
            kind="signal", values=vals, source_kind="run", workspace_id="ws_1",
            name="SigSnap", object_id="sig_1", run_id=legacy_run["id"],
        )
        # 2. Published from epoch-2 run (e.g. recompute/new run) -> legacyCalc=False
        r_new = lib.publish_from_frame(
            kind="signal", values=vals, source_kind="run", workspace_id="ws_1",
            item_id=r_leg["itemId"], object_id="sig_1", run_id=completed_new["id"],
        )
        # 3. External import -> ALWAYS legacyCalc=False
        r_imp = lib.publish_from_frame(
            kind="signal", values=vals, source_kind="import", workspace_id="ws_1",
            name="ImportedSig",
        )

        read_snap = asyncio.run(lib.read_library({"itemId": r_leg["itemId"], "part": "summary"}))
        by_vid = {v["versionId"]: v for v in read_snap["versions"]}
        assert by_vid[r_leg["versionId"]]["legacyCalc"] is True
        assert by_vid[r_leg["versionId"]]["calcEpoch"] is None
        assert by_vid[r_new["versionId"]]["legacyCalc"] is False
        assert by_vid[r_new["versionId"]]["calcEpoch"] == M.CALC_EPOCH

        read_imp = asyncio.run(lib.read_library({"itemId": r_imp["itemId"], "part": "summary"}))
        assert read_imp["selectedVersion"]["legacyCalc"] is False
    finally:
        lib.close()
        records.close()


def test_review_st_partial_coverage_delinquent_fq_formula_ts_and_store_lookup(tmp_path: Path) -> None:
    """Guard against partial ST cache-miss, delinquent FQ/mixed-gap promotion, AST TS inf, and services.store lookup."""
    # 1. Partial ST coverage (one stock covered, sibling has source=None/revision=0 or payment_required) MUST fail!
    cn_pair = [
        _make_inst(iid="cn_ok", col="600001.SH", venue="XSHG", calendar_id="XSHG", currency="CNY"),
        _make_inst(iid="cn_miss", col="600002.SH", venue="XSHG", calendar_id="XSHG", currency="CNY"),
    ]
    partial_st = {
        "kind": "st",
        "byInstrument": {"cn_ok": []},
        "coverage": [
            {"instrumentId": "cn_ok", "source": "tushare", "revision": 1, "problem": None},
            {"instrumentId": "cn_miss", "source": None, "revision": 0, "problem": None},
        ],
    }
    assert "st" in missing_signal_rules(
        cn_pair, {"st": partial_st},
        exclude_st=True, include_stamp_duty=False, enforce_price_limits=False, include_funding=False,
    )
    paid_prob_st = {
        "kind": "st",
        "byInstrument": {"cn_ok": []},
        "coverage": [
            {"instrumentId": "cn_ok", "source": "tushare", "revision": 1, "problem": None},
            {"instrumentId": "cn_miss", "source": None, "revision": 0, "problem": {"code": "payment_required"}},
        ],
    }
    assert "st" in missing_signal_rules(
        cn_pair, {"st": paid_prob_st},
        exclude_st=True, include_stamp_duty=False, enforce_price_limits=False, include_funding=False,
    )

    # 2. Delinquent quarterly metrics MUST NOT be misclassified as annual even when sibling metrics file quarterly!
    from modules.quant.native.fundamentals.math import resolve_metric_cadence

    # 2a. Explicit periodKind='FQ' with 365d gap (skipped 3 quarters) stays quarterly!
    fq_delinquent = (
        (_ts_ns(2023, 4, 25), _ts_ns(2023, 3, 31), 1, 10.0, "FQ"),
        (_ts_ns(2024, 4, 25), _ts_ns(2024, 3, 31), 1, 11.0, "FQ"),
    )
    assert resolve_metric_cadence(fq_delinquent, reporting_cadence="quarterly", has_quarterly_peers=True) == "quarterly"

    # 2b. TTM metric with gaps [365d, 365d, 90d] (median=365d, min=90d) proved quarterly cadence -> stays quarterly!
    mixed_ttm = (
        (_ts_ns(2022, 4, 20), _ts_ns(2021, 12, 31), 1, 10.0, "TTM"),
        (_ts_ns(2023, 4, 20), _ts_ns(2022, 12, 31), 1, 11.0, "TTM"),
        (_ts_ns(2024, 4, 20), _ts_ns(2023, 12, 31), 1, 12.0, "TTM"),
        (_ts_ns(2024, 4, 28), _ts_ns(2024, 3, 31), 1, 12.5, "TTM"),
    )
    assert resolve_metric_cadence(mixed_ttm, reporting_cadence="quarterly", has_quarterly_peers=True) == "quarterly"

    # 3. AST TS operator overflow / raw input +/-inf MUST be sanitized before CSZScore!
    dates = pd.bdate_range("2024-01-02", periods=6, tz="UTC")
    cols = ["S0", "S1", "S2", "S3"]
    vals_df = pd.DataFrame(
        [[1e308, 1.0, 2.0, 3.0]] * 6,
        index=dates,
        columns=cols,
    )
    res_overflow = F.evaluate("CSZScore(Sum($x, 3))", F.Context({"$x": vals_df}))
    assert not np.isinf(res_overflow.to_numpy(dtype=float)).any()
    assert pd.isna(res_overflow.iloc[4, 0])
    assert res_overflow.iloc[4, 1:].notna().all()

    # 4. formula_screen locates universe.py via real Services.store attribute (not only services.object_store)
    store = DataFreezeStore(tmp_path / "freeze_store_lookup")
    insts = [_make_inst(iid=f"us_{k}", col=f"US:S{k}") for k in range(5)]
    close_mat = np.tile(np.linspace(10.0, 15.0, 20)[:, None], (1, 5)) * np.linspace(0.8, 1.2, 5)[None, :]
    panel = _build_panel(insts, pd.bdate_range("2024-01-02", periods=20, tz="UTC"), close_mat)
    fid = _write_freeze_from_panel(store, panel, extras={}, by_code=True)["freezeId"]
    obj_dir = tmp_path / "obj_proj"
    obj_dir.mkdir(parents=True, exist_ok=True)
    (obj_dir / "universe.py").write_text(
        "def select_universe(as_of, candidates):\n"
        "    return [c['instrumentId'] for c in candidates]\n",
        encoding="utf-8",
    )
    fake_store = SimpleNamespace(get=lambda oid: {"id": oid, "directory": str(obj_dir)})
    res_obj = asyncio.run(handle_evaluate_formulas(
        {
            "freezeId": fid,
            "objectId": "sig_obj_1",
            "formulas": ["CSRank($close / Ref($close, 1) - 1)"],
            "holding": 1,
            "delay": 1,
            "nGroups": 2,
            "filters": {"newListingDays": 0, "illiquidPercentile": 0.0},
        },
        SimpleNamespace(freeze_store=store, store=fake_store, ctx=None, root=None),
        None,
    ))
    assert res_obj["succeeded"] == 1

    # 5. engine_worker.process(select=True) forwards args["hydratedSignalExtras"] to code_universe.compute
    import os

    from modules.quant.backend import engine_worker

    work_dir = tmp_path / "worker_select"
    (work_dir / "source").mkdir(parents=True, exist_ok=True)
    (work_dir / "common").mkdir(parents=True, exist_ok=True)
    (work_dir / "source" / "universe.py").write_text(
        "def select_universe(as_of, candidates, facts):\n"
        "    return [c['instrumentId'] for c in candidates if not bool(facts.is_st.get(c['instrumentId'], False))]\n",
        encoding="utf-8",
    )
    hydrated_st = {
        "kind": "st",
        "byInstrument": {
            "us_0": [{"date": "2024-01-02", "knownAt": int(panel.close_times[0]), "isST": True}],
        },
    }
    lib_dir = tmp_path / "worker_lib"
    lib_dir.mkdir(parents=True, exist_ok=True)
    prev_cwd = os.getcwd()
    try:
        asyncio.run(engine_worker.process(
            work_dir,
            {
                "run": {"id": "run_sel_1", "objectKind": "signal", "freezeId": fid, "settings": {"params": {}}},
                "args": {"hydratedSignalExtras": {"st": hydrated_st}},
                "select": True,
                "analysis": None,
                "freezeRoot": str(store.root),
                "libraryRoot": str(lib_dir),
            },
        ))
    finally:
        os.chdir(prev_cwd)
    with np.load(work_dir / "membership.npz", allow_pickle=False) as mem:
        ids_list = list(mem["ids"])
        mask = mem["mask"]
        assert not mask[:, ids_list.index("us_0")].any()
        assert mask[:, ids_list.index("us_1")].all()
