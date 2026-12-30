"""Full-market Screener Engine orchestrator.

Coordinates the 4-stage pipeline under ``screener_parts/``:
1. Presets & Scope resolution (``presets``, ``scope``)
2. Local bars, financials & multi-layer snapshot building (``bar_loader``, ``snapshots``)
3. Vectorized AST formula evaluation or isolated Python script execution (``ast_eval``, ``worker_pool``)
4. Sorting, grouping, row/table formatting, cursor pagination, and Parquet export (``output``)
"""

from __future__ import annotations

import os
import threading
import time
from datetime import date
from typing import Any

import duckdb
import numpy as np
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t

from .common import NS, now_ns
from .financials_norm import local_day_end_ns, market_timezone
from .public_identity import instant, offset
from .routing import in_worker
from .screener_formula import (
    INDICATOR_FUNCS,
    LIVE_QUOTE_ONLY_FIELDS,
    OFFICIAL_PRESETS,
    PRESETS,
    PRESETS_BY_ID,
    PRICE_FIELDS,
    SCRIPT_SIGNATURE_HINT,
    SERIES_FIELDS,
    SNAPSHOT_ONLY_FIELDS,
    STANDARD_FINANCIAL_SET,
    _eval_formula_ast,
    _EvalContext,
    _FormulaRequirements,
    _looks_like_text_field,
    _record_asset_class,
    _sql_quote_path,
    _to_bool_mask,
    analyze_formula,
    condition_to_formula,
    conditions_to_formula,
)
from .screener_parts.output import (
    CompiledScreen,
    compile_screen_request,
    evaluate_formula_screen,
    export_file_result,
    hydrate_missing_ratios_post_filter,
    paginate_rows_result,
    select_output_columns,
    sort_and_materialize,
)
from .screener_parts.output import (
    clean_num as _clean_num,
)
from .screener_parts.presets import localize_presets
from .screener_parts.scope import (
    _TOKENIZED_EQUITY_CLASSES,
    AUTO_FILL_MAX_SECONDS,
    board_snapshot_error,
    check_missing_history,
    check_snapshot_failure,
    fetch_live_snapshot,
    resolve_scope,
)
from .screener_parts.snapshots import (
    _ST_NAME_RE,
    apply_factors,
    build_snapshots,
    file_sig,
    load_bars_duckdb,
    load_columnar_data,
    load_financials_duckdb,
    load_intraday_bars,
    select_daily_files,
    stitch_live_quotes,
)
from .screener_parts.worker_pool import (
    DEFAULT_SCRIPT_TIMEOUT_SECONDS,
    ROOT,
    ScreenerWorkerPool,
    run_script_worker,
)
from .screens import parse_script_header

_DEFAULT_PROJ_COLS = frozenset({"open", "high", "low", "close", "volume", "turnover"})
_BarPack = tuple[dict[str, np.ndarray], dict[str, np.ndarray], np.ndarray, np.ndarray, np.ndarray]


class Screener:
    """Full-market Screener service backing ``market.screen`` and the Market board Screener page."""

    def __init__(self, market):
        self.market = market
        self.tmp_root = market.root / "tmp" / "screener"
        self.worker = ScreenerWorkerPool(self.tmp_root)
        # Thread-safe runtime & columnar caches (invalidated strictly on identity.revision / Parquet stat).
        self._cache_lock = threading.Lock()
        self._pool_snapshots: dict[str, list[dict[str, Any]]] = {}
        self._margin_snapshots: dict[str, dict[str, Any]] = {}
        self._scope_cache: dict[tuple[Any, ...], tuple[list[dict[str, Any]], list[str], list[str], list[str], list[str], list[str], list[str]]] = {}
        self._bar_cache: dict[tuple[Any, ...], _BarPack] = {}
        self._fin_cache: dict[tuple[Any, ...], dict[str, np.ndarray]] = {}
        self._duck_lock = threading.Lock()
        self._duck = duckdb.connect(":memory:")
        self._duck.execute(f"PRAGMA threads={max(1, min(os.cpu_count() or 4, 8))}")
        self._duck.execute("SET memory_limit='1GB'")

    async def close(self) -> None:
        await self.worker.close()
        with self._duck_lock:
            self._duck.close()

    def set_pool_snapshot(self, pool_name: str, rows: list[dict[str, Any]]) -> None:
        """Store latest parsed Eastmoney pool snapshot (limit_up / broken / limit_down / yesterday_limit_up)."""
        snapshot = [dict(r) for r in rows]
        with self._cache_lock:
            self._pool_snapshots[pool_name] = snapshot

    def set_margin_snapshot(self, rows: list[dict[str, Any]]) -> None:
        """Store latest parsed margin snapshot keyed by code/instrumentId."""
        snapshot = {
            str(r.get("instrumentId") or r.get("code") or ""): dict(r)
            for r in rows
            if r.get("instrumentId") or r.get("code")
        }
        with self._cache_lock:
            self._margin_snapshots = snapshot

    def presets(self) -> list[dict[str, Any]]:
        return localize_presets()

    # ── Stage 1: Scope & missing history delegation ──────────────────────────

    async def _resolve_scope(self, scope: dict[str, Any], workspace: str | None) -> list[dict[str, Any]]:
        return await resolve_scope(self, scope, workspace)

    async def _check_missing_history(
        self, records: list[dict[str, Any]], lookback_days: int, timeframe: str,
        as_of_ns: int, *, fill: str, workspace_id: str | None,
    ) -> dict[str, Any] | None:
        return await check_missing_history(
            self, records, lookback_days, timeframe, as_of_ns, fill=fill, workspace_id=workspace_id,
        )

    @staticmethod
    def _board_snapshot_error(board: Any, scope: dict[str, Any], pool_name: str | None) -> str | None:
        return board_snapshot_error(board, scope, pool_name)

    # ── Stage 2: Columnar data, bars, financials & snapshots delegation ──────

    def _load_columnar_data(
        self, records: list[dict[str, Any]], *, lookback_bars: int, as_of_ns: int,
        timeframe: str = "1d", needs_history: bool, needs_orderflow: bool, needs_poc: bool,
        needed_bar_cols: frozenset[str] | None = None, financial_metrics: set[str],
        pool_name: str | None = None, live_quotes: dict[str, dict[str, Any]] | None = None,
        is_historical: bool = False, pit_mode: str | None = None,
        as_of_by_idx: list[int] | None = None,
    ) -> _EvalContext:
        return load_columnar_data(
            self, records, lookback_bars=lookback_bars, as_of_ns=as_of_ns, timeframe=timeframe,
            needs_history=needs_history, needs_orderflow=needs_orderflow, needs_poc=needs_poc,
            needed_bar_cols=needed_bar_cols, financial_metrics=financial_metrics,
            pool_name=pool_name, live_quotes=live_quotes, is_historical=is_historical, pit_mode=pit_mode,
            as_of_by_idx=as_of_by_idx,
        )

    def _select_daily_files(self, as_of_ns: int, lookback_bars: int) -> list[str]:
        return select_daily_files(self.market.merged.daily_dir, as_of_ns, lookback_bars)

    def _file_sig(self, paths: list[str]) -> tuple[tuple[str, int, int], ...]:
        return file_sig(self.market.merged.factors_path, paths)

    def _load_intraday_bars(
        self, records: list[dict[str, Any]], inst_ids: list[str], id_to_idx: dict[str, int],
        adj_modes: list[str], timeframe: str, lookback_bars: int, as_of_ns: int, needs_orderflow: bool,
        *, as_of_by_idx: list[int] | None = None,
    ) -> _BarPack:
        return load_intraday_bars(
            self, records, inst_ids, id_to_idx, adj_modes, timeframe, lookback_bars, as_of_ns, needs_orderflow,
            as_of_by_idx=as_of_by_idx,
        )

    def _load_bars_duckdb(
        self, daily_files: list[str], inst_ids: list[str], id_to_idx: dict[str, int],
        adj_modes: list[str], lookback_bars: int, as_of_ns: int, needs_orderflow: bool,
        needs_poc: bool = False, proj_cols: frozenset[str] = _DEFAULT_PROJ_COLS,
        *, as_of_by_idx: list[int] | None = None,
    ) -> _BarPack:
        return load_bars_duckdb(
            self, daily_files, inst_ids, id_to_idx, adj_modes, lookback_bars,
            as_of_ns, needs_orderflow, needs_poc, proj_cols, as_of_by_idx=as_of_by_idx,
        )

    def _apply_factors(
        self, raw_cols: dict[str, np.ndarray], t_arr: np.ndarray, row_inst: np.ndarray,
        change_idx: np.ndarray, run_ends: np.ndarray, run_insts: np.ndarray, run_lens: np.ndarray,
        max_len: int, inst_ids: list[str], id_to_idx: dict[str, int], adj_modes: list[str], as_of_ns: int,
        *, as_of_by_idx: list[int] | None = None,
    ) -> dict[str, np.ndarray]:
        return apply_factors(
            self.market.merged.factors_path, raw_cols, t_arr, row_inst, change_idx,
            run_ends, run_insts, run_lens, max_len, inst_ids, id_to_idx, adj_modes, as_of_ns,
            as_of_by_idx=as_of_by_idx,
        )

    def _stitch_live_quotes(
        self, records: list[dict[str, Any]], raw_cols: dict[str, np.ndarray], adj_cols: dict[str, np.ndarray],
        lengths: np.ndarray, last_times: np.ndarray, live_quotes: dict[str, dict[str, Any]],
    ) -> tuple[dict[str, np.ndarray], dict[str, np.ndarray], np.ndarray]:
        return stitch_live_quotes(records, raw_cols, adj_cols, lengths, last_times, live_quotes)

    def _load_financials_duckdb(
        self, records: list[dict[str, Any]], raw_close_1d: np.ndarray, requested_metrics: set[str], as_of_ns: int,
        *, pit_mode: str = "strict", allow_non_pit_shares: bool = False, as_of_by_idx: list[int] | None = None,
    ) -> dict[str, np.ndarray]:
        return load_financials_duckdb(
            self,
            records,
            raw_close_1d,
            requested_metrics,
            as_of_ns,
            pit_mode=pit_mode,
            allow_non_pit_shares=allow_non_pit_shares,
            as_of_by_idx=as_of_by_idx,
        )

    def _build_snapshots(
        self, records: list[dict[str, Any]], symbols: list[str], names: list[str],
        venues: list[str], industries: list[str], raw_cols: dict[str, np.ndarray],
        lengths: np.ndarray, pool_name: str | None, live_quotes: dict[str, dict[str, Any]] | None,
        *, is_historical: bool = False,
    ) -> tuple[dict[str, np.ndarray], dict[str, np.ndarray]]:
        return build_snapshots(
            self, records, symbols, names, venues, industries, raw_cols, lengths, pool_name, live_quotes,
            is_historical=is_historical,
        )

    # ── Stage 3 & 4: Script execution, file export, and run() orchestrator ───

    async def _run_script_worker(
        self, ctx: _EvalContext, script: str, *, adjusted: bool,
        requested_fields: set[str] | None = None, script_path: str | None, timeout: float,
    ) -> tuple[list[str], dict[str, dict[str, Any]]]:
        return await run_script_worker(
            self, ctx, script, adjusted=adjusted, requested_fields=requested_fields,
            script_path=script_path, timeout=timeout,
        )

    async def _export_file_result(
        self, row_dicts: list[dict[str, Any]], out_cols: list[str], scanned: int,
        elapsed_ms: float, condition_counts: list[int], missing_history: dict[str, Any] | None,
    ) -> dict[str, Any]:
        return await export_file_result(
            self, row_dicts, out_cols, scanned, elapsed_ms, condition_counts, missing_history,
        )

    def _load_request_spec(self, request: dict[str, Any], workspace_id: str | None) -> dict[str, Any]:
        preset_id = request.get("presetId")
        screen_id = request.get("screenId")
        if preset_id:
            if preset_id not in PRESETS_BY_ID:
                raise ContractError("not_found", t("Unknown preset {preset_id}", preset_id=preset_id))
            return PRESETS_BY_ID[preset_id]
        if screen_id:
            if not workspace_id:
                raise ContractError("invalid_input", t("screenId requires a workspace"))
            return self.market.screens.get(workspace_id, screen_id)
        return {}

    def _collect_live_quotes(self, request: dict[str, Any]) -> dict[str, dict[str, Any]]:
        live_quotes = dict(request.get("liveQuotes") or {})
        for feed in tuple(getattr(self.market.quotes, "feeds", {}).values()):
            if getattr(feed, "quote", None):
                fid = feed.instrument.get("instrumentId")
                if fid and fid not in live_quotes:
                    live_quotes[fid] = feed.quote
        return live_quotes

    async def _evaluate_screen(
        self, mode: str, compiled: CompiledScreen, ctx: _EvalContext,
        loaded_spec: dict[str, Any], request: dict[str, Any],
    ) -> tuple[list[int], list[int], dict[str, dict[str, Any]]]:
        if mode == "script":
            assert compiled.script is not None
            script_meta = parse_script_header(compiled.script)
            matched_ids, script_extra = await self._run_script_worker(
                ctx, compiled.script,
                adjusted=bool(script_meta.get("adjusted", True)),
                requested_fields=set(script_meta.get("fields") or ()),
                script_path=loaded_spec.get("scriptPath"),
                timeout=float(request.get("timeoutSeconds") or DEFAULT_SCRIPT_TIMEOUT_SECONDS),
            )
            matched_set = set(matched_ids)
            id_order = {iid: pos for pos, iid in enumerate(matched_ids)}
            matched_indices = sorted(
                [i for i, iid in enumerate(ctx.instrument_ids) if iid in matched_set],
                key=lambda i: id_order[ctx.instrument_ids[i]],
            )
            return matched_indices, [], script_extra

        assert compiled.tree is not None
        await hydrate_missing_ratios_post_filter(
            ctx, compiled.tree, compiled.cond_trees, extra_fields=compiled.extra_ratio_fields
        )
        matched_indices, condition_counts = await in_worker(
            evaluate_formula_screen, ctx, compiled.tree, compiled.cond_trees,
            extra_fields=compiled.extra_ratio_fields,
        )
        return matched_indices, condition_counts, {}

    async def _prepare_context(
        self, records: list[dict[str, Any]], compiled: CompiledScreen, scope: dict[str, Any],
        pool_name: str | None, live_quotes: dict[str, dict[str, Any]], *,
        timeframe: str, as_of_str: Any, as_of_ns: int, as_of_by_idx: list[int] | None = None,
        fill_mode: str, workspace_id: str | None, pit_mode: str | None = None,
    ) -> tuple[_EvalContext, dict[str, Any] | None]:
        snapshot_error: str | None = None
        snapshot_source_id: str | None = None
        if not compiled.needs_history and not as_of_str:
            records, snapshot_error, snapshot_source_id = await fetch_live_snapshot(
                self, scope, pool_name, records, live_quotes,
            )
            as_of_by_idx = None
        missing_history = (
            await self._check_missing_history(
                records, compiled.lookback_days, timeframe, as_of_ns, fill=fill_mode, workspace_id=workspace_id,
            )
            if compiled.needs_history and fill_mode in ("auto", "check")
            else None
        )
        ctx = await in_worker(
            self._load_columnar_data, records, lookback_bars=compiled.lookback_days, as_of_ns=as_of_ns,
            timeframe=timeframe, needs_history=compiled.needs_history, needs_orderflow=compiled.needs_orderflow,
            needs_poc=compiled.needs_poc, needed_bar_cols=compiled.needed_bar_cols,
            financial_metrics=compiled.fin_metrics, pool_name=pool_name,
            live_quotes=live_quotes, is_historical=bool(as_of_str), pit_mode=pit_mode,
            as_of_by_idx=as_of_by_idx,
        )
        check_snapshot_failure(self, ctx, pool_name, live_quotes, snapshot_error, snapshot_source_id)
        return ctx, missing_history

    @staticmethod
    def _resolve_as_of(
        as_of_str: str | None, scope: dict[str, Any], records: list[dict[str, Any]]
    ) -> tuple[int, list[int] | None]:
        """Resolve ``(scalar_as_of_ns, per_record_as_of_ns)``.

        For date-only ``YYYY-MM-DD`` screens spanning multiple markets (e.g. a US + CN watchlist),
        returns per-instrument exchange-local end-of-day cutoffs (``23:59:59.999999998`` local time)
        so CN after-hours filings on day D never leak under UTC cutoff.
        """
        if not as_of_str:
            return ((now_ns() // (60 * NS)) + 1) * (60 * NS) - 1, None
        text = str(as_of_str).strip()
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            try:
                day = date.fromisoformat(text)
            except ValueError:
                parsed_bad = instant(text, "24_7", inclusive_end=False)
                assert parsed_bad is not None
                return parsed_bad, None
            mkt = str(scope.get("market") or "").upper()
            if mkt in ("US", "CN", "HK", "TW"):
                return local_day_end_ns(day, market_timezone(mkt)) - 1, None
            if records:
                tz_cutoffs: dict[str, int] = {}
                per_rec: list[int] = []
                for rec in records:
                    v = "" if rec.get("identityVersion") == 1 else str(rec.get("venueId") or "").upper()
                    tz_name = market_timezone(v)
                    c_ns = tz_cutoffs.get(tz_name)
                    if c_ns is None:
                        c_ns = local_day_end_ns(day, tz_name) - 1
                        tz_cutoffs[tz_name] = c_ns
                    per_rec.append(c_ns)
                if len(tz_cutoffs) == 1:
                    return next(iter(tz_cutoffs.values())), None
                return max(tz_cutoffs.values()), per_rec
            return local_day_end_ns(day, "UTC") - 1, None
        parsed = instant(text, "24_7", inclusive_end=False)
        assert parsed is not None
        return parsed, None

    @staticmethod
    def _resolve_as_of_ns(as_of_str: str | None, scope: dict[str, Any], records: list[dict[str, Any]]) -> int:
        return Screener._resolve_as_of(as_of_str, scope, records)[0]

    async def run(self, request: dict[str, Any], workspace_id: str | None = None) -> dict[str, Any]:
        """Execute a conditions, formula, or Python script screen (backing ``market.screen``)."""
        t0 = time.perf_counter()
        mode = str(request.get("mode") or "formula")
        if mode not in ("conditions", "formula", "script"):
            raise ContractError("invalid_input", t("mode must be conditions, formula, or script"))

        loaded_spec = self._load_request_spec(request, workspace_id)
        scope = request.get("scope") or loaded_spec.get("scope") or {"kind": "market", "market": "CN"}
        timeframe = str(request.get("timeframe") or loaded_spec.get("timeframe") or "1d")
        as_of_str = request.get("asOf")
        fill_mode, fmt = str(request.get("fill") or "none"), str(request.get("format") or "rows")
        sort_by = request.get("sortBy") or loaded_spec.get("sortBy")
        sort_dir = str(request.get("sortDir") or loaded_spec.get("sortDir") or "desc").lower()
        group_by = request.get("groupBy") or loaded_spec.get("groupBy")
        extra_columns, live_quotes, pool_name = list(request.get("columns") or loaded_spec.get("columns") or []), self._collect_live_quotes(request), scope.get("pool")

        # Stage 1 & 2: resolve scope, compute PIT cutoff, compile requirements, and load columnar context
        records = await self._resolve_scope(scope, workspace_id)
        as_of_ns, as_of_by_idx = self._resolve_as_of(as_of_str, scope, records)
        compiled = compile_screen_request(request, loaded_spec, mode, extra_columns, sort_by)
        pit_mode = request.get("pitMode")
        ctx, missing_history = await self._prepare_context(
            records, compiled, scope, pool_name, live_quotes,
            timeframe=timeframe, as_of_str=as_of_str, as_of_ns=as_of_ns, as_of_by_idx=as_of_by_idx,
            fill_mode=fill_mode, workspace_id=workspace_id, pit_mode=pit_mode,
        )

        # Stage 3: evaluate screen rule & any computed extra columns
        matched_indices, condition_counts, script_extra = await self._evaluate_screen(
            mode, compiled, ctx, loaded_spec, request,
        )
        computed_extra: dict[str, np.ndarray] = {}
        if mode != "script" and compiled.extra_col_trees:
            for ec, et in compiled.extra_col_trees.items():
                computed_extra[ec] = np.asarray(await in_worker(_eval_formula_ast, et, ctx), dtype=np.float64)

        # Stage 4: sort, materialize, and emit rows or Parquet export
        out_cols = select_output_columns(
            needs_orderflow=compiled.needs_orderflow, needs_poc=compiled.needs_poc,
            fin_metrics=compiled.fin_metrics, live_quote_cols=compiled.live_quote_cols,
            pool_name=pool_name, scope=scope,
            extra_columns=extra_columns, script_extra=script_extra,
            group_by=group_by,
        )
        start, limit = offset(request), min(int(request.get("limit") or 100), 1000)
        row_dicts, total_matches = await in_worker(
            sort_and_materialize,
            ctx, matched_indices, out_cols, sort_by, sort_dir, fmt, start, limit, computed_extra, script_extra,
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        raw_warnings: Any = getattr(ctx, "_warnings", None)
        screen_warnings: list[str] | None = [str(w) for w in raw_warnings] if raw_warnings else None
        if fmt == "file":
            return await export_file_result(
                self,
                row_dicts,
                out_cols,
                ctx.n,
                elapsed_ms,
                condition_counts,
                missing_history,
                warnings=screen_warnings,
            )
        return paginate_rows_result(
            row_dicts,
            out_cols,
            total_matches,
            ctx.n,
            elapsed_ms,
            condition_counts,
            group_by,
            missing_history,
            start,
            warnings=screen_warnings,
        )


__all__ = [
    "AUTO_FILL_MAX_SECONDS", "DEFAULT_SCRIPT_TIMEOUT_SECONDS", "INDICATOR_FUNCS", "LIVE_QUOTE_ONLY_FIELDS",
    "OFFICIAL_PRESETS", "PRESETS", "PRESETS_BY_ID", "PRICE_FIELDS", "ROOT", "SCRIPT_SIGNATURE_HINT",
    "SERIES_FIELDS", "SNAPSHOT_ONLY_FIELDS", "STANDARD_FINANCIAL_SET", "Screener", "ScreenerWorkerPool", "_EvalContext",
    "_FormulaRequirements", "_ST_NAME_RE", "_TOKENIZED_EQUITY_CLASSES", "_clean_num", "_eval_formula_ast",
    "_looks_like_text_field", "_record_asset_class", "_sql_quote_path", "_to_bool_mask",
    "analyze_formula", "condition_to_formula", "conditions_to_formula",
]
