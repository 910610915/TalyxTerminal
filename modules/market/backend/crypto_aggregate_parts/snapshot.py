"""Cross-exchange perpetual snapshot aggregation and 24h liquidation summaries."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import orjson
from talyx_sdk.i18n import t

from vocabulary.identity import timeframe_nanoseconds

from .. import liquidation_synthesis
from ..common import DAY_NS, NS, MarketError
from ..common import now_ns as _default_now_ns
from ..microstructure_parts import daily_store


def _current_now_ns() -> int:
    from .. import crypto_aggregate as _facade

    fn = getattr(_facade, "now_ns", _default_now_ns)
    return int(fn())
from .normalize import (
    COIN_ALIASES,
    DEFAULT_LIMIT,
    INCLUDE_VENUES_MAX_LIMIT,
    LIQ_24H_COVERAGE_GATE,
    MAX_PAGE_CHARS,
    _coingecko_spot_prices,
    _matches_margin_scope,
    _venue_pref_rank,
    normalize_coin_and_scale,
    resolve_price_collisions,
    venue_display_name,
)


def _clip_spans_to_window(spans: list[tuple[int, int]], start: int, end: int) -> list[tuple[int, int]]:
    clipped: list[tuple[int, int]] = []
    for a, b in spans:
        lo = max(int(a), start)
        hi = min(int(b), end)
        if hi > lo:
            clipped.append((lo, hi))
    return daily_store.merge_raw_spans(clipped)


def _overlaps_any(spans: list[tuple[int, int]], lo: int, hi: int) -> bool:
    return any(a < hi and b > lo for a, b in spans)


def summarize_liquidation_24h(
    market,
    instrument: dict[str, Any],
    *,
    now_t: int | None = None,
    environment: str = "production",
) -> dict[str, Any]:
    """Honest single-source-of-truth 24h liquidation summary for Detail and Screener.

    Unions tick ``have`` coverage (including single-file ``exchange_spans`` for quiet contracts) with
    strictly disjoint local periodic liquidation ``have`` bars over ``[now - 24h, now)``.
    Strictly ignores ``none`` spans (``source_has_none``, MK-C1) and never double-counts partial overlaps.
    """
    from ..store import SeriesKey, Spans

    end_ns = _current_now_ns() if now_t is None else int(now_t)
    start_ns = max(0, end_ns - DAY_NS)
    store = getattr(market, "store", None)
    iid = instrument.get("instrumentId")
    if store is None or not iid:
        return {
            "covered24h": False,
            "coverageRatio": 0.0,
            "coveredHours": 0.0,
            "longUsd": 0.0,
            "shortUsd": 0.0,
            "totalUsd": 0.0,
        }

    tick_spans = _clip_spans_to_window(
        daily_store.tick_covered_spans(market, instrument, environment=environment),
        start_ns,
        end_ns,
    )

    long_usd = 0.0
    short_usd = 0.0
    if tick_spans:
        tkey = daily_store.liquidation_tick_key(instrument, environment)
        tcols = store.read(tkey, start_ns, end_ns)
        if tcols and len(tcols.get("time", ())):
            not_arr = np.asarray(tcols["notionalUsd"], dtype=np.float64)
            side_arr = np.asarray(tcols["side"])
            finite = np.isfinite(not_arr) & (not_arr > 0)
            long_usd += float(np.sum(not_arr[finite & (side_arr == "long")]))
            short_usd += float(np.sum(not_arr[finite & (side_arr == "short")]))

    claimed_spans: list[tuple[int, int]] = list(tick_spans)

    for tf in ("5m", "15m", "30m", "1h", "4h"):
        step = timeframe_nanoseconds(tf)
        if not step:
            continue
        pkey = SeriesKey(iid, "liquidations", "last", "continuous", tf, environment=environment)
        ptr = store.pointer(pkey)
        if not ptr:
            continue
        # MK-C1: ONLY genuine "have" spans enter covered24h!
        have = [(int(s[0]), int(s[1])) for s in (ptr.get("spans") or ()) if len(s) >= 3 and s[2] == "have"]
        p_spans = _clip_spans_to_window(have, start_ns, end_ns)
        if not p_spans:
            continue
        p_have_tagged = [[a, b, "have"] for a, b in p_spans]
        rows_by_ts: dict[int, tuple[float, float]] = {}
        pcols = store.read(pkey, start_ns, end_ns)
        if pcols and len(pcols.get("time", ())):
            for ts_v, lv, sv in zip(
                pcols["time"].tolist(), pcols["longUsd"].tolist(), pcols["shortUsd"].tolist(), strict=True
            ):
                rows_by_ts[int(ts_v)] = (float(lv), float(sv))

        bar_opens, bar_closes = liquidation_synthesis.bucket_grid(start_ns, end_ns, tf)
        newly_claimed: list[tuple[int, int]] = []
        for b_open_v, b_close_v in zip(bar_opens.tolist(), bar_closes.tolist(), strict=True):
            bar_lo, bar_hi = int(b_open_v), int(b_close_v)
            if bar_lo < start_ns:
                continue
            eff_hi = min(bar_hi, end_ns)
            if eff_hi <= bar_lo:
                continue
            if Spans.missing(p_have_tagged, bar_lo, eff_hi):
                continue
            # Strictly skip any periodic bar that overlaps already-claimed ticks or finer periodic bars!
            if claimed_spans and _overlaps_any(claimed_spans, bar_lo, bar_hi):
                continue
            newly_claimed.append((bar_lo, eff_hi))
            row_vals = rows_by_ts.get(bar_lo)
            if row_vals is not None:
                lv, sv = row_vals
                if math.isfinite(lv) and lv > 0:
                    long_usd += lv
                if math.isfinite(sv) and sv > 0:
                    short_usd += sv
        if newly_claimed:
            claimed_spans = daily_store.merge_raw_spans([*claimed_spans, *newly_claimed])

    covered_ns = sum(b - a for a, b in claimed_spans)
    coverage_ratio = min(1.0, covered_ns / float(DAY_NS)) if DAY_NS > 0 else 0.0
    total_usd = long_usd + short_usd
    return {
        "covered24h": coverage_ratio >= LIQ_24H_COVERAGE_GATE,
        "coverageRatio": round(coverage_ratio, 6),
        "coveredHours": round(covered_ns / (3600.0 * NS), 2),
        "longUsd": round(long_usd, 2),
        "shortUsd": round(short_usd, 2),
        "totalUsd": round(total_usd, 2),
    }


def _stored_oi_24h_ago_usd(
    store: Any,
    instrument_id: str,
    ref_price: float | None,
    now_t: int,
) -> float | None:
    """Read local stored open_interest USD value closest to ``now_t - 24h`` (within +/- 2h window).

    Prefers stored ``valueQuote`` directly (falling back to historical OHLCV close 24h ago before
    current price) and stops on the FIRST matching timeframe to avoid redundant disk reads (MK-H3/H7).
    """
    if store is None or not instrument_id:
        return None
    from ..store import SeriesKey

    target_ts = max(0, now_t - DAY_NS)
    win_lo = max(0, target_ts - 2 * 3600 * NS)
    win_hi = target_ts + 2 * 3600 * NS
    hist_px_24h: float | None = None
    hist_px_loaded = False

    def _px_at_24h() -> float | None:
        nonlocal hist_px_24h, hist_px_loaded
        if hist_px_loaded:
            return hist_px_24h
        hist_px_loaded = True
        for btf in ("1h", "5m", "4h", "1d"):
            bcols = store.read(SeriesKey(instrument_id, "ohlcv", "last", "continuous", btf), win_lo, win_hi)
            if bcols and len(bcols.get("close", ())):
                btimes = bcols["time"].tolist()
                bcloses = bcols["close"].tolist()
                best_i = min(range(len(btimes)), key=lambda i: abs(int(btimes[i]) - target_ts))
                cv = float(bcloses[best_i])
                if math.isfinite(cv) and cv > 0:
                    hist_px_24h = cv
                    break
        return hist_px_24h

    for tf in ("5m", "1h", "1d", None):
        key = SeriesKey(instrument_id, "open_interest", "last", "continuous", tf)
        cols = store.read(key, win_lo, win_hi)
        if not cols or not len(cols.get("time", ())):
            continue
        times = cols["time"].tolist()
        vq = cols.get("valueQuote")
        vv = cols.get("value")
        best_dist: int | None = None
        best_usd: float | None = None
        for idx, ts_v in enumerate(times):
            dist = abs(int(ts_v) - target_ts)
            if best_dist is not None and dist >= best_dist:
                continue
            cand: float | None = None
            if vq is not None and idx < len(vq) and np.isfinite(vq[idx]) and float(vq[idx]) > 0:
                cand = float(vq[idx])
            elif vv is not None and idx < len(vv) and np.isfinite(vv[idx]) and float(vv[idx]) > 0:
                px = _px_at_24h() or ref_price
                if px is not None and px > 0:
                    cand = float(vv[idx]) * px
            if cand is not None and math.isfinite(cand) and cand > 0:
                best_dist = dist
                best_usd = cand
        if best_usd is not None:
            return best_usd
    return None


def _snapshot_entries_from_market(
    market,
    margin_scope: str,
    *,
    include_24h_oi_change: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Build normalized venue-contract snapshot entries from Market's cached board snapshots."""
    from ..board_services.crypto_rules import is_tokenized_equity_base

    entries: list[dict[str, Any]] = []
    oi_coverage: dict[str, str] = {}
    board = getattr(market, "board", None)
    snapshots = getattr(board, "_crypto_snapshots", None) if board is not None else None
    if not isinstance(snapshots, dict):
        return entries, oi_coverage
    registry = getattr(market, "registry", None)
    identity = getattr(market, "identity", None)
    store = getattr(market, "store", None) if include_24h_oi_change else None
    store_root = getattr(store, "root", None) if store is not None else None
    stored_dirs = (
        {p.name for p in store_root.iterdir() if p.is_dir()}
        if (store_root is not None and store_root.is_dir())
        else None
    )
    now_t = _current_now_ns()
    for (venue, mtype), rows in snapshots.items():
        if mtype != "swap" or venue == "all":
            continue
        if registry is not None and (venue not in registry.entries or not registry.enabled(venue)):
            continue
        if not rows:
            continue
        v_name = venue_display_name(market, venue)
        oi_count = sum(1 for r in rows if isinstance(r.get("oi"), (int, float)) and float(r["oi"]) > 0)
        oi_coverage[venue] = "full" if (len(rows) > 0 and oi_count / len(rows) >= 0.8) else "top_n"
        for row in rows:
            iid = row.get("instrumentId")
            inst = identity.record(iid) if (identity is not None and iid) else None
            orient = (
                daily_store.infer_contract_orientation(inst)
                or daily_store.infer_contract_orientation(row)
                or "linear"
            )
            if not _matches_margin_scope(orient, margin_scope):
                continue
            raw_base = str((inst or {}).get("base") or row.get("base") or "").strip()
            asset_cls = (inst or {}).get("assetClass") or row.get("assetClass")
            if is_tokenized_equity_base(raw_base, asset_class=asset_cls):
                continue
            native_id = (inst or {}).get("nativeId")
            coin, scale = normalize_coin_and_scale(raw_base, venue_id=venue, native_id=native_id)
            last_px = row.get("last")
            if last_px is None or float(last_px) <= 0:
                continue
            unit_px = float(last_px) / scale
            oi_now = float(row["oi"]) if row.get("oi") is not None else 0.0
            oi_24h_ago = row.get("oi24hAgoUsd")
            if (
                include_24h_oi_change
                and oi_24h_ago is None
                and oi_now > 0
                and iid
                and store is not None
                and (stored_dirs is None or iid in stored_dirs)
            ):
                oi_24h_ago = _stored_oi_24h_ago_usd(store, iid, float(last_px), now_t)
            # Board snapshots store funding8h in percent (e.g. 0.01 = 0.01%); public aggregate contract is decimal.
            f8_pct = row.get("funding8h")
            f8_dec = (float(f8_pct) / 100.0) if (f8_pct is not None and math.isfinite(float(f8_pct))) else None
            contract_sym = str((inst or {}).get("symbol") or row.get("name") or "").strip() or None
            entries.append({
                "coin": coin,
                "venueId": venue,
                "venueName": v_name,
                "instrumentId": iid,
                "symbol": contract_sym,
                "unitPrice": unit_px,
                "change24hPct": float(row["pct"]) if row.get("pct") is not None else None,
                "oiUsd": oi_now,
                "oi24hAgoUsd": (
                    float(oi_24h_ago)
                    if (oi_24h_ago is not None and math.isfinite(float(oi_24h_ago)) and float(oi_24h_ago) > 0)
                    else None
                ),
                "turnover24hUsd": float(row["turnover"]) if row.get("turnover") is not None else 0.0,
                "funding8h": f8_dec,
                "basisPct": float(row["basisPct"]) if row.get("basisPct") is not None else None,
                "lsRatio": float(row["lsRatio"]) if row.get("lsRatio") is not None else None,
                "liqLong24hUsd": row.get("liqLong24hUsd"),
                "liqShort24hUsd": row.get("liqShort24hUsd"),
                "liqCovered24h": bool(row.get("liqCovered24h")),
            })
    return entries, oi_coverage


def _sort_key_aggregate(row: dict[str, Any], sort_by: str) -> tuple[int, float, str]:
    field_map = {
        "oi": "oiUsd",
        "funding": "funding8h",
        "funding_spread": "fundingSpread8h",
        "liq_24h": "liqTotal24hUsd",
        "oi_turnover": "oiToTurnover",
        "oi_change_24h": "oiChange24hPct",
    }
    key_name = field_map.get(sort_by, "oiUsd")
    val = row.get(key_name)
    if val is None or not math.isfinite(float(val)):
        return (1, 0.0, row["coin"])
    return (0, -float(val), row["coin"])


def _collapse_entries_by_venue(raw_entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse multiple contracts on the same venue (e.g. linear + inverse BTC on Binance) into one venue entry.

    Fixes MK-H6:
    - Updates primary contract metadata (``instrumentId``, ``symbol``, ``unitPrice``, ``basisPct``,
      ``lsRatio``, ``change24hPct``) atomically whenever a higher-OI contract wins.
    - Marks venue ``liqCovered24h=True`` ONLY when contracts representing ``>= 90%`` of the venue's OI
      (or all contracts if venue OI == 0) have ``liqCovered24h=True``; never merges uncovered partial
      liquidation USD into a 24h-covered total.
    """
    by_venue: dict[str, dict[str, Any]] = {}
    for item in raw_entries:
        v = str(item["venueId"]).lower()
        oi_v = max(0.0, float(item.get("oiUsd") or 0.0))
        t_v = max(0.0, float(item.get("turnover24hUsd") or 0.0))
        raw_prev = item.get("oi24hAgoUsd")
        prev_oi = (
            float(raw_prev)
            if (raw_prev is not None and math.isfinite(float(raw_prev)) and float(raw_prev) > 0 and oi_v > 0)
            else None
        )
        is_liq_cov = bool(item.get("liqCovered24h"))
        cov_l = max(0.0, float(item.get("liqLong24hUsd") or 0.0)) if is_liq_cov else 0.0
        cov_s = max(0.0, float(item.get("liqShort24hUsd") or 0.0)) if is_liq_cov else 0.0
        if v not in by_venue:
            by_venue[v] = {
                **item,
                "venueId": v,
                "venueName": item.get("venueName") or venue_display_name(None, v),
                "oiUsd": oi_v,
                "turnover24hUsd": t_v,
                "_primaryOi": oi_v,
                "_oiNowWith24h": oi_v if prev_oi is not None else 0.0,
                "_oiPrev24h": prev_oi if prev_oi is not None else 0.0,
                "_fundingWeightSum": oi_v if item.get("funding8h") is not None else 0.0,
                "_fundingWeighted": (float(item["funding8h"]) * oi_v) if item.get("funding8h") is not None else 0.0,
                "_liqCoveredOi": oi_v if is_liq_cov else 0.0,
                "_liqAllCovered": is_liq_cov,
                "_liqCovLong": cov_l,
                "_liqCovShort": cov_s,
            }
        else:
            prev = by_venue[v]
            prev["oiUsd"] += oi_v
            prev["turnover24hUsd"] += t_v
            if prev_oi is not None:
                prev["_oiNowWith24h"] += oi_v
                prev["_oiPrev24h"] += prev_oi
            if item.get("funding8h") is not None and math.isfinite(float(item["funding8h"])):
                prev["_fundingWeightSum"] += oi_v
                prev["_fundingWeighted"] += float(item["funding8h"]) * oi_v
                if prev["_fundingWeightSum"] > 0:
                    prev["funding8h"] = prev["_fundingWeighted"] / prev["_fundingWeightSum"]
                elif prev.get("funding8h") is None:
                    prev["funding8h"] = float(item["funding8h"])
            if oi_v > prev["_primaryOi"]:
                prev["_primaryOi"] = oi_v
                prev["instrumentId"] = item.get("instrumentId") or prev.get("instrumentId")
                prev["symbol"] = item.get("symbol") or prev.get("symbol")
                prev["unitPrice"] = item.get("unitPrice", prev["unitPrice"])
                prev["basisPct"] = item.get("basisPct")
                prev["lsRatio"] = item.get("lsRatio")
                prev["change24hPct"] = item.get("change24hPct")
            prev["_liqAllCovered"] = bool(prev["_liqAllCovered"] and is_liq_cov)
            if is_liq_cov:
                prev["_liqCoveredOi"] += oi_v
                prev["_liqCovLong"] += cov_l
                prev["_liqCovShort"] += cov_s

    out: list[dict[str, Any]] = []
    for entry in by_venue.values():
        total_oi = float(entry["oiUsd"])
        cov_oi = float(entry["_liqCoveredOi"])
        honest_covered = (
            (cov_oi / total_oi) >= LIQ_24H_COVERAGE_GATE
            if total_oi > 0
            else bool(entry["_liqAllCovered"])
        )
        entry["liqCovered24h"] = honest_covered
        if honest_covered:
            entry["liqLong24hUsd"] = entry["_liqCovLong"]
            entry["liqShort24hUsd"] = entry["_liqCovShort"]
        else:
            entry["liqLong24hUsd"] = None
            entry["liqShort24hUsd"] = None
        out.append(entry)
    return out


def compute_crypto_derivatives_aggregate(
    entries: list[dict[str, Any]],
    *,
    oi_coverage: dict[str, str] | None = None,
    coingecko_prices: dict[str, float] | None = None,
    coingecko_mcaps: dict[str, float] | None = None,
    coins: list[str] | None = None,
    margin_scope: str = "all_perp",
    sort_by: str = "oi",
    include_venues: bool = False,
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    as_of_ns: int | None = None,
    enforce_ai_budget: bool = True,
) -> dict[str, Any]:
    """Pure computation for ``market.read_crypto_derivatives_aggregate`` with <20k char paging."""
    cg_px = coingecko_prices or {}
    cg_mc = coingecko_mcaps or {}
    coin_filter = (
        {COIN_ALIASES.get(c.strip().upper(), c.strip().upper()) for c in coins if c and c.strip()}
        if coins
        else None
    )
    by_coin: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        coin = str(entry["coin"]).strip().upper()
        coin = COIN_ALIASES.get(coin, coin)
        if coin_filter is not None and coin not in coin_filter:
            continue
        by_coin.setdefault(coin, []).append(entry)

    all_rows: list[dict[str, Any]] = []
    all_collisions: list[dict[str, Any]] = []

    for coin in sorted(by_coin):
        collapsed_venues = _collapse_entries_by_venue(by_coin[coin])
        kept, ref_price, collisions = resolve_price_collisions(
            coin,
            collapsed_venues,
            coingecko_price=cg_px.get(coin),
        )
        all_collisions.extend(collisions)
        if not kept or ref_price is None or ref_price <= 0:
            continue

        total_oi_usd = sum(max(0.0, float(e.get("oiUsd") or 0.0)) for e in kept)
        total_oi_coin = total_oi_usd / ref_price if ref_price > 0 else 0.0
        total_turnover = sum(max(0.0, float(e.get("turnover24hUsd") or 0.0)) for e in kept)
        mcap = cg_mc.get(coin)
        oi_to_turnover = (total_oi_usd / total_turnover) if total_turnover > 0 else None
        oi_to_mcap = (total_oi_usd / mcap) if (mcap is not None and mcap > 0) else None

        chg_entries = [
            (float(e["change24hPct"]), max(0.0, float(e.get("oiUsd") or 0.0)))
            for e in kept
            if e.get("change24hPct") is not None
        ]
        if chg_entries:
            cw = sum(w for _c, w in chg_entries)
            chg_24h = (
                (sum(c * w for c, w in chg_entries) / cw)
                if cw > 0
                else (sum(c for c, _w in chg_entries) / len(chg_entries))
            )
        else:
            chg_24h = None

        fund_entries = [
            (float(e["funding8h"]), max(0.0, float(e.get("oiUsd") or 0.0)))
            for e in kept
            if e.get("funding8h") is not None and math.isfinite(float(e["funding8h"]))
        ]
        if fund_entries:
            fw = sum(w for _f, w in fund_entries)
            funding_8h = (
                sum(f * w for f, w in fund_entries) / fw
                if fw > 0
                else sum(f for f, _w in fund_entries) / len(fund_entries)
            )
            funding_annual = funding_8h * 3.0 * 365.0
            funding_spread = (
                max(f for f, _w in fund_entries) - min(f for f, _w in fund_entries)
                if len(fund_entries) >= 2
                else None
            )
        else:
            funding_8h = None
            funding_annual = None
            funding_spread = None

        liq_venues = [e for e in kept if e.get("liqCovered24h")]
        if liq_venues:
            liq_long = sum(max(0.0, float(e.get("liqLong24hUsd") or 0.0)) for e in liq_venues)
            liq_short = sum(max(0.0, float(e.get("liqShort24hUsd") or 0.0)) for e in liq_venues)
            liq_total = liq_long + liq_short
            liq_covered_venues = sorted(str(e["venueId"]) for e in liq_venues)
        else:
            liq_long = liq_short = liq_total = None
            liq_covered_venues = []

        oi_now_matched = sum(float(e.get("_oiNowWith24h") or 0.0) for e in kept)
        oi_prev_matched = sum(float(e.get("_oiPrev24h") or 0.0) for e in kept)
        oi_change_24h = (
            round(((oi_now_matched - oi_prev_matched) / oi_prev_matched) * 100.0, 2)
            if (oi_prev_matched > 0 and total_oi_usd > 0 and (oi_now_matched / total_oi_usd) >= 0.5)
            else None
        )

        best_entry = min(
            kept,
            key=lambda e: (-max(0.0, float(e.get("oiUsd") or 0.0)), _venue_pref_rank(str(e["venueId"]))),
        )

        row_dict: dict[str, Any] = {
            "coin": coin,
            "refPrice": round(ref_price, 10),
            "change24hPct": round(chg_24h, 4) if chg_24h is not None else None,
            "oiUsd": round(total_oi_usd, 2),
            "oiCoin": round(total_oi_coin, 6),
            "oiChange24hPct": oi_change_24h,
            "turnover24hUsd": round(total_turnover, 2),
            "marketCapUsd": round(mcap, 2) if mcap is not None else None,
            "oiToTurnover": round(oi_to_turnover, 6) if oi_to_turnover is not None else None,
            "oiToMarketCap": round(oi_to_mcap, 6) if oi_to_mcap is not None else None,
            "funding8h": round(funding_8h, 8) if funding_8h is not None else None,
            "fundingAnnual": round(funding_annual, 6) if funding_annual is not None else None,
            "fundingSpread8h": round(funding_spread, 8) if funding_spread is not None else None,
            "liqLong24hUsd": round(liq_long, 2) if liq_long is not None else None,
            "liqShort24hUsd": round(liq_short, 2) if liq_short is not None else None,
            "liqTotal24hUsd": round(liq_total, 2) if liq_total is not None else None,
            "liqCoveredVenues": liq_covered_venues,
            "defaultInstrumentId": best_entry.get("instrumentId"),
        }
        if include_venues:
            venues_list: list[dict[str, Any]] = []
            for e in sorted(
                kept,
                key=lambda x: (-max(0.0, float(x.get("oiUsd") or 0.0)), _venue_pref_rank(str(x["venueId"]))),
            ):
                v_oi = max(0.0, float(e.get("oiUsd") or 0.0))
                v_liq = (
                    round(float(e.get("liqLong24hUsd") or 0.0) + float(e.get("liqShort24hUsd") or 0.0), 2)
                    if e.get("liqCovered24h")
                    else None
                )
                vid = str(e["venueId"])
                venues_list.append({
                    "venueId": vid,
                    "venueName": str(e.get("venueName") or venue_display_name(None, vid)),
                    "instrumentId": e.get("instrumentId"),
                    "symbol": e.get("symbol"),
                    "oiUsd": round(v_oi, 2) if v_oi > 0 else None,
                    "oiShare": round(v_oi / total_oi_usd, 6) if total_oi_usd > 0 else None,
                    "funding8h": round(float(e["funding8h"]), 8) if e.get("funding8h") is not None else None,
                    "basisPct": round(float(e["basisPct"]), 4) if e.get("basisPct") is not None else None,
                    "lsRatio": round(float(e["lsRatio"]), 6) if e.get("lsRatio") is not None else None,
                    "liq24hUsd": v_liq,
                })
            row_dict["venues"] = venues_list
        all_rows.append(row_dict)

    all_rows.sort(key=lambda r: _sort_key_aggregate(r, sort_by))

    start_idx = 0
    if cursor is not None and str(cursor).strip():
        raw_c = str(cursor).strip()
        if not raw_c.isascii() or not raw_c.isdecimal():
            raise MarketError("invalid_input", t("Invalid page cursor"))
        start_idx = int(raw_c)

    if not enforce_ai_budget:
        eff_limit = max(1, int(limit))
    elif include_venues and not coin_filter:
        eff_limit = min(int(limit), INCLUDE_VENUES_MAX_LIMIT)
    else:
        eff_limit = min(int(limit), DEFAULT_LIMIT)

    stamp = str(_current_now_ns() if as_of_ns is None else as_of_ns)
    cov_map = dict(oi_coverage or {})
    shell: dict[str, Any] = {
        "asOf": stamp,
        "marginScope": margin_scope,
        "oiCoverage": cov_map,
        "nextCursor": None,
        "rows": [],
        "collisions": all_collisions[:50],
    }

    slice_rows = all_rows[start_idx : start_idx + eff_limit]
    if not enforce_ai_budget:
        end_idx = start_idx + len(slice_rows)
        shell["rows"] = slice_rows
        shell["nextCursor"] = str(end_idx) if end_idx < len(all_rows) else None
        return shell

    page_rows: list[dict[str, Any]] = []
    for idx, row_item in enumerate(slice_rows):
        cand_cursor = str(start_idx + idx + 1) if (start_idx + idx + 1) < len(all_rows) else None
        candidate = {**shell, "rows": [*page_rows, row_item], "nextCursor": cand_cursor}
        if len(orjson.dumps(candidate)) > MAX_PAGE_CHARS:
            if not page_rows:
                candidate["collisions"] = all_collisions[:10]
                if len(orjson.dumps(candidate)) <= MAX_PAGE_CHARS:
                    shell["collisions"] = all_collisions[:10]
                    page_rows.append(row_item)
                else:
                    raise MarketError("too_large", t("The first aggregate row does not fit a page"))
            break
        page_rows.append(row_item)

    end_idx = start_idx + len(page_rows)
    shell["rows"] = page_rows
    shell["nextCursor"] = str(end_idx) if end_idx < len(all_rows) else None
    return shell


async def read_crypto_derivatives_aggregate(market, request: dict[str, Any]) -> dict[str, Any]:
    """Public action handler for ``market.read_crypto_derivatives_aggregate``.

    Triggers snapshot hydration when ``board._crypto_snapshots`` is cold so first-time AI/MCP calls
    return real data instead of ``[]`` (MK-H3).
    """
    from ..routing import in_worker

    board = getattr(market, "board", None)
    snapshots = getattr(board, "_crypto_snapshots", None) if board is not None else None
    has_swap_snaps = isinstance(snapshots, dict) and any(
        mtype == "swap" and venue != "all" and rows
        for (venue, mtype), rows in snapshots.items()
    )
    if not has_swap_snaps and board is not None:
        refresh_fn: Any = getattr(board, "refresh_crypto_snapshot_if_stale", None)
        if refresh_fn is not None:
            try:
                await refresh_fn("all", "swap", wait=True, timeout=6.0)
            except MarketError:
                pass

    margin_scope = str(request.get("marginScope") or "all_perp")
    entries, oi_coverage = await in_worker(_snapshot_entries_from_market, market, margin_scope)
    cg_px, cg_mc = await in_worker(_coingecko_spot_prices, market)
    return await in_worker(
        compute_crypto_derivatives_aggregate,
        entries,
        oi_coverage=oi_coverage,
        coingecko_prices=cg_px,
        coingecko_mcaps=cg_mc,
        coins=request.get("coins"),
        margin_scope=margin_scope,
        sort_by=str(request.get("sortBy") or "oi"),
        include_venues=bool(request.get("includeVenues", False)),
        limit=int(request.get("limit") or DEFAULT_LIMIT),
        cursor=request.get("cursor"),
    )
