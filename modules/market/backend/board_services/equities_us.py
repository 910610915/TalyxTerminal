"""US equities board fetchers (Nasdaq screener, Yahoo spark S&P 500 fallback, breadth) and GICS treemap."""

from __future__ import annotations

import logging
import re
from typing import Any

from ..common import MarketError
from ..routing import in_worker
from ..sp500_constituents import SP500_CANONICAL_TICKERS, sp500_gics_sector
from .common import _build_map_groups, _opt_float, _to_yahoo_symbol
from .constants import EASTMONEY_CLIST_URL
from .parsers import parse_eastmoney_stock_clist

logger = logging.getLogger(__name__)

_US_SHARE_CLASS_SLASH_RE = re.compile(r"^([A-Z]{1,5})/([A-Z])$")
_SHARES_METRICS = frozenset({
    "commonstocksharesoutstanding",
    "entitycommonstocksharesoutstanding",
    "shares_outstanding",
    "weightedaveragenumberofdilutedsharesoutstanding",
})


def _build_us_sp500_map_groups(sp500_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build US S&P 500 treemap groups without letting missing caps drop rows or let 1 cached stock take 100%."""
    valid = [it for it in sp500_items if it.get("last") is not None and it.get("pct") is not None]
    if not valid:
        valid = [it for it in sp500_items if it.get("last") is not None]
    if not valid:
        return []
    caps = sorted(float(it["cap"]) for it in valid if it.get("cap") is not None and float(it["cap"]) > 0)
    tos = sorted(float(it["turnover"]) for it in valid if it.get("turnover") is not None and float(it["turnover"]) > 0)
    if len(caps) * 2 >= len(valid):
        fallback_cap = caps[len(caps) // 2]
        weighted = [
            {**it, "_us_w": float(it["cap"]) if (it.get("cap") is not None and float(it["cap"]) > 0) else fallback_cap}
            for it in valid
        ]
    elif len(tos) * 2 >= len(valid):
        fallback_to = tos[len(tos) // 2]
        weighted = [
            {**it, "_us_w": float(it["turnover"]) if (it.get("turnover") is not None and float(it["turnover"]) > 0) else fallback_to}
            for it in valid
        ]
    else:
        weighted = [{**it, "_us_w": 1.0} for it in valid]
    return _build_map_groups(weighted, weight_key="_us_w", market="us", is_crypto=False)


class UsEquitiesService:
    """US live snapshot (Nasdaq screener + Yahoo spark overlay/fallback) and US breadth."""

    def __init__(self, board: Any) -> None:
        self.board = board

    async def refresh_us_top_if_stale(
        self, *, ttl_seconds: float = 20.0, wait: bool = False, force: bool = False, timeout: float | None = 6.0
    ) -> bool:
        b = self.board
        use_custom_clist = b.us_stock_clist_url != EASTMONEY_CLIST_URL
        src_id = "eastmoney" if use_custom_clist else "yfinance"
        target_url = b.us_stock_clist_url if use_custom_clist else b.us_nasdaq_screener_url
        if not b._source_enabled(src_id) or not b._can_refresh(target_url):
            return False

        async def _fetch() -> None:
            if use_custom_clist:
                await self._fetch_custom_clist()
                return
            raw_rows, nasdaq_err = await self._fetch_nasdaq_raw_rows()
            is_closed = not b._market_is_open("us")
            parsed_all = await in_worker(self._parse_nasdaq_rows, raw_rows, is_closed)
            if len(parsed_all) < 50:
                parsed_all.extend(await self._sp500_spark_fallback(parsed_all, is_closed, force=force))
            if parsed_all:
                # Commit Nasdaq/fallback snapshot immediately so cold-start treemap is ready even if Yahoo overlay is slow.
                self._store_us_snapshot(parsed_all)
                await self._overlay_yahoo_spark(parsed_all, force=force)
                self._store_us_snapshot(parsed_all)
            elif nasdaq_err is not None:
                raise nasdaq_err

        return await b._run_refresh("us_top", ttl_seconds, _fetch, wait=wait, force=force, timeout=timeout)

    async def _fetch_custom_clist(self) -> None:
        b = self.board
        payload = await b.market.egress.json(
            "eastmoney",
            b.us_stock_clist_url,
            params={
                "pn": "1", "pz": "500", "po": "1", "np": "1", "fltt": "2", "invt": "2",
                "fid": "f20", "fs": "m:105,m:106,m:107",
                "fields": "f2,f3,f5,f6,f8,f9,f10,f12,f14,f20,f23,f100",
            },
            timeout=10.0,
        )
        rows = parse_eastmoney_stock_clist(payload, market="US")
        if rows:
            b._us_top_snapshot = rows
            b._us_all_snapshot = rows

    async def _fetch_nasdaq_raw_rows(self) -> tuple[list[Any], Exception | None]:
        from ..intel import NASDAQ_HEADERS

        b = self.board
        try:
            payload = await b.market.egress.json(
                "nasdaq_screener",
                b.us_nasdaq_screener_url,
                params={"tableonly": "true", "limit": "25", "download": "true"},
                headers=NASDAQ_HEADERS,
                timeout=8.0,
            )
            return ((payload or {}).get("data") or {}).get("rows") or [], None
        except (MarketError, OSError, TimeoutError, ValueError, RuntimeError) as exc:
            return [], exc

    def _parse_nasdaq_rows(self, raw_rows: list[Any], is_closed: bool) -> list[dict[str, Any]]:
        b = self.board
        parsed_all: list[dict[str, Any]] = []
        for item in raw_rows:
            if not isinstance(item, dict):
                continue
            sym = str(item.get("symbol") or "").strip().upper()
            if not sym or "^" in sym:
                continue
            cls_match = _US_SHARE_CLASS_SLASH_RE.fullmatch(sym)
            if cls_match:
                sym = f"{cls_match.group(1)}.{cls_match.group(2)}"
            elif "/" in sym:
                continue
            last = _opt_float(str(item.get("lastsale") or "").replace("$", "").replace(",", ""))
            if last is None or last <= 0:
                continue
            pct_v = _opt_float(str(item.get("pctchange") or "").replace("%", "").replace(",", ""))
            chg_v = _opt_float(str(item.get("netchange") or "").replace(",", ""))
            vol_raw = _opt_float(str(item.get("volume") or "").replace(",", ""))
            vol_v = vol_raw if (vol_raw is not None and vol_raw > 0) else None
            mcap = _opt_float(str(item.get("marketCap") or "").replace(",", ""))
            turnover = (vol_v * last) if vol_v is not None else None
            sector = str(item.get("sector") or item.get("industry") or "Other").strip() or "Other"
            parsed_all.append({
                "instrumentId": b.market.identity.find_code("US", sym),
                "symbol": sym, "code": sym,
                "name": str(item.get("name") or sym).replace(" Common Stock", "").replace(" Class A", "").strip(),
                "venue": "US", "market": "US", "kind": "equity", "ccy": "USD", "dp": 2,
                "last": round(last, 2),
                "prev": round(last - chg_v, 2) if chg_v is not None else None,
                "pct": round(pct_v, 2) if pct_v is not None else None,
                "volume": vol_v, "turnover": turnover, "cap": mcap, "marketCap": mcap,
                "industry": sector, "sym": True, "crypto": False, "closed": is_closed,
            })
        parsed_all.sort(key=lambda r: (-(r.get("cap") or 0.0), -(r.get("turnover") or 0.0)))
        return parsed_all

    async def _sp500_spark_fallback(
        self, parsed_all: list[dict[str, Any]], is_closed: bool, *, force: bool
    ) -> list[dict[str, Any]]:
        b = self.board
        if not (b._source_enabled("yfinance") and b._can_refresh(b.yahoo_spark_url)):
            return []
        by_sec: dict[str, list[str]] = {}
        for tk in SP500_CANONICAL_TICKERS:
            by_sec.setdefault(sp500_gics_sector(tk, translate=False) or "Other", []).append(tk)
        sec_lists = list(by_sec.values())
        interleaved = [
            lst[idx_i]
            for idx_i in range(max((len(v) for v in sec_lists), default=0))
            for lst in sec_lists
            if idx_i < len(lst)
        ]
        sp_y_clean = [ys for tk in interleaved if (ys := _to_yahoo_symbol(tk, "US"))]
        await b._fetch_yahoo_spark(sp_y_clean[:200], force=force, wait=True, timeout=6.0)
        if not b._live_spark:
            return []
        existing_codes = {r["code"] for r in parsed_all}
        prev_caps = {
            str(r.get("code") or "").upper(): float(r["cap"])
            for r in (b._us_all_snapshot or ())
            if r.get("cap") is not None and float(r["cap"]) > 0
        }
        return await in_worker(self._merge_sp500_rows, existing_codes, prev_caps, is_closed)

    def _merge_sp500_rows(
        self, existing_codes: set[str], prev_caps: dict[str, float], is_closed: bool
    ) -> list[dict[str, Any]]:
        b = self.board
        extra_rows: list[dict[str, Any]] = []
        mc_docs = b.market.research.documents["market_cap"]
        for tk in SP500_CANONICAL_TICKERS:
            if tk in existing_codes:
                continue
            ys = _to_yahoo_symbol(tk, "US")
            sp = b._live_spark.get(ys or "")
            if not sp or sp.get("last") is None:
                continue
            last_v = float(sp["last"])
            vol_raw = _opt_float(sp.get("volume"))
            vol_v = vol_raw if (vol_raw is not None and vol_raw > 0) else None
            iid = b.market.identity.find_code("US", tk)
            cap_v = self._resolve_sp500_cap(tk, iid, last_v, prev_caps, mc_docs)
            extra_rows.append({
                "instrumentId": iid, "symbol": tk, "code": tk, "name": tk,
                "venue": "US", "market": "US", "kind": "equity", "ccy": "USD", "dp": 2,
                "last": round(last_v, 2), "prev": sp.get("prev"), "pct": sp.get("pct"),
                "volume": vol_v, "turnover": (vol_v * last_v) if vol_v is not None else None,
                "cap": cap_v, "marketCap": cap_v,
                "industry": sp500_gics_sector(tk, translate=False) or "Other",
                "sym": True, "crypto": False, "closed": is_closed,
            })
        return extra_rows

    def _resolve_sp500_cap(
        self, tk: str, iid: str | None, last_v: float,
        prev_caps: dict[str, float], mc_docs: Any,
    ) -> float | None:
        cap_v = prev_caps.get(tk.upper())
        if cap_v is not None or not iid:
            return cap_v
        cap_v = _opt_float((self.board._wl_fund_cache.get(iid) or {}).get("cap"))
        if cap_v is not None:
            return cap_v
        mc_doc = mc_docs.read(iid)
        if mc_doc and mc_doc.get("rows"):
            cap_v = _opt_float(mc_doc["rows"][-1].get("value"))
            if cap_v is not None:
                return cap_v
        sh_doc = self.board.market.research.stored(iid, "shares", pit_mode=None)
        if sh_doc and sh_doc.get("rows"):
            sh_v = _opt_float(sh_doc["rows"][-1].get("shares"))
            if sh_v is not None and sh_v > 0:
                return sh_v * last_v
        fin_doc = self.board.market.research.stored(iid, "financials", pit_mode="statutory_lag")
        if not (fin_doc and fin_doc.get("rows")):
            return None
        best_shares: tuple[int, float] | None = None
        for fr in fin_doc["rows"]:
            raw_met = str(fr.get("metric") or "").strip().lower()
            local_met = raw_met.rsplit(":", 1)[-1] if ":" in raw_met else raw_met
            if local_met not in _SHARES_METRICS:
                continue
            sv = _opt_float(fr.get("value"))
            if sv is None or sv <= 0:
                continue
            try:
                ts_f = int(fr.get("periodEnd") or fr.get("knownAt") or 0)
            except (ValueError, TypeError):
                ts_f = 0
            if best_shares is None or ts_f >= best_shares[0]:
                best_shares = (ts_f, sv)
        return (best_shares[1] * last_v) if best_shares is not None else None

    async def _overlay_yahoo_spark(self, parsed_all: list[dict[str, Any]], *, force: bool) -> None:
        b = self.board
        if not (b._source_enabled("yfinance") and b._can_refresh(b.yahoo_spark_url)):
            return
        top_y = [ys for r in parsed_all[:100] if (ys := _to_yahoo_symbol(r["code"], "US"))]
        if top_y:
            try:
                await b._fetch_yahoo_spark(top_y, force=force, wait=True, timeout=3.0)
            except (MarketError, OSError, TimeoutError, ValueError, RuntimeError) as exc:
                logger.debug("US Yahoo spark overlay failed: %s", exc)
        for row_u in parsed_all:
            ys = _to_yahoo_symbol(row_u["code"], "US")
            sp = b._live_spark.get(ys or "")
            if not sp or sp.get("last") is None:
                continue
            row_u["last"] = round(float(sp["last"]), 2)
            if sp.get("prev") is not None:
                row_u["prev"] = round(float(sp["prev"]), 2)
            if sp.get("pct") is not None:
                row_u["pct"] = round(float(sp["pct"]), 2)
            if sp.get("volume") is not None and float(sp["volume"]) > 0:
                row_u["volume"] = float(sp["volume"])
                row_u["turnover"] = float(sp["volume"]) * row_u["last"]

    def _store_us_snapshot(self, parsed_all: list[dict[str, Any]]) -> None:
        b = self.board
        pcts = [r["pct"] for r in parsed_all if r.get("pct") is not None]
        to_vals = [float(r["turnover"]) for r in parsed_all if r.get("turnover") is not None and float(r["turnover"]) > 0]
        if pcts:
            b._us_breadth_pcts = pcts
            b._us_breadth_turnover = sum(to_vals) if to_vals else None
        b._us_all_snapshot = parsed_all
        b._us_top_snapshot = parsed_all[:600]

    async def refresh_us_breadth_if_stale(
        self, *, ttl_seconds: float = 60.0, wait: bool = False, force: bool = False
    ) -> bool:
        """Full-market US breadth fetched asynchronously so US overview first paint stays <1s."""
        b = self.board
        if b.us_stock_clist_url == EASTMONEY_CLIST_URL:
            if not b._us_breadth_pcts or force:
                return await self.board.refresh_us_top_if_stale(ttl_seconds=ttl_seconds, wait=wait, force=force)
            return False
        if not b._source_enabled("eastmoney") or not b._can_refresh(b.us_stock_clist_url):
            return False

        async def _fetch() -> None:
            payload = await b.market.egress.json(
                "eastmoney",
                b.us_stock_clist_url,
                params={
                    "pn": "1", "pz": "6000", "po": "1", "np": "1", "fltt": "2", "invt": "2",
                    "fid": "f6", "fs": "m:105,m:106,m:107", "fields": "f3,f6",
                },
                timeout=15.0,
            )
            diff = ((payload or {}).get("data") or {}).get("diff")
            items = list(diff.values()) if isinstance(diff, dict) else diff if isinstance(diff, list) else []
            pcts: list[float] = []
            tot_to = 0.0
            for item in items:
                if not isinstance(item, dict):
                    continue
                pv = _opt_float(item.get("f3"))
                if pv is not None:
                    pcts.append(pv)
                tot_to += _opt_float(item.get("f6")) or 0.0
            if pcts:
                b._us_breadth_pcts = pcts
                b._us_breadth_turnover = tot_to if tot_to > 0 else None

        return await b._run_refresh("us_breadth", ttl_seconds, _fetch, wait=wait, force=force)
