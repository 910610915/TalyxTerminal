"""Shared Instrument Detail service: synthetic fallback records, local candles/financials, and live enrichers."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
from talyx_sdk.i18n import language as active_language
from talyx_sdk.i18n import t

from vocabulary.instruments import MarketInstrument, ohlcv_series

from .. import bars, calendars, crypto_aggregate
from ..common import DAY_NS, NS, MarketError, default_session_scope_for, iso_of_ns, now_ns
from ..intel import parse_eastmoney_financial_summary
from ..routing import FREE_BILLING, in_worker
from ..sources import crypto_derivatives
from ..sources.precious import (
    canonical_precious_code,
    precious_point_scale,
    precious_price_decimals,
)
from ..store import SeriesKey
from .common import _opt_float, _to_yahoo_symbol, market_code_for_venue
from .constants import _MARKET_CALENDAR, KNOWN_BENCHMARK_NAMES
from .global_overview import _annualized_volatility_pct, _daily_date_text

logger = logging.getLogger(__name__)

_REV_METRICS = frozenset({
    "revenue_q", "revenue", "revenues", "revenuefromcontractwithcustomerexcludingassessedtax",
    "salesrevenuenet", "salesrevenuegoodsnet", "revenuefromcontractwithcustomerincludingassessedtax",
    "total_operate_income", "operate_income",
})
_REV_YOY_METRICS = frozenset({"rev_yoy", "revenue_yoy", "totaloperaterevetz", "operate_income_yoy"})
_NET_METRICS = frozenset({
    "net_income_q", "net_income", "netincomeloss", "profitloss",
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

        result = await in_worker(
            self._build_local_payload,
            rec,
            include_global_oi_share=(rec.get("assetClass") != "crypto"),
        )
        intraday_fresh = bool(result.pop("_intradayFresh", False))
        venue = str(rec.get("venueId") or "")
        inst = result["instrument"]

        # Tier 2: when local store lacks fresh intraday bars, attempt normal market.data fill (billing="free").
        if not intraday_fresh and rec.get("instrumentId"):
            filled_pts, filled_fresh = await self._fill_intraday_via_market_data(rec)
            if filled_pts:
                result["intraday"] = filled_pts
                intraday_fresh = filled_fresh

        if inst.get("crypto"):
            await self._enrich_crypto_detail(rec, venue, result)
        else:
            await self._enrich_non_crypto_detail(rec, venue, result, intraday_fresh=intraday_fresh)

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
            else "TW" if (raw_s.endswith((".TW", ".TWO")) or raw_s.upper() in ("^TWII", "^TPEX"))
            else "FX" if raw_s.endswith("=X") or raw_s.upper() == "DX-Y.NYB"
            else "US"
        )
        return {
            "instrumentId": None, "symbol": raw_s, "venueId": v, "identityVersion": 2,
            "assetClass": "index" if raw_s.startswith("^") or raw_s.upper() == "DX-Y.NYB" else "fx" if v == "FX" or raw_s.endswith("=F") else "equity",
            "currency": "CNY" if v == "CN" else "HKD" if v == "HK" else "TWD" if v == "TW" else "USD",
            "calendarId": _MARKET_CALENDAR.get(v, "XNYS"), "name": raw_s,
        }

    def _build_local_payload(
        self, rec: dict[str, Any], *, include_global_oi_share: bool = True
    ) -> dict[str, Any]:
        iid = rec.get("instrumentId")
        summary = self._build_local_summary(rec, iid)
        session_scope = default_session_scope_for(rec)
        daily_candles: list[dict[str, Any]] = []
        intra_bars: list[dict[str, Any]] = []
        intraday_fresh = False
        fin_rows: list[dict[str, Any]] = []
        linked_events: list[dict[str, Any]] = []
        derivs: dict[str, Any] = {
            "funding8h": None,
            "fundingAnnual": None,
            "oi": None,
            "oiUsd": False,
            "basisPct": None,
            "ratios": {},
            "liq24hUsd": None,
            "liqLong24hUsd": None,
            "liqShort24hUsd": None,
            "liqPartialHours": None,
            "liqPartialUsd": None,
            "globalOiShare": None,
        }

        if iid:
            daily_candles, intra_bars, intraday_fresh = self._load_local_candles(rec, iid, session_scope)
            fin_rows = self._load_local_financials(iid)
            linked_events = self._query_local_filings(rec, iid, bool(summary.get("crypto")))
            if rec.get("marketType") in ("swap", "perpetual"):
                derivs = self._load_local_derivatives(
                    iid, summary, rec=rec, include_global_oi_share=include_global_oi_share
                )

        return {
            "found": True,
            "instrument": {**summary, **derivs},
            "daily": daily_candles,
            "intraday": intra_bars,
            "_intradayFresh": intraday_fresh,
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
                "turnover": None, "volume": None, "spark": [], "intradaySpark": [], "dailySpark": [], "sym": mkt_code in ("US", "CR"),
                "crypto": mkt_code == "CR", "industry": "", "closed": False,
            }
        sym_lookup = str(rec.get("symbol") or "").upper()
        full_lookup = f"{str(rec.get('venueId') or '').upper()}:{sym_lookup}"
        known_label = KNOWN_BENCHMARK_NAMES.get(sym_lookup) or KNOWN_BENCHMARK_NAMES.get(full_lookup)
        if known_label:
            summary["name"] = t(known_label)
        summary["marketType"] = rec.get("marketType")
        summary["assetClass"] = rec.get("assetClass")
        summary["supportsPriceBasis"] = self._supports_price_basis(rec)
        return summary

    def _supports_price_basis(self, rec: dict[str, Any]) -> bool:
        """True only when Market coverage or derivative contract metadata actually supports mark/index price bases."""
        mtype = str(rec.get("marketType") or "").lower()
        registry = getattr(self.board.market, "registry", None)
        if registry is not None:
            bases = registry.price_bases(rec, "bars", history=True)
            if bases:
                return "mark" in bases or "index" in bases
        return rec.get("identityVersion") == 1 and mtype in ("swap", "perpetual", "future")

    @staticmethod
    def _latest_session_bounds(calendar_id: str, now_t: int) -> tuple[int, np.datetime64 | None]:
        """Return ``(session_open_ns, latest_trading_day)`` for the latest session started at or before ``now_t``."""
        cal = calendars.canonical(calendar_id or "24_7")
        if cal == calendars.CONTINUOUS:
            return now_t - DAY_NS, None
        today = datetime.fromtimestamp(now_t // NS, UTC).date()
        try:
            sess = calendars.sessions(cal, today - timedelta(days=14), today + timedelta(days=1))
            started = [s for s in (sess.get("sessions") or ()) if int(s["open"]) <= now_t]
            if started:
                last_s = started[-1]
                open_ns = int(last_s["open"])
                day = calendars.trading_day(cal, np.asarray([open_ns], dtype=np.int64))[0]
                return open_ns, day
        except (ValueError, KeyError, RuntimeError):
            pass
        return now_t - DAY_NS, None

    def _clip_intraday_columns(
        self, rec: dict[str, Any], cols: dict[str, np.ndarray], *, now_t: int | None = None
    ) -> tuple[list[dict[str, Any]], bool]:
        """Clip local/filled intraday OHLCV columns strictly to the latest single trading day (or 24h for 24/7)."""
        times = cols.get("time")
        if times is None or not len(times):
            return [], False
        t_arr = np.asarray(times, dtype=np.int64)
        closes = np.asarray(cols["close"], dtype=np.float64)
        vols = np.asarray(cols["volume"], dtype=np.float64) if "volume" in cols else np.zeros(len(t_arr), dtype=np.float64)
        cal = str(rec.get("calendarId") or "24_7")
        now_val = now_ns() if now_t is None else now_t

        if calendars.canonical(cal) == calendars.CONTINUOUS:
            latest_t = int(t_arr[-1])
            mask = t_arr >= (latest_t - DAY_NS)
            is_fresh = latest_t >= (now_val - 2 * 3600 * NS)
        else:
            days = calendars.trading_day(cal, t_arr)
            latest_day = days[-1]
            mask = days == latest_day
            _open_ns, expected_day = self._latest_session_bounds(cal, now_val)
            is_fresh = expected_day is None or latest_day >= expected_day

        idx = np.flatnonzero(mask)
        if not len(idx):
            return [], False
        points: list[dict[str, Any]] = []
        for i in idx.tolist():
            c_val = float(closes[i])
            if not np.isfinite(c_val):
                continue
            v_val = float(vols[i]) if np.isfinite(vols[i]) else 0.0
            points.append({
                "t": iso_of_ns(int(t_arr[i])),
                "c": c_val,
                "v": max(0.0, v_val),
            })
        return points, is_fresh and len(points) >= 2

    def _load_local_candles(
        self, rec: dict[str, Any], iid: str, session_scope: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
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
        intraday_fresh = False
        for tf in ("1m", "5m", "15m"):
            i_cols = store.last_rows(SeriesKey(iid, "ohlcv", "last", session_scope, tf), None, 1500)
            if i_cols and len(i_cols.get("time", ())):
                clipped, fresh = self._clip_intraday_columns(rec, i_cols)
                if clipped:
                    intra_bars = clipped
                    intraday_fresh = fresh
                    break
        return daily_candles, intra_bars, intraday_fresh

    async def _fill_intraday_via_market_data(self, rec: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
        """Tier 2: Fill latest 1 trading day of minute OHLCV via ``market.data`` with ``billing='free'``."""
        b = self.board
        iid = rec.get("instrumentId")
        if not iid:
            return [], False
        session_scope = default_session_scope_for(rec)
        now_t = now_ns()
        cal = str(rec.get("calendarId") or "24_7")
        session_open, _expected_day = self._latest_session_bounds(cal, now_t)
        try:
            model = MarketInstrument.from_wire(rec)
            for tf in ("1m", "5m", "15m"):
                ranked = b.market.registry.rank(rec, "bars", tf, history=True)
                free_ranked = [
                    sid for sid, _r in ranked
                    if not getattr(b.market.registry.entry(sid).source, "usage_billed", False)
                ]
                if not free_ranked:
                    continue
                series = ohlcv_series(model, tf, session_scope=session_scope, adjustment="raw")
                try:
                    plan = await in_worker(b.market.data.plan, rec, series, session_open)
                except MarketError:
                    continue
                if plan.source_id is None or plan.source_id.startswith("import:"):
                    continue
                entry = b.market.registry.entries.get(plan.source_id)
                if entry is None or getattr(entry.source, "usage_billed", False):
                    continue
                try:
                    await asyncio.wait_for(
                        b.market.data.fill(plan, session_open, now_t, billing=FREE_BILLING, limit=4),
                        timeout=4.0,
                    )
                except (MarketError, TimeoutError, OSError, ValueError, RuntimeError):
                    continue
                cols = await in_worker(b.market.store.last_rows, plan.key, None, 1500)
                if cols and len(cols.get("time", ())):
                    clipped, fresh = self._clip_intraday_columns(rec, cols, now_t=now_t)
                    if len(clipped) >= 2:
                        return clipped, fresh
        except (MarketError, ValueError, TypeError, RuntimeError):
            return [], False
        return [], False

    def _load_local_financials(self, iid: str) -> list[dict[str, Any]]:
        fin_doc = self.board.market.research.stored(iid, "financials", pit_mode="statutory_lag")
        if not (fin_doc and fin_doc.get("rows")):
            return []
        by_period: dict[tuple[str, str], dict[str, Any]] = {}
        ranks: dict[tuple[str, str], dict[str, int]] = {}
        for r in fin_doc["rows"]:
            raw_met = str(r.get("metric") or "").strip().lower()
            if r.get("scope") == "raw" or raw_met.startswith("raw:"):
                continue
            p_kind = str(r.get("periodKind") or "FQ")
            if p_kind in ("TTM", "MRQ"):
                continue
            if ":" in raw_met:
                parts = raw_met.split(":")
                if "dei" in parts:
                    continue
                met = parts[-1]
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
            p_scope = "single_quarter" if p_kind == "FQ" else "cumulative"
            key = (p_end, p_scope)
            slot = by_period.setdefault(key, {
                "periodEnd": p_end, "periodLabel": p_end, "periodScope": p_scope,
                "reportedDate": iso_of_ns(int(r["knownAt"]))[:10] if str(r.get("knownAt", "")).isdigit() else p_end,
                "revenue": None, "revenueYoY": None, "netIncome": None, "netIncomeYoY": None,
            })
            slot_rank = ranks.setdefault(key, {})
            is_canonical_ratio = r.get("scope") == "standard" or r.get("unit") == "ratio" or met in ("revenue_yoy", "net_income_yoy")
            if is_rev:
                prio = 0 if met == "revenue_q" else (1 if met in ("revenue", "revenues") else 2)
                if prio < slot_rank.get("revenue", 99):
                    slot["revenue"] = val
                    slot_rank["revenue"] = prio
            elif is_rev_yoy:
                prio = 0 if met == "revenue_yoy" else 1
                if prio < slot_rank.get("revenueYoY", 99):
                    slot["revenueYoY"] = round(val * 100.0, 2) if is_canonical_ratio else val
                    slot_rank["revenueYoY"] = prio
            elif is_net:
                prio = 0 if met == "net_income_q" else (1 if met in ("net_income", "netincomeloss") else 2)
                if prio < slot_rank.get("netIncome", 99):
                    slot["netIncome"] = val
                    slot_rank["netIncome"] = prio
            elif is_net_yoy:
                prio = 0 if met == "net_income_yoy" else 1
                if prio < slot_rank.get("netIncomeYoY", 99):
                    slot["netIncomeYoY"] = round(val * 100.0, 2) if is_canonical_ratio else val
                    slot_rank["netIncomeYoY"] = prio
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

    _RATIO_DETAIL_KEYS: tuple[tuple[str, str], ...] = (
        ("long_short_account_ratio", "longShortAccountRatio"),
        ("top_trader_account_ratio", "topTraderAccountRatio"),
        ("top_trader_position_ratio", "topTraderPositionRatio"),
        ("taker_volume", "takerVolumeRatio"),
    )

    def _compute_global_oi_share(self, rec: dict[str, Any], venue_oi_override: float | None = None) -> dict[str, Any] | None:
        """Compute this venue's OI share of total cross-exchange perpetual OI for the same normalized coin."""
        venue = str(rec.get("venueId") or "").strip().lower()
        if not venue:
            return None
        coin, _scale = crypto_aggregate.normalize_instrument_coin(rec)
        if not coin:
            return None
        entries, oi_cov = crypto_aggregate._snapshot_entries_from_market(
            self.board.market, "all_perp", include_24h_oi_change=False
        )
        if venue_oi_override is not None and venue_oi_override > 0:
            has_venue = any(e["coin"] == coin and e["venueId"] == venue for e in entries)
            if has_venue:
                for e in entries:
                    if e["coin"] == coin and e["venueId"] == venue and float(e.get("oiUsd") or 0.0) <= 0:
                        e["oiUsd"] = float(venue_oi_override)
            else:
                last_px = None
                for e in entries:
                    if e["coin"] == coin and e.get("unitPrice"):
                        last_px = float(e["unitPrice"])
                        break
                if last_px is not None and last_px > 0:
                    entries.append({
                        "coin": coin,
                        "venueId": venue,
                        "instrumentId": rec.get("instrumentId"),
                        "unitPrice": last_px,
                        "oiUsd": float(venue_oi_override),
                        "turnover24hUsd": 0.0,
                    })
        cg_px, cg_mc = crypto_aggregate._coingecko_spot_prices(self.board.market)
        agg = crypto_aggregate.compute_crypto_derivatives_aggregate(
            entries,
            oi_coverage=oi_cov,
            coingecko_prices=cg_px,
            coingecko_mcaps=cg_mc,
            coins=[coin],
            include_venues=True,
            limit=5,
        )
        rows = agg.get("rows") or []
        if not rows:
            return None
        row_coin = rows[0]
        global_oi = float(row_coin.get("oiUsd") or 0.0)
        if global_oi <= 0:
            return None
        venues_list = row_coin.get("venues") or []
        venue_row = next((v for v in venues_list if v.get("venueId") == venue), None)
        venue_oi = float((venue_row or {}).get("oiUsd") or venue_oi_override or 0.0)
        if venue_oi <= 0:
            return None
        share = min(1.0, venue_oi / global_oi)
        return {
            "coin": coin,
            "venueOiUsd": round(venue_oi, 2),
            "globalOiUsd": round(global_oi, 2),
            "share": round(share, 6),
            "sharePct": round(share * 100.0, 2),
            "venueCount": len(venues_list),
        }

    def _load_local_derivatives(
        self,
        iid: str,
        summary: dict[str, Any],
        *,
        rec: dict[str, Any] | None = None,
        include_global_oi_share: bool = True,
    ) -> dict[str, Any]:
        store = self.board.market.store
        funding_8h: float | None = None
        funding_annual: float | None = None
        oi_val: float | None = None
        oi_usd = False
        f_cols = store.last_rows(SeriesKey(iid, "funding_rate", "last", "continuous", None), None, 1)
        if f_cols and len(f_cols.get("rate", ())):
            rate = float(f_cols["rate"][-1])
            iv_h = (
                float(f_cols["intervalHours"][-1])
                if "intervalHours" in f_cols and len(f_cols["intervalHours"])
                else 8.0
            )
            if np.isfinite(rate) and np.isfinite(iv_h) and iv_h > 0:
                funding_8h = round(rate * (8.0 / max(iv_h, 1.0)) * 100.0, 4)
                funding_annual = round(funding_8h * 3.0 * 365.0, 2)

        # Check 5m (primary OI timeframe) before falling back to 1h / 1d / None.
        best_oi_t = -1
        for tf in ("5m", "1h", "1d", None):
            oi_cols = store.last_rows(SeriesKey(iid, "open_interest", "last", "continuous", tf), None, 1)
            if not oi_cols or not len(oi_cols.get("time", ())):
                continue
            ts_latest = int(oi_cols["time"][-1])
            if ts_latest < best_oi_t:
                continue
            vq, vv = oi_cols.get("valueQuote"), oi_cols.get("value")
            if vq is not None and len(vq) and np.isfinite(vq[-1]) and float(vq[-1]) > 0:
                oi_val, oi_usd, best_oi_t = float(vq[-1]), True, ts_latest
            elif vv is not None and len(vv) and np.isfinite(vv[-1]):
                raw_oi = float(vv[-1])
                if summary.get("last") is not None and summary["last"] > 0:
                    oi_val, oi_usd, best_oi_t = raw_oi * summary["last"], True, ts_latest
                else:
                    oi_val, oi_usd, best_oi_t = raw_oi, False, ts_latest

        # Basis % from mark & index prices (snapshot or stored mark/index bars)
        basis_pct: float | None = None
        mark_p = _opt_float(summary.get("mark"))
        idx_p = _opt_float(summary.get("index"))
        if (mark_p is None or idx_p is None) and store is not None:
            for tf in ("5m", "1h", "1d", "1m"):
                if mark_p is None:
                    mc = store.last_rows(SeriesKey(iid, "ohlcv", "mark", "continuous", tf), None, 1)
                    if mc and len(mc.get("close", ())) and np.isfinite(mc["close"][-1]):
                        mark_p = float(mc["close"][-1])
                if idx_p is None:
                    ic = store.last_rows(SeriesKey(iid, "ohlcv", "index", "continuous", tf), None, 1)
                    if ic and len(ic.get("close", ())) and np.isfinite(ic["close"][-1]):
                        idx_p = float(ic["close"][-1])
                if mark_p is not None and idx_p is not None:
                    break
        if mark_p is not None and idx_p is not None and idx_p > 0:
            basis_pct = round(((mark_p - idx_p) / idx_p) * 100.0, 4)

        # Supported long/short ratios (strictly omit unsupported ratio kinds for this venue!)
        venue = str((rec or {}).get("venueId") or summary.get("venue") or "").strip().lower()
        supported_ratios = set(crypto_derivatives.VENUE_SUPPORTED_RATIOS.get(venue, ()))
        ratios: dict[str, float] = {}
        for r_kind, out_key in self._RATIO_DETAIL_KEYS:
            if r_kind not in supported_ratios or store is None:
                continue
            for tf in ("5m", "1h", "1d", None):
                r_cols = store.last_rows(SeriesKey(iid, r_kind, "last", "continuous", tf), None, 1)
                if r_cols and len(r_cols.get("ratio", ())):
                    r_val = float(r_cols["ratio"][-1])
                    if np.isfinite(r_val):
                        ratios[out_key] = round(r_val, 6)
                        break

        # Honest 24h liquidation summary (never fake 24h when coverage < 90%!)
        liq_fields: dict[str, Any] = {
            "liq24hUsd": None,
            "liqLong24hUsd": None,
            "liqShort24hUsd": None,
            "liqPartialHours": None,
            "liqPartialUsd": None,
        }
        if rec is not None:
            liq_sum = crypto_aggregate.summarize_liquidation_24h(self.board.market, rec)
            if liq_sum["covered24h"]:
                liq_fields["liq24hUsd"] = liq_sum["totalUsd"]
                liq_fields["liqLong24hUsd"] = liq_sum["longUsd"]
                liq_fields["liqShort24hUsd"] = liq_sum["shortUsd"]
            elif liq_sum["coveredHours"] > 0:
                liq_fields["liqPartialHours"] = liq_sum["coveredHours"]
                liq_fields["liqPartialUsd"] = liq_sum["totalUsd"]
                liq_fields["liqPartialLongUsd"] = liq_sum["longUsd"]
                liq_fields["liqPartialShortUsd"] = liq_sum["shortUsd"]

        global_oi_share = (
            self._compute_global_oi_share(rec, oi_val if oi_usd else None)
            if (include_global_oi_share and rec is not None)
            else None
        )
        out: dict[str, Any] = {
            "funding8h": funding_8h,
            "fundingAnnual": funding_annual,
            "oi": oi_val,
            "oiUsd": oi_usd,
            "basisPct": basis_pct,
            "ratios": ratios,
            **liq_fields,
            "globalOiShare": global_oi_share,
        }
        # Only expose supported ratio fields that have data at top level too (omit unsupported ones).
        for out_key, val in ratios.items():
            out[out_key] = val
        return out

    async def _enrich_crypto_detail(self, rec: dict[str, Any], venue: str, result: dict[str, Any]) -> None:
        b = self.board
        inst = result["instrument"]
        mtype_c = "swap" if rec.get("marketType") in ("swap", "perpetual") else "spot"
        full_sym_c = f"{venue}:{rec['symbol']}"
        matched_tk = next(
            (r for r in (b._crypto_snapshots.get((venue, mtype_c)) or [])
             if r.get("symbol") == full_sym_c or r.get("name") == rec["symbol"]),
            None,
        )
        if matched_tk:
            for fk in ("last", "prev", "pct", "volume", "turnover", "funding8h", "fundingAnnual", "basisPct"):
                if matched_tk.get(fk) is not None:
                    inst[fk] = matched_tk[fk]
            if matched_tk.get("oi") is not None and float(matched_tk["oi"]) > 0:
                inst["oi"] = float(matched_tk["oi"])
                inst["oiUsd"] = True
            if (
                inst.get("basisPct") is None
                and matched_tk.get("mark") is not None
                and matched_tk.get("index") is not None
                and float(matched_tk["index"]) > 0
            ):
                inst["basisPct"] = round(
                    ((float(matched_tk["mark"]) - float(matched_tk["index"])) / float(matched_tk["index"])) * 100.0,
                    4,
                )
            if (
                mtype_c == "swap"
                and matched_tk.get("lsRatio") is not None
                and "long_short_account_ratio" in crypto_derivatives.VENUE_SUPPORTED_RATIOS.get(venue.lower(), ())
            ):
                ratios = dict(inst.get("ratios") or {})
                ratios.setdefault("longShortAccountRatio", round(float(matched_tk["lsRatio"]), 6))
                inst["ratios"] = ratios
                inst.setdefault("longShortAccountRatio", ratios["longShortAccountRatio"])
        if mtype_c == "swap":
            oi_for_share = float(inst["oi"]) if (inst.get("oi") is not None and inst.get("oiUsd")) else None
            if inst.get("globalOiShare") is None or (matched_tk and matched_tk.get("oi") is not None):
                share = await in_worker(self._compute_global_oi_share, rec, oi_for_share)
                if share is not None:
                    inst["globalOiShare"] = share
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

    async def _enrich_non_crypto_detail(
        self, rec: dict[str, Any], venue: str, result: dict[str, Any], *, intraday_fresh: bool = False
    ) -> None:
        b = self.board
        p_code = canonical_precious_code(str(rec.get("symbol") or "")) if venue.upper() == "FX" else None
        if p_code:
            await self._enrich_precious_detail(p_code, result, intraday_fresh=intraday_fresh)
            return

        sym = str(rec.get("symbol") or "")
        inst = result["instrument"]
        # Tier 3: Free Tencent minute/query for CN & HK when store/market.data has no fresh intraday.
        # Even when Tier 1/2 already supplied fresh intraday bars, overlay authoritative CN/HK live
        # quote metadata (including ex-dividend prevClose/change/pct and exact turnover) from Tencent.
        if venue in ("CN", "HK") and b._source_enabled("tencent"):
            tc_quote_applied = False
            if not intraday_fresh:
                tc_min = await b._fetch_tencent_minute(venue, sym)
                if tc_min and tc_min.get("points"):
                    result["intraday"] = tc_min["points"]
                    intraday_fresh = True
                    self._apply_tencent_quote(inst, tc_min)
                    tc_quote_applied = True
            if not tc_quote_applied and sym:
                tc_map = await b._fetch_tencent_batch([(venue, sym)])
                tc_q = tc_map.get(sym)
                if tc_q:
                    self._apply_tencent_quote(inst, tc_q)

        ys = _to_yahoo_symbol(sym, venue)
        if ys and b._source_enabled("yfinance") and b._can_refresh(b.yahoo_chart_url):
            await self._enrich_yahoo_detail(rec, ys, result, need_intraday=(not intraday_fresh and not result["intraday"]))

        if venue == "TW":
            mis_q = await b._tw.enrich_detail_instrument(rec, inst)
            if sym.upper() == "^TPEX" and not intraday_fresh:
                tpex_s = b._tw.record_tpex_mis_sample(mis_q)
                if not result["intraday"] and tpex_s.get("points"):
                    result["intraday"] = tpex_s["points"]

    @staticmethod
    def _apply_tencent_quote(inst: dict[str, Any], src: dict[str, Any]) -> None:
        last_px = _opt_float(src.get("last") if src.get("last") is not None else src.get("price"))
        prev_px = _opt_float(src.get("prev") if src.get("prev") is not None else src.get("prevClose"))
        chg_v = _opt_float(src.get("change"))
        pct_v = _opt_float(src.get("pct") if src.get("pct") is not None else src.get("changePct"))
        if last_px is not None and last_px > 0:
            inst["last"] = last_px
        if prev_px is not None and prev_px > 0:
            inst["prev"] = prev_px
            if chg_v is None and last_px is not None and last_px > 0:
                chg_v = round(last_px - prev_px, 6)
            if pct_v is None and last_px is not None and last_px > 0:
                pct_v = round((last_px / prev_px - 1.0) * 100.0, 2)
        if chg_v is not None:
            inst["chg"] = chg_v
        if pct_v is not None:
            inst["pct"] = round(pct_v, 2)
        for fk in ("open", "high", "low", "volume", "turnover"):
            val = _opt_float(src.get(fk))
            if val is not None and (fk in ("volume", "turnover") or val > 0):
                inst[fk] = val

    async def _enrich_precious_detail(
        self, p_code: str, result: dict[str, Any], *, intraday_fresh: bool = False
    ) -> None:
        b = self.board
        inst = result["instrument"]
        scale = precious_point_scale(p_code)
        dp = precious_price_decimals(p_code)
        inst["dp"] = dp
        pq = await b._fetch_precious_bbo(p_code, force=False)
        if pq and pq.get("last") is not None:
            for fk in ("last", "bid", "ask", "spread"):
                inst[fk] = pq.get(fk)
        duk_entry = b.market.registry.entries.get("dukascopy") if b._source_enabled("dukascopy") else None
        if duk_entry is None or (b.market.ctx is None and not b._can_refresh(getattr(duk_entry.source, "dukascopy_url", ""))):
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
                    inst["chg"] = round(float(inst["last"]) - prev_c, 6)
                    inst["pct"] = round((float(inst["last"]) / prev_c - 1.0) * 100.0, 2)
            if not intraday_fresh:
                today_d = datetime.fromtimestamp(now_t // NS, UTC).date()
                ic = None
                for offset in range(4):
                    ic = await asyncio.wait_for(duk._day_1m(p_code, scale, today_d - timedelta(days=offset)), timeout=3.5)
                    if ic is not None and len(ic.get("time", ())):
                        break
                if ic is not None and len(ic.get("time", ())):
                    step = max(1, len(ic["time"]) // 140)
                    fresh_pts = [
                        {
                            "t": iso_of_ns(int(ic["time"][i])),
                            "c": round(float(ic["close"][i]), dp),
                            "v": float(ic["volume"][i]),
                        }
                        for i in range(0, len(ic["time"]), step)
                    ]
                    if fresh_pts:
                        result["intraday"] = fresh_pts
        except (MarketError, OSError, TimeoutError, ValueError, RuntimeError):
            pass

    async def _enrich_yahoo_detail(
        self, rec: dict[str, Any], ys: str, result: dict[str, Any], *, need_intraday: bool = True
    ) -> None:
        b = self.board
        inst = result["instrument"]
        if not result["daily"]:
            try:
                d_data = await b.market.egress.json(
                    "yfinance", f"{b.yahoo_chart_url}/{ys}", params={"range": "6mo", "interval": "1d"}, timeout=8.0
                )
                res = (((d_data or {}).get("chart") or {}).get("result") or [{}])[0]
                meta = res.get("meta") or {}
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
                if inst.get("last") is None:
                    live_px = _opt_float(meta.get("regularMarketPrice"))
                    prev_px = _opt_float(meta.get("regularMarketPreviousClose") or meta.get("previousClose"))
                    if live_px is not None and live_px > 0:
                        inst["last"] = live_px
                        if prev_px and prev_px > 0 and inst.get("prev") is None:
                            inst["prev"] = prev_px
                            inst["chg"] = round(live_px - prev_px, 6)
                            inst["pct"] = round((live_px / prev_px - 1.0) * 100.0, 2)
            except (MarketError, OSError, TimeoutError, ValueError, RuntimeError):
                pass
        if need_intraday and not result["intraday"]:
            await self._enrich_yahoo_intraday(rec, ys, result)

    async def _enrich_yahoo_intraday(self, rec: dict[str, Any], ys: str, result: dict[str, Any]) -> None:
        b = self.board
        inst = result["instrument"]
        try:
            i_data = await b.market.egress.json(
                "yfinance", f"{b.yahoo_chart_url}/{ys}", params={"range": "1d", "interval": "5m"}, timeout=6.0
            )
            res = (((i_data or {}).get("chart") or {}).get("result") or [{}])[0]
            meta = res.get("meta") or {}
            q = (((res.get("indicators") or {}).get("quote") or [{}])[0])
            ts_ns_list: list[int] = []
            c_list: list[float] = []
            v_list: list[float] = []
            for i, ts in enumerate(res.get("timestamp") or []):
                c = q.get("close", [None])[i] if i < len(q.get("close") or []) else None
                if c is None or c != c:
                    continue
                v = q.get("volume", [0.0])[i] if i < len(q.get("volume") or []) else 0.0
                ts_ns_list.append(int(ts) * NS)
                c_list.append(round(float(c), 4))
                v_list.append(float(v or 0.0))
            if ts_ns_list:
                cols = {
                    "time": np.asarray(ts_ns_list, dtype=np.int64),
                    "close": np.asarray(c_list, dtype=np.float64),
                    "volume": np.asarray(v_list, dtype=np.float64),
                }
                clipped, _fresh = self._clip_intraday_columns(rec, cols)
                result["intraday"] = clipped
            live_px = _opt_float(meta.get("regularMarketPrice"))
            prev_px = _opt_float(meta.get("regularMarketPreviousClose") or meta.get("previousClose") or meta.get("chartPreviousClose"))
            if live_px is not None:
                inst["last"] = live_px
                if prev_px and prev_px > 0:
                    inst["prev"] = prev_px
                    inst["chg"] = round(live_px - prev_px, 6)
                    inst["pct"] = round((live_px / prev_px - 1.0) * 100.0, 2)
            for mk, fk in (("regularMarketOpen", "open"), ("regularMarketDayHigh", "high"), ("regularMarketDayLow", "low"), ("regularMarketVolume", "volume")):
                mv = _opt_float(meta.get(mk))
                if mv is not None and inst.get(fk) is None:
                    inst[fk] = mv
        except (MarketError, OSError, TimeoutError, ValueError, RuntimeError):
            pass

    @staticmethod
    def _attach_candle_stats(rec: dict[str, Any], result: dict[str, Any]) -> None:
        inst = result["instrument"]
        if inst.get("last") is None:
            if result.get("intraday"):
                inst["last"] = result["intraday"][-1]["c"]
            elif result.get("daily"):
                inst["last"] = result["daily"][-1]["c"]
        if not result["daily"]:
            return
        latest_c = result["daily"][-1]
        for fk, ck in (("open", "o"), ("high", "h"), ("low", "l")):
            if inst.get(fk) is None:
                inst[fk] = latest_c[ck]
        if inst.get("prev") is None and len(result["daily"]) >= 2:
            inst["prev"] = result["daily"][-2]["c"]
        if inst.get("last") is not None and inst.get("prev") is not None and float(inst["prev"]) > 0:
            if inst.get("chg") is None:
                inst["chg"] = round(float(inst["last"]) - float(inst["prev"]), 6)
            if inst.get("pct") is None:
                inst["pct"] = round((float(inst["last"]) / float(inst["prev"]) - 1.0) * 100.0, 2)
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
