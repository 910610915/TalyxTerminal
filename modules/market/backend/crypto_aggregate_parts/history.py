"""Historical cross-exchange aggregate series computation, alignment, and multi-venue loading."""

from __future__ import annotations

import asyncio
import json
import math
from typing import Any

import numpy as np
import orjson
from talyx_sdk.i18n import t

from vocabulary.identity import normalize_timeframe, timeframe_nanoseconds
from vocabulary.instruments import MarketInstrument, market_data_series

from .. import liquidation_synthesis
from ..common import DAY_NS, NS, MarketError, now_ns, time_range
from ..microstructure_parts import daily_store
from .normalize import (
    COIN_ALIASES,
    COVERAGE_GATE,
    MAX_PAGE_CHARS,
    _coingecko_spot_prices,
    _matches_margin_scope,
    format_excluded_venue,
    metric_display_label,
    normalize_instrument_coin,
    resolve_coin_from_request,
    resolve_price_collisions,
    source_display_label,
    sources_remedy,
    venue_display_name,
)


def _empty_metric_columns(metric: str) -> dict[str, list[Any]]:
    if metric == "open_interest":
        return {"time": [], "oiUsd": [], "oiCoin": []}
    if metric == "liquidations":
        return {"time": [], "longUsd": [], "shortUsd": []}
    return {"time": [], "rate8h": []}


def _bar_grid(start: int, end: int, timeframe: str) -> tuple[np.ndarray, np.ndarray]:
    """Calendar-aligned 24/7 bar grid (Monday-UTC for ``1w``, MK-H2)."""
    return liquidation_synthesis.bucket_grid(start, end, timeframe)


def _clip_wire_spans(spans: list[dict[str, Any]], lo: int, hi: int) -> list[dict[str, Any]]:
    raw = [(int(s["start"]), int(s["end"])) for s in spans if isinstance(s, dict)]
    return [time_range(a, b) for a, b in daily_store.clip_spans(raw, lo=lo, hi=hi)]


def _trim_columns_to_budget(
    payload: dict[str, Any],
    limit: int | None,
) -> dict[str, Any]:
    """Trim rows and clip/coalesce ``coveredSpans`` so serialized JSON is strictly <= ``MAX_PAGE_CHARS`` (MK-H5)."""
    tf = str(payload.get("timeframe") or "1h")
    cols = payload["columns"]
    times = cols.get("time") or []
    n = len(times)

    def _with_slice(cut: int) -> dict[str, Any]:
        sliced_cols = {k: v[cut:] for k, v in cols.items()}
        s_times = sliced_cols.get("time") or []
        if s_times and payload.get("coveredSpans"):
            lo_t = int(s_times[0])
            hi_t = liquidation_synthesis.bucket_close_of(int(s_times[-1]), tf)
            clipped_spans = _clip_wire_spans(payload["coveredSpans"], lo_t, hi_t)
        elif not s_times:
            clipped_spans = []
        else:
            clipped_spans = list(payload.get("coveredSpans") or [])
        nxt = str(s_times[0]) if (cut > 0 and s_times) else payload.get("nextBefore")
        return {
            **payload,
            "columns": sliced_cols,
            "coveredSpans": clipped_spans,
            "nextBefore": nxt,
        }

    if limit is not None and n > limit:
        payload = _with_slice(n - limit)
        cols = payload["columns"]
        times = cols.get("time") or []
        n = len(times)

    if len(orjson.dumps(payload)) <= MAX_PAGE_CHARS:
        return payload

    if n > 0:
        lo, hi = 1, n
        best = 0
        while lo <= hi:
            mid = (lo + hi) // 2
            cand = _with_slice(n - mid)
            if len(orjson.dumps(cand)) <= MAX_PAGE_CHARS:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        if best > 0:
            return _with_slice(n - best)
        # Even 1 row + metadata exceeded MAX_PAGE_CHARS: shrink metadata cleanly before giving up.
        payload = _with_slice(n - 1)

    # Coalesce fragmented coveredSpans into a single outer range, then cap warnings/excludedVenues if needed.
    spans = payload.get("coveredSpans") or []
    if len(spans) > 1:
        outer_lo = min(int(s["start"]) for s in spans)
        outer_hi = max(int(s["end"]) for s in spans)
        payload = {**payload, "coveredSpans": [time_range(outer_lo, outer_hi)]}
        if len(orjson.dumps(payload)) <= MAX_PAGE_CHARS:
            return payload
    if len(payload.get("warnings") or []) > 2:
        payload = {**payload, "warnings": list(payload["warnings"])[:2]}
        if len(orjson.dumps(payload)) <= MAX_PAGE_CHARS:
            return payload
    if len(payload.get("excludedVenues") or []) > 10:
        payload = {**payload, "excludedVenues": list(payload["excludedVenues"])[:10]}
        if len(orjson.dumps(payload)) <= MAX_PAGE_CHARS:
            return payload
    if payload.get("coveredSpans"):
        payload = {**payload, "coveredSpans": []}
        if len(orjson.dumps(payload)) <= MAX_PAGE_CHARS:
            return payload
    return payload


def _align_oi_to_grid(
    grid: np.ndarray,
    timeframe: str,
    raw_times: np.ndarray,
    oi_usd: np.ndarray,
    oi_coin: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Map raw OI observations onto target calendar-aligned grid slots (last observation per bucket)."""
    n = len(grid)
    out_usd = np.full(n, np.nan, dtype=np.float64)
    out_coin = np.full(n, np.nan, dtype=np.float64)
    if not n or not len(raw_times):
        return out_usd, out_coin
    bucket = liquidation_synthesis.bucket_opens_of(raw_times, timeframe)
    idx = np.searchsorted(grid, bucket)
    in_bounds = (idx < n) & (grid[np.minimum(idx, n - 1)] == bucket)
    for r_i, g_i in zip(np.flatnonzero(in_bounds).tolist(), idx[in_bounds].tolist(), strict=True):
        if np.isfinite(oi_usd[r_i]):
            out_usd[g_i] = oi_usd[r_i]
        if np.isfinite(oi_coin[r_i]):
            out_coin[g_i] = oi_coin[r_i]
    return out_usd, out_coin


def _align_funding_to_grid(
    grid: np.ndarray,
    grid_closes: np.ndarray,
    step_ns: int | None,
    raw_times: np.ndarray,
    rates_8h: np.ndarray,
    intervals_h: np.ndarray | None = None,
) -> np.ndarray:
    """Align 8h-normalized decimal funding rates to ``grid`` without cross-day or outage carry-over (MK-H7).

    - Daily or coarser (``step_ns is None or step_ns >= DAY_NS``): require a settlement strictly inside
      ``[grid[i], grid_closes[i])`` so a previous day's 00:00 settlement is NEVER carried across a missing day.
    - Intraday (``step_ns < DAY_NS``): carry a settlement only across its own settlement interval
      (``max(step_ns, min(interval_ns, 8h))``) so 1h Hyperliquid funding never forward-fills a 7h outage.
    """
    n = len(grid)
    out = np.full(n, np.nan, dtype=np.float64)
    if not n or not len(raw_times):
        return out
    is_daily_or_coarser = step_ns is None or step_ns >= DAY_NS
    pos = np.searchsorted(raw_times, grid_closes - 1, side="right") - 1
    for i in range(n):
        p = int(pos[i])
        if p < 0 or not np.isfinite(rates_8h[p]):
            continue
        rt = int(raw_times[p])
        g_open = int(grid[i])
        if is_daily_or_coarser:
            if rt >= g_open:
                out[i] = rates_8h[p]
            continue
        assert step_ns is not None
        iv_h = 8.0
        if intervals_h is not None and p < len(intervals_h) and np.isfinite(intervals_h[p]) and intervals_h[p] > 0:
            iv_h = float(intervals_h[p])
        iv_ns = int(round(min(max(iv_h, 0.5), 8.0) * 3600.0 * NS))
        max_age = max(step_ns, iv_ns)
        if rt >= g_open or (g_open - rt) < max_age:
            out[i] = rates_8h[p]
    return out


def _find_matching_perp_contracts(
    market,
    coin: str,
    margin_scope: str,
) -> dict[str, list[dict[str, Any]]]:
    """Find enabled crypto perpetual contracts matching ``coin`` and ``margin_scope``, grouped by ``venueId``."""
    target = COIN_ALIASES.get(coin.strip().upper(), coin.strip().upper())
    db = market.identity.db()
    rows = db.execute(
        "SELECT record FROM instruments WHERE merged_into IS NULL AND kind = 'contract' "
        "AND json_extract(record, '$.assetClass') = 'crypto' "
        "AND json_extract(record, '$.marketType') IN ('swap', 'perpetual')"
    ).fetchall()
    by_venue: dict[str, list[dict[str, Any]]] = {}
    for (raw,) in rows:
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if rec.get("active") is False or rec.get("delistedAt"):
            continue
        venue = str(rec.get("venueId") or "").lower()
        if not venue or venue not in market.registry.entries or not market.registry.enabled(venue):
            continue
        if not _matches_margin_scope(rec.get("contractOrientation"), margin_scope):
            continue
        norm_coin, scale = normalize_instrument_coin(rec)
        if norm_coin != target:
            continue
        by_venue.setdefault(venue, []).append({**rec, "_unitScale": scale})
    return by_venue


def _find_aggregate_providers(market) -> list[tuple[str, Any]]:
    """Return all enabled, usable sources implementing ``aggregate_series``, highest priority first."""
    candidates: list[tuple[tuple[int, int, str], str, Any]] = []
    for sid, entry in market.registry.entries.items():
        if not market.registry.usable(entry):
            continue
        if not callable(getattr(entry.source, "aggregate_series", None)):
            continue
        role_rank = 1 if market.registry.role(sid) == "supplement" else 0
        paid_rank = 0 if market.registry.is_paid_tier(entry) else 1
        candidates.append(((role_rank, paid_rank, sid), sid, entry.source))
    candidates.sort(key=lambda item: item[0])
    return [(sid, src) for _key, sid, src in candidates]


def _find_aggregate_provider(market) -> tuple[str, Any] | None:
    providers = _find_aggregate_providers(market)
    return providers[0] if providers else None


def _contract_unit_price(market, contract: dict[str, Any]) -> float | None:
    """Resolve latest unit price (``price / unitScale``) for a contract from board snapshot or stored OHLCV."""
    scale = float(contract.get("_unitScale") or 1.0)
    if scale <= 0:
        scale = 1.0
    venue = str(contract.get("venueId") or "").lower()
    iid = contract.get("instrumentId")
    board = getattr(market, "board", None)
    snapshots = getattr(board, "_crypto_snapshots", None) if board is not None else None
    if isinstance(snapshots, dict):
        for row in snapshots.get((venue, "swap")) or ():
            if (iid and row.get("instrumentId") == iid) or row.get("name") == contract.get("symbol"):
                last_px = row.get("last")
                if last_px is not None and math.isfinite(float(last_px)) and float(last_px) > 0:
                    return float(last_px) / scale
    store = getattr(market, "store", None)
    if store is not None and iid:
        from ..store import SeriesKey

        for tf in ("5m", "15m", "1h", "4h", "1d", "1m"):
            key = SeriesKey(iid, "ohlcv", "last", "continuous", tf)
            cols = store.last_rows(key, None, 1)
            if cols and len(cols.get("close", ())):
                close_v = float(cols["close"][-1])
                if math.isfinite(close_v) and close_v > 0:
                    return close_v / scale
    return None


def _historical_contract_closes(
    market,
    instrument_id: str | None,
    target_tf: str,
    start: int,
    end: int,
) -> dict[int, float]:
    """Read local historical OHLCV close prices aligned to ``target_tf`` buckets for honest OI conversion (MK-H7)."""
    store = getattr(market, "store", None)
    if store is None or not instrument_id:
        return {}
    from ..store import SeriesKey

    target_step = timeframe_nanoseconds(target_tf)
    cand_tfs: list[str] = [target_tf]
    for tf in ("1h", "4h", "1d", "15m", "5m"):
        if tf not in cand_tfs:
            c_step = timeframe_nanoseconds(tf)
            if target_step is None or (c_step is not None and c_step <= max(target_step, DAY_NS)):
                cand_tfs.append(tf)
    for tf in cand_tfs:
        cols = store.read(SeriesKey(instrument_id, "ohlcv", "last", "continuous", tf), start, end)
        if not cols or not len(cols.get("close", ())):
            continue
        t_arr = np.asarray(cols["time"], dtype=np.int64)
        c_arr = np.asarray(cols["close"], dtype=np.float64)
        buckets = liquidation_synthesis.bucket_opens_of(t_arr, target_tf)
        out: dict[int, float] = {}
        for b_v, c_v in zip(buckets.tolist(), c_arr.tolist(), strict=True):
            if math.isfinite(c_v) and c_v > 0:
                out[int(b_v)] = float(c_v)
        if out:
            return out
    return {}


def _intersect_span_lists(span_lists: list[list[tuple[int, int]]]) -> list[tuple[int, int]]:
    if not span_lists:
        return []
    cur = daily_store.merge_raw_spans(span_lists[0])
    for nxt_raw in span_lists[1:]:
        nxt = daily_store.merge_raw_spans(nxt_raw)
        inter: list[tuple[int, int]] = []
        for a1, b1 in cur:
            for a2, b2 in nxt:
                lo, hi = max(a1, a2), min(b1, b2)
                if hi > lo:
                    inter.append((lo, hi))
        cur = daily_store.merge_raw_spans(inter)
        if not cur:
            break
    return cur


_OI_RESAMPLE_CANDIDATES: tuple[str, ...] = ("1d", "4h", "1h", "30m", "15m", "5m")


async def _safe_page_fill(
    market,
    clean: dict[str, Any],
    series,
    *,
    start: int,
    end: int,
    limit: int,
    fill_mode: str,
    min_step_ns: int,
) -> dict[str, Any]:
    """Read a single venue's series without letting one venue's ``fill_too_large`` or outage crash aggregation."""
    if fill_mode != "await":
        try:
            return await market.data.page(
                clean, series, start=start, end=end, limit=limit, fill=fill_mode, raise_on_problem=False
            )
        except MarketError:
            return {"columns": {}}

    eff_start = start
    for _attempt in range(3):
        try:
            return await market.data.page(
                clean, series, start=eff_start, end=end, limit=limit, fill="await", raise_on_problem=False
            )
        except MarketError as exc:
            if exc.code == "fill_too_large" and end - eff_start > min_step_ns:
                est = max(1, int((exc.details or {}).get("estimatedRequests") or 100))
                ratio = min(0.8, 45.0 / est)
                span = max(min_step_ns, int((end - eff_start) * ratio))
                next_start = end - span
                if next_start <= eff_start:
                    next_start = eff_start + max(min_step_ns, (end - eff_start) // 2)
                eff_start = min(next_start, end - min_step_ns)
                continue
            break
    try:
        return await market.data.page(
            clean, series, start=start, end=end, limit=limit, fill="none", raise_on_problem=False
        )
    except MarketError:
        return {"columns": {}}


async def _read_contract_oi_buckets(
    market,
    clean: dict[str, Any],
    contract: dict[str, Any],
    target_tf: str,
    step_ns: int,
    start: int,
    end: int,
    fill_mode: str,
) -> tuple[dict[int, tuple[float, float | None]], bool]:
    """Read OI for one contract, returning ``({bucket_open_ns: (oi_usd, oi_coin)}, used_current_px_fallback)``.

    Fixes MK-C2 & MK-H7 & MK-H2:
    - Uses calendar-aligned ``bucket_open_of`` (Monday-UTC for ``1w``).
    - Scales ``oiCoin`` by ``c_scale`` (e.g. ``1000.0`` for ``1000PEPE`` / ``kPEPE``) so historical
      ``oiCoin`` matches live ``aggregate_session`` normalized coin units with ZERO 1,000x jump.
    - When ``valueQuote`` is absent, converts historical OI using historical OHLCV close prices at each
      bucket; only falls back to current price when historical OHLCV is unavailable (flagging warning).
    """
    from ..routing import in_worker

    model = MarketInstrument.from_wire(clean)
    local_tfs: list[str] = []
    for cand in (target_tf, *_OI_RESAMPLE_CANDIDATES):
        c_step = timeframe_nanoseconds(cand)
        if c_step and (
            (step_ns is not None and c_step <= step_ns and step_ns % c_step == 0)
            or (step_ns is None and c_step <= DAY_NS and DAY_NS % c_step == 0)
        ) and cand not in local_tfs:
            local_tfs.append(cand)

    eff_min_step = step_ns or DAY_NS
    expected_buckets = max(1, int((end - start) // eff_min_step))
    target_cov_buckets = int(math.ceil(expected_buckets * COVERAGE_GATE))
    req_limit = 10_000

    def _bucket_count(cand_cols: dict[str, Any]) -> int:
        raw_t = cand_cols.get("time") or ()
        if not raw_t:
            return 0
        b_arr = liquidation_synthesis.bucket_opens_of(
            np.asarray([int(t_v) for t_v in raw_t], dtype=np.int64), target_tf
        )
        return len(set(b_arr.tolist()))

    best_cols: dict[str, Any] = {}
    best_count = 0
    filled_tf: str | None = None

    if fill_mode == "await":
        for cand_tf in local_tfs:
            if not market.registry.rank(clean, "open_interest", cand_tf, history=True):
                continue
            series = market_data_series(model, "open_interest", timeframe=cand_tf)
            cand_step = timeframe_nanoseconds(cand_tf) or eff_min_step
            page = await _safe_page_fill(
                market,
                clean,
                series,
                start=start,
                end=end,
                limit=req_limit,
                fill_mode="await",
                min_step_ns=max(eff_min_step, cand_step),
            )
            cand_cols = page.get("columns") or {}
            cnt = _bucket_count(cand_cols)
            if cnt > best_count:
                best_cols = cand_cols
                best_count = cnt
                filled_tf = cand_tf
            if cnt > 0:
                break

    if best_count < target_cov_buckets:
        local_candidates: list[str | None] = [*local_tfs, None]
        for cand_tf in local_candidates:
            if cand_tf == filled_tf and cand_tf is not None:
                continue
            series = market_data_series(model, "open_interest", timeframe=cand_tf)
            page = await _safe_page_fill(
                market,
                clean,
                series,
                start=start,
                end=end,
                limit=req_limit,
                fill_mode="none",
                min_step_ns=eff_min_step,
            )
            cand_cols = page.get("columns") or {}
            cnt = _bucket_count(cand_cols)
            if cnt > best_count:
                best_cols = cand_cols
                best_count = cnt
            if best_count >= target_cov_buckets:
                break

    cols = best_cols

    t_list = [int(t_v) for t_v in (cols.get("time") or ())]
    if not t_list:
        return {}, False
    val_raw = [None if v is None else float(v) for v in (cols.get("value") or [None] * len(t_list))]
    vq_raw = [None if v is None else float(v) for v in (cols.get("valueQuote") or [None] * len(t_list))]

    c_scale = float(contract.get("_unitScale") or 1.0)
    if c_scale <= 0:
        c_scale = 1.0
    needs_px = any(
        (q_v is None or not math.isfinite(q_v)) or (b_v is None or not math.isfinite(b_v))
        for b_v, q_v in zip(val_raw, vq_raw, strict=True)
    )
    hist_closes: dict[int, float] = {}
    c_unit_px: float | None = None
    if needs_px:
        hist_closes = await in_worker(_historical_contract_closes, market, clean.get("instrumentId"), target_tf, start, end)
        c_unit_px = await in_worker(_contract_unit_price, market, contract)
    c_ref_px = (c_unit_px * c_scale) if c_unit_px is not None else None
    used_current_px_fallback = False

    buckets_arr = liquidation_synthesis.bucket_opens_of(np.asarray(t_list, dtype=np.int64), target_tf)
    per_bucket: dict[int, tuple[int, float, float | None]] = {}
    for ts_v, b_open_v, b_v, q_v in zip(t_list, buckets_arr.tolist(), val_raw, vq_raw, strict=True):
        bucket = int(b_open_v)
        hist_px = hist_closes.get(bucket)
        bucket_px = hist_px if hist_px is not None else c_ref_px
        if q_v is not None and math.isfinite(q_v):
            usd_v: float | None = q_v
        elif b_v is not None and math.isfinite(b_v) and bucket_px is not None and bucket_px > 0:
            usd_v = b_v * bucket_px
            if hist_px is None:
                used_current_px_fallback = True
        else:
            usd_v = None

        if b_v is not None and math.isfinite(b_v):
            # MK-C2: scale contract base units (e.g. 1000PEPE) into true normalized coin units (PEPE)!
            coin_v: float | None = b_v * c_scale
        elif usd_v is not None and bucket_px is not None and bucket_px > 0:
            # bucket_px is per contract-base; unit_px = bucket_px / c_scale -> usd_v / unit_px = (usd_v / bucket_px) * c_scale
            coin_v = (usd_v / bucket_px) * c_scale
            if hist_px is None:
                used_current_px_fallback = True
        else:
            coin_v = None

        if usd_v is None or not math.isfinite(usd_v):
            continue
        prev = per_bucket.get(bucket)
        if prev is None or ts_v >= prev[0]:
            per_bucket[bucket] = (
                ts_v,
                usd_v,
                coin_v if (coin_v is not None and math.isfinite(coin_v)) else None,
            )
    return {b: (u, c) for b, (_ts, u, c) in per_bucket.items()}, used_current_px_fallback


async def _load_venue_series_for_aggregate(
    market,
    venue_id: str,
    contracts: list[dict[str, Any]],
    metric: str,
    timeframe: str,
    start: int,
    end: int,
    fill_mode: str,
) -> dict[str, Any] | None:
    """Load and combine matching contracts for one venue for ``local_sum`` aggregation.

    Fixes MK-C5 (intra-venue multi-contract omission & OI cliff):
    - Never silently drops the primary contract while reporting the venue as 100% covered from a small
      secondary contract.
    - Intersects bucket/coverage timestamps across included contracts so history & live sum the exact
      same ``includedContracts`` set with ZERO cliff.
    """
    from ..routing import in_worker
    from ..sources import crypto_derivatives

    ordered = sorted(
        contracts,
        key=lambda c: (
            0 if c.get("contractOrientation") == "linear" and c.get("quote") == "USDT" else 1,
            c.get("symbol", ""),
        ),
    )
    step_ns = timeframe_nanoseconds(timeframe)
    eff_step = step_ns or DAY_NS
    unit_prices: list[float] = []
    for c in ordered:
        up = await in_worker(_contract_unit_price, market, c)
        if up is not None:
            unit_prices.append(up)
    venue_unit_price = unit_prices[0] if unit_prices else None

    if metric == "open_interest":
        contract_timeout = 7.5

        async def _load_one_oi(contract: dict[str, Any]) -> tuple[str, dict[int, tuple[float, float | None]], bool]:
            clean = {k: v for k, v in contract.items() if not k.startswith("_")}
            cid = str(clean.get("instrumentId") or "")
            if fill_mode != "await":
                buckets, used_fb = await _read_contract_oi_buckets(
                    market, clean, contract, timeframe, eff_step, start, end, fill_mode
                )
                return cid, buckets, used_fb
            try:
                buckets, used_fb = await asyncio.wait_for(
                    _read_contract_oi_buckets(
                        market, clean, contract, timeframe, eff_step, start, end, "await"
                    ),
                    timeout=contract_timeout,
                )
                return cid, buckets, used_fb
            except (TimeoutError, MarketError):
                buckets, used_fb = await _read_contract_oi_buckets(
                    market, clean, contract, timeframe, eff_step, start, end, "none"
                )
                return cid, buckets, used_fb

        raw_results = await asyncio.gather(*(_load_one_oi(c) for c in ordered), return_exceptions=True)
        contract_buckets: list[tuple[str, dict[int, tuple[float, float | None]], bool]] = []
        for idx_c, res in enumerate(raw_results):
            if isinstance(res, BaseException) or not res[1]:
                if idx_c == 0:
                    # Primary contract unavailable/empty: never pretend secondary Coin-M alone is 100% of venue (MK-C5).
                    return None
                continue
            contract_buckets.append(res)
        if not contract_buckets:
            return None

        primary_id, primary_b, primary_fb = contract_buckets[0]
        primary_keys = set(primary_b.keys())
        latest_primary_ts = max(primary_keys)
        included_pairs: list[tuple[str, dict[int, tuple[float, float | None]]]] = [(primary_id, primary_b)]
        used_current_px_fb = primary_fb
        common_ts = set(primary_keys)
        for cid, bmap, fb in contract_buckets[1:]:
            if latest_primary_ts not in bmap:
                continue
            overlap = common_ts & set(bmap.keys())
            if len(primary_keys) > 0 and (len(overlap) / len(primary_keys)) >= COVERAGE_GATE:
                included_pairs.append((cid, bmap))
                common_ts = overlap
                used_current_px_fb = used_current_px_fb or fb

        if not common_ts:
            return None
        sorted_ts = sorted(common_ts)
        usd_vals: list[float] = []
        coin_vals: list[float] = []
        for ts in sorted_ts:
            u_sum = 0.0
            c_sum = 0.0
            c_ok = True
            for _cid, bmap in included_pairs:
                uv, cv = bmap[ts]
                u_sum += uv
                if cv is not None and math.isfinite(cv):
                    c_sum += cv
                else:
                    c_ok = False
            usd_vals.append(u_sum)
            coin_vals.append(c_sum if c_ok else float("nan"))
        usd_arr = np.asarray(usd_vals, dtype=np.float64)
        coin_arr = np.asarray(coin_vals, dtype=np.float64)
        return {
            "time": np.asarray(sorted_ts, dtype=np.int64),
            "oiUsd": usd_arr,
            "oiCoin": coin_arr,
            "oiUsdWeight": float(np.nanmedian(usd_arr)) if len(usd_arr) else 0.0,
            "unitPrice": venue_unit_price,
            "includedContracts": [cid for cid, _ in included_pairs if cid],
            "usedCurrentPriceFallback": used_current_px_fb,
        }

    if metric == "liquidations":
        async def _load_one_liq(contract: dict[str, Any]) -> tuple[str, dict[str, Any]]:
            clean = {k: v for k, v in contract.items() if not k.startswith("_")}
            model = MarketInstrument.from_wire(clean)
            series = market_data_series(model, "liquidations", timeframe=timeframe)
            page = await _safe_page_fill(
                market, clean, series, start=start, end=end, limit=5000, fill_mode=fill_mode, min_step_ns=eff_step
            )
            return str(clean.get("instrumentId") or ""), page

        liq_results = await asyncio.gather(*(_load_one_liq(c) for c in ordered), return_exceptions=True)
        loaded_pages: list[tuple[str, dict[str, Any], list[tuple[int, int]]]] = []
        for idx_c, res in enumerate(liq_results):
            if isinstance(res, BaseException):
                if idx_c == 0:
                    return None
                continue
            cid, page = res
            cov_spans = [(int(sp["start"]), int(sp["end"])) for sp in (page.get("coveredSpans") or ())]
            if not cov_spans:
                if idx_c == 0:
                    # MK-C5: if primary contract has no liquidation coverage, never mark venue covered via secondary!
                    return None
                continue
            loaded_pages.append((cid, page, cov_spans))
        if not loaded_pages:
            return None

        # Only include secondary contracts whose intersected coverage keeps >=95% of primary covered duration.
        primary_cid, primary_page, primary_spans = loaded_pages[0]
        primary_dur = sum(b - a for a, b in daily_store.merge_raw_spans(primary_spans))
        included_liq: list[tuple[str, dict[str, Any]]] = [(primary_cid, primary_page)]
        cur_cov = daily_store.merge_raw_spans(primary_spans)
        for cid, page, cov_spans in loaded_pages[1:]:
            inter = _intersect_span_lists([cur_cov, cov_spans])
            inter_dur = sum(b - a for a, b in inter)
            if primary_dur > 0 and (inter_dur / primary_dur) >= COVERAGE_GATE:
                included_liq.append((cid, page))
                cur_cov = inter

        by_ts_long: dict[int, float] = {}
        by_ts_short: dict[int, float] = {}
        for _cid, page in included_liq:
            cols = page.get("columns") or {}
            t_list = [int(t_v) for t_v in (cols.get("time") or ())]
            if not t_list:
                continue
            b_arr = liquidation_synthesis.bucket_opens_of(np.asarray(t_list, dtype=np.int64), timeframe)
            l_list = [0.0 if v is None else float(v) for v in (cols.get("longUsd") or ())]
            s_list = [0.0 if v is None else float(v) for v in (cols.get("shortUsd") or ())]
            for b_open, lv, sv in zip(b_arr.tolist(), l_list, s_list, strict=True):
                bi = int(b_open)
                by_ts_long[bi] = by_ts_long.get(bi, 0.0) + lv
                by_ts_short[bi] = by_ts_short.get(bi, 0.0) + sv
        sorted_ts = sorted(by_ts_long)
        return {
            "time": np.asarray(sorted_ts, dtype=np.int64),
            "longUsd": np.asarray([by_ts_long[ts] for ts in sorted_ts], dtype=np.float64),
            "shortUsd": np.asarray([by_ts_short[ts] for ts in sorted_ts], dtype=np.float64),
            "coveredSpans": cur_cov,
            "unitPrice": venue_unit_price,
            "includedContracts": [cid for cid, _ in included_liq if cid],
        }

    # funding_rate
    rate_accum: dict[int, list[tuple[float, float, float]]] = {}
    oi_accum: dict[int, float] = {}
    included_cids: list[str] = []

    async def _load_one_funding(
        contract: dict[str, Any],
    ) -> tuple[str, dict[str, Any], dict[int, tuple[float, float | None]]]:
        clean = {k: v for k, v in contract.items() if not k.startswith("_")}
        model = MarketInstrument.from_wire(clean)
        series = market_data_series(model, "funding_rate")
        page = await _safe_page_fill(
            market, clean, series, start=start, end=end, limit=5000, fill_mode=fill_mode, min_step_ns=eff_step
        )
        oi_buckets, _fb = await _read_contract_oi_buckets(
            market, clean, contract, timeframe, eff_step, start, end, "none"
        )
        return str(clean.get("instrumentId") or ""), page, oi_buckets

    fr_results = await asyncio.gather(*(_load_one_funding(c) for c in ordered), return_exceptions=True)
    for idx_c, res in enumerate(fr_results):
        if isinstance(res, BaseException):
            if idx_c == 0:
                return None
            continue
        cid, page, oi_buckets = res
        cols = page.get("columns") or {}
        t_list = [int(t_v) for t_v in (cols.get("time") or ())]
        if not t_list:
            if idx_c == 0:
                return None
            continue
        if cid:
            included_cids.append(cid)
        r_list = [float("nan") if v is None else float(v) for v in (cols.get("rate") or ())]
        iv_list = [8.0 if v is None else float(v) for v in (cols.get("intervalHours") or [8.0] * len(t_list))]
        r8_list = [crypto_derivatives.normalize_funding_8h(r, iv) for r, iv in zip(r_list, iv_list, strict=True)]

        for ob, (oqv, _ocv) in oi_buckets.items():
            if math.isfinite(oqv) and oqv >= 0:
                oi_accum[ob] = oi_accum.get(ob, 0.0) + oqv

        b_arr = liquidation_synthesis.bucket_opens_of(np.asarray(t_list, dtype=np.int64), timeframe)
        for ts_v, ob_v, r8, iv_h in zip(t_list, b_arr.tolist(), r8_list, iv_list, strict=True):
            if not math.isfinite(r8):
                continue
            w = oi_buckets[int(ob_v)][0] if int(ob_v) in oi_buckets else 0.0
            rate_accum.setdefault(ts_v, []).append((r8, w, iv_h))

    if not rate_accum:
        return None
    sorted_ft = sorted(rate_accum)
    merged_r8: list[float] = []
    merged_iv: list[float] = []
    for ts_v in sorted_ft:
        pairs = rate_accum[ts_v]
        w_sum = sum(w for _r, w, _iv in pairs)
        if w_sum > 0:
            merged_r8.append(sum(r * w for r, w, _iv in pairs) / w_sum)
        else:
            merged_r8.append(sum(r for r, _w, _iv in pairs) / len(pairs))
        merged_iv.append(min(iv for _r, _w, iv in pairs))
    out: dict[str, Any] = {
        "time": np.asarray(sorted_ft, dtype=np.int64),
        "rate8h": np.asarray(merged_r8, dtype=np.float64),
        "intervalHours": np.asarray(merged_iv, dtype=np.float64),
        "unitPrice": venue_unit_price,
        "includedContracts": included_cids,
    }
    if oi_accum:
        sorted_ot = sorted(oi_accum)
        out["oiTime"] = np.asarray(sorted_ot, dtype=np.int64)
        out["oiUsd"] = np.asarray([oi_accum[ts] for ts in sorted_ot], dtype=np.float64)
        out["oiUsdWeight"] = float(np.nanmedian(out["oiUsd"]))
    return out


def compute_local_sum_aggregate_series(
    *,
    coin: str,
    metric: str,
    timeframe: str,
    start: int,
    end: int,
    venue_series: dict[str, dict[str, Any]],
    coingecko_price: float | None = None,
    limit: int | None = None,
    allow_recent_overlap: bool = False,
    market: Any = None,
    meta_out: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Pure anti-cliff local-sum cross-exchange series aggregation over ``[start, end)``."""
    tf = normalize_timeframe(timeframe)
    step_ns = timeframe_nanoseconds(tf)
    if step_ns is None and not tf.endswith(("mo", "y")):
        raise MarketError("invalid_input", t("Unsupported timeframe {tf}", tf=timeframe))
    grid, grid_closes = _bar_grid(start, end, tf)
    n_grid = len(grid)
    excluded: list[dict[str, str]] = []
    warnings: list[str] = []
    status_text: str | None = None
    status_detail: str | None = None
    remedy: dict[str, Any] | None = None

    def _finish(
        *,
        included: list[str],
        cols: dict[str, list[Any]],
        covered: list[tuple[int, int]],
        trim: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "coin": coin,
            "metric": metric,
            "timeframe": tf,
            "mode": "local_sum",
            "source": "local_sum",
            "sourceLabel": source_display_label(market, "local_sum", "local_sum"),
            "includedVenues": included,
            "includedVenueNames": [venue_display_name(market, v) for v in included],
            "excludedVenues": excluded,
            "warnings": warnings,
            "statusText": status_text,
            "statusDetail": status_detail,
            "remedy": remedy,
            "coveredSpans": [time_range(a, b) for a, b in covered],
            "nextBefore": None,
            "columns": cols,
        }
        return _trim_columns_to_budget(payload, limit) if trim else payload

    # Price collision guard across venues with unitPrice
    priced_entries = [
        {
            "venueId": vid,
            "unitPrice": data["unitPrice"],
            "oiUsd": data.get("oiUsdWeight", 0.0),
        }
        for vid, data in sorted(venue_series.items())
        if data.get("unitPrice") is not None
        and math.isfinite(float(data["unitPrice"]))
        and float(data["unitPrice"]) > 0
    ]
    if len(priced_entries) >= 2:
        kept_entries, _ref_px, collisions = resolve_price_collisions(
            coin, priced_entries, coingecko_price=coingecko_price
        )
        kept_ids = {str(e["venueId"]) for e in kept_entries}
        for col in collisions:
            excluded.append(format_excluded_venue(market, col["venueId"], col["reason"]))
        active_venues = {
            vid: data
            for vid, data in venue_series.items()
            if vid in kept_ids or data.get("unitPrice") is None
        }
    else:
        active_venues = dict(venue_series)

    if n_grid == 0:
        return _finish(included=[], cols=_empty_metric_columns(metric), covered=[], trim=False)

    if metric == "open_interest":
        raw_aligned: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        aligned: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        cov_excluded: list[dict[str, str]] = []
        venue_weights: dict[str, float] = {}
        for vid in sorted(active_venues):
            d = active_venues[vid]
            usd_arr, coin_arr = _align_oi_to_grid(
                grid,
                tf,
                np.asarray(d.get("time", ()), dtype=np.int64),
                np.asarray(d.get("oiUsd", ()), dtype=np.float64),
                np.asarray(d.get("oiCoin", ()), dtype=np.float64),
            )
            raw_aligned[vid] = (usd_arr, coin_arr)
            finite_u = usd_arr[np.isfinite(usd_arr)]
            w = float(d.get("oiUsdWeight") or 0.0)
            if w <= 0 and len(finite_u):
                w = float(np.median(finite_u))
            venue_weights[vid] = max(0.0, w)
            cov = float(np.isfinite(usd_arr).sum()) / n_grid
            if cov >= COVERAGE_GATE:
                aligned[vid] = (usd_arr, coin_arr)
            else:
                cov_excluded.append(format_excluded_venue(market, vid, f"coverage_below_95pct ({cov * 100:.1f}%)"))

        # MK-C5 Honest zero-key OI behavior:
        # On default windows (allow_recent_overlap=True), NEVER silently kick out a major venue
        # (e.g. Binance with 45% market share and a 30d free OI cap) just because the chart window is 200d!
        # Pick the LONGEST recent overlap that includes >= 2 venues AND captures >= 90% of total venue OI
        # weight (plus Binance when present), without collapsing 30d down to 6d for a tiny 1.5% tail venue.
        total_w_all = sum(venue_weights.values())
        cur_weight_initial = sum(venue_weights.get(v, 0.0) for v in aligned)
        excluded_major = (
            (total_w_all > 0 and cur_weight_initial < 0.80 * total_w_all)
            or any(
                (ex["venueId"] == "binance" or (total_w_all > 0 and venue_weights.get(ex["venueId"], 0.0) >= 0.20 * total_w_all))
                for ex in cov_excluded
            )
        )
        if allow_recent_overlap and len(raw_aligned) >= 2 and (len(aligned) < 2 or excluded_major):
            min_bars = min(5, n_grid)
            cand_starts = sorted({
                int(np.flatnonzero(np.isfinite(u_a))[0])
                for u_a, _c_a in raw_aligned.values()
                if np.any(np.isfinite(u_a))
            })
            cur_weight = sum(venue_weights.get(v, 0.0) for v in aligned)
            best_choice: tuple[float, int, dict[str, tuple[np.ndarray, np.ndarray]], list[dict[str, str]]] | None = None
            for s_idx in cand_starts:
                if s_idx <= 0:
                    continue
                sub_n = n_grid - s_idx
                if sub_n < min_bars:
                    break
                sub_aligned: dict[str, tuple[np.ndarray, np.ndarray]] = {}
                sub_excl: list[dict[str, str]] = []
                for vid, (u_a, c_a) in raw_aligned.items():
                    u_sub = u_a[s_idx:]
                    c_sub = c_a[s_idx:]
                    cov = float(np.isfinite(u_sub).sum()) / sub_n
                    if cov >= COVERAGE_GATE:
                        sub_aligned[vid] = (u_sub, c_sub)
                    else:
                        sub_excl.append(
                            format_excluded_venue(market, vid, f"coverage_below_95pct ({cov * 100:.1f}%)")
                        )
                if len(sub_aligned) < 2:
                    continue
                sub_weight = sum(venue_weights.get(v, 0.0) for v in sub_aligned)
                improves = (len(aligned) < 2) or (sub_weight > cur_weight * 1.05) or (
                    "binance" in sub_aligned and "binance" not in aligned
                )
                if not improves:
                    continue
                if best_choice is None:
                    best_choice = (sub_weight, s_idx, sub_aligned, sub_excl)
                elif sub_weight > best_choice[0] * 1.05:
                    # Only shorten the window further if it adds a material (>5%) share of total OI.
                    best_choice = (sub_weight, s_idx, sub_aligned, sub_excl)
                # Once we already capture >=90% of total OI (including Binance if present), keep the longest window!
                if best_choice is not None and total_w_all > 0:
                    has_bn = ("binance" not in raw_aligned) or ("binance" in best_choice[2])
                    if has_bn and (best_choice[0] / total_w_all) >= 0.90:
                        break
            if best_choice is not None:
                _bw, s_idx, sub_aligned, sub_excl = best_choice
                grid = grid[s_idx:]
                grid_closes = grid_closes[s_idx:]
                n_grid = len(grid)
                aligned = sub_aligned
                cov_excluded = sub_excl
                span_days = max(1, round((int(grid_closes[-1]) - int(grid[0])) / float(DAY_NS)))
                inc_names = ", ".join(venue_display_name(market, v) for v in sorted(aligned))
                status_text = t("Last {days}d", days=span_days)
                status_detail = t(
                    "Showing the common {days}-day history window across {venues}. Configure Coinalyze or CoinGlass for longer multi-exchange history.",
                    days=span_days,
                    venues=inc_names,
                )
                remedy = sources_remedy()

        excluded.extend(cov_excluded)
        included = sorted(aligned)
        if any(active_venues[v].get("usedCurrentPriceFallback") for v in included):
            warnings.append(
                t("Historical OHLCV was unavailable for some contracts; historical OI USD was estimated using latest price")
            )
        if len(included) < 2:
            warnings.append(
                t("Fewer than 2 venues meet 95% coverage for aggregated {metric}", metric=metric_display_label(metric))
            )
            status_text = status_text or t("Insufficient coverage")
            status_detail = status_detail or t(
                "Fewer than 2 exchanges have 95% open interest history in this window."
            )
            remedy = remedy or sources_remedy()
            return _finish(included=included, cols=_empty_metric_columns(metric), covered=[], trim=False)

        valid_mask = np.ones(n_grid, dtype=bool)
        for vid in included:
            valid_mask &= np.isfinite(aligned[vid][0])
        idxs = np.flatnonzero(valid_mask)
        sum_usd = np.zeros(len(idxs), dtype=np.float64)
        sum_coin = np.zeros(len(idxs), dtype=np.float64)
        coin_ok = np.ones(len(idxs), dtype=bool)
        for vid in included:
            u_a, c_a = aligned[vid]
            sum_usd += u_a[idxs]
            c_sl = c_a[idxs]
            coin_ok &= np.isfinite(c_sl)
            sum_coin += np.where(np.isfinite(c_sl), c_sl, 0.0)
        covered = daily_store.merge_raw_spans(
            [(int(grid[i]), int(grid_closes[i])) for i in idxs.tolist()]
        )
        cols = {
            "time": [str(int(grid[i])) for i in idxs.tolist()],
            "oiUsd": [round(float(v), 2) for v in sum_usd.tolist()],
            "oiCoin": [
                round(float(v), 6) if ok else None
                for v, ok in zip(sum_coin.tolist(), coin_ok.tolist(), strict=True)
            ],
        }
        return _finish(included=included, cols=cols, covered=covered)

    if metric == "liquidations":
        liq_aligned: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
        for vid in sorted(active_venues):
            d = active_venues[vid]
            raw_spans = [(int(a), int(b)) for a, b in (d.get("coveredSpans") or ())]
            tagged = [[a, b, "have"] for a, b in daily_store.merge_raw_spans(raw_spans)]
            cov_mask = np.zeros(n_grid, dtype=bool)
            if tagged:
                from ..store import Spans

                for i in range(n_grid):
                    if not Spans.missing(tagged, int(grid[i]), int(grid_closes[i])):
                        cov_mask[i] = True
            cov = float(cov_mask.sum()) / n_grid
            if cov < COVERAGE_GATE:
                excluded.append(format_excluded_venue(market, vid, f"coverage_below_95pct ({cov * 100:.1f}%)"))
                continue
            l_arr = np.zeros(n_grid, dtype=np.float64)
            s_arr = np.zeros(n_grid, dtype=np.float64)
            r_times = np.asarray(d.get("time", ()), dtype=np.int64)
            r_long = np.asarray(d.get("longUsd", ()), dtype=np.float64)
            r_short = np.asarray(d.get("shortUsd", ()), dtype=np.float64)
            if len(r_times):
                bucket = liquidation_synthesis.bucket_opens_of(r_times, tf)
                idx = np.searchsorted(grid, bucket)
                in_b = (idx < n_grid) & (grid[np.minimum(idx, n_grid - 1)] == bucket)
                for r_i, g_i in zip(np.flatnonzero(in_b).tolist(), idx[in_b].tolist(), strict=True):
                    if cov_mask[g_i]:
                        if np.isfinite(r_long[r_i]):
                            l_arr[g_i] += r_long[r_i]
                        if np.isfinite(r_short[r_i]):
                            s_arr[g_i] += r_short[r_i]
            liq_aligned[vid] = (l_arr, s_arr, cov_mask)

        included = sorted(liq_aligned)
        if len(included) < 2:
            warnings.append(
                t("Fewer than 2 venues meet 95% coverage for aggregated {metric}", metric=metric_display_label(metric))
            )
            status_text = t("Configure history source")
            status_detail = t(
                "Cross-exchange historical liquidations require Coinalyze, CoinGlass, or local recordings across at least 2 exchanges."
            )
            remedy = sources_remedy()
            return _finish(included=included, cols=_empty_metric_columns(metric), covered=[], trim=False)

        joint_mask = np.ones(n_grid, dtype=bool)
        for vid in included:
            joint_mask &= liq_aligned[vid][2]
        idxs = np.flatnonzero(joint_mask)
        sum_l = np.zeros(len(idxs), dtype=np.float64)
        sum_s = np.zeros(len(idxs), dtype=np.float64)
        for vid in included:
            sum_l += liq_aligned[vid][0][idxs]
            sum_s += liq_aligned[vid][1][idxs]
        covered = daily_store.merge_raw_spans(
            [(int(grid[i]), int(grid_closes[i])) for i in idxs.tolist()]
        )
        cols = {
            "time": [str(int(grid[i])) for i in idxs.tolist()],
            "longUsd": [round(float(v), 2) for v in sum_l.tolist()],
            "shortUsd": [round(float(v), 2) for v in sum_s.tolist()],
        }
        return _finish(included=included, cols=cols, covered=covered)

    # funding_rate
    funding_aligned: dict[str, np.ndarray] = {}
    oi_aligned: dict[str, np.ndarray] = {}
    for vid in sorted(active_venues):
        d = active_venues[vid]
        iv_arr = (
            np.asarray(d["intervalHours"], dtype=np.float64)
            if d.get("intervalHours") is not None
            else None
        )
        f_arr = _align_funding_to_grid(
            grid,
            grid_closes,
            step_ns,
            np.asarray(d.get("time", ()), dtype=np.int64),
            np.asarray(d.get("rate8h", ()), dtype=np.float64),
            intervals_h=iv_arr,
        )
        f_cov = float(np.isfinite(f_arr).sum()) / n_grid
        if f_cov >= COVERAGE_GATE:
            funding_aligned[vid] = f_arr
            if d.get("oiTime") is not None and d.get("oiUsd") is not None:
                o_usd, _ = _align_oi_to_grid(
                    grid,
                    tf,
                    np.asarray(d["oiTime"], dtype=np.int64),
                    np.asarray(d["oiUsd"], dtype=np.float64),
                    np.full(len(d["oiTime"]), np.nan, dtype=np.float64),
                )
                if float(np.isfinite(o_usd).sum()) / n_grid >= COVERAGE_GATE:
                    oi_aligned[vid] = o_usd
        else:
            excluded.append(format_excluded_venue(market, vid, f"coverage_below_95pct ({f_cov * 100:.1f}%)"))

    oi_weighted_venues = sorted(vid for vid in funding_aligned if vid in oi_aligned)
    use_equal_weight = False
    if len(oi_weighted_venues) >= 2:
        included = oi_weighted_venues
    elif len(funding_aligned) >= 2:
        included = sorted(funding_aligned)
        use_equal_weight = True
        warnings.append(
            t("Historical OI coverage < 2 venues; using equal-weighted cross-exchange 8h funding mean")
        )
        status_text = t("Equal-weighted")
        status_detail = t("Historical open interest was unavailable for weighting; showing equal-weighted 8h funding mean.")
    else:
        included = sorted(funding_aligned)
        warnings.append(
            t("Fewer than 2 venues meet 95% coverage for aggregated {metric}", metric=metric_display_label(metric))
        )
        status_text = t("Insufficient coverage")
        status_detail = t("Fewer than 2 exchanges have 95% funding history in this window.")
        remedy = sources_remedy()
        return _finish(included=included, cols=_empty_metric_columns(metric), covered=[], trim=False)

    if meta_out is not None:
        meta_out["useEqualWeight"] = use_equal_weight

    valid_mask = np.ones(n_grid, dtype=bool)
    for vid in included:
        valid_mask &= np.isfinite(funding_aligned[vid])
        if not use_equal_weight:
            valid_mask &= np.isfinite(oi_aligned[vid])
    idxs = np.flatnonzero(valid_mask)
    rates_out: list[float] = []
    for i in idxs.tolist():
        if use_equal_weight:
            vals = [float(funding_aligned[vid][i]) for vid in included]
            rates_out.append(round(sum(vals) / len(vals), 8))
        else:
            num = 0.0
            den = 0.0
            for vid in included:
                w = max(0.0, float(oi_aligned[vid][i]))
                num += float(funding_aligned[vid][i]) * w
                den += w
            val = (num / den) if den > 0 else (sum(float(funding_aligned[vid][i]) for vid in included) / len(included))
            rates_out.append(round(val, 8))
    covered = daily_store.merge_raw_spans(
        [(int(grid[i]), int(grid_closes[i])) for i in idxs.tolist()]
    )
    cols = {
        "time": [str(int(grid[i])) for i in idxs.tolist()],
        "rate8h": rates_out,
    }
    return _finish(included=included, cols=cols, covered=covered)


async def read_crypto_aggregate_series_with_context(
    market,
    request: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, list[str]], dict[str, Any]]:
    """Read historical aggregate series AND return ``(page, included_contracts, session_meta)`` for live parity."""
    from ..routing import in_worker

    coin = await in_worker(resolve_coin_from_request, market, request)
    metric = str(request["metric"])
    tf = normalize_timeframe(str(request["timeframe"]))
    margin_scope = str(request.get("marginScope") or "all_perp")
    fill_mode = str(request.get("fill") or "await")
    limit = int(request["limit"]) if request.get("limit") is not None else None
    step_ns = timeframe_nanoseconds(tf) or DAY_NS
    now = now_ns()
    end = int(request["end"]) if request.get("end") is not None else now
    explicit_start = request.get("start") is not None
    start = int(request["start"]) if explicit_start else max(0, end - (limit or 200) * step_ns)
    if end <= start:
        raise MarketError("invalid_input", t("end precedes start"))

    # Prefer configured native aggregate providers via registry.call (MS-H2).
    for provider_id, _source_obj in _find_aggregate_providers(market):
        try:
            ans = await market.registry.call(
                provider_id, "aggregate_series", coin, metric, tf, start, end, margin_scope
            )
            if isinstance(ans, dict) and ans.get("columns") is not None:
                inc_venues = list(ans.get("includedVenues") or [])
                raw_excl = list(ans.get("excludedVenues") or [])
                excl_wire = [
                    e
                    if isinstance(e, dict) and "venueName" in e and "reasonLabel" in e
                    else format_excluded_venue(market, str(e.get("venueId") or ""), str(e.get("reason") or ""))
                    for e in raw_excl
                    if isinstance(e, dict)
                ]
                payload: dict[str, Any] = {
                    "coin": coin,
                    "metric": metric,
                    "timeframe": tf,
                    "mode": "provider_aggregate",
                    "source": provider_id,
                    "sourceLabel": source_display_label(market, "provider_aggregate", provider_id),
                    "includedVenues": inc_venues,
                    "includedVenueNames": [venue_display_name(market, v) for v in inc_venues],
                    "excludedVenues": excl_wire,
                    "warnings": list(ans.get("warnings") or []),
                    "statusText": ans.get("statusText"),
                    "statusDetail": ans.get("statusDetail"),
                    "remedy": ans.get("remedy"),
                    "coveredSpans": list(ans.get("coveredSpans") or []),
                    "nextBefore": ans.get("nextBefore"),
                    "columns": ans["columns"],
                }
                return _trim_columns_to_budget(payload, limit), {}, {}
        except MarketError as exc:
            if exc.code not in ("unsupported", "no_data"):
                raise

    # Local multi-venue sum fallback with bounded per-venue timeout.
    by_venue = await in_worker(_find_matching_perp_contracts, market, coin, margin_scope)
    cg_px, _cg_mc = await in_worker(_coingecko_spot_prices, market)
    venue_timeout = float(request.get("_venueTimeoutSeconds") or 12.0)

    async def _load_venue_bounded(vid: str, contracts: list[dict[str, Any]]) -> tuple[str, dict[str, Any] | None]:
        coro = _load_venue_series_for_aggregate(
            market, vid, contracts, metric, tf, start, end, fill_mode
        )
        if fill_mode != "await":
            try:
                return vid, await coro
            except MarketError:
                return vid, None
        try:
            return vid, await asyncio.wait_for(coro, timeout=venue_timeout)
        except (TimeoutError, MarketError):
            try:
                return vid, await _load_venue_series_for_aggregate(
                    market, vid, contracts, metric, tf, start, end, "none"
                )
            except MarketError:
                return vid, None

    venue_pairs = await asyncio.gather(
        *(_load_venue_bounded(vid, contracts) for vid, contracts in sorted(by_venue.items()))
    )
    venue_series: dict[str, dict[str, Any]] = {
        vid: loaded for vid, loaded in venue_pairs if loaded is not None
    }
    session_meta: dict[str, Any] = {}
    page = await in_worker(
        compute_local_sum_aggregate_series,
        coin=coin,
        metric=metric,
        timeframe=tf,
        start=start,
        end=end,
        venue_series=venue_series,
        coingecko_price=cg_px.get(coin),
        limit=limit,
        allow_recent_overlap=not explicit_start,
        market=market,
        meta_out=session_meta,
    )
    included_contracts: dict[str, list[str]] = {
        vid: list(venue_series[vid].get("includedContracts") or [])
        for vid in (page.get("includedVenues") or ())
        if vid in venue_series
    }
    return page, included_contracts, session_meta


async def read_crypto_aggregate_series(market, request: dict[str, Any]) -> dict[str, Any]:
    """Public action handler for ``market.read_crypto_aggregate_series``."""
    page, _included_contracts, _session_meta = await read_crypto_aggregate_series_with_context(market, request)
    return page
