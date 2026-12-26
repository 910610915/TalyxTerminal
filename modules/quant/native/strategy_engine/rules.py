"""Market instrument spec builders and thin Rust-delegating ``MarketRules`` facades.

All trade/fee/tax/rounding/margin/swap rules live in ONE single source of truth:
``crates/talyx_quant_engine/src/rules.rs``, consuming statutory tables passed from Market.

Main-process-safe static spec helpers (``fx_spec_from_terms``, ``cfd_spec_from_terms``,
``parse_mt5_swap_mode``, ``MARKET_RULES_REGISTRY``, ``rules_for_market``) NEVER touch
``load_rust_engine()``. Calculation methods lazily delegate to Rust on demand.
"""
from __future__ import annotations

import math
from typing import Any

from .types import InstrumentSpec, OrderSide


def _rust_rules() -> Any:
    """Lazily load the Rust quant engine ONLY when a rule calculation is invoked."""
    from .native_bridge import load_rust_engine

    return load_rust_engine()


def round_to_tick(price: float, tick: float, *, mode: str = "nearest") -> float:
    """Exact tick rounding with banker's rounding (delegates to Rust ``rules.rs``)."""
    return float(_rust_rules().py_round_to_tick(float(price), float(tick), str(mode)))


# ── Thin MarketRules Facades (Single Source of Truth in Rust rules.rs) ────────


class MarketRules:
    """Thin metadata & Rust-delegating calculation facade."""

    market_name: str = ""
    supports_funding: bool = False
    strict_quote_currency: bool = False
    has_session_close_hook: bool = False

    def is_t_plus_1(self, spec: InstrumentSpec) -> bool:
        return int(spec.sell_after_trading_days) > 0

    def capital_model(self, spec: InstrumentSpec, *, shorting: str, leverage: float) -> str:
        return str(_rust_rules().py_capital_model(spec, shorting == "allowed", float(leverage)))

    def tick_size(self, spec: InstrumentSpec, price: float, day_iso: str) -> float:
        return float(_rust_rules().py_tick_size(spec, float(price), str(day_iso)))

    def round_qty(
        self,
        spec: InstrumentSpec,
        raw_qty: float,
        *,
        is_full_close: bool = False,
        current_pos_qty: float = 0.0,
        side: int = OrderSide.BUY,
    ) -> tuple[float, str]:
        qty, reason = _rust_rules().py_round_qty(
            spec,
            float(raw_qty),
            bool(is_full_close),
            float(current_pos_qty),
            int(side),
        )
        return float(qty), str(reason)

    def tax_rounding(self, spec: InstrumentSpec, day_iso: str) -> float | None:
        val = _rust_rules().py_tax_rounding(spec, str(day_iso))
        return None if val is None else float(val)

    def commission_and_tax(
        self,
        spec: InstrumentSpec,
        side: int,
        qty: float,
        exec_price: float,
        day_iso: str,
        *,
        is_maker: bool = False,
        cost_multiple: float = 1.0,
    ) -> tuple[float, float]:
        fee, tax = _rust_rules().py_commission_and_tax(
            spec,
            int(side),
            float(qty),
            float(exec_price),
            str(day_iso),
            bool(is_maker),
            float(cost_multiple),
        )
        return float(fee), float(tax)


class CNStockRules(MarketRules):
    market_name = "CN"


class USStockRules(MarketRules):
    market_name = "US"


class HKStockRules(MarketRules):
    market_name = "HK"


class TWStockRules(MarketRules):
    market_name = "TW"


class CryptoSpotRules(MarketRules):
    market_name = "CRYPTO_SPOT"


class CryptoPerpRules(MarketRules):
    market_name = "CRYPTO_PERP"
    supports_funding = True


# ── Main-Process-Safe Static Spec Builders (ZERO Rust Engine Imports!) ────────


def fx_spec_from_terms(
    symbol: str,
    terms_item: dict[str, Any] | None = None,
    *,
    instrument_id: str = "",
    currency: str | None = None,
) -> InstrumentSpec:
    """Build an ``InstrumentSpec`` for spot FX / precious metals from Market ``instruments.terms`` (main-process safe)."""
    raw = symbol.split(":")[-1].strip().upper()
    if raw.endswith("=X"):
        raw = raw[:-2]
    pair = raw.replace("/", "").replace("_", "").replace("-", "")
    quote_ccy = pair[-3:] if len(pair) == 6 else (currency or "USD").upper()
    if currency is not None and quote_ccy != currency.upper():
        raise ValueError(
            f"FX/Metal symbol '{symbol}' quote currency ({quote_ccy}) must match account currency ({currency.upper()})."
        )
    terms = terms_item or {}
    raw_fx = terms.get("fx")
    fx: dict[str, Any] = raw_fx if isinstance(raw_fx, dict) else {}
    min_qty = float(terms["minQuantity"]) if terms.get("minQuantity") is not None else 1.0
    qty_step = float(terms["quantityIncrement"]) if terms.get("quantityIncrement") is not None else min_qty
    price_tick = float(terms["priceIncrement"]) if terms.get("priceIncrement") is not None else 0.0001
    mult = float(terms["contractMultiplier"]) if terms.get("contractMultiplier") is not None else 1.0
    leverage = float(fx["defaultLeverage"]) if fx.get("defaultLeverage") is not None else 20.0
    mmr = float(fx["defaultMaintenanceMarginRate"]) if fx.get("defaultMaintenanceMarginRate") is not None else 0.01
    half_spread = float(fx["defaultHalfSpreadAbs"]) if fx.get("defaultHalfSpreadAbs") is not None else 0.0
    tz = str(terms.get("timezone") or "America/New_York")
    day_start = str(terms.get("dayStart") or "17:00")
    return InstrumentSpec(
        symbol=symbol,
        instrument_id=instrument_id or symbol,
        market="FX",
        asset_class="metal" if pair.startswith(("XAU", "XAG")) else "fx",
        currency=quote_ccy,
        timezone=tz,
        day_start=day_start,
        calendar_id="FX_24_5",
        min_qty=min_qty,
        qty_step=qty_step,
        price_tick=price_tick,
        contract_multiplier=mult,
        leverage=leverage,
        maintenance_margin_rate=mmr,
        half_spread_abs=half_spread,
    )


class FXMetalRules(MarketRules):
    market_name = "FX"
    strict_quote_currency = True


_SWAP_MODE_NAMES: dict[str, int] = {
    "disabled": 0,
    "points": 1,
    "currency_symbol": 2,
    "symbol": 2,
    "currency_margin": 3,
    "margin": 3,
    "currency_deposit": 4,
    "deposit": 4,
    "interest_current": 5,
    "interest_open": 6,
    "reopen_current": 7,
    "reopen_bid": 8,
}


_CALC_MODE_NAMES: dict[str, int] = {
    "forex": 0,
    "futures": 1,
    "cfd": 2,
    "cfdindex": 3,
    "cfd_index": 3,
    "cfdleverage": 4,
    "cfd_leverage": 4,
    "forex_no_leverage": 5,
    "exch_stocks": 32,
    "exch_futures": 33,
    "exch_futures_forts": 34,
    "exch_bonds": 36,
    "exch_stocks_moex": 37,
    "exch_bonds_moex": 38,
    "serv_collateral": 64,
}


def parse_mt5_calc_mode(raw: Any) -> int:
    if raw is None:
        return 0
    if isinstance(raw, int):
        return raw
    text = str(raw).strip().lower()
    if text.isdigit():
        return int(text)
    return _CALC_MODE_NAMES.get(text, 0)


def parse_mt5_swap_mode(raw: Any) -> int:
    if raw is None:
        return 0
    if isinstance(raw, int):
        return raw
    text = str(raw).strip().lower()
    if text.isdigit():
        return int(text)
    return _SWAP_MODE_NAMES.get(text, 0)


def _norm_ccy(code: str | None) -> str:
    c = str(code or "").strip().upper()
    return "USD" if c in ("USDT", "USDC", "BUSD") else c


def cfd_spec_from_terms(
    symbol: str,
    cfd: dict[str, Any],
    *,
    instrument_id: str = "",
    currency: str | None = None,
    leverage: float | None = None,
    maintenance_margin_rate: float = 0.01,
    commission_per_lot: float = 0.0,
    commission_rate: float = 0.0,
    half_spread_abs: float | None = None,
    half_spread_bps: float = 0.0,
    slippage_bps: float = 0.0,
    swap_enabled: bool = True,
) -> InstrumentSpec:
    """Build an ``InstrumentSpec`` for ``MT5_CFD`` from Market ``terms["cfd"]`` payload (main-process safe)."""
    contract_size = float(cfd.get("contractSize") or 1.0)
    point = float(cfd.get("point") or 0.0)
    tick_size_v = float(cfd.get("tickSize") or point or 0.0001)
    tick_value = float(cfd.get("tickValue") or 0.0)
    tick_value_ccy = str(cfd.get("tickValueCurrency") or "").strip().upper()
    vol_min = float(cfd.get("volumeMin") or 0.01)
    vol_step = float(cfd.get("volumeStep") or vol_min)
    vol_max = float(cfd.get("volumeMax") or 0.0)
    spread_pts = float(cfd.get("spread") or 0.0)
    margin_rate = float(cfd.get("marginRate") or 0.0)
    margin_init = float(cfd.get("marginInitial") or 0.0)
    margin_maint = float(cfd.get("marginMaintenance") or 0.0)
    margin_hedged = float(cfd.get("marginHedged") or 0.0)
    swap_mode = parse_mt5_swap_mode(cfd.get("swapMode"))
    calc_mode = parse_mt5_calc_mode(cfd.get("calcMode"))
    swap_long = float(cfd.get("swapLong") or 0.0)
    swap_short = float(cfd.get("swapShort") or 0.0)
    rollover_3 = int(cfd.get("swapRollover3Days") if cfd.get("swapRollover3Days") is not None else 3)
    ccy_base = str(cfd.get("currencyBase") or "").strip().upper()
    ccy_profit = str(cfd.get("currencyProfit") or currency or "USD").strip().upper()
    ccy_margin = str(cfd.get("currencyMargin") or ccy_profit).strip().upper()
    chart_mode = str(cfd.get("chartMode") or "bid").strip().lower()
    tz = str(cfd.get("timezone") or "UTC")
    day_start = str(cfd.get("dayStart") or "00:00")

    eff_half_spread = (
        float(half_spread_abs)
        if (
            half_spread_abs is not None
            and math.isfinite(float(half_spread_abs))
            and float(half_spread_abs) >= 0.0
        )
        else (0.5 * spread_pts * (point if point > 0.0 else tick_size_v) if spread_pts > 0.0 else 0.0)
    )
    eff_lev = float(leverage) if leverage is not None else ((1.0 / margin_rate) if margin_rate > 0.0 else 20.0)

    eff_mult = contract_size
    if tick_value > 0.0 and tick_size_v > 0.0 and (not tick_value_ccy or _norm_ccy(tick_value_ccy) == _norm_ccy(ccy_profit)):
        eff_mult = tick_value / tick_size_v

    return InstrumentSpec(
        symbol=symbol,
        instrument_id=instrument_id or symbol,
        market="MT5_CFD",
        asset_class="cfd",
        currency=ccy_profit,
        timezone=tz,
        day_start=day_start,
        calendar_id="FX_24_5",
        min_qty=vol_min,
        qty_step=vol_step,
        price_tick=tick_size_v,
        contract_multiplier=eff_mult,
        leverage=eff_lev,
        maintenance_margin_rate=maintenance_margin_rate,
        commission_rate=commission_rate,
        commission_per_lot=commission_per_lot,
        half_spread_abs=eff_half_spread,
        half_spread_bps=half_spread_bps,
        slippage_bps=slippage_bps,
        volume_max=vol_max,
        cfd_point=point if point > 0.0 else tick_size_v,
        cfd_tick_value=tick_value,
        cfd_tick_value_currency=tick_value_ccy,
        cfd_margin_rate=margin_rate,
        cfd_margin_initial=margin_init,
        cfd_margin_maintenance=margin_maint,
        cfd_margin_hedged=margin_hedged,
        cfd_spread_points=spread_pts,
        cfd_swap_mode=swap_mode,
        cfd_swap_long=swap_long,
        cfd_swap_short=swap_short,
        cfd_swap_rollover_3days=rollover_3 % 7,
        cfd_swap_enabled=swap_enabled,
        cfd_currency_base=ccy_base,
        cfd_currency_profit=ccy_profit,
        cfd_currency_margin=ccy_margin,
        cfd_chart_mode=chart_mode,
        cfd_calc_mode=calc_mode,
    )


class MT5CfdRules(MarketRules):
    market_name = "MT5_CFD"
    has_session_close_hook = True

    @staticmethod
    def compute_swap_cash_delta(
        spec: InstrumentSpec,
        qty: float,
        current_price: float,
        avg_entry_price: float,
        rollover_days: int,
        fx_rate: float = 1.0,
        *,
        account_currency: str = "",
        margin_fx_rate: float | None = None,
        deposit_fx_rate: float | None = None,
    ) -> float:
        """Delegate MT5 CFD rollover swap cash delta to Rust ``rules.rs``."""
        return float(
            _rust_rules().py_compute_mt5_swap_cash_delta(
                spec,
                float(qty),
                float(current_price),
                float(avg_entry_price),
                int(rollover_days),
                float(fx_rate),
                str(account_currency),
                margin_fx_rate=None if margin_fx_rate is None else float(margin_fx_rate),
                deposit_fx_rate=None if deposit_fx_rate is None else float(deposit_fx_rate),
            )
        )


# ── Plugin Registry ───────────────────────────────────────────────────────────

MARKET_RULES_REGISTRY: dict[str, type[MarketRules]] = {
    "CN": CNStockRules,
    "US": USStockRules,
    "HK": HKStockRules,
    "TW": TWStockRules,
    "CRYPTO_SPOT": CryptoSpotRules,
    "CRYPTO_PERP": CryptoPerpRules,
    "FX": FXMetalRules,
    "MT5_CFD": MT5CfdRules,
}


def rules_for_market(market: str) -> MarketRules:
    """Instantiate the ``MarketRules`` facade for ``market`` (raises ``ValueError`` if unknown)."""
    key = (market or "").strip().upper()
    cls = MARKET_RULES_REGISTRY.get(key)
    if cls is None:
        raise ValueError(
            f"Unsupported strategy market plugin: {market!r}; expected one of {sorted(MARKET_RULES_REGISTRY)}"
        )
    return cls()
