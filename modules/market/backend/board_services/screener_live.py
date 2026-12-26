"""Board list rows resolver and zero-local-history Screener live snapshot feeder."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from ..common import MarketError
from ..routing import in_worker
from ..sources.crypto import VENUES as CRYPTO_VENUES
from .common import _to_yahoo_symbol, market_code_for_venue
from .crypto_rules import clean_crypto_rows


class ScreenerLiveService:
    """Explicit service for ``list_rows()`` and ``screener_live_snapshot()``."""

    def __init__(self, board: Any) -> None:
        self.board = board

    async def list_rows(self, value: dict[str, Any], workspace_id: str | None) -> dict[str, Any]:
        """Resolve rows for any Overview ListBlock choice: official preset, user screen, or watchlist."""
        list_id = str(value.get("listId") or "").strip()
        limit = min(int(value.get("limit") or 12), 50)
        if not list_id:
            return {"listId": list_id, "rows": []}
        if list_id.startswith("wl-"):
            return {"listId": list_id, "rows": await in_worker(self._build_watchlist_rows, list_id, limit)}
        return await self._screener_list_rows(list_id, limit, workspace_id)

    def _build_watchlist_rows(self, list_id: str, limit: int) -> list[dict[str, Any]]:
        b = self.board
        wl = b.market.watchlists.get(list_id)
        recs = [m["instrument"] for s in wl.get("sections") or [] for m in s.get("members") or []][:limit]
        ind_map = b.resolve_industries(recs)
        rows: list[dict[str, Any]] = []
        for r in recs:
            row = b._local_summary(r, industry=ind_map.get(r["instrumentId"], ""))
            sym, v = str(r.get("symbol") or ""), str(r.get("venueId") or "")
            ys = _to_yahoo_symbol(sym, v)
            if ys and ys in b._live_spark:
                sp = b._live_spark[ys]
                if sp.get("last") is not None:
                    row["last"] = sp["last"]
                if sp.get("pct") is not None:
                    row["pct"] = sp["pct"]
                if sp.get("spark") and not row.get("intradaySpark"):
                    row["intradaySpark"] = sp.get("intradaySpark") or sp["spark"]
                    row["spark"] = row["intradaySpark"]
            elif r.get("identityVersion") == 1:
                sp_c = b._crypto_sparks.get(f"{v}:{sym}")
                if sp_c and sp_c.get("spark") and not row.get("intradaySpark"):
                    row["intradaySpark"] = sp_c.get("intradaySpark") or sp_c["spark"]
                    row["spark"] = row["intradaySpark"]
            rows.append(row)
        return rows

    async def _screener_list_rows(
        self, list_id: str, limit: int, workspace_id: str | None
    ) -> dict[str, Any]:
        b = self.board
        req: dict[str, Any] = {"limit": limit, "fill": "none"}
        if list_id.startswith("preset:"):
            from ..screener import PRESETS_BY_ID

            preset = PRESETS_BY_ID.get(list_id)
            if not preset:
                return {"listId": list_id, "rows": []}
            req["presetId"] = list_id
            req["mode"] = preset["mode"]
        elif list_id.startswith("sc-"):
            if not workspace_id:
                return {"listId": list_id, "rows": []}
            sc = await in_worker(b.market.screens.get, workspace_id, list_id)
            req["screenId"] = list_id
            req["mode"] = "formula" if sc.get("mode") == "draft" else sc.get("mode", "formula")
        else:
            return {"listId": list_id, "rows": []}

        res = await b.market.screener.run(req, workspace_id)
        col_names = [c["name"] for c in res.get("columns") or []]
        tw_ccy_by_sym = {
            str(row_t.get("symbol") or "").upper(): str(row_t["ccy"])
            for row_t in (b._tw_eod_snapshot.get("rows") or b._tw_snapshot.get("rows") or ())
            if row_t.get("ccy")
        }
        out_rows: list[dict[str, Any]] = []
        for raw in (res.get("rows") or [])[:limit]:
            obj = {c: raw[i] for i, c in enumerate(col_names)}
            v = str(obj.get("venueId") or "")
            mkt = market_code_for_venue(v)
            iid = obj.get("instrumentId")
            sym_u = str(obj.get("symbol") or "").upper()
            resolved_ccy = obj.get("ccy") or obj.get("currency")
            if not resolved_ccy and iid and not str(iid).startswith("live-"):
                rec = b.market.identity.record(str(iid))
                if rec and rec.get("currency"):
                    resolved_ccy = str(rec["currency"])
            if not resolved_ccy and mkt == "TW":
                meta = b._tw_company_meta.get(sym_u) or {}
                resolved_ccy = tw_ccy_by_sym.get(sym_u) or meta.get("currency")
            out_rows.append({
                "instrumentId": iid, "symbol": obj.get("symbol"),
                "code": obj.get("symbol") or iid,
                "name": obj.get("name") or obj.get("symbol"),
                "venue": v, "market": mkt,
                "ccy": str(resolved_ccy) if resolved_ccy else ("CNY" if mkt == "CN" else "HKD" if mkt == "HK" else "TWD" if mkt == "TW" else "USD"),
                "dp": 2, "sym": mkt in ("US", "CR"), "crypto": mkt == "CR",
                "last": obj.get("last"), "pct": obj.get("pct"),
                "turnover": obj.get("turnover"), "volume": obj.get("volume"),
                "industry": obj.get("industry"), "cap": obj.get("market_cap"),
                "fdv": obj.get("fdv"), "financingNetBuy": obj.get("financing_net_buy"),
                "funding8h": obj.get("funding_8h"), "oi": obj.get("oi"),
            })
        return {"listId": list_id, "rows": out_rows}

    async def screener_live_snapshot(
        self,
        scope: dict[str, Any],
        pool_name: str | None,
        records: list[dict[str, Any]],
        live_quotes: dict[str, dict[str, Any]],
        *,
        force: bool = False,
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        """Provide live intraday snapshot records & quotes for zero-local-history Screener queries."""
        raw_rows, target_venue, relevant_err_keys = await self._fetch_scope_rows(scope, pool_name, force=force)
        if not raw_rows:
            for ek in relevant_err_keys:
                if ek in self.board._errors:
                    raise MarketError("source_unavailable", self.board._errors[ek])
            return [], {}
        return await in_worker(self._assemble_snapshot_records, raw_rows, records, scope, target_venue)

    async def _fetch_scope_rows(
        self, scope: dict[str, Any], pool_name: str | None, *, force: bool
    ) -> tuple[list[dict[str, Any]], str, list[str]]:
        b = self.board
        mkt = str(scope.get("market") or "").upper()
        venue = scope.get("venue")
        mtype = scope.get("marketType")
        if pool_name in ("limit_up", "broken", "limit_down", "yesterday_limit_up"):
            if not b.market.screener._pool_snapshots.get(pool_name) or force:
                await b.refresh_cn_pools_if_stale(wait=True, force=force, timeout=8.0)
            return list(b.market.screener._pool_snapshots.get(pool_name, [])), "CN", ["cn_pools"]
        if pool_name == "margin":
            if not b.market.screener._margin_snapshots or force:
                await b.refresh_cn_margin_if_stale(wait=True, force=force, timeout=10.0)
            if not b._cn_all_snapshot:
                await b.refresh_cn_all_if_stale(wait=True, timeout=8.0)
            return list(b._cn_all_snapshot or b._cn_csi300_snapshot), "CN", ["cn_margin", "cn_all"]
        if mkt in ("CN", "A-SHARES"):
            await asyncio.gather(
                b.refresh_cn_all_if_stale(wait=(not b._cn_all_snapshot or force), force=force, timeout=10.0),
                b.refresh_cn_pools_if_stale(wait=False, force=force),
                b.refresh_cn_margin_if_stale(wait=False, force=force),
                return_exceptions=True,
            )
            return list(b._cn_all_snapshot or b._cn_csi300_snapshot), "CN", ["cn_all", "cn_csi300"]
        if mkt == "HK":
            await b.refresh_hk_snapshot_if_stale(wait=(not b._hk_snapshot["rows"] or force), force=force, timeout=10.0)
            return list(b._hk_snapshot.get("rows") or []), "HK", ["hk_snapshot"]
        if mkt == "TW":
            # Screener always uses coherent full-market snapshot (live_full or eod_full/eod_partial), NEVER core-120 subset.
            await b.refresh_tw_screener_snapshot_if_stale(
                wait=(not b._tw_eod_snapshot.get("rows") or force), force=force, timeout=12.0
            )
            return list(b._tw_eod_snapshot.get("rows") or []), "TW", ["tw_screener_snapshot", "tw_snapshot"]
        if mkt == "US":
            await b.refresh_us_top_if_stale(wait=(not b._us_top_snapshot or force), force=force, timeout=8.0)
            return self._overlay_us_spark_rows(list(b._us_all_snapshot or b._us_top_snapshot)), "US", ["us_top"]
        if mkt in ("CRYPTO", "CR") or venue in CRYPTO_VENUES:
            return await self._fetch_crypto_scope_rows(venue, mtype, force=force)
        return [], str(venue or mkt), []

    def _overlay_us_spark_rows(self, raw_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not (raw_rows and self.board._live_spark):
            return raw_rows
        refreshed: list[dict[str, Any]] = []
        for row_u in raw_rows:
            ys = _to_yahoo_symbol(str(row_u.get("code") or row_u.get("symbol") or ""), "US")
            sp = self.board._live_spark.get(ys or "")
            if sp and sp.get("last") is not None:
                last_v = round(float(sp["last"]), 2)
                vol_v = float(sp["volume"]) if sp.get("volume") else row_u.get("volume")
                to_v = (vol_v * last_v) if (vol_v and vol_v > 0) else row_u.get("turnover")
                refreshed.append({
                    **row_u, "last": last_v,
                    "prev": round(float(sp["prev"]), 2) if sp.get("prev") is not None else row_u.get("prev"),
                    "pct": round(float(sp["pct"]), 2) if sp.get("pct") is not None else row_u.get("pct"),
                    "volume": vol_v, "turnover": to_v,
                })
            else:
                refreshed.append(row_u)
        return refreshed

    async def _fetch_crypto_scope_rows(
        self, venue: str | None, mtype: str | None, *, force: bool
    ) -> tuple[list[dict[str, Any]], str, list[str]]:
        b = self.board
        enabled = b._enabled_crypto_venues()
        ven = venue or ("binance" if "binance" in enabled else (enabled[0] if enabled else "binance"))
        mt = "swap" if mtype in ("swap", "perp", "perpetual") else "spot"
        cg = b._coingecko_source()
        cg_fresh = bool(cg and (cg._markets_cache or {}).get("bySymbol")) and not force
        snap_tasks: list[Any] = [
            b.refresh_crypto_snapshot_if_stale(
                ven, mt, wait=(not b._crypto_snapshots.get((ven, mt)) or force), force=force, timeout=8.0
            )
        ]
        if not cg_fresh:
            snap_tasks.append(b._fetch_coingecko_bundle(wait=True, force=force, timeout=3.0))
        await asyncio.gather(*snap_tasks, return_exceptions=True)
        cg_by_sym = (cg._markets_cache or {}).get("bySymbol") or {} if cg else {}
        cleaned = clean_crypto_rows(
            b._crypto_snapshots.get((ven, mt)) or [], min_turnover=0.0, known_us_tickers=b._known_us_tickers()
        )
        rows = [
            {
                **r,
                "marketCap": (cg_c := cg_by_sym.get(str(r.get("base") or "").upper()) or {}).get("marketCap"),
                "fdv": cg_c.get("fdv"),
                "circulatingSupply": cg_c.get("circulatingSupply"),
                "totalSupply": cg_c.get("totalSupply"),
            }
            for r in cleaned
        ]
        return rows, ven, [f"crypto:{ven}:{mt}"]

    def _assemble_snapshot_records(
        self, raw_rows: list[dict[str, Any]], records: list[dict[str, Any]], scope: dict[str, Any], target_venue: str
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        rec_by_sym: dict[str, dict[str, Any]] = {}
        for rec in records:
            rec_by_sym[str(rec.get("symbol") or "").upper()] = rec
            if rec.get("venueId"):
                rec_by_sym[f"{rec['venueId']}:{rec.get('symbol')}".upper()] = rec

        snap_records: list[dict[str, Any]] = []
        snap_quotes: dict[str, dict[str, Any]] = {}
        is_crypto = target_venue in CRYPTO_VENUES
        for r in raw_rows:
            code = str(r.get("code") or r.get("symbol") or "").strip()
            if not code:
                continue
            sym_clean = code.split(":", 1)[1] if (is_crypto and ":" in code) else code
            existing = (
                rec_by_sym.get(f"{target_venue}:{sym_clean}".upper()) or rec_by_sym.get(code.upper())
                if is_crypto
                else rec_by_sym.get(code.upper()) or rec_by_sym.get(sym_clean.upper())
            )
            safe_sym = re.sub(r"[^A-Za-z0-9._-]", "_", sym_clean)
            iid = (
                (existing or {}).get("instrumentId")
                or r.get("instrumentId")
                or self.board.market.identity.find_code(target_venue, sym_clean)
                or f"live-{target_venue}-{safe_sym}"
            )
            q = {
                "price": r.get("last") if r.get("last") is not None else r.get("price"),
                "changePct": r.get("pct"), "volume": r.get("volume"), "turnover": r.get("turnover"),
                "turnPct": r.get("turnPct"), "volRatio": r.get("volRatio"), "pe": r.get("pe"), "pb": r.get("pb"),
                "dy": r.get("dy"),
                "marketCap": r.get("marketCap") if r.get("marketCap") is not None else r.get("cap"),
                "floatCap": r.get("floatCap"), "fdv": r.get("fdv"),
                "circulatingSupply": r.get("circulatingSupply"), "totalSupply": r.get("totalSupply"),
                "funding8h": r.get("funding8h"), "oi": r.get("oi"),
            }
            snap_quotes[iid] = q
            snap_quotes[f"{target_venue}:{sym_clean}" if is_crypto else sym_clean] = q
            if not records or (scope.get("kind") == "market" and existing is None):
                rec_ccy = r.get("ccy") or r.get("currency")
                snap_records.append({
                    "instrumentId": iid, "symbol": sym_clean, "name": r.get("name") or sym_clean,
                    "venueId": target_venue, "identityVersion": 1 if is_crypto else 2,
                    "assetClass": "crypto" if is_crypto else (r.get("assetClass") or "equity"),
                    "marketType": "swap" if (is_crypto and r.get("kind") == "perp") else "spot" if is_crypto else None,
                    "base": r.get("base"), "industry": r.get("rawIndustry") or r.get("industry") or "",
                    **({"currency": str(rec_ccy)} if rec_ccy else {}),
                })
        return snap_records, snap_quotes
