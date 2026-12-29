"""CoinGlass API v4 paid crypto derivatives supplement source (``coinglass``).

Key operational rules:
- ``category = "paid"``, ``paid = True``, ``credentials = "required"``, ``defaultRole = "supplement"``.
- Auth: ``CG-API-KEY`` request header; base URL ``https://open-api-v4.coinglass.com``; 30 req/min.
- **Strict JSON envelope guard** (even on HTTP 200):
  - ``code == "0"`` -> OK
  - ``code in ("400", "401")`` -> ``MarketError("unauthorized", ...)``
  - ``code == "403"`` (plan tier / Hobbyist ``< 4h`` restriction) -> STRICTLY ``MarketError("unsupported", ...)``
    with a localized tier hint, **NEVER** ``"forbidden"`` (preventing ``routing.py`` kind bans and
    ``admin.py`` probe rejection).
  - HTTP 429 or ``code == "429"`` -> ``MarketError("rate_limited", ...)`` with shared gate cooldown.
- Provides pair-level periodic liquidations (``granularity = "periodic"``) and native cross-exchange
  aggregated OI / OI-weighted funding / liquidations via ``aggregate_series``.
"""

from __future__ import annotations

import json
import math
from typing import Any

import numpy as np
from talyx_sdk.i18n import mark, t

from vocabulary.identity import normalize_timeframe, timeframe_nanoseconds

from .. import bars
from ..common import DAY_NS, NS, MarketError, now_ns, time_range
from ..microstructure_parts import daily_store
from ..network import retry_at_of
from .base import History, MeteredSource, Target, coverage, row, rpm_setting

BASE_URL = "https://open-api-v4.coinglass.com"
MS = 1_000_000

COINGLASS_INTERVALS: dict[str, str] = {
    "1m": "1m",
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1h": "1h",
    "4h": "4h",
    "6h": "6h",
    "8h": "8h",
    "12h": "12h",
    "1d": "1d",
}

_VENUE_TO_EXCHANGE_NAME: dict[str, str] = {
    "binance": "Binance",
    "okx": "OKX",
    "bybit": "Bybit",
    "bitget": "Bitget",
    "gate": "Gate",
    "htx": "HTX",
    "kucoin": "KuCoin",
    "mexc": "MEXC",
    "kraken": "Kraken",
    "deribit": "Deribit",
    "hyperliquid": "Hyperliquid",
}

COVERED_VENUES: tuple[str, ...] = tuple(_VENUE_TO_EXCHANGE_NAME)
DEFAULT_EXCHANGE_LIST = "Binance,OKX,Bybit,Bitget,Gate,HTX,KuCoin,MEXC,Kraken,Deribit,Hyperliquid"

PERIODIC_PERIODS: tuple[tuple[str, str, int], ...] = (
    ("5m", "P30D", 1000),
    ("15m", "P90D", 1000),
    ("30m", "P180D", 1000),
    ("1h", "P365D", 1000),
    ("4h", "2020-01-01", 1000),
    ("6h", "2020-01-01", 1000),
    ("12h", "2020-01-01", 1000),
    ("1d", "2020-01-01", 2000),
)


def _cg_ts_ns(raw: Any) -> int | None:
    if raw in (None, ""):
        return None
    try:
        val = int(float(raw))
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    if val >= 10**17:
        return val
    if val >= 10**11:
        return val * MS
    return val * NS


def check_coinglass_envelope(
    payload: Any,
    *,
    http_status: int = 200,
    headers: Any = None,
) -> Any:
    """Validate a CoinGlass API v4 JSON response envelope even when HTTP status is 200.

    - ``code == "0"`` -> returns ``payload.get("data")``
    - ``code in ("400", "401")`` or HTTP 401 -> ``MarketError("unauthorized", ...)``
    - ``code == "403"`` or HTTP 403 -> STRICTLY ``MarketError("unsupported", ...)`` (NEVER ``"forbidden"``!)
    - ``code == "429"`` or HTTP 429 -> ``MarketError("rate_limited", ...)``
    """
    if http_status == 429:
        raise MarketError(
            "rate_limited",
            t("Rate limited"),
            source_id="coinglass",
            status=429,
            retry_at=retry_at_of(headers, default_seconds=60.0),
        )
    if not isinstance(payload, dict):
        if http_status == 403:
            raise MarketError(
                "unsupported",
                t("CoinGlass plan tier does not support this interval or endpoint (Hobbyist supports >= 4h)."),
                source_id="coinglass",
                status=403,
                details={"reason": "plan_tier_limit"},
            )
        if http_status in (400, 401):
            raise MarketError("unauthorized", t("CoinGlass rejected the key"), source_id="coinglass", status=http_status)
        raise MarketError("source_unavailable", t("CoinGlass sent data TALYX can't read"), source_id="coinglass")

    raw_code = payload.get("code")
    code = str(raw_code).strip() if raw_code is not None else ("0" if http_status == 200 else str(http_status))
    msg = str(payload.get("msg") or payload.get("message") or "").strip()

    if code == "0" and http_status == 200:
        return payload.get("data")
    if code in ("400", "401") or http_status == 401:
        raise MarketError(
            "unauthorized",
            t("CoinGlass rejected the key"),
            source_id="coinglass",
            status=401 if code == "401" or http_status == 401 else 400,
            details={"apiMessage": msg} if msg else None,
        )
    if code == "403" or http_status == 403:
        hint = (
            t(
                "CoinGlass plan tier does not support this interval or endpoint (Hobbyist supports >= 4h): {msg}",
                msg=msg,
            )
            if msg
            else t("CoinGlass plan tier does not support this interval or endpoint (Hobbyist supports >= 4h).")
        )
        raise MarketError(
            "unsupported",
            hint,
            source_id="coinglass",
            status=403,
            details={"reason": "plan_tier_limit", **({"apiMessage": msg} if msg else {})},
        )
    if code == "429":
        raise MarketError(
            "rate_limited",
            t("Rate limited"),
            source_id="coinglass",
            status=429,
            retry_at=retry_at_of(headers, default_seconds=60.0),
        )
    raise MarketError(
        "source_unavailable",
        t("CoinGlass: {msg}", msg=msg or f"code {code}"),
        source_id="coinglass",
        status=http_status,
    )


def parse_coinglass_liquidation_rows(items: list[Any]) -> bars.Columns:
    """Parse CoinGlass v4 pair or aggregated liquidation history rows into periodic columns."""
    times: list[int] = []
    long_usd: list[float] = []
    short_usd: list[float] = []
    for item in items or ():
        if not isinstance(item, dict):
            continue
        ts_ns = _cg_ts_ns(item.get("time") if item.get("time") is not None else item.get("t"))
        if ts_ns is None:
            continue
        l_raw = (
            item.get("long_liquidation_usd")
            if item.get("long_liquidation_usd") is not None
            else item.get("aggregated_long_liquidation_usd")
        )
        s_raw = (
            item.get("short_liquidation_usd")
            if item.get("short_liquidation_usd") is not None
            else item.get("aggregated_short_liquidation_usd")
        )
        if l_raw in (None, "") and s_raw in (None, ""):
            continue
        try:
            lv = float(l_raw) if l_raw not in (None, "") else 0.0
            sv = float(s_raw) if s_raw not in (None, "") else 0.0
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


def parse_coinglass_ohlc_close(items: list[Any], *, scale: float = 1.0) -> tuple[np.ndarray, np.ndarray]:
    """Parse CoinGlass v4 OHLC rows ``[{time, open, high, low, close}]`` into sorted ``(time_ns, close * scale)``."""
    times: list[int] = []
    vals: list[float] = []
    for item in items or ():
        if not isinstance(item, dict):
            continue
        ts_ns = _cg_ts_ns(item.get("time") if item.get("time") is not None else item.get("t"))
        raw_c = item.get("close") if item.get("close") is not None else item.get("c")
        if ts_ns is None or raw_c in (None, ""):
            continue
        try:
            v = float(raw_c) * scale
        except (TypeError, ValueError):
            continue
        if not math.isfinite(v):
            continue
        times.append(ts_ns)
        vals.append(v)
    if not times:
        return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.float64)
    ordered = bars.sort_unique({
        "time": np.asarray(times, dtype=np.int64),
        "val": np.asarray(vals, dtype=np.float64),
    })
    return ordered["time"], ordered["val"]


class CoinGlassSource(MeteredSource):
    """CoinGlass API v4 paid crypto derivatives supplement & native cross-exchange aggregate source."""

    id = "coinglass"
    default_rpm = 30
    base_url = BASE_URL
    secret_settings = ("apiKey",)
    descriptor = {
        "name": "CoinGlass",
        "sourceIds": ["coinglass"],
        "kinds": ["liquidations", "open_interest", "funding_rate"],
        "assetClasses": ["crypto"],
        "category": "paid",
        "credentials": "required",
        "paid": True,
        "defaultRole": "supplement",
        "supports": ["history", "configure"],
        "settings": [
            {
                "name": "apiKey",
                "label": mark("CoinGlass v4 API key (Hobbyist supports >= 4h)"),
                "type": "string",
                "secret": True,
                "required": True,
            },
            rpm_setting(30),
        ],
    }

    async def describe(self, source_id: str) -> dict:
        scope = {"venues": list(COVERED_VENUES), "marketTypes": ["swap", "future"]}
        rows = [
            row(scope, "liquidations", list(PERIODIC_PERIODS), live="none", granularity="periodic"),
        ]
        return coverage(
            rows,
            concurrency=2,
            rpm=self.rpm,
            plan=mark("Paid API v4 (30 req/min; Hobbyist supports >= 4h)"),
        )

    def note(self, source_id: str, kind: str) -> str | None:
        return t("CoinGlass v4 Hobbyist plan supports >= 4h intervals; finer intervals require Startup or higher.")

    async def _api_get(self, path: str, *, params: dict[str, Any] | None = None) -> Any:
        key = await self.secret(self.id, "apiKey")
        if not key:
            raise MarketError("unauthorized", t("CoinGlass API key is required"), source_id=self.id)
        headers = {"CG-API-KEY": key, "accept": "application/json"}
        status, body, resp_headers = await self.request(
            self.egress.request,
            f"{self.base_url}{path}",
            cost=1,
            headers=headers,
            params=params,
            accept_status=(400, 401, 403, 429),
            timeout=30,
        )
        try:
            payload = json.loads(body) if body else None
        except ValueError:
            payload = None
        return check_coinglass_envelope(payload, http_status=status, headers=resp_headers)

    async def probe(self, source_id: str) -> dict[str, Any]:
        """Probe with a 4h aggregated OI query so even Hobbyist-tier keys pass cleanly."""
        end_ms = now_ns() // MS
        start_ms = max(0, end_ms - 24 * 3600 * 1000)
        data = await self._api_get(
            "/api/futures/open-interest/aggregated-history",
            params={
                "symbol": "BTC",
                "interval": "4h",
                "start_time": str(start_ms),
                "end_time": str(end_ms),
                "limit": "5",
            },
        )
        return {"rows": len(data) if isinstance(data, list) else 0}

    @staticmethod
    def _pair_symbol(instrument: dict[str, Any]) -> str:
        """Map Market instrument to CoinGlass v4 exchange-specific pair symbol (MS-H4)."""
        venue = str(instrument.get("venueId") or "").strip().lower()
        base = str(instrument.get("base") or "").strip().upper()
        quote = str(instrument.get("quote") or "USDT").strip().upper()
        native = str(instrument.get("nativeId") or "").strip()
        if venue == "okx":
            if native and native.upper().endswith("-SWAP"):
                return native[:-5]
            if base and quote:
                return f"{base}-{quote}"
            return native or str(instrument["symbol"]).split(":", 1)[0].replace("/", "-")
        if venue == "gate":
            if native:
                return native
            if base and quote:
                return f"{base}_{quote}"
            return str(instrument["symbol"]).split(":", 1)[0].replace("/", "_")
        if native:
            return native
        return f"{base}{quote}" if base else str(instrument["symbol"]).split(":", 1)[0].replace("/", "")

    async def _api_get_paginated(
        self,
        path: str,
        *,
        base_params: dict[str, str],
        start: int,
        end: int,
        step_ns: int,
        page_limit: int = 1000,
        max_pages: int = 5,
    ) -> list[Any]:
        span = max(step_ns, page_limit * step_ns)
        collected: list[Any] = []
        cur = start
        for _ in range(max_pages):
            if cur >= end:
                break
            stop = min(end, cur + span)
            params = {
                **base_params,
                "start_time": str(max(0, cur // MS)),
                "end_time": str(max(0, stop // MS)),
                "limit": str(page_limit),
            }
            data = await self._api_get(path, params=params)
            if isinstance(data, list) and data:
                collected.extend(data)
            cur = stop
        return collected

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
        if kind != "liquidations":
            raise MarketError("unsupported", t("CoinGlass pair history only provides liquidations"), source_id=self.id)
        if timeframe is None:
            raise MarketError("unsupported", t("CoinGlass only provides periodic liquidations"), source_id=self.id)
        tf = normalize_timeframe(timeframe)
        interval = COINGLASS_INTERVALS.get(tf)
        if interval is None:
            raise MarketError("unsupported", t("CoinGlass does not support {tf}", tf=tf), source_id=self.id)

        venue = str(target.instrument.get("venueId") or "").strip().lower()
        exchange = _VENUE_TO_EXCHANGE_NAME.get(venue)
        if not exchange:
            return History(bars.empty(bars.LIQUIDATION_PERIODIC_COLUMNS), None, "source_has_none")

        step_ns = timeframe_nanoseconds(tf) or DAY_NS
        stop = min(end, start + 1000 * step_ns)
        next_start = stop if stop < end else None
        params = {
            "exchange": exchange,
            "symbol": self._pair_symbol(target.instrument),
            "interval": interval,
            "start_time": str(max(0, start // MS)),
            "end_time": str(max(0, stop // MS)),
            "limit": "1000",
        }
        data = await self._api_get("/api/futures/liquidation/history", params=params)
        cols = bars.window(parse_coinglass_liquidation_rows(data if isinstance(data, list) else []), start, stop)
        if not bars.length(cols):
            return History(cols, next_start, "source_has_none")
        return History(cols, next_start)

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
        """Native CoinGlass v4 cross-exchange aggregated OI, OI-weighted funding, and liquidations."""
        del source_id
        if margin_scope != "all_perp":
            raise MarketError(
                "unsupported",
                t("CoinGlass aggregated history only supports all perpetuals"),
                source_id=self.id,
            )
        tf = normalize_timeframe(timeframe)
        interval = COINGLASS_INTERVALS.get(tf)
        if interval is None:
            raise MarketError("unsupported", t("CoinGlass does not support {tf}", tf=tf), source_id=self.id)
        if metric not in ("open_interest", "liquidations", "funding_rate"):
            raise MarketError("unsupported", t("CoinGlass does not support aggregated {metric}", metric=metric), source_id=self.id)

        coin_sym = coin.strip().upper()
        step_ns = timeframe_nanoseconds(tf) or DAY_NS
        base_params = {
            "symbol": coin_sym,
            "interval": interval,
        }

        if metric == "liquidations":
            data = await self._api_get_paginated(
                "/api/futures/liquidation/aggregated-history",
                base_params={**base_params, "exchange_list": DEFAULT_EXCHANGE_LIST},
                start=start,
                end=end,
                step_ns=step_ns,
            )
            cols = bars.window(parse_coinglass_liquidation_rows(data), start, end)
            times = cols["time"].tolist()
            covered = daily_store.merge_raw_spans([(int(t_v), int(t_v) + step_ns) for t_v in times])
            return {
                "includedVenues": list(COVERED_VENUES),
                "excludedVenues": [],
                "warnings": [],
                "coveredSpans": [time_range(a, b) for a, b in covered],
                "columns": {
                    "time": [str(int(t_v)) for t_v in times],
                    "longUsd": [round(float(v), 2) for v in cols["longUsd"].tolist()],
                    "shortUsd": [round(float(v), 2) for v in cols["shortUsd"].tolist()],
                },
            }

        if metric == "open_interest":
            data = await self._api_get_paginated(
                "/api/futures/open-interest/aggregated-history",
                base_params={**base_params, "unit": "usd"},
                start=start,
                end=end,
                step_ns=step_ns,
            )
            t_arr, v_arr = parse_coinglass_ohlc_close(data, scale=1.0)
            mask = (t_arr >= start) & (t_arr < end)
            t_arr, v_arr = t_arr[mask], v_arr[mask]
            coin_by_ts: dict[int, float] = {}
            try:
                data_coin = await self._api_get_paginated(
                    "/api/futures/open-interest/aggregated-history",
                    base_params={**base_params, "unit": "coin"},
                    start=start,
                    end=end,
                    step_ns=step_ns,
                )
                tc_arr, vc_arr = parse_coinglass_ohlc_close(data_coin, scale=1.0)
                c_mask = (tc_arr >= start) & (tc_arr < end)
                for ts_c, val_c in zip(tc_arr[c_mask].tolist(), vc_arr[c_mask].tolist(), strict=True):
                    coin_by_ts[int(ts_c)] = float(val_c)
            except MarketError:
                coin_by_ts = {}
            times = t_arr.tolist()
            covered = daily_store.merge_raw_spans([(int(t_v), int(t_v) + step_ns) for t_v in times])
            return {
                "includedVenues": list(COVERED_VENUES),
                "excludedVenues": [],
                "warnings": [],
                "coveredSpans": [time_range(a, b) for a, b in covered],
                "columns": {
                    "time": [str(int(t_v)) for t_v in times],
                    "oiUsd": [round(float(v), 2) for v in v_arr.tolist()],
                    "oiCoin": [
                        round(coin_by_ts[int(t_v)], 6) if int(t_v) in coin_by_ts else None
                        for t_v in times
                    ],
                },
            }

        # OI-weighted funding rate (CoinGlass returns percent e.g. 0.01 = 0.01% -> divide by 100 for decimal)
        data = await self._api_get_paginated(
            "/api/futures/funding-rate/oi-weight-history",
            base_params=base_params,
            start=start,
            end=end,
            step_ns=step_ns,
        )
        t_arr, v_arr = parse_coinglass_ohlc_close(data, scale=0.01)
        mask = (t_arr >= start) & (t_arr < end)
        t_arr, v_arr = t_arr[mask], v_arr[mask]
        times = t_arr.tolist()
        covered = daily_store.merge_raw_spans([(int(t_v), int(t_v) + step_ns) for t_v in times])
        return {
            "includedVenues": list(COVERED_VENUES),
            "excludedVenues": [],
            "warnings": [],
            "coveredSpans": [time_range(a, b) for a, b in covered],
            "columns": {
                "time": [str(int(t_v)) for t_v in times],
                "rate8h": [round(float(v), 8) for v in v_arr.tolist()],
            },
        }
