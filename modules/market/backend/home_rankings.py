"""Small ranked snapshots for the home screen, shared by all windows."""
import asyncio
import re
from datetime import UTC, date, datetime
from math import isfinite
from time import monotonic

from talyx_sdk.i18n import t

from .common import MarketError
from .routing import in_worker
from .sources.eastmoney import STOCK_SELECTION_URL


def number(raw):
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if isfinite(value) else None


class HomeRankings:
    def __init__(self, market):
        self.market = market
        self.cache = {}
        self.locks = {key: asyncio.Lock() for key in ("cn", "crypto")}

    async def read(self, key):
        if key not in self.locks:
            raise MarketError("invalid_input", t("Unknown market"))
        source = "eastmoney" if key == "cn" else "okx"
        if not self.market.registry.enabled(source):
            raise MarketError("unavailable", t("Source disabled"), source_id=source)
        async with self.locks[key]:
            cached = self.cache.get(key)
            if cached and monotonic() - cached[0] < 14:
                return cached[1]
            snapshot = await (self.cn() if key == "cn" else self.crypto())
            self.cache[key] = (monotonic(), snapshot)
            return snapshot

    async def cn(self):
        params = {
            "type": "RPTA_APP_STOCKSELECT", "sty": "SECUCODE,SECURITY_NAME_ABBR,NEW_PRICE,CHANGE_RATE",
            "source": "SELECT_SECURITIES", "client": "WEB", "st": "CHANGE_RATE", "sr": "-1",
            "p": "1", "ps": "100",
            "filter": '(MARKET in ("上交所主板","深交所主板","上交所科创板","深交所创业板","北京证券交易所"))',
        }
        payload = await self.market.egress.json("eastmoney", STOCK_SELECTION_URL, params=params, timeout=8)
        result = payload.get("result") if isinstance(payload, dict) and payload.get("success") is True else None
        records = result.get("data") if isinstance(result, dict) else None
        if not isinstance(records, list) or not records:
            raise MarketError("source_unavailable", t("No data"), source_id="eastmoney")
        rows = []
        dates = []
        for item in records:
            if not isinstance(item, dict):
                continue
            symbol = item.get("SECUCODE", "")
            name = item.get("SECURITY_NAME_ABBR")
            price, pct = number(item.get("NEW_PRICE")), number(item.get("CHANGE_RATE"))
            if (not isinstance(symbol, str) or not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", symbol)
                    or not isinstance(name, str) or not name.strip() or price is None or price <= 0 or pct is None):
                continue
            try:
                day = date.fromisoformat(item["MAX_TRADE_DATE"]).isoformat()
            except (KeyError, TypeError, ValueError):
                continue
            dates.append(day)
            if pct > 0:
                rows.append((day, {"symbol": symbol, "name": name.strip(), "price": price, "pct": pct}))
        if not dates:
            raise MarketError("source_unavailable", t("No data"), source_id="eastmoney")
        as_of = max(dates)
        current = sorted((r for day, r in rows if day == as_of), key=lambda r: (-r["pct"], r["symbol"]))
        await in_worker(self._register_missing, current)
        # MAX_TRADE_DATE is often the previous close during live trading.
        # Report the time we actually received the snapshot, not an inferred trade date.
        return {"asOf": datetime.now(UTC).isoformat(), "rows": current}

    def _register_missing(self, rows):
        # A new listing can reach the gainers before the daily exchange directory refresh.
        mics = {"SH": "XSHG", "SZ": "XSHE", "BJ": "XBSE"}
        missing = {}
        for row in rows:
            code = row["symbol"]
            if self.market.identity.find_code("CN", code) or self.market.identity.code_holders("CN", code):
                continue
            missing[code] = {
                "type": "listing", "market": "CN", "code": code, "name": row["name"],
                "assetClass": "equity", "securityType": "common_stock", "currency": "CNY",
                "mic": mics[code[-2:]], "calendarId": "XSHG",
            }
        if missing:
            self.market.instruments.ingest(list(missing.values()), "eastmoney", names="fill")

    async def crypto(self):
        payload = await self.market.egress.json("okx", "https://www.okx.com/api/v5/market/tickers",
                                               params={"instType": "SPOT"}, timeout=8)
        records = payload.get("data") if isinstance(payload, dict) and payload.get("code") == "0" else None
        if not isinstance(records, list) or not records:
            raise MarketError("source_unavailable", t("No data"), source_id="okx")
        rows = []
        stamps = []
        for item in records:
            symbol = item.get("instId", "")
            if not symbol.endswith("-USDT") or not (number(item.get("vol24h")) or 0) > 0:
                continue
            price, opening, stamp = number(item.get("last")), number(item.get("open24h")), number(item.get("ts"))
            if not price or price <= 0 or not opening or opening <= 0 or not stamp or stamp <= 0:
                continue
            stamps.append(stamp)
            pct = (price / opening - 1) * 100
            if isfinite(pct) and pct > 0:
                rows.append({"symbol": symbol, "name": symbol.removesuffix("-USDT"), "price": price, "pct": pct})
        if not stamps:
            raise MarketError("source_unavailable", t("No data"), source_id="okx")
        return {"asOf": datetime.fromtimestamp(max(stamps) / 1000, UTC).isoformat(),
                "rows": sorted(rows, key=lambda r: (-r["pct"], r["symbol"]))[:100]}
