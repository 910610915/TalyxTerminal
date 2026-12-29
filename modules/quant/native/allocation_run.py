"""Clean Allocation run orchestrator in native layer (zero held-out, zero hidden 3x sensitivity/2x cost reruns, zero Pin/Trial).

Preserves Day-0 buy-in day into net-of-cost Brinson attribution (`brinson(..., costs_series=...)`),
writes `daily.parquet` (including `gross` and `cost` for millisecond `read_run(part="cost_sensitivity")`),
writes `shock-basis.json` for millisecond `read_run(part="shock_preview")` & `manage_run(op="save_shock")`,
and reports exact `symbols.used` / `symbols.dropped` / `warnings` without overwriting with requested length (A8).
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from . import allocation_results as R
from . import allocation_work as W
from . import styles as S
from .allocation_holdings import borrow_eligible_mask, composite_benchmark
from .allocation_prices import build_pool_panel
from .figures import num
from .i18n import t


def clean_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: clean_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean_json(v) for v in value]
    if isinstance(value, (float, np.floating)):
        return num(value, 10)
    if isinstance(value, pd.Timestamp):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, np.integer):
        return int(value)
    return value


def execute_allocation_run(
    *,
    bars: pd.DataFrame | None,
    settings: dict[str, Any],
    output_dir: Path,
    zones: dict[str, str] | None = None,
    calendars: dict[str, str] | None = None,
    strategy_returns: dict[str, pd.Series] | None = None,
    risk_free_spec: dict[str, Any] | None = None,
    code_source: str | None = None,
    delisted_dates: dict[str, pd.Timestamp] | None = None,
    strategy_known=None, sessions=None, membership=None, since=None, until=None, check=False, roots=(),
    funding_events: dict[str, list[dict[str, Any]]] | None = None,
    instruments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute one Allocation backtest (standard or code free-function mode) and persist run artifacts."""
    started = time.perf_counter()
    tables_dir = output_dir / "tables"

    pool_requested = [row["ticker"] for row in settings.get("pool") or [] if row.get("ticker")]
    panel = build_pool_panel(
        bars if bars is not None else pd.DataFrame(),
        pool_requested,
        settings=settings,
        zones=zones,
        calendars=calendars,
        strategy_returns=strategy_returns,
        strategy_known=strategy_known, membership=membership, sessions=sessions, until=until,
        funding_events=funding_events,
        instruments=instruments,
    )

    union_returns = panel["unionReturns"]
    union_closes = panel["unionCloses"]
    traded_mask = panel["tradedMask"]
    used_pool = panel["used"]
    cov_freq = panel["covFreq"]
    cov_annual = panel["covAnnual"]
    union_annual = panel["unionAnnual"]

    # Composite benchmark on union closes.
    bench_cols = settings.get("benchmarkColumns") or {}
    if bench_cols and bars is not None and not bars.empty:
        bench_series, bench_weights = composite_benchmark(
            bars, bench_cols, union_closes.index, zones=zones, fx_columns=settings.get("fxColumns")
        )
    else:
        bench_series, bench_weights = None, None

    eff_settings = {
        **settings,
        "pool": [row for row in settings.get("pool") or [] if row.get("ticker") in used_pool]
        or [{"ticker": c, "group": "Other"} for c in used_pool],
        "annualization": union_annual,
        "covAnnual": cov_annual,
    }

    eff_settings = W.resolve(eff_settings, code=code_source is not None)
    if code_source is None:
        W.check_feasible(eff_settings, used_pool)
    if risk_free_spec is None:
        if eff_settings["risk_free"] == "tbill":
            raise ValueError(t("The freeze has no Treasury bill rates."))
        risk_free_spec = {"basis": eff_settings["risk_free"], "pct": eff_settings["risk_free_pct"]}
    rate = W.risk_free_per_bar(risk_free_spec, union_returns.index, union_annual, decisions=panel["decisions"])
    inputs = dict(benchmark=bench_series, risk_free=rate, traded_mask=traded_mask, union_closes=union_closes,
                  cov_freq=cov_freq, cov_annual=cov_annual, union_annual=union_annual,
                  calendars=panel["calendars"], delisted_dates=delisted_dates, sessions=sessions,
                  decisions=panel["decisions"], known_at=panel["knownAt"], member=panel["member"],
                  factors=panel["factors"], since=since,
                  funding_rates=panel["fundingRates"], instruments=instruments)
    if check:
        return W.check_allocation_lookahead(code_source, union_returns, eff_settings, roots=roots, **inputs)
    fitter = W.code_fitter(code_source, eff_settings, roots) if code_source is not None else None
    bt = W.backtest(union_returns, eff_settings, fitter=fitter, **inputs)
    periods = bt["periods"]
    if not periods:
        if bt["symbolsDropped"] and not bt["symbolsUsed"]:
            return {"symbols": {"used": 0, "usedNames": [], "dropped": bt["symbolsDropped"]}, "periods": []}
        raise ValueError(t("No rebalance had enough complete observations at the requested frequency."))
    tables_dir.mkdir(parents=True, exist_ok=True)

    daily = bt["daily"]
    gross = bt["gross"]
    costs_series = bt["costsSeries"]
    borrow_cost = bt["borrowCost"]
    margin_interest = bt["marginInterest"]
    funding_pnl = bt["fundingPnl"]
    held_daily = bt["held"]

    if panel["missingFunding"]:
        bt["warnings"].append({
            "kind": "missing_funding",
            "message": t(
                "Perpetual funding rate data is unavailable in this freeze ({assets}); returns exclude funding.",
                assets=", ".join(panel["missingFunding"]),
            ),
        })

    equal = bt["equal"]["daily"]
    is_equal_bench = not bench_cols and not settings.get("benchmarkUnavailable")
    for row in eff_settings["pool"]:
        if row.get("netOfCost") is False:
            bt["warnings"].append({"kind": "gross_strategy", "asset": row["ticker"],
                                   "message": t("{asset} reports returns before internal trading costs.", asset=row["ticker"])})
    bench_label = eff_settings.get("benchmarkLabel") or (eff_settings.get("benchmark") or "").strip() or ("Equal weight" if is_equal_bench else "Benchmark")

    buy_in_day = periods[0]["heldFrom"]
    if bench_series is not None:
        bench_valid = bench_series.reindex(daily.index).dropna()
        if buy_in_day in bench_valid.index:
            bench_valid = bench_valid.copy()
            bench_valid.loc[buy_in_day] = 0.0
    elif is_equal_bench:
        bench_valid = equal
        bench_weights = bt["equal"]["held"]
    else:
        bench_valid = pd.Series(dtype=float)

    if not is_equal_bench and len(bench_valid) != len(daily):
        bench_valid = pd.Series(dtype=float)
        bt["warnings"].append({"kind": "missing_benchmark", "message": t("Benchmark coverage is incomplete.")})

    short_cap_val = float(eff_settings.get("short_cap") or 0.0)
    long_cap_val = float(eff_settings["long_cap"]) if eff_settings.get("long_cap") not in (None, "") else 100.0
    net_val = float(eff_settings["net"]) if eff_settings.get("net") not in (None, "") else 100.0
    leveraged_long = long_cap_val > 100.0 or net_val > 100.0
    has_perpetuals = bool(panel["perpetualAssets"])
    has_borrow_eligible = bool(np.any(borrow_eligible_mask(used_pool, eff_settings, instruments) > 0.0))

    run_metrics = W.metrics(
        daily,
        benchmark_daily=bench_valid if len(bench_valid) else None,
        equal_daily=equal,
        periods=periods,
        annual=union_annual,
        risk_free=rate,
        benchmark_label=bench_label,
        benchmark_is_equal=is_equal_bench,
        borrow_cost=borrow_cost,
        margin_interest=margin_interest,
        funding_pnl=funding_pnl,
        include_borrow=short_cap_val > 0.0 and has_borrow_eligible,
        include_margin=leveraged_long and has_borrow_eligible,
        include_funding=has_perpetuals and bool(eff_settings.get("include_funding", True)),
    )
    run_metrics["covarianceFrequency"] = bt["covFreq"]
    run_metrics["covarianceSampleObs"] = bt["covSampleObs"]
    run_metrics["unionAnnualization"] = union_annual

    # Day-0 preserved net-of-cost Brinson attribution (A9 / C9) — NEVER slice off buy_in_day!
    groups = W.groups_of(eff_settings)
    cash_rf = 0.0 if eff_settings.get("risk_free", "zero") == "zero" else rate
    brinson_out = None if bench_valid.empty else R.brinson(
        held_daily,
        union_returns.fillna(0.0),
        groups,
        bench_weights=bench_weights,
        bench_returns=bench_valid if len(bench_valid) else bench_series,
        costs_series=costs_series,
        benchmark_costs=bt["equal"]["costsSeries"] if is_equal_bench else None,
        borrow_costs=borrow_cost,
        margin_interest=margin_interest,
        cash_rate=cash_rf,
    )

    last = periods[-1]
    last_cash_weight = max(0.0, 1.0 - float(last["weights"].clip(lower=0.0).sum()))
    run_metrics["cashWeight"] = last_cash_weight
    run_metrics["cashRateBasis"] = str(eff_settings.get("risk_free") or "zero")
    cov_full = np.zeros((len(used_pool), len(used_pool)), dtype=np.float64)
    indices = [used_pool.index(c) for c in last["used"]]
    cov_full[np.ix_(indices, indices)] = last["covariance"]

    # Unified Price Styles v1 exposures (7 styles, zero financial stubs, real dollar volume, no fillna(0) for ended assets).
    style_section = {
        "version": S.VERSION,
        "rows": R.style_exposures(
            union_returns,
            held_daily,
            groups,
            panel.get("unionAmount"),
            union_annual,
            daily,
            active_mask=panel.get("activeMask"),
            last=panel.get("last"),
        ),
        "groups": brinson_out,
        "benchmarkLabel": bench_label,
    }

    weights_df, shares_df = R.periods_frame(periods)
    # Persist canonical Parquet tables (`daily`, `periods`) + `shock-basis.json`.
    daily_table = pd.DataFrame({
        "date": [str(ts.date()) for ts in daily.index],
        "net": daily.to_numpy(dtype=np.float64),
        "gross": gross.reindex(daily.index).fillna(0.0).to_numpy(dtype=np.float64),
        "cost": costs_series.reindex(daily.index).fillna(0.0).to_numpy(dtype=np.float64),
        "borrowCost": borrow_cost.reindex(daily.index).fillna(0.0).to_numpy(dtype=np.float64),
        "marginInterest": margin_interest.reindex(daily.index).fillna(0.0).to_numpy(dtype=np.float64),
        "fundingPnl": funding_pnl.reindex(daily.index).fillna(0.0).to_numpy(dtype=np.float64),
        "equity": np.cumprod(1.0 + daily.to_numpy(dtype=np.float64)),
        "benchmark": (1 + bench_valid.reindex(daily.index)).cumprod().to_numpy(),
        "equal": (1 + equal).cumprod().to_numpy(),
        "decisionAt": panel["decisions"].reindex(daily.index).to_numpy() if panel["decisions"] is not None else None,
    })
    daily_table.to_parquet(tables_dir / "daily.parquet", index=False)

    period_table_rows = [
        {
            "date": str(p["date"].date()),
            "heldFrom": str(p["heldFrom"].date()),
            "availableAt": pd.to_datetime(p["availableAt"], unit="ms", utc=True),
            "decisionAt": pd.to_datetime(p["decisionAt"], unit="ms", utc=True),
            "plannedTurnover": p["plannedTurnover"], "plannedCost": p["plannedCost"],
            "buys": p["buys"], "sales": p["sales"], "initial": p["initial"],
            "covFreq": p["covFreq"], "covSampleObs": p["covSampleObs"], "turnoverReason": p["turnoverReason"],
            "locked": p["locked"], "used": p["used"], "dropped": p["dropped"],
            **{f"plan:{k}": float(v) for k, v in p["plan"].items()},
            **{f"w:{k}": float(v) for k, v in p["weights"].items()},
            **{f"r:{k}": float(v) for k, v in p["riskShare"].items()},
            "turnover": float(p["turnover"]),
            "cost": float(p["cost"]),
            "status": p["status"],
            "note": p["note"],
            "deferralNotice": p.get("deferralNotice") or "",
        }
        for p in periods
    ]
    pd.DataFrame(period_table_rows).to_parquet(tables_dir / "periods.parquet", index=False)

    shock_basis = {
        "names": list(used_pool),
        "weights": {k: float(v) for k, v in last["weights"].items()},
        "cov": cov_full.tolist(),
        "groups": groups,
    }
    (output_dir / "shock-basis.json").write_text(json.dumps(shock_basis, ensure_ascii=False), encoding="utf-8")

    # Structured symbols coverage (A8: NEVER overwrite falsy [] with requested/used_pool!).
    all_dropped = list(panel["dropped"]) + [
        d for d in bt["symbolsDropped"] if d["asset"] not in {x["asset"] for x in panel["dropped"]}
    ]
    actual_used = bt["symbolsUsed"]
    symbols_summary = {
        "requested": len(pool_requested) if pool_requested else len(used_pool),
        "used": len(actual_used),
        "usedNames": actual_used,
        "dropped": all_dropped,
        "skipped": len(all_dropped),
        "covarianceFrequency": bt["covFreq"],
        "covarianceSampleObs": bt["covSampleObs"],
        "crossTimezone": panel["crossTimezone"],
        "unionAnnualization": union_annual,
    }

    snapshot_settings = dict(eff_settings)
    if not has_perpetuals:
        snapshot_settings.pop("include_funding", None)
    if short_cap_val <= 0.0 or not has_borrow_eligible:
        snapshot_settings.pop("borrow_pct", None)
    if (not leveraged_long and float(margin_interest.sum()) <= 0.0) or not has_borrow_eligible:
        snapshot_settings.pop("margin_interest_pct", None)

    sections = {
        "summary": {
            "metrics": run_metrics,
            "covarianceFrequency": bt["covFreq"],
            "covarianceSampleObs": bt["covSampleObs"],
            "unionAnnualization": union_annual,
            "crossTimezone": panel["crossTimezone"],
            "warnings": bt["warnings"],
        },
        "weights": {
            "thisPeriod": W.period_rows(last, eff_settings),
            "periods": R.period_table(periods),
            "periodDates": [str(p["heldFrom"].date()) for p in periods],
            "weights": {str(idx.date()): {c: float(row[c]) for c in weights_df.columns} for idx, row in weights_df.iterrows()},
            "drifted": {str(p["heldFrom"].date()): (p["drifted"].to_dict() if p["drifted"] is not None
                                                      else dict.fromkeys(used_pool, 0.)) for p in periods},
            "riskShares": {str(idx.date()): {c: float(row[c]) for c in shares_df.columns} for idx, row in shares_df.iterrows()},
        },
        "risk": {
            "measures": R.risk_measures(daily, bench_valid if len(bench_valid) > 2 else None, union_annual, None, benchmark_label=bench_label),
            "scenarios": [],
        },
        "style": style_section,
        "brinson": brinson_out,
        "settings": {"settings": snapshot_settings},
    }

    return {
        "metrics": clean_json(run_metrics),
        "sections": clean_json(sections),
        "symbols": clean_json(symbols_summary),
        "warnings": bt["warnings"],
        "currentWeights": {k: float(v) for k, v in last["weights"].items()},
        "shockBasis": shock_basis,
        "periods": periods,
        "daily": daily,
        "gross": gross,
        "costsSeries": costs_series,
        "borrowCost": borrow_cost,
        "marginInterest": margin_interest,
        "fundingPnl": funding_pnl,
        "seconds": round(time.perf_counter() - started, 3),
    }
