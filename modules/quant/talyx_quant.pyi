"""Type stubs for `talyx_quant` (imported as `q`) matching `quant_api/{strategy,research,notebook}.py`.

What the module provides at run time is re-exported in `talyx_quant.py`; this stub file describes
the public API for editor completion and static checking across strategies, signals, allocations,
and Python 3.13 notebooks.
"""
from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, TypeVar, overload

import numpy as np
import pandas as pd

_Literal = int | float | bool | str
_S = TypeVar("_S", bound=str)
_Table = pd.DataFrame
_Adjustment = Literal["raw", "split", "split_dividend"]
_TimingRule = Literal["closeAt", "openAt"]
_NonTradingDay = Literal["previous_close", "error"]
_SnapshotKind = Literal["signal", "strategy_returns"]


# --- static AST parameter declarations (quant_api/research.py) ----------------------------------------------------------
@overload
def param(
    name: str,
    default: bool,
    *,
    min: None = None,
    max: None = None,
    step: None = None,
    label: str | None = None,
    help: str | None = None,
    group: str | None = None,
    show_if: Mapping[str, _Literal] | None = None,
    unit: str | None = None,
) -> bool: ...
@overload
def param(
    name: str,
    default: int,
    *,
    min: int | float | None = None,
    max: int | float | None = None,
    step: int | float | None = None,
    label: str | None = None,
    help: str | None = None,
    group: str | None = None,
    show_if: Mapping[str, _Literal] | None = None,
    unit: str | None = None,
) -> int: ...
@overload
def param(
    name: str,
    default: float,
    *,
    min: int | float | None = None,
    max: int | float | None = None,
    step: int | float | None = None,
    label: str | None = None,
    help: str | None = None,
    group: str | None = None,
    show_if: Mapping[str, _Literal] | None = None,
    unit: str | None = None,
) -> float: ...
@overload
def param(
    name: str,
    default: str,
    *,
    min: None = None,
    max: None = None,
    step: None = None,
    label: str | None = None,
    help: str | None = None,
    group: str | None = None,
    show_if: Mapping[str, _Literal] | None = None,
    unit: str | None = None,
) -> str: ...
def choice(
    name: str,
    default: _S,
    options: Sequence[_S | tuple[_S, str]],
    *,
    label: str | None = None,
    help: str | None = None,
    group: str | None = None,
    show_if: Mapping[str, _Literal] | None = None,
) -> _S:
    """Declare a fixed-option parameter; `options` is `[value, ...]` or `[(value, label), ...]`."""
@overload
def pick(
    name: str,
    default: dict[str, Any] | None = None,
    *,
    kinds: Sequence[str] = ("signal",),
    multiple: Literal[False] = False,
    label: str | None = None,
    help: str | None = None,
    group: str | None = None,
    show_if: Mapping[str, _Literal] | None = None,
) -> dict[str, Any] | None: ...
@overload
def pick(
    name: str,
    default: list[dict[str, Any]] | None = None,
    *,
    kinds: Sequence[str] = ("signal",),
    multiple: Literal[True],
    label: str | None = None,
    help: str | None = None,
    group: str | None = None,
    show_if: Mapping[str, _Literal] | None = None,
) -> list[dict[str, Any]]: ...
def table(
    name: str,
    default: list[dict[str, _Literal]],
    *,
    columns: Sequence[str] | None = None,
    label: str | None = None,
    help: str | None = None,
    group: str | None = None,
    show_if: Mapping[str, _Literal] | None = None,
) -> list[dict[str, _Literal]]:
    """Declare a small fixed-column table parameter."""
def _bind_parameters(overrides: Mapping[str, Any] | None) -> None: ...


# --- frozen research data, 47 operators, Alpha158 & allocation (quant_api/research.py) ----------------------------------
class ResearchData:
    """Frozen bar panel with raw OHLCV, exact adjustment multipliers (`mp`/`mv`), and real `turnover`/`vwap`."""

    readable: bool
    bars: pd.DataFrame
    info: dict[str, Any]
    adjustment: str
    def __init__(
        self,
        bars: pd.DataFrame,
        info: dict[str, Any],
        extras: Mapping[str, Any] | None = None,
        *,
        adjustment: _Adjustment = "split_dividend",
    ) -> None: ...
    @property
    def raw_open(self) -> pd.DataFrame: ...
    @property
    def raw_high(self) -> pd.DataFrame: ...
    @property
    def raw_low(self) -> pd.DataFrame: ...
    @property
    def raw_close(self) -> pd.DataFrame: ...
    @property
    def raw_volume(self) -> pd.DataFrame: ...
    @property
    def open(self) -> pd.DataFrame: ...
    @property
    def high(self) -> pd.DataFrame: ...
    @property
    def low(self) -> pd.DataFrame: ...
    @property
    def close(self) -> pd.DataFrame: ...
    @property
    def volume(self) -> pd.DataFrame: ...
    @property
    def turnover(self) -> pd.DataFrame:
        """Real reported trading turnover (`NaN` where the market source lacks real turnover)."""
    @property
    def buy_volume(self) -> pd.DataFrame:
        """Taker buy volume per bar (`NaN` when not provided by Market)."""
    @property
    def sell_volume(self) -> pd.DataFrame:
        """Taker sell volume per bar (`NaN` when not provided by Market)."""
    @property
    def delta(self) -> pd.DataFrame:
        """Order-flow volume delta (`buy_volume - sell_volume`)."""
    @property
    def spread(self) -> pd.DataFrame:
        """Bar bid-ask spread (`NaN` when not provided by Market)."""
    @property
    def liq_long(self) -> pd.DataFrame:
        """Causal bar-aligned long liquidations in USD (`0.0` when covered and quiet, `NaN` when uncovered)."""
    @property
    def liq_short(self) -> pd.DataFrame:
        """Causal bar-aligned short liquidations in USD (`0.0` when covered and quiet, `NaN` when uncovered)."""
    @property
    def liq_total(self) -> pd.DataFrame:
        """Causal bar-aligned total liquidations in USD (`liq_long + liq_short`)."""
    @property
    def liq_net(self) -> pd.DataFrame:
        """Causal bar-aligned net liquidation flow in USD (`liq_short - liq_long`)."""
    @property
    def liq_count(self) -> pd.DataFrame:
        """Causal bar-aligned liquidation event count (tick-covered bars only; `NaN` for periodic aggregators)."""
    def extra(self, name: str) -> Any:
        """Return a frozen auxiliary payload (e.g. `open_interest`, `long_short_account_ratio`, `derived_value`)."""
    @property
    def amount(self) -> pd.DataFrame:
        """Dollar volume: real `turnover` when present and positive, else `raw_close * raw_volume`."""
    @property
    def vwap(self) -> pd.DataFrame:
        """Real turnover-based VWAP in adjusted coordinates (`NaN` when real turnover is absent, degenerate, or out of `[low, high]`)."""
    @property
    def size(self) -> pd.DataFrame:
        """Market value (`raw_close * shares`) where shares are loaded, else 30-bar rolling mean `amount`."""
    @property
    def shares(self) -> pd.DataFrame: ...
    @property
    def industry(self) -> pd.DataFrame: ...
    @property
    def fundamentals(self) -> dict[str, pd.DataFrame]:
        """Aligned point-in-time wide DataFrames for all 37 canonical financial metrics (plus declared raw aliases)."""
    @property
    def timeframe(self) -> str: ...
    @property
    def annualization(self) -> float: ...
    @property
    def instruments(self) -> list[dict[str, Any]]: ...


ALPHA158_NAMES: tuple[str, ...]

def alpha158(data: ResearchData, *, only: list[str] | None = None) -> dict[str, pd.DataFrame]:
    """Compute the 157-column Alpha158 feature set (`VWAP0` excluded) on `ResearchData`."""

def compute_real_vwap(
    turnover: np.ndarray,
    raw_volume: np.ndarray,
    raw_close: np.ndarray,
    raw_low: np.ndarray,
    raw_high: np.ndarray,
    adj_close: np.ndarray,
    *,
    source_names: Sequence[str] | None = None,
    venue_ids: Sequence[str] | None = None,
    asset_classes: Sequence[str] | None = None,
) -> np.ndarray: ...

def allocate(
    settings: dict[str, Any],
    returns: pd.DataFrame | None = None,
    *,
    weights_fn: Callable[..., pd.Series] | None = None,
    estimator: Any = None,
    benchmark: pd.Series | None = None,
    risk_free: float | pd.Series = 0.0,
) -> dict[str, Any]:
    """Run an allocation backtest using standard settings, a free `weights(returns_window, prev_weights, ctx=None)` function, or a skfolio estimator."""


class _Ops:
    """The 47 pure-vectorized causal formula operators (`native/formula.py`)."""

    def Ref(self, x: _Table | pd.Series | float, n: int) -> _Table: ...
    def Mean(self, x: _Table | pd.Series | float, n: int) -> _Table: ...
    def Sum(self, x: _Table | pd.Series | float, n: int) -> _Table: ...
    def Std(self, x: _Table | pd.Series | float, n: int) -> _Table: ...
    def Var(self, x: _Table | pd.Series | float, n: int) -> _Table: ...
    def Skew(self, x: _Table | pd.Series | float, n: int) -> _Table: ...
    def Kurt(self, x: _Table | pd.Series | float, n: int) -> _Table: ...
    def Max(self, x: _Table | pd.Series | float, n: int) -> _Table: ...
    def Min(self, x: _Table | pd.Series | float, n: int) -> _Table: ...
    def Med(self, x: _Table | pd.Series | float, n: int) -> _Table: ...
    def Mad(self, x: _Table | pd.Series | float, n: int) -> _Table: ...
    def Slope(self, x: _Table | pd.Series | float, n: int) -> _Table: ...
    def Rsquare(self, x: _Table | pd.Series | float, n: int) -> _Table: ...
    def Resi(self, x: _Table | pd.Series | float, n: int) -> _Table: ...
    def Rank(self, x: _Table | pd.Series | float, n: int) -> _Table: ...
    def Count(self, x: _Table | pd.Series | float, n: int) -> _Table: ...
    def EMA(self, x: _Table | pd.Series | float, n: int) -> _Table: ...
    def WMA(self, x: _Table | pd.Series | float, n: int) -> _Table: ...
    def IdxMax(self, x: _Table | pd.Series | float, n: int) -> _Table: ...
    def IdxMin(self, x: _Table | pd.Series | float, n: int) -> _Table: ...
    def Delta(self, x: _Table | pd.Series | float, n: int) -> _Table: ...
    def Quantile(self, x: _Table | pd.Series | float, n: int, q: float) -> _Table: ...
    def Corr(self, x: _Table | pd.Series | float, y: _Table | pd.Series | float, n: int) -> _Table: ...
    def Cov(self, x: _Table | pd.Series | float, y: _Table | pd.Series | float, n: int) -> _Table: ...
    def CSRank(self, x: _Table | pd.Series | float) -> _Table: ...
    def CSZScore(self, x: _Table | pd.Series | float) -> _Table: ...
    def CSDemean(self, x: _Table | pd.Series | float) -> _Table: ...
    def IndRank(self, x: _Table | pd.Series | float) -> _Table: ...
    def Neutralize(self, x: _Table, industry: pd.DataFrame | pd.Series | None = None, size: _Table | None = None) -> _Table: ...
    def Abs(self, x: _Table | pd.Series | float) -> _Table: ...
    def Log(self, x: _Table | pd.Series | float) -> _Table: ...
    def Sign(self, x: _Table | pd.Series | float) -> _Table: ...
    def Power(self, x: _Table | pd.Series | float, q: float) -> _Table: ...
    def If(self, x: _Table | pd.Series | float, y: _Table | pd.Series | float, z: _Table | pd.Series | float) -> _Table: ...
    def Greater(self, x: _Table | pd.Series | float, y: _Table | pd.Series | float) -> _Table: ...
    def Less(self, x: _Table | pd.Series | float, y: _Table | pd.Series | float) -> _Table: ...
    def Gt(self, x: _Table | pd.Series | float, y: _Table | pd.Series | float) -> _Table: ...
    def Ge(self, x: _Table | pd.Series | float, y: _Table | pd.Series | float) -> _Table: ...
    def Lt(self, x: _Table | pd.Series | float, y: _Table | pd.Series | float) -> _Table: ...
    def Le(self, x: _Table | pd.Series | float, y: _Table | pd.Series | float) -> _Table: ...
    def Eq(self, x: _Table | pd.Series | float, y: _Table | pd.Series | float) -> _Table: ...
    def Ne(self, x: _Table | pd.Series | float, y: _Table | pd.Series | float) -> _Table: ...
    def And(self, x: _Table | pd.Series | float, y: _Table | pd.Series | float) -> _Table: ...
    def Or(self, x: _Table | pd.Series | float, y: _Table | pd.Series | float) -> _Table: ...
    def Not(self, x: _Table | pd.Series | float) -> _Table: ...
    def ChangeInstrument(self, name: str, x: _Table | pd.Series | float) -> _Table: ...
    def TResample(self, x: _Table | pd.Series | float, name: str) -> _Table: ...

ops: _Ops


# --- native pure-Python Strategy protocol & helpers (quant_api/strategy.py) ---------------------------------------------
class SeriesUnavailable(ValueError):
    """Raised when a run has no frozen values for a requested extra series and instrument."""

class OrderSide:
    BUY: int
    SELL: int
    @staticmethod
    def label(side: int) -> str: ...

class OrderType:
    MARKET: int
    LIMIT: int
    STOP_MARKET: int
    TAKE_PROFIT: int
    STOP_LIMIT: int
    TRAILING_STOP: int
    @classmethod
    def label(cls, order_type: int) -> str: ...

class OrderStatus:
    PENDING: int
    OPEN: int
    TRIGGERED: int
    FILLED: int
    PARTIALLY_FILLED: int
    CANCELLED: int
    REJECTED: int
    EXPIRED: int
    UNFILLED_AT_END: int
    @classmethod
    def label(cls, status: int) -> str: ...

class PositionSide:
    NET: int
    LONG: int
    SHORT: int
    @staticmethod
    def parse(value: str | int | None) -> int: ...

class TimeInForce:
    GTC: int
    GFD: int
    IOC: int
    @staticmethod
    def label(tif: int) -> str: ...

class TriggerBasis:
    LAST: int
    MARK: int
    INDEX: int
    @staticmethod
    def parse(value: str | int | None) -> int: ...

class BarView:
    symbol_idx: int
    symbol: str
    instrument_id: str
    bar_idx: int
    open_time_ns: int
    close_time_ns: int
    session_id: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    turnover: float
    buy_volume: float
    sell_volume: float
    delta: float
    spread: float
    mp: float
    mv: float
    mark_open: float
    mark_high: float
    mark_low: float
    mark_close: float
    index_open: float
    index_high: float
    index_low: float
    index_close: float
    is_valid: bool
    tick_count: int
    @property
    def time_ms(self) -> int: ...
    @property
    def raw_open(self) -> float: ...
    @property
    def raw_high(self) -> float: ...
    @property
    def raw_low(self) -> float: ...
    @property
    def raw_close(self) -> float: ...

class BarsSlice:
    bar_idx: int
    open_time_ns: int
    close_time_ns: int
    def __getitem__(self, symbol: str) -> BarView: ...
    def __contains__(self, symbol: object) -> bool: ...
    def __len__(self) -> int: ...
    def __iter__(self) -> Iterator[str]: ...
    def get(self, symbol: str, default: Any = None) -> BarView | Any: ...
    def keys(self) -> list[str]: ...
    def values(self) -> Iterator[BarView]: ...
    def items(self) -> Iterator[tuple[str, BarView]]: ...

class Order:
    order_id: int
    symbol_idx: int
    symbol: str
    side: int
    position_side: int
    position_id: int
    order_type: int
    qty: float
    filled_qty: float
    limit_price: float
    trigger_price: float
    trail_offset: float
    trail_pct: float
    post_only: bool
    tif: int
    reduce_only: bool
    trigger_basis: int
    status: int
    created_bar: int
    active_bar: int
    created_time_ns: int
    activate_time_ns: int
    filled_bar: int
    filled_time_ns: int
    avg_fill_price: float
    tag: str
    reason: str
    oco_group: int
    parent_id: int
    stop_loss: float
    take_profit: float
    stop_limit_price: float
    stop_trigger_basis: int
    is_strategy_risk_order: bool
    fill_on: str
    target_weight: float | None
    target_value: float | None
    is_full_close: bool
    is_delisting_exit: bool
    is_liquidation: bool
    converted_from_stop_limit: bool
    @property
    def remaining_qty(self) -> float: ...
    @property
    def reject_reason(self) -> str: ...

OrderView = Order

class Fill:
    fill_id: int
    order_id: int
    position_id: int
    symbol_idx: int
    symbol: str
    side: int
    position_side: int
    qty: float
    price: float
    base_price: float
    bar_idx: int
    bar_open_time_ns: int
    fill_time_ns: int
    fee: float
    tax: float
    spread_cost: float
    impact_cost: float
    fx_rate: float
    tag: str
    is_liquidation: bool

class Position:
    position_id: int
    symbol_idx: int
    symbol: str
    position_side: int
    qty: float
    avg_entry_price: float
    cost_basis: float
    trade_invested: float
    excursion_anchor: float
    sellable_qty: float
    locked_short_proceeds: float
    entry_bar: int
    entry_time_ns: int
    entry_bar_open_ns: int
    peak_qty: float
    mae: float
    mfe: float
    trade_fees: float
    trade_tax: float
    trade_spread: float
    trade_impact: float
    trade_funding: float
    trade_swap: float
    trade_borrow: float
    trade_dividends: float
    trade_cash_in_lieu: float
    trade_realized_partial: float
    last_valid_price: float
    last_valid_bar: int
    last_valid_fx: float
    stale_trading_days: int
    interest_halted: bool
    interest_halted_warned: bool
    entry_tag: str
    sl_order_id: int
    tp_order_id: int
    def reset_trade_state(self) -> None: ...

class IndicatorRegistry:
    """Declarative causal indicator registry bound to a run (O(1) PIT-scaled lookup across all 23 indicators)."""

    @property
    def max_lookback(self) -> int: ...
    def register(
        self,
        name: str,
        kind: str,
        window: int = 20,
        *,
        fast: int = 12,
        slow: int = 26,
        signal: int = 9,
        num_std: float = 2.0,
        field: str = "close",
    ) -> str: ...
    def sma(self, name: str, window: int, *, field: str = "close") -> str: ...
    def ema(self, name: str, window: int, *, field: str = "close") -> str: ...
    def wma(self, name: str, window: int, *, field: str = "close") -> str: ...
    def atr(self, name: str, window: int = 14) -> str: ...
    def bb_mid(self, name: str, window: int = 20) -> str: ...
    def bb_upper(self, name: str, window: int = 20, *, num_std: float = 2.0) -> str: ...
    def bb_lower(self, name: str, window: int = 20, *, num_std: float = 2.0) -> str: ...
    def slope(self, name: str, window: int = 20, *, field: str = "close") -> str: ...
    def macd(self, name: str, *, fast: int = 12, slow: int = 26, signal: int = 9) -> str: ...
    def macd_signal(self, name: str, *, fast: int = 12, slow: int = 26, signal: int = 9) -> str: ...
    def macd_hist(self, name: str, *, fast: int = 12, slow: int = 26, signal: int = 9) -> str: ...
    def rsi(self, name: str, window: int = 14) -> str: ...
    def roc(self, name: str, window: int = 20) -> str: ...
    def momentum(self, name: str, window: int = 20) -> str: ...
    def adx(self, name: str, window: int = 14) -> str: ...
    def cci(self, name: str, window: int = 20) -> str: ...
    def zscore(self, name: str, window: int = 20) -> str: ...
    def volatility(self, name: str, window: int = 20) -> str: ...
    def donchian_high(self, name: str, window: int = 20) -> str: ...
    def donchian_low(self, name: str, window: int = 20) -> str: ...
    def volume_sma(self, name: str, window: int = 20) -> str: ...
    def turnover_sma(self, name: str, window: int = 20) -> str: ...
    def obv(self, name: str) -> str: ...
    def value_at(self, name: str, bar_idx: int, symbol_idx: int) -> float: ...
    def row_at(self, name: str, bar_idx: int) -> np.ndarray: ...
    def meta(self) -> list[dict[str, Any]]: ...

class StreamingIndicatorFacade(IndicatorRegistry):
    """Unified O(1) Rust streaming indicator facade backing ``ctx.indicators`` in pure-tick / trade mode."""

class BrokerView:
    def market(
        self,
        symbol: str,
        side: str | int,
        qty: float,
        *,
        reduce_only: bool = False,
        tag: str = "",
        fill_on: str | None = None,
        position_side: str | int = ...,
        position_id: int = 0,
        stop_loss: float = 0.0,
        take_profit: float = 0.0,
        stop_trigger_basis: str | int | None = None,
        is_full_close: bool = False,
    ) -> Order | None: ...
    def buy(self, symbol: str, qty: float, **kwargs: Any) -> Order | None: ...
    def sell(self, symbol: str, qty: float, **kwargs: Any) -> Order | None: ...
    def limit(
        self,
        symbol: str,
        side: str | int,
        qty: float,
        price: float,
        *,
        tif: str | int = "GTC",
        reduce_only: bool = False,
        tag: str = "",
        oco_group: int = 0,
        is_strategy_risk_order: bool = False,
        position_side: str | int = ...,
        position_id: int = 0,
        post_only: bool = False,
        stop_loss: float = 0.0,
        take_profit: float = 0.0,
        stop_trigger_basis: str | int | None = None,
        is_full_close: bool | None = None,
    ) -> Order | None: ...
    def stop_market(
        self,
        symbol: str,
        side: str | int,
        qty: float,
        trigger_price: float,
        *,
        trigger_basis: str | int | None = None,
        tif: str | int = "GTC",
        reduce_only: bool = True,
        tag: str = "exit:stop",
        oco_group: int = 0,
        is_strategy_risk_order: bool = True,
        position_side: str | int = ...,
        position_id: int = 0,
        is_full_close: bool | None = None,
    ) -> Order | None: ...
    def take_profit(
        self,
        symbol: str,
        side: str | int,
        qty: float,
        trigger_price: float,
        *,
        trigger_basis: str | int | None = None,
        tif: str | int = "GTC",
        reduce_only: bool = True,
        tag: str = "exit:target",
        oco_group: int = 0,
        is_strategy_risk_order: bool = True,
        position_side: str | int = ...,
        position_id: int = 0,
        is_full_close: bool | None = None,
    ) -> Order | None: ...
    def stop_limit(
        self,
        symbol: str,
        side: str | int,
        qty: float,
        trigger_price: float,
        limit_price: float,
        *,
        trigger_basis: str | int | None = None,
        tif: str | int = "GTC",
        reduce_only: bool = True,
        tag: str = "exit:stop_limit",
        oco_group: int = 0,
        is_strategy_risk_order: bool = True,
        position_side: str | int = ...,
        position_id: int = 0,
        is_full_close: bool | None = None,
    ) -> Order | None: ...
    def bracket(
        self,
        symbol: str,
        side: str | int,
        qty: float,
        *,
        stop_loss: float = 0.0,
        take_profit: float = 0.0,
        stop_limit_price: float = 0.0,
        trail_offset: float = 0.0,
        trail_pct: float = 0.0,
        limit_price: float = 0.0,
        trigger_basis: str | int | None = None,
        tag: str = "entry:bracket",
        fill_on: str | None = None,
        position_side: str | int = ...,
        post_only: bool = False,
    ) -> Order | None: ...
    def oco(
        self,
        symbol: str,
        side: str | int,
        qty: float,
        *,
        stop_price: float,
        take_profit_price: float,
        trigger_basis: str | int | None = None,
        reduce_only: bool = True,
        position_side: str | int = ...,
        position_id: int = 0,
        is_full_close: bool | None = None,
    ) -> tuple[Order | None, Order | None]: ...
    def cancel(self, order_or_id: Order | int, *, reason: str = "cancelled_by_strategy") -> bool: ...
    def cancel_all(self, symbol: str | None = None, *, reason: str = "cancelled_by_strategy") -> int: ...
    def close(
        self,
        symbol: str,
        *,
        reason: str = "signal",
        fill_on: str | None = None,
        position_side: str | int = ...,
        position_id: int = 0,
    ) -> Order | None: ...
    def close_all(self, symbol: str | None = None, *, reason: str = "signal", fill_on: str | None = None) -> list[Order]: ...
    def target_value(self, symbol: str, value: float, *, tag: str = "rebalance", fill_on: str | None = None) -> Order | None: ...
    def target_weight(self, symbol: str, weight: float, *, tag: str = "rebalance", fill_on: str | None = None) -> Order | None: ...
    def rebalance_weights(self, weights: Mapping[str, float], *, tag: str = "rebalance", fill_on: str | None = None, close_missing: bool = True) -> list[Order]: ...
    def order(self, order_or_id: Order | int) -> OrderView | None: ...
    def open_orders(self, symbol: str | None = None) -> list[Order]: ...
    def trailing_stop(
        self,
        symbol: str,
        side: str | int,
        qty: float,
        *,
        trail_offset: float = 0.0,
        trail_pct: float = 0.0,
        trigger_basis: str | int | None = None,
        tif: str | int = "GTC",
        reduce_only: bool = True,
        tag: str = "exit:trailing_stop",
        oco_group: int = 0,
        is_strategy_risk_order: bool = True,
        position_side: str | int = ...,
        position_id: int = 0,
        is_full_close: bool | None = None,
    ) -> Order | None: ...
    def modify(
        self,
        order_or_id: Order | int,
        *,
        qty: float | None = None,
        limit_price: float | None = None,
        trigger_price: float | None = None,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        trail_offset: float | None = None,
        trail_pct: float | None = None,
    ) -> bool: ...
    def modify_position(
        self,
        position_or_symbol: Position | str | int,
        *,
        stop_loss: float | None = ...,
        take_profit: float | None = ...,
        trigger_basis: str | int | None = None,
        position_side: str | int | None = None,
    ) -> bool: ...
    def close_position(
        self,
        position_id: int,
        *,
        qty: float | None = None,
        reason: str = "signal",
        fill_on: str | None = None,
    ) -> Order | None: ...

class PortfolioView:
    @property
    def equity(self) -> float: ...
    @property
    def cash(self) -> float: ...
    @property
    def free_cash(self) -> float: ...
    @property
    def cash_by_currency(self) -> dict[str, float]: ...
    @property
    def locked_short_proceeds(self) -> float: ...
    @property
    def bankrupt(self) -> bool: ...
    @property
    def bankruptcy_deficit(self) -> float: ...
    @property
    def currency(self) -> str: ...
    def position(self, symbol: str, position_side: str | int = ..., *, position_id: int = 0) -> Position: ...
    def position_qty(self, symbol: str, position_side: str | int = ...) -> float: ...
    def sellable_qty(self, symbol: str) -> float: ...
    def positions(self, symbol: str | None = None) -> list[Position]: ...
    def positions_list(self, symbol: str | None = None) -> list[Position]: ...
    def position_by_id(self, position_id: int) -> Position | None: ...

class TickView:
    ts_ns: int
    symbol_idx: int
    symbol: str
    bid: float
    ask: float
    bid_size: float
    ask_size: float
    @property
    def mid(self) -> float: ...
    @property
    def spread(self) -> float: ...
    @property
    def time_ms(self) -> int: ...

class TradeTickView:
    ts_ns: int
    symbol_idx: int
    symbol: str
    price: float
    size: float
    side: int
    @property
    def time_ms(self) -> int: ...

class HistoryView:
    """Point-in-time dynamic forward-adjusted history `P_pit(s | t) = P_bwd(s) / M_P(t)`."""

    def closes(self, symbol: str, n: int) -> np.ndarray: ...
    def pit_close_window(self, symbol: str, n: int) -> np.ndarray: ...
    def opens(self, symbol: str, n: int) -> np.ndarray: ...
    def highs(self, symbol: str, n: int) -> np.ndarray: ...
    def lows(self, symbol: str, n: int) -> np.ndarray: ...
    def volumes(self, symbol: str, n: int) -> np.ndarray: ...
    def turnovers(self, symbol: str, n: int) -> np.ndarray: ...
    def buy_volumes(self, symbol: str, n: int) -> np.ndarray: ...
    def sell_volumes(self, symbol: str, n: int) -> np.ndarray: ...
    def deltas(self, symbol: str, n: int) -> np.ndarray: ...
    def spreads(self, symbol: str, n: int) -> np.ndarray: ...
    def bids(self, symbol: str, n: int) -> np.ndarray: ...
    def asks(self, symbol: str, n: int) -> np.ndarray: ...

class SignalsView:
    """Strict `availableAt <= T_close` snapshot signals pinned via `libraryInputs`."""

    def advance_to(self, close_time_ns: int) -> None: ...
    def latest_timestamp(self, name: str) -> int | None: ...
    def cross_section(self, name: str, field: str | None = None) -> dict[str, float]: ...
    def get(self, name: str, symbol: str, field: str | None = None) -> float | None: ...
    def names(self) -> list[str]: ...

class FundamentalsView:
    """Read-only point-in-time financial statement & valuation view exposed on ``ctx.fundamentals``."""

    def get(self, symbol: str, metric: str) -> float: ...
    def raw(self, symbol: str, alias: str) -> float: ...
    def snapshot(self, symbol: str) -> dict[str, float]: ...

class StrategyContext:
    broker: BrokerView
    portfolio: PortfolioView
    history: HistoryView
    signals: SignalsView
    indicators: IndicatorRegistry | StreamingIndicatorFacade
    params: dict[str, Any]
    @property
    def fundamentals(self) -> FundamentalsView: ...
    @property
    def bar_index(self) -> int: ...
    @property
    def is_warmup(self) -> bool: ...
    @property
    def now_ns(self) -> int: ...
    @property
    def open_time_ns(self) -> int: ...
    @property
    def instruments(self) -> list[str]: ...
    @property
    def max_position(self) -> float: ...
    def indicator(self, name: str, symbol: str | None = None) -> float: ...
    def indicator_row(self, name: str) -> np.ndarray: ...
    def spec(self, symbol: str | None = None) -> Any: ...
    def contract_multiplier(self, symbol: str | None = None) -> float: ...
    def funding_rate(self, symbol: str | None = None) -> float | None: ...
    def open_interest(self, symbol: str | None = None) -> float | None: ...
    def long_short_ratio(self, symbol: str | None = None, *, kind: str = "long_short_account_ratio") -> dict[str, float] | None: ...
    def taker_volume(self, symbol: str | None = None) -> dict[str, float] | None: ...
    def liquidations(self, symbol: str | None = None, window: int = 1) -> dict[str, float | int] | None: ...
    def liq_long(self, symbol: str | None = None, window: int = 1) -> float: ...
    def liq_short(self, symbol: str | None = None, window: int = 1) -> float: ...
    def derived(self, provider: str, key: str, symbol: str | None = None) -> float | None: ...
    def schedule_timer(self, timer_id: int, interval_ns: int, first_fire_ns: int | None = None) -> None: ...
    def subscribe_bars(self, timeframe_rank: int, interval_ns: int, *, price_basis: str = "mid") -> None: ...
    def register_stream_indicator(
        self,
        name: str,
        kind: str,
        *,
        window: int = 20,
        fast: int = 12,
        slow: int = 26,
        signal: int = 9,
        num_std: float = 2.0,
        field: str = "close",
    ) -> None: ...
    def stream_indicator(self, name: str, symbol: str | None = None) -> float: ...
    def set_reference_prices(self, symbol: str | None = None, *, mark: float | None = None, index: float | None = None) -> None: ...
    def plot(
        self,
        name: str,
        value: float | None,
        *,
        pane: Literal["price", "own"] = "price",
        style: Literal["line", "step"] = "line",
        instrument: str | None = None,
    ) -> None: ...
    def stat(self, name: str, value: float | None) -> None: ...
    def log(self, text: str, *, kind: str = "Info", instrument: str | None = None) -> None: ...

class Strategy:
    """Optional base class documenting the native pure-Python TALYX Strategy protocol."""

    def on_start(self, ctx: StrategyContext) -> None: ...
    def on_bars(self, ctx: StrategyContext, bars: BarsSlice) -> None: ...
    def on_bar(self, ctx: StrategyContext, bar: BarView) -> None: ...
    def on_tick(self, ctx: StrategyContext, tick: TickView) -> None: ...
    def on_trade(self, ctx: StrategyContext, trade: TradeTickView) -> None: ...
    def on_timer(self, ctx: StrategyContext, timer_id: int, fire_ns: int) -> None: ...
    def on_aggregated_bar(self, ctx: StrategyContext, timeframe_rank: int, bar: BarView) -> None: ...
    def on_order_accepted(self, ctx: StrategyContext, order: Order) -> None: ...
    def on_order_modified(self, ctx: StrategyContext, order: Order) -> None: ...
    def on_order_cancelled(self, ctx: StrategyContext, order: Order) -> None: ...
    def on_fill(self, ctx: StrategyContext, fill: Fill) -> None: ...
    def on_order_status(self, ctx: StrategyContext, order: Order) -> None: ...
    def on_order_rejected(self, ctx: StrategyContext, order: Order) -> None: ...
    def on_corporate_action(self, ctx: StrategyContext, event: dict[str, Any]) -> None: ...

def trading_day(moment_ns: int, *, timezone: str = "UTC", day_start: str = "00:00") -> dt.date:
    """Exchange-local trading day (`datetime.date`) for an epoch nanosecond timestamp."""
def rebalance_period_key(day: dt.date, schedule: str) -> Any:
    """Calendar bucket key for a trading day under `week|month|quarter|year`."""
def risk_size(risk_pct: float, equity: float, stop_distance: float, price: float, max_position: float, *, multiplier: float = 1.0) -> float: ...
def fit_size(free: float, price: float, margin: float, fee: float, room: float = 0.01, *, multiplier: float = 1.0) -> float: ...


# --- stateless notebook SDK (quant_api/notebook.py) ---------------------------------------------------------------------
class RunHandle:
    """Stateless handle to a Quant run's frozen summary, materials, and tables."""

    def __init__(self, summary: dict[str, Any], materials: dict[str, Any] | None = None) -> None: ...
    @property
    def run_id(self) -> str: ...
    @property
    def object_id(self) -> str: ...
    @property
    def kind(self) -> str: ...
    @property
    def run_kind(self) -> str: ...
    @property
    def number(self) -> int: ...
    @property
    def state(self) -> str: ...
    @property
    def name(self) -> str: ...
    @property
    def freeze_id(self) -> str | None: ...
    @property
    def metrics(self) -> dict[str, Any]: ...
    @property
    def warnings(self) -> list[dict[str, Any]]: ...
    @property
    def summary(self) -> dict[str, Any]: ...
    @property
    def materials(self) -> dict[str, Any]: ...
    @property
    def until_latest(self) -> bool: ...
    @property
    def resolved_until(self) -> str | None: ...
    @property
    def files(self) -> list[str]: ...
    @property
    def data(self) -> ResearchData: ...
    def table(
        self,
        name: str,
        *,
        cell: int | None = None,
        start: str | None = None,
        end: str | None = None,
        date: str | None = None,
        filter: dict[str, Any] | None = None,
    ) -> pd.DataFrame: ...
    def part(self, part_name: str, **kwargs: Any) -> dict[str, Any]: ...
    def __getitem__(self, key: str) -> pd.DataFrame: ...

class LibraryValues(pd.DataFrame):
    """DataFrame subclass carrying immutable snapshot version metadata."""

    @property
    def meta(self) -> dict[str, Any]: ...

class _LibraryClient:
    def read(
        self,
        name: str | None = None,
        *,
        version_id: str | None = None,
        version: int | None = None,
        start: str | None = None,
        end: str | None = None,
        as_of: str | None = None,
        date: str | None = None,
        symbols: list[str] | None = None,
        field: str | None = None,
        order: str | None = None,
    ) -> LibraryValues: ...
    def publish(
        self,
        data: pd.DataFrame | pd.Series | str | Path,
        name: str | None = None,
        *,
        kind: _SnapshotKind = "signal",
        item_id: str | None = None,
        columns: dict[str, str] | None = None,
        market_hint: str | None = None,
        timing_rule: _TimingRule | None = None,
        non_trading_day: _NonTradingDay = "previous_close",
        timezone: str | None = None,
        currency: str | None = None,
        calendar_id: str | None = None,
        net_of_cost: bool | None = None,
        on_unmatched: Literal["error", "skip"] = "error",
        resolutions: dict[str, str] | None = None,
        note: str | None = None,
        poll_interval: float = 0.25,
    ) -> dict[str, Any]: ...

library: _LibraryClient

@overload
def data(
    symbols: str | Iterable[str],
    timeframe: str = "1d",
    start: str | None = None,
    end: str | None = None,
    *,
    adjustment: _Adjustment = "split_dividend",
    extras: list[str] | None = None,
    filing_date: Literal["strict", "statutory_lag"] = "strict",
    raw_financials: Sequence[Mapping[str, Any]] | None = None,
    poll_interval: float = 0.25,
) -> ResearchData: ...
@overload
def data(
    *,
    list: str,
    timeframe: str = "1d",
    start: str,
    end: str | None = None,
    adjustment: _Adjustment = "split_dividend",
    extras: list[str] | None = None,
    filing_date: Literal["strict", "statutory_lag"] = "strict",
    raw_financials: Sequence[Mapping[str, Any]] | None = None,
    poll_interval: float = 0.25,
) -> ResearchData: ...
@overload
def data(
    *,
    index: dict[str, Any],
    timeframe: str = "1d",
    start: str,
    end: str | None = None,
    adjustment: _Adjustment = "split_dividend",
    extras: list[str] | None = None,
    filing_date: Literal["strict", "statutory_lag"] = "strict",
    raw_financials: Sequence[Mapping[str, Any]] | None = None,
    poll_interval: float = 0.25,
) -> ResearchData: ...

def run(run_id: str, *, cell: int | None = None) -> RunHandle:
    """Read a Quant run's summary and frozen materials via `quant.read_run`."""

class SignalEvaluation(dict[str, Any]):
    """Structured in-process signal evaluation result with rich notebook summary rendering."""

def backtest(
    strategy: str | type | Any,
    params: dict[str, Any] | None = None,
    *,
    data: ResearchData | None = None,
    symbols: str | Iterable[str] | None = None,
    timeframe: str = "1d",
    start: str | None = None,
    end: str | None = None,
    list: str | None = None,
    index: dict[str, Any] | None = None,
    adjustment: _Adjustment = "split_dividend",
    run_settings: dict[str, Any] | None = None,
    temp_signal: pd.DataFrame | pd.Series | dict[str, Any] | None = None,
    signal_param: str = "signal",
    timing_rule: _TimingRule = "closeAt",
    available_at_col: str | None = None,
    poll_interval: float = 0.25,
) -> RunHandle:
    """Run a strategy backtest from a notebook (remote object ref or in-process Strategy class)."""

def evaluate_signal(
    signal: pd.DataFrame | pd.Series,
    research_data: ResearchData,
    *,
    holding: int = 5,
    delay: int = 1,
    return_clock: str = "close_to_close",
    groups: int = 5,
    cost_bps: float = 5.0,
    borrow_pct: float = 0.0,
    filter_halted: bool = True,
    new_listing_days: int = 0,
    illiquid_percentile: float = 0.0,
    name: str | None = None,
) -> SignalEvaluation:
    """Evaluate a cross-sectional signal DataFrame in-process over ResearchData."""

def show_in_chart(
    target: RunHandle | dict[str, Any],
    *,
    symbol: str | None = None,
    timeframe: str | None = None,
    chart_id: str | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """Push a Quant run's trade markers/lines or a custom layer dict into the optional Chart module."""
