"""Watchlists live metrics computation, multi-source overlay, and background perf-fill scheduling."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np

from ..common import MarketError, default_session_scope_for
from ..routing import in_worker
from ..sources.precious import canonical_precious_code, precious_price_decimals
from ..store import SeriesKey
from .common import _opt_float, _to_yahoo_symbol, adjusted_daily_closes, compute_adjusted_metrics
from .equities_tw import apply_tw_mis_quote
from .watchlist_enrichment import _compute_period_returns, _yahoo_raw

__all__ = ["WatchlistMetricsService", "_compute_period_returns", "_yahoo_raw"]


class WatchlistMetricsService:
    """Explicit service for ``watchlist_metrics()`` orchestrating live overlays and cold-start enrichment."""

    def __init__(self, board: Any) -> None:
        self.board = board

    async def watchlist_metrics(self, value: dict[str, Any], workspace_id: str | None = None) -> dict[str, Any]:
        """Compute Overview/Performance/Fundamentals metrics with live quote overlay and cold-start enrichment."""
        inst_ids = [str(x) for x in (value.get("instrumentIds") or []) if x][:1000]
        raw_visible = value.get("visibleIds")
        visible_ids = (
            [str(x) for x in raw_visible if x][:60]
            if isinstance(raw_visible, list)
            else inst_ids[:30]
        )
        visible_set = set(visible_ids)
        view_mode = str(value.get("view") or "overview")
        start_fill = bool(value.get("startFill", False))
        if not inst_ids:
            return {"metrics": {}, "performanceFill": None}

        recs_by_id, local_base, missing_1y = await in_worker(self._load_records_and_local_bars, inst_ids)
        targets = self._classify_targets(recs_by_id, visible_set)
        need_1y_recs = [recs_by_id[iid] for iid in missing_1y if iid in recs_by_id]
        prefetch_1y = need_1y_recs if (need_1y_recs and len(need_1y_recs) <= 30) else []
        live_tc, live_tc_min, live_tw_mis = await self._prefetch_live_sources(targets, need_1y_recs=prefetch_1y)
        metrics = await in_worker(
            self._overlay_metrics_batch,
            inst_ids,
            recs_by_id,
            local_base,
            targets["precious"],
            live_tc,
            live_tc_min,
            live_tw_mis,
        )
        still_missing_1y = await self._enrich_and_merge_caches(
            inst_ids, recs_by_id, metrics, missing_1y, view_mode, prefetched_1y=bool(prefetch_1y)
        )
        perf_fill = (
            await self._schedule_perf_fill(inst_ids, still_missing_1y, workspace_id, start_fill)
            if (view_mode == "perf" and still_missing_1y)
            else None
        )
        return {"metrics": metrics, "performanceFill": perf_fill}

    def _load_records_and_local_bars(
        self, inst_ids: list[str]
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], list[str]]:
        b = self.board
        ident = b.market.identity
        recs_by_id: dict[str, dict[str, Any]] = {}
        local_base: dict[str, dict[str, Any]] = {}
        missing_1y: list[str] = []
        for iid in inst_ids:
            rec = ident.record(iid)
            if not rec:
                continue
            recs_by_id[iid] = rec
            is_crypto = rec.get("identityVersion") == 1
            d_key = SeriesKey(iid, "ohlcv", "last", default_session_scope_for(rec), "1d")
            cols = b.market.store.last_rows(d_key, None, 370 if is_crypto else 260)
            item: dict[str, Any] = {"closed": b._is_market_closed(rec)}
            bar_count = 0
            if cols and len(cols.get("close", ())):
                closes = np.asarray(cols["close"], dtype=np.float64)
                finite_mask = np.isfinite(closes) & (closes > 0)
                if finite_mask.any():
                    bar_count = int(finite_mask.sum())
                    adj_closes = adjusted_daily_closes(b.market.actions, rec, d_key, cols)
                    m = compute_adjusted_metrics(
                        closes, np.asarray(cols["time"], dtype=np.int64), adj_closes=adj_closes, is_crypto=is_crypto
                    )
                    item.update(m)
                    last_px = m.get("last")
                    if "turnover" in cols and len(cols["turnover"]) and np.isfinite(cols["turnover"][-1]):
                        item["turnover"] = float(cols["turnover"][-1])
                    elif "volume" in cols and len(cols["volume"]) and np.isfinite(cols["volume"][-1]) and last_px is not None:
                        item["turnover"] = float(cols["volume"][-1]) * float(last_px)
                    if "volume" in cols and len(cols["volume"]) and np.isfinite(cols["volume"][-1]):
                        item["volume"] = float(cols["volume"][-1])
            local_base[iid] = item
            if bar_count < (340 if is_crypto else 200):
                missing_1y.append(iid)
        return recs_by_id, local_base, missing_1y

    def _classify_targets(self, recs_by_id: dict[str, dict[str, Any]], visible_set: set[str]) -> dict[str, Any]:
        b = self.board
        y_syms: list[str] = []
        tc_pairs: list[tuple[str, str]] = []
        tc_min_pairs: list[tuple[str, str]] = []
        tw_visible_syms: list[str] = []
        crypto_pairs: list[tuple[str, str]] = []
        crypto_venues_needed: set[tuple[str, str]] = set()
        precious_codes: set[str] = set()
        flags = {"crypto": False, "us": False, "cn": False, "hk": False, "tw": False}
        for iid, rec in recs_by_id.items():
            v, sym = str(rec.get("venueId") or ""), str(rec.get("symbol") or "")
            is_visible = iid in visible_set
            if rec.get("identityVersion") == 1:
                flags["crypto"] = True
                mt = "swap" if rec.get("marketType") == "swap" else "spot"
                if v and sym:
                    if is_visible:
                        crypto_pairs.append((v, sym))
                    if not b._crypto_snapshots.get((v, mt)):
                        crypto_venues_needed.add((v, mt))
            elif v.upper() == "FX" and (p_code := canonical_precious_code(sym)):
                precious_codes.add(p_code)
            else:
                if v == "US":
                    flags["us"] = True
                    if is_visible and (ys := _to_yahoo_symbol(sym, v)):
                        y_syms.append(ys)
                elif v in ("CN", "HK"):
                    flags[v.lower()] = True
                    tc_pairs.append((v, sym))
                    if is_visible:
                        tc_min_pairs.append((v, sym))
                elif v == "TW":
                    flags["tw"] = True
                    if is_visible:
                        tw_visible_syms.append(sym)
                        if (ys := _to_yahoo_symbol(sym, v)):
                            y_syms.append(ys)
                elif is_visible and (ys := _to_yahoo_symbol(sym, v)):
                    y_syms.append(ys)
        return {
            "y_syms": y_syms, "tc_pairs": tc_pairs, "tc_min_pairs": tc_min_pairs,
            "tw_visible_syms": tw_visible_syms, "crypto_pairs": crypto_pairs,
            "crypto_venues": crypto_venues_needed, "precious": precious_codes, "flags": flags,
        }

    async def _prefetch_live_sources(
        self, targets: dict[str, Any], *, need_1y_recs: list[dict[str, Any]] | tuple[dict[str, Any], ...] = ()
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        b = self.board
        flags = targets["flags"]
        tasks: list[Any] = []
        if targets["y_syms"]:
            tasks.append(b._fetch_yahoo_spark(targets["y_syms"][:60], wait=True, timeout=4.0))
        if flags["crypto"]:
            tasks.append(b._fetch_coingecko_bundle(wait=True, timeout=4.0))
            if targets["crypto_pairs"]:
                tasks.append(b._fetch_crypto_sparklines(targets["crypto_pairs"][:16], timeout=4.0))
            for cv, cmt in list(targets["crypto_venues"])[:3]:
                tasks.append(b.refresh_crypto_snapshot_if_stale(cv, cmt, wait=True, timeout=4.5))
        for pcode in targets["precious"]:
            tasks.append(b._fetch_precious_bbo(pcode))
            tasks.append(b._fetch_precious_context(pcode))
        if flags["us"] and not b._us_all_snapshot:
            tasks.append(b.refresh_us_top_if_stale(wait=True, timeout=4.0))
        if flags["cn"] and not b._cn_all_snapshot:
            tasks.append(b.refresh_cn_all_if_stale(wait=True, timeout=5.0))
        if flags["hk"] and not b._hk_snapshot.get("rows"):
            tasks.append(b.refresh_hk_snapshot_if_stale(wait=True, timeout=5.0))
        if flags["tw"] and not (b._tw_eod_snapshot.get("rows") or b._tw_snapshot.get("rows")):
            tasks.append(b.refresh_tw_screener_snapshot_if_stale(wait=True, timeout=6.0))
        if need_1y_recs:
            tasks.append(b._fetch_watchlist_1y_cache(list(need_1y_recs)))

        tc_idx: int | None = None
        tc_min_idx: int | None = None
        tw_mis_idx: int | None = None
        if targets["tc_pairs"]:
            tc_idx = len(tasks)
            tasks.append(b._fetch_tencent_batch(targets["tc_pairs"][:60]))
        if targets["tc_min_pairs"]:
            tc_min_idx = len(tasks)
            tasks.append(b._fetch_tencent_minute_batch(targets["tc_min_pairs"], max_items=40))
        if targets["tw_visible_syms"]:
            tw_mis_idx = len(tasks)
            tasks.append(b._tw.fetch_mis_quotes_safe(targets["tw_visible_syms"][:50]))

        live_tc: dict[str, dict[str, Any]] = {}
        live_tc_min: dict[str, dict[str, Any]] = {}
        live_tw_mis: dict[str, dict[str, Any]] = {}
        if tasks:
            res = await asyncio.gather(*tasks, return_exceptions=True)
            if tc_idx is not None and isinstance(res[tc_idx], dict):
                live_tc = res[tc_idx]
            if tc_min_idx is not None and isinstance(res[tc_min_idx], dict):
                live_tc_min = res[tc_min_idx]
            if tw_mis_idx is not None and isinstance(res[tw_mis_idx], dict):
                live_tw_mis = res[tw_mis_idx]
        return live_tc, live_tc_min, live_tw_mis

    def _overlay_metrics_batch(
        self,
        inst_ids: list[str],
        recs_by_id: dict[str, dict[str, Any]],
        local_base: dict[str, dict[str, Any]],
        precious_codes: set[str],
        live_tc: dict[str, dict[str, Any]],
        live_tc_min: dict[str, dict[str, Any]] | None = None,
        live_tw_mis: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        b = self.board
        cg = b._coingecko_source()
        tw_rows = b._tw_eod_snapshot.get("rows") or b._tw_snapshot.get("rows") or []
        lookups = {
            "cg": (cg._markets_cache or {}).get("bySymbol") or {} if cg is not None else {},
            "us": {str(r.get("code") or "").upper(): r for r in (b._us_all_snapshot or b._us_top_snapshot)},
            "cn": {str(r.get("code") or "").upper(): r for r in (b._cn_all_snapshot or b._cn_csi300_snapshot)},
            "hk": {str(r.get("code") or "").upper(): r for r in (b._hk_snapshot.get("rows") or [])},
            "tw": {str(r.get("code") or r.get("symbol") or "").upper(): r for r in tw_rows},
            "cr": {str(r.get("symbol") or ""): r for rows in b._crypto_snapshots.values() for r in rows},
            "tc": live_tc,
            "tc_min": live_tc_min or {},
            "tw_mis": live_tw_mis or {},
            "precious": precious_codes,
        }
        mc_docs = b.market.research.documents["market_cap"]
        metrics: dict[str, dict[str, Any]] = {}
        for iid in inst_ids:
            rec = recs_by_id.get(iid)
            if not rec:
                continue
            is_crypto = rec.get("identityVersion") == 1
            item = dict(local_base.get(iid) or {"closed": b._is_market_closed(rec)})
            self._overlay_live_item(item, rec, is_crypto, lookups)
            if not item.get("intradaySpark"):
                self._overlay_local_intraday_spark(iid, rec, is_crypto, item)
            self._overlay_local_research(iid, item, mc_docs)
            metrics[iid] = item
        return metrics

    def _overlay_local_intraday_spark(
        self, iid: str, rec: dict[str, Any], is_crypto: bool, item: dict[str, Any]
    ) -> None:
        store = self.board.market.store
        session_scope = default_session_scope_for(rec)
        for tf in ("1m", "5m", "15m"):
            cols = store.last_rows(SeriesKey(iid, "ohlcv", "last", session_scope, tf), None, 1500)
            if cols and len(cols.get("time", ())):
                clipped, _fresh = self.board._detail._clip_intraday_columns(rec, cols)
                if len(clipped) >= 2:
                    closes = [p["c"] for p in clipped]
                    if len(closes) > 80:
                        step = max(1, len(closes) // 64)
                        sp = [closes[i] for i in range(0, len(closes), step)]
                        if sp[-1] != closes[-1]:
                            sp.append(closes[-1])
                    else:
                        sp = closes
                    item["intradaySpark"] = sp
                    item["spark"] = sp
                    break

    def _overlay_live_item(
        self, item: dict[str, Any], rec: dict[str, Any], is_crypto: bool, lookups: dict[str, Any]
    ) -> None:
        b = self.board
        sym, v = str(rec.get("symbol") or ""), str(rec.get("venueId") or "")
        sym_u = sym.upper()
        snap_row = (
            lookups["us"].get(sym_u) if v == "US"
            else lookups["cn"].get(sym_u) if v == "CN"
            else lookups["hk"].get(sym_u) if v == "HK"
            else lookups["tw"].get(sym_u) if v == "TW"
            else lookups["cr"].get(f"{v}:{sym}") if is_crypto
            else None
        )
        if snap_row:
            for src_k, dst_k in (
                ("last", "last"), ("prev", "prev"), ("pct", "pct"), ("volume", "volume"),
                ("turnover", "turnover"), ("turnPct", "turnPct"), ("volRatio", "volRatio"),
                ("pe", "pe"), ("pb", "pb"), ("dy", "dy"), ("cap", "cap"), ("marketCap", "cap"),
            ):
                val = snap_row.get(src_k)
                if val is not None and item.get(dst_k) is None:
                    item[dst_k] = val

        ys = _to_yahoo_symbol(sym, v)
        if ys and ys in b._live_spark:
            sp = b._live_spark[ys]
            for fk in ("last", "prev", "pct"):
                if sp.get(fk) is not None:
                    item[fk] = sp[fk]
            if sp.get("spark"):
                item["intradaySpark"] = sp.get("intradaySpark") or sp["spark"]
                item["spark"] = item["intradaySpark"]
            if sp.get("volume") is not None and item.get("volume") is None:
                item["volume"] = sp["volume"]
                if item.get("turnover") is None and item.get("last") is not None:
                    item["turnover"] = float(sp["volume"]) * float(item["last"])

        if v == "TW" and sym_u in lookups["tw_mis"]:
            mis_q = lookups["tw_mis"][sym_u]
            meta = b._tw_company_meta.get(sym_u) or {}
            apply_tw_mis_quote(item, mis_q, issued_shares=meta.get("issuedShares"))

        if sym in lookups["tc"]:
            tc = lookups["tc"][sym]
            if tc.get("last") is not None:
                item["last"] = tc["last"]
            if tc.get("prevClose") is not None:
                item["prev"] = tc["prevClose"]
            tc_pct = tc.get("changePct") if tc.get("changePct") is not None else tc.get("changePercent")
            if tc_pct is not None:
                item["pct"] = tc_pct
            for fk in ("volume", "turnover"):
                if tc.get(fk) is not None and item.get(fk) is None:
                    item[fk] = tc[fk]

        if sym in lookups["tc_min"]:
            tc_m = lookups["tc_min"][sym]
            if tc_m.get("spark"):
                item["intradaySpark"] = tc_m["spark"]
                item["spark"] = tc_m["spark"]
            if item.get("prev") is None and tc_m.get("prev") is not None:
                item["prev"] = tc_m["prev"]
            if item.get("last") is None and tc_m.get("last") is not None:
                item["last"] = tc_m["last"]
            if item.get("pct") is None and tc_m.get("pct") is not None:
                item["pct"] = tc_m["pct"]

        p_code = canonical_precious_code(sym) if v.upper() == "FX" else None
        if p_code and p_code in lookups["precious"]:
            self._overlay_precious_metric(item, p_code)
        if is_crypto:
            self._overlay_crypto_metric(item, rec, v, sym, lookups["cg"])

    def _overlay_precious_metric(self, item: dict[str, Any], sym_u: str) -> None:
        item["dp"] = precious_price_decimals(sym_u)
        pq = self.board._precious_quotes.get(sym_u)
        pctx = self.board._precious_context.get(sym_u) or {}
        if pq and pq.get("last") is not None:
            item["last"] = pq["last"]
        if pctx.get("prev") is not None:
            item["prev"] = pctx["prev"]
            if item.get("last") is not None and float(pctx["prev"]) > 0:
                item["pct"] = round((float(item["last"]) / float(pctx["prev"]) - 1.0) * 100.0, 2)
        if pctx.get("spark"):
            sp_pts = list(pctx["spark"])
            if item.get("last") is not None and (not sp_pts or sp_pts[-1] != item["last"]):
                sp_pts.append(item["last"])
            item["intradaySpark"] = sp_pts[-60:]
            item["spark"] = item["intradaySpark"]

    def _overlay_crypto_metric(
        self, item: dict[str, Any], rec: dict[str, Any], v: str, sym: str, cg_by_sym: dict[str, Any]
    ) -> None:
        sp_c = self.board._crypto_sparks.get(f"{v}:{sym}")
        if sp_c and sp_c.get("spark"):
            item["intradaySpark"] = sp_c.get("intradaySpark") or sp_c["spark"]
            item["spark"] = item["intradaySpark"]
            if item.get("last") is None and sp_c.get("last") is not None:
                item["last"] = sp_c["last"]
            if item.get("prev") is None and sp_c.get("prev") is not None:
                item["prev"] = sp_c["prev"]
                if item.get("pct") is None and item.get("last") is not None and sp_c["prev"] > 0:
                    item["pct"] = round((float(item["last"]) / float(sp_c["prev"]) - 1.0) * 100.0, 2)
        cg_coin = cg_by_sym.get(str(rec.get("base") or sym.split("/", 1)[0]).upper())
        if not cg_coin:
            return
        if cg_coin.get("marketCap") is not None:
            item["cap"] = cg_coin["marketCap"]
        if cg_coin.get("fdv") is not None:
            item["fdv"] = cg_coin["fdv"]
        if cg_coin.get("volume24h") is not None and item.get("turnover") is None:
            item["turnover"] = cg_coin["volume24h"]
        if cg_coin.get("price") is not None and item.get("last") is None:
            item["last"] = cg_coin["price"]
        if cg_coin.get("change24h") is not None and item.get("pct") is None:
            item["pct"] = round(float(cg_coin["change24h"]), 2)

    def _overlay_local_research(self, iid: str, item: dict[str, Any], mc_docs: Any) -> None:
        mc_doc = mc_docs.read(iid)
        if mc_doc and mc_doc.get("rows") and item.get("cap") is None:
            item["cap"] = _opt_float(mc_doc["rows"][-1].get("value"))
        fin_doc = self.board.market.research.stored(iid, "financials", pit_mode="statutory_lag")
        if not (fin_doc and fin_doc.get("rows")):
            return
        latest_fin: dict[str, tuple[int, int, float]] = {}
        for r in fin_doc["rows"]:
            raw_met = str(r.get("metric") or "").strip().lower()
            if r.get("scope") == "raw" or raw_met.startswith("raw:"):
                continue
            met = raw_met.rsplit(":", 1)[-1] if ":" in raw_met else raw_met
            fv = _opt_float(r.get("value"))
            if fv is None:
                continue
            try:
                pe_ns = int(r.get("periodEnd") or r.get("knownAt") or 0)
            except (ValueError, TypeError):
                continue
            target_k = (
                "pe" if met in ("pe", "pe_ttm")
                else "pb" if met in ("pb", "pb_mrq")
                else "roe" if met in ("roe_ttm", "roe", "return_on_equity", "returnonequity", "roejq", "roe_avg")
                else "cap" if met in ("market_cap", "cap")
                else None
            )
            if not target_k:
                continue
            is_std = r.get("scope") == "standard" or met in ("roe_ttm", "pe_ttm", "pb_mrq", "market_cap")
            prio = 1 if is_std else 0
            if target_k == "roe" and (r.get("scope") == "standard" or r.get("unit") == "ratio" or met == "roe_ttm"):
                fv = round(fv * 100.0, 2)
            prev = latest_fin.get(target_k)
            if prev is None or (prio, pe_ns) >= (prev[0], prev[1]):
                latest_fin[target_k] = (prio, pe_ns, fv)
        for k_fin, (_prio, _t, fv) in latest_fin.items():
            if k_fin == "cap" and item.get("cap") is not None:
                continue
            item[k_fin] = fv

    async def _enrich_and_merge_caches(
        self,
        inst_ids: list[str],
        recs_by_id: dict[str, dict[str, Any]],
        metrics: dict[str, dict[str, Any]],
        missing_1y: list[str],
        view_mode: str,
        *,
        prefetched_1y: bool = False,
    ) -> list[str]:
        b = self.board
        need_1y_recs = [recs_by_id[iid] for iid in missing_1y if iid in recs_by_id]
        need_fund_recs = [
            recs_by_id[iid] for iid in inst_ids
            if iid in recs_by_id
            and recs_by_id[iid].get("identityVersion") != 1
            and recs_by_id[iid].get("assetClass") == "equity"
            and any(metrics.get(iid, {}).get(k) is None for k in ("pe", "pb", "roe", "cap"))
        ]
        enrich_tasks: list[Any] = []
        if not prefetched_1y and need_1y_recs and len(need_1y_recs) <= 30:
            enrich_tasks.append(b._fetch_watchlist_1y_cache(need_1y_recs))
        if need_fund_recs and len(need_fund_recs) <= 25 and view_mode in ("fund", "overview"):
            enrich_tasks.append(b._fetch_watchlist_fundamentals_cache(need_fund_recs))
        if enrich_tasks:
            await asyncio.gather(*enrich_tasks, return_exceptions=True)

        still_missing_1y: list[str] = []
        for iid in inst_ids:
            item = metrics.get(iid)
            if item is None:
                continue
            c1y = b._wl_1y_cache.get(iid)
            if c1y:
                for k in ("p5", "p1m", "p3m", "ytd", "p1y", "last", "prev", "pct", "volume", "turnover"):
                    if item.get(k) is None and c1y.get(k) is not None:
                        item[k] = c1y[k]
                if not item.get("dailySpark") and c1y.get("dailySpark"):
                    item["dailySpark"] = c1y["dailySpark"]
            cfund = b._wl_fund_cache.get(iid)
            if cfund:
                for k in ("pe", "pb", "dy", "roe", "cap", "volume"):
                    if item.get(k) is None and cfund.get(k) is not None:
                        item[k] = cfund[k]
                if item.get("turnover") is None and item.get("volume") is not None and item.get("last") is not None:
                    item["turnover"] = float(item["volume"]) * float(item["last"])
            if iid in missing_1y and item.get("p1m") is None and item.get("p5") is None:
                still_missing_1y.append(iid)
        return still_missing_1y

    async def _schedule_perf_fill(
        self, inst_ids: list[str], still_missing_1y: list[str], workspace_id: str | None, start_fill: bool
    ) -> dict[str, Any]:
        b = self.board
        est_sec = round(len(still_missing_1y) * 0.45, 1)
        fill_key = f"{workspace_id or 'global'}:{','.join(sorted(still_missing_1y)[:20])}:{len(still_missing_1y)}"
        existing_jid = b._perf_fill_jobs.get(fill_key)
        existing_job = b.market.jobs.jobs.get(existing_jid) if existing_jid else None
        if existing_job is not None and existing_job.record.get("state") in ("queued", "running"):
            items_list = existing_job.record.get("items") or []
            done_cnt = sum(1 for it in items_list if it.get("state") in ("completed", "done", "skipped"))
            return {
                "state": "running", "jobId": existing_jid, "missing": len(still_missing_1y),
                "total": len(inst_ids), "done": done_cnt, "estimatedSeconds": est_sec,
            }
        if est_sec <= 60.0 or start_fill:
            start_day = (datetime.now(UTC) - timedelta(days=380)).strftime("%Y-%m-%d")
            end_day = datetime.now(UTC).strftime("%Y-%m-%d")
            try:
                req = {
                    "targets": [{"instrument": {"instrumentId": iid}} for iid in still_missing_1y],
                    "kinds": [{"kind": "bars", "timeframe": "1d"}],
                    "start": start_day, "end": end_day,
                }
                job = await b.market.jobs.create(req, b.market.jobs.key(req), workspace_id=workspace_id)
                b.market.jobs.start(job)
                b._perf_fill_jobs[fill_key] = job.id
                return {
                    "state": "running", "jobId": job.id, "missing": len(still_missing_1y),
                    "total": len(inst_ids), "done": 0, "estimatedSeconds": est_sec,
                }
            except (MarketError, ValueError, RuntimeError):
                pass
        return {"state": "prompt", "missing": len(still_missing_1y), "total": len(inst_ids), "estimatedSeconds": est_sec}
