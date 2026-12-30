"""Request compilation, formula evaluation, column selection, sorting, formatting, pagination, and Parquet export."""

from __future__ import annotations

import ast
import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

import numpy as np
import pyarrow as pa
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t

from ..common import MarketError
from ..public_identity import fits
from ..routing import in_worker
from ..screener_formula import (
    CRYPTO_LIQ_24H_FIELDS,
    CRYPTO_RATIO_FIELDS,
    LIVE_QUOTE_ONLY_FIELDS,
    STANDARD_FINANCIAL_SET,
    _eval_formula_ast,
    _EvalContext,
    _FormulaRequirements,
    _to_bool_mask,
    analyze_formula,
    condition_to_formula,
    conditions_to_formula,
)
from ..screens import parse_script_header

if TYPE_CHECKING:
    from ..screener import Screener

_BASE_BAR_COLS = frozenset({"open", "high", "low", "close", "volume", "turnover", "buyVolume", "sellVolume"})
_DEFAULT_BAR_COLS = frozenset({"open", "high", "low", "close", "volume", "turnover"})
_ORDERFLOW_COLS = frozenset({"buyVolume", "sellVolume", "delta", "poc"})
_STRING_EXPORT_COLS = frozenset({"symbol", "instrumentId", "name", "venueId", "industry", "sector"})
_AUTO_DISPLAY_DERIV_FIELDS = LIVE_QUOTE_ONLY_FIELDS | CRYPTO_RATIO_FIELDS | CRYPTO_LIQ_24H_FIELDS
_TREE_LOOPS: WeakKeyDictionary[ast.AST, asyncio.AbstractEventLoop] = WeakKeyDictionary()


@dataclass
class CompiledScreen:
    """Analyzed execution plan compiled from a script, formula, or conditions request."""

    lookback_days: int
    needs_history: bool
    needs_orderflow: bool
    needs_poc: bool
    fin_metrics: set[str]
    live_quote_cols: set[str]
    needed_bar_cols: frozenset[str]
    script: str | None
    tree: ast.Expression | None
    cond_trees: list[tuple[dict[str, Any], ast.Expression]]
    extra_col_trees: dict[str, ast.Expression]
    extra_ratio_fields: frozenset[str] = frozenset()


def _merge_requirements(dst: _FormulaRequirements, src: _FormulaRequirements) -> None:
    dst.lookback_bars = max(dst.lookback_bars, src.lookback_bars)
    dst.needs_history = dst.needs_history or src.needs_history
    dst.needs_orderflow = dst.needs_orderflow or src.needs_orderflow
    dst.needs_poc = dst.needs_poc or src.needs_poc
    dst.financial_metrics |= src.financial_metrics
    dst.referenced_names |= src.referenced_names


def _compile_script_request(request: dict[str, Any], loaded_spec: dict[str, Any]) -> CompiledScreen:
    script = request.get("script") or loaded_spec.get("script")
    if not script:
        raise ContractError("invalid_input", t("mode=script requires script or screenId"))
    meta = parse_script_header(script)
    lookback_days = int(meta.get("lookback_days", 260))
    req_fields = set(meta.get("fields") or [])
    fin_metrics = {f for f in req_fields if f in STANDARD_FINANCIAL_SET or f.startswith(("raw:", "fin_")) or ":" in f}
    needed_bar_cols = (
        frozenset(({"close"} | {f.removeprefix("raw_").removeprefix("adj_") for f in req_fields}) & _BASE_BAR_COLS)
        if req_fields
        else _DEFAULT_BAR_COLS
    )
    return CompiledScreen(
        lookback_days=lookback_days,
        needs_history=lookback_days > 0,
        needs_orderflow=bool(req_fields & {"buyVolume", "sellVolume", "buy_volume", "sell_volume", "delta", "poc"}),
        needs_poc="poc" in req_fields,
        fin_metrics=fin_metrics,
        live_quote_cols=req_fields & LIVE_QUOTE_ONLY_FIELDS,
        needed_bar_cols=needed_bar_cols,
        script=script,
        tree=None,
        cond_trees=[],
        extra_col_trees={},
    )


def _compile_formula_request(
    request: dict[str, Any],
    loaded_spec: dict[str, Any],
    mode: str,
    extra_columns: list[str],
) -> CompiledScreen:
    conditions = request.get("conditions") if request.get("conditions") is not None else loaded_spec.get("conditions")
    formula = request.get("formula") or loaded_spec.get("formula")
    if mode == "conditions":
        if not conditions:
            raise ContractError("invalid_input", t("mode=conditions requires conditions"))
        formula = conditions_to_formula(conditions)
    elif not formula:
        raise ContractError("invalid_input", t("mode=formula requires formula"))

    tree, req_info = analyze_formula(formula)
    cond_trees: list[tuple[dict[str, Any], ast.Expression]] = []
    if conditions:
        for cond in conditions:
            ct, cr = analyze_formula(condition_to_formula(cond))
            cond_trees.append((cond, ct))
            _merge_requirements(req_info, cr)

    extra_col_trees: dict[str, ast.Expression] = {}
    for ec in extra_columns:
        if ec in _ORDERFLOW_COLS:
            req_info.needs_orderflow = True
            req_info.needs_history = True
            req_info.lookback_bars = max(req_info.lookback_bars, 2)
        if ec == "poc":
            req_info.needs_poc = True
        if ec in STANDARD_FINANCIAL_SET or ec.startswith(("raw:", "fin_")) or ":" in ec:
            req_info.financial_metrics.add(ec)
        if "(" in ec or any(ch in ec for ch in "+-*/"):
            et, er = analyze_formula(ec)
            extra_col_trees[ec] = et
            _merge_requirements(req_info, er)

    bar_set = {"close"}
    for rn in req_info.referenced_names:
        stripped = rn.removeprefix("raw_").removeprefix("adj_")
        if stripped in _BASE_BAR_COLS:
            bar_set.add(stripped)
    if "atr" in formula or any("atr" in ec for ec in extra_columns):
        bar_set.update(("high", "low", "close"))

    extra_ratio_names: set[str] = {ec for ec in extra_columns if ec in CRYPTO_RATIO_FIELDS}
    for et in extra_col_trees.values():
        extra_ratio_names |= (_ast_names(et) & CRYPTO_RATIO_FIELDS)

    return CompiledScreen(
        lookback_days=req_info.lookback_bars,
        needs_history=req_info.needs_history,
        needs_orderflow=req_info.needs_orderflow,
        needs_poc=req_info.needs_poc,
        fin_metrics=set(req_info.financial_metrics),
        live_quote_cols=(req_info.referenced_names | set(extra_columns)) & _AUTO_DISPLAY_DERIV_FIELDS,
        needed_bar_cols=frozenset(bar_set),
        script=None,
        tree=tree,
        cond_trees=cond_trees,
        extra_col_trees=extra_col_trees,
        extra_ratio_fields=frozenset(extra_ratio_names),
    )


def compile_screen_request(
    request: dict[str, Any],
    loaded_spec: dict[str, Any],
    mode: str,
    extra_columns: list[str],
    sort_by: str | None,
) -> CompiledScreen:
    """Compile a conditions, formula, or script screen request into data requirements & ASTs."""
    compiled = (
        _compile_script_request(request, loaded_spec)
        if mode == "script"
        else _compile_formula_request(request, loaded_spec, mode, extra_columns)
    )
    if compiled.tree is not None:
        try:
            _TREE_LOOPS[compiled.tree] = asyncio.get_running_loop()
        except RuntimeError:
            pass
    if sort_by:
        if sort_by in STANDARD_FINANCIAL_SET or sort_by.startswith(("raw:", "fin_")) or ":" in sort_by:
            compiled.fin_metrics.add(sort_by)
        if sort_by in _AUTO_DISPLAY_DERIV_FIELDS:
            compiled.live_quote_cols.add(sort_by)
        if sort_by in CRYPTO_RATIO_FIELDS:
            compiled.extra_ratio_fields = frozenset(compiled.extra_ratio_fields | {sort_by})
        if sort_by in _ORDERFLOW_COLS:
            compiled.needs_orderflow = True
            compiled.needs_history = True
            compiled.lookback_days = max(compiled.lookback_days, 2)
        if sort_by == "poc":
            compiled.needs_poc = True
    return compiled


def _ast_names(node: ast.AST) -> set[str]:
    return {child.id for child in ast.walk(node) if isinstance(child, ast.Name)}


def _flatten_and_clauses(node: ast.AST) -> list[ast.Expression]:
    """Flatten top-level conjunctive ``and`` clauses so fast non-ratio filters can run before ratio fetches."""
    if isinstance(node, ast.Expression):
        return _flatten_and_clauses(node.body)
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
        out: list[ast.Expression] = []
        for val in node.values:
            out.extend(_flatten_and_clauses(val))
        return out
    if isinstance(node, ast.expr):
        return [ast.Expression(body=node)]
    return []


def _select_missing_ratio_candidates(
    ctx: _EvalContext,
    tree: ast.Expression,
    cond_trees: list[tuple[dict[str, Any], ast.Expression]],
    *,
    extra_fields: frozenset[str] = frozenset(),
) -> tuple[list[dict[str, Any]], dict[str, int], set[str]]:
    """Evaluate fast non-ratio clauses first, then rank missing-ratio candidates by 24h turnover desc."""
    if ctx.is_historical or ctx.n == 0 or ctx._screener is None or not ctx._records:
        return [], {}, set()
    all_names = _ast_names(tree) | set(extra_fields)
    for _c, ct in cond_trees:
        all_names |= _ast_names(ct)
    needed_ratios = all_names & CRYPTO_RATIO_FIELDS
    if not needed_ratios:
        return [], {}, set()

    clauses = [ct for _c, ct in cond_trees] if cond_trees else _flatten_and_clauses(tree)
    fast_clauses = [cl for cl in clauses if not (_ast_names(cl) & CRYPTO_RATIO_FIELDS)]
    surviving = np.ones(ctx.n, dtype=bool)
    for cl in fast_clauses:
        surviving &= _to_bool_mask(_eval_formula_ast(cl, ctx))

    surviving_indices = np.flatnonzero(surviving).tolist()
    if not surviving_indices:
        return [], {}, set()

    turnover_arr = ctx.snapshots.get("turnover")
    missing_entries: list[tuple[int, float, dict[str, Any]]] = []
    idx_by_iid: dict[str, int] = {}
    missing_fields: set[str] = set()
    for idx in surviving_indices:
        rec = ctx._records[idx]
        if rec.get("marketType") not in ("swap", "perpetual"):
            continue
        needs_any = False
        for rf in needed_ratios:
            arr = ctx.snapshots.get(rf)
            if arr is None or not np.isfinite(arr[idx]):
                missing_fields.add(rf)
                needs_any = True
        if needs_any:
            to_val = float(turnover_arr[idx]) if (turnover_arr is not None and np.isfinite(turnover_arr[idx])) else -1.0
            missing_entries.append((idx, to_val, rec))
            idx_by_iid[rec["instrumentId"]] = idx

    if not missing_entries or not missing_fields:
        return [], {}, set()

    # Sort surviving candidates by 24h turnover descending before max_candidates truncation so active contracts win.
    missing_entries.sort(key=lambda item: (-item[1], item[0]))
    return [rec for _idx, _to, rec in missing_entries], idx_by_iid, missing_fields


async def hydrate_missing_ratios_post_filter(
    ctx: _EvalContext,
    tree: ast.Expression,
    cond_trees: list[tuple[dict[str, Any], ast.Expression]],
    *,
    extra_fields: frozenset[str] = frozenset(),
    max_candidates: int = 80,
) -> None:
    """Async post-filter ratio hydrator called directly on the event loop from ``Screener._evaluate_screen``."""
    if getattr(ctx, "_ratios_hydrated", False):
        return
    ctx._ratios_hydrated = True  # type: ignore[attr-defined]
    missing_records, idx_by_iid, missing_fields = await in_worker(
        _select_missing_ratio_candidates, ctx, tree, cond_trees, extra_fields=extra_fields
    )
    if not missing_records or not missing_fields:
        return
    if len(missing_records) > max_candidates:
        warns = getattr(ctx, "_warnings", None)
        if warns is None:
            warns = []
            ctx._warnings = warns  # type: ignore[attr-defined]
        warns.append(
            t(
                "On-demand ratio lookup was capped at the top {limit} of {total} matching contracts by turnover; narrow filters to screen all contracts.",
                limit=max_candidates,
                total=len(missing_records),
            )
        )

    from .snapshots import fetch_missing_ratios_for_candidates

    fetched = await fetch_missing_ratios_for_candidates(
        ctx._screener, missing_records, missing_fields, max_candidates=max_candidates
    )
    for (iid, kind), val in fetched.items():
        idx = idx_by_iid.get(iid)
        if idx is not None and kind in ctx.snapshots:
            ctx.snapshots[kind][idx] = float(val)


def _hydrate_missing_ratios_post_filter(
    ctx: _EvalContext,
    tree: ast.Expression,
    cond_trees: list[tuple[dict[str, Any], ast.Expression]],
    *,
    extra_fields: frozenset[str] = frozenset(),
) -> None:
    """Sync fallback used when ``evaluate_formula_screen`` is called directly outside ``Screener.run()``."""
    if getattr(ctx, "_ratios_hydrated", False):
        return
    ctx._ratios_hydrated = True  # type: ignore[attr-defined]
    missing_records, idx_by_iid, missing_fields = _select_missing_ratio_candidates(
        ctx, tree, cond_trees, extra_fields=extra_fields
    )
    if not missing_records or not missing_fields:
        return

    from .snapshots import fetch_missing_ratios_for_candidates

    coro = fetch_missing_ratios_for_candidates(ctx._screener, missing_records, missing_fields)
    loop = _TREE_LOOPS.get(tree)
    if loop is not None and loop.is_running():
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            fetched = fut.result(timeout=20.0)
        except (TimeoutError, RuntimeError, MarketError):
            fut.cancel()
            return
    else:
        try:
            fetched = asyncio.run(coro)
        except (RuntimeError, MarketError):
            return

    for (iid, kind), val in fetched.items():
        idx = idx_by_iid.get(iid)
        if idx is not None and kind in ctx.snapshots:
            ctx.snapshots[kind][idx] = float(val)


def evaluate_formula_screen(
    ctx: _EvalContext,
    tree: ast.Expression,
    cond_trees: list[tuple[dict[str, Any], ast.Expression]],
    *,
    extra_fields: frozenset[str] = frozenset(),
) -> tuple[list[int], list[int]]:
    """Evaluate compiled formula AST and progressive condition funnel counts (with post-filter ratio hydration)."""
    _hydrate_missing_ratios_post_filter(ctx, tree, cond_trees, extra_fields=extra_fields)
    mask = _to_bool_mask(_eval_formula_ast(tree, ctx))
    counts: list[int] = []
    if cond_trees:
        running = np.ones(ctx.n, dtype=bool)
        for _c, ctree in cond_trees:
            running &= _to_bool_mask(_eval_formula_ast(ctree, ctx))
            counts.append(int(np.sum(running)))
    return np.flatnonzero(mask).tolist(), counts


def _append_unique(dst: list[str], cols: tuple[str, ...] | list[str]) -> None:
    for col in cols:
        if col not in dst:
            dst.append(col)


def select_output_columns(
    *,
    needs_orderflow: bool,
    needs_poc: bool,
    fin_metrics: set[str],
    live_quote_cols: set[str] | None = None,
    pool_name: str | None,
    scope: dict[str, Any],
    extra_columns: list[str],
    script_extra: dict[str, dict[str, Any]],
    group_by: str | None = None,
) -> list[str]:
    """Assemble the ordered list of output columns for a screener result table."""
    out_cols = ["symbol", "instrumentId", "name", "venueId", "last", "pct", "volume", "turnover"]
    if needs_orderflow:
        _append_unique(out_cols, ("buyVolume", "sellVolume", "delta"))
    if needs_poc:
        _append_unique(out_cols, ("poc",))
    _append_unique(out_cols, sorted(fin_metrics))
    if live_quote_cols:
        _append_unique(out_cols, sorted(live_quote_cols))
    if pool_name in ("limit_up", "broken", "limit_down", "yesterday_limit_up"):
        _append_unique(out_cols, ("boards", "yboards", "sealed_amount", "breaks", "industry"))
    if pool_name == "margin":
        _append_unique(out_cols, ("financing_net_buy", "financing_buy", "financing_balance", "financing_net_5d"))
    if scope.get("marketType") in ("swap", "perpetual"):
        _append_unique(out_cols, ("funding_8h", "funding_annual", "oi"))
    if str(scope.get("market") or "").lower() == "crypto":
        _append_unique(out_cols, ("market_cap", "fdv"))
    if isinstance(group_by, str) and group_by.strip():
        _append_unique(out_cols, (group_by.strip(),))
    _append_unique(out_cols, extra_columns)
    for ex in script_extra.values():
        _append_unique(out_cols, list(ex.keys()))
    return out_cols


def clean_num(val: Any) -> Any:
    """Convert NumPy scalars to JSON-safe Python values, mapping NaN/Inf to None."""
    if isinstance(val, (np.bool_, bool)):
        return bool(val)
    if isinstance(val, (np.floating, float)):
        f = float(val)
        return None if (f != f or abs(f) == float("inf")) else round(f, 6)
    if isinstance(val, (np.integer, int)):
        return int(val)
    return val


def resolve_column_value(
    ctx: _EvalContext,
    col: str,
    idx: int,
    computed_extra: dict[str, np.ndarray],
    script_extra: dict[str, dict[str, Any]],
) -> Any:
    """Resolve one output cell value for instrument index ``idx``."""
    if col == "symbol":
        return ctx.symbols[idx]
    if col == "instrumentId":
        return ctx.instrument_ids[idx]
    if col == "name":
        return ctx.names[idx]
    if col == "venueId":
        return ctx.venues[idx]
    if col in ("industry", "sector"):
        return ctx.industries[idx] or None
    if col in computed_extra:
        return clean_num(computed_extra[col][idx])
    if col == "close":
        return clean_num(ctx.snapshots["last"][idx])
    if col in _ORDERFLOW_COLS:
        v = ctx.raw[col][idx, -1] if ctx.raw[col].shape[1] > 0 else np.nan
        return clean_num(v)
    metric_vec = ctx.metric_1d(col)
    if metric_vec is not None:
        return clean_num(metric_vec[idx])
    ex = script_extra.get(ctx.instrument_ids[idx])
    if ex and col in ex:
        return ex[col]
    return None


def _resolve_numeric_sort_vector(
    ctx: _EvalContext,
    sort_by: str,
    computed_extra: dict[str, np.ndarray],
) -> np.ndarray | None:
    if sort_by in computed_extra:
        return computed_extra[sort_by]
    if sort_by == "close":
        return ctx.snapshots["last"]
    if sort_by in _ORDERFLOW_COLS and ctx.raw[sort_by].shape[1] > 0:
        return ctx.raw[sort_by][:, -1]
    metric_vec = ctx.metric_1d(sort_by)
    if metric_vec is not None and metric_vec.dtype.kind in ("f", "i", "u"):
        return metric_vec
    return None


def _sort_matched_indices(
    ctx: _EvalContext,
    matched_indices: list[int],
    sort_by: str | None,
    sort_dir: str,
    computed_extra: dict[str, np.ndarray],
    script_extra: dict[str, dict[str, Any]],
) -> list[int]:
    if not sort_by:
        return matched_indices
    reverse = sort_dir != "asc"
    num_vec = _resolve_numeric_sort_vector(ctx, sort_by, computed_extra)
    if num_vec is not None:
        idx_arr = np.asarray(matched_indices, dtype=np.int64)
        vals = num_vec[idx_arr].astype(np.float64, copy=False)
        finite = np.isfinite(vals)
        fin_idx = idx_arr[finite]
        nan_idx = idx_arr[~finite]
        if len(fin_idx):
            fin_vals = vals[finite]
            order = np.argsort(-fin_vals if reverse else fin_vals, kind="mergesort")
            fin_idx = fin_idx[order]
        return fin_idx.tolist() + nan_idx.tolist()

    sample_vals = [resolve_column_value(ctx, sort_by, idx, computed_extra, script_extra) for idx in matched_indices[:64]]
    if any(isinstance(v, str) for v in sample_vals if v is not None):
        non_null = [idx for idx in matched_indices if resolve_column_value(ctx, sort_by, idx, computed_extra, script_extra) is not None]
        nulls = [idx for idx in matched_indices if resolve_column_value(ctx, sort_by, idx, computed_extra, script_extra) is None]
        non_null.sort(
            key=lambda idx: str(resolve_column_value(ctx, sort_by, idx, computed_extra, script_extra) or ""),
            reverse=reverse,
        )
        return non_null + nulls

    def _sort_key_idx(idx: int) -> tuple[bool, Any]:
        val = resolve_column_value(ctx, sort_by, idx, computed_extra, script_extra)
        if val is None:
            return (True, 0)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return (False, -val if reverse else val)
        if isinstance(val, str):
            return (False, val)
        return (False, 0)

    return sorted(matched_indices, key=_sort_key_idx)


def sort_and_materialize(
    ctx: _EvalContext,
    matched_indices: list[int],
    out_cols: list[str],
    sort_by: str | None,
    sort_dir: str,
    fmt: str,
    start: int,
    limit: int,
    computed_extra: dict[str, np.ndarray],
    script_extra: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Sort matched indices (NaN/None always last), slice page window, and materialize row dicts."""
    total_matches = len(matched_indices)
    if not total_matches:
        return [], 0
    ordered_indices = _sort_matched_indices(ctx, matched_indices, sort_by, sort_dir, computed_extra, script_extra)
    slice_indices = ordered_indices if fmt == "file" else ordered_indices[start : start + limit]
    rows_out = [
        {col: resolve_column_value(ctx, col, idx, computed_extra, script_extra) for col in out_cols}
        for idx in slice_indices
    ]
    return rows_out, total_matches


def paginate_rows_result(
    row_dicts: list[dict[str, Any]],
    out_cols: list[str],
    total_matches: int,
    scanned: int,
    elapsed_ms: float,
    condition_counts: list[int],
    group_by: Any,
    missing_history: dict[str, Any] | None,
    start: int,
    *,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Pack rows into the contract response while enforcing the 20,000-char ``fits()`` page budget."""
    page_rows: list[list[Any]] = []
    result: dict[str, Any] = {
        "columns": [{"name": c, "unit": None} for c in out_cols],
        "rows": page_rows,
        "total": total_matches,
        "scanned": scanned,
        "elapsedMs": elapsed_ms,
        "conditionCounts": condition_counts,
        "groupBy": group_by,
        "missingHistory": missing_history,
        "nextCursor": None,
    }
    if warnings:
        result["warnings"] = list(warnings)
    for item in row_dicts:
        page_rows.append([item.get(c) for c in out_cols])
        if not fits({**result, "nextCursor": str(start + len(page_rows))}):
            page_rows.pop()
            if not page_rows:
                raise MarketError("too_large", t("Screen row exceeds page size; narrow columns or use format='file'"))
            break
    end = start + len(page_rows)
    result["nextCursor"] = str(end) if end < total_matches else None
    return result


async def export_file_result(
    screener: Screener,
    row_dicts: list[dict[str, Any]],
    out_cols: list[str],
    scanned: int,
    elapsed_ms: float,
    condition_counts: list[int],
    missing_history: dict[str, Any] | None,
    *,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Export the full matched screener result table to Parquet via Market handoff."""

    def build_table() -> pa.Table:
        arrays: dict[str, pa.Array] = {}
        for col in out_cols:
            vals = [r.get(col) for r in row_dicts]
            if col in _STRING_EXPORT_COLS:
                arrays[col] = pa.array([None if v is None else str(v) for v in vals], type=pa.string())
            else:
                try:
                    arrays[col] = pa.array([None if v is None else float(v) for v in vals], type=pa.float64())
                except (ValueError, TypeError):
                    arrays[col] = pa.array([None if v is None else str(v) for v in vals], type=pa.string())
        return pa.table(arrays)

    tbl = await in_worker(build_table)
    ref = await screener.market.handoff.table(tbl, "screen")
    out: dict[str, Any] = {
        "file": {"path": ref["path"], "sha256": ref["sha256"], "bytes": ref["bytes"]},
        "columns": [{"name": c, "unit": None} for c in out_cols],
        "total": len(row_dicts),
        "scanned": scanned,
        "elapsedMs": elapsed_ms,
        "conditionCounts": condition_counts,
        "missingHistory": missing_history,
    }
    if warnings:
        out["warnings"] = list(warnings)
    return out
