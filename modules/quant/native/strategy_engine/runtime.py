"""ExecutionRuntime Protocol and Rust-backed Simulation Runtime (v0.4.0).

Defines the ``ExecutionRuntime`` protocol (shared seam for future Phase 3 ``LiveTradeRuntime``)
and ``RustClockEngine``, which drives the Rust strategy engine (``_talyx_quant_engine``) for:
- 4-phase OHLC bar backtests & continuous carried-position Walk-Forward segments
- Low-timeframe Magnifier & Intrabar-Tick hybrid backtests
- Full-tick Quote (`on_tick`) & Trade (`on_trade`) streaming Parquet and 32B aligned mmap backtests
- Multi-timeframe strictly post-close bar aggregation & periodic timers (`on_timer`)
- Direct Rust G6 Parquet table streaming (`fills/orders/trades/ledger.parquet`)

Zero ``numpy`` / ``pandas`` / ``pyarrow`` imports at module import time so spawned low-memory
tick-sweep workers can reuse ``RustClockEngine`` + ``StrategyContext`` + ``_SessionDispatcher``
directly while staying well below the 100 MiB G2 RSS gate.
"""
from __future__ import annotations

import sys
import weakref
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from ._runtime_codec import (
    _detect_hooks,
    _dict_to_fill,
    _dict_to_ledger,
    _dict_to_order,
    _dict_to_position,
    _dict_to_trade,
    _sync_order_from_dict,
    normalize_magnifier_bars,
)
from functools import wraps

from .context import StrategyContext
from .native_bridge import load_rust_engine
from .types import (
    BarsSlice,
    BarView,
    EngineConfig,
    ExecutionMode,
    InstrumentSpec,
    Order,
    OrderStatus,
    Position,
    PositionSide,
    RunResult,
    TimeInForce,
    TriggerBasis,
)

if TYPE_CHECKING:
    import numpy as np

    from .market_data import MarketData

DAY_NS = 86_400_000_000_000

__all__ = [
    "DAY_NS",
    "ExecutionMode",
    "ExecutionRuntime",
    "RustClockEngine",
    "build_rust_bar_matrix",
    "compute_subdaily_stats",
    "new_cancel_token",
    "validate_tick_coverage_gap",
    "_detect_hooks",
    "_dict_to_fill",
    "_dict_to_ledger",
    "_dict_to_order",
    "_dict_to_position",
    "_dict_to_trade",
    "_sync_order_from_dict",
]


def compute_subdaily_stats(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper delegating to ``_runtime_results.compute_subdaily_stats``."""
    from ._runtime_results import compute_subdaily_stats as _impl

    return _impl(*args, **kwargs)


def validate_tick_coverage_gap(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Lazy wrapper delegating to ``_runtime_results.validate_tick_coverage_gap``."""
    from ._runtime_results import validate_tick_coverage_gap as _impl

    return _impl(*args, **kwargs)


@runtime_checkable
class ExecutionRuntime(Protocol):
    """Strict execution runtime contract shared by Backtest (``RustClockEngine``) & future Live runtimes."""

    config: EngineConfig
    specs: list[InstrumentSpec]
    symbol_to_idx: dict[str, int]
    data: MarketData | None

    @property
    def current_bar(self) -> int: ...
    @property
    def visible_bar(self) -> int: ...
    @property
    def event_ns(self) -> int: ...
    @property
    def is_warmup(self) -> bool: ...
    @property
    def cash(self) -> float: ...
    @property
    def cash_by_ccy(self) -> dict[str, float]: ...
    @property
    def bankrupt(self) -> bool: ...
    @property
    def bankruptcy_deficit(self) -> float: ...
    @property
    def extra_series(self) -> dict[str, Any]: ...
    @property
    def signals_tables(self) -> dict[str, Any]: ...
    @property
    def fundamentals_dataset(self) -> Any: ...

    def current_equity(self) -> float: ...
    def total_locked_short_proceeds(self) -> float: ...
    def event_price(self, sym_idx: int) -> float: ...
    def fx_rate_at(self, bar_idx: int, sym_idx: int) -> float: ...
    def next_oco_group(self) -> int: ...
    def funding_events_for(self, symbol_idx: int) -> Any: ...

    def position_qty(self, symbol_idx: int, position_side: int = PositionSide.NET) -> float: ...
    def sellable_qty(self, symbol_idx: int) -> float: ...
    def active_symbol_indices(self) -> list[int]: ...
    def get_position(self, symbol_idx: int, position_side: int = PositionSide.NET) -> Position: ...
    def position_by_id(self, position_id: int) -> Position | None: ...
    def list_active_positions(self, symbol_idx: int | None = None) -> list[Position]: ...
    def visible_open_orders(self, symbol_idx: int | None = None) -> list[Order]: ...
    def get_order(self, order_id: int) -> Order | None: ...

    def submit_order(self, **kwargs: Any) -> Order | None: ...
    def modify_order(self, order_id: int, **kwargs: Any) -> bool: ...
    def modify_position(
        self,
        *,
        symbol_idx: int | None = None,
        position_id: int | None = None,
        position_side: int | None = None,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        trigger_basis: int | None = None,
    ) -> bool: ...
    def cancel_order(self, order_or_id: Order | int, *, reason: str = "cancelled_by_strategy") -> bool: ...
    def cancel_all_orders(self, symbol_idx: int | None = None, *, reason: str = "cancelled_by_strategy") -> int: ...
    def record_rebalance(self, record: dict[str, Any]) -> None: ...

    def schedule_timer(self, timer_id: int, interval_ns: int, first_fire_ns: int | None = None) -> None: ...
    def add_bar_aggregator(self, timeframe_rank: int, interval_ns: int, *, price_basis: str = "mid") -> None: ...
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
    def stream_indicator_value(self, name: str, symbol_idx: int) -> float: ...
    def stream_history(self, kind: str, symbol_idx: int, n: int) -> list[float]: ...
    def set_reference_prices(self, sym_idx: int, mark: float | None = None, index: float | None = None) -> None: ...


def build_rust_bar_matrix(
    data: MarketData,
    *,
    magnifier_bars: Any = None,
) -> Any:
    """Build a reusable immutable ``RustBarMatrix`` from ``MarketData`` (call once per sweep worker!)."""
    mod = load_rust_engine()
    norm_mag = normalize_magnifier_bars(magnifier_bars, data.n_symbols)
    if norm_mag is None:
        return mod.build_bar_matrix(data)

    class _WithMagnifier:
        def __getattr__(self, item: str) -> Any:
            if item == "magnifier_bars":
                return norm_mag
            return getattr(data, item)

    return mod.build_bar_matrix(_WithMagnifier())


def new_cancel_token() -> Any:
    """Create an atomic ``CancelToken`` shared between Python and the Rust event loop."""
    mod = load_rust_engine()
    return mod.CancelToken()


# ── Internal PyO3 Callback Dispatcher & Fast-Path Cache ───────────────────────


@dataclass(slots=True)
class _RuntimeCache:
    """Grouped transient bar-step & hot-path references (keeps ``RustClockEngine`` state lean)."""

    bar_views: list[BarView]
    bars_slice: BarsSlice | None
    cached_bar: int | None = None
    cached_vis: int | None = None
    cached_ns: int | None = None
    is_lightweight: bool = False
    has_fx: bool = False
    raw_close: Any = None
    known_times: Any = None
    pos_qty_fn: Any = None
    sellable_qty_fn: Any = None
    tick_funding_events: list[list[Any]] = field(default_factory=list)
    tick_extra_series: dict[str, Any] = field(default_factory=dict)
    tick_signals: dict[str, Any] = field(default_factory=dict)
    tick_fundamentals: Any = None


def _with_strategy_context(fn):
    """Expose the current event only during user callbacks, including segmented runs."""
    @wraps(fn)
    def invoke(self, *args, **kwargs):
        token = StrategyContext._active.set(self.ctx)
        try:
            return fn(self, *args, **kwargs)
        finally:
            StrategyContext._active.reset(token)
    return invoke


class _SessionDispatcher:
    """Bridge invoked by Rust AFTER Rust drops all ``&mut`` borrows (strict reentrancy isolation)."""

    __slots__ = (
        "engine",
        "strategy",
        "ctx",
        "on_tick_direct",
        "on_trade_direct",
        "_hooks",
        "_on_bars_fn",
        "_on_bar_fn",
        "_has_signals",
        "_bars_slice",
        "_bar_views",
        "_known_times",
    )

    def __init__(self, engine: RustClockEngine, strategy: Any, hooks: dict[str, bool]) -> None:
        self.engine = engine
        self.strategy = strategy
        self.ctx: StrategyContext = engine.ctx
        self._hooks = hooks
        self.on_tick_direct = getattr(strategy, "on_tick", None) if hooks["on_tick"] else None
        self.on_trade_direct = getattr(strategy, "on_trade", None) if hooks["on_trade"] else None
        self._on_bars_fn = getattr(strategy, "on_bars", None) if hooks["on_bars"] else None
        self._on_bar_fn = getattr(strategy, "on_bar", None) if hooks["on_bar"] else None
        self._has_signals = bool(engine.signals_tables)
        self._bars_slice = engine._cache.bars_slice
        self._bar_views = engine._cache.bar_views
        self._known_times = engine._cache.known_times

    @_with_strategy_context
    def on_bar_step(self, bar: int) -> None:
        eng = self.engine
        if eng._order_handles:
            eng._sync_live_order_handles()
        cache = eng._cache
        cache.cached_bar = bar
        cache.cached_vis = bar
        cache.cached_ns = None
        try:
            if self._has_signals:
                ev_ns = int(self._known_times.item(bar))
                cache.cached_ns = ev_ns
                self.ctx.signals.advance_to(ev_ns)
            bs = self._bars_slice
            assert bs is not None
            bs.bar_idx = bar
            if self._on_bars_fn is not None:
                self._on_bars_fn(self.ctx, bs)
            elif self._on_bar_fn is not None:
                bs._ensure_populated()
                for bv in self._bar_views:
                    if bv.is_valid:
                        self._on_bar_fn(self.ctx, bv)
        finally:
            cache.cached_bar = None
            cache.cached_vis = None
            cache.cached_ns = None

    def sync_order_handles(self) -> None:
        if self.engine._order_handles:
            self.engine._sync_live_order_handles()

    def _sync_single_handle(self, ord_dict: dict[str, Any]) -> None:
        handles = self.engine._order_handles
        if not handles:
            return
        oid = int(ord_dict["order_id"])
        h = handles.get(oid)
        if h is not None:
            _sync_order_from_dict(h, ord_dict)

    @_with_strategy_context
    def on_fill(self, fill_dict: dict[str, Any]) -> None:
        if self.engine._order_handles:
            self.engine._sync_live_order_handles()
        if self._hooks["on_fill"]:
            self.strategy.on_fill(self.ctx, _dict_to_fill(fill_dict))

    @_with_strategy_context
    def on_order_accepted(self, ord_dict: dict[str, Any]) -> None:
        self._sync_single_handle(ord_dict)
        if self._hooks["on_order_accepted"]:
            self.strategy.on_order_accepted(self.ctx, _dict_to_order(ord_dict))

    @_with_strategy_context
    def on_order_modified(self, ord_dict: dict[str, Any]) -> None:
        self._sync_single_handle(ord_dict)
        if self._hooks["on_order_modified"]:
            self.strategy.on_order_modified(self.ctx, _dict_to_order(ord_dict))

    @_with_strategy_context
    def on_order_cancelled(self, ord_dict: dict[str, Any]) -> None:
        self._sync_single_handle(ord_dict)
        if self._hooks["on_order_cancelled"]:
            self.strategy.on_order_cancelled(self.ctx, _dict_to_order(ord_dict))

    @_with_strategy_context
    def on_order_rejected(self, ord_dict: dict[str, Any]) -> None:
        self._sync_single_handle(ord_dict)
        if self._hooks["on_order_rejected"]:
            self.strategy.on_order_rejected(self.ctx, _dict_to_order(ord_dict))

    @_with_strategy_context
    def on_order_status(self, ord_dict: dict[str, Any]) -> None:
        self._sync_single_handle(ord_dict)
        if self._hooks["on_order_status"]:
            self.strategy.on_order_status(self.ctx, _dict_to_order(ord_dict))

    @_with_strategy_context
    def on_corporate_action(self, ca_dict: dict[str, Any]) -> None:
        if self._hooks["on_corporate_action"]:
            self.strategy.on_corporate_action(self.ctx, ca_dict)

    @_with_strategy_context
    def on_timer(self, timer_id: int, fire_ns: int) -> None:
        if self.engine._order_handles:
            self.engine._sync_live_order_handles()
        if self._hooks["on_timer"]:
            self.strategy.on_timer(self.ctx, timer_id, fire_ns)

    @_with_strategy_context
    def on_aggregated_bar(self, timeframe_rank: int, bar_dict: dict[str, Any]) -> None:
        if not self._hooks["on_aggregated_bar"]:
            return
        if self.engine._order_handles:
            self.engine._sync_live_order_handles()
        s_idx = int(bar_dict["symbol_idx"])
        specs = self.engine.specs
        sp = specs[s_idx] if 0 <= s_idx < len(specs) else None
        sym = str(bar_dict.get("symbol") or (sp.symbol if sp is not None else ""))
        inst_id = sp.instrument_id if sp is not None else sym
        bv = BarView(s_idx, sym, inst_id)
        bv.open_time_ns = int(bar_dict["open_time_ns"])
        bv.close_time_ns = int(bar_dict["close_time_ns"])
        bv.session_id = (bv.close_time_ns // DAY_NS) + 719_163
        bv.open = float(bar_dict["open"])
        bv.high = float(bar_dict["high"])
        bv.low = float(bar_dict["low"])
        bv.close = float(bar_dict["close"])
        bv.volume = float(bar_dict["volume"])
        bv.buy_volume = float(bar_dict["buy_volume"])
        bv.sell_volume = float(bar_dict["sell_volume"])
        bv.delta = bv.buy_volume - bv.sell_volume
        bv.spread = float(bar_dict.get("spread", 0.0))
        bv.tick_count = int(bar_dict.get("tick_count", 0))
        bv.is_valid = True
        self.strategy.on_aggregated_bar(self.ctx, timeframe_rank, bv)

    @_with_strategy_context
    def on_log(self, ts_ms: int, kind: str, instrument: str | None, text: str) -> None:
        if not self.engine.config.lightweight and not self.engine.is_warmup:
            self.ctx._logs.append({
                "t": int(ts_ms),
                "kind": str(kind),
                "instrument": instrument,
                "text": str(text),
            })


# ── Helpers for Walk-Forward Continuous Segments ──────────────────────────────


def _parse_segment_spec(seg_spec: Any, default_warmup: int) -> tuple[int, int, Any, dict[str, Any], int]:
    if isinstance(seg_spec, dict):
        return (
            int(seg_spec["test_start"]),
            int(seg_spec["test_end"]),
            seg_spec["strategy"],
            dict(seg_spec.get("params") or {}),
            int(seg_spec.get("warmup_bars", default_warmup)),
        )
    te_s, te_e, strat, seg_params_raw, seg_warm_raw = seg_spec
    return int(te_s), int(te_e), strat, dict(seg_params_raw or {}), int(seg_warm_raw)


def _concat_parts(parts: list[Any], dtype: Any) -> np.ndarray:
    import numpy as np

    return np.concatenate(parts) if parts else np.empty(0, dtype=dtype)


def _funding_event_ts_ns(ev: Any) -> int:
    if isinstance(ev, dict):
        v = ev.get("time_ns")
        if v is None:
            v = ev.get("ts_ns")
        if v is None:
            v = ev.get("timeNs", 0)
        return int(v)
    return int(getattr(ev, "time_ns", getattr(ev, "ts_ns", 0)))


def _normalize_tick_funding_events(funding_events: Any, n_syms: int) -> list[list[Any]]:
    out: list[list[Any]] = [[] for _ in range(n_syms)]
    if not funding_events:
        return out
    items = list(funding_events)
    if not items:
        return out
    first = items[0]
    is_flat = isinstance(first, dict) or hasattr(first, "time_ns") or hasattr(first, "ts_ns")
    if is_flat:
        for ev in items:
            s_idx = (
                int(ev.get("symbol_idx", ev.get("symbolIdx", 0)))
                if isinstance(ev, dict)
                else int(getattr(ev, "symbol_idx", 0))
            )
            if 0 <= s_idx < n_syms:
                out[s_idx].append(ev)
    else:
        for outer_idx, sub in enumerate(items):
            if outer_idx >= n_syms:
                break
            for ev in sub:
                s_idx = (
                    int(ev.get("symbol_idx", ev.get("symbolIdx", outer_idx)))
                    if isinstance(ev, dict)
                    else int(getattr(ev, "symbol_idx", outer_idx))
                )
                if 0 <= s_idx < n_syms:
                    out[s_idx].append(ev)
    for evs in out:
        evs.sort(key=_funding_event_ts_ns)
    return out


# ── Main Rust-backed Strategy Engine Facade ───────────────────────────────────


class RustClockEngine:
    """Thin Python facade delegating all matching, accounting, and event-clock work to Rust."""

    def __init__(
        self,
        data: MarketData | None,
        strategy: Any,
        config: EngineConfig | None = None,
        *,
        rules: Any = None,
        specs: list[InstrumentSpec] | None = None,
        rust_matrix: Any = None,
        magnifier_bars: Any = None,
        fx_events: Any = None,
        funding_events: Any = None,
        corporate_actions: Any = None,
        session_boundaries: Any = None,
        mark_events: Any = None,
        index_events: Any = None,
        extra_series: dict[str, Any] | None = None,
        signals: dict[str, Any] | None = None,
        fundamentals: Any = None,
    ) -> None:
        del rules
        self.data = data
        self.strategy = strategy
        self.config = config or EngineConfig()
        self.execution_mode = self.config.execution_mode
        if data is not None:
            self.specs = list(data.specs)
            self.symbol_to_idx = dict(data.symbol_to_idx)
        elif specs is not None:
            self.specs = list(specs)
            self.symbol_to_idx = {}
            for i, sp in enumerate(self.specs):
                self.symbol_to_idx[sp.symbol] = i
                if sp.instrument_id:
                    self.symbol_to_idx[sp.instrument_id] = i
        else:
            raise ValueError("RustClockEngine requires either MarketData or specs=[...].")

        tick_funding_norm: list[list[Any]] = _normalize_tick_funding_events(
            funding_events, len(self.specs)
        )
        tick_extra_norm: dict[str, Any] = dict(extra_series) if extra_series else {}
        tick_signals_norm: dict[str, Any] = dict(signals) if signals else {}

        self._hooks = _detect_hooks(strategy)
        mod = load_rust_engine()
        self._build_id = str(mod.engine_build_id())

        cancel_tok = self.config.cancel_token
        out_dir = self.config.output_tables_dir
        self._session: Any
        if data is not None:
            self._rust_matrix = (
                rust_matrix if rust_matrix is not None else build_rust_bar_matrix(data, magnifier_bars=magnifier_bars)
            )
            self._session = mod.RustSimulationSession.from_bar_matrix(
                self._rust_matrix,
                self.config,
                self._hooks,
                cancel_token=cancel_tok,
                output_tables_dir=out_dir,
            )
            bar_views = [BarView(i, sp.symbol, sp.instrument_id) for i, sp in enumerate(self.specs)]
            bars_slice: BarsSlice | None = BarsSlice(bar_views, data)
        else:
            self._rust_matrix = None
            self._session = mod.RustSimulationSession.from_specs(
                self.specs,
                self.config,
                self._hooks,
                cancel_token=cancel_tok,
                output_tables_dir=out_dir,
                fx_events=fx_events,
                funding_events=funding_events,
                corporate_actions=corporate_actions,
                session_boundaries=session_boundaries,
                mark_events=mark_events,
                index_events=index_events,
            )
            bar_views = []
            bars_slice = None

        self._cache = _RuntimeCache(
            bar_views=bar_views,
            bars_slice=bars_slice,
            is_lightweight=bool(self.config.lightweight),
            has_fx=bool((data is not None and data.fx_rates is not None) or fx_events),
            raw_close=data.raw_close if data is not None else None,
            known_times=data.known_times_ns if data is not None else None,
            pos_qty_fn=self._session.position_qty,
            sellable_qty_fn=self._session.sellable_qty,
            tick_funding_events=tick_funding_norm,
            tick_extra_series=tick_extra_norm,
            tick_signals=tick_signals_norm,
            tick_fundamentals=fundamentals,
        )
        self._warmup_mode = False
        self.rebalance_calls: list[dict[str, Any]] = []
        self._order_handles: weakref.WeakValueDictionary[int, Order] = weakref.WeakValueDictionary()
        self.capture_bar: int = -1
        self.order_snapshot: list[tuple[Any, ...]] | None = None
        self.ctx: StrategyContext = StrategyContext(self, self.config.params)  # type: ignore[arg-type]
        self._dispatcher = _SessionDispatcher(self, strategy, self._hooks)

    def dispose(self) -> None:
        """Break internal reference cycles so sweep cells release memory immediately via refcount=0."""
        disp = getattr(self, "_dispatcher", None)
        if disp is not None:
            disp.engine = None  # type: ignore[assignment]
            disp.strategy = None
            disp.ctx = None  # type: ignore[assignment]
            disp._on_bars_fn = None
            disp._on_bar_fn = None
            disp.on_tick_direct = None
            disp.on_trade_direct = None
            disp._bars_slice = None
            disp._bar_views = []
            self._dispatcher = None  # type: ignore[assignment]
        ctx = getattr(self, "ctx", None)
        if ctx is not None:
            ctx._engine = None  # type: ignore[assignment]
            ctx._fundamentals = None
            try:
                del ctx.fundamentals
            except AttributeError:
                pass
            for view in (ctx.broker, ctx.portfolio, ctx.history, ctx.signals):
                if view is not None:
                    view._engine = None  # type: ignore[assignment]
            if ctx.indicators is not None:
                if hasattr(ctx.indicators, "_clock"):
                    ctx.indicators._clock = None
                    ctx.indicators._data = None
                if hasattr(ctx.indicators, "_engine"):
                    ctx.indicators._engine = None  # type: ignore[assignment]
                ctx.indicators._items.clear()
                ctx.indicators = None  # type: ignore[assignment]
            self.ctx = None  # type: ignore[assignment]
        self._cache.pos_qty_fn = None
        self._cache.sellable_qty_fn = None
        self._cache.bars_slice = None
        self._cache.bar_views = []
        self._order_handles.clear()
        self._session = None  # type: ignore[assignment]
        self.strategy = None  # type: ignore[assignment]

    def _set_bar_step_cache(self, bar: int, vis: int, ev_ns: int) -> None:
        self._cache.cached_bar = bar
        self._cache.cached_vis = vis
        self._cache.cached_ns = ev_ns

    def _clear_bar_step_cache(self) -> None:
        self._cache.cached_bar = None
        self._cache.cached_vis = None
        self._cache.cached_ns = None

    # ── ExecutionRuntime Protocol Properties & Methods ────────────────────────

    @property
    def current_bar(self) -> int:
        if self._cache.cached_bar is not None:
            return self._cache.cached_bar
        return int(self._session.bar_index)

    @property
    def visible_bar(self) -> int:
        if self._cache.cached_vis is not None:
            return self._cache.cached_vis
        return int(self._session.visible_bar)

    @property
    def event_ns(self) -> int:
        c = self._cache
        if c.cached_ns is not None:
            return c.cached_ns
        if c.cached_bar is not None and c.known_times is not None:
            ns = int(c.known_times.item(c.cached_bar))
            c.cached_ns = ns
            return ns
        return int(self._session.now_ns)

    @property
    def is_warmup(self) -> bool:
        return self._warmup_mode

    @property
    def cash(self) -> float:
        return float(self._session.cash)

    @property
    def cash_by_ccy(self) -> dict[str, float]:
        return {str(self._session.currency): float(self._session.cash)}

    @property
    def bankrupt(self) -> bool:
        return bool(self._session.bankrupt)

    @property
    def bankruptcy_deficit(self) -> float:
        return float(self._session.bankruptcy_deficit)

    @property
    def extra_series(self) -> dict[str, Any]:
        if self.data is not None:
            return self.data.extra_series or {}
        return self._cache.tick_extra_series

    @property
    def signals_tables(self) -> dict[str, Any]:
        if self.data is not None:
            return self.data.signals or {}
        return self._cache.tick_signals

    @property
    def fundamentals_dataset(self) -> Any:
        if self.data is not None:
            return self.data.fundamentals
        return self._cache.tick_fundamentals

    @property
    def position_mode(self) -> str:
        return str(self._session.position_mode)

    @property
    def _has_on_start(self) -> bool:
        return bool(self._hooks.get("on_start", False))

    @property
    def capital_models(self) -> list[str]:
        return [str(self._session.capital_model_for(i)) for i in range(len(self.specs))]

    @property
    def open_orders(self) -> list[Order]:
        return self.visible_open_orders()

    def record_rebalance(self, record: dict[str, Any]) -> None:
        self.rebalance_calls.append(record)

    def funding_events_for(self, symbol_idx: int) -> Any:
        if self.data is not None:
            return self.data.funding_events[symbol_idx]
        if 0 <= symbol_idx < len(self._cache.tick_funding_events):
            return self._cache.tick_funding_events[symbol_idx]
        return ()

    def _sync_live_order_handles(self) -> None:
        if not self._order_handles:
            return
        ids = list(self._order_handles.keys())
        terminal = (
            OrderStatus.FILLED,
            OrderStatus.CANCELLED,
            OrderStatus.REJECTED,
            OrderStatus.EXPIRED,
            OrderStatus.UNFILLED_AT_END,
        )
        for d in self._session.orders_by_ids(ids):
            oid = int(d["order_id"])
            h = self._order_handles.get(oid)
            if h is not None:
                _sync_order_from_dict(h, d)
                if h.status in terminal:
                    self._order_handles.pop(oid, None)

    def current_equity(self) -> float:
        return float(self._session.equity)

    def total_locked_short_proceeds(self) -> float:
        return float(self._session.locked_short_proceeds)

    def event_price(self, sym_idx: int) -> float:
        c = self._cache
        if c.cached_bar is not None and c.raw_close is not None:
            px = c.raw_close.item(c.cached_bar, sym_idx)
            if px > 0.0 and px == px:
                return px
        return float(self._session.event_price(int(sym_idx)))

    def fx_rate_at(self, bar_idx: int, sym_idx: int) -> float:
        if not self._cache.has_fx:
            return 1.0
        return float(self._session.fx_rate_at(int(bar_idx), int(sym_idx)))

    def set_reference_prices(self, sym_idx: int, mark: float | None = None, index: float | None = None) -> None:
        """Update latest closed-bar mark/index reference prices (for CRYPTO_PERP Tick mode)."""
        self._session.set_reference_prices(
            int(sym_idx),
            mark=None if mark is None else float(mark),
            index=None if index is None else float(index),
        )

    def next_oco_group(self) -> int:
        return int(self._session.next_oco_group())

    def position_qty(self, symbol_idx: int, position_side: str | int = PositionSide.NET) -> float:
        return float(self._cache.pos_qty_fn(symbol_idx, PositionSide.parse(position_side)))

    def sellable_qty(self, symbol_idx: int) -> float:
        return float(self._cache.sellable_qty_fn(symbol_idx))

    def active_symbol_indices(self) -> list[int]:
        return list(self._session.active_symbol_indices())

    def get_position(self, symbol_idx: int, position_side: str | int = PositionSide.NET) -> Position:
        pside = PositionSide.parse(position_side)
        d = self._session.position(int(symbol_idx), pside, 0)
        if d is None:
            sp = self.specs[symbol_idx]
            return Position(symbol_idx, sp.symbol, pside, 0)
        return _dict_to_position(d)

    def position_by_id(self, position_id: int) -> Position | None:
        if position_id <= 0:
            return None
        for pos in self.list_active_positions():
            if pos.position_id == position_id:
                return pos
        return None

    def list_active_positions(self, symbol_idx: int | None = None) -> list[Position]:
        out: list[Position] = []
        specs = self.specs
        for a, b, c in self._session.positions_tuples():
            s_idx = a[0]
            if symbol_idx is not None and s_idx != symbol_idx:
                continue
            p = Position(s_idx, specs[s_idx].symbol, a[2], a[1])
            p.qty, p.avg_entry_price, p.cost_basis, p.sellable_qty, p.locked_short_proceeds = (
                a[3], a[4], a[5], a[6], a[7]
            )
            (
                p.entry_bar,
                p.entry_bar_open_ns,
                p.entry_time_ns,
                p.peak_qty,
                p.mae,
                p.mfe,
                p.last_valid_price,
                p.sl_order_id,
                p.tp_order_id,
            ) = b
            (
                p.entry_tag,
                p.trade_fees,
                p.trade_tax,
                p.trade_spread,
                p.trade_impact,
                p.trade_funding,
                p.trade_swap,
                p.trade_borrow,
                p.trade_dividends,
                p.trade_cash_in_lieu,
                p.trade_realized_partial,
            ) = c
            out.append(p)
        return out

    def visible_open_orders(self, symbol_idx: int | None = None) -> list[Order]:
        raw = self._session.open_orders(None if symbol_idx is None else int(symbol_idx))
        return [_dict_to_order(d) for d in raw]

    def get_order(self, order_id: int) -> Order | None:
        d = self._session.order_by_id(int(order_id))
        if d is None:
            return None
        return _dict_to_order(d)

    def submit_order(
        self,
        *,
        symbol_idx: int,
        side: int,
        order_type: int,
        qty: float,
        limit_price: float = 0.0,
        trigger_price: float = 0.0,
        trail_offset: float = 0.0,
        trail_pct: float = 0.0,
        post_only: bool = False,
        tif: int = TimeInForce.GTC,
        reduce_only: bool = False,
        trigger_basis: int = TriggerBasis.LAST,
        position_side: str | int = PositionSide.NET,
        position_id: int = 0,
        tag: str = "",
        oco_group: int = 0,
        parent_id: int = 0,
        stop_loss: float = 0.0,
        take_profit: float = 0.0,
        stop_limit_price: float = 0.0,
        stop_trigger_basis: int = TriggerBasis.LAST,
        is_strategy_risk_order: bool = False,
        fill_on: str = "nextOpen",
        is_full_close: bool = False,
        **_: Any,
    ) -> Order | None:
        if self._warmup_mode:
            return None
        pside = PositionSide.parse(position_side)
        kwargs = {
            "limit_price": float(limit_price),
            "trigger_price": float(trigger_price),
            "trail_offset": float(trail_offset),
            "trail_pct": float(trail_pct),
            "post_only": bool(post_only),
            "tif": int(tif),
            "reduce_only": bool(reduce_only),
            "trigger_basis": int(trigger_basis),
            "position_side": pside,
            "position_id": int(position_id),
            "tag": str(tag),
            "oco_group": int(oco_group),
            "parent_id": int(parent_id),
            "stop_loss": float(stop_loss),
            "take_profit": float(take_profit),
            "stop_limit_price": float(stop_limit_price),
            "stop_trigger_basis": int(stop_trigger_basis),
            "is_strategy_risk_order": bool(is_strategy_risk_order),
            "fill_on_close": (str(fill_on) == "nextClose"),
            "is_full_close": bool(is_full_close),
        }
        if self._cache.is_lightweight:
            res = self._session.submit_order_fast(int(symbol_idx), int(side), int(order_type), float(qty), **kwargs)
            if res is None:
                return None
            oid, st, rqty, reason = res
            o = Order(
                order_id=int(oid),
                symbol_idx=int(symbol_idx),
                symbol=self.specs[symbol_idx].symbol,
                side=int(side),
                order_type=int(order_type),
                qty=float(rqty),
                limit_price=float(limit_price),
                trigger_price=float(trigger_price),
                trail_offset=float(trail_offset),
                trail_pct=float(trail_pct),
                post_only=bool(post_only),
                tif=int(tif),
                reduce_only=bool(reduce_only),
                trigger_basis=int(trigger_basis),
                position_side=pside,
                position_id=int(position_id),
                tag=str(tag),
                oco_group=int(oco_group),
                parent_id=int(parent_id),
                stop_loss=float(stop_loss),
                take_profit=float(take_profit),
                fill_on=str(fill_on),
                is_full_close=bool(is_full_close),
            )
            o.status = int(st)
            o.reason = str(reason)
            self._order_handles[o.order_id] = o
            return o
        d = self._session.submit_order(int(symbol_idx), int(side), int(order_type), float(qty), **kwargs)
        if d is None:
            return None
        ord_obj = _dict_to_order(d)
        self._order_handles[ord_obj.order_id] = ord_obj
        return ord_obj

    def modify_order(
        self,
        order_id: int,
        *,
        qty: float | None = None,
        limit_price: float | None = None,
        trigger_price: float | None = None,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        trail_offset: float | None = None,
        trail_pct: float | None = None,
    ) -> bool:
        return bool(
            self._session.modify_order(
                int(order_id),
                qty=None if qty is None else float(qty),
                limit_price=None if limit_price is None else float(limit_price),
                trigger_price=None if trigger_price is None else float(trigger_price),
                stop_loss=None if stop_loss is None else float(stop_loss),
                take_profit=None if take_profit is None else float(take_profit),
                trail_offset=None if trail_offset is None else float(trail_offset),
                trail_pct=None if trail_pct is None else float(trail_pct),
            )
        )

    def modify_position(
        self,
        *,
        symbol_idx: int | None = None,
        position_id: int | None = None,
        position_side: str | int | None = None,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        trigger_basis: int | None = None,
    ) -> bool:
        return bool(
            self._session.modify_position(
                symbol_idx=None if symbol_idx is None else int(symbol_idx),
                position_id=None if position_id is None else int(position_id),
                position_side=None if position_side is None else PositionSide.parse(position_side),
                stop_loss=None if stop_loss is None else float(stop_loss),
                take_profit=None if take_profit is None else float(take_profit),
                trigger_basis=None if trigger_basis is None else int(trigger_basis),
            )
        )

    def cancel_order(self, order_or_id: Order | int, *, reason: str = "cancelled_by_strategy") -> bool:
        oid = order_or_id.order_id if isinstance(order_or_id, Order) else int(order_or_id)
        return bool(self._session.cancel_order(oid, reason=str(reason)))

    def cancel_all_orders(self, symbol_idx: int | None = None, *, reason: str = "cancelled_by_strategy") -> int:
        return int(self._session.cancel_all(None if symbol_idx is None else int(symbol_idx), reason=str(reason)))

    def schedule_timer(self, timer_id: int, interval_ns: int, first_fire_ns: int | None = None) -> None:
        first = int(first_fire_ns) if first_fire_ns is not None else (self.event_ns + int(interval_ns))
        self._session.schedule_timer(int(timer_id), int(interval_ns), first)

    def add_bar_aggregator(self, timeframe_rank: int, interval_ns: int, *, price_basis: str = "mid") -> None:
        self._session.add_bar_aggregator(int(timeframe_rank), int(interval_ns), basis=str(price_basis))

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
    ) -> None:
        self._session.register_stream_indicator(
            str(name),
            str(kind),
            window=int(window),
            fast=int(fast),
            slow=int(slow),
            signal=int(signal),
            num_std=float(num_std),
            field=str(field),
        )

    def stream_indicator_value(self, name: str, symbol_idx: int) -> float:
        return float(self._session.stream_indicator_value(str(name), int(symbol_idx)))

    def stream_history(self, kind: str, symbol_idx: int, n: int) -> list[float]:
        fn = getattr(self._session, f"history_{kind}")
        return list(fn(int(symbol_idx), int(n)))

    def snapshot_json(self) -> str:
        """Serialize live portfolio + protective SL/TP orders to JSON (WF cross-window handoff)."""
        return str(self._session.snapshot_json())

    def restore_snapshot_json(self, json_str: str) -> None:
        """Restore live portfolio + protective SL/TP orders from JSON snapshot."""
        self._session.restore_snapshot_json(json_str)

    # ── Execution Entry Points ────────────────────────────────────────────────

    @_with_strategy_context
    def _run_on_start_if_needed(self, bar_mode: bool) -> None:
        if self._hooks["on_start"] and self.strategy is not None:
            self.strategy.on_start(self.ctx)
            self._session.finish_on_start(self._dispatcher, bar_mode)

    def _prepare_and_warmup_segment(
        self,
        seg_idx: int,
        te_s: int,
        strat: Any,
        seg_params: dict[str, Any],
        seg_warm: int,
        preserve_attached_protective: bool,
    ) -> None:
        assert self.data is not None
        if seg_idx > 0:
            self._session.clear_timers()
            self._session.handoff_cancel_orders(
                self._dispatcher, "walk_forward_handoff", bool(preserve_attached_protective)
            )
        self.config.params = dict(seg_params)
        self.strategy = strat
        self._hooks = _detect_hooks(strat)
        self._session.update_hooks(self._hooks)

        prev_plots, prev_stats, prev_logs = self.ctx._plots, self.ctx._stats, self.ctx._logs
        self.ctx = StrategyContext(self, seg_params)  # type: ignore[arg-type]
        self.ctx._plots, self.ctx._stats, self.ctx._logs = prev_plots, prev_stats, prev_logs
        self._dispatcher = _SessionDispatcher(self, strat, self._hooks)

        self._run_on_start_if_needed(not self.config.execution_mode.uses_ticks)
        eff_warmup = max(seg_warm, int(self.ctx.indicators.max_lookback if self.ctx.indicators else 0))
        w_start = max(0, te_s - eff_warmup)
        if w_start < te_s and (self._hooks["on_bars"] or self._hooks["on_bar"]) and not self.bankrupt:
            known_ns = self.data.known_times_ns
            assert known_ns is not None
            self._warmup_mode = True
            self._session.begin_warmup_isolation()
            try:
                for wb in range(w_start, te_s):
                    self._session.set_cursor(wb, wb, int(known_ns[wb]))
                    self._dispatcher.on_bar_step(wb)
            finally:
                self._warmup_mode = False
                self._session.end_warmup_isolation()
        if seg_idx == 0 and te_s > 0:
            self._session.advance_cursors_before(te_s)

    def run(
        self,
        *,
        tick_mmap_path: str | None = None,
        tick_parquet_files: list[tuple[str, int]] | None = None,
        tick_is_trade: bool = False,
    ) -> RunResult:
        """Execute a complete 4-phase Bar (or Magnifier / Intrabar-Tick) simulation."""
        import numpy as np

        from ._runtime_results import assemble_bar_result, validate_intrabar_tick_sources
        from .loader import _bind_q_params

        if self.data is None:
            raise ValueError("RustClockEngine.run() requires MarketData; use run_tick_parquet/run_tick_mmap for tick mode.")
        data = self.data
        mode = self.config.execution_mode
        intrabar_tick = mode.uses_intrabar_tick
        if intrabar_tick:
            validate_intrabar_tick_sources(data, self.config.trade_from_bar, tick_mmap_path, tick_parquet_files)

        n_bars = data.n_bars
        with _bind_q_params(self.config.params, needed=("talyx_quant" in sys.modules)):
            self._run_on_start_if_needed(not intrabar_tick)
            seg = self._session.run_bar_range(
                self._dispatcher,
                0,
                n_bars,
                capture_bar=int(self.capture_bar),
                tick_mmap_path=tick_mmap_path,
                tick_parquet_files=tick_parquet_files,
                tick_is_trade=bool(tick_is_trade),
            )
        if "order_snapshot" in seg:
            self.order_snapshot = [
                (
                    int(o["order_id"]), int(o["created_bar"]), str(o["symbol"]), int(o["side"]),
                    int(o["order_type"]), int(o["status"]), float(o["qty"]), float(o["filled_qty"]),
                    float(o["trigger_price"]), float(o["limit_price"]), str(o["reason"]),
                )
                for o in seg["order_snapshot"]
            ]

        summary = self._session.finalize_and_collect(n_bars - 1)
        if self._order_handles:
            self._sync_live_order_handles()
        return assemble_bar_result(
            self,
            summary=summary,
            equity_curve=np.asarray(seg["equity_slice"], dtype=np.float64),
            daily_times_ns=np.asarray(seg["daily_times_ns"], dtype=np.int64),
            daily_close_times_ns=np.asarray(seg["daily_close_times_ns"], dtype=np.int64),
            daily_known_times_ns=np.asarray(seg["daily_known_times_ns"], dtype=np.int64),
            daily_session_ids=np.asarray(seg["daily_session_ids"], dtype=np.int32),
            daily_equity_pts=np.asarray(seg["daily_equity_pts"], dtype=np.float64),
            seg_extras=seg,
            last_bar=n_bars - 1,
        )

    def run_continuous_segments(
        self,
        segments: list[Any],
        *,
        warmup_bars: int = 0,
        preserve_attached_protective: bool = True,
        tick_mmap_path: str | None = None,
        tick_parquet_files: list[tuple[str, int]] | None = None,
        tick_is_trade: bool = False,
    ) -> RunResult:
        """Execute stitched continuous carried-position Walk-Forward OOS segments in Rust."""
        import numpy as np

        from ._runtime_results import assemble_bar_result
        from .loader import _bind_q_params

        if self.data is None:
            raise ValueError("run_continuous_segments requires MarketData.")
        data = self.data
        n_syms = data.n_symbols
        light = self.config.lightweight
        equity_curve = np.full(data.n_bars, self.config.initial_capital, dtype=np.float64)
        need_q = "talyx_quant" in sys.modules

        buckets: dict[str, list[Any]] = {
            k: []
            for k in (
                "d_times", "d_close", "d_known", "d_sess", "d_eq",
                "gross", "net", "margin", "maint", "cash", "hold",
            )
        }
        last_te_e = 0
        last_eq = float(self.config.initial_capital)

        for seg_idx, seg_spec in enumerate(segments):
            te_s, te_e, strat, seg_params, seg_warm = _parse_segment_spec(seg_spec, warmup_bars)
            if te_e <= te_s:
                continue
            if last_te_e > 0 and te_s > last_te_e:
                equity_curve[last_te_e:te_s] = last_eq
            with _bind_q_params(seg_params, needed=need_q):
                self._prepare_and_warmup_segment(
                    seg_idx, te_s, strat, seg_params, seg_warm, preserve_attached_protective
                )
                seg_out = self._session.run_bar_range(
                    self._dispatcher,
                    te_s,
                    te_e,
                    tick_mmap_path=tick_mmap_path,
                    tick_parquet_files=tick_parquet_files,
                    tick_is_trade=bool(tick_is_trade),
                )
                eq_sl = np.asarray(seg_out["equity_slice"], dtype=np.float64)
                equity_curve[te_s : te_s + len(eq_sl)] = eq_sl
                if len(eq_sl) > 0:
                    last_eq = float(eq_sl[-1])
                last_te_e = te_s + len(eq_sl)
                buckets["d_times"].append(np.asarray(seg_out["daily_times_ns"], dtype=np.int64))
                buckets["d_close"].append(np.asarray(seg_out["daily_close_times_ns"], dtype=np.int64))
                buckets["d_known"].append(np.asarray(seg_out["daily_known_times_ns"], dtype=np.int64))
                buckets["d_sess"].append(np.asarray(seg_out["daily_session_ids"], dtype=np.int32))
                buckets["d_eq"].append(np.asarray(seg_out["daily_equity_pts"], dtype=np.float64))
                if not light:
                    buckets["gross"].append(np.asarray(seg_out["gross_exposure"], dtype=np.float64))
                    buckets["net"].append(np.asarray(seg_out["net_exposure"], dtype=np.float64))
                    buckets["margin"].append(np.asarray(seg_out["margin_used"], dtype=np.float64))
                    buckets["maint"].append(np.asarray(seg_out["maint_margin"], dtype=np.float64))
                    buckets["cash"].append(np.asarray(seg_out["cash_series"], dtype=np.float64))
                    h_flat = np.asarray(seg_out["holdings_daily"], dtype=np.float64)
                    buckets["hold"].append(
                        h_flat.reshape((-1, n_syms)) if len(h_flat) else np.empty((0, n_syms), dtype=np.float64)
                    )

        if 0 < last_te_e < data.n_bars:
            equity_curve[last_te_e:] = last_eq

        d_times = _concat_parts(buckets["d_times"], np.int64)
        d_close = _concat_parts(buckets["d_close"], np.int64)
        d_known = _concat_parts(buckets["d_known"], np.int64)
        d_sess = _concat_parts(buckets["d_sess"], np.int32)
        d_eq = _concat_parts(buckets["d_eq"], np.float64)

        keep_arr: np.ndarray | None = None
        if len(d_sess) > 1:
            keep_idx: list[int] = []
            last_sid: int | None = None
            for i, sid_raw in enumerate(d_sess.tolist()):
                sid = int(sid_raw)
                if last_sid is not None and sid == last_sid:
                    keep_idx[-1] = i
                else:
                    keep_idx.append(i)
                    last_sid = sid
            if len(keep_idx) < len(d_sess):
                keep_arr = np.asarray(keep_idx, dtype=np.intp)
                d_times = d_times[keep_arr]
                d_close = d_close[keep_arr]
                d_known = d_known[keep_arr]
                d_sess = d_sess[keep_arr]
                d_eq = d_eq[keep_arr]

        seg_extras: dict[str, Any] = {}
        if not light:
            gross_arr = _concat_parts(buckets["gross"], np.float64)
            net_arr = _concat_parts(buckets["net"], np.float64)
            margin_arr = _concat_parts(buckets["margin"], np.float64)
            maint_arr = _concat_parts(buckets["maint"], np.float64)
            cash_arr = _concat_parts(buckets["cash"], np.float64)
            hold_mat = np.vstack(buckets["hold"]) if buckets["hold"] else np.empty((0, n_syms), dtype=np.float64)
            if keep_arr is not None:
                gross_arr = gross_arr[keep_arr]
                net_arr = net_arr[keep_arr]
                margin_arr = margin_arr[keep_arr]
                maint_arr = maint_arr[keep_arr]
                cash_arr = cash_arr[keep_arr]
                hold_mat = hold_mat[keep_arr]
            seg_extras = {
                "gross_exposure": gross_arr,
                "net_exposure": net_arr,
                "margin_used": margin_arr,
                "maint_margin": maint_arr,
                "cash_series": cash_arr,
                "holdings_daily": hold_mat.ravel(),
            }

        summary = self._session.finalize_and_collect(last_te_e - 1)
        return assemble_bar_result(
            self,
            summary=summary,
            equity_curve=equity_curve,
            daily_times_ns=d_times,
            daily_close_times_ns=d_close,
            daily_known_times_ns=d_known,
            daily_session_ids=d_sess,
            daily_equity_pts=d_eq,
            seg_extras=seg_extras,
            last_bar=last_te_e - 1,
        )

    def run_tick_parquet(
        self,
        files: list[tuple[str, int]],
        *,
        is_trade: bool = False,
        start_ns: int | None = None,
        end_ns: int | None = None,
        warmup_start_ns: int | None = None,
        carry_snapshot: str | None = None,
        record_history: bool = False,
        subdaily_bucket_ns: int = 300_000_000_000,
    ) -> RunResult:
        """Stream 65,536-row Parquet chunks through Rust (G1 cold stream, G3, G5, G6, Tick WF OOS)."""
        from ._runtime_results import assemble_tick_result
        from .loader import _bind_q_params

        norm_files = [(str(p), int(s)) for p, s in files]
        with _bind_q_params(self.config.params, needed=("talyx_quant" in sys.modules)):
            if carry_snapshot is not None:
                self.restore_snapshot_json(carry_snapshot)
            self._run_on_start_if_needed(False)
            if warmup_start_ns is not None and start_ns is not None and int(warmup_start_ns) < int(start_ns):
                self._warmup_mode = True
                self._session.begin_warmup_isolation()
                try:
                    self._session.run_tick_parquet(
                        self._dispatcher,
                        norm_files,
                        is_trade=bool(is_trade),
                        start_ns=int(warmup_start_ns),
                        end_ns=int(start_ns),
                        record_history=bool(record_history),
                        subdaily_bucket_ns=int(subdaily_bucket_ns),
                    )
                finally:
                    self._warmup_mode = False
                    self._session.end_warmup_isolation()
            summary = self._session.run_tick_parquet(
                self._dispatcher,
                norm_files,
                is_trade=bool(is_trade),
                start_ns=start_ns,
                end_ns=end_ns,
                record_history=bool(record_history),
                subdaily_bucket_ns=int(subdaily_bucket_ns),
            )
        return assemble_tick_result(self, summary)

    def run_tick_mmap_raw(
        self,
        mmap_path: str,
        *,
        start_ns: int | None = None,
        end_ns: int | None = None,
        warmup_start_ns: int | None = None,
        carry_snapshot: str | None = None,
        record_history: bool = False,
        subdaily_bucket_ns: int = 300_000_000_000,
    ) -> dict[str, Any]:
        """Run zero-copy 40B mmap ticks and return the raw Rust summary dict (ZERO numpy/pandas/pyarrow)."""
        from .loader import _bind_q_params

        with _bind_q_params(self.config.params, needed=("talyx_quant" in sys.modules)):
            if carry_snapshot is not None:
                self.restore_snapshot_json(carry_snapshot)
            self._run_on_start_if_needed(False)
            if warmup_start_ns is not None and start_ns is not None and int(warmup_start_ns) < int(start_ns):
                self._warmup_mode = True
                self._session.begin_warmup_isolation()
                try:
                    self._session.run_tick_mmap(
                        self._dispatcher,
                        str(mmap_path),
                        record_history=bool(record_history),
                        subdaily_bucket_ns=int(subdaily_bucket_ns),
                        start_ns=int(warmup_start_ns),
                        end_ns=int(start_ns),
                    )
                finally:
                    self._warmup_mode = False
                    self._session.end_warmup_isolation()
            return dict(
                self._session.run_tick_mmap(
                    self._dispatcher,
                    str(mmap_path),
                    record_history=bool(record_history),
                    subdaily_bucket_ns=int(subdaily_bucket_ns),
                    start_ns=start_ns,
                    end_ns=end_ns,
                )
            )

    def run_tick_mmap(
        self,
        mmap_path: str,
        *,
        start_ns: int | None = None,
        end_ns: int | None = None,
        warmup_start_ns: int | None = None,
        carry_snapshot: str | None = None,
        record_history: bool = False,
        subdaily_bucket_ns: int = 300_000_000_000,
    ) -> RunResult:
        """Run zero-copy 40B aligned read-only mmap ticks through Rust (G1 hot mmap, G2 sweep, G3)."""
        from ._runtime_results import assemble_tick_result

        summary = self.run_tick_mmap_raw(
            mmap_path,
            start_ns=start_ns,
            end_ns=end_ns,
            warmup_start_ns=warmup_start_ns,
            carry_snapshot=carry_snapshot,
            record_history=record_history,
            subdaily_bucket_ns=subdaily_bucket_ns,
        )
        return assemble_tick_result(self, summary)

    def run_tick_arrays(
        self,
        ts_ns: np.ndarray,
        price_a: np.ndarray,
        price_b: np.ndarray,
        *,
        is_trade: bool = False,
        symbol_idx: int = 0,
        record_history: bool = False,
        subdaily_bucket_ns: int = 300_000_000_000,
        bid_size: np.ndarray | None = None,
        ask_size: np.ndarray | None = None,
    ) -> RunResult:
        """Run in-memory tick arrays through Rust (unit tests & fast synthetic runs)."""
        import numpy as np

        from ._runtime_results import assemble_tick_result
        from .loader import _bind_q_params

        with _bind_q_params(self.config.params, needed=("talyx_quant" in sys.modules)):
            self._run_on_start_if_needed(False)
            summary = self._session.run_tick_arrays(
                self._dispatcher,
                np.ascontiguousarray(ts_ns, dtype=np.int64),
                np.ascontiguousarray(price_a, dtype=np.float64),
                np.ascontiguousarray(price_b, dtype=np.float64),
                is_trade=bool(is_trade),
                symbol_idx=int(symbol_idx),
                record_history=bool(record_history),
                subdaily_bucket_ns=int(subdaily_bucket_ns),
                bid_size=None if bid_size is None else np.ascontiguousarray(bid_size, dtype=np.float64),
                ask_size=None if ask_size is None else np.ascontiguousarray(ask_size, dtype=np.float64),
            )
        return assemble_tick_result(self, summary)
