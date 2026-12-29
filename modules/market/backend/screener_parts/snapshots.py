"""Columnar data orchestration and unified multi-layer snapshot builder for the Market Screener.

Decomposes ``_build_snapshots`` and ``_load_columnar_data`` into single-purpose overlay stages
(bars -> live quotes -> stored crypto derivatives -> CN limit pools -> CN limit fallback ->
margin snapshots -> halted detection -> text columns) while re-exporting bar/financial loaders.
"""

from __future__ import annotations

import asyncio
import math
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import numpy as np

from .. import bars, crypto_aggregate, terms
from ..common import NS, MarketError, now_ns
from ..financials_eval import DYNAMIC_VALUATION_SET, LIVE_QUOTE_ONLY_FIELDS
from ..microstructure_parts import daily_store
from ..routing import PRIORITY, QUOTES, in_worker
from ..screener_formula import (
    CRYPTO_LIQ_24H_FIELDS,
    CRYPTO_RATIO_FIELDS,
    _EvalContext,
    _record_asset_class,
)
from ..sources.base import Target
from .bar_loader import (
    apply_factors,
    empty_bar_matrices,
    file_sig,
    load_bars_duckdb,
    load_financials_duckdb,
    load_intraday_bars,
    select_daily_files,
    stitch_live_quotes,
)
from .scope import adj_mode_for_record, is_crypto_record

if TYPE_CHECKING:
    from ..screener import Screener

_ST_NAME_RE = re.compile(r"^(?:\*?ST|S\*?ST)", re.IGNORECASE)

_LIVE_QUOTE_FIELD_MAP: tuple[tuple[str, str], ...] = (
    ("turnPct", "turnPct"), ("volRatio", "volRatio"), ("cap", "market_cap"),
    ("marketCap", "market_cap"), ("floatCap", "float_cap"), ("fdv", "fdv"),
    ("circulatingSupply", "circulating_supply"), ("totalSupply", "total_supply"),
    ("pe", "pe"), ("pb", "pb"), ("dy", "dy"), ("divYield", "dy"), ("div_yield", "dy"),
    ("funding8h", "funding_8h"), ("funding_8h", "funding_8h"), ("fundingRate", "funding_8h"),
    ("funding", "funding"), ("mark", "mark"), ("index", "index_price"),
    ("basisPct", "basis"), ("lsRatio", "long_short_account_ratio"),
    ("long_short_account_ratio", "long_short_account_ratio"),
    ("top_trader_account_ratio", "top_trader_account_ratio"),
    ("top_trader_position_ratio", "top_trader_position_ratio"),
    ("taker_volume", "taker_volume"),
)

_SNAPSHOT_TO_PRICE_FIELDS: tuple[tuple[str, str], ...] = (
    ("close", "last"), ("open", "open"), ("high", "high"), ("low", "low"),
    ("volume", "volume"), ("turnover", "turnover"),
)

_POOL_FLAG_MAP: tuple[tuple[str, str], ...] = (
    ("limit_up", "is_limit_up"),
    ("broken", "is_broken_limit"),
    ("limit_down", "is_limit_down"),
    ("yesterday_limit_up", "was_limit_up"),
)

_NAN_SNAP_FIELDS: tuple[str, ...] = (
    "turnPct", "turn_pct", "volRatio", "vol_ratio", "market_cap", "cap", "float_cap",
    "fdv", "circulating_supply", "total_supply", "pe", "pb", "dy", "div_yield",
    "funding", "funding_8h", "funding_annual", "oi", "open_interest", "mark",
    "index_price", "basis",
    "long_short_account_ratio", "top_trader_account_ratio", "top_trader_position_ratio", "taker_volume",
    "liq_long_24h_usd", "liq_short_24h_usd", "liq_total_24h_usd",
    "limit_up", "limit_down", "sealed_amount",
    "financing_net_buy", "financing_buy", "financing_balance", "financing_net_5d",
)


def _resolve_scope_metadata(
    screener: Screener, records: list[dict[str, Any]],
) -> tuple[list[str], list[str], list[str], list[str], list[str], list[str]]:
    meta_hit = None
    with screener._cache_lock:
        for pack in screener._scope_cache.values():
            if pack[0] is records:
                meta_hit = pack
                break
    if meta_hit is not None:
        _, inst_ids, symbols, names, venues, cached_industries, adj_modes = meta_hit
        industries = list(cached_industries)
        if not any(industries) and (
            screener.market.board._hk_snapshot.get("rows")
            or screener.market.board._tw_eod_snapshot.get("rows")
            or screener.market.board._tw_snapshot.get("rows")
            or screener.market.research.documents["classification"].ids()
        ):
            ind_map = screener.market.board.resolve_industries(records)
            industries = [ind_map.get(iid, "") for iid in inst_ids]
        return inst_ids, symbols, names, venues, industries, adj_modes

    inst_ids = [r["instrumentId"] for r in records]
    symbols = [screener.market.public.spelling(r) for r in records]
    names = [str(r.get("name") or symbols[i]) for i, r in enumerate(records)]
    venues = [str(r.get("venueId") or "") for r in records]
    ind_map = screener.market.board.resolve_industries(records)
    industries = [ind_map.get(iid, "") for iid in inst_ids]
    adj_modes = [adj_mode_for_record(r) for r in records]
    return inst_ids, symbols, names, venues, industries, adj_modes


def _compute_poc_columns(
    market: Any, records: list[dict[str, Any]], raw_cols: dict[str, np.ndarray],
    adj_cols: dict[str, np.ndarray], last_times: np.ndarray, last_close_times: np.ndarray, needs_poc: bool,
) -> None:
    n = len(records)
    cols = max(raw_cols["close"].shape[1], 0)
    if not needs_poc or n == 0:
        raw_cols["poc"] = np.full((n, cols), np.nan, dtype=np.float64)
        adj_cols["poc"] = raw_cols["poc"]
        return

    poc_1d = np.full(n, np.nan, dtype=np.float64)
    for i, rec in enumerate(records):
        if last_times[i] > 0 and last_close_times[i] > last_times[i]:
            poc_val = market.microstructure.compute_poc(
                rec,
                np.asarray([last_times[i]], dtype=np.int64),
                np.asarray([last_close_times[i]], dtype=np.int64),
            )
            if len(poc_val) > 0:
                poc_1d[i] = poc_val[0]
    width = cols if cols > 0 else 1
    raw_poc = np.full((n, width), np.nan, dtype=np.float64)
    raw_poc[:, -1] = poc_1d
    raw_cols["poc"] = raw_poc
    if cols > 0 and adj_cols["close"].shape[1] > 0:
        rc, ac = raw_cols["close"][:, -1], adj_cols["close"][:, -1]
        with np.errstate(divide="ignore", invalid="ignore"):
            p_ratio = np.where(np.isfinite(rc) & (rc > 0) & np.isfinite(ac), ac / rc, 1.0)
        adj_poc = np.full((n, width), np.nan, dtype=np.float64)
        adj_poc[:, -1] = poc_1d * p_ratio
        adj_cols["poc"] = adj_poc
    else:
        adj_cols["poc"] = raw_poc.copy()


_CN_TZ = timezone(timedelta(hours=8))


def _round_cn_limit_vec(refs: np.ndarray, mul_scaled: float, scale_int: int) -> np.ndarray:
    """Vectorized half-up price-limit rounding matching CN tick precision (0.01 equity / 0.001 fund)."""
    valid = np.isfinite(refs) & (refs > 0.0)
    out = np.full(refs.shape, np.nan, dtype=np.float64)
    if np.any(valid):
        out[valid] = np.floor(refs[valid] * mul_scaled + 0.5 + 1e-9) / scale_int
    return out


def _cn_limit_groups(
    records: list[dict[str, Any]],
    names: list[str],
    st_arr: np.ndarray | None,
    day_iso: str,
) -> dict[tuple[Decimal, int], list[int]]:
    """Group CN instruments by ``(limit_ratio, decimal_scale)`` for vectorized rounding."""
    groups: dict[tuple[Decimal, int], list[int]] = {}
    for i, rec in enumerate(records):
        if rec.get("venueId") != "CN":
            continue
        asset_class = str(rec.get("assetClass") or "equity")
        is_st = bool(st_arr[i]) if st_arr is not None else False
        ratio, _ev = terms.cn_limit_pct(
            str(rec.get("symbol") or ""), asset_class, day_iso, is_st, name=names[i],
        )
        if ratio is None:
            continue
        groups.setdefault((ratio, 1000 if asset_class == "fund" else 100), []).append(i)
    return groups


def _compute_cn_limit_columns(
    records: list[dict[str, Any]],
    names: list[str],
    snapshots: dict[str, np.ndarray],
    raw_cols: dict[str, np.ndarray],
    adj_cols: dict[str, np.ndarray],
    as_of_ns: int,
    *,
    timeframe: str = "1d",
    live_quotes: dict[str, dict[str, Any]] | None = None,
) -> None:
    """Populate 2D ``limit_up``/``limit_down`` bar matrices and 1D latest snapshot limit prices for CN equities/funds."""
    n = len(records)
    cols = max(raw_cols["close"].shape[1], 0)
    raw_up = np.full((n, cols), np.nan, dtype=np.float64)
    raw_dn = np.full((n, cols), np.nan, dtype=np.float64)
    if n == 0:
        raw_cols["limit_up"], raw_cols["limit_down"] = raw_up, raw_dn
        adj_cols["limit_up"], adj_cols["limit_down"] = raw_up, raw_dn
        return

    day_iso = datetime.fromtimestamp(max(as_of_ns, 0) // NS, _CN_TZ).strftime("%Y-%m-%d")
    prev_close_snap = snapshots.get("prev_close")
    raw_close = raw_cols["close"]
    groups = _cn_limit_groups(records, names, snapshots.get("st"), day_iso)
    is_daily = timeframe == "1d"
    # On intraday timeframes, snapshots["prev_close"] initialized from bars[:, -2] is the prior intraday bar,
    # NOT yesterday's daily close; only live exchange quotes carry a genuine daily prevClose.
    has_daily_snap_prev = None
    if not is_daily and live_quotes:
        has_daily_snap_prev = np.asarray(
            [
                bool((q := _resolve_live_quote(rec, live_quotes)) and q.get("prevClose") is not None)
                for rec in records
            ],
            dtype=bool,
        )
    for (ratio, scale_int), indices in groups.items():
        idx_arr = np.asarray(indices, dtype=np.intp)
        up_mul = float((Decimal("1") + ratio) * scale_int)
        dn_mul = float((Decimal("1") - ratio) * scale_int)
        if is_daily and cols >= 2:
            refs = raw_close[idx_arr, :-1]
            raw_up[idx_arr, 1:] = _round_cn_limit_vec(refs, up_mul, scale_int)
            raw_dn[idx_arr, 1:] = _round_cn_limit_vec(refs, dn_mul, scale_int)
        if prev_close_snap is not None and (is_daily or has_daily_snap_prev is not None):
            snap_idx = idx_arr if (is_daily or has_daily_snap_prev is None) else idx_arr[has_daily_snap_prev[idx_arr]]
            if len(snap_idx) == 0:
                continue
            snap_refs = prev_close_snap[snap_idx]
            snap_up = _round_cn_limit_vec(snap_refs, up_mul, scale_int)
            snap_dn = _round_cn_limit_vec(snap_refs, dn_mul, scale_int)
            valid_snap = np.isfinite(snap_up)
            if np.any(valid_snap):
                v_idx = snap_idx[valid_snap]
                snapshots["limit_up"][v_idx] = snap_up[valid_snap]
                snapshots["limit_down"][v_idx] = snap_dn[valid_snap]
                if cols >= 1:
                    need_last = np.isnan(raw_up[v_idx, -1])
                    if np.any(need_last):
                        fill_idx = v_idx[need_last]
                        raw_up[fill_idx, -1] = snap_up[valid_snap][need_last]
                        raw_dn[fill_idx, -1] = snap_dn[valid_snap][need_last]

    raw_cols["limit_up"] = raw_up
    raw_cols["limit_down"] = raw_dn
    if cols > 0 and adj_cols["close"].shape == raw_close.shape:
        with np.errstate(divide="ignore", invalid="ignore"):
            p_ratio = np.where(
                np.isfinite(raw_close) & (raw_close > 0) & np.isfinite(adj_cols["close"]),
                adj_cols["close"] / raw_close,
                1.0,
            )
        adj_cols["limit_up"] = raw_up * p_ratio
        adj_cols["limit_down"] = raw_dn * p_ratio
    else:
        adj_cols["limit_up"] = raw_up.copy()
        adj_cols["limit_down"] = raw_dn.copy()


def _apply_snapshot_price_fallback(
    raw_cols: dict[str, np.ndarray], adj_cols: dict[str, np.ndarray],
    snapshots: dict[str, np.ndarray], needs_history: bool, live_quotes: dict[str, dict[str, Any]] | None,
) -> None:
    if raw_cols["close"].shape[1] == 0:
        for pf, sk in _SNAPSHOT_TO_PRICE_FIELDS:
            col1 = snapshots[sk][:, np.newaxis]
            raw_cols[pf] = col1
            adj_cols[pf] = col1
        return
    if needs_history or not live_quotes:
        return
    for pf, sk in _SNAPSHOT_TO_PRICE_FIELDS:
        snap_v = snapshots[sk]
        valid = np.isfinite(snap_v)
        if not np.any(valid):
            continue
        if raw_cols[pf].shape[1] == 0:
            col1 = snap_v[:, np.newaxis]
            raw_cols[pf] = col1
            adj_cols[pf] = col1
        else:
            if raw_cols[pf] is adj_cols[pf]:
                raw_cols[pf] = raw_cols[pf].copy()
                adj_cols[pf] = raw_cols[pf]
            else:
                raw_cols[pf] = raw_cols[pf].copy()
                adj_cols[pf] = adj_cols[pf].copy()
            raw_cols[pf][valid, -1] = snap_v[valid]
            adj_cols[pf][valid, -1] = snap_v[valid]


def load_columnar_data(
    screener: Screener, records: list[dict[str, Any]], *, lookback_bars: int, as_of_ns: int,
    timeframe: str = "1d", needs_history: bool, needs_orderflow: bool, needs_poc: bool,
    needed_bar_cols: frozenset[str] | None = None, financial_metrics: set[str],
    pool_name: str | None = None, live_quotes: dict[str, dict[str, Any]] | None = None,
    is_historical: bool = False, pit_mode: str | None = None,
    as_of_by_idx: list[int] | None = None,
) -> _EvalContext:
    """Load aligned raw & adjusted 2D bar matrices, point-in-time financials, and snapshots."""
    n = len(records)
    has_equities = any(not is_crypto_record(r) for r in records)
    needs_equity_dynamic_px = bool(financial_metrics & DYNAMIC_VALUATION_SET) and has_equities
    need_bar_load = n > 0 and (
        needs_history
        or not live_quotes
        or (needs_equity_dynamic_px and (is_historical or len(live_quotes) < n))
        or (n <= 500 and len(live_quotes) < n)
    )
    if (need_bar_load and timeframe == "1d") or financial_metrics:
        screener.market.merged.ensure_synced()

    inst_ids, symbols, names, venues, industries, adj_modes = _resolve_scope_metadata(screener, records)
    id_to_idx = {iid: i for i, iid in enumerate(inst_ids)}
    lengths = np.zeros(n, dtype=np.int32)
    last_times = np.zeros(n, dtype=np.int64)
    last_close_times = np.zeros(n, dtype=np.int64)

    proj_cols = set(needed_bar_cols) if needed_bar_cols is not None else {"open", "high", "low", "close", "volume", "turnover"}
    proj_cols.update(("close", "volume", "turnover"))
    if n <= 500 or live_quotes:
        proj_cols.update(("open", "high", "low", "close", "volume", "turnover"))
    if needs_orderflow:
        proj_cols.update(("buyVolume", "sellVolume"))
    effective_lookback = max(lookback_bars, 2) if needs_history else 2

    if need_bar_load and timeframe != "1d":
        raw_cols, adj_cols, lengths, last_times, last_close_times = screener._load_intraday_bars(
            records, inst_ids, id_to_idx, adj_modes, timeframe, effective_lookback, as_of_ns, needs_orderflow,
            as_of_by_idx=as_of_by_idx,
        )
    elif need_bar_load:
        daily_files = screener._select_daily_files(as_of_ns, effective_lookback)
        if daily_files:
            raw_cols, adj_cols, lengths, last_times, last_close_times = screener._load_bars_duckdb(
                daily_files, inst_ids, id_to_idx, adj_modes, effective_lookback, as_of_ns,
                needs_orderflow, needs_poc, frozenset(proj_cols), as_of_by_idx=as_of_by_idx,
            )
        else:
            raw_cols, adj_cols = empty_bar_matrices(n)
    else:
        raw_cols, adj_cols = empty_bar_matrices(n)

    if live_quotes and not is_historical:
        raw_cols, adj_cols, lengths = screener._stitch_live_quotes(
            records, raw_cols, adj_cols, lengths, last_times, live_quotes,
        )

    _compute_poc_columns(screener.market, records, raw_cols, adj_cols, last_times, last_close_times, needs_poc)
    snapshots, text_cols = screener._build_snapshots(
        records, symbols, names, venues, industries, raw_cols, lengths, pool_name,
        None if is_historical else live_quotes,
        is_historical=is_historical,
    )
    if is_historical:
        for lq_field in LIVE_QUOTE_ONLY_FIELDS | CRYPTO_RATIO_FIELDS | CRYPTO_LIQ_24H_FIELDS:
            if lq_field in snapshots:
                snapshots[lq_field] = np.full(n, np.nan, dtype=np.float64)
    effective_pit = pit_mode if pit_mode in ("strict", "statutory_lag") else ("strict" if is_historical else "statutory_lag")
    # Live today screening (asOf=None, no explicit pitMode) allows non-PIT shares (e.g. HK Yahoo) so HK market cap keeps working.
    allow_non_pit_shares = (not is_historical) and (pit_mode is None)
    financials = screener._load_financials_duckdb(
        records,
        snapshots["last"],
        financial_metrics,
        as_of_ns,
        pit_mode=effective_pit,
        allow_non_pit_shares=allow_non_pit_shares,
        as_of_by_idx=as_of_by_idx,
    )
    _apply_snapshot_price_fallback(raw_cols, adj_cols, snapshots, needs_history, None if is_historical else live_quotes)
    _compute_cn_limit_columns(
        records, names, snapshots, raw_cols, adj_cols, as_of_ns, timeframe=timeframe,
        live_quotes=None if is_historical else live_quotes,
    )

    return _EvalContext(
        instrument_ids=inst_ids, symbols=symbols, names=names, venues=venues, industries=industries,
        raw_cols=raw_cols, adj_cols=adj_cols, lengths=lengths, financials=financials,
        snapshots=snapshots, text_cols=text_cols, is_historical=is_historical,
        screener=screener, records=records,
    )


# ── Unified Snapshot Builder (decomposed into clean overlay stages) ──────────


def _init_snapshot_arrays(
    n: int,
    names: list[str],
    raw_cols: dict[str, np.ndarray],
) -> tuple[dict[str, np.ndarray], bool]:
    has_bars = raw_cols["close"].shape[1] > 0
    last_close = raw_cols["close"][:, -1].copy() if has_bars else np.full(n, np.nan, dtype=np.float64)
    prev_close = raw_cols["close"][:, -2].copy() if raw_cols["close"].shape[1] >= 2 else np.full(n, np.nan, dtype=np.float64)
    with np.errstate(divide="ignore", invalid="ignore"):
        pct_arr = np.where((prev_close > 0) & np.isfinite(last_close), (last_close / prev_close - 1.0) * 100.0, np.nan)

    snap: dict[str, np.ndarray] = {
        "last": last_close,
        "price": last_close,
        "prev_close": prev_close,
        "open": raw_cols["open"][:, -1].copy() if raw_cols["open"].shape[1] > 0 else np.full(n, np.nan, dtype=np.float64),
        "high": raw_cols["high"][:, -1].copy() if raw_cols["high"].shape[1] > 0 else np.full(n, np.nan, dtype=np.float64),
        "low": raw_cols["low"][:, -1].copy() if raw_cols["low"].shape[1] > 0 else np.full(n, np.nan, dtype=np.float64),
        "volume": raw_cols["volume"][:, -1].copy() if raw_cols["volume"].shape[1] > 0 else np.full(n, np.nan, dtype=np.float64),
        "turnover": raw_cols["turnover"][:, -1].copy() if raw_cols["turnover"].shape[1] > 0 else np.full(n, np.nan, dtype=np.float64),
        "pct": pct_arr,
        "changePct": pct_arr,
        "change_pct": pct_arr,
        "change": last_close - prev_close,
        "is_limit_up": np.zeros(n, dtype=bool),
        "is_limit_down": np.zeros(n, dtype=bool),
        "is_broken_limit": np.zeros(n, dtype=bool),
        "was_limit_up": np.zeros(n, dtype=bool),
        "boards": np.zeros(n, dtype=np.float64),
        "yboards": np.zeros(n, dtype=np.float64),
        "breaks": np.zeros(n, dtype=np.float64),
        "st": np.asarray([bool(_ST_NAME_RE.match(nm.strip())) for nm in names], dtype=bool),
        "halted": np.zeros(n, dtype=bool),
    }
    for key in _NAN_SNAP_FIELDS:
        snap[key] = np.full(n, np.nan, dtype=np.float64)
    return snap, has_bars


def _resolve_live_quote(rec: dict[str, Any], live_quotes: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """Resolve live quote without allowing bare crypto symbols to collide across exchanges."""
    if is_crypto_record(rec):
        return live_quotes.get(rec["instrumentId"]) or live_quotes.get(f"{rec.get('venueId')}:{rec.get('symbol')}")
    return live_quotes.get(rec["instrumentId"]) or live_quotes.get(rec["symbol"])


def _compute_quote_oi(rec: dict[str, Any], q: dict[str, Any], last_px: float) -> float | None:
    """Prefer quote-currency USD OI strictly; fall back to contractSize conversion without mixing units."""
    for oi_k in ("oi", "openInterestValue", "valueQuote"):
        if q.get(oi_k) is not None:
            val = float(q[oi_k])
            return val if np.isfinite(val) else None
    if q.get("openInterest") is None:
        return None
    raw_oi = float(q["openInterest"])
    if not (np.isfinite(raw_oi) and np.isfinite(last_px) and last_px > 0):
        return None
    c_size = float(rec.get("contractSize") or 1.0)
    orient = rec.get("contractOrientation")
    if orient == "linear":
        oi_val = raw_oi * c_size * last_px
    elif orient == "inverse":
        oi_val = raw_oi * c_size
    else:
        return None
    return oi_val if np.isfinite(oi_val) else None


def _overlay_live_quotes(
    snap: dict[str, np.ndarray],
    records: list[dict[str, Any]],
    live_quotes: dict[str, dict[str, Any]] | None,
) -> None:
    if not live_quotes:
        return
    for i, rec in enumerate(records):
        q = _resolve_live_quote(rec, live_quotes)
        if not q:
            continue
        if q.get("price") is not None:
            snap["last"][i] = float(q["price"])
            snap["price"][i] = snap["last"][i]
        for qk, sk in (("prevClose", "prev_close"), ("open", "open"), ("high", "high"), ("low", "low"), ("volume", "volume")):
            if q.get(qk) is not None:
                snap[sk][i] = float(q[qk])
        if q.get("turnover") is not None:
            snap["turnover"][i] = float(q["turnover"])
        elif np.isnan(snap["turnover"][i]) and np.isfinite(snap["volume"][i]) and np.isfinite(snap["last"][i]):
            snap["turnover"][i] = snap["volume"][i] * snap["last"][i]
        if q.get("changePct") is not None:
            snap["pct"][i] = float(q["changePct"])
            snap["changePct"][i] = snap["pct"][i]
            snap["change_pct"][i] = snap["pct"][i]
        if q.get("change") is not None:
            snap["change"][i] = float(q["change"])
        for k_src, k_dst in _LIVE_QUOTE_FIELD_MAP:
            if q.get(k_src) is not None:
                snap[k_dst][i] = float(q[k_src])
        oi_val = _compute_quote_oi(rec, q, float(snap["last"][i]))
        if oi_val is not None:
            snap["oi"][i] = oi_val
        for src_k, alias_k in (("market_cap", "cap"), ("dy", "div_yield"), ("turnPct", "turn_pct"), ("volRatio", "vol_ratio"), ("oi", "open_interest")):
            if not np.isnan(snap[src_k][i]):
                snap[alias_k][i] = snap[src_k][i]
        if not np.isnan(snap["funding_8h"][i]):
            snap["funding"][i] = snap["funding_8h"][i]
            snap["funding_annual"][i] = snap["funding_8h"][i] * 3.0 * 365.0
        if q.get("halted"):
            snap["halted"][i] = True


def _overlay_stored_crypto_derivatives(
    snap: dict[str, np.ndarray],
    records: list[dict[str, Any]],
    market: Any,
    *,
    now_t: int | None = None,
) -> None:
    from ..store import SeriesKey

    store = market.store
    store_root = getattr(store, "root", None)
    stored_inst_dirs = (
        {p.name for p in store_root.iterdir() if p.is_dir()}
        if (store_root is not None and store_root.is_dir())
        else None
    )
    market_root = getattr(market, "root", None)
    exchange_span_keys: set[tuple[str, str | None]] = set()
    if market_root is not None:
        venue_orients = {
            (str(r.get("venueId") or "").lower(), daily_store.infer_contract_orientation(r))
            for r in records
            if r.get("marketType") in ("swap", "perpetual")
        }
        for venue_cand, orient_cand in venue_orients:
            if venue_cand and daily_store.read_exchange_spans(
                market_root, venue_cand, "swap", orientation=orient_cand
            ):
                exchange_span_keys.add((venue_cand, orient_cand))

    for i, rec in enumerate(records):
        if rec.get("marketType") not in ("swap", "perpetual"):
            continue
        iid = rec["instrumentId"]
        venue = str(rec.get("venueId") or "").lower()
        orient = daily_store.infer_contract_orientation(rec)
        has_local_dir = stored_inst_dirs is None or iid in stored_inst_dirs
        has_ex_spans = (venue, orient) in exchange_span_keys
        if not has_local_dir and not has_ex_spans:
            continue
        if has_local_dir:
            if np.isnan(snap["funding_8h"][i]):
                f_cols = store.last_rows(SeriesKey(iid, "funding_rate", "last", "continuous", None), None, 1)
                if f_cols and len(f_cols.get("rate", ())):
                    rate = float(f_cols["rate"][-1])
                    if np.isfinite(rate):
                        iv_col = f_cols.get("intervalHours")
                        iv = float(iv_col[-1]) if (iv_col is not None and len(iv_col) and np.isfinite(iv_col[-1])) else 8.0
                        f8h = round(rate * (8.0 / max(iv, 1.0)) * 100.0, 4)
                        snap["funding_8h"][i] = f8h
                        snap["funding"][i] = f8h
                        snap["funding_annual"][i] = round(f8h * 3.0 * 365.0, 2)
            if np.isnan(snap["oi"][i]):
                # Fix: OI is stored under timeframe="5m" (or "1h"/"1d"/None); check 5m first!
                best_t = -1
                best_oi = np.nan
                for tf in ("5m", "1h", "1d", None):
                    oi_cols = store.last_rows(SeriesKey(iid, "open_interest", "last", "continuous", tf), None, 1)
                    if not oi_cols or not len(oi_cols.get("time", ())):
                        continue
                    ts_cur = int(oi_cols["time"][-1])
                    if ts_cur < best_t:
                        continue
                    vq, vv = oi_cols.get("valueQuote"), oi_cols.get("value")
                    cand = np.nan
                    if vq is not None and len(vq) and np.isfinite(vq[-1]) and float(vq[-1]) > 0:
                        cand = float(vq[-1])
                    elif vv is not None and len(vv) and np.isfinite(vv[-1]) and np.isfinite(snap["last"][i]) and snap["last"][i] > 0:
                        cand = float(vv[-1]) * float(snap["last"][i])
                    if np.isfinite(cand):
                        best_t, best_oi = ts_cur, cand
                if np.isfinite(best_oi):
                    snap["oi"][i] = best_oi
                    snap["open_interest"][i] = best_oi
            for r_kind in CRYPTO_RATIO_FIELDS:
                if np.isnan(snap[r_kind][i]):
                    for tf in ("5m", "1h", "1d", None):
                        r_cols = store.last_rows(SeriesKey(iid, r_kind, "last", "continuous", tf), None, 1)
                        if r_cols and len(r_cols.get("ratio", ())):
                            r_val = float(r_cols["ratio"][-1])
                            if np.isfinite(r_val):
                                snap[r_kind][i] = r_val
                                break
        if np.isnan(snap["liq_total_24h_usd"][i]):
            liq_sum = crypto_aggregate.summarize_liquidation_24h(market, rec, now_t=now_t)
            # Honest 24h guard: ONLY populate numeric values when >= 90% of trailing 24h is covered; else NaN.
            if liq_sum["covered24h"]:
                snap["liq_long_24h_usd"][i] = liq_sum["longUsd"]
                snap["liq_short_24h_usd"][i] = liq_sum["shortUsd"]
                snap["liq_total_24h_usd"][i] = liq_sum["totalUsd"]


_ON_DEMAND_RATIO_WINDOW_NS = 60 * 5 * 60 * NS  # 5h = 60 x 5m bars (strictly <= 100-row single-page limit)


async def fetch_missing_ratios_for_candidates(
    screener: Screener,
    candidate_records: list[dict[str, Any]],
    ratio_fields: set[str] | frozenset[str],
    *,
    max_candidates: int = 80,
    max_concurrency: int = 4,
    deadline_seconds: float = 20.0,
    now_t: int | None = None,
) -> dict[tuple[str, str], float]:
    """Rate-limited on-demand ratio fetcher for post-filter surviving candidates, caching into ``SeriesStore``.

    Requests a recent 5-hour single-page window (60 x 5m bars, strictly below OKX/Gate/Bitget's 100-row
    page cap), clamps ``span_hi`` to the last returned bar's close (never raw ``now_ns()``, MS-C3),
    enforces an overall ``deadline_seconds`` cap (MS-H3), acquires ``market.data.lock(key)``, and
    tolerates single-source conflicts without aborting the batch.
    """
    from ..store import SeriesKey

    needed_kinds = sorted(k for k in ratio_fields if k in CRYPTO_RATIO_FIELDS)
    if not candidate_records or not needed_kinds:
        return {}
    market = screener.market
    registry = getattr(market, "registry", None)
    store = getattr(market, "store", None)
    if registry is None or store is None:
        return {}

    end_ns = now_ns() if now_t is None else int(now_t)
    start_ns = max(0, end_ns - _ON_DEMAND_RATIO_WINDOW_NS)
    sem = asyncio.Semaphore(max(1, int(max_concurrency)))
    results: dict[tuple[str, str], float] = {}
    data_mod = getattr(market, "data", None)
    lock_fn: Any = getattr(data_mod, "lock", None) if data_mod is not None else None

    async def _fetch_one(rec: dict[str, Any], kind: str) -> None:
        iid = rec.get("instrumentId")
        if not iid or rec.get("marketType") not in ("swap", "perpetual"):
            return
        ranked = registry.rank(rec, kind, "5m", history=True)
        if not ranked:
            return
        source_id = ranked[0][0]
        target = Target(rec, [])
        async with sem:
            token = PRIORITY.set(QUOTES)
            try:
                hist = await registry.call(
                    source_id, "history", target, kind, "5m", "last", start_ns, end_ns, priority=QUOTES
                )
            except MarketError:
                return
            finally:
                PRIORITY.reset(token)
        if hist is None or not bars.length(hist.columns) or "ratio" not in hist.columns:
            return
        latest = float(hist.columns["ratio"][-1])
        if not math.isfinite(latest):
            return
        results[(iid, kind)] = latest

        last_bar_close = int(hist.columns["time"][-1]) + 5 * 60 * NS
        span_lo = max(start_ns, int(hist.fetched_start)) if hist.fetched_start is not None else start_ns
        raw_hi = min(end_ns, int(hist.next)) if hist.next is not None else end_ns
        span_hi = min(raw_hi, last_bar_close)
        fetched_spans = [(span_lo, span_hi)] if span_hi > span_lo else []
        key = SeriesKey(iid, kind, "last", "continuous", "5m")
        try:
            if lock_fn is not None:
                async with lock_fn(key):
                    await in_worker(store.write, key, hist.columns, fetched=fetched_spans, source=source_id)
            else:
                await in_worker(store.write, key, hist.columns, fetched=fetched_spans, source=source_id)
        except MarketError:
            # Single-source store conflict (e.g. series previously cached from coinalyze): keep live value for screen.
            return

    tasks = [
        asyncio.create_task(_fetch_one(rec, kind))
        for rec in candidate_records[:max_candidates]
        for kind in needed_kinds
    ]
    if tasks:
        done, pending = await asyncio.wait(tasks, timeout=max(0.5, float(deadline_seconds)))
        for p in pending:
            p.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        # Retrieve results/exceptions from completed tasks so no unhandled warnings leak.
        for d in done:
            if not d.cancelled():
                d.exception()
    return results


def _build_snap_indexes(records: list[dict[str, Any]]) -> tuple[dict[str, int], dict[str, int]]:
    id_to_idx: dict[str, int] = {}
    code_to_idx: dict[str, int] = {}
    for i, rec in enumerate(records):
        id_to_idx[rec["instrumentId"]] = i
        sym = str(rec.get("symbol") or "").upper()
        if sym:
            code_to_idx[sym] = i
            code_to_idx[sym.split(".", 1)[0]] = i
    return id_to_idx, code_to_idx


def _overlay_cn_limit_pools(
    snap: dict[str, np.ndarray], industries: list[str], pool_copy: dict[str, list[dict[str, Any]]],
    id_to_idx: dict[str, int], code_to_idx: dict[str, int],
) -> None:
    for p_key, flag_col in _POOL_FLAG_MAP:
        for row in pool_copy.get(p_key, ()):
            raw_iid = row.get("instrumentId")
            idx = id_to_idx.get(str(raw_iid)) if raw_iid else None
            if idx is None:
                raw_code = str(row.get("code") or row.get("symbol") or "").strip().upper()
                if raw_code:
                    idx = code_to_idx.get(raw_code)
                    if idx is None and "." in raw_code:
                        idx = code_to_idx.get(raw_code.split(".", 1)[0])
            if idx is None:
                continue
            snap[flag_col][idx] = True
            if row.get("boards") is not None:
                snap["yboards" if p_key == "yesterday_limit_up" else "boards"][idx] = float(row["boards"])
            if row.get("sealed") is not None:
                snap["sealed_amount"][idx] = float(row["sealed"])
            if row.get("breaks") is not None:
                snap["breaks"][idx] = float(row["breaks"])
            if row.get("price") is not None and np.isnan(snap["last"][idx]):
                snap["last"][idx] = float(row["price"])
            if row.get("pct") is not None and np.isnan(snap["pct"][idx]):
                snap["pct"][idx] = float(row["pct"])
                snap["changePct"][idx] = snap["pct"][idx]
            if row.get("turnover") is not None and np.isnan(snap["turnover"][idx]):
                snap["turnover"][idx] = float(row["turnover"])
            if row.get("floatCap") is not None:
                snap["float_cap"][idx] = float(row["floatCap"])
            if row.get("industry") and not industries[idx]:
                industries[idx] = str(row["industry"])


def _apply_cn_limit_fallback(
    snap: dict[str, np.ndarray], records: list[dict[str, Any]], names: list[str],
    has_bars: bool, pool_copy: dict[str, list[dict[str, Any]]],
) -> None:
    if pool_copy.get("limit_up") or not has_bars:
        return
    today_iso = datetime.fromtimestamp(now_ns() // NS, _CN_TZ).strftime("%Y-%m-%d")
    for i, rec in enumerate(records):
        if rec.get("venueId") != "CN" or np.isnan(snap["pct"][i]):
            continue
        ratio, _ev = terms.cn_limit_pct(
            str(rec.get("symbol") or ""), str(rec.get("assetClass") or "equity"),
            today_iso, bool(snap["st"][i]), name=names[i],
        )
        if ratio is None:
            continue
        lim_pct = float(ratio) * 100.0 - 0.3
        if snap["pct"][i] >= lim_pct:
            snap["is_limit_up"][i] = True
            snap["boards"][i] = max(snap["boards"][i], 1.0)
        elif snap["pct"][i] <= -lim_pct:
            snap["is_limit_down"][i] = True


def _overlay_margin_snapshots(
    snap: dict[str, np.ndarray], margin_copy: dict[str, dict[str, Any]],
    id_to_idx: dict[str, int], code_to_idx: dict[str, int],
) -> None:
    for key, mrow in margin_copy.items():
        idx = id_to_idx.get(key)
        if idx is None:
            idx = code_to_idx.get(key.upper())
        if idx is None:
            continue
        for src_k, dst_k in (
            ("financingNetBuy", "financing_net_buy"), ("financingBuy", "financing_buy"),
            ("financingBalance", "financing_balance"), ("financingNet5d", "financing_net_5d"),
        ):
            if mrow.get(src_k) is not None:
                snap[dst_k][idx] = float(mrow[src_k])


def _mark_halted_stocks(
    snap: dict[str, np.ndarray],
    raw_cols: dict[str, np.ndarray],
    lengths: np.ndarray,
    venues: list[str],
) -> None:
    if raw_cols["volume"].shape[1] == 0:
        return
    zero_vol = (lengths > 0) & (raw_cols["volume"][:, -1] == 0.0)
    if np.any(zero_vol):
        for i in np.flatnonzero(zero_vol):
            if venues[int(i)] in ("CN", "HK", "US", "TW"):
                snap["halted"][int(i)] = True


def _build_text_columns(
    records: list[dict[str, Any]], symbols: list[str], names: list[str], venues: list[str], industries: list[str],
) -> dict[str, np.ndarray]:
    asset_classes = [_record_asset_class(r) for r in records]
    return {
        "industry": np.asarray(industries, dtype=object), "sector": np.asarray(industries, dtype=object),
        "symbol": np.asarray(symbols, dtype=object), "name": np.asarray(names, dtype=object),
        "venue": np.asarray(venues, dtype=object), "market": np.asarray(venues, dtype=object),
        "assetClass": np.asarray(asset_classes, dtype=object), "asset_class": np.asarray(asset_classes, dtype=object),
    }


def build_snapshots(
    screener: Screener, records: list[dict[str, Any]], symbols: list[str], names: list[str],
    venues: list[str], industries: list[str], raw_cols: dict[str, np.ndarray],
    lengths: np.ndarray, pool_name: str | None, live_quotes: dict[str, dict[str, Any]] | None,
    *, is_historical: bool = False,
) -> tuple[dict[str, np.ndarray], dict[str, np.ndarray]]:
    """Build unified 1D snapshot & text arrays by layering bars, live quotes, stored crypto series, CN pools, and margin."""
    del pool_name
    snap, has_bars = _init_snapshot_arrays(len(records), names, raw_cols)
    _overlay_live_quotes(snap, records, live_quotes)
    if not is_historical:
        _overlay_stored_crypto_derivatives(snap, records, screener.market)
    id_to_idx, code_to_idx = _build_snap_indexes(records)
    with screener._cache_lock:
        pool_copy = {k: list(v) for k, v in screener._pool_snapshots.items()}
        margin_copy = dict(screener._margin_snapshots)
    _overlay_cn_limit_pools(snap, industries, pool_copy, id_to_idx, code_to_idx)
    _apply_cn_limit_fallback(snap, records, names, has_bars, pool_copy)
    _overlay_margin_snapshots(snap, margin_copy, id_to_idx, code_to_idx)
    _mark_halted_stocks(snap, raw_cols, lengths, venues)
    return snap, _build_text_columns(records, symbols, names, venues, industries)


__all__ = [
    "_ST_NAME_RE", "apply_factors", "build_snapshots", "fetch_missing_ratios_for_candidates", "file_sig",
    "load_bars_duckdb", "load_columnar_data", "load_financials_duckdb", "load_intraday_bars",
    "select_daily_files", "stitch_live_quotes",
]
