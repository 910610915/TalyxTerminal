"""Fourteen crypto venues through CCXT: catalogs, REST history and live bars.

Instrument records are built exactly as Trade builds them (same fields, same
hash), so ids agree across modules. REST requests go through the platform's
exchange queue (``rest_fuse``): shared budgets, priorities and persisted cooldowns.
Every day boundary is UTC (OKX's ``1D`` is Hong Kong time; CCXT asks ``1Dutc``).
"""

from __future__ import annotations

import asyncio
import re
import threading
from typing import Any

import numpy as np
from talyx_sdk.i18n import t
from talyx_sdk.network import NetworkConfigurationError

from vocabulary.identity import timeframe_nanoseconds

from .. import bars, network
from ..common import DAY_NS, NS, MarketError, now_ns
from . import binance_files, bybit_files, crypto_live, gate_files, okx_files
from .base import History, Source, Target, coverage, empty_history, float_column, row
from .crypto_live import trade_base_size as trade_base_size

MS = 1_000_000
# Per venue: request rows for history, history start, requests at once. Request pacing is the platform exchange queue's
# (per endpoint, at the venue's own windows), so Market's gate only bounds concurrency.
VENUES: dict[str, dict[str, Any]] = {
    "binance": {"name": "Binance", "rows": 1000, "depth": "2017-07-14", "concurrency": 6},
    "bitfinex": {"name": "Bitfinex", "rows": 10000, "depth": "2013-04-01", "concurrency": 2},
    "bitget": {"name": "Bitget", "rows": 200, "depth": "2018-01-01", "concurrency": 4},
    "bybit": {"name": "Bybit", "rows": 1000, "depth": "2018-11-01", "concurrency": 4},
    "coinbase": {"name": "Coinbase", "rows": 300, "depth": "2015-07-20", "concurrency": 4},
    "cryptocom": {"name": "Crypto.com", "rows": 300, "depth": "2019-01-01", "concurrency": 4},
    # Deribit's 6h, 12h and daily bars start at 08:00 UTC; HTX's days at 16:00 UTC (checked 2026-11-10).
    "deribit": {"name": "Deribit", "rows": 5000, "depth": "2018-08-14", "concurrency": 4,
                "off_grid": ("6h", "12h", "1d")},
    "gate": {"name": "Gate", "rows": 1000, "bars_back": 10000, "concurrency": 4},
    "htx": {"name": "HTX", "rows": 2000, "depth": "2019-01-01", "concurrency": 4, "off_grid": ("1d",)},
    "hyperliquid": {"name": "Hyperliquid", "rows": 5000, "bars_back": 5000, "concurrency": 2},
    "kraken": {"name": "Kraken", "rows": 720, "bars_back": 720, "concurrency": 2},
    "kucoin": {"name": "KuCoin", "rows": 1500, "depth": "2017-09-01", "concurrency": 4},
    "mexc": {"name": "MEXC", "rows": 1000, "depth": "2019-01-01", "concurrency": 4},
    # OKX pages mark and index bars 100 at a time.
    "okx": {"name": "OKX", "rows": 300, "depth": "2018-01-11", "concurrency": 4,
            "basis_rows": {"mark": 100, "index": 100}},
}
INTRADAY = ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h")
FUNDING_VENUES = ("binance", "okx", "bybit", "gate", "bitget", "htx", "kucoin", "mexc", "hyperliquid", "kraken")
TRADES_VENUES = (
    "binance", "okx", "bybit", "coinbase", "bitget", "gate", "kucoin", "htx", "mexc", "kraken", "deribit",
)


def normalize_funding_8h(rate: float, interval_hours: float) -> float:
    """Normalize a per-settlement funding rate to an equivalent 8-hour rate (e.g. 0.01% over 1h -> 0.08% per 8h)."""
    if not np.isfinite(rate) or not np.isfinite(interval_hours) or interval_hours <= 0:
        return float("nan")
    return float(rate) * (8.0 / float(interval_hours))


def extract_funding_rate(venue: str, item: dict[str, Any]) -> float:
    """Extract funding rate from a venue item; Kraken Futures uses ``relativeFundingRate``."""
    v = venue.strip().lower()
    info = item.get("info") if isinstance(item.get("info"), dict) else {}
    if v == "kraken":
        raw = info.get("relativeFundingRate")
        if raw is None:
            raw = item.get("relativeFundingRate")
        if raw is not None:
            return float(raw)
    raw_rate = item.get("fundingRate")
    if raw_rate is None:
        raw_rate = info.get("fundingRate")
    return float(raw_rate)


def extract_funding_interval_hours(venue: str, item: dict[str, Any], *, default: float = 8.0) -> float | None:
    """Extract settlement interval in hours from venue payload metadata, or None to infer from adjacent timestamps."""
    v = venue.strip().lower()
    info = item.get("info") if isinstance(item.get("info"), dict) else {}
    for key in ("fundingIntervalHours", "intervalHours"):
        val = item.get(key) if item.get(key) is not None else info.get(key)
        if val is not None:
            try:
                h = float(val)
                if h > 0:
                    return h
            except (TypeError, ValueError):
                pass
    if v == "bybit":
        mins = info.get("fundingInterval") or info.get("fundingIntervalHour")
        if mins is not None:
            val = float(mins)
            return val / 60.0 if val >= 60 else val
    if v == "gate":
        secs = info.get("funding_interval")
        if secs is not None:
            val = float(secs)
            return val / 3600.0 if val >= 3600 else val
    if v == "kucoin":
        ms_val = info.get("fundingRateGranularity")
        if ms_val is not None:
            return float(ms_val) / 3_600_000.0
    if v == "hyperliquid":
        return 1.0
    if v == "kraken":
        return 1.0
    next_t = item.get("nextFundingTimestamp") or info.get("nextFundingTime")
    cur_t = item.get("fundingTimestamp") or item.get("timestamp") or info.get("fundingTime")
    if next_t and cur_t:
        try:
            diff_h = (int(next_t) - int(cur_t)) / 3_600_000.0
            if 0.5 <= diff_h <= 24.0:
                return round(diff_h, 4)
        except (TypeError, ValueError):
            pass
    return None
# Open interest per contract (checked 2026-11-14): polled now through CCXT's fetchOpenInterest, and 5-minute history
# through fetchOpenInterestHistory where that is the contract's own (HTX's has no 5-minute period, Bitget, MEXC and
# Hyperliquid have none; Gate and MEXC can't be polled). CCXT's OKX history is summed over every contract of the coin,
# so OKX's comes from its per-contract endpoint. History is (rows per request, how far back); Binance's older days
# come from its files.
OPEN_INTEREST_LIVE = ("binance", "okx", "bybit", "bitget", "htx", "kucoin", "hyperliquid")
OPEN_INTEREST_HISTORY = {"binance": (500, "P30D"), "okx": (100, "P5D"), "bybit": (200, "P30D"),
                         "gate": (100, "P30D"), "kucoin": (200, "P6D")}
OPEN_INTEREST_STEP = 300 * 10**9
# Venues whose CCXT derivative OHLCV (REST and WebSocket) returns raw contract counts instead of base currency.
# OKX returns volCcy (base), Binance/Bybit/Bitget/HTX return base currency directly.
CONTRACT_VOLUME_VENUES = frozenset({"gate", "kucoin", "mexc", "coinbase"})


def _volume_conversion(source_id: str, instrument: dict, price_basis: str) -> tuple[float, bool]:
    """Return (contract_size_scale, is_inverse) to convert raw CCXT candle volume to base currency."""
    if price_basis != "last" or source_id not in CONTRACT_VOLUME_VENUES:
        return 1.0, False
    if instrument.get("marketType") not in ("swap", "future"):
        return 1.0, False
    raw_size = instrument.get("contractSize")
    if raw_size in (None, ""):
        return 1.0, False
    size = float(raw_size)
    if size <= 0:
        return 1.0, False
    orientation = instrument.get("contractOrientation")
    if orientation == "inverse":
        return size, True
    if orientation == "linear" and size != 1.0:
        return size, False
    return 1.0, False


def record_of(exchange_id: str, market: dict, categories: dict) -> dict:
    """The vocabulary Instrument of one CCXT market (the same mapping Trade uses)."""
    info = market["info"] if isinstance(market.get("info"), dict) else {}  # some venues give a raw row list
    asset_class, underlying = "crypto", None
    if exchange_id == "binance":
        asset_class = {"EQUITY": "tokenized_equity", "HK_EQUITY": "tokenized_equity", "INDEX": "index",
                       "COMMODITY": "commodity", "FOREX": "fx"}.get(info.get("underlyingType"), "crypto")
        if asset_class == "crypto":
            for field in ("tags", "permissions", "permissionSets"):
                raw_tags = info.get(field)
                if not raw_tags:
                    continue
                flat_tags = [
                    str(item).strip().lower()
                    for elem in (raw_tags if isinstance(raw_tags, list) else [raw_tags])
                    for item in (elem if isinstance(elem, list) else [elem])
                ]
                if any(tok in {"equity", "hk_equity", "stock", "stocks", "xstocks", "tokenized_stock", "tokenized_equity"} for tok in flat_tags):
                    asset_class = "tokenized_equity"
                    break
    else:
        inst_cat = str(info.get("instCategory") or "").strip()
        if inst_cat == "3":
            asset_class = "tokenized_equity"
        elif inst_cat == "4":
            asset_class = "precious_metal" if str(market.get("base") or "").upper() in {
                "XAU", "XAG", "XPT", "XPD", "PAXG", "XAUT",
            } else "commodity"
        else:
            asset_class = {"stocks": "tokenized_equity", "indices": "index", "metals": "precious_metal",
                           "forex": "fx", "commodities": "commodity"}.get(info.get("contract_type"), "crypto")
        category = categories.get(market["base"])
        listed = category if isinstance(category, list) else [category]
        if market["spot"] and any(value in {"stocks", "xstocks"} for value in listed):
            asset_class = "tokenized_equity"
    if asset_class != "crypto":
        underlying = market["base"]
    orientation = "none" if market["spot"] else "linear" if market["linear"] else "inverse" if market["inverse"] else "unknown"
    size = info["multiplier"] if exchange_id == "gate" and market["option"] else market["contractSize"]
    return {
        "identityVersion": 1, "venueId": exchange_id, "symbol": market["symbol"], "displaySymbol": market["symbol"],
        "base": market["base"], "quote": market["quote"], "settle": market["settle"], "marketType": market["type"],
        "assetClass": asset_class, "contractOrientation": orientation,
        "contractSize": None if size is None else _decimal(size),
        "expiry": None if market["expiry"] is None else str(int(market["expiry"]) * MS),
        "strike": None if market["strike"] is None else _decimal(market["strike"]),
        "optionSide": market["optionType"], "underlyingSymbol": underlying, "retiredAt": None, "calendarId": "24_7",
        "adjustmentEligible": False, "nativeId": market["id"], "active": market["active"] is not False,
    }


QUOTES = ("FDUSD", "USDT", "USDC", "BUSD", "TUSD", "USDP", "USDS", "AEUR", "BIDR", "BVND", "IDRT", "BKRW", "DAI",
          "PAX", "UST", "VAI", "TRY", "EUR", "GBP", "AUD", "BRL", "RUB", "UAH", "NGN", "ZAR", "PLN", "RON", "ARS",
          "JPY", "MXN", "COP", "CZK", "BTC", "ETH", "BNB", "XRP", "TRX", "DOGE", "DOT")


def delisted_record(code: str, fam: str) -> dict | None:
    """The record of a Binance code known only from its files (``LUNAUSDT`` → LUNA/USDT, or the perpetual)."""
    if "_" in code:
        return None  # delivery contracts (BTCUSDT_230331): not listed from files
    quote = next((q for q in QUOTES if code.endswith(q) and len(code) > len(q)), None)
    if quote is None or (fam == "futures/um" and quote not in ("USDT", "USDC", "BUSD")):
        return None
    base = code[: -len(quote)]
    spot = fam == "spot"
    symbol = f"{base}/{quote}" if spot else f"{base}/{quote}:{quote}"
    return {"identityVersion": 1, "venueId": "binance", "symbol": symbol, "displaySymbol": symbol, "base": base,
            "quote": quote, "settle": None if spot else quote, "marketType": "spot" if spot else "swap",
            "assetClass": "crypto", "contractOrientation": "none" if spot else "linear",
            "contractSize": None if spot else "1", "expiry": None, "strike": None, "optionSide": None,
            "underlyingSymbol": None, "retiredAt": None, "calendarId": "24_7", "adjustmentEligible": False,
            "nativeId": code, "active": False}


def _decimal(value) -> str:
    text = np.format_float_positional(float(value), trim="-") if not isinstance(value, str) else value
    return text


# Verified CCXT timeframes (intersected with INTRADAY + ("1d",)) for the 14 built-in venues so
# ``describe()`` never has to import CCXT or construct 14 exchange clients on Market startup.
_STATIC_TIMEFRAMES: dict[str, tuple[str, ...]] = {
    "binance": ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d"),
    "bitfinex": ("1m", "5m", "15m", "30m", "1h", "4h", "6h", "12h", "1d"),
    "bitget": ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d"),
    "bybit": ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d"),
    "coinbase": ("1m", "5m", "15m", "30m", "1h", "2h", "6h", "1d"),
    "cryptocom": ("1m", "5m", "15m", "30m", "1h", "4h", "6h", "12h", "1d"),
    "deribit": ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "6h", "12h", "1d"),
    "gate": ("1m", "5m", "15m", "30m", "1h", "2h", "4h", "8h", "1d"),
    "htx": ("1m", "5m", "15m", "30m", "1h", "4h", "1d"),
    "hyperliquid": ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "8h", "12h", "1d"),
    "kraken": ("1m", "5m", "15m", "30m", "1h", "4h", "1d"),
    "kucoin": ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d"),
    "mexc": ("1m", "5m", "15m", "30m", "1h", "4h", "8h", "1d"),
    "okx": ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d"),
}
_TIMEFRAMES: dict[str, dict] = {}
_ccxt_ready = False
_ccxt_import_lock = threading.Lock()


def _import_ccxt() -> None:
    global _ccxt_ready
    if _ccxt_ready:
        return
    with _ccxt_import_lock:
        if _ccxt_ready:
            return
        import ccxt  # noqa: F401
        import ccxt.async_support  # noqa: F401
        import ccxt.pro  # noqa: F401
        _ccxt_ready = True


async def ensure_ccxt() -> None:
    """Import CCXT off the event loop before the first REST/WS call touches it."""
    if _ccxt_ready:
        return
    await asyncio.to_thread(_import_ccxt)


def _venue_timeframes(source_id: str) -> dict:
    cached = _TIMEFRAMES.get(source_id)
    if cached is not None:
        return cached
    import ccxt.async_support
    offered = dict(getattr(ccxt.async_support, source_id)().timeframes or {})
    _TIMEFRAMES[source_id] = offered
    return offered


class CryptoSource(Source):
    id = "ccxt"
    descriptor = {
        "name": "Crypto exchanges", "sourceIds": sorted(VENUES),
        "kinds": ["bars", "quotes", "trades", "order_book", "funding_rate", "open_interest"],
        "assetClasses": ["crypto", "tokenized_equity", "equity", "index", "fx", "commodity", "precious_metal"],
        "credentials": "none", "paid": False, "supports": ["catalog", "history", "live"],
    }

    # Live endpoints (tests point these at local fake services).
    urls = {"okx:business": crypto_live.OKX_BUSINESS, "okx:public": crypto_live.OKX_PUBLIC,
            "binance:spot": crypto_live.BINANCE_SPOT, "binance:usdm": crypto_live.BINANCE_USDM,
            "binance:coinm": crypto_live.BINANCE_COINM}
    binance_rotate = crypto_live.BINANCE_ROTATE
    heartbeat: float | None = None
    poll_seconds = {"funding_rate": 10.0, "open_interest": 30.0}

    def __init__(self, market):
        super().__init__(market)
        self._clients: dict[tuple[str, str], Any] = {}
        self._pro: dict[tuple[str, str], Any] = {}
        self._loading: dict[tuple[str, str], asyncio.Task] = {}
        self._pools: dict[str, Any] = {}
        # Venues whose own data files Market reads: each declares its history rows and answers from its files.
        self.files = {"binance": binance_files.BinanceFiles(self), "bybit": bybit_files.BybitFiles(self),
                      "gate": gate_files.GateFiles(self), "okx": okx_files.OkxFiles(self)}

    async def probe(self, source_id: str):
        """Check a public spot price without loading all spot and derivatives instruments."""
        if source_id == "binance":
            data = await self.egress.json(source_id, network.BINANCE_SPOT_DATA_API + "/ticker/price",
                                          params={"symbol": "BTCUSDT"})
            price = data.get("price") if isinstance(data, dict) and data.get("symbol") == "BTCUSDT" else None
        elif source_id == "okx":
            data = await self.egress.json(source_id, "https://www.okx.com/api/v5/market/ticker",
                                          params={"instId": "BTC-USDT"})
            rows = data.get("data") if isinstance(data, dict) and data.get("code") == "0" else None
            ticker = rows[0] if isinstance(rows, list) and len(rows) == 1 else None
            price = ticker.get("last") if isinstance(ticker, dict) and ticker.get("instId") == "BTC-USDT" else None
        else:
            return NotImplemented  # Keep the registered venue's standard historical sample.
        try:
            value = float(price)
        except (TypeError, ValueError, OverflowError):
            value = 0.0
        if not np.isfinite(value) or value <= 0:
            raise MarketError("no_data", t("No quote returned for {symbol}", symbol="BTC/USDT"), source_id=source_id)
        return value

    async def describe(self, source_id: str) -> dict:
        venue = VENUES[source_id]
        scope = {"venues": [source_id]}
        periods = []
        # Only periods the venue gives (CCXT's list) and cuts on the UTC grid; Market aggregates the others.
        # Built-in venues use the verified static table so startup never blocks on importing CCXT.
        offered = _STATIC_TIMEFRAMES.get(source_id) or _TIMEFRAMES.get(source_id)
        if offered is None:
            offered = await asyncio.to_thread(_venue_timeframes, source_id)
        for timeframe in INTRADAY + ("1d",):
            if timeframe not in offered or timeframe in venue.get("off_grid", ()):
                continue
            step = timeframe_nanoseconds(timeframe)
            if "bars_back" in venue:
                depth = f"PT{venue['bars_back'] * step // 60_000_000_000}M"
            else:
                depth = venue["depth"]
            periods.append((timeframe, depth, venue["rows"],
                            {"basisRows": venue["basis_rows"]} if "basis_rows" in venue else {}))
        files = self.files.get(source_id)
        rows = files.declare(scope, periods) if files is not None else []
        kinds = {item["kind"] for item in rows}
        if "bars" not in kinds:
            if source_id in FUNDING_VENUES or source_id in ("deribit", "kraken"):
                rows.append(row({**scope, "marketTypes": ["spot"]}, "bars", periods, live="realtime",
                                live_periods=["1m"], price_bases=["last"]))
                rows.append(row({**scope, "marketTypes": ["swap", "future", "option"]}, "bars", periods, live="realtime",
                                live_periods=["1m"], price_bases=["last", "mark", "index"]))
            else:
                rows.append(row(scope, "bars", periods, live="realtime", live_periods=["1m"], price_bases=["last"]))
        rows.append(row(scope, "quotes", live="realtime"))
        if "trades" not in kinds:
            if source_id in TRADES_VENUES:
                rows.append(row(scope, "trades", [("1m", "P7D", 1000)], live="realtime"))
            else:
                rows.append(row(scope, "trades", live="realtime"))
        if "order_book" not in kinds:
            rows.append(row(scope, "order_book", live="realtime"))
        if source_id in FUNDING_VENUES and "funding_rate" not in kinds:
            base_tf = "1h" if source_id in ("bybit", "gate", "kucoin", "hyperliquid", "kraken") else "8h"
            rows.append(row({**scope, "marketTypes": ["swap"]}, "funding_rate", [(base_tf, "P90D", 100)], live="realtime"))
        if (source_id in OPEN_INTEREST_LIVE or source_id in OPEN_INTEREST_HISTORY) and "open_interest" not in kinds:
            history = [("5m", OPEN_INTEREST_HISTORY[source_id][1], OPEN_INTEREST_HISTORY[source_id][0])] \
                if source_id in OPEN_INTEREST_HISTORY else []
            rows.append(row({**scope, "marketTypes": ["swap", "future"]}, "open_interest", history,
                            live="realtime" if source_id in OPEN_INTEREST_LIVE else "none"))
        return coverage(rows, concurrency=venue["concurrency"], rpm=None, per_connection=200)

    # ── clients and catalogs ────────────────────────────────────────────────

    def _route_kwargs(self, venue: str) -> dict[str, Any]:
        if self.egress is None or self.egress.source_policy(venue) is None:
            return {}
        return {"route_resolver": self.egress.resolver_for(venue)}

    def client(self, venue: str, environment: str = "production"):
        key = (venue, environment)
        client = self._clients.get(key)
        if client is None:
            client = network.ccxt_client(venue, environment=environment, **self._route_kwargs(venue))
            self._clients[key] = client
        return client

    async def markets(self, venue: str, environment: str = "production") -> dict:
        await ensure_ccxt()
        client = self.client(venue, environment)
        if client.markets:
            return client.markets
        key = (venue, environment)
        task = self._loading.get(key)
        if task is None or task.done():
            task = self._loading[key] = asyncio.create_task(self._load(venue, client, environment))
            task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        await asyncio.shield(task)
        return client.markets

    async def _load(self, venue: str, client, environment: str) -> None:
        """The venue's market list, fetched and parsed by a synchronous client in a worker thread, then handed to
        ``client`` as it is (CCXT's ``set_markets_from_exchange``): parsing it on the event loop stalled every chart
        and quote 0.4-0.75 s on Binance."""
        def load():
            loader = network.ccxt_client(
                venue,
                environment=environment,
                sync=True,
                **self._route_kwargs(venue),
            )
            if venue == "binance" and environment == "production":
                loader.urls["api"].update(network.BINANCE_FUTURES_CATALOG)
            loader.load_markets()
            return loader

        async def in_thread():
            return await asyncio.to_thread(load)
        client.set_markets_from_exchange(await self._call(venue, in_thread))

    async def catalog(self, source_id: str, scope: dict, environment: str, cursor: str | None
                      ) -> tuple[list[dict], str | None]:
        markets = await self.markets(source_id, environment)
        categories = {}
        if source_id == "gate" and environment == "production":
            client = self.client(source_id, environment)
            rows = await self._call(source_id, client.publicSpotGetCurrencies)
            categories = {item["currency"]: item.get("category") for item in rows}
        records = [record_of(source_id, market, categories) for market in markets.values()
                   if market["expiry"] is None or market["expiry"] > now_ns() // MS]
        if source_id == "binance" and environment == "production":
            records += await self._binance_delisted(markets)
        return [{"type": "contract", "instrument": record} for record in records], None

    async def _binance_delisted(self, markets: dict) -> list[dict]:
        """Spot pairs and USD-M perpetuals that only Binance's files still have (inactive, searchable with
        includeInactive). A listing failure leaves the catalog as the API gave it."""
        known = {"spot": set(), "futures/um": set()}
        for market in markets.values():
            if market["spot"]:
                known["spot"].add(market["id"])
            elif market["swap"] and market["linear"]:
                known["futures/um"].add(market["id"])
        out = []
        for fam in ("spot", "futures/um"):
            try:
                codes = await self.files["binance"].delisted(fam, known[fam])
            except MarketError:
                continue
            for code in codes:
                record = delisted_record(code, fam)
                if record is not None:
                    out.append(record)
        return out

    # ── history ─────────────────────────────────────────────────────────────

    async def history(self, source_id: str, target: Target, kind: str, timeframe: str | None, price_basis: str,
                      start: int, end: int,
                      archive: tuple[str, int] | None = None) -> History:
        files = self.files.get(source_id) if target.environment == "production" else None
        if files is not None:
            return await files.history(target, kind, timeframe, price_basis, start, end, archive)
        return await self._rest_history(source_id, target, kind, timeframe, price_basis, start, end)

    async def _rest_history(self, source_id: str, target: Target, kind: str, timeframe: str | None,
                            price_basis: str, start: int, end: int) -> History:
        await ensure_ccxt()
        if kind == "funding_rate":
            return await self._funding(source_id, target, start, end)
        if kind == "open_interest" and source_id in OPEN_INTEREST_HISTORY:
            return await self._open_interest(source_id, target, start, end)
        if kind == "trades" and source_id in TRADES_VENUES:
            return await self._trades_history(source_id, target, start, end)
        if kind != "bars":
            raise MarketError("unsupported", t("{Source} doesn't provide {kind}", Source=network.source_name(source_id), kind=t(kind.replace("_", " "))), source_id=source_id)
        _api_basis(source_id, price_basis)
        client = self.client(source_id, target.environment)
        markets = await self.markets(source_id, target.environment)
        symbol = target.instrument["symbol"]
        step = timeframe_nanoseconds(timeframe)
        venue = VENUES[source_id]
        limit = venue.get("basis_rows", {}).get(price_basis, venue["rows"])
        params = {}
        if price_basis in ("mark", "index"):
            params["price"] = price_basis
            if source_id == "okx" and price_basis == "index":  # CCXT sends instFamily, empty for a spot pair
                params["instId"] = _okx_index_id(markets[symbol])
        stop = min(end, now_ns())
        if start >= stop:
            return empty_history("source_has_none")
        none = []
        if "bars_back" in venue:
            # Guard against strict rolling depth limits (e.g. Gate 10,000-bar REST limit with clock skew).
            margin = min(10, max(1, venue["bars_back"] // 100))
            cutoff = now_ns() - max(1, venue["bars_back"] - margin) * step
            if stop <= cutoff:
                return empty_history("source_has_none")
            if start < cutoff:
                none.append((start, cutoff))
                start = cutoff
        count = min(limit, max(1, -(-(stop - start) // step)))

        async def fetch(at: int) -> list:
            # Bitget treats startTime as exclusive (> startTime), dropping the boundary bar.
            req_since = max(0, at // MS - 1) if source_id == "bitget" else at // MS
            req_count = min(limit, count + 1) if source_id == "bitget" else count
            try:
                return await self._call(source_id, client.fetch_ohlcv, symbol, _ccxt_timeframe(timeframe), req_since,
                                        req_count, params)
            except MarketError as exc:
                cause = str(exc.__cause__ or "")
                if source_id == "gate" and ("too long ago" in cause.lower() or "10000" in cause):
                    return []
                raise

        raw = await fetch(start)
        if not raw and start + count * step < stop:
            # Nothing in this window: before the listing (a contract listed after the source's depth) or after a
            # delisting. The first window with bars is found by doubling then halving the distance (a few requests
            # where walking window by window took thousands on 1m), assuming no window-long hole before it.
            span, windows = count * step, -(-(stop - start) // (count * step))
            empty, found, probe = 0, None, 1
            while found is None and empty < windows - 1:
                at = min(probe, windows - 1)
                rows = await fetch(start + at * span)
                if rows:
                    found = (at, rows)
                else:
                    empty, probe = at, probe * 2
            if found is None:
                return History(bars.empty(), None, "source_has_none")
            while found[0] - empty > 1:
                middle = (empty + found[0]) // 2
                rows = await fetch(start + middle * span)
                if rows:
                    found = (middle, rows)
                else:
                    empty = middle
            begin = start + found[0] * span
            none, start, raw = none + [(start, begin)], begin, found[1]
        columns = _ohlcv_columns(raw, step, source_id, timeframe)
        if price_basis in ("mark", "index") and bars.length(columns):
            columns["volume"] = np.full(bars.length(columns), np.nan)  # CCXT reads the confirm flag as volume
        elif bars.length(columns):
            scale, is_inverse = _volume_conversion(source_id, target.instrument, price_basis)
            if is_inverse or scale != 1.0:
                if is_inverse:
                    close = columns["close"]
                    columns["volume"] = np.where(close > 0, columns["volume"] * scale / close, columns["volume"])
                else:
                    columns["volume"] = columns["volume"] * scale
        columns = bars.window(columns, start, stop)
        columns = bars.take(columns, columns["close_time"] <= now_ns())
        last = int(columns["time"][-1]) if bars.length(columns) else None
        reached = last is not None and last + step >= stop
        next_start = None if reached or last is None else last + step
        if last is None and len(raw) == 0:
            return History(columns, None, "source_has_none")  # the last window up to stop holds nothing
        if last is None:
            next_start = None
        return History(columns, next_start, none=none)

    async def _funding(self, source_id: str, target: Target, start: int, end: int) -> History:
        client = self.client(source_id, target.environment)
        await self.markets(source_id, target.environment)
        symbol = target.instrument["symbol"]
        page_limit = 100
        collected: list[dict] = []
        if source_id == "bitget":
            # Bitget paginates newest-first via pageNo and ignores since/until.
            for page_no in range(1, 51):
                raw = await self._call(source_id, client.fetch_funding_rate_history, symbol, None, page_limit,
                                       {"pageNo": page_no})
                if not raw:
                    break
                collected.extend(raw)
                oldest = min(int(item["timestamp"]) * MS for item in raw)
                if oldest < start or len(raw) < page_limit:
                    break
            next_start = None
        elif source_id in ("okx", "bybit"):
            # OKX and Bybit return newest rows up to `until`; walk backward from `end` down to `start`.
            until_ms = end // MS if source_id == "okx" else (end - 1) // MS
            for _ in range(50):
                raw = await self._call(source_id, client.fetch_funding_rate_history, symbol, start // MS, page_limit,
                                       {"until": until_ms})
                if not raw:
                    break
                collected.extend(raw)
                oldest_ms = min(int(item["timestamp"]) for item in raw)
                if oldest_ms * MS <= start or len(raw) < page_limit:
                    break
                next_until = oldest_ms if source_id == "okx" else oldest_ms - 1
                if next_until >= until_ms:
                    break
                until_ms = next_until
            next_start = None
        else:
            raw = await self._call(source_id, client.fetch_funding_rate_history, symbol, start // MS, page_limit)
            collected.extend(raw)
            last_raw = max((int(item["timestamp"]) * MS for item in raw), default=None)
            next_start = None if last_raw is None or len(raw) < page_limit or last_raw + MS >= end else last_raw + MS
        if not collected:
            return History(bars.empty(bars.FUNDING_COLUMNS), None, "source_has_none")
        times = np.asarray([int(item["timestamp"]) * MS for item in collected], dtype=np.int64)
        rates = np.asarray([extract_funding_rate(source_id, item) for item in collected], dtype=np.float64)
        declared_intervals = [extract_funding_interval_hours(source_id, item) for item in collected]
        ordered = bars.sort_unique({"time": times, "rate": rates})
        inferred = bars.funding_intervals(ordered["time"])
        if any(h is not None for h in declared_intervals) and len(ordered["time"]) == 1:
            first_h = next(h for h in declared_intervals if h is not None)
            ordered["intervalHours"] = np.asarray([first_h], dtype=np.float64)
        else:
            ordered["intervalHours"] = inferred
        columns = bars.window(ordered, start, end)
        if not bars.length(columns):
            return History(columns, None, "source_has_none")
        return History(columns, next_start)

    async def _open_interest(self, source_id: str, target: Target, start: int, end: int) -> History:
        """The contract's open interest every 5 minutes (CCXT's fetchOpenInterestHistory). Each request names a window
        of at most one request's rows: a venue answers the newest rows of what it is asked (KuCoin), not the oldest."""
        client = self.client(source_id, target.environment)
        await self.markets(source_id, target.environment)
        rows = OPEN_INTEREST_HISTORY[source_id][0]
        stop = min(end, start + rows * OPEN_INTEREST_STEP)
        symbol = target.instrument["symbol"]
        if source_id == "okx":
            # Contracts (oi) and dollars (oiUsd) of this contract, newest first; begin and end are exclusive.
            answer = await self._call(source_id, client.publicGetRubikStatContractsOpenInterestHistory,
                                      {"instId": client.market(symbol)["id"], "period": "5m",
                                       "begin": str(start // MS - 1), "end": str(stop // MS), "limit": str(rows)})
            raw = [{"timestamp": int(ts), "openInterestAmount": float(oi), "openInterestValue": float(usd)}
                   for ts, oi, _ccy, usd in answer["data"]]
        else:
            raw = await self._call(source_id, client.fetch_open_interest_history, symbol, "5m", start // MS, rows,
                                   {"until": (stop - 1) // MS})
        values = [crypto_live.open_interest_values(item, target.instrument) for item in raw]
        columns = {"time": np.asarray([int(item["timestamp"]) * MS for item in raw], dtype=np.int64),
                   "value": float_column([b for b, _q in values]), "valueQuote": float_column([q for _b, q in values])}
        valid = ~(np.isnan(columns["value"]) & np.isnan(columns["valueQuote"]))
        columns = bars.window(bars.sort_unique(bars.take(columns, valid)), start, stop)
        return History(columns, stop if stop < end else None,
                       None if bars.length(columns) else "source_has_none")

    async def _okx_trades_history(
        self,
        target: Target,
        start: int,
        stop: int,
        *,
        max_pages: int = 12,
        budget_s: float = 2.5,
    ) -> History:
        """Paginate OKX ``/api/v5/market/history-trades`` backward across ``[start, stop)``.

        OKX returns newest-first: ``type="2"`` anchors at ``stop`` by timestamp, and ``type="1"`` steps
        cleanly backward trade-by-trade using ``tradeId``. In production, once page 0 establishes the
        anchor ``tradeId``, contiguous ``tradeId`` pages are fetched in rate-paced 3-way parallel waves
        within an explicit time budget (``budget_s``) so partial progress is always returned cleanly
        with an exact ``fetched_start`` instead of being discarded by an outer timeout.
        """
        from ..microstructure import normalize_timestamp_ns, normalize_trade_side

        loop = asyncio.get_running_loop()
        t0 = loop.time()
        client = self.client("okx", target.environment)
        markets = await self.markets("okx", target.environment)
        symbol = target.instrument["symbol"]
        inst_id = target.instrument.get("nativeId") or markets[symbol]["id"]
        limit = 100
        times: list[int] = []
        prices: list[float] = []
        sizes: list[float] = []
        sides: list[int] = []
        seen_ids: set[str] = set()
        prev_cursor_id: str | None = None
        oldest_ts_ns: int | None = None
        exhausted = False
        stopped_early = False

        def _ingest_page(data: list) -> tuple[int | None, str | None, int | None]:
            nonlocal oldest_ts_ns
            page_oldest_ts: int | None = None
            page_oldest_id: str | None = None
            page_oldest_id_int: int | None = None
            for item in data:
                if not isinstance(item, dict):
                    continue
                raw_ts = item.get("ts")
                if raw_ts is None:
                    continue
                ts_ns = normalize_timestamp_ns(raw_ts)
                tid = str(item.get("tradeId") or "").strip()
                if page_oldest_ts is None or ts_ns < page_oldest_ts:
                    page_oldest_ts = ts_ns
                if tid:
                    if tid.isdigit():
                        tid_int = int(tid)
                        if page_oldest_id_int is None or tid_int < page_oldest_id_int:
                            page_oldest_id_int = tid_int
                            page_oldest_id = tid
                    elif page_oldest_id is None:
                        page_oldest_id = tid
                if tid and tid in seen_ids:
                    continue
                if tid:
                    seen_ids.add(tid)
                if not (start <= ts_ns < stop):
                    continue
                px_raw = item.get("px")
                sz_raw = item.get("sz")
                if px_raw is None or sz_raw is None:
                    continue
                px = float(px_raw)
                sz = crypto_live.trade_base_size(target.instrument, float(sz_raw), px)
                side_int, _ = normalize_trade_side("okx", item.get("side"))
                times.append(ts_ns)
                prices.append(px)
                sizes.append(sz)
                sides.append(side_int)
            if page_oldest_ts is not None and (oldest_ts_ns is None or page_oldest_ts < oldest_ts_ns):
                oldest_ts_ns = page_oldest_ts
            return page_oldest_ts, page_oldest_id, page_oldest_id_int

        hard_cap = max_pages + 10
        can_fast_wave = (
            target.environment == "production"
            and hasattr(self, "egress")
            and "publicGetMarketHistoryTrades" not in getattr(client, "__dict__", {})
            and type(client).__module__.startswith("ccxt")
        )

        async def _fetch_okx_page(params: dict[str, str]) -> dict:
            for attempt in range(2):
                rem = max(1.0, min(4.0, budget_s - (loop.time() - t0) + 1.2))
                try:
                    return await self.egress.json(
                        "okx", "https://www.okx.com/api/v5/market/history-trades", params=params, timeout=rem
                    )
                except MarketError as exc:
                    if exc.code == "rate_limited" and attempt == 0 and (loop.time() - t0) + 0.75 < budget_s:
                        await asyncio.sleep(0.75)
                        continue
                    raise
            return {}

        params0 = {"instId": inst_id, "type": "2", "after": str((stop + MS - 1) // MS), "limit": str(limit)}
        if can_fast_wave:
            resp0 = await _fetch_okx_page(params0)
        else:
            resp0 = await self._call("okx", client.publicGetMarketHistoryTrades, params0)
        data0 = resp0.get("data") if isinstance(resp0, dict) else None
        if not isinstance(data0, list) or not data0:
            exhausted = True
        else:
            p0_oldest_ts, p0_oldest_id, p0_oldest_id_int = _ingest_page(data0)
            if p0_oldest_ts is None or p0_oldest_ts < start or len(data0) < limit or p0_oldest_id is None:
                exhausted = True
            else:
                prev_cursor_id = p0_oldest_id
                pages_done = 1
                if can_fast_wave and p0_oldest_id_int is not None:
                    cursor_int = p0_oldest_id_int
                    while not exhausted and pages_done < hard_cap:
                        if pages_done >= max_pages and (oldest_ts_ns is None or oldest_ts_ns + MS < stop):
                            stopped_early = True
                            break
                        if loop.time() - t0 >= budget_s:
                            stopped_early = True
                            break
                        wave = min(3, hard_cap - pages_done)
                        if pages_done < max_pages:
                            wave = min(wave, max_pages - pages_done)
                        wave_cursors = [cursor_int - k * limit for k in range(wave) if cursor_int - k * limit > 0]
                        if not wave_cursors:
                            exhausted = True
                            break
                        wave_t0 = loop.time()
                        results = await asyncio.gather(
                            *(
                                _fetch_okx_page({"instId": inst_id, "type": "1", "after": str(c), "limit": str(limit)})
                                for c in wave_cursors
                            ),
                            return_exceptions=True,
                        )
                        pages_done += len(wave_cursors)
                        next_min_int: int | None = None
                        stopped_mid_wave = False
                        for res in results:
                            if isinstance(res, (asyncio.CancelledError, NetworkConfigurationError)):
                                raise res
                            if isinstance(res, BaseException):
                                stopped_mid_wave = True
                                stopped_early = True
                                break
                            rows = res.get("data") if isinstance(res, dict) else None
                            if not isinstance(rows, list) or not rows:
                                exhausted = True
                                break
                            w_ts, _w_id, w_id_int = _ingest_page(rows)
                            if w_id_int is not None and (next_min_int is None or w_id_int < next_min_int):
                                next_min_int = w_id_int
                            if w_ts is None or w_ts < start or len(rows) < limit:
                                exhausted = True
                                break
                        if stopped_mid_wave or next_min_int is None or next_min_int >= cursor_int:
                            stopped_early = True
                            break
                        cursor_int = next_min_int
                        if not exhausted and pages_done < max_pages:
                            elapsed = loop.time() - wave_t0
                            wait = 0.32 - elapsed
                            if wait > 0:
                                if (loop.time() - t0) + wait >= budget_s:
                                    stopped_early = True
                                    break
                                await asyncio.sleep(wait)
                else:
                    for page in range(1, hard_cap):
                        if page >= max_pages and (oldest_ts_ns is None or oldest_ts_ns + MS < stop):
                            stopped_early = True
                            break
                        if loop.time() - t0 >= budget_s:
                            stopped_early = True
                            break
                        params = {"instId": inst_id, "type": "1", "after": prev_cursor_id, "limit": str(limit)}
                        try:
                            resp = await self._call("okx", client.publicGetMarketHistoryTrades, params)
                        except (TimeoutError, MarketError):
                            stopped_early = True
                            break
                        data = resp.get("data") if isinstance(resp, dict) else None
                        if not isinstance(data, list) or not data:
                            exhausted = True
                            break
                        page_oldest_ts, page_oldest_id, _ = _ingest_page(data)
                        if page_oldest_ts is None or page_oldest_ts < start or len(data) < limit:
                            exhausted = True
                            break
                        if page_oldest_id is None or page_oldest_id == prev_cursor_id:
                            exhausted = True
                            break
                        prev_cursor_id = page_oldest_id

        fetched_start: int | None = None
        if not exhausted:
            if oldest_ts_ns is not None:
                boundary = max(start, oldest_ts_ns + MS)
                fetched_start = boundary if start < boundary < stop else stop
            else:
                fetched_start = stop

        if not times:
            if fetched_start is not None:
                return History({}, fetched_start=fetched_start)
            if stopped_early or stop >= now_ns() - 30 * NS:
                return History({}, fetched_start=stop)
            return History({}, None, "source_has_none")

        t_arr = np.asarray(times, dtype=np.int64)
        p_arr = np.asarray(prices, dtype=np.float64)
        s_arr = np.asarray(sizes, dtype=np.float64)
        side_arr = np.asarray(sides, dtype=np.int8)
        if fetched_start is not None and fetched_start < stop:
            mask = t_arr >= fetched_start
            t_arr, p_arr, s_arr, side_arr = t_arr[mask], p_arr[mask], s_arr[mask], side_arr[mask]
        if not len(t_arr):
            return History({}, fetched_start=fetched_start if fetched_start is not None else stop)
        order = np.argsort(t_arr, kind="mergesort")
        cols = {
            "time": t_arr[order],
            "price": p_arr[order],
            "size": s_arr[order],
            "side": side_arr[order],
        }
        return History(cols, fetched_start=fetched_start)

    async def _binance_trades_history(
        self,
        target: Target,
        start: int,
        stop: int,
        *,
        max_pages: int = 6,
        budget_s: float = 2.5,
    ) -> History:
        """Paginate Binance ``aggTrades`` backward across ``[start, stop)`` via ``endTime`` then ``fromId``."""
        from ..microstructure import normalize_timestamp_ns, normalize_trade_side

        loop = asyncio.get_running_loop()
        t0 = loop.time()
        client = self.client("binance", target.environment)
        await self.markets("binance", target.environment)
        symbol = target.instrument["symbol"]
        limit = 1000
        times: list[int] = []
        prices: list[float] = []
        sizes: list[float] = []
        sides: list[int] = []
        seen_ids: set[str] = set()
        prev_min_id: int | None = None
        oldest_ts_ns: int | None = None
        exhausted = False
        stopped_early = False

        hard_cap = max_pages + 6
        end_ms = max(0, (stop - 1) // MS)
        start_ms = max(0, start // MS)
        # Binance aggTrades allows at most a 1-hour [startTime, endTime] window.
        p0_start_ms = max(start_ms, max(0, end_ms - 3_599_000))
        for page in range(hard_cap):
            if page >= max_pages and (oldest_ts_ns is None or oldest_ts_ns + MS < stop):
                stopped_early = True
                break
            if page > 0 and loop.time() - t0 >= budget_s:
                stopped_early = True
                break
            if page == 0:
                params: dict = {"startTime": p0_start_ms, "endTime": end_ms}
            else:
                if prev_min_id is None or prev_min_id <= 0:
                    exhausted = True
                    break
                params = {"fromId": max(0, prev_min_id - limit)}
            try:
                raw = await self._call("binance", client.fetch_trades, symbol, None, limit, params)
            except (TimeoutError, MarketError):
                if page == 0:
                    raise
                stopped_early = True
                break
            if not raw:
                if page == 0 and p0_start_ms > start_ms:
                    oldest_ts_ns = p0_start_ms * MS
                    break
                exhausted = True
                break
            page_oldest_ts: int | None = None
            page_min_id: int | None = None
            for item in raw:
                raw_ts = item.get("timestamp")
                if raw_ts is None:
                    continue
                ts_ns = normalize_timestamp_ns(raw_ts)
                tid = str(item.get("id") or "").strip()
                if tid.isdigit():
                    tid_int = int(tid)
                    if page_min_id is None or tid_int < page_min_id:
                        page_min_id = tid_int
                if page_oldest_ts is None or ts_ns < page_oldest_ts:
                    page_oldest_ts = ts_ns
                if tid and tid in seen_ids:
                    continue
                if tid:
                    seen_ids.add(tid)
                if not (start <= ts_ns < stop):
                    continue
                px_raw = item.get("price")
                sz_raw = item.get("amount")
                if px_raw is None or sz_raw is None:
                    continue
                px = float(px_raw)
                sz = crypto_live.trade_base_size(target.instrument, float(sz_raw), px)
                info = item.get("info") if isinstance(item.get("info"), dict) else {}
                is_buyer_maker = info.get("m") if isinstance(info.get("m"), bool) else None
                side_int, _ = normalize_trade_side("binance", item.get("side"), is_buyer_maker=is_buyer_maker)
                times.append(ts_ns)
                prices.append(px)
                sizes.append(sz)
                sides.append(side_int)
            if page_oldest_ts is not None and (oldest_ts_ns is None or page_oldest_ts < oldest_ts_ns):
                oldest_ts_ns = page_oldest_ts
            if page_oldest_ts is None or page_oldest_ts < start or (page == 0 and len(raw) < limit and p0_start_ms <= start_ms):
                exhausted = True
                break
            if page_min_id is None or (prev_min_id is not None and page_min_id >= prev_min_id):
                exhausted = True
                break
            prev_min_id = page_min_id

        fetched_start: int | None = None
        if not exhausted:
            if oldest_ts_ns is not None:
                boundary = max(start, oldest_ts_ns + MS)
                fetched_start = boundary if start < boundary < stop else stop
            else:
                fetched_start = stop

        if not times:
            if fetched_start is not None:
                return History({}, fetched_start=fetched_start)
            if stopped_early or stop >= now_ns() - 30 * NS:
                return History({}, fetched_start=stop)
            return History({}, None, "source_has_none")

        t_arr = np.asarray(times, dtype=np.int64)
        p_arr = np.asarray(prices, dtype=np.float64)
        s_arr = np.asarray(sizes, dtype=np.float64)
        side_arr = np.asarray(sides, dtype=np.int8)
        if fetched_start is not None and fetched_start < stop:
            mask = t_arr >= fetched_start
            t_arr, p_arr, s_arr, side_arr = t_arr[mask], p_arr[mask], s_arr[mask], side_arr[mask]
        if not len(t_arr):
            return History({}, fetched_start=fetched_start if fetched_start is not None else stop)
        order = np.argsort(t_arr, kind="mergesort")
        cols = {
            "time": t_arr[order],
            "price": p_arr[order],
            "size": s_arr[order],
            "side": side_arr[order],
        }
        return History(cols, fetched_start=fetched_start)

    async def _trades_history(self, source_id: str, target: Target, start: int, end: int) -> History:
        """Free historical trades via OKX ``history-trades``, Binance ``aggTrades``, or CCXT ``fetch_trades``."""
        from ..microstructure import normalize_timestamp_ns, normalize_trade_side

        stop = min(end, now_ns())
        if start >= stop:
            return History({}, fetched_start=end)
        if source_id == "okx":
            return await self._okx_trades_history(target, start, stop)
        if source_id == "binance":
            return await self._binance_trades_history(target, start, stop)

        client = self.client(source_id, target.environment)
        await self.markets(source_id, target.environment)
        symbol = target.instrument["symbol"]
        limit = 1000
        since_ms = max(0, start // MS)
        params = {"endTime": max(since_ms, (stop - 1) // MS)} if source_id == "binance" else {}
        raw = await self._call(source_id, client.fetch_trades, symbol, since_ms, limit, params)
        if not raw:
            if stop >= now_ns() - 30 * NS:
                return History({}, fetched_start=stop)
            return History({}, None, "source_has_none")
        times: list[int] = []
        prices: list[float] = []
        sizes: list[float] = []
        sides: list[int] = []
        max_ts = -1
        for item in raw:
            raw_ts = item.get("timestamp")
            if raw_ts is None:
                continue
            ts_ns = normalize_timestamp_ns(raw_ts)
            if ts_ns > max_ts:
                max_ts = ts_ns
            if not (start <= ts_ns < stop):
                continue
            px_raw = item.get("price")
            sz_raw = item.get("amount")
            if px_raw is None or sz_raw is None:
                continue
            px = float(px_raw)
            sz = crypto_live.trade_base_size(target.instrument, float(sz_raw), px)
            info = item.get("info") if isinstance(item.get("info"), dict) else {}
            is_buyer_maker = info.get("m") if source_id == "binance" and isinstance(info.get("m"), bool) else None
            side_int, _ = normalize_trade_side(
                source_id, item.get("side"), is_buyer_maker=is_buyer_maker, normalized_taker=True,
            )
            times.append(ts_ns)
            prices.append(px)
            sizes.append(sz)
            sides.append(side_int)
        next_start = max_ts + MS if len(raw) >= limit and max_ts >= start and max_ts + MS < stop else None
        if not times:
            if source_id == "bybit" and stop < now_ns() - 600 * 10**9:
                # Bybit REST only returns recent trades; leave the span pending until the daily archive publishes.
                retry_at = ((stop // DAY_NS) + 2) * DAY_NS
                problem = MarketError("no_data", t("Fills in later"), source_id="bybit", retry_at=retry_at).problem()
                return History({}, unavailable=[(start, stop, retry_at, problem)])
            if next_start is None and stop >= now_ns() - 30 * NS:
                return History({}, fetched_start=stop)
            return History({}, next_start, None if next_start else "source_has_none")
        t_arr = np.asarray(times, dtype=np.int64)
        order = np.argsort(t_arr, kind="mergesort")
        cols = {
            "time": t_arr[order],
            "price": np.asarray(prices, dtype=np.float64)[order],
            "size": np.asarray(sizes, dtype=np.float64)[order],
            "side": np.asarray(sides, dtype=np.int8)[order],
        }
        return History(cols, next_start)

    async def _call(self, venue: str, function, *args):
        await ensure_ccxt()
        import ccxt

        try:
            return await function(*args)
        except ccxt.RateLimitExceeded as exc:
            status = _status(exc)
            if status in (403, 451) and not (venue == "bybit" and "10006" in str(exc)):
                raise network.status_error(venue, status, "") from exc
            retry_at = getattr(exc, "retry_at", None)
            raise MarketError("rate_limited", t("Rate limited"), source_id=venue, status=429,
                              retry_at=int(retry_at * 1e9) if retry_at else now_ns() + 30 * 10**9) from exc
        except ccxt.AuthenticationError as exc:
            raise MarketError("unauthorized", t("{Source} rejected the key", Source=VENUES[venue]["name"]), source_id=venue) from exc
        except ccxt.PermissionDenied as exc:
            if _status(exc) in network.REFUSED:
                raise network.status_error(venue, _status(exc), "") from exc
            raise MarketError("forbidden", t("Refused"), source_id=venue, status=_status(exc)) from exc
        except ccxt.BadSymbol as exc:
            raise MarketError("not_found", t("{Source} has no data for this symbol", Source=VENUES[venue]["name"]), source_id=venue) from exc
        except (ccxt.NetworkError, ccxt.ExchangeNotAvailable) as exc:
            status = _status(exc)
            if status is not None:
                raise network.status_error(venue, status, "") from exc
            url = getattr(exc, "url", None) or f"https://{venue}.invalid/"
            raise await self.egress.transport_failure(venue, url, exc) from exc
        except NetworkConfigurationError as exc:
            raise MarketError(
                "source_unavailable",
                t("Invalid proxy configuration for {Source}. Check Settings → Network.", Source=VENUES[venue]["name"]),
                source_id=venue,
                details={"reason": str(exc)[:280], "kind": "config_error"},
            ) from exc
        except ccxt.BaseError as exc:
            status = _status(exc)
            raise MarketError("source_unavailable", t("{Source} sent data TALYX can't read", Source=VENUES[venue]["name"]), source_id=venue,
                              status=status) from exc

    # ── live ────────────────────────────────────────────────────────────────

    def _pool(self, name: str):
        pool = self._pools.get(name)
        if pool is None:
            url = self.urls[name]
            if name.startswith("okx"):
                pool = crypto_live.okx_pool(self.egress, url, {})
            else:
                pool = crypto_live.binance_pool(self.egress, url, self.binance_rotate,
                                                inverse=(name == "binance:coinm"),
                                                **({"heartbeat": self.heartbeat} if self.heartbeat else {}))
            if self.heartbeat and name.startswith("okx"):
                pool.heartbeat = self.heartbeat
            self._pools[name] = pool
        return pool

    def live(self, source_id: str, target: Target, kind: str, timeframe: str | None, price_basis: str = "last",
             depth: int | None = None):
        if kind in ("ticker", "order_book", "trades"):
            return self._observe(source_id, target, kind, depth or 0)
        if kind in ("funding_rate", "open_interest"):
            return self._poll(source_id, target, kind)
        return self._live(source_id, target, kind, timeframe, price_basis)

    async def _observe(self, source_id: str, target: Target, kind: str, depth: int):
        markets = await self.markets(source_id, target.environment)
        symbol = target.instrument["symbol"]
        if symbol not in markets:
            raise MarketError("not_found", t("{Source} has no data for this symbol", Source=VENUES[source_id]["name"]), source_id=source_id)
        client = self.pro_client(source_id, target.environment)
        try:
            async for event in crypto_live.ccxt_observations(client, symbol, kind, depth, instrument=target.instrument):
                yield event
        except MarketError:
            raise
        except Exception as exc:  # noqa: BLE001 - CCXT errors map to Market codes
            raise await self._mapped(source_id, exc) from exc

    async def _poll(self, source_id: str, target: Target, kind: str):
        """Funding and open interest: few venues push them, so the REST value is polled."""
        await ensure_ccxt()
        client = self.client(source_id, target.environment)
        await self.markets(source_id, target.environment)
        symbol = target.instrument["symbol"]
        method = client.fetch_funding_rate if kind == "funding_rate" else client.fetch_open_interest
        instrument = target.instrument
        convert = crypto_live.funding_row if kind == "funding_rate" else \
            (lambda value: crypto_live.open_interest_row(value, instrument))
        interval = self.poll_seconds[kind]
        announced = False
        while True:
            value = await self._call(source_id, method, symbol)
            if not announced:
                announced = True
                yield {"type": "subscribed", "mode": "live"}
            yield {"type": "observation", "row": convert(value)}
            await asyncio.sleep(interval)

    async def option_chain(self, source_id: str, environment: str, underlying: str, expiry: int | None
                           ) -> tuple[dict, dict, int]:
        """Gate's options contracts (quotes, mark, open interest) and tickers (IV, greeks) for an underlying."""
        if source_id != "gate":
            raise MarketError("unsupported", t("{Source} doesn't provide {kind}", Source=VENUES[source_id]["name"], kind=t("option chain")), source_id=source_id)
        await ensure_ccxt()
        client = self.client(source_id, environment)
        await self.markets(source_id, environment)
        query = {"underlying": f"{underlying}_USDT"}
        if expiry is not None:
            query["expiration"] = expiry // 10**9
        contracts, tickers = await asyncio.gather(
            self._call(source_id, client.publicOptionsGetContracts, query),
            self._call(source_id, client.publicOptionsGetTickers, {"underlying": query["underlying"]}))
        return {row["name"]: row for row in contracts}, {row["name"]: row for row in tickers}, now_ns()

    async def recent_trades(self, source_id: str, target: Target, limit: int) -> list[dict]:
        await ensure_ccxt()
        client = self.client(source_id, target.environment)
        await self.markets(source_id, target.environment)
        trades = await self._call(source_id, client.fetch_trades, target.instrument["symbol"], None, limit)
        return [crypto_live.trade_row(item, target.instrument) for item in trades]

    async def _live(self, source_id: str, target: Target, kind: str, timeframe: str | None, price_basis: str):
        markets = await self.markets(source_id, target.environment)
        symbol = target.instrument["symbol"]
        market = markets.get(symbol)
        if market is None:
            raise MarketError("not_found", t("{Source} has no data for this symbol", Source=VENUES[source_id]["name"]), source_id=source_id)
        native = market["id"]
        if kind not in ("bars", "quotes"):
            raise MarketError("unsupported", t("{Source} doesn't provide {kind}", Source=VENUES[source_id]["name"], kind=t(kind.replace("_", " "))), source_id=source_id)
        if kind == "bars":
            _api_basis(source_id, price_basis)
        if source_id == "okx" and target.environment == "production":
            if kind == "bars":
                pool = self._pool("okx:business")
                inst = _okx_index_id(market) if price_basis == "index" else native
                key = f"{crypto_live.okx_channel(timeframe, price_basis)}:{inst}"
            else:
                pool = self._pool("okx:public")
                key = f"tickers:{native}"
            _register_contract(pool, native, not market["spot"])
            async for event in crypto_live.stream.events(pool, key):
                yield event
            return
        if source_id == "binance" and target.environment == "production" and price_basis == "last":
            name = "binance:spot" if market["spot"] else "binance:usdm" if market["linear"] else "binance:coinm"
            pool = self._pool(name)
            key = f"{native.lower()}@kline_{timeframe}" if kind == "bars" else f"{native.lower()}@ticker"
            async for event in crypto_live.stream.events(pool, key):
                yield event
            return
        client = self.pro_client(source_id, target.environment)
        if kind == "bars" and source_id == "coinbase" and timeframe == "1m":
            scale, is_inverse = _volume_conversion(source_id, target.instrument, price_basis)
            iterator = crypto_live.coinbase_minutes(client, symbol, volume_scale=scale, inverse_volume=is_inverse)
        elif kind == "bars":
            params = {"price": price_basis} if price_basis != "last" else {}
            scale, is_inverse = _volume_conversion(source_id, target.instrument, price_basis)
            iterator = crypto_live.ccxt_bars(client, symbol, timeframe, params,
                                             volume_scale=scale, inverse_volume=is_inverse)
        else:
            iterator = crypto_live.ccxt_ticker(client, symbol)
        try:
            async for event in iterator:
                yield event
        except MarketError:
            raise
        except Exception as exc:  # noqa: BLE001 - CCXT errors map to Market codes
            raise await self._mapped(source_id, exc) from exc

    def pro_client(self, venue: str, environment: str = "production"):
        key = (venue, environment)
        client = self._pro.get(key)
        if client is None:
            client = network.ccxt_client(
                venue,
                environment=environment,
                pro=True,
                **self._route_kwargs(venue),
            )
            self._pro[key] = client
            # The REST client's market list (loaded off the event loop): the live one would load and parse it again.
            rest = self._clients.get(key)
            if rest is not None and rest.markets:
                client.set_markets_from_exchange(rest)
        return client

    async def _mapped(self, venue: str, exc: BaseException) -> MarketError:
        async def fail():
            raise exc
        try:
            await self._call(venue, fail)
        except MarketError as mapped:
            return mapped
        return MarketError("source_unavailable", t("Can't reach {Source}. Check your network or proxy.", Source=VENUES[venue]["name"]),
                           source_id=venue, details={"reason": str(exc)})

    # ── trading terms ───────────────────────────────────────────────────────

    async def terms(self, source_id: str, target: Target) -> dict:
        """Fees, size rules, quantity unit, multiplier and tick of one contract, from the venue's market list."""
        markets = await self.markets(source_id, target.environment)
        instrument = target.instrument
        found = markets.get(instrument["symbol"])
        item: dict[str, Any] = {"fees": None, "minQuantity": None, "quantityIncrement": None, "quantityUnit": None,
                                "contractMultiplier": None, "priceIncrement": None, "unavailable": {}}
        unavailable = item["unavailable"]
        table = VENUE_FEES.get((source_id, instrument["marketType"]))
        if found is None:
            reason = f"{instrument['symbol']} is not in the {source_id} market list"
            for name in ("minQuantity", "quantityIncrement", "quantityUnit", "contractMultiplier", "priceIncrement"):
                unavailable[name] = reason
            _fees(item, None, table, reason)
            return item
        client = self.client(source_id, target.environment)
        info = found["info"] if isinstance(found.get("info"), dict) else {}
        _fees(item, found, table, f"{source_id} lists no fee and the venue table has none for "
                                  f"{instrument['marketType']}")
        amount = (found.get("limits") or {}).get("amount") or {}
        item["minQuantity"] = _positive(amount.get("min"))
        if item["minQuantity"] is None:
            unavailable["minQuantity"] = "the venue reports no minimum amount"
        item["quantityIncrement"], reason = _increment((found.get("precision") or {}).get("amount"),
                                                       client.precisionMode)
        if reason:
            unavailable["quantityIncrement"] = reason
        size = _positive(info.get("multiplier") if source_id == "gate" and found.get("option")
                         else found.get("contractSize"))
        if not found.get("contract"):
            item.update(quantityUnit="base", contractMultiplier="1")
        elif size is None:
            unavailable["contractMultiplier"] = "the venue reports no contract size"
            unavailable["quantityUnit"] = "the venue reports no contract size, so contracts versus base is unknown"
        else:
            # An amount is in the base asset only for a linear contract worth exactly one unit.
            item.update(contractMultiplier=size,
                        quantityUnit="base" if found.get("linear") is True and size == "1" else "contracts")
        tick = next((value for value in (_positive(info.get(name)) for name in _TICK_FIELDS.get(source_id, ()))
                     if value is not None), None)
        item["priceIncrement"], reason = (tick, None) if tick is not None else \
            _increment((found.get("precision") or {}).get("price"), client.precisionMode)
        if reason:
            unavailable["priceIncrement"] = reason
        return item

    # ── quotes ──────────────────────────────────────────────────────────────

    async def quotes(self, source_id: str, targets: list[Target], basis: str) -> dict[str, dict]:
        await ensure_ccxt()
        environment = targets[0].environment if targets else "production"
        client = self.client(source_id, environment)
        markets = await self.markets(source_id, environment)
        out: dict[str, dict] = {}
        symbols = {}
        for target in targets:
            symbol = target.instrument["symbol"]
            if symbol not in markets:
                out[target.instrument["instrumentId"]] = {"problem": MarketError(
                    "not_found", t("{Source} has no data for this symbol", Source=VENUES[source_id]["name"]), source_id=source_id).problem()}
            else:
                symbols[symbol] = target.instrument["instrumentId"]
        if not symbols:
            return out
        tickers: dict[str, dict] = {}
        try:
            if client.has.get("fetchTickers") and len(symbols) > 1:
                tickers = await self._call(source_id, client.fetch_tickers, list(symbols))
            else:
                for symbol in symbols:
                    tickers[symbol] = await self._call(source_id, client.fetch_ticker, symbol)
        except MarketError as exc:
            if len(symbols) == 1:
                for instrument_id in symbols.values():
                    out[instrument_id] = {"problem": exc.problem()}
                return out
            # One bad symbol fails a batch on some venues: ask one by one.
            for symbol, instrument_id in symbols.items():
                try:
                    tickers[symbol] = await self._call(source_id, client.fetch_ticker, symbol)
                except MarketError as single:
                    out[instrument_id] = {"problem": single.problem()}
        for symbol, instrument_id in symbols.items():
            if instrument_id in out:
                continue
            ticker = tickers.get(symbol)
            if ticker and source_id == "binance" and markets.get(symbol, {}).get("contract"):
                ticker = await self._enrich_binance_contract_ticker(client, symbol, ticker)
            out[instrument_id] = {"quote": crypto_live.quote_of_ticker(ticker)} if ticker else {
                "problem": MarketError("no_data", t("{Source} has no data for this symbol", Source=VENUES[source_id]["name"]),
                                       source_id=source_id).problem()}
        return out

    async def _enrich_binance_contract_ticker(self, client, symbol: str, ticker: dict) -> dict:
        """Populate bid/ask/mark/index on Binance futures tickers when /ticker/24hr omits them."""
        enriched = dict(ticker)
        info = dict(ticker.get("info") or {}) if isinstance(ticker.get("info"), dict) else {}
        enriched["info"] = info
        if enriched.get("bid") is None or enriched.get("ask") is None:
            try:
                book = await self._call("binance", client.fetch_bids_asks, [symbol])
                quote = book.get(symbol) if isinstance(book, dict) else None
                if quote:
                    if enriched.get("bid") is None:
                        enriched["bid"] = quote.get("bid")
                    if enriched.get("ask") is None:
                        enriched["ask"] = quote.get("ask")
            except MarketError:
                pass
        if info.get("markPrice") is None or info.get("indexPrice") is None:
            try:
                funding = await self._call("binance", client.fetch_funding_rate, symbol)
                if isinstance(funding, dict):
                    if funding.get("markPrice") is not None:
                        enriched["markPrice"] = funding["markPrice"]
                    if funding.get("indexPrice") is not None:
                        enriched["indexPrice"] = funding["indexPrice"]
            except MarketError:
                pass
        return enriched

    async def close_venue(self, venue: str) -> None:
        for key in [k for k in self._loading if k[0] == venue]:
            task = self._loading.pop(key)
            if not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, MarketError):
                    pass
        for key in [k for k in self._pools if k.split(":", 1)[0] == venue]:
            pool = self._pools.pop(key)
            await pool.close()
        for key in [k for k in self._clients if k[0] == venue]:
            client = self._clients.pop(key)
            await client.close()
        for key in [k for k in self._pro if k[0] == venue]:
            client = self._pro.pop(key)
            await client.close()

    async def reset_network(self, source_id: str) -> None:
        await self.close_venue(source_id)

    async def close(self) -> None:
        for pool in self._pools.values():
            await pool.close()
        self._pools.clear()
        for client in list(self._clients.values()) + list(self._pro.values()):
            await client.close()
        self._clients.clear()
        self._pro.clear()


_STATUS = re.compile(r"\b(?:GET|POST|PUT|DELETE)\s+\S+\s+([1-5]\d\d)\b|^\S+\s+([1-5]\d\d)\b")


def _status(exc) -> int | None:
    if exc.args and (status := network.handshake_status(exc.args[0])) is not None:  # CCXT Pro wraps it
        return status
    match = _STATUS.search(str(exc))
    if not match:
        return None
    return int(match.group(1) or match.group(2))


def _api_basis(source_id: str, price_basis: str) -> None:
    """Venue APIs give last, mark and index bars; premium index bars are only in Binance's files."""
    if price_basis not in ("last", "mark", "index"):
        raise MarketError("unsupported", (t("{source_id} publishes no {price_basis} bars through its API (premium index bars come only from Binance's files)",
                    source_id=VENUES[source_id]["name"], price_basis=price_basis)
                if price_basis == 'premium' else t("{source_id} publishes no {price_basis} bars through its API", source_id=VENUES[source_id]["name"], price_basis=price_basis)),
                          source_id=source_id)


def _ccxt_timeframe(timeframe: str) -> str:
    return timeframe


def _ohlcv_columns(raw: list, step: int, venue: str, timeframe: str) -> bars.Columns:
    if not raw:
        return bars.empty()
    array = np.asarray([[float("nan") if v is None else v for v in item[:6]] for item in raw], dtype=np.float64)
    times = array[:, 0].astype(np.int64) * MS
    grid = min(step, DAY_NS)
    if DAY_NS % grid == 0 and np.any(times % grid):
        raise MarketError("source_unavailable", t("{Source} sent data TALYX can't read", Source=VENUES[venue]["name"]), source_id=venue,
                          details={"reason": f"{timeframe} bars are not cut on the UTC grid"})
    columns = {"time": times, "close_time": times + step, "open": array[:, 1], "high": array[:, 2],
               "low": array[:, 3], "close": array[:, 4], "volume": array[:, 5]}
    return bars.sort_unique(columns)


def _okx_index_id(market: dict) -> str:
    """OKX keys index candles by the index (BTC-USDT), not by a contract (BTC-USDT-SWAP): a
    contract's instFamily, or the spot pair itself."""
    return market["info"].get("instFamily") or market["id"]


def _register_contract(pool, native: str, contract: bool) -> None:
    """OKX gives contract volume in volCcy: remember which instIds are derivatives."""
    pool.contracts[native] = contract


# ── trading terms ──────────────────────────────────────────────────────────

# (maker, taker) for venues whose market list carries no fee: the base tier of the venue's own
# published schedule (regular user, no VIP level, no token discount), read on official pages
# 2026-10-31. Venues whose rate depends on the user's region are left out (fee unknown).
VENUE_FEES = {
    # Binance spot "Regular User": https://www.binance.com/en/fee/schedule (0.100% / 0.100%).
    ("binance", "spot"): ("0.001", "0.001"),
    # OKX perpetual swaps, regular user, global fee framework from 2025-11-25:
    # https://www.okx.com/en-us/help/updates-to-global-fee-framework (0.0200% / 0.0500%).
    ("okx", "swap"): ("0.0002", "0.0005"),
    # Bybit non-VIP spot 0.1% / 0.1% and USDT perpetual 0.02% / 0.055% (Bybit Help Center fee pages).
    ("bybit", "spot"): ("0.001", "0.001"),
    ("bybit", "swap"): ("0.0002", "0.00055"),
}
# The venue's own tick field in the raw market row, preferred over CCXT's derived precision.
_TICK_FIELDS = {"okx": ("tickSz",), "gate": ("order_price_round",), "binance": ("tickSize",)}


def _positive(value) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(number) or number <= 0:
        return None
    return value if isinstance(value, str) else _decimal(number)


def _finite(value) -> str | None:
    """A fee as a decimal; a maker rebate is negative."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if not np.isfinite(number) else value if isinstance(value, str) else _decimal(number)


def _increment(value, mode) -> tuple[str | None, str | None]:
    """CCXT gives precision as a step (TICK_SIZE), a count of decimals or of significant digits, by venue."""
    import ccxt
    number = _positive(value)
    if number is None:
        return None, "the venue reports no precision"
    if mode == ccxt.TICK_SIZE:
        return number, None
    if mode == ccxt.DECIMAL_PLACES:
        return _decimal(10.0 ** -int(float(number))), None
    return None, "the venue reports precision as significant digits, which is no step"


def _fees(item: dict, market: dict | None, table, reason: str) -> None:
    maker, taker = (_finite(market.get("maker")), _finite(market.get("taker"))) if market else (None, None)
    if maker is not None and taker is not None:
        item["fees"] = {"maker": maker, "taker": taker, "basis": "venue_metadata"}
    elif table is not None:
        item["fees"] = {"maker": table[0], "taker": table[1], "basis": "market_fee_table"}
    else:
        item["unavailable"]["fees"] = reason
