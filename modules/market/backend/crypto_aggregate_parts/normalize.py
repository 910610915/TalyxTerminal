"""Crypto derivative normalization, coin resolution, display labels, remedies, and collision guard."""

from __future__ import annotations

import math
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from talyx_sdk.i18n import t

from ..common import MarketError
from ..sources import crypto_live

# Longest numeric/1M prefixes first so 1000000 strips before 100000 before 10000 before 1000 before 100.
MULTIPLIER_PREFIXES: tuple[tuple[str, float], ...] = (
    ("1000000", 1_000_000.0),
    ("100000", 100_000.0),
    ("10000", 10_000.0),
    ("1000", 1_000.0),
    ("100", 100.0),
    ("1M", 1_000_000.0),
)
DEFAULT_MULTIPLIER_PREFIXES: tuple[str, ...] = tuple(p for p, _ in MULTIPLIER_PREFIXES)
COIN_ALIASES: dict[str, str] = {"XBT": "BTC"}

COLLISION_TOLERANCE = 0.15
COVERAGE_GATE = 0.95
LIQ_24H_COVERAGE_GATE = 0.90
MAX_PAGE_CHARS = 18_000
DEFAULT_LIMIT = 50
INCLUDE_VENUES_MAX_LIMIT = 15

VENUE_PREFERENCE_ORDER: tuple[str, ...] = (
    "binance",
    "okx",
    "bybit",
    "gate",
    "bitget",
    "hyperliquid",
    "htx",
    "kucoin",
    "mexc",
    "kraken",
    "deribit",
)

_COVERAGE_PCT_RE = re.compile(r"^coverage_below_95pct\s*\(([^)]+)\)$")


def _hyperliquid_k_base(raw: str | None) -> str | None:
    """Detect Hyperliquid's lowercase ``k`` 1000x prefix (e.g. ``kPEPE``) without touching ``KAS``/``KAVA``."""
    if not raw or not isinstance(raw, str):
        return None
    head = raw.strip().split("/", 1)[0].split(":", 1)[0].split("-", 1)[0]
    if len(head) >= 2 and head[0] == "k" and head[1].isalpha() and head[1:].isupper():
        return head[1:]
    return None


def strip_multiplier_prefix(
    raw_base: str,
    *,
    venue_id: str | None = None,
    native_id: str | None = None,
) -> str | None:
    """Strip common crypto multiplier prefixes (1000000/100000/10000/1000/100/1M, Hyperliquid ``k``).

    Returns the stripped uppercase coin code (with ``XBT -> BTC`` alias applied), or ``None`` if no
    multiplier prefix was present.
    """
    venue = (venue_id or "").strip().lower()
    if venue == "hyperliquid":
        hl_coin = _hyperliquid_k_base(native_id) or _hyperliquid_k_base(raw_base)
        if hl_coin is not None:
            return COIN_ALIASES.get(hl_coin, hl_coin)
    upper = raw_base.strip().upper()
    for prefix, _scale in MULTIPLIER_PREFIXES:
        if upper.startswith(prefix) and len(upper) > len(prefix) and upper[len(prefix)].isalpha():
            coin = upper[len(prefix):]
            return COIN_ALIASES.get(coin, coin)
    return None


def normalize_coin_and_scale(
    raw_base: str,
    *,
    venue_id: str | None = None,
    native_id: str | None = None,
) -> tuple[str, float]:
    """Return ``(normalized_coin, unit_scale)`` for a crypto contract base/nativeId."""
    venue = (venue_id or "").strip().lower()
    if venue == "hyperliquid":
        hl_coin = _hyperliquid_k_base(native_id) or _hyperliquid_k_base(raw_base)
        if hl_coin is not None:
            return COIN_ALIASES.get(hl_coin, hl_coin), 1000.0
    upper = raw_base.strip().upper()
    for prefix, scale in MULTIPLIER_PREFIXES:
        if upper.startswith(prefix) and len(upper) > len(prefix) and upper[len(prefix)].isalpha():
            coin = upper[len(prefix):]
            return COIN_ALIASES.get(coin, coin), scale
    return COIN_ALIASES.get(upper, upper), 1.0


def normalize_instrument_coin(instrument: dict[str, Any]) -> tuple[str, float]:
    raw_base = str(instrument.get("base") or "").strip()
    if not raw_base:
        sym = str(instrument.get("symbol") or "").strip()
        raw_base = sym.split("/", 1)[0].strip() if "/" in sym else sym
    return normalize_coin_and_scale(
        raw_base,
        venue_id=instrument.get("venueId"),
        native_id=instrument.get("nativeId"),
    )


def resolve_coin_from_request(market, request: dict[str, Any]) -> str:
    """Resolve the normalized crypto coin from ``coin`` or ``instrumentId``.

    When ``instrumentId`` is provided, verifies via Market identity that the instrument is a
    crypto instrument (perpetual/future/spot) and rejects equities/FX/other asset classes with
    ``MarketError("unsupported", ...)`` so consumers like Chart never duplicate coin normalization
    or asset-class guards.
    """
    iid = request.get("instrumentId")
    if isinstance(iid, str) and iid.strip():
        identity = getattr(market, "identity", None)
        rec = identity.record(iid.strip()) if identity is not None else None
        if rec is None:
            raise MarketError("not_found", t("Unknown instrument {id}", id=iid.strip()))
        asset_class = str(rec.get("assetClass") or "").strip().lower()
        market_type = str(rec.get("marketType") or "").strip().lower()
        if asset_class != "crypto" or market_type not in ("swap", "perpetual", "future", "spot"):
            raise MarketError(
                "unsupported",
                t("Cross-exchange derivatives aggregation is only available for crypto instruments"),
            )
        coin, _scale = normalize_instrument_coin(rec)
        if not coin:
            raise MarketError("unsupported", t("Could not determine coin for instrument"))
        return coin
    coin_raw = str(request.get("coin") or "").strip().upper()
    if not coin_raw:
        raise MarketError("invalid_input", t("Specify coin or instrumentId"))
    return COIN_ALIASES.get(coin_raw, coin_raw)


def venue_display_name(market, venue_id: str) -> str:
    """Resolve localized/canonical venue display name strictly inside Market."""
    vid = str(venue_id or "").strip().lower()
    if not vid:
        return ""
    from ..sources.crypto import VENUES as CRYPTO_VENUES

    venue_meta = CRYPTO_VENUES.get(vid)
    if isinstance(venue_meta, dict) and venue_meta.get("name"):
        return str(venue_meta["name"])
    registry = getattr(market, "registry", None) if market is not None else None
    if registry is not None:
        entry = registry.entries.get(vid)
        if entry is not None:
            name = (entry.descriptor or {}).get("name")
            if isinstance(name, str) and name.strip() and name.strip().lower() != "crypto exchanges":
                return name.strip()
    return vid.upper() if len(vid) <= 4 else vid.capitalize()


def source_display_label(market, mode: str, source_id: str) -> str:
    """Human-readable localized source label for ``CryptoAggregateSeriesPage.sourceLabel``."""
    if mode == "local_sum" or source_id == "local_sum":
        return t("Multi-exchange sum")
    return venue_display_name(market, source_id)


def exclusion_reason_label(reason: str) -> str:
    """Translate internal exclusion reason tokens into user-facing localized labels inside Market."""
    raw = str(reason or "").strip()
    m = _COVERAGE_PCT_RE.match(raw)
    if m:
        return t("Coverage below 95% ({pct})", pct=m.group(1))
    if raw == "ticker_collision":
        return t("Price mismatch across exchanges")
    if raw == "ticker_collision_no_reference":
        return t("Price mismatch with no reference price")
    if raw == "primary_contract_unavailable":
        return t("Primary contract history unavailable")
    if raw == "contract_incomplete":
        return t("Incomplete contract history")
    return raw


def format_excluded_venue(market, venue_id: str, reason: str) -> dict[str, str]:
    vid = str(venue_id).strip().lower()
    return {
        "venueId": vid,
        "venueName": venue_display_name(market, vid),
        "reason": str(reason),
        "reasonLabel": exclusion_reason_label(reason),
    }


def metric_display_label(metric: str) -> str:
    if metric == "open_interest":
        return t("open interest")
    if metric == "funding_rate":
        return t("funding rate")
    if metric == "liquidations":
        return t("liquidations")
    return metric


def sources_remedy(*, label: str | None = None, source_id: str | None = None) -> dict[str, Any]:
    """Generic Platform remedy opening Market's Data Sources view (never hardcoded in Chart)."""
    obj_id = f"source:{source_id}" if source_id else "source"
    return {
        "label": label or t("Configure data sources"),
        "action": "platform.panels.open_target",
        "input": {"module": "market", "panelType": "main", "objectId": obj_id},
    }


def oi_usd_and_coin(
    instrument: dict[str, Any],
    *,
    oi_amount: float | None = None,
    oi_value: float | None = None,
    ref_price: float | None = None,
) -> tuple[float | None, float | None]:
    """Convert raw contract OI fields into ``(oi_usd, oi_coin)`` respecting linear and inverse contracts.

    Reuses ``crypto_live.open_interest_values`` so Binance Coin-M inverse contracts compute
    ``oi_usd = amount * contractSize`` and ``oi_coin = openInterestValue`` (never treating BTC as USD).
    """
    base_coin, quote_usd = crypto_live.open_interest_values(
        {"openInterestAmount": oi_amount, "openInterestValue": oi_value},
        instrument,
    )
    px = (
        float(ref_price)
        if (ref_price is not None and math.isfinite(float(ref_price)) and float(ref_price) > 0)
        else None
    )
    usd = quote_usd if (quote_usd is not None and math.isfinite(quote_usd) and quote_usd >= 0) else None
    coin = base_coin if (base_coin is not None and math.isfinite(base_coin) and base_coin >= 0) else None
    if usd is None and coin is not None and px is not None:
        usd = coin * px
    if coin is None and usd is not None and px is not None:
        coin = usd / px
    return usd, coin


def oi_weighted_median(prices: Sequence[float], weights: Sequence[float]) -> float:
    """Compute the OI-weighted median of positive finite prices (equal weights when all weights <= 0)."""
    pairs = [
        (float(p), max(0.0, float(w)) if (w is not None and math.isfinite(float(w))) else 0.0)
        for p, w in zip(prices, weights, strict=True)
        if p is not None and math.isfinite(float(p)) and float(p) > 0
    ]
    if not pairs:
        return float("nan")
    pairs.sort(key=lambda item: item[0])
    total_w = sum(w for _p, w in pairs)
    if total_w <= 0:
        n = len(pairs)
        mid = n // 2
        return pairs[mid][0] if n % 2 == 1 else 0.5 * (pairs[mid - 1][0] + pairs[mid][0])
    half = 0.5 * total_w
    acc = 0.0
    for price, weight in pairs:
        acc += weight
        if acc >= half:
            return price
    return pairs[-1][0]


def resolve_price_collisions(
    coin: str,
    entries: list[dict[str, Any]],
    *,
    coingecko_price: float | None = None,
    tolerance: float = COLLISION_TOLERANCE,
) -> tuple[list[dict[str, Any]], float | None, list[dict[str, Any]]]:
    """Filter ticker-collision outliers across venues for one normalized coin."""
    valid = [
        e for e in entries
        if isinstance(e.get("unitPrice"), (int, float))
        and math.isfinite(float(e["unitPrice"]))
        and float(e["unitPrice"]) > 0
    ]
    if not valid:
        return [], None, []
    if len(valid) == 1:
        return valid, float(valid[0]["unitPrice"]), []

    collisions: list[dict[str, Any]] = []
    if len(valid) >= 3:
        prices = [float(e["unitPrice"]) for e in valid]
        weights = [float(e.get("oiUsd") or 0.0) for e in valid]
        med = oi_weighted_median(prices, weights)
        kept: list[dict[str, Any]] = []
        for e in valid:
            px = float(e["unitPrice"])
            if abs(px - med) / med > tolerance:
                collisions.append({
                    "coin": coin,
                    "venueId": str(e["venueId"]),
                    "unitPrice": px,
                    "refPrice": med,
                    "reason": "ticker_collision",
                })
            else:
                kept.append(e)
        if not kept:
            return [], None, collisions
        ref = oi_weighted_median(
            [float(e["unitPrice"]) for e in kept],
            [float(e.get("oiUsd") or 0.0) for e in kept],
        )
        return kept, ref, collisions

    # Exactly 2 venues
    e0, e1 = valid[0], valid[1]
    p0, p1 = float(e0["unitPrice"]), float(e1["unitPrice"])
    lo_p, hi_p = min(p0, p1), max(p0, p1)
    if (hi_p - lo_p) / lo_p <= tolerance:
        w0 = max(0.0, float(e0.get("oiUsd") or 0.0))
        w1 = max(0.0, float(e1.get("oiUsd") or 0.0))
        ref = (p0 * w0 + p1 * w1) / (w0 + w1) if (w0 + w1) > 0 else 0.5 * (p0 + p1)
        return valid, ref, []

    cg = (
        float(coingecko_price)
        if (coingecko_price is not None and math.isfinite(float(coingecko_price)) and float(coingecko_price) > 0)
        else None
    )
    if cg is None:
        for e in valid:
            collisions.append({
                "coin": coin,
                "venueId": str(e["venueId"]),
                "unitPrice": float(e["unitPrice"]),
                "refPrice": None,
                "reason": "ticker_collision_no_reference",
            })
        return [], None, collisions

    kept = []
    for e in valid:
        px = float(e["unitPrice"])
        if abs(px - cg) / cg <= tolerance:
            kept.append(e)
        else:
            collisions.append({
                "coin": coin,
                "venueId": str(e["venueId"]),
                "unitPrice": px,
                "refPrice": cg,
                "reason": "ticker_collision",
            })
    if not kept:
        return [], None, collisions
    w_sum = sum(max(0.0, float(e.get("oiUsd") or 0.0)) for e in kept)
    if w_sum > 0:
        ref = sum(float(e["unitPrice"]) * max(0.0, float(e.get("oiUsd") or 0.0)) for e in kept) / w_sum
    else:
        ref = float(kept[0]["unitPrice"])
    return kept, ref, collisions


@dataclass
class CollisionHysteresis:
    """30-second live-stream debounce preventing single-venue price wicks from flapping venue inclusion."""

    hold_seconds: float = 30.0
    _outlier_since: dict[tuple[str, str], float] = field(default_factory=dict)

    def should_exclude(self, coin: str, venue_id: str, is_outlier: bool, *, now_mono: float | None = None) -> bool:
        key = (coin, venue_id)
        now_t = time.monotonic() if now_mono is None else now_mono
        if not is_outlier:
            self._outlier_since.pop(key, None)
            return False
        first = self._outlier_since.get(key)
        if first is None:
            self._outlier_since[key] = now_t
            return False
        return (now_t - first) >= self.hold_seconds


def _matches_margin_scope(orientation: str | None, margin_scope: str) -> bool:
    orient = str(orientation or "linear").strip().lower()
    if margin_scope == "linear_only":
        return orient == "linear"
    if margin_scope == "inverse_only":
        return orient == "inverse"
    return orient in ("linear", "inverse", "quanto", "unknown", "")


def _venue_pref_rank(venue_id: str) -> tuple[int, str]:
    v = venue_id.lower()
    try:
        return (VENUE_PREFERENCE_ORDER.index(v), v)
    except ValueError:
        return (len(VENUE_PREFERENCE_ORDER), v)


def _coingecko_spot_prices(market) -> tuple[dict[str, float], dict[str, float]]:
    """Return ``(price_by_coin, mcap_by_coin)`` from CoinGecko's live ``_markets_cache["bySymbol"]``."""
    prices: dict[str, float] = {}
    mcaps: dict[str, float] = {}
    cg_source = None
    board = getattr(market, "board", None)
    if board is not None:
        cg_fn = getattr(board, "_coingecko_source", None)
        if callable(cg_fn):
            cg_source = cg_fn()
    if cg_source is None:
        registry = getattr(market, "registry", None)
        if registry is not None and registry.enabled("coingecko"):
            entry = registry.entries.get("coingecko")
            if entry is not None:
                cg_source = entry.source
    markets_cache = getattr(cg_source, "_markets_cache", None) if cg_source is not None else None
    if isinstance(markets_cache, dict):
        by_sym = markets_cache.get("bySymbol") or {}
        if isinstance(by_sym, dict):
            for sym, rec in by_sym.items():
                if not isinstance(rec, dict):
                    continue
                code = str(sym).strip().upper()
                code = COIN_ALIASES.get(code, code)
                px = rec.get("price") if rec.get("price") is not None else rec.get("current_price")
                mc = rec.get("marketCap") if rec.get("marketCap") is not None else rec.get("market_cap")
                if px is not None:
                    try:
                        val = float(px)
                        if math.isfinite(val) and val > 0:
                            prices[code] = val
                    except (TypeError, ValueError):
                        pass
                if mc is not None:
                    try:
                        val = float(mc)
                        if math.isfinite(val) and val > 0:
                            mcaps[code] = val
                    except (TypeError, ValueError):
                        pass
    return prices, mcaps
