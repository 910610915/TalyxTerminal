"""Two-stage Market paid-source precheck and source-depth conflict resolution before run admission.

Stage 1 runs BEFORE ``RunController._admit()`` creates any ``qrun`` record:
- Delegates batch construction to ``run_data_plan.build_run_data_plan`` + ``required_market_specs``
  so precheck and data freeze request the exact same primary, perpetual ``mark``/``funding_rate``,
  magnifier/tick, derivative, benchmark, and ``^IRX`` series (including ``data.index`` members).
- If any usage-billed source is needed, raises ``ContractError("payment_required")`` (HTTP 402)
  with 0 run records created and a single merged ``Remedy`` targeting ``market.fetch_confirm``
  (strictly conforming to Market's view props schema with canonical ``paidSources: list[str]``).
- If a preferred source starts later than the requested start while a free source is deeper,
  surfaces a structured conflict for interactive UI callers (shrink start vs switch to deeper free source),
  or records a neutral metadata note + resolved deeper ``sourceId`` for headless/AI callers.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from .materials import plain
from .run_data_plan import (
    build_liquidations_estimate_request,
    build_run_data_plan,
    required_market_specs,
    resolve_plan_symbols,
)
from .run_store import resolve_until_intent

FINANCIALS_PRECHECK_MAX_SECONDS = 60.0


def _is_financial_request(req: dict[str, Any]) -> bool:
    for spec in req.get("data") or ():
        if isinstance(spec, dict) and spec.get("kind") in ("financials", "shares"):
            return True
    return False


def _index_spec_of(data_cfg: dict[str, Any]) -> dict[str, Any] | None:
    if not any(data_cfg.get(k) for k in ("symbols", "list", "listId", "index", "universe", "candidates")):
        return None
    from .data_freeze import normalize_index_spec, universe_request

    return normalize_index_spec(universe_request(data_cfg)["index"])


def _raise_financials_fill_too_large(
    fin_requests: list[dict[str, Any]],
    *,
    financial_seconds: float,
    symbol_count: int | None = None,
) -> None:
    if symbol_count is None:
        symbol_set: set[str] = set()
        for req in fin_requests:
            for sym in req.get("symbols") or ():
                if sym:
                    symbol_set.add(str(sym))
        count = len(symbol_set)
    else:
        count = int(symbol_count)
    raise ContractError(
        "fill_too_large",
        t(
            "Downloading missing financial data for {count} symbols would take about {seconds} s (limit 60 s). "
            "Confirm to download in the background and automatically start the run when finished.",
            count=count,
            seconds=round(financial_seconds, 1),
        ),
        details={
            "code": "financials_fill_too_large",
            "estimatedSeconds": round(financial_seconds, 1),
            "limitSeconds": FINANCIALS_PRECHECK_MAX_SECONDS,
            "symbolCount": count,
            "financialRequests": fin_requests,
        },
        execution="not_started",
        effects="none",
    )


async def run_auto_fill_financials(
    ctx: Any,
    financial_requests: list[dict[str, Any]],
    *,
    call: Any = None,
) -> None:
    """Download missing financial/shares data via visible Market background job(s) before freezing.

    Uses ``market.fetch(billing="free")`` through ``run_task`` so the job appears in
    Market > Data > Jobs, propagates cancellation cleanly, and preserves already-fetched
    symbols on disk for instant resume.
    """
    if not financial_requests or ctx is None or not hasattr(ctx, "call"):
        return
    from .materials import run_task

    mock_actions = getattr(ctx, "actions", None)
    if isinstance(mock_actions, dict) and "market.fetch" not in mock_actions:
        return

    total_batches = len(financial_requests)
    for idx, req in enumerate(financial_requests):
        payload = {**req, "billing": "free"}
        if call is not None and hasattr(call, "progress"):
            call.progress({"stage": "fetching_financials", "done": idx, "total": total_batches})

        def _report(value: Any, batch_idx: int = idx) -> None:
            if call is not None and hasattr(call, "progress") and isinstance(value, dict):
                call.progress({**value, "stage": "fetching_financials", "batch": batch_idx + 1, "batches": total_batches})

        result = await run_task(ctx, "market.fetch", payload, _report)
        if isinstance(result, dict):
            state = result.get("state")
            if state == "cancelled":
                raise asyncio.CancelledError
            if state == "interrupted":
                raise ContractError(
                    "interrupted",
                    t("Market financial data download was interrupted."),
                    {"jobId": result.get("jobId")},
                    execution="failed",
                )
            failures = result.get("failures") or []
            if state == "failed" or (state is not None and state != "completed") or (state != "completed" and failures):
                code = "unavailable"
                first_msg = ""
                if isinstance(failures, list) and failures:
                    first = failures[0]
                    if isinstance(first, dict):
                        raw_prob = first.get("problem")
                        prob: dict[str, Any] = raw_prob if isinstance(raw_prob, dict) else first
                        cand_code = str(prob.get("code") or first.get("code") or "").strip()
                        if cand_code:
                            code = cand_code
                        first_msg = str(
                            prob.get("message") or first.get("message") or first.get("reason") or ""
                        ).strip()
                msg = (
                    t("Market financial data download failed: {reason}", reason=first_msg)
                    if first_msg
                    else t("Market financial data download failed.")
                )
                raise ContractError(
                    code,
                    msg,
                    {"jobId": result.get("jobId"), "state": state, "failures": failures},
                    execution="failed",
                )


def _collect_batch_requests(
    *,
    symbols: list[str],
    data_cfg: dict[str, Any],
    run_cfg: dict[str, Any],
    object_kind: str,
    start: str,
    end: str | None,
    verify_tick_kind: str | None = None,
    instruments: list[dict[str, Any]] | None = None,
    fx_symbols: list[str] | None = None,
    cache_only: bool | None = None,
    liquidation_remote_symbols: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Build merged batch request(s) for ``market.estimate_fetch`` via ``ResolvedRunDataPlan``."""
    plan = build_run_data_plan(
        data_cfg=data_cfg,
        run_cfg=run_cfg,
        object_kind=object_kind,
        symbols=symbols,
        start=start,
        end=end,
        instruments=instruments,
        fx_symbols=fx_symbols,
        cache_only=cache_only,
    )
    return required_market_specs(
        plan,
        verify_tick_kind=verify_tick_kind,
        liquidation_remote_symbols=liquidation_remote_symbols,
    )


async def _resolve_precheck_fx_symbols(
    ctx: Any,
    currencies: tuple[str, ...],
) -> list[str]:
    """Resolve existing Market FX symbols for multi-currency precheck without probing nonexistent tickers."""
    if not currencies or ctx is None or not hasattr(ctx, "call"):
        return []
    mock_actions = getattr(ctx, "actions", None)
    if isinstance(mock_actions, dict) and "market.instruments.get" not in mock_actions:
        return []
    from . import market_inputs as M
    from .run_data_plan import fx_pair_candidates

    candidates_by_ccy = {ccy: fx_pair_candidates(ccy) for ccy in currencies}
    all_candidates = list(dict.fromkeys(sym for cands in candidates_by_ccy.values() for sym in cands))
    if not all_candidates:
        return []
    try:
        matches = await M.lookup(ctx, "symbols", all_candidates)
    except ContractError:
        return []
    found_by_sym = {
        sym: match["instrument"]["instrumentId"]
        for sym, match in zip(all_candidates, matches, strict=True)
        if isinstance(match, dict) and match.get("status") == "ok" and isinstance(match.get("instrument"), dict)
    }
    resolved: list[str] = []
    for ccy in currencies:
        for cand in candidates_by_ccy[ccy]:
            if cand in found_by_sym:
                resolved.append(cand)
                break
    return resolved


def _normalize_paid_source_id(entry: Any) -> str:
    """Extract a canonical source ID string from Market's ``paidSources`` entry."""
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, dict):
        return str(entry.get("sourceId") or entry.get("id") or entry.get("title") or "").strip()
    return ""


def _extract_deeper_source(conflicts: list[dict[str, Any]]) -> str | None:
    """Return a single unambiguous deeper free ``sourceId`` reported by Market's depth conflicts, if any."""
    found: list[str] = []
    for item in conflicts:
        if not isinstance(item, dict):
            continue
        deeper = item.get("deeperSource")
        sid = deeper.get("sourceId") if isinstance(deeper, dict) else item.get("deeperSourceId")
        if not sid:
            for opt in item.get("options") or ():
                if isinstance(opt, dict) and opt.get("id") in ("use_deeper_free", "use_deeper_free_source") and opt.get("sourceId"):
                    sid = opt["sourceId"]
                    break
        if isinstance(sid, str) and sid.strip() and sid.strip() not in found:
            found.append(sid.strip())
    return found[0] if len(found) == 1 else None


def _build_fetch_confirm_props(
    paid_requests: list[dict[str, Any]],
    free_requests: list[dict[str, Any]],
    paid_sources: list[str],
) -> dict[str, Any]:
    """Build props strictly conforming to ``market.fetch_confirm`` view schema (additionalProperties: false)."""
    props: dict[str, Any] = {}
    if len(paid_requests) == 1:
        props["request"] = paid_requests[0]
    else:
        props["requests"] = paid_requests
    if free_requests:
        props["freeRequests"] = free_requests
    if paid_sources:
        props["paidSources"] = [str(s) for s in paid_sources]
    props["title"] = t("Confirm paid market data fetch")
    return props


def _raise_payment_required(
    paid_requests: list[dict[str, Any]],
    free_requests: list[dict[str, Any]],
    paid_sources: list[str],
    *,
    total_bytes: int,
    total_seconds: float,
) -> None:
    canonical_sources = [str(s) for s in paid_sources if str(s).strip()]
    paid_batches = [{**req, "billing": "paid"} for req in paid_requests]
    multi_batch = len(paid_batches) > 1
    props = _build_fetch_confirm_props(paid_batches, free_requests, canonical_sources)
    remedy = {
        "label": t("Confirm and fetch paid market data"),
        "action": "market.fetch",
        "input": paid_batches[0],
        "view": "market.fetch_confirm",
        "props": props,
    }
    source_names = ", ".join(canonical_sources) or t("usage-billed source")
    details: dict[str, Any] = {
        "code": "payment_required",
        "remedy": remedy,
        "paidSources": canonical_sources,
        "requests": paid_batches,
        "paidRequests": paid_batches,
        "freeRequests": free_requests,
        "batchCount": len(paid_batches),
        "requiresBatchAuthorization": multi_batch,
        "estimatedBytes": total_bytes,
        "estimatedSeconds": total_seconds,
    }
    if multi_batch:
        details["batchNote"] = t(
            "Multiple paid data batches ({count}) are required; authorize each request in paidRequests sequentially before rerunning.",
            count=len(paid_batches),
        )
        message = t(
            "This run requires {count} paid market data batches from {sources}. "
            "Authorize each batch in paidRequests sequentially before starting the run.",
            count=len(paid_batches),
            sources=source_names,
        )
    else:
        message = t(
            "This run requires market data from a usage-billed source ({sources}). "
            "Confirm the batch fetch before starting the run.",
            sources=source_names,
        )
    raise ContractError(
        "payment_required",
        message,
        details=details,
        execution="not_started",
        effects="none",
    )


def _handle_depth_conflicts(conflicts: list[dict[str, Any]], *, interactive: bool, resolution: Any) -> dict[str, Any]:
    if interactive and not resolution:
        choices = [
            {
                "id": "shrink_start_keep_preferred",
                "label": t("Shorten the start date to keep the preferred high-tier source"),
            },
            {
                "id": "use_deeper_free_source",
                "label": t("Switch to the deeper free source to cover the full date range"),
            },
        ]
        raise ContractError(
            "conflict",
            t(
                "Preferred market source starts later than the requested start date while a deeper free source covers the full window."
            ),
            details={"code": "source_depth_conflict", "conflicts": conflicts, "choices": choices},
            execution="not_started",
            effects="none",
        )
    resolved_source = _extract_deeper_source(conflicts) if resolution in (None, "", "use_deeper_free_source", "use_deeper_free") else None
    out: dict[str, Any] = {
        "paidRequired": False,
        "conflicts": conflicts,
        "checked": True,
        "depthConflictNote": t(
            "Preferred source had shallower history than requested; using deeper source coverage by default."
        ),
    }
    if resolved_source:
        out["resolvedSource"] = resolved_source
    return out


def _coverage_row_overlaps(
    row: dict[str, Any],
    kind: str,
    timeframe: Any,
    req_start_ns: int,
    req_end_ns: int,
) -> bool:
    from .data_freeze import _extract_coverage_bounds

    row_kind = row.get("data") or row.get("capability")
    expected_kinds = (kind, "ohlcv") if kind == "bars" else (kind,)
    if row_kind is not None and row_kind not in expected_kinds:
        return False
    if kind == "bars" and timeframe and row.get("timeframe") and row.get("timeframe") != timeframe:
        return False
    lo, hi = _extract_coverage_bounds(row)
    return lo is not None and hi is not None and hi >= req_start_ns and lo <= req_end_ns


async def _batch_has_local_overlap(
    ctx: Any,
    batch: list[str],
    *,
    kind: str,
    timeframe: Any,
    req_start_ns: int,
    req_end_ns: int,
) -> bool:
    from .data_freeze import _unpack_coverage_rows

    cursor: str | None = None
    while True:
        req: dict[str, Any] = {"symbols": batch, "data": kind, "limit": 500}
        if kind == "bars" and timeframe:
            req["timeframe"] = timeframe
        if cursor is not None:
            req["cursor"] = cursor
        page = plain(await ctx.call("market.read_coverage", req))
        for row in _unpack_coverage_rows(page):
            if _coverage_row_overlaps(row, kind, timeframe, req_start_ns, req_end_ns):
                return True
        cursor = page.get("nextCursor")
        if not cursor:
            return False


async def _check_local_cache_coverage(
    ctx: Any,
    batch_requests: list[dict[str, Any]],
    *,
    start: str,
    end: str | None,
) -> dict[str, Any]:
    """Verify local Market coverage when ``cache_only=True`` without invoking paid estimation or remote fetches."""
    mock_actions = getattr(ctx, "actions", None)
    if isinstance(mock_actions, dict) and "market.read_coverage" not in mock_actions:
        return {"paidRequired": False, "conflicts": [], "checked": True, "cacheOnly": True}
    primary_req = batch_requests[0]
    primary_syms = list(primary_req.get("symbols") or [])
    required_specs = [
        spec for spec in (primary_req.get("data") or [])
        if isinstance(spec, dict) and spec.get("kind") in ("bars", "quotes", "trades")
    ]
    if not primary_syms or not required_specs:
        return {"paidRequired": False, "conflicts": [], "checked": True, "cacheOnly": True}

    from . import market_inputs as M
    from .data_freeze import _now_utc_ns, _parse_coverage_request_bounds

    req_start_ns, req_end_ns, _ = _parse_coverage_request_bounds(start, end, now_limit_ns=_now_utc_ns())
    for spec in required_specs:
        kind = str(spec["kind"])
        tf = spec.get("timeframe")
        has_overlap = False
        for pos in range(0, len(primary_syms), M.COVERAGE_BATCH_SIZE):
            batch = primary_syms[pos:pos + M.COVERAGE_BATCH_SIZE]
            if await _batch_has_local_overlap(ctx, batch, kind=kind, timeframe=tf, req_start_ns=req_start_ns, req_end_ns=req_end_ns):
                has_overlap = True
                break
        if not has_overlap:
            raise ContractError(
                "no_data",
                t(
                    "Local cache has no stored {kind} covering {start} to {end} with cacheOnly enabled.",
                    kind=kind,
                    start=str(start)[:10],
                    end=str(end or "latest")[:10],
                ),
                details={
                    "code": "cache_only_no_data",
                    "cacheOnly": True,
                    "data": kind,
                    **({"timeframe": tf} if tf else {}),
                    "symbols": primary_syms,
                },
                execution="not_started",
                effects="none",
            )
    return {"paidRequired": False, "conflicts": [], "checked": True, "cacheOnly": True}


async def precheck_market_fetch(
    ctx: Any,
    *,
    symbols: list[str],
    data_cfg: dict[str, Any],
    run_cfg: dict[str, Any],
    object_kind: str,
    start: str | None,
    end: str | None = None,
    interactive: bool = True,
    verify_tick_kind: str | None = None,
    instruments: list[dict[str, Any]] | None = None,
    fx_symbols: list[str] | None = None,
    cache_only: bool = False,
    auto_fill_financials: bool = False,
    liquidation_remote_symbols: list[str] | None = None,
) -> dict[str, Any]:
    """Run Stage-1 local ``market.estimate_fetch(includeCost=False)`` across the entire batch."""
    index_spec = _index_spec_of(data_cfg)
    if (not symbols and index_spec is None) or ctx is None or not hasattr(ctx, "call"):
        return {"paidRequired": False, "conflicts": [], "checked": False}
    eff_start = start or "2020-01-01"
    eff_cache_only = bool(cache_only) or bool(data_cfg.get("cacheOnly"))
    if eff_cache_only and not symbols and index_spec is not None:
        raise ContractError(
            "no_data",
            t(
                "Local cache has no stored {kind} covering {start} to {end} with cacheOnly enabled.",
                kind="members",
                start=str(eff_start)[:10],
                end=str(end or "latest")[:10],
            ),
            details={"code": "cache_only_no_data", "cacheOnly": True, "data": "members"},
            execution="not_started",
            effects="none",
        )
    batch_requests = _collect_batch_requests(
        symbols=symbols, data_cfg=data_cfg, run_cfg=run_cfg, object_kind=object_kind,
        start=eff_start, end=end, verify_tick_kind=verify_tick_kind,
        instruments=instruments, fx_symbols=fx_symbols, cache_only=eff_cache_only,
        liquidation_remote_symbols=liquidation_remote_symbols,
    )
    if not batch_requests:
        return {"paidRequired": False, "conflicts": [], "checked": False}
    if eff_cache_only:
        return await _check_local_cache_coverage(ctx, batch_requests, start=eff_start, end=end)
    mock_actions = getattr(ctx, "actions", None)
    if isinstance(mock_actions, dict) and "market.estimate_fetch" not in mock_actions:
        return {"paidRequired": False, "conflicts": [], "checked": False}

    paid_requests: list[dict[str, Any]] = []
    free_requests: list[dict[str, Any]] = []
    financial_requests: list[dict[str, Any]] = []
    fin_symbol_set: set[str] = set()
    fin_index_counts: dict[str, int] = {}
    paid_sources: list[str] = []
    conflicts: list[dict[str, Any]] = []
    seen_sources: set[str] = set()
    total_bytes, total_seconds, financial_seconds = 0, 0.0, 0.0
    for req in batch_requests:
        est = plain(await ctx.call("market.estimate_fetch", {**req, "includeCost": False}))
        est_sec = float(est.get("estimatedSeconds") or 0.0)
        total_bytes += int(est.get("estimatedBytes") or 0)
        total_seconds += est_sec
        if _is_financial_request(req):
            financial_seconds += est_sec
            financial_requests.append(req)
            req_syms = [str(sym) for sym in (req.get("symbols") or ()) if sym]
            if req_syms:
                fin_symbol_set.update(req_syms)
            elif isinstance(req.get("index"), dict):
                idx_key = str(req["index"].get("symbol") or "__index__")
                kind_count = max(1, len(req.get("data") or ()))
                est_items = int(est.get("items") or 0)
                if est_items > 0:
                    inferred = max(1, round(est_items / kind_count))
                elif symbols:
                    inferred = len(symbols)
                else:
                    inferred = 1
                fin_index_counts[idx_key] = max(fin_index_counts.get(idx_key, 0), inferred)
        conflicts.extend(est.get("conflicts") or ())
        if est.get("paidRequired"):
            paid_requests.append(req)
            for ps in est.get("paidSources") or ():
                sid = _normalize_paid_source_id(ps)
                if sid and sid not in seen_sources:
                    seen_sources.add(sid)
                    paid_sources.append(sid)
        else:
            free_requests.append(req)

    if paid_requests:
        _raise_payment_required(
            paid_requests, free_requests, paid_sources,
            total_bytes=total_bytes, total_seconds=total_seconds,
        )
    auto_fill_reqs: list[dict[str, Any]] = []
    if financial_requests and financial_seconds > FINANCIALS_PRECHECK_MAX_SECONDS:
        if auto_fill_financials:
            auto_fill_reqs = list(financial_requests)
        else:
            _raise_financials_fill_too_large(
                financial_requests,
                financial_seconds=financial_seconds,
                symbol_count=len(fin_symbol_set) + sum(fin_index_counts.values()),
            )
    if conflicts:
        out = _handle_depth_conflicts(conflicts, interactive=interactive, resolution=data_cfg.get("depthConflictResolution"))
        if auto_fill_reqs:
            out["autoFillFinancialRequests"] = auto_fill_reqs
        return out
    out: dict[str, Any] = {"paidRequired": False, "conflicts": [], "checked": True}
    if auto_fill_reqs:
        out["autoFillFinancialRequests"] = auto_fill_reqs
    return out


def _apply_run_data_overrides(data_cfg: dict[str, Any], args: Any) -> dict[str, Any]:
    out = dict(data_cfg)
    if not isinstance(args, dict):
        return out
    if args.get("source"):
        out["source"] = str(args["source"]).strip()
    if args.get("depthConflictResolution"):
        out["depthConflictResolution"] = args["depthConflictResolution"]
    if args.get("filingDateMode") is not None:
        out["filingDateMode"] = args["filingDateMode"]
    if args.get("rawFinancials") is not None:
        out["rawFinancials"] = args["rawFinancials"]
    if args.get("cacheOnly"):
        out["cacheOnly"] = True
    if out.get("cacheOnly"):
        out["autoFillTicks"] = False
    elif args.get("autoFillTicks"):
        out["autoFillTicks"] = True
    return out


def _reject_tick_code_universe(data_cfg: dict[str, Any], run_cfg: dict[str, Any]) -> None:
    from .run_data_plan import resolve_execution_mode

    exec_mode = resolve_execution_mode(run_cfg)
    if exec_mode.is_tick_driven and data_cfg.get("universe") == "code":
        raise ContractError(
            "unsupported",
            t("Code-selected universes (universe='code') are not supported in pure-tick eventMode ({mode}); select explicit symbols, a list, or switch eventMode to 'bars'.", mode=exec_mode.event_mode),
            details={"code": "code_universe_unsupported_in_tick_mode", "eventMode": exec_mode.event_mode},
            execution="not_started",
            effects="none",
        )


def reject_tick_liquidations(data_cfg: dict[str, Any], run_cfg: dict[str, Any]) -> None:
    """Block liquidations extra in pure-tick and intrabar-tick strategy modes (M4A supports bar-mode only)."""
    from .run_data_plan import resolve_execution_mode

    extras_set = {str(x) for x in (data_cfg.get("extras") or ()) if x}
    if "liquidations" not in extras_set:
        return
    exec_mode = resolve_execution_mode(run_cfg)
    if exec_mode.is_tick_driven or exec_mode.uses_intrabar_tick:
        raise ContractError(
            "unsupported",
            t(
                "Liquidations extra is only supported in bar mode (without intrabar tick simulation) in this release; "
                "switch to bar mode or remove 'liquidations' from extras."
            ),
            details={
                "code": "liquidations_unsupported_in_tick_mode",
                "eventMode": exec_mode.event_mode,
                "intrabar": exec_mode.intrabar,
            },
            execution="not_started",
            effects="none",
        )


def _extract_local_coverage_spans(row: dict[str, Any]) -> list[tuple[int, int]]:
    """Extract local coverage spans from a ``market.read_coverage`` row, subtracting ``local.gaps``."""
    from ..native.signal_engine.liquidations import subtract_int_spans
    from .data_freeze import _coverage_ts_to_ns, _extract_coverage_bounds

    lo, hi = _extract_coverage_bounds(row)
    if lo is None or hi is None or hi <= lo:
        return []
    local = row.get("local")
    raw_gaps = local.get("gaps") if isinstance(local, dict) else None
    gap_spans: list[tuple[int, int]] = []
    if isinstance(raw_gaps, list):
        for gap in raw_gaps:
            g_lo: int | None = None
            g_hi: int | None = None
            if isinstance(gap, dict):
                raw_rng = gap.get("range")
                rng: dict[str, Any] = raw_rng if isinstance(raw_rng, dict) else gap
                g_lo = _coverage_ts_to_ns(rng.get("start"))
                g_hi = _coverage_ts_to_ns(rng.get("end"))
            elif isinstance(gap, (list, tuple)) and len(gap) >= 2:
                g_lo = _coverage_ts_to_ns(gap[0])
                g_hi = _coverage_ts_to_ns(gap[1])
            if g_lo is not None and g_hi is not None and g_hi > g_lo:
                gap_spans.append((g_lo, g_hi))
    return subtract_int_spans([(lo, hi)], gap_spans)


async def _precheck_liquidations_coverage(
    ctx: Any,
    *,
    symbols: list[str],
    instruments: list[dict[str, Any]] | None,
    data_cfg: dict[str, Any],
    start: str,
    end: str | None,
    cache_only: bool = False,
    out_remote_symbols: list[str] | None = None,
) -> dict[str, Any] | None:
    """Block before run creation ONLY when the entire universe lacks liquidation coverage across the window."""
    extras_set = {str(x) for x in (data_cfg.get("extras") or ()) if x}
    if "liquidations" not in extras_set:
        return None
    from vocabulary.identity import timeframe_ms
    from vocabulary.instruments import MarketInstrument, market_data_series

    from ..native.signal_engine.liquidations import is_perp_instrument_dict, merge_int_spans
    from . import market_inputs as M
    from .data_freeze import (
        _coverage_ts_to_ns,
        _now_utc_ns,
        _parse_coverage_request_bounds,
        _unpack_coverage_rows,
    )
    from .run_data_plan import is_perpetual_symbol

    perp_inst_by_id: dict[str, dict[str, Any]] = {}
    sym_by_iid: dict[str, str] = {}
    if instruments:
        perp_insts = [
            inst
            for inst in instruments
            if inst.get("instrumentId") and is_perp_instrument_dict(inst)
        ]
        if not perp_insts:
            raise ContractError(
                "unsupported",
                t("Liquidations data is only available for crypto perpetual contracts; none of the selected symbols are perpetuals."),
                details={"code": "liquidations_unsupported_universe"},
                execution="not_started",
                effects="none",
            )
        perp_ids = [str(inst["instrumentId"]) for inst in perp_insts]
        for inst in perp_insts:
            iid = str(inst["instrumentId"])
            perp_inst_by_id[iid] = inst
            sym_by_iid[iid] = str(inst.get("displaySymbol") or inst.get("symbol") or iid)
    else:
        perp_ids = [sym for sym in symbols if is_perpetual_symbol(sym)]
        if not perp_ids:
            if symbols:
                raise ContractError(
                    "unsupported",
                    t("Liquidations data is only available for crypto perpetual contracts; none of the selected symbols are perpetuals."),
                    details={"code": "liquidations_unsupported_universe"},
                    execution="not_started",
                    effects="none",
                )
            return None
        for sym in perp_ids:
            sym_by_iid[sym] = sym

    if ctx is None or not hasattr(ctx, "call"):
        return None
    mock_actions = getattr(ctx, "actions", None)
    if isinstance(mock_actions, dict) and "market.read_coverage" not in mock_actions:
        return None

    req_start_ns, req_end_ns, _ = _parse_coverage_request_bounds(start, end, now_limit_ns=_now_utc_ns())
    timeframe = str(data_cfg.get("timeframe") or "1d")
    try:
        raw_target_ms = timeframe_ms(timeframe, approximate_calendar=True)
        target_tf_ms = int(raw_target_ms) if raw_target_ms is not None else 0
    except ValueError:
        target_tf_ms = 0
    if end is None and target_tf_ms > 0:
        # Align open-ended "latest" window to the last closed bar boundary so forming bars do not
        # trigger false partial-coverage warnings.
        if timeframe.endswith(("mo", "M")):
            now_dt = datetime.fromtimestamp(req_end_ns / 1e9, tz=UTC)
            aligned_end_ns = int(now_dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()) * 1_000_000_000
        elif timeframe.endswith("y"):
            now_dt = datetime.fromtimestamp(req_end_ns / 1e9, tz=UTC)
            aligned_end_ns = int(now_dt.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()) * 1_000_000_000
        elif timeframe.endswith("w"):
            week_ns = 7 * 86_400 * 1_000_000_000
            mon_offset_ns = 4 * 86_400 * 1_000_000_000
            aligned_end_ns = ((req_end_ns - mon_offset_ns) // week_ns) * week_ns + mon_offset_ns
        else:
            step_ns = target_tf_ms * 1_000_000
            aligned_end_ns = (req_end_ns // step_ns) * step_ns
        if aligned_end_ns > req_start_ns:
            req_end_ns = aligned_end_ns

    def _tf_compatible(tf_val: Any) -> bool:
        if tf_val is None or str(tf_val).strip() == "":
            return True
        try:
            raw_row_ms = timeframe_ms(str(tf_val).strip(), approximate_calendar=True)
            row_ms = int(raw_row_ms) if raw_row_ms is not None else 0
        except ValueError:
            return False
        if row_ms <= 0:
            return False
        if target_tf_ms <= 0:
            return True
        return row_ms <= target_tf_ms and (target_tf_ms % row_ms == 0)

    local_spans: dict[str, list[tuple[int, int]]] = {iid: [] for iid in perp_ids}
    remote_spans: dict[str, list[tuple[int, int]]] = {iid: [] for iid in perp_ids}
    remote_periodic_iids: set[str] = set()

    for pos in range(0, len(perp_ids), M.COVERAGE_BATCH_SIZE):
        batch = perp_ids[pos:pos + M.COVERAGE_BATCH_SIZE]
        cursor: str | None = None
        while True:
            # Omit timeframe so Market returns tick (timeframe=None) and finer periodic rows too.
            req: dict[str, Any] = {"symbols": batch, "data": "liquidations", "limit": 500}
            if cursor is not None:
                req["cursor"] = cursor
            page = plain(await ctx.call("market.read_coverage", req))
            for row in _unpack_coverage_rows(page):
                row_kind = row.get("data") or row.get("capability")
                iid = str(row.get("instrumentId") or "")
                if not iid or (row_kind is not None and row_kind != "liquidations"):
                    continue
                if row.get("symbol") and (iid not in sym_by_iid or sym_by_iid[iid] == iid):
                    sym_by_iid[iid] = str(row["symbol"])
                if not _tf_compatible(row.get("timeframe")):
                    continue
                for s_ns, e_ns in _extract_local_coverage_spans(row):
                    if e_ns > req_start_ns and s_ns < req_end_ns:
                        local_spans.setdefault(iid, []).append((s_ns, e_ns))
                if not cache_only and row.get("source") is not None:
                    raw_avail = row.get("available")
                    avail: dict[str, Any] = raw_avail if isinstance(raw_avail, dict) else {}
                    periods = avail.get("periods")
                    has_compat_period = isinstance(periods, list) and any(_tf_compatible(p) for p in periods)
                    has_compat_row_tf = (
                        row.get("timeframe") is not None
                        and str(row.get("timeframe")).strip() != ""
                        and _tf_compatible(row.get("timeframe"))
                    )
                    if isinstance(periods, list) and len(periods) > 0 and not has_compat_period:
                        continue
                    if not has_compat_period and not has_compat_row_tf:
                        # Tick-recorded-only row (timeframe=None, periods=[]): live recording only, no remote backfill.
                        continue
                    e_ns = _coverage_ts_to_ns(avail.get("earliest"))
                    if e_ns is not None:
                        if e_ns < req_end_ns:
                            remote_spans.setdefault(iid, []).append((e_ns, req_end_ns))
                            remote_periodic_iids.add(iid)
                    elif has_compat_period:
                        remote_spans.setdefault(iid, []).append((req_start_ns, req_end_ns))
                        remote_periodic_iids.add(iid)
            cursor = page.get("nextCursor")
            if not cursor:
                break

    # Probe read_series(fill="none", limit=1) for quiet exchange-wide exchange_spans whenever
    # coverage rows do not yet prove 100% coverage across [req_start_ns, req_end_ns).
    can_probe_series = not isinstance(mock_actions, dict) or "market.read_series" in mock_actions
    if can_probe_series and perp_inst_by_id:
        for iid in perp_ids:
            inst = perp_inst_by_id.get(iid)
            if inst is None:
                continue
            merged_now = merge_int_spans(local_spans.get(iid, []) + ([] if cache_only else remote_spans.get(iid, [])))
            is_full_combined = any(s <= req_start_ns and e >= req_end_ns for s, e in merged_now)
            if is_full_combined:
                continue
            try:
                series = market_data_series(MarketInstrument.from_wire(inst), "liquidations", timeframe=timeframe).to_dict()
                probe = plain(await ctx.call(
                    "market.read_series",
                    {
                        "instrumentId": iid,
                        "series": series,
                        "start": str(req_start_ns),
                        "end": str(req_end_ns),
                        "limit": 1,
                        "fill": "none",
                    },
                ))
            except ContractError as exc:
                if exc.code in ("not_found", "no_data", "unsupported", "unavailable"):
                    continue
                raise

            def _ingest_probe_spans(resp: Any) -> None:
                raw_spans = resp.get("coveredSpans") if isinstance(resp, dict) else None
                if isinstance(raw_spans, list):
                    for sp in raw_spans:
                        if not isinstance(sp, dict):
                            continue
                        s_ns = _coverage_ts_to_ns(sp.get("start"))
                        e_ns = _coverage_ts_to_ns(sp.get("end"))
                        if s_ns is not None and e_ns is not None and e_ns > req_start_ns and s_ns < req_end_ns:
                            local_spans.setdefault(iid, []).append((s_ns, e_ns))

            _ingest_probe_spans(probe)
            # When >1 non-zero bar exists, Market clips coveredSpans on end+limit=1 to [start, first_bar+step],
            # dropping the silent tail; probe once more with before=req_end_ns (no end) to recover [last_bar, end].
            probe_cols = probe.get("columns") if isinstance(probe, dict) else None
            probe_times = probe_cols.get("time") if isinstance(probe_cols, dict) else None
            has_rows = isinstance(probe_times, list) and len(probe_times) > 0
            still_not_full = not any(
                s <= req_start_ns and e >= req_end_ns for s, e in merge_int_spans(local_spans.get(iid, []))
            )
            if has_rows and still_not_full:
                try:
                    tail_probe = plain(await ctx.call(
                        "market.read_series",
                        {
                            "instrumentId": iid,
                            "series": series,
                            "start": str(req_start_ns),
                            "before": str(req_end_ns),
                            "limit": 1,
                            "fill": "none",
                        },
                    ))
                except ContractError as exc:
                    if exc.code not in ("not_found", "no_data", "unsupported", "unavailable"):
                        raise
                else:
                    _ingest_probe_spans(tail_probe)

    covered_iids: set[str] = set()
    full_iids: set[str] = set()
    local_full_iids: set[str] = set()
    for iid in perp_ids:
        merged_local = merge_int_spans(local_spans.get(iid, []))
        if any(s <= req_start_ns and e >= req_end_ns for s, e in merged_local):
            local_full_iids.add(iid)
        combined = merge_int_spans(merged_local + ([] if cache_only else remote_spans.get(iid, [])))
        if any(e > req_start_ns and s < req_end_ns for s, e in combined):
            covered_iids.add(iid)
            if any(s <= req_start_ns and e >= req_end_ns for s, e in combined):
                full_iids.add(iid)

    if not covered_iids:
        start_s = str(start)[:10]
        end_s = str(end or "latest")[:10]
        raise ContractError(
            "no_data",
            t(
                "No liquidation coverage is available for any instrument in the requested window ({start} to {end}). "
                "Enable live recording or configure a liquidation data source (e.g. Coinalyze).",
                start=start_s,
                end=end_s,
            ),
            details={
                "code": "liquidations_no_coverage",
                "symbols": [sym_by_iid.get(i, i) for i in perp_ids],
                "start": start_s,
                "end": end_s,
            },
            execution="not_started",
            effects="none",
        )
    if not cache_only:
        remote_fetch_iids = [iid for iid in perp_ids if iid in remote_periodic_iids and iid not in local_full_iids]
        if remote_fetch_iids:
            if out_remote_symbols is not None:
                out_remote_symbols.extend(remote_fetch_iids)
            elif not isinstance(mock_actions, dict) or "market.estimate_fetch" in mock_actions:
                liq_req = build_liquidations_estimate_request(
                    remote_fetch_iids, timeframe=timeframe, start=start, end=end,
                )
                est = plain(await ctx.call("market.estimate_fetch", {**liq_req, "includeCost": False}))
                if est.get("paidRequired"):
                    paid_sources = [
                        sid
                        for ps in (est.get("paidSources") or ())
                        if (sid := _normalize_paid_source_id(ps))
                    ]
                    _raise_payment_required(
                        [liq_req],
                        [],
                        list(dict.fromkeys(paid_sources)),
                        total_bytes=int(est.get("estimatedBytes") or 0),
                        total_seconds=float(est.get("estimatedSeconds") or 0.0),
                    )
    missing_or_partial = set(perp_ids) - full_iids
    if missing_or_partial:
        sample_labels = sorted(sym_by_iid.get(i, i) for i in missing_or_partial)[:3]
        return {
            "liquidationsPartialCoverage": True,
            "liquidationsWarning": t(
                "Liquidation coverage is incomplete for {count} instrument(s) (e.g. {sample}); uncovered bars remain NaN.",
                count=len(missing_or_partial),
                sample=", ".join(sample_labels),
            ),
        }
    return {"liquidationsPartialCoverage": False}


async def _resolve_precheck_instruments_and_symbols(
    obj: dict[str, Any],
    data_cfg: dict[str, Any],
    object_kind: str,
    services: Any,
    start: str,
    end: str | None,
    *,
    cache_only: bool = False,
) -> tuple[list[dict[str, Any]] | None, list[str]]:
    resolved: list[dict[str, Any]] | None = None
    freeze_svc = getattr(services, "freeze", None)
    ctx = getattr(services, "ctx", None)
    mock_actions = getattr(ctx, "actions", None)
    can_lookup = ctx is not None and (not isinstance(mock_actions, dict) or "market.instruments.get" in mock_actions)
    extras_set = set(data_cfg.get("extras") or ())
    needs_equity_lookup = object_kind == "signal" and (
        bool(extras_set & {"financials", "shares", "corporate_actions", "margin", "premium", "mark", "index", "funding", "liquidations"})
        or bool(data_cfg.get("rawFinancials"))
    )
    needs_alloc_lookup = object_kind == "allocation" and "funding" in extras_set
    should_resolve = object_kind == "strategy" or needs_equity_lookup or needs_alloc_lookup
    has_selector = any(data_cfg.get(k) for k in ("symbols", "list", "listId", "index", "universe", "candidates"))
    sel: dict[str, Any] = {"symbols": None, "list_id": None, "index": None, "by_code": False}
    if has_selector:
        from .data_freeze import universe_request

        sel = universe_request(data_cfg)
    has_index = bool(sel["index"])
    # Never synchronously fetch upstream index members during precheck; read local cache only.
    members_cache_only = bool(cache_only or has_index)
    if freeze_svc is not None and hasattr(freeze_svc, "_universe") and can_lookup and should_resolve:
        if sel["symbols"] or sel["list_id"] or sel["index"]:
            universe_kw = {"cache_only": True} if members_cache_only else {}
            try:
                resolved, _ = await freeze_svc._universe(
                    sel["symbols"], sel["list_id"], sel["index"],
                    {"start": start, **({"end": end} if end else {}), "asOf": datetime.now(UTC).isoformat()},
                    **universe_kw,
                )
            except ContractError as exc:
                if has_index and exc.code == "no_data":
                    return None, []
                raise
    elif isinstance(mock_actions, dict) and "market.instruments.get" in mock_actions and should_resolve:
        raw_syms = await resolve_plan_symbols(obj, services, start=start, end=end, cache_only=members_cache_only)
        if raw_syms:
            from . import market_inputs as M

            resolved = [item["instrument"] for item in await M.symbol_items(ctx, raw_syms)]

    if resolved:
        symbols = [
            str(inst.get("instrumentId") or inst.get("symbol"))
            for inst in resolved
            if inst.get("instrumentId") or inst.get("symbol")
        ]
    else:
        symbols = await resolve_plan_symbols(obj, services, start=start, end=end, cache_only=members_cache_only)
    return resolved, symbols


async def _maybe_resolve_fx_symbols(
    data_cfg: dict[str, Any],
    run_cfg: dict[str, Any],
    object_kind: str,
    symbols: list[str],
    start: str,
    end: str | None,
    resolved_instruments: list[dict[str, Any]] | None,
    services: Any,
) -> list[str] | None:
    if not resolved_instruments:
        return None
    ctx = getattr(services, "ctx", None)
    mock_actions = getattr(ctx, "actions", None)
    freeze_svc = getattr(services, "freeze", None)
    prelim_plan = build_run_data_plan(
        data_cfg=data_cfg,
        run_cfg=run_cfg,
        object_kind=object_kind,
        symbols=symbols,
        start=start,
        end=end,
        instruments=resolved_instruments,
    )
    can_fx = (
        isinstance(mock_actions, dict) and "market.instruments.get" in mock_actions
        or (freeze_svc is not None and hasattr(freeze_svc, "store"))
    )
    if prelim_plan.required_fx_currencies and can_fx:
        return await _resolve_precheck_fx_symbols(ctx, prelim_plan.required_fx_currencies)
    return None


def _enrich_precheck_extras(
    obj: dict[str, Any],
    settings: dict[str, Any],
    data_cfg: dict[str, Any],
    object_kind: str,
    services: Any = None,
) -> dict[str, Any]:
    extras = set(data_cfg.get("extras") or [])
    if object_kind == "signal":
        from .signal_runs import _collect_signal_extras

        list_members: list[Any] | None = None
        scope = data_cfg.get("candidates") if data_cfg.get("universe") == "code" else data_cfg
        list_id = (scope or {}).get("list") or (scope or {}).get("listId") if isinstance(scope, dict) else None
        if list_id and getattr(services, "lists", None) is not None:
            try:
                list_members = services.lists.read(str(list_id)).get("members")
            except ContractError:
                list_members = None
        try:
            extras.update(_collect_signal_extras(obj, settings, data_cfg, members=list_members))
        except ContractError:
            pass
    elif object_kind == "allocation":
        params = settings.get("params") or {}
        if bool(params.get("include_funding", True)) and "funding" not in extras:
            from .allocation_runs import _pool_has_perpetual

            list_members = None
            list_id = data_cfg.get("list") or data_cfg.get("listId")
            if list_id and getattr(services, "lists", None) is not None:
                try:
                    list_members = services.lists.read(str(list_id)).get("members")
                except ContractError:
                    list_members = None
            pool_rows = params.get("pool") if isinstance(params.get("pool"), list) else []
            if _pool_has_perpetual(pool_rows, data_cfg.get("symbols"), None, list_members):
                extras.add("funding")
    elif object_kind == "strategy":
        from ..native import capabilities as CAP

        if (
            "financials" in extras
            or bool(data_cfg.get("rawFinancials"))
            or CAP.detect_strategy_fundamentals_usage(obj.get("directory"))
        ):
            extras.update(("financials", "shares", "corporate_actions"))
    if extras == set(data_cfg.get("extras") or []):
        return data_cfg
    return {**data_cfg, "extras": sorted(extras)}


async def precheck_object_run(
    obj: dict[str, Any],
    args: dict[str, Any],
    services: Any,
    call: Any,
    *,
    freeze: str | None = None,
) -> dict[str, Any]:
    """Entry point invoked by ``RunController.start`` strictly BEFORE ``_admit()``.

    Runs Stage-1 paid-source check, source-depth conflict check, and (for Strategy runs using ticks)
    real-tick coverage validation so missing ticks never create failed ``qrun`` records.
    """
    settings = obj.get("settings") or {}
    data_cfg = _apply_run_data_overrides(settings.get("data") or {}, args)
    if freeze or data_cfg.get("freezeId") or settings.get("freezeId"):
        return {"paidRequired": False, "conflicts": [], "checked": False}

    run_cfg = dict(settings.get("run") or {})
    object_kind = str(obj.get("kind") or "strategy")
    data_cfg = _enrich_precheck_extras(obj, settings, data_cfg, object_kind, services=services)
    if object_kind == "strategy":
        _reject_tick_code_universe(data_cfg, run_cfg)
        reject_tick_liquidations(data_cfg, run_cfg)

    start = data_cfg.get("start") or data_cfg.get("since") or "2020-01-01"
    _, end = resolve_until_intent(data_cfg)
    cache_only = bool(data_cfg.get("cacheOnly"))
    resolved_instruments, symbols = await _resolve_precheck_instruments_and_symbols(
        obj, data_cfg, object_kind, services, start, end, cache_only=cache_only,
    )
    index_spec = _index_spec_of(data_cfg)
    if not symbols:
        if cache_only and any(data_cfg.get(k) for k in ("index", "symbols", "list", "listId", "candidates")):
            raise ContractError(
                "no_data",
                t(
                    "Local cache has no stored {kind} covering {start} to {end} with cacheOnly enabled.",
                    kind="members" if (index_spec or data_cfg.get("index")) else "bars",
                    start=str(start)[:10],
                    end=str(end or "latest")[:10],
                ),
                details={
                    "code": "cache_only_no_data",
                    "cacheOnly": True,
                    "data": "members" if (index_spec or data_cfg.get("index")) else "bars",
                },
                execution="not_started",
                effects="none",
            )
        if index_spec is None:
            return {"paidRequired": False, "conflicts": [], "checked": False}
    if object_kind == "strategy" and (resolved_instruments or symbols):
        from . import strategy_capabilities

        run_cfg = await strategy_capabilities.resolve_intrabar_tick_kind(
            services.ctx, resolved_instruments or symbols, run_cfg
        )

    fx_symbols = await _maybe_resolve_fx_symbols(
        data_cfg, run_cfg, object_kind, symbols, start, end, resolved_instruments, services,
    )
    interactive = call is None or getattr(getattr(call, "caller", None), "origin", None) == "user"
    liq_remote_syms: list[str] = []
    liq_precheck = await _precheck_liquidations_coverage(
        services.ctx,
        symbols=symbols,
        instruments=resolved_instruments,
        data_cfg=data_cfg,
        start=start,
        end=end,
        cache_only=cache_only,
        out_remote_symbols=liq_remote_syms,
    )
    result = await precheck_market_fetch(
        services.ctx,
        symbols=symbols,
        data_cfg=data_cfg,
        run_cfg=run_cfg,
        object_kind=object_kind,
        start=start,
        end=end,
        interactive=interactive,
        instruments=resolved_instruments,
        fx_symbols=fx_symbols,
        cache_only=cache_only,
        auto_fill_financials=bool(args.get("autoFillFinancials")),
        liquidation_remote_symbols=liq_remote_syms or None,
    )
    if liq_precheck:
        result = {**result, **liq_precheck}
    if object_kind == "strategy" and (resolved_instruments or symbols) and await _precheck_strategy_tick_coverage(
        data_cfg, run_cfg, start, end, services, instruments=resolved_instruments
    ):
        result = {**result, "tickCoverageChecked": True}
    return result


async def _precheck_strategy_tick_coverage(
    data_cfg: dict[str, Any],
    run_cfg: dict[str, Any],
    start: str,
    end: str | None,
    services: Any,
    *,
    instruments: list[dict[str, Any]] | None = None,
) -> bool:
    from .data_freeze import universe_request, validate_real_tick_coverage
    from .run_data_plan import resolve_execution_mode

    mode = resolve_execution_mode(run_cfg)
    freeze_svc = getattr(services, "freeze", None)
    if (freeze_svc is None and not instruments) or not mode.uses_ticks or bool(data_cfg.get("autoFillTicks")):
        return False
    ctx = getattr(services, "ctx", None)
    if ctx is None:
        return False
    mock_actions = getattr(ctx, "actions", None)
    if isinstance(mock_actions, dict) and "market.read_coverage" not in mock_actions:
        return False
    tick_kind = mode.event_mode if mode.is_tick_driven else (run_cfg.get("tickKind") or mode.tick_kind or "quotes")
    if instruments is not None:
        insts = instruments
    else:
        if freeze_svc is None:
            return False
        selection = universe_request(data_cfg)
        universe_kw = {"cache_only": True} if data_cfg.get("cacheOnly") else {}
        insts, _ = await freeze_svc._universe(
            selection["symbols"],
            selection["list_id"],
            selection["index"],
            {"start": start, **({"end": end} if end else {})},
            **universe_kw,
        )
    await validate_real_tick_coverage(
        ctx,
        insts,
        tick_kind=tick_kind,
        start=start,
        end=end,
        allow_auto_fill=False,
        allow_bar_fallback=not mode.is_tick_driven,
    )
    return True


def resolve_run_strategy_source_dir(run: dict[str, Any], services: Any = None) -> Path | None:
    """Resolve the immutable frozen ``source/`` directory for a saved Strategy run (never live object dir)."""
    raw_dir = run.get("directory")
    if raw_dir:
        cand_src = Path(raw_dir) / "source"
        if cand_src.is_dir():
            return cand_src
        return Path(raw_dir) if Path(raw_dir).is_dir() else None
    run_store = getattr(services, "run_store", None)
    run_id = run.get("id")
    if run_store is not None and run_id and hasattr(run_store, "run_dir"):
        cand_src = Path(run_store.run_dir(run_id)) / "source"
        if cand_src.is_dir():
            return cand_src
    return None


def verify_on_ticks_needs_fundamentals(
    run: dict[str, Any],
    args: dict[str, Any],
    meta: dict[str, Any] | None,
    services: Any = None,
) -> bool:
    """Return True when ``verify_on_ticks`` requires financials/shares/actions extras."""
    run_data_cfg = (run.get("settings") or {}).get("data") or {}
    if "financials" in (run_data_cfg.get("extras") or ()):
        return True
    if isinstance(meta, dict) and "financials" in (meta.get("extras") or {}):
        return True
    if args.get("filingDateMode") is not None:
        return True
    raw_fin_src = args.get("rawFinancials") if args.get("rawFinancials") is not None else run_data_cfg.get("rawFinancials")
    if bool(raw_fin_src):
        return True
    strategy_dir = resolve_run_strategy_source_dir(run, services)
    if strategy_dir is not None:
        from ..native import capabilities as CAP

        if CAP.detect_strategy_fundamentals_usage(strategy_dir):
            return True
    return False


async def precheck_verify_on_ticks(
    run: dict[str, Any],
    args: dict[str, Any],
    services: Any,
    call: Any,
) -> dict[str, Any]:
    """Precheck paid sources, depth conflicts & 60s financials budget before ``verify_on_ticks``."""
    freeze_id = run.get("freezeId")
    if not freeze_id or services.freeze_store is None:
        return {"paidRequired": False, "conflicts": [], "checked": False}
    row = services.freeze_store.get(freeze_id)
    if row is None:
        return {"paidRequired": False, "conflicts": [], "checked": False}
    meta = row["meta"]
    instruments = meta.get("instruments") or []
    symbols = [inst["instrumentId"] for inst in instruments if inst.get("instrumentId")]

    from . import strategy_capabilities

    raw_tk = args.get("tickKind")
    if raw_tk is not None and raw_tk not in ("quotes", "trades"):
        raise ContractError("invalid_input", t("tickKind must be quotes or trades."))
    tick_kind = await strategy_capabilities.resolve_verify_tick_kind(
        getattr(services, "ctx", None), run, instruments, raw_tk,
    )

    eff_data_cfg = dict((run.get("settings") or {}).get("data") or {})
    if "liquidations" in (meta.get("extras") or {}) and "liquidations" not in (eff_data_cfg.get("extras") or ()):
        eff_data_cfg["extras"] = [*(eff_data_cfg.get("extras") or ()), "liquidations"]
    verify_run_cfg = {**dict((run.get("settings") or {}).get("run") or {}), "intrabar": "tick", "tickKind": tick_kind}
    reject_tick_liquidations(eff_data_cfg, verify_run_cfg)
    if args.get("source"):
        eff_data_cfg["source"] = str(args["source"]).strip()
    if args.get("depthConflictResolution"):
        eff_data_cfg["depthConflictResolution"] = args["depthConflictResolution"]
    if args.get("filingDateMode") is not None:
        eff_data_cfg["filingDateMode"] = args["filingDateMode"]
    if args.get("rawFinancials") is not None:
        eff_data_cfg["rawFinancials"] = args["rawFinancials"]
    if verify_on_ticks_needs_fundamentals(run, args, meta, services):
        extras = list(dict.fromkeys([
            *(str(x) for x in (eff_data_cfg.get("extras") or ()) if x),
            "financials",
            "shares",
            "corporate_actions",
        ]))
        eff_data_cfg["extras"] = extras
    cache_only = bool(args.get("cacheOnly") or eff_data_cfg.get("cacheOnly"))
    if cache_only:
        eff_data_cfg["cacheOnly"] = True

    start = (
        args.get("start")
        or meta.get("start")
        or (run.get("dataRequest") or {}).get("start")
        or (run.get("dataRequest") or {}).get("since")
    )
    end = args.get("end") or meta.get("end") or run.get("resolvedUntil")
    interactive = call is None or getattr(getattr(call, "caller", None), "origin", None) == "user"
    res = await precheck_market_fetch(
        services.ctx,
        symbols=symbols,
        data_cfg=eff_data_cfg,
        run_cfg=dict((run.get("settings") or {}).get("run") or {}),
        object_kind="strategy",
        start=start,
        end=end,
        interactive=interactive,
        verify_tick_kind=tick_kind,
        instruments=instruments,
        cache_only=cache_only,
        auto_fill_financials=bool(args.get("autoFillFinancials")),
    )
    return {**res, "resolvedTickKind": tick_kind}
