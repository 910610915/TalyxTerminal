"""Vectorized ``(T, N)`` panel alignment for SignalPanel, Strategy bar-view, and Notebook ResearchData."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from .catalog import (
    DYNAMIC_DEPENDENCIES,
    DYNAMIC_VALUATION_METRICS,
    DYNAMIC_VALUATION_SET,
    MS_TO_NS,
    RAW_FIN_NAME_PREFIX,
    STANDARD_STORED_METRICS,
    STANDARD_STORED_SET,
)
from .dataset import FundamentalsDataset, SymbolFundamentals
from .math import (
    EffectiveSharesSchedule,
    FactRow,
    TrailingDivSchedule,
    compile_effective_shares_schedule,
    compile_pit_fact_schedule,
    compile_trailing_div_schedule,
)


def _vectorize_fact_schedule(
    rows: tuple[FactRow, ...],
    cutoffs_ns: Any,
    cadence: str,
    *,
    count_stale: bool = False,
    is_monotonic: bool = False,
) -> tuple[Any, int]:
    """Vectorized PIT fact alignment over a compiled ``PitFactSchedule``."""
    import numpy as np

    t_len = int(cutoffs_ns.shape[0])
    out = np.full(t_len, np.nan, dtype=np.float64)
    if not rows or t_len == 0:
        return out, 0

    sched = compile_pit_fact_schedule(rows, cadence, presorted=True)
    n_seg = len(sched.starts_ns)
    if n_seg == 0:
        return out, 0

    if is_monotonic:
        # O(n_seg * log T) instead of O(T * log n_seg): binary-search ~20 segment starts into T bars.
        starts_arr = np.asarray(sched.starts_ns, dtype=np.int64)
        stales_arr = np.asarray(sched.stale_ns, dtype=np.int64)
        seg_starts = np.searchsorted(cutoffs_ns, starts_arr, side="left")
        stale_ends = np.searchsorted(cutoffs_ns, stales_arr, side="right")
        vals = sched.vals
        stale_hits = 0
        for seg_i in range(n_seg):
            b0 = int(seg_starts[seg_i])
            if b0 >= t_len:
                break
            b1 = int(seg_starts[seg_i + 1]) if (seg_i + 1) < n_seg else t_len
            if b1 <= b0:
                continue
            bv = int(stale_ends[seg_i])
            if bv > b1:
                bv = b1
            if bv > b0:
                out[b0:bv] = vals[seg_i]
            if count_stale and b1 > bv:
                stale_hits += b1 - (bv if bv > b0 else b0)
        return out, stale_hits

    starts = np.asarray(sched.starts_ns, dtype=np.int64)
    vals = np.asarray(sched.vals, dtype=np.float64)
    stales = np.asarray(sched.stale_ns, dtype=np.int64)

    idx = np.searchsorted(starts, cutoffs_ns, side="right") - 1
    has_seg = idx >= 0
    if not np.any(has_seg):
        return out, 0

    active_idx = idx[has_seg]
    active_cutoffs = cutoffs_ns[has_seg]
    not_stale = active_cutoffs <= stales[active_idx]
    stale_hits = int(np.count_nonzero(~not_stale)) if count_stale else 0

    valid_vals = np.where(not_stale, vals[active_idx], np.nan)
    out[has_seg] = valid_vals
    return out, stale_hits


def _vectorize_fx(
    dataset: FundamentalsDataset,
    from_ccy: str,
    to_ccy: str,
    cutoffs_ns: Any,
) -> Any:
    """Vectorized causal FX rate ``1 from_ccy = rate * to_ccy`` aligned to ``cutoffs_ns``."""
    import numpy as np

    t_len = int(cutoffs_ns.shape[0])
    src = (from_ccy or "").upper().strip()
    dst = (to_ccy or "").upper().strip()
    if not src or not dst or src == dst:
        return np.ones(t_len, dtype=np.float64)

    def _to_usd_vec(ccy: str) -> np.ndarray | None:
        if ccy == "USD":
            return np.ones(t_len, dtype=np.float64)
        series = dataset.fx_usd_per_ccy.get(ccy)
        if series is None and ccy in ("CNH", "CNY"):
            series = dataset.fx_usd_per_ccy.get("CNY" if ccy == "CNH" else "CNH")
        if series is None:
            return None
        times_arr = np.asarray(series[0], dtype=np.int64)
        rates_arr = np.asarray(series[1], dtype=np.float64)
        pos = np.searchsorted(times_arr, cutoffs_ns, side="right") - 1
        vec = np.full(t_len, np.nan, dtype=np.float64)
        ok = pos >= 0
        if np.any(ok):
            vec[ok] = rates_arr[pos[ok]]
        return vec

    r_src = _to_usd_vec(src)
    r_dst = _to_usd_vec(dst)
    if r_src is None or r_dst is None:
        return np.full(t_len, np.nan, dtype=np.float64)
    valid = np.isfinite(r_src) & (r_src > 0.0) & np.isfinite(r_dst) & (r_dst > 0.0)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(valid, r_src / r_dst, np.nan)


def _vectorize_effective_shares(
    sched: EffectiveSharesSchedule,
    cutoffs_ns: Any,
) -> Any:
    import numpy as np

    t_len = int(cutoffs_ns.shape[0])
    out = np.full(t_len, np.nan, dtype=np.float64)
    if not sched.starts_ns or t_len == 0:
        return out
    starts = np.asarray(sched.starts_ns, dtype=np.int64)
    vals = np.asarray(sched.eff_shares, dtype=np.float64)
    pos = np.searchsorted(starts, cutoffs_ns, side="right") - 1
    ok = pos >= 0
    if np.any(ok):
        out[ok] = vals[pos[ok]]
    return out


def _vectorize_trailing_divs(
    dataset: FundamentalsDataset,
    sym_rec: SymbolFundamentals,
    cutoffs_ns: Any,
    div_sched: TrailingDivSchedule | None,
) -> tuple[Any, Any]:
    import numpy as np

    t_len = int(cutoffs_ns.shape[0])
    if div_sched is not None:
        div_sum = np.full(t_len, np.nan, dtype=np.float64)
        has_act = np.zeros(t_len, dtype=bool)
        if div_sched.starts_ns and t_len > 0:
            starts = np.asarray(div_sched.starts_ns, dtype=np.int64)
            sums = np.asarray(div_sched.div_sums, dtype=np.float64)
            flags = np.asarray(div_sched.has_actions, dtype=bool)
            pos = np.searchsorted(starts, cutoffs_ns, side="right") - 1
            ok = pos >= 0
            if np.any(ok):
                div_sum[ok] = sums[pos[ok]]
                has_act[ok] = flags[pos[ok]]
        return div_sum, has_act

    # Cross-currency cash dividends: group by dividend currency (typically 1-2), compile native
    # TrailingDivSchedule per currency, and multiply active bars by vectorized causal FX.
    trd_ccy = (sym_rec.trade_currency or "").upper()
    first_known = min(d.known_at_ns for d in sym_rec.dividends)
    has_act = cutoffs_ns >= first_known
    div_sum = np.where(has_act, 0.0, np.nan)
    by_ccy: dict[str, list[Any]] = {}
    for d in sym_rec.dividends:
        dccy = (d.currency or "").upper() or trd_ccy
        by_ccy.setdefault(dccy, []).append(d)
    for dccy, sub_divs in by_ccy.items():
        sub_sched = compile_trailing_div_schedule(
            sub_divs,
            sym_rec.splits,
            trade_currency=None,
            tz_name=sym_rec.timezone,
        )
        if sub_sched is None or not sub_sched.starts_ns:
            continue
        starts = np.asarray(sub_sched.starts_ns, dtype=np.int64)
        sums = np.asarray(sub_sched.div_sums, dtype=np.float64)
        pos = np.searchsorted(starts, cutoffs_ns, side="right") - 1
        sub_val = np.zeros(t_len, dtype=np.float64)
        ok = pos >= 0
        if np.any(ok):
            picked = sums[pos[ok]]
            sub_val[ok] = np.where(np.isfinite(picked), picked, 0.0)
        nonzero = has_act & (sub_val > 0.0)
        if not np.any(nonzero):
            continue
        if dccy and trd_ccy and dccy != trd_ccy:
            fx_vec = _vectorize_fx(dataset, dccy, trd_ccy, cutoffs_ns)
            div_sum[nonzero] = div_sum[nonzero] + sub_val[nonzero] * fx_vec[nonzero]
        else:
            div_sum[nonzero] = div_sum[nonzero] + sub_val[nonzero]
    return div_sum, has_act


def eval_symbol_dynamic_vector(
    dataset: FundamentalsDataset,
    sym_rec: SymbolFundamentals,
    metric: str,
    cutoffs_ns: Any,
    col_px: Any,
    stored_cols: dict[str, Any],
    *,
    shares_sched: EffectiveSharesSchedule | None = None,
    div_sched: TrailingDivSchedule | None = None,
    mcap_vec: Any = None,
    fx_vec: Any = None,
) -> Any:
    """Vectorized evaluation of one dynamic valuation metric (#30-#37) for a single symbol."""
    import numpy as np

    t_len = int(cutoffs_ns.shape[0])
    nan_vec = np.full(t_len, np.nan, dtype=np.float64)
    valid_px = np.isfinite(col_px) & (col_px > 0.0)
    if not np.any(valid_px):
        return nan_vec

    if metric == "dividend_yield":
        if div_sched is None and sym_rec.dividends:
            div_sched = compile_trailing_div_schedule(
                sym_rec.dividends,
                sym_rec.splits,
                trade_currency=sym_rec.trade_currency,
                tz_name=sym_rec.timezone,
            )
        if sym_rec.dividends:
            div_sum, has_act = _vectorize_trailing_divs(dataset, sym_rec, cutoffs_ns, div_sched)
        else:
            div_sum = nan_vec
            has_act = np.zeros(t_len, dtype=bool)

        out = np.full(t_len, np.nan, dtype=np.float64)
        act_ok = has_act & valid_px & np.isfinite(div_sum)
        with np.errstate(divide="ignore", invalid="ignore"):
            if np.any(act_ok):
                out[act_ok] = div_sum[act_ok] / col_px[act_ok]

        if not sym_rec.adr_guard and np.any(~has_act):
            div_paid = stored_cols.get("dividends_paid_ttm")
            if div_paid is not None:
                if mcap_vec is None:
                    sh_sched = shares_sched or compile_effective_shares_schedule(
                        sym_rec.shares,
                        sym_rec.splits,
                        tz_name=sym_rec.timezone,
                        reporting_cadence=sym_rec.reporting_cadence,
                    )
                    eff_sh = _vectorize_effective_shares(sh_sched, cutoffs_ns)
                    mcap_vec = np.where(valid_px & np.isfinite(eff_sh) & (eff_sh > 0.0), col_px * eff_sh, np.nan)
                if fx_vec is None:
                    fx_vec = _vectorize_fx(dataset, sym_rec.reporting_currency, sym_rec.trade_currency, cutoffs_ns)
                fb_ok = (
                    (~has_act)
                    & np.isfinite(mcap_vec)
                    & (mcap_vec > 0.0)
                    & np.isfinite(fx_vec)
                    & (fx_vec > 0.0)
                    & np.isfinite(div_paid)
                    & (div_paid >= 0.0)
                )
                if np.any(fb_ok):
                    with np.errstate(divide="ignore", invalid="ignore"):
                        out[fb_ok] = (div_paid[fb_ok] * fx_vec[fb_ok]) / mcap_vec[fb_ok]
        return out

    if sym_rec.adr_guard:
        return nan_vec

    if mcap_vec is None:
        sh_sched = shares_sched or compile_effective_shares_schedule(
            sym_rec.shares,
            sym_rec.splits,
            tz_name=sym_rec.timezone,
            reporting_cadence=sym_rec.reporting_cadence,
        )
        eff_sh = _vectorize_effective_shares(sh_sched, cutoffs_ns)
        mcap_vec = np.where(valid_px & np.isfinite(eff_sh) & (eff_sh > 0.0), col_px * eff_sh, np.nan)

    if metric == "market_cap":
        return mcap_vec

    if fx_vec is None:
        fx_vec = _vectorize_fx(dataset, sym_rec.reporting_currency, sym_rec.trade_currency, cutoffs_ns)

    base_ok = np.isfinite(mcap_vec) & (mcap_vec > 0.0) & np.isfinite(fx_vec) & (fx_vec > 0.0)
    if not np.any(base_ok):
        return nan_vec

    with np.errstate(divide="ignore", invalid="ignore"):
        if metric == "pe_ttm":
            dep = stored_cols.get("net_income_ttm")
            if dep is None:
                return nan_vec
            denom = dep * fx_vec
            return np.where(base_ok & np.isfinite(denom) & (denom > 0.0), mcap_vec / denom, np.nan)
        if metric == "pb_mrq":
            dep = stored_cols.get("book_value_mrq")
            if dep is None:
                return nan_vec
            denom = dep * fx_vec
            return np.where(base_ok & np.isfinite(denom) & (denom > 0.0), mcap_vec / denom, np.nan)
        if metric == "ps_ttm":
            dep = stored_cols.get("revenue_ttm")
            if dep is None:
                return nan_vec
            denom = dep * fx_vec
            return np.where(base_ok & np.isfinite(denom) & (denom > 0.0), mcap_vec / denom, np.nan)
        if metric == "pcf_ttm":
            dep = stored_cols.get("ocf_ttm")
            if dep is None:
                return nan_vec
            denom = dep * fx_vec
            return np.where(base_ok & np.isfinite(denom) & (denom > 0.0), mcap_vec / denom, np.nan)
        if metric == "ev_ebitda":
            nd = stored_cols.get("net_debt_mrq")
            eb = stored_cols.get("ebitda_ttm")
            if nd is None or eb is None:
                return nan_vec
            denom = eb * fx_vec
            ok = base_ok & np.isfinite(nd) & np.isfinite(denom) & (denom > 0.0)
            return np.where(ok, (mcap_vec + nd * fx_vec) / denom, np.nan)
        if metric == "fcf_yield":
            fcf = stored_cols.get("fcf_ttm")
            if fcf is None:
                return nan_vec
            return np.where(base_ok & np.isfinite(fcf), (fcf * fx_vec) / mcap_vec, np.nan)
    return nan_vec


def align_fundamentals_panel(
    dataset: FundamentalsDataset,
    *,
    columns: list[str],
    bar_closes_ms: Any,
    close_times_ms: Any,
    raw_close: Any,
    requested_metrics: Iterable[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Vectorized PIT fundamentals alignment onto a ``(T, N)`` panel with exact Market parity.

    Returns ``(grids_by_field_name, diagnostics_meta)`` where ``grids_by_field_name`` maps
    canonical metric names (e.g. ``"pe_ttm"``, ``"revenue_ttm"``, ``"raw_fin.my_alias"``)
    to ``(T, N)`` float64 numpy arrays.
    """
    import numpy as np

    raw_px = np.asarray(raw_close, dtype=np.float64)
    t_len, n_cols = raw_px.shape
    closes_2d = np.asarray(bar_closes_ms, dtype=np.int64)
    closes_1d = np.asarray(close_times_ms, dtype=np.int64)

    if requested_metrics is None:
        want_std = list(STANDARD_STORED_METRICS)
        want_dyn = list(DYNAMIC_VALUATION_METRICS)
        want_raw = list(dataset.raw_aliases)
    else:
        want_std = []
        want_dyn = []
        want_raw = []
        for item in requested_metrics:
            key = str(item).strip()
            if key.startswith("$"):
                key = key[1:]
            if key in STANDARD_STORED_SET and key not in want_std:
                want_std.append(key)
            elif key in DYNAMIC_VALUATION_SET and key not in want_dyn:
                want_dyn.append(key)
            elif key.startswith(RAW_FIN_NAME_PREFIX):
                alias = key[len(RAW_FIN_NAME_PREFIX):]
                if alias not in want_raw:
                    want_raw.append(alias)

    needed_stored_set = set(want_std)
    for dm in want_dyn:
        needed_stored_set.update(DYNAMIC_DEPENDENCIES.get(dm, ()))
    eval_stored = [m for m in STANDARD_STORED_METRICS if m in needed_stored_set]

    out: dict[str, np.ndarray] = {}
    for m in want_std:
        out[m] = np.full((t_len, n_cols), np.nan, dtype=np.float64)
    for m in want_dyn:
        out[m] = np.full((t_len, n_cols), np.nan, dtype=np.float64)
    for alias in want_raw:
        out[f"{RAW_FIN_NAME_PREFIX}{alias}"] = np.full((t_len, n_cols), np.nan, dtype=np.float64)

    if t_len == 0 or n_cols == 0:
        return out, dataset.summary_meta(stale_decayed_count=0)

    stale_decayed_count = 0
    want_non_div_dyn = any(dm != "dividend_yield" for dm in want_dyn)
    want_div = "dividend_yield" in want_dyn

    for j, col in enumerate(columns):
        iid = dataset.resolve_id(col)
        if iid is None:
            continue
        sym_rec = dataset.by_id.get(iid)
        if sym_rec is None:
            continue

        col_px = raw_px[:, j]
        col_bar_close = closes_2d[:, j] if closes_2d.ndim == 2 else closes_1d
        valid_bar = np.isfinite(col_px) & (col_bar_close > 0)
        cutoffs_ns = np.where(valid_bar, col_bar_close, closes_1d) * MS_TO_NS
        is_mono = t_len <= 1 or bool(np.all(cutoffs_ns[1:] >= cutoffs_ns[:-1]))

        stored_cols: dict[str, np.ndarray] = {}
        for m in eval_stored:
            rows = sym_rec.facts_by_metric.get(m)
            if not rows:
                continue
            vec, s_hits = _vectorize_fact_schedule(
                rows, cutoffs_ns, sym_rec.reporting_cadence, count_stale=True, is_monotonic=is_mono
            )
            stale_decayed_count += s_hits
            stored_cols[m] = vec
            if m in out:
                out[m][:, j] = vec

        for alias in want_raw:
            rows = sym_rec.raw_facts_by_alias.get(alias)
            if not rows:
                continue
            vec, _ = _vectorize_fact_schedule(
                rows, cutoffs_ns, sym_rec.reporting_cadence, count_stale=False, is_monotonic=is_mono
            )
            out[f"{RAW_FIN_NAME_PREFIX}{alias}"][:, j] = vec

        if not want_dyn:
            continue

        # Share mcap & fx computation across all requested dynamic metrics for this symbol.
        mcap_vec = None
        fx_vec = None
        if not sym_rec.adr_guard and (want_non_div_dyn or (want_div and not sym_rec.dividends)):
            sh_sched = compile_effective_shares_schedule(
                sym_rec.shares,
                sym_rec.splits,
                tz_name=sym_rec.timezone,
                reporting_cadence=sym_rec.reporting_cadence,
            )
            eff_sh = _vectorize_effective_shares(sh_sched, cutoffs_ns)
            valid_px = np.isfinite(col_px) & (col_px > 0.0)
            mcap_vec = np.where(valid_px & np.isfinite(eff_sh) & (eff_sh > 0.0), col_px * eff_sh, np.nan)
        if not sym_rec.adr_guard and any(dm != "market_cap" for dm in want_dyn):
            fx_vec = _vectorize_fx(dataset, sym_rec.reporting_currency, sym_rec.trade_currency, cutoffs_ns)

        for dm in want_dyn:
            out[dm][:, j] = eval_symbol_dynamic_vector(
                dataset,
                sym_rec,
                dm,
                cutoffs_ns,
                col_px,
                stored_cols,
                mcap_vec=mcap_vec,
                fx_vec=fx_vec,
            )

    return out, dataset.summary_meta(stale_decayed_count=stale_decayed_count)
