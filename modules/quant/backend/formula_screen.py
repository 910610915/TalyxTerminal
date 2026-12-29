"""Read-only backend handler for batch formula screening and library correlation check.

Never creates Quant objects, never writes ``RunStore``, and never persists report
artifacts. Reuses frozen market data (or freezes on demand via ``FreezeService``)
and aligns published ``signal`` snapshots via ``signal_runs._align_library_version_to_panel``.
"""
from __future__ import annotations

import asyncio
import tempfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ..native import capabilities as CAP
from ..native import metrics as M
from ..native.signal_engine.batch_eval import (
    MAX_BATCH_FORMULAS,
    MAX_RESPONSE_CHARS,
    evaluate_formula_batch,
    fit_response_budget,
)
from ..native.signal_engine.evaluator import _format_bar_dates
from ..native.signal_engine.panel import (
    DEFAULT_ILLIQUID_PERCENTILE,
    DEFAULT_NEW_LISTING_DAYS,
    SignalPanel,
)
from .data_freeze import universe_request
from .run_data_plan import build_run_data_plan
from .signal_runs import (
    _align_library_version_to_panel,
    _load_freeze_panel,
    _market_rule_extras,
    hydrate_and_validate_signal_rules,
    require_signal_rules,
)

MAX_LIBRARY_COMPARE = 100
_ADJUSTMENTS = ("raw", "split", "split_dividend")
_PORTFOLIO_MODES = ("auto", "long_short", "long_only")


def _report_progress(call: Any, stage: str, progress: float) -> None:
    if call is not None and hasattr(call, "progress"):
        call.progress({"stage": stage, "progress": round(float(progress), 3)})


def _parse_formulas(args: dict[str, Any]) -> tuple[list[str], list[str] | None]:
    raw_formulas = args.get("formulas")
    if not isinstance(raw_formulas, list) or not raw_formulas:
        raise ContractError("invalid_input", t("Provide 1 to 200 formulas to evaluate."))
    if len(raw_formulas) > MAX_BATCH_FORMULAS:
        raise ContractError("invalid_input", t("Provide 1 to 200 formulas to evaluate."))

    raw_names = args.get("names")
    if raw_names is not None and (not isinstance(raw_names, list) or len(raw_names) != len(raw_formulas)):
        raise ContractError("invalid_input", t("Formula names must match the number of formulas."))

    formulas: list[str] = []
    parsed_names: list[str] = []
    has_inline_names = False
    for idx, item in enumerate(raw_formulas):
        if isinstance(item, str):
            formulas.append(item)
            parsed_names.append(str(raw_names[idx]) if raw_names is not None else "")
        elif isinstance(item, dict):
            expr = item.get("formula")
            formulas.append(expr if isinstance(expr, str) else "")
            inline = item.get("name")
            if inline is not None and str(inline).strip():
                has_inline_names = True
                parsed_names.append(str(inline))
            else:
                parsed_names.append(str(raw_names[idx]) if raw_names is not None else "")
        else:
            raise ContractError("invalid_input", t("Each formula entry must be a string or an object with a formula field."))

    names = parsed_names if (raw_names is not None or has_inline_names) else None
    return formulas, names


def _collect_batch_extras(
    formulas: list[str],
    data_cfg: dict[str, Any],
    neutralize: str,
    *,
    opts: dict[str, Any] | None = None,
    members: list[Any] | None = None,
) -> list[str]:
    extras = set(data_cfg.get("extras") or [])
    for expr in formulas:
        probe = {"mode": "formula", "formula": expr, "neutralize": neutralize, "data": data_cfg}
        extras.update(CAP.required_signal_extras(probe))
    if not formulas and neutralize != "none":
        extras.update(CAP.required_signal_extras({"mode": "formula", "formula": "", "neutralize": neutralize, "data": data_cfg}))
    if opts is not None:
        run_probe = {
            "includeFunding": opts.get("include_funding", True),
            "includeStampDuty": opts.get("include_stamp_duty", True),
            "enforcePriceLimits": opts.get("enforce_price_limits", True),
            "filters": {"excludeSt": opts.get("exclude_st", True)},
        }
        extras.update(_market_rule_extras(data_cfg, run_probe, members=members))
    if data_cfg.get("rawFinancials"):
        extras.add("financials")
    if data_cfg.get("universe") == "code":
        extras.update(("shares", "st", "fx", "corporate_actions"))
    if data_cfg.get("derivedSeries"):
        extras.add("derived_value")
    return sorted(extras)


def _requested_formula_metrics(formulas: list[str], data_cfg: dict[str, Any]) -> list[str] | None:
    from ..native.fundamentals import STANDARD_FINANCIAL_SET

    used: set[str] = set()
    for expr in formulas:
        for fld in CAP.detect_formula_fields(expr):
            if fld in STANDARD_FINANCIAL_SET or fld.startswith("raw_fin."):
                used.add(fld)
    for spec in data_cfg.get("rawFinancials") or ():
        if isinstance(spec, dict) and spec.get("alias"):
            used.add(f"raw_fin.{str(spec['alias']).strip()}")
    return sorted(used) if used else None


def _pick(args: dict[str, Any], run_cfg: dict[str, Any], key: str, default: Any, *, alias: str | None = None) -> Any:
    if key in args and args[key] is not None:
        return args[key]
    if alias and alias in args and args[alias] is not None:
        return args[alias]
    if key in run_cfg and run_cfg[key] is not None:
        return run_cfg[key]
    if alias and alias in run_cfg and run_cfg[alias] is not None:
        return run_cfg[alias]
    return default


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _resolve_eval_options(args: dict[str, Any]) -> dict[str, Any]:
    data_cfg = _as_dict(args.get("data"))
    run_cfg = _as_dict(args.get("run"))
    raw_filters = args.get("filters")
    filters = _as_dict(raw_filters if isinstance(raw_filters, dict) else run_cfg.get("filters"))

    adjustment = str(args.get("adjustment") or data_cfg.get("adjustment") or "split_dividend")
    if adjustment not in _ADJUSTMENTS:
        raise ContractError("invalid_input", t("Unknown price adjustment."))
    portfolio_mode = str(_pick(args, run_cfg, "portfolioMode", "auto"))
    if portfolio_mode not in _PORTFOLIO_MODES:
        raise ContractError("invalid_input", t("Unsupported portfolioMode: {mode}", mode=portfolio_mode))

    return {
        "adjustment": adjustment,
        "holding": int(_pick(args, run_cfg, "holding", 5)),
        "delay": int(_pick(args, run_cfg, "delay", 1)),
        "return_clock": str(_pick(args, run_cfg, "returnClock", "close_to_close")),
        "n_groups": int(_pick(args, run_cfg, "nGroups", 5, alias="groups")),
        "cost_bps": float(_pick(args, run_cfg, "costBps", M.DEFAULT_TRADE_BPS)),
        "borrow_pct": float(_pick(args, run_cfg, "borrowPct", M.DEFAULT_BORROW_PCT)),
        "portfolio_mode": portfolio_mode,
        "include_funding": bool(_pick(args, run_cfg, "includeFunding", True)),
        "include_stamp_duty": bool(_pick(args, run_cfg, "includeStampDuty", True)),
        "enforce_price_limits": bool(_pick(args, run_cfg, "enforcePriceLimits", True)),
        "neutralize": str(_pick(args, run_cfg, "neutralize", "none")),
        "winsorize": _pick(args, run_cfg, "winsorize", None),
        "standardize": bool(_pick(args, run_cfg, "standardize", False)),
        "extremes": _pick(args, run_cfg, "extremes", None),
        "scale": _pick(args, run_cfg, "scale", None),
        "sort_by": str(_pick(args, run_cfg, "sortBy", "abs_icir")),
        "top_k": int(_pick(args, run_cfg, "topK", 50)),
        "correlation_threshold": float(_pick(args, run_cfg, "correlationThreshold", 0.7)),
        "include_pairwise_correlation": bool(_pick(args, run_cfg, "includePairwiseCorrelation", False)),
        "filter_halted": bool(filters.get("halted", True)),
        "exclude_st": bool(filters.get("excludeSt", True)),
        "new_listing_days": int(filters.get("newListingDays", DEFAULT_NEW_LISTING_DAYS)),
        "illiquid_percentile": float(filters.get("illiquidPercentile", DEFAULT_ILLIQUID_PERCENTILE)),
    }


async def _resolve_freeze_id(
    args: dict[str, Any],
    services: Any,
    call: Any,
    *,
    formulas: list[str],
    opts: dict[str, Any],
) -> tuple[str, list[dict[str, Any]]]:
    data_cfg = _as_dict(args.get("data"))
    freeze_id = args.get("freezeId") or data_cfg.get("freezeId")
    if freeze_id:
        if services.freeze_store.get(str(freeze_id)) is None:
            raise ContractError("not_found", t("Freeze {freeze_id} was not found.", freeze_id=str(freeze_id)))
        return str(freeze_id), []

    if not data_cfg:
        raise ContractError("invalid_input", t("Specify freezeId or data to evaluate formulas."))

    eff_data = dict(data_cfg)
    if args.get("filingDateMode") is not None:
        eff_data["filingDateMode"] = args["filingDateMode"]
    if args.get("rawFinancials") is not None:
        eff_data["rawFinancials"] = args["rawFinancials"]

    cache_only = bool(args.get("cacheOnly") or eff_data.get("cacheOnly"))
    plan = build_run_data_plan(
        data_cfg=eff_data,
        run_cfg=_as_dict(args.get("run")),
        object_kind="signal",
        resolved_source=args.get("resolvedSource") or args.get("source"),
        depth_conflict_resolution=args.get("depthConflictResolution"),
        cache_only=cache_only,
    )
    list_members: list[Any] | None = None
    if plan.list_id and getattr(services, "lists", None) is not None:
        try:
            list_members = services.lists.read(plan.list_id).get("members")
        except ContractError:
            list_members = None
    extras = _collect_batch_extras(formulas, eff_data, opts["neutralize"], opts=opts, members=list_members)
    precheck_warnings: list[dict[str, Any]] = []
    if getattr(services, "ctx", None) is not None and (not plan.cache_only or "liquidations" in extras):
        from . import market_precheck
        from .run_data_plan import resolve_universe_symbols

        precheck_data = {**eff_data, "extras": extras}
        precheck_syms = await resolve_universe_symbols(
            ctx=services.ctx,
            lists=getattr(services, "lists", None),
            symbols=plan.symbols,
            list_id=plan.list_id,
            index=plan.index,
            start=plan.start or "2020-01-01",
            end=plan.end,
            cache_only=bool(plan.index) or plan.cache_only,
        )
        liq_remote_syms: list[str] = []
        if "liquidations" in extras and precheck_syms:
            precheck_insts: list[dict[str, Any]] | None = None
            mock_actions = getattr(services.ctx, "actions", None)
            can_lookup = not isinstance(mock_actions, dict) or "market.instruments.get" in mock_actions
            if can_lookup:
                from . import market_inputs as M

                resolved_items = await M.symbol_items(services.ctx, precheck_syms)
                precheck_insts = [item["instrument"] for item in resolved_items if item.get("instrument")]
            liq_precheck = await market_precheck._precheck_liquidations_coverage(
                services.ctx,
                symbols=precheck_syms,
                instruments=precheck_insts or None,
                data_cfg=precheck_data,
                start=plan.start or "2020-01-01",
                end=plan.end,
                cache_only=plan.cache_only,
                out_remote_symbols=liq_remote_syms,
            )
            if isinstance(liq_precheck, dict) and liq_precheck.get("liquidationsWarning"):
                precheck_warnings.append({
                    "kind": "liquidations_partial_coverage",
                    "code": "liquidations_partial_coverage",
                    "message": str(liq_precheck["liquidationsWarning"]),
                })
        if not plan.cache_only and (precheck_syms or plan.index is not None):
            await market_precheck.precheck_market_fetch(
                services.ctx,
                symbols=precheck_syms,
                data_cfg=precheck_data,
                run_cfg=_as_dict(args.get("run")),
                object_kind="signal",
                start=plan.start or "2020-01-01",
                end=plan.end,
                interactive=False,
                cache_only=False,
                auto_fill_financials=False,
                liquidation_remote_symbols=liq_remote_syms or None,
            )
    fin_kwargs: dict[str, Any] = {}
    if plan.filing_date_mode != "strict":
        fin_kwargs["filing_date_mode"] = plan.filing_date_mode
    if plan.raw_financials:
        fin_kwargs["raw_financials"] = list(plan.raw_financials)
    res = await services.freeze.freeze_bars(
        **universe_request(eff_data),
        timeframe=plan.timeframe,
        start=plan.start or "2020-01-01",
        end=plan.end,
        signal={
            "filters": {
                "newListingDays": opts["new_listing_days"],
                "excludeSt": opts["exclude_st"],
            },
            "includeFunding": opts["include_funding"],
            "includeStampDuty": opts["include_stamp_duty"],
            "enforcePriceLimits": opts["enforce_price_limits"],
        },
        extras=extras,
        derived_series=list(plan.derived_series) or None,
        export=False,
        call=call,
        source=plan.source,
        replace_source=plan.replace_source,
        cache_only=plan.cache_only,
        **fin_kwargs,
    )
    return str(res["freezeId"]), precheck_warnings


def _resolve_library_targets(args: dict[str, Any], services: Any) -> tuple[list[tuple[str, bool]], bool]:
    raw_ids = args.get("compareLibraryVersionIds")
    explicit_ids: list[str] = []
    if raw_ids is not None:
        if not isinstance(raw_ids, list):
            raise ContractError("invalid_input", t("compareLibraryVersionIds must be a list of version IDs."))
        for raw_vid in raw_ids:
            vid = str(raw_vid).strip()
            if vid and vid not in explicit_ids:
                explicit_ids.append(vid)
    if len(explicit_ids) > MAX_LIBRARY_COMPARE:
        raise ContractError("invalid_input", t("At most 100 library snapshots can be compared at once."))

    targets: list[tuple[str, bool]] = [(vid, True) for vid in explicit_ids]
    seen = set(explicit_ids)
    truncated = False

    if bool(args.get("compareAllLibrarySignals", False)):
        store = services.library.store
        for item in store.list_items(kind="signal"):
            latest = store.get_version_by_item(item["itemId"])
            if latest is None:
                continue
            vid = str(latest["versionId"])
            if vid in seen:
                continue
            if len(targets) >= MAX_LIBRARY_COMPARE:
                truncated = True
                break
            seen.add(vid)
            targets.append((vid, False))

    return targets, truncated


def _load_library_signals(
    services: Any,
    panel: SignalPanel,
    targets: list[tuple[str, bool]],
) -> tuple[dict[str, np.ndarray], list[dict[str, str]]]:
    if not targets:
        return {}, []
    signals: dict[str, np.ndarray] = {}
    compared: list[dict[str, str]] = []
    for vid, is_explicit in targets:
        try:
            name, grid = _align_library_version_to_panel(services, vid, panel)
        except ContractError:
            if is_explicit:
                raise
            continue
        label = name
        if label in signals:
            ver = services.library.store.get_version(vid)
            suffix = f"v{ver['version']}" if ver and ver.get("version") is not None else vid[-6:]
            label = f"{name} ({suffix})"
        if label in signals:
            label = f"{name} ({vid[-6:]})"
        signals[label] = grid
        compared.append({"versionId": vid, "name": label})
    return signals, compared


def _locate_code_universe_source(args_dict: dict[str, Any], services: Any) -> tuple[Path | None, str | None]:
    """Find ``universe.py`` directory or inline selector code for ``universe == 'code'`` screening."""
    data_cfg = _as_dict(args_dict.get("data"))
    inline = data_cfg.get("code") or data_cfg.get("universeCode") or args_dict.get("universeCode")
    if isinstance(inline, str) and inline.strip():
        return None, inline

    dir_candidates: list[Any] = [
        args_dict.get("sourceDir"),
        data_cfg.get("sourceDir"),
        data_cfg.get("directory"),
        getattr(services, "source", None),
    ]
    object_id = args_dict.get("objectId") or data_cfg.get("objectId")
    obj_store = getattr(services, "store", None) or getattr(services, "object_store", None)
    if object_id and obj_store is not None:
        try:
            obj = obj_store.get(str(object_id))
            if isinstance(obj, dict) and obj.get("directory"):
                dir_candidates.append(obj["directory"])
        except ContractError:
            pass

    for cand in dir_candidates:
        if not cand:
            continue
        base = Path(cand)
        if (base / "universe.py").is_file():
            return base, None
        if (base / "source" / "universe.py").is_file():
            return base / "source", None
    return None, None


@contextmanager
def _code_universe_membership_root(
    freeze_id: str,
    args_dict: dict[str, Any],
    services: Any,
    *,
    extra_overrides: dict[str, Any] | None = None,
):
    """Yield a directory containing ``membership.npz`` for ``byCode`` freezes (creating one transiently when needed)."""
    from . import code_universe

    manifest = services.freeze_store.get(freeze_id)
    by_code = bool(isinstance(manifest, dict) and ((manifest.get("meta") or {}).get("requested") or {}).get("byCode"))
    if not by_code:
        yield getattr(services, "root", None)
        return

    existing_root = getattr(services, "root", None)
    if existing_root is not None and (Path(existing_root) / "membership.npz").is_file():
        yield Path(existing_root)
        return

    source_dir, inline_code = _locate_code_universe_source(args_dict, services)
    if source_dir is None and inline_code is None:
        raise ContractError(
            "invalid_input",
            t("Code-selected universe requires universe.py or data.code defining select_universe(as_of, candidates[, facts])."),
        )

    with tempfile.TemporaryDirectory(prefix="talyx-fscreen-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        if source_dir is None:
            src_root = tmp_root / "source"
            src_root.mkdir(parents=True, exist_ok=True)
            (src_root / code_universe.ENTRY).write_text(str(inline_code), encoding="utf-8")
        else:
            src_root = source_dir
        inputs = SimpleNamespace(source=src_root, root=tmp_root, freeze_store=services.freeze_store)
        synthetic_run = {
            "freezeId": freeze_id,
            "settings": {
                "run": _as_dict(args_dict.get("run")),
                "params": _as_dict(args_dict.get("params")),
            },
        }
        code_universe.compute(inputs, synthetic_run, extra_overrides=extra_overrides)
        yield tmp_root


async def handle_evaluate_formulas(args: dict[str, Any], services: Any, call: Any) -> dict[str, Any]:
    """Read-only batch formula evaluation and library correlation screening."""
    args_dict = args if isinstance(args, dict) else {}
    formulas, names = _parse_formulas(args_dict)
    opts = _resolve_eval_options(args_dict)

    _report_progress(call, "fetching_bars", 0.1)
    freeze_id, precheck_warnings = await _resolve_freeze_id(args_dict, services, call, formulas=formulas, opts=opts)

    rule_run_cfg = {
        "includeFunding": opts["include_funding"],
        "includeStampDuty": opts["include_stamp_duty"],
        "enforcePriceLimits": opts["enforce_price_limits"],
        "filters": {"excludeSt": opts["exclude_st"]},
    }
    cache_only = bool(args_dict.get("cacheOnly") or _as_dict(args_dict.get("data")).get("cacheOnly"))
    hydrated_extras = await hydrate_and_validate_signal_rules(
        freeze_id,
        rule_run_cfg,
        services,
        cache_only=cache_only,
    )

    _report_progress(call, "loading_panel", 0.35)
    req_metrics = _requested_formula_metrics(formulas, _as_dict(args_dict.get("data")))

    def _load_with_membership() -> SignalPanel:
        with _code_universe_membership_root(
            freeze_id,
            args_dict,
            services,
            extra_overrides=hydrated_extras,
        ) as mem_root:
            return _load_freeze_panel(
                services,
                freeze_id,
                adjustment=opts["adjustment"],
                membership_root=mem_root,
                requested_metrics=req_metrics,
                extra_overrides=hydrated_extras,
            )

    panel = await asyncio.to_thread(_load_with_membership)
    require_signal_rules(panel, rule_run_cfg)

    targets, library_truncated = _resolve_library_targets(args_dict, services)
    library_signals: dict[str, np.ndarray] = {}
    library_compared: list[dict[str, str]] = []
    if targets:
        _report_progress(call, "aligning_library", 0.5)
        library_signals, library_compared = await asyncio.to_thread(
            _load_library_signals, services, panel, targets,
        )

    _report_progress(call, "evaluating", 0.65)
    try:
        batch = await asyncio.to_thread(
            evaluate_formula_batch,
            panel,
            formulas,
            names=names,
            holding=opts["holding"],
            delay=opts["delay"],
            return_clock=opts["return_clock"],
            n_groups=opts["n_groups"],
            cost_bps=opts["cost_bps"],
            borrow_pct=opts["borrow_pct"],
            portfolio_mode=opts["portfolio_mode"],
            include_funding=opts["include_funding"],
            include_stamp_duty=opts["include_stamp_duty"],
            enforce_price_limits=opts["enforce_price_limits"],
            neutralize=opts["neutralize"],
            winsorize=opts["winsorize"],
            standardize=opts["standardize"],
            sort_by=opts["sort_by"],
            top_k=opts["top_k"],
            library_signals=library_signals or None,
            correlation_threshold=opts["correlation_threshold"],
            include_pairwise_correlation=opts["include_pairwise_correlation"],
            extremes=opts["extremes"],
            scale=opts["scale"],
            filter_halted=opts["filter_halted"],
            exclude_st=opts["exclude_st"],
            new_listing_days=opts["new_listing_days"],
            illiquid_percentile=opts["illiquid_percentile"],
        )
    except ValueError as exc:
        raise ContractError("invalid_input", str(exc)) from exc

    dates_iso = _format_bar_dates(panel)
    warnings_out: list[dict[str, Any]] = []
    seen_codes: set[str] = set()
    for raw_w in (*(panel.info.get("warnings") or ()), *precheck_warnings):
        if isinstance(raw_w, dict) and raw_w.get("message"):
            w_code = str(raw_w.get("code") or raw_w.get("kind") or "")
            if w_code and w_code in seen_codes:
                continue
            if w_code:
                seen_codes.add(w_code)
            warnings_out.append({
                "kind": w_code or "freeze_warning",
                **({} if not w_code else {"code": w_code}),
                **{k: v for k, v in raw_w.items() if k not in ("kind", "code")},
            })
    _report_progress(call, "completed", 1.0)
    payload = {
        "freezeId": freeze_id,
        "symbols": len(panel.columns),
        "bars": len(panel.labels),
        "start": dates_iso[0] if dates_iso else None,
        "end": dates_iso[-1] if dates_iso else None,
        **batch,
        "libraryCompared": library_compared,
        "libraryComparedCount": len(library_compared),
        "libraryTruncated": library_truncated,
        **({"warnings": warnings_out} if warnings_out else {}),
        **({"fundamentalsMeta": panel.fundamentals_meta} if panel.fundamentals_meta else {}),
    }
    return fit_response_budget(payload, MAX_RESPONSE_CHARS)
