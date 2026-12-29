"""Read-only batch formula evaluator and library correlation screener.

Evaluates 1-200 candidate formulas against a single prepared ``SignalPanel``,
reusing the canonical ``formula``, ``preprocess_cross_section``, ``metrics``,
``portfolios``, and ``factor_correlation_matrix`` primitives with per-formula
error isolation and strict JSON size budgeting.
"""
from __future__ import annotations

import json
import math
import warnings
from dataclasses import dataclass
from typing import Any

import numpy as np

from .. import formula as F
from .. import metrics as M
from ..i18n import t
from .evaluator import MIN_NAMES, _daily, _equal_weight_benchmark
from .generators import MAD_SCALE, factor_correlation_matrix, preprocess_cross_section
from .panel import (
    DEFAULT_ILLIQUID_PERCENTILE,
    DEFAULT_NEW_LISTING_DAYS,
    SignalPanel,
    normalize_return_clock,
)
from .portfolios import groups_for, simulate

MAX_BATCH_FORMULAS = 200
MAX_PAIRWISE_SIGNALS = 30
MAX_RESPONSE_CHARS = 19_000
MAX_ERROR_CHARS = 240
SORT_BY_OPTIONS = ("abs_icir", "icir", "abs_rankIc", "rankIc", "longShortNet", "nwT")
_NEUTRALIZE_MODES = ("none", "industry", "size", "industry+size")
_FORMULA_EVAL_ERRORS = (
    F.FormulaError,
    ValueError,
    TypeError,
    KeyError,
    ZeroDivisionError,
    FloatingPointError,
)


@dataclass(frozen=True)
class _BatchConfig:
    holding: int
    delay: int
    return_clock: str
    n_groups: int
    cost_bps: float
    borrow_pct: float
    portfolio_mode: str
    include_funding: bool
    include_stamp_duty: bool
    enforce_price_limits: bool
    neutralize: str
    winsorize: float | None
    extremes: str | None
    scale: str
    sort_by: str
    top_k: int
    correlation_threshold: float
    annual: int


@dataclass(frozen=True)
class _BatchContext:
    panel: SignalPanel
    eligible: np.ndarray
    fwd_clean: np.ndarray
    fwd_basis: M.RankBasis | None
    fwd_finite: np.ndarray
    lib_bases: list[tuple[str, np.ndarray, M.RankBasis]]
    cfg: _BatchConfig


def _round_finite(value: Any, digits: int = 4) -> float | None:
    cleaned = M.finite(value)
    return None if cleaned is None else round(cleaned, digits)


def _resolve_names(formulas: list[str], names: list[str] | None) -> list[str]:
    if not isinstance(formulas, list) or not formulas:
        raise ValueError("At least one formula is required.")
    if len(formulas) > MAX_BATCH_FORMULAS:
        raise ValueError(f"At most {MAX_BATCH_FORMULAS} formulas can be evaluated in one batch.")
    if names is not None and len(names) != len(formulas):
        raise ValueError("names length must match formulas length.")

    used: set[str] = set()
    resolved: list[str] = []
    for idx in range(len(formulas)):
        raw = names[idx] if names is not None else None
        base = str(raw).strip() if raw is not None and str(raw).strip() else f"f{idx + 1}"
        candidate = base
        if candidate in used:
            candidate = f"{base} #{idx + 1}"
            suffix = 2
            while candidate in used:
                candidate = f"{base} #{idx + 1}_{suffix}"
                suffix += 1
        used.add(candidate)
        resolved.append(candidate)
    return resolved


def _build_config(
    panel: SignalPanel,
    *,
    holding: int,
    delay: int,
    return_clock: str,
    n_groups: int,
    cost_bps: float | None,
    borrow_pct: float | None,
    portfolio_mode: str,
    include_funding: bool,
    include_stamp_duty: bool,
    enforce_price_limits: bool,
    neutralize: str,
    winsorize: float | None,
    standardize: bool,
    extremes: str | None,
    scale: str | None,
    sort_by: str,
    top_k: int,
    correlation_threshold: float,
) -> _BatchConfig:
    clock = normalize_return_clock(return_clock)
    if int(holding) < 1:
        raise ValueError("holding must be >= 1.")
    if int(delay) < 0:
        raise ValueError("delay must be >= 0.")
    if int(n_groups) < 2:
        raise ValueError("n_groups must be >= 2.")
    if portfolio_mode not in ("auto", "long_short", "long_only"):
        raise ValueError(f"Unsupported portfolio_mode: {portfolio_mode!r}.")
    if sort_by not in SORT_BY_OPTIONS:
        raise ValueError(f"Unsupported sort_by: {sort_by!r}; choose one of {', '.join(SORT_BY_OPTIONS)}.")
    if int(top_k) < 1:
        raise ValueError("top_k must be >= 1.")
    if not (0.0 <= float(correlation_threshold) <= 1.0):
        raise ValueError("correlation_threshold must be between 0 and 1.")
    if winsorize is not None:
        w_val = float(winsorize)
        if not math.isfinite(w_val) or w_val < 0.0 or (0.5 <= w_val < 1.0):
            raise ValueError("winsorize must be None, 0, in (0, 0.5) for quantile clipping, or >= 1 for MAD clipping.")
    if neutralize not in _NEUTRALIZE_MODES:
        raise ValueError(f"Unsupported neutralize mode: {neutralize!r}.")
    if "industry" in neutralize and panel.industry is None:
        raise ValueError(t("Industry neutralization requires historical industry data."))
    if "size" in neutralize and panel.shares is None:
        raise ValueError(t("Size neutralization requires historical shares outstanding."))
    return _BatchConfig(
        holding=int(holding),
        delay=int(delay),
        return_clock=clock,
        n_groups=int(n_groups),
        cost_bps=M.DEFAULT_TRADE_BPS if cost_bps is None else float(cost_bps),
        borrow_pct=M.DEFAULT_BORROW_PCT if borrow_pct is None else float(borrow_pct),
        portfolio_mode=portfolio_mode,
        include_funding=bool(include_funding),
        include_stamp_duty=bool(include_stamp_duty),
        enforce_price_limits=bool(enforce_price_limits),
        neutralize=neutralize,
        winsorize=None if winsorize is None else float(winsorize),
        extremes=extremes,
        scale=scale if scale is not None else ("zscore" if standardize else "none"),
        sort_by=sort_by,
        top_k=int(top_k),
        correlation_threshold=float(correlation_threshold),
        annual=int(panel.info.get("dailyAnnualization", panel.annualization)),
    )


def _apply_winsorize_mode(
    raw: np.ndarray,
    eligible: np.ndarray,
    *,
    winsorize: float | None,
    extremes: str | None,
) -> tuple[np.ndarray, str]:
    if extremes is not None:
        return raw, extremes
    if winsorize is None or winsorize == 0.0:
        return raw, "none"
    if math.isclose(winsorize, 0.01, rel_tol=0.0, abs_tol=1e-9):
        return raw, "pct1"
    if math.isclose(winsorize, 3.0, rel_tol=0.0, abs_tol=1e-9):
        return raw, "mad3"

    arr = np.asarray(raw, dtype=np.float64).copy()
    arr[~np.isfinite(arr) | ~eligible] = np.nan
    if winsorize < 0.5:
        for bar in range(arr.shape[0]):
            row = arr[bar]
            valid = np.isfinite(row)
            if int(valid.sum()) >= 5:
                lo, hi = np.quantile(row[valid], [winsorize, 1.0 - winsorize])
                arr[bar, valid] = np.clip(row[valid], lo, hi)
        return arr, "none"

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        med = np.nanmedian(arr, axis=1, keepdims=True)
        mad = np.nanmedian(np.abs(arr - med), axis=1, keepdims=True)
    limit = winsorize * MAD_SCALE * mad
    has_spread = np.isfinite(limit) & (limit > 0.0)
    lo = np.where(has_spread, med - limit, -np.inf)
    hi = np.where(has_spread, med + limit, np.inf)
    return np.where(np.isfinite(arr), np.clip(arr, lo, hi), np.nan), "none"


def _prepare_library_bases(
    library_signals: dict[str, np.ndarray] | None,
    eligible: np.ndarray,
    shape: tuple[int, int],
) -> list[tuple[str, np.ndarray, M.RankBasis]]:
    if not library_signals:
        return []
    prepared: list[tuple[str, np.ndarray, M.RankBasis]] = []
    for name, raw in library_signals.items():
        arr = np.asarray(raw, dtype=np.float64)
        if arr.shape != shape:
            raise ValueError(f"Library signal {name!r} shape {arr.shape} does not match panel shape {shape}.")
        clean = np.where(eligible & np.isfinite(arr), arr, np.nan)
        if np.isfinite(clean).any():
            prepared.append((str(name), clean, M.RankBasis(clean)))
    return prepared


def _count_constant_days(sig: np.ndarray, sig_finite: np.ndarray) -> int:
    const_count = 0
    for bar in range(sig.shape[0]):
        if int(sig_finite[bar].sum()) >= MIN_NAMES:
            vals = sig[bar, sig_finite[bar]]
            if len(vals) > 0 and bool(np.all(vals == vals[0])):
                const_count += 1
    return const_count


def _max_library_correlation(
    sig: np.ndarray,
    sig_basis: M.RankBasis,
    lib_bases: list[tuple[str, np.ndarray, M.RankBasis]],
) -> tuple[float | None, str | None]:
    best_corr: float | None = None
    best_abs = -1.0
    best_name: str | None = None
    for lib_name, lib_arr, lib_basis in lib_bases:
        daily_corr = M.rank_correlation_on(sig, sig_basis, lib_arr, lib_basis, minimum=MIN_NAMES)
        mean_corr = M.mean(daily_corr)
        if mean_corr is None:
            continue
        abs_corr = abs(mean_corr)
        if abs_corr > best_abs:
            best_abs = abs_corr
            best_corr = mean_corr
            best_name = lib_name
    return best_corr, best_name


def _sort_score_for(sort_by: str, raw_metrics: dict[str, float | None]) -> float | None:
    if sort_by == "abs_icir":
        val = raw_metrics["icir"]
        return None if val is None else abs(val)
    if sort_by == "icir":
        return raw_metrics["icir"]
    if sort_by == "abs_rankIc":
        val = raw_metrics["rankIc"]
        return None if val is None else abs(val)
    if sort_by == "rankIc":
        return raw_metrics["rankIc"]
    if sort_by == "longShortNet":
        return raw_metrics["longShortNet"]
    return raw_metrics["nwT"]


def _portfolio_summary(
    ctx: _BatchContext,
    sig: np.ndarray,
    has_pairs: bool,
) -> dict[str, Any]:
    eff_mode = (
        ("long_only" if ctx.panel.is_short_restricted_market() else "long_short")
        if ctx.cfg.portfolio_mode == "auto"
        else ctx.cfg.portfolio_mode
    )
    empty: dict[str, Any] = {
        "effectivePortfolioMode": eff_mode,
        "longShortGross": None,
        "longShortNet": None,
        "topGroupNet": None,
        "excessReturn": None,
        "informationRatio": None,
        "turnover": None,
    }
    if not has_pairs:
        return empty
    cfg = ctx.cfg
    groups = groups_for(sig, cfg.n_groups)
    if not (groups >= 0).any():
        return empty
    port = simulate(
        ctx.panel,
        groups,
        count=cfg.n_groups,
        holding=cfg.holding,
        delay=cfg.delay,
        return_clock=cfg.return_clock,
        cost_bps=cfg.cost_bps,
        borrow_pct=cfg.borrow_pct,
        include_funding=cfg.include_funding,
        include_stamp_duty=cfg.include_stamp_duty,
        enforce_price_limits=cfg.enforce_price_limits,
        portfolio_mode=cfg.portfolio_mode,
    )
    ls_gross_ann = M.cagr(_daily(port["longShortGross"], ctx.panel), cfg.annual)
    ls_net_ann = M.cagr(_daily(port["longShortNet"], ctx.panel), cfg.annual)
    top_net = port["topGroupNet"]
    top_net_ann = M.cagr(_daily(top_net, ctx.panel), cfg.annual)
    ew_bench = _equal_weight_benchmark(ctx.panel, cfg.return_clock, np.isfinite(top_net))
    excess_ret = np.where(np.isfinite(top_net) & np.isfinite(ew_bench), top_net - ew_bench, np.nan)
    excess_ann = M.cagr(_daily(excess_ret, ctx.panel), cfg.annual)
    info_ratio = M.sharpe(_daily(excess_ret, ctx.panel), cfg.annual)
    to_series = port["topGroupTurnover"] if eff_mode == "long_only" else port["dailyTurnover"]
    mean_to = M.mean(_daily(to_series, ctx.panel, compound=False))
    ann_to = M.finite(mean_to * cfg.annual) if mean_to is not None else None
    return {
        "effectivePortfolioMode": eff_mode,
        "longShortGross": ls_gross_ann,
        "longShortNet": ls_net_ann,
        "topGroupNet": top_net_ann,
        "excessReturn": excess_ann,
        "informationRatio": info_ratio,
        "turnover": ann_to,
    }


def _fail_row(name: str, formula_text: str, message: str) -> dict[str, Any]:
    clean = str(message).strip() or "Formula evaluation failed."
    if len(clean) > MAX_ERROR_CHARS:
        clean = clean[: MAX_ERROR_CHARS - 1] + "…"
    return {"name": name, "formula": formula_text, "ok": False, "error": clean}


def _ic_summary(ctx: _BatchContext, sig: np.ndarray, sig_basis: M.RankBasis) -> dict[str, Any]:
    daily_ic = (
        M.rank_correlation_on(sig, sig_basis, ctx.fwd_clean, ctx.fwd_basis, minimum=MIN_NAMES)
        if ctx.fwd_basis is not None
        else np.full(sig.shape[0], np.nan, dtype=np.float64)
    )
    ic_finite = daily_ic[np.isfinite(daily_ic)]
    mean_ic = M.mean(daily_ic)
    ic_std = float(ic_finite.std(ddof=1)) if len(ic_finite) >= 2 else None
    icir = M.finite(mean_ic / ic_std) if (mean_ic is not None and ic_std and ic_std > 0.0) else None
    return {
        "rankIc": mean_ic,
        "icir": icir,
        "nwT": M.newey_west_t(daily_ic, M.newey_west_lags(len(ic_finite), ctx.cfg.holding)),
        "icPosRate": float((ic_finite > 0.0).mean()) if len(ic_finite) else None,
        "validIcDays": int(len(ic_finite)),
    }


def _apply_bh_fdr(
    evaluated_items: list[tuple[int, dict[str, Any], float | None, np.ndarray | None, float | None]],
    *,
    alpha: float = 0.05,
) -> None:
    """Apply Benjamini-Hochberg step-up FDR correction across all evaluated hypotheses."""
    valid_p: list[tuple[int, float]] = []
    for pos, (_, row, _, _, raw_nw_t) in enumerate(evaluated_items):
        if not row.get("ok"):
            continue
        if raw_nw_t is not None and math.isfinite(raw_nw_t):
            p_val = math.erfc(abs(raw_nw_t) / math.sqrt(2.0))
            valid_p.append((pos, p_val))
        else:
            row["fdrQValue"] = None
            row["passesFdr"] = False

    m = len(valid_p)
    if m == 0:
        return
    ranked = sorted(valid_p, key=lambda entry: entry[1])
    running_min = 1.0
    for rank_1based in range(m, 0, -1):
        pos, p_val = ranked[rank_1based - 1]
        raw_q = (p_val * float(m)) / float(rank_1based)
        running_min = min(running_min, raw_q, 1.0)
        q_val = max(0.0, running_min)
        row = evaluated_items[pos][1]
        row["fdrQValue"] = _round_finite(q_val, 6)
        row["passesFdr"] = bool(q_val <= alpha)


def _evaluate_one_formula(
    ctx: _BatchContext,
    name: str,
    formula_text: str,
) -> tuple[dict[str, Any], float | None, np.ndarray | None, float | None]:
    cfg = ctx.cfg
    try:
        raw = ctx.panel.formula(formula_text)
        clipped, eff_extremes = _apply_winsorize_mode(raw, ctx.eligible, winsorize=cfg.winsorize, extremes=cfg.extremes)
        sig = preprocess_cross_section(
            clipped,
            ctx.eligible,
            extremes=eff_extremes,
            scale=cfg.scale,
            neutralize_mode=cfg.neutralize,
            panel=ctx.panel,
        )
    except _FORMULA_EVAL_ERRORS as exc:
        return _fail_row(name, formula_text, str(exc)), None, None, None

    sig_finite = np.isfinite(sig)
    if not sig_finite.any():
        return _fail_row(name, formula_text, t("No usable scores. Check the data, filters and lookback.")), None, None, None

    sig_basis = M.RankBasis(sig)
    ic_stats = _ic_summary(ctx, sig, sig_basis)
    has_pairs = bool((sig_finite & ctx.fwd_finite).any())
    port_stats = _portfolio_summary(ctx, sig, has_pairs)
    ls_gross_ann = port_stats["longShortGross"]
    ls_net_ann = port_stats["longShortNet"]
    ann_to = port_stats["turnover"]
    eff_mode = port_stats["effectivePortfolioMode"]
    max_lib_corr, most_corr_lib = _max_library_correlation(sig, sig_basis, ctx.lib_bases)
    redundant = bool(max_lib_corr is not None and abs(max_lib_corr) >= cfg.correlation_threshold)
    raw_metrics = {
        "rankIc": ic_stats["rankIc"],
        "icir": ic_stats["icir"],
        "nwT": ic_stats["nwT"],
        "longShortNet": port_stats["topGroupNet"] if eff_mode == "long_only" else ls_net_ann,
    }
    row = {
        "name": name,
        "formula": formula_text,
        "ok": True,
        "rankIc": _round_finite(ic_stats["rankIc"], 5),
        "icir": _round_finite(ic_stats["icir"], 4),
        "nwT": _round_finite(ic_stats["nwT"], 4),
        "icPosRate": _round_finite(ic_stats["icPosRate"], 4),
        "effectivePortfolioMode": eff_mode,
        "longShortGross": _round_finite(ls_gross_ann, 4),
        "longShortNet": _round_finite(ls_net_ann, 4),
        "turnover": _round_finite(ann_to, 4),
        "validIcDays": ic_stats["validIcDays"],
        "predictedDays": int(sig_finite.any(axis=1).sum()),
        "constantPredictionDays": _count_constant_days(sig, sig_finite),
        "maxLibraryCorr": _round_finite(max_lib_corr, 4),
        "mostCorrelatedLibrary": most_corr_lib,
        "redundant": redundant,
    }
    if eff_mode == "long_only":
        row["topGroupNet"] = _round_finite(port_stats["topGroupNet"], 4)
        row["excessReturn"] = _round_finite(port_stats["excessReturn"], 4)
        row["informationRatio"] = _round_finite(port_stats["informationRatio"], 4)
    return row, _sort_score_for(cfg.sort_by, raw_metrics), sig, ic_stats["nwT"]


def _build_pairwise_correlation(
    kept: list[tuple[int, dict[str, Any], float | None, np.ndarray | None, float | None]],
    eligible: np.ndarray,
    top_k: int,
) -> dict[str, Any] | None:
    pw_limit = min(top_k, MAX_PAIRWISE_SIGNALS)
    top_signals = {row["name"]: sig for _, row, _, sig, _ in kept if row["ok"] and sig is not None}
    if len(top_signals) > pw_limit:
        top_signals = dict(list(top_signals.items())[:pw_limit])
    if len(top_signals) < 2:
        return None
    corr = factor_correlation_matrix(top_signals, eligible)
    rounded = [[_round_finite(val, 4) for val in row] for row in corr["matrix"]]
    return {"names": corr["names"], "matrix": rounded}


def _json_len(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload, ensure_ascii=False))


def _shrink_pairwise(out: dict[str, Any], max_chars: int) -> None:
    pw = out.get("pairwiseCorrelation")
    if not isinstance(pw, dict):
        return
    names = pw.get("names") or []
    matrix = pw.get("matrix") or []
    for cap in (15, 10, 5):
        if _json_len(out) <= max_chars:
            return
        if len(names) > cap:
            out["pairwiseCorrelation"] = {
                "names": list(names[:cap]),
                "matrix": [list(row[:cap]) for row in matrix[:cap]],
            }
            out["pairwiseTruncated"] = True
    if _json_len(out) > max_chars:
        out["pairwiseCorrelation"] = None
        out["pairwiseTruncated"] = True


def _clip_str(value: Any, max_len: int) -> str:
    text = str(value or "")
    return text if len(text) <= max_len else text[: max_len - 1] + "…"


def _trim_strings(rows: list[dict[str, Any]], max_formula_chars: int, *, max_name_chars: int = 80) -> list[dict[str, Any]]:
    trimmed: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["name"] = _clip_str(item.get("name"), max_name_chars)
        item["formula"] = _clip_str(item.get("formula"), max_formula_chars)
        if item.get("mostCorrelatedLibrary"):
            item["mostCorrelatedLibrary"] = _clip_str(item["mostCorrelatedLibrary"], max_name_chars)
        if item.get("error"):
            item["error"] = _clip_str(item["error"], min(120, max_formula_chars))
        trimmed.append(item)
    return trimmed


def _shrink_library_compared(out: dict[str, Any], max_chars: int) -> None:
    lib_comp = out.get("libraryCompared")
    if not isinstance(lib_comp, list) or not lib_comp:
        return
    out["libraryCompared"] = [
        {"versionId": str(item.get("versionId") or ""), "name": _clip_str(item.get("name"), 64)}
        for item in lib_comp
        if isinstance(item, dict)
    ]
    for cap in (20, 10, 5, 0):
        if _json_len(out) <= max_chars:
            return
        if len(out["libraryCompared"]) > cap:
            out["libraryCompared"] = list(out["libraryCompared"][:cap])
            out["libraryComparedTruncated"] = True


def fit_response_budget(payload: dict[str, Any], max_chars: int = MAX_RESPONSE_CHARS) -> dict[str, Any]:
    """Ensure JSON serialization stays strictly within ``max_chars``."""
    out = dict(payload)
    if isinstance(out.get("results"), list):
        out["results"] = list(out["results"])
    if _json_len(out) <= max_chars:
        return out

    _shrink_pairwise(out, max_chars)
    if _json_len(out) <= max_chars:
        return out

    _shrink_library_compared(out, max_chars)
    if _json_len(out) <= max_chars:
        return out

    if isinstance(out.get("results"), list):
        out["results"] = _trim_strings(out["results"], 140)
        while len(out["results"]) > 1 and _json_len(out) > max_chars:
            out["results"].pop()
            out["returned"] = len(out["results"])
            out["truncated"] = True
        if _json_len(out) > max_chars and out["results"]:
            out["results"] = _trim_strings(out["results"], 48, max_name_chars=40)
        while out["results"] and _json_len(out) > max_chars:
            out["results"].pop()
            out["returned"] = len(out["results"])
            out["truncated"] = True
    return out


def _prepare_context(
    panel: SignalPanel,
    cfg: _BatchConfig,
    *,
    library_signals: dict[str, np.ndarray] | None,
    filter_halted: bool,
    exclude_st: bool,
    new_listing_days: int,
    illiquid_percentile: float,
) -> _BatchContext:
    min_keep = max(cfg.n_groups, MIN_NAMES)
    eligible, _ = panel.filter_mask(
        filter_halted=filter_halted,
        exclude_st=exclude_st,
        new_listing_days=int(new_listing_days),
        illiquid_percentile=float(illiquid_percentile),
        min_keep=min_keep,
    )
    fwd_returns, _, _ = panel.forward_returns(holding=cfg.holding, delay=cfg.delay, return_clock=cfg.return_clock)
    fwd_clean = np.where(np.isfinite(fwd_returns), fwd_returns, np.nan)
    fwd_finite = np.isfinite(fwd_clean)
    fwd_basis = M.RankBasis(fwd_clean) if fwd_finite.any() else None
    lib_bases = _prepare_library_bases(library_signals, eligible, panel.shape)
    return _BatchContext(
        panel=panel,
        eligible=eligible,
        fwd_clean=fwd_clean,
        fwd_basis=fwd_basis,
        fwd_finite=fwd_finite,
        lib_bases=lib_bases,
        cfg=cfg,
    )


def evaluate_formula_batch(
    panel: SignalPanel,
    formulas: list[str],
    *,
    names: list[str] | None = None,
    holding: int = 5,
    delay: int = 1,
    return_clock: str = "close_to_close",
    n_groups: int = 5,
    cost_bps: float | None = None,
    borrow_pct: float | None = None,
    portfolio_mode: str = "auto",
    include_funding: bool = True,
    include_stamp_duty: bool = True,
    enforce_price_limits: bool = True,
    neutralize: str = "none",
    winsorize: float | None = None,
    standardize: bool = False,
    sort_by: str = "abs_icir",
    top_k: int = 50,
    library_signals: dict[str, np.ndarray] | None = None,
    correlation_threshold: float = 0.7,
    include_pairwise_correlation: bool = False,
    extremes: str | None = None,
    scale: str | None = None,
    filter_halted: bool = True,
    exclude_st: bool = True,
    new_listing_days: int = DEFAULT_NEW_LISTING_DAYS,
    illiquid_percentile: float = DEFAULT_ILLIQUID_PERCENTILE,
) -> dict[str, Any]:
    """Evaluate 1-200 formulas on one ``SignalPanel`` with per-formula isolation and library correlation."""
    resolved_names = _resolve_names(formulas, names)
    cfg = _build_config(
        panel,
        holding=holding,
        delay=delay,
        return_clock=return_clock,
        n_groups=n_groups,
        cost_bps=cost_bps,
        borrow_pct=borrow_pct,
        portfolio_mode=portfolio_mode,
        include_funding=include_funding,
        include_stamp_duty=include_stamp_duty,
        enforce_price_limits=enforce_price_limits,
        neutralize=neutralize,
        winsorize=winsorize,
        standardize=standardize,
        extremes=extremes,
        scale=scale,
        sort_by=sort_by,
        top_k=top_k,
        correlation_threshold=correlation_threshold,
    )
    ctx = _prepare_context(
        panel,
        cfg,
        library_signals=library_signals,
        filter_halted=filter_halted,
        exclude_st=exclude_st,
        new_listing_days=new_listing_days,
        illiquid_percentile=illiquid_percentile,
    )
    evaluated_items: list[tuple[int, dict[str, Any], float | None, np.ndarray | None, float | None]] = []
    prev_eligible = panel.eligible
    panel.eligible = ctx.eligible
    try:
        for idx, (name, raw_expr) in enumerate(zip(resolved_names, formulas, strict=True)):
            expr = raw_expr if isinstance(raw_expr, str) else ""
            row, score, sig, raw_nw_t = _evaluate_one_formula(ctx, name, expr)
            evaluated_items.append((idx, row, score, sig, raw_nw_t))
    finally:
        panel.eligible = prev_eligible

    _apply_bh_fdr(evaluated_items, alpha=0.05)

    evaluated_items.sort(
        key=lambda item: (
            0 if item[1]["ok"] else 1,
            0 if item[2] is not None else 1,
            -(item[2] if item[2] is not None else 0.0),
            item[0],
        )
    )
    kept = evaluated_items[: cfg.top_k]
    ok_count = sum(1 for _, row, _, _, _ in evaluated_items if row["ok"])
    redundant_count = sum(1 for _, row, _, _, _ in evaluated_items if row.get("redundant"))
    pairwise = (
        _build_pairwise_correlation(kept, ctx.eligible, cfg.top_k)
        if include_pairwise_correlation
        else None
    )
    payload = {
        "evaluated": len(evaluated_items),
        "succeeded": ok_count,
        "failed": len(evaluated_items) - ok_count,
        "redundantCount": redundant_count,
        "returned": len(kept),
        "truncated": len(evaluated_items) > len(kept),
        "sortBy": cfg.sort_by,
        "topK": cfg.top_k,
        "correlationThreshold": cfg.correlation_threshold,
        "results": [row for _, row, _, _, _ in kept],
        "pairwiseCorrelation": pairwise,
    }
    return fit_response_budget(payload)
