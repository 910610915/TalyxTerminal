"""Global cross-asset macro board and precious metals BBO/paginated Dukascopy helpers."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
from talyx_sdk.i18n import t

from .. import calendars
from ..common import DAY_NS, NS, MarketError, iso_of_ns, now_ns
from ..library import time_text
from ..routing import in_worker
from ..sources.precious import (
    canonical_precious_code,
    precious_point_scale,
    precious_price_decimals,
)
from .common import (
    _opt_float,
    _to_yahoo_symbol,
    annualized_volatility_pct,
    overlay_tencent_with_spark_guard,
)

logger = logging.getLogger(__name__)


def _daily_date_text(calendar_id: str, ts_ns: int) -> str:
    """Format a daily bar timestamp as its calendar-local YYYY-MM-DD trading date."""
    txt = time_text(calendar_id, "1d", int(ts_ns))
    return txt[:10] if txt else iso_of_ns(int(ts_ns))[:10]


def _annualized_volatility_pct(
    daily_candles: list[dict[str, Any]], window: int = 20, *, is_crypto: bool = False
) -> float | None:
    """Compute annualized close-to-close volatility (%) from the latest ``window`` daily candles."""
    closes = [float(c["c"]) for c in daily_candles if c.get("c") is not None and float(c["c"]) > 0]
    return annualized_volatility_pct(closes, is_crypto=is_crypto, window=window)


class GlobalBoardService:
    """Plan A cross-asset macro Global view + Swissquote/Dukascopy precious metals context."""

    def __init__(self, board: Any) -> None:
        self.board = board

    async def _fetch_precious_daily_paginated(
        self,
        duk: Any,
        p_code: str,
        start_ns: int,
        end_ns: int,
        *,
        timeout: float = 12.0,
        max_synth_days: int | None = None,
        max_pages: int = 5,
    ) -> list[dict[str, Any]]:
        """Fetch Dukascopy daily bars across year boundaries (supports backward ``fetched_start`` and forward ``next``)."""
        from ..sources.precious import DukascopySource

        scale = precious_point_scale(p_code)
        dp = precious_price_decimals(p_code)
        out: list[dict[str, Any]] = []
        lo, hi = start_ns, end_ns
        deadline = time.monotonic() + float(timeout)
        supports_max_synth = getattr(duk._daily_history, "__func__", None) is DukascopySource._daily_history
        for page_idx in range(max_pages):
            if lo >= hi:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                break
            coro = (
                duk._daily_history(p_code, scale, lo, hi, max_synth_days=max_synth_days)
                if (max_synth_days is not None and supports_max_synth)
                else duk._daily_history(p_code, scale, lo, hi)
            )
            try:
                h_d = await asyncio.wait_for(coro, timeout=remaining)
            except (TimeoutError, MarketError, OSError):
                if out and page_idx > 0:
                    break
                raise
            dc = h_d.columns
            for i in range(len(dc.get("time", ()))):
                out.append({
                    "t": _daily_date_text(calendars.FX_24_5, int(dc["time"][i])),
                    "o": round(float(dc["open"][i]), dp),
                    "h": round(float(dc["high"][i]), dp),
                    "l": round(float(dc["low"][i]), dp),
                    "c": round(float(dc["close"][i]), dp),
                    "v": float(dc["volume"][i]),
                })
            f_start = getattr(h_d, "fetched_start", None)
            if f_start is not None and lo < f_start < hi:
                if max_synth_days is not None and out and (hi - f_start) <= (max_synth_days + 2) * DAY_NS:
                    break
                hi = f_start
                continue
            nxt = getattr(h_d, "next", None)
            if nxt is not None and lo < nxt < hi:
                lo = nxt
                continue
            break
        by_day = {row["t"]: row for row in out}
        return [by_day[d] for d in sorted(by_day)]

    async def _fetch_precious_bbo(self, code: str, *, force: bool = False) -> dict[str, Any] | None:
        b = self.board
        if not b._source_enabled("dukascopy") or not b._can_refresh(b.swissquote_url):
            return b._precious_quotes.get(code)
        base, quote = (code[:3], code[3:6]) if len(code) == 6 else ("XAU", "USD")
        key = f"precious:{code}"

        async def _fetch() -> None:
            data = await b.market.egress.json("dukascopy", f"{b.swissquote_url}/{base}/{quote}", timeout=6.0)
            if not isinstance(data, list) or not data:
                raise MarketError("source_unavailable", t("Empty Swissquote BBO payload"))
            spreads = data[0].get("spreadProfilePrices") or []
            if not spreads:
                raise MarketError("source_unavailable", t("Missing Swissquote prices"))
            bid = _opt_float(spreads[0].get("bid"))
            ask = _opt_float(spreads[0].get("ask"))
            if bid is None or ask is None:
                raise MarketError("source_unavailable", t("Invalid Swissquote bid/ask"))
            dp = precious_price_decimals(code)
            mid = round((bid + ask) / 2.0, dp)
            prev_rec = b._precious_quotes.get(code) or {}
            spark = list(prev_rec.get("spark") or [])
            if spark and spark[-1] != mid:
                spark = [*spark[-59:], mid]
            b._precious_quotes[code] = {
                **prev_rec, "last": mid, "bid": bid, "ask": ask,
                "spread": round(ask - bid, dp), "spark": spark,
            }

        await b._run_refresh(key, 10.0, _fetch, wait=True, force=force, timeout=4.0)
        return b._precious_quotes.get(code)

    async def _fetch_precious_context(self, code: str, *, force: bool = False) -> dict[str, Any]:
        """Populate cold-start precious metal ``prev`` close and clean intraday sparkline from Dukascopy."""
        b = self.board
        cached = b._precious_context.get(code)
        if not force and b._cache.is_fresh_entry(cached, 120.0):
            return cached  # type: ignore[return-value]
        if not b._source_enabled("dukascopy"):
            return cached or {}
        duk_entry = b.market.registry.entries.get("dukascopy")
        if duk_entry is None or (b.market.ctx is None and not force):
            return cached or {}

        async def _load_ctx() -> dict[str, Any] | None:
            duk = duk_entry.source
            now_t = now_ns()
            prev_close = await self._precious_prev_from_daily(duk, code, now_t)
            spark, prev_close = await self._precious_spark_from_1m(duk, code, now_t, prev_close)
            if prev_close is None:
                prev_close = await self._precious_prev_from_yahoo(code)
            if prev_close is not None or spark:
                return {"prev": prev_close, "spark": spark}
            return None

        res = await b._cache.fetch_entry(
            b._precious_context, code, 120.0, _load_ctx, force=force, task_namespace="precious_ctx"
        )
        return res or {"prev": None, "spark": [], "_at": time.monotonic()}

    async def _precious_prev_from_daily(self, duk: Any, code: str, now_t: int) -> float | None:
        try:
            daily = await self.board._fetch_precious_daily_paginated(
                duk, code, now_t - 14 * DAY_NS, now_t, timeout=12.0, max_synth_days=14, max_pages=2
            )
            if not daily:
                return None
            today_iso = _daily_date_text(calendars.FX_24_5, now_t)
            prior = [row for row in daily if row["t"] < today_iso]
            if prior:
                return prior[-1]["c"]
            return daily[-2]["c"] if len(daily) >= 2 else daily[-1]["c"]
        except (MarketError, OSError, TimeoutError, ValueError, RuntimeError):
            return None

    async def _precious_spark_from_1m(
        self, duk: Any, code: str, now_t: int, prev_close: float | None
    ) -> tuple[list[float], float | None]:
        spark: list[float] = []
        scale = precious_point_scale(code)
        dp = precious_price_decimals(code)
        try:
            today_d = datetime.fromtimestamp(now_t // NS, UTC).date()
            ic = None
            for offset in range(4):
                ic = await asyncio.wait_for(duk._day_1m(code, scale, today_d - timedelta(days=offset)), timeout=3.0)
                if ic is not None and len(ic.get("time", ())):
                    break
            if ic is not None and len(ic.get("close", ())):
                closes = [float(x) for x in ic["close"] if np.isfinite(x) and float(x) > 0]
                if len(closes) >= 2:
                    step = max(1, len(closes) // 48)
                    spark = [round(closes[i], dp) for i in range(0, len(closes), step)]
                    if spark[-1] != round(closes[-1], dp):
                        spark.append(round(closes[-1], dp))
                    if prev_close is None and closes[0] > 0:
                        prev_close = round(closes[0], dp)
        except (MarketError, OSError, TimeoutError, ValueError, RuntimeError):
            pass
        return spark, prev_close

    async def _precious_prev_from_yahoo(self, code: str) -> float | None:
        b = self.board
        yf_alias = "GC=F" if code == "XAUUSD" else "SI=F" if code == "XAGUSD" else None
        if not (yf_alias and b._source_enabled("yfinance") and b._can_refresh(b.yahoo_spark_url)):
            return None
        try:
            sp_map = await b._fetch_yahoo_spark([yf_alias], wait=True, timeout=3.0)
            sp_entry = sp_map.get(yf_alias)
            if sp_entry and sp_entry.get("pct") is not None:
                pq = b._precious_quotes.get(code)
                if pq and pq.get("last") is not None and (1.0 + sp_entry["pct"] / 100.0) > 0:
                    return round(float(pq["last"]) / (1.0 + float(sp_entry["pct"]) / 100.0), 4)
                if sp_entry.get("prev"):
                    return float(sp_entry["prev"])
        except (MarketError, OSError, TimeoutError, ValueError, RuntimeError):
            pass
        return None

    async def global_view(self, workspace_id: str | None, value: dict[str, Any] | None = None) -> dict[str, Any]:
        b = self.board
        force = bool((value or {}).get("force", False))
        groups = await in_worker(b.get_global_groups, workspace_id)
        targets = self._collect_global_targets(groups)
        live_tc, live_tc_min, live_tw_mis = await self._refresh_global_targets(targets, force=force)
        return await in_worker(self._build_global_payload, groups, targets, live_tc, live_tc_min, live_tw_mis)

    @staticmethod
    def _collect_global_targets(groups: list[dict[str, Any]]) -> dict[str, Any]:
        y_syms: list[str] = []
        tc_pairs: list[tuple[str, str]] = []
        tw_syms: list[str] = []
        precious_codes: list[str] = []
        crypto_venues: set[str] = set()
        crypto_pairs: list[tuple[str, str]] = []
        for grp in groups:
            for item in grp.get("items") or []:
                sym = item["symbol"]
                mkt_hint = str(item.get("market") or "").upper()
                raw_fx = sym.split(":", 1)[1] if sym.upper().startswith("FX:") else (sym if mkt_hint == "FX" else "")
                p_code = canonical_precious_code(raw_fx) if raw_fx else None
                if p_code:
                    precious_codes.append(p_code)
                elif ":" in sym:
                    cv, _, cc = sym.partition(":")
                    crypto_venues.add(cv)
                    crypto_pairs.append((cv, cc))
                else:
                    if mkt_hint in ("CN", "HK"):
                        tc_pairs.append((mkt_hint, sym))
                    elif mkt_hint == "TW" or sym.upper() in ("^TWII", "^TPEX") or sym.upper().endswith((".TW", ".TWO")):
                        tw_syms.append(sym)
                    ys = _to_yahoo_symbol(sym, item.get("market"))
                    if ys:
                        y_syms.append(ys)
        y_unique = list(dict.fromkeys(y_syms))
        return {
            "y_syms": y_unique,
            "spark_err_key": f"yahoo_spark:{','.join(sorted(y_unique))}" if y_unique else "",
            "tc_pairs": tc_pairs,
            "tw_syms": list(dict.fromkeys(tw_syms)),
            "precious": list(dict.fromkeys(precious_codes)),
            "crypto_venues": crypto_venues,
            "crypto_pairs": crypto_pairs,
        }

    async def _refresh_global_targets(
        self, targets: dict[str, Any], *, force: bool
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        b = self.board
        tasks: list[Any] = []
        if targets["y_syms"]:
            tasks.append(b._fetch_yahoo_spark(targets["y_syms"], force=force, wait=True, timeout=5.0))
        for pcode in targets["precious"]:
            tasks.append(self.board._fetch_precious_bbo(pcode, force=force))
            tasks.append(self.board._fetch_precious_context(pcode, force=force))
        for cven in targets["crypto_venues"]:
            tasks.append(b.refresh_crypto_snapshot_if_stale(cven, "spot", wait=True, force=force, timeout=5.0))
        if targets["crypto_pairs"]:
            tasks.append(b._fetch_crypto_sparklines(targets["crypto_pairs"], force=force, timeout=4.5))
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        live_tc: dict[str, dict[str, Any]] = {}
        live_tc_min: dict[str, dict[str, Any]] = {}
        live_tw_mis: dict[str, dict[str, Any]] = {}
        coros: list[Any] = []
        if targets["tc_pairs"]:
            coros.append(b._fetch_tencent_batch(targets["tc_pairs"]))
            coros.append(b._fetch_tencent_minute_batch(targets["tc_pairs"], force=force))
        if targets.get("tw_syms"):
            coros.append(b._tw.fetch_mis_quotes_safe(targets["tw_syms"]))
        if coros:
            res = await asyncio.gather(*coros, return_exceptions=True)
            idx = 0
            if targets["tc_pairs"]:
                if isinstance(res[idx], dict):
                    live_tc = res[idx]
                if isinstance(res[idx + 1], dict):
                    live_tc_min = res[idx + 1]
                idx += 2
            if targets.get("tw_syms") and isinstance(res[idx], dict):
                live_tw_mis = res[idx]
        return live_tc, live_tc_min, live_tw_mis

    def _build_global_payload(
        self,
        groups: list[dict[str, Any]],
        targets: dict[str, Any],
        live_tc: dict[str, dict[str, Any]],
        live_tc_min: dict[str, dict[str, Any]] | None = None,
        live_tw_mis: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        b = self.board
        tc_min = live_tc_min or {}
        tw_mis = live_tw_mis or {}
        crypto_by_sym = {
            r["symbol"]: r
            for rows_c in b._crypto_snapshots.values()
            for r in rows_c
        }
        out_groups = [
            {
                "name": grp["name"],
                "table": grp.get("table", 0),
                "rows": [self._build_global_row(item, crypto_by_sym, live_tc, tc_min, tw_mis) for item in grp.get("items") or []],
            }
            for grp in groups
        ]
        allowed_keys = set()
        if targets["spark_err_key"]:
            allowed_keys.add(targets["spark_err_key"])
        for pcode in targets["precious"]:
            allowed_keys.add(f"precious:{pcode}")
        for cven in targets["crypto_venues"]:
            allowed_keys.add(f"crypto:{cven}:spot")
        scoped_errors = {k: msg for k in allowed_keys if (msg := b._localized_error(k))}
        any_open = any(b._market_is_open(m) for m in ("a-shares", "us", "hk", "tw", "crypto"))
        return {"groups": out_groups, "marketOpen": any_open, "refreshedAt": iso_of_ns(now_ns()), "errors": scoped_errors}

    def _build_global_row(
        self,
        item: dict[str, Any],
        crypto_by_sym: dict[str, dict[str, Any]],
        live_tc: dict[str, dict[str, Any]],
        live_tc_min: dict[str, dict[str, Any]] | None = None,
        live_tw_mis: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        b = self.board
        sym = item["symbol"]
        mkt_hint = str(item.get("market") or "").upper()
        rec = self._lookup_global_record(sym, item.get("market"))
        base = b._local_summary(rec) if rec else {
            "instrumentId": None, "code": sym, "symbol": sym, "last": None, "prev": None,
            "pct": None, "spark": [], "intradaySpark": [], "dailySpark": [], "closed": False,
        }
        raw_fx = sym.split(":", 1)[1] if sym.upper().startswith("FX:") else (sym if mkt_hint == "FX" else "")
        p_code = canonical_precious_code(raw_fx) if raw_fx else None
        if p_code:
            self._overlay_global_precious(base, p_code)
        elif sym in crypto_by_sym or sym in b._crypto_sparks:
            self._overlay_global_crypto(base, sym, crypto_by_sym)
        else:
            self._overlay_global_yahoo_tencent(base, sym, item.get("market"), live_tc, live_tc_min or {}, live_tw_mis or {})

        bp_v = None
        if item.get("isYield") and base.get("last") is not None and base.get("prev") is not None:
            bp_v = round((base["last"] - base["prev"]) * 100.0, 1)
        return {
            **item, **base,
            "name": item.get("name") or base.get("name") or sym,
            "dp": item.get("dp", base.get("dp", 2)),
            "sym": False, "bp": bp_v, "unit": item.get("unit") or "",
        }

    def _lookup_global_record(self, sym: str, market_hint: str | None) -> dict[str, Any] | None:
        ident = self.board.market.identity
        if ":" in sym:
            v, _, c = sym.partition(":")
            iid = ident.find_code(v, c)
            return ident.record(iid) if iid else None
        for cand_m in (market_hint or "US", "CN", "HK", "TW", "FX", "US"):
            iid = ident.find_code(cand_m, sym)
            if iid:
                return ident.record(iid)
        return None

    def _overlay_global_precious(self, base: dict[str, Any], pcode: str) -> None:
        pq = self.board._precious_quotes.get(pcode) or {}
        pctx = self.board._precious_context.get(pcode) or {}
        if pctx.get("prev") is not None and not base.get("prev"):
            base["prev"] = pctx["prev"]
        if pq.get("last") is not None:
            base["last"] = pq["last"]
            if pq.get("spread") is not None:
                base["spread"] = pq["spread"]
        if base.get("last") is not None and base.get("prev") and base["prev"] > 0:
            base["pct"] = round((base["last"] / base["prev"] - 1.0) * 100.0, 2)
        p_spark = list(pctx.get("spark") or [])
        if p_spark:
            if base.get("last") is not None and p_spark[-1] != base["last"]:
                p_spark.append(base["last"])
            base["spark"] = p_spark
            base["intradaySpark"] = p_spark
        elif pq.get("spark") and len(pq["spark"]) >= 3 and not base.get("intradaySpark"):
            base["spark"] = pq["spark"]
            base["intradaySpark"] = pq["spark"]

    def _overlay_global_crypto(self, base: dict[str, Any], sym: str, crypto_by_sym: dict[str, dict[str, Any]]) -> None:
        ck = crypto_by_sym.get(sym)
        if ck:
            base["last"], base["pct"], base["prev"] = ck["last"], ck["pct"], ck.get("prev")
            if not base.get("instrumentId"):
                base["instrumentId"] = ck.get("instrumentId")
        cs = self.board._crypto_sparks.get(sym)
        if cs and cs.get("spark"):
            base["spark"] = cs["spark"]
            base["intradaySpark"] = cs.get("intradaySpark") or cs["spark"]
            if base.get("prev") is None and cs.get("prev") is not None:
                base["prev"] = cs["prev"]
            if base.get("last") is None and cs.get("last") is not None:
                base["last"] = cs["last"]

    def _overlay_global_yahoo_tencent(
        self,
        base: dict[str, Any],
        sym: str,
        market_hint: str | None,
        live_tc: dict[str, dict[str, Any]],
        live_tc_min: dict[str, dict[str, Any]] | None = None,
        live_tw_mis: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        ys = _to_yahoo_symbol(sym, market_hint)
        if ys and ys in self.board._live_spark:
            sp = self.board._live_spark[ys]
            for fld in ("last", "prev", "pct", "open", "high", "low"):
                if sp.get(fld) is not None:
                    base[fld] = sp[fld]
            if sp.get("spark"):
                base["spark"] = sp["spark"]
                base["intradaySpark"] = sp.get("intradaySpark") or sp["spark"]
        if sym in live_tc:
            overlay_tencent_with_spark_guard(base, live_tc[sym])
        mis_q = (live_tw_mis or {}).get(sym.upper())
        if mis_q:
            overlay_tencent_with_spark_guard(base, {
                "last": mis_q.get("last"),
                "prevClose": mis_q.get("prevClose"),
                "changePct": round(float(mis_q["changePercent"]), 2) if mis_q.get("changePercent") is not None else None,
            })
        tc_min = (live_tc_min or {}).get(sym)
        if tc_min and tc_min.get("spark"):
            base["spark"] = tc_min["spark"]
            base["intradaySpark"] = tc_min["spark"]
            if base.get("prev") is None and tc_min.get("prev") is not None:
                base["prev"] = tc_min["prev"]
            if base.get("last") is None and tc_min.get("last") is not None:
                base["last"] = tc_min["last"]
