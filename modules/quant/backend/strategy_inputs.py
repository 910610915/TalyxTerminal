"""Assemble strategy prices, trading terms and auxiliary series from a single manifest."""
from __future__ import annotations

from datetime import date
from typing import Any

import numpy as np
import pandas as pd
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ..native.strategy_engine.market_data import (
    MarketData,
    build_market_data,
    compute_exact_multipliers,
    compute_session_ids,
)
from ..native.strategy_engine.types import EngineConfig, InstrumentSpec
from . import strategy_settings
from .research_calendar import require_clocks
from .strategy_inputs_market import (
    align_corporate_actions,
    align_funding_events,
    align_reference_ohlc,
    align_session_price_limits,
    build_bar_timeline,
    build_fx_rate_matrices,
    populate_bar_arrays,
)
from .strategy_inputs_signals import (
    SessionTimeBounds,
    align_bar_signals,
    build_tick_signals,
    load_temp_signal_frame,
    resolve_benchmark_for_run,
    resolve_risk_free_for_run,
    session_time_bounds_from_freeze,
)
from .strategy_specs import (
    _parse_delisted_ns,
    _spec_from_instrument,
    build_engine_config,
    build_tick_specs_and_config,
    load_extra_series_from_freeze,
    load_tick_aux_data_from_freeze,
    prepare_tick_report_context,
    resolve_tick_benchmark,
    resolve_tick_risk_free,
)

__all__ = [
    "_parse_delisted_ns",
    "_spec_from_instrument",
    "SessionTimeBounds",
    "build_engine_config",
    "build_tick_signals",
    "build_tick_specs_and_config",
    "load_extra_series_from_freeze",
    "load_tick_aux_data_from_freeze",
    "load_market_data_from_freeze",
    "load_temp_signal_frame",
    "prepare_tick_report_context",
    "require_corporate_actions_for_freeze",
    "resolve_benchmark_for_run",
    "resolve_risk_free_for_run",
    "resolve_tick_benchmark",
    "resolve_tick_risk_free",
    "session_time_bounds_from_freeze",
]


_UNSET = object()


def require_corporate_actions_for_freeze(
    info: dict[str, Any] | None,
    *,
    ca_extra: Any = _UNSET,
    freeze_id: str | None = None,
) -> None:
    """Block reusing a legacy snapshot lacking ``corporate_actions`` for adjustment-eligible equities.

    Only checks extra presence (``"corporate_actions" not in extras`` / ``ca_extra is None``);
    never checks ``not byInstrument`` so zero-dividend stocks and Taiwan equities pass cleanly.
    """
    if not isinstance(info, dict):
        return
    meta = info.get("meta") if isinstance(info.get("meta"), dict) else info
    instruments = meta.get("instruments") or ()
    if not any(isinstance(inst, dict) and inst.get("adjustmentEligible") for inst in instruments):
        return
    extras_meta = meta.get("extras")
    if not isinstance(extras_meta, dict):
        extras_meta = info.get("extras")
    has_in_meta = isinstance(extras_meta, dict) and "corporate_actions" in extras_meta
    has_extra = (ca_extra is not None) if ca_extra is not _UNSET else has_in_meta
    if not has_extra:
        raise ContractError(
            "unavailable",
            t(
                "Frozen snapshot {freeze_id} is missing corporate actions data required for equity strategies. "
                "Re-freeze the dataset to run.",
                freeze_id=str(freeze_id or ""),
            ),
            details={"code": "missing_corporate_actions", "freezeId": freeze_id},
        )


def _resolve_daily_annualization(
    is_multi_cal: bool,
    n_bars: int,
    close_ns: np.ndarray,
    specs: list[InstrumentSpec],
    info: dict[str, Any],
) -> int:
    if is_multi_cal and n_bars >= 2:
        union_days = np.unique((close_ns - 1) // 86_400_000_000_000 + 719163)
        span_days = max(1, int(union_days[-1] - union_days[0]) + 1)
        if len(union_days) >= 30 and span_days >= 45:
            density = round(len(union_days) * 365.25 / span_days)
            return int(max(250, min(365, density)))
        return 365 if any(sp.calendar_id in ("24_7", "CRYPTO", "UTC") for sp in specs) else 252
    return int(info["dailyAnnualization"] if "dailyAnnualization" in info else info["annualization"])


def _apply_adjustment_and_membership(
    md: MarketData,
    df: pd.DataFrame,
    specs: list[InstrumentSpec],
    tl: dict[str, Any],
    adjustment: str,
) -> None:
    md.known_times_ns = tl["known_ns"]
    if adjustment in ("raw", "split"):
        md.total_return_close = md.bwd_close
        md.mp = np.ones_like(md.mp) if adjustment == "raw" else md.mv
        if adjustment == "raw":
            md.mv = np.ones_like(md.mv)
        md.mp_all_ones = bool(np.all(md.mp == 1))
        md.mv_all_ones = bool(np.all(md.mv == 1))
        md.bwd_open = md.raw_open * md.mp
        md.bwd_high = md.raw_high * md.mp
        md.bwd_low = md.raw_low * md.mp
        md.bwd_close = md.raw_close * md.mp
        md.bwd_volume = md.raw_volume / md.mv
    if "isMember" in df:
        is_multi_cal: bool = tl["is_multi_cal"]
        idx_col = "closeAt" if is_multi_cal else "openAt"
        idx_vals = (tl["close_ns"] // 1_000_000) if is_multi_cal else tl["unique_times_ms"]
        md.membership = (
            df.pivot(index=idx_col, columns="column", values="isMember")
            .reindex(index=idx_vals, columns=[sp.symbol for sp in specs])
            .eq(True)
            .to_numpy(dtype=bool)
        )


def load_market_data_from_freeze(
    freeze_store: Any,
    freeze_id: str,
    run_cfg: dict[str, Any],
    *,
    terms_by_id: dict[str, dict[str, Any]] | None = None,
    corporate_actions_payload: dict[str, list[dict[str, Any]]] | None = None,
    funding_payload: dict[str, list[dict[str, Any]]] | None = None,
    signals_frames: dict[str, pd.DataFrame] | None = None,
    adjustment: str = "split_dividend",
    data_extras: list[str] | tuple[str, ...] | None = None,
) -> tuple[MarketData, EngineConfig, dict[str, Any]]:
    """Build contiguous 2D ``MarketData`` + ``EngineConfig`` from a global ``DataFreezeStore`` entry."""
    df, info = freeze_store.read_bars(freeze_id)
    if df.empty:
        raise ContractError("no_data", t("Frozen bars dataset {freeze_id} is empty.", freeze_id=freeze_id))

    info = dict(info)
    instruments = info["instruments"]
    _, eff_run = strategy_settings.resolve(instruments, run_cfg, terms_by_id=terms_by_id)
    explicit_costs = (
        {k for k, v in (run_cfg.get("costs") or {}).items() if v is not None}
        if isinstance(run_cfg, dict)
        else set()
    )
    spec_footnotes: list[dict[str, Any]] = []
    specs = [
        _spec_from_instrument(
            inst,
            eff_run,
            (terms_by_id or {}).get(inst.get("instrumentId") or ""),
            explicit_costs=explicit_costs,
            footnotes=spec_footnotes,
            terms_checked=terms_by_id is not None,
        )
        for inst in instruments
    ]
    info["specFootnotes"] = spec_footnotes
    sym_to_idx = {inst["column"]: i for i, inst in enumerate(instruments)}

    clocks = require_clocks(info, df)
    tl = build_bar_timeline(df, specs, clocks, info)
    df = tl["df"]
    bars = populate_bar_arrays(df, sym_to_idx, tl, len(specs))

    fx_rates_arr, tax_fx_rates_arr, margin_fx_rates_arr = build_fx_rate_matrices(
        freeze_store=freeze_store,
        freeze_id=freeze_id,
        eff_run=eff_run,
        specs=specs,
        ro=bars["ro"],
        rc=bars["rc"],
        open_ns=tl["open_ns"],
        bar_open_2d=tl["bar_open_2d"],
    )

    bar_open_2d = tl["bar_open_2d"]
    session_ids = compute_session_ids(
        bar_open_2d if tl["is_multi_cal"] and bar_open_2d is not None else tl["open_ns"],
        specs,
    )
    ca_by_sym = align_corporate_actions(
        specs,
        corporate_actions_payload,
        session_ids,
        bars["valid_ohlc"],
        tl["open_ns"],
        tl["close_ns"],
        bars["rc"],
        is_multi_cal=tl["is_multi_cal"],
        bar_open_2d=bar_open_2d,
    )
    fe_by_sym = align_funding_events(specs, funding_payload)
    lower_lim, upper_lim = align_session_price_limits(specs, terms_by_id, session_ids, tl["n_bars"])
    signals_dict = align_bar_signals(signals_frames, instruments, specs, tl["open_ns"], tl["known_ns"])

    mp_arr: np.ndarray = bars["mp"]
    mv_arr: np.ndarray = bars["mv"]
    mp_arg: np.ndarray | None = mp_arr
    mv_arg: np.ndarray | None = mv_arr
    if any(ca_by_sym):
        if bool(np.all(mp_arr == 1.0)) and bool(np.all(mv_arr == 1.0)):
            mp_arg = None
            mv_arg = None
        else:
            valid_mask = bars["valid_ohlc"]
            calc_mp, calc_mv = compute_exact_multipliers(
                tl["open_ns"], bars["rc"], valid_mask, ca_by_sym, session_ids=session_ids
            )
            for s in range(len(specs)):
                if ca_by_sym[s] and bool(np.all(mp_arr[:, s] == 1.0)) and bool(np.all(mv_arr[:, s] == 1.0)):
                    mp_arr[:, s] = calc_mp[:, s]
                    mv_arr[:, s] = calc_mv[:, s]

    extra_series = load_extra_series_from_freeze(freeze_store, freeze_id)
    liq_grids: dict[str, np.ndarray] = {}
    has_liq_extra = (
        "liquidations" in (info.get("extras") or {})
        or "liquidations" in (data_extras or ())
    )
    if has_liq_extra:
        from ..native.signal_engine.liquidations import align_causal_flow_matrix

        if hasattr(freeze_store, "read_liquidations_extra"):
            liq_extra = freeze_store.read_liquidations_extra(freeze_id)
        else:
            liq_extra = (
                (freeze_store.read_extra_table(freeze_id, "liquidations") if hasattr(freeze_store, "read_extra_table") else None)
                or freeze_store.read_extra(freeze_id, "liquidations")
            )
        if liq_extra is not None:
            bo_ms = (bar_open_2d if bar_open_2d is not None else tl["open_ns"]) // 1_000_000
            bc_ms = (tl["bar_close_2d"] if tl["bar_close_2d"] is not None else tl["close_ns"]) // 1_000_000
            aligned_liq = align_causal_flow_matrix(
                liq_extra,
                bo_ms,
                bc_ms,
                [sp.symbol for sp in specs],
                info,
                valid_mask=bars["valid_ohlc"],
            )
            if aligned_liq is not None:
                liq_grids = aligned_liq
    fundamentals_ds = None
    if "financials" in (info.get("extras") or {}):
        from ..native.fundamentals import load_fundamentals_from_freeze

        ca_arg = {"byInstrument": corporate_actions_payload} if isinstance(corporate_actions_payload, dict) else None
        fundamentals_ds = load_fundamentals_from_freeze(
            freeze_store, freeze_id, info, ca_extra=ca_arg
        )
    mark_ohlc = align_reference_ohlc(
        "mark", freeze_store=freeze_store, freeze_id=freeze_id, eff_run=eff_run,
        specs=specs, sym_to_idx=sym_to_idx, df=df, bars=bars, tl=tl, info=info,
        data_extras=data_extras,
    )
    index_ohlc = align_reference_ohlc(
        "index", freeze_store=freeze_store, freeze_id=freeze_id, eff_run=eff_run,
        specs=specs, sym_to_idx=sym_to_idx, df=df, bars=bars, tl=tl, info=info,
        data_extras=data_extras,
    )
    premium_ohlc = align_reference_ohlc(
        "premium", freeze_store=freeze_store, freeze_id=freeze_id, eff_run=eff_run,
        specs=specs, sym_to_idx=sym_to_idx, df=df, bars=bars, tl=tl, info=info,
        data_extras=data_extras,
    )

    md = build_market_data(
        specs=specs,
        session_calendar=[date.fromisoformat(day).toordinal() for day in tl["calendar_sessions"]],
        open_times_ns=tl["open_ns"],
        close_times_ns=tl["close_ns"],
        raw_open=bars["ro"],
        raw_high=bars["rh"],
        raw_low=bars["rl"],
        raw_close=bars["rc"],
        raw_volume=bars["rv"],
        raw_turnover=bars["rt"],
        buy_volume=bars["buy_vol"],
        sell_volume=bars["sell_vol"],
        delta=bars["delta"],
        spread=bars["spread"],
        liq_long=liq_grids.get("liq_long"),
        liq_short=liq_grids.get("liq_short"),
        liq_total=liq_grids.get("liq_total"),
        liq_net=liq_grids.get("liq_net"),
        liq_count=liq_grids.get("liq_count"),
        mp=mp_arg,
        mv=mv_arg,
        mark_ohlc=mark_ohlc,
        index_ohlc=index_ohlc,
        premium_ohlc=premium_ohlc,
        lower_limit=lower_lim,
        upper_limit=upper_lim,
        corporate_actions=ca_by_sym,
        funding_events=fe_by_sym,
        signals=signals_dict,
        extra_series=extra_series,
        fundamentals=fundamentals_ds,
        bar_open_times_ns=bar_open_2d,
        bar_close_times_ns=tl["bar_close_2d"],
        bar_known_times_ns=tl["bar_known_2d"],
        fx_rates=fx_rates_arr,
        tax_fx_rates=tax_fx_rates_arr,
        margin_fx_rates=margin_fx_rates_arr,
    )
    _apply_adjustment_and_membership(md, df, specs, tl, adjustment)
    if "intelligence" in info.get("extras", {}):
        md.intelligence = freeze_store.read_extra(freeze_id, "intelligence")["records"]

    daily_ann = _resolve_daily_annualization(tl["is_multi_cal"], tl["n_bars"], tl["close_ns"], specs, info)
    rf_spec = eff_run.get("riskFree") or {"basis": "zero"}
    rf_per_day = float(rf_spec.get("pct") or 0.0) / 100.0 / float(daily_ann) if rf_spec.get("basis") == "fixed" else 0.0
    cfg = build_engine_config(eff_run, annualization=daily_ann, risk_free_per_day=rf_per_day)
    return md, cfg, info
