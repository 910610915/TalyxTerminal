"""Strictly causal bar-aligned liquidation flow helpers shared across Signal, Strategy, and Notebook.

Single source of truth for:
- Span normalization and merging (used by alignment, freeze, and precheck)
- Calendar-aware period close calculation (``1mo`` February, ``1y``, 23h DST days)
- Multi-calendar safe interval flow alignment (``align_causal_flow_matrix``)
- Per-symbol truncation for lookahead verification (``truncate_liquidations_extra``)
"""
from __future__ import annotations

import calendar
import json
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

import numpy as np

from vocabulary.identity import timeframe_ms

from .. import capabilities as CAP
from ..market_facts import column_aliases
from ..market_facts import instant_ms as _parse_optional_ms

LIQUIDATION_FIELDS: tuple[str, ...] = (
    "liq_long",
    "liq_short",
    "liq_total",
    "liq_net",
    "liq_count",
)

_TF_PART_RE = re.compile(r"^([1-9]\d*)(mo|M|y|w|d|h|m|s)$")
_DAY_MS = 86_400_000
_HOUR_MS = 3_600_000


def is_perp_instrument_dict(inst: dict[str, Any]) -> bool:
    """Return True iff a resolved Market instrument dict represents a crypto perpetual swap."""
    return inst.get("marketType") == "swap" or CAP.classify_instrument(inst).market == "CRYPTO_PERP"


def safe_tf_ms(tf: Any) -> int | None:
    """Parse a timeframe string into positive approximate milliseconds, or None."""
    if not tf or not isinstance(tf, str):
        return None
    try:
        ms_val = timeframe_ms(tf.strip(), approximate_calendar=True)
        return int(ms_val) if ms_val and ms_val > 0 else None
    except ValueError:
        return None


def calendar_bar_close_ms(open_ms: int, timeframe: str | None) -> int | None:
    """Compute exact bar close timestamp in ms, using calendar boundaries for ``mo``/``M``/``y``."""
    if not timeframe or not isinstance(timeframe, str):
        return None
    m = _TF_PART_RE.match(timeframe.strip())
    if not m:
        step = safe_tf_ms(timeframe)
        return (int(open_ms) + step) if step is not None else None
    qty = int(m.group(1))
    unit = m.group(2)
    if unit in ("mo", "M"):
        dt = datetime.fromtimestamp(open_ms / 1000.0, tz=UTC)
        total_months = dt.year * 12 + (dt.month - 1) + qty
        next_year, next_month_0 = divmod(total_months, 12)
        next_month = next_month_0 + 1
        max_day = calendar.monthrange(next_year, next_month)[1]
        next_dt = dt.replace(year=next_year, month=next_month, day=min(dt.day, max_day))
        return int(round(next_dt.timestamp() * 1000.0))
    if unit == "y":
        dt = datetime.fromtimestamp(open_ms / 1000.0, tz=UTC)
        next_year = dt.year + qty
        max_day = calendar.monthrange(next_year, dt.month)[1]
        next_dt = dt.replace(year=next_year, day=min(dt.day, max_day))
        return int(round(next_dt.timestamp() * 1000.0))
    step = safe_tf_ms(timeframe)
    return (int(open_ms) + step) if step is not None else None


def min_timeframe_duration_ms(timeframe: str | None) -> int | None:
    """Lower bound on valid physical duration for non-uniform calendar timeframes (Feb 28d, DST 23h)."""
    if not timeframe or not isinstance(timeframe, str):
        return None
    m = _TF_PART_RE.match(timeframe.strip())
    if not m:
        return safe_tf_ms(timeframe)
    qty = int(m.group(1))
    unit = m.group(2)
    if unit in ("mo", "M"):
        return qty * 28 * _DAY_MS
    if unit == "y":
        return qty * 365 * _DAY_MS
    if unit == "d":
        return max(_HOUR_MS, qty * _DAY_MS - _HOUR_MS)
    if unit == "w":
        return max(_DAY_MS, qty * 7 * _DAY_MS - _HOUR_MS)
    return safe_tf_ms(timeframe)


def timeframe_is_coarser(
    src_tf: str | None,
    *,
    target_tf: str | None = None,
    bar_dur_ms: int | None = None,
) -> bool:
    """Return True iff ``src_tf`` is strictly coarser than ``target_tf`` (or ``bar_dur_ms`` fallback)."""
    if not src_tf or not isinstance(src_tf, str):
        return False
    src_ms = safe_tf_ms(src_tf)
    if src_ms is None:
        return False
    if target_tf:
        tgt_ms = safe_tf_ms(target_tf)
        if tgt_ms is not None:
            return src_ms > tgt_ms
    if bar_dur_ms is not None:
        min_dur = min_timeframe_duration_ms(src_tf)
        return min_dur is not None and min_dur > bar_dur_ms
    return False


def merge_int_spans(spans: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """Sort and merge overlapping or adjacent half-open integer ``[start, end)`` intervals."""
    valid = sorted((int(s), int(e)) for s, e in spans if int(e) > int(s))
    if not valid:
        return []
    merged: list[tuple[int, int]] = [valid[0]]
    for s, e in valid[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e:
            if e > prev_e:
                merged[-1] = (prev_s, e)
        else:
            merged.append((s, e))
    return merged


def subtract_int_spans(
    spans: Iterable[tuple[int, int]],
    holes: Iterable[tuple[int, int]],
) -> list[tuple[int, int]]:
    """Subtract half-open ``holes`` from half-open ``spans`` and return sorted merged residuals."""
    base = merge_int_spans(spans)
    if not base:
        return []
    cut = merge_int_spans(holes)
    if not cut:
        return base
    out: list[tuple[int, int]] = []
    for s, e in base:
        cur = s
        for gs, ge in cut:
            if ge <= cur:
                continue
            if gs >= e:
                break
            if gs > cur:
                out.append((cur, gs))
            cur = max(cur, ge)
            if cur >= e:
                break
        if cur < e:
            out.append((cur, e))
    return out


def normalize_spans_ms(raw_spans: Any) -> list[tuple[int, int]]:
    """Normalize span lists (TimeRange dicts or ``[start, end]`` pairs) into sorted merged ms tuples."""
    if not raw_spans or not isinstance(raw_spans, (list, tuple)):
        return []
    pairs: list[tuple[int, int]] = []
    for item in raw_spans:
        raw_s = raw_e = None
        is_ns = False
        if isinstance(item, dict):
            raw_s, raw_e = item.get("start"), item.get("end")
            is_ns = item.get("unit") == "ns"
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            raw_s, raw_e = item[0], item[1]
        if raw_s is None or raw_e is None:
            continue
        try:
            s_val, e_val = int(raw_s), int(raw_e)
        except (TypeError, ValueError):
            s_parsed = _parse_optional_ms(raw_s)
            e_parsed = _parse_optional_ms(raw_e)
            if s_parsed is None or e_parsed is None:
                continue
            s_val, e_val = s_parsed, e_parsed
        if is_ns or abs(s_val) >= 10**14 or abs(e_val) >= 10**14:
            s_ms = (s_val + 999_999) // 1_000_000
            e_ms = e_val // 1_000_000
        else:
            s_ms, e_ms = s_val, e_val
        if e_ms > s_ms:
            pairs.append((int(s_ms), int(e_ms)))
    return merge_int_spans(pairs)


def bar_fully_covered(bar_open: int, bar_close: int, spans: list[tuple[int, int]]) -> bool:
    """Return True iff the entire half-open interval ``[bar_open, bar_close)`` lies inside a single merged span."""
    if bar_close <= bar_open or not spans:
        return False
    lo, hi = 0, len(spans)
    while lo < hi:
        mid = (lo + hi) // 2
        if spans[mid][0] <= bar_open:
            lo = mid + 1
        else:
            hi = mid
    if lo == 0:
        return False
    s_start, s_end = spans[lo - 1]
    return s_start <= bar_open and s_end >= bar_close


def normalize_liquidations_extra(extra: Any) -> dict[str, Any] | None:
    """Normalize a Parquet Arrow Table or dict ``liquidations`` extra into canonical ``{kind, timeframe, byInstrument}``.

    Preserves per-instrument ``coveredSpans`` and ``tickCoveredSpans`` even when ``rows == []``.
    """
    if extra is None:
        return None
    if hasattr(extra, "schema") and hasattr(extra, "to_pydict"):
        schema_meta = getattr(extra.schema, "metadata", None) or {}
        raw_meta = schema_meta.get(b"talyx.liquidations.meta")
        meta: dict[str, Any] = {}
        if raw_meta:
            try:
                parsed = json.loads(raw_meta.decode("utf-8"))
                if isinstance(parsed, dict):
                    meta = parsed
            except (UnicodeDecodeError, ValueError):
                meta = {}
        default_tf = meta.get("timeframe")
        raw_by_inst = meta.get("byInstrument")
        meta_by_inst: dict[str, Any] = raw_by_inst if isinstance(raw_by_inst, dict) else {}
        by_inst: dict[str, dict[str, Any]] = {}
        for iid, entry in meta_by_inst.items():
            if not isinstance(entry, dict):
                continue
            by_inst[str(iid)] = {
                "rows": [],
                "coveredSpans": list(entry.get("coveredSpans") or []),
                "tickCoveredSpans": list(entry.get("tickCoveredSpans") or []),
                "timeframe": entry.get("timeframe") or default_tf,
                **({"mixedSources": bool(entry["mixedSources"])} if "mixedSources" in entry else {}),
                **({"sourceSegments": list(entry["sourceSegments"])} if entry.get("sourceSegments") else {}),
            }
        cols = extra.to_pydict()
        iids = cols.get("instrumentId") or []
        n = len(iids)
        opens = cols.get("openMs") or [None] * n
        closes = cols.get("closeMs") or [None] * n
        longs = cols.get("longUsd") or [0.0] * n
        shorts = cols.get("shortUsd") or [0.0] * n
        counts = cols.get("count") or [None] * n
        for iid, o_v, c_v, l_v, s_v, cnt_v in zip(iids, opens, closes, longs, shorts, counts, strict=True):
            if iid is None or o_v is None or c_v is None:
                continue
            sid = str(iid)
            bucket = by_inst.setdefault(
                sid,
                {"rows": [], "coveredSpans": [], "tickCoveredSpans": [], "timeframe": default_tf},
            )
            bucket["rows"].append({
                "openMs": int(o_v),
                "closeMs": int(c_v),
                "longUsd": float(l_v) if l_v is not None else 0.0,
                "shortUsd": float(s_v) if s_v is not None else 0.0,
                "count": float(cnt_v) if cnt_v is not None else float("nan"),
            })
        return {"kind": "liquidations", "timeframe": default_tf, "byInstrument": by_inst}

    if isinstance(extra, dict):
        by_inst_raw = extra.get("byInstrument")
        if isinstance(by_inst_raw, dict):
            default_tf = extra.get("timeframe")
            normalized: dict[str, dict[str, Any]] = {}
            for key, val in by_inst_raw.items():
                if isinstance(val, dict):
                    normalized[str(key)] = {
                        "rows": list(val.get("rows") or []),
                        "coveredSpans": list(val.get("coveredSpans") or []),
                        "tickCoveredSpans": list(val.get("tickCoveredSpans") or []),
                        "timeframe": val.get("timeframe") or default_tf,
                        **({"mixedSources": bool(val["mixedSources"])} if "mixedSources" in val else {}),
                        **({"sourceSegments": list(val["sourceSegments"])} if val.get("sourceSegments") else {}),
                    }
            return {"kind": "liquidations", "timeframe": default_tf, "byInstrument": normalized}
    return None


def parse_liq_row_bounds(
    row: dict[str, Any],
    default_step_ms: int | None,
    *,
    default_tf: str | None = None,
) -> tuple[int, int] | None:
    """Extract strictly valid ``(open_ms, close_ms)`` bounds from a liquidation row."""
    raw_open = row.get("openMs")
    if raw_open is None:
        raw_open = row.get("open_ms")
    if raw_open is None:
        raw_open = row.get("time")
    open_ms = _parse_optional_ms(raw_open)
    if open_ms is None:
        return None
    raw_close = row.get("closeMs")
    if raw_close is None:
        raw_close = row.get("close_ms")
    if raw_close is None:
        raw_close = row.get("closeTime")
    close_ms = _parse_optional_ms(raw_close)
    if close_ms is None:
        if default_tf:
            close_ms = calendar_bar_close_ms(open_ms, default_tf)
        elif default_step_ms is not None:
            close_ms = open_ms + default_step_ms
    if close_ms is None or close_ms <= open_ms:
        return None
    return int(open_ms), int(close_ms)


def align_causal_flow_matrix(
    extra: Any,
    bar_opens: np.ndarray,
    bar_closes: np.ndarray,
    columns: list[str],
    info: dict[str, Any] | None = None,
    *,
    valid_mask: np.ndarray | None = None,
) -> dict[str, np.ndarray] | None:
    """Strictly causal interval flow alignment for bar-level liquidations (NEVER step-hold).

    Invariants:
    - Every periodic liquidation row carries ``(open_ms, close_ms)`` and MUST satisfy
      ``liq_open >= bar_open and liq_close <= bar_close``.
    - Only rows where ``valid_mask[r, j]`` is True (and ``bar_close > bar_open``) participate in
      interval search, coverage marking, or bucket summation. Invalid rows (such as another
      calendar's close row in a multi-calendar universe) remain ``NaN`` and NEVER steal buckets.
    - Coarser periodic buckets (e.g. ``4h`` on ``15m``/``1h`` bars) stay strictly ``NaN`` and
      NEVER leak future totals onto finer bars; non-uniform calendar bars (``1mo`` February,
      23h DST days) are NOT falsely blocked when matching the target timeframe.
    - ``liq_long``/``liq_short``/``liq_total``/``liq_net`` initialize to ``0.0`` ONLY on valid bars
      whose entire ``[bar_open, bar_close)`` falls inside ``coveredSpans``; ``liq_count`` initializes
      to ``0.0`` ONLY inside ``tickCoveredSpans``.
    """
    norm = normalize_liquidations_extra(extra)
    if norm is None:
        return None
    by_inst = norm.get("byInstrument") or {}
    if not by_inst:
        return None
    bo_arr = np.asarray(bar_opens, dtype=np.int64)
    bc_arr = np.asarray(bar_closes, dtype=np.int64)
    t_len = bo_arr.shape[0]
    n_cols = len(columns)
    if t_len == 0 or n_cols == 0:
        return None
    bo_2d = np.broadcast_to(bo_arr[:, None], (t_len, n_cols)) if bo_arr.ndim == 1 else bo_arr
    bc_2d = np.broadcast_to(bc_arr[:, None], (t_len, n_cols)) if bc_arr.ndim == 1 else bc_arr
    valid_2d: np.ndarray | None = None
    if valid_mask is not None:
        vm_arr = np.asarray(valid_mask, dtype=bool)
        valid_2d = np.broadcast_to(vm_arr[:, None], (t_len, n_cols)) if vm_arr.ndim == 1 else vm_arr

    liq_long = np.full((t_len, n_cols), np.nan, dtype=np.float64)
    liq_short = np.full((t_len, n_cols), np.nan, dtype=np.float64)
    liq_total = np.full((t_len, n_cols), np.nan, dtype=np.float64)
    liq_net = np.full((t_len, n_cols), np.nan, dtype=np.float64)
    liq_count = np.full((t_len, n_cols), np.nan, dtype=np.float64)

    aliases = column_aliases((info or {}).get("instruments") or [], columns)
    target_tf = str((info or {}).get("timeframe") or "").strip() or None
    default_tf = str(norm.get("timeframe") or "").strip() or None
    default_tf_ms = safe_tf_ms(default_tf)

    for key, inst_payload in by_inst.items():
        if not isinstance(inst_payload, dict):
            continue
        c_idx = aliases.get(str(key))
        if c_idx is None:
            continue
        covered_spans = normalize_spans_ms(inst_payload.get("coveredSpans"))
        tick_covered_spans = normalize_spans_ms(inst_payload.get("tickCoveredSpans"))
        inst_tf = str(inst_payload.get("timeframe") or "").strip() or default_tf
        inst_tf_ms = safe_tf_ms(inst_tf) or default_tf_ms
        source_segments = inst_payload.get("sourceSegments") or []

        parsed_rows: list[tuple[int, int, float, float, float]] = []
        for row in inst_payload.get("rows") or ():
            if not isinstance(row, dict):
                continue
            bounds = parse_liq_row_bounds(row, inst_tf_ms, default_tf=inst_tf)
            if bounds is None:
                continue
            r_open, r_close = bounds
            raw_l = row.get("longUsd")
            raw_s = row.get("shortUsd")
            try:
                lv = float(raw_l) if (raw_l is not None and raw_l != "" and not isinstance(raw_l, bool)) else 0.0
                sv = float(raw_s) if (raw_s is not None and raw_s != "" and not isinstance(raw_s, bool)) else 0.0
            except (TypeError, ValueError):
                continue
            if not (np.isfinite(lv) and np.isfinite(sv) and lv >= 0.0 and sv >= 0.0):
                continue
            raw_c = row.get("count")
            cv = float("nan")
            if raw_c is not None and raw_c != "" and not isinstance(raw_c, bool):
                try:
                    fc = float(raw_c)
                    if np.isfinite(fc) and fc >= 0.0:
                        cv = fc
                except (TypeError, ValueError):
                    pass
            parsed_rows.append((r_open, r_close, lv, sv, cv))
        parsed_rows.sort(key=lambda item: (item[0], item[1]))

        b_opens = bo_2d[:, c_idx]
        b_closes = bc_2d[:, c_idx]
        row_ok = b_closes > b_opens
        if valid_2d is not None:
            row_ok = row_ok & valid_2d[:, c_idx]
        valid_rows = np.flatnonzero(row_ok)
        if valid_rows.size == 0:
            continue

        v_opens = b_opens[valid_rows]
        v_closes = b_closes[valid_rows]
        if valid_rows.size > 1 and (
            np.any(v_opens[:-1] > v_opens[1:]) or np.any(v_closes[:-1] > v_closes[1:])
        ):
            order = np.argsort(v_opens, kind="mergesort")
            valid_rows = valid_rows[order]
            v_opens = v_opens[order]
            v_closes = v_closes[order]
        v_max_close = np.maximum.accumulate(v_closes)
        v_len = int(valid_rows.size)

        # Detect any valid bar overlapped by a coarser periodic timeframe or a straddling bucket.
        coarser_blocked = np.zeros(v_len, dtype=bool)
        for k in range(v_len):
            bo = int(v_opens[k])
            bc = int(v_closes[k])
            dur = bc - bo
            if (
                timeframe_is_coarser(inst_tf, target_tf=target_tf, bar_dur_ms=dur)
                and not bar_fully_covered(bo, bc, tick_covered_spans)
            ):
                coarser_blocked[k] = True
                continue
            for seg in source_segments:
                if not isinstance(seg, dict):
                    continue
                if seg.get("granularity") == "periodic" and seg.get("sourceTimeframe"):
                    seg_s = int(seg.get("startMs") or 0)
                    seg_e = int(seg.get("endMs") or 0)
                    if (
                        seg_s < bc
                        and seg_e > bo
                        and timeframe_is_coarser(str(seg["sourceTimeframe"]), target_tf=target_tf, bar_dur_ms=dur)
                    ):
                        coarser_blocked[k] = True
                        break

        # Block any valid bar overlapped by a row that does NOT fit inside [bar_open, bar_close].
        for r_open, r_close, _, _, _ in parsed_rows:
            k = int(np.searchsorted(v_max_close, r_open, side="right"))
            while k < v_len and int(v_opens[k]) < r_close:
                bo = int(v_opens[k])
                bc = int(v_closes[k])
                if r_open < bc and r_close > bo and not (r_open >= bo and r_close <= bc):
                    coarser_blocked[k] = True
                k += 1

        # Initialize covered valid bars strictly to 0.0 (USD by coveredSpans, count by tickCoveredSpans).
        for k in range(v_len):
            if coarser_blocked[k]:
                continue
            bo = int(v_opens[k])
            bc = int(v_closes[k])
            r = int(valid_rows[k])
            if bar_fully_covered(bo, bc, covered_spans):
                liq_long[r, c_idx] = 0.0
                liq_short[r, c_idx] = 0.0
                liq_total[r, c_idx] = 0.0
                liq_net[r, c_idx] = 0.0
            if bar_fully_covered(bo, bc, tick_covered_spans):
                liq_count[r, c_idx] = 0.0

        # Strictly causal interval sum over valid bars only: liq_open >= bar_open and liq_close <= bar_close.
        for r_open, r_close, lv, sv, cv in parsed_rows:
            k = int(np.searchsorted(v_opens, r_open, side="right")) - 1
            while k >= 0:
                bo = int(v_opens[k])
                bc = int(v_closes[k])
                if bo <= r_open and r_close <= bc:
                    if not coarser_blocked[k]:
                        r = int(valid_rows[k])
                        if np.isfinite(liq_long[r, c_idx]):
                            liq_long[r, c_idx] += lv
                            liq_short[r, c_idx] += sv
                            liq_total[r, c_idx] = liq_long[r, c_idx] + liq_short[r, c_idx]
                            liq_net[r, c_idx] = liq_short[r, c_idx] - liq_long[r, c_idx]
                        if np.isfinite(liq_count[r, c_idx]) and np.isfinite(cv):
                            liq_count[r, c_idx] += cv
                    break
                if int(v_max_close[k]) <= r_open:
                    break
                k -= 1

    return {
        "liq_long": liq_long,
        "liq_short": liq_short,
        "liq_total": liq_total,
        "liq_net": liq_net,
        "liq_count": liq_count,
    }


def truncate_liquidations_extra(
    payload: Any,
    cutoff_ms: int,
    *,
    columns: list[str] | None = None,
    info: dict[str, Any] | None = None,
    per_col_cutoff_ms: dict[int, int] | None = None,
) -> Any:
    """Causally clip a normalized ``liquidations`` payload per symbol using each symbol's own bar close."""
    norm_liq = normalize_liquidations_extra(payload)
    if norm_liq is None:
        return payload
    aliases = (
        column_aliases((info or {}).get("instruments") or [], columns)
        if columns is not None and per_col_cutoff_ms is not None
        else {}
    )
    default_tf = str(norm_liq.get("timeframe") or "").strip() or None
    default_tf_ms = safe_tf_ms(default_tf)
    trunc_liq: dict[str, Any] = {}
    for k, entry in (norm_liq.get("byInstrument") or {}).items():
        if not isinstance(entry, dict):
            trunc_liq[k] = entry
            continue
        c_idx = aliases.get(str(k))
        sym_cutoff = (
            min(cutoff_ms, int(per_col_cutoff_ms[c_idx]))
            if (c_idx is not None and per_col_cutoff_ms is not None and c_idx in per_col_cutoff_ms)
            else cutoff_ms
        )
        inst_tf = str(entry.get("timeframe") or "").strip() or default_tf
        inst_tf_ms = safe_tf_ms(inst_tf) or default_tf_ms
        kept_rows: list[dict[str, Any]] = []
        for row in entry.get("rows") or ():
            if not isinstance(row, dict):
                continue
            bounds = parse_liq_row_bounds(row, inst_tf_ms, default_tf=inst_tf)
            if bounds is not None and bounds[1] <= sym_cutoff:
                kept_rows.append(row)

        def _clip_spans(raw_spans: Any, limit_ms: int = sym_cutoff) -> list[list[int]]:
            clipped: list[list[int]] = []
            for s, e in normalize_spans_ms(raw_spans):
                if s < limit_ms:
                    end_c = min(e, limit_ms)
                    if end_c > s:
                        clipped.append([s, end_c])
            return clipped

        new_entry: dict[str, Any] = {
            **entry,
            "rows": kept_rows,
            "coveredSpans": _clip_spans(entry.get("coveredSpans")),
            "tickCoveredSpans": _clip_spans(entry.get("tickCoveredSpans")),
        }
        if entry.get("sourceSegments"):
            clipped_segs: list[dict[str, Any]] = []
            for seg in entry["sourceSegments"]:
                if not isinstance(seg, dict):
                    continue
                seg_s = int(seg.get("startMs") or 0)
                seg_e = int(seg.get("endMs") or 0)
                if seg_s < sym_cutoff:
                    end_c = min(seg_e, sym_cutoff)
                    if end_c > seg_s:
                        clipped_segs.append({**seg, "endMs": end_c})
            new_entry["sourceSegments"] = clipped_segs
        trunc_liq[k] = new_entry
    return {**norm_liq, "byInstrument": trunc_liq}
