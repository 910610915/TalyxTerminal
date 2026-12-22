"""Core data structures and integer constants for the pure-Python 4-phase ClockEngine.

Designed for zero per-bar object allocation in the hot loop:
- Integer constants for sides, order types, statuses, TIF, trigger basis, and capital models.
- ``__slots__`` on every runtime structure and reusable ``BarView`` / ``BarsSlice`` views.
- Upgrade seams preserved: ``(symbol_idx, position_side)`` position keying and
  ``cash: dict[str, float]`` multi-currency cash ledger.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# ── Integer enums (hot-path friendly) ─────────────────────────────────────────

class OrderSide:
    BUY: int = 1
    SELL: int = -1

    @staticmethod
    def label(side: int) -> str:
        return "Buy" if side == 1 else "Sell"


class PositionSide:
    NET: int = 0
    LONG: int = 1
    SHORT: int = -1


class OrderType:
    MARKET: int = 1
    LIMIT: int = 2
    STOP_MARKET: int = 3
    TAKE_PROFIT: int = 4
    STOP_LIMIT: int = 5

    _LABELS = {
        1: "Market",
        2: "Limit",
        3: "Stop market",
        4: "Take profit",
        5: "Stop limit",
    }

    @classmethod
    def label(cls, order_type: int) -> str:
        return cls._LABELS.get(order_type, "Market")


class OrderStatus:
    PENDING: int = 0
    OPEN: int = 1
    TRIGGERED: int = 2
    FILLED: int = 3
    PARTIALLY_FILLED: int = 4
    CANCELLED: int = 5
    REJECTED: int = 6
    EXPIRED: int = 7
    UNFILLED_AT_END: int = 8

    _LABELS = {
        0: "Open",
        1: "Open",
        2: "Triggered",
        3: "Filled",
        4: "Partly filled",
        5: "Canceled",
        6: "Rejected",
        7: "Expired",
        8: "Unfilled at end",
    }

    @classmethod
    def label(cls, status: int) -> str:
        return cls._LABELS.get(status, "Open")


class TimeInForce:
    GTC: int = 1
    GFD: int = 2
    IOC: int = 3

    @staticmethod
    def label(tif: int) -> str:
        if tif == 1:
            return "GTC"
        if tif == 2:
            return "GFD"
        return "IOC"


class TriggerBasis:
    LAST: int = 0
    MARK: int = 1
    INDEX: int = 2

    @staticmethod
    def parse(value: str | int | None) -> int:
        if isinstance(value, int):
            return value
        text = (value or "last").strip().lower()
        if text == "mark":
            return TriggerBasis.MARK
        if text == "index":
            return TriggerBasis.INDEX
        return TriggerBasis.LAST


class CapitalModel:
    CASH: str = "cash"
    MARGIN_WALLET: str = "margin_wallet"
    STOCK_MARGIN: str = "stock_margin"


# ── Static instrument specification ───────────────────────────────────────────

@dataclass(slots=True)
class InstrumentSpec:
    """Immutable per-instrument specification derived from Market terms or plugin defaults."""

    symbol: str
    instrument_id: str = ""
    market: str = "US"  # CN | US | HK | CRYPTO_SPOT | CRYPTO_PERP | FX
    asset_class: str = "equity"  # equity | fund | etf | crypto | fx | metal
    currency: str = "USD"
    timezone: str = "UTC"
    day_start: str = "00:00"
    calendar_id: str = "24_7"

    # Lot & tick sizing
    min_qty: float = 1.0
    qty_step: float = 1.0
    odd_lot_sell_only: bool = False
    odd_lot_sell_all: bool = False
    price_tick: float = 0.01
    contract_multiplier: float = 1.0

    # Market-specific metadata (from Market terms)
    board: str = "main"  # CN: main | star | bse | chinext | fund
    spread_table: str = "01"  # HK: 01 (Part A), 03 (Part B), 05 (Part D)
    stamp_duty_enabled: bool = True
    tax_rounding: float | None = None
    sector: str = "Unknown"
    delisted_at_ns: int | None = None

    # Margin & leverage
    leverage: float = 1.0
    maintenance_margin_rate: float = 0.005  # perp default 0.5%; US stock long 0.25
    short_maintenance_rate: float = 0.30  # US/HK stock short MMR default 30%
    liquidation_enabled: bool = True

    # Costs
    maker_fee: float = 0.0
    taker_fee: float = 0.0
    commission_rate: float = 0.0
    commission_per_share: float = 0.0
    commission_min: float = 0.0
    commission_max_rate: float | None = None
    half_spread_bps: float = 0.0
    half_spread_abs: float = 0.0
    slippage_bps: float = 0.0
    impact_coeff: float = 0.0
    volume_cap_pct: float | None = None
    limit_through_ticks: int = 0
    borrow_rate_annual: float = 0.003  # 0.3% default short stock borrow
    margin_interest_rate_annual: float = 0.06  # 6% default margin loan interest

    # Tax schedule rows: list of (effective_from_iso, effective_until_iso | None, buy_rate, sell_rate)
    tax_schedule: tuple[tuple[str, str | None, float, float], ...] = ()
    tax_currency: str = ""
    # MT5 CFD contract & overnight swap fields (populated from Market terms.cfd)
    commission_per_lot: float = 0.0
    volume_max: float = 0.0
    cfd_point: float = 0.0
    cfd_tick_value: float = 0.0
    cfd_tick_value_currency: str = ""
    cfd_margin_rate: float = 0.0
    cfd_margin_initial: float = 0.0
    cfd_margin_maintenance: float = 0.0
    cfd_spread_points: float = 0.0
    cfd_swap_mode: int = 0
    cfd_swap_long: float = 0.0
    cfd_swap_short: float = 0.0
    cfd_swap_rollover_3days: int = 3
    cfd_swap_enabled: bool = True
    cfd_currency_base: str = ""
    cfd_currency_profit: str = ""
    cfd_currency_margin: str = ""
    cfd_calc_mode: int = 0
    cfd_chart_mode: str = "bid"

    def __post_init__(self) -> None:
        if not self.instrument_id:
            self.instrument_id = self.symbol


# ── Reusable per-bar views (zero allocation in core loop) ─────────────────────

class BarView:
    """Reusable single-symbol bar snapshot presented to strategies at Phase 4.

    All price fields (``open``, ``high``, ``low``, ``close``) equal the exact raw
    unadjusted prices on bar ``t`` (``P_pit(t | t) == raw(t)``).
    """

    __slots__ = (
        "symbol_idx",
        "symbol",
        "instrument_id",
        "bar_idx",
        "open_time_ns",
        "close_time_ns",
        "session_id",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "turnover",
        "mp",
        "mv",
        "mark_open",
        "mark_high",
        "mark_low",
        "mark_close",
        "index_open",
        "index_high",
        "index_low",
        "index_close",
        "is_valid",
    )

    def __init__(self, symbol_idx: int, symbol: str, instrument_id: str) -> None:
        self.symbol_idx = symbol_idx
        self.symbol = symbol
        self.instrument_id = instrument_id
        self.bar_idx = -1
        self.open_time_ns = 0
        self.close_time_ns = 0
        self.session_id = 0
        self.open = 0.0
        self.high = 0.0
        self.low = 0.0
        self.close = 0.0
        self.volume = 0.0
        self.turnover = 0.0
        self.mp = 1.0
        self.mv = 1.0
        self.mark_open = float("nan")
        self.mark_high = float("nan")
        self.mark_low = float("nan")
        self.mark_close = float("nan")
        self.index_open = float("nan")
        self.index_high = float("nan")
        self.index_low = float("nan")
        self.index_close = float("nan")
        self.is_valid = False

    @property
    def time_ms(self) -> int:
        return self.open_time_ns // 1_000_000

    @property
    def raw_open(self) -> float:
        return self.open

    @property
    def raw_high(self) -> float:
        return self.high

    @property
    def raw_low(self) -> float:
        return self.low

    @property
    def raw_close(self) -> float:
        return self.close


class BarsSlice:
    """Reusable LAZY multi-symbol mapping of ``symbol -> BarView`` for Phase 4 ``on_bars``.

    Populates ``BarView`` fields on demand only when the strategy reads ``bars``,
    avoiding O(S) attribute copies on bars skipped by rebalance cadence or indicator warmup.
    """

    __slots__ = (
        "_data",
        "_by_symbol",
        "_views",
        "_valid_symbols",
        "_populated_bar",
        "bar_idx",
        "open_time_ns",
        "close_time_ns",
    )

    def __init__(self, views: list[BarView], data: Any = None) -> None:
        self._data = data
        self._views = views
        self._by_symbol = {v.symbol: v for v in views}
        self._valid_symbols: list[str] = []
        self._populated_bar = -1
        self.bar_idx = -1
        self.open_time_ns = 0
        self.close_time_ns = 0

    def _ensure_populated(self) -> None:
        t = self.bar_idx
        if self._populated_bar == t or t < 0 or self._data is None:
            return
        self._populated_bar = t
        data = self._data
        open_ns = self.open_time_ns
        close_ns = self.close_time_ns
        valid_row = data.valid[t]
        ro, rh, rl, rc = data.raw_open[t], data.raw_high[t], data.raw_low[t], data.raw_close[t]
        rv, rt = data.raw_volume[t], data.raw_turnover[t]
        sess_r = data.session_ids[t]
        has_mark = data.mark_close is not None
        has_index = data.index_close is not None
        bar_open_2d = data.bar_open_times_ns
        bar_close_2d = data.bar_close_times_ns
        valid_syms = self._valid_symbols
        valid_syms.clear()
        views = self._views
        for s in range(data._n_symbols):
            bv = views[s]
            bv.bar_idx = t
            bv.open_time_ns = int(bar_open_2d[t, s]) if bar_open_2d is not None else open_ns
            bv.close_time_ns = int(bar_close_2d[t, s]) if bar_close_2d is not None else close_ns
            bv.session_id = int(sess_r[s])
            if valid_row[s]:
                bv.is_valid = True
                bv.open = float(ro[s])
                bv.high = float(rh[s])
                bv.low = float(rl[s])
                bv.close = float(rc[s])
                bv.volume = float(rv[s])
                bv.turnover = float(rt[s])
                # A current bar is already in its own price and quantity units.
                bv.mp = bv.mv = 1.0
                if has_mark:
                    bv.mark_open = float(data.mark_open[t, s])
                    bv.mark_high = float(data.mark_high[t, s])
                    bv.mark_low = float(data.mark_low[t, s])
                    bv.mark_close = float(data.mark_close[t, s])
                if has_index:
                    bv.index_open = float(data.index_open[t, s])
                    bv.index_high = float(data.index_high[t, s])
                    bv.index_low = float(data.index_low[t, s])
                    bv.index_close = float(data.index_close[t, s])
                valid_syms.append(bv.symbol)
            else:
                bv.is_valid = False

    def __getitem__(self, symbol: str) -> BarView:
        self._ensure_populated()
        return self._by_symbol[symbol]

    def get(self, symbol: str, default: Any = None) -> BarView | Any:
        self._ensure_populated()
        v = self._by_symbol.get(symbol)
        if v is None or not v.is_valid:
            return default
        return v

    def __contains__(self, symbol: object) -> bool:
        if not isinstance(symbol, str):
            return False
        self._ensure_populated()
        v = self._by_symbol.get(symbol)
        return v is not None and v.is_valid

    def __len__(self) -> int:
        self._ensure_populated()
        return len(self._valid_symbols)

    def __iter__(self):
        self._ensure_populated()
        return iter(self._valid_symbols)

    def items(self):
        self._ensure_populated()
        by_sym = self._by_symbol
        for sym in self._valid_symbols:
            yield sym, by_sym[sym]

    def values(self):
        self._ensure_populated()
        by_sym = self._by_symbol
        for sym in self._valid_symbols:
            yield by_sym[sym]

    def keys(self):
        self._ensure_populated()
        return list(self._valid_symbols)


# ── Orders, Fills, Positions, Trades, Events ──────────────────────────────────

class Order:
    """Active or historical order inside ClockEngine."""

    __slots__ = (
        "order_id",
        "symbol_idx",
        "symbol",
        "side",
        "position_side",
        "order_type",
        "qty",
        "filled_qty",
        "limit_price",
        "trigger_price",
        "tif",
        "reduce_only",
        "trigger_basis",
        "status",
        "created_bar",
        "active_bar",
        "created_time_ns",
        "filled_bar",
        "filled_time_ns",
        "avg_fill_price",
        "tag",
        "reason",
        "oco_group",
        "parent_id",
        "stop_loss",
        "take_profit",
        "stop_limit_price",
        "stop_trigger_basis",
        "is_strategy_risk_order",
        "fill_on",
        "target_weight",
        "target_value",
        "is_full_close",
        "is_delisting_exit",
        "is_liquidation",
        "converted_from_stop_limit",
    )

    def __init__(
        self,
        *,
        order_id: int,
        symbol_idx: int,
        symbol: str,
        side: int,
        order_type: int,
        qty: float,
        limit_price: float = 0.0,
        trigger_price: float = 0.0,
        tif: int = TimeInForce.GTC,
        reduce_only: bool = False,
        trigger_basis: int = TriggerBasis.LAST,
        position_side: int = PositionSide.NET,
        created_bar: int = -1,
        created_time_ns: int = 0,
        tag: str = "",
        oco_group: int = 0,
        parent_id: int = 0,
        stop_loss: float = 0.0,
        take_profit: float = 0.0,
        stop_limit_price: float = 0.0,
        stop_trigger_basis: int = TriggerBasis.LAST,
        is_strategy_risk_order: bool = False,
        fill_on: str = "nextOpen",
        target_weight: float | None = None,
        target_value: float | None = None,
        is_full_close: bool = False,
        is_delisting_exit: bool = False,
        is_liquidation: bool = False,
    ) -> None:
        self.order_id = order_id
        self.symbol_idx = symbol_idx
        self.symbol = symbol
        self.side = side
        self.position_side = position_side
        self.order_type = order_type
        self.qty = qty
        self.filled_qty = 0.0
        self.limit_price = limit_price
        self.trigger_price = trigger_price
        self.tif = tif
        self.reduce_only = reduce_only
        self.trigger_basis = trigger_basis
        self.status = OrderStatus.OPEN
        self.created_bar = created_bar
        self.active_bar = created_bar + 1
        self.created_time_ns = created_time_ns
        self.filled_bar = -1
        self.filled_time_ns = 0
        self.avg_fill_price = 0.0
        self.tag = tag
        self.reason = ""
        self.oco_group = oco_group
        self.parent_id = parent_id
        self.stop_loss = stop_loss
        self.take_profit = take_profit
        self.stop_limit_price = stop_limit_price
        self.stop_trigger_basis = stop_trigger_basis
        self.is_strategy_risk_order = is_strategy_risk_order
        self.fill_on = fill_on
        self.target_weight = target_weight
        self.target_value = target_value
        self.is_full_close = is_full_close
        self.is_delisting_exit = is_delisting_exit
        self.is_liquidation = is_liquidation
        self.converted_from_stop_limit = False

    @property
    def remaining_qty(self) -> float:
        return max(0.0, self.qty - self.filled_qty)


class Fill:
    """Executed fill record (stores exact ``bar_open_time_ns`` for Chart alignment)."""

    __slots__ = (
        "fill_id",
        "order_id",
        "symbol_idx",
        "symbol",
        "side",
        "position_side",
        "qty",
        "price",
        "base_price",
        "bar_idx",
        "bar_open_time_ns",
        "fill_time_ns",
        "fee",
        "tax",
        "spread_cost",
        "impact_cost",
        "tag",
        "is_liquidation",
    )

    def __init__(
        self,
        *,
        fill_id: int,
        order_id: int,
        symbol_idx: int,
        symbol: str,
        side: int,
        position_side: int,
        qty: float,
        price: float,
        base_price: float,
        bar_idx: int,
        bar_open_time_ns: int,
        fill_time_ns: int,
        fee: float,
        tax: float,
        spread_cost: float,
        impact_cost: float,
        tag: str,
        is_liquidation: bool,
    ) -> None:
        self.fill_id = fill_id
        self.order_id = order_id
        self.symbol_idx = symbol_idx
        self.symbol = symbol
        self.side = side
        self.position_side = position_side
        self.qty = qty
        self.price = price
        self.base_price = base_price
        self.bar_idx = bar_idx
        self.bar_open_time_ns = bar_open_time_ns
        self.fill_time_ns = fill_time_ns
        self.fee = fee
        self.tax = tax
        self.spread_cost = spread_cost
        self.impact_cost = impact_cost
        self.tag = tag
        self.is_liquidation = is_liquidation


class Position:
    """Mutable live position state keyed by ``(symbol_idx, position_side)``."""

    __slots__ = (
        "symbol_idx",
        "symbol",
        "position_side",
        "qty",
        "avg_entry_price",
        "cost_basis",
        "trade_invested",
        "excursion_anchor",
        "sellable_qty",
        "locked_short_proceeds",
        "entry_bar",
        "entry_time_ns",
        "entry_bar_open_ns",
        "peak_qty",
        "mae",
        "mfe",
        "trade_fees",
        "trade_tax",
        "trade_spread",
        "trade_impact",
        "trade_funding",
        "trade_swap",
        "trade_borrow",
        "trade_dividends",
        "trade_cash_in_lieu",
        "trade_realized_partial",
        "last_valid_price",
        "last_valid_bar",
        "last_valid_fx",
        "stale_trading_days",
        "interest_halted",
        "interest_halted_warned",
        "entry_tag",
    )

    def __init__(self, symbol_idx: int, symbol: str, position_side: int = PositionSide.NET) -> None:
        self.symbol_idx = symbol_idx
        self.symbol = symbol
        self.position_side = position_side
        self.qty = 0.0
        self.avg_entry_price = 0.0
        self.cost_basis = 0.0
        self.trade_invested = 0.0
        self.excursion_anchor = 0.0
        self.sellable_qty = 0.0
        self.locked_short_proceeds = 0.0
        self.entry_bar = -1
        self.entry_time_ns = 0
        self.entry_bar_open_ns = 0
        self.peak_qty = 0.0
        self.mae = 0.0
        self.mfe = 0.0
        self.trade_fees = 0.0
        self.trade_tax = 0.0
        self.trade_spread = 0.0
        self.trade_impact = 0.0
        self.trade_funding = 0.0
        self.trade_swap = 0.0
        self.trade_borrow = 0.0
        self.trade_dividends = 0.0
        self.trade_cash_in_lieu = 0.0
        self.trade_realized_partial = 0.0
        self.last_valid_price = 0.0
        self.last_valid_bar = -1
        self.last_valid_fx = 1.0
        self.stale_trading_days = 0
        self.interest_halted = False
        self.interest_halted_warned = False
        self.entry_tag = ""

    def reset_trade_state(self) -> None:
        self.qty = 0.0
        self.avg_entry_price = 0.0
        self.cost_basis = 0.0
        self.trade_invested = 0.0
        self.excursion_anchor = 0.0
        self.sellable_qty = 0.0
        self.locked_short_proceeds = 0.0
        self.entry_bar = -1
        self.entry_time_ns = 0
        self.entry_bar_open_ns = 0
        self.peak_qty = 0.0
        self.mae = 0.0
        self.mfe = 0.0
        self.trade_fees = 0.0
        self.trade_tax = 0.0
        self.trade_spread = 0.0
        self.trade_impact = 0.0
        self.trade_funding = 0.0
        self.trade_swap = 0.0
        self.trade_borrow = 0.0
        self.trade_dividends = 0.0
        self.trade_cash_in_lieu = 0.0
        self.trade_realized_partial = 0.0
        self.entry_tag = ""


@dataclass(slots=True)
class TradeRecord:
    """Completed or open-at-end round-trip trade record."""

    trade_id: int
    symbol_idx: int
    symbol: str
    instrument_id: str
    side: str  # "Long" | "Short"
    entry_bar: int
    exit_bar: int | None
    entry_time_ns: int
    exit_time_ns: int | None
    entry_price: float
    exit_price: float | None
    mark_price: float | None
    qty: float
    pnl: float
    ret: float | None
    fees: float
    spread: float
    impact: float
    funding: float
    borrow: float
    dividends: float
    cash_in_lieu: float
    mae: float
    mfe: float
    bars: int
    days: float
    exit_by: str
    swap: float = 0.0
    tax: float = 0.0


@dataclass(slots=True)
class CorporateAction:
    """Normalized corporate action event applied at ``on_session_open`` of ``ex_session_id``."""

    symbol_idx: int
    ex_date: str  # YYYY-MM-DD
    ex_session_id: int  # date.fromisoformat(ex_date).toordinal()
    ex_time_ns: int
    split_ratio: float = 1.0  # post-split shares / pre-split shares (e.g. 1.5 for 1.5:1)
    cash_dividend: float = 0.0  # cash per PRE-split share
    dividend_factor: float = 1.0
    source: str = "action"  # action | etf_reverse_split | etf_inferred_dividend | etf_inferred_split
    warning: str | None = None
    severity: str = "info"  # info | warn | strong


@dataclass(slots=True)
class FundingEvent:
    """Single perpetual funding settlement event."""

    symbol_idx: int
    time_ns: int
    rate: float
    mark_price: float  # required to value a held position


@dataclass(slots=True)
class LedgerEntry:
    """Cash adjustment entry (funding, margin/borrow interest, dividend, cash-in-lieu)."""

    time_ns: int
    bar_idx: int
    symbol_idx: int
    symbol: str
    kind: str  # funding | borrow | margin_interest | dividend | short_dividend | cash_in_lieu | short_cash_in_lieu
    amount: float  # signed cash impact (+ credit, - debit) OR cost convention tracked clearly
    currency: str
    rate: float = 0.0
    detail: str = ""


@dataclass(slots=True)
class EngineConfig:
    """Runtime execution configuration for ClockEngine."""

    initial_capital: float = 100_000.0
    currency: str = "USD"
    fill_mode: str = "nextOpen"  # nextOpen | nextClose
    shorting: str = "allowed"  # allowed | off
    max_position: float = 1.0
    cost_multiple: float = 1.0  # scales fees/spread/impact/slippage (keeps funding/dividends/swap at 1x)
    funding_enabled: bool = True
    swap_enabled: bool = True
    liquidation_enabled: bool = True
    annualization: int = 252
    lightweight: bool = False
    exit_at_end: bool = False
    trade_from_bar: int = 0  # warmup bars before trading/measuring
    default_trigger_basis: int = TriggerBasis.LAST
    risk_free_per_day: Any = 0.0
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class RunResult:
    """Output of a single ClockEngine run (lightweight or full)."""

    initial_capital: float
    final_equity: float
    currency: str
    annualization: int
    bankrupt: bool
    bankruptcy_deficit: float
    bankrupt_bar: int | None
    # Daily / bar-end equity timeline
    bar_open_times_ns: Any  # np.ndarray int64
    equity_curve: Any  # np.ndarray float64 (floored at 0.0)
    daily_times_ns: Any  # np.ndarray int64 (one per session)
    daily_equity: Any  # np.ndarray float64 (leading initial capital included)
    daily_returns: Any  # float64 daily returns
    # Scalar stats (from native/metrics.py)
    stats: dict[str, Any]
    costs: dict[str, Any]
    warnings: list[dict[str, Any]]
    # Detailed tables (empty in lightweight sweep mode)
    fills: list[Fill] = field(default_factory=list)
    orders: list[Order] = field(default_factory=list)
    trades: list[TradeRecord] = field(default_factory=list)
    ledger: list[LedgerEntry] = field(default_factory=list)
    plots: list[dict[str, Any]] = field(default_factory=list)
    user_stats: dict[str, float] = field(default_factory=dict)
    logs: list[dict[str, Any]] = field(default_factory=list)
    rebalances: list[dict[str, Any]] = field(default_factory=list)
    # Daily exposure & account arrays (full mode)
    gross_exposure: Any = None
    net_exposure: Any = None
    margin_used: Any = None
    maint_margin: Any = None
    cash_series: Any = None
    holdings_daily: Any = None  # (D, S) float64
    bar_close_times_ns: Any = None  # np.ndarray int64
    daily_known_times_ns: Any = None
    daily_close_times_ns: Any = None  # np.ndarray int64 (one per session)
    daily_session_ids: Any = None  # np.ndarray int32 (one per session)
    traded_notional: float = 0.0
    closed_pnls: list[float] = field(default_factory=list)
    intraday_metrics: dict[str, Any] = field(default_factory=dict)
