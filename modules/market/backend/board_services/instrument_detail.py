"""Shared Instrument Detail service: synthetic fallback records, local candles/financials, and live enrichers."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
from talyx_sdk.i18n import language as active_language
from talyx_sdk.i18n import t

from .. import bars, calendars
from ..common import DAY_NS, NS, MarketError, iso_of_ns, now_ns
from ..intel import parse_eastmoney_financial_summary
from ..routing import in_worker
from ..store import SeriesKey
from .common import _opt_float, _to_yahoo_symbol, market_code_for_venue
from .constants import _MARKET_CALENDAR, KNOWN_BENCHMARK_NAMES
from .global_overview import _annualized_volatility_pct, _daily_date_text

logger = logging.getLogger(__name__)

_REV_METRICS = frozenset({
    "revenue", "revenues", "revenuefromcontractwithcustomerexcludingassessedtax",
    "salesrevenuenet", "salesrevenuegoodsnet", "revenuefromcontractwithcustomerincludingassessedtax",
    "total_operate_income", "operate_income",
})
_REV_YOY_METRICS = frozenset({"rev_yoy", "revenue_yoy", "totaloperaterevetz", "operate_income_yoy"})
_NET_METRICS = frozenset({
    "net_income", "netincomeloss", "profitloss",
    "netincomelossavailabletocommonstockholdersbasic", "parent_netprofit", "netprofit",
})
_NET_YOY_METRICS = frozenset({"net_yoy", "net_income_yoy", "parentnetprofittz", "netprofit_yoy"})


class InstrumentDetailService:
    """Explicit service powering ``BoardService.instrument_detail()``."""

    def __init__(self, board: Any) -> None:
        self.board = board

    async def instrument_detail(self, value: dict[str, Any]) -> dict[str, Any]:
        """Full shared Detail payload: live quote + intraday + ~120d daily candles, stats, financials, filings."""
        rec = await self._resolve_or_synthesize_record(value.get("instrumentId"), value.get("symbol"))
        if rec is None:
            return {"found": False, "instrument": None}

        result = await in_worker(self._build_local_payload, rec)
        venue = str(rec.get("venueId") or "")
        inst = result["instrument"]

        if inst.get("crypto"):
            await self._enrich_crypto_detail(rec, venue, result)
        else:
            await self._enrich_non_crypto_detail(rec, venue, result)

        self._attach_candle_stats(rec, result)
        if venue == "US" and rec.get("assetClass") == "equity":
            await self._enrich_us_fundamentals(rec, result)
        if not result["financials"] and venue in ("CN", "HK") and rec.get("assetClass") == "equity":
            await self._enrich_cnhk_financials(rec, venue, result)
        await self._enrich_filings(rec, result)
        return result

    async def _resolve_or_synthesize_record(self, inst_id: Any, sym: Any) -> dict[str, Any] | None:
        b = self.board
        rec = await in_worker(b.market.identity.record, inst_id) if inst_id else None
        if rec is None and sym:
            try:
                rec = await b.market.public.record(sym)
            except (MarketError, ValueError, KeyError):
                rec = None
        if rec is not None or not sym:
            return rec
        raw_s = str(sym).strip()
        if ":" in raw_s:
            v, _, c = raw_s.partition(":")
            mkt_c = "FX" if v.upper() == "FX" else "CR"
            return {
                "instrumentId": None, "symbol": c, "venueId": v,
                "identityVersion": 1 if mkt_c == "CR" else 2,
                "assetClass": "crypto" if mkt_c == "CR" else "fx",
                "marketType": "swap" if ":" in c else "spot" if mkt_c == "CR" else None,
                "base": c.split("/", 1)[0].upper() if "/" in c else None,
                "currency": "USD", "calendarId": "24_7", "name": c,
            }
        v = (
            "CN" if raw_s.endswith((".SH", ".SZ", ".BJ"))
            else "HK" if raw_s.endswith(".HK")
            else "FX" if raw_s.endswith("=X") or raw_s.upper() == "DX-Y.NYB"
            else "US"
        )
        return {
            "instrumentId": None, "symbol": raw_s, "venueId": v, "identityVersion": 2,
            "assetClass": "index" if raw_s.startswith("^") or raw_s.upper() == "DX-Y.NYB" else "fx" if v == "FX" or raw_s.endswith("=F") else "equity",
            "currency": "CNY" if v == "CN" else "HKD" if v == "HK" else "USD",
            "calendarId": _MARKET_CALENDAR.get(v, "XNYS"), "name": raw_s,
        }

    def _build_local_payload(self, rec: dict[str, Any]) -> dict[str, Any]:
        iid = rec.get("instrumentId")
        summary = self._build_local_summary(rec, iid)
        session_scope = "continuous" if rec.get("identityVersion") == 1 else "regular"
        daily_candles: list[dict[str, Any]] = []
        intra_bars: list[dict[str, Any]] = []
        fin_rows: list[dict[str, Any]] = []
        linked_events: list[dict[str, Any]] = []
        derivs: dict[str, Any] = {"funding8h": None, "fundingAnnual": None, "oi": None, "oiUsd": False}

        if iid:
            daily_candles, intra_bars = self._load_local_candles(rec, iid, session_scope)
            fin_rows = self._load_local_financials(iid)
            linked_events = self._query_local_filings(rec, iid, bool(summary.get("crypto")))
            if rec.get("marketType") == "swap":
                derivs = self._load_local_derivatives(iid, summary)

        return {
            "found": True,
            "instrument": {**summary, **derivs},
            "daily": daily_candles,
            "intraday": intra_bars,
            "financials": fin_rows,
            "filings": [self._format_filing(ev) for ev in linked_events],
        }

    def _build_local_summary(self, rec: dict[str, Any], iid: str | None) -> dict[str, Any]:
        if iid:
            summary = self.board._local_summary(rec)
        else:
            venue = str(rec.get("venueId") or "")
            mkt_code = market_code_for_venue(venue)
            full_sym = f"{venue}:{rec['symbol']}" if mkt_code in ("CR", "FX") else rec["symbol"]
            summary = {
                "instrumentId": None, "symbol": full_sym, "code": full_sym, "name": rec.get("name") or full_sym,
                "base": rec.get("base"), "venue": venue, "market": mkt_code,
                "kind": "index" if rec.get("assetClass") == "index" else "fx" if mkt_code == "FX" else "perp" if rec.get("marketType") == "swap" else "spot" if mkt_code == "CR" else "equity",
                "ccy": rec.get("currency") or "USD", "dp": 4 if mkt_code == "FX" else 2, "last": None, "prev": None, "pct": None,
                "turnover": None, "volume": None, "spark": [], "sym": mkt_code in ("US", "CR"),
                "crypto": mkt_code == "CR", "industry": "", "closed": False,
            }
        sym_lookup = str(rec.get("symbol") or "").upper()
        full_lookup = f"{str(rec.get('venueId') or '').upper()}:{sym_lookup}"
        known_label = KNOWN_BENCHMARK_NAMES.get(sym_lookup) or KNOWN_BENCHMARK_NAMES.get(full_lookup)
        if known_label:
            summary["name"] = t(known_label)
        return summary

    def _load_local_candles(
        self, rec: dict[str, Any], iid: str, session_scope: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        store = self.board.market.store
        daily_candles: list[dict[str, Any]] = []
        d_key = SeriesKey(iid, "ohlcv", "last", session_scope, "1d")
        d_cols = store.last_rows(d_key, None, 120)
        if d_cols and len(d_cols.get("time", ())):
            cal = str(rec.get("calendarId") or "24_7")
            if rec.get("identityVersion") != 1 and rec.get("assetClass") in ("equity", "fund", None):
                ev_t, ev_r, ev_d = self.board.market.actions.factors(iid, d_key, cal, int(d_cols["time"][0]), None)
                if len(ev_t):
                    d_cols = bars.adjust(d_cols, ev_t, ev_r, ev_d, "split_dividend", "latest")
            for i in range(len(d_cols["time"])):
                daily_candles.append({
                    "t": _daily_date_text(cal, int(d_cols["time"][i])),
                    "o": float(d_cols["open"][i]), "h": float(d_cols["high"][i]),
                    "l": float(d_cols["low"][i]), "c": float(d_cols["close"][i]),
                    "v": float(d_cols["volume"][i]) if np.isfinite(d_cols["volume"][i]) else 0.0,
                })

        intra_bars: list[dict[str, Any]] = []
        for tf in ("1m", "5m", "15m", "1h"):
            i_cols = store.last_rows(SeriesKey(iid, "ohlcv", "last", session_scope, tf), None, 288)
            if i_cols and len(i_cols.get("time", ())):
                for i in range(len(i_cols["time"])):
                    intra_bars.append({
                        "t": iso_of_ns(int(i_cols["time"][i])),
                        "c": float(i_cols["close"][i]),
                        "v": float(i_cols["volume"][i]) if np.isfinite(i_cols["volume"][i]) else 0.0,
                    })
                break
        return daily_candles, intra_bars

    def _load_local_financials(self, iid: str) -> list[dict[str, Any]]:
        fin_doc = self.board.market.research.stored(iid, "financials")
        if not (fin_doc and fin_doc.get("rows")):
            return []
        by_period: dict[tuple[str, str], dict[str, Any]] = {}
        for r in fin_doc["rows"]:
            raw_met = str(r.get("metric") or "").strip().lower()
            if ":" in raw_met:
                prefix, _, met = raw_met.partition(":")
                if prefix == "dei":
                    continue
            else:
                met = raw_met
            val = _opt_float(r.get("value"))
            if val is None:
                continue
            is_rev = met in _REV_METRICS
            is_rev_yoy = met in _REV_YOY_METRICS
            is_net = met in _NET_METRICS
            is_net_yoy = met in _NET_YOY_METRICS
            if not (is_rev or is_rev_yoy or is_net or is_net_yoy):
                continue
            p_end = iso_of_ns(int(r["periodEnd"]))[:10] if str(r.get("periodEnd", "")).isdigit() else str(r.get("periodEnd") or "")[:10]
            if not p_end:
                continue
            scope = "single_quarter" if str(r.get("periodKind") or "FQ") == "FQ" else "cumulative"
            slot = by_period.setdefault((p_end, scope), {
                "periodEnd": p_end, "periodLabel": p_end, "periodScope": scope,
                "reportedDate": iso_of_ns(int(r["knownAt"]))[:10] if str(r.get("knownAt", "")).isdigit() else p_end,
                "revenue": None, "revenueYoY": None, "netIncome": None, "netIncomeYoY": None,
            })
            if is_rev and (slot["revenue"] is None or met in ("revenue", "revenues")):
                slot["revenue"] = val
            elif is_rev_yoy:
                slot["revenueYoY"] = val
            elif is_net and (slot["netIncome"] is None or met in ("net_income", "netincomeloss")):
                slot["netIncome"] = val
            elif is_net_yoy:
                slot["netIncomeYoY"] = val
        return sorted(by_period.values(), key=lambda x: x["periodEnd"], reverse=True)[:8]

    def _query_local_filings(self, rec: dict[str, Any], iid: str, is_crypto: bool) -> list[dict[str, Any]]:
        coins = [str(rec["base"]).upper()] if rec.get("base") else None
        ev_kinds = ["filing", "news"] if is_crypto else ["filing", "earnings"]
        excl_provs = (
            [s["id"] for s in self.board.market.intel.store.provider_switches(active_language()) if not s["enabled"]]
            if is_crypto else None
        )
        return self.board.market.intel.store.query(
            kinds=ev_kinds, instrument_ids=[iid], coins=coins, exclude_providers=excl_provs, limit=15
        )

    def _load_local_derivatives(self, iid: str, summary: dict[str, Any]) -> dict[str, Any]:
        store = self.board.market.store
        funding_8h: float | None = None
        funding_annual: float | None = None
        oi_val: float | None = None
        oi_usd = False
        f_cols = store.last_rows(SeriesKey(iid, "funding_rate", "last", "continuous", None), None, 1)
        if f_cols and len(f_cols.get("rate", ())):
            rate = float(f_cols["rate"][-1])
            iv_h = float(f_cols["intervalHours"][-1]) if "intervalHours" in f_cols and len(f_cols["intervalHours"]) else 8.0
            funding_8h = round(rate * (8.0 / max(iv_h, 1.0)) * 100.0, 4)
            funding_annual = round(funding_8h * 3.0 * 365.0, 2)
        oi_cols = store.last_rows(SeriesKey(iid, "open_interest", "last", "continuous", None), None, 1)
        if oi_cols:
            vq, vv = oi_cols.get("valueQuote"), oi_cols.get("value")
            if vq is not None and len(vq) and np.isfinite(vq[-1]) and float(vq[-1]) > 0:
                oi_val, oi_usd = float(vq[-1]), True
            elif vv is not None and len(vv) and np.isfinite(vv[-1]):
                raw_oi = float(vv[-1])
                if summary.get("last") is not None and summary["last"] > 0:
                    oi_val, oi_usd = raw_oi * summary["last"], True
                else:
                    oi_val = raw_oi
        return {"funding8h": funding_8h, "fundingAnnual": funding_annual, "oi": oi_val, "oiUsd": oi_usd}

    async def _enrich_crypto_detail(self, rec: dict[str, Any], venue: str, result: dict[str, Any]) -> None:
        b = self.board
        inst = result["instrument"]
        mtype_c = "swap" if rec.get("marketType") == "swap" else "spot"
        full_sym_c = f"{venue}:{rec['symbol']}"
        matched_tk = next(
            (r for r in (b._crypto_snapshots.get((venue, mtype_c)) or [])
             if r.get("symbol") == full_sym_c or r.get("name") == rec["symbol"]),
            None,
        )
        if matched_tk:
            for fk in ("last", "prev", "pct", "volume", "turnover", "funding8h", "fundingAnnual"):
                if matched_tk.get(fk) is not None:
                    inst[fk] = matched_tk[fk]
        entry = b.market.registry.entries.get(venue) if b._source_enabled(venue) else None
        if entry is not None and b.market.ctx is not None:
            await self._fetch_ccxt_detail_candles(entry, venue, rec, result)
        cg_bundle = await b._fetch_coingecko_bundle(wait=True, timeout=4.0)
        base = str(rec.get("base") or rec["symbol"].split("/", 1)[0]).upper()
        cg_coin = (cg_bundle.get("bySymbol") or {}).get(base)
        if cg_coin:
            for fk in ("marketCap", "fdv", "circulatingSupply", "totalSupply"):
                inst[fk] = cg_coin.get(fk)
            inst["attribution"] = cg_bundle.get("attribution")

    async def _fetch_ccxt_detail_candles(
        self, entry: Any, venue: str, rec: dict[str, Any], result: dict[str, Any]
    ) -> None:
        import ccxt

        inst = result["instrument"]
        try:
            client = entry.source.client(venue, "production")
            await entry.source.markets(venue, "production")
            ccxt_sym = rec["symbol"]
            if not result["daily"]:
                raw_d = await client.fetch_ohlcv(ccxt_sym, "1d", limit=120)
                for row_o in raw_d or []:
                    result["daily"].append({
                        "t": iso_of_ns(int(row_o[0]) * 1_000_000)[:10],
                        "o": float(row_o[1]), "h": float(row_o[2]), "l": float(row_o[3]),
                        "c": float(row_o[4]), "v": float(row_o[5] or 0.0),
                    })
            if not result["intraday"]:
                raw_i = await client.fetch_ohlcv(ccxt_sym, "15m", limit=96)
                for row_o in raw_i or []:
                    result["intraday"].append({
                        "t": iso_of_ns(int(row_o[0]) * 1_000_000),
                        "c": float(row_o[4]), "v": float(row_o[5] or 0.0),
                    })
            if inst.get("last") is None and result["daily"]:
                inst["last"] = result["daily"][-1]["c"]
                if len(result["daily"]) >= 2 and result["daily"][-2]["c"] > 0:
                    inst["prev"] = result["daily"][-2]["c"]
                    inst["pct"] = round((inst["last"] / result["daily"][-2]["c"] - 1.0) * 100.0, 2)
        except (MarketError, OSError, TimeoutError, ValueError, TypeError, RuntimeError, ccxt.BaseError) as exc:
            logger.debug("Live crypto detail fallback failed for %s: %s", rec.get("symbol"), exc)

    async def _enrich_non_crypto_detail(self, rec: dict[str, Any], venue: str, result: dict[str, Any]) -> None:
        from ..sources.precious import canonical_precious_code

        b = self.board
        p_code = canonical_precious_code(str(rec.get("symbol") or "")) if venue.upper() == "FX" else None
        if p_code:
            await self._enrich_precious_detail(p_code, result)
            return
        ys = _to_yahoo_symbol(str(rec.get("symbol") or ""), venue)
        if ys and b._source_enabled("yfinance") and b._can_refresh(b.yahoo_chart_url):
            await self._enrich_yahoo_detail(rec, ys, result)

    async def _enrich_precious_detail(self, p_code: str, result: dict[str, Any]) -> None:
        b = self.board
        inst = result["instrument"]
        pq = await b._fetch_precious_bbo(p_code, force=False)
        if pq and pq.get("last") is not None:
            for fk in ("last", "bid", "ask", "spread"):
                inst[fk] = pq.get(fk)
        duk_entry = b.market.registry.entries.get("dukascopy") if b._source_enabled("dukascopy") else None
        if duk_entry is None or b.market.ctx is None:
            return
        duk = duk_entry.source
        now_t = now_ns()
        try:
            if not result["daily"]:
                daily_all = await b._fetch_precious_daily_paginated(
                    duk, p_code, now_t - 180 * DAY_NS, now_t, timeout=15.0, max_synth_days=30
                )
                result["daily"] = daily_all[-120:]
                if len(result["daily"]) >= 2 and inst.get("last") is not None:
                    today_iso = _daily_date_text(calendars.FX_24_5, now_t)
                    prior = [r for r in result["daily"] if r["t"] < today_iso]
                    prev_c = prior[-1]["c"] if prior else result["daily"][-2]["c"]
                    inst["prev"] = prev_c
                    if prev_c > 0:
                        inst["pct"] = round((inst["last"] / prev_c - 1.0) * 100.0, 2)
            if not result["intraday"]:
                today_d = datetime.fromtimestamp(now_t // NS, UTC).date()
                ic = await asyncio.wait_for(duk._day_1m(p_code, 1000.0, today_d), timeout=3.5)
                if ic is None or not len(ic.get("time", ())):
                    ic = await asyncio.wait_for(duk._day_1m(p_code, 1000.0, today_d - timedelta(days=1)), timeout=3.5)
                if ic is not None and len(ic.get("time", ())):
                    step = max(1, len(ic["time"]) // 140)
                    for i in range(0, len(ic["time"]), step):
                        result["intraday"].append({
                            "t": iso_of_ns(int(ic["time"][i])),
                            "c": round(float(ic["close"][i]), 4),
                            "v": float(ic["volume"][i]),
                        })
        except (MarketError, OSError, TimeoutError, ValueError, RuntimeError):
            pass

    async def _enrich_yahoo_detail(self, rec: dict[str, Any], ys: str, result: dict[str, Any]) -> None:
        b = self.board
        if not result["daily"]:
            try:
                d_data = await b.market.egress.json(
                    "yfinance", f"{b.yahoo_chart_url}/{ys}", params={"range": "6mo", "interval": "1d"}, timeout=8.0
                )
                res = (((d_data or {}).get("chart") or {}).get("result") or [{}])[0]
                ts_list = res.get("timestamp") or []
                q = (((res.get("indicators") or {}).get("quote") or [{}])[0])
                cal = str(rec.get("calendarId") or "24_7")
                for i, ts in enumerate(ts_list):
                    c = q.get("close", [None])[i] if i < len(q.get("close") or []) else None
                    if c is None or c != c:
                        continue
                    o = q.get("open", [None])[i] if i < len(q.get("open") or []) else c
                    h = q.get("high", [None])[i] if i < len(q.get("high") or []) else c
                    lo = q.get("low", [None])[i] if i < len(q.get("low") or []) else c
                    v = q.get("volume", [0.0])[i] if i < len(q.get("volume") or []) else 0.0
                    result["daily"].append({
                        "t": _daily_date_text(cal, int(ts) * NS),
                        "o": round(float(o if o is not None else c), 4),
                        "h": round(float(h if h is not None else c), 4),
                        "l": round(float(lo if lo is not None else c), 4),
                        "c": round(float(c), 4), "v": float(v or 0.0),
                    })
                result["daily"] = result["daily"][-120:]
            except (MarketError, OSError, TimeoutError, ValueError, RuntimeError):
                pass
        if not result["intraday"]:
            await self._enrich_yahoo_intraday(ys, result)

    async def _enrich_yahoo_intraday(self, ys: str, result: dict[str, Any]) -> None:
        b = self.board
        inst = result["instrument"]
        try:
            i_data = await b.market.egress.json(
                "yfinance", f"{b.yahoo_chart_url}/{ys}", params={"range": "1d", "interval": "5m"}, timeout=6.0
            )
            res = (((i_data or {}).get("chart") or {}).get("result") or [{}])[0]
            meta = res.get("meta") or {}
            q = (((res.get("indicators") or {}).get("quote") or [{}])[0])
            for i, ts in enumerate(res.get("timestamp") or []):
                c = q.get("close", [None])[i] if i < len(q.get("close") or []) else None
                if c is None or c != c:
                    continue
                v = q.get("volume", [0.0])[i] if i < len(q.get("volume") or []) else 0.0
                result["intraday"].append({"t": iso_of_ns(int(ts) * NS), "c": round(float(c), 4), "v": float(v or 0.0)})
            live_px = _opt_float(meta.get("regularMarketPrice"))
            prev_px = _opt_float(meta.get("regularMarketPreviousClose") or meta.get("previousClose") or meta.get("chartPreviousClose"))
            if live_px is not None:
                inst["last"] = live_px
                if prev_px and prev_px > 0:
                    inst["prev"] = prev_px
                    inst["pct"] = round((live_px / prev_px - 1.0) * 100.0, 2)
            for mk, fk in (("regularMarketOpen", "open"), ("regularMarketDayHigh", "high"), ("regularMarketDayLow", "low"), ("regularMarketVolume", "volume")):
                mv = _opt_float(meta.get(mk))
                if mv is not None and inst.get(fk) is None:
                    inst[fk] = mv
        except (MarketError, OSError, TimeoutError, ValueError, RuntimeError):
            pass

    @staticmethod
    def _attach_candle_stats(rec: dict[str, Any], result: dict[str, Any]) -> None:
        if not result["daily"]:
            return
        inst = result["instrument"]
        latest_c = result["daily"][-1]
        for fk, ck in (("open", "o"), ("high", "h"), ("low", "l")):
            if inst.get(fk) is None:
                inst[fk] = latest_c[ck]
        if inst.get("prev") is None and len(result["daily"]) >= 2:
            inst["prev"] = result["daily"][-2]["c"]
        if inst.get("volume") is None and latest_c.get("v"):
            inst["volume"] = latest_c["v"]
        if inst.get("turnover") is None and inst.get("volume") and inst.get("last"):
            inst["turnover"] = inst["volume"] * inst["last"]
        vol_pct = _annualized_volatility_pct(result["daily"], is_crypto=(rec.get("identityVersion") == 1))
        if vol_pct is not None:
            inst["volatility"] = vol_pct

    async def _enrich_us_fundamentals(self, rec: dict[str, Any], result: dict[str, Any]) -> None:
        b = self.board
        inst = result["instrument"]
        us_sym = str(rec.get("symbol") or "").upper()
        if inst.get("cap") is None and b._us_all_snapshot:
            match_us = next((r for r in b._us_all_snapshot if r.get("code") == us_sym), None)
            if match_us:
                inst["cap"] = match_us.get("cap")
                inst["marketCap"] = match_us.get("marketCap")
                if inst.get("volume") is None:
                    inst["volume"] = match_us.get("volume")
                if inst.get("turnover") is None:
                    inst["turnover"] = match_us.get("turnover")
        if rec.get("instrumentId") and (inst.get("pe") is None or inst.get("roe") is None or inst.get("revenue") is None):
            try:
                await b._fetch_watchlist_fundamentals_cache([rec], timeout=3.5)
                cfund = b._wl_fund_cache.get(rec["instrumentId"])
                if cfund:
                    for fk in ("pe", "pb", "roe", "cap", "revenue", "netIncome", "revYoy", "netYoy"):
                        if inst.get(fk) is None and cfund.get(fk) is not None:
                            inst[fk] = cfund[fk]
            except (MarketError, OSError, TimeoutError, ValueError, RuntimeError):
                pass

    async def _enrich_cnhk_financials(self, rec: dict[str, Any], venue: str, result: dict[str, Any]) -> None:
        b = self.board
        if not (b._source_enabled("eastmoney") and b._can_refresh(b.fin_summary_url)):
            return
        try:
            secucode = str(rec.get("symbol") or "").upper()
            report_name = "RPT_F10_FN_MAININDICATOR" if venue == "CN" else "RPT_HKF10_FN_MAININDICATOR"
            payload = await b.market.egress.json(
                "eastmoney",
                b.fin_summary_url,
                params={
                    "reportName": report_name, "columns": "ALL", "filter": f'(SECUCODE="{secucode}")',
                    "pageNumber": "1", "pageSize": "8", "sortTypes": "-1", "sortColumns": "REPORT_DATE",
                },
                timeout=10.0,
            )
            parsed = parse_eastmoney_financial_summary(payload, market=venue, period_scope="auto")
            if parsed:
                result["financials"] = parsed[:8]
        except (MarketError, OSError, TimeoutError, ValueError, RuntimeError) as exc:
            logger.debug("Eastmoney financial summary fallback failed for %s: %s", rec.get("symbol"), exc)

    async def _enrich_filings(self, rec: dict[str, Any], result: dict[str, Any]) -> None:
        b = self.board
        if result["instrument"].get("crypto"):
            await self._enrich_crypto_filings(rec, result)
        elif not result["filings"] and rec.get("instrumentId"):
            await b.market.intel.refresh_instrument_filings_if_stale(rec, wait=True)
            coins = [str(rec["base"]).upper()] if rec.get("base") else None
            linked = await in_worker(
                b.market.intel.store.query,
                kinds=["filing", "earnings"], instrument_ids=[rec["instrumentId"]], coins=coins, limit=15,
            )
            result["filings"] = [self._format_filing(ev) for ev in linked]

    async def _enrich_crypto_filings(self, rec: dict[str, Any], result: dict[str, Any]) -> None:
        b = self.board
        intel = b.market.intel
        base_coin = str(rec.get("base") or str(rec.get("symbol") or "").split("/", 1)[0]).upper() or None
        coins = [base_coin] if base_coin else None
        inst_ids = [rec["instrumentId"]] if rec.get("instrumentId") else None
        lang = active_language()
        disabled_provs = [s["id"] for s in intel.store.provider_switches(lang) if not s["enabled"]]
        if not result["filings"] and coins and not inst_ids:
            linked = await in_worker(
                intel.store.query, kinds=["filing", "news"], coins=coins, exclude_providers=disabled_provs, limit=15
            )
            result["filings"] = [self._format_filing(ev) for ev in linked]
        if len(result["filings"]) >= 3 or not (inst_ids or coins):
            return
        await b._await_bounded(
            asyncio.gather(
                intel.refresh_flashes_if_stale(lang, wait=True),
                intel.refresh_instrument_filings_if_stale(rec, wait=True),
                return_exceptions=True,
            ),
            3.5,
        )
        linked = await in_worker(
            intel.store.query,
            kinds=["filing", "news"], instrument_ids=inst_ids, coins=coins, exclude_providers=disabled_provs, limit=15,
        )
        if len(linked) < 3 and base_coin and intel._can_refresh(intel.yahoo_symbol_rss_url) and (
            not lang.lower().startswith("zh") or len(linked) == 0
        ):
            try:
                await asyncio.wait_for(intel.fetch_yahoo_symbol_news(f"{base_coin}-USD", coin=base_coin), timeout=3.0)
            except (TimeoutError, MarketError, OSError, ValueError):
                pass
            linked = await in_worker(
                intel.store.query,
                kinds=["filing", "news"], instrument_ids=inst_ids, coins=coins, exclude_providers=disabled_provs, limit=15,
            )
        result["filings"] = [self._format_filing(ev) for ev in linked]

    @staticmethod
    def _format_filing(ev: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": ev["id"], "date": ev["time"][5:10], "title": ev["title"],
            "provider": ev["provider"], "url": ev.get("url"),
        }
