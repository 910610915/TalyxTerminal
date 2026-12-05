"""Scope/universe resolution, asset classification, cold-start live snapshot fetch, and missing-history checks."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import numpy as np
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t

from ..common import DAY_NS, NS, MarketError
from ..display import presented
from ..routing import in_worker

if TYPE_CHECKING:
    from ..screener import Screener

AUTO_FILL_MAX_SECONDS = 60.0
_TOKENIZED_EQUITY_CLASSES = frozenset({"tokenized_equity"})
_GENUINE_CRYPTO_BASES = frozenset({
    "BTC", "ETH", "SOL", "BNB", "XRP", "XLM", "XMR", "XTZ", "RUNE",
    "RNDR", "RENDER", "RAY", "RSR", "RON", "ROSE", "RPL", "RED", "REZ",
    "SHIB", "AVAX", "DYDX", "FLUX",
})


def is_crypto_record(rec: dict[str, Any]) -> bool:
    """Return True for crypto contract/asset records (never True for equity with marketType='spot')."""
    return rec.get("identityVersion") == 1 or str(rec.get("assetClass") or "").lower() == "crypto"


def matches_market_type(rec: dict[str, Any], market_type: str | None) -> bool:
    """Check whether an instrument record matches an optional ``marketType`` scope filter."""
    if not market_type:
        return True
    mt = str(rec.get("marketType") or "").lower()
    mtype_low = str(market_type).lower()
    if mtype_low in ("swap", "perpetual", "perp"):
        return mt in ("swap", "perpetual")
    return mt == mtype_low


def adj_mode_for_record(rec: dict[str, Any]) -> str:
    """Return price adjustment mode for technical indicators (CN split_dividend, US/HK split, else raw)."""
    venue = str(rec.get("venueId") or "")
    if venue == "CN":
        return "split_dividend"
    if venue in ("US", "HK") and rec.get("adjustmentEligible"):
        return "split"
    return "raw"


def is_excluded_crypto_record(
    rec: dict[str, Any],
    known_us: set[str] | None,
    is_excluded_fn: Any,
) -> bool:
    """Exclude tokenized equities (e.g. Bitget/OKX R-prefixed stocks) from crypto Spot/Perp screens."""
    ac = str(rec.get("assetClass") or "").strip().lower()
    sec = str(rec.get("securityType") or "").strip().lower()
    if ac in _TOKENIZED_EQUITY_CLASSES or sec in _TOKENIZED_EQUITY_CLASSES:
        return True
    base_tok = str(rec.get("base") or str(rec.get("symbol") or "").split("/", 1)[0]).upper()
    if base_tok and is_excluded_fn(base_tok, asset_class=ac or None, known_us_tickers=known_us):
        if ac in _TOKENIZED_EQUITY_CLASSES or (
            len(base_tok) >= 4
            and (base_tok[0] in ("R", "X") or base_tok[-1] in ("B", "X"))
            and base_tok not in _GENUINE_CRYPTO_BASES
        ):
            return True
    return False


def _resolve_watchlist_scope(market: Any, scope: dict[str, Any], workspace: str | None) -> list[dict[str, Any]]:
    if not workspace:
        raise ContractError("invalid_input", t("Watchlist scope requires a workspace"))
    wl = market.watchlists.get(workspace, scope["watchlistId"])
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for sec in wl.get("sections") or []:
        for member in sec.get("members") or []:
            inst = member["instrument"]
            if inst["instrumentId"] not in seen:
                seen.add(inst["instrumentId"])
                out.append(inst)
    return out


def _query_market_rows(
    db: Any,
    market_code: str,
    venue_filter: Any,
    include_inactive: bool,
) -> list[tuple[str]]:
    if market_code.lower() == "crypto":
        conds = ["kind = 'contract'", "merged_into IS NULL"]
        params: list[Any] = []
        if not include_inactive:
            conds.append("active = 1")
        if venue_filter:
            conds.append("market = ?")
            params.append(venue_filter)
    else:
        conds = ["market = ?", "merged_into IS NULL"]
        params = [market_code]
        if not include_inactive:
            conds.append("active = 1")
        if market_code.upper() in ("CN", "US", "HK"):
            conds.append("asset_class IN ('equity', 'fund')")
    return db.execute(
        f"SELECT record FROM instruments WHERE {' AND '.join(conds)} ORDER BY id",
        params,
    ).fetchall()


def _load_market_scope_pack(
    market: Any,
    market_code: str,
    venue_filter: Any,
    market_type: Any,
    include_inactive: bool,
) -> tuple[list[dict[str, Any]], list[str], list[str], list[str], list[str], list[str], list[str]]:
    from ..board_crypto import is_excluded_crypto_base

    is_crypto_scope = market_code.lower() == "crypto"
    rows = _query_market_rows(market.identity.db(), market_code, venue_filter, include_inactive)
    known_us: set[str] | None = None
    if is_crypto_scope and hasattr(market, "board") and hasattr(market.board, "_known_us_tickers"):
        known_us = market.board._known_us_tickers()

    records: list[dict[str, Any]] = []
    inst_ids: list[str] = []
    symbols: list[str] = []
    names: list[str] = []
    venues: list[str] = []
    adj_modes: list[str] = []
    for (raw_rec,) in rows:
        rec = presented(json.loads(raw_rec))
        if is_crypto_scope and is_excluded_crypto_record(rec, known_us, is_excluded_crypto_base):
            continue
        if not matches_market_type(rec, market_type):
            continue
        records.append(rec)
        inst_ids.append(rec["instrumentId"])
        sym = str(rec.get("displaySymbol") or rec.get("symbol") or rec["instrumentId"])
        symbols.append(sym)
        names.append(str(rec.get("name") or sym))
        venues.append(str(rec.get("venueId") or ""))
        adj_modes.append(adj_mode_for_record(rec))
    ind_map = market.board.resolve_industries(records)
    industries = [ind_map.get(iid, "") for iid in inst_ids]
    return records, inst_ids, symbols, names, venues, industries, adj_modes


async def resolve_scope(
    screener: Screener,
    scope: dict[str, Any],
    workspace: str | None,
) -> list[dict[str, Any]]:
    """Resolve watchlist, symbol, instrument, or market scope into normalized instrument records."""
    if scope.get("kind") == "watchlist" or scope.get("watchlistId"):
        return _resolve_watchlist_scope(screener.market, scope, workspace)
    if scope.get("symbols"):
        return [await screener.market.public.record(sym) for sym in scope["symbols"]]
    if scope.get("instruments"):
        return [screener.market.instrument_record(inst) for inst in scope["instruments"]]

    market_code = str(scope.get("market") or "CN")
    market_type = scope.get("marketType")
    venue_filter = scope.get("venue")
    include_inactive = bool(scope.get("includeInactive", False))

    cache_key = (market_code, venue_filter, market_type, include_inactive, screener.market.identity.revision)
    with screener._cache_lock:
        cached = screener._scope_cache.get(cache_key)
    if cached is not None:
        return cached[0]

    pack = await in_worker(
        _load_market_scope_pack,
        screener.market,
        market_code,
        venue_filter,
        market_type,
        include_inactive,
    )
    with screener._cache_lock:
        if len(screener._scope_cache) >= 8:
            screener._scope_cache.clear()
        screener._scope_cache[cache_key] = pack
    return pack[0]


# ── Cold-start live snapshot fetch & error lookup ────────────────────────────


def board_snapshot_error(board: Any, scope: dict[str, Any], pool_name: str | None) -> str | None:
    """Look up the relevant upstream board snapshot error string for a screener scope."""
    errors = getattr(board, "_errors", None)
    if not isinstance(errors, dict) or not errors:
        return None
    mkt = str(scope.get("market") or "").upper()
    venue = scope.get("venue")
    mtype = scope.get("marketType")
    keys: list[str] = []
    if pool_name in ("limit_up", "broken", "limit_down", "yesterday_limit_up"):
        keys.append("cn_pools")
    elif pool_name == "margin":
        keys.extend(("cn_margin", "cn_all"))
    elif mkt in ("CN", "A-SHARES"):
        keys.append("cn_all")
    elif mkt == "HK":
        keys.append("hk_snapshot")
    elif mkt == "US":
        keys.append("us_top")
    elif mkt in ("CRYPTO", "CR") or venue:
        if venue:
            if mtype:
                mt = "swap" if str(mtype).lower() in ("swap", "perp", "perpetual") else str(mtype).lower()
                keys.append(f"crypto:{venue}:{mt}")
            else:
                keys.extend((f"crypto:{venue}:spot", f"crypto:{venue}:swap"))
        else:
            keys.extend(k for k in errors if k.startswith("crypto:"))
    for k in keys:
        msg = errors.get(k)
        if msg:
            return str(msg)
    return None


async def _fetch_crypto_multi_venue_snapshot(
    board: Any,
    fetcher: Any,
    scope: dict[str, Any],
    pool_name: str | None,
    records: list[dict[str, Any]],
    live_quotes: dict[str, dict[str, Any]],
    target_venues: list[str],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    raw_mt = str(scope.get("marketType") or "").lower()
    if raw_mt in ("swap", "perpetual", "perp"):
        req_mtypes = ["swap"]
    elif raw_mt == "spot":
        req_mtypes = ["spot"]
    else:
        req_mtypes = ["spot", "swap"]

    pairs = [(ven, mt) for ven in target_venues for mt in req_mtypes]
    recs_by_venue: dict[str, list[dict[str, Any]]] = {}
    for r in records:
        recs_by_venue.setdefault(str(r.get("venueId") or ""), []).append(r)

    if hasattr(board, "_fetch_coingecko_bundle"):
        await asyncio.gather(board._fetch_coingecko_bundle(wait=True, timeout=3.0), return_exceptions=True)

    results = await asyncio.gather(
        *(
            fetcher({**scope, "venue": ven, "marketType": mt}, pool_name, recs_by_venue.get(ven, []), live_quotes)
            for ven, mt in pairs
        ),
        return_exceptions=True,
    )
    snap_records: list[dict[str, Any]] = []
    snap_quotes: dict[str, dict[str, Any]] = {}
    first_err: Exception | None = None
    for res in results:
        if isinstance(res, Exception):
            if first_err is None:
                first_err = res
            continue
        sr_list, sq_map = res
        if sr_list:
            snap_records.extend(sr_list)
        if sq_map:
            for k, v in sq_map.items():
                snap_quotes.setdefault(k, v)
    if not snap_records and not snap_quotes and first_err is not None:
        raise first_err
    return snap_records, snap_quotes


def _merge_snapshot_records(
    records: list[dict[str, Any]],
    snap_records: list[dict[str, Any]],
    scope: dict[str, Any],
) -> list[dict[str, Any]]:
    scope_mt = str(scope.get("marketType") or "").lower()
    if snap_records and scope_mt:
        snap_records = [r for r in snap_records if matches_market_type(r, scope_mt)]
    if not snap_records:
        return records
    if not records:
        return snap_records
    if scope.get("kind") == "market" and not scope.get("symbols") and not scope.get("watchlistId"):
        existing_ids = {r["instrumentId"] for r in records}
        existing_keys = {
            (str(r.get("venueId") or "").upper(), str(r.get("symbol") or "").upper(), str(r.get("marketType") or "").lower())
            for r in records
        }
        merged_recs = list(records)
        for sr in snap_records:
            sr_key = (
                str(sr.get("venueId") or "").upper(),
                str(sr.get("symbol") or "").upper(),
                str(sr.get("marketType") or "").lower(),
            )
            if sr["instrumentId"] not in existing_ids and sr_key not in existing_keys:
                merged_recs.append(sr)
                existing_ids.add(sr["instrumentId"])
                existing_keys.add(sr_key)
        return merged_recs
    return records


async def fetch_live_snapshot(
    screener: Screener,
    scope: dict[str, Any],
    pool_name: str | None,
    records: list[dict[str, Any]],
    live_quotes: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], str | None, str | None]:
    """Fetch cold-start live snapshot records & quotes for snapshot-only screens."""
    board = getattr(screener.market, "board", None)
    fetcher = getattr(board, "screener_live_snapshot", None) if board is not None else None
    if fetcher is None:
        return records, None, None

    snapshot_error: str | None = None
    snapshot_source_id: str | None = None
    try:
        is_crypto_market = (
            str(scope.get("market") or "").lower() == "crypto"
            and not scope.get("symbols")
            and not scope.get("watchlistId")
        )
        target_crypto_venues: list[str] = []
        if is_crypto_market:
            if scope.get("venue"):
                target_crypto_venues = [str(scope["venue"])]
            elif hasattr(board, "_enabled_crypto_venues"):
                target_crypto_venues = board._enabled_crypto_venues()

        if is_crypto_market and target_crypto_venues:
            snap_records, snap_quotes = await _fetch_crypto_multi_venue_snapshot(
                board, fetcher, scope, pool_name, records, live_quotes, target_crypto_venues,
            )
        else:
            snap_records, snap_quotes = await fetcher(scope, pool_name, records, live_quotes)

        records = _merge_snapshot_records(records, snap_records, scope)
        if snap_quotes:
            for k, v in snap_quotes.items():
                live_quotes.setdefault(k, v)
        elif not live_quotes:
            snapshot_error = screener._board_snapshot_error(board, scope, pool_name)
    except (MarketError, OSError, TimeoutError, RuntimeError) as exc:
        snapshot_error = exc.message if isinstance(exc, MarketError) else (str(exc) or type(exc).__name__)
        snapshot_source_id = exc.source_id if isinstance(exc, MarketError) else None

    if snapshot_error and not records and not live_quotes:
        raise MarketError(
            "source_unavailable",
            t("Live market snapshot failed: {err}", err=snapshot_error),
            source_id=snapshot_source_id,
        )
    return records, snapshot_error, snapshot_source_id


def check_snapshot_failure(
    screener: Screener,
    ctx: Any,
    pool_name: str | None,
    live_quotes: dict[str, dict[str, Any]],
    snapshot_error: str | None,
    snapshot_source_id: str | None,
) -> None:
    """Raise ``MarketError('source_unavailable')`` when live snapshot failed and no local fallback exists."""
    if not snapshot_error or live_quotes:
        return
    with screener._cache_lock:
        pool_empty = (
            (pool_name in ("limit_up", "broken", "limit_down", "yesterday_limit_up")
             and not screener._pool_snapshots.get(pool_name))
            or (pool_name == "margin" and not screener._margin_snapshots)
        )
    has_local_prices = ctx.n > 0 and bool(np.any(np.isfinite(ctx.snapshots["last"])))
    if not has_local_prices or pool_empty:
        raise MarketError(
            "source_unavailable",
            t("Live market snapshot failed: {err}", err=snapshot_error),
            source_id=snapshot_source_id,
        )


# ── Missing-history estimator (<= 60s auto-fill vs > 60s partial) ────────────


def _count_stored_daily(store: Any, records: list[dict[str, Any]], lookback_days: int) -> tuple[list[dict[str, Any]], int]:
    from ..store import SeriesKey

    missing_recs: list[dict[str, Any]] = []
    have = 0
    min_rows = max(1, min(lookback_days // 2, 10))
    for rec in records:
        session_scope = "continuous" if rec.get("identityVersion") == 1 else "regular"
        key = SeriesKey(rec["instrumentId"], "ohlcv", "last", session_scope, "1d")
        ptr = store.pointer(key)
        if ptr and int(ptr.get("rows") or 0) >= min_rows:
            have += 1
        else:
            missing_recs.append(rec)
    return missing_recs, have


async def check_missing_history(
    screener: Screener,
    records: list[dict[str, Any]],
    lookback_days: int,
    timeframe: str,
    as_of_ns: int,
    *,
    fill: str,
    workspace_id: str | None,
) -> dict[str, Any] | None:
    """Check local daily history coverage; auto-fill if <= 60s, else return ``missingHistory``."""
    if lookback_days <= 0 or not records or timeframe != "1d":
        return None
    start_ns = as_of_ns - int(lookback_days * 1.6 + 15) * DAY_NS
    start_date = datetime.fromtimestamp(max(start_ns, 0) // NS, UTC).strftime("%Y-%m-%d")
    end_date = datetime.fromtimestamp(as_of_ns // NS, UTC).strftime("%Y-%m-%d")

    missing_recs, have = await in_worker(_count_stored_daily, screener.market.store, records, lookback_days)
    if not missing_recs:
        return None

    params = {
        "targets": [{"instrument": r} for r in missing_recs],
        "kinds": [{"kind": "bars", "timeframe": "1d"}],
        "start": start_date,
        "end": end_date,
        "billing": "free",
        "environment": "production",
    }
    est_bytes = 0
    est_seconds: float | None = None
    try:
        jobs = screener.market.jobs
        job = await jobs.prepare(params, jobs.key(params), workspace_id=workspace_id)
        est = await jobs.estimate(job)
        est_bytes = int(est.get("estimatedBytes") or 0)
        est_seconds = float(est["estimatedSeconds"]) if est.get("estimatedSeconds") is not None else None
    except MarketError:
        est_bytes = len(missing_recs) * (lookback_days * 32 + 2300)
        est_seconds = (len(missing_recs) * lookback_days) / 700.0

    if est_seconds is None:
        est_seconds = (len(missing_recs) * max(lookback_days, 1)) / 700.0

    if fill == "auto" and est_seconds <= AUTO_FILL_MAX_SECONDS:
        try:
            await screener.market.jobs.fetch(params, workspace_id=workspace_id)
            return None
        except MarketError:
            pass

    return {
        "needed": len(missing_recs),
        "have": have,
        "total": len(records),
        "lookbackDays": lookback_days,
        "estimatedBytes": est_bytes,
        "estimatedSeconds": round(est_seconds, 1),
        "start": start_date,
        "end": end_date,
        "symbols": [r["instrumentId"] for r in missing_recs[:200]],
    }
