"""Coinalyze free-key crypto derivatives supplement source (``coinalyze``).

Key operational rules:
- ``category = "crypto"``, ``paid = False``, ``credentials = "required"``, ``defaultRole = "supplement"``.
- Rate limit: 40 req/min per API key; batch requests accept up to 20 symbols and charge
  ``cost = len(symbols)`` tokens on ``MeteredSource`` / ``Gate``.
- Uses ``/v1/exchanges`` and ``/v1/future-markets`` to map Market instruments to Coinalyze
  symbol identifiers, plus native aggregated symbols (``*.A``) for cross-exchange series.
- Periodic liquidations (``granularity = "periodic"``), open interest, funding rate, and
  long/short account ratio. Intraday endpoints retain ~1,500–2,000 points; daily is full depth.
"""

from __future__ import annotations

import math
import time
from typing import Any

import numpy as np
from talyx_sdk.i18n import mark, t

from vocabulary.identity import normalize_timeframe, timeframe_nanoseconds

from .. import bars, crypto_aggregate, liquidation_synthesis
from ..common import DAY_NS, NS, MarketError, time_range
from ..microstructure_parts import daily_store
from ..routing import in_worker
from .base import History, MeteredSource, Target, coverage, row, rpm_setting

BASE_URL = "https://api.coinalyze.net/v1"
MAX_BATCH_SYMBOLS = 20
_CATALOG_TTL_S = 3600.0

COINALYZE_INTERVALS: dict[str, str] = {
    "1m": "1min",
    "5m": "5min",
    "15m": "15min",
    "30m": "30min",
    "1h": "1hour",
    "2h": "2hour",
    "4h": "4hour",
    "6h": "6hour",
    "12h": "12hour",
    "1d": "daily",
}

# Fallback exchange code map used before /v1/exchanges is loaded or when a venue is missing.
_DEFAULT_EXCHANGE_CODES: dict[str, str] = {
    "binance": "A",
    "okx": "3",
    "bybit": "6",
    "bitget": "4",
    "gate": "Y",
    "deribit": "2",
    "htx": "H",
    "kucoin": "K",
    "kraken": "F",
    "hyperliquid": "V",
}
_EXCHANGE_NAME_ALIASES: dict[str, str] = {
    "binance": "binance",
    "okx": "okx",
    "okex": "okx",
    "bybit": "bybit",
    "bitget": "bitget",
    "gate": "gate",
    "gate.io": "gate",
    "gateio": "gate",
    "deribit": "deribit",
    "htx": "htx",
    "huobi": "htx",
    "kucoin": "kucoin",
    "kraken": "kraken",
    "kraken futures": "kraken",
    "bitmex": "bitmex",
    "hyperliquid": "hyperliquid",
}

COVERED_VENUES: tuple[str, ...] = (
    "binance",
    "okx",
    "bybit",
    "gate",
    "bitget",
    "deribit",
    "htx",
    "kucoin",
    "kraken",
    "hyperliquid",
)

PERIODIC_PERIODS: tuple[tuple[str, str, int], ...] = (
    ("5m", "P6D", 1500),
    ("15m", "P18D", 1500),
    ("30m", "P35D", 1500),
    ("1h", "P60D", 1500),
    ("2h", "P120D", 1500),
    ("4h", "P240D", 1500),
    ("6h", "P365D", 1500),
    ("12h", "P730D", 1500),
    ("1d", "2020-01-01", 2000),
)


def _normalize_venue_name(raw: str) -> str | None:
    low = (raw or "").strip().lower()
    if low in _EXCHANGE_NAME_ALIASES:
        return _EXCHANGE_NAME_ALIASES[low]
    for k, v in _EXCHANGE_NAME_ALIASES.items():
        if k in low:
            return v
    return None


def _coinalyze_ts_ns(raw: Any) -> int | None:
    if raw in (None, ""):
        return None
    try:
        val = int(float(raw))
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    return val * 1_000_000 if val >= 10**12 else val * NS


def parse_coinalyze_liquidation_history(history_rows: list[Any]) -> bars.Columns:
    """Parse Coinalyze ``/v1/liquidation-history`` rows ``[{t, l, s}]`` (USD) into periodic columns."""
    times: list[int] = []
    long_usd: list[float] = []
    short_usd: list[float] = []
    for item in history_rows or ():
        if not isinstance(item, dict):
            continue
        ts_ns = _coinalyze_ts_ns(item.get("t"))
        if ts_ns is None:
            continue
        try:
            lv = float(item.get("l", 0.0))
            sv = float(item.get("s", 0.0))
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(lv) and math.isfinite(sv)):
            continue
        times.append(ts_ns)
        long_usd.append(max(0.0, lv))
        short_usd.append(max(0.0, sv))
    if not times:
        return bars.empty(bars.LIQUIDATION_PERIODIC_COLUMNS)
    return bars.sort_unique({
        "time": np.asarray(times, dtype=np.int64),
        "longUsd": np.asarray(long_usd, dtype=np.float64),
        "shortUsd": np.asarray(short_usd, dtype=np.float64),
    })


def parse_coinalyze_oi_history(history_rows: list[Any], *, usd: bool = True) -> bars.Columns:
    """Parse Coinalyze ``/v1/open-interest-history`` OHLC rows ``[{t, o, h, l, c}]``."""
    times: list[int] = []
    vals: list[float] = []
    for item in history_rows or ():
        if not isinstance(item, dict):
            continue
        ts_ns = _coinalyze_ts_ns(item.get("t"))
        raw_c = item.get("c") if item.get("c") is not None else item.get("v")
        if ts_ns is None or raw_c in (None, ""):
            continue
        try:
            v = float(raw_c)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(v) or v < 0:
            continue
        times.append(ts_ns)
        vals.append(v)
    if not times:
        return bars.empty(("time", "value", "valueQuote"))
    arr = np.asarray(vals, dtype=np.float64)
    nan_arr = np.full(len(vals), np.nan, dtype=np.float64)
    return bars.sort_unique({
        "time": np.asarray(times, dtype=np.int64),
        "value": nan_arr if usd else arr,
        "valueQuote": arr if usd else nan_arr,
    })


_HOURLY_SETTLEMENT_VENUES = frozenset({"hyperliquid", "kraken"})
_COINALYZE_MAX_POINTS_INTRADAY = 1500
_COINALYZE_MAX_POINTS_DAILY = 2000


def _venue_settlement_interval_hours(venue: str | None) -> float:
    return 1.0 if str(venue or "").strip().lower() in _HOURLY_SETTLEMENT_VENUES else 8.0


def parse_coinalyze_funding_history(
    history_rows: list[Any],
    *,
    settlement_interval_hours: float = 8.0,
) -> bars.Columns:
    """Parse Coinalyze ``/v1/funding-rate-history`` OHLC rows (percent -> canonical decimal).

    Uses the instrument's true settlement interval (default ``8.0`` h, ``1.0`` h for Hyperliquid/Kraken)
    instead of inferring from bar spacing (which would cause an 800% error on 1h bars, MS-C2).
    """
    times: list[int] = []
    rates: list[float] = []
    for item in history_rows or ():
        if not isinstance(item, dict):
            continue
        ts_ns = _coinalyze_ts_ns(item.get("t"))
        raw_c = item.get("c") if item.get("c") is not None else item.get("v")
        if ts_ns is None or raw_c in (None, ""):
            continue
        try:
            # Coinalyze reports funding rate in percent (e.g. 0.01 == 0.01% == 0.0001 decimal).
            r_dec = float(raw_c) / 100.0
        except (TypeError, ValueError):
            continue
        if not math.isfinite(r_dec):
            continue
        times.append(ts_ns)
        rates.append(r_dec)
    if not times:
        return bars.empty(bars.FUNDING_COLUMNS)
    ordered = bars.sort_unique({
        "time": np.asarray(times, dtype=np.int64),
        "rate": np.asarray(rates, dtype=np.float64),
    })
    iv_h = float(settlement_interval_hours) if (math.isfinite(settlement_interval_hours) and settlement_interval_hours > 0) else 8.0
    ordered["intervalHours"] = np.full(len(ordered["time"]), iv_h, dtype=np.float64)
    return ordered


def parse_coinalyze_ratio_history(history_rows: list[Any]) -> bars.Columns:
    """Parse Coinalyze ``/v1/long-short-ratio-history`` rows ``[{t, r, l, s}]``."""
    times: list[int] = []
    ratios: list[float] = []
    for item in history_rows or ():
        if not isinstance(item, dict):
            continue
        ts_ns = _coinalyze_ts_ns(item.get("t"))
        if ts_ns is None:
            continue
        raw_r = item.get("r")
        if raw_r in (None, ""):
            raw_r = item.get("ratio")
        if raw_r in (None, ""):
            lv, sv = item.get("l"), item.get("s")
            if lv not in (None, "") and sv not in (None, ""):
                try:
                    sf = float(sv)
                    raw_r = float(lv) / sf if sf > 0 else None
                except (TypeError, ValueError):
                    raw_r = None
        if raw_r in (None, ""):
            continue
        try:
            val = float(raw_r)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(val):
            continue
        times.append(ts_ns)
        ratios.append(val)
    if not times:
        return bars.empty(("time", "ratio"))
    return bars.sort_unique({
        "time": np.asarray(times, dtype=np.int64),
        "ratio": np.asarray(ratios, dtype=np.float64),
    })


class CoinalyzeSource(MeteredSource):
    """Coinalyze free-key crypto derivatives history & native ``*.A`` aggregate source."""

    id = "coinalyze"
    default_rpm = 40
    base_url = BASE_URL
    secret_settings = ("apiKey",)
    descriptor = {
        "name": "Coinalyze",
        "sourceIds": ["coinalyze"],
        "kinds": ["liquidations", "open_interest", "funding_rate", "long_short_account_ratio"],
        "assetClasses": ["crypto"],
        "category": "crypto",
        "credentials": "required",
        "paid": False,
        "defaultRole": "supplement",
        "supports": ["history", "configure"],
        "settings": [
            {
                "name": "apiKey",
                "label": mark("Coinalyze API key (free)"),
                "type": "string",
                "secret": True,
                "required": True,
            },
            rpm_setting(40),
        ],
    }

    def __init__(self, market):
        super().__init__(market)
        self._exchanges_at: float = 0.0
        self._markets_at: float = 0.0
        self._venue_to_code: dict[str, str] = dict(_DEFAULT_EXCHANGE_CODES)
        self._code_to_venue: dict[str, str] = {v: k for k, v in _DEFAULT_EXCHANGE_CODES.items()}
        self._symbol_map: dict[tuple[str, str], str] = {}
        self._coin_markets: dict[tuple[str, str, str], str] = {}
        self._coin_perp_markets: dict[str, list[dict[str, str]]] = {}

    async def describe(self, source_id: str) -> dict:
        scope = {"venues": list(COVERED_VENUES), "marketTypes": ["swap", "future"]}
        swap_scope = {"venues": list(COVERED_VENUES), "marketTypes": ["swap"]}
        rows = [
            row(scope, "liquidations", list(PERIODIC_PERIODS), live="none", granularity="periodic"),
            row(scope, "open_interest", list(PERIODIC_PERIODS), live="none"),
            row(swap_scope, "funding_rate", list(PERIODIC_PERIODS), live="none"),
            row(scope, "long_short_account_ratio", list(PERIODIC_PERIODS), live="none"),
        ]
        return coverage(rows, concurrency=2, rpm=self.rpm, plan=mark("Free API key (40 req/min)"))

    def note(self, source_id: str, kind: str) -> str | None:
        return t("Free API key (40 req/min)")

    async def _auth_headers(self) -> dict[str, str]:
        key = await self.secret(self.id, "apiKey")
        if not key:
            raise MarketError("unauthorized", t("Coinalyze API key is required"), source_id=self.id)
        return {"api_key": key}

    async def _get_json(self, path: str, *, params: dict[str, Any] | None = None, cost: int = 1) -> Any:
        headers = await self._auth_headers()
        return await self.request(
            self.egress.json,
            f"{self.base_url}{path}",
            cost=max(1, int(cost)),
            headers=headers,
            params=params,
            timeout=30,
        )

    async def probe(self, source_id: str) -> dict[str, Any]:
        exchanges = await self._get_json("/exchanges", cost=1)
        if not isinstance(exchanges, list):
            raise MarketError("source_unavailable", t("Coinalyze returned an unexpected exchanges payload"), source_id=self.id)
        self._ingest_exchanges(exchanges)
        return {"exchanges": len(exchanges)}

    def _ingest_exchanges(self, exchanges: list[Any]) -> None:
        for item in exchanges:
            if not isinstance(item, dict):
                continue
            code = str(item.get("code") or "").strip()
            name = str(item.get("name") or "").strip()
            venue = _normalize_venue_name(name)
            if code and venue:
                self._venue_to_code[venue] = code
                self._code_to_venue[code] = venue
        self._exchanges_at = time.monotonic()

    def _ingest_future_markets(self, markets: list[Any]) -> None:
        perp_by_coin: dict[str, dict[str, dict[str, str]]] = {}
        for item in markets:
            if not isinstance(item, dict):
                continue
            sym = str(item.get("symbol") or "").strip()
            if not sym:
                continue
            ex_raw = str(item.get("exchange") or "").strip()
            venue = self._code_to_venue.get(ex_raw) or _normalize_venue_name(ex_raw)
            native = str(item.get("symbol_on_exchange") or "").strip()
            base = str(item.get("base_asset") or "").strip().upper()
            quote = str(item.get("quote_asset") or "").strip().upper()
            is_perp = bool(item.get("is_perpetual"))
            margined = str(item.get("margined") or "").strip().upper()
            orient = "inverse" if margined == "COIN" else "linear"

            if venue and native:
                self._symbol_map[(venue, native.upper())] = sym
            if venue and base and is_perp:
                self._coin_markets[(venue, base, orient)] = sym
                norm_coin, _scale = crypto_aggregate.normalize_coin_and_scale(
                    base, venue_id=venue, native_id=native or None
                )
                perp_by_coin.setdefault(norm_coin, {})[sym] = {
                    "symbol": sym,
                    "venue": venue,
                    "orient": orient,
                    "quote": quote,
                }
        if perp_by_coin:
            self._coin_perp_markets = {
                coin: sorted(by_sym.values(), key=lambda m: (m["venue"], m["orient"], m["symbol"]))
                for coin, by_sym in perp_by_coin.items()
            }
        self._markets_at = time.monotonic()

    async def ensure_markets(self) -> None:
        now_m = time.monotonic()
        if not self._exchanges_at or (now_m - self._exchanges_at) >= _CATALOG_TTL_S:
            data = await self._get_json("/exchanges", cost=1)
            if isinstance(data, list):
                self._ingest_exchanges(data)
        if not self._markets_at or (now_m - self._markets_at) >= _CATALOG_TTL_S:
            data = await self._get_json("/future-markets", cost=1)
            if isinstance(data, list):
                self._ingest_future_markets(data)

    def resolve_symbol(self, instrument: dict[str, Any]) -> str | None:
        """Resolve a Market instrument to its Coinalyze contract symbol using cached ``/v1/future-markets``."""
        venue = str(instrument.get("venueId") or "").strip().lower()
        native = str(instrument.get("nativeId") or "").strip().upper()
        if venue and native and (venue, native) in self._symbol_map:
            return self._symbol_map[(venue, native)]
        base = str(instrument.get("base") or "").strip().upper()
        quote = str(instrument.get("quote") or "USDT").strip().upper()
        orient = "inverse" if instrument.get("contractOrientation") == "inverse" else "linear"
        if venue and base and (venue, base, orient) in self._coin_markets:
            return self._coin_markets[(venue, base, orient)]
        code = self._venue_to_code.get(venue)
        if not code or not base:
            return None
        pair = f"{base}USD" if orient == "inverse" else f"{base}{quote}"
        suffix = "_PERP" if instrument.get("marketType") in ("swap", "perpetual") else ""
        return f"{pair}{suffix}.{code}"

    def resolve_aggregate_symbols(self, coin: str, margin_scope: str = "all_perp") -> list[tuple[str, str]]:
        """Resolve all Coinalyze perpetual ``(symbol, venue_id)`` contracts for ``coin`` matching ``margin_scope``.

        NOTE: In Coinalyze ``/v1/exchanges``, ``.A`` is Binance's exchange code — NEVER a cross-exchange
        aggregate. True cross-exchange aggregation queries all matching per-exchange contracts in batches.
        """
        c = crypto_aggregate.COIN_ALIASES.get(coin.strip().upper(), coin.strip().upper())
        markets = self._coin_perp_markets.get(c) or []
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        for m in markets:
            orient = m["orient"]
            if margin_scope == "linear_only" and orient != "linear":
                continue
            if margin_scope == "inverse_only" and orient != "inverse":
                continue
            sym = m["symbol"]
            if sym not in seen:
                seen.add(sym)
                out.append((sym, m["venue"]))
        return out

    async def fetch_batch(
        self,
        endpoint: str,
        symbols: list[str],
        interval: str,
        start_s: int,
        end_s: int,
        *,
        extra_params: dict[str, str] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Batch-fetch up to 20 symbols per request, charging exact ``cost = len(chunk)`` on the gate."""
        deduped = list(dict.fromkeys(s for s in symbols if s))
        if not deduped:
            return {}
        out: dict[str, list[dict[str, Any]]] = {}
        for pos in range(0, len(deduped), MAX_BATCH_SYMBOLS):
            chunk = deduped[pos : pos + MAX_BATCH_SYMBOLS]
            params: dict[str, str] = {
                "symbols": ",".join(chunk),
                "interval": interval,
                "from": str(max(0, int(start_s))),
                "to": str(max(0, int(end_s))),
            }
            if extra_params:
                params.update(extra_params)
            payload = await self._get_json(endpoint, params=params, cost=len(chunk))
            if isinstance(payload, list):
                for entry in payload:
                    if isinstance(entry, dict) and entry.get("symbol"):
                        hist = entry.get("history")
                        out[str(entry["symbol"])] = hist if isinstance(hist, list) else []
        return out

    @staticmethod
    def _coinalyze_page_span_ns(tf: str) -> int:
        step = timeframe_nanoseconds(tf) or DAY_NS
        max_pts = _COINALYZE_MAX_POINTS_DAILY if step >= DAY_NS else _COINALYZE_MAX_POINTS_INTRADAY
        return max_pts * step

    async def fetch_batch_paginated(
        self,
        endpoint: str,
        symbols: list[str],
        interval: str,
        tf: str,
        start: int,
        end: int,
        *,
        extra_params: dict[str, str] | None = None,
        max_pages: int = 5,
    ) -> dict[str, list[dict[str, Any]]]:
        """Paginate Coinalyze batch queries when ``[start, end)`` exceeds a single 1500/2000-point page."""
        span = self._coinalyze_page_span_ns(tf)
        combined: dict[str, list[dict[str, Any]]] = {}
        cur = start
        for _ in range(max_pages):
            if cur >= end:
                break
            stop = min(end, cur + span)
            page = await self.fetch_batch(
                endpoint,
                symbols,
                interval,
                max(0, cur // NS),
                max(cur // NS + 1, stop // NS),
                extra_params=extra_params,
            )
            for sym, rows in page.items():
                combined.setdefault(sym, []).extend(rows)
            cur = stop
        return combined

    async def history(
        self,
        source_id: str,
        target: Target,
        kind: str,
        timeframe: str | None,
        price_basis: str,
        start: int,
        end: int,
        archive: tuple[str, int] | None = None,
    ) -> History:
        del source_id, price_basis, archive
        if kind not in ("liquidations", "open_interest", "funding_rate", "long_short_account_ratio"):
            raise MarketError("unsupported", t("Coinalyze does not provide {kind}", kind=kind), source_id=self.id)
        if kind == "liquidations" and timeframe is None:
            raise MarketError("unsupported", t("Coinalyze only provides periodic liquidations"), source_id=self.id)

        if kind == "funding_rate" and (timeframe is None or normalize_timeframe(timeframe) == "8h"):
            tf = "4h" if timeframe is not None else "1h"
        else:
            tf = normalize_timeframe(timeframe or "1h")
        api_interval = COINALYZE_INTERVALS.get(tf)
        if api_interval is None:
            raise MarketError("unsupported", t("Coinalyze does not support {tf}", tf=tf), source_id=self.id)

        await self.ensure_markets()
        sym = self.resolve_symbol(target.instrument)
        if not sym:
            return History(bars.empty_for_kind(kind, timeframe=tf), None, "source_has_none")

        page_span = self._coinalyze_page_span_ns(tf)
        stop = min(end, start + page_span)
        next_start = stop if stop < end else None
        start_s = max(0, start // NS)
        end_s = max(start_s + 1, stop // NS)

        if kind == "liquidations":
            batch = await self.fetch_batch(
                "/liquidation-history", [sym], api_interval, start_s, end_s, extra_params={"convert_to_usd": "true"}
            )
            cols = bars.window(parse_coinalyze_liquidation_history(batch.get(sym, [])), start, stop)
        elif kind == "open_interest":
            batch = await self.fetch_batch(
                "/open-interest-history", [sym], api_interval, start_s, end_s, extra_params={"convert_to_usd": "true"}
            )
            cols = bars.window(parse_coinalyze_oi_history(batch.get(sym, []), usd=True), start, stop)
        elif kind == "funding_rate":
            batch = await self.fetch_batch("/funding-rate-history", [sym], api_interval, start_s, end_s)
            iv_h = _venue_settlement_interval_hours(target.instrument.get("venueId"))
            cols = bars.window(
                parse_coinalyze_funding_history(batch.get(sym, []), settlement_interval_hours=iv_h),
                start,
                stop,
            )
        else:
            batch = await self.fetch_batch("/long-short-ratio-history", [sym], api_interval, start_s, end_s)
            cols = bars.window(parse_coinalyze_ratio_history(batch.get(sym, [])), start, stop)

        if not bars.length(cols):
            return History(cols, next_start, "source_has_none")
        return History(cols, next_start)

    def _aligned_ref_prices(self, coin: str, tf: str, start: int, end: int) -> dict[int, float]:
        """Read local historical OHLCV unit prices aligned to ``tf`` buckets for safe ``oiUsd / ref_price``."""
        market = self.market
        if market is None or getattr(market, "identity", None) is None or getattr(market, "store", None) is None:
            return {}
        from ..crypto_aggregate_parts.history import (
            _find_matching_perp_contracts,
            _historical_contract_closes,
        )

        db_fn = getattr(market.identity, "db", None)
        if not callable(db_fn) or not callable(getattr(market.store, "read", None)):
            return {}
        by_venue = _find_matching_perp_contracts(market, coin, "all_perp")
        candidates: list[dict[str, Any]] = []
        for vid in sorted(by_venue):
            candidates.extend(by_venue[vid])
        candidates.sort(
            key=lambda c: (
                0 if c.get("contractOrientation") == "linear" and c.get("quote") == "USDT" else 1,
                str(c.get("venueId") or ""),
                str(c.get("symbol") or ""),
            )
        )
        by_ts: dict[int, list[float]] = {}
        for c in candidates:
            iid = c.get("instrumentId")
            if not iid:
                continue
            scale = float(c.get("_unitScale") or 1.0)
            if scale <= 0:
                scale = 1.0
            closes = _historical_contract_closes(market, iid, tf, start, end)
            if not closes:
                continue
            for b_open, px in closes.items():
                unit_px = px / scale
                if math.isfinite(unit_px) and unit_px > 0:
                    by_ts.setdefault(b_open, []).append(unit_px)
            if len(by_ts) >= 2 and any(len(v) >= 2 for v in by_ts.values()):
                break
        return {ts: float(np.median(vals)) for ts, vals in by_ts.items() if vals}

    @staticmethod
    def _gate_venues(
        market: Any,
        per_venue_contracts: dict[str, list[dict[int, Any]]],
        combine_contracts,
    ) -> tuple[list[str], list[dict[str, str]], list[str], list[int], dict[str, dict[int, Any]]]:
        """Apply intra-venue & cross-venue 95% coverage gating so launch-date step cliffs never occur."""
        from ..crypto_aggregate_parts.normalize import COVERAGE_GATE, format_excluded_venue

        venue_series: dict[str, dict[int, Any]] = {}
        for venue in sorted(per_venue_contracts):
            contract_maps = [m for m in per_venue_contracts[venue] if m]
            if not contract_maps:
                continue
            contract_maps.sort(key=lambda m: -len(m))
            primary = contract_maps[0]
            primary_keys = set(primary.keys())
            kept_maps = [primary]
            common_v = set(primary_keys)
            for cmap in contract_maps[1:]:
                overlap = common_v & set(cmap.keys())
                if primary_keys and (len(overlap) / len(primary_keys)) >= COVERAGE_GATE:
                    kept_maps.append(cmap)
                    common_v = overlap
            if common_v:
                venue_series[venue] = {
                    ts: combine_contracts([m[ts] for m in kept_maps])
                    for ts in sorted(common_v)
                }

        if not venue_series:
            return [], [], [], [], {}

        all_ts: set[int] = set()
        for smap in venue_series.values():
            all_ts.update(smap.keys())
        n_all = len(all_ts)
        included: list[str] = []
        excluded: list[dict[str, str]] = []
        for venue in sorted(venue_series):
            cov = len(venue_series[venue]) / n_all if n_all > 0 else 0.0
            if cov >= COVERAGE_GATE:
                included.append(venue)
            else:
                excluded.append(format_excluded_venue(market, venue, f"coverage_below_95pct ({cov * 100:.1f}%)"))
        warnings: list[str] = []
        if excluded:
            warnings.append(t("Excluded venues with <95% history coverage to prevent step cliffs"))
        if not included:
            return [], excluded, warnings, [], venue_series
        common_ts = sorted(set.intersection(*(set(venue_series[v].keys()) for v in included)))
        return included, excluded, warnings, common_ts, venue_series

    async def aggregate_series(
        self,
        source_id: str,
        coin: str,
        metric: str,
        timeframe: str,
        start: int,
        end: int,
        margin_scope: str = "all_perp",
    ) -> dict[str, Any]:
        """Cross-exchange batch aggregation across all matching Coinalyze perpetual markets for ``coin``."""
        from . import crypto_derivatives

        del source_id
        tf = normalize_timeframe(timeframe)
        api_tf = "4h" if (metric == "funding_rate" and tf == "8h") else tf
        api_interval = COINALYZE_INTERVALS.get(api_tf)
        if api_interval is None:
            raise MarketError("unsupported", t("Coinalyze does not support {tf}", tf=tf), source_id=self.id)
        if metric not in ("open_interest", "liquidations", "funding_rate"):
            raise MarketError("unsupported", t("Coinalyze does not support aggregated {metric}", metric=metric), source_id=self.id)

        await self.ensure_markets()
        sym_venues = self.resolve_aggregate_symbols(coin, margin_scope)
        if not sym_venues:
            raise MarketError(
                "no_data",
                t("Coinalyze has no matching perpetual markets for {coin}", coin=coin),
                source_id=self.id,
            )
        syms = [s for s, _v in sym_venues]
        step_ns = timeframe_nanoseconds(tf) or DAY_NS

        if metric == "liquidations":
            batch = await self.fetch_batch_paginated(
                "/liquidation-history", syms, api_interval, api_tf, start, end, extra_params={"convert_to_usd": "true"}
            )
            per_venue: dict[str, list[dict[int, tuple[float, float]]]] = {}
            for sym, venue in sym_venues:
                cols = bars.window(parse_coinalyze_liquidation_history(batch.get(sym, [])), start, end)
                if not bars.length(cols):
                    continue
                cmap: dict[int, tuple[float, float]] = {}
                for ts_v, lv, sv in zip(
                    cols["time"].tolist(), cols["longUsd"].tolist(), cols["shortUsd"].tolist(), strict=True
                ):
                    cmap[int(ts_v)] = (float(lv), float(sv))
                per_venue.setdefault(venue, []).append(cmap)
            included, excluded, warnings, times, venue_series = self._gate_venues(
                self.market,
                per_venue,
                lambda vals: (sum(x[0] for x in vals), sum(x[1] for x in vals)),
            )
            covered = daily_store.merge_raw_spans([(ts_i, ts_i + step_ns) for ts_i in times])
            return {
                "includedVenues": included,
                "excludedVenues": excluded,
                "warnings": warnings,
                "coveredSpans": [time_range(a, b) for a, b in covered],
                "columns": {
                    "time": [str(ts_i) for ts_i in times],
                    "longUsd": [round(sum(venue_series[v][ts_i][0] for v in included), 2) for ts_i in times],
                    "shortUsd": [round(sum(venue_series[v][ts_i][1] for v in included), 2) for ts_i in times],
                },
            }

        if metric == "open_interest":
            # Single convert_to_usd="true" fetch: avoids 2x quota burn and prevents corrupting oiCoin across
            # mixed linear / inverse / 1000* multiplier units; derive oiCoin safely via aligned reference prices.
            batch_usd = await self.fetch_batch_paginated(
                "/open-interest-history", syms, api_interval, api_tf, start, end, extra_params={"convert_to_usd": "true"}
            )
            per_venue_oi: dict[str, list[dict[int, float]]] = {}
            for sym, venue in sym_venues:
                cols_usd = bars.window(parse_coinalyze_oi_history(batch_usd.get(sym, []), usd=True), start, end)
                if not bars.length(cols_usd):
                    continue
                cmap_oi: dict[int, float] = {}
                for ts_v, uv in zip(cols_usd["time"].tolist(), cols_usd["valueQuote"].tolist(), strict=True):
                    cmap_oi[int(ts_v)] = float(uv)
                per_venue_oi.setdefault(venue, []).append(cmap_oi)
            included, excluded, warnings, times, venue_series_oi = self._gate_venues(
                self.market,
                per_venue_oi,
                sum,
            )
            ref_prices = (
                await in_worker(self._aligned_ref_prices, coin, tf, start, end)
                if times
                else {}
            )
            oi_usd_list: list[float] = []
            oi_coin_list: list[float | None] = []
            for ts_i in times:
                u_total = sum(venue_series_oi[v][ts_i] for v in included)
                oi_usd_list.append(round(u_total, 2))
                b_key = liquidation_synthesis.bucket_open_of(ts_i, tf)
                ref_px = ref_prices.get(ts_i) or ref_prices.get(b_key)
                oi_coin_list.append(round(u_total / ref_px, 6) if (ref_px is not None and ref_px > 0) else None)
            covered = daily_store.merge_raw_spans([(ts_i, ts_i + step_ns) for ts_i in times])
            return {
                "includedVenues": included,
                "excludedVenues": excluded,
                "warnings": warnings,
                "coveredSpans": [time_range(a, b) for a, b in covered],
                "columns": {
                    "time": [str(ts_i) for ts_i in times],
                    "oiUsd": oi_usd_list,
                    "oiCoin": oi_coin_list,
                },
            }

        batch_fr = await self.fetch_batch_paginated("/funding-rate-history", syms, api_interval, api_tf, start, end)
        resample_to_tf = tf != api_tf
        per_venue_fr: dict[str, list[dict[int, float]]] = {}
        for sym, venue in sym_venues:
            iv_h = _venue_settlement_interval_hours(venue)
            cols_fr = bars.window(
                parse_coinalyze_funding_history(batch_fr.get(sym, []), settlement_interval_hours=iv_h),
                start,
                end,
            )
            if not bars.length(cols_fr):
                continue
            if resample_to_tf:
                buckets_fr: dict[int, list[float]] = {}
                for ts_v, rv in zip(cols_fr["time"].tolist(), cols_fr["rate"].tolist(), strict=True):
                    r8 = crypto_derivatives.normalize_funding_8h(float(rv), iv_h)
                    if not math.isfinite(r8):
                        continue
                    b_open = liquidation_synthesis.bucket_open_of(int(ts_v), tf)
                    if start <= b_open < end:
                        buckets_fr.setdefault(b_open, []).append(r8)
                cmap_fr = {b_open: (sum(vals) / len(vals)) for b_open, vals in buckets_fr.items() if vals}
            else:
                cmap_fr = {}
                for ts_v, rv in zip(cols_fr["time"].tolist(), cols_fr["rate"].tolist(), strict=True):
                    r8 = crypto_derivatives.normalize_funding_8h(float(rv), iv_h)
                    if math.isfinite(r8):
                        cmap_fr[int(ts_v)] = r8
            if cmap_fr:
                per_venue_fr.setdefault(venue, []).append(cmap_fr)
        included, excluded, warnings, times, venue_series_fr = self._gate_venues(
            self.market,
            per_venue_fr,
            lambda vals: sum(vals) / len(vals),
        )
        covered = daily_store.merge_raw_spans([(ts_i, ts_i + step_ns) for ts_i in times])
        return {
            "includedVenues": included,
            "excludedVenues": excluded,
            "warnings": warnings,
            "coveredSpans": [time_range(a, b) for a, b in covered],
            "columns": {
                "time": [str(ts_i) for ts_i in times],
                "rate8h": [
                    round(sum(venue_series_fr[v][ts_i] for v in included) / len(included), 8)
                    for ts_i in times
                ],
            },
        }
