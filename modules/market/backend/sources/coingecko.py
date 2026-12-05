"""CoinGecko: coins (not exchange contracts), their market capitalisation history and categories.

Coins are listings in the ``COIN`` market; the code is CoinGecko's coin id (``bitcoin``),
since ticker symbols repeat across coins, and the name carries the symbol
(``Bitcoin (BTC)``) so a search for BTC finds it. The directory is the 1,000 largest
coins by market cap with a Demo key (four pages of 250) and the 250 largest without one (the
keyless API allows only a few requests a minute). Without a key the public API serves a year
of daily history; a Demo key (free, optional) raises the limits.
Data shown from it must credit "Data provided by CoinGecko".
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from talyx_sdk.i18n import mark, t

from ..common import DAY_NS, MarketError, iso_of_ns, now_ns
from .base import Source, Target, coverage, row

BASE = "https://api.coingecko.com/api/v3"
PAGES = 4
ATTRIBUTION = "Data provided by CoinGecko"
SNAPSHOT_TTL_S = 360.0   # 6 min background cache for keyless public API
CATEGORIES_TTL_S = 480.0  # 8 min cache
GLOBAL_TTL_S = 360.0      # 6 min cache

# Strict whitelist of clean mainstream crypto sectors (excludes political, regional,
# regulatory, portfolio, stablecoin, and exchange-holdings junk tags from CoinGecko).
MAINSTREAM_CATEGORIES: dict[str, str] = {
    "layer-1": "Layer 1",
    "layer-2": "Layer 2",
    "decentralized-finance-defi": "DeFi",
    "artificial-intelligence": "AI",
    "meme-token": "Meme",
    "real-world-assets-rwa": "RWA",
    "gaming": "Gaming",
    "depin": "DePIN",
    "storage": "Storage",
    "centralized-exchange-token-cex": "Exchange",
    "decentralized-exchange": "DEX",
    "privacy-coins": "Privacy",
    "infrastructure": "Infrastructure",
    "liquid-staking-tokens": "Liquid Staking",
    "oracle": "Oracle",
    "zero-knowledge-zk": "Zero Knowledge",
    "modular-blockchain": "Modular",
    "restaking": "Restaking",
    "cross-chain-communication": "Cross-Chain",
    "nft": "NFT",
    "metaverse": "Metaverse",
    "payment-solutions": "Payments",
}
_MAINSTREAM_NAME_ALIASES: dict[str, str] = {
    "layer 1 (l1)": "Layer 1",
    "layer 1": "Layer 1",
    "layer 2 (l2)": "Layer 2",
    "layer 2": "Layer 2",
    "decentralized finance (defi)": "DeFi",
    "defi": "DeFi",
    "artificial intelligence (ai)": "AI",
    "ai": "AI",
    "meme": "Meme",
    "real world assets (rwa)": "RWA",
    "rwa": "RWA",
    "gaming (gamefi)": "Gaming",
    "gaming": "Gaming",
    "depin": "DePIN",
    "storage": "Storage",
    "centralized exchange (cex) token": "Exchange",
    "exchange-based tokens": "Exchange",
    "decentralized exchange (dex)": "DEX",
    "privacy coins": "Privacy",
    "infrastructure": "Infrastructure",
    "liquid staking": "Liquid Staking",
    "liquid staking tokens": "Liquid Staking",
    "oracle": "Oracle",
    "zero knowledge (zk)": "Zero Knowledge",
    "modular blockchain": "Modular",
    "restaking": "Restaking",
    "cross-chain communication": "Cross-Chain",
    "nft": "NFT",
    "metaverse": "Metaverse",
    "payment solutions": "Payments",
}


def canonical_category_name(cat_id: str, raw_name: str) -> str | None:
    """Return canonical mainstream sector label, or None to drop junk CoinGecko tags."""
    cid = (cat_id or "").strip().lower()
    if cid in MAINSTREAM_CATEGORIES:
        return MAINSTREAM_CATEGORIES[cid]
    low = (raw_name or "").strip().lower()
    if low in _MAINSTREAM_NAME_ALIASES:
        return _MAINSTREAM_NAME_ALIASES[low]
    return None


class CoinGecko(Source):
    id = "coingecko"
    base_url = BASE
    descriptor = {"name": "CoinGecko", "sourceIds": ["coingecko"], "kinds": ["listings", "market_cap", "categories"],
                  "assetClasses": ["crypto"], "credentials": "optional", "paid": False,
                  "supports": ["catalog", "research"], "attribution": ATTRIBUTION,
                  "settings": [{"name": "apiKey", "label": mark("Demo API key (optional)"), "type": "string",
                                "secret": True, "required": False}]}
    secret_settings = ("apiKey",)

    def __init__(self, market):
        super().__init__(market)
        self._markets_lock = asyncio.Lock()
        self._markets_cache: dict[str, Any] | None = None
        self._markets_at: float = 0.0
        self._categories_lock = asyncio.Lock()
        self._categories_cache: dict[str, Any] | None = None
        self._categories_cache_by_key: dict[tuple[int, float, float], tuple[float, dict[str, Any]]] = {}
        self._global_lock = asyncio.Lock()
        self._global_cache: dict[str, Any] | None = None
        self._global_at: float = 0.0

    async def describe(self, source_id: str) -> dict:
        scope = {"markets": ["COIN"]}
        return coverage([row(scope, "listings"), row(scope, "market_cap", [("1d", "P365D", 365)]),
                         row(scope, "categories")], concurrency=1, rpm=25 if not self.key_configured else 90)

    async def _headers(self, source_id: str) -> dict:
        key = await self.secret(source_id, "apiKey") if self.key_configured else None
        return {"x-cg-demo-api-key": key} if key else {}

    async def fetch_markets_snapshot(self, *, force: bool = False) -> dict[str, Any]:
        """Keyless public ``/coins/markets`` snapshot (5–10 min cache): circulating market_cap, FDV, supply.
        Never updates cache timestamp on failure."""
        now_m = time.monotonic()
        if not force and self._markets_cache is not None and (now_m - self._markets_at) < SNAPSHOT_TTL_S:
            return self._markets_cache
        async with self._markets_lock:
            now_m = time.monotonic()
            if not force and self._markets_cache is not None and (now_m - self._markets_at) < SNAPSHOT_TTL_S:
                return self._markets_cache
            headers = await self._headers(self.id)
            max_pages = 2 if headers else 1
            coins: list[dict[str, Any]] = []
            by_symbol: dict[str, dict[str, Any]] = {}
            for page in range(1, max_pages + 1):
                items = await self.egress.json(
                    self.id,
                    f"{self.base_url}/coins/markets",
                    headers=headers,
                    timeout=20,
                    params={
                        "vs_currency": "usd",
                        "order": "market_cap_desc",
                        "per_page": 250,
                        "page": page,
                        "sparkline": "false",
                    },
                )
                if not isinstance(items, list):
                    raise MarketError("source_unavailable", t("CoinGecko returned an unexpected markets payload"),
                                      source_id=self.id)
                for item in items:
                    if not isinstance(item, dict) or not item.get("id"):
                        continue
                    sym = str(item.get("symbol") or "").upper()
                    entry = {
                        "id": str(item["id"]),
                        "symbol": sym,
                        "name": str(item.get("name") or item["id"]),
                        "price": _opt_float(item.get("current_price")),
                        "marketCap": _opt_float(item.get("market_cap")),
                        "fdv": _opt_float(item.get("fully_diluted_valuation")),
                        "volume24h": _opt_float(item.get("total_volume")),
                        "change24h": _opt_float(item.get("price_change_percentage_24h")),
                        "circulatingSupply": _opt_float(item.get("circulating_supply")),
                        "totalSupply": _opt_float(item.get("total_supply")),
                        "maxSupply": _opt_float(item.get("max_supply")),
                        "rank": item.get("market_cap_rank"),
                    }
                    coins.append(entry)
                    cid_low = entry["id"].lower()
                    is_wrapped = cid_low.startswith(("wrapped-", "bridged-", "binance-peg-", "wormhole-"))
                    if sym and (sym not in by_symbol or (not is_wrapped and by_symbol[sym]["id"].lower().startswith(("wrapped-", "bridged-", "binance-peg-", "wormhole-")))):
                        by_symbol[sym] = entry
                if len(items) < 250:
                    break
            result = {
                "coins": coins,
                "bySymbol": by_symbol,
                "fetchedAt": iso_of_ns(now_ns()),
                "attribution": ATTRIBUTION,
            }
            self._markets_cache = result
            self._markets_at = time.monotonic()
            return result

    async def fetch_categories(
        self,
        *,
        force: bool = False,
        min_market_cap: float = 50_000_000.0,
        min_volume_24h: float = 1_000_000.0,
        limit: int = 40,
    ) -> dict[str, Any]:
        """Keyless public ``/coins/categories`` filtered to mainstream crypto sectors (excludes tiny illiquid pools)."""
        cache_key = (int(limit), float(min_market_cap), float(min_volume_24h))
        now_m = time.monotonic()
        cached = self._categories_cache_by_key.get(cache_key)
        if not force and cached is not None and (now_m - cached[0]) < CATEGORIES_TTL_S:
            return cached[1]
        async with self._categories_lock:
            now_m = time.monotonic()
            cached = self._categories_cache_by_key.get(cache_key)
            if not force and cached is not None and (now_m - cached[0]) < CATEGORIES_TTL_S:
                return cached[1]
            headers = await self._headers(self.id)
            items = await self.egress.json(
                self.id,
                f"{self.base_url}/coins/categories",
                headers=headers,
                timeout=20,
                params={"order": "market_cap_desc"},
            )
            if not isinstance(items, list):
                raise MarketError("source_unavailable", t("CoinGecko returned an unexpected categories payload"),
                                  source_id=self.id)
            categories: list[dict[str, Any]] = []
            seen_names: set[str] = set()
            for item in items:
                if not isinstance(item, dict) or not item.get("name"):
                    continue
                raw_id = str(item.get("id") or _slug(str(item["name"])))
                raw_name = str(item["name"])
                clean_name = canonical_category_name(raw_id, raw_name)
                if clean_name is None or clean_name in seen_names:
                    continue
                mcap = _opt_float(item.get("market_cap"))
                vol = _opt_float(item.get("volume_24h"))
                if mcap is None or mcap < min_market_cap:
                    continue
                if vol is None or vol < min_volume_24h:
                    continue
                seen_names.add(clean_name)
                categories.append({
                    "id": raw_id,
                    "name": clean_name,
                    "marketCap": mcap,
                    "change24h": _opt_float(item.get("market_cap_change_24h")),
                    "volume24h": vol,
                    "topCoins": list(item.get("top_3_coins_id") or [])[:3],
                })
            categories.sort(key=lambda r: -(r["marketCap"] or 0.0))
            result = {
                "categories": categories[:limit],
                "fetchedAt": iso_of_ns(now_ns()),
                "attribution": ATTRIBUTION,
            }
            if len(self._categories_cache_by_key) >= 32:
                self._categories_cache_by_key.pop(next(iter(self._categories_cache_by_key)))
            self._categories_cache_by_key[cache_key] = (time.monotonic(), result)
            if cache_key == (40, 50_000_000.0, 1_000_000.0) or self._categories_cache is None:
                self._categories_cache = result
            return result

    async def fetch_global(self, *, force: bool = False) -> dict[str, Any]:
        """Keyless public ``/global`` summary: total crypto market cap, 24h volume, BTC/ETH dominance."""
        now_m = time.monotonic()
        if not force and self._global_cache is not None and (now_m - self._global_at) < GLOBAL_TTL_S:
            return self._global_cache
        async with self._global_lock:
            now_m = time.monotonic()
            if not force and self._global_cache is not None and (now_m - self._global_at) < GLOBAL_TTL_S:
                return self._global_cache
            headers = await self._headers(self.id)
            payload = await self.egress.json(self.id, f"{self.base_url}/global", headers=headers, timeout=20)
            data = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(data, dict):
                raise MarketError("source_unavailable", t("CoinGecko returned an unexpected global payload"),
                                  source_id=self.id)
            total_mcap = data.get("total_market_cap") or {}
            total_vol = data.get("total_volume") or {}
            dom = data.get("market_cap_percentage") or {}
            result = {
                "totalMarketCapUsd": _opt_float(total_mcap.get("usd")),
                "totalVolume24hUsd": _opt_float(total_vol.get("usd")),
                "btcDominance": _opt_float(dom.get("btc")),
                "ethDominance": _opt_float(dom.get("eth")),
                "marketCapChange24h": _opt_float(data.get("market_cap_change_percentage_24h_usd")),
                "activeCryptocurrencies": int(data.get("active_cryptocurrencies") or 0),
                "fetchedAt": iso_of_ns(now_ns()),
                "attribution": ATTRIBUTION,
            }
            self._global_cache = result
            self._global_at = time.monotonic()
            return result

    async def catalog(self, source_id: str, scope: dict, environment: str, cursor: str | None):
        headers = await self._headers(source_id)
        candidates = []
        for page in range(1, (PAGES if headers else 1) + 1):
            items = await self.egress.json(self.id, f"{self.base_url}/coins/markets", headers=headers, timeout=30,
                                           params={"vs_currency": "usd", "order": "market_cap_desc", "per_page": 250,
                                                   "page": page, "sparkline": "false"})
            for item in items:
                symbol = str(item.get("symbol") or "").upper()
                candidates.append({"type": "listing", "market": "COIN", "code": item["id"],
                                   "name": f"{item.get('name') or item['id']} ({symbol})" if symbol else item["id"],
                                   "assetClass": "crypto", "securityType": None, "currency": "USD", "mic": None,
                                   "calendarId": "24_7", "sourceKey": item["id"]})
            if len(items) < 250:
                break
        return candidates, None

    def _coin(self, target: Target) -> str:
        if target.instrument["venueId"] != "COIN":
            raise MarketError("unsupported", t("CoinGecko answers for coins (market COIN) only"), source_id=self.id)
        return target.source_key or target.instrument["symbol"]

    async def research(self, source_id: str, target: Target, kind: str) -> list[dict]:
        coin = self._coin(target)
        headers = await self._headers(source_id)
        if kind == "market_cap":
            data = await self.egress.json(self.id, f"{self.base_url}/coins/{coin}/market_chart", headers=headers, timeout=30,
                                          params={"vs_currency": "usd", "days": 365, "interval": "daily"})
            rows = {}
            for stamp, value in data.get("market_caps") or []:
                if value is None:
                    continue
                moment = int(stamp) * 1_000_000
                # A value stamped at 00:00 UTC is the previous day's close; the last one is the current value.
                day = moment // DAY_NS * DAY_NS - (DAY_NS if moment % DAY_NS == 0 else 0)
                rows[day] = {"date": str(day), "value": _decimal(value), "currency": "USD", "knownAt": str(moment)}
            return [rows[day] for day in sorted(rows)]
        if kind == "categories":
            data = await self.egress.json(self.id, f"{self.base_url}/coins/{coin}", headers=headers, timeout=30,
                                          params={"localization": "false", "tickers": "false", "market_data": "false",
                                                  "community_data": "false", "developer_data": "false"})
            known = str(now_ns())
            return [{"category": _slug(name), "name": name, "knownAt": known} for name in data.get("categories") or []
                    if name]
        raise MarketError("unsupported", t("CoinGecko gives market_cap and categories, not {kind}", kind=kind), source_id=self.id)

    def note(self, source_id: str, kind: str) -> str | None:
        return ATTRIBUTION


def _opt_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        v = float(value)
        return v if v == v else None
    except (TypeError, ValueError):
        return None


def _decimal(value) -> str:
    from decimal import Decimal
    number = float(value)
    if number.is_integer():
        return str(int(number))
    text = format(Decimal(str(number)), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _slug(name: str) -> str:
    return "-".join("".join(ch.lower() if ch.isalnum() else " " for ch in name).split())
