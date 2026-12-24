"""Cold-start 1Y daily return and fundamentals enrichment caches for Watchlists and Detail."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import Any

from ..common import DAY_NS, NS, MarketError, now_ns
from .common import _opt_float, _to_yahoo_symbol, compute_adjusted_metrics


def _compute_period_returns(
    closes: list[float],
    times_ns: list[int] | None = None,
    *,
    adj_closes: list[float] | None = None,
    is_crypto: bool = False,
) -> dict[str, Any]:
    """Compute adjusted multi-period returns and volatility from daily closes ordered oldest->newest."""
    return compute_adjusted_metrics(closes, times_ns, adj_closes=adj_closes, is_crypto=is_crypto)


def _yahoo_raw(obj: Any) -> float | None:
    if isinstance(obj, dict):
        return _opt_float(obj.get("raw"))
    return _opt_float(obj)


class WatchlistEnrichmentService:
    """Singleflight 1-year daily return & equity fundamentals fetchers for cold-start Watchlists."""

    def __init__(self, board: Any) -> None:
        self.board = board

    async def _fetch_watchlist_1y_cache(
        self, recs: list[dict[str, Any]], *, ttl_seconds: float = 600.0, timeout: float = 4.5
    ) -> dict[str, dict[str, Any]]:
        """Lightweight in-memory 1-year daily fetch for cold-start watchlists (up to 30 symbols)."""
        b = self.board
        needed = [
            rec for rec in recs[:30]
            if not b._cache.is_fresh_entry(b._wl_1y_cache.get(rec["instrumentId"]), ttl_seconds)
        ]
        if not needed:
            return b._wl_1y_cache

        sem = asyncio.Semaphore(6)

        async def _one(rec: dict[str, Any]) -> None:
            async with sem:
                await b._cache.fetch_entry(
                    b._wl_1y_cache,
                    rec["instrumentId"],
                    ttl_seconds,
                    lambda: self._load_1y_entry(rec, timeout=timeout),
                    timeout=timeout,
                    task_namespace="wl_1y",
                )

        await asyncio.gather(*(_one(r) for r in needed), return_exceptions=True)
        return b._wl_1y_cache

    async def _load_1y_entry(self, rec: dict[str, Any], *, timeout: float) -> dict[str, Any] | None:
        from ..sources.precious import canonical_precious_code

        sym = str(rec.get("symbol") or "")
        venue = str(rec.get("venueId") or "")
        if rec.get("identityVersion") == 1:
            return await self._load_1y_crypto(venue, sym, timeout=timeout)
        p_code = canonical_precious_code(sym) if venue.upper() == "FX" else None
        if p_code:
            return await self._load_1y_precious(p_code, timeout=timeout)
        return await self._load_1y_yahoo(venue, sym, timeout=timeout)

    async def _load_1y_crypto(self, venue: str, sym: str, *, timeout: float) -> dict[str, Any] | None:
        import ccxt

        b = self.board
        if b.market.ctx is None or not b._source_enabled(venue):
            return None
        entry = b.market.registry.entries.get(venue)
        if entry is None:
            return None
        try:
            client = entry.source.client(venue, "production")
            ohlcv = await asyncio.wait_for(client.fetch_ohlcv(sym, "1d", limit=366), timeout=timeout)
        except (MarketError, OSError, TimeoutError, ValueError, TypeError, RuntimeError, ccxt.BaseError):
            return None
        closes: list[float] = []
        times_ns: list[int] = []
        last_vol: float | None = None
        for bar in (ohlcv or []):
            if len(bar) >= 5 and bar[4] is not None and float(bar[4]) > 0:
                closes.append(float(bar[4]))
                times_ns.append(int(bar[0]) * 1_000_000)
                if len(bar) >= 6 and bar[5] is not None:
                    last_vol = float(bar[5])
        if len(closes) < 5:
            return None
        res = _compute_period_returns(closes, times_ns, is_crypto=True)
        if last_vol is not None and res.get("last") is not None:
            res["volume"] = last_vol
            res["turnover"] = last_vol * float(res["last"])
        return res

    async def _load_1y_precious(self, code: str, *, timeout: float) -> dict[str, Any] | None:
        b = self.board
        if b.market.ctx is None or not b._source_enabled("dukascopy"):
            return None
        duk_entry = b.market.registry.entries.get("dukascopy")
        if duk_entry is None:
            return None
        end_ns = now_ns()
        daily = await b._fetch_precious_daily_paginated(
            duk_entry.source, code, end_ns - 370 * DAY_NS, end_ns, timeout=timeout
        )
        if len(daily) < 5:
            return None
        closes = [float(c["c"]) for c in daily if c.get("c") and float(c["c"]) > 0]
        times_ns = [
            int(datetime.strptime(c["t"], "%Y-%m-%d").replace(tzinfo=UTC).timestamp()) * NS
            for c in daily if c.get("c") and float(c["c"]) > 0
        ]
        return _compute_period_returns(closes, times_ns, is_crypto=False)

    async def _load_1y_yahoo(self, venue: str, sym: str, *, timeout: float) -> dict[str, Any] | None:
        b = self.board
        if not b._source_enabled("yfinance") or not b._can_refresh(b.yahoo_chart_url):
            return None
        ys = _to_yahoo_symbol(sym, venue)
        if not ys:
            return None
        data = await b.market.egress.json(
            "yfinance", f"{b.yahoo_chart_url}/{ys}", params={"range": "1y", "interval": "1d"}, timeout=timeout
        )
        chart_res = (((data or {}).get("chart") or {}).get("result") or [{}])[0]
        ts_list = chart_res.get("timestamp") or []
        indicators = chart_res.get("indicators") or {}
        quote_d = ((indicators.get("quote") or [{}])[0]) or {}
        adj_d = ((indicators.get("adjclose") or [{}])[0]) or {}
        raw_closes, raw_adj, raw_vols = quote_d.get("close") or [], adj_d.get("adjclose") or [], quote_d.get("volume") or []
        use_adj = len(raw_adj) == len(raw_closes) and len(raw_adj) > 0
        closes: list[float] = []
        adj_list: list[float] = []
        times_ns: list[int] = []
        last_vol: float | None = None
        for i, (ts, c) in enumerate(zip(ts_list, raw_closes, strict=False)):
            if c is None or c != c or float(c) <= 0:
                continue
            cf = float(c)
            closes.append(cf)
            if use_adj:
                ac = raw_adj[i]
                adj_list.append(float(ac) if (ac is not None and ac == ac and float(ac) > 0) else cf)
            times_ns.append(int(ts) * NS)
            if i < len(raw_vols) and raw_vols[i] is not None and raw_vols[i] == raw_vols[i]:
                last_vol = float(raw_vols[i])
        if len(closes) < 5:
            return None
        res = _compute_period_returns(
            closes, times_ns, adj_closes=adj_list if len(adj_list) == len(closes) else None, is_crypto=False
        )
        if last_vol is not None and res.get("last") is not None:
            res["volume"] = last_vol
            res["turnover"] = last_vol * float(res["last"])
        return res

    async def _fetch_watchlist_fundamentals_cache(
        self, recs: list[dict[str, Any]], *, ttl_seconds: float = 1800.0, timeout: float = 5.0
    ) -> dict[str, dict[str, Any]]:
        """On-demand lightweight PE/PB/ROE/marketCap fetch for cold-start watchlist equities (up to 25 symbols)."""
        b = self.board
        needed = [
            rec for rec in recs[:25]
            if rec.get("identityVersion") != 1 and rec.get("assetClass") == "equity"
            and not b._cache.is_fresh_entry(b._wl_fund_cache.get(rec["instrumentId"]), ttl_seconds)
        ]
        if not needed:
            return b._wl_fund_cache

        us_recs = [r for r in needed if r.get("venueId") == "US"]
        cnhk_recs = [r for r in needed if r.get("venueId") in ("CN", "HK")]
        tw_recs = [r for r in needed if r.get("venueId") == "TW"]
        if us_recs:
            await self._fetch_us_fundamentals_batch(us_recs, ttl_seconds=ttl_seconds, timeout=timeout)
        if cnhk_recs:
            await self._fetch_cnhk_fundamentals_batch(cnhk_recs, ttl_seconds=ttl_seconds, timeout=timeout)
        if tw_recs:
            await self._fetch_tw_fundamentals_batch(tw_recs, ttl_seconds=ttl_seconds)
        return b._wl_fund_cache

    async def _fetch_tw_fundamentals_batch(
        self, tw_recs: list[dict[str, Any]], *, ttl_seconds: float
    ) -> None:
        b = self.board
        twse_src = b._tw._twse_source()
        if twse_src is None:
            return
        await asyncio.gather(
            b._tw._ensure_valuations(twse_src),
            b._tw._ensure_company_meta(twse_src),
            return_exceptions=True,
        )
        tw_rows = {
            str(r.get("symbol") or "").upper(): r
            for r in (b._tw_eod_snapshot.get("rows") or b._tw_snapshot.get("rows") or [])
        }
        for rec in tw_recs:
            sym = str(rec.get("symbol") or "").upper()
            val = b._tw_valuations.get(sym) or {}
            meta = b._tw_company_meta.get(sym) or {}
            row_ref = tw_rows.get(sym) or {}
            last_px = row_ref.get("last")
            issued = meta.get("issuedShares")
            cap = (float(last_px) * float(issued)) if (last_px and issued) else row_ref.get("cap")
            entry = {
                k: v for k, v in {
                    "pe": val.get("pe") if val.get("pe") is not None else row_ref.get("pe"),
                    "pb": val.get("pb") if val.get("pb") is not None else row_ref.get("pb"),
                    "dy": val.get("dy") if val.get("dy") is not None else row_ref.get("dy"),
                    "cap": cap,
                }.items() if v is not None
            }
            if entry:
                b._wl_fund_cache[rec["instrumentId"]] = {**entry, "_at": time.monotonic()}

    async def _fetch_us_fundamentals_batch(
        self, us_recs: list[dict[str, Any]], *, ttl_seconds: float, timeout: float
    ) -> None:
        b = self.board
        if not (b.market.ctx is not None and b._source_enabled("yfinance") and b._can_refresh(b.yahoo_chart_url)):
            return
        yf_entry = b.market.registry.entries.get("yfinance")
        if yf_entry is None or not hasattr(yf_entry.source, "_session"):
            return
        try:
            crumb, cookies = await asyncio.wait_for(yf_entry.source._session(), timeout=4.0)
        except (MarketError, OSError, TimeoutError, ValueError, RuntimeError):
            return
        if not crumb:
            return
        sem = asyncio.Semaphore(4)

        async def _us_one(rec: dict[str, Any]) -> None:
            ys = _to_yahoo_symbol(str(rec.get("symbol") or ""), "US")
            if not ys:
                return
            async with sem:
                await b._cache.fetch_entry(
                    b._wl_fund_cache,
                    rec["instrumentId"],
                    ttl_seconds,
                    lambda: self._load_us_fundamental(ys, crumb, cookies, timeout=timeout),
                    timeout=timeout,
                    task_namespace="wl_fund",
                )

        await asyncio.gather(*(_us_one(r) for r in us_recs[:15]), return_exceptions=True)

    async def _load_us_fundamental(
        self, ys: str, crumb: str, cookies: Any, *, timeout: float
    ) -> dict[str, Any]:
        data = await self.board.market.egress.json(
            "yfinance",
            f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/{ys}",
            params={"modules": "summaryDetail,defaultKeyStatistics,financialData", "crumb": crumb},
            cookies=cookies,
            timeout=timeout,
        )
        res0 = (((data or {}).get("quoteSummary") or {}).get("result") or [{}])[0] or {}
        sd, ks, fd = res0.get("summaryDetail") or {}, res0.get("defaultKeyStatistics") or {}, res0.get("financialData") or {}
        pe_t = _yahoo_raw(sd.get("trailingPE"))
        pe = pe_t if pe_t is not None else _yahoo_raw(sd.get("forwardPE"))
        pb = _yahoo_raw(ks.get("priceToBook"))
        roe_dec = _yahoo_raw(fd.get("returnOnEquity"))
        vol_s = _yahoo_raw(sd.get("volume"))
        vol = vol_s if vol_s is not None else _yahoo_raw(sd.get("regularMarketVolume"))
        rev_g, earn_g = _yahoo_raw(fd.get("revenueGrowth")), _yahoo_raw(fd.get("earningsGrowth"))
        fields = {
            "pe": round(pe, 2) if pe is not None else None,
            "pb": round(pb, 2) if pb is not None else None,
            "roe": round(roe_dec * 100.0, 2) if roe_dec is not None else None,
            "cap": _yahoo_raw(sd.get("marketCap")),
            "volume": vol,
            "revenue": _yahoo_raw(fd.get("totalRevenue")),
            "netIncome": _yahoo_raw(ks.get("netIncomeToCommon")),
            "revYoy": round(rev_g * 100.0, 1) if rev_g is not None else None,
            "netYoy": round(earn_g * 100.0, 1) if earn_g is not None else None,
        }
        return {k: v for k, v in fields.items() if v is not None}

    async def _fetch_cnhk_fundamentals_batch(
        self, cnhk_recs: list[dict[str, Any]], *, ttl_seconds: float, timeout: float
    ) -> None:
        b = self.board
        if not (b._source_enabled("eastmoney") and b._can_refresh(b.fin_summary_url)):
            return
        for rec in cnhk_recs[:10]:
            venue = str(rec.get("venueId") or "")
            secucode = str(rec.get("symbol") or "").upper()
            report_name = "RPT_F10_FN_MAININDICATOR" if venue == "CN" else "RPT_HKF10_FN_MAININDICATOR"

            async def _load_cnhk(rn: str = report_name, sc: str = secucode) -> dict[str, Any] | None:
                payload = await b.market.egress.json(
                    "eastmoney",
                    b.fin_summary_url,
                    params={
                        "reportName": rn, "columns": "ALL", "filter": f'(SECUCODE="{sc}")',
                        "pageNumber": "1", "pageSize": "2", "sortTypes": "-1", "sortColumns": "REPORT_DATE",
                    },
                    timeout=timeout,
                )
                raw_rows = ((payload or {}).get("result") or {}).get("data") or []
                if not (raw_rows and isinstance(raw_rows[0], dict)):
                    return None
                r0 = raw_rows[0]
                roe = next((v for k in ("ROEJQ", "ROE_AVG", "ROE_DILUTED", "ROEKCJQ") if (v := _opt_float(r0.get(k))) is not None), None)
                return {"roe": round(roe, 2)} if roe is not None else {}

            await b._cache.fetch_entry(
                b._wl_fund_cache, rec["instrumentId"], ttl_seconds, _load_cnhk, timeout=timeout, task_namespace="wl_fund"
            )
