"""MQL5 CFD specification math: calc modes, margin/tickValue formulas, lot rounding, instrument & fee/fill models."""
from __future__ import annotations

import math
import sys
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from .cfd_fx import fx_convert

# MQL5 ENUM_SYMBOL_CALC_MODE
CALC_FOREX = 0
CALC_FUTURES = 1
CALC_CFD = 2
CALC_CFDINDEX = 3
CALC_CFDLEVERAGE = 4
CALC_FOREX_NO_LEVERAGE = 5
CALC_EXCH_STOCKS = 32
CALC_EXCH_FUTURES = 33
CALC_EXCH_FUTURES_FORTS = 34
CALC_EXCH_BONDS = 36
CALC_EXCH_STOCKS_MOEX = 37
CALC_EXCH_BONDS_MOEX = 38
CALC_SERV_COLLATERAL = 64

_CFD_UNLEVERAGED_MODES = (CALC_CFD, CALC_EXCH_STOCKS, CALC_EXCH_STOCKS_MOEX)
_FUTURES_LIKE_MODES = (CALC_FUTURES, CALC_EXCH_FUTURES, CALC_EXCH_FUTURES_FORTS, CALC_EXCH_BONDS, CALC_EXCH_BONDS_MOEX)
_SLIPPED_ORDER_KINDS = {"MARKET", "STOP_MARKET", "TRAILING_STOP_MARKET", "MARKET_IF_TOUCHED"}


# --------------------------------------------------------------------------- Volume & specification helpers
def round_lots(lots: float, volume_min: float, volume_step: float, volume_max: float | None = None) -> float:
    """Round requested `lots` down to `volume_step`, clamp to `volume_max`, and return 0.0 if below `volume_min`."""
    if not math.isfinite(lots) or lots <= 0:
        return 0.0
    d_lots = Decimal(str(lots))
    d_min = Decimal(str(volume_min)) if volume_min and volume_min > 0 else Decimal("0")
    d_step = Decimal(str(volume_step)) if volume_step and volume_step > 0 else Decimal("0.01")
    steps = (d_lots / d_step).to_integral_value(rounding=ROUND_FLOOR)
    rounded = steps * d_step
    if volume_max is not None and volume_max > 0:
        d_max = Decimal(str(volume_max))
        if rounded > d_max:
            rounded = (d_max / d_step).to_integral_value(rounding=ROUND_FLOOR) * d_step
    if rounded < d_min or rounded <= 0:
        return 0.0
    return float(rounded)


def lots_to_units(lots: float, contract_size: float) -> float:
    """Convert MT5 lots into base instrument units (lots * contract_size) for Nautilus Cfd."""
    return float(Decimal(str(lots)) * Decimal(str(contract_size)))


def units_to_lots(units: float, contract_size: float) -> float:
    """Convert Nautilus Cfd base units back into MT5 lots."""
    if not contract_size:
        return 0.0
    return float(units) / float(contract_size)


def unit_size_precision(volume_step: float, contract_size: float) -> tuple[int, str]:
    """Compute `(size_precision, size_increment_str)` in base units for Nautilus Cfd."""
    inc = (Decimal(str(volume_step)) * Decimal(str(contract_size))).normalize()
    precision = max(0, -inc.as_tuple().exponent)
    return precision, format(inc, f".{precision}f")


# --------------------------------------------------------------------------- MQL5 Margin Formulas
def _margin_rate_of(spec: dict, side: str = "buy") -> float:
    rates = spec.get("marginRates") or {}
    if isinstance(rates, dict):
        for key in (side.lower(), f"{side.lower()}_initial", "initial", "buy", "sell"):
            val = rates.get(key)
            if val is not None and float(val) > 0:
                return float(val)
    rate = spec.get("marginRate")
    if rate is not None and float(rate) > 0:
        return float(rate)
    return 1.0


def _raw_margin_and_currency(
    spec: dict,
    lots: float,
    price: float,
    *,
    lev: float,
    margin_rate: float,
    profit_ccy: str,
    margin_ccy: str,
) -> tuple[float, str] | None:
    calc_mode = int(spec.get("calcMode", CALC_FOREX))
    if calc_mode == CALC_SERV_COLLATERAL:
        return None
    contract_size = float(spec.get("contractSize", 100_000.0))
    margin_initial = float(spec.get("marginInitial") or 0.0)
    tick_size = float(spec.get("tickSize") or 0.0)
    tick_value = float(spec.get("tickValue") or 0.0)
    if calc_mode == CALC_FOREX:
        return lots * contract_size / lev * margin_rate, margin_ccy
    if calc_mode == CALC_FOREX_NO_LEVERAGE:
        return lots * contract_size * margin_rate, margin_ccy
    if calc_mode == CALC_CFDLEVERAGE:
        return lots * contract_size * price / lev * margin_rate, profit_ccy or margin_ccy
    if calc_mode in _CFD_UNLEVERAGED_MODES:
        return lots * contract_size * price * margin_rate, profit_ccy or margin_ccy
    if calc_mode == CALC_CFDINDEX:
        tick_value_ccy = (spec.get("tickValueCurrency") or "").strip().upper()
        if tick_value_ccy and tick_size > 0 and tick_value > 0:
            return lots * price * (tick_value / tick_size) * margin_rate, tick_value_ccy
        return lots * contract_size * price * margin_rate, profit_ccy or margin_ccy
    if calc_mode in _FUTURES_LIKE_MODES and margin_initial > 0:
        return lots * margin_initial * margin_rate, margin_ccy
    return lots * contract_size * price / lev * margin_rate, profit_ccy or margin_ccy


def calc_margin(
    spec: dict,
    lots: float,
    price: float,
    *,
    leverage: float = 100.0,
    account_currency: str = "USD",
    fx_rates: dict[str, float] | None = None,
    side: str = "buy",
) -> float:
    """Calculate required initial margin in `account_currency` per MQL5 `ENUM_SYMBOL_CALC_MODE`."""
    if lots <= 0:
        return 0.0
    margin_rate = _margin_rate_of(spec, side)
    lev = max(float(leverage or 1.0), 1e-9)
    base_ccy = (spec.get("currencyBase") or "").upper()
    profit_ccy = (spec.get("currencyProfit") or "").upper()
    margin_ccy = (spec.get("currencyMargin") or base_ccy or account_currency).upper()
    computed = _raw_margin_and_currency(
        spec, lots, price, lev=lev, margin_rate=margin_rate, profit_ccy=profit_ccy, margin_ccy=margin_ccy,
    )
    if computed is None:
        return 0.0
    raw, raw_ccy = computed
    rates = dict(fx_rates or {})
    # Include this instrument's own symbol rate when it directly links base_ccy <-> profit_ccy (e.g. EURUSD @ price).
    if base_ccy and profit_ccy and price > 0:
        rates.setdefault(f"{base_ccy}{profit_ccy}", float(price))
    return fx_convert(raw, raw_ccy, account_currency, rates)


def calc_margin_per_lot(
    spec: dict,
    price: float,
    *,
    leverage: float = 100.0,
    account_currency: str = "USD",
    fx_rates: dict[str, float] | None = None,
    side: str = "buy",
) -> float:
    """Required initial margin for 1.0 lot at `price` in `account_currency`."""
    return calc_margin(spec, 1.0, price, leverage=leverage, account_currency=account_currency, fx_rates=fx_rates, side=side)


def fallback_nautilus_margin_init(spec: dict | None, *, leverage: float = 100.0) -> str:
    """Fallback `marginInit` string when reference price or FX conversion is unavailable.

    Only MQL5 modes scaled by account leverage (`CALC_FOREX`, `CALC_CFDLEVERAGE`) divide by `leverage`.
    """
    cfd = spec or {}
    calc_mode = int(cfd.get("calcMode", CALC_FOREX))
    if calc_mode == CALC_SERV_COLLATERAL:
        return "0.00000000"
    rate = _margin_rate_of(cfd, "buy")
    lev = max(float(leverage or 1.0), 1e-9)
    ratio = (rate / lev) if calc_mode in (CALC_FOREX, CALC_CFDLEVERAGE) else rate
    return f"{max(ratio, 0.0):.8f}"


def _algebraic_margin_ratio(
    spec: dict,
    price: float,
    *,
    calc_mode: int,
    lev: float,
    margin_rate: float,
    contract_size: float,
    base_ccy: str,
    profit_ccy: str,
    margin_ccy: str,
    same_margin_profit: bool,
) -> float | None:
    """Exact algebraic ratio when margin currency matches profit currency or cancels against base via price."""
    if calc_mode == CALC_FOREX:
        if margin_ccy == base_ccy:
            return margin_rate / lev
        if margin_ccy == profit_ccy:
            return margin_rate / (lev * price)
    elif calc_mode == CALC_FOREX_NO_LEVERAGE:
        if margin_ccy == base_ccy:
            return margin_rate
        if margin_ccy == profit_ccy:
            return margin_rate / price
    elif calc_mode == CALC_CFDLEVERAGE:
        if same_margin_profit:
            return margin_rate / lev
    elif calc_mode in _CFD_UNLEVERAGED_MODES:
        if same_margin_profit:
            return margin_rate
    elif calc_mode == CALC_CFDINDEX:
        tick_size = float(spec.get("tickSize") or 0.0)
        tick_value = float(spec.get("tickValue") or 0.0)
        tick_value_ccy = (spec.get("tickValueCurrency") or "").strip().upper()
        if not (tick_value_ccy and tick_size > 0 and tick_value > 0) and same_margin_profit:
            return margin_rate
    elif calc_mode in _FUTURES_LIKE_MODES:
        margin_initial = float(spec.get("marginInitial") or 0.0)
        if margin_initial > 0:
            if margin_ccy == profit_ccy and contract_size > 0:
                return (margin_initial * margin_rate) / (contract_size * price)
        elif same_margin_profit:
            return margin_rate / lev
    return None


def effective_nautilus_margin_init(
    spec: dict,
    price: float,
    *,
    leverage: float = 100.0,
    account_currency: str = "USD",
    fx_rates: dict[str, float] | None = None,
) -> Decimal:
    """Fraction of notional (`margin / (contract_size * price)`) for Nautilus `StandardMarginModel` so Nautilus locks exact MQL5 margin."""
    if price <= 0:
        return Decimal(fallback_nautilus_margin_init(spec, leverage=leverage))
    calc_mode = int(spec.get("calcMode", CALC_FOREX))
    if calc_mode == CALC_SERV_COLLATERAL:
        return Decimal("0.00000000")
    lev = max(float(leverage or 1.0), 1e-9)
    margin_rate = _margin_rate_of(spec, "buy")
    contract_size = float(spec.get("contractSize", 100_000.0))
    base_ccy = (spec.get("currencyBase") or "").upper()
    raw_profit_ccy = (spec.get("currencyProfit") or "").strip().upper()
    profit_ccy = raw_profit_ccy or account_currency.upper()
    margin_ccy = (spec.get("currencyMargin") or base_ccy or account_currency).upper()
    same_margin_profit = bool(raw_profit_ccy) and margin_ccy == profit_ccy
    exact = _algebraic_margin_ratio(
        spec,
        price,
        calc_mode=calc_mode,
        lev=lev,
        margin_rate=margin_rate,
        contract_size=contract_size,
        base_ccy=base_ccy,
        profit_ccy=profit_ccy,
        margin_ccy=margin_ccy,
        same_margin_profit=same_margin_profit,
    )
    if exact is not None:
        return Decimal(f"{max(exact, 0.0):.8f}")
    rates = dict(fx_rates or {})
    if base_ccy and profit_ccy:
        rates.setdefault(f"{base_ccy}{profit_ccy}", float(price))
    notional_acct = fx_convert(contract_size * price, profit_ccy, account_currency, rates)
    if notional_acct <= 0:
        return Decimal(fallback_nautilus_margin_init(spec, leverage=leverage))
    margin_acct = calc_margin_per_lot(spec, price, leverage=leverage, account_currency=account_currency, fx_rates=rates)
    ratio = max(margin_acct / notional_acct, 0.0)
    return Decimal(f"{ratio:.8f}")


# --------------------------------------------------------------------------- Nautilus Cfd Instrument, FeeModel & FillModel
def _asset_class(name: str):
    from nautilus_trader.model import AssetClass

    mapping = {
        "fx": AssetClass.FX,
        "precious_metal": AssetClass.COMMODITY,
        "commodity": AssetClass.COMMODITY,
        "index": AssetClass.INDEX,
        "equity": AssetClass.EQUITY,
        "crypto": AssetClass.CRYPTOCURRENCY,
    }
    return mapping.get((name or "").lower(), AssetClass.FX)


def build_cfd_instrument(item: dict):
    """Construct a Nautilus `Cfd` instrument from frozen CFD `item` terms."""
    from nautilus_trader.model import Cfd, Currency, InstrumentId, Price, Quantity, Symbol

    cfd = item["cfd"]
    iid = InstrumentId.from_str(item["id"])
    price_precision = int(item["pricePrecision"])
    size_precision = int(item["sizePrecision"])
    contract_size = float(cfd.get("contractSize", 100_000.0))
    vol_min = float(cfd.get("volumeMin", 0.01))
    vol_max = float(cfd.get("volumeMax", 1000.0))
    min_units = lots_to_units(vol_min, contract_size)
    max_units = lots_to_units(vol_max, contract_size)
    quote_ccy = Currency.from_str(item["currency"])
    base_code = cfd.get("currencyBase") or item.get("baseCurrency")
    base_ccy = Currency.from_str(base_code) if base_code and len(str(base_code)) in (3, 4) else None
    margin_init = Decimal(str(item.get("marginInit", "0.01")))
    # Nautilus locks `margin_maint` for open positions; MT5 locks full initial margin on open positions.
    margin_maint = Decimal(str(item.get("marginMaint", str(margin_init))))
    info = {
        "cfd": cfd,
        "timezone": item.get("timezone") or "UTC",
        "dayStart": item.get("dayStart") or "00:00",
        "commission_per_lot": float(item.get("commissionPerLot", 0.0)),
    }
    return Cfd(
        instrument_id=iid,
        raw_symbol=Symbol(item.get("symbol", iid.symbol.value)),
        asset_class=_asset_class(item.get("assetClass", "fx")),
        quote_currency=quote_ccy,
        base_currency=base_ccy,
        price_precision=price_precision,
        size_precision=size_precision,
        price_increment=Price.from_str(item["priceIncrement"]),
        size_increment=Quantity.from_str(item["sizeIncrement"]),
        lot_size=Quantity.from_str(format(Decimal(str(contract_size)), f".{size_precision}f")),
        min_quantity=Quantity.from_str(format(Decimal(str(min_units)), f".{size_precision}f")),
        max_quantity=Quantity.from_str(format(Decimal(str(max_units)), f".{size_precision}f")),
        margin_init=margin_init,
        margin_maint=margin_maint,
        ts_event=0,
        ts_init=0,
        info=info,
    )


def _stop_triggered(is_buy: bool, best_bid, best_ask, trig) -> bool:
    if is_buy:
        return best_ask is not None and best_ask >= trig
    return best_bid is not None and best_bid <= trig


def _resolve_fill_base_price(order, kind: str, is_buy: bool, best_bid, best_ask, *, m1_mode: bool, slip: float):
    if m1_mode and kind == "STOP_MARKET":
        trig = getattr(order, "trigger_price", None)
        if trig is None or not _stop_triggered(is_buy, best_bid, best_ask, trig):
            return None
        return trig
    if slip > 0.0:
        if kind == "STOP_MARKET":
            trig = getattr(order, "trigger_price", None)
            if trig is not None and not _stop_triggered(is_buy, best_bid, best_ask, trig):
                return None
        return best_ask if is_buy else best_bid
    return None


def _apply_adverse_slippage(instrument, order, base_px, is_buy: bool, slip: float, *, on_step_fn, ledger, clock_fn):
    raw_base = float(base_px.as_double())
    if slip <= 0.0 or raw_base <= 0.0:
        return base_px
    step = Decimal(str(instrument.price_increment))
    moved = raw_base * (1.0 + slip) if is_buy else raw_base * (1.0 - slip)
    fill_px = on_step_fn(instrument, moved, step, rounding=ROUND_CEILING if is_buy else ROUND_FLOOR)
    if ledger is not None:
        realized = abs(float(fill_px.as_double()) - raw_base) / raw_base
        ledger.orders[str(order.client_order_id)] = {
            "base": raw_base,
            "spread": realized,
            "impact": 0.0,
            "instrument": str(instrument.id),
            "time": int(clock_fn()) if clock_fn is not None else int(getattr(order, "ts_init", 0) or 0),
            "side": "BUY" if is_buy else "SELL",
        }
    return fill_px


def cfd_fill_model(
    *,
    m1_mode: bool = False,
    slippage_bps: float = 0.0,
    ledger=None,
    clock_fn=None,
):
    """FillModel for CFD execution: supports M1 exact-trigger STOP_MARKET matching and optional adverse slippage.

    When `slippage_bps > 0`, MARKET and triggered stop/MIT orders fill adversely by `slippage_bps` basis points
    rounded away from the trader to `instrument.price_increment`. Passive LIMIT orders fill without slippage.
    When `slippage_bps <= 0`, zero slippage is applied.
    """
    if "native.strategy_costs" in sys.modules:
        on_step = sys.modules["native.strategy_costs"].on_step
    else:
        from .strategy_costs import on_step
    from nautilus_trader.execution import FillModel
    from nautilus_trader.model import BookOrder, BookType, OrderBook, OrderSide, Quantity

    slip = max(float(slippage_bps or 0.0), 0.0) / 1e4

    class CfdFillModel(FillModel):
        def is_limit_filled(self):
            return True

        def is_slipped(self):
            return False

        def fill_limit_inside_spread(self):
            return False

        def get_orderbook_for_fill_simulation(self, instrument, order, best_bid, best_ask):
            kind = str(order.order_type).rsplit(".", 1)[-1]
            if kind not in _SLIPPED_ORDER_KINDS:
                return None
            is_buy = order.side == OrderSide.BUY
            base_px = _resolve_fill_base_price(order, kind, is_buy, best_bid, best_ask, m1_mode=m1_mode, slip=slip)
            if base_px is None:
                return None
            fill_px = _apply_adverse_slippage(
                instrument, order, base_px, is_buy, slip, on_step_fn=on_step, ledger=ledger, clock_fn=clock_fn,
            )
            book = OrderBook(instrument.id, BookType.L2_MBP)
            opp = OrderSide.SELL if is_buy else OrderSide.BUY
            book.add(BookOrder(opp, fill_px, Quantity.from_str(str(order.leaves_qty)), 1), 0, 0, 0)
            return book

    return CfdFillModel()


def cfd_m1_fill_model(slippage_bps: float = 0.0, ledger=None, clock_fn=None):
    """FillModel for M1 OHLC fast mode with optional adverse slippage."""
    return cfd_fill_model(m1_mode=True, slippage_bps=slippage_bps, ledger=ledger, clock_fn=clock_fn)


def cfd_fee_model(
    commission_per_lot: float,
    account_currency: str,
    contract_sizes: dict[str, float],
):
    """Nautilus `FeeModel` charging flat per-lot commission in `account_currency` (default 0)."""
    from nautilus_trader.execution import FeeModel
    from nautilus_trader.model import Currency, Money

    per_lot = float(commission_per_lot or 0.0)
    ccy = Currency.from_str(account_currency)
    zero = Money(Decimal("0"), ccy)

    class CfdCommissionModel(FeeModel):
        def get_commission(self, order, fill_quantity, fill_px, instrument):
            if per_lot <= 0.0:
                return zero
            cs = contract_sizes.get(str(instrument.id), 1.0)
            fill_lots = float(fill_quantity.as_double()) / float(cs) if cs else 0.0
            comm = fill_lots * per_lot
            if abs(comm) <= 1e-12:
                return zero
            return Money(Decimal(f"{comm:.8f}"), ccy)

    return CfdCommissionModel()
