"""Low-level HTTP fetchers (Eastmoney datacenter, Yahoo spark, Tencent quotes) and local store summaries."""

from __future__ import annotations

import logging
from typing import Any

import numpy as np

from ..common import MarketError
from ..sources.eastmoney import DATACENTER_URL as EM_DATACENTER_URL
from ..sources.tencent import parse_tencent_quotes, tencent_symbol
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

    def _local_summary(self, rec: dict[str, Any], *, industry: str | None = None) -> dict[str, Any]:
        b = self.board
        iid = rec["instrumentId"]
        venue = str(rec.get("venueId") or "")
        sym = b.market.public.spelling(rec)
        is_crypto = rec.get("identityVersion") == 1
        key = SeriesKey(iid, "ohlcv", "last", "continuous" if is_crypto else "regular", "1d")
        cols = b.market.store.last_rows(key, None, 65)
        last = prev = pct_v = turnover = volume = None
        spark: list[float] = []
        if cols and len(cols.get("close", ())):
            adj_closes = adjusted_daily_closes(b.market.actions, rec, key, cols)
            m = compute_adjusted_metrics(cols["close"], cols.get("time"), adj_closes=adj_closes, is_crypto=is_crypto)
            last, prev, pct_v, spark = m.get("last"), m.get("prev"), m.get("pct"), m.get("spark") or []
            if "turnover" in cols and len(cols["turnover"]) and np.isfinite(cols["turnover"][-1]):
                turnover = float(cols["turnover"][-1])
            elif "volume" in cols and len(cols["volume"]) and np.isfinite(cols["volume"][-1]) and last is not None:
                volume = float(cols["volume"][-1])
                turnover = volume * last
            if "volume" in cols and len(cols["volume"]) and np.isfinite(cols["volume"][-1]):
                volume = float(cols["volume"][-1])
        mkt_code = market_code_for_venue(venue)
        kind = "index" if rec.get("assetClass") == "index" else "fx" if venue == "FX" else "perp" if rec.get("marketType") == "swap" else "spot" if mkt_code == "CR" else "equity"
        resolved_ind = industry if industry is not None else b.resolve_industries([rec]).get(iid, "")
        sym_u = str(rec.get("symbol") or "").upper()
        default_dp = 2 if sym_u == "XAUUSD" else 3 if sym_u == "XAGUSD" else (4 if mkt_code == "FX" and (last or 10) < 20 else 2)
        return {
            "instrumentId": iid, "symbol": sym, "code": sym, "name": str(rec.get("name") or sym),
            "base": rec.get("base"), "venue": venue, "market": mkt_code, "kind": kind,
            "ccy": str(rec.get("currency") or ("CNY" if mkt_code == "CN" else "HKD" if mkt_code == "HK" else "USD")),
            "dp": default_dp, "last": last, "prev": prev, "pct": pct_v, "turnover": turnover,
            "volume": volume, "spark": spark, "sym": mkt_code in ("US", "CR"), "crypto": mkt_code == "CR",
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
