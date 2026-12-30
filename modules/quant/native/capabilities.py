"""Stratified capability registry separating Market asset/data capabilities from Quant workbench capabilities.

Layer 1 (Asset / Data): derives structural facts from Market instrument metadata and terms
(market classification, tradable mechanics, corporate actions, volume semantics, cost components,
available formula fields).

Layer 2 (Workbench): applies workbench-specific admission rules on top of Layer 1:
- ``freeze``: accepts any valid Market instrument with bar history.
- ``signal`` / ``allocation`` / ``notebook``: accepts return-research assets including TW equities,
  indices/rates, Yahoo ``=X``/``=F``, Dukascopy FX, crypto, tokenized equities, and MT5 CFDs.
- ``strategy``: allows CN/HK/US/TW equities & ETFs, crypto spot & linear perpetuals, exchange
  tokenized equities (spot/linear perp), the 13 Dukascopy FX/precious-metal symbols, and MT5 CFDs;
  explicitly rejects indices/rates, Yahoo ``=F``/``=X``, crypto inverse/delivery/options, and
  unknown equity markets (never silently falls back to US).
"""
from __future__ import annotations

import ast
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from vocabulary.identity import timeframe_ms

from .i18n import t

# Exact 13 Dukascopy public spot FX & precious-metal canonical symbols in Market.
DUKASCOPY_FX_CODES: frozenset[str] = frozenset({
    "XAUUSD",
    "XAGUSD",
    "EURUSD",
    "USDJPY",
    "GBPUSD",
    "AUDUSD",
    "USDCAD",
    "USDCHF",
    "NZDUSD",
    "EURGBP",
    "EURJPY",
    "GBPJPY",
    "USDCNH",
})

CN_VENUES: frozenset[str] = frozenset({"XSHG", "XSHE", "BJSE", "SSE", "SZSE", "CN", "CN_A"})
HK_VENUES: frozenset[str] = frozenset({"XHKG", "HKEX", "HK"})
US_VENUES: frozenset[str] = frozenset({"XNYS", "XNAS", "ARCX", "BATS", "IEXG", "XASE", "NYSE", "NASDAQ", "AMEX", "US"})
TW_VENUES: frozenset[str] = frozenset({"XTAI", "ROCO", "TWSE", "TPEX", "TW"})

EQUITY_ASSET_CLASSES: frozenset[str] = frozenset({"equity", "stock", "etf", "fund"})
INDEX_RATE_CLASSES: frozenset[str] = frozenset({"index", "rate", "rates"})
FX_METAL_CLASSES: frozenset[str] = frozenset({"fx", "forex", "metal", "precious_metal"})
CRYPTO_VENUES: frozenset[str] = frozenset({
    "BINANCE", "OKX", "BYBIT", "COINBASE", "KRAKEN", "BITGET", "GATE",
    "HUOBI", "HTX", "KUCOIN", "DERIBIT", "MEXC", "HYPERLIQUID", "BITFINEX", "CRYPTO",
})
MARK_INDEX_SUPPORTED_VENUES: frozenset[str] = frozenset({
    "BINANCE", "OKX", "BYBIT", "BITGET", "GATE", "HTX", "KUCOIN", "MEXC",
})
NATIVE_PREMIUM_VENUES: frozenset[str] = frozenset({"BINANCE"})

# Currency-aware default initial capital for margin/FX/crypto/CFD accounts.
CURRENCY_DEFAULT_CAPITAL: dict[str, float] = {
    "JPY": 1_000_000.0,
    "KRW": 10_000_000.0,
    "CNY": 100_000.0,
    "CNH": 100_000.0,
    "HKD": 100_000.0,
    "TWD": 1_000_000.0,
    "BTC": 1.0,
    "XBT": 1.0,
    "ETH": 10.0,
    "USD": 10_000.0,
    "USDT": 10_000.0,
    "USDC": 10_000.0,
    "BUSD": 10_000.0,
    "EUR": 10_000.0,
    "GBP": 10_000.0,
    "CHF": 10_000.0,
    "CAD": 10_000.0,
    "AUD": 10_000.0,
    "NZD": 10_000.0,
    "SGD": 10_000.0,
}

# Equity markets default to sensible local-currency initial capital.
EQUITY_DEFAULT_CAPITAL: dict[str, float] = {
    "CN": 100_000.0,
    "HK": 100_000.0,
    "US": 100_000.0,
    "TW": 5_000_000.0,
}

_EQUITY_LOCAL_CURRENCIES: dict[str, tuple[str, ...]] = {
    "CN": ("", "CNY", "CNH"),
    "HK": ("", "HKD"),
    "US": ("", "USD"),
    "TW": ("", "TWD"),
}


def default_capital_for(market: str, currency: str | None) -> float:
    """Return a sensible currency-aware default initial capital for a market + currency."""
    mkt = str(market or "").strip().upper()
    ccy = str(currency or "").strip().upper()
    if mkt in EQUITY_DEFAULT_CAPITAL and ccy in _EQUITY_LOCAL_CURRENCIES.get(mkt, ("",)):
        return EQUITY_DEFAULT_CAPITAL[mkt]
    if ccy in CURRENCY_DEFAULT_CAPITAL:
        return CURRENCY_DEFAULT_CAPITAL[ccy]
    if mkt in EQUITY_DEFAULT_CAPITAL:
        return EQUITY_DEFAULT_CAPITAL[mkt]
    return 10_000.0


def _raw_symbol_code(record: Mapping[str, Any]) -> str:
    raw = str(record.get("symbol") or record.get("displaySymbol") or "").strip()
    if ":" in raw:
        raw = raw.split(":", 1)[1]
    return raw


def _normalized_fx_pair(symbol: str) -> str:
    core = symbol.split(":")[-1].strip().upper()
    if core.endswith("=X"):
        core = core[:-2]
    return core.replace("/", "").replace("_", "").replace("-", "")


def _infer_currency(record: Mapping[str, Any], market: str, terms: Mapping[str, Any] | None = None) -> str:
    if terms and isinstance(terms.get("cfd"), Mapping):
        cfd = terms["cfd"]
        for key in ("currencyProfit", "currencyMargin", "currencyBase"):
            val = str(cfd.get(key) or "").strip().upper()
            if val:
                return val
    for key in ("settle", "currency", "quote"):
        val = str(record.get(key) or "").strip().upper()
        if val:
            return val
    if market == "CN":
        return "CNY"
    if market == "HK":
        return "HKD"
    if market == "TW":
        return "TWD"
    if market == "FX":
        pair = _normalized_fx_pair(_raw_symbol_code(record))
        if len(pair) == 6:
            return pair[-3:]
    if market in ("CRYPTO_SPOT", "CRYPTO_PERP"):
        return "USDT"
    return "USD"


@dataclass(frozen=True)
class AssetCapability:
    """Layer 1: structural market & data capability derived from Market metadata."""

    market: str
    asset_class: str
    market_type: str
    venue_id: str
    symbol: str
    currency: str
    is_mt5_cfd: bool = False
    is_dukascopy_fx: bool = False
    is_yahoo_fx: bool = False
    is_yahoo_future: bool = False
    is_tokenized_equity: bool = False
    has_corporate_actions: bool = False
    has_real_volume: bool = True
    has_funding_rate: bool = False
    has_overnight_swap: bool = False
    has_stamp_duty: bool = False
    has_t_plus_one: bool = False
    has_borrow_fee: bool = False
    has_industry_shares: bool = False
    has_contract_multiplier: bool = False
    available_formula_fields: tuple[str, ...] = ("open", "high", "low", "close")

    def to_dict(self) -> dict[str, Any]:
        return {
            "market": self.market,
            "assetClass": self.asset_class,
            "marketType": self.market_type,
            "venueId": self.venue_id,
            "symbol": self.symbol,
            "currency": self.currency,
            "isMt5Cfd": self.is_mt5_cfd,
            "isDukascopyFx": self.is_dukascopy_fx,
            "isYahooFx": self.is_yahoo_fx,
            "isYahooFuture": self.is_yahoo_future,
            "isTokenizedEquity": self.is_tokenized_equity,
            "hasCorporateActions": self.has_corporate_actions,
            "hasRealVolume": self.has_real_volume,
            "hasFundingRate": self.has_funding_rate,
            "hasOvernightSwap": self.has_overnight_swap,
            "hasStampDuty": self.has_stamp_duty,
            "hasTPlusOne": self.has_t_plus_one,
            "hasBorrowFee": self.has_borrow_fee,
            "hasIndustryShares": self.has_industry_shares,
            "hasContractMultiplier": self.has_contract_multiplier,
            "availableFormulaFields": list(self.available_formula_fields),
        }


@dataclass(frozen=True)
class AdmissionDecision:
    """Layer 2: workbench admission verdict with honest human-readable explanation."""

    allowed: bool
    workbench: str
    capability: AssetCapability
    reason: str | None = None
    code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "workbench": self.workbench,
            "market": self.capability.market,
            "reason": self.reason,
            "code": self.code,
            "capability": self.capability.to_dict(),
        }


_PERP_SETTLE_SUFFIXES: tuple[str, ...] = (":USDT", ":USD", ":USDC", ":BUSD", ":BTC", ":ETH")
_PERP_MARKERS: tuple[str, ...] = ("-SWAP", "_SWAP", "-PERP", "_PERP", ".PERP")


def _looks_like_perpetual_symbol(symbol_upper: str) -> bool:
    """Detect perpetual swap contract symbols (already stripped of any venue prefix)."""
    if not symbol_upper:
        return False
    if "/" in symbol_upper and symbol_upper.endswith(_PERP_SETTLE_SUFFIXES):
        return True
    if any(marker in symbol_upper for marker in _PERP_MARKERS):
        return True
    return (symbol_upper.endswith("SWAP") or symbol_upper.endswith("PERP")) and any(
        ch in symbol_upper for ch in ("-", "_", ":")
    )


def classify_instrument(
    record: Mapping[str, Any],
    *,
    terms: Mapping[str, Any] | None = None,
) -> AssetCapability:
    """Classify a Market instrument into Layer 1 structural capabilities without silent fallbacks."""
    raw_full = str(record.get("symbol") or record.get("column") or record.get("displaySymbol") or "").strip()
    venue_raw = str(record.get("venueId") or record.get("venue") or record.get("exchange") or record.get("market") or "").strip()
    has_venue_prefix = False
    if ":" in raw_full:
        prefix = raw_full.split(":", 1)[0].strip()
        if prefix and "/" not in prefix:
            has_venue_prefix = True
            if not venue_raw:
                venue_raw = prefix
    venue = venue_raw.upper()
    asset_class = str(record.get("assetClass") or "").strip().lower()
    market_type = str(record.get("marketType") or "").strip().lower()
    symbol = raw_full.split(":", 1)[1] if has_venue_prefix else raw_full
    symbol_upper = symbol.upper()
    source = str(record.get("source") or "").strip().lower()

    is_mt5 = venue.startswith("MT5") or raw_full.upper().startswith("MT5:") or market_type == "cfd" or bool(terms and terms.get("cfd"))
    is_tokenized = asset_class == "tokenized_equity"
    is_yahoo_future = symbol_upper.endswith("=F")
    is_yahoo_fx = symbol_upper.endswith("=X")
    is_index_or_rate = (
        asset_class in INDEX_RATE_CLASSES
        or market_type == "index"
        or (symbol_upper.startswith("^") and not is_mt5)
    )

    if is_mt5:
        market = "MT5_CFD"
        ccy = _infer_currency(record, market, terms)
        return AssetCapability(
            market=market,
            asset_class=asset_class or "cfd",
            market_type="cfd",
            venue_id=venue_raw,
            symbol=symbol,
            currency=ccy,
            is_mt5_cfd=True,
            has_corporate_actions=False,
            has_real_volume=False,
            has_overnight_swap=True,
            has_contract_multiplier=True,
            available_formula_fields=("open", "high", "low", "close", "volume"),
        )

    if is_index_or_rate:
        market = "INDEX"
        ccy = _infer_currency(record, market, terms)
        return AssetCapability(
            market=market,
            asset_class=asset_class or "index",
            market_type=market_type or "index",
            venue_id=venue_raw,
            symbol=symbol,
            currency=ccy,
            has_corporate_actions=False,
            has_real_volume=False,
            available_formula_fields=("open", "high", "low", "close"),
        )

    if is_yahoo_future or market_type == "future":
        market = "FUTURE"
        ccy = _infer_currency(record, market, terms)
        return AssetCapability(
            market=market,
            asset_class=asset_class or "commodity",
            market_type="future",
            venue_id=venue_raw,
            symbol=symbol,
            currency=ccy,
            is_yahoo_future=is_yahoo_future,
            has_corporate_actions=False,
            has_real_volume=True,
            available_formula_fields=("open", "high", "low", "close", "volume"),
        )

    if market_type == "option":
        market = "OPTION"
        ccy = _infer_currency(record, market, terms)
        return AssetCapability(
            market=market,
            asset_class=asset_class or "option",
            market_type="option",
            venue_id=venue_raw,
            symbol=symbol,
            currency=ccy,
            has_corporate_actions=False,
            has_real_volume=True,
            available_formula_fields=("open", "high", "low", "close", "volume"),
        )

    # Crypto & exchange tokenized equities (spot / perpetual swap)
    is_perp_symbol = (not market_type or market_type in ("swap", "perpetual", "perp")) and _looks_like_perpetual_symbol(symbol_upper)
    if asset_class in ("crypto", "crypto_perp", "tokenized_equity") or venue in CRYPTO_VENUES or is_perp_symbol:
        if market_type in ("swap", "perpetual", "perp") or asset_class == "crypto_perp" or is_perp_symbol:
            market = "CRYPTO_PERP"
            ccy = _infer_currency(record, market, terms)
            return AssetCapability(
                market=market,
                asset_class="crypto" if asset_class in ("", "crypto_perp") else asset_class,
                market_type="swap",
                venue_id=venue_raw,
                symbol=symbol,
                currency=ccy,
                is_tokenized_equity=is_tokenized,
                has_corporate_actions=False,
                has_real_volume=True,
                has_funding_rate=True,
                has_contract_multiplier=True,
                available_formula_fields=("open", "high", "low", "close", "volume", "turnover", "vwap"),
            )
        market = "CRYPTO_SPOT"
        ccy = _infer_currency(record, market, terms)
        return AssetCapability(
            market=market,
            asset_class=asset_class or "crypto",
            market_type=market_type or "spot",
            venue_id=venue_raw,
            symbol=symbol,
            currency=ccy,
            is_tokenized_equity=is_tokenized,
            has_corporate_actions=False,
            has_real_volume=True,
            available_formula_fields=("open", "high", "low", "close", "volume", "turnover", "vwap"),
        )

    # FX & Precious Metals (distinguish the 13 Dukascopy built-ins from Yahoo =X / other FX)
    if asset_class in FX_METAL_CLASSES or venue == "FX" or is_yahoo_fx:
        pair = _normalized_fx_pair(symbol)
        is_dukascopy = (
            not is_yahoo_fx
            and source != "yfinance"
            and (
                bool(terms and isinstance(terms.get("fx"), Mapping))
                or (
                    pair in DUKASCOPY_FX_CODES
                    and (venue in ("", "FX", "DUKASCOPY") or asset_class in FX_METAL_CLASSES)
                )
            )
        )
        market = "FX"
        ccy = _infer_currency(record, market, terms)
        return AssetCapability(
            market=market,
            asset_class=asset_class or ("precious_metal" if pair in ("XAUUSD", "XAGUSD") else "fx"),
            market_type=market_type or "spot",
            venue_id=venue_raw,
            symbol=symbol,
            currency=ccy,
            is_dukascopy_fx=is_dukascopy,
            is_yahoo_fx=is_yahoo_fx or (not is_dukascopy),
            has_corporate_actions=False,
            has_real_volume=False,
            has_overnight_swap=False,
            available_formula_fields=("open", "high", "low", "close"),
        )

    stock_terms = terms.get("stock") if (terms and isinstance(terms.get("stock"), Mapping)) else None

    # Equities & ETFs/Funds by explicit venue or suffix — NEVER silently fallback unknown equities to US!
    if venue in CN_VENUES or symbol_upper.endswith((".SH", ".SS", ".SZ", ".BJ")):
        market = "CN"
        ccy = _infer_currency(record, market, terms)
        settlement = stock_terms.get("settlement") if isinstance(stock_terms, Mapping) else None
        has_t1 = (
            int(settlement["sellAfterTradingDays"]) > 0
            if isinstance(settlement, Mapping) and settlement.get("sellAfterTradingDays") is not None
            else True
        )
        has_duty = bool(stock_terms.get("taxes")) if isinstance(stock_terms, Mapping) else True
        return AssetCapability(
            market=market,
            asset_class=asset_class or "equity",
            market_type=market_type or "spot",
            venue_id=venue_raw,
            symbol=symbol,
            currency=ccy,
            has_corporate_actions=True,
            has_real_volume=True,
            has_stamp_duty=has_duty,
            has_t_plus_one=has_t1,
            has_borrow_fee=True,
            has_industry_shares=True,
            available_formula_fields=("open", "high", "low", "close", "volume", "turnover", "vwap", "shares", "size", "industry"),
        )

    if venue in HK_VENUES or symbol_upper.endswith(".HK"):
        market = "HK"
        ccy = _infer_currency(record, market, terms)
        settlement = stock_terms.get("settlement") if isinstance(stock_terms, Mapping) else None
        has_t1 = (
            int(settlement["sellAfterTradingDays"]) > 0
            if isinstance(settlement, Mapping) and settlement.get("sellAfterTradingDays") is not None
            else False
        )
        has_duty = bool(stock_terms.get("taxes")) if isinstance(stock_terms, Mapping) else True
        return AssetCapability(
            market=market,
            asset_class=asset_class or "equity",
            market_type=market_type or "spot",
            venue_id=venue_raw,
            symbol=symbol,
            currency=ccy,
            has_corporate_actions=True,
            has_real_volume=True,
            has_stamp_duty=has_duty,
            has_t_plus_one=has_t1,
            has_borrow_fee=True,
            has_industry_shares=True,
            available_formula_fields=("open", "high", "low", "close", "volume", "turnover", "vwap", "shares", "size", "industry"),
        )

    if venue in TW_VENUES or symbol_upper.endswith((".TW", ".TWO")):
        market = "TW"
        ccy = _infer_currency(record, market, terms)
        settlement = stock_terms.get("settlement") if isinstance(stock_terms, Mapping) else None
        has_t1 = (
            int(settlement["sellAfterTradingDays"]) > 0
            if isinstance(settlement, Mapping) and settlement.get("sellAfterTradingDays") is not None
            else False
        )
        has_duty = bool(stock_terms.get("taxes")) if isinstance(stock_terms, Mapping) else True
        return AssetCapability(
            market=market,
            asset_class=asset_class or "equity",
            market_type=market_type or "spot",
            venue_id=venue_raw,
            symbol=symbol,
            currency=ccy,
            has_corporate_actions=True,
            has_real_volume=True,
            has_stamp_duty=has_duty,
            has_t_plus_one=has_t1,
            has_borrow_fee=True,
            has_industry_shares=True,
            available_formula_fields=("open", "high", "low", "close", "volume", "turnover", "vwap", "shares", "size", "industry"),
        )

    if venue in US_VENUES or (
        venue == ""
        and asset_class in EQUITY_ASSET_CLASSES
        and str(record.get("currency") or "").strip().upper() in ("", "USD")
        and str(record.get("calendarId") or "").strip().upper() in ("", "XNYS", "XNAS", "NYSE", "NASDAQ", "US")
    ):
        market = "US"
        ccy = _infer_currency(record, market, terms)
        return AssetCapability(
            market=market,
            asset_class=asset_class or "equity",
            market_type=market_type or "spot",
            venue_id=venue_raw,
            symbol=symbol,
            currency=ccy,
            has_corporate_actions=True,
            has_real_volume=True,
            has_borrow_fee=True,
            has_industry_shares=True,
            available_formula_fields=("open", "high", "low", "close", "volume", "turnover", "vwap", "shares", "size", "industry"),
        )

    market = "OTHER"
    ccy = _infer_currency(record, market, terms)
    return AssetCapability(
        market=market,
        asset_class=asset_class or "other",
        market_type=market_type or "spot",
        venue_id=venue_raw,
        symbol=symbol,
        currency=ccy,
        has_corporate_actions=bool(record.get("adjustmentEligible")),
        has_real_volume=asset_class not in INDEX_RATE_CLASSES and asset_class not in FX_METAL_CLASSES,
        has_industry_shares=asset_class in EQUITY_ASSET_CLASSES,
        available_formula_fields=(
            ("open", "high", "low", "close", "volume", "turnover", "vwap", "shares", "size", "industry")
            if asset_class in EQUITY_ASSET_CLASSES
            else ("open", "high", "low", "close", "volume")
        ),
    )


def workbench_admission(
    record: Mapping[str, Any],
    workbench: str = "strategy",
    *,
    terms: Mapping[str, Any] | None = None,
) -> AdmissionDecision:
    """Evaluate Layer 2 admission for an instrument under a specific Quant workbench."""
    wb = str(workbench or "strategy").strip().lower()
    cap = classify_instrument(record, terms=terms)
    label = str(record.get("displaySymbol") or record.get("symbol") or record.get("instrumentId") or "instrument")

    if wb in ("freeze", "signal", "allocation", "notebook"):
        if cap.market == "OPTION":
            return AdmissionDecision(
                allowed=False,
                workbench=wb,
                capability=cap,
                code="unsupported_option",
                reason=t(
                    "{symbol}: option contracts are not supported in Quant research.",
                    symbol=label,
                ),
            )
        return AdmissionDecision(allowed=True, workbench=wb, capability=cap)

    if wb == "strategy":
        if cap.market in ("CN", "HK", "US", "TW"):
            return AdmissionDecision(allowed=True, workbench=wb, capability=cap)

        if cap.market == "MT5_CFD":
            return AdmissionDecision(allowed=True, workbench=wb, capability=cap)

        if cap.market == "CRYPTO_SPOT":
            return AdmissionDecision(allowed=True, workbench=wb, capability=cap)

        if cap.market == "CRYPTO_PERP":
            orientation = str(record.get("contractOrientation") or "").strip().lower()
            settle = str(record.get("settle") or "").strip().upper()
            quote = str(record.get("quote") or "").strip().upper()
            expiry = record.get("expiry")
            if expiry is not None:
                return AdmissionDecision(
                    allowed=False,
                    workbench=wb,
                    capability=cap,
                    code="unsupported_delivery_contract",
                    reason=t(
                        "{symbol}: delivery futures contracts are not supported in Strategy backtests; only linear perpetual swaps are supported.",
                        symbol=label,
                    ),
                )
            if orientation == "inverse" or (orientation and orientation != "linear"):
                return AdmissionDecision(
                    allowed=False,
                    workbench=wb,
                    capability=cap,
                    code="unsupported_inverse_contract",
                    reason=t(
                        "{symbol}: only linear perpetual swaps (coin/USDT-margined linear contracts) are supported in Strategy backtests; inverse contracts are not supported.",
                        symbol=label,
                    ),
                )
            if settle and quote and settle != quote:
                return AdmissionDecision(
                    allowed=False,
                    workbench=wb,
                    capability=cap,
                    code="unsupported_quanto_contract",
                    reason=t(
                        "{symbol}: settlement currency ({settle}) differs from quote currency ({quote}); only linear quote-settled perpetuals are supported in Strategy.",
                        symbol=label,
                        settle=settle,
                        quote=quote,
                    ),
                )
            return AdmissionDecision(allowed=True, workbench=wb, capability=cap)

        if cap.market == "FX":
            if cap.is_dukascopy_fx:
                return AdmissionDecision(allowed=True, workbench=wb, capability=cap)
            pair = _normalized_fx_pair(cap.symbol)
            if pair in DUKASCOPY_FX_CODES:
                return AdmissionDecision(
                    allowed=False,
                    workbench=wb,
                    capability=cap,
                    code="unsupported_yahoo_fx",
                    reason=t(
                        "{symbol}: Yahoo Finance FX (=X) is only supported for Signal/Allocation/Notebook return research. Use Dukascopy FX:{pair} or an MT5 CFD symbol for Strategy backtests.",
                        symbol=label,
                        pair=pair,
                    ),
                )
            return AdmissionDecision(
                allowed=False,
                workbench=wb,
                capability=cap,
                code="unsupported_fx_pair",
                reason=t(
                    "{symbol}: Strategy backtests support only the 13 Dukascopy FX/precious-metal pairs or MT5 CFDs; other FX symbols can be used in Signal, Allocation, or Notebook.",
                    symbol=label,
                ),
            )

        if cap.market == "INDEX":
            return AdmissionDecision(
                allowed=False,
                workbench=wb,
                capability=cap,
                code="index_not_tradable",
                reason=t(
                    "{symbol}: market indices and benchmark rates cannot be traded directly in Strategy backtests. Use Signal, Allocation, or Notebook for return research, or pick a tradable ETF/CFD.",
                    symbol=label,
                ),
            )

        if cap.market == "FUTURE":
            return AdmissionDecision(
                allowed=False,
                workbench=wb,
                capability=cap,
                code="unsupported_future",
                reason=t(
                    "{symbol}: continuous or delivery futures contracts are not supported in Strategy backtests. Use Signal, Allocation, or Notebook for return research, or trade an MT5 CFD or crypto linear perpetual.",
                    symbol=label,
                ),
            )

        if cap.market == "OPTION":
            return AdmissionDecision(
                allowed=False,
                workbench=wb,
                capability=cap,
                code="unsupported_option",
                reason=t(
                    "{symbol}: option contracts are not supported in Strategy backtests.",
                    symbol=label,
                ),
            )

        return AdmissionDecision(
            allowed=False,
            workbench=wb,
            capability=cap,
            code="unsupported_market",
            reason=t(
                "{symbol}: market/venue '{venue}' is not supported for Strategy execution accounting. Supported Strategy markets: CN/HK/US/TW equities & ETFs, crypto spot & linear perpetuals, exchange tokenized equities, 13 Dukascopy FX/metals, and MT5 CFDs.",
                symbol=label,
                venue=cap.venue_id or cap.asset_class or "unknown",
            ),
        )

    raise ValueError(f"Unknown Quant workbench '{workbench}'")


# ── Cross-market parameter ownership & pruning ────────────────────────────────

ALL_STRATEGY_TIMEFRAMES: tuple[str, ...] = (
    "1s", "5s", "10s", "15s", "30s",
    "1m", "2m", "5m", "10m", "15m", "20m", "30m",
    "1h", "4h", "6h", "8h", "12h", "1d",
)
SUB_MINUTE_TIMEFRAMES: frozenset[str] = frozenset({"1s", "5s", "10s", "15s", "30s"})
STANDARD_BAR_TIMEFRAMES: frozenset[str] = frozenset(
    tf for tf in ALL_STRATEGY_TIMEFRAMES if tf not in SUB_MINUTE_TIMEFRAMES
)

POSITION_MODES_BY_MARKET: dict[str, tuple[str, ...]] = {
    "CN": ("net",),
    "US": ("net",),
    "HK": ("net",),
    "TW": ("net",),
    "CRYPTO_SPOT": ("net",),
    "FX": ("net",),
    "CRYPTO_PERP": ("net", "dual_side"),
    "MT5_CFD": ("net", "ticket"),
}


def allowed_position_modes_for_markets(markets: Iterable[str]) -> list[str]:
    """Intersection of allowed positionModes across participating markets (always includes 'net')."""
    mkt_list = [str(m or "").upper() for m in markets if m]
    if not mkt_list:
        return ["net"]
    sets = [set(POSITION_MODES_BY_MARKET.get(m, ("net",))) for m in mkt_list]
    common = set.intersection(*sets) if sets else {"net"}
    ordered = [mode for mode in ("net", "dual_side", "ticket") if mode in common]
    return ordered or ["net"]


def strategy_admission_rules() -> dict[str, Any]:
    """Export canonical Strategy admission metadata so frontend shares one single source of truth."""
    return {
        "strategy": {
            "markets": list(POSITION_MODES_BY_MARKET.keys()),
            "usVenues": sorted(US_VENUES),
            "cnVenues": sorted(CN_VENUES),
            "hkVenues": sorted(HK_VENUES),
            "twVenues": sorted(TW_VENUES),
            "cryptoVenues": sorted(CRYPTO_VENUES),
            "dukascopyFxCodes": sorted(DUKASCOPY_FX_CODES),
            "equityAssetClasses": sorted(EQUITY_ASSET_CLASSES),
            "fxMetalAssetClasses": sorted(FX_METAL_CLASSES),
            "blockedAssetClasses": sorted(INDEX_RATE_CLASSES),
        }
    }


_COST_KEYS_BY_MARKET: dict[str, set[str]] = {
    "CN": {"commissionBps", "halfSpreadBps", "slippageBps", "impact", "volumeCapPct", "borrowPct", "marginInterestPct"},
    "HK": {"commissionBps", "halfSpreadBps", "slippageBps", "impact", "volumeCapPct", "borrowPct", "marginInterestPct"},
    "US": {"commissionBps", "halfSpreadBps", "slippageBps", "impact", "volumeCapPct", "borrowPct", "marginInterestPct"},
    "TW": {"commissionBps", "halfSpreadBps", "slippageBps", "impact", "volumeCapPct", "borrowPct", "marginInterestPct"},
    "CRYPTO_SPOT": {"feePct", "makerPct", "halfSpreadBps", "slippageBps", "impact", "volumeCapPct", "marginInterestPct"},
    "CRYPTO_PERP": {"feePct", "makerPct", "halfSpreadBps", "slippageBps", "impact", "volumeCapPct", "funding"},
    "FX": {"commissionBps", "halfSpreadAbs", "halfSpreadBps", "slippageBps", "impact", "volumeCapPct"},
    "MT5_CFD": {"commissionPerLot", "commissionBps", "halfSpreadAbs", "halfSpreadBps", "slippageBps", "impact", "volumeCapPct", "swap"},
}

_EXCHANGE_KEYS_BY_MARKET: dict[str, set[str]] = {
    "CN": {"leverage", "liquidation", "maintenancePct", "shortMaintenancePct"},
    "HK": {"leverage", "liquidation", "maintenancePct", "shortMaintenancePct"},
    "US": {"leverage", "liquidation", "maintenancePct", "shortMaintenancePct"},
    "TW": {"leverage", "liquidation", "maintenancePct", "shortMaintenancePct"},
    "CRYPTO_SPOT": {"leverage", "liquidation", "maintenancePct"},
    "CRYPTO_PERP": {"leverage", "liquidation", "maintenancePct", "stopTrigger"},
    "FX": {"leverage", "liquidation", "maintenancePct"},
    "MT5_CFD": {"leverage", "liquidation", "maintenancePct"},
}


def allowed_run_keys_for_markets(markets: Iterable[str]) -> dict[str, set[str]]:
    """Return allowed nested keys under ``run.costs`` and ``run.exchange`` for a set of markets."""
    cost_keys: set[str] = set()
    exchange_keys: set[str] = set()
    for m in markets:
        mu = str(m or "").upper()
        cost_keys.update(_COST_KEYS_BY_MARKET.get(mu, set()))
        exchange_keys.update(_EXCHANGE_KEYS_BY_MARKET.get(mu, set()))
    return {"costs": cost_keys, "exchange": exchange_keys}


def _safe_tf_ms(tf: str | None) -> int | None:
    if not tf or not isinstance(tf, str):
        return None
    try:
        ms = timeframe_ms(tf.strip(), approximate_calendar=True)
        return int(ms) if ms and ms > 0 else None
    except ValueError:
        return None


def _pop_keys(out: dict[str, Any], removed: list[str], keys: Iterable[str]) -> None:
    for key in keys:
        if key in out:
            out.pop(key, None)
            removed.append(key)


def _prune_market_run_fields(
    out: dict[str, Any],
    removed: list[str],
    mkt_set: set[str],
    *,
    drop_empty_sections: bool = False,
) -> None:
    allowed = allowed_run_keys_for_markets(mkt_set)
    for section in ("costs", "exchange"):
        raw_sec = out.get(section)
        valid_keys = allowed[section]
        if not isinstance(raw_sec, Mapping) or not valid_keys:
            continue
        cleaned = {k: v for k, v in raw_sec.items() if k in valid_keys}
        removed.extend(f"{section}.{k}" for k in raw_sec if k not in valid_keys)
        if cleaned or not drop_empty_sections:
            out[section] = cleaned
        else:
            out.pop(section, None)
    allowed_pm = allowed_position_modes_for_markets(mkt_set)
    if out.get("positionMode") is not None and out["positionMode"] not in allowed_pm:
        out["positionMode"] = allowed_pm[0]
        removed.append("positionMode")
    if out.get("positionMode", "net") == "net":
        _pop_keys(out, removed, ("hedgedMarginMode",))


def _prune_magnifier_fields(
    out: dict[str, Any],
    removed: list[str],
    allowed_magnifier_timeframes: Iterable[str] | None,
    primary_timeframe: str | None,
) -> None:
    primary_ms = _safe_tf_ms(primary_timeframe)
    if out.get("intrabar") != "magnifier" and "magnifierTimeframe" not in out:
        return
    if allowed_magnifier_timeframes is not None:
        allowed_mag = [
            str(tf) for tf in allowed_magnifier_timeframes
            if (ms := _safe_tf_ms(str(tf))) is not None and (primary_ms is None or ms < primary_ms)
        ]
        if not allowed_mag:
            _pop_keys(out, removed, ("magnifierTimeframe",))
            if out.get("intrabar") == "magnifier":
                _pop_keys(out, removed, ("intrabar",))
        elif out.get("magnifierTimeframe") is not None and str(out["magnifierTimeframe"]) not in set(allowed_mag):
            _pop_keys(out, removed, ("magnifierTimeframe",))
        return
    if primary_ms is None:
        return
    if primary_ms <= 1_000:
        _pop_keys(out, removed, ("magnifierTimeframe",))
        if out.get("intrabar") == "magnifier":
            _pop_keys(out, removed, ("intrabar",))
    elif out.get("magnifierTimeframe") is not None:
        mag_ms = _safe_tf_ms(str(out["magnifierTimeframe"]))
        if mag_ms is None or mag_ms >= primary_ms:
            _pop_keys(out, removed, ("magnifierTimeframe",))


def prune_run_settings_for_markets(
    run_settings: Mapping[str, Any] | None,
    markets: Iterable[str],
    *,
    allowed_event_modes: Iterable[str] | None = None,
    allowed_intrabar_modes: Iterable[str] | None = None,
    allowed_tick_kinds: Iterable[str] | None = None,
    allowed_magnifier_timeframes: Iterable[str] | None = None,
    primary_timeframe: str | None = None,
    drop_empty_sections: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """Strip or reset market- and timeframe-incompatible run settings when switching universes.

    Returns ``(pruned_run_settings, removed_dot_paths)``.
    """
    if not isinstance(run_settings, Mapping):
        return {}, []
    mkt_set = {str(m or "").upper() for m in markets if m}
    out = dict(run_settings)
    removed: list[str] = []

    if mkt_set:
        _prune_market_run_fields(out, removed, mkt_set, drop_empty_sections=drop_empty_sections)

    if allowed_event_modes is not None:
        allowed_em = [m for m in ("bars", "quotes", "trades") if m in {str(x).lower() for x in allowed_event_modes if x}]
        if out.get("eventMode") is not None and allowed_em and out["eventMode"] not in allowed_em:
            out["eventMode"] = "bars" if "bars" in allowed_em else allowed_em[0]
            removed.append("eventMode")
            _pop_keys(out, removed, ("intrabar", "tickKind", "magnifierTimeframe"))

    if str(out.get("eventMode") or "bars").lower() in ("quotes", "trades"):
        _pop_keys(out, removed, ("intrabar", "tickKind", "magnifierTimeframe"))
        return out, removed

    if allowed_intrabar_modes is not None:
        allowed_ib = {str(m).lower() for m in allowed_intrabar_modes if m}
        if out.get("intrabar") is not None and out["intrabar"] not in allowed_ib:
            _pop_keys(out, removed, ("intrabar", "tickKind", "magnifierTimeframe"))

    if out.get("intrabar") == "tick" and allowed_tick_kinds is not None:
        allowed_tk = [k for k in ("quotes", "trades") if k in {str(x).lower() for x in allowed_tick_kinds if x}]
        if not allowed_tk:
            _pop_keys(out, removed, ("intrabar", "tickKind"))
        elif out.get("tickKind") is not None and out["tickKind"] not in allowed_tk:
            out["tickKind"] = allowed_tk[0]
            removed.append("tickKind")

    _prune_magnifier_fields(out, removed, allowed_magnifier_timeframes, primary_timeframe)
    return out, removed


# ── AST Static Strategy Callback Detection (Single Source of Truth = Code) ────

LIFECYCLE_CALLBACKS: tuple[str, ...] = (
    "on_start",
    "on_bars",
    "on_bar",
    "on_tick",
    "on_trade",
    "on_timer",
    "on_aggregated_bar",
)
_LIFECYCLE_SET: frozenset[str] = frozenset(LIFECYCLE_CALLBACKS)
_EVENT_HANDLER_SET: frozenset[str] = frozenset({"on_bars", "on_bar", "on_tick", "on_trade", "on_timer", "on_aggregated_bar"})


def _base_name(expr: ast.expr) -> str | None:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return None


def _class_method_names(cls_node: ast.ClassDef) -> set[str]:
    return {
        item.name
        for item in cls_node.body
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _collect_inherited_methods(
    cls_node: ast.ClassDef,
    by_name: dict[str, ast.ClassDef],
    seen: set[str] | None = None,
) -> set[str]:
    visited = set() if seen is None else seen
    if cls_node.name in visited:
        return set()
    visited.add(cls_node.name)
    methods = _class_method_names(cls_node)
    for base in cls_node.bases:
        bname = _base_name(base)
        if bname and bname in by_name:
            methods |= _collect_inherited_methods(by_name[bname], by_name, visited)
    return methods


def _find_strategy_methods(tree: ast.Module) -> set[str]:
    top_classes = [node for node in tree.body if isinstance(node, ast.ClassDef)]
    by_name = {node.name: node for node in top_classes}
    if "Strategy" in by_name:
        target_classes = [by_name["Strategy"]]
    else:
        subclasses = [node for node in top_classes if any(_base_name(base) == "Strategy" for base in node.bases)]
        target_classes = subclasses or [
            node for node in top_classes
            if _collect_inherited_methods(node, by_name) & (_LIFECYCLE_SET | {"on_quote"})
        ]
    found: set[str] = set()
    for cls_node in target_classes:
        found |= _collect_inherited_methods(cls_node, by_name)
    return found


def _derive_callback_event_modes(found_methods: set[str]) -> tuple[list[str], str, dict[str, str]]:
    has_bar = ("on_bars" in found_methods) or ("on_bar" in found_methods)
    has_tick = "on_tick" in found_methods
    has_trade = "on_trade" in found_methods
    reasons: dict[str, str] = {}
    if has_bar and not has_tick and not has_trade:
        reason = t(
            "This strategy only implements bar callbacks; to simulate fills on real ticks, select Intrabar precision -> Real ticks, or start from a tick template."
        )
        return ["bars"], "bars", {"quotes": reason, "trades": reason}
    if has_tick and not has_bar and not has_trade:
        return ["quotes"], "quotes", {
            "bars": t("This strategy implements on_tick (Bid/Ask quote ticks) without bar callbacks (on_bars/on_bar)."),
            "trades": t("This strategy implements on_tick (Bid/Ask quote ticks); define on_trade to run on trade ticks."),
        }
    if has_trade and not has_bar and not has_tick:
        return ["trades"], "trades", {
            "bars": t("This strategy implements on_trade (trade ticks) without bar callbacks (on_bars/on_bar)."),
            "quotes": t("This strategy implements on_trade (trade ticks); define on_tick to run on quote ticks."),
        }
    if has_bar or has_tick or has_trade:
        supported = [mode for mode, ok in (("bars", has_bar), ("quotes", has_tick), ("trades", has_trade)) if ok]
        if not has_bar:
            reasons["bars"] = t("This strategy does not implement bar callbacks (on_bars or on_bar).")
        if not has_tick:
            reasons["quotes"] = t("This strategy does not implement on_tick for Bid/Ask quote ticks.")
        if not has_trade:
            reasons["trades"] = t("This strategy does not implement on_trade for trade ticks.")
        return supported, supported[0], reasons
    if "on_timer" in found_methods:
        return ["bars", "quotes", "trades"], "bars", {}
    if "on_aggregated_bar" in found_methods:
        return ["quotes", "trades"], "quotes", {
            "bars": t("on_aggregated_bar runs on aggregated tick streams (quote ticks or trade ticks).")
        }
    return ["bars", "quotes", "trades"], "bars", {}


def inspect_strategy_callbacks(source: str | None) -> dict[str, Any]:
    """Statically inspect Strategy Python source via AST to derive supported event modes.

    Never executes user code and handles syntax errors gracefully without crashing callers.
    """
    all_modes = ["bars", "quotes", "trades"]
    if not isinstance(source, str) or not source.strip():
        return {
            "parsed": False, "parseError": None, "callbacks": [], "hasEventHandler": False,
            "hasLegacyOnQuote": False, "supportedEventModes": all_modes,
            "recommendedEventMode": "bars", "eventModeReasons": {},
        }
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError) as exc:
        return {
            "parsed": False,
            "parseError": {
                "line": int(getattr(exc, "lineno", None) or 1),
                "column": int(getattr(exc, "offset", None) or 0),
                "message": str(getattr(exc, "msg", None) or exc),
            },
            "callbacks": [], "hasEventHandler": False, "hasLegacyOnQuote": False,
            "supportedEventModes": all_modes, "recommendedEventMode": "bars", "eventModeReasons": {},
        }

    found_methods = _find_strategy_methods(tree)
    callbacks = [name for name in LIFECYCLE_CALLBACKS if name in found_methods]
    supported, recommended, reasons = _derive_callback_event_modes(found_methods)
    return {
        "parsed": True,
        "parseError": None,
        "callbacks": callbacks,
        "hasEventHandler": bool(found_methods & _EVENT_HANDLER_SET),
        "hasLegacyOnQuote": "on_quote" in found_methods,
        "supportedEventModes": supported,
        "recommendedEventMode": recommended,
        "eventModeReasons": reasons,
    }


# ── AST Multi-File Strategy Fundamentals Detection ──────────────────────────


def _source_uses_fundamentals(source: str) -> bool:
    if not source or "fundamentals" not in source:
        return False
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return ".fundamentals" in source
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "fundamentals":
            return True
    return False


def read_project_python_source(directory: str | Any | None) -> str:
    """Concatenate all ``.py`` source files under a project source directory (skipping cache/venv dirs)."""
    if not directory:
        return ""
    from pathlib import Path

    root = Path(directory)
    if not root.is_dir():
        return ""
    skip_dirs = {"__pycache__", ".venv", "venv", ".git", "node_modules"}
    parts: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if any(part in skip_dirs for part in path.parts) or not path.is_file():
            continue
        try:
            parts.append(path.read_text(encoding="utf-8-sig", errors="replace"))
        except OSError:
            continue
    return "\n".join(parts)


def _code_ast_mentions_fundamentals(source: str) -> tuple[bool, bool, bool]:
    """Inspect Python source AST for fundamentals usage.

    Returns ``(uses_any_fin, uses_dynamic_or_accessor, uses_eps_yoy)``.
    """
    from .fundamentals import DYNAMIC_VALUATION_SET, STANDARD_FINANCIAL_SET

    if not source:
        return False, False, False
    uses_any = False
    uses_dyn = False
    uses_eps_yoy = False

    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        tree = None

    if tree is not None:
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                attr = node.attr
                if attr == "fundamentals":
                    uses_any = True
                    uses_dyn = True
                elif attr in DYNAMIC_VALUATION_SET:
                    uses_any = True
                    uses_dyn = True
                elif attr == "eps_yoy":
                    uses_any = True
                    uses_eps_yoy = True
                elif attr in STANDARD_FINANCIAL_SET:
                    uses_any = True
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                sv = node.value.strip()
                name = sv[1:] if sv.startswith("$") else sv
                if name in DYNAMIC_VALUATION_SET:
                    uses_any = True
                    uses_dyn = True
                elif name == "eps_yoy":
                    uses_any = True
                    uses_eps_yoy = True
                elif name in STANDARD_FINANCIAL_SET or name.startswith("raw_fin."):
                    uses_any = True
    else:
        if ".fundamentals" in source:
            uses_any = True
            uses_dyn = True
        for m in DYNAMIC_VALUATION_SET:
            if m in source:
                uses_any = True
                uses_dyn = True
        if "eps_yoy" in source:
            uses_any = True
            uses_eps_yoy = True
        if "raw_fin." in source or any(m in source for m in STANDARD_FINANCIAL_SET):
            uses_any = True
    return uses_any, uses_dyn, uses_eps_yoy


def detect_strategy_fundamentals_usage(
    directory: str | Any | None = None,
    *,
    code: str | None = None,
) -> bool:
    """Scan ALL ``.py`` files in a strategy directory (plus optional inline code) for ``ctx.fundamentals`` usage."""
    if code and _source_uses_fundamentals(code):
        return True
    if not directory:
        return False
    from pathlib import Path

    root = Path(directory)
    if not root.is_dir():
        return False
    skip_dirs = {"__pycache__", ".venv", "venv", ".git", "node_modules"}
    for path in sorted(root.rglob("*.py")):
        if any(part in skip_dirs for part in path.parts):
            continue
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        if _source_uses_fundamentals(text):
            return True
    return False


# ── Formula field pre-check & on-demand auxiliary detection ─────────────────────

ORDERFLOW_FORMULA_FIELDS: frozenset[str] = frozenset({
    "buy_volume",
    "sell_volume",
    "delta",
    "spread",
})

DERIVATIVE_FIELD_TO_EXTRA: dict[str, str] = {
    "open_interest": "open_interest",
    "open_interest_value": "open_interest",
    "long_short_account_ratio": "long_short_account_ratio",
    "long_account_ratio": "long_short_account_ratio",
    "short_account_ratio": "long_short_account_ratio",
    "top_trader_account_ratio": "top_trader_account_ratio",
    "top_trader_long_account": "top_trader_account_ratio",
    "top_trader_short_account": "top_trader_account_ratio",
    "top_trader_position_ratio": "top_trader_position_ratio",
    "top_trader_long_position": "top_trader_position_ratio",
    "top_trader_short_position": "top_trader_position_ratio",
    "taker_volume": "taker_volume",
    "liq_long": "liquidations",
    "liq_short": "liquidations",
    "liq_total": "liquidations",
    "liq_net": "liquidations",
    "liq_count": "liquidations",
}
DERIVATIVE_RATIO_SHARE_COLUMNS: dict[str, tuple[str, str]] = {
    "long_short_account_ratio": ("longAccount", "shortAccount"),
    "top_trader_account_ratio": ("longAccount", "shortAccount"),
    "top_trader_position_ratio": ("longPosition", "shortPosition"),
}


def populate_ratio_shares(capability: str, rec: dict[str, Any]) -> None:
    """Derive missing long/short share columns from ``ratio`` via ``r/(1+r)`` and ``1/(1+r)`` in place."""
    pair = DERIVATIVE_RATIO_SHARE_COLUMNS.get(capability)
    if pair is None or "ratio" not in rec:
        return
    raw_r = rec["ratio"]
    if isinstance(raw_r, bool) or not isinstance(raw_r, (int, float)):
        return
    r_val = float(raw_r)
    if not math.isfinite(r_val) or r_val < 0.0:
        return
    long_k, short_k = pair
    denom = 1.0 + r_val
    if long_k not in rec:
        rec[long_k] = r_val / denom
    if short_k not in rec:
        rec[short_k] = 1.0 / denom


PERP_DERIVATIVE_FORMULA_FIELDS: frozenset[str] = frozenset(DERIVATIVE_FIELD_TO_EXTRA.keys())
PERP_FUNDING_FORMULA_FIELDS: frozenset[str] = frozenset({"funding_rate"})
PERP_MARK_FORMULA_FIELDS: frozenset[str] = frozenset({"mark_open", "mark_high", "mark_low", "mark_close"})
PERP_INDEX_FORMULA_FIELDS: frozenset[str] = frozenset({"index_open", "index_high", "index_low", "index_close"})
PERP_PREMIUM_FORMULA_FIELDS: frozenset[str] = frozenset({
    "premium", "premium_open", "premium_high", "premium_low", "premium_close",
})
PERP_REF_PRICE_FORMULA_FIELDS: frozenset[str] = (
    PERP_MARK_FORMULA_FIELDS | PERP_INDEX_FORMULA_FIELDS | PERP_PREMIUM_FORMULA_FIELDS
)
CN_ST_FORMULA_FIELDS: frozenset[str] = frozenset({"is_st"})
CN_MARGIN_FORMULA_FIELDS: frozenset[str] = frozenset({
    "margin_balance",
    "margin_buy",
    "margin_net_buy",
    "short_balance",
    "margin_total",
})

_FORMULA_FIELD_NAME_MAP: dict[str, str] = {
    "open": "open",
    "high": "high",
    "low": "low",
    "close": "close",
    "volume": "volume",
    "turnover": "turnover",
    "amount": "turnover",
    "vwap": "vwap",
    "shares": "shares",
    "size": "size",
    "industry": "industry",
    **{f: f for f in ORDERFLOW_FORMULA_FIELDS},
    **{f: f for f in PERP_DERIVATIVE_FORMULA_FIELDS},
    **{f: f for f in PERP_FUNDING_FORMULA_FIELDS},
    **{f: f for f in PERP_REF_PRICE_FORMULA_FIELDS},
    **{f: f for f in CN_ST_FORMULA_FIELDS},
    **{f: f for f in CN_MARGIN_FORMULA_FIELDS},
}


def detect_formula_fields(text: str | None) -> set[str]:
    """Return normalized field names referenced by a signal formula or code string."""
    if not text:
        return set()
    import re

    from .fundamentals import STANDARD_FINANCIAL_SET

    low = text.lower()
    found: set[str] = set()
    if "neutralize(" in low or "indrank(" in low:
        found.add("industry")
    for m in re.finditer(r"\$([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_-]+)*)", text):
        raw_name = m.group(1)
        lower_name = raw_name.lower()
        mapped = _FORMULA_FIELD_NAME_MAP.get(lower_name)
        if mapped is not None:
            found.add(mapped)
        elif raw_name in STANDARD_FINANCIAL_SET:
            found.add(raw_name)
        elif lower_name in STANDARD_FINANCIAL_SET:
            found.add(lower_name)
        elif raw_name.startswith("raw_fin."):
            found.add(raw_name)
        elif lower_name.startswith("derived."):
            parts = raw_name.split(".", 1)
            if len(parts) == 2 and parts[1]:
                found.add(f"derived.{parts[1]}")
    return found


def check_formula_capabilities(
    formula: str | None,
    capabilities: Iterable[AssetCapability | Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Pre-check formula fields against universe asset capabilities and return warnings/issues."""
    from .fundamentals import STANDARD_FINANCIAL_SET

    caps = [c if isinstance(c, AssetCapability) else classify_instrument(c) for c in capabilities]
    if not caps or not formula:
        return []
    used = detect_formula_fields(formula)
    issues: list[dict[str, Any]] = []
    if "volume" in used or "turnover" in used or "vwap" in used:
        no_vol = [c.symbol for c in caps if not c.has_real_volume]
        if no_vol:
            issues.append({
                "code": "missing_volume_field",
                "severity": "warning",
                "fields": sorted(f for f in ("volume", "turnover", "vwap") if f in used),
                "symbols": no_vol[:10],
                "count": len(no_vol),
                "message": t(
                    "{count} instrument(s) (e.g. {sample}) do not report real exchange volume/turnover; volume-dependent formula fields may be zero or NaN.",
                    count=len(no_vol),
                    sample=", ".join(no_vol[:3]),
                ),
            })
    fin_used = [f for f in used if f in STANDARD_FINANCIAL_SET or f.startswith("raw_fin.")]
    if "shares" in used or "industry" in used or fin_used:
        no_eq = [c.symbol for c in caps if not c.has_industry_shares]
        if no_eq:
            issues.append({
                "code": "missing_equity_metadata",
                "severity": "warning",
                "fields": sorted({*(f for f in ("shares", "industry") if f in used), *fin_used}),
                "symbols": no_eq[:10],
                "count": len(no_eq),
                "message": t(
                    "{count} instrument(s) (e.g. {sample}) are non-equity assets without shares or industry classification.",
                    count=len(no_eq),
                    sample=", ".join(no_eq[:3]),
                ),
            })

    cn_used = sorted(used & (CN_ST_FORMULA_FIELDS | CN_MARGIN_FORMULA_FIELDS))
    if cn_used:
        non_cn = [c.symbol for c in caps if c.market != "CN"]
        if non_cn:
            issues.append({
                "code": "unsupported_cn_field",
                "severity": "warning",
                "fields": cn_used,
                "symbols": non_cn[:10],
                "count": len(non_cn),
                "message": t(
                    "{count} instrument(s) (e.g. {sample}) are outside CN A-shares and do not support {fields}.",
                    count=len(non_cn),
                    sample=", ".join(non_cn[:3]),
                    fields=", ".join(cn_used),
                ),
            })

    perp_only_used = sorted(used & (PERP_FUNDING_FORMULA_FIELDS | PERP_REF_PRICE_FORMULA_FIELDS | PERP_DERIVATIVE_FORMULA_FIELDS))
    if perp_only_used:
        non_perp = [c.symbol for c in caps if c.market != "CRYPTO_PERP"]
        if non_perp:
            issues.append({
                "code": "unsupported_perpetual_field",
                "severity": "warning",
                "fields": perp_only_used,
                "symbols": non_perp[:10],
                "count": len(non_perp),
                "message": t(
                    "{count} instrument(s) (e.g. {sample}) are not crypto perpetual contracts and do not support {fields}.",
                    count=len(non_perp),
                    sample=", ".join(non_perp[:3]),
                    fields=", ".join(perp_only_used),
                ),
            })

    ref_used = sorted(used & PERP_REF_PRICE_FORMULA_FIELDS)
    if ref_used:
        no_ref_perp = [
            c.symbol
            for c in caps
            if c.market == "CRYPTO_PERP"
            and c.venue_id.strip().upper()
            and c.venue_id.strip().upper() not in MARK_INDEX_SUPPORTED_VENUES
        ]
        if no_ref_perp:
            issues.append({
                "code": "unsupported_reference_price_venue",
                "severity": "warning",
                "fields": ref_used,
                "symbols": no_ref_perp[:10],
                "count": len(no_ref_perp),
                "message": t(
                    "{count} perpetual instrument(s) (e.g. {sample}) are on venues that do not publish mark/index/premium candles.",
                    count=len(no_ref_perp),
                    sample=", ".join(no_ref_perp[:3]),
                ),
            })

    flow_vol_used = sorted(used & {"buy_volume", "sell_volume", "delta"})
    spread_used = ["spread"] if "spread" in used else []
    if flow_vol_used or spread_used:
        no_flow: list[str] = []
        unsupported_fields: set[str] = set()
        for c in caps:
            missing_for_c = False
            if flow_vol_used and c.market not in ("CRYPTO_SPOT", "CRYPTO_PERP"):
                missing_for_c = True
                unsupported_fields.update(flow_vol_used)
            if spread_used and c.market not in ("CRYPTO_SPOT", "CRYPTO_PERP", "FX", "MT5_CFD"):
                missing_for_c = True
                unsupported_fields.update(spread_used)
            if missing_for_c:
                no_flow.append(c.symbol)
        if no_flow:
            issues.append({
                "code": "missing_orderflow_field",
                "severity": "warning",
                "fields": sorted(unsupported_fields),
                "symbols": no_flow[:10],
                "count": len(no_flow),
                "message": t(
                    "{count} instrument(s) (e.g. {sample}) do not provide bar orderflow/spread fields ({fields}).",
                    count=len(no_flow),
                    sample=", ".join(no_flow[:3]),
                    fields=", ".join(sorted(unsupported_fields)),
                ),
            })
    return issues


def required_signal_extras(
    settings: Mapping[str, Any] | None,
    *,
    code_text: str | None = None,
    capabilities: Iterable[AssetCapability] | None = None,
) -> list[str]:
    """Determine which optional Signal freeze extras are genuinely needed.

    Avoids unconditionally fetching equity-only metadata for pure FX/crypto/index runs or simple
    price-only formulas.
    """
    from .fundamentals import DYNAMIC_VALUATION_SET, STANDARD_FINANCIAL_SET

    cfg = settings or {}
    caps = list(capabilities or [])
    has_any_equity = (not caps) or any(c.has_industry_shares for c in caps)
    has_any_cn = (not caps) or any(c.market == "CN" for c in caps)
    has_any_perp = (not caps) or any(c.market == "CRYPTO_PERP" for c in caps)

    need_industry = False
    need_shares = False
    need_financials = False
    need_actions = False
    need_fx = False
    need_st = False
    need_margin = False
    need_funding = False
    need_mark = False
    need_index = False
    need_premium = False
    need_derived = False
    need_derivatives: set[str] = set()

    post = cfg.get("post") or cfg.get("postProcess") or {}
    neut = str(post.get("neutralize") or cfg.get("neutralize") or "none").strip().lower()
    if has_any_equity:
        if neut in ("industry", "both", "industry_size", "industry+size"):
            need_industry = True
        if neut in ("size", "both", "industry_size", "industry+size"):
            need_shares = True
            need_fx = True

    mode = str(cfg.get("mode") or "").strip().lower()
    formula = str(cfg.get("formula") or cfg.get("expression") or "")
    label_formula = str(cfg.get("labelFormula") or "")
    raw_params = cfg.get("params")
    params: Mapping[str, Any] = raw_params if isinstance(raw_params, Mapping) else {}
    raw_custom_formulas = params.get("customFormulas")
    raw_data_cfg = cfg.get("data")
    data_cfg: Mapping[str, Any] = raw_data_cfg if isinstance(raw_data_cfg, Mapping) else {}
    if not label_formula and isinstance(params.get("labelFormula"), str):
        label_formula = str(params["labelFormula"])

    fields = detect_formula_fields(formula) | detect_formula_fields(label_formula)
    if isinstance(raw_custom_formulas, Mapping):
        for cf_expr in raw_custom_formulas.values():
            if isinstance(cf_expr, str):
                fields |= detect_formula_fields(cf_expr)
    elif isinstance(raw_custom_formulas, (list, tuple)):
        for cf_item in raw_custom_formulas:
            if isinstance(cf_item, str):
                fields |= detect_formula_fields(cf_item)
            elif isinstance(cf_item, Mapping):
                expr = cf_item.get("formula") or cf_item.get("expression")
                if isinstance(expr, str):
                    fields |= detect_formula_fields(expr)

    if has_any_equity:
        if "industry" in fields:
            need_industry = True
        if "shares" in fields:
            need_shares = True
        if "size" in fields:
            need_shares = True
            need_fx = True

        used_fin = {f for f in fields if f in STANDARD_FINANCIAL_SET or f.startswith("raw_fin.")}
        if used_fin or bool(data_cfg.get("rawFinancials")):
            need_financials = True
            if "eps_yoy" in used_fin:
                need_actions = True
            if used_fin & DYNAMIC_VALUATION_SET:
                need_shares = True
                need_actions = True

    if has_any_cn:
        if fields & CN_ST_FORMULA_FIELDS:
            need_st = True
        if fields & CN_MARGIN_FORMULA_FIELDS:
            need_margin = True

    if has_any_perp:
        if fields & PERP_FUNDING_FORMULA_FIELDS:
            need_funding = True
        if fields & PERP_MARK_FORMULA_FIELDS:
            need_mark = True
        if fields & PERP_INDEX_FORMULA_FIELDS:
            need_index = True
        if fields & PERP_PREMIUM_FORMULA_FIELDS:
            need_premium = True
        for f in fields & PERP_DERIVATIVE_FORMULA_FIELDS:
            need_derivatives.add(DERIVATIVE_FIELD_TO_EXTRA[f])

    if any(f.startswith("derived.") for f in fields):
        need_derived = True

    if mode == "code" or code_text:
        import re

        text = str(code_text or "")
        code_fields = detect_formula_fields(text)
        code_attrs = set(re.findall(r"\.([A-Za-z_][A-Za-z0-9_]*)\b", text))
        extra_args = {
            arg.strip().lstrip("$").lower()
            for arg in re.findall(r"\.extra\(\s*['\"]([^'\"]+)['\"]", text)
            if arg.strip()
        }
        if has_any_equity:
            if (
                "industry" in code_attrs
                or "industry" in extra_args
                or any(tok in text for tok in ("IndRank", "Neutralize"))
                or bool(re.search(r"\bindustry\b", text))
            ):
                need_industry = True
            if (
                "shares" in code_attrs
                or "shares" in extra_args
                or any(tok in text for tok in ("mktcap", "market_cap"))
                or bool(re.search(r"\bshares\b", text))
            ):
                need_shares = True
            if "size" in code_attrs or "size" in code_fields:
                need_shares = True
                need_fx = True
            if "fx" in extra_args:
                need_fx = True
            ast_any, ast_dyn, ast_eps = _code_ast_mentions_fundamentals(text)
            code_fin_fields = {f for f in code_fields if f in STANDARD_FINANCIAL_SET or f.startswith("raw_fin.")}
            if ast_any or code_fin_fields:
                need_financials = True
            if ast_eps or "eps_yoy" in code_fin_fields:
                need_actions = True
            if ast_dyn or (code_fin_fields & DYNAMIC_VALUATION_SET):
                need_shares = True
                need_actions = True
        if has_any_cn:
            if "is_st" in code_attrs or bool(extra_args & {"st", "is_st"}) or (code_fields & CN_ST_FORMULA_FIELDS):
                need_st = True
            if (
                (code_fields & CN_MARGIN_FORMULA_FIELDS)
                or (code_attrs & CN_MARGIN_FORMULA_FIELDS)
                or "margin" in extra_args
                or bool(extra_args & CN_MARGIN_FORMULA_FIELDS)
            ):
                need_margin = True
        if has_any_perp:
            if (
                "funding_rate" in code_attrs
                or bool(extra_args & {"funding", "funding_rate"})
                or (code_fields & PERP_FUNDING_FORMULA_FIELDS)
            ):
                need_funding = True
            if (
                (code_fields & PERP_MARK_FORMULA_FIELDS)
                or (code_attrs & PERP_MARK_FORMULA_FIELDS)
                or "mark" in extra_args
                or bool(extra_args & PERP_MARK_FORMULA_FIELDS)
            ):
                need_mark = True
            if (
                (code_fields & PERP_INDEX_FORMULA_FIELDS)
                or (code_attrs & PERP_INDEX_FORMULA_FIELDS)
                or "index" in extra_args
                or bool(extra_args & PERP_INDEX_FORMULA_FIELDS)
            ):
                need_index = True
            if (
                (code_fields & PERP_PREMIUM_FORMULA_FIELDS)
                or (code_attrs & PERP_PREMIUM_FORMULA_FIELDS)
                or bool(extra_args & PERP_PREMIUM_FORMULA_FIELDS)
            ):
                need_premium = True
            for f in (code_fields | code_attrs | extra_args) & PERP_DERIVATIVE_FORMULA_FIELDS:
                need_derivatives.add(DERIVATIVE_FIELD_TO_EXTRA[f])
            if "liquidations" in extra_args:
                need_derivatives.add("liquidations")
        if (
            bool(re.search(r"\.derived\s*\(", text))
            or "derived_value" in extra_args
            or any(arg.startswith("derived.") for arg in extra_args)
            or any(f.startswith("derived.") for f in code_fields)
        ):
            need_derived = True

    # Factor-attribution style check on equity runs can use shares/industry when explicitly enabled
    if has_any_equity and (bool(cfg.get("includeStyleExposure")) or bool(cfg.get("includeSectorBreakdown"))):
        need_industry = True
        need_shares = True

    extras: list[str] = []
    if need_industry:
        extras.append("industry")
    if need_shares:
        extras.append("shares")
    if need_financials:
        extras.append("financials")
    if need_actions:
        extras.append("corporate_actions")
    if need_fx:
        extras.append("fx")
    if need_st:
        extras.append("st")
    if need_margin:
        extras.append("margin")
    if need_funding:
        extras.append("funding")
    if need_mark:
        extras.append("mark")
    if need_index:
        extras.append("index")
    if need_premium:
        extras.append("premium")
    for deriv in sorted(need_derivatives):
        extras.append(deriv)
    if need_derived:
        extras.append("derived_value")
    return extras


# ── Report projection metadata for Wave 2 UI ──────────────────────────────────

def report_projection_for_markets(
    markets: Iterable[str],
    *,
    currencies: Iterable[str] = (),
    has_contract_multiplier: bool = False,
    has_shorting: bool = False,
    has_margin: bool = False,
) -> dict[str, Any]:
    """Compute column/row projection metadata so Wave 2 UI only renders applicable fields."""
    mkt_list = sorted({str(m or "").upper() for m in markets if m})
    ccy_list = sorted({str(c or "").upper() for c in currencies if c})
    mkt_set = set(mkt_list)

    has_tax = bool(mkt_set & {"CN", "HK", "TW"})
    has_funding = "CRYPTO_PERP" in mkt_set
    has_swap = "MT5_CFD" in mkt_set
    has_sectors = bool(mkt_set & {"CN", "HK", "US", "TW"})
    has_borrow = bool((mkt_set & {"CN", "HK", "US", "TW"}) and (has_shorting or has_margin))
    has_non_mt5_fx = "FX" in mkt_set
    has_t_plus_one = "CN" in mkt_set

    cost_rows = ["Gross P&L", "Fees"]
    if has_tax:
        cost_rows.append("Tax")
    cost_rows.extend(["Spread", "Impact"])
    if has_borrow:
        cost_rows.append("Borrow")
    if has_funding:
        cost_rows.append("Funding")
    if has_swap:
        cost_rows.append("Swap")
    cost_rows.append("Net P&L")

    instrument_columns = ["instrument", "trades", "pnl", "winRate", "perTrade", "fees", "spread", "impact"]
    if has_tax:
        instrument_columns.append("tax")
    if has_borrow:
        instrument_columns.append("borrow")
    if has_funding:
        instrument_columns.append("funding")
    if has_swap:
        instrument_columns.append("swap")

    return {
        "markets": mkt_list,
        "currencies": ccy_list,
        "isMultiMarket": len(mkt_list) > 1,
        "isMultiCurrency": len(ccy_list) > 1,
        "hasTax": has_tax,
        "hasFunding": has_funding,
        "hasSwap": has_swap,
        "hasBorrow": has_borrow,
        "hasMargin": bool(has_margin),
        "hasSectors": has_sectors,
        "hasTPlusOne": has_t_plus_one,
        "hasContractMultiplier": bool(has_contract_multiplier or (mkt_set & {"CRYPTO_PERP", "MT5_CFD"})),
        "fxNoOvernightSwap": has_non_mt5_fx,
        "costRows": cost_rows,
        "instrumentColumns": instrument_columns,
    }
