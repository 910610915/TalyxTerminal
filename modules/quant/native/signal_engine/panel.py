"""Stage 1 (Inputs) of the unified Signal Research 3-stage engine.

Implements:
- Loading from unified global read-only freeze (`bars.parquet` + `info.json` + optional extras)
- Exact float64 `mp`/`mv` adjustment coordinates and real `$vwap` (never `(H+L+C)/3`)
- Unique filtering rules:
  - Delisting (`delistedAt`/`retiredAt`): forward return settles at last valid close <= delistedAt,
    immediately removed from `member` afterward (zero `ffill` continuation).
  - Per-symbol `calendarId` suspension (never across peers' union).
  - Long stale (`>= 20` trading days on own calendar without data): removed from `member`.
  - Configurable IPO / new-listing filter (default 60 trading days).
  - Cross-sectional low-liquidity filter (default bottom 20% by 20-bar dollar volume).
- Explicit return clock switch: `close_to_close` (default) vs `next_open_to_next_open`.
"""
from __future__ import annotations

import math
import warnings
from copy import copy
from typing import Any

import numpy as np
import pandas as pd

from .. import capabilities as CAP
from .. import formula as F
from ..market_facts import column_aliases, released_indices, trading_segments
from ..market_facts import instant_ms as _parse_optional_ms
from .liquidations import (
    LIQUIDATION_FIELDS,
    align_causal_flow_matrix,
    normalize_liquidations_extra,
    truncate_liquidations_extra,
)
from .liquidations import safe_tf_ms as _safe_tf_ms

STALE_TRADING_DAYS = 20
DEFAULT_NEW_LISTING_DAYS = 60
DEFAULT_LIQUIDITY_WINDOW = 20
DEFAULT_ILLIQUID_PERCENTILE = 0.20
RETURN_CLOCKS = ("close_to_close", "next_open_to_next_open")

# Canonical multi-column derivative signal field mappings (mirrors run_data_plan.DERIVATIVE_SIGNAL_FIELDS).
DERIVATIVE_FIELD_SPECS: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
    "open_interest": (
        ("open_interest", ("value", "openInterest")),
        ("open_interest_value", ("valueQuote",)),
    ),
    "taker_volume": (
        ("taker_volume", ("ratio", "buySellRatio")),
    ),
    "long_short_account_ratio": (
        ("long_short_account_ratio", ("ratio", "longShortRatio")),
        ("long_account_ratio", ("longAccount",)),
        ("short_account_ratio", ("shortAccount",)),
    ),
    "top_trader_account_ratio": (
        ("top_trader_account_ratio", ("ratio", "longShortRatio")),
        ("top_trader_long_account", ("longAccount",)),
        ("top_trader_short_account", ("shortAccount",)),
    ),
    "top_trader_position_ratio": (
        ("top_trader_position_ratio", ("ratio", "longShortRatio")),
        ("top_trader_long_position", ("longPosition",)),
        ("top_trader_short_position", ("shortPosition",)),
    ),
}

DERIVED_RATIO_SHARES: dict[str, tuple[str, str, str]] = {
    "long_short_account_ratio": ("long_short_account_ratio", "long_account_ratio", "short_account_ratio"),
    "top_trader_account_ratio": ("top_trader_account_ratio", "top_trader_long_account", "top_trader_short_account"),
    "top_trader_position_ratio": ("top_trader_position_ratio", "top_trader_long_position", "top_trader_short_position"),
}

MARGIN_FIELD_SPECS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("margin_balance", ("financingBalance",)),
    ("margin_buy", ("financingBuy",)),
    ("margin_net_buy", ("financingNetBuy",)),
    ("short_balance", ("lendingBalance",)),
    ("margin_total", ("totalBalance",)),
)

REF_OHLC_EXTRAS: tuple[str, ...] = ("mark", "index", "premium")

ALIGNED_EXTRA_FIELDS: frozenset[str] = frozenset({
    "buy_volume", "sell_volume", "delta", "spread",
    *(fname for specs in DERIVATIVE_FIELD_SPECS.values() for fname, _ in specs),
    *LIQUIDATION_FIELDS,
    "funding_rate",
    "mark_open", "mark_high", "mark_low", "mark_close",
    "index_open", "index_high", "index_low", "index_close",
    "premium", "premium_open", "premium_high", "premium_low", "premium_close",
    "is_st",
    *(fname for fname, _ in MARGIN_FIELD_SPECS),
})


def _extract_by_instrument(extra: Any) -> dict[str, Any]:
    if not isinstance(extra, dict):
        return {}
    by_inst = extra.get("byInstrument")
    if isinstance(by_inst, dict):
        return by_inst
    return {}


def align_causal_extra_matrix(
    extra: dict[str, Any] | None,
    close_times: np.ndarray,
    columns: list[str],
    info: dict[str, Any] | None,
    value_keys: tuple[str, ...],
    *,
    time_keys: tuple[str, ...] = ("knownAt", "time"),
    require_time_keys: bool = False,
) -> np.ndarray | None:
    """Align a frozen time-series extra into a strictly causal ``(T, N)`` float64 array."""
    by_inst = _extract_by_instrument(extra)
    if not by_inst:
        return None
    t_len, n_cols = len(close_times), len(columns)
    if t_len == 0 or n_cols == 0:
        return None
    aliases = column_aliases((info or {}).get("instruments") or [], columns)
    grid = np.full((t_len, n_cols), np.nan, dtype=np.float64)
    any_val = False
    for key, rows in by_inst.items():
        if not isinstance(rows, list) or not rows:
            continue
        target_cols = (
            list(range(n_cols))
            if key == "__global__"
            else ([aliases[str(key)]] if str(key) in aliases else [])
        )
        if not target_cols:
            continue
        parsed: list[tuple[int, float]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            ts: int | None = None
            for tk in time_keys:
                raw_ts = row.get(tk)
                if raw_ts is not None and raw_ts != "":
                    ts = _parse_optional_ms(raw_ts)
                    if ts is not None:
                        break
            if ts is None:
                if require_time_keys:
                    continue
                ts = 0
            val: float | None = None
            for vk in value_keys:
                if vk in row and row[vk] is not None:
                    raw_v = row[vk]
                    if isinstance(raw_v, bool):
                        val = 1.0 if raw_v else 0.0
                        break
                    try:
                        fv = float(raw_v)
                    except (TypeError, ValueError):
                        continue
                    if np.isfinite(fv):
                        val = fv
                        break
            if val is not None:
                parsed.append((int(ts), val))
        if not parsed:
            continue
        parsed.sort(key=lambda item: item[0])
        times = np.asarray([p[0] for p in parsed], dtype=np.int64)
        vals = np.asarray([p[1] for p in parsed], dtype=np.float64)
        pos = released_indices(times, close_times)
        aligned = np.where(pos >= 0, vals[np.maximum(pos, 0)], np.nan)
        for c_idx in target_cols:
            grid[:, c_idx] = aligned
            any_val = True
    return grid if any_val else None


def parse_st_extra(
    extra: Any,
    close_times: np.ndarray,
    columns: list[str],
    info: dict[str, Any] | None = None,
) -> tuple[np.ndarray, np.ndarray] | None:
    """Align frozen CN ``st`` extra into ``(is_st_float_grid, st_bool_mask)`` with strict causality.

    Non-CN columns remain ``NaN`` in the float grid and ``False`` in ``st_bool_mask``.
    CN columns default to ``0.0`` when ``st`` extra is present and no ST flag is active yet.
    """
    if extra is None or not isinstance(extra, dict):
        return None
    t_len, n_cols = len(close_times), len(columns)
    if t_len == 0 or n_cols == 0:
        return None
    instruments = (info or {}).get("instruments") or []
    by_col = {
        str(item.get("column") or item.get("displaySymbol") or item.get("instrumentId") or ""): item
        for item in instruments
        if isinstance(item, dict)
    }
    cn_mask = np.zeros(n_cols, dtype=bool)
    for j, col in enumerate(columns):
        inst = by_col.get(str(col))
        if inst is not None:
            cn_mask[j] = CAP.classify_instrument(inst).market == "CN"
        else:
            upper = str(col).upper()
            cn_mask[j] = upper.endswith((".SH", ".SS", ".SZ", ".BJ"))

    raw_mat = align_causal_extra_matrix(
        extra,
        close_times,
        columns,
        info,
        value_keys=("isST", "isSt", "is_st", "st", "value"),
        time_keys=("knownAt", "effectiveAt", "date", "time"),
        require_time_keys=True,
    )
    grid = np.full((t_len, n_cols), np.nan, dtype=np.float64)
    if cn_mask.any():
        grid[:, cn_mask] = 0.0
    if raw_mat is not None:
        finite_cn = cn_mask[None, :] & np.isfinite(raw_mat)
        grid[finite_cn] = np.where(raw_mat[finite_cn] > 0.5, 1.0, 0.0)
    st_mask = cn_mask[None, :] & np.isfinite(grid) & (grid > 0.5)
    return grid, st_mask


def parse_funding_events(
    extra: Any,
    columns: list[str],
    info: dict[str, Any] | None = None,
) -> dict[int, list[dict[str, Any]]]:
    """Extract sorted per-column funding settlement events ``{time, rate, mark}``."""
    by_inst = _extract_by_instrument(extra)
    if not by_inst:
        return {}
    aliases = column_aliases((info or {}).get("instruments") or [], columns)
    out: dict[int, list[dict[str, Any]]] = {}
    for key, rows in by_inst.items():
        if not isinstance(rows, list) or not rows:
            continue
        c_idx = aliases.get(str(key))
        if c_idx is None:
            continue
        events: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            t_ms = _parse_optional_ms(row.get("time"))
            raw_rate = row.get("rate")
            if t_ms is None or raw_rate is None:
                continue
            try:
                rate_f = float(raw_rate)
            except (TypeError, ValueError):
                continue
            if not np.isfinite(rate_f):
                continue
            raw_mark = row.get("mark")
            mark_f: float | None = None
            if raw_mark is not None and not isinstance(raw_mark, bool):
                try:
                    mf = float(raw_mark)
                    if np.isfinite(mf) and mf > 0.0:
                        mark_f = mf
                except (TypeError, ValueError):
                    mark_f = None
            events.append({"time": int(t_ms), "rate": rate_f, "mark": mark_f})
        if events:
            events.sort(key=lambda ev: ev["time"])
            out[c_idx] = events
    return out


def parse_terms_by_col(
    extra: Any,
    columns: list[str],
    info: dict[str, Any] | None = None,
) -> dict[int, dict[str, Any]]:
    """Map frozen ``limits`` (Market terms) payload to per-column dicts."""
    by_inst = _extract_by_instrument(extra)
    if not by_inst:
        return {}
    aliases = column_aliases((info or {}).get("instruments") or [], columns)
    out: dict[int, dict[str, Any]] = {}
    for key, item in by_inst.items():
        if not isinstance(item, dict):
            continue
        c_idx = aliases.get(str(key))
        if c_idx is not None:
            out[c_idx] = item
    return out


def align_extras_to_grid(
    extras: dict[str, Any],
    *,
    close_times: np.ndarray,
    columns: list[str],
    info: dict[str, Any] | None = None,
    open_times: np.ndarray | None = None,
    bar_opens: np.ndarray | None = None,
    bar_closes: np.ndarray | None = None,
    valid_mask: np.ndarray | None = None,
) -> dict[str, Any]:
    """Causally align all research/derivative/reference/funding/ST/margin/derived extras onto ``(T, N)``.

    Single source of truth shared by ``SignalPanel`` (workbench & notebook) and ``ResearchData``.
    """
    fields: dict[str, np.ndarray] = {}
    st_mask: np.ndarray | None = None
    funding_events: dict[int, list[dict[str, Any]]] = {}
    terms_by_col: dict[int, dict[str, Any]] = {}
    premium_provenance: dict[str, str] = {}

    # 1. Derivative multi-column extras
    for dkind, field_specs in DERIVATIVE_FIELD_SPECS.items():
        extra_blob = extras.get(dkind)
        if not isinstance(extra_blob, dict):
            continue
        for fname, vkeys in field_specs:
            mat = align_causal_extra_matrix(extra_blob, close_times, columns, info, vkeys)
            if mat is not None:
                fields[fname] = mat
        share_spec = DERIVED_RATIO_SHARES.get(dkind)
        if share_spec is not None and share_spec[0] in fields:
            ratio_f, long_f, short_f = share_spec
            r_mat = fields[ratio_f]
            valid = np.isfinite(r_mat) & (r_mat >= 0.0)
            derived_long = np.where(valid, r_mat / (1.0 + np.where(valid, r_mat, 0.0)), np.nan)
            derived_short = np.where(valid, 1.0 / (1.0 + np.where(valid, r_mat, 0.0)), np.nan)
            if long_f in fields:
                fields[long_f] = np.where(np.isfinite(fields[long_f]), fields[long_f], derived_long)
            elif np.isfinite(derived_long).any():
                fields[long_f] = derived_long
            if short_f in fields:
                fields[short_f] = np.where(np.isfinite(fields[short_f]), fields[short_f], derived_short)
            elif np.isfinite(derived_short).any():
                fields[short_f] = derived_short

    # 2. Derived values
    derived_blob = _extract_by_instrument(extras.get("derived_value"))
    for alias, spec_payload in derived_blob.items():
        mat = align_causal_extra_matrix(spec_payload, close_times, columns, info, ("value",))
        if mat is not None:
            fields[f"derived.{alias}"] = mat

    # 3. Funding rate (strictly causal: settlement time <= bar close) + raw events for portfolio settlement
    funding_extra = extras.get("funding")
    if isinstance(funding_extra, dict):
        fr_mat = align_causal_extra_matrix(
            funding_extra, close_times, columns, info,
            value_keys=("rate",), time_keys=("time",), require_time_keys=True,
        )
        if fr_mat is not None:
            fields["funding_rate"] = fr_mat
        funding_events = parse_funding_events(funding_extra, columns, info)

    # 4. Reference OHLC bars: mark / index / premium (strictly causal by closeTime fallback time)
    for ref_kind in REF_OHLC_EXTRAS:
        ref_extra = extras.get(ref_kind)
        if not isinstance(ref_extra, dict):
            continue
        for ohlc in ("open", "high", "low", "close"):
            mat = align_causal_extra_matrix(
                ref_extra, close_times, columns, info,
                value_keys=(ohlc,), time_keys=("closeTime", "time"), require_time_keys=True,
            )
            if mat is not None:
                fields[f"{ref_kind}_{ohlc}"] = mat
        if ref_kind == "premium":
            if "premium_close" in fields:
                fields["premium"] = fields["premium_close"]
            raw_prov = ref_extra.get("provenance")
            if isinstance(raw_prov, dict):
                aliases = column_aliases((info or {}).get("instruments") or [], columns)
                for key, prov_val in raw_prov.items():
                    c_idx = aliases.get(str(key))
                    label = columns[c_idx] if c_idx is not None else str(key)
                    premium_provenance[label] = str(prov_val)

    # 5. CN ST status (strictly causal knownAt <= bar close)
    st_extra = extras.get("st")
    if isinstance(st_extra, dict):
        parsed_st = parse_st_extra(st_extra, close_times, columns, info)
        if parsed_st is not None:
            st_grid, st_mask = parsed_st
            fields["is_st"] = st_grid

    # 6. CN A-share margin trading (strictly causal knownAt <= bar close, T+1 15:00 CST)
    margin_extra = extras.get("margin")
    if isinstance(margin_extra, dict):
        for fname, vkeys in MARGIN_FIELD_SPECS:
            mat = align_causal_extra_matrix(
                margin_extra, close_times, columns, info,
                value_keys=vkeys, time_keys=("knownAt",), require_time_keys=True,
            )
            if mat is not None:
                fields[fname] = mat

    # 7. Market trading terms / limits (stamp duty & price limit sessions)
    limits_extra = extras.get("limits")
    if isinstance(limits_extra, dict):
        terms_by_col = parse_terms_by_col(limits_extra, columns, info)

    # 8. Perpetual liquidations (strict causal interval flow alignment, NEVER step-hold)
    liq_extra = extras.get("liquidations")
    if liq_extra is not None:
        t_len = len(close_times)
        n_cols = len(columns)
        if bar_closes is not None:
            bc_eff = np.asarray(bar_closes, dtype=np.int64)
        else:
            bc_eff = np.broadcast_to(np.asarray(close_times, dtype=np.int64)[:, None], (t_len, n_cols))
        if bar_opens is not None:
            bo_eff = np.asarray(bar_opens, dtype=np.int64)
        elif open_times is not None:
            bo_eff = np.broadcast_to(np.asarray(open_times, dtype=np.int64)[:, None], (t_len, n_cols))
        else:
            step_ms = _safe_tf_ms((info or {}).get("timeframe"))
            if step_ms is None and t_len >= 2:
                diffs = np.diff(np.asarray(close_times, dtype=np.int64))
                pos_diffs = diffs[diffs > 0]
                step_ms = int(np.median(pos_diffs)) if pos_diffs.size else 86_400_000
            step_ms = step_ms or 86_400_000
            bo_eff = bc_eff - int(step_ms)
        liq_grids = align_causal_flow_matrix(liq_extra, bo_eff, bc_eff, columns, info, valid_mask=valid_mask)
        if liq_grids is not None:
            fields.update(liq_grids)

    return {
        "fields": fields,
        "st_mask": st_mask,
        "funding_events": funding_events,
        "terms_by_col": terms_by_col,
        "premium_provenance": premium_provenance,
    }


def attach_panel_extras(
    panel: SignalPanel,
    extras: dict[str, Any],
) -> None:
    """Attach all frozen extras causally onto a ``SignalPanel`` (shared by workbench and notebook)."""
    industry_extra = extras.get("industry")
    if industry_extra is not None:
        panel.industry = parse_industry_extra(
            industry_extra, panel.dates, panel.columns, panel.info, close_times=panel.close_times,
        )
    shares_extra = extras.get("shares")
    if shares_extra is not None:
        panel.shares = parse_shares_extra(
            shares_extra, panel.dates, panel.columns, panel.info, close_times=panel.close_times,
            ca_extra=extras.get("corporate_actions"),
        )
    close_ref = panel.fields.get("raw_close")
    if close_ref is None:
        close_ref = panel.fields.get("close")
    valid_bar_mask = np.isfinite(close_ref) if close_ref is not None else None
    aligned = align_extras_to_grid(
        extras,
        close_times=panel.close_times,
        columns=panel.columns,
        info=panel.info,
        open_times=panel.open_times,
        bar_opens=panel.bar_opens,
        bar_closes=panel.bar_closes,
        valid_mask=valid_bar_mask,
    )
    for key, mat in aligned["fields"].items():
        panel.fields[key] = mat
    if aligned["st_mask"] is not None:
        panel.st_mask = aligned["st_mask"]
    if aligned["funding_events"]:
        panel.funding_events = aligned["funding_events"]
    if aligned["terms_by_col"]:
        panel.terms_by_col = aligned["terms_by_col"]
    if aligned["premium_provenance"]:
        panel.premium_provenance = aligned["premium_provenance"]
    for key, val in extras.items():
        if val is not None:
            if key == "liquidations":
                norm_liq = normalize_liquidations_extra(val)
                panel.raw_extras[key] = norm_liq if norm_liq is not None else val
            else:
                panel.raw_extras[key] = val


def normalize_return_clock(clock: str | None) -> str:
    """Normalize return clock identifier (`open_to_open` accepted as alias for `next_open_to_next_open`)."""
    raw = (clock or "close_to_close").strip().lower()
    if raw == "close_to_close":
        return "close_to_close"
    if raw in ("next_open_to_next_open", "open_to_open"):
        return "next_open_to_next_open"
    raise ValueError(f"Unsupported returnClock: {clock!r}; expected 'close_to_close' or 'next_open_to_next_open'.")


def parse_industry_extra(
    extra: Any,
    dates: pd.DatetimeIndex,
    columns: list[str],
    info: dict[str, Any] | None = None,
    *,
    close_times: np.ndarray | None = None,
) -> pd.DataFrame | None:
    """Convert frozen ``industry`` extra (DataFrame/Series/dict or ``DataFreezeStore.read_extra`` JSON) to wide DataFrame."""
    if extra is None:
        return None
    if isinstance(extra, (pd.DataFrame, pd.Series)):
        return _industry_frame(extra, dates, columns)
    if isinstance(extra, dict) and "byInstrument" not in extra and "items" not in extra:
        return _industry_frame(extra, dates, columns)
    if not isinstance(extra, dict):
        return _industry_frame(extra, dates, columns)

    t_len, n_cols = len(dates), len(columns)
    if t_len == 0 or n_cols == 0:
        return None
    col_map = column_aliases((info or {}).get("instruments", []), columns)
    bar_ms = (
        np.asarray(close_times, dtype=np.int64)
        if close_times is not None
        else (dates.as_unit("ns").asi8 // 1_000_000)
    )
    rows_by_col: dict[int, list[dict[str, Any]]] = {}
    by_inst = extra.get("byInstrument")
    if isinstance(by_inst, dict) and by_inst:
        for key, items in by_inst.items():
            c_idx = col_map.get(str(key))
            if isinstance(items, str):
                if c_idx is not None:
                    rows_by_col.setdefault(c_idx, []).append({"name": items})
                continue
            for row in items or []:
                if not isinstance(row, dict):
                    continue
                target = c_idx if c_idx is not None else col_map.get(str(row.get("instrumentId") or row.get("symbol") or ""))
                if target is not None:
                    rows_by_col.setdefault(target, []).append(row)
    elif isinstance(extra.get("items"), list):
        for row in extra["items"]:
            if not isinstance(row, dict):
                continue
            target = col_map.get(str(row.get("instrumentId") or row.get("symbol") or row.get("column") or ""))
            if target is not None:
                rows_by_col.setdefault(target, []).append(row)

    grid = np.full((t_len, n_cols), None, dtype=object)
    any_filled = False
    for c_idx, items in rows_by_col.items():
        level_at = np.full(t_len, np.inf)

        def _sort_key(r: dict[str, Any]) -> int:
            ms = _parse_optional_ms(r.get("knownAt") or r.get("from") or r.get("date"))
            return -1 if ms is None else ms

        for row in sorted(items, key=_sort_key):
            label = row.get("name") or row.get("industry") or row.get("sector") or row.get("code")
            if label is None or str(label).strip() == "":
                continue
            label_s = str(label).strip()
            mask = np.ones(len(bar_ms), dtype=bool)
            known = _parse_optional_ms(row.get("knownAt"))
            if known is not None:
                mask &= bar_ms >= known
            start = _parse_optional_ms(row.get("start") or row.get("from") or row.get("date"))
            end = _parse_optional_ms(row.get("end") or row.get("until"))
            labels = dates.as_unit("ms").asi8
            if start is not None:
                mask &= labels >= start
            if end is not None:
                mask &= labels <= (end + 86_399_999 if row.get("end") else end)
            level = int(row["level"]) if isinstance(row.get("level"), (int, np.integer)) else 0
            mask &= level <= level_at
            if mask.any():
                level_at[mask] = level
                grid[mask, c_idx] = label_s
                any_filled = True

    if not any_filled:
        return None
    return pd.DataFrame(grid, index=dates, columns=columns)


def parse_shares_extra(
    extra: Any,
    dates: pd.DatetimeIndex,
    columns: list[str],
    info: dict[str, Any] | None = None,
    *,
    close_times: np.ndarray | None = None,
    ca_extra: dict[str, Any] | None = None,
) -> np.ndarray | None:
    """Convert frozen ``shares`` extra (Arrow Table, DataFrame, ndarray, or legacy JSON) to causal ``(T, N)`` float64 array.

    Accepts all total share kinds (``total``, ``basic``, ``common``, ``shares_outstanding``, ``outstanding``),
    excludes float-only rows, and applies causal split-forward adjustment via ``info['factors']`` / ``ca_extra``
    using exchange-local date comparison (matching ``fundamentals.effective_pit_shares``).
    """
    from ..fundamentals import (
        _FLOAT_SHARE_KINDS,
        MS_TO_NS,
        ShareObservation,
        _extract_actions_maps,
        _inst_timezone,
        _parse_ts_ns,
        compile_effective_shares_schedule,
    )

    if extra is None:
        return None
    if isinstance(extra, pd.DataFrame):
        if "instrumentId" in extra.columns and "shares" in extra.columns:
            by_inst_df: dict[str, list[dict[str, Any]]] = {}
            iids = extra["instrumentId"].tolist()
            dates_col = extra["date"].tolist() if "date" in extra.columns else [None] * len(iids)
            shares_col = extra["shares"].tolist()
            kinds_col = extra["kind"].tolist() if "kind" in extra.columns else ["total"] * len(iids)
            known_col = extra["knownAt"].tolist() if "knownAt" in extra.columns else dates_col
            for iid, dt_v, sh_v, k_v, kn_v in zip(iids, dates_col, shares_col, kinds_col, known_col, strict=True):
                if iid is None or sh_v is None:
                    continue
                by_inst_df.setdefault(str(iid), []).append({
                    "instrumentId": str(iid),
                    "date": dt_v,
                    "shares": sh_v,
                    "kind": k_v,
                    "knownAt": kn_v,
                })
            extra = {"kind": "shares", "byInstrument": by_inst_df}
        else:
            return extra.reindex(index=dates, columns=columns).to_numpy(dtype=np.float64)
    if isinstance(extra, np.ndarray):
        return np.asarray(extra, dtype=np.float64)
    if hasattr(extra, "column_names") and hasattr(extra, "to_pydict"):
        cols = extra.to_pydict()
        by_inst_tbl: dict[str, list[dict[str, Any]]] = {}
        iids = cols.get("instrumentId") or []
        dates_col = cols.get("date") or []
        shares_col = cols.get("shares") or []
        kinds_col = cols.get("kind") or ["total"] * len(iids)
        known_col = cols.get("knownAt") or dates_col
        for iid, dt_v, sh_v, k_v, kn_v in zip(iids, dates_col, shares_col, kinds_col, known_col, strict=True):
            if iid is None or sh_v is None:
                continue
            by_inst_tbl.setdefault(str(iid), []).append({
                "instrumentId": str(iid),
                "date": dt_v,
                "shares": sh_v,
                "kind": k_v,
                "knownAt": kn_v,
            })
        extra = {"kind": "shares", "byInstrument": by_inst_tbl}
    if not isinstance(extra, dict):
        return None

    t_len, n_cols = len(dates), len(columns)
    if t_len == 0 or n_cols == 0:
        return None
    instruments = (info or {}).get("instruments") or []
    calendars = (info or {}).get("calendars") or {}
    col_map = column_aliases(instruments, columns)
    col_iid: dict[int, str] = {}
    inst_tz_by_id: dict[str, str] = {}
    for inst in instruments:
        if not isinstance(inst, dict) or not inst.get("instrumentId"):
            continue
        iid = str(inst["instrumentId"])
        inst_tz_by_id[iid] = _inst_timezone(inst, calendars)
        c_idx = col_map.get(iid)
        if c_idx is None:
            c_idx = col_map.get(str(inst.get("column") or ""))
        if c_idx is not None:
            col_iid[c_idx] = iid
    splits_map, _ = _extract_actions_maps(ca_extra, (info or {}).get("factors"), inst_tz_by_id)

    bar_ms = (
        np.asarray(close_times, dtype=np.int64)
        if close_times is not None
        else (dates.as_unit("ns").asi8 // 1_000_000)
    )
    bar_ns = bar_ms * MS_TO_NS
    rows_by_col: dict[int, list[dict[str, Any]]] = {}
    by_inst = extra.get("byInstrument")
    if isinstance(by_inst, dict) and by_inst:
        for key, items in by_inst.items():
            c_idx = col_map.get(str(key))
            if isinstance(items, (int, float, np.integer, np.floating)) and not isinstance(items, bool):
                if c_idx is not None:
                    rows_by_col.setdefault(c_idx, []).append({"shares": float(items)})
                continue
            for row in items or []:
                if not isinstance(row, dict):
                    continue
                target = c_idx if c_idx is not None else col_map.get(str(row.get("instrumentId") or row.get("symbol") or ""))
                if target is not None:
                    rows_by_col.setdefault(target, []).append(row)
    elif isinstance(extra.get("items"), list):
        for row in extra["items"]:
            if not isinstance(row, dict):
                continue
            target = col_map.get(str(row.get("instrumentId") or row.get("symbol") or row.get("column") or ""))
            if target is not None:
                rows_by_col.setdefault(target, []).append(row)
    else:
        for key, val in extra.items():
            c_idx = col_map.get(str(key))
            if c_idx is not None and isinstance(val, (int, float, np.integer, np.floating)) and not isinstance(val, bool):
                rows_by_col.setdefault(c_idx, []).append({"shares": float(val)})

    grid = np.full((t_len, n_cols), np.nan, dtype=np.float64)
    for c_idx, items in rows_by_col.items():
        use_items = [
            r for r in items
            if str(r.get("kind") or "").strip().lower() not in _FLOAT_SHARE_KINDS
        ]
        iid = col_iid.get(c_idx, "")
        tz_name = inst_tz_by_id.get(iid, "UTC")
        col_splits = splits_map.get(iid, ())
        obs_list: list[ShareObservation] = []
        static_val: float | None = None
        for row in use_items:
            raw_v = row.get("shares") if row.get("shares") is not None else row.get("value")
            if raw_v is None or isinstance(raw_v, bool):
                continue
            try:
                val = float(raw_v)
            except (TypeError, ValueError):
                continue
            if not (np.isfinite(val) and val > 0.0):
                continue
            dt_ns = _parse_ts_ns(row.get("date") or row.get("knownAt"), tz_name=tz_name)
            k_ns = _parse_ts_ns(row.get("knownAt") or row.get("date"), tz_name=tz_name)
            if dt_ns is None or k_ns is None:
                static_val = val
            else:
                obs_list.append(
                    ShareObservation(
                        date_ns=dt_ns,
                        shares=val,
                        kind=str(row.get("kind") or "total"),
                        known_at_ns=k_ns,
                    )
                )
        if static_val is not None:
            grid[:, c_idx] = static_val
        if obs_list:
            sched = compile_effective_shares_schedule(
                obs_list, col_splits, tz_name=tz_name, reporting_cadence=None
            )
            if sched.starts_ns:
                starts_arr = np.asarray(sched.starts_ns, dtype=np.int64)
                vals_arr = np.asarray(sched.eff_shares, dtype=np.float64)
                pos = np.searchsorted(starts_arr, bar_ns, side="right") - 1
                valid_pos = pos >= 0
                if valid_pos.any():
                    grid[valid_pos, c_idx] = vals_arr[pos[valid_pos]]

    return grid if np.isfinite(grid).any() else None


_FUND_SEC_TYPES: frozenset[str] = frozenset({
    "etf",
    "mutual_fund",
    "closed_end_fund",
    "leveraged_etf",
})


def _inst_lookup_keys(inst: dict[str, Any]) -> tuple[str, ...]:
    keys: list[str] = []
    for field in ("instrumentId", "column", "displaySymbol", "symbol"):
        val = inst.get(field)
        if isinstance(val, str) and val and val not in keys:
            keys.append(val)
    for raw_in in inst.get("inputs") or ():
        if isinstance(raw_in, str) and raw_in and raw_in not in keys:
            keys.append(raw_in)
    return tuple(keys)


def _lookup_by_inst(by_inst: dict[str, Any], inst: dict[str, Any]) -> tuple[bool, Any]:
    for key in _inst_lookup_keys(inst):
        if key in by_inst:
            return True, by_inst[key]
    return False, None


def _st_rev_is_bad(rev: Any) -> bool:
    if not isinstance(rev, dict):
        return False
    if rev.get("unavailable"):
        return True
    prob = rev.get("problem")
    if isinstance(prob, dict) and bool(prob):
        return True
    if isinstance(prob, str) and bool(prob.strip()):
        return True
    return False


def _st_rev_is_good(rev: Any) -> bool:
    if not isinstance(rev, dict) or _st_rev_is_bad(rev):
        return False
    return bool(
        rev.get("source")
        or rev.get("sourceId")
        or int(rev.get("revision") or 0) > 0
        or rev.get("covered") is True
    )


def _st_extra_covers(
    st_extra: Any,
    cn_insts: list[dict[str, Any]],
    *,
    revisions: dict[str, Any] | None = None,
) -> bool:
    """Return True when ``st_extra`` validly covers CN instruments (an empty list ``[]`` for clean stocks is valid)."""
    if not isinstance(st_extra, dict):
        return False
    by_inst = st_extra.get("byInstrument")
    if not isinstance(by_inst, dict):
        return False

    rev_by_id: dict[str, Any] = {}
    if isinstance(revisions, dict):
        for iid, rev_map in revisions.items():
            if isinstance(rev_map, dict) and "st" in rev_map:
                rev_by_id[str(iid)] = rev_map["st"]
    raw_cov = st_extra.get("coverage")
    if isinstance(raw_cov, list):
        for item in raw_cov:
            if isinstance(item, dict) and item.get("instrumentId"):
                rev_by_id.setdefault(str(item["instrumentId"]), item)
    elif isinstance(raw_cov, dict):
        for iid, item in raw_cov.items():
            rev_by_id.setdefault(str(iid), item)

    any_in_by_inst = False
    for inst in cn_insts:
        iid = str(inst.get("instrumentId") or "")
        found, _rows = _lookup_by_inst(by_inst, inst)
        if found:
            any_in_by_inst = True
        elif iid in rev_by_id:
            if not _st_rev_is_good(rev_by_id[iid]):
                return False
        elif rev_by_id:
            return False

    if any_in_by_inst:
        return True
    if st_extra.get("covered") is True:
        return True
    return bool(cn_insts) and all(_st_rev_is_good(rev_by_id.get(str(inst.get("instrumentId") or ""))) for inst in cn_insts)


def _limits_extra_covers_stamp_duty(limits_extra: Any, stamp_insts: list[dict[str, Any]]) -> bool:
    if not isinstance(limits_extra, dict):
        return False
    by_inst = limits_extra.get("byInstrument")
    if not isinstance(by_inst, dict) or not by_inst:
        return False
    for inst in stamp_insts:
        found, term = _lookup_by_inst(by_inst, inst)
        if not found or not isinstance(term, dict):
            return False
        stock = term.get("stock")
        if not isinstance(stock, dict):
            return False
        taxes = stock.get("taxes")
        if not isinstance(taxes, list):
            return False
        sec_type = str(inst.get("securityType") or "").strip().lower()
        if sec_type not in _FUND_SEC_TYPES and len(taxes) == 0:
            return False
    return True


def _session_has_price_limit_bound(sess: Any) -> bool:
    if not isinstance(sess, dict):
        return False
    for key in ("rawLower", "rawUpper"):
        raw = sess.get(key)
        if raw in (None, "") or isinstance(raw, bool):
            continue
        try:
            val = float(raw)
        except (TypeError, ValueError):
            continue
        if np.isfinite(val) and val > 0.0:
            return True
    return False


def _limits_extra_covers_price_limits(limits_extra: Any, limit_insts: list[dict[str, Any]]) -> bool:
    if not isinstance(limits_extra, dict):
        return False
    by_inst = limits_extra.get("byInstrument")
    if not isinstance(by_inst, dict) or not by_inst:
        return False
    any_bounded_session = False
    for inst in limit_insts:
        found, term = _lookup_by_inst(by_inst, inst)
        if not found or not isinstance(term, dict):
            return False
        stock = term.get("stock")
        if not isinstance(stock, dict):
            return False
        sessions = stock.get("sessions")
        if not isinstance(sessions, list):
            return False
        if any(_session_has_price_limit_bound(sess) for sess in sessions):
            any_bounded_session = True
    return any_bounded_session


def _funding_rows_valid(rows: Any) -> bool:
    if not isinstance(rows, list) or not rows:
        return False
    for row in rows:
        if not isinstance(row, dict):
            continue
        if _parse_optional_ms(row.get("time")) is None:
            continue
        raw_rate = row.get("rate")
        if raw_rate is None or isinstance(raw_rate, bool):
            continue
        try:
            if np.isfinite(float(raw_rate)):
                return True
        except (TypeError, ValueError):
            continue
    return False


def _funding_extra_covers(funding_extra: Any, perp_insts: list[dict[str, Any]]) -> bool:
    if not isinstance(funding_extra, dict):
        return False
    by_inst = funding_extra.get("byInstrument")
    if not isinstance(by_inst, dict) or not by_inst:
        return False
    for inst in perp_insts:
        found, rows = _lookup_by_inst(by_inst, inst)
        if not found or not _funding_rows_valid(rows):
            return False
    return True


def missing_signal_rules(
    instruments: list[dict[str, Any]],
    extras: dict[str, Any],
    *,
    exclude_st: bool = True,
    include_stamp_duty: bool = True,
    enforce_price_limits: bool = True,
    include_funding: bool = True,
    revisions: dict[str, Any] | None = None,
) -> list[str]:
    """Return ordered list of required market rules missing from ``extras`` for ``instruments``."""
    cn_insts: list[dict[str, Any]] = []
    stamp_insts: list[dict[str, Any]] = []
    limit_insts: list[dict[str, Any]] = []
    perp_insts: list[dict[str, Any]] = []
    for inst in instruments or ():
        if not isinstance(inst, dict):
            continue
        cap = CAP.classify_instrument(inst)
        if cap.market == "CN":
            cn_insts.append(inst)
        if cap.market in ("CN", "HK", "TW"):
            stamp_insts.append(inst)
        if cap.market in ("CN", "TW"):
            limit_insts.append(inst)
        if cap.market == "CRYPTO_PERP" or cap.market_type == "swap":
            perp_insts.append(inst)

    missing: list[str] = []
    if exclude_st and cn_insts and not _st_extra_covers(extras.get("st"), cn_insts, revisions=revisions):
        missing.append("st")
    if include_stamp_duty and stamp_insts and not _limits_extra_covers_stamp_duty(extras.get("limits"), stamp_insts):
        missing.append("stamp_duty")
    if enforce_price_limits and limit_insts and not _limits_extra_covers_price_limits(extras.get("limits"), limit_insts):
        missing.append("price_limits")
    if include_funding and perp_insts and not _funding_extra_covers(extras.get("funding"), perp_insts):
        missing.append("funding")
    return missing


def _industry_frame(industry, dates: pd.DatetimeIndex, columns: list[str]) -> pd.DataFrame | None:
    if industry is None:
        return None
    if isinstance(industry, pd.DataFrame):
        return industry.reindex(index=dates, columns=columns)
    if isinstance(industry, pd.Series):
        vals = industry.reindex(columns).tolist()
        return pd.DataFrame([vals] * len(dates), index=dates, columns=columns)
    if isinstance(industry, dict):
        vals = [industry.get(col) for col in columns]
        return pd.DataFrame([vals] * len(dates), index=dates, columns=columns)
    arr = np.asarray(industry, dtype=object)
    if arr.ndim == 1:
        arr = np.broadcast_to(arr, (len(dates), len(columns)))
    return pd.DataFrame(np.array(arr, dtype=object), index=dates, columns=columns)


class SignalPanel:
    """Unified wide `(T, N)` bar panel with member/delisting/calendar/filter masks."""

    def __init__(
        self,
        labels: np.ndarray,
        columns: list[str],
        fields: dict[str, np.ndarray],
        member: np.ndarray,
        info: dict[str, Any],
        *,
        industry=None,
        shares: np.ndarray | None = None,
        library: dict[str, np.ndarray] | None = None,
        open_times: np.ndarray | None = None,
        close_times: np.ndarray | None = None,
        calendar_ids: list[str] | None = None,
        bar_opens: np.ndarray | None = None,
        bar_closes: np.ndarray | None = None,
        session_days: np.ndarray | None = None,
        adjustment: str = "raw",
        delisted_ms: list[int | None] | None = None,
        listed_ms: list[int | None] | None = None,
        source_names: list[str] | None = None,
        venue_ids: list[str] | None = None,
        asset_classes: list[str] | None = None,
    ):
        self.labels = np.asarray(labels, dtype=np.int64)
        self.columns = list(columns)
        self.fields = {k: np.asarray(v, dtype=np.float64) for k, v in fields.items()}
        self.raw_member = np.asarray(member, dtype=bool).copy()
        self.info = dict(info)
        self.dates = pd.to_datetime(self.labels, unit="ms", utc=True)
        self.industry = _industry_frame(industry, self.dates, self.columns)
        self.shares = None if shares is None else np.asarray(shares, dtype=np.float64)
        self.library = {k: np.asarray(v, dtype=np.float64) for k, v in (library or {}).items()}
        self.open_times = self.labels.copy() if open_times is None else np.asarray(open_times, dtype=np.int64)
        self.close_times = self.labels.copy() if close_times is None else np.asarray(close_times, dtype=np.int64)

        self.bar_opens = np.broadcast_to(self.open_times[:, None], self.shape) if bar_opens is None else bar_opens
        self.bar_closes = np.broadcast_to(self.close_times[:, None], self.shape) if bar_closes is None else bar_closes
        self.session_days = (np.broadcast_to(self.labels[:, None] // 86_400_000, self.shape)
                             if session_days is None else session_days)
        self.adjustment = adjustment
        self.fx = np.ones(self.shape)
        instruments = info.get("instruments") or []
        by_col = {item.get("column") or item.get("displaySymbol") or item.get("instrumentId"): item for item in instruments}
        self.calendar_ids = calendar_ids or [str((by_col.get(c) or {}).get("calendarId") or "24_7") for c in self.columns]
        self.delisted_ms = delisted_ms if delisted_ms is not None else [
            _parse_optional_ms((by_col.get(c) or {}).get("delistedAt") or (by_col.get(c) or {}).get("retiredAt"))
            for c in self.columns
        ]
        self.listed_ms = listed_ms if listed_ms is not None else [
            _parse_optional_ms((by_col.get(c) or {}).get("listedAt") or (by_col.get(c) or {}).get("listedFrom"))
            for c in self.columns
        ]
        self.source_names = source_names or [str((by_col.get(c) or {}).get("source") or "") for c in self.columns]
        self.venue_ids = venue_ids or [str((by_col.get(c) or {}).get("venueId") or "") for c in self.columns]
        self.asset_classes = asset_classes or [str((by_col.get(c) or {}).get("assetClass") or "") for c in self.columns]

        self._derived: dict[str, np.ndarray] = {}
        self._cache: dict[Any, Any] = {}
        self.stale_removed: dict[str, int] = {}
        self.delisted_last_bar: dict[str, int] = {}
        self.fundamentals_meta: dict[str, Any] | None = None
        self.st_mask: np.ndarray | None = None
        self.funding_events: dict[int, list[dict[str, Any]]] = {}
        self.terms_by_col: dict[int, dict[str, Any]] = {}
        self.premium_provenance: dict[str, str] = {}
        self.raw_extras: dict[str, Any] = {}
        self.member = self._build_effective_member()
        self.eligible = self.member

    @property
    def shape(self) -> tuple[int, int]:
        return self.fields["close"].shape

    @property
    def annualization(self) -> int:
        return int(self.info.get("annualization") or 252)

    @property
    def trading_days(self):
        """The cross-section follows its last contributing physical close."""
        def compute():
            physical = np.where(np.isfinite(self.fields["raw_close"]), self.bar_closes, -1)
            return self.session_days[np.arange(len(self.labels)), physical.argmax(axis=1)]
        return self.cached("trading_days", compute)

    @property
    def size_is_proxy(self) -> bool:
        return self.shares is None

    def cached(self, key, compute):
        if key not in self._cache:
            self._cache[key] = compute()
        return self._cache[key]

    def _calendar_active_rows(self) -> dict[str, np.ndarray]:
        """Scheduled bars in the common panel, respecting each market's breaks."""
        def compute():
            active = {}
            for cal in set(self.calendar_ids):
                clock = self.info.get("calendars", {}).get(cal)
                if clock is None:
                    # In-memory tables can attest only to observed trading rows.
                    cols = np.asarray(self.calendar_ids) == cal
                    active[cal] = np.isfinite(self.fields["close"][:, cols]).any(axis=1)
                elif self.info.get("timeframe", "1d") == "1d":
                    active[cal] = np.isin(self.dates.strftime("%Y-%m-%d"), list(clock["sessions"]))
                else:
                    spans = [(a, b) for _, a, b in trading_segments(clock)]
                    opens, closes = np.asarray(spans).T
                    inside = np.searchsorted(opens, self.labels, side="right")
                    ended = np.searchsorted(closes, self.labels, side="right")
                    step = pd.Timedelta(self.info["timeframe"]).value // 1_000_000
                    active[cal] = (inside > ended) & ((self.labels - opens[inside - 1]) % step == 0)
            return active
        return self.cached("active_sessions", compute)

    def _session_ends(self, cal):
        def compute():
            clock = self.info.get("calendars", {}).get(cal)
            if clock:
                return np.sort([b for a, b in clock["sessions"].values()])
            days = self.labels // 86_400_000
            return self.close_times[self._calendar_active_rows()[cal] & np.r_[days[:-1] != days[1:], True]]
        return self.cached(("session_ends", cal), compute)

    def _build_effective_member(self) -> np.ndarray:
        """Apply delisting cutoff and TRAILING >= 20 trading-day own-calendar stale removal to `raw_member`."""
        t_len = len(self.labels)
        member = self.raw_member.copy()
        finite_close = np.isfinite(self.fields["close"])

        for j, col in enumerate(self.columns):
            # 1. True delisting (delistedAt / retiredAt): immediately out of member after delistedAt.
            delist_ts = self.delisted_ms[j]
            if delist_ts is not None and len(self.close_times) and delist_ts <= self.close_times[-1]:
                after = self.close_times > delist_ts
                member[after, j] = False
                valid_before = np.flatnonzero(finite_close[:, j] & ~after)
                if len(valid_before):
                    self.delisted_last_bar[col] = int(valid_before[-1])

            # Count completed sessions, including wholly missing days and excluding intraday gaps.
            ends = self._session_ends(self.calendar_ids[j])
            count = np.searchsorted(ends, self.close_times, side="right")
            traded = np.searchsorted(ends, self.bar_closes[:, j]) + 1
            latest = np.maximum.accumulate(np.where(finite_close[:, j], traded, 0))
            stale = (latest > 0) & (count - latest >= STALE_TRADING_DAYS)
            member[:, j] &= (latest > 0) & ~stale
            if t_len and stale[-1]:
                self.stale_removed[col] = t_len - int(np.argmax(~stale[::-1])) if not stale.all() else 0
        return member

    @classmethod
    def from_bars(
        cls,
        bars: pd.DataFrame,
        info: dict[str, Any],
        *,
        industry=None,
        shares: np.ndarray | None = None,
        library: dict[str, np.ndarray] | None = None,
        adjustment: str = "split_dividend",
    ) -> SignalPanel:
        """Build a unified ``SignalPanel`` from frozen ``bars.parquet`` + ``info.json``."""
        instruments = info.get("instruments") or []
        columns = [item.get("column") or item.get("displaySymbol") or item["instrumentId"] for item in instruments]
        if not columns and "column" in bars.columns:
            columns = sorted(bars["column"].astype(str).unique().tolist())

        if bars.duplicated(["label", "column"]).any() or len(columns) != len(set(columns)):
            raise ValueError("Duplicate freeze columns or bars.")
        labels = np.unique(bars["label"].to_numpy(dtype=np.int64))
        rows = np.searchsorted(labels, bars["label"].to_numpy(dtype=np.int64))
        where = {name: idx for idx, name in enumerate(columns)}
        cols = bars["column"].astype(str).map(where).to_numpy()
        keep = ~pd.isna(cols)
        rows, cols = rows[keep], cols[keep].astype(int)
        shape = (len(labels), len(columns))

        def _grid(col_name: str, default: float = np.nan) -> np.ndarray:
            arr = np.full(shape, default, dtype=np.float64)
            if col_name in bars.columns:
                arr[rows, cols] = pd.to_numeric(bars[col_name], errors="coerce").to_numpy(dtype=np.float64)[keep]
            return arr

        raw_open = _grid("open")
        raw_high = _grid("high")
        raw_low = _grid("low")
        raw_close = _grid("close")
        raw_volume = _grid("volume")
        raw_turnover = _grid("turnover")
        # Default missing mp/mv to NaN before ffill so delisted/holiday trailing cells inherit last real multiplier!
        mp_raw = _grid("mp", default=np.nan)
        mv_raw = _grid("mv", default=np.nan)
        mp_ff = pd.DataFrame(mp_raw).ffill().fillna(1.0).to_numpy(dtype=np.float64)
        mv_ff = pd.DataFrame(mv_raw).ffill().fillna(1.0).to_numpy(dtype=np.float64)

        if adjustment not in {"raw", "split", "split_dividend"}:
            raise ValueError(f"Unsupported price adjustment: {adjustment}")
        if (mp_ff <= 0).any() or (mv_ff <= 0).any():
            raise ValueError("Adjustment multipliers must be positive.")

        fields = {
            "open": raw_open,
            "high": raw_high,
            "low": raw_low,
            "close": raw_close,
            "volume": raw_volume,
            "raw_open": raw_open,
            "raw_high": raw_high,
            "raw_low": raw_low,
            "raw_close": raw_close,
            "raw_volume": raw_volume,
            "turnover": raw_turnover,
            "mp": mp_ff,
            "mv": mv_ff,
        }
        for bar_col, field_key in (
            ("buyVolume", "buy_volume"),
            ("sellVolume", "sell_volume"),
            ("delta", "delta"),
            ("spread", "spread"),
        ):
            if bar_col in bars.columns:
                fields[field_key] = _grid(bar_col)
        if "buy_volume" in fields and "sell_volume" in fields and "delta" not in fields:
            fields["delta"] = fields["buy_volume"] - fields["sell_volume"]

        if "isMember" in bars.columns:
            member = np.zeros(shape, dtype=bool)
            member[rows, cols] = bars["isMember"].to_numpy(dtype=bool)[keep]
        else:
            have = np.isfinite(raw_close)
            first = np.where(have.any(axis=0), have.argmax(axis=0), shape[0])
            member = np.arange(shape[0])[:, None] >= first[None, :]

        def times(name, other):
            values = _grid(name) if name in bars else _grid(other)
            return np.where(np.isfinite(values), values, labels[:, None]).astype(np.int64)

        opened = times("openAt", "time")
        closed = times("closeAt", "knownAt")
        known = np.maximum(closed, times("knownAt", "closeAt"))
        # A cross-section is emitted once, after all its contributing bars are available.
        # Each security retains its own physical trading clock and local session.
        have = np.isfinite(raw_close)
        close_times = np.maximum.accumulate(np.where(have, known, -1).max(axis=1))
        open_times = np.where(have, opened, np.iinfo(np.int64).max).min(axis=1)
        session_days = np.broadcast_to(labels[:, None] // 86_400_000, shape).copy()
        if "sessionDate" in bars:
            session_days[rows, cols] = np.asarray(bars["sessionDate"], dtype="datetime64[D]").astype("int64")[keep]

        return cls(
            labels=labels,
            columns=columns,
            fields=fields,
            member=member,
            info=info,
            industry=industry,
            shares=shares,
            library=library,
            open_times=open_times,
            close_times=close_times,
            bar_opens=opened, bar_closes=closed,
            session_days=session_days, adjustment=adjustment,
        )

    def price_blocks(self):
        """Evaluate each action regime once. Historical inputs are expressed in that regime's units."""
        if self.adjustment == "raw":
            yield 0, self
            return
        price = self.fields["mp" if self.adjustment == "split_dividend" else "mv"]
        split = self.fields["mv"]
        changes = np.flatnonzero(np.any((np.diff(price, axis=0) != 0) | (np.diff(split, axis=0) != 0), axis=1)) + 1
        if not len(changes):
            yield 0, self
            return
        start = 0
        for end in [*changes, len(price)]:
            block = self.truncate(end)
            p_scale = price[:end] / price[start]
            for field in ("open", "high", "low", "close"):
                block.fields[field] = self.fields[field][:end] * p_scale
            block.fields["volume"] = self.fields["volume"][:end] * (split[start] / split[:end])
            block.adjustment = "raw"
            yield start, block
            start = end

    def on_prices(self, evaluate):
        out = np.full(self.shape, np.nan)
        for start, block in self.price_blocks():
            out[start:len(block.labels)] = evaluate(block)[start:]
        return out

    def _formula_tables(
        self,
        needed: set[str],
        *,
        row_start: int = 0,
        row_end: int | None = None,
        col_indices: np.ndarray | None = None,
        price_scale: np.ndarray | None = None,
        split_scale: np.ndarray | None = None,
    ) -> dict[str, pd.DataFrame]:
        t_len, _ = self.shape
        r0 = row_start
        r1 = t_len if row_end is None else row_end
        dates = self.dates[r0:r1]
        cols = self.columns if col_indices is None else [self.columns[int(j)] for j in col_indices]

        def _slice(arr: np.ndarray) -> np.ndarray:
            sub = arr[r0:r1]
            return sub if col_indices is None else sub[:, col_indices]

        fields_to_build = [fld for fld in needed if fld not in F.CLASSIFICATION]
        if not fields_to_build:
            fields_to_build = ["$close"]

        out: dict[str, pd.DataFrame] = {}
        lib_map: dict[str, np.ndarray] | None = None
        for fld in fields_to_build:
            if fld in ("$open", "$high", "$low", "$close"):
                arr = _slice(self.fields[fld[1:]])
                if price_scale is not None:
                    arr = arr * price_scale
            elif fld == "$volume":
                arr = _slice(self.fields["volume"])
                if split_scale is not None:
                    arr = arr * split_scale
            elif fld == "$turnover":
                arr = _slice(self.fields.get("turnover", np.full(self.shape, np.nan)))
            elif fld[1:] in ALIGNED_EXTRA_FIELDS:
                key = fld[1:]
                arr = _slice(self.fields.get(key, np.full(self.shape, np.nan)))
            elif fld.startswith("$derived."):
                arr = _slice(self.fields.get(fld[1:], np.full(self.shape, np.nan)))
            elif fld in F.FUNDAMENTAL_FIELDS or fld.startswith("$raw_fin."):
                arr = _slice(self.fields.get(fld[1:], np.full(self.shape, np.nan)))
            elif fld == "$vwap":
                arr = _slice(self.derived("vwap"))
                if price_scale is not None:
                    arr = arr * price_scale
            elif fld in ("$amount", "$size"):
                arr = _slice(self.derived(fld[1:]))
            elif fld == "$shares":
                if self.shares is None:
                    continue
                arr = _slice(self.shares)
            elif fld.startswith("$lib."):
                if lib_map is None:
                    lib_map = {}
                    for name, val in self.library.items():
                        lib_map[f"$lib.{name}"] = val
                        safe = name.replace(" ", "_")
                        if safe != name:
                            lib_map[f"$lib.{safe}"] = val
                if fld not in lib_map:
                    continue
                arr = _slice(lib_map[fld])
            else:
                continue
            out[fld] = pd.DataFrame(arr, index=dates, columns=cols)
        if not out:
            out["$close"] = pd.DataFrame(_slice(self.fields["close"]), index=dates, columns=cols)
        return out

    def formula(self, expression: str) -> np.ndarray:
        tree = F.parse(expression)
        nodes = list(F._walk(tree))
        calls = [node.value for node in nodes if node.kind == "call"]
        needed = set(F.leaves(tree))

        def _eval_full() -> np.ndarray:
            context = F.Context(self._formula_tables(needed), industry=self.industry, eligible=self.eligible)
            return F.evaluate(expression, context).to_numpy(dtype=float)

        if (
            self.adjustment == "raw"
            or not any(F.OPERATORS[name].kind in ("ts", "series") for name in calls)
            or not (needed & {"$open", "$high", "$low", "$close", "$volume", "$vwap"})
        ):
            return _eval_full()

        price = self.fields["mp" if self.adjustment == "split_dividend" else "mv"]
        split = self.fields["mv"]
        needs_price = bool(needed & {"$open", "$high", "$low", "$close", "$vwap"})
        needs_split = "$volume" in needed
        changed_mask = np.zeros((max(len(price) - 1, 0), price.shape[1]), dtype=bool)
        if len(price) > 1:
            if needs_price:
                changed_mask |= np.diff(price, axis=0) != 0
            if needs_split:
                changed_mask |= np.diff(split, axis=0) != 0
        if not changed_mask.any():
            return _eval_full()

        has_cross = any(F.OPERATORS[name].kind == "cs" or name == "ChangeInstrument" for name in calls)
        has_unbounded = any(name in ("EMA", "TResample") for name in calls)
        back = None if has_unbounded else int(F._back(tree, expression))
        out = np.full(self.shape, np.nan, dtype=np.float64)

        def _eval_window(start: int, end: int, col_indices: np.ndarray | None) -> np.ndarray:
            win_start = 0 if back is None else max(0, start - back)
            p_scale = None
            if needs_price:
                p_slice = price[win_start:end] if col_indices is None else price[win_start:end, col_indices]
                p_ref = price[start] if col_indices is None else price[start, col_indices]
                p_scale = p_slice / p_ref
            s_scale = None
            if needs_split:
                s_slice = split[win_start:end] if col_indices is None else split[win_start:end, col_indices]
                s_ref = split[start] if col_indices is None else split[start, col_indices]
                s_scale = s_ref / s_slice
            tables = self._formula_tables(
                needed,
                row_start=win_start,
                row_end=end,
                col_indices=col_indices,
                price_scale=p_scale,
                split_scale=s_scale,
            )
            ind = None
            if self.industry is not None:
                ind = self.industry.iloc[win_start:end] if col_indices is None else self.industry.iloc[win_start:end, col_indices]
            elig = None
            if self.eligible is not None:
                elig = self.eligible[win_start:end] if col_indices is None else self.eligible[win_start:end, col_indices]
            context = F.Context(tables, industry=ind, eligible=elig)
            vals = F._Evaluator(context, expression).eval_frame(tree).replace([np.inf, -np.inf], np.nan).to_numpy(dtype=float)
            return vals[start - win_start:]

        if not has_cross:
            groups: dict[tuple[int, ...], list[int]] = {}
            for j in range(self.shape[1]):
                key = tuple((np.flatnonzero(changed_mask[:, j]) + 1).tolist())
                groups.setdefault(key, []).append(j)
            for change_rows, cols_list in groups.items():
                col_idx = np.asarray(cols_list, dtype=np.intp)
                if not change_rows:
                    tables = self._formula_tables(needed, col_indices=col_idx)
                    context = F.Context(tables)
                    vals = F._Evaluator(context, expression).eval_frame(tree).replace([np.inf, -np.inf], np.nan).to_numpy(dtype=float)
                    out[:, col_idx] = vals
                else:
                    start = 0
                    for end in (*change_rows, len(price)):
                        out[start:end, col_idx] = _eval_window(start, end, col_idx)
                        start = end
        else:
            changes = np.flatnonzero(changed_mask.any(axis=1)) + 1
            start = 0
            for end in [*changes, len(price)]:
                out[start:end] = _eval_window(start, end, None)
                start = end

        full_context = F.Context(self._formula_tables(needed), industry=self.industry, eligible=self.eligible)
        return F.warmed(self.frame(out), tree, expression, full_context).to_numpy(dtype=float)

    def training_labels(self, expression):
        """Only the training target permits Ref to read a future bar."""
        ahead = F.reach(F.parse(expression, ahead=True), expression)["ahead"]
        labels = np.full(self.shape, np.nan)
        settlement = np.full(len(self.labels), np.iinfo(np.int64).max, dtype=np.int64)
        for start, block in self.price_blocks():
            if len(block.labels) <= ahead:
                continue
            region = slice(max(0, start - ahead), len(block.labels) - ahead)
            context = F.Context(block.tables(), industry=block.industry, eligible=block.eligible)
            values = F.evaluate(expression, context, ahead=True).to_numpy(dtype=float)
            labels[region] = values[region]
        settlement[:-ahead] = self.close_times[ahead:]
        return labels, settlement

    def styles(self):
        from .daily import daily_styles

        return self.cached("daily_styles", lambda: daily_styles(self))

    def derived(self, name: str) -> np.ndarray:
        if name in self._derived:
            return self._derived[name]
        f = self.fields
        if name == "vwap":
            value = F.compute_real_vwap(
                f.get("turnover", np.full(self.shape, np.nan)),
                f.get("raw_volume", f["volume"]),
                f.get("raw_close", f["close"]),
                f.get("raw_low", f["low"]),
                f.get("raw_high", f["high"]),
                f["close"],
                source_names=self.source_names,
                venue_ids=self.venue_ids,
                asset_classes=self.asset_classes,
            )
        elif name == "amount":
            turn = f.get("turnover")
            fallback = f.get("raw_close", f["close"]) * f.get("raw_volume", f["volume"])
            if turn is not None:
                value = np.where(np.isfinite(turn) & (turn > 0.0), turn, fallback)
            else:
                value = fallback
            value = value * self.fx
        elif name == "size":
            if self.shares is not None:
                value = f.get("raw_close", f["close"]) * self.shares * self.fx
            else:
                value = F.op_mean(self.derived("amount"), 30, min_periods=10)
        elif name == "shares":
            value = self.shares if self.shares is not None else np.full(self.shape, np.nan)
        elif name == "returns":
            # Strictly causal forward-fill bounded by active member (zero bfill() lookahead!).
            close = f["raw_close"] * (f["mp"] / f["mp"][:1])
            close[~self.member] = np.nan
            held = pd.DataFrame(close).ffill().where(self.member).to_numpy(dtype=np.float64)
            with np.errstate(divide="ignore", invalid="ignore"):
                value = np.vstack([np.full((1, held.shape[1]), np.nan), held[1:] / held[:-1] - 1.0])
            value[~np.isfinite(value)] = np.nan
        else:
            raise KeyError(name)
        self._derived[name] = value
        return value

    def frame(self, array: np.ndarray) -> pd.DataFrame:
        return pd.DataFrame(array, index=self.dates, columns=self.columns)

    def tables(self) -> dict[str, pd.DataFrame]:
        """Wide DataFrames keyed by formula `$field` names."""
        out: dict[str, pd.DataFrame] = {
            f"${name}": self.frame(self.fields[name])
            for name in ("open", "high", "low", "close", "volume")
        }
        out["$turnover"] = self.frame(self.fields.get("turnover", np.full(self.shape, np.nan)))
        for name in ("vwap", "amount", "size"):
            out[f"${name}"] = self.frame(self.derived(name))
        if self.shares is not None:
            out["$shares"] = self.frame(self.shares)
        for key in ALIGNED_EXTRA_FIELDS:
            if key in self.fields:
                out[f"${key}"] = self.frame(self.fields[key])
        for key, arr in self.fields.items():
            if key in F.FUNDAMENTAL_FIELDS or f"${key}" in F.FUNDAMENTAL_FIELDS or key.startswith(("raw_fin.", "derived.")):
                out[f"${key}" if not key.startswith("$") else key] = self.frame(arr)
        for name, arr in self.library.items():
            tbl = self.frame(arr)
            out[f"$lib.{name}"] = tbl
            safe = name.replace(" ", "_")
            if safe != name:
                out[f"$lib.{safe}"] = tbl
        return out

    def instrument_capabilities(self) -> list[CAP.AssetCapability | None]:
        """Per-column Layer-1 asset capabilities from ``info['instruments']``."""
        def compute() -> list[CAP.AssetCapability | None]:
            instruments = self.info.get("instruments") or []
            by_col = {
                str(item.get("column") or item.get("displaySymbol") or item.get("instrumentId") or ""): item
                for item in instruments
                if isinstance(item, dict)
            }
            out: list[CAP.AssetCapability | None] = []
            for col in self.columns:
                inst = by_col.get(str(col))
                out.append(CAP.classify_instrument(inst) if inst is not None else None)
            return out
        return self.cached("instrument_capabilities", compute)

    def is_perpetual_mask(self) -> np.ndarray:
        """Per-column bool mask: True for perpetual swap contracts."""
        def compute() -> np.ndarray:
            caps = self.instrument_capabilities()
            n_cols = self.shape[1]
            mask = np.zeros(n_cols, dtype=bool)
            for j, cap in enumerate(caps):
                if cap is not None:
                    mask[j] = cap.market == "CRYPTO_PERP" or cap.market_type == "swap"
                else:
                    ac = str(self.asset_classes[j] if j < len(self.asset_classes) else "").lower()
                    mask[j] = ac == "crypto_perp"
            return mask
        return self.cached("is_perpetual_mask", compute)

    def is_short_restricted_market(self) -> bool:
        """Return True when the universe is naturally long-only (CN A-shares and/or crypto spot), ignoring INDEX references."""
        caps = [c for c in self.instrument_capabilities() if c is not None and c.market != "INDEX"]
        if not caps:
            return False
        return all(c.market in ("CN", "CRYPTO_SPOT") for c in caps)

    def missing_signal_rules(
        self,
        *,
        exclude_st: bool = True,
        include_stamp_duty: bool = True,
        enforce_price_limits: bool = True,
        include_funding: bool = True,
    ) -> list[str]:
        """Check whether required market-rule extras (ST / stamp duty / price limits / funding) are present on this panel."""
        extras: dict[str, Any] = dict(self.raw_extras)
        if "limits" not in extras and self.terms_by_col:
            extras["limits"] = {
                "kind": "limits",
                "byInstrument": {self.columns[j]: term for j, term in self.terms_by_col.items() if 0 <= j < len(self.columns)},
            }
        if "funding" not in extras and self.funding_events:
            extras["funding"] = {
                "kind": "funding",
                "byInstrument": {self.columns[j]: evs for j, evs in self.funding_events.items() if 0 <= j < len(self.columns)},
            }
        return missing_signal_rules(
            list(self.info.get("instruments") or ()),
            extras,
            exclude_st=exclude_st,
            include_stamp_duty=include_stamp_duty,
            enforce_price_limits=enforce_price_limits,
            include_funding=include_funding,
            revisions=self.info.get("revisions"),
        )

    def volume_bearing_mask(self) -> np.ndarray:
        """Per-column bool mask: False for FX/precious_metal/index/rate/CFD assets that may report 0 volume."""
        n_cols = self.shape[1]
        caps = self.instrument_capabilities()
        mask = np.ones(n_cols, dtype=bool)
        for j, cap in enumerate(caps):
            if cap is not None:
                mask[j] = cap.has_real_volume
            else:
                ac = str(self.asset_classes[j] if j < len(self.asset_classes) else "").lower()
                if ac in ("fx", "forex", "precious_metal", "metal", "index", "rate", "rates", "cfd"):
                    mask[j] = False
        return mask

    def filter_mask(
        self,
        *,
        filter_halted: bool = True,
        exclude_st: bool = True,
        new_listing_days: int = DEFAULT_NEW_LISTING_DAYS,
        illiquid_percentile: float = DEFAULT_ILLIQUID_PERCENTILE,
        liquidity_window: int = DEFAULT_LIQUIDITY_WINDOW,
        min_keep: int = 3,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Compute unified investable cross-section mask and per-cell exclusion reason codes.

        Reason codes:
        0 = eligible
        1 = not a member (or delisted / >= 20d stale)
        2 = suspended on own calendarId (missing close or zero volume on active volume-bearing calendar bar)
        3 = newly listed (< `new_listing_days` trading days)
        4 = bottom `illiquid_percentile` cross-sectional liquidity
        5 = CN ST / *ST stock excluded
        """
        t_len, n_cols = self.shape
        reasons = np.zeros((t_len, n_cols), dtype=np.int8)
        eligible = self.member.copy()
        reasons[~eligible] = 1

        close = self.fields["close"]
        vol = self.fields["volume"]
        finite_close = np.isfinite(close)
        vol_bearing = self.volume_bearing_mask()

        # 1. Per-symbol calendarId suspension filter (zero-volume FX/indices are never marked halted).
        if filter_halted:
            cal_active = self._calendar_active_rows()
            suspended = np.zeros((t_len, n_cols), dtype=bool)
            for j, cal in enumerate(self.calendar_ids):
                own_active = cal_active[cal]
                if vol_bearing[j]:
                    zero_vol = np.isfinite(vol[:, j]) & (vol[:, j] <= 0.0)
                    suspended[:, j] = own_active & (~finite_close[:, j] | zero_vol)
                else:
                    suspended[:, j] = own_active & ~finite_close[:, j]
            hit = eligible & suspended
            reasons[hit] = 2
            eligible &= ~hit
        else:
            hit = eligible & ~finite_close
            reasons[hit] = 2
            eligible &= ~hit

        # 1b. CN ST / *ST filter (no-op for non-CN equities).
        if exclude_st and self.st_mask is not None:
            hit = eligible & self.st_mask
            reasons[hit] = 5
            eligible &= ~hit

        # 2. Configurable IPO / new-listing filter (trading days since listing).
        if new_listing_days and int(new_listing_days) > 0 and t_len > 0:
            min_days = int(new_listing_days)
            young = np.zeros((t_len, n_cols), dtype=bool)
            annual_fallback = float(self.info.get("dailyAnnualization") or self.annualization)
            for j, listed_ts in enumerate(self.listed_ms):
                cal = self.calendar_ids[j]
                ends = self._session_ends(cal)
                if len(ends) == 0:
                    continue
                if listed_ts is None:
                    valid = np.flatnonzero(finite_close[:, j])
                    if not len(valid) or not self._calendar_active_rows()[cal][:valid[0]].any():
                        continue
                    listed_ts = self.bar_opens[valid[0], j]
                completed = np.searchsorted(ends, self.bar_closes[:, j])
                if listed_ts < ends[0]:
                    span_days = (ends[-1] - ends[0]) / 86_400_000.0 if len(ends) >= 2 else 0.0
                    if cal in ("24_7", "CRYPTO"):
                        rate = 1.0
                    elif span_days >= 90.0:
                        rate = max(0.60, min(1.0, float(len(ends)) / span_days))
                    else:
                        rate = max(0.60, min(1.0, annual_fallback / 365.25))
                    prior_days = int(math.floor(((ends[0] - listed_ts) / 86_400_000.0) * rate))
                    listed_idx = -prior_days
                else:
                    listed_idx = int(np.searchsorted(ends, listed_ts))
                young[:, j] = (completed - listed_idx) < min_days
            hit = eligible & young
            reasons[hit] = 3
            eligible &= ~hit

        # 3. Cross-sectional liquidity bottom percentile (skip dropping if pool is too small to retain min_keep names).
        if illiquid_percentile and float(illiquid_percentile) > 0.0:
            pct = float(illiquid_percentile)
            amt = self.derived("amount").copy()
            amt[~self.member] = np.nan
            liq = F.op_mean(amt, int(liquidity_window), min_periods=max(1, int(liquidity_window) // 4))
            liq_masked = np.where(eligible & np.isfinite(liq) & (liq > 0.0), liq, np.nan)
            illiquid = np.zeros((t_len, n_cols), dtype=bool)
            keep_floor = max(int(min_keep), 5)
            for t in range(t_len):
                row = liq_masked[t]
                valid = np.isfinite(row)
                n_val = int(valid.sum())
                if n_val > keep_floor:
                    cutoff = float(np.quantile(row[valid], pct))
                    cand = valid & (row < cutoff)
                    if n_val - int(cand.sum()) >= keep_floor:
                        illiquid[t] = cand
            hit = eligible & illiquid
            reasons[hit] = 4
            eligible &= ~hit

        eligible &= finite_close
        return eligible, reasons

    def economic_prices(self):
        """One original share, split-adjusted quantity and accumulated *cash* distributions in base currency."""
        def calculate():
            mp, mv = self.fields["mp"], self.fields["mv"]
            fx = self.fx
            units = mv / mv[:1]
            close_local = self.fields["raw_close"] * units
            open_local = self.fields["raw_open"] * units
            held_local = pd.DataFrame(close_local).ffill().to_numpy()
            dividends_local = np.zeros_like(close_local)
            dividends_local[1:] = np.nan_to_num(held_local[:-1]) * (1 - (mp[:-1] / mp[1:]) * (mv[1:] / mv[:-1]))
            close_base = close_local * fx
            open_base = open_local * fx
            dividends_base = dividends_local * fx
            held_base = held_local * fx
            return close_base, open_base, np.cumsum(dividends_base, axis=0), held_base
        return self.cached("economic_prices", calculate)

    def trade_schedule(self, return_clock: str, delay: int, holding: int):
        """Per-name bar indices. A decision cannot participate in a close already past."""
        clock = normalize_return_clock(return_clock)
        next_open = clock == "next_open_to_next_open"
        lag = max(int(next_open), delay)
        physical = self.bar_opens if next_open else self.bar_closes
        length = len(self.labels)
        entry = np.full(self.shape, length, dtype=np.int64)
        exit_ = entry.copy()
        cal_active = self._calendar_active_rows()
        for j, cal in enumerate(self.calendar_ids):
            active = np.flatnonzero(cal_active[cal])
            times = physical[active, j]
            # Missing bars are not fills. This timeline only locates scheduled periods.
            earliest = np.searchsorted(np.maximum.accumulate(times), self.close_times)
            first = np.maximum(np.searchsorted(active, np.arange(length)) + lag, earliest)
            dates = np.r_[active, length]
            entry[:, j] = dates[np.minimum(first, len(active))]
            exit_[:, j] = dates[np.minimum(first + holding, len(active))]
        return entry, exit_

    def forward_returns(
        self, *, holding: int = 5, delay: int = 1, return_clock: str = "close_to_close",
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Return economic labels and the latest actual realization time for each cross-section."""
        close, opened, cash, held = self.economic_prices()
        next_open = normalize_return_clock(return_clock) == "next_open_to_next_open"
        prices = opened if next_open else close
        vol_bearing = self.volume_bearing_mask()
        raw_vol = self.fields["raw_volume"]
        vol_ok = (~vol_bearing[None, :]) | (np.isfinite(raw_vol) & (raw_vol > 0.0))
        first, last = self.trade_schedule(return_clock, delay, holding)
        length, n = self.shape
        out = np.full(self.shape, np.nan)
        stamps = np.full(self.shape, -1, dtype=np.int64)
        for j in range(n):
            start, stop = first[:, j], last[:, j]
            a, b = np.minimum(start, length - 1), np.minimum(stop, length - 1)
            end_price = prices[b, j].copy()
            realized = self.bar_opens[b, j].copy() if next_open else self.close_times[b].copy()
            if not next_open:
                end_price = held[b, j].copy()
            mature = stop < length
            delisted = self.delisted_ms[j]
            early = np.zeros(length, dtype=bool)
            if self.columns[j] in self.delisted_last_bar:
                at = self.delisted_last_bar[self.columns[j]]
                early = ((self.bar_opens if next_open else self.bar_closes)[a, j] < delisted) & (
                    ~mature | (delisted <= realized))
                end_price[early] = close[at, j]
                realized[early] = delisted
                b[early] = at
                mature |= early
                mature &= (self.bar_opens if next_open else self.bar_closes)[a, j] < delisted
            tradable_ok = (vol_ok[a, j] & (vol_ok[b, j] | early)) if next_open else True
            valid = (
                self.member[:, j]
                & (start < length)
                & mature
                & tradable_ok
                & (prices[a, j] > 0)
                & np.isfinite(end_price)
            )
            with np.errstate(divide="ignore", invalid="ignore"):
                ret = (end_price + cash[b, j] - cash[a, j]) / prices[a, j] - 1
            out[valid, j] = ret[valid]
            stamps[valid, j] = realized[valid]
        settlement = stamps.max(axis=1)
        settlement[settlement < 0] = np.iinfo(np.int64).max
        return out, self.close_times.copy(), settlement

    def truncate(self, cut_len: int) -> SignalPanel:
        """Return a strictly prefix-truncated panel `[:cut_len]` for code lookahead verification."""
        cut = max(1, min(int(cut_len), len(self.labels)))
        panel = copy(self)
        for name in ("labels", "dates", "raw_member", "member", "eligible", "open_times", "close_times",
                     "bar_opens", "bar_closes", "session_days", "fx"):
            setattr(panel, name, getattr(self, name)[:cut])
        panel.fields = {k: v[:cut] for k, v in self.fields.items()}
        panel.library = {k: v[:cut] for k, v in self.library.items()}
        panel.industry = None if self.industry is None else self.industry.iloc[:cut]
        panel.shares = None if self.shares is None else self.shares[:cut]
        panel.st_mask = None if self.st_mask is None else self.st_mask[:cut]
        cutoff_ms = int(panel.close_times[-1])
        cutoff_day = panel.dates[-1].strftime("%Y-%m-%d")
        if self.funding_events:
            panel.funding_events = {
                j: [ev for ev in evs if int(ev["time"]) <= cutoff_ms]
                for j, evs in self.funding_events.items()
            }
        if self.raw_extras:
            close_ref = panel.fields.get("raw_close")
            if close_ref is None:
                close_ref = panel.fields.get("close")
            per_col_cutoff_ms: dict[int, int] = {}
            for j in range(len(panel.columns)):
                if close_ref is not None:
                    valid_j = np.flatnonzero(np.isfinite(close_ref[:, j]))
                    if len(valid_j):
                        per_col_cutoff_ms[j] = int(panel.bar_closes[int(valid_j[-1]), j])
                    else:
                        per_col_cutoff_ms[j] = int(panel.bar_closes[cut - 1, j])
                else:
                    per_col_cutoff_ms[j] = int(panel.bar_closes[cut - 1, j])
            panel.raw_extras = _truncate_raw_extras(
                self.raw_extras,
                cutoff_ms,
                cutoff_day,
                columns=panel.columns,
                info=panel.info,
                per_col_cutoff_ms=per_col_cutoff_ms,
            )
        panel._derived = {}
        panel._cache = {}
        return panel


def _filter_raw_rows_causal(
    rows: list[Any],
    cutoff_ms: int,
    cutoff_day: str,
    time_keys: tuple[str, ...],
) -> list[Any]:
    out: list[Any] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        ts: int | None = None
        for tk in time_keys:
            raw_ts = row.get(tk)
            if raw_ts is not None and raw_ts != "":
                ts = _parse_optional_ms(raw_ts)
                if ts is not None:
                    break
        if ts is not None:
            if ts <= cutoff_ms:
                out.append(row)
        else:
            raw_d = row.get("date")
            if raw_d is None or str(raw_d)[:10] <= cutoff_day:
                out.append(row)
    return out


def _truncate_raw_extras(
    raw_extras: dict[str, Any],
    cutoff_ms: int,
    cutoff_day: str,
    *,
    columns: list[str] | None = None,
    info: dict[str, Any] | None = None,
    per_col_cutoff_ms: dict[int, int] | None = None,
) -> dict[str, Any]:
    """Causally truncate raw frozen extra payloads at ``cutoff_ms`` / ``cutoff_day``."""
    out: dict[str, Any] = {}
    for kind, payload in raw_extras.items():
        if not isinstance(payload, dict) or not isinstance(payload.get("byInstrument"), dict):
            out[kind] = payload
            continue
        by_inst = payload["byInstrument"]
        if kind == "limits":
            trunc_limits: dict[str, Any] = {}
            for k, item in by_inst.items():
                if isinstance(item, dict) and isinstance(item.get("stock"), dict) and isinstance(item["stock"].get("sessions"), list):
                    sessions = [
                        s for s in item["stock"]["sessions"]
                        if not isinstance(s, dict) or not s.get("sessionDate") or str(s["sessionDate"])[:10] <= cutoff_day
                    ]
                    trunc_limits[k] = {**item, "stock": {**item["stock"], "sessions": sessions}}
                else:
                    trunc_limits[k] = item
            out[kind] = {**payload, "byInstrument": trunc_limits}
        elif kind == "derived_value":
            trunc_derived: dict[str, Any] = {}
            for alias, spec in by_inst.items():
                if isinstance(spec, dict) and isinstance(spec.get("byInstrument"), dict):
                    sub_by = {
                        sk: _filter_raw_rows_causal(srows, cutoff_ms, cutoff_day, ("knownAt", "time"))
                        for sk, srows in spec["byInstrument"].items()
                        if isinstance(srows, list)
                    }
                    trunc_derived[alias] = {**spec, "byInstrument": sub_by}
                else:
                    trunc_derived[alias] = spec
            out[kind] = {**payload, "byInstrument": trunc_derived}
        elif kind in REF_OHLC_EXTRAS:
            trunc_ref = {
                k: _filter_raw_rows_causal(rows, cutoff_ms, cutoff_day, ("closeTime", "time"))
                if isinstance(rows, list) else rows
                for k, rows in by_inst.items()
            }
            out[kind] = {**payload, "byInstrument": trunc_ref}
        elif kind == "funding":
            trunc_f = {
                k: _filter_raw_rows_causal(rows, cutoff_ms, cutoff_day, ("time",))
                if isinstance(rows, list) else rows
                for k, rows in by_inst.items()
            }
            out[kind] = {**payload, "byInstrument": trunc_f}
        elif kind == "margin":
            trunc_m = {
                k: _filter_raw_rows_causal(rows, cutoff_ms, cutoff_day, ("knownAt",))
                if isinstance(rows, list) else rows
                for k, rows in by_inst.items()
            }
            out[kind] = {**payload, "byInstrument": trunc_m}
        elif kind == "st":
            trunc_st = {
                k: _filter_raw_rows_causal(rows, cutoff_ms, cutoff_day, ("knownAt", "effectiveAt", "date", "time"))
                if isinstance(rows, list) else rows
                for k, rows in by_inst.items()
            }
            out[kind] = {**payload, "byInstrument": trunc_st}
        elif kind in DERIVATIVE_FIELD_SPECS:
            trunc_d = {
                k: _filter_raw_rows_causal(rows, cutoff_ms, cutoff_day, ("knownAt", "time"))
                if isinstance(rows, list) else rows
                for k, rows in by_inst.items()
            }
            out[kind] = {**payload, "byInstrument": trunc_d}
        elif kind == "liquidations":
            out[kind] = truncate_liquidations_extra(
                payload,
                cutoff_ms,
                columns=columns,
                info=info,
                per_col_cutoff_ms=per_col_cutoff_ms,
            )
        else:
            out[kind] = payload
    return out


def suppress_nan_warning(fn, *args, **kwargs):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        return fn(*args, **kwargs)
