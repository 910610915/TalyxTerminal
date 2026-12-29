"""Low-level HTTP fetchers (Eastmoney datacenter, Yahoo spark, Tencent quotes) and local store summaries."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import numpy as np

from ..common import MarketError, default_session_scope_for
from ..sources.eastmoney import DATACENTER_URL as EM_DATACENTER_URL
from ..sources.precious import canonical_precious_code, precious_price_decimals
from ..sources.tencent import (
    is_deprecated_bse_code,
    parse_tencent_minute,
    parse_tencent_quotes,
    tencent_symbol,
)
from ..store import SeriesKey
from .common import adjusted_daily_closes, compute_adjusted_metrics, market_code_for_venue
from .parsers import parse_yahoo_spark

logger = logging.getLogger(__name__)


class BoardTransportService:
    """Shared low-level transport helpers and local bar/instrument queries for Market Board services."""

    def __init__(self, board: Any) -> None:
        self.board = board

    def _can_refresh(self, url: str) -> bool:
        if self.board.market.ctx is not None:
            return True
        return url.startswith(("http://127.0.0.1", "http://localhost", "http://[::1]"))

    def _source_enabled(self, source_id: str) -> bool:
        """True when ``source_id`` is registered and enabled (or in isolated ``sources=[]`` local-replay tests)."""
        market = self.board.market
        if not market.registry.entries and market.ctx is None:
            return True
        return source_id in market.registry.entries and market.registry.enabled(source_id)

    async def _dc_json(self, params: dict[str, Any], *, timeout: float = 20.0) -> dict[str, Any]:
        """Query Eastmoney datacenter-web using EastmoneySource's strict 1 req/s serializer when live."""
        b = self.board
        if not b._source_enabled("eastmoney"):
            return {}
        if b.datacenter_url == EM_DATACENTER_URL:
            em_entry = b.market.registry.entries.get("eastmoney")
            if em_entry is not None and hasattr(em_entry.source, "_dc_json"):
                return await em_entry.source._dc_json(params, timeout=timeout)
        return await b.market.egress.json("eastmoney", b.datacenter_url, params=params, timeout=timeout)

    async def _fetch_yahoo_spark(
        self,
        symbols: list[str],
        *,
        range_: str = "1d",
        interval: str = "5m",
        ttl_seconds: float = 12.0,
        force: bool = False,
        wait: bool = True,
        timeout: float = 5.0,
    ) -> dict[str, dict[str, Any]]:
        b = self.board
        if not symbols or not b._source_enabled("yfinance") or not b._can_refresh(b.yahoo_spark_url):
            return b._live_spark
        y_syms = list(dict.fromkeys(s for s in symbols if s))
        key = f"yahoo_spark:{','.join(sorted(y_syms))}"

        async def _fetch() -> None:
            for chunk_start in range(0, len(y_syms), 20):
                chunk = y_syms[chunk_start:chunk_start + 20]
                payload = await b.market.egress.json(
                    "yfinance",
                    b.yahoo_spark_url,
                    params={"symbols": ",".join(chunk), "range": range_, "interval": interval},
                    timeout=8.0,
                )
                b._live_spark.update(parse_yahoo_spark(payload))

        await b._run_refresh(key, ttl_seconds, _fetch, wait=wait, force=force, timeout=timeout)
        return b._live_spark

    async def _fetch_tencent_batch(self, pairs: list[tuple[str, str]]) -> dict[str, dict[str, Any]]:
        """Batch-fetch live quotes from Tencent for ``[(market, symbol), ...]``."""
        b = self.board
        if not pairs or not b._source_enabled("tencent") or not b._can_refresh(b.tencent_quote_url):
            return {}
        tc_to_orig: dict[str, str] = {}
        for mkt, sym in pairs:
            try:
                tc = tencent_symbol({"venueId": mkt, "symbol": sym})
            except MarketError:
                tc = None
            if tc:
                tc_to_orig[tc] = sym
        if not tc_to_orig:
            return {}
        out: dict[str, dict[str, Any]] = {}
        tc_codes = list(tc_to_orig.keys())
        for start in range(0, len(tc_codes), 60):
            chunk = tc_codes[start:start + 60]
            try:
                text = await b.market.egress.text(
                    "tencent", f"{b.tencent_quote_url}{','.join(chunk)}", encoding="gbk", timeout=8.0
                )
            except (MarketError, OSError, TimeoutError, ValueError) as exc:
                logger.debug("Tencent batch failed: %s", exc)
                continue
            for tc_code, parsed in parse_tencent_quotes(text).items():
                orig = tc_to_orig.get(tc_code)
                if orig and parsed.get("price") is not None:
                    out[orig] = {**parsed, "last": parsed["price"]}
        return out

    async def _fetch_tencent_minute(
        self,
        market: str,
        symbol: str,
        *,
        ttl_seconds: float = 45.0,
        force: bool = False,
        timeout: float = 4.5,
    ) -> dict[str, Any] | None:
        """Fetch free CN/HK single-day minute series from Tencent ``minute/query`` via Egress.

        Uses a 45s in-memory TTL cache, singleflight dedup, and a bounded concurrency semaphore.
        NEVER writes into ``Market.store``.
        """
        b = self.board
        mkt = (market or "").strip().upper()
        if mkt not in ("CN", "HK"):
            return None
        if not b._source_enabled("tencent") or not b._can_refresh(b.tencent_minute_url):
            return None
        if mkt == "CN" and is_deprecated_bse_code(symbol):
            return None
        try:
            tcode = tencent_symbol({"venueId": mkt, "symbol": symbol})
        except MarketError:
            return None

        async def _load() -> dict[str, Any] | None:
            async with b._tencent_minute_sem:
                payload = await b.market.egress.json(
                    "tencent",
                    b.tencent_minute_url,
                    params={"code": tcode},
                    timeout=timeout,
                )
            return parse_tencent_minute(payload, tcode)

        return await b._cache.fetch_entry(
            b._tencent_minute_cache,
            tcode,
            ttl_seconds,
            _load,
            force=force,
            timeout=timeout,
            task_namespace="tc_min",
        )

    async def _fetch_tencent_minute_batch(
        self,
        pairs: list[tuple[str, str]],
        *,
        ttl_seconds: float = 45.0,
        force: bool = False,
        timeout: float = 4.5,
        max_items: int = 40,
    ) -> dict[str, dict[str, Any]]:
        """Bounded-concurrency + singleflight Tencent ``minute/query`` batch for CN/HK symbols."""
        b = self.board
        if not pairs or not b._source_enabled("tencent") or not b._can_refresh(b.tencent_minute_url):
            return {}
        unique: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for mkt, sym in pairs:
            key = (mkt.upper(), sym)
            if key[0] not in ("CN", "HK") or not sym or key in seen:
                continue
            seen.add(key)
            unique.append(key)
            if len(unique) >= max_items:
                break
        if not unique:
            return {}

        out: dict[str, dict[str, Any]] = {}

        async def _one(mkt: str, sym: str) -> None:
            res = await self._fetch_tencent_minute(mkt, sym, ttl_seconds=ttl_seconds, force=force, timeout=timeout)
            if res and res.get("points"):
                out[sym] = res

        await asyncio.gather(*(_one(m, s) for m, s in unique), return_exceptions=True)
        return out

    def _local_summary(self, rec: dict[str, Any], *, industry: str | None = None) -> dict[str, Any]:
        b = self.board
        iid = rec["instrumentId"]
        venue = str(rec.get("venueId") or "")
        sym = b.market.public.spelling(rec)
        is_crypto = rec.get("identityVersion") == 1
        key = SeriesKey(iid, "ohlcv", "last", default_session_scope_for(rec), "1d")
        cols = b.market.store.last_rows(key, None, 65)
        last = prev = pct_v = turnover = volume = None
        daily_spark: list[float] = []
        if cols and len(cols.get("close", ())):
            adj_closes = adjusted_daily_closes(b.market.actions, rec, key, cols)
            m = compute_adjusted_metrics(cols["close"], cols.get("time"), adj_closes=adj_closes, is_crypto=is_crypto)
            last, prev, pct_v, daily_spark = m.get("last"), m.get("prev"), m.get("pct"), m.get("dailySpark") or []
            if "turnover" in cols and len(cols["turnover"]) and np.isfinite(cols["turnover"][-1]):
                turnover = float(cols["turnover"][-1])
            elif "volume" in cols and len(cols["volume"]) and np.isfinite(cols["volume"][-1]) and last is not None:
                volume = float(cols["volume"][-1])
                turnover = volume * last
            if "volume" in cols and len(cols["volume"]) and np.isfinite(cols["volume"][-1]):
                volume = float(cols["volume"][-1])
        mkt_code = market_code_for_venue(venue)
        kind = "index" if rec.get("assetClass") == "index" else "fx" if venue == "FX" or venue.lower().startswith("mt5:") else "perp" if rec.get("marketType") == "swap" else "spot" if mkt_code == "CR" else "equity"
        resolved_ind = industry if industry is not None else b.resolve_industries([rec]).get(iid, "")
        p_code = canonical_precious_code(str(rec.get("symbol") or "")) if venue.upper() == "FX" else None
        if p_code:
            default_dp = precious_price_decimals(p_code)
        else:
            default_dp = 4 if mkt_code == "FX" and (last or 10) < 20 else 2
        return {
            "instrumentId": iid, "symbol": sym, "code": sym, "name": str(rec.get("name") or sym),
            "base": rec.get("base"), "venue": venue, "market": mkt_code, "kind": kind,
            "ccy": str(rec.get("currency") or ("CNY" if mkt_code == "CN" else "HKD" if mkt_code == "HK" else "TWD" if mkt_code == "TW" else "USD")),
            "dp": default_dp, "last": last, "prev": prev, "pct": pct_v, "turnover": turnover,
            "volume": volume, "spark": [], "intradaySpark": [], "dailySpark": daily_spark,
            "sym": mkt_code in ("US", "CR"), "crypto": mkt_code == "CR",
            "industry": resolved_ind, "closed": b._is_market_closed(rec),
        }

    def _market_instruments(
        self, market_code: str, *, market_type: str | None = None, venue: str | None = None, limit: int = 300
    ) -> list[dict[str, Any]]:
        ident = self.board.market.identity
        db = ident.db()
        if market_code == "crypto":
            conds = ["kind = 'contract'", "merged_into IS NULL", "active = 1"]
            params: list[Any] = []
            if venue:
                conds.append("market = ?")
                params.append(venue)
            rows = db.execute(f"SELECT id FROM instruments WHERE {' AND '.join(conds)}", params).fetchall()
        else:
            rows = db.execute(
                "SELECT id FROM instruments WHERE market = ? AND merged_into IS NULL AND active = 1 LIMIT ?",
                (market_code, limit),
            ).fetchall()
        out = []
        for (iid,) in rows:
            rec = ident.record(iid)
            if rec and (not market_type or rec.get("marketType") == market_type):
                out.append(rec)
                if len(out) >= limit:
                    break
        return out
