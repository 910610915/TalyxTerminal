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
from collections import deque
from typing import Any

import numpy as np
from talyx_sdk.i18n import t
from talyx_sdk.network import NetworkConfigurationError

from vocabulary.identity import timeframe_nanoseconds

from .. import bars, network
from ..common import DAY_NS, NS, MarketError, now_ns
from . import binance_files, bybit_files, crypto_derivatives, crypto_live, gate_files, okx_files
from .base import History, SettleRule, Source, Target, coverage, empty_history, row
from .crypto_derivatives import (
    FUNDING_DEPTH as FUNDING_DEPTH,
)
from .crypto_derivatives import (
    FUNDING_VENUES as FUNDING_VENUES,
)
from .crypto_derivatives import (
    OKX_OI_PERIODS as OKX_OI_PERIODS,
)
from .crypto_derivatives import (
    OPEN_INTEREST_HISTORY as OPEN_INTEREST_HISTORY,
)
from .crypto_derivatives import (
    OPEN_INTEREST_LIVE as OPEN_INTEREST_LIVE,
)
from .crypto_derivatives import (
    OPEN_INTEREST_STEP as OPEN_INTEREST_STEP,
)
from .crypto_derivatives import (
    extract_funding_interval_hours as extract_funding_interval_hours,
)
from .crypto_derivatives import (
    extract_funding_rate as extract_funding_rate,
)
from .crypto_derivatives import (
    normalize_funding_8h as normalize_funding_8h,
)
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
    "hyperliquid": {"name": "Hyperliquid", "rows": 5000, "bars_back": 5000, "concurrency": 2,
                    "market_types": ("swap",)},
    "kraken": {"name": "Kraken", "rows": 720, "bars_back": 720, "concurrency": 2},
    "kucoin": {"name": "KuCoin", "rows": 1500, "depth": "2017-09-01", "concurrency": 4},
    "mexc": {"name": "MEXC", "rows": 1000, "depth": "2019-01-01", "concurrency": 4},
    # OKX pages mark and index bars 100 at a time.
    "okx": {"name": "OKX", "rows": 300, "depth": "2018-01-11", "concurrency": 4,
            "basis_rows": {"mark": 100, "index": 100}},
}
INTRADAY = ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h")
TRADES_VENUES = (
    "binance", "okx", "bybit", "coinbase", "bitget", "gate", "kucoin", "htx", "mexc", "kraken", "deribit",
)
# Venues whose REST API genuinely serves mark/index candles (Deribit, Kraken, Hyperliquid return last).
_MARK_INDEX_REST_VENUES = frozenset({"binance", "okx", "bybit", "bitget", "gate", "htx", "kucoin", "mexc"})
# Venues whose live WebSocket stream genuinely pushes mark/index prices (never last).
_MARK_INDEX_LIVE_VENUES = frozenset({"binance", "okx"})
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
                       "COMMODITY": "commodity", "FOREX": "fx"}.get(str(info.get("underlyingType") or ""), "crypto")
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
                           "forex": "fx", "commodities": "commodity"}.get(str(info.get("contract_type") or ""), "crypto")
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
        "kinds": [
            "bars", "quotes", "trades", "order_book", "funding_rate", "open_interest",
            "liquidations", "long_short_account_ratio", "top_trader_account_ratio",
            "top_trader_position_ratio", "taker_volume",
        ],
        "assetClasses": ["crypto", "tokenized_equity", "equity", "index", "fx", "commodity", "precious_metal"],
        "credentials": "none", "paid": False, "supports": ["catalog", "history", "live"],
    }

    # Live endpoints (tests point these at local fake services).
    urls = {
        "okx:business": crypto_live.OKX_BUSINESS,
        "okx:public": crypto_live.OKX_PUBLIC,
        "binance:spot": crypto_live.BINANCE_SPOT,
        "binance:usdm": crypto_live.BINANCE_USDM,
        "binance:coinm": crypto_live.BINANCE_COINM,
        "binance:usdm:liquidations": crypto_derivatives.BINANCE_USDM_LIQ_WS,
        "binance:coinm:liquidations": crypto_derivatives.BINANCE_COINM_LIQ_WS,
        "gate:usdt:liquidations": crypto_derivatives.GATE_USDT_WS_URL,
        "gate:btc:liquidations": crypto_derivatives.GATE_BTC_WS_URL,
        "bybit:linear:liquidations": crypto_derivatives.BYBIT_LINEAR_WS_URL,
        "bybit:inverse:liquidations": crypto_derivatives.BYBIT_INVERSE_WS_URL,
        "bitget:liquidations": crypto_derivatives.BITGET_PUBLIC_WS_URL,
    }
    binance_rotate = crypto_live.BINANCE_ROTATE
    heartbeat: float | None = None
    poll_seconds = {
        "funding_rate": 10.0,
        "open_interest": 30.0,
        "long_short_account_ratio": 300.0,
        "top_trader_account_ratio": 300.0,
        "top_trader_position_ratio": 300.0,
        "taker_volume": 300.0,
    }

    def __init__(self, market):
        super().__init__(market)
        self._clients: dict[tuple[str, str], Any] = {}
        self._pro: dict[tuple[str, str], Any] = {}
        self._loading: dict[tuple[str, str], asyncio.Task] = {}
        self._pools: dict[str, Any] = {}
        self._native_id_cache: dict[str, dict[str, dict[str, Any]]] = {}
        self._native_id_cache_at: dict[str, float] = {}
        self._trade_hub = crypto_live.TradeStreamHub(self)
        # Strict sliding-window pacer for OKX /api/v5/market/history-trades (real limit: 10 req / 2s).
        self._okx_hist_times: deque[float] = deque()
        self._okx_hist_lock: asyncio.Lock | None = None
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

    def rate_limit_scope(self, source_id: str, instrument: dict[str, Any]) -> str:
        if source_id != "binance":
            return "default"
        if instrument.get("marketType") == "spot" or instrument.get("contractOrientation") == "none":
            return "spot"
        if instrument.get("contractOrientation") == "inverse":
            return "futures/cm"
        return "futures/um"

    def archive_settle_rules(self, source_id: str, timeframe: str | None) -> SettleRule:
        if source_id == "coinbase" and timeframe in ("1s", "1m"):
            return SettleRule(always_provisional=True)
        return SettleRule()

    @staticmethod
    def _default_coverage_rows(source_id: str, venue: dict, scope: dict, periods: list[tuple], rows: list[dict]) -> list[dict]:
        kinds = {item["kind"] for item in rows}
        has_non_1s_bars = any(
            item["kind"] == "bars" and any(p["timeframe"] != "1s" for p in (item.get("periods") or ()))
            for item in rows
        )
        if not has_non_1s_bars:
            if source_id in _MARK_INDEX_REST_VENUES:
                rows.append(row({**scope, "marketTypes": ["spot"]}, "bars", periods, live="realtime",
                                live_periods=["1m"], price_bases=["last"]))
                rows.append(row({**scope, "marketTypes": ["swap", "future", "option"]}, "bars", periods, live="realtime",
                                live_periods=["1m"], price_bases=["last"]))
                rows.append(row({**scope, "marketTypes": ["swap", "future", "option"]}, "bars", periods,
                                live="realtime" if source_id in _MARK_INDEX_LIVE_VENUES else "none",
                                live_periods=["1m"] if source_id in _MARK_INDEX_LIVE_VENUES else None,
                                price_bases=["mark", "index"]))
            else:
                rows.append(row(scope, "bars", periods, live="realtime", live_periods=["1m"], price_bases=["last"]))
        rows.append(row(scope, "quotes", live="realtime"))
        if "trades" not in kinds:
            rows.append(row(scope, "trades", [("1m", "P7D", 1000)] if source_id in TRADES_VENUES else [], live="realtime"))
        if "order_book" not in kinds:
            rows.append(row(scope, "order_book", live="realtime"))
        if source_id in FUNDING_VENUES and "funding_rate" not in kinds:
            base_tf = "1h" if source_id in ("bybit", "gate", "kucoin", "hyperliquid", "kraken") else "8h"
            depth = FUNDING_DEPTH.get(source_id, venue.get("depth", "2019-01-01"))
            rows.append(row({**scope, "marketTypes": ["swap"]}, "funding_rate", [(base_tf, depth, 100)], live="realtime"))
        if (source_id in OPEN_INTEREST_LIVE or source_id in OPEN_INTEREST_HISTORY) and "open_interest" not in kinds:
            history = (
                list(crypto_derivatives.OPEN_INTEREST_PERIODS[source_id])
                if source_id in crypto_derivatives.OPEN_INTEREST_PERIODS
                else [("5m", OPEN_INTEREST_HISTORY[source_id][1], OPEN_INTEREST_HISTORY[source_id][0])]
                if source_id in OPEN_INTEREST_HISTORY
                else []
            )
            rows.append(row({**scope, "marketTypes": ["swap", "future"]}, "open_interest", history,
                            live="realtime" if source_id in OPEN_INTEREST_LIVE else "none"))
        deriv_scope = {**scope, "marketTypes": ["swap", "future"]}
        if source_id == "binance":
            for item in rows:
                if item.get("kind") in binance_files.RATIOS and item.get("live", "none") == "none":
                    item["live"] = "delayed"
            if "liquidations" not in kinds:
                rows.append(row(deriv_scope, "liquidations", [], live="realtime", granularity="tick"))
        elif source_id == "bybit":
            if "long_short_account_ratio" not in kinds:
                rows.append(row(deriv_scope, "long_short_account_ratio",
                                list(crypto_derivatives.BYBIT_RATIO_PERIODS), live="delayed"))
            if "liquidations" not in kinds:
                rows.append(row(deriv_scope, "liquidations", [], live="realtime", granularity="tick"))
        elif source_id == "gate":
            for r_kind in binance_files.RATIOS:
                if r_kind not in kinds:
                    rows.append(row(deriv_scope, r_kind,
                                    list(crypto_derivatives.GATE_STATS_PERIODS), live="delayed"))
            if "liquidations" not in kinds:
                rows.append(row(deriv_scope, "liquidations", [("1m", "P7D", 100)],
                                live="realtime", granularity="tick"))
                rows.append(row(deriv_scope, "liquidations", list(crypto_derivatives.GATE_STATS_PERIODS),
                                live="none", granularity="periodic"))
        elif source_id == "bitget":
            for r_kind in binance_files.RATIOS:
                if r_kind not in kinds:
                    rows.append(row(deriv_scope, r_kind,
                                    list(crypto_derivatives.BITGET_RATIO_PERIODS), live="delayed"))
            if "liquidations" not in kinds:
                rows.append(row(deriv_scope, "liquidations", [("1m", "P3D", 100)],
                                live="realtime", granularity="tick"))
        return rows

    async def describe(self, source_id: str) -> dict:
        venue = VENUES[source_id]
        scope: dict[str, Any] = {"venues": [source_id]}
        if venue.get("market_types"):
            scope["marketTypes"] = list(venue["market_types"])
        offered = _STATIC_TIMEFRAMES.get(source_id) or _TIMEFRAMES.get(source_id)
        if offered is None:
            offered = await asyncio.to_thread(_venue_timeframes, source_id)
        periods = []
        for timeframe in INTRADAY + ("1d",):
            if timeframe not in offered or timeframe in venue.get("off_grid", ()):
                continue
            step = timeframe_nanoseconds(timeframe)
            depth = f"PT{venue['bars_back'] * step // 60_000_000_000}M" if "bars_back" in venue else venue["depth"]
            periods.append((timeframe, depth, venue["rows"],
                            {"basisRows": venue["basis_rows"]} if "basis_rows" in venue else {}))
        files = self.files.get(source_id)
        rows = list(files.declare(scope, periods)) if files is not None else []
        rows = self._default_coverage_rows(source_id, venue, scope, periods, rows)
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
            return await self._open_interest(source_id, target, timeframe, start, end)
        if source_id == "binance" and kind in binance_files.RATIOS:
            return await crypto_derivatives.fetch_binance_ratio_history(self, target, kind, start, end, timeframe=timeframe)
        if source_id == "okx" and kind in binance_files.RATIOS:
            return await crypto_derivatives.fetch_okx_ratio_history(self, target, kind, timeframe, start, end)
        if source_id == "okx" and kind == "liquidations" and timeframe is None:
            return await crypto_derivatives.fetch_okx_liquidations_history(self, target, start, end)
        if source_id == "bybit" and kind == "long_short_account_ratio":
            return await crypto_derivatives.fetch_bybit_ratio_history(self, target, kind, timeframe, start, end)
        if source_id == "gate" and kind in binance_files.RATIOS:
            return await crypto_derivatives.fetch_gate_contract_stats(self, target, kind, timeframe, start, end)
        if source_id == "gate" and kind == "liquidations":
            if timeframe is None:
                return await crypto_derivatives.fetch_gate_liquidations_history(self, target, start, end)
            return await crypto_derivatives.fetch_gate_contract_stats(self, target, kind, timeframe, start, end)
        if source_id == "bitget" and kind in binance_files.RATIOS:
            return await crypto_derivatives.fetch_bitget_ratio_history(self, target, kind, timeframe, start, end)
        if source_id == "bitget" and kind == "liquidations" and timeframe is None:
            return await crypto_derivatives.fetch_bitget_liquidations_history(self, target, start, end)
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
        if price_basis in ("mark", "index", "premium"):
            params["price"] = "premiumIndex" if price_basis == "premium" else price_basis
            if source_id == "okx" and price_basis == "index":  # CCXT sends instFamily, empty for a spot pair
                params["instId"] = _okx_index_id(markets[symbol])
        stop = min(end, now_ns())
        if start >= stop:
            return empty_history("source_has_none")
        none = []
        if "bars_back" in venue:
            # Rolling REST window: never subtract a synthetic margin that would permanently mark reachable bars "none".
            cutoff = now_ns() - venue["bars_back"] * step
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
        if price_basis in ("mark", "index", "premium") and bars.length(columns):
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
        return await crypto_derivatives.fetch_funding_history(self, source_id, target, start, end)

    async def _open_interest(self, source_id: str, target: Target, timeframe: str | None, start: int, end: int) -> History:
        return await crypto_derivatives.fetch_open_interest_history(self, source_id, target, timeframe, start, end)

    async def _reserve_okx_slots(self, want: int, *, deadline: float | None = None) -> int:
        """Reserve up to ``want`` request slots within OKX's 10 req / 2s sliding window."""
        loop = asyncio.get_running_loop()
        okx_max_reqs = 9
        okx_window_s = 2.05
        if self._okx_hist_lock is None:
            self._okx_hist_lock = asyncio.Lock()
        while True:
            async with self._okx_hist_lock:
                now_t = loop.time()
                while self._okx_hist_times and (now_t - self._okx_hist_times[0]) >= okx_window_s:
                    self._okx_hist_times.popleft()
                avail = okx_max_reqs - len(self._okx_hist_times)
                if avail > 0:
                    granted = min(want, avail)
                    for _ in range(granted):
                        self._okx_hist_times.append(now_t)
                    return granted
                wait = (self._okx_hist_times[0] + okx_window_s) - now_t
            if deadline is not None and (loop.time() + wait) >= deadline:
                return 0
            await asyncio.sleep(max(0.01, wait))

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
        await ensure_ccxt()
        client = self.client("okx", target.environment)
        markets = await self.markets("okx", target.environment)
        t0 = loop.time()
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

        from . import _archive_io

        wave_start = t0

        async def _fetch_okx_page(params: dict[str, str], *, is_anchor: bool = False) -> dict:
            for attempt in range(2):
                rem = (
                    max(6.0, budget_s + 2.0)
                    if is_anchor
                    else max(1.5, min(5.0, budget_s - (loop.time() - wave_start) + 1.5))
                )
                try:
                    return await self.egress.json(
                        "okx", "https://www.okx.com/api/v5/market/history-trades", params=params, timeout=rem
                    )
                except MarketError as exc:
                    if exc.code == "rate_limited" and attempt == 0:
                        backoff = 1.05
                        if exc.retry_at:
                            backoff = max(0.5, min(2.2, (exc.retry_at - now_ns()) / 1e9))
                        if is_anchor or (loop.time() - wave_start) + backoff < budget_s:
                            await asyncio.sleep(backoff)
                            retry_deadline = None if is_anchor else wave_start + budget_s
                            if await self._reserve_okx_slots(1, deadline=retry_deadline) <= 0:
                                raise
                            continue
                    if is_anchor and attempt == 0 and _archive_io.is_retryable_transport_error(exc):
                        await asyncio.sleep(0.3)
                        await self._reserve_okx_slots(1, deadline=None)
                        continue
                    raise
            return {}

        params0 = {"instId": inst_id, "type": "2", "after": str((stop + MS - 1) // MS), "limit": str(limit)}
        if can_fast_wave:
            await self._reserve_okx_slots(1, deadline=None)
            resp0 = await _fetch_okx_page(params0, is_anchor=True)
            wave_start = loop.time()
        else:
            await self._reserve_okx_slots(1, deadline=None)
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
                    deadline = wave_start + budget_s
                    while not exhausted and pages_done < hard_cap:
                        if pages_done >= max_pages and (oldest_ts_ns is None or oldest_ts_ns + MS < stop):
                            stopped_early = True
                            break
                        if loop.time() >= deadline:
                            stopped_early = True
                            break
                        want_wave = min(2, hard_cap - pages_done)
                        if pages_done < max_pages:
                            want_wave = min(want_wave, max_pages - pages_done)
                        granted = await self._reserve_okx_slots(want_wave, deadline=deadline)
                        if granted <= 0:
                            stopped_early = True
                            break
                        wave_cursors = [cursor_int - k * limit for k in range(granted) if cursor_int - k * limit > 0]
                        if not wave_cursors:
                            exhausted = True
                            break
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
                else:
                    seq_deadline = t0 + budget_s
                    for page in range(1, hard_cap):
                        if page >= max_pages and (oldest_ts_ns is None or oldest_ts_ns + MS < stop):
                            stopped_early = True
                            break
                        if loop.time() >= seq_deadline:
                            stopped_early = True
                            break
                        if await self._reserve_okx_slots(1, deadline=seq_deadline) <= 0:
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

    def _collect_binance_agg_page(
        self,
        raw: list[dict],
        target: Target,
        start: int,
        stop: int,
        seen_ids: set[str],
        acc: tuple[list[int], list[float], list[float], list[int], list[str]],
    ) -> tuple[int | None, int | None]:
        """Append in-window Binance aggTrades from one raw CCXT page; return ``(min_ts, min_id)``."""
        from ..microstructure import normalize_timestamp_ns, normalize_trade_side

        times, prices, sizes, sides, trade_ids = acc
        page_min_ts: int | None = None
        page_min_id: int | None = None
        for item in raw:
            raw_ts = item.get("timestamp")
            if raw_ts is None:
                continue
            ts_ns = normalize_timestamp_ns(raw_ts)
            if page_min_ts is None or ts_ns < page_min_ts:
                page_min_ts = ts_ns
            tid = str(item.get("id") or "").strip()
            if tid.isdigit():
                tid_int = int(tid)
                if page_min_id is None or tid_int < page_min_id:
                    page_min_id = tid_int
            if tid and tid in seen_ids:
                continue
            if tid:
                seen_ids.add(tid)
            if not (start <= ts_ns < stop):
                continue
            px_raw, sz_raw = item.get("price"), item.get("amount")
            if px_raw is None or sz_raw is None:
                continue
            px = float(px_raw)
            sz = crypto_live.trade_base_size(target.instrument, float(sz_raw), px)
            raw_info = item.get("info")
            info = raw_info if isinstance(raw_info, dict) else {}
            is_buyer_maker = info.get("m") if isinstance(info.get("m"), bool) else None
            side_int, _ = normalize_trade_side("binance", item.get("side"), is_buyer_maker=is_buyer_maker)
            times.append(ts_ns)
            prices.append(px)
            sizes.append(sz)
            sides.append(side_int)
            trade_ids.append(tid)
        return page_min_ts, page_min_id

    @staticmethod
    def _binance_page_max_id_ts(raw: list[dict]) -> tuple[int | None, int | None]:
        from ..microstructure import normalize_timestamp_ns

        max_id: int | None = None
        max_ts: int | None = None
        for item in raw:
            tid = str(item.get("id") or "").strip()
            if tid.isdigit():
                v = int(tid)
                max_id = v if max_id is None else max(max_id, v)
            rts = item.get("timestamp")
            if rts is not None:
                v_ts = normalize_timestamp_ns(rts)
                max_ts = v_ts if max_ts is None else max(max_ts, v_ts)
        return max_id, max_ts

    @staticmethod
    def _finalize_backward_trades(
        times: list[int],
        prices: list[float],
        sizes: list[float],
        sides: list[int],
        trade_ids: list[str] | None,
        *,
        start: int,
        stop: int,
        oldest_ts: int | None,
        reached_start: bool,
        always_fetched_start: bool = True,
    ) -> History:
        if reached_start:
            covered_start = start
        elif oldest_ts is not None:
            # Advance past a potentially truncated oldest second so emitted 1s bars stay complete.
            next_sec = ((oldest_ts // NS) + 1) * NS
            covered_start = max(start, min(stop, next_sec)) if times else max(start, min(stop, oldest_ts))
        else:
            covered_start = stop

        if not times:
            if reached_start:
                return History({}, empty_reason="source_has_none")
            return History({}, fetched_start=covered_start)

        t_arr = np.asarray(times, dtype=np.int64)
        p_arr = np.asarray(prices, dtype=np.float64)
        s_arr = np.asarray(sizes, dtype=np.float64)
        side_arr = np.asarray(sides, dtype=np.int8)
        id_arr = np.asarray(trade_ids, dtype=object) if trade_ids is not None else None
        if covered_start > start:
            mask = t_arr >= covered_start
            t_arr, p_arr, s_arr, side_arr = t_arr[mask], p_arr[mask], s_arr[mask], side_arr[mask]
            if id_arr is not None:
                id_arr = id_arr[mask]
            if not len(t_arr):
                return History({}, fetched_start=covered_start)
        order = np.argsort(t_arr, kind="mergesort")
        cols: dict[str, np.ndarray] = {
            "time": t_arr[order],
            "price": p_arr[order],
            "size": s_arr[order],
            "side": side_arr[order],
        }
        if id_arr is not None and trade_ids and any(trade_ids):
            cols["trade_id"] = id_arr[order]
        fetched_start = covered_start if (always_fetched_start or covered_start > start) else None
        return History(cols, fetched_start=fetched_start)

    async def _probe_binance_backward_anchor(
        self,
        client: Any,
        symbol: str,
        target: Target,
        start: int,
        stop: int,
        *,
        limit: int,
        max_pages: int,
        budget_s: float,
        t0: float,
        seen_ids: set[str],
        acc: tuple[list[int], list[float], list[float], list[int], list[str]],
    ) -> tuple[int | None, int | None, bool, int]:
        """Probe a narrow window ending at ``stop`` to anchor backward ``fromId`` traversal."""
        loop = asyncio.get_running_loop()
        start_ms = max(0, start // MS)
        probe_end_ms = max(start_ms, (stop - 1) // MS)
        probed_down_to_ns = stop
        pages_used = 0
        for span_ms in (5_000, 60_000, 600_000, 3_600_000):
            if probe_end_ms < start_ms:
                return None, start, True, pages_used
            probe_start_ms = max(start_ms, probe_end_ms - span_ms + 1)
            raw_probe = await self._call(
                "binance", client.fetch_trades, symbol, None, limit, {"startTime": probe_start_ms, "endTime": probe_end_ms}
            )
            pages_used += 1
            tail_target_ns = min(stop, (probe_end_ms + 1) * MS)
            probed_down_to_ns = max(start, probe_start_ms * MS)
            if not raw_probe:
                if probe_start_ms <= start_ms:
                    return None, probed_down_to_ns, True, pages_used
                if loop.time() - t0 >= budget_s:
                    return None, probed_down_to_ns, False, pages_used
                probe_end_ms = probe_start_ms - 1
                continue
            stage_seen = set(seen_ids)
            stage_acc: tuple[list[int], list[float], list[float], list[int], list[str]] = ([], [], [], [], [])
            probe_min_ts, probe_min_id = self._collect_binance_agg_page(raw_probe, target, start, stop, stage_seen, stage_acc)
            cur_raw = raw_probe
            drained_to_tail = len(cur_raw) < limit
            if not drained_to_tail:
                fwd_max_id, fwd_max_ts = self._binance_page_max_id_ts(cur_raw)
                if fwd_max_ts is not None and fwd_max_ts >= tail_target_ns:
                    drained_to_tail = True
                while not drained_to_tail and pages_used < max(max_pages, 6) and (loop.time() - t0) < budget_s:
                    if fwd_max_id is None:
                        break
                    try:
                        cur_raw = await self._call("binance", client.fetch_trades, symbol, None, limit, {"fromId": fwd_max_id + 1})
                    except (TimeoutError, MarketError):
                        break
                    pages_used += 1
                    if not cur_raw:
                        drained_to_tail = True
                        break
                    self._collect_binance_agg_page(cur_raw, target, start, stop, stage_seen, stage_acc)
                    fwd_max_id, fwd_max_ts = self._binance_page_max_id_ts(cur_raw)
                    if len(cur_raw) < limit or (fwd_max_ts is not None and fwd_max_ts >= tail_target_ns):
                        drained_to_tail = True
                        break
            if not drained_to_tail:
                # Forward tail drain stopped before reaching `tail_target_ns`; do NOT commit partial staged rows
                # or advance `fetched_start`, otherwise `data_fill` would mark an unfetched gap before `stop` as `have`.
                return None, stop, False, pages_used
            seen_ids.update(stage_seen)
            for dst, src_col in zip(acc, stage_acc, strict=True):
                dst.extend(src_col)
            oldest_ts = min(probed_down_to_ns, probe_min_ts) if probe_min_ts is not None else probed_down_to_ns
            if oldest_ts <= start or probe_min_id is None or probe_min_id <= 0:
                return None, oldest_ts, oldest_ts <= start, pages_used
            return max(0, probe_min_id - limit), oldest_ts, False, pages_used
        return None, probed_down_to_ns, probed_down_to_ns <= start, pages_used

    async def _binance_trades_history_backward(
        self,
        target: Target,
        start: int,
        stop: int,
        *,
        max_pages: int = 6,
        budget_s: float = 2.0,
    ) -> History:
        """Fetch Binance ``aggTrades`` backward from arbitrary ``stop`` via ``fromId`` for contiguous 1s scrollback."""
        loop = asyncio.get_running_loop()
        await ensure_ccxt()
        client = self.client("binance", target.environment)
        await self.markets("binance", target.environment)
        t0 = loop.time()
        symbol = target.instrument["symbol"]
        limit = 1000
        times: list[int] = []
        prices: list[float] = []
        sizes: list[float] = []
        sides: list[int] = []
        trade_ids: list[str] = []
        acc = (times, prices, sizes, sides, trade_ids)
        seen_ids: set[str] = set()
        next_from_id: int | None = None
        oldest_ts: int | None = None
        reached_start = False
        pages_used = 0
        near_now = stop >= now_ns() - 5 * NS

        if not near_now:
            next_from_id, oldest_ts, reached_start, pages_used = await self._probe_binance_backward_anchor(
                client,
                symbol,
                target,
                start,
                stop,
                limit=limit,
                max_pages=max_pages,
                budget_s=budget_s,
                t0=t0,
                seen_ids=seen_ids,
                acc=acc,
            )

        if near_now or next_from_id is not None:
            for step in range(max(0, max_pages - pages_used)):
                if (pages_used + step) > 0 and loop.time() - t0 >= budget_s:
                    break
                params: dict = {"fromId": next_from_id} if next_from_id is not None else {}
                try:
                    raw = await self._call("binance", client.fetch_trades, symbol, None, limit, params)
                except (TimeoutError, MarketError):
                    if pages_used == 0 and step == 0:
                        raise
                    break
                if not raw:
                    reached_start = True
                    break
                page_min_ts, page_min_id = self._collect_binance_agg_page(raw, target, start, stop, seen_ids, acc)
                if page_min_ts is not None:
                    oldest_ts = page_min_ts if oldest_ts is None else min(oldest_ts, page_min_ts)
                if page_min_ts is not None and page_min_ts <= start:
                    reached_start = True
                    break
                if len(raw) < limit or page_min_id is None or page_min_id <= 0:
                    reached_start = True
                    break
                prev_from_id = max(0, page_min_id - limit)
                if next_from_id is not None and prev_from_id >= next_from_id:
                    break
                next_from_id = prev_from_id

        return self._finalize_backward_trades(
            times,
            prices,
            sizes,
            sides,
            trade_ids,
            start=start,
            stop=stop,
            oldest_ts=oldest_ts,
            reached_start=reached_start,
            always_fetched_start=True,
        )

    async def _binance_trades_history(
        self,
        target: Target,
        start: int,
        stop: int,
        *,
        max_pages: int = 6,
        budget_s: float = 2.5,
        backward: bool = False,
    ) -> History:
        """Paginate Binance ``aggTrades`` across ``[start, stop)`` (forward via ``startTime`` or backward from ``stop``)."""
        if backward:
            return await self._binance_trades_history_backward(
                target, start, stop, max_pages=max_pages, budget_s=budget_s
            )
        from ..microstructure import normalize_timestamp_ns, normalize_trade_side

        loop = asyncio.get_running_loop()
        await ensure_ccxt()
        client = self.client("binance", target.environment)
        await self.markets("binance", target.environment)
        t0 = loop.time()
        symbol = target.instrument["symbol"]
        limit = 1000
        times: list[int] = []
        prices: list[float] = []
        sizes: list[float] = []
        sides: list[int] = []
        trade_ids: list[str] = []
        seen_ids: set[str] = set()
        next_from_id: int | None = None
        cursor_ms = max(0, start // MS)
        end_ms = max(cursor_ms, (stop - 1) // MS)
        covered_until_ns = start
        exhausted = False
        stopped_early = False

        hard_cap = max_pages + 6
        for page in range(hard_cap):
            if page >= max_pages and covered_until_ns > start:
                stopped_early = True
                break
            if page > 0 and loop.time() - t0 >= budget_s:
                stopped_early = True
                break
            if next_from_id is not None:
                params: dict = {"fromId": next_from_id}
                win_end_ms = end_ms
            else:
                if cursor_ms > end_ms:
                    exhausted = True
                    break
                # Binance aggTrades allows at most a 1-hour [startTime, endTime] window.
                win_end_ms = min(end_ms, cursor_ms + 3_599_000)
                params = {"startTime": cursor_ms, "endTime": win_end_ms}
            try:
                raw = await self._call("binance", client.fetch_trades, symbol, None, limit, params)
            except (TimeoutError, MarketError):
                if page == 0:
                    raise
                stopped_early = True
                break
            if not raw:
                if next_from_id is not None:
                    exhausted = True
                    break
                covered_until_ns = min(stop, (win_end_ms + 1) * MS)
                cursor_ms = win_end_ms + 1
                if cursor_ms > end_ms:
                    exhausted = True
                    break
                continue
            page_max_ts: int | None = None
            page_max_id: int | None = None
            passed_stop = False
            for item in raw:
                raw_ts = item.get("timestamp")
                if raw_ts is None:
                    continue
                ts_ns = normalize_timestamp_ns(raw_ts)
                if ts_ns >= stop:
                    passed_stop = True
                if page_max_ts is None or ts_ns > page_max_ts:
                    page_max_ts = ts_ns
                tid = str(item.get("id") or "").strip()
                if tid.isdigit():
                    tid_int = int(tid)
                    if page_max_id is None or tid_int > page_max_id:
                        page_max_id = tid_int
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
                raw_info = item.get("info")
                info = raw_info if isinstance(raw_info, dict) else {}
                is_buyer_maker = info.get("m") if isinstance(info.get("m"), bool) else None
                side_int, _ = normalize_trade_side("binance", item.get("side"), is_buyer_maker=is_buyer_maker)
                times.append(ts_ns)
                prices.append(px)
                sizes.append(sz)
                sides.append(side_int)
                trade_ids.append(tid)

            if passed_stop:
                covered_until_ns = stop
                exhausted = True
                break
            if len(raw) >= limit and page_max_id is not None:
                next_from_id = page_max_id + 1
                if page_max_ts is not None:
                    # Leave the boundary millisecond open for subsequent trades at the same ms via fromId.
                    covered_until_ns = max(covered_until_ns, min(stop, page_max_ts))
                continue
            if next_from_id is not None:
                covered_until_ns = stop
                exhausted = True
                break
            covered_until_ns = min(stop, (win_end_ms + 1) * MS)
            cursor_ms = win_end_ms + 1
            if cursor_ms > end_ms:
                exhausted = True
                break

        next_start: int | None = None
        if not exhausted and covered_until_ns < stop:
            next_start = covered_until_ns if covered_until_ns > start else None
            if next_start is None:
                return History({}, fetched_start=stop)

        if not times:
            if next_start is not None:
                return History({}, next=next_start)
            if stopped_early or stop >= now_ns() - 30 * NS:
                return History({}, fetched_start=stop)
            return History({}, None, "source_has_none")

        t_arr = np.asarray(times, dtype=np.int64)
        p_arr = np.asarray(prices, dtype=np.float64)
        s_arr = np.asarray(sizes, dtype=np.float64)
        side_arr = np.asarray(sides, dtype=np.int8)
        id_arr = np.asarray(trade_ids, dtype=object)
        if next_start is not None and next_start < stop:
            mask = t_arr < next_start
            t_arr, p_arr, s_arr, side_arr, id_arr = (
                t_arr[mask], p_arr[mask], s_arr[mask], side_arr[mask], id_arr[mask],
            )
            if not len(t_arr):
                return History({}, next=next_start)
        order = np.argsort(t_arr, kind="mergesort")
        cols: dict[str, np.ndarray] = {
            "time": t_arr[order],
            "price": p_arr[order],
            "size": s_arr[order],
            "side": side_arr[order],
        }
        if any(trade_ids):
            cols["trade_id"] = id_arr[order]
        return History(cols, next=next_start)

    def _collect_gate_trade_page(
        self,
        raw: list[dict],
        target: Target,
        start: int,
        stop: int,
        seen_ids: set[str],
        acc: tuple[list[int], list[float], list[float], list[int]],
    ) -> tuple[int | None, str | None]:
        """Append in-window Gate trades from one CCXT page; return ``(min_ts, min_id_str)``."""
        from ..microstructure import normalize_timestamp_ns, normalize_trade_side

        times, prices, sizes, sides = acc
        page_min_ts: int | None = None
        page_min_id: int | None = None
        page_min_id_str: str | None = None
        for item in raw:
            raw_ts = item.get("timestamp")
            if raw_ts is None:
                continue
            ts_ns = normalize_timestamp_ns(raw_ts)
            if page_min_ts is None or ts_ns < page_min_ts:
                page_min_ts = ts_ns
            tid = str(item.get("id") or "").strip()
            if tid:
                if tid.isdigit():
                    v = int(tid)
                    if page_min_id is None or v < page_min_id:
                        page_min_id = v
                        page_min_id_str = tid
                elif page_min_id_str is None:
                    page_min_id_str = tid
                if tid in seen_ids:
                    continue
                seen_ids.add(tid)
            if not (start <= ts_ns < stop):
                continue
            px_raw, sz_raw = item.get("price"), item.get("amount")
            if px_raw is None or sz_raw is None:
                continue
            px = float(px_raw)
            sz = crypto_live.trade_base_size(target.instrument, float(sz_raw), px)
            side_int, _ = normalize_trade_side("gate", item.get("side"), normalized_taker=True)
            times.append(ts_ns)
            prices.append(px)
            sizes.append(sz)
            sides.append(side_int)
        return page_min_ts, page_min_id_str

    @staticmethod
    def _gate_step_backward_cursor(
        *,
        is_spot: bool,
        use_time_cursor: bool,
        raw_len: int,
        limit: int,
        start: int,
        until_ns: int,
        last_id: str | None,
        prev_oldest_ts: int | None,
        oldest_ts: int | None,
        page_min_ts: int | None,
        page_min_id_str: str | None,
    ) -> tuple[bool, bool, str | None, int, bool]:
        """Compute next Gate backward cursor: ``(continue_loop, reached_start, last_id, until_ns, use_time_cursor)``."""
        if not use_time_cursor:
            no_id_progress = page_min_id_str is None or page_min_id_str == last_id
            no_ts_progress = prev_oldest_ts is not None and (page_min_ts is None or page_min_ts >= prev_oldest_ts)
            if not is_spot and (no_id_progress or no_ts_progress) and oldest_ts is not None and oldest_ts > start:
                next_until_ns = ((oldest_ts // NS) + 1) * NS
                if start < next_until_ns < until_ns:
                    return True, False, last_id, next_until_ns, True
                return False, False, last_id, until_ns, False
            if raw_len < limit or no_id_progress:
                return False, True, last_id, until_ns, False
            return True, False, page_min_id_str, until_ns, False
        if raw_len < limit or page_min_ts is None:
            return False, True, last_id, until_ns, True
        next_until_ns = ((page_min_ts // NS) + 1) * NS
        if next_until_ns >= until_ns:
            return False, False, last_id, until_ns, True
        if next_until_ns <= start:
            return False, True, last_id, until_ns, True
        return True, False, last_id, next_until_ns, True

    async def _gate_trades_history_backward(
        self,
        target: Target,
        start: int,
        stop: int,
        *,
        max_pages: int = 8,
        budget_s: float = 3.0,
    ) -> History:
        """Paginate Gate spot/futures trades backward from ``stop`` via ``until``/``last_id``."""
        loop = asyncio.get_running_loop()
        await ensure_ccxt()
        client = self.client("gate", target.environment)
        await self.markets("gate", target.environment)
        t0 = loop.time()
        symbol = target.instrument["symbol"]
        is_spot = target.instrument.get("marketType") == "spot"
        limit = 1000
        times: list[int] = []
        prices: list[float] = []
        sizes: list[float] = []
        sides: list[int] = []
        acc = (times, prices, sizes, sides)
        seen_ids: set[str] = set()
        oldest_ts: int | None = None
        last_id: str | None = None
        until_ns = ((stop + NS - 1) // NS) * NS
        use_time_cursor = False
        reached_start = False

        for page in range(max(1, max_pages)):
            if page > 0 and loop.time() - t0 >= budget_s:
                break
            if use_time_cursor or last_id is None:
                params: dict[str, Any] = {"until": max(0, until_ns // MS)}
            else:
                params = {"last_id": last_id, **({"reverse": True} if is_spot else {})}
            try:
                raw = await self._call("gate", client.fetch_trades, symbol, None, limit, params)
            except (TimeoutError, MarketError):
                if page == 0:
                    raise
                next_until_ns = ((oldest_ts // NS) + 1) * NS if oldest_ts is not None else until_ns
                if not is_spot and not use_time_cursor and start < next_until_ns < until_ns:
                    use_time_cursor, until_ns = True, next_until_ns
                    continue
                break
            if not raw:
                reached_start = True
                break
            prev_oldest_ts = oldest_ts
            page_min_ts, page_min_id_str = self._collect_gate_trade_page(raw, target, start, stop, seen_ids, acc)
            if page_min_ts is not None:
                oldest_ts = page_min_ts if oldest_ts is None else min(oldest_ts, page_min_ts)
                if page_min_ts <= start:
                    reached_start = True
                    break
            keep_going, reached_start, last_id, until_ns, use_time_cursor = self._gate_step_backward_cursor(
                is_spot=is_spot,
                use_time_cursor=use_time_cursor,
                raw_len=len(raw),
                limit=limit,
                start=start,
                until_ns=until_ns,
                last_id=last_id,
                prev_oldest_ts=prev_oldest_ts,
                oldest_ts=oldest_ts,
                page_min_ts=page_min_ts,
                page_min_id_str=page_min_id_str,
            )
            if not keep_going:
                break

        return self._finalize_backward_trades(
            times,
            prices,
            sizes,
            sides,
            None,
            start=start,
            stop=stop,
            oldest_ts=oldest_ts,
            reached_start=reached_start,
            always_fetched_start=False,
        )

    async def _trades_history(self, source_id: str, target: Target, start: int, end: int) -> History:
        """Free historical trades via OKX ``history-trades``, Binance ``aggTrades``, Gate backward trades, or CCXT ``fetch_trades``."""
        from ..microstructure import normalize_timestamp_ns, normalize_trade_side

        stop = min(end, now_ns())
        if start >= stop:
            return History({}, fetched_start=end)
        if source_id == "okx":
            return await self._okx_trades_history(target, start, stop)
        if source_id == "binance":
            return await self._binance_trades_history(target, start, stop)
        if source_id == "gate":
            is_live_tail = stop >= now_ns() - 60 * NS
            return await self._gate_trades_history_backward(
                target,
                start,
                stop,
                max_pages=6 if is_live_tail else 12,
                budget_s=2.5 if is_live_tail else 4.0,
            )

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
        min_raw_ts: int | None = None
        for item in raw:
            raw_ts = item.get("timestamp")
            if raw_ts is None:
                continue
            ts_ns = normalize_timestamp_ns(raw_ts)
            if min_raw_ts is None or ts_ns < min_raw_ts:
                min_raw_ts = ts_ns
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
        if source_id == "bybit":
            # Bybit REST only serves /v5/market/recent-trade (~1,000 latest trades, ignores since): never mark earlier
            # hours of the day "have" so tomorrow's daily archive still backfills cleanly, and surface a restrained hint.
            retry_at = ((stop // DAY_NS) + 1) * DAY_NS + 2 * 3600 * NS
            if retry_at <= now_ns():
                retry_at = now_ns() + 6 * 3600 * NS
            problem = MarketError(
                "no_data",
                t("Bybit only provides the latest ~1,000 trades for today's 1s chart. Use Go to date for yesterday's archive or switch to 1m."),
                source_id="bybit",
                retry_at=retry_at,
                details={"reason": "api_recent_only"},
            ).problem()
            if not times:
                return History({}, unavailable=[(start, stop, retry_at, problem)])
            t_arr = np.asarray(times, dtype=np.int64)
            order = np.argsort(t_arr, kind="mergesort")
            cols = {
                "time": t_arr[order],
                "price": np.asarray(prices, dtype=np.float64)[order],
                "size": np.asarray(sizes, dtype=np.float64)[order],
                "side": np.asarray(sides, dtype=np.int8)[order],
            }
            covered_from = max(start, (min_raw_ts + MS) if min_raw_ts is not None else start)
            if start < covered_from < stop:
                return History(cols, fetched_start=covered_from)
            if covered_from >= stop:
                return History({}, unavailable=[(start, stop, retry_at, problem)])
            return History(cols)
        next_start = max_ts + MS if len(raw) >= limit and max_ts >= start and max_ts + MS < stop else None
        if not times:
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
        except ccxt.NotSupported as exc:
            raise MarketError("unsupported", t("{Source} doesn't support this operation", Source=VENUES[venue]["name"]),
                              source_id=venue) from exc
        except ccxt.BaseError as exc:
            status = _status(exc)
            raise MarketError("source_unavailable", t("{Source} sent data TALYX can't read", Source=VENUES[venue]["name"]), source_id=venue,
                              status=status) from exc

    # ── live ────────────────────────────────────────────────────────────────

    def _pool(self, name: str):
        pool = self._pools.get(name)
        if pool is None:
            if name == "okx:liquidations":
                pool = crypto_derivatives.okx_liquidation_pool(
                    self.egress, self.urls.get("okx:public", crypto_derivatives.OKX_LIQUIDATIONS_WS_URL)
                )
            elif name in ("binance:usdm:liquidations", "binance:coinm:liquidations"):
                default_url = (
                    crypto_derivatives.BINANCE_COINM_LIQ_WS
                    if name == "binance:coinm:liquidations"
                    else crypto_derivatives.BINANCE_USDM_LIQ_WS
                )
                pool = crypto_derivatives.binance_liquidation_pool(
                    self.egress,
                    self.urls.get(name, default_url),
                    rotate_after=self.binance_rotate,
                    **({"heartbeat": self.heartbeat} if self.heartbeat else {}),
                )
            elif name in ("gate:usdt:liquidations", "gate:btc:liquidations"):
                default_url = (
                    crypto_derivatives.GATE_BTC_WS_URL
                    if name == "gate:btc:liquidations"
                    else crypto_derivatives.GATE_USDT_WS_URL
                )
                pool = crypto_derivatives.gate_liquidation_pool(self.egress, self.urls.get(name, default_url))
            elif name in ("bybit:linear:liquidations", "bybit:inverse:liquidations"):
                default_url = (
                    crypto_derivatives.BYBIT_INVERSE_WS_URL
                    if name == "bybit:inverse:liquidations"
                    else crypto_derivatives.BYBIT_LINEAR_WS_URL
                )
                pool = crypto_derivatives.bybit_liquidation_pool(self.egress, self.urls.get(name, default_url))
            elif name == "bitget:liquidations":
                pool = crypto_derivatives.bitget_liquidation_pool(
                    self.egress, self.urls.get(name, crypto_derivatives.BITGET_PUBLIC_WS_URL)
                )
            elif name.startswith("okx"):
                url = self.urls[name]
                pool = crypto_live.okx_pool(self.egress, url, {})
            else:
                url = self.urls[name]
                pool = crypto_live.binance_pool(self.egress, url, self.binance_rotate,
                                                inverse=(name == "binance:coinm"),
                                                **({"heartbeat": self.heartbeat} if self.heartbeat else {}))
            if self.heartbeat and not name.startswith("binance:"):
                pool.heartbeat = self.heartbeat
            self._pools[name] = pool
        return pool

    def live(self, source_id: str, target: Target, kind: str, timeframe: str | None, price_basis: str = "last",
             depth: int | None = None):
        if kind in ("ticker", "order_book", "trades"):
            return self._observe(source_id, target, kind, depth or 0)
        if kind == "liquidations":
            return self._live_liquidations(source_id, target)
        if kind in ("funding_rate", "open_interest"):
            return self._poll(source_id, target, kind)
        if kind in binance_files.RATIOS:
            return self._poll_ratio(source_id, target, kind, timeframe or "5m")
        return self._live(source_id, target, kind, timeframe, price_basis)

    async def _poll_ratio(self, source_id: str, target: Target, kind: str, timeframe: str):
        interval = self.poll_seconds.get(kind, 300.0)
        announced = False
        while True:
            end_ns = now_ns()
            step = timeframe_nanoseconds(timeframe) or OPEN_INTEREST_STEP
            start_ns = max(0, end_ns - 3 * step)
            hist = await self._rest_history(source_id, target, kind, timeframe, "last", start_ns, end_ns)
            if not announced:
                announced = True
                yield {"type": "subscribed", "mode": "live"}
            if bars.length(hist.columns):
                last_t = int(hist.columns["time"][-1])
                last_r = float(hist.columns["ratio"][-1])
                yield {
                    "type": "observation",
                    "row": {"time": str(last_t), "ratio": crypto_live.text(last_r)},
                }
            await asyncio.sleep(interval)

    @staticmethod
    def _format_liquidation_event(
        parsed: dict[str, Any],
        *,
        native_id: str | None = None,
        instrument_id: str | None = None,
    ) -> dict[str, Any]:
        ev: dict[str, Any] = {
            "type": "liquidation",
            "time": str(parsed["time"]),
            "price": crypto_live.text(parsed["price"]),
            "size": crypto_live.text(parsed["size"]),
            "notionalUsd": crypto_live.text(parsed["notionalUsd"]),
            "side": parsed["side"],
            "eventId": parsed["eventId"] or None,
        }
        if native_id is not None:
            ev["nativeId"] = native_id
            ev["instrumentId"] = instrument_id
        return ev

    async def _live_liquidations(self, source_id: str, target: Target):
        inst = target.instrument
        native_id = inst.get("nativeId")
        if not native_id:
            markets = await self.markets(source_id, target.environment)
            native_id = markets[inst["symbol"]]["id"]
        native_str = str(native_id)

        if source_id == "okx":
            mt = str(inst.get("marketType") or "swap").strip().lower()
            inst_type = "SWAP" if mt in ("swap", "perpetual") else "FUTURES"
            pool = self._pool("okx:liquidations")
            key = f"liquidation-orders:{inst_type}"
            async for event in crypto_live.stream.events(pool, key):
                etype = event.get("type")
                if etype in ("subscribed", "gap"):
                    yield event
                    continue
                if etype == "raw_liquidation" and event.get("instId") == native_str:
                    parsed = crypto_derivatives.parse_okx_liquidation_detail(event["detail"], inst)
                    if parsed is not None:
                        yield self._format_liquidation_event(parsed)
            return

        if source_id == "binance":
            is_inv = inst.get("contractOrientation") == "inverse"
            pool = self._pool("binance:coinm:liquidations" if is_inv else "binance:usdm:liquidations")
            async for event in crypto_derivatives.binance_liquidation_events(pool):
                etype = event.get("type")
                if etype in ("subscribed", "gap"):
                    yield event
                    continue
                if etype == "raw_liquidation" and str(event.get("nativeId") or "").upper() == native_str.upper():
                    raw_payload = event.get("payload")
                    if not isinstance(raw_payload, dict):
                        continue
                    parsed = crypto_derivatives.parse_binance_liquidation(raw_payload, inst, inverse=is_inv)
                    if parsed is not None:
                        yield self._format_liquidation_event(parsed)
            return

        if source_id == "gate":
            is_btc = crypto_derivatives._gate_settle(inst) == "btc"
            pool = self._pool("gate:btc:liquidations" if is_btc else "gate:usdt:liquidations")
            contract = crypto_derivatives._gate_contract(inst)
            async for event in crypto_live.stream.events(pool, contract):
                etype = event.get("type")
                if etype in ("subscribed", "gap"):
                    yield event
                    continue
                if etype == "raw_liquidation" and str(event.get("nativeId") or "") == contract:
                    parsed = crypto_derivatives.parse_gate_liquidation(event["item"], inst)
                    if parsed is not None:
                        yield self._format_liquidation_event(parsed)
            return

        if source_id == "bybit":
            is_inv = inst.get("contractOrientation") == "inverse"
            pool = self._pool("bybit:inverse:liquidations" if is_inv else "bybit:linear:liquidations")
            topic = f"allLiquidation.{native_str}"
            async for event in crypto_live.stream.events(pool, topic):
                etype = event.get("type")
                if etype in ("subscribed", "gap"):
                    yield event
                    continue
                if etype == "raw_liquidation":
                    parsed = crypto_derivatives.parse_bybit_liquidation(event["item"], inst)
                    if parsed is not None:
                        yield self._format_liquidation_event(parsed)
            return

        if source_id == "bitget":
            category = crypto_derivatives._bitget_category(inst).lower()
            pool = self._pool("bitget:liquidations")
            key = f"{category}:{native_str.upper()}"
            async for event in crypto_live.stream.events(pool, key):
                etype = event.get("type")
                if etype in ("subscribed", "gap"):
                    yield event
                    continue
                if etype == "raw_liquidation":
                    parsed = crypto_derivatives.parse_bitget_liquidation(event["item"], inst)
                    if parsed is not None:
                        yield self._format_liquidation_event(parsed)
            return

        raise MarketError(
            "unsupported",
            t("{Source} doesn't provide {kind}", Source=VENUES[source_id]["name"], kind=t("liquidations")),
            source_id=source_id,
        )

    def _load_venue_native_map(self, venue_id: str) -> dict[str, dict[str, Any]]:
        import json

        identity = getattr(self.market, "identity", None)
        db_fn = getattr(identity, "db", None) if identity is not None else None
        db: Any = db_fn() if callable(db_fn) else None
        if db is None:
            return {}
        recs: list[dict[str, Any]] = []
        for (raw,) in db.execute(
            "SELECT record FROM instruments WHERE merged_into IS NULL AND kind = 'contract' "
            "AND json_extract(record, '$.venueId') = ? "
            "AND json_extract(record, '$.marketType') IN ('swap', 'future')",
            (venue_id,),
        ).fetchall():
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if isinstance(rec, dict) and rec.get("nativeId"):
                recs.append(rec)
        # Prefer perpetual swaps and active contracts on any key overlap.
        recs.sort(
            key=lambda r: (
                1 if str(r.get("marketType") or "").lower() == "swap" else 0,
                1 if r.get("active") is not False else 0,
            )
        )
        out: dict[str, dict[str, Any]] = {}
        for rec in recs:
            nid = str(rec["nativeId"])
            mt = str(rec.get("marketType") or "swap").lower()
            orient = str(rec.get("contractOrientation") or "linear").lower()
            out[f"{nid}|{mt}|{orient}"] = rec
            out[f"{nid.upper()}|{mt}|{orient}"] = rec
            out[f"{nid}|*|{orient}"] = rec
            out[f"{nid.upper()}|*|{orient}"] = rec
            out[f"{nid}|{mt}|*"] = rec
            out[f"{nid.upper()}|{mt}|*"] = rec
            out[nid] = rec
        return out

    async def _cached_venue_contract(
        self,
        venue_id: str,
        native_id: str,
        *,
        market_type: str | None = None,
        orientation: str | None = None,
    ) -> dict[str, Any] | None:
        from ..routing import in_worker

        if not native_id:
            return None

        def _pick(cache_map: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
            mt = str(market_type or "").strip().lower() or None
            orient = str(orientation or "").strip().lower() or None
            keys: list[str] = []
            if mt and orient:
                keys.extend([f"{native_id}|{mt}|{orient}", f"{native_id.upper()}|{mt}|{orient}"])
            if orient:
                keys.extend([f"{native_id}|*|{orient}", f"{native_id.upper()}|*|{orient}"])
            elif mt:
                keys.extend([f"{native_id}|{mt}|*", f"{native_id.upper()}|{mt}|*"])
            for k in keys:
                if k in cache_map:
                    return cache_map[k]
            cand = cache_map.get(native_id) or cache_map.get(native_id.upper())
            if cand is None:
                return None
            if cand.get("marketType") not in ("swap", "future"):
                return None
            if orient and str(cand.get("contractOrientation") or "").lower() != orient:
                return None
            if mt and str(cand.get("marketType") or "").lower() != mt:
                return None
            return cand

        cache = self._native_id_cache.get(venue_id)
        if cache is not None:
            hit = _pick(cache)
            if hit is not None:
                return hit
        now_m = asyncio.get_running_loop().time()
        if cache is None or (now_m - self._native_id_cache_at.get(venue_id, 0.0)) >= 5.0:
            cache = await in_worker(self._load_venue_native_map, venue_id)
            self._native_id_cache[venue_id] = cache
            self._native_id_cache_at[venue_id] = now_m
        return _pick(cache)

    async def live_exchange(
        self,
        source_id: str,
        market_type: str,
        kind: str,
        *,
        orientation: str | None = None,
    ):
        """Exchange-wide liquidation WebSocket stream for single-connection venue recording (Binance UM/CM, OKX, Gate)."""
        from ..microstructure_parts import daily_store

        if kind != "liquidations" or source_id not in ("binance", "okx", "gate"):
            raise MarketError(
                "unsupported",
                t("{Source} does not support exchange-wide {kind} stream", Source=source_id, kind=kind),
                source_id=source_id,
            )
        mt = daily_store.normalize_exchange_market_type(source_id, market_type, orientation=orientation)

        if source_id == "okx":
            want_mt = "future" if mt.startswith("future") else "swap"
            inst_type = "SWAP" if want_mt == "swap" else "FUTURES"
            pool = self._pool("okx:liquidations")
            key = f"liquidation-orders:{inst_type}"
            async for event in crypto_live.stream.events(pool, key):
                etype = event.get("type")
                if etype in ("subscribed", "gap"):
                    yield event
                    continue
                if etype == "raw_liquidation":
                    inst_id = str(event.get("instId") or "")
                    inst = await self._cached_venue_contract("okx", inst_id, market_type=want_mt)
                    parsed = crypto_derivatives.parse_okx_liquidation_detail(
                        event["detail"],
                        inst or {"contractSize": "1", "contractOrientation": "linear"},
                    )
                    if parsed is not None:
                        yield self._format_liquidation_event(
                            parsed,
                            native_id=inst_id,
                            instrument_id=inst["instrumentId"] if inst else None,
                        )
            return

        if source_id == "binance":
            is_cm = mt in ("swap_inverse", "future_inverse")
            want_orient = "inverse" if is_cm else "linear"
            pool = self._pool("binance:coinm:liquidations" if is_cm else "binance:usdm:liquidations")
            async for event in crypto_derivatives.binance_liquidation_events(pool):
                etype = event.get("type")
                if etype in ("subscribed", "gap"):
                    yield event
                    continue
                if etype == "raw_liquidation":
                    native_id = str(event.get("nativeId") or "")
                    nid_u = native_id.upper()
                    # Strict UM vs CM symbol guard even before catalog lookup: prevents dstream/fstream cross-contamination.
                    if is_cm and nid_u.endswith(("USDT", "USDC", "BUSD")):
                        continue
                    if not is_cm and ("_PERP" in nid_u or (nid_u.endswith("USD") and not nid_u.endswith(("USDT", "USDC", "BUSD")))):
                        continue
                    inst = await self._cached_venue_contract("binance", native_id, orientation=want_orient)
                    if inst is not None and str(inst.get("contractOrientation") or "linear").lower() != want_orient:
                        continue
                    cm_size = "100" if nid_u.startswith("BTC") else "10"
                    fallback = {"contractSize": cm_size if is_cm else "1", "contractOrientation": want_orient}
                    raw_payload = event.get("payload")
                    if not isinstance(raw_payload, dict):
                        continue
                    parsed = crypto_derivatives.parse_binance_liquidation(
                        raw_payload, inst or fallback, inverse=is_cm
                    )
                    if parsed is not None:
                        yield self._format_liquidation_event(
                            parsed,
                            native_id=native_id,
                            instrument_id=inst["instrumentId"] if inst else None,
                        )
            return

        # Gate exchange-wide !all on futures.public_liquidates
        is_btc = mt in ("swap_inverse", "future_inverse")
        want_orient = "inverse" if is_btc else "linear"
        pool = self._pool("gate:btc:liquidations" if is_btc else "gate:usdt:liquidations")
        async for event in crypto_live.stream.events(pool, "!all"):
            etype = event.get("type")
            if etype in ("subscribed", "gap"):
                yield event
                continue
            if etype == "raw_liquidation":
                contract_id = str(event.get("nativeId") or "")
                inst = await self._cached_venue_contract("gate", contract_id, orientation=want_orient)
                fallback = {"contractSize": "1", "contractOrientation": want_orient}
                parsed = crypto_derivatives.parse_gate_liquidation(event["item"], inst or fallback)
                if parsed is not None:
                    yield self._format_liquidation_event(
                        parsed,
                        native_id=contract_id,
                        instrument_id=inst["instrumentId"] if inst else None,
                    )

    async def _observe(self, source_id: str, target: Target, kind: str, depth: int):
        markets = await self.markets(source_id, target.environment)
        symbol = target.instrument["symbol"]
        if symbol not in markets:
            raise MarketError("not_found", t("{Source} has no data for this symbol", Source=VENUES[source_id]["name"]), source_id=source_id)
        if kind == "trades":
            hub_iter = self._trade_hub.events(source_id, target)
            try:
                async for event in hub_iter:
                    yield event
            finally:
                await hub_iter.aclose()
            return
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
        interval = self.poll_seconds[kind]
        if source_id == "gate" and kind == "open_interest":
            announced = False
            while True:
                row_obs = await crypto_derivatives.fetch_gate_live_oi(self, target)
                if not announced:
                    announced = True
                    yield {"type": "subscribed", "mode": "live"}
                yield {"type": "observation", "row": row_obs}
                await asyncio.sleep(interval)
            return
        await ensure_ccxt()
        client = self.client(source_id, target.environment)
        await self.markets(source_id, target.environment)
        symbol = target.instrument["symbol"]
        method = client.fetch_funding_rate if kind == "funding_rate" else client.fetch_open_interest
        instrument = target.instrument
        if kind == "funding_rate":
            convert = crypto_live.funding_row
        elif source_id == "bitget":
            convert = lambda value: crypto_live.open_interest_row(
                crypto_derivatives.normalize_bitget_live_oi(value), instrument
            )
        else:
            convert = lambda value: crypto_live.open_interest_row(value, instrument)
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
            if kind == "bars" and timeframe == "1s":
                if price_basis != "last":
                    raise MarketError(
                        "unsupported",
                        t("{Source} doesn't stream live {price_basis} bars", Source=VENUES[source_id]["name"], price_basis=price_basis),
                        source_id=source_id,
                    )
                bars_iter = crypto_live.trade_stream_bars(
                    self._trade_hub.events(source_id, target), "1s", source_id
                )
                try:
                    async for event in bars_iter:
                        yield event
                finally:
                    await bars_iter.aclose()
                return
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
        if source_id == "binance" and target.environment == "production":
            if price_basis == "last":
                name = "binance:spot" if market["spot"] else "binance:usdm" if market["linear"] else "binance:coinm"
                pool = self._pool(name)
                if kind == "bars" and timeframe == "1s" and not market["spot"]:
                    key = f"{native.lower()}@aggTrade"
                    async for event in crypto_live.binance_agg_trade_bars(pool, key, "1s", target.instrument):
                        yield event
                    return
                key = f"{native.lower()}@kline_{timeframe}" if kind == "bars" else f"{native.lower()}@ticker"
                async for event in crypto_live.stream.events(pool, key):
                    yield event
                return
            if kind == "bars" and price_basis in ("mark", "index") and not market["spot"]:
                name = "binance:usdm" if market["linear"] else "binance:coinm"
                pool = self._pool(name)
                key = f"{native.lower()}@markPrice@1s"
                async for event in crypto_live.binance_mark_index_bars(pool, key, timeframe or "1m", price_basis):
                    yield event
                return
        if kind == "bars" and price_basis != "last":
            raise MarketError(
                "unsupported",
                t("{Source} doesn't stream live {price_basis} bars", Source=VENUES[source_id]["name"], price_basis=price_basis),
                source_id=source_id,
            )
        if kind == "bars" and timeframe == "1s":
            bars_iter = crypto_live.trade_stream_bars(
                self._trade_hub.events(source_id, target), "1s", source_id
            )
            try:
                async for event in bars_iter:
                    yield event
            finally:
                await bars_iter.aclose()
            return
        client = self.pro_client(source_id, target.environment)
        if kind == "bars" and source_id == "coinbase" and timeframe == "1m":
            scale, is_inverse = _volume_conversion(source_id, target.instrument, price_basis)
            iterator = crypto_live.coinbase_minutes(client, symbol, volume_scale=scale, inverse_volume=is_inverse)
        elif kind == "bars":
            scale, is_inverse = _volume_conversion(source_id, target.instrument, price_basis)
            iterator = crypto_live.ccxt_bars(client, symbol, timeframe, {},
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
        # Group by marketType (+ contract orientation) because venues like OKX/Bybit reject mixed spot+swap batches.
        batches: dict[tuple[str, str], dict[str, str]] = {}
        for symbol, instrument_id in symbols.items():
            mkt = markets.get(symbol) or {}
            mtype = str(mkt.get("type") or "spot")
            orient = "linear" if mkt.get("linear") else "inverse" if mkt.get("inverse") else "none"
            batches.setdefault((mtype, orient), {})[symbol] = instrument_id
        for _batch_key, batch_syms in batches.items():
            try:
                if client.has.get("fetchTickers") and len(batch_syms) > 1:
                    fetched = await self._call(source_id, client.fetch_tickers, list(batch_syms))
                    if isinstance(fetched, dict):
                        tickers.update(fetched)
                else:
                    for symbol in batch_syms:
                        tickers[symbol] = await self._call(source_id, client.fetch_ticker, symbol)
            except MarketError as exc:
                if len(batch_syms) == 1:
                    for instrument_id in batch_syms.values():
                        out[instrument_id] = {"problem": exc.problem()}
                    continue
                # One bad symbol fails a batch on some venues: ask one by one.
                for symbol, instrument_id in batch_syms.items():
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
        await self._trade_hub.close_venue(venue)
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
        await self._trade_hub.close()
        gate_adapter = self.files.get("gate")
        if gate_adapter is not None and hasattr(gate_adapter, "close"):
            gate_adapter.close()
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
    """Validate that ``source_id`` genuinely serves ``price_basis`` over REST (never silently falling back to last)."""
    if price_basis == "last":
        return
    if price_basis == "premium" and source_id == "binance":
        return
    if price_basis in ("mark", "index") and source_id in _MARK_INDEX_REST_VENUES:
        return
    raise MarketError(
        "unsupported",
        t("{source_id} publishes no {price_basis} bars through its API", source_id=VENUES[source_id]["name"],
          price_basis=price_basis),
        source_id=source_id,
    )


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
