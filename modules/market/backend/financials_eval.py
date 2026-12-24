"""Screener fundamentals batch evaluator (DuckDB + local FX + declaration-based multi-source ranking).

Pure valuation math primitives (``is_stale``, ``effective_pit_shares``,
``trailing_split_adjusted_dividends``, ``compute_dynamic_valuations``) live in
``financials_math.py`` and are re-exported here for callers and parity tests.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import duckdb
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from talyx_sdk.i18n import t

from .common import MarketError
from .financials_math import (
    _FLOAT_SHARE_KINDS,
    ADR_VALUATION_BLANKED_METRICS,
    ANNUAL_STALE_KNOWN_NS,
    ANNUAL_STALE_PERIOD_NS,
    DIVIDEND_LOOKBACK_NS,
    DYNAMIC_DEPENDENCIES,
    LIVE_QUOTE_ONLY_FIELDS,
    QUARTERLY_STALE_KNOWN_NS,
    QUARTERLY_STALE_PERIOD_NS,
    CashDividendEvent,
    ShareObservation,
    SplitEvent,
    ValuationResult,
    compute_dynamic_valuations,
    effective_pit_shares,
    is_stale,
    trailing_split_adjusted_dividends,
)
from .financials_norm import (
    DYNAMIC_VALUATION_METRICS,
    DYNAMIC_VALUATION_SET,
    METRIC_CATALOG,
    METRIC_SPECS,
    STANDARD_FINANCIAL_METRICS,
    STANDARD_FINANCIAL_SET,
    STANDARD_STORED_METRICS,
    STANDARD_STORED_SET,
    market_timezone,
)
from .research_parts.storage import build_venue_source_ranks, stored_source_rank_key

if TYPE_CHECKING:
    from .screener import Screener

_MARKET_DEFAULT_CURRENCY = {"CN": "CNY", "US": "USD", "HK": "HKD", "TW": "TWD"}


def _sql_quote(path: str) -> str:
    return "'" + path.replace("\\", "/").replace("'", "''") + "'"


def _read_parquet_kv_json(path: Path, key: bytes) -> Any:
    if not path.is_file():
        return None
    try:
        meta = pq.read_schema(path).metadata
    except (OSError, pa.ArrowInvalid):
        return None
    if not meta or key not in meta:
        return None
    try:
        return json.loads(meta[key].decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


def _lookup_local_fx_rate(
    market: Any,
    from_ccy: str,
    to_ccy: str,
    cutoff_ns: int,
    cache: dict[tuple[str, str, int], float],
) -> float:
    """Resolve local FX rate ``1 from_ccy = rate * to_ccy`` at ``<= cutoff_ns`` from Market's local bars.

    Returns ``NaN`` when the required FX pair is not stored locally (never raises so a single
    cross-currency stock degrades to ``NaN`` without aborting a Screener scan).
    """
    src = (from_ccy or "").upper().strip()
    dst = (to_ccy or "").upper().strip()
    if not src or not dst or src == dst:
        return 1.0
    key = (src, dst, cutoff_ns)
    if key in cache:
        return cache[key]

    def _direct_pair(base: str, quote: str) -> float:
        from .codes import fx_canonical
        from .store import SeriesKey

        plain_sym = f"{base}{quote}"
        raw_sym = f"{base}{quote}=X"
        canon_sym = fx_canonical(raw_sym)
        cand_list = [plain_sym, canon_sym, raw_sym]
        if base == "USD" and quote == "CNH":
            cand_list.extend(["USDCNY", "CNY=X", "USDCNY=X"])
        elif base == "CNH" and quote == "USD":
            cand_list.extend(["CNYUSD", "CNYUSD=X"])
        candidates = tuple(dict.fromkeys(cand_list))
        for sym in candidates:
            iid = market.identity.find_code("FX", sym)
            if not iid:
                continue
            for scope in ("continuous", "regular"):
                cols = market.store.last_rows(SeriesKey(iid, "ohlcv", "last", scope, "1d"), cutoff_ns + 1, 4)
                closes = cols.get("close")
                if closes is None or len(closes) == 0:
                    continue
                avail = cols.get("close_time")
                if avail is None or len(avail) != len(closes):
                    avail = cols.get("time")
                for idx_row in range(len(closes) - 1, -1, -1):
                    if avail is not None and int(avail[idx_row]) > cutoff_ns:
                        continue
                    val = float(closes[idx_row])
                    if math.isfinite(val) and val > 0.0:
                        return val
        return math.nan

    rate = _direct_pair(src, dst)
    if not math.isfinite(rate):
        inv = _direct_pair(dst, src)
        if math.isfinite(inv) and inv > 0.0:
            rate = 1.0 / inv
    if not math.isfinite(rate) and src != "USD" and dst != "USD":
        r1 = _lookup_local_fx_rate(market, src, "USD", cutoff_ns, cache)
        r2 = _lookup_local_fx_rate(market, "USD", dst, cutoff_ns, cache)
        if math.isfinite(r1) and math.isfinite(r2):
            rate = r1 * r2
    cache[key] = rate
    return rate


def _trade_currency(rec: dict[str, Any]) -> str:
    ccy = str(rec.get("currency") or "").upper().strip()
    if ccy:
        return ccy
    return _MARKET_DEFAULT_CURRENCY.get(str(rec.get("venueId") or "").upper(), "USD")


def _scope_arrow_table(equity_ids: list[str], as_of_by_pos: list[int]) -> pa.Table:
    return pa.table({
        "instrumentId": pa.array(equity_ids, type=pa.string()),
        "pos": pa.array(np.arange(len(equity_ids), dtype=np.int32), type=pa.int32()),
        "asOfNs": pa.array(as_of_by_pos, type=pa.int64()),
    })


def _load_merged_financials(
    screener: Screener,
    fin_path: Path,
    equity_ids: list[str],
    equity_idx_map: list[int],
    venues_by_pos: list[str],
    needed_stored: set[str],
    as_of_by_pos: list[int],
    pit_mode: Literal["strict", "statutory_lag"],
) -> tuple[dict[int, dict[str, float]], dict[int, str], dict[int, str], dict[int, str], set[tuple[str, str]]]:
    """Load non-stale PIT standard financials for equity indices from ``merged/financials.parquet``."""
    stored_by_idx: dict[int, dict[str, float]] = {}
    currency_by_idx: dict[int, str] = {}
    winner_source_by_idx: dict[int, str] = {}
    cadence_by_idx: dict[int, str] = {}
    adr_raw = _read_parquet_kv_json(fin_path, b"talyx.financials.adr_guards")
    adr_guards: set[tuple[str, str]] = {
        (str(pair[0]), str(pair[1]))
        for pair in (adr_raw or ())
        if isinstance(pair, (list, tuple)) and len(pair) == 2
    }

    if not fin_path.is_file() or not equity_ids:
        return stored_by_idx, currency_by_idx, winner_source_by_idx, cadence_by_idx, adr_guards

    mode_filter = (
        "f.filingDateMode = 'strict'"
        if pit_mode == "strict"
        else "f.filingDateMode IN ('strict', 'statutory_lag')"
    )
    fpath_sql = _sql_quote(str(fin_path))
    with screener._duck_lock:
        screener._duck.register("_fe_scope", _scope_arrow_table(equity_ids, as_of_by_pos))
        try:
            src_rows = screener._duck.execute(
                f"""
                SELECT DISTINCT s.pos, f.sourceId, f.filingDateMode, f.reportingCadence
                FROM read_parquet({fpath_sql}) f
                INNER JOIN _fe_scope s ON f.instrumentId = s.instrumentId
                WHERE f.scope = 'standard' AND {mode_filter} AND f.knownAt <= s.asOfNs
                """
            ).fetchall()
        except duckdb.Error as exc:
            raise MarketError("source_unavailable", t("Screener financials query failed: {err}", err=str(exc))) from exc
        finally:
            screener._duck.unregister("_fe_scope")

    if not src_rows:
        return stored_by_idx, currency_by_idx, winner_source_by_idx, cadence_by_idx, adr_guards

    rank_map = build_venue_source_ranks(screener.market, set(venues_by_pos), "financials", pit_mode)
    by_pos_sids: dict[int, dict[str, tuple[str, str]]] = {}
    for pos, sid, fmode, cadence in src_rows:
        by_pos_sids.setdefault(int(pos), {})[str(sid or "")] = (
            str(fmode or "none"),
            str(cadence or "quarterly"),
        )
    winner_pos: list[int] = []
    winner_iids: list[str] = []
    winner_as_ofs: list[int] = []
    winner_sids: list[str] = []
    for pos, sid_info in by_pos_sids.items():
        venue = venues_by_pos[pos]
        best_sid = min(
            sid_info,
            key=lambda sid: stored_source_rank_key(
                screener.market,
                venue,
                sid,
                "financials",
                pit_mode,
                rank_map=rank_map,
                doc={"filingDateMode": sid_info[sid][0]},
            ),
        )
        idx = equity_idx_map[pos]
        winner_source_by_idx[idx] = best_sid
        cadence_by_idx[idx] = sid_info[best_sid][1]
        winner_pos.append(pos)
        winner_iids.append(equity_ids[pos])
        winner_as_ofs.append(as_of_by_pos[pos])
        winner_sids.append(best_sid)

    if not needed_stored:
        return stored_by_idx, currency_by_idx, winner_source_by_idx, cadence_by_idx, adr_guards

    winner_tbl = pa.table({
        "instrumentId": pa.array(winner_iids, type=pa.string()),
        "pos": pa.array(winner_pos, type=pa.int32()),
        "asOfNs": pa.array(winner_as_ofs, type=pa.int64()),
        "sourceId": pa.array(winner_sids, type=pa.string()),
    })
    query = f"""
        WITH pit AS (
            SELECT
                s.pos,
                f.reportingCadence,
                f.metric,
                f.periodEnd,
                f.value,
                f.currency,
                f.knownAt,
                ROW_NUMBER() OVER (
                    PARTITION BY s.pos, f.metric
                    ORDER BY f.periodEnd DESC, f.knownAt DESC, f.revision DESC
                ) AS rn
            FROM read_parquet({fpath_sql}) f
            INNER JOIN _fe_winners s
                ON f.instrumentId = s.instrumentId AND COALESCE(f.sourceId, '') = s.sourceId
            INNER JOIN _fe_metrics m ON f.metric = m.metric
            WHERE f.scope = 'standard'
              AND {mode_filter}
              AND f.knownAt <= s.asOfNs
        )
        SELECT pos, reportingCadence, metric, periodEnd, value, currency, knownAt
        FROM pit
        WHERE rn = 1
    """
    with screener._duck_lock:
        met_tbl = pa.table({"metric": pa.array(sorted(needed_stored), type=pa.string())})
        screener._duck.register("_fe_winners", winner_tbl)
        screener._duck.register("_fe_metrics", met_tbl)
        try:
            rows = screener._duck.execute(query).fetchall()
        except duckdb.Error as exc:
            raise MarketError("source_unavailable", t("Screener financials query failed: {err}", err=str(exc))) from exc
        finally:
            screener._duck.unregister("_fe_winners")
            screener._duck.unregister("_fe_metrics")

    for pos, cadence, metric, period_end, val, ccy, known_at in rows:
        if val is None:
            continue
        fval = float(val)
        if not math.isfinite(fval):
            continue
        pos_i = int(pos)
        if is_stale(as_of_by_pos[pos_i], int(known_at), int(period_end), str(cadence or "quarterly")):
            continue
        idx = equity_idx_map[pos_i]
        stored_by_idx.setdefault(idx, {})[str(metric)] = fval
        if ccy and idx not in currency_by_idx:
            currency_by_idx[idx] = str(ccy).upper()

    return stored_by_idx, currency_by_idx, winner_source_by_idx, cadence_by_idx, adr_guards


def _load_merged_shares(
    screener: Screener,
    shares_path: Path,
    equity_ids: list[str],
    equity_idx_map: list[int],
    venues_by_pos: list[str],
    as_of_by_pos: list[int],
    pit_mode: Literal["strict", "statutory_lag"],
    *,
    allow_non_pit_shares: bool = False,
) -> tuple[dict[int, list[ShareObservation]], dict[int, str]]:
    out: dict[int, list[ShareObservation]] = {}
    mode_by_idx: dict[int, str] = {}
    if not shares_path.is_file() or not equity_ids:
        return out, mode_by_idx

    shares_meta = _read_parquet_kv_json(shares_path, b"talyx.shares.meta") or {}
    spath_sql = _sql_quote(str(shares_path))
    query = f"""
        SELECT s.pos, sh.sourceId, sh.date, sh.shares, sh.kind, sh.knownAt
        FROM read_parquet({spath_sql}) sh
        INNER JOIN _fe_sh_scope s ON sh.instrumentId = s.instrumentId
        WHERE sh.knownAt <= s.asOfNs
    """
    with screener._duck_lock:
        screener._duck.register("_fe_sh_scope", _scope_arrow_table(equity_ids, as_of_by_pos))
        try:
            rows = screener._duck.execute(query).fetchall()
        except duckdb.Error as exc:
            raise MarketError("source_unavailable", t("Screener shares query failed: {err}", err=str(exc))) from exc
        finally:
            screener._duck.unregister("_fe_sh_scope")

    if not rows:
        return out, mode_by_idx

    eff_shares_pit = None if allow_non_pit_shares else pit_mode
    rank_map = build_venue_source_ranks(screener.market, set(venues_by_pos), "shares", eff_shares_pit)
    by_pos_src: dict[int, dict[str, list[ShareObservation]]] = {}
    doc_modes: dict[tuple[int, str], str] = {}
    for pos, sid, dt_ns, sh_val, kind, known_ns in rows:
        if sh_val is None:
            continue
        pos_i = int(pos)
        src_str = str(sid or "")
        inst_id = equity_ids[pos_i]
        mode_of_doc = str(shares_meta.get(f"{inst_id}__{src_str}") or shares_meta.get(src_str) or "none")
        if not allow_non_pit_shares:
            if pit_mode == "strict" and mode_of_doc != "strict":
                continue
            if pit_mode == "statutory_lag" and mode_of_doc not in ("strict", "statutory_lag"):
                continue
        doc_modes[(pos_i, src_str)] = mode_of_doc
        by_pos_src.setdefault(pos_i, {}).setdefault(src_str, []).append(
            ShareObservation(
                date_ns=int(dt_ns),
                shares=float(sh_val),
                kind=str(kind or "total"),
                known_at_ns=int(known_ns),
            )
        )

    for pos, src_map in by_pos_src.items():
        venue = venues_by_pos[pos]
        non_float_sources = [
            sid
            for sid, obs_list in src_map.items()
            if any(obs.kind.strip().lower() not in _FLOAT_SHARE_KINDS for obs in obs_list)
        ]
        pool = non_float_sources or list(src_map)
        best_sid = min(
            pool,
            key=lambda sid: stored_source_rank_key(
                screener.market,
                venue,
                sid,
                "shares",
                eff_shares_pit,
                rank_map=rank_map,
                doc={"filingDateMode": doc_modes.get((pos, sid), "none")},
            ),
        )
        idx = equity_idx_map[pos]
        out[idx] = src_map[best_sid]
        mode_by_idx[idx] = doc_modes.get((pos, best_sid), "none")
    return out, mode_by_idx


def _load_merged_splits_and_dividends(
    screener: Screener,
    factors_path: Path,
    equity_ids: list[str],
    equity_idx_map: list[int],
    as_of_by_pos: list[int],
) -> tuple[dict[int, list[SplitEvent]], dict[int, list[CashDividendEvent]]]:
    splits_by_idx: dict[int, list[SplitEvent]] = {}
    divs_by_idx: dict[int, list[CashDividendEvent]] = {}
    if not factors_path.is_file() or not equity_ids:
        return splits_by_idx, divs_by_idx

    schema = pq.read_schema(factors_path)
    has_kind = "kind" in schema.names
    has_known = "knownAt" in schema.names
    fpath_sql = _sql_quote(str(factors_path))
    if has_kind:
        known_col = "f.knownAt" if has_known else "f.exDate"
        query = f"""
            SELECT s.pos, f.kind, f.exDate, f.ratio, f.amount, f.currency, {known_col}
            FROM read_parquet({fpath_sql}) f
            INNER JOIN _fe_act_scope s ON f.instrumentId = s.instrumentId
            WHERE {known_col} <= s.asOfNs
        """
    else:
        query = f"""
            SELECT s.pos, 'factor', f.exDate, f.ratio, NULL, '', f.exDate
            FROM read_parquet({fpath_sql}) f
            INNER JOIN _fe_act_scope s ON f.instrumentId = s.instrumentId
            WHERE f.exDate <= s.asOfNs
        """
    with screener._duck_lock:
        screener._duck.register("_fe_act_scope", _scope_arrow_table(equity_ids, as_of_by_pos))
        try:
            rows = screener._duck.execute(query).fetchall()
        except duckdb.Error as exc:
            raise MarketError("source_unavailable", t("Screener corporate actions query failed: {err}", err=str(exc))) from exc
        finally:
            screener._duck.unregister("_fe_act_scope")

    for pos, kind, ex_ns, ratio, amount, currency, known_ns in rows:
        idx = equity_idx_map[int(pos)]
        if str(kind) == "cash_dividend":
            if amount is not None and math.isfinite(float(amount)) and float(amount) > 0.0:
                divs_by_idx.setdefault(idx, []).append(
                    CashDividendEvent(
                        ex_date_ns=int(ex_ns),
                        amount=float(amount),
                        currency=str(currency or "") or None,
                        known_at_ns=int(known_ns),
                    )
                )
        else:
            r_val = float(ratio) if ratio is not None else 1.0
            if math.isfinite(r_val) and r_val > 0.0 and abs(r_val - 1.0) > 1e-12:
                splits_by_idx.setdefault(idx, []).append(
                    SplitEvent(
                        ex_date_ns=int(ex_ns),
                        ratio=r_val,
                        known_at_ns=int(known_ns),
                    )
                )
    return splits_by_idx, divs_by_idx


def _load_raw_metrics_fallback(
    market: Any,
    records: list[dict[str, Any]],
    equity_idx_map: list[int],
    as_of_by_pos: list[int],
    raw_metrics: set[str],
    pit_mode: Literal["strict", "statutory_lag"],
    out: dict[str, np.ndarray],
) -> None:
    """Resolve non-standard (``raw:*``) financial metrics by streaming from ``financials_raw`` uncached."""
    if not raw_metrics or not equity_idx_map:
        return
    for pos, idx in enumerate(equity_idx_map):
        iid = records[idx]["instrumentId"]
        doc = market.research.stored(iid, "financials", pit_mode=pit_mode)
        if not doc:
            continue
        raw_rows = market.research.read_raw_rows(iid, doc)
        if not raw_rows:
            continue
        cutoff_pos = as_of_by_pos[pos]
        cadence = str(doc.get("reportingCadence") or "quarterly")
        best: dict[str, tuple[int, int, int, float]] = {}
        for row in raw_rows:
            met = str(row.get("metric") or "")
            if met not in raw_metrics:
                continue
            try:
                k_at = int(row["knownAt"])
                p_end = int(row["periodEnd"])
                val = float(row["value"])
                rev = int(row.get("revision") or 0)
            except (KeyError, ValueError, TypeError):
                continue
            if k_at > cutoff_pos or not math.isfinite(val):
                continue
            prev = best.get(met)
            if prev is None or (p_end, k_at, rev) > (prev[0], prev[1], prev[2]):
                best[met] = (p_end, k_at, rev, val)
        for met, (p_end, k_at, _rev, val) in best.items():
            if not is_stale(cutoff_pos, k_at, p_end, cadence):
                out[met][idx] = val


def evaluate_screener_fundamentals(
    screener: Screener,
    records: list[dict[str, Any]],
    raw_close_1d: np.ndarray,
    requested_metrics: set[str],
    as_of_ns: int,
    *,
    pit_mode: Literal["strict", "statutory_lag"] = "strict",
    allow_non_pit_shares: bool = False,
    as_of_by_idx: list[int] | None = None,
) -> dict[str, np.ndarray]:
    """Evaluate any subset of the 37 canonical equity metrics (plus optional ``raw:*``) for Market Screener.

    Crypto records are intentionally left ``NaN`` so crypto ``market_cap`` continues to come from
    live snapshots (``preset:crypto_market_cap``).
    """
    n = len(records)
    out: dict[str, np.ndarray] = {m: np.full(n, np.nan, dtype=np.float64) for m in requested_metrics}
    if not requested_metrics or n == 0:
        return out

    # Equity records only (never evaluate equity financials on crypto contracts).
    equity_idx_map: list[int] = []
    equity_ids: list[str] = []
    venues_by_pos: list[str] = []
    as_of_by_pos: list[int] = []
    for i, rec in enumerate(records):
        if rec.get("identityVersion") == 1 or str(rec.get("assetClass") or "").lower() == "crypto":
            continue
        equity_idx_map.append(i)
        equity_ids.append(rec["instrumentId"])
        venues_by_pos.append(str(rec.get("venueId") or ""))
        as_of_by_pos.append(int(as_of_by_idx[i]) if (as_of_by_idx is not None and i < len(as_of_by_idx)) else int(as_of_ns))

    if not equity_idx_map:
        return out

    req_standard_stored = requested_metrics & STANDARD_STORED_SET
    req_dynamic = requested_metrics & DYNAMIC_VALUATION_SET
    req_raw = requested_metrics - STANDARD_FINANCIAL_SET

    needed_stored = set(req_standard_stored)
    for dm in req_dynamic:
        needed_stored.update(DYNAMIC_DEPENDENCIES.get(dm, ()))

    fin_path = screener.market.merged.financials_path
    shares_path = screener.market.merged.shares_path
    factors_path = screener.market.merged.factors_path

    # Check cache for pure-stored queries; include full record layout (n + equity_idx_map + per-pos cutoffs)
    # so mixed [AAPL, BTC] vs [BTC, AAPL] vs [AAPL] NEVER collide.
    fin_stat = fin_path.stat() if fin_path.is_file() else None
    cache_key: tuple[Any, ...] | None = None
    if not req_dynamic and not req_raw:
        registry = getattr(screener.market, "registry", None)
        roles_sig = (
            tuple(sorted((sid, registry.role(sid)) for sid in registry.entries))
            if registry is not None
            else ()
        )
        unique_cutoffs = set(as_of_by_pos)
        cutoff_sig: Any = next(iter(unique_cutoffs)) if len(unique_cutoffs) == 1 else tuple(as_of_by_pos)
        cache_key = (
            n,
            tuple(equity_idx_map),
            tuple(equity_ids),
            screener.market.identity.revision,
            (fin_stat.st_mtime_ns, fin_stat.st_size) if fin_stat else (0, -1),
            roles_sig,
            tuple(sorted(requested_metrics)),
            cutoff_sig,
            pit_mode,
        )
        with screener._cache_lock:
            cached = screener._fin_cache.get(cache_key)
        if cached is not None:
            return cached

    stored_by_idx, currency_by_idx, winner_source_by_idx, cadence_by_idx, adr_guards = _load_merged_financials(
        screener, fin_path, equity_ids, equity_idx_map, venues_by_pos, needed_stored, as_of_by_pos, pit_mode
    )

    for idx, metrics_map in stored_by_idx.items():
        for m in req_standard_stored:
            if m in metrics_map:
                out[m][idx] = metrics_map[m]

    if req_dynamic:
        shares_by_idx, shares_mode_by_idx = _load_merged_shares(
            screener,
            shares_path,
            equity_ids,
            equity_idx_map,
            venues_by_pos,
            as_of_by_pos,
            pit_mode,
            allow_non_pit_shares=allow_non_pit_shares,
        )
        splits_by_idx, divs_by_idx = _load_merged_splits_and_dividends(
            screener, factors_path, equity_ids, equity_idx_map, as_of_by_pos
        )
        fx_cache: dict[tuple[str, str, int], float] = {}

        def _fx_cb(src_ccy: str, dst_ccy: str, ts_ns: int) -> float:
            return _lookup_local_fx_rate(screener.market, src_ccy, dst_ccy, ts_ns, fx_cache)

        for pos, idx in enumerate(equity_idx_map):
            rec = records[idx]
            iid = rec["instrumentId"]
            cutoff_pos = as_of_by_pos[pos]
            tz_name = market_timezone(venues_by_pos[pos])
            win_src = winner_source_by_idx.get(idx, "")
            is_adr_guarded = (iid, win_src) in adr_guards
            trade_ccy = _trade_currency(rec)
            rep_ccy = currency_by_idx.get(idx, trade_ccy)
            fx_rate = (
                _fx_cb(rep_ccy, trade_ccy, cutoff_pos)
                if (rep_ccy and trade_ccy and rep_ccy != trade_ccy)
                else 1.0
            )
            px = float(raw_close_1d[idx]) if idx < len(raw_close_1d) else math.nan
            shares_cadence = (
                None
                if (allow_non_pit_shares and shares_mode_by_idx.get(idx) == "none")
                else cadence_by_idx.get(idx, "quarterly")
            )
            res = compute_dynamic_valuations(
                cutoff_ns=cutoff_pos,
                raw_close=px,
                shares_rows=shares_by_idx.get(idx, []),
                split_events=splits_by_idx.get(idx, []),
                cash_dividends=divs_by_idx.get(idx, []),
                stored_metrics=stored_by_idx.get(idx, {}),
                fx_rep_to_trade=fx_rate,
                trade_currency=trade_ccy,
                fx_lookup=_fx_cb,
                adr_guard=is_adr_guarded,
                tz_name=tz_name,
                reporting_cadence=shares_cadence,
            )
            for dm in req_dynamic:
                out[dm][idx] = res.values[dm]

    if req_raw:
        _load_raw_metrics_fallback(
            screener.market, records, equity_idx_map, as_of_by_pos, req_raw, pit_mode, out
        )

    if cache_key is not None:
        with screener._cache_lock:
            if len(screener._fin_cache) >= 8:
                screener._fin_cache.pop(next(iter(screener._fin_cache)))
            screener._fin_cache[cache_key] = out
    return out


__all__ = [
    "ADR_VALUATION_BLANKED_METRICS",
    "ANNUAL_STALE_KNOWN_NS",
    "ANNUAL_STALE_PERIOD_NS",
    "CashDividendEvent",
    "DIVIDEND_LOOKBACK_NS",
    "DYNAMIC_DEPENDENCIES",
    "DYNAMIC_VALUATION_METRICS",
    "DYNAMIC_VALUATION_SET",
    "LIVE_QUOTE_ONLY_FIELDS",
    "METRIC_CATALOG",
    "METRIC_SPECS",
    "QUARTERLY_STALE_KNOWN_NS",
    "QUARTERLY_STALE_PERIOD_NS",
    "STANDARD_FINANCIAL_METRICS",
    "STANDARD_FINANCIAL_SET",
    "STANDARD_STORED_METRICS",
    "STANDARD_STORED_SET",
    "ShareObservation",
    "SplitEvent",
    "ValuationResult",
    "compute_dynamic_valuations",
    "effective_pit_shares",
    "evaluate_screener_fundamentals",
    "is_stale",
    "trailing_split_adjusted_dividends",
]
