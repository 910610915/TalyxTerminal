"""Signal Research run execution, artifact persistence, lookahead analysis, and snapshot publication.

Connects ``SignalAdapter`` to the unified 3-stage ``native.signal_engine`` pipeline,
the global read-only freeze layer (``data_freeze.py``), the unified ``RunStore``, and
the 3-table immutable ``LibraryStore``.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ..native import capabilities as CAP
from ..native.market_facts import column_aliases, released_indices
from ..native.signal_engine import (
    SignalPanel,
    attach_panel_extras,
    check_signal_lookahead,
    evaluate_signal,
    execute_signal_code,
    generate_formula,
    generate_multi_factor,
    generate_tabular_ml,
    preprocess_cross_section,
)
from ..native.signal_engine.evaluator import _format_bar_dates
from ..native.signal_engine.panel import (
    _funding_extra_covers,
    _st_extra_covers,
    _st_rev_is_bad,
    _st_rev_is_good,
    missing_signal_rules,
)
from ..native.signal_values import align_signal_values, expiry_ms
from .allocation_prep import money
from .data_freeze import universe_request
from .materials import plain
from .object_params import check_project_inputs
from .public_runs import build_run_summary_card
from .research_calendar import require_clocks
from .run_flow import COMPLETED
from .signal_settings import resolve


def _apply_panel_fx(panel: SignalPanel, info: dict, fx: dict | None) -> None:
    codes = [money(inst.get("currency") or inst.get("quote")) for inst in info["instruments"]]
    if len(set(codes)) <= 1:
        return
    cutoff = np.where(np.isfinite(panel.fields["raw_close"]), panel.bar_closes, -1).max(axis=1)
    by_inst = (fx or {}).get("byInstrument") or {}
    for j, code in enumerate(codes):
        if code == "USD":
            continue
        cand_keys = [f"FX:{code}_USD"]
        if code in ("CNH", "CNY"):
            cand_keys.append("FX:CNY_USD" if code == "CNH" else "FX:CNH_USD")
        key = next((k for k in cand_keys if k in by_inst), None)
        if key is None:
            raise ContractError("no_data", t("No exchange rate is available for {code} and USD.", code=code))
        leg = by_inst[key]
        rows = leg["rows"]
        pos = released_indices([r["knownAt"] for r in rows], cutoff)
        if not rows or ((pos < 0) & np.isfinite(panel.fields["raw_close"][:, j])).any():
            raise ContractError("no_data", t("No exchange rate is available for {code} and USD.", code=code))
        quote = np.asarray([r["close"] for r in rows])[np.maximum(pos, 0)]
        panel.fx[:, j] = np.where(pos < 0, np.nan, 1 / quote if leg["invert"] else quote)


_PANEL_JSON_EXTRAS: tuple[str, ...] = (
    "open_interest",
    "long_short_account_ratio",
    "top_trader_account_ratio",
    "top_trader_position_ratio",
    "taker_volume",
    "derived_value",
    "funding",
    "mark",
    "index",
    "premium",
    "limits",
    "st",
    "margin",
)


_RULE_TOGGLES: dict[str, str] = {
    "st": "excludeSt",
    "stamp_duty": "includeStampDuty",
    "price_limits": "enforcePriceLimits",
    "funding": "includeFunding",
}
_HYDRATION_SOFT_ERRORS: frozenset[str] = frozenset({
    "no_data",
    "not_found",
    "unsupported",
    "unavailable",
    "payment_required",
})


def _rule_label(key: str) -> str:
    if key == "st":
        return t("ST status")
    if key == "stamp_duty":
        return t("stamp duty rules")
    if key == "price_limits":
        return t("price limits")
    if key == "funding":
        return t("perpetual funding rates")
    return key


def _raise_missing_signal_rules(missing: list[str]) -> None:
    labels = [_rule_label(k) for k in missing if k in _RULE_TOGGLES]
    toggles = [_RULE_TOGGLES[k] for k in missing if k in _RULE_TOGGLES]
    raise ContractError(
        "unavailable",
        t(
            "Missing required market rule data ({rules}) for this snapshot. Disable {toggles} or re-freeze with an available data source and re-run.",
            rules=", ".join(labels),
            toggles=", ".join(toggles),
        ),
        details={
            "code": "signal_rules_unavailable",
            "missingRules": list(missing),
            "toggles": toggles,
        },
    )


def _extract_rule_flags(run_cfg: dict[str, Any] | None) -> tuple[bool, bool, bool, bool]:
    cfg = run_cfg if isinstance(run_cfg, dict) else {}
    raw_filters = cfg.get("filters")
    filters = raw_filters if isinstance(raw_filters, dict) else {}
    return (
        bool(filters.get("excludeSt", True)),
        bool(cfg.get("includeStampDuty", True)),
        bool(cfg.get("enforcePriceLimits", True)),
        bool(cfg.get("includeFunding", True)),
    )


def require_signal_rules(panel: SignalPanel, run_cfg: dict[str, Any] | None) -> None:
    """Hard-block execution when an enabled market rule has no backing data on ``panel``."""
    exclude_st, include_stamp_duty, enforce_price_limits, include_funding = _extract_rule_flags(run_cfg)
    missing = panel.missing_signal_rules(
        exclude_st=exclude_st,
        include_stamp_duty=include_stamp_duty,
        enforce_price_limits=enforce_price_limits,
        include_funding=include_funding,
    )
    if missing:
        _raise_missing_signal_rules(missing)


async def _is_free_for_hydration(
    ctx: Any,
    symbols: list[str],
    data_specs: list[dict[str, Any]],
    start: str,
    end: str | None,
) -> bool:
    """Return True only when Market attests that fetching ``data_specs`` will not trigger a paid source."""
    if not symbols or not data_specs:
        return True
    mock_actions = getattr(ctx, "actions", None)
    if isinstance(mock_actions, dict) and "market.estimate_fetch" not in mock_actions:
        return True
    req: dict[str, Any] = {
        "symbols": symbols,
        "data": data_specs,
        "start": start,
        "includeCost": False,
    }
    if end:
        req["end"] = end
    try:
        est = plain(await ctx.call("market.estimate_fetch", req))
    except ContractError as exc:
        if exc.code in ("payment_required", "invalid_input", "unsupported"):
            return False
        raise
    return not bool(isinstance(est, dict) and est.get("paidRequired"))


async def _hydrate_funding_free_with_cached_mark(
    ctx: Any,
    inst: dict[str, Any],
    bounds: tuple[int, int | None],
    extras_out: dict[str, Any],
) -> None:
    """Fetch free funding_rate while keeping settlement 1h mark strictly local-cache-only."""
    from vocabulary.instruments import MarketInstrument, market_data_series

    from . import market_inputs as MI

    iid = str(inst["instrumentId"])
    series = market_data_series(MarketInstrument.from_wire(inst), "funding_rate").to_dict()
    frame, _ = await MI.read_window(ctx, series, *bounds, fill="await")
    rows = [
        {"instrumentId": iid, "time": MI.ms(row.time), "rate": float(row.rate), "intervalHours": float(row.intervalHours)}
        for row in frame.itertuples()
    ]
    if rows:
        mark_series = MI.price_series(inst, "1h", False, price_basis="mark")
        try:
            marks, _ = await MI.read_window(ctx, mark_series, bounds[0] - 3_600_000 * MI.MS, bounds[1], fill="none")
        except ContractError as exc:
            if exc.code not in _HYDRATION_SOFT_ERRORS:
                raise
            marks = pd.DataFrame()
        by_time = (
            {
                MI.ms(ct): float(cl)
                for ct, cl in zip(marks["closeTime"].tolist(), marks["close"].tolist(), strict=True)
            }
            if not marks.empty
            else {}
        )
        for row in rows:
            row["mark"] = by_time.get(row["time"])
    extras_out[iid] = rows


async def hydrate_and_validate_signal_rules(
    freeze_id: str,
    run_cfg: dict[str, Any] | None,
    services: Any,
    *,
    cache_only: bool = False,
    existing_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """In-memory hot-hydration of missing ST/limits/funding extras for reused freezes, with hard-block on true absence.

    Never writes to SQLite or mutates the freeze directory (``keyHash`` remains untouched),
    and strictly enforces the paid-source guard (only local cache or free sources may hydrate).
    """
    fstore = getattr(services, "freeze_store", None)
    if fstore is None or not freeze_id:
        return dict(existing_overrides or {})
    manifest = fstore.get(freeze_id)
    if not isinstance(manifest, dict):
        return dict(existing_overrides or {})
    info = dict(manifest.get("meta") or {})
    instruments = [inst for inst in (info.get("instruments") or ()) if isinstance(inst, dict)]
    if not instruments:
        return dict(existing_overrides or {})

    exclude_st, include_stamp_duty, enforce_price_limits, include_funding = _extract_rule_flags(run_cfg)
    revisions = info.get("revisions") if isinstance(info.get("revisions"), dict) else {}

    extras: dict[str, Any] = {}
    with fstore.lease(freeze_id):
        for kind in ("st", "limits", "funding"):
            val = fstore.read_extra(freeze_id, kind)
            if val is not None:
                extras[kind] = val
    overrides: dict[str, Any] = dict(existing_overrides) if isinstance(existing_overrides, dict) else {}
    for kind, val in overrides.items():
        if val is not None:
            extras[kind] = val

    missing = missing_signal_rules(
        instruments,
        extras,
        exclude_st=exclude_st,
        include_stamp_duty=include_stamp_duty,
        enforce_price_limits=enforce_price_limits,
        include_funding=include_funding,
        revisions=revisions,
    )
    if not missing:
        return overrides

    ctx = getattr(services, "ctx", None)
    if not cache_only and ctx is not None and hasattr(ctx, "call"):
        from . import freeze_extras, research_calendar, research_inputs

        raw_cov = info.get("coverage")
        cov: dict[str, Any] = raw_cov if isinstance(raw_cov, dict) else {}
        start = str(cov.get("start") or manifest.get("start") or "2020-01-01")[:10]
        raw_end = cov.get("end") or manifest.get("end")
        end = str(raw_end)[:10] if raw_end else None
        timeframe = str(info.get("timeframe") or manifest.get("timeframe") or "1d")
        raw_cals = info.get("calendars")
        calendars: dict[str, Any] = raw_cals if isinstance(raw_cals, dict) else {}
        mock_actions = getattr(ctx, "actions", None)

        if "st" in missing:
            cn_insts = [inst for inst in instruments if CAP.classify_instrument(inst).market == "CN"]
            cn_ids = [str(inst["instrumentId"]) for inst in cn_insts if inst.get("instrumentId")]
            if cn_ids and not (isinstance(mock_actions, dict) and "market.read_research" not in mock_actions):
                st_free = await _is_free_for_hydration(ctx, cn_ids, [{"kind": "st"}], start, end)
                st_req: dict[str, Any] = {
                    "data": "st",
                    "symbols": cn_ids,
                    "start": start,
                    "asOf": datetime.now(UTC).isoformat(),
                }
                if end:
                    st_req["end"] = end
                try:
                    material = await research_inputs.read_pages(ctx, st_req, cache_only=not st_free)
                except ContractError as exc:
                    if exc.code not in _HYDRATION_SOFT_ERRORS:
                        raise
                    material = None
                if isinstance(material, dict):
                    st_by_inst: dict[str, list[dict[str, Any]]] = {}
                    cov_list = list(material.get("coverage") or ())
                    for item in cov_list:
                        if isinstance(item, dict) and item.get("instrumentId") and _st_rev_is_good(item):
                            st_by_inst.setdefault(str(item["instrumentId"]), [])
                    for row in material.get("rows") or ():
                        if isinstance(row, dict) and row.get("instrumentId"):
                            st_by_inst.setdefault(str(row["instrumentId"]), []).append(row)
                    has_bad_cov = any(
                        isinstance(item, dict)
                        and (_st_rev_is_bad(item) or not _st_rev_is_good(item))
                        and str(item.get("instrumentId") or "") not in st_by_inst
                        for item in cov_list
                    )
                    st_payload: dict[str, Any] = {"kind": "st", "byInstrument": st_by_inst, "coverage": cov_list}
                    if not has_bad_cov and _st_extra_covers(st_payload, cn_insts):
                        extras["st"] = st_payload
                        overrides["st"] = st_payload

        if "stamp_duty" in missing or "price_limits" in missing:
            limit_targets = [
                inst for inst in instruments
                if CAP.classify_instrument(inst).market in ("CN", "HK", "TW") and inst.get("instrumentId")
            ]
            if limit_targets and not (isinstance(mock_actions, dict) and "market.instruments.terms" not in mock_actions):
                eff_end = end or datetime.now(UTC).date().isoformat()
                try:
                    terms_map = await freeze_extras._terms(ctx, limit_targets, start, eff_end, cache_only=False)
                except ContractError as exc:
                    if exc.code not in _HYDRATION_SOFT_ERRORS:
                        raise
                    terms_map = None
                if isinstance(terms_map, dict) and terms_map:
                    existing_lim = (extras.get("limits") or {}).get("byInstrument") if isinstance(extras.get("limits"), dict) else {}
                    merged_lim = {**(existing_lim if isinstance(existing_lim, dict) else {}), **terms_map}
                    limits_payload = {"kind": "limits", "byInstrument": merged_lim}
                    extras["limits"] = limits_payload
                    overrides["limits"] = limits_payload

        if "funding" in missing:
            perp_insts = [
                inst for inst in instruments
                if (c := CAP.classify_instrument(inst)).market == "CRYPTO_PERP" or c.market_type == "swap"
            ]
            perp_ids = [str(inst["instrumentId"]) for inst in perp_insts if inst.get("instrumentId")]
            if perp_insts and not (isinstance(mock_actions, dict) and "market.read_series" not in mock_actions):
                funding_free = await _is_free_for_hydration(ctx, perp_ids, [{"kind": "funding_rate"}], start, end)
                mark_free = funding_free and await _is_free_for_hydration(
                    ctx, perp_ids, [{"kind": "bars", "timeframe": "1h", "priceBasis": "mark"}], start, end
                )
                existing_f = (extras.get("funding") or {}).get("byInstrument") if isinstance(extras.get("funding"), dict) else {}
                temp_extras: dict[str, Any] = {"funding": dict(existing_f) if isinstance(existing_f, dict) else {}}
                for inst in perp_insts:
                    cal_id = str(inst.get("calendarId") or "24_7")
                    clock = calendars.get(cal_id) or {"timezone": "UTC", "dayStart": "00:00"}
                    bounds = research_calendar.window_ns(clock, start, end)
                    try:
                        if funding_free and not mark_free:
                            await _hydrate_funding_free_with_cached_mark(ctx, inst, bounds, temp_extras["funding"])
                        else:
                            await freeze_extras._perpetual(
                                ctx,
                                inst,
                                bounds,
                                timeframe,
                                None,
                                True,
                                temp_extras,
                                {},
                                cache_only=not funding_free,
                            )
                    except ContractError as exc:
                        if exc.code not in _HYDRATION_SOFT_ERRORS:
                            raise
                funding_payload = {"kind": "funding", "byInstrument": temp_extras.get("funding") or {}}
                if _funding_extra_covers(funding_payload, perp_insts):
                    extras["funding"] = funding_payload
                    overrides["funding"] = funding_payload

        missing = missing_signal_rules(
            instruments,
            extras,
            exclude_st=exclude_st,
            include_stamp_duty=include_stamp_duty,
            enforce_price_limits=enforce_price_limits,
            include_funding=include_funding,
            revisions=revisions,
        )

    if missing:
        _raise_missing_signal_rules(missing)
    return overrides


def _load_freeze_panel(
    services,
    freeze_id: str,
    *,
    adjustment: str = "split_dividend",
    membership_root=None,
    requested_metrics: list[str] | tuple[str, ...] | set[str] | None = None,
    extra_overrides: dict[str, Any] | None = None,
) -> SignalPanel:
    """Load frozen bars + info + all available research/derivative/reference/rule extras into a ``SignalPanel``."""
    from ..native.fundamentals import align_fundamentals_panel, build_fundamentals_dataset

    with services.freeze_store.lease(freeze_id):
        bars, info = services.freeze_store.read_bars(freeze_id)
        require_clocks(info, bars)
        industry_extra = services.freeze_store.read_extra(freeze_id, "industry")
        extras_meta = info.get("extras") or {}
        if hasattr(services.freeze_store, "read_shares_extra"):
            shares_extra: Any = services.freeze_store.read_shares_extra(freeze_id, info=info)
        else:
            sh_meta = extras_meta.get("shares")
            if isinstance(sh_meta, dict) and sh_meta.get("format") == "parquet":
                shares_extra = services.freeze_store.read_extra_table(freeze_id, "shares")
            else:
                shares_extra = services.freeze_store.read_extra(freeze_id, "shares")
        fx = services.freeze_store.read_extra(freeze_id, "fx")
        ca_extra = services.freeze_store.read_extra(freeze_id, "corporate_actions")
        fin_table = (
            services.freeze_store.read_extra_table(freeze_id, "financials")
            if "financials" in extras_meta
            else None
        )
        all_extras: dict[str, Any] = {
            "industry": industry_extra,
            "shares": shares_extra,
            "corporate_actions": ca_extra,
            "fx": fx,
        }
        for kind in _PANEL_JSON_EXTRAS:
            val = services.freeze_store.read_extra(freeze_id, kind)
            if val is not None:
                all_extras[kind] = val
        if "liquidations" in extras_meta:
            if hasattr(services.freeze_store, "read_liquidations_extra"):
                liq_extra = services.freeze_store.read_liquidations_extra(freeze_id)
            else:
                liq_extra = services.freeze_store.read_extra_table(freeze_id, "liquidations") or services.freeze_store.read_extra(freeze_id, "liquidations")
            if liq_extra is not None:
                all_extras["liquidations"] = liq_extra
    if isinstance(extra_overrides, dict):
        for kind, val in extra_overrides.items():
            if val is not None:
                all_extras[kind] = val

    panel = SignalPanel.from_bars(bars, info, adjustment=adjustment)
    _apply_panel_fx(panel, info, fx)
    if (info.get("requested") or {}).get("byCode") and membership_root is not None:
        from .code_universe import membership

        mem_path = Path(membership_root) / "membership.npz"
        if not mem_path.is_file():
            raise ContractError("unavailable", t("Code-selected universe membership is missing."))
        ids = {item["column"]: item["instrumentId"] for item in info["instruments"]}
        mask = membership(Path(membership_root), panel.close_times, [ids[col] for col in panel.columns])
        panel.raw_member &= mask
        panel.member &= mask
    attach_panel_extras(panel, all_extras)
    if fin_table is not None:
        fin_dataset = build_fundamentals_dataset(
            financials_table=fin_table,
            info=info,
            shares_extra=shares_extra,
            ca_extra=ca_extra,
            fx_extra=fx,
        )
        fin_grids, fin_meta = align_fundamentals_panel(
            fin_dataset,
            columns=panel.columns,
            bar_closes_ms=panel.bar_closes,
            close_times_ms=panel.close_times,
            raw_close=panel.fields["raw_close"],
            requested_metrics=requested_metrics,
        )
        for key, grid in fin_grids.items():
            panel.fields[key] = grid
        panel.fundamentals_meta = fin_meta
    return panel


def _align_library_version_to_panel(services, version_id: str, panel: SignalPanel) -> tuple[str, np.ndarray]:
    item, _ = services.library.store.require_kind(version_id, {"signal"})
    frame = services.library.store.read_values_frame(version_id)
    aliases = column_aliases(panel.info["instruments"], panel.columns)
    if "field" in frame and frame["field"].nunique() > 1:
        raise ContractError("invalid_input", t("Use a snapshot with one signal field."))
    grid = align_signal_values(frame, panel.close_times * 1_000_000, aliases, panel.shape[1],
                               first_open_ns=int(panel.open_times[0]) * 1_000_000)
    grid[~panel.member] = np.nan
    return item["name"], grid


def _upstream(services, settings, panel):
    factors = {}
    if settings["mode"] in ("multi_factor", "tabular_ml"):
        for idx, item in enumerate(settings["params"].get("inputs") or []):
            name, values = _align_library_version_to_panel(services, item["versionId"], panel)
            factors[f"{item.get('name') or name} #{idx + 1}"] = values
    for key, vid in settings.get("libraryInputs", {}).items():
        _, values = _align_library_version_to_panel(services, vid, panel)
        panel.library[key] = values
        if settings["mode"] == "tabular_ml":
            factors[key] = values
    return factors


def _infer_universe_markets(data_cfg: dict[str, Any], members: list[Any] | None = None) -> tuple[set[str], bool]:
    """Infer participating markets from ``data_cfg`` symbols/index or resolved list members."""
    from .run_data_plan import is_perpetual_symbol
    from .strategy_capabilities import resolve_index_market_instrument

    scope = data_cfg.get("candidates") if data_cfg.get("universe") == "code" else data_cfg
    if not isinstance(scope, dict):
        return set(), True
    items: list[Any] = []
    if members:
        items.extend(members)
    elif isinstance(scope.get("symbols"), list) and scope["symbols"]:
        items.extend(scope["symbols"])
    elif isinstance(scope.get("index"), dict):
        idx = scope["index"]
        inst = idx.get("instrument") if isinstance(idx.get("instrument"), dict) else None
        if inst is not None:
            items.append(inst)
        elif idx.get("symbol"):
            items.append(str(idx["symbol"]))
    else:
        return set(), True

    markets: set[str] = set()
    unknown = False
    for entry in items:
        inst = (
            entry["instrument"]
            if isinstance(entry, dict) and isinstance(entry.get("instrument"), dict)
            else (entry if isinstance(entry, dict) else None)
        )
        if inst is not None:
            cap = CAP.classify_instrument(inst)
            if cap.market == "INDEX":
                idx_inst = resolve_index_market_instrument(inst, default_us=False)
                if idx_inst is not None:
                    markets.add(CAP.classify_instrument(idx_inst).market)
                else:
                    unknown = True
            else:
                markets.add(cap.market)
        elif isinstance(entry, str):
            sym_u = entry.strip().upper()
            if not sym_u:
                continue
            if is_perpetual_symbol(sym_u):
                markets.add("CRYPTO_PERP")
            else:
                cap = CAP.classify_instrument({"symbol": sym_u})
                if cap.market == "INDEX":
                    idx_inst = resolve_index_market_instrument(sym_u, default_us=False)
                    if idx_inst is not None:
                        markets.add(CAP.classify_instrument(idx_inst).market)
                    else:
                        unknown = True
                elif cap.market != "OTHER":
                    markets.add(cap.market)
                else:
                    unknown = True
    return markets, unknown


def _market_rule_extras(
    data_cfg: dict[str, Any],
    run_cfg: dict[str, Any],
    *,
    members: list[Any] | None = None,
) -> set[str]:
    """Determine market-rule extras (funding, limits, st) required by run settings & universe markets."""
    markets, _has_unknown = _infer_universe_markets(data_cfg, members=members)
    needed: set[str] = set()
    raw_filters = run_cfg.get("filters")
    filters = raw_filters if isinstance(raw_filters, dict) else {}
    if bool(run_cfg.get("includeFunding", True)) and "CRYPTO_PERP" in markets:
        needed.add("funding")
    if bool(run_cfg.get("includeStampDuty", True)) and bool(markets & {"CN", "HK", "TW"}):
        needed.add("limits")
    if bool(run_cfg.get("enforcePriceLimits", True)) and bool(markets & {"CN", "TW"}):
        needed.add("limits")
    if bool(filters.get("excludeSt", True)) and "CN" in markets:
        needed.add("st")
    return needed


def _collect_signal_extras(
    run: dict,
    settings: dict,
    data_cfg: dict,
    *,
    members: list[Any] | None = None,
) -> list[str]:
    extras = set(data_cfg.get("extras") or [])
    mode = str(settings.get("mode") or "formula")
    resolved = resolve(settings, mode)
    run_cfg, params_cfg = resolved["run"], resolved["params"]
    code_text = None
    if mode == "code" and run.get("directory"):
        base_dir = Path(run["directory"])
        source_dir = (base_dir / "source") if (base_dir / "source").is_dir() else base_dir
        code_text = CAP.read_project_python_source(source_dir) or None
    probe_cfg = {
        "mode": mode,
        "formula": settings.get("formula") or "",
        "labelFormula": params_cfg.get("labelFormula") or "",
        "neutralize": run_cfg.get("neutralize") or "none",
        "params": params_cfg,
        "data": data_cfg,
    }
    extras.update(CAP.required_signal_extras(probe_cfg, code_text=code_text))
    extras.update(_market_rule_extras(data_cfg, run_cfg, members=members))
    if mode == "tabular_ml" and "styles" in str(params_cfg.get("featureSet") or ""):
        extras.update(("industry", "shares"))
    if data_cfg.get("universe") == "code":
        extras.update(("shares", "st", "fx", "corporate_actions"))
    if data_cfg.get("derivedSeries"):
        extras.add("derived_value")
    return sorted(extras)


def _requested_signal_metrics(settings: dict[str, Any], mode: str) -> list[str] | None:
    """Extract only the fundamental metrics referenced by formula/tabular_ml runs (None for code mode)."""
    if mode == "code":
        return None
    from ..native.fundamentals import STANDARD_FINANCIAL_SET

    fields: set[str] = set()
    fields |= CAP.detect_formula_fields(str(settings.get("formula") or ""))
    params = settings.get("params") or {}
    if isinstance(params, dict):
        if isinstance(params.get("labelFormula"), str):
            fields |= CAP.detect_formula_fields(params["labelFormula"])
        custom = params.get("customFormulas")
        if isinstance(custom, dict):
            for expr in custom.values():
                if isinstance(expr, str):
                    fields |= CAP.detect_formula_fields(expr)
        elif isinstance(custom, list):
            for item in custom:
                if isinstance(item, str):
                    fields |= CAP.detect_formula_fields(item)
                elif isinstance(item, dict) and isinstance(item.get("formula"), str):
                    fields |= CAP.detect_formula_fields(item["formula"])
    used = {f for f in fields if f in STANDARD_FINANCIAL_SET or f.startswith("raw_fin.")}
    for spec in ((settings.get("data") or {}).get("rawFinancials") or ()):
        if isinstance(spec, dict) and spec.get("alias"):
            used.add(f"raw_fin.{str(spec['alias']).strip()}")
    return sorted(used) if used else None


async def prepare_signal(run, args, services, call) -> str:
    """Reuse an existing valid ``freezeId`` or materialize a fresh freeze via ``FreezeService``."""
    settings = run["settings"]
    freeze_id = settings.get("freezeId") or (settings.get("data") or {}).get("freezeId")
    if freeze_id:
        if services.freeze_store.get(freeze_id) is None:
            raise ContractError("not_found", t("Freeze {freeze_id} was not found.", freeze_id=freeze_id))
        return str(freeze_id)
    from .run_data_plan import build_run_data_plan

    args_dict = args if isinstance(args, dict) else {}
    data_cfg = dict(settings.get("data") or {})
    if args_dict.get("filingDateMode") is not None:
        data_cfg["filingDateMode"] = args_dict["filingDateMode"]
    if args_dict.get("rawFinancials") is not None:
        data_cfg["rawFinancials"] = args_dict["rawFinancials"]
    cache_only = bool(args_dict.get("cacheOnly") or data_cfg.get("cacheOnly"))
    plan = build_run_data_plan(
        data_cfg=data_cfg,
        run_cfg=settings.get("run") or {},
        object_kind="signal",
        resolved_source=args_dict.get("resolvedSource") or args_dict.get("source"),
        depth_conflict_resolution=args_dict.get("depthConflictResolution"),
        cache_only=cache_only,
    )
    list_members: list[Any] | None = None
    if plan.list_id and getattr(services, "lists", None) is not None:
        try:
            list_members = services.lists.read(plan.list_id).get("members")
        except ContractError:
            list_members = None
    mode = str(settings.get("mode") or "formula")
    resolved_run_cfg = resolve(settings, mode)["run"]
    extras = _collect_signal_extras(run, settings, data_cfg, members=list_members)
    res = await services.freeze.freeze_bars(
        **universe_request(data_cfg),
        timeframe=plan.timeframe,
        start=plan.start or "2020-01-01",
        end=plan.end,
        signal=resolved_run_cfg,
        extras=extras,
        derived_series=list(plan.derived_series) or None,
        filing_date_mode=plan.filing_date_mode,
        raw_financials=list(plan.raw_financials) or None,
        export=False,
        call=call,
        source=plan.source,
        replace_source=plan.replace_source,
        cache_only=plan.cache_only,
    )
    return str(res["freezeId"])


def _eligible(panel, run):
    filters = run["filters"]
    min_keep = max(int(run.get("groups") or 5), int(run.get("minNames") or 5))
    panel.eligible, _ = panel.filter_mask(
        filter_halted=filters["halted"],
        exclude_st=filters.get("excludeSt", True),
        new_listing_days=filters["newListingDays"],
        illiquid_percentile=filters["illiquidPercentile"],
        min_keep=min_keep,
    )
    return panel.eligible


def _model(panel, params, upstream, fwd, decisions, settlement, *, preflight=False):
    return generate_tabular_ml(
        panel, fwd, decisions, settlement, panel.eligible,
        algorithm=params["algorithm"], feature_set=params["featureSet"],
        only_columns=params.get("onlyColumns"), custom_formulas=params.get("customFormulas"),
        label_formula=params.get("labelFormula"), library_features=upstream,
        train_bars=params["trainBars"], val_bars=params["valBars"], test_bars=params["testBars"],
        step_bars=params.get("stepBars"), expanding=params["expanding"], hyperparams=params.get("hyperparams"),
        seed=params["seed"], preflight=preflight,
    )


def _execute_signal_pipeline(
    panel: SignalPanel,
    *,
    mode: str,
    settings: dict[str, Any],
    code_source: str | None,
    upstream_factors: dict[str, np.ndarray],
) -> dict[str, Any]:
    """Run Stages 1 -> 2 -> 3 synchronously (executed in worker thread)."""
    settings = resolve(settings, mode)
    run_cfg, params_cfg = settings["run"], settings["params"]
    return_clock, holding, delay = run_cfg["returnClock"], run_cfg["holding"], run_cfg["delay"]
    eligible = _eligible(panel, run_cfg)
    fwd_returns, decision_times, settlement_times = panel.forward_returns(
        holding=holding, delay=delay, return_clock=return_clock,
    )
    extremes, scale, neutralize_mode = run_cfg["extremes"], run_cfg["scale"], run_cfg["neutralize"]

    if mode == "formula":
        formula_text = settings.get("formula") or ""
        gen = generate_formula(
            panel,
            formula_text,
            eligible,
            extremes=extremes,
            scale=scale,
            neutralize_mode=neutralize_mode,
        )
    elif mode == "multi_factor":
        gen = generate_multi_factor(
            panel,
            upstream_factors,
            fwd_returns,
            eligible,
            delay=delay,
            holding=holding,
            return_clock=return_clock,
            settlement_times=settlement_times,
            weighting=params_cfg["weighting"],
            window=params_cfg["window"],
            min_valid_days=params_cfg["minValidDays"],
            negative_ic=params_cfg["negativeIc"],
            min_coverage=params_cfg["minCoverage"],
            pre_extremes=extremes,
            pre_scale=scale,
            pre_neutralize=neutralize_mode,
            post_scale=params_cfg["postScale"],
        )
    elif mode == "tabular_ml":
        gen = _model(panel, params_cfg, upstream_factors, fwd_returns, decision_times, settlement_times)
        if extremes != "none" or scale != "none" or neutralize_mode != "none":
            gen["raw"] = gen["signal"].copy()
            gen["signal"] = preprocess_cross_section(
                gen["signal"],
                eligible,
                extremes=extremes,
                scale=scale,
                neutralize_mode=neutralize_mode,
                panel=panel,
            )
    elif mode == "code":
        if not code_source:
            raise ValueError("Signal code mode requires a source file defining compute(data).")
        raw_sig = execute_signal_code(code_source, panel, params=params_cfg)
        sig = preprocess_cross_section(
            raw_sig,
            eligible,
            extremes=extremes,
            scale=scale,
            neutralize_mode=neutralize_mode,
            panel=panel,
        )
        gen = {"mode": "code", "raw": raw_sig, "signal": sig}
    else:
        raise ValueError(f"Unsupported signal mode: {mode!r}")

    if not np.isfinite(gen["signal"]).any():
        raise ValueError(t("No usable scores. Check the data, filters and lookback."))
    ev = evaluate_signal(
        panel,
        gen["signal"],
        fwd_returns,
        holding=holding,
        delay=delay,
        return_clock=return_clock,
        n_groups=run_cfg["groups"],
        cost_bps=run_cfg["costBps"],
        borrow_pct=run_cfg["borrowPct"],
        portfolio_mode=run_cfg.get("portfolioMode", "auto"),
        include_funding=run_cfg.get("includeFunding", True),
        include_stamp_duty=run_cfg.get("includeStampDuty", True),
        enforce_price_limits=run_cfg.get("enforcePriceLimits", True),
        generator_extra=gen,
        settings_snapshot=settings,
    )
    return {"forward": fwd_returns, "generator": gen, "evaluation": ev, "panel": panel, "returnClock": return_clock}


def _persist_signal_artifacts(
    run_dir: Path,
    pipeline_out: dict[str, Any],
    *,
    precheck_args: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Write the durable numeric tables. The run owns the report projection."""
    tables_dir = run_dir / "tables"
    tables_dir.mkdir(parents=True, exist_ok=True)

    panel: SignalPanel = pipeline_out["panel"]
    gen = pipeline_out["generator"]
    ev = pipeline_out["evaluation"]
    sig = gen["signal"]

    ev["dailyTable"].to_parquet(tables_dir / "daily.parquet", index=False)

    # Expiry is computed from the expected calendar, including omissions. The
    # evaluation table is the only table carrying future outcomes.
    rows, cols = np.nonzero(np.isfinite(sig))
    inst_ids = np.array([i["instrumentId"] for i in panel.info["instruments"]])
    expiry = np.column_stack([expiry_ms(panel, j) for j in range(panel.shape[1])])
    values = pd.DataFrame({
        "date": np.asarray(_format_bar_dates(panel))[rows],
        "instrument": inst_ids[cols],
        "symbol": np.asarray(panel.columns)[cols],
        "value": sig[rows, cols],
        "barOpenAt": pd.to_datetime(panel.bar_opens[rows, cols], unit="ms", utc=True),
        "availableAt": pd.to_datetime(panel.close_times[rows], unit="ms", utc=True),
        "validUntil": pd.to_datetime(expiry[rows, cols], unit="ms", utc=True),
    })
    values.to_parquet(tables_dir / "values.parquet", index=False, row_group_size=8192)
    values["forwardReturn"] = pipeline_out["forward"][rows, cols]
    if "sourceWindow" in gen:
        values["sourceWindow"] = gen["sourceWindow"][rows]
    values.sort_values(["date", "value"], ascending=[True, False], inplace=True)
    values.to_parquet(tables_dir / "crossSection.parquet", index=False, row_group_size=8192)

    if gen.get("windows"):
        pd.DataFrame(gen["windows"]).to_parquet(tables_dir / "windows.parquet", index=False)

    warnings_out: list[dict[str, Any]] = []
    ic_tab = ev["tabs"]["ic"]
    if ic_tab.get("constantDayNotice"):
        warnings_out.append({"kind": "constant_predictions", "message": ic_tab["constantDayNotice"]})
    if panel.stale_removed:
        warnings_out.append({
            "kind": "stale_symbols_removed",
            "symbols": sorted(panel.stale_removed.keys()),
            "message": t("{count} symbol(s) removed after >= 20 trading days without updates.", count=len(panel.stale_removed)),
        })
    if panel.delisted_last_bar:
        warnings_out.append({
            "kind": "delisted_symbols",
            "symbols": sorted(panel.delisted_last_bar.keys()),
            "message": t("{count} delisted symbol(s) settled at last valid close.", count=len(panel.delisted_last_bar)),
        })
    ret_tab = ev["tabs"]["returns"]
    if ret_tab.get("fundingMarkFallbackNotice"):
        warnings_out.append({"kind": "funding_mark_fallback", "message": ret_tab["fundingMarkFallbackNotice"]})
    if ret_tab.get("premiumDerivedNotice"):
        warnings_out.append({"kind": "premium_derived", "message": ret_tab["premiumDerivedNotice"]})
    seen_codes: set[str] = {str(w.get("code") or w.get("kind") or "") for w in warnings_out}
    for fw in (panel.info.get("warnings") or ()):
        if isinstance(fw, dict) and fw.get("message"):
            w_code = str(fw.get("code") or fw.get("kind") or "")
            if w_code and w_code in seen_codes:
                continue
            if w_code:
                seen_codes.add(w_code)
            warnings_out.append({
                "kind": w_code or "freeze_warning",
                **({} if not w_code else {"code": w_code}),
                **{k: v for k, v in fw.items() if k not in ("kind", "code")},
            })
    if (
        isinstance(precheck_args, dict)
        and precheck_args.get("liquidationsWarning")
        and "liquidations_partial_coverage" not in seen_codes
    ):
        warnings_out.append({
            "kind": "liquidations_partial_coverage",
            "code": "liquidations_partial_coverage",
            "message": str(precheck_args["liquidationsWarning"]),
        })
    return ev["metrics"], warnings_out


async def compute_signal(record, args, services):
    mode = record["settings"]["mode"]
    settings = resolve(record["settings"], mode)
    if mode == "code":
        check_project_inputs(services.source, record["entry"], settings["params"])
    freeze_id = record["freezeId"]
    coverage = services.freeze_store.get(freeze_id)["meta"].get("coverage") or {}
    run_dir = services.run_store.run_dir(record["id"])
    req_metrics = _requested_signal_metrics(settings, mode)
    hydrated_extras = args.get("hydratedSignalExtras") if isinstance(args, dict) else None
    panel = await asyncio.to_thread(
        _load_freeze_panel,
        services,
        freeze_id,
        membership_root=services.root,
        adjustment=settings["data"]["adjustment"],
        requested_metrics=req_metrics,
        extra_overrides=hydrated_extras,
    )
    require_signal_rules(panel, settings["run"])

    upstream_factors = await asyncio.to_thread(_upstream, services, settings, panel)
    code_source = services.entry(record) if mode == "code" else None
    pipeline_out = await asyncio.to_thread(
        _execute_signal_pipeline,
        panel,
        mode=mode,
        settings=settings,
        code_source=code_source,
        upstream_factors=upstream_factors,
    )
    metrics, warnings_out = await asyncio.to_thread(
        _persist_signal_artifacts, run_dir, pipeline_out, precheck_args=args if isinstance(args, dict) else None,
    )

    symbols_info = {
        "requested": coverage.get("requested", len(panel.columns)),
        "used": len(panel.columns),
        "dropped": coverage.get("droppedSample") or [],
        "instruments": panel.info.get("instruments") or [],
    }
    return {"metrics": metrics, "symbols": symbols_info, "warnings": warnings_out,
            "sections": pipeline_out["evaluation"]["tabs"], "effectiveSettings": settings}


async def analyze_signal_lookahead(
    run: dict[str, Any],
    services,
    call,
    *,
    args: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """On-demand truncation lookahead check for Signal `code` mode, persisted as a non-blocking badge."""
    settings = run.get("settings") or {}
    mode = settings.get("mode")
    if mode != "code":
        raise ContractError("invalid_input", t("Lookahead check applies to Signal code mode runs only."))
    freeze_id = run.get("freezeId")
    if not freeze_id:
        raise ContractError("conflict", t("This run does not have a frozen data snapshot."))

    code_source = services.entry(run)
    hydrated_extras = args.get("hydratedSignalExtras") if isinstance(args, dict) else None
    panel = await asyncio.to_thread(
        _load_freeze_panel,
        services,
        freeze_id,
        membership_root=services.root,
        adjustment=(settings.get("data") or {}).get("adjustment", "split_dividend"),
        extra_overrides=hydrated_extras,
    )
    await asyncio.to_thread(_upstream, services, settings, panel)
    _eligible(panel, resolve(settings, mode)["run"])

    badge = await asyncio.to_thread(
        check_signal_lookahead,
        code_source,
        panel,
        params=settings.get("params") or {},
    )
    return {
        "runId": run["id"],
        "kind": "lookahead",
        "data": badge,
        "summary": build_run_summary_card(run, run.get("metrics") or {}),
    }


async def publish_signal_run(
    run: dict[str, Any],
    args: dict[str, Any],
    services,
    *,
    source_kind: str = "run",
    extra_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Publish a completed Signal run's `values.parquet` into the 3-table immutable snapshot library."""
    if run.get("state") != COMPLETED:
        raise ContractError("conflict", t("Only a completed signal run can be published."))
    values_path = services.run_store.run_dir(run["id"]) / "tables" / "values.parquet"
    if not values_path.is_file():
        raise ContractError("not_found", t("Signal values table for this run is missing."))
    frame = await asyncio.to_thread(pd.read_parquet, values_path)
    if frame.empty or not np.isfinite(frame["value"]).any():
        raise ContractError("invalid_input", t("A signal without finite scores cannot be published."))
    src_dir = services.run_store.run_dir(run["id"]) / "source"
    return services.library.publish_from_frame(
        kind="signal",
        name=args.get("name") or run.get("name"),
        item_id=args.get("itemId"),
        values=frame,
        source_kind=source_kind,
        object_id=run.get("objectId"),
        run_id=run["id"],
        workspace_id=run.get("workspaceId"),
        freeze_id=run.get("freezeId"),
        meta={
            "settings": run.get("settings") or {},
            "entry": run.get("entry") or "signal.py",
            "metrics": run.get("metrics") or {},
            "note": args.get("note"),
            **(extra_meta or {}),
        },
        source_dir=src_dir if src_dir.is_dir() else None,
        report=run.get("sections"),
    )
