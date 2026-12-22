"""Stratified capability registry separating Market asset/data capabilities from Quant workbench capabilities.

Layer 1 (Asset / Data): derives structural facts from Market instrument metadata and terms
(market classification, tradable mechanics, corporate actions, volume semantics, cost components,
available formula fields).

Layer 2 (Workbench): applies workbench-specific admission rules on top of Layer 1:
- ``freeze``: accepts any valid Market instrument with bar history.
- ``signal`` / ``allocation`` / ``notebook``: accepts return-research assets including TW equities,
  indices/rates, Yahoo ``=X``/``=F``, Dukascopy FX, crypto, tokenized equities, and MT5 CFDs.
- ``strategy``: allows CN/HK/US equities & ETFs, crypto spot & linear perpetuals, exchange
  tokenized equities (spot/linear perp), the 13 Dukascopy FX/precious-metal symbols, and MT5 CFDs;
  explicitly rejects TW equities (no corporate actions), indices/rates, Yahoo ``=F``/``=X``,
  crypto inverse/delivery/options, and unknown equity markets (never silently falls back to US).
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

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
    "BINANCE", "OKX", "BYBIT", "COINBASE", "KRAKEN", "BITGET", "GATE", "HUOBI", "HTX", "KUCOIN", "DERIBIT", "CRYPTO",
})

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

# Equity markets keep 100,000 in their local currency by default.
EQUITY_DEFAULT_CAPITAL: dict[str, float] = {
    "CN": 100_000.0,
    "HK": 100_000.0,
    "US": 100_000.0,
}


def default_capital_for(market: str, currency: str | None) -> float:
    """Return a sensible currency-aware default initial capital for a market + currency."""
    mkt = str(market or "").strip().upper()
    ccy = str(currency or "").strip().upper()
    if mkt in EQUITY_DEFAULT_CAPITAL and ccy in ("", "USD", "CNY", "HKD", "CNH"):
        return EQUITY_DEFAULT_CAPITAL[mkt]
    if ccy in CURRENCY_DEFAULT_CAPITAL:
        return CURRENCY_DEFAULT_CAPITAL[ccy]
    if mkt in ("CN", "HK", "US"):
        return 100_000.0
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


def classify_instrument(
    record: Mapping[str, Any],
    *,
    terms: Mapping[str, Any] | None = None,
) -> AssetCapability:
    """Classify a Market instrument into Layer 1 structural capabilities without silent fallbacks."""
    raw_full = str(record.get("symbol") or record.get("column") or record.get("displaySymbol") or "").strip()
    venue_raw = str(record.get("venueId") or record.get("venue") or record.get("exchange") or record.get("market") or "").strip()
    if not venue_raw and ":" in raw_full:
        prefix = raw_full.split(":", 1)[0].strip()
        if prefix:
            venue_raw = prefix
    venue = venue_raw.upper()
    asset_class = str(record.get("assetClass") or "").strip().lower()
    market_type = str(record.get("marketType") or "").strip().lower()
    symbol = raw_full.split(":", 1)[1] if ":" in raw_full else raw_full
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
    if asset_class in ("crypto", "tokenized_equity") or venue in CRYPTO_VENUES:
        if market_type in ("swap", "perpetual", "perp"):
            market = "CRYPTO_PERP"
            ccy = _infer_currency(record, market, terms)
            return AssetCapability(
                market=market,
                asset_class=asset_class or "crypto",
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
            pair in DUKASCOPY_FX_CODES
            and not is_yahoo_fx
            and source != "yfinance"
            and (venue in ("", "FX", "DUKASCOPY") or asset_class in FX_METAL_CLASSES)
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

    # Equities & ETFs/Funds by explicit venue or suffix — NEVER silently fallback unknown equities to US!
    if venue in CN_VENUES or symbol_upper.endswith((".SH", ".SS", ".SZ", ".BJ")):
        market = "CN"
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
            has_stamp_duty=True,
            has_t_plus_one=True,
            has_borrow_fee=True,
            has_industry_shares=True,
            available_formula_fields=("open", "high", "low", "close", "volume", "turnover", "vwap", "shares", "size", "industry"),
        )

    if venue in HK_VENUES or symbol_upper.endswith(".HK"):
        market = "HK"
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
            has_stamp_duty=True,
            has_borrow_fee=True,
            has_industry_shares=True,
            available_formula_fields=("open", "high", "low", "close", "volume", "turnover", "vwap", "shares", "size", "industry"),
        )

    if venue in TW_VENUES or symbol_upper.endswith((".TW", ".TWO")):
        market = "TW"
        ccy = _infer_currency(record, market, terms)
        return AssetCapability(
            market=market,
            asset_class=asset_class or "equity",
            market_type=market_type or "spot",
            venue_id=venue_raw,
            symbol=symbol,
            currency=ccy,
            has_corporate_actions=False,
            has_real_volume=True,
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
        if cap.market in ("CN", "HK", "US"):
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

        if cap.market == "TW":
            return AdmissionDecision(
                allowed=False,
                workbench=wb,
                capability=cap,
                code="tw_no_corporate_actions",
                reason=t(
                    "{symbol}: Taiwan equities currently lack corporate-action (split/dividend) history for Strategy execution accounting. Use Signal, Allocation, or Notebook for return research.",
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
                "{symbol}: market/venue '{venue}' is not supported for Strategy execution accounting. Supported Strategy markets: CN/HK/US equities & ETFs, crypto spot & linear perpetuals, exchange tokenized equities, 13 Dukascopy FX/metals, and MT5 CFDs.",
                symbol=label,
                venue=cap.venue_id or cap.asset_class or "unknown",
            ),
        )

    raise ValueError(f"Unknown Quant workbench '{workbench}'")


# ── Cross-market parameter ownership & pruning ────────────────────────────────

_COST_KEYS_BY_MARKET: dict[str, set[str]] = {
    "CN": {"commissionBps", "halfSpreadBps", "slippageBps", "impact", "volumeCapPct", "borrowPct", "marginInterestPct"},
    "HK": {"commissionBps", "halfSpreadBps", "slippageBps", "impact", "volumeCapPct", "borrowPct", "marginInterestPct"},
    "US": {"commissionBps", "halfSpreadBps", "slippageBps", "impact", "volumeCapPct", "borrowPct", "marginInterestPct"},
    "CRYPTO_SPOT": {"feePct", "makerPct", "halfSpreadBps", "slippageBps", "impact", "volumeCapPct", "marginInterestPct"},
    "CRYPTO_PERP": {"feePct", "makerPct", "halfSpreadBps", "slippageBps", "impact", "volumeCapPct", "funding"},
    "FX": {"commissionBps", "halfSpreadAbs", "halfSpreadBps", "slippageBps", "impact", "volumeCapPct"},
    "MT5_CFD": {"commissionPerLot", "commissionBps", "halfSpreadAbs", "halfSpreadBps", "slippageBps", "impact", "volumeCapPct", "swap"},
}

_EXCHANGE_KEYS_BY_MARKET: dict[str, set[str]] = {
    "CN": {"leverage", "liquidation", "maintenancePct", "shortMaintenancePct", "stopTrigger"},
    "HK": {"leverage", "liquidation", "maintenancePct", "shortMaintenancePct", "stopTrigger"},
    "US": {"leverage", "liquidation", "maintenancePct", "shortMaintenancePct", "stopTrigger"},
    "CRYPTO_SPOT": {"leverage", "liquidation", "maintenancePct", "stopTrigger"},
    "CRYPTO_PERP": {"leverage", "liquidation", "maintenancePct", "stopTrigger"},
    "FX": {"leverage", "liquidation", "maintenancePct", "stopTrigger"},
    "MT5_CFD": {"leverage", "liquidation", "maintenancePct", "stopTrigger"},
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


def prune_run_settings_for_markets(
    run_settings: Mapping[str, Any] | None,
    markets: Iterable[str],
) -> tuple[dict[str, Any], list[str]]:
    """Strip market-incompatible cost/exchange keys when switching symbols across markets.

    Returns ``(pruned_run_settings, removed_dot_paths)``.
    """
    if not isinstance(run_settings, Mapping):
        return {}, []
    mkt_set = {str(m or "").upper() for m in markets if m}
    if not mkt_set:
        return dict(run_settings), []
    allowed = allowed_run_keys_for_markets(mkt_set)
    out = dict(run_settings)
    removed: list[str] = []
    for section in ("costs", "exchange"):
        raw_sec = out.get(section)
        if not isinstance(raw_sec, Mapping):
            continue
        valid_keys = allowed[section]
        if not valid_keys:
            continue
        cleaned = {}
        for k, v in raw_sec.items():
            if k in valid_keys:
                cleaned[k] = v
            else:
                removed.append(f"{section}.{k}")
        out[section] = cleaned
    return out, removed


# ── Formula field pre-check & on-demand auxiliary detection ─────────────────────

_FORMULA_FIELD_RE_MAP: dict[str, str] = {
    "$open": "open",
    "$high": "high",
    "$low": "low",
    "$close": "close",
    "$volume": "volume",
    "$turnover": "turnover",
    "$amount": "turnover",
    "$vwap": "vwap",
    "$shares": "shares",
    "$size": "size",
    "$industry": "industry",
}


def detect_formula_fields(text: str | None) -> set[str]:
    """Return normalized field names referenced by a signal formula or code string."""
    if not text:
        return set()
    low = text.lower()
    found: set[str] = set()
    for token, field in _FORMULA_FIELD_RE_MAP.items():
        if token in low:
            found.add(field)
    if "neutralize(" in low or "indrank(" in low:
        found.add("industry")
    return found


def check_formula_capabilities(
    formula: str | None,
    capabilities: Iterable[AssetCapability | Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Pre-check formula fields against universe asset capabilities and return warnings/issues."""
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
    if "shares" in used or "industry" in used:
        no_eq = [c.symbol for c in caps if not c.has_industry_shares]
        if no_eq:
            issues.append({
                "code": "missing_equity_metadata",
                "severity": "warning",
                "fields": sorted(f for f in ("shares", "industry") if f in used),
                "symbols": no_eq[:10],
                "count": len(no_eq),
                "message": t(
                    "{count} instrument(s) (e.g. {sample}) are non-equity assets without shares or industry classification.",
                    count=len(no_eq),
                    sample=", ".join(no_eq[:3]),
                ),
            })
    return issues


def required_signal_extras(
    settings: Mapping[str, Any] | None,
    *,
    code_text: str | None = None,
    capabilities: Iterable[AssetCapability] | None = None,
) -> list[str]:
    """Determine which optional Signal freeze extras (``industry``, ``shares``) are genuinely needed.

    Avoids unconditionally fetching equity-only metadata for pure FX/crypto/index runs or simple
    price-only formulas.
    """
    cfg = settings or {}
    caps = list(capabilities or [])
    has_any_equity = (not caps) or any(c.has_industry_shares for c in caps)
    if not has_any_equity:
        return []

    need_industry = False
    need_shares = False

    post = cfg.get("post") or cfg.get("postProcess") or {}
    neut = str(post.get("neutralize") or cfg.get("neutralize") or "none").strip().lower()
    if neut in ("industry", "both", "industry_size", "industry+size"):
        need_industry = True
    if neut in ("size", "both", "industry_size", "industry+size"):
        need_shares = True

    mode = str(cfg.get("mode") or "").strip().lower()
    formula = str(cfg.get("formula") or cfg.get("expression") or "")
    label_formula = str(cfg.get("labelFormula") or "")
    fields = detect_formula_fields(formula) | detect_formula_fields(label_formula)
    if "industry" in fields:
        need_industry = True
    if "shares" in fields or "size" in fields:
        need_shares = True

    if mode == "code" or code_text:
        text = str(code_text or "")
        if any(tok in text for tok in (".industry", "industry", "IndRank", "Neutralize")):
            need_industry = True
        if any(tok in text for tok in (".shares", ".size", "shares", "mktcap", "market_cap")):
            need_shares = True

    # Factor-attribution style check on equity runs can use shares/industry when explicitly enabled
    if bool(cfg.get("includeStyleExposure")) or bool(cfg.get("includeSectorBreakdown")):
        need_industry = True
        need_shares = True

    extras: list[str] = []
    if need_industry:
        extras.append("industry")
    if need_shares:
        extras.append("shares")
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

    has_tax = bool(mkt_set & {"CN", "HK"})
    has_funding = "CRYPTO_PERP" in mkt_set
    has_swap = "MT5_CFD" in mkt_set
    has_borrow = bool((mkt_set & {"CN", "HK", "US"}) and (has_shorting or has_margin))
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
        "hasTPlusOne": has_t_plus_one,
        "hasContractMultiplier": bool(has_contract_multiplier or (mkt_set & {"CRYPTO_PERP", "MT5_CFD"})),
        "fxNoOvernightSwap": has_non_mt5_fx,
        "costRows": cost_rows,
        "instrumentColumns": instrument_columns,
    }
