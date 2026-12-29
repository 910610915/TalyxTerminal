"""Unified Market Board overview orchestrator for A-shares, US, HK, and Crypto."""

from __future__ import annotations

import asyncio
from typing import Any

import numpy as np
from talyx_sdk.i18n import t

from ..common import DAY_NS, iso_of_ns, now_ns
from ..routing import in_worker
from ..screener import OFFICIAL_PRESETS
from ..sp500_constituents import SP500_DUAL_CLASS_PRIMARY, sp500_gics_sector
from ..store import SeriesKey
from .common import (
    _build_map_groups,
    _opt_float,
    _to_yahoo_symbol,
    compute_breadth_buckets,
    filter_liquid_hk_movers,
    filter_liquid_tw_movers,
    filter_liquid_us_movers,
    overlay_tencent_with_spark_guard,
    x_val,
)
from .crypto_rules import build_crypto_map_groups, clean_crypto_rows
from .equities_us import _build_us_sp500_map_groups


class BoardOverviewService:
    """Composes market-specific snapshots, benchmarks, treemaps, breadth, movers, and extras for ``overview()``."""

    def __init__(self, board: Any) -> None:
        self.board = board

    async def overview(self, value: dict[str, Any], workspace_id: str | None) -> dict[str, Any]:
        b = self.board
        market = str(value.get("market") or "a-shares")
        force = bool(value.get("force", False))
        crypto_venue, crypto_mtype = (
            b._crypto.resolve_scope(str(value.get("scope") or ""), str(value.get("venue") or ""))
            if market == "crypto"
            else ("", "spot")
        )
        bench_defs = await in_worker(b.get_benchmarks, market, workspace_id)
        live_tc, live_tc_min, live_tw_mis, cg_bundle = await self._refresh_overview_sources(
            market, bench_defs, crypto_venue, crypto_mtype, force=force
        )
        perp_all_data: dict[str, Any] | None = None
        if market == "crypto" and crypto_venue == "all" and crypto_mtype == "swap":
            # _refresh_overview_sources already refreshed perp:all when force=True; avoid double full-exchange fetch!
            perp_all_data = await b._crypto.perp_all_overview(force=False)
        elif market == "crypto" and crypto_mtype == "swap" and crypto_venue != "all":
            await b._crypto.refresh_active_ls_ratios(crypto_venue, wait=False, force=False)
        return await in_worker(
            self._build_overview_payload,
            market,
            workspace_id,
            bench_defs,
            live_tc,
            live_tc_min,
            live_tw_mis,
            cg_bundle,
            crypto_venue,
            crypto_mtype,
            perp_all_data,
        )

    async def _refresh_overview_sources(
        self,
        market: str,
        bench_defs: list[dict[str, Any]],
        crypto_venue: str,
        crypto_mtype: str,
        *,
        force: bool,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, Any]]:
        b = self.board
        live_tc: dict[str, dict[str, Any]] = {}
        live_tc_min: dict[str, dict[str, Any]] = {}
        live_tw_mis: dict[str, dict[str, Any]] = {}
        cg_bundle: dict[str, Any] = {"bySymbol": {}, "categories": [], "global": None, "attribution": None}
        if market == "a-shares":
            y_syms = [ys for x in bench_defs if (ys := _to_yahoo_symbol(x["symbol"], "CN"))]
            tasks: list[Any] = [
                b.refresh_cn_boards_if_stale(wait=(not b._cn_industries or force), force=force, timeout=6.0),
                b.refresh_cn_pools_if_stale(wait=(not b.market.screener._pool_snapshots.get("limit_up") or force), force=force, timeout=6.0),
                b.refresh_cn_csi300_if_stale(wait=(not b._cn_csi300_snapshot or force), force=force, timeout=6.0),
                b.refresh_cn_margin_if_stale(wait=False, force=force),
                b.refresh_cn_all_if_stale(wait=False, force=force),
            ]
            if y_syms:
                tasks.append(b._fetch_yahoo_spark(y_syms, force=force, wait=True, timeout=4.0))
            await asyncio.gather(*tasks, return_exceptions=True)
            cn_pairs = [("CN", x["symbol"]) for x in bench_defs]
            live_tc, live_tc_min = await asyncio.gather(
                b._fetch_tencent_batch(cn_pairs),
                b._fetch_tencent_minute_batch(cn_pairs, force=force),
            )
        elif market == "us":
            y_syms = [ys for x in bench_defs if (ys := _to_yahoo_symbol(x["symbol"], "US"))]
            has_us_earn = await in_worker(lambda: bool(b.market.intel.store.query(kinds=["earnings"], limit=1)))
            tasks = [
                b.refresh_us_top_if_stale(
                    wait=(not b._us_top_snapshot or force),
                    force=force,
                    timeout=12.0 if (not b._us_top_snapshot or force) else 4.5,
                ),
                b._await_bounded(
                    asyncio.create_task(b.market.intel.refresh_calendar_if_stale(wait=(not has_us_earn or force), force=force)),
                    3.5,
                ),
                b.refresh_us_breadth_if_stale(wait=False, force=force),
            ]
            if y_syms:
                tasks.append(b._fetch_yahoo_spark(y_syms, force=force, wait=True, timeout=3.5))
            await asyncio.gather(*tasks, return_exceptions=True)
        elif market == "hk":
            y_syms = [ys for x in bench_defs if (ys := _to_yahoo_symbol(x["symbol"], "HK"))]
            tasks = [b.refresh_hk_snapshot_if_stale(wait=(not b._hk_snapshot["rows"] or force), force=force, timeout=8.0)]
            if y_syms:
                tasks.append(b._fetch_yahoo_spark(y_syms, force=force, wait=True, timeout=4.0))
            await asyncio.gather(*tasks, return_exceptions=True)
            hk_pairs = [("HK", x["symbol"]) for x in bench_defs]
            live_tc, live_tc_min = await asyncio.gather(
                b._fetch_tencent_batch(hk_pairs),
                b._fetch_tencent_minute_batch(hk_pairs, force=force),
            )
        elif market == "tw":
            y_syms = [ys for x in bench_defs if (ys := _to_yahoo_symbol(x["symbol"], "TW"))]
            tw_syms = [str(x["symbol"]) for x in bench_defs if x.get("symbol")]
            tasks = [
                b.refresh_tw_snapshot_if_stale(wait=(not b._tw_snapshot["rows"] or force), force=force, timeout=15.0),
                b.refresh_tw_institutional_if_stale(wait=(b._tw_insti_flow is None or force), force=force, timeout=6.0),
            ]
            if y_syms:
                tasks.append(b._fetch_yahoo_spark(y_syms, force=force, wait=True, timeout=4.0))
            mis_idx: int | None = None
            if tw_syms:
                mis_idx = len(tasks)
                tasks.append(b._tw.fetch_mis_quotes_safe(tw_syms))
            res = await asyncio.gather(*tasks, return_exceptions=True)
            if mis_idx is not None:
                mis_val = res[mis_idx]
                if isinstance(mis_val, dict):
                    live_tw_mis = mis_val
        elif market == "crypto":
            spark_pairs = [(s.partition(":")[0], s.partition(":")[2]) for x in bench_defs if ":" in str(x.get("symbol") or "") for s in (str(x["symbol"]),)]
            await asyncio.gather(
                b.refresh_crypto_snapshot_if_stale(
                    crypto_venue, crypto_mtype,
                    wait=(not b._crypto_snapshots.get((crypto_venue, crypto_mtype)) or force),
                    force=force, timeout=7.0,
                ),
                b._fetch_coingecko_bundle(force=force, wait=True, timeout=5.0),
                b._fetch_crypto_sparklines(spark_pairs, force=force, timeout=4.5),
                b._ensure_crypto_news(force=force),
                return_exceptions=True,
            )
            cg = b._coingecko_source()
            if cg is not None:
                cg_bundle = {
                    "bySymbol": (cg._markets_cache or {}).get("bySymbol") or {},
                    "categories": (cg._categories_cache or {}).get("categories") or [],
                    "global": cg._global_cache,
                    "attribution": getattr(cg, "descriptor", {}).get("attribution") or "Data provided by CoinGecko",
                }
        return live_tc, live_tc_min, live_tw_mis, cg_bundle

    def _build_overview_payload(
        self,
        market: str,
        workspace_id: str | None,
        bench_defs: list[dict[str, Any]],
        live_tc: dict[str, dict[str, Any]],
        live_tc_min: dict[str, dict[str, Any]],
        live_tw_mis: dict[str, dict[str, Any]],
        cg_bundle: dict[str, Any],
        crypto_venue: str,
        crypto_mtype: str,
        perp_all_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        b = self.board
        benchmarks = self._build_benchmarks(
            market, bench_defs, live_tc, live_tc_min, live_tw_mis, crypto_venue, crypto_mtype
        )
        items, mover_pool, map_groups, cap_map_groups, oi_map_groups, pcts, total_to = self._build_market_items(
            market, bench_defs, cg_bundle, crypto_venue, crypto_mtype
        )
        breadth = compute_breadth_buckets(pcts, ten_pct_limits=(market in ("a-shares", "tw")))
        breadth["turnover"] = total_to if (total_to is not None and total_to > 0) else None
        extra, errors = self._build_market_extra(
            market,
            items,
            cap_map_groups,
            oi_map_groups,
            cg_bundle,
            crypto_venue,
            crypto_mtype,
            perp_all_data=perp_all_data,
        )
        available_lists = self._build_available_lists(market, workspace_id, crypto_mtype=crypto_mtype)

        with_px = [it for it in mover_pool if it.get("last") is not None]
        gainers = sorted([x for x in with_px if (x.get("pct") or 0.0) > 0], key=lambda x: -(x.get("pct") or -9999))[:12]
        losers = sorted([x for x in with_px if (x.get("pct") or 0.0) < 0], key=lambda x: (x.get("pct") or 9999))[:12]
        active = sorted(with_px, key=lambda x: -(x.get("turnover") or 0.0))[:12]

        return {
            "market": market,
            "marketOpen": b._market_is_open(market),
            "refreshedAt": iso_of_ns(now_ns()),
            "errors": errors,
            "benchmarks": benchmarks,
            "breadth": breadth,
            "mapGroups": map_groups,
            "movers": {"gainers": gainers, "losers": losers, "active": active},
            "availableLists": available_lists,
            **extra,
        }

    def _build_benchmarks(
        self,
        market: str,
        bench_defs: list[dict[str, Any]],
        live_tc: dict[str, dict[str, Any]],
        live_tc_min: dict[str, dict[str, Any]],
        live_tw_mis: dict[str, dict[str, Any]],
        crypto_venue: str,
        crypto_mtype: str,
    ) -> list[dict[str, Any]]:
        b = self.board
        crypto_live_by_sym: dict[str, dict[str, Any]] = {}
        if market == "crypto":
            for row_c in b._crypto_snapshots.get((crypto_venue, crypto_mtype)) or []:
                crypto_live_by_sym[row_c["symbol"]] = row_c
                if row_c.get("base"):
                    crypto_live_by_sym.setdefault(row_c["base"], row_c)
        tw_row_by_sym: dict[str, dict[str, Any]] = {}
        if market == "tw":
            for row_t in b._tw_snapshot.get("rows") or b._tw_eod_snapshot.get("rows") or []:
                tw_row_by_sym[str(row_t.get("symbol") or "").upper()] = row_t

        benchmarks: list[dict[str, Any]] = []
        default_mkt = (
            "CN" if market == "a-shares"
            else "US" if market == "us"
            else "HK" if market == "hk"
            else "TW" if market == "tw"
            else "FX"
        )
        for bd in bench_defs:
            sym = bd["symbol"]
            if ":" in sym:
                v, _, c = sym.partition(":")
                iid = b.market.identity.find_code(v, c)
            else:
                iid = b.market.identity.find_code(str(bd.get("market") or default_mkt), sym)
            rec = b.market.identity.record(iid) if iid else None
            entry_kind = (
                "spot" if market == "crypto"
                else "index" if (rec and rec.get("assetClass") == "index")
                else "equity" if (rec and rec.get("assetClass") in ("equity", "fund"))
                else str(bd.get("kind") or ("index" if market != "crypto" else "spot"))
            )
            entry = (
                {**bd, **b._local_summary(rec, industry=""), "name": bd.get("name") or rec.get("name"), "kind": entry_kind, "intraday": []}
                if rec else {
                    **bd, "instrumentId": None, "last": None, "pct": None, "prev": None,
                    "spark": [], "intradaySpark": [], "dailySpark": [], "intraday": [],
                    "kind": entry_kind, "closed": not b._market_is_open(market),
                }
            )
            ys = _to_yahoo_symbol(sym, str(bd.get("market") or ("" if market == "crypto" else default_mkt)))
            if ys and ys in b._live_spark:
                sp = b._live_spark[ys]
                for fld in ("last", "prev", "pct"):
                    if sp.get(fld) is not None:
                        entry[fld] = sp[fld]
                if sp.get("spark"):
                    entry["spark"] = sp["spark"]
                    entry["intradaySpark"] = sp.get("intradaySpark") or sp["spark"]
                if sp.get("intraday"):
                    entry["intraday"] = sp["intraday"]
            if sym in live_tc:
                overlay_tencent_with_spark_guard(entry, live_tc[sym])
            if sym in live_tc_min:
                tc_m = live_tc_min[sym]
                if tc_m.get("points"):
                    entry["intraday"] = tc_m["points"]
                if tc_m.get("spark"):
                    entry["spark"] = tc_m["spark"]
                    entry["intradaySpark"] = tc_m["spark"]
                if tc_m.get("prev") is not None and entry.get("prev") is None:
                    entry["prev"] = tc_m["prev"]
                if tc_m.get("last") is not None and entry.get("last") is None:
                    entry["last"] = tc_m["last"]
            if market == "tw":
                self._overlay_tw_benchmark(entry, sym, live_tw_mis, tw_row_by_sym)
            if market == "crypto":
                self._overlay_crypto_benchmark(entry, sym, crypto_live_by_sym)
            benchmarks.append(entry)
        return benchmarks

    def _overlay_tw_benchmark(
        self,
        entry: dict[str, Any],
        sym: str,
        live_tw_mis: dict[str, dict[str, Any]],
        tw_row_by_sym: dict[str, dict[str, Any]],
    ) -> None:
        b = self.board
        sym_u = sym.upper()
        mis_q = live_tw_mis.get(sym_u)
        if mis_q:
            overlay_tencent_with_spark_guard(entry, {
                "last": mis_q.get("last"),
                "prevClose": mis_q.get("prevClose"),
                "changePct": round(float(mis_q["changePercent"]), 2) if mis_q.get("changePercent") is not None else None,
            })
            if sym_u == "^TPEX":
                tpex_s = b._tw.record_tpex_mis_sample(mis_q)
                if not entry.get("intraday") and tpex_s.get("points"):
                    entry["intraday"] = tpex_s["points"]
                    entry["spark"] = tpex_s["spark"]
                    entry["intradaySpark"] = tpex_s["spark"]
        if entry.get("last") is None:
            idx_row = (b._tw_snapshot.get("indices") or b._tw_eod_snapshot.get("indices") or {}).get(sym_u)
            if idx_row:
                entry["last"] = idx_row.get("close")
                entry["prev"] = idx_row.get("prevClose")
                entry["pct"] = round(float(idx_row["changePercent"]), 2) if idx_row.get("changePercent") is not None else None
            elif sym_u in tw_row_by_sym:
                tr = tw_row_by_sym[sym_u]
                entry["last"] = tr.get("last")
                entry["prev"] = tr.get("prev")
                entry["pct"] = tr.get("pct")
                if not entry.get("instrumentId"):
                    entry["instrumentId"] = tr.get("instrumentId")

    def _overlay_crypto_benchmark(
        self, entry: dict[str, Any], sym: str, crypto_live_by_sym: dict[str, dict[str, Any]]
    ) -> None:
        base_k = sym.split(":", 1)[1].split("/", 1)[0].upper() if ":" in sym else sym.upper()
        tk_c = crypto_live_by_sym.get(sym) or crypto_live_by_sym.get(base_k)
        if tk_c:
            entry["last"] = tk_c["last"]
            entry["pct"] = tk_c["pct"]
            entry["prev"] = tk_c.get("prev")
            entry["turnover"] = tk_c.get("turnover")
            if not entry.get("instrumentId"):
                entry["instrumentId"] = tk_c.get("instrumentId")
        cs = self.board._crypto_sparks.get(sym)
        if cs and cs.get("spark"):
            entry["spark"] = cs["spark"]
            entry["intradaySpark"] = cs.get("intradaySpark") or cs["spark"]
            if cs.get("intraday"):
                entry["intraday"] = cs["intraday"]
            if entry.get("prev") is None and cs.get("prev") is not None:
                entry["prev"] = cs["prev"]
            if entry.get("last") is None and cs.get("last") is not None:
                entry["last"] = cs["last"]

    def _build_market_items(
        self,
        market: str,
        bench_defs: list[dict[str, Any]],
        cg_bundle: dict[str, Any],
        crypto_venue: str,
        crypto_mtype: str,
    ) -> tuple[
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[float],
        float | None,
    ]:
        b = self.board
        if market == "hk" and b._hk_snapshot["rows"]:
            items = b._hk_snapshot["rows"]
            mover_pool = filter_liquid_hk_movers(items) or items
            pcts = [r["pct"] for r in items if r.get("pct") is not None]
            return items, mover_pool, b._hk_snapshot["mapGroups"], [], [], pcts, sum(r.get("turnover") or 0.0 for r in items)
        if market == "tw" and b._tw_snapshot["rows"]:
            items = b._tw_snapshot["rows"]
            mover_pool = filter_liquid_tw_movers(items) or items
            pcts = [r["pct"] for r in items if r.get("pct") is not None]
            total_to = b._tw_snapshot.get("marketTurnover")
            if total_to is None or total_to <= 0:
                total_to = sum(r.get("turnover") or 0.0 for r in items)
            map_groups = [
                {**g, "name": t(g["name"]) if g.get("name") else g.get("name")}
                for g in b._tw_snapshot["mapGroups"]
            ]
            return items, mover_pool, map_groups, [], [], pcts, total_to
        if market == "a-shares" and b._cn_csi300_snapshot:
            items = [{**r, "instrumentId": r.get("instrumentId") or b.market.identity.find_code("CN", r["code"])} for r in b._cn_csi300_snapshot]
            map_groups = _build_map_groups(items, weight_key="turnover", market=market, is_crypto=False)
            breadth_src = b._cn_all_snapshot or items
            pcts = [r["pct"] for r in breadth_src if r.get("pct") is not None]
            return items, items, map_groups, [], [], pcts, sum(r.get("turnover") or 0.0 for r in breadth_src)
        if market == "us" and (b._us_all_snapshot or b._us_top_snapshot):
            us_items, us_pool, us_map, us_cap, us_pcts, us_to = self._build_us_live_items()
            return us_items, us_pool, us_map, us_cap, [], us_pcts, us_to
        if market == "crypto" and b._crypto_snapshots.get((crypto_venue, crypto_mtype)):
            return self._build_crypto_live_items(cg_bundle, crypto_venue, crypto_mtype)
        fb_items, fb_pool, fb_map, fb_cap, fb_pcts, fb_to = self._build_local_fallback_items(
            market, bench_defs, cg_bundle, crypto_venue, crypto_mtype
        )
        return fb_items, fb_pool, fb_map, fb_cap, [], fb_pcts, fb_to

    def _build_us_live_items(
        self,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[float], float | None]:
        b = self.board
        full_us = b._us_all_snapshot or b._us_top_snapshot
        present_codes = {str(r.get("code") or "").upper().replace("-", ".") for r in full_us}
        sp500_items: list[dict[str, Any]] = []
        seen_sp: set[str] = set()
        for row_s in full_us:
            raw_code = str(row_s["code"] or "").upper().replace("-", ".")
            primary_cls = SP500_DUAL_CLASS_PRIMARY.get(raw_code)
            if (primary_cls and primary_cls in present_codes) or raw_code in seen_sp:
                continue
            gics = sp500_gics_sector(raw_code, translate=True)
            if gics is None:
                continue
            seen_sp.add(raw_code)
            iid = row_s.get("instrumentId") or b.market.identity.find_code("US", raw_code)
            sp500_items.append({**row_s, "code": raw_code, "symbol": raw_code, "instrumentId": iid, "industry": gics})
        map_groups = _build_us_sp500_map_groups(sp500_items)
        mover_pool = filter_liquid_us_movers(full_us) or sp500_items
        if b._us_breadth_pcts:
            pcts = list(b._us_breadth_pcts)
            total_to = b._us_breadth_turnover
        else:
            pcts = [r["pct"] for r in full_us if r.get("pct") is not None]
            to_vals = [float(r["turnover"]) for r in full_us if r.get("turnover") is not None and float(r["turnover"]) > 0]
            total_to = sum(to_vals) if to_vals else None
        return sp500_items, mover_pool, map_groups, [], pcts, total_to

    def _build_crypto_live_items(
        self, cg_bundle: dict[str, Any], crypto_venue: str, crypto_mtype: str
    ) -> tuple[
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[float],
        float | None,
    ]:
        b = self.board
        cg_by_sym = cg_bundle["bySymbol"]
        us_tickers = b._known_us_tickers()
        min_to = 0.0 if (crypto_venue == "all" and crypto_mtype == "swap") else None
        enriched: list[dict[str, Any]] = []
        for row_c in b._crypto_snapshots[(crypto_venue, crypto_mtype)]:
            base = str(row_c.get("base") or "").upper()
            cg_coin = cg_by_sym.get(base)
            mcap = row_c.get("marketCap") if row_c.get("marketCap") is not None else (cg_coin.get("marketCap") if cg_coin else None)
            enriched.append({
                **row_c,
                "cap": mcap if (mcap and mcap > 0) else None,
                "marketCap": mcap,
                "fdv": row_c.get("fdv") if row_c.get("fdv") is not None else (cg_coin.get("fdv") if cg_coin else None),
            })
        clean_kwargs: dict[str, Any] = {"known_us_tickers": us_tickers}
        if min_to is not None:
            clean_kwargs["min_turnover"] = min_to
        cleaned = clean_crypto_rows(enriched, **clean_kwargs)
        map_groups = build_crypto_map_groups(cleaned, weight_key="turnover", **clean_kwargs)
        cap_map_groups = build_crypto_map_groups(cleaned, weight_key="cap", **clean_kwargs)
        oi_map_groups = (
            build_crypto_map_groups(cleaned, weight_key="oi", **clean_kwargs)
            if crypto_mtype == "swap"
            else []
        )
        pcts = [r["pct"] for r in cleaned if r.get("pct") is not None]
        return cleaned, cleaned, map_groups, cap_map_groups, oi_map_groups, pcts, sum(r.get("turnover") or 0.0 for r in cleaned)

    def _build_local_fallback_items(
        self,
        market: str,
        bench_defs: list[dict[str, Any]],
        cg_bundle: dict[str, Any],
        crypto_venue: str,
        crypto_mtype: str,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[float], float | None]:
        b = self.board
        m_code = (
            "CN" if market == "a-shares"
            else "US" if market == "us"
            else "HK" if market == "hk"
            else "TW" if market == "tw"
            else "crypto"
        )
        bench_syms = {x["symbol"] for x in bench_defs} | {"000688.SH", "000016.SH", "000905.SH"}
        recs = self._load_csi300_local_recs(bench_syms) if market == "a-shares" else []
        if not recs:
            recs = b._market_instruments(
                m_code,
                market_type=crypto_mtype if m_code == "crypto" else None,
                venue=crypto_venue if (m_code == "crypto" and crypto_venue) else None,
                limit=300,
            )
            if m_code in ("CN", "US", "HK"):
                recs = [r for r in recs if r.get("assetClass") == "equity" and r.get("symbol") not in bench_syms]
            elif m_code == "TW":
                recs = [r for r in recs if r.get("assetClass") in ("equity", "fund") and r.get("symbol") not in bench_syms]
        ind_map = b.resolve_industries(recs)
        items = [
            b._local_summary(
                r,
                industry=(
                    ind_map.get(r["instrumentId"], "")
                    or ("ETFs" if (m_code == "TW" and r.get("assetClass") == "fund") else "")
                ),
            )
            for r in recs
        ]
        cap_map_groups: list[dict[str, Any]] = []

        if m_code == "crypto":
            items, map_groups, cap_map_groups = self._enrich_local_crypto_items(items, recs, cg_bundle)
            mover_pool = items
        elif m_code == "US":
            sp_local = [{**it, "industry": gics} for it in items if (gics := sp500_gics_sector(it["code"], translate=True)) is not None]
            mover_pool = items
            map_groups = _build_us_sp500_map_groups(sp_local or items)
        else:
            mover_pool = items
            map_groups = _build_map_groups(
                items, weight_key="turnover", market=market, is_crypto=False, localize_default=(m_code != "TW")
            )
            if m_code == "TW":
                map_groups = [
                    {**g, "name": t(g["name"]) if g.get("name") else g.get("name")}
                    for g in map_groups
                ]

        pcts = [r["pct"] for r in items if r.get("pct") is not None]
        return items, mover_pool, map_groups, cap_map_groups, pcts, sum(r.get("turnover") or 0.0 for r in items)

    def _load_csi300_local_recs(self, bench_syms: set[str]) -> list[dict[str, Any]]:
        b = self.board
        csi_id = b.market.identity.find_code("CN", "000300.SH")
        csi_doc = b.market.research.documents["members"].read(csi_id) if csi_id else None
        if not (csi_doc and csi_doc.get("rows")):
            return []
        recs: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for m_row in csi_doc["rows"]:
            if m_row.get("end"):
                continue
            m_code_str = str(m_row.get("code") or m_row.get("symbol") or "").strip()
            mid = m_row.get("instrumentId") or (b.market.identity.find_code("CN", m_code_str) if m_code_str else None)
            if mid and mid not in seen_ids:
                mrec = b.market.identity.record(mid)
                if mrec and mrec.get("assetClass") != "index" and mrec.get("symbol") not in bench_syms:
                    seen_ids.add(mid)
                    recs.append(mrec)
        return recs

    def _enrich_local_crypto_items(
        self, items: list[dict[str, Any]], recs: list[dict[str, Any]], cg_bundle: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        b = self.board
        mcap_docs = b.market.research.documents["market_cap"]
        cg_by_sym = cg_bundle["bySymbol"]
        us_tickers = b._known_us_tickers()
        for it, rec in zip(items, recs, strict=True):
            iid = rec["instrumentId"]
            it["assetClass"] = rec.get("assetClass") or "crypto"
            cg_coin = cg_by_sym.get(str(rec.get("base") or "").upper())
            mc_val = cg_coin.get("marketCap") if cg_coin else None
            if mc_val is None:
                mc_doc = mcap_docs.read(iid)
                if mc_doc and mc_doc.get("rows"):
                    mc_val = _opt_float(mc_doc["rows"][-1].get("value"))
            if cg_coin and cg_coin.get("fdv") is not None:
                it["fdv"] = cg_coin["fdv"]
            if rec.get("marketType") in ("swap", "perpetual"):
                self._attach_local_crypto_derivs(iid, it)
            it["marketCap"] = mc_val
            it["cap"] = mc_val if (mc_val and mc_val > 0) else None
        cleaned = clean_crypto_rows(items, min_turnover=0.0, known_us_tickers=us_tickers)
        map_groups = build_crypto_map_groups(cleaned, weight_key="turnover", min_turnover=0.0, known_us_tickers=us_tickers)
        cap_map_groups = build_crypto_map_groups(cleaned, weight_key="cap", min_turnover=0.0, known_us_tickers=us_tickers) or map_groups
        return cleaned, map_groups, cap_map_groups

    def _attach_local_crypto_derivs(self, iid: str, it: dict[str, Any]) -> None:
        store = self.board.market.store
        f_cols = store.last_rows(SeriesKey(iid, "funding_rate", "last", "continuous", None), None, 1)
        if f_cols and len(f_cols.get("rate", ())):
            rate = float(f_cols["rate"][-1])
            if np.isfinite(rate):
                iv = float(f_cols["intervalHours"][-1]) if ("intervalHours" in f_cols and len(f_cols["intervalHours"]) and np.isfinite(f_cols["intervalHours"][-1])) else 8.0
                f8 = round(rate * (8.0 / max(iv, 1.0)) * 100.0, 4)
                it["funding8h"] = f8
                it["fundingAnnual"] = round(f8 * 3.0 * 365.0, 2)
        best_t = -1
        best_oi: float | None = None
        for tf in ("5m", "1h", "1d", None):
            oi_cols = store.last_rows(SeriesKey(iid, "open_interest", "last", "continuous", tf), None, 1)
            if not oi_cols or not len(oi_cols.get("time", ())):
                continue
            ts_cur = int(oi_cols["time"][-1])
            if ts_cur < best_t:
                continue
            vq, vv = oi_cols.get("valueQuote"), oi_cols.get("value")
            if vq is not None and len(vq) and np.isfinite(vq[-1]) and float(vq[-1]) > 0:
                best_t, best_oi = ts_cur, float(vq[-1])
            elif vv is not None and len(vv) and np.isfinite(vv[-1]):
                raw_oi = float(vv[-1])
                best_t, best_oi = ts_cur, (raw_oi * it["last"] if (it.get("last") and it["last"] > 0) else raw_oi)
        if best_oi is not None:
            it["oi"] = best_oi

    def _build_market_extra(
        self,
        market: str,
        items: list[dict[str, Any]],
        cap_map_groups: list[dict[str, Any]],
        oi_map_groups: list[dict[str, Any]],
        cg_bundle: dict[str, Any],
        crypto_venue: str,
        crypto_mtype: str,
        *,
        perp_all_data: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, str]]:
        b = self.board
        extra: dict[str, Any] = {}
        errors: dict[str, str] = {}
        if market == "a-shares":
            ind_boards = b._cn_industries[:40] or b._synthesize_cn_industries(items)
            extra["sectors"] = {"concepts": b._cn_concepts[:40], "industries": ind_boards}
            extra["marginSeries"] = b._cn_margin_series
            extra["pools"] = {
                k: b.market.screener._pool_snapshots.get(k, [])[:20]
                for k in ("limit_up", "broken", "limit_down", "yesterday_limit_up")
            }
            extra["marginTop"] = b._cn_margin_top(items)
            for k_err in ("cn_boards", "cn_pools", "cn_csi300", "cn_margin"):
                if (msg := b._localized_error(k_err)):
                    errors[k_err] = msg
        elif market == "us":
            now = now_ns()
            extra["earnings"] = b.market.intel.store.query(
                kinds=["earnings"], start_ns=now - DAY_NS, end_ns=now + 3 * DAY_NS, limit=40
            )
            for k_err in ("us_top", "us_breadth"):
                if (msg := b._localized_error(k_err)):
                    errors[k_err] = msg
        elif market == "hk":
            if (msg_hk := b._localized_error("hk_snapshot")):
                errors["hk_snapshot"] = msg_hk
        elif market == "tw":
            extra["snapshotMode"] = b._tw_snapshot.get("snapshotMode")
            extra["tradeDate"] = b._tw_snapshot.get("tradeDate")
            extra["settledExchanges"] = b._tw_snapshot.get("settledExchanges") or []
            extra["institutionalFlow"] = b._tw_insti_flow
            for k_err in ("tw_snapshot", "tw_institutional"):
                if (msg := b._localized_error(k_err)):
                    errors[k_err] = msg
        elif market == "crypto":
            extra["scopes"] = b._crypto_scopes()
            extra["activeScope"] = "perp:all" if (crypto_venue == "all" and crypto_mtype == "swap") else f"{'perp' if crypto_mtype == 'swap' else 'spot'}:{crypto_venue}"
            extra["capMapGroups"] = cap_map_groups
            if oi_map_groups:
                extra["oiMapGroups"] = oi_map_groups
            extra["categories"] = cg_bundle["categories"]
            extra["globalStats"] = cg_bundle["global"]
            extra["attribution"] = cg_bundle["attribution"]
            extra["funding"] = sorted([it for it in items if it.get("funding8h") is not None], key=lambda x: -(x.get("funding8h") or -9999.0))[:12]
            extra["openInterest"] = sorted([it for it in items if x_val(it.get("oi")) > 0], key=lambda x: -(x.get("oi") or 0.0))[:12]
            extra["news"] = b._crypto_news_rows(limit=8)
            if crypto_venue == "all" and crypto_mtype == "swap" and perp_all_data is not None:
                extra["aggregateRows"] = perp_all_data.get("rows") or []
                extra["aggregateLists"] = perp_all_data.get("lists") or {}
                extra["collisions"] = perp_all_data.get("collisions") or []
                extra["oiCoverage"] = perp_all_data.get("oiCoverage") or {}
            elif crypto_mtype == "swap" and crypto_venue != "all":
                extra["lsRatios"] = b._crypto.active_ls_ratio_leaderboard(crypto_venue, limit=12)
            if (msg_cr := b._localized_error(f"crypto:{crypto_venue}:{crypto_mtype}")):
                errors["crypto"] = msg_cr
            if (msg_cg := b._localized_error("coingecko")):
                errors["coingecko"] = msg_cg
        return extra, errors

    def _build_available_lists(
        self, market: str, workspace_id: str | None, *, crypto_mtype: str = "spot"
    ) -> list[dict[str, Any]]:
        b = self.board
        mkt_tag = (
            "CN" if market == "a-shares"
            else "US" if market == "us"
            else "HK" if market == "hk"
            else "TW" if market == "tw"
            else "crypto"
        )
        presets: list[dict[str, Any]] = []
        for p in OFFICIAL_PRESETS:
            if p["market"] != mkt_tag:
                continue
            if mkt_tag == "crypto":
                preset_mtype = str((p.get("scope") or {}).get("marketType") or "").lower()
                if crypto_mtype == "spot" and preset_mtype in ("swap", "perpetual", "perp"):
                    continue
                if crypto_mtype == "swap" and preset_mtype == "spot":
                    continue
            presets.append({"id": p["id"], "name": t(p["name"]), "section": t("Lists")})
        user_screens = [{"id": sc["id"], "name": sc["name"], "section": t("My screens")} for sc in (b.market.screens.all(workspace_id) if workspace_id else [])]
        user_watchlists = [{"id": wl["id"], "name": wl["name"], "section": t("My watchlists")} for wl in b.market.watchlists.all()]
        return [*presets, *user_screens, *user_watchlists]

    async def market_breadth(self, market: str = "a-shares", *, force: bool = False) -> dict[str, Any]:
        mkt_norm = {"CN": "a-shares", "US": "us", "HK": "hk", "TW": "tw", "CR": "crypto"}.get(market.upper(), market.lower())
        ov = await self.board.overview({"market": mkt_norm, "force": force}, None)
        br = ov.get("breadth") or {}
        return {
            "market": mkt_norm, "marketOpen": ov.get("marketOpen"),
            "total": br.get("total", 0), "up": br.get("up", 0), "flat": br.get("flat", 0), "down": br.get("down", 0),
            "turnover": br.get("turnover", 0.0), "refreshedAt": ov.get("refreshedAt"),
        }
