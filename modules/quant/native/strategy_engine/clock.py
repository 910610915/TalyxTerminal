"""Four-phase simulation shared by full reports and parameter scans."""
from __future__ import annotations

import math
import sys
from datetime import date
from typing import Any

import numpy as np

from .. import metrics as M
from ..i18n import t


def _delisted_warning_message(symbol: str, price: str) -> str:
    return t(
        "{symbol}: delisted; position force-closed at last valid close {price} (note potential delisting valuation bias).",
        symbol=symbol,
        price=price,
    )
from . import matching
from .context import StrategyContext
from .market_data import MarketData
from .rules import MarketRules, rules_for_market
from .types import (
    BarsSlice,
    BarView,
    CapitalModel,
    EngineConfig,
    Fill,
    Order,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
    PositionSide,
    RunResult,
    TimeInForce,
    TradeRecord,
    TriggerBasis,
)

DAY_NS = 86_400_000_000_000


def _norm_ccy(code: str | None) -> str:
    c = str(code or "").strip().upper()
    return "USD" if c in ("USDT", "USDC", "BUSD") else c


class ClockEngine:
    """Market-agnostic 4-phase deterministic bar-level backtest engine."""

    def __init__(
        self,
        data: MarketData,
        strategy: Any,
        config: EngineConfig | None = None,
        *,
        rules: MarketRules | None = None,
    ) -> None:
        self.data = data
        self.strategy = strategy
        self.config = config or EngineConfig()
        if not data.specs:
            raise ValueError("MarketData must contain at least one instrument.")

        # Per-symbol MarketRules & CapitalModel dispatch (multi-market & multi-currency support)
        self.rules_by_sym: list[MarketRules] = [
            rules if rules is not None else rules_for_market(s.market)
            for s in data.specs
        ]
        self.rules: MarketRules = self.rules_by_sym[0]

        raw_currencies = {s.currency.upper() for s in data.specs}
        norm_currencies = {_norm_ccy(c) for c in raw_currencies}
        acct_ccy = self.config.currency.upper()
        norm_acct = _norm_ccy(acct_ccy)
        if data.fx_rates is None:
            if len(norm_currencies) > 1:
                raise ValueError(
                    f"Multi-currency strategy requires causal fx_rates in MarketData; got currencies {sorted(raw_currencies)}."
                )
            only_norm = next(iter(norm_currencies))
            if only_norm != norm_acct:
                only_raw = next(iter(raw_currencies))
                if any(r.strict_quote_currency for r in self.rules_by_sym):
                    raise ValueError(
                        f"Instrument quote currency ({only_raw}) must match account currency ({acct_ccy})."
                    )
                self.config.currency = only_raw
            else:
                self.config.currency = acct_ccy
        else:
            self.config.currency = acct_ccy

        self.capital_models: list[str] = [
            self.rules_by_sym[i].capital_model(
                spec,
                shorting=self.config.shorting,
                leverage=spec.leverage,
            )
            for i, spec in enumerate(data.specs)
        ]
        self.capital_model: str = self.capital_models[0]
        self._is_uniform_capital_model: bool = len(set(self.capital_models)) == 1
        self._is_uniform_rules: bool = len({type(r) for r in self.rules_by_sym}) == 1
        self._has_fx: bool = data.fx_rates is not None
        self._has_tax_fx: bool = data.tax_fx_rates is not None
        self._has_margin_fx: bool = data.margin_fx_rates is not None
        self._is_multi_calendar: bool = (data.bar_open_times_ns is not None) or (
            len({(s.calendar_id, s.timezone, s.day_start) for s in data.specs}) > 1
        )

        # Ledger state (single base-currency cash pool with causal FX conversion)
        self.cash: float = float(self.config.initial_capital)
        self.cash_by_ccy: dict[str, float] = {self.config.currency: self.cash}
        self.bankrupt: bool = False
        self.bankruptcy_deficit: float = 0.0
        self.bankrupt_bar: int | None = None
        self.pending_liquidation_syms: set[int] = set()
        self._warmup_mode: bool = False

        # Positions keyed by (symbol_idx, position_side) — seam for future hedge mode;
        # flat list _net_positions provides O(1) hot-path indexing without tuple allocation.
        self._net_positions: list[Position] = [
            Position(s, spec.symbol, PositionSide.NET) for s, spec in enumerate(data.specs)
        ]
        self.positions: dict[tuple[int, int], Position] = {
            (s, PositionSide.NET): pos for s, pos in enumerate(self._net_positions)
        }
        self._has_funding: bool = (
            any(bool(ev) for ev in data.funding_events)
            and any(r.supports_funding for r in self.rules_by_sym)
            and self.config.funding_enabled
        )
        self._has_swap: bool = (
            any(spec.market == "MT5_CFD" and spec.cfd_swap_mode != 0 and spec.cfd_swap_enabled for spec in data.specs)
            and self.config.swap_enabled
        )
        self._has_t_plus_1: bool = any(r.is_t_plus_1 for r in self.rules_by_sym)
        self._has_ca: bool = any(bool(acts) for acts in data.corporate_actions)
        self._has_delistings: bool = any(spec.delisted_at_ns is not None for spec in data.specs)
        self._liquidation_possible: bool = self.config.liquidation_enabled and any(
            cm != CapitalModel.CASH for cm in self.capital_models
        )
        self._needs_interest_close: bool = any(
            r.has_session_close_hook and cm == CapitalModel.STOCK_MARGIN
            for r, cm in zip(self.rules_by_sym, self.capital_models, strict=True)
        )
        self._day_iso_cache: dict[int, str] = {}
        self._n_syms: int = data._n_symbols
        self._active_pos_syms: list[int] = []
        self._next_funding_ns: int = (
            min((ev[0].time_ns for ev in data.funding_events if ev), default=1 << 62)
            if self._has_funding
            else (1 << 62)
        )

        # Precompute per-symbol session-end flags for staggered calendars
        n_bars_init = data.n_bars
        n_syms_init = data.n_symbols
        if n_bars_init > 0 and n_syms_init > 0:
            sym_se = np.zeros((n_bars_init, n_syms_init), dtype=np.bool_)
            for s in range(n_syms_init):
                valid_idx = np.flatnonzero(data.valid[:, s])
                if len(valid_idx) > 0:
                    sids = data.session_ids[valid_idx, s]
                    change = np.ones(len(valid_idx), dtype=np.bool_)
                    change[:-1] = sids[1:] != sids[:-1]
                    sym_se[valid_idx[change], s] = True
                elif not self._is_multi_calendar:
                    sym_se[:, s] = data.session_ends
            self._sym_session_ends = sym_se
        else:
            self._sym_session_ends = np.zeros((n_bars_init, n_syms_init), dtype=np.bool_)

        # Order books & short-circuit flags (E5)
        self.open_orders: list[Order] = []
        self._queued_open_orders: list[Order] = []   # nextOpen market orders waiting for Phase 1
        self._queued_close_orders: list[Order] = []  # nextClose market orders waiting for Phase 3
        self.all_orders: list[Order] = []
        self.fills: list[Fill] = []
        self.trades: list[TradeRecord] = []
        self.ledger: list[Any] = []
        self.warnings: list[dict[str, Any]] = list(data.data_warnings) + (list(data.funding_warnings) if self.config.funding_enabled else [])
        self.rebalance_calls: list[dict[str, Any]] = []

        self.has_open_orders: bool = False
        self.has_positions: bool = False
        self._next_order_id: int = 1
        self._next_fill_id: int = 1
        self._next_trade_id: int = 1
        self._next_oco_id: int = 1

        # Event index short-circuits per symbol (E5)
        n_syms = data.n_symbols
        self._next_ca_idx: list[int] = [0] * n_syms
        self._next_funding_idx: list[int] = [0] * n_syms
        self._prev_session_id: list[int] = [-1] * n_syms

        # Cost accumulators
        self.total_fees: float = 0.0
        self.total_tax: float = 0.0
        self.total_spread: float = 0.0
        self.total_impact: float = 0.0
        self.total_funding: float = 0.0
        self.total_swap: float = 0.0
        self.total_borrow: float = 0.0
        self.total_margin_interest: float = 0.0
        self.total_traded_notional: float = 0.0
        self.closed_pnls: list[float] = []
        self._use_mark_by_sym: list[bool] = [
            r.supports_funding and data.mark_open is not None for r in self.rules_by_sym
        ]
        self._use_mark = any(self._use_mark_by_sym)
        self._all_use_mark = bool(self._use_mark_by_sym) and all(self._use_mark_by_sym)
        self._volume_caps = any(sp.volume_cap_pct for sp in data.specs)
        self._volume_used: dict[int, float] = {}
        self._note: dict[int, tuple[str, float, float]] = {}
        self.assumptions = {"stopFirst": 0, "jointExtremes": 0}
        self.visible_bar = -1
        self.event_ns = 0
        self._event_prices = None
        self.capture_bar = -1
        self.order_snapshot = None
        self._margin_interest_charged_bar: int = -1

        # Bar-level intraday risk peak trackers
        self._peak_bar_equity: float = float(self.config.initial_capital)
        self._intraday_max_dd: float = 0.0
        self._intraday_peak_gross: float = 0.0
        self._intraday_peak_net_abs: float = 0.0
        self._intraday_peak_margin: float = 0.0
        self._intraday_peak_maint_margin: float = 0.0

        # Reusable scratch arrays & bar views (zero per-bar allocs!)
        self.current_bar: int = -1
        self._scratch_prices_a = np.zeros(n_syms, dtype=np.float64)
        self._scratch_prices_b = np.zeros(n_syms, dtype=np.float64)
        self._bar_views = [BarView(s, spec.symbol, spec.instrument_id) for s, spec in enumerate(data.specs)]
        self._bars_slice = BarsSlice(self._bar_views, data)

        self._bind_strategy_callbacks(strategy)
        self.ctx = StrategyContext(self, self.config.params)

    def _bind_strategy_callbacks(self, strategy: Any) -> None:
        self.strategy = strategy

        def _is_active_cb(fn: Any) -> bool:
            if not callable(fn):
                return False
            if type(fn).__dictoffset__ != 0 and vars(fn).get("_talyx_base_noop"):
                return False
            return True

        def _has_cb(name: str) -> bool:
            if type(strategy).__dictoffset__ != 0:
                inst_dict = vars(strategy)
                if name in inst_dict:
                    return _is_active_cb(inst_dict[name])
            for base in type(strategy).__mro__:
                if name in base.__dict__:
                    return _is_active_cb(base.__dict__[name])
            return False

        self._has_on_start = _has_cb("on_start")
        self._has_on_bars = _has_cb("on_bars")
        self._has_on_bar = _has_cb("on_bar")
        self._has_on_fill = _has_cb("on_fill")
        self._has_on_order_status = _has_cb("on_order_status")
        self._has_on_order_rejected = _has_cb("on_order_rejected")
        self._has_on_corporate_action = _has_cb("on_corporate_action")

    # ── Per-symbol dispatch & causal FX helpers ───────────────────────────────

    def rules_for(self, sym_idx: int) -> MarketRules:
        return self.rules_by_sym[sym_idx]

    def capital_model_for(self, sym_idx: int) -> str:
        return self.capital_models[sym_idx]

    def fx_rate_at(self, bar_idx: int, sym_idx: int) -> float:
        """Causal FX multiplier converting instrument ``sym_idx`` currency -> account base currency."""
        if not self._has_fx:
            return 1.0
        fx = self.data.fx_rates
        if 0 <= bar_idx < self.data.n_bars:
            val = float(fx[bar_idx, sym_idx])
            if math.isfinite(val) and val > 0.0:
                return val
        pos = self._net_positions[sym_idx]
        if pos.last_valid_fx > 0.0 and math.isfinite(pos.last_valid_fx):
            return pos.last_valid_fx
        return 1.0

    def tax_fx_rate_at(self, bar_idx: int, sym_idx: int) -> float:
        """Causal FX multiplier converting stamp-duty/tax currency -> account base currency."""
        if self._has_tax_fx and 0 <= bar_idx < self.data.n_bars:
            val = float(self.data.tax_fx_rates[bar_idx, sym_idx])
            if math.isfinite(val) and val > 0.0:
                return val
        return self.fx_rate_at(bar_idx, sym_idx)

    def margin_fx_rate_at(self, bar_idx: int, sym_idx: int, price: float = 0.0) -> float:
        """Causal FX multiplier converting MT5 CFD margin currency -> account base currency."""
        spec = self.data.specs[sym_idx]
        m_ccy = _norm_ccy(spec.cfd_currency_margin)
        if not m_ccy:
            return self.fx_rate_at(bar_idx, sym_idx)
        if m_ccy == _norm_ccy(self.config.currency):
            return 1.0
        if self._has_margin_fx and 0 <= bar_idx < self.data.n_bars:
            val = float(self.data.margin_fx_rates[bar_idx, sym_idx])
            if math.isfinite(val) and val > 0.0:
                return val
        if spec.cfd_currency_base and m_ccy == _norm_ccy(spec.cfd_currency_base) and math.isfinite(price) and price > 0.0:
            return price * self.fx_rate_at(bar_idx, sym_idx)
        return self.fx_rate_at(bar_idx, sym_idx)

    def deposit_fx_rate_at(self, bar_idx: int, sym_idx: int, price: float = 0.0) -> float | None:
        """Causal FX multiplier converting MT5 CFD deposit currency (tickValueCurrency) -> account base currency."""
        spec = self.data.specs[sym_idx]
        tv_ccy = _norm_ccy(spec.cfd_tick_value_currency)
        acct_ccy = _norm_ccy(self.config.currency)
        if not tv_ccy or not acct_ccy or tv_ccy == acct_ccy:
            return 1.0
        if tv_ccy == _norm_ccy(spec.currency):
            return self.fx_rate_at(bar_idx, sym_idx)
        if (
            self._has_margin_fx
            and spec.cfd_currency_margin
            and tv_ccy == _norm_ccy(spec.cfd_currency_margin)
            and 0 <= bar_idx < self.data.n_bars
        ):
            val = float(self.data.margin_fx_rates[bar_idx, sym_idx])
            if math.isfinite(val) and val > 0.0:
                return val
        if spec.cfd_currency_base and tv_ccy == _norm_ccy(spec.cfd_currency_base) and math.isfinite(price) and price > 0.0:
            return price * self.fx_rate_at(bar_idx, sym_idx)
        if 0 <= bar_idx < self.data.n_bars:
            if self._has_fx:
                for other_s, other_spec in enumerate(self.data.specs):
                    if other_s != sym_idx and _norm_ccy(other_spec.currency) == tv_ccy:
                        val = float(self.data.fx_rates[bar_idx, other_s])
                        if math.isfinite(val) and val > 0.0:
                            return val
            if self._has_margin_fx:
                for other_s, other_spec in enumerate(self.data.specs):
                    if (
                        other_s != sym_idx
                        and other_spec.cfd_currency_margin
                        and _norm_ccy(other_spec.cfd_currency_margin) == tv_ccy
                    ):
                        val = float(self.data.margin_fx_rates[bar_idx, other_s])
                        if math.isfinite(val) and val > 0.0:
                            return val
            if self._has_tax_fx:
                for other_s, other_spec in enumerate(self.data.specs):
                    if (
                        other_s != sym_idx
                        and other_spec.tax_currency
                        and _norm_ccy(other_spec.tax_currency) == tv_ccy
                    ):
                        val = float(self.data.tax_fx_rates[bar_idx, other_s])
                        if math.isfinite(val) and val > 0.0:
                            return val
        return None

    def _mark_row(self, mark_row: np.ndarray | None, raw_row: np.ndarray) -> np.ndarray:
        """Blend per-symbol mark prices for perpetuals with raw prices for non-perpetual symbols."""
        if not self._use_mark or mark_row is None:
            return raw_row
        if self._all_use_mark:
            return mark_row
        out = raw_row.copy()
        for s, use_m in enumerate(self._use_mark_by_sym):
            if use_m:
                out[s] = mark_row[s]
        return out

    def portfolio_maintenance_margin(self, prices: Any) -> float:
        """Total portfolio maintenance margin in account currency dispatched per symbol."""
        if not self.has_positions:
            return 0.0
        total = 0.0
        bar_idx = self.current_bar
        net_pos = self._net_positions
        for s in self._active_pos_syms:
            pos = net_pos[s]
            if pos.qty == 0.0:
                continue
            px = float(prices[s]) if (isinstance(prices, dict) and s in prices) or not isinstance(prices, dict) else pos.last_valid_price
            if not math.isfinite(px) or px <= 0.0:
                px = pos.last_valid_price
            fx = self.fx_rate_at(bar_idx, s)
            total += self.rules_by_sym[s].position_maintenance_margin(self, s, pos, px, fx)
        return total

    def portfolio_initial_margin(self, prices: Any) -> float:
        """Total portfolio initial margin in account currency dispatched per symbol."""
        if not self.has_positions:
            return 0.0
        total = 0.0
        bar_idx = self.current_bar
        net_pos = self._net_positions
        for s in self._active_pos_syms:
            pos = net_pos[s]
            if pos.qty == 0.0:
                continue
            px = float(prices[s]) if (isinstance(prices, dict) and s in prices) or not isinstance(prices, dict) else pos.last_valid_price
            if not math.isfinite(px) or px <= 0.0:
                px = pos.last_valid_price
            fx = self.fx_rate_at(bar_idx, s)
            total += self.rules_by_sym[s].position_initial_margin(self, s, pos, px, fx)
        return total

    # ── Ledger & equity helpers ───────────────────────────────────────────────

    def adjust_cash(self, delta: float) -> None:
        self.cash += delta
        self.cash_by_ccy[self.config.currency] = self.cash

    def total_locked_short_proceeds(self) -> float:
        total = 0.0
        net_pos = self._net_positions
        for s in self._active_pos_syms:
            total += net_pos[s].locked_short_proceeds
        return total

    def portfolio_equity_row(self, price_row: np.ndarray, valid_row: np.ndarray) -> float:
        """Fast O(|held|) mark-to-market equity in account base currency dispatched per symbol."""
        if not self.has_positions:
            return self.cash
        specs = self.data.specs
        net_pos = self._net_positions
        all_valid = self.data.all_valid
        bar_idx = self.current_bar
        cms = self.capital_models
        eq = self.cash
        for s in self._active_pos_syms:
            pos = net_pos[s]
            px = float(price_row[s]) if (all_valid or valid_row[s]) else pos.last_valid_price
            fx = self.fx_rate_at(bar_idx, s)
            cm = cms[s]
            if cm == CapitalModel.MARGIN_WALLET:
                eq += pos.qty * specs[s].contract_multiplier * (px - pos.avg_entry_price) * fx
            elif cm == CapitalModel.STOCK_MARGIN:
                eq += pos.locked_short_proceeds + pos.qty * specs[s].contract_multiplier * px * fx
            else:
                eq += pos.qty * specs[s].contract_multiplier * px * fx
        return eq

    def portfolio_equity_at(self, prices: Any) -> float:
        """Compute mark-to-market equity across all open positions in account base currency."""
        if not self.has_positions:
            return self.cash
        specs = self.data.specs
        net_pos = self._net_positions
        bar_idx = self.current_bar
        cms = self.capital_models
        eq = self.cash
        is_dict = isinstance(prices, dict)
        for s in self._active_pos_syms:
            pos = net_pos[s]
            px = float(prices[s]) if (not is_dict or s in prices) else pos.last_valid_price
            if not math.isfinite(px) or px <= 0.0:
                px = pos.last_valid_price
            fx = self.fx_rate_at(bar_idx, s)
            cm = cms[s]
            if cm == CapitalModel.MARGIN_WALLET:
                eq += pos.qty * specs[s].contract_multiplier * (px - pos.avg_entry_price) * fx
            elif cm == CapitalModel.STOCK_MARGIN:
                eq += pos.locked_short_proceeds + pos.qty * specs[s].contract_multiplier * px * fx
            else:
                eq += pos.qty * specs[s].contract_multiplier * px * fx
        return eq

    def current_equity(self) -> float:
        if self.bankrupt:
            return 0.0
        t = self.current_bar
        if t < 0 or not self.has_positions:
            return max(0.0, self.cash)
        return max(0.0, self.portfolio_equity_at(self._event_prices))

    def event_price(self, s: int) -> float:
        if self.current_bar < 0:
            return float("nan")
        if not self.data.valid[self.current_bar, s]:
            return self._net_positions[s].last_valid_price
        if isinstance(self._event_prices, dict) and s not in self._event_prices:
            return float(self.data.raw_open[self.current_bar, s])
        return float(self._event_prices[s])

    def eligible(self, order: Order, bar: int) -> bool:
        if bar < order.active_bar:
            return False
        if order.parent_id != 0:
            return True
        s = order.symbol_idx
        bar_open = (
            int(self.data.bar_open_times_ns[bar, s])
            if self.data.bar_open_times_ns is not None
            else int(self.data.open_times_ns[bar])
        )
        return order.created_time_ns <= bar_open


    def _day_iso(self, session_ord: int) -> str:
        cached = self._day_iso_cache.get(session_ord)
        if cached is None:
            cached = date.fromordinal(session_ord).isoformat()
            self._day_iso_cache[session_ord] = cached
        return cached

    def _recompute_has_positions(self) -> None:
        active = self._active_pos_syms
        active.clear()
        for s, pos in enumerate(self._net_positions):
            if pos.qty != 0.0:
                active.append(s)
        self.has_positions = bool(active)

    def _recompute_has_open_orders(self) -> None:
        self.has_open_orders = bool(self.open_orders or self._queued_open_orders or self._queued_close_orders)

    # ── Order lifecycle ───────────────────────────────────────────────────────

    def next_oco_group(self) -> int:
        gid = self._next_oco_id
        self._next_oco_id += 1
        return gid

    def submit_order(
        self,
        *,
        symbol_idx: int,
        side: int,
        order_type: int,
        qty: float,
        limit_price: float = 0.0,
        trigger_price: float = 0.0,
        tif: int = TimeInForce.GTC,
        reduce_only: bool = False,
        trigger_basis: int = TriggerBasis.LAST,
        position_side: int = PositionSide.NET,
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
        is_delisting_exit: bool = False,
        is_liquidation: bool = False,
        allow_same_bar_phase2: bool = False,
    ) -> Order | None:
        if self._warmup_mode:
            return None
        if self.bankrupt and not is_liquidation:
            return None
        spec = self.data.specs[symbol_idx]
        rules = self.rules_by_sym[symbol_idx]
        pos = self.positions[(symbol_idx, position_side)]

        if self.data.membership is not None and not is_liquidation and not is_delisting_exit:
            if self.visible_bar < 0 or not self.data.membership[self.visible_bar, symbol_idx]:
                if pos.qty * side >= 0 or qty > abs(pos.qty):
                    self._record_skipped(symbol_idx, f"outside_universe:{spec.symbol}")
                    return None
                reduce_only = True

        # Enforce shorting="off" on cash / non-shortable markets
        if side == OrderSide.SELL and self.config.shorting == "off" and not is_liquidation:
            if pos.qty <= 0.0:
                self._record_skipped(symbol_idx, f"shorting_disabled:{spec.symbol}")
                return None
            if qty > pos.qty:
                qty = pos.qty
                is_full_close = True
            reduce_only = True

        # Automatic lot-size floor rounding (E4: odd-lot allowed ONLY on full close; < 1 lot skipped & logged)
        if not is_liquidation and not is_delisting_exit:
            rounded_qty, skip_reason = rules.round_qty(
                spec,
                qty,
                is_full_close=is_full_close,
                current_pos_qty=pos.qty,
                side=side,
            )
            if rounded_qty <= 0.0:
                self._record_skipped(symbol_idx, f"skipped_{skip_reason or 'below_min_lot'}:{spec.symbol} (raw_qty={qty:.6g})")
                return None
            qty = rounded_qty

        t = self.current_bar
        now_ns = self.event_ns
        oid = self._next_order_id
        self._next_order_id += 1

        order = Order(
            order_id=oid,
            symbol_idx=symbol_idx,
            symbol=spec.symbol,
            side=side,
            position_side=position_side,
            order_type=order_type,
            qty=qty,
            limit_price=limit_price,
            trigger_price=trigger_price,
            tif=tif,
            reduce_only=reduce_only,
            trigger_basis=trigger_basis,
            created_bar=t,
            created_time_ns=now_ns,
            tag=tag,
            oco_group=oco_group,
            parent_id=parent_id,
            stop_loss=stop_loss,
            take_profit=take_profit,
            stop_limit_price=stop_limit_price,
            stop_trigger_basis=stop_trigger_basis,
            is_strategy_risk_order=is_strategy_risk_order,
            fill_on=fill_on,
            is_full_close=is_full_close,
            is_delisting_exit=is_delisting_exit,
            is_liquidation=is_liquidation,
        )
        order.active_bar = max(self.config.trade_from_bar, t if allow_same_bar_phase2 else t + 1)
        if not self.config.lightweight:
            self.all_orders.append(order)

        if order_type == OrderType.MARKET:
            if fill_on == "nextClose":
                self._queued_close_orders.append(order)
            else:
                self._queued_open_orders.append(order)
        else:
            self.open_orders.append(order)
        self.has_open_orders = True

        if self._has_on_order_status and not is_liquidation:
            self.strategy.on_order_status(self.ctx, order)
        return order

    def _record_skipped(self, sym_idx: int, reason: str) -> None:
        if not self.config.lightweight:
            self.ctx.log(reason, kind="OrderSkipped", instrument=self.data.specs[sym_idx].symbol)

    def cancel_order(self, order_or_id: Order | int, *, reason: str = "cancelled") -> bool:
        target: Order | None = None
        if isinstance(order_or_id, Order):
            target = order_or_id
        else:
            for bucket in (self.open_orders, self._queued_open_orders, self._queued_close_orders):
                for o in bucket:
                    if o.order_id == order_or_id:
                        target = o
                        break
                if target is not None:
                    break
        if target is None or target.status in (OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.EXPIRED):
            return False
        target.status = OrderStatus.CANCELLED
        target.reason = reason
        for bucket in (self.open_orders, self._queued_open_orders, self._queued_close_orders):
            if target in bucket:
                bucket.remove(target)
        self._recompute_has_open_orders()
        if self._has_on_order_status:
            self.strategy.on_order_status(self.ctx, target)
        return True

    def expire_order(self, order: Order, *, reason: str = "expired") -> None:
        if order.status in (OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.EXPIRED):
            return
        order.status = OrderStatus.EXPIRED
        order.reason = reason
        if order in self.open_orders:
            self.open_orders.remove(order)
        self._recompute_has_open_orders()
        if self._has_on_order_status:
            self.strategy.on_order_status(self.ctx, order)

    def _reject_order(self, order: Order, reason: str) -> None:
        order.status = OrderStatus.PARTIALLY_FILLED if order.filled_qty > 0.0 else OrderStatus.REJECTED
        order.reason = reason
        for bucket in (self.open_orders, self._queued_open_orders, self._queued_close_orders):
            if order in bucket:
                bucket.remove(order)
        self._recompute_has_open_orders()
        if self._has_on_order_rejected:
            self.strategy.on_order_rejected(self.ctx, order)
        elif self._has_on_order_status:
            self.strategy.on_order_status(self.ctx, order)

    def cancel_all_orders(self, sym_idx: int | None = None, *, reason: str = "cancelled_all") -> int:
        count = 0
        for bucket in (self.open_orders, self._queued_open_orders, self._queued_close_orders):
            for order in list(bucket):
                if sym_idx is None or order.symbol_idx == sym_idx:
                    if self.cancel_order(order, reason=reason):
                        count += 1
        return count

    def _cancel_oco_siblings(self, filled_order: Order) -> None:
        gid = filled_order.oco_group
        if gid <= 0:
            return
        for other in list(self.open_orders):
            if other is not filled_order and other.oco_group == gid:
                self.cancel_order(other, reason="oco_sibling_filled")

    def _fees(self, order, qty, price, day, is_maker, *, commit=False):
        # One contract note per order and trading day. Partial fills pay only
        # the incremental rounded duty, not a fresh minimum at every match.
        s = order.symbol_idx
        spec = self.data.specs[s]
        rules = self.rules_by_sym[s]
        multiple = self.config.cost_multiple
        fee, tax = rules.commission_and_tax(spec, order.side, qty, price, day,
                                            is_maker=is_maker, cost_multiple=multiple)
        if rules.tax_rounding(spec, day):
            previous = self._note.get(order.order_id)
            value = price * qty * spec.contract_multiplier
            prior = 0.0
            if previous and previous[0] == day:
                value += previous[1]
                prior = previous[2]
                _, tax = rules.commission_and_tax(
                    spec, order.side, 1.0, value / spec.contract_multiplier, day,
                    is_maker=is_maker, cost_multiple=multiple,
                )
            if commit:
                self._note[order.order_id] = (day, value, tax)
            tax -= prior
        return fee, tax

    # ── Fill execution & accounting ───────────────────────────────────────────

    def _try_fill_order(
        self,
        order: Order,
        bar_idx: int,
        base_price: float,
        *,
        phase: int,
        is_maker: bool = False,
        keep_open_on_block: bool = False,
    ) -> bool:
        s = order.symbol_idx
        spec = self.data.specs[s]
        rules = self.rules_by_sym[s]
        pos = self.positions[(s, order.position_side)]
        qty = order.remaining_qty
        if self.bankrupt or qty <= 0.0:
            return False
        if self.data.membership is not None and not order.is_liquidation and not order.is_delisting_exit:
            if self.visible_bar < 0 or not self.data.membership[self.visible_bar, s]:
                if pos.qty * order.side >= 0:
                    self._reject_order(order, "outside_universe")
                    return False
                order.reduce_only = True
        if spec.delisted_at_ns is not None and self.event_ns >= spec.delisted_at_ns and not order.is_delisting_exit:
            self._reject_order(order, "delisted")
            return False

        # Reduce-only clamping (prevents double-close reversal across Phase 1 gap + nextOpen!)
        if order.reduce_only:
            if pos.qty == 0.0:
                self.cancel_order(order, reason="reduce_only_no_position")
                return False
            if (pos.qty > 0.0 and order.side != OrderSide.SELL) or (pos.qty < 0.0 and order.side != OrderSide.BUY):
                self.cancel_order(order, reason="reduce_only_wrong_side")
                return False
            if qty > abs(pos.qty):
                qty = abs(pos.qty)

        # T+1 sellable_qty gate (blocks same-day sell AND same-day Bracket stop-loss on A-shares!)
        if order.side == OrderSide.SELL and pos.qty > 0.0 and not order.is_delisting_exit and not order.is_liquidation:
            sellable = rules.sellable_qty(self, s, order)
            if sellable <= 1e-12:
                if keep_open_on_block:
                    if not self.config.lightweight:
                        self.ctx.log(
                            f"Order #{order.order_id} ({order.tag or OrderType.label(order.order_type)}) blocked: t_plus_1_locked",
                            kind="Not filled",
                            instrument=spec.symbol,
                        )
                    if self._has_on_order_rejected:
                        order.reason = "t_plus_1_locked"
                        self.strategy.on_order_rejected(self.ctx, order)
                    return False
                self._reject_order(order, "t_plus_1_locked")
                return False
            if qty > sellable and (rules.is_t_plus_1 or order.reduce_only):
                qty = sellable

        # Market rules can_fill gate (daily limit-up / limit-down / halted)
        can, block_reason = rules.can_fill(self, order, bar_idx, base_price, phase=phase)
        if not can:
            if keep_open_on_block:
                return False
            self._reject_order(order, block_reason or "cannot_fill")
            return False

        # Optional liquidity volume cap (costs.volumeCapPct)
        if spec.volume_cap_pct is not None and spec.volume_cap_pct > 0.0 and not order.is_liquidation and not order.is_delisting_exit:
            bar_vol = float(self.data.raw_volume[bar_idx, s])
            if not math.isfinite(bar_vol):
                raise ValueError(f"{spec.symbol}: missing volume for participation limit")
            if bar_vol > 0.0:
                max_vol_qty = bar_vol * (spec.volume_cap_pct / 100.0) - self._volume_used.get(s, 0.0)
                if qty > max_vol_qty:
                    capped, _ = rules.round_qty(
                        spec,
                        max_vol_qty,
                        is_full_close=False,
                        current_pos_qty=pos.qty,
                        side=order.side,
                    )
                    if capped <= 0.0:
                        if keep_open_on_block:
                            return False
                        self._reject_order(order, "volume_cap")
                        return False
                    qty = capped

        # Compute execution price with spread & market impact
        exec_px, spread_cost, impact_cost = rules.execution_price(
            spec,
            order.side,
            base_price,
            qty,
            bar_idx,
            s,
            self.data,
            is_maker=is_maker,
            cost_multiple=self.config.cost_multiple,
        )
        if exec_px <= 0.0 or not math.isfinite(exec_px):
            self._reject_order(order, "invalid_price")
            return False

        day_iso = date.fromordinal(int(self.data.session_ids[bar_idx, s])).isoformat()
        fee, tax = self._fees(order, qty, exec_px, day_iso, is_maker)
        fx = self.fx_rate_at(bar_idx, s)
        tax_fx = self.tax_fx_rate_at(bar_idx, s)

        # Affordability / margin check for position-increasing AND reversal orders (E4)
        signed_delta = qty if order.side == OrderSide.BUY else -qty
        if pos.qty == 0.0 or pos.qty * signed_delta > 0.0:
            closing_qty = 0.0
            increasing_qty = qty
        elif qty <= abs(pos.qty) + 1e-12:
            closing_qty = qty
            increasing_qty = 0.0
        else:
            closing_qty = abs(pos.qty)
            increasing_qty = qty - closing_qty

        if increasing_qty > 0.0 and not order.is_liquidation and not order.is_delisting_exit:
            equity = self.current_equity()
            held = 0.0 if closing_qty else abs(pos.qty)
            allowed = equity * self.config.max_position / (spec.contract_multiplier * exec_px * fx) - held
            if increasing_qty > allowed + 1e-10:
                increasing_qty, _ = rules.round_qty(spec, allowed, side=order.side)
                order.reason = "max_position"
                if increasing_qty <= 0 and not closing_qty:
                    if keep_open_on_block:
                        return False
                    self._reject_order(order, order.reason)
                    return False
                fee, tax = self._fees(order, closing_qty + increasing_qty, exec_px, day_iso, is_maker)
            ok_aff, adj_inc_qty, aff_reason = self._check_affordability(
                spec,
                pos,
                order.side,
                increasing_qty,
                exec_px,
                fee * fx + tax * tax_fx,
                bar_idx,
                phase=phase,
                sym_idx=s,
                base_price=base_price,
                closing_qty=closing_qty,
            )
            if not ok_aff and closing_qty:
                order.reason = aff_reason
                adj_inc_qty = 0.0
            elif not ok_aff:
                if keep_open_on_block:
                    return False
                self._reject_order(order, aff_reason or "insufficient_funds")
                return False
            elif aff_reason:
                order.reason = aff_reason
            adj_total = closing_qty + adj_inc_qty
            if adj_total < qty - 1e-12:
                qty = adj_total
                exec_px, spread_cost, impact_cost = rules.execution_price(
                    spec, order.side, base_price, qty, bar_idx, s, self.data, is_maker=is_maker, cost_multiple=self.config.cost_multiple
                )
                fee, tax = self._fees(order, qty, exec_px, day_iso, is_maker)

        if order.order_type == OrderType.LIMIT and order.side * (exec_px - order.limit_price) > 1e-10:
            return False
        if spec.volume_cap_pct:
            self._volume_used[s] = self._volume_used.get(s, 0.0) + qty
        if rules.tax_rounding(spec, day_iso):
            self._fees(order, qty, exec_px, day_iso, is_maker, commit=True)
        # Execute fill and update position & cash IMMEDIATELY!
        self._apply_fill(order, bar_idx, qty, exec_px, base_price, fee, tax, spread_cost, impact_cost, phase=phase)
        return True

    def _check_affordability(
        self,
        spec: Any,
        pos: Position,
        side: int,
        increasing_qty: float,
        exec_px: float,
        est_cost_base: float,
        bar_idx: int,
        *,
        phase: int,
        sym_idx: int,
        base_price: float,
        closing_qty: float = 0.0,
    ) -> tuple[bool, float, str | None]:
        """Verify cash or margin availability on the net increasing portion (symmetric floor rounding in CASH & margin)."""
        cm = self.capital_models[sym_idx]
        rules = self.rules_by_sym[sym_idx]
        mult = spec.contract_multiplier
        fx = self.fx_rate_at(bar_idx, sym_idx)
        notional_base = increasing_qty * mult * exec_px * fx

        if cm == CapitalModel.CASH:
            if side == OrderSide.SELL:
                return True, increasing_qty, None
            needed = notional_base + est_cost_base
            if needed <= self.cash + 1e-9:
                return True, increasing_qty, None
            if self.cash <= 0.0:
                return False, 0.0, "insufficient_cash"
            unit = mult * exec_px * fx * (1.0 + max(spec.commission_rate, spec.taker_fee))
            raw_aff = max(0.0, (self.cash - spec.commission_min * fx) / unit) if unit > 0.0 else 0.0
            rounded, _ = rules.round_qty(spec, raw_aff, current_pos_qty=pos.qty, side=side)
            if rounded <= 0.0:
                return False, 0.0, "insufficient_cash"
            return True, rounded, None

        # Margin Wallet or Stock Margin: value existing positions at execution-phase reference prices
        prices = self._scratch_prices_a
        for i in self._active_pos_syms:
            prices[i] = self.event_price(i)

        eq = self.portfolio_equity_at(prices)
        if eq <= 0.0:
            return False, 0.0, "insufficient_margin"
        used_im = self.portfolio_initial_margin(prices)
        lev = max(spec.leverage, 1.0)
        if spec.market == "MT5_CFD" and spec.cfd_margin_initial > 0.0:
            im_per_unit = spec.cfd_margin_initial * self.margin_fx_rate_at(bar_idx, sym_idx, exec_px)
        elif spec.market == "MT5_CFD" and spec.cfd_margin_rate > 0.0:
            im_per_unit = mult * exec_px * fx * spec.cfd_margin_rate
        else:
            im_per_unit = mult * exec_px * fx / lev

        # Closing an existing opposite position in a reversal releases its initial margin (and short proceeds)
        if closing_qty > 0.0:
            ref_px = float(prices[sym_idx]) if (math.isfinite(float(prices[sym_idx])) and float(prices[sym_idx]) > 0.0) else pos.last_valid_price
            if spec.market == "MT5_CFD" and spec.cfd_margin_initial > 0.0:
                closed_im = closing_qty * spec.cfd_margin_initial * self.margin_fx_rate_at(bar_idx, sym_idx, ref_px)
            elif spec.market == "MT5_CFD" and spec.cfd_margin_rate > 0.0:
                closed_im = closing_qty * mult * ref_px * fx * spec.cfd_margin_rate
            else:
                closed_im = closing_qty * mult * ref_px * fx / lev
        else:
            closed_im = 0.0
        free_im = eq - (used_im - closed_im)

        fee_rate = max(spec.commission_rate, spec.taker_fee) * self.config.cost_multiple
        per_unit_fee = (mult * exec_px * fee_rate + spec.commission_per_lot * self.config.cost_multiple + spec.commission_per_share * self.config.cost_multiple) * fx
        min_fee_base = spec.commission_min * self.config.cost_multiple * fx

        max_budget = free_im
        if cm == CapitalModel.STOCK_MARGIN and side == OrderSide.BUY and lev <= 1.0:
            post_close_cash = self.cash
            if closing_qty > 0.0 and pos.qty < 0.0:
                frac = min(1.0, closing_qty / abs(pos.qty))
                post_close_cash += pos.locked_short_proceeds * frac - closing_qty * mult * exec_px * fx
            if post_close_cash <= 0.0:
                return False, 0.0, "insufficient_free_cash_short_proceeds_locked"
            if notional_base + est_cost_base > post_close_cash + 1e-9:
                # Check if free_im is also exhausted first
                if free_im <= 1e-9:
                    return False, 0.0, "insufficient_margin"
                max_budget = min(max_budget, post_close_cash)

        req_im = increasing_qty * im_per_unit + est_cost_base
        if req_im <= max_budget + 1e-6:
            return True, increasing_qty, None

        # Symmetric floor rounding to max affordable quantity on margin accounts (matches CASH behavior)
        if max_budget <= 1e-9:
            return False, 0.0, "insufficient_margin"
        unit_req = im_per_unit + per_unit_fee
        raw_aff = max(0.0, (max_budget - min_fee_base) / unit_req) if unit_req > 0.0 else 0.0
        rounded, _ = rules.round_qty(spec, raw_aff, current_pos_qty=pos.qty, side=side)
        if rounded <= 0.0:
            return False, 0.0, "insufficient_margin"
        # Verify rounded quantity fits within budget
        if rounded * im_per_unit + max(min_fee_base, rounded * per_unit_fee) > max_budget + 1e-6:
            step = spec.qty_step if spec.qty_step > 0.0 else spec.min_qty
            if step > 0.0:
                rounded = max(0.0, rounded - step)
                rounded, _ = rules.round_qty(spec, rounded, current_pos_qty=pos.qty, side=side)
        if rounded <= 0.0:
            return False, 0.0, "insufficient_margin"
        return True, rounded, "insufficient_margin"

    def _apply_fill(
        self,
        order: Order,
        bar_idx: int,
        qty: float,
        exec_px: float,
        base_price: float,
        fee: float,
        tax: float,
        spread_cost: float,
        impact_cost: float,
        *,
        phase: int,
    ) -> None:
        s = order.symbol_idx
        spec = self.data.specs[s]
        rules = self.rules_by_sym[s]
        pos = self.positions[(s, order.position_side)]
        mult = spec.contract_multiplier
        cm = self.capital_models[s]
        signed_qty = qty if order.side == OrderSide.BUY else -qty

        open_ns = (
            int(self.data.bar_open_times_ns[bar_idx, s])
            if self.data.bar_open_times_ns is not None
            else int(self.data.open_times_ns[bar_idx])
        )
        fill_time_ns = self.event_ns
        fx = self.fx_rate_at(bar_idx, s)
        tax_fx = self.tax_fx_rate_at(bar_idx, s)

        fee_base = fee * fx
        tax_base = tax * tax_fx
        spread_base = spread_cost * fx
        impact_base = impact_cost * fx
        total_fee_base = fee_base + tax_base

        self.total_fees += fee_base
        self.total_tax += tax_base
        self.total_spread += spread_base
        self.total_impact += impact_base
        self.total_traded_notional += abs(qty * mult * exec_px * fx)

        old_qty = pos.qty
        new_qty = old_qty + signed_qty
        if abs(new_qty) < 1e-12:
            new_qty = 0.0

        # Track whether this fill closed (or reversed) an existing trade
        closed_qty = 0.0
        opened_qty = 0.0
        if old_qty == 0.0:
            opened_qty = abs(signed_qty)
        elif old_qty * signed_qty > 0.0:
            opened_qty = abs(signed_qty)
        else:
            if abs(signed_qty) <= abs(old_qty) + 1e-12:
                closed_qty = abs(signed_qty)
            else:
                closed_qty = abs(old_qty)
                opened_qty = abs(signed_qty) - abs(old_qty)

        # Update cash & locked_short_proceeds in account base currency according to per-symbol Capital Model
        if cm == CapitalModel.MARGIN_WALLET:
            if closed_qty > 0.0:
                sign_old = 1.0 if old_qty > 0.0 else -1.0
                realized = sign_old * closed_qty * mult * (exec_px - pos.avg_entry_price) * fx
                self.adjust_cash(realized)
                pos.trade_realized_partial += realized
            self.adjust_cash(-total_fee_base)
        elif cm == CapitalModel.STOCK_MARGIN:
            if old_qty >= 0.0 and signed_qty > 0.0:
                self.adjust_cash(-(qty * mult * exec_px * fx) - total_fee_base)
            elif old_qty > 0.0 and signed_qty < 0.0:
                if closed_qty > 0.0:
                    self.adjust_cash(closed_qty * mult * exec_px * fx)
                if opened_qty > 0.0:
                    pos.locked_short_proceeds += opened_qty * mult * exec_px * fx
                self.adjust_cash(-total_fee_base)
            elif old_qty <= 0.0 and signed_qty < 0.0:
                pos.locked_short_proceeds += qty * mult * exec_px * fx
                self.adjust_cash(-total_fee_base)
            else:
                if closed_qty > 0.0:
                    frac = closed_qty / abs(old_qty)
                    released = pos.locked_short_proceeds * frac
                    pos.locked_short_proceeds -= released
                    self.adjust_cash(released - closed_qty * mult * exec_px * fx)
                if opened_qty > 0.0:
                    self.adjust_cash(-(opened_qty * mult * exec_px * fx))
                self.adjust_cash(-total_fee_base)
        else:
            if order.side == OrderSide.BUY:
                self.adjust_cash(-(qty * mult * exec_px * fx) - total_fee_base)
            else:
                self.adjust_cash(qty * mult * exec_px * fx - total_fee_base)

        # Pro-rate transaction costs between closed and newly opened portions on reversal fills
        if closed_qty > 0.0 and opened_qty > 0.0 and qty > 0.0:
            close_share = closed_qty / qty
            open_share = opened_qty / qty
        elif closed_qty > 0.0:
            close_share = 1.0
            open_share = 0.0
        else:
            close_share = 0.0
            open_share = 1.0

        # Update trade / position state & record closed trades
        if closed_qty > 0.0:
            if pos.excursion_anchor > 0.0:
                self._update_excursion_at_price(pos, exec_px)
                if phase == 2 and self.data.valid[bar_idx, s]:
                    op = float(self.data.raw_open[bar_idx, s])
                    if pos.entry_bar < bar_idx:
                        self._update_excursion_at_price(pos, op)

            pos.trade_fees += fee_base * close_share
            pos.trade_tax += tax_base * close_share
            pos.trade_spread += spread_base * close_share
            pos.trade_impact += impact_base * close_share

            if new_qty == 0.0 or (old_qty * new_qty < 0.0):
                sign_old = 1.0 if old_qty > 0.0 else -1.0
                if cm == CapitalModel.MARGIN_WALLET:
                    net_pnl = pos.trade_realized_partial - pos.trade_fees - pos.trade_tax - pos.trade_funding - pos.trade_swap - pos.trade_borrow
                else:
                    if old_qty > 0.0:
                        close_proceeds = closed_qty * mult * exec_px * fx
                        net_pnl = (
                            pos.trade_realized_partial
                            + close_proceeds
                            - pos.cost_basis
                            + pos.trade_dividends
                            + pos.trade_cash_in_lieu
                            - pos.trade_fees
                            - pos.trade_tax
                            - pos.trade_borrow
                            - pos.trade_funding
                            - pos.trade_swap
                        )
                    else:
                        cover_cost = closed_qty * mult * exec_px * fx
                        net_pnl = (
                            pos.trade_realized_partial
                            + pos.cost_basis
                            - cover_cost
                            + pos.trade_dividends
                            + pos.trade_cash_in_lieu
                            - pos.trade_fees
                            - pos.trade_tax
                            - pos.trade_borrow
                            - pos.trade_funding
                            - pos.trade_swap
                        )

                self.closed_pnls.append(net_pnl)
                if not self.config.lightweight:
                    entry_notional = pos.trade_invested
                    ret = (net_pnl / entry_notional) if entry_notional > 0.0 else None
                    exit_by = self._resolve_exit_reason(order)
                    self.trades.append(
                        TradeRecord(
                            trade_id=self._next_trade_id,
                            symbol_idx=s,
                            symbol=spec.symbol,
                            instrument_id=spec.instrument_id,
                            side="Long" if sign_old > 0 else "Short",
                            entry_bar=pos.entry_bar,
                            exit_bar=bar_idx,
                            entry_time_ns=pos.entry_time_ns,
                            exit_time_ns=fill_time_ns,
                            entry_price=pos.avg_entry_price,
                            exit_price=exec_px,
                            mark_price=None,
                            qty=pos.peak_qty,
                            pnl=net_pnl,
                            ret=ret,
                            fees=pos.trade_fees,
                            spread=pos.trade_spread,
                            impact=pos.trade_impact,
                            funding=pos.trade_funding,
                            borrow=pos.trade_borrow,
                            dividends=pos.trade_dividends,
                            cash_in_lieu=pos.trade_cash_in_lieu,
                            mae=pos.mae,
                            mfe=pos.mfe,
                            bars=max(1, bar_idx - pos.entry_bar + (1 if phase >= 2 else 0)),
                            days=(fill_time_ns - pos.entry_time_ns) / DAY_NS if pos.entry_time_ns else 0.0,
                            exit_by=exit_by,
                            swap=pos.trade_swap,
                            tax=pos.trade_tax,
                        )
                    )
                    self._next_trade_id += 1
                for attached in list(self.open_orders):
                    if attached.symbol_idx == s and attached.parent_id and attached is not order:
                        self.cancel_order(attached, reason="position_closed")
                saved_locked = pos.locked_short_proceeds
                pos.reset_trade_state()
                pos.locked_short_proceeds = saved_locked if new_qty < 0.0 else 0.0
            else:
                frac_closed = closed_qty / abs(old_qty)
                if cm != CapitalModel.MARGIN_WALLET:
                    if old_qty > 0.0:
                        pos.trade_realized_partial += closed_qty * mult * exec_px * fx - pos.cost_basis * frac_closed
                    else:
                        pos.trade_realized_partial += pos.cost_basis * frac_closed - closed_qty * mult * exec_px * fx
                    pos.cost_basis *= (1.0 - frac_closed)
                pos.qty = new_qty
                for attached in self.open_orders:
                    if attached.symbol_idx == s and attached.parent_id and attached is not order:
                        attached.qty = min(attached.qty, attached.filled_qty + abs(new_qty))
                if old_qty > 0.0:
                    pos.sellable_qty = max(0.0, pos.sellable_qty - closed_qty)

        if opened_qty > 0.0:
            opened_notional_base = opened_qty * mult * exec_px * fx
            pos.trade_invested += opened_notional_base
            if pos.qty == 0.0:
                pos.qty = opened_qty if order.side == OrderSide.BUY else -opened_qty
                pos.avg_entry_price = exec_px
                pos.excursion_anchor = exec_px
                pos.cost_basis = opened_notional_base
                pos.entry_bar = bar_idx
                pos.entry_time_ns = fill_time_ns
                pos.entry_bar_open_ns = open_ns
                pos.peak_qty = opened_qty
                pos.mae = 0.0
                pos.mfe = 0.0
                pos.trade_fees = fee_base * open_share
                pos.trade_tax = tax_base * open_share
                pos.trade_spread = spread_base * open_share
                pos.trade_impact = impact_base * open_share
                pos.entry_tag = order.tag
                if rules.is_t_plus_1:
                    pos.sellable_qty = 0.0
                else:
                    pos.sellable_qty = opened_qty if pos.qty > 0.0 else 0.0
            else:
                prev_abs = abs(pos.qty)
                tot_abs = prev_abs + opened_qty
                pos.avg_entry_price = (pos.avg_entry_price * prev_abs + exec_px * opened_qty) / tot_abs
                pos.excursion_anchor = pos.avg_entry_price
                pos.cost_basis += opened_notional_base
                pos.qty = tot_abs if pos.qty > 0.0 else -tot_abs
                pos.peak_qty = max(pos.peak_qty, tot_abs)
                pos.trade_fees += fee_base
                pos.trade_tax += tax_base
                pos.trade_spread += spread_base
                pos.trade_impact += impact_base
                if not rules.is_t_plus_1 and pos.qty > 0.0:
                    pos.sellable_qty = pos.qty

        pos.last_valid_price = exec_px
        pos.last_valid_bar = bar_idx
        pos.last_valid_fx = fx
        self._recompute_has_positions()

        # Update order status (weighted average fill price across partial fills + immediate reduce_only completion)
        prev_filled = order.filled_qty
        new_filled = prev_filled + qty
        order.avg_fill_price = (
            (order.avg_fill_price * prev_filled + exec_px * qty) / new_filled
            if new_filled > 0.0
            else exec_px
        )
        order.filled_qty = new_filled
        order.filled_bar = bar_idx
        order.filled_time_ns = fill_time_ns
        if (
            order.filled_qty >= order.qty - 1e-12
            or (order.reduce_only and pos.qty == 0.0)
        ):
            order.status = OrderStatus.FILLED
            for bucket in (self.open_orders, self._queued_open_orders, self._queued_close_orders):
                if order in bucket:
                    bucket.remove(order)
        else:
            order.status = OrderStatus.PARTIALLY_FILLED
            if order.order_type == OrderType.MARKET:
                order.reason = order.reason or ("volume_cap" if spec.volume_cap_pct else "insufficient_funds")
                for bucket in (self._queued_open_orders, self._queued_close_orders):
                    if order in bucket:
                        bucket.remove(order)

        self._cancel_oco_siblings(order)

        # Spawn Bracket children immediately on entry fill (active in Phase 2 of THIS SAME BAR,
        # gated by sellable_qty so A-share T+1 blocks same-day stop-loss!)
        if (order.stop_loss > 0.0 or order.take_profit > 0.0) and opened_qty > 0.0:
            child_side = OrderSide.SELL if pos.qty > 0.0 else OrderSide.BUY
            child_qty = opened_qty
            gid = self.next_oco_group() if (order.stop_loss > 0.0 and order.take_profit > 0.0) else 0
            if order.stop_loss > 0.0:
                self.submit_order(
                    symbol_idx=s,
                    side=child_side,
                    order_type=OrderType.STOP_MARKET,
                    qty=child_qty,
                    trigger_price=order.stop_loss,
                    trigger_basis=order.stop_trigger_basis,
                    tif=TimeInForce.GTC,
                    reduce_only=True,
                    tag="exit:stop",
                    oco_group=gid,
                    parent_id=order.order_id,
                    is_strategy_risk_order=True,
                    is_full_close=True,
                    allow_same_bar_phase2=phase < 3,
                )
            if order.take_profit > 0.0:
                self.submit_order(
                    symbol_idx=s,
                    side=child_side,
                    order_type=OrderType.TAKE_PROFIT,
                    qty=child_qty,
                    trigger_price=order.take_profit,
                    trigger_basis=order.stop_trigger_basis,
                    tif=TimeInForce.GTC,
                    reduce_only=True,
                    tag="exit:target",
                    oco_group=gid,
                    parent_id=order.order_id,
                    is_strategy_risk_order=True,
                    is_full_close=True,
                    allow_same_bar_phase2=phase < 3,
                )

        self._recompute_has_open_orders()

        if not self.config.lightweight or self._has_on_fill:
            fill = Fill(
                fill_id=self._next_fill_id,
                order_id=order.order_id,
                symbol_idx=s,
                symbol=spec.symbol,
                side=order.side,
                position_side=order.position_side,
                qty=qty,
                price=exec_px,
                base_price=base_price,
                bar_idx=bar_idx,
                bar_open_time_ns=open_ns,
                fill_time_ns=fill_time_ns,
                fee=fee,
                tax=tax,
                spread_cost=spread_cost,
                impact_cost=impact_cost,
                tag=order.tag,
                is_liquidation=order.is_liquidation,
            )
            self._next_fill_id += 1
            if not self.config.lightweight:
                self.fills.append(fill)
            if self._has_on_fill and not order.is_liquidation:
                self.strategy.on_fill(self.ctx, fill)

        if order.status == OrderStatus.PARTIALLY_FILLED and order.reason and self._has_on_order_rejected:
            self.strategy.on_order_rejected(self.ctx, order)
        if self._has_on_order_status and not order.is_liquidation:
            self.strategy.on_order_status(self.ctx, order)

    @staticmethod
    def _resolve_exit_reason(order: Order) -> str:
        if order.is_liquidation:
            return "liquidation"
        if order.is_delisting_exit:
            return "delisted"
        if order.tag.startswith("exit:"):
            return order.tag[5:] or "signal"
        if order.order_type in (OrderType.STOP_MARKET, OrderType.STOP_LIMIT):
            return "stop"
        if order.order_type == OrderType.TAKE_PROFIT:
            return "target"
        if order.order_type == OrderType.LIMIT:
            return "limit"
        return order.tag or "signal"

    @staticmethod
    def _update_excursion_at_price(pos: Position, price: float) -> None:
        anchor = pos.excursion_anchor
        if anchor <= 0.0 or not math.isfinite(price) or price <= 0.0:
            return
        if pos.qty > 0.0:
            move = price / anchor - 1.0
        elif pos.qty < 0.0:
            move = 1.0 - price / anchor
        else:
            return
        if move < pos.mae:
            pos.mae = move
        if move > pos.mfe:
            pos.mfe = move

    def _close_all_for_liquidation(self, bar_idx: int, liq_prices: dict[int, float], *, phase: int) -> None:
        """Liquidate open positions at ``liq_prices`` without recursing into ``_trigger_bankruptcy``."""
        for s, liq_px in liq_prices.items():
            pos = self.positions[(s, PositionSide.NET)]
            if pos.qty == 0.0:
                continue
            side = OrderSide.SELL if pos.qty > 0.0 else OrderSide.BUY
            spec = self.data.specs[s]
            qty = abs(pos.qty)
            order = Order(
                order_id=self._next_order_id,
                symbol_idx=s,
                symbol=spec.symbol,
                side=side,
                order_type=OrderType.MARKET,
                qty=qty,
                reduce_only=True,
                created_bar=bar_idx,
                created_time_ns=self.event_ns,
                tag="exit:liquidation",
                is_liquidation=True,
                is_full_close=True,
            )
            self._next_order_id += 1
            if not self.config.lightweight:
                self.all_orders.append(order)
            day_iso = self._day_iso(int(self.data.session_ids[bar_idx, s]))
            fee, tax = self.rules_by_sym[s].commission_and_tax(
                spec, side, qty, liq_px, day_iso, is_maker=False, cost_multiple=self.config.cost_multiple
            )
            self._apply_fill(order, bar_idx, qty, liq_px, liq_px, fee, tax, 0.0, 0.0, phase=phase)

    def liquidate_all_positions(
        self,
        bar_idx: int,
        liq_prices: dict[int, float],
        *,
        phase: int,
        deferred_syms: list[int] | None = None,
    ) -> None:
        """Close open held positions at liquidation prices, queue closed symbols for next open, cancel open orders."""
        if liq_prices:
            self._close_all_for_liquidation(bar_idx, liq_prices, phase=phase)
            for s in liq_prices:
                self.pending_liquidation_syms.discard(s)
        if deferred_syms:
            for s in deferred_syms:
                if self._net_positions[s].qty != 0.0:
                    self.pending_liquidation_syms.add(s)

        # Cancel all remaining open/queued orders after liquidation
        self.cancel_all_orders(reason="liquidation")

        # Check immediate bankruptcy only when no deferred positions remain (or equity already <= 0)
        if not self.pending_liquidation_syms:
            if self.cash <= 0.0:
                self._trigger_bankruptcy(bar_idx, self.cash, phase=phase)
        else:
            eq_now = self.portfolio_equity_at(self._event_prices) if self._event_prices is not None else self.cash
            if eq_now <= 0.0 and not self.has_positions:
                self._trigger_bankruptcy(bar_idx, eq_now, phase=phase)

    def _trigger_bankruptcy(self, bar_idx: int, raw_equity: float, *, phase: int = 3) -> None:
        if self.bankrupt:
            return
        if self.has_positions:
            data = self.data
            valid_row = data.valid[bar_idx]
            net_pos = self._net_positions
            liq_prices: dict[int, float] = {}
            for s in list(self._active_pos_syms):
                pos = net_pos[s]
                if valid_row[s]:
                    if phase == 1:
                        liq_prices[s] = float(data.raw_open[bar_idx, s])
                    elif phase == 2:
                        liq_prices[s] = float(data.raw_low[bar_idx, s]) if pos.qty > 0.0 else float(data.raw_high[bar_idx, s])
                    else:
                        liq_prices[s] = float(data.raw_close[bar_idx, s])
                else:
                    liq_prices[s] = pos.last_valid_price
            self._close_all_for_liquidation(bar_idx, liq_prices, phase=phase)
            raw_equity = min(float(raw_equity), self.cash)
        self.bankrupt = True
        self.bankrupt_bar = bar_idx
        self.bankruptcy_deficit = min(0.0, float(raw_equity))
        self.cash = 0.0
        self.cash_by_ccy[self.config.currency] = 0.0
        self.cancel_all_orders(reason="bankrupt")
        self.warnings.append({
            "code": "bankrupt",
            "severity": "strong",
            "bar": bar_idx,
            "timeMs": int(self.data.open_times_ns[bar_idx]) // 1_000_000,
            "deficit": self.bankruptcy_deficit,
            "message": t("Account equity fell to {equity} <= 0; trading permanently halted.", equity=f"{raw_equity:.2f}"),
        })

    # ── Phase implementations ─────────────────────────────────────────────────

    def _phase1_open(self, t: int) -> None:
        data = self.data
        n_syms = self._n_syms
        valid_row = data.valid[t]
        sess_row = data.session_ids[t]
        raw_open = data.raw_open[t]
        self._event_prices = raw_open
        self.event_ns = int(data.open_times_ns[t])
        if self._volume_caps:
            self._volume_used.clear()
        net_pos = self._net_positions
        prev_sess_arr = self._prev_session_id

        # 1a. Session boundary detection, causal intraday session close rollover, rules.on_session_open & stale tracking
        if not data.all_valid or self._has_ca or self._has_t_plus_1 or self._has_swap:
            changed_pairs: list[tuple[int, int, int]] = []
            for s in range(n_syms):
                curr_sess = int(sess_row[s])
                prev_sess = prev_sess_arr[s]
                pos = net_pos[s]
                if self._is_multi_calendar and not valid_row[s]:
                    # On staggered union timelines, another market's bar does not advance this symbol's session/stale count.
                    continue
                if prev_sess == -1:
                    if self._has_ca:
                        actions = data.corporate_actions[s]
                        idx = self._next_ca_idx[s]
                        n_act = len(actions)
                        while idx < n_act and actions[idx].ex_session_id <= curr_sess:
                            idx += 1
                        self._next_ca_idx[s] = idx
                    prev_sess_arr[s] = curr_sess
                    if valid_row[s]:
                        pos.stale_trading_days = 0
                        pos.interest_halted = False
                    continue

                if curr_sess != prev_sess:
                    if valid_row[s]:
                        pos.stale_trading_days = 0
                        pos.interest_halted = False
                    else:
                        pos.stale_trading_days += 1
                    changed_pairs.append((s, prev_sess, curr_sess))
                    prev_sess_arr[s] = curr_sess
                elif valid_row[s]:
                    pos.stale_trading_days = 0
                    pos.interest_halted = False

            for s, prev_sess, curr_sess in changed_pairs:
                self.rules_by_sym[s].on_session_open(self, s, t, prev_sess, curr_sess)

        # 1a-0. Execute deferred staggered-calendar liquidations as soon as each queued symbol opens!
        if self.pending_liquidation_syms:
            ready_liq: dict[int, float] = {}
            for s in list(self.pending_liquidation_syms):
                if self._net_positions[s].qty == 0.0:
                    self.pending_liquidation_syms.discard(s)
                    continue
                if valid_row[s]:
                    ready_liq[s] = float(raw_open[s])
            if ready_liq:
                self._close_all_for_liquidation(t, ready_liq, phase=1)
                for s in ready_liq:
                    self.pending_liquidation_syms.discard(s)
                if not self.pending_liquidation_syms and self.cash <= 0.0:
                    self._trigger_bankruptcy(t, self.cash, phase=1)

        # 1a-bis. Settle opening-boundary periodic cashflows (e.g. 00:00 funding on 1d bars or
        # 00:00/08:00/16:00 on 1h bars) on the OLD position held entering bar t!
        if self._has_funding:
            open_ns = int(data.open_times_ns[t])
            if open_ns >= self._next_funding_ns:
                for r in self.rules_by_sym:
                    if r.supports_funding:
                        r.settle_periodic(self, t, open_ns, inclusive=True)
                        break

        if self.bankrupt:
            return
        marks = self._mark_row(data.mark_open[t] if data.mark_open is not None else None, raw_open)
        matching.check_margin(self, t, marks, raw_open, 1)
        if self.open_orders:
            matching.opening_orders(self, t)
        if self._queued_open_orders:
            matching.queued_orders(self, t, 1)

    def _phase2_intraday(self, t: int) -> None:
        close_ns = int(self.data.close_times_ns[t])
        if self._has_funding and close_ns > self._next_funding_ns:
            for r in self.rules_by_sym:
                if r.supports_funding:
                    r.settle_periodic(self, t, close_ns)
                    break
        # Intrabar ordering is simulated, so decisions cannot use these fills
        # before the bar is complete.
        self.event_ns = close_ns
        if self.bankrupt or not (self.has_positions or self.open_orders):
            return
        if not self.open_orders and self._n_syms == 1 and self.data.valid[t, 0]:
            data = self.data
            pos = self._net_positions[0]
            lo, hi = data.raw_low[t], data.raw_high[t]
            worst = lo if pos.qty > 0 else hi
            use_m0 = self._use_mark_by_sym[0]
            valuation = (data.mark_low[t] if pos.qty > 0 else data.mark_high[t]) if use_m0 else worst
            if not matching.check_margin(self, t, valuation, worst, 2,
                                         previous=data.mark_open[t] if use_m0 else data.raw_open[t],
                                         previous_raw=data.raw_open[t]):
                self._update_excursion_at_price(pos, float(lo[0]))
                self._update_excursion_at_price(pos, float(hi[0]))
            return
        matching.intraday(self, t)

    def _phase3_close(self, t: int) -> float:
        data = self.data
        n_syms = self._n_syms
        valid_row = data.valid[t]
        raw_close = data.raw_close[t]
        net_pos = self._net_positions
        if self.bankrupt:
            return 0.0
        self._event_prices = raw_close
        self.event_ns = int(data.close_times_ns[t])
        if self._queued_close_orders or self._volume_caps:
            matching.queued_orders(self, t, 3)

        # 3c. Real delisting forced close ONLY when delisted_at_ns is actually reached (exempts limit-down & T+1!)
        if self._has_delistings and self.has_positions:
            open_ns_t = int(data.open_times_ns[t])
            close_ns_t = int(data.close_times_ns[t])
            for s in list(self._active_pos_syms):
                spec = data.specs[s]
                delist_ns = spec.delisted_at_ns
                if delist_ns is None:
                    continue
                pos = net_pos[s]
                if pos.qty == 0.0:
                    continue
                delist_reached = (
                    open_ns_t >= delist_ns
                    or close_ns_t >= delist_ns
                )
                if not delist_reached:
                    continue
                exit_px = float(raw_close[s]) if valid_row[s] and close_ns_t <= delist_ns else pos.last_valid_price
                if not (math.isfinite(exit_px) and exit_px > 0.0):
                    continue
                side = OrderSide.SELL if pos.qty > 0.0 else OrderSide.BUY
                delist_order = Order(
                    order_id=self._next_order_id,
                    symbol_idx=s,
                    symbol=spec.symbol,
                    side=side,
                    order_type=OrderType.MARKET,
                    qty=abs(pos.qty),
                    reduce_only=True,
                    created_bar=t,
                    created_time_ns=close_ns_t,
                    tag="exit:delisted",
                    is_full_close=True,
                    is_delisting_exit=True,
                )
                self._next_order_id += 1
                if not self.config.lightweight:
                    self.all_orders.append(delist_order)
                self._try_fill_order(delist_order, t, exit_px, phase=3, is_maker=False, keep_open_on_block=False)
                self.warnings.append({
                    "code": "delisted_forced_close",
                    "severity": "warn",
                    "symbol": spec.symbol,
                    "bar": t,
                    "timeMs": close_ns_t // 1_000_000,
                    "message": _delisted_warning_message(spec.symbol, f"{exit_px:.6g}"),
                })

        # Update last_valid_price & last_valid_fx for active positions (O(|held|) instead of O(S)!)
        if self.has_positions:
            all_valid = data.all_valid
            for s in self._active_pos_syms:
                if all_valid or valid_row[s]:
                    pos = net_pos[s]
                    pos.last_valid_price = float(raw_close[s])
                    pos.last_valid_bar = t
                    pos.last_valid_fx = self.fx_rate_at(t, s)

        if self.config.exit_at_end and t == data.n_bars - 1:
            for s in self._active_pos_syms.copy():
                pos = net_pos[s]
                order = self.submit_order(symbol_idx=s, side=-1 if pos.qty > 0 else 1,
                                          order_type=OrderType.MARKET, qty=abs(pos.qty),
                                          is_full_close=True, reduce_only=True, tag="exit:handoff")
                if order and valid_row[s]:
                    self._try_fill_order(order, t, float(raw_close[s]), phase=3)
                if pos.qty:
                    raise ValueError(f"{pos.symbol}: cannot close position at walk-forward handoff")

        if self.has_open_orders or (self._needs_interest_close and self.has_positions):
            if not self._is_multi_calendar and self._is_uniform_rules:
                if data.session_ends[t]:
                    self.rules.on_session_close(self, t, list(range(n_syms)))
            else:
                closed_by_rule: dict[int, tuple[MarketRules, list[int]]] = {}
                se_row = self._sym_session_ends[t]
                for s in range(n_syms):
                    if se_row[s]:
                        r = self.rules_by_sym[s]
                        key = id(type(r))
                        if key not in closed_by_rule:
                            closed_by_rule[key] = (r, [])
                        closed_by_rule[key][1].append(s)
                for r, syms in closed_by_rule.values():
                    r.on_session_close(self, t, syms)

        # 3e. Generic equity <= 0 check -> bar-end equity & bar-level intraday peak risk tracking
        raw_eq = self.portfolio_equity_row(raw_close, valid_row) if self.has_positions else self.cash
        if raw_eq <= 0.0:
            self._trigger_bankruptcy(t, raw_eq, phase=3)
            return 0.0
        self._update_intraday_peaks(t, raw_eq, raw_close, valid_row)
        return raw_eq

    def _update_intraday_peaks(self, bar_idx: int, eq: float, raw_close: np.ndarray, valid_row: np.ndarray) -> None:
        if eq > self._peak_bar_equity:
            self._peak_bar_equity = eq
        elif self._peak_bar_equity > 0.0:
            dd = (eq / self._peak_bar_equity) - 1.0
            if dd < self._intraday_max_dd:
                self._intraday_max_dd = dd
        if not self.has_positions or eq <= 0.0:
            return
        long_mv = 0.0
        short_mv = 0.0
        prices = self._scratch_prices_b
        specs = self.data.specs
        net_pos = self._net_positions
        all_valid = self.data.all_valid
        for s in self._active_pos_syms:
            pos = net_pos[s]
            px = float(raw_close[s]) if (all_valid or valid_row[s]) else pos.last_valid_price
            prices[s] = px
            mv = abs(pos.qty) * specs[s].contract_multiplier * px * self.fx_rate_at(bar_idx, s)
            if pos.qty > 0.0:
                long_mv += mv
            elif pos.qty < 0.0:
                short_mv += mv
        gross = (long_mv + short_mv) / eq
        net_abs = abs(long_mv - short_mv) / eq
        if gross > self._intraday_peak_gross:
            self._intraday_peak_gross = gross
        if net_abs > self._intraday_peak_net_abs:
            self._intraday_peak_net_abs = net_abs
        if self._liquidation_possible:
            im = self.portfolio_initial_margin(prices)
            mm = self.portfolio_maintenance_margin(prices)
            if im > self._intraday_peak_margin:
                self._intraday_peak_margin = im
            if mm > self._intraday_peak_maint_margin:
                self._intraday_peak_maint_margin = mm

    def _phase4_strategy(self, t: int) -> None:
        if self.bankrupt or t < self.config.trade_from_bar:
            return
        data = self.data
        open_ns = int(data.open_times_ns[t])
        close_ns = int(data.close_times_ns[t])

        self.visible_bar = t
        self.event_ns = int(data.known_times_ns[t])
        self._event_prices = data.raw_close[t]
        # Signals must be observable when the decision is made.
        if data.signals:
            self.ctx.signals.advance_to(self.event_ns)

        # O(1) lazy BarsSlice update (populates BarViews only if strategy reads bars!)
        bs = self._bars_slice
        bs.bar_idx = t
        bs.open_time_ns = open_ns
        bs.close_time_ns = close_ns

        if self._has_on_bars:
            self.strategy.on_bars(self.ctx, bs)
        elif self._has_on_bar:
            bs._ensure_populated()
            for bv in self._bar_views:
                if bv.is_valid:
                    self.strategy.on_bar(self.ctx, bv)

    # ── Main execution loop & continuous Walk-Forward segments ────────────────

    def run(self) -> RunResult:
        from .loader import _bind_q_params

        with _bind_q_params(self.config.params, needed="talyx_quant" in sys.modules):
            token = StrategyContext._active.set(self.ctx)
            try:
                return self._simulate()
            finally:
                StrategyContext._active.reset(token)

    def run_continuous_segments(
        self,
        segments: list[tuple[int, int, Any, dict[str, Any], int]],
    ) -> RunResult:
        """Execute contiguous Walk-Forward OOS segments on ONE carried-position ClockEngine.

        Each segment is ``(te_start, te_end, strategy_instance, params_dict, warmup_bars)``:
        - Carries real cash, open positions, cost basis, and CN T+1 ``sellable_qty`` across boundaries.
        - Cancels any leftover unfilled pending orders at each ``te_start`` (``walk_forward_handoff``).
        - Runs pure indicator & strategy-state warmup on ``[max(0, te_start - warmup_bars), te_start)``
          with ``_warmup_mode = True`` (no orders submitted, no ledger mutations).
        - Produces a single complete ``RunResult`` with full ``trades``, ``orders``, ``fills``, ``daily_equity``.
        """
        from .loader import _bind_q_params

        if not segments:
            return self.run()

        data = self.data
        n_bars = data.n_bars
        n_syms = data.n_symbols
        light = self.config.lightweight
        first_te_s = int(segments[0][0])
        last_te_e = int(segments[-1][1])
        self.config.trade_from_bar = first_te_s

        day_ids = (
            ((data.close_times_ns - 1) // DAY_NS + 719163).astype(np.int32)
            if self._is_multi_calendar and n_bars > 0
            else (data.session_ids[:, 0] if n_bars > 0 else np.empty(0, dtype=np.int32))
        )
        if n_bars > 0:
            session_ends = np.empty(n_bars, dtype=np.bool_)
            session_ends[:-1] = day_ids[1:] != day_ids[:-1]
            session_ends[-1] = True
            session_ends[:first_te_s] = False
            session_ends[last_te_e:] = False
            if last_te_e > first_te_s:
                session_ends[last_te_e - 1] = True
            n_days = int(session_ends.sum())
        else:
            session_ends = np.empty(0, dtype=np.bool_)
            n_days = 0

        equity_curve = np.full(n_bars, self.config.initial_capital, dtype=np.float64)
        daily_times_ns = np.empty(n_days, dtype=np.int64)
        daily_close_times_ns = np.empty(n_days, dtype=np.int64)
        daily_known_times_ns = np.empty(n_days, dtype=np.int64)
        daily_session_ids = np.empty(n_days, dtype=np.int32)
        daily_equity = np.empty(n_days + 1, dtype=np.float64)
        daily_equity[0] = self.config.initial_capital

        if not light:
            gross_arr = np.zeros(n_days, dtype=np.float64)
            net_arr = np.zeros(n_days, dtype=np.float64)
            margin_arr = np.zeros(n_days, dtype=np.float64)
            maint_arr = np.zeros(n_days, dtype=np.float64)
            cash_arr = np.zeros(n_days, dtype=np.float64)
            holdings_arr = np.zeros((n_days, n_syms), dtype=np.float64)
        else:
            gross_arr = net_arr = margin_arr = maint_arr = cash_arr = holdings_arr = None

        day_cursor = 0
        shared_plots = self.ctx._plots
        shared_logs = self.ctx._logs
        shared_stats = self.ctx._stats
        need_q = "talyx_quant" in sys.modules

        for seg_idx, (te_s, te_e, seg_strategy, seg_params, warmup_bars) in enumerate(segments):
            if seg_idx > 0 and self.has_open_orders:
                self.cancel_all_orders(reason="walk_forward_handoff")

            self.config.params = dict(seg_params)
            self._bind_strategy_callbacks(seg_strategy)
            self.ctx = StrategyContext(self, self.config.params)
            self.ctx._plots = shared_plots
            self.ctx._logs = shared_logs
            self.ctx._stats = shared_stats

            with _bind_q_params(self.config.params, needed=need_q):
                if self._has_on_start:
                    self.strategy.on_start(self.ctx)

                # Pure indicator & Python-state warmup on [te_s - warmup, te_s) without mutating orders/ledger
                eff_warmup = max(int(warmup_bars), int(self.ctx.indicators.max_lookback))
                w_start = max(0, te_s - eff_warmup)
                if w_start < te_s and (self._has_on_bars or self._has_on_bar) and not self.bankrupt:
                    saved_bar = self.current_bar
                    saved_vis = self.visible_bar
                    saved_ev_ns = self.event_ns
                    saved_ev_px = self._event_prices
                    self._warmup_mode = True
                    try:
                        for wb in range(w_start, te_s):
                            self.current_bar = wb
                            self.visible_bar = wb
                            self.event_ns = int(data.known_times_ns[wb])
                            self._event_prices = data.raw_close[wb]
                            if data.signals:
                                self.ctx.signals.advance_to(self.event_ns)
                            bs = self._bars_slice
                            bs.bar_idx = wb
                            bs.open_time_ns = int(data.open_times_ns[wb])
                            bs.close_time_ns = int(data.close_times_ns[wb])
                            if self._has_on_bars:
                                self.strategy.on_bars(self.ctx, bs)
                            elif self._has_on_bar:
                                bs._ensure_populated()
                                for bv in self._bar_views:
                                    if bv.is_valid:
                                        self.strategy.on_bar(self.ctx, bv)
                    finally:
                        self._warmup_mode = False
                        self.current_bar = saved_bar
                        self.visible_bar = saved_vis
                        self.event_ns = saved_ev_ns
                        self._event_prices = saved_ev_px

                # Advance pre-test corporate action / funding / session cursors on very first segment
                if seg_idx == 0 and te_s > 0:
                    for s in range(n_syms):
                        if data.valid[:te_s, s].any():
                            last_pre = int(np.flatnonzero(data.valid[:te_s, s])[-1])
                            self._prev_session_id[s] = int(data.session_ids[last_pre, s])
                        else:
                            self._prev_session_id[s] = int(data.session_ids[te_s - 1, s])
                        if self._has_ca:
                            actions = data.corporate_actions[s]
                            idx = self._next_ca_idx[s]
                            cutoff_sess = self._prev_session_id[s]
                            while idx < len(actions) and actions[idx].ex_session_id <= cutoff_sess:
                                idx += 1
                            self._next_ca_idx[s] = idx
                        if self._has_funding:
                            open_te = int(data.open_times_ns[te_s])
                            events = data.funding_events[s]
                            fidx = self._next_funding_idx[s]
                            while fidx < len(events) and events[fidx].time_ns < open_te:
                                fidx += 1
                            self._next_funding_idx[s] = fidx
                    if self._has_funding:
                        self._next_funding_ns = min(
                            (data.funding_events[s][self._next_funding_idx[s]].time_ns
                             for s in range(n_syms) if self._next_funding_idx[s] < len(data.funding_events[s])),
                            default=1 << 62,
                        )

                # Execute live carried-position trading across [te_s, te_e)
                for bar in range(te_s, te_e):
                    self.current_bar = bar
                    if self.bankrupt:
                        eq = 0.0
                    else:
                        self._phase1_open(bar)
                        if not self.bankrupt:
                            self._phase2_intraday(bar)
                        eq = self._phase3_close(bar)
                        if not self.bankrupt:
                            self._phase4_strategy(bar)
                    equity_curve[bar] = eq
                    if session_ends[bar]:
                        daily_times_ns[day_cursor] = int(data.open_times_ns[bar])
                        daily_close_times_ns[day_cursor] = int(data.close_times_ns[bar])
                        daily_known_times_ns[day_cursor] = int(data.known_times_ns[bar])
                        daily_session_ids[day_cursor] = int(day_ids[bar])
                        daily_equity[day_cursor + 1] = eq
                        if not light:
                            self._record_daily_snapshot(
                                day_cursor, bar, eq, gross_arr, net_arr, margin_arr, maint_arr, cash_arr, holdings_arr
                            )
                        day_cursor += 1

        return self._build_run_result(
            last_bar=last_te_e - 1,
            equity_curve=equity_curve,
            daily_times_ns=daily_times_ns[:day_cursor],
            daily_close_times_ns=daily_close_times_ns[:day_cursor],
            daily_known_times_ns=daily_known_times_ns[:day_cursor],
            daily_session_ids=daily_session_ids[:day_cursor],
            daily_equity=daily_equity[:day_cursor + 1],
            gross_arr=gross_arr[:day_cursor] if gross_arr is not None else None,
            net_arr=net_arr[:day_cursor] if net_arr is not None else None,
            margin_arr=margin_arr[:day_cursor] if margin_arr is not None else None,
            maint_arr=maint_arr[:day_cursor] if maint_arr is not None else None,
            cash_arr=cash_arr[:day_cursor] if cash_arr is not None else None,
            holdings_arr=holdings_arr[:day_cursor] if holdings_arr is not None else None,
        )

    def _simulate(self) -> RunResult:
        """Run the complete deterministic 4-phase simulation and return ``RunResult``."""
        data = self.data
        n_bars = data.n_bars
        n_syms = data.n_symbols
        light = self.config.lightweight

        # Invoke on_start (strategy registers declarative indicators here!)
        if self._has_on_start:
            self.strategy.on_start(self.ctx)

        equity_curve = np.empty(n_bars, dtype=np.float64)
        # Daily session-end snapshots (union UTC trading-day boundary for staggered calendars, symbol 0 otherwise)
        day_ids = (
            ((data.close_times_ns - 1) // DAY_NS + 719163).astype(np.int32)
            if self._is_multi_calendar and n_bars > 0
            else (data.session_ids[:, 0] if n_bars > 0 else np.empty(0, dtype=np.int32))
        )
        if n_bars > 0:
            session_ends = np.empty(n_bars, dtype=np.bool_)
            session_ends[:-1] = day_ids[1:] != day_ids[:-1]
            session_ends[-1] = True
            session_ends[:self.config.trade_from_bar] = False
            n_days = int(session_ends.sum())
        else:
            session_ends = np.empty(0, dtype=np.bool_)
            n_days = 0

        daily_times_ns = np.empty(n_days, dtype=np.int64)
        daily_close_times_ns = np.empty(n_days, dtype=np.int64)
        daily_known_times_ns = np.empty(n_days, dtype=np.int64)
        daily_session_ids = np.empty(n_days, dtype=np.int32)
        daily_equity = np.empty(n_days + 1, dtype=np.float64)
        daily_equity[0] = self.config.initial_capital

        if not light:
            gross_arr = np.zeros(n_days, dtype=np.float64)
            net_arr = np.zeros(n_days, dtype=np.float64)
            margin_arr = np.zeros(n_days, dtype=np.float64)
            maint_arr = np.zeros(n_days, dtype=np.float64)
            cash_arr = np.zeros(n_days, dtype=np.float64)
            holdings_arr = np.zeros((n_days, n_syms), dtype=np.float64)
        else:
            gross_arr = net_arr = margin_arr = maint_arr = cash_arr = holdings_arr = None

        day_cursor = 0

        quiet = (
            n_syms == 1
            and data.all_valid
            and not self._has_ca
            and not self._has_delistings
            and not self._needs_interest_close
            and not self._has_t_plus_1
            and not self._has_swap
            and not self._has_fx
            and not self._is_multi_calendar
            and not self._use_mark
            and not self.config.exit_at_end
        )
        if quiet:
            pos = self._net_positions[0]
            mult = data.specs[0].contract_multiplier
            mmr = data.specs[0].maintenance_margin_rate if self._liquidation_possible else 0
            wallet = self.capital_models[0] == CapitalModel.MARGIN_WALLET
            op, hi, lo, cl = (x[:, 0].tolist() for x in (data.raw_open, data.raw_high, data.raw_low, data.raw_close))
            close_times = data.close_times_ns.tolist()

        for bar in range(n_bars):
            self.current_bar = bar
            if self.bankrupt:
                eq = 0.0
            elif bar < self.config.trade_from_bar:
                eq = self.cash
                self.visible_bar = bar
            else:
                safe = (
                    quiet
                    and not self.has_open_orders
                    and not self.pending_liquidation_syms
                    and close_times[bar] <= self._next_funding_ns
                )
                if safe and pos.qty:
                    units = pos.qty * mult
                    base = self.cash - units * pos.avg_entry_price if wallet else self.cash
                    worst = min(lo[bar], op[bar]) if units > 0 else max(hi[bar], op[bar])
                    safe = base + units * worst > abs(units) * worst * mmr
                if safe:
                    eq = self.cash
                    if pos.qty:
                        self._update_excursion_at_price(pos, lo[bar])
                        self._update_excursion_at_price(pos, hi[bar])
                        pos.last_valid_price = cl[bar]
                        pos.last_valid_bar = bar
                        eq = base + units * cl[bar]
                    self._update_intraday_peaks(bar, eq, data.raw_close[bar], data.valid[bar])
                else:
                    self._phase1_open(bar)
                    if not self.bankrupt:
                        self._phase2_intraday(bar)
                    eq = self._phase3_close(bar)
                if not self.bankrupt:
                    self._phase4_strategy(bar)
                if self.capture_bar == bar:
                    self.order_snapshot = [
                        (o.order_id, o.created_bar, o.symbol, o.side, o.order_type, o.status,
                         o.qty, o.filled_qty, o.trigger_price, o.limit_price, o.reason)
                        for o in self.all_orders
                    ]
            equity_curve[bar] = eq
            if session_ends[bar]:
                daily_times_ns[day_cursor] = int(data.open_times_ns[bar])
                daily_close_times_ns[day_cursor] = int(data.close_times_ns[bar])
                daily_known_times_ns[day_cursor] = int(data.known_times_ns[bar])
                daily_session_ids[day_cursor] = int(day_ids[bar])
                daily_equity[day_cursor + 1] = eq
                if not light:
                    self._record_daily_snapshot(
                        day_cursor, bar, eq, gross_arr, net_arr, margin_arr, maint_arr, cash_arr, holdings_arr
                    )
                day_cursor += 1

        return self._build_run_result(
            last_bar=n_bars - 1,
            equity_curve=equity_curve,
            daily_times_ns=daily_times_ns,
            daily_close_times_ns=daily_close_times_ns,
            daily_known_times_ns=daily_known_times_ns,
            daily_session_ids=daily_session_ids,
            daily_equity=daily_equity,
            gross_arr=gross_arr,
            net_arr=net_arr,
            margin_arr=margin_arr,
            maint_arr=maint_arr,
            cash_arr=cash_arr,
            holdings_arr=holdings_arr,
        )

    def _finalize_rebalance_records(self) -> None:
        """Populate truthful ``actual``, ``unfilled``, and ``skipped`` on each rebalance record."""
        if not self.rebalance_calls:
            return
        orders_by_id = {o.order_id: o for o in self.all_orders}
        data = self.data
        specs = data.specs
        for rec in self.rebalance_calls:
            order_map: dict[str, int] = rec.get("_order_ids") or {}
            pre_weights: dict[str, float] = rec.get("_pre_weights") or {}
            fill_eq = float(rec.get("_equity") or 0.0)
            actual: dict[str, float] = {}
            unfilled: list[dict[str, Any]] = list(rec.get("unfilled") or [])
            seen_unfilled = {u.get("name") for u in unfilled}
            targets = rec.get("targets") or {}
            all_syms = list(dict.fromkeys([*targets.keys(), *pre_weights.keys(), *order_map.keys()]))
            for sym in all_syms:
                oid = order_map.get(sym)
                if oid is None:
                    # No order was submitted: either already at target or skipped on submit
                    if sym in pre_weights and sym not in seen_unfilled:
                        actual[sym] = round(float(pre_weights[sym]), 6)
                    continue
                order = orders_by_id.get(oid)
                if order is None:
                    continue
                s = order.symbol_idx
                spec = specs[s]
                fx = self.fx_rate_at(order.filled_bar if order.filled_bar >= 0 else order.created_bar, s)
                base_w = float(pre_weights.get(sym, 0.0))
                if order.filled_qty > 0.0 and fill_eq > 0.0:
                    signed_filled = order.filled_qty if order.side == OrderSide.BUY else -order.filled_qty
                    fill_px = order.avg_fill_price if order.avg_fill_price > 0.0 else float(data.raw_close[order.created_bar, s])
                    delta_w = (signed_filled * spec.contract_multiplier * fill_px * fx) / fill_eq
                    actual[sym] = round(base_w + delta_w, 6)
                else:
                    actual[sym] = round(base_w, 6)
                if order.status in (OrderStatus.REJECTED, OrderStatus.CANCELLED, OrderStatus.EXPIRED, OrderStatus.UNFILLED_AT_END):
                    if sym not in seen_unfilled:
                        unfilled.append({"name": sym, "reason": order.reason or OrderStatus.label(order.status)})
                        seen_unfilled.add(sym)
                elif order.status == OrderStatus.PARTIALLY_FILLED and order.remaining_qty > 1e-9:
                    if sym not in seen_unfilled:
                        unfilled.append({"name": sym, "reason": order.reason or "partially_filled"})
                        seen_unfilled.add(sym)
            rec["actual"] = actual
            rec["unfilled"] = unfilled
            if unfilled and not rec.get("skipped"):
                all_missed = all(
                    (orders_by_id.get(order_map[sym]) is None or orders_by_id[order_map[sym]].filled_qty <= 0.0)
                    for sym in order_map
                )
                if order_map and all_missed:
                    rec["skipped"] = unfilled[0].get("reason") or "unfilled"

    def _build_run_result(
        self,
        *,
        last_bar: int,
        equity_curve: np.ndarray,
        daily_times_ns: np.ndarray,
        daily_close_times_ns: np.ndarray,
        daily_known_times_ns: np.ndarray,
        daily_session_ids: np.ndarray,
        daily_equity: np.ndarray,
        gross_arr: np.ndarray | None,
        net_arr: np.ndarray | None,
        margin_arr: np.ndarray | None,
        maint_arr: np.ndarray | None,
        cash_arr: np.ndarray | None,
        holdings_arr: np.ndarray | None,
    ) -> RunResult:
        data = self.data
        n_syms = data.n_symbols
        light = self.config.lightweight

        # Post-run: mark remaining open orders as UNFILLED_AT_END and record open-at-end trades + tail stale warnings
        if not light:
            for bucket in (self.open_orders, self._queued_open_orders, self._queued_close_orders):
                for order in bucket:
                    if order.status in (OrderStatus.OPEN, OrderStatus.TRIGGERED):
                        order.status = OrderStatus.UNFILLED_AT_END
            self._finalize_rebalance_records()
            self._finalize_open_trades(last_bar)
            self._check_tail_shortfall_warnings(last_bar)

        daily_ret_64 = M.returns_of(daily_equity)
        total_trades = len(self.closed_pnls) + sum(
            1 for s in range(n_syms) if self.positions[(s, PositionSide.NET)].qty != 0.0
        )
        total_costs = (
            self.total_fees
            + self.total_tax
            + self.total_spread
            + self.total_impact
            + self.total_funding
            + self.total_swap
            + self.total_borrow
        )
        stats = M.run_statistics(
            daily_equity,
            self.config.annualization,
            self.config.risk_free_per_day,
            pnls=self.closed_pnls,
            trades=total_trades,
            traded=self.total_traded_notional,
            costs=total_costs,
        )
        if self._volume_caps:
            self.warnings.append({"code": "volume_at_close", "severity": "info",
                                  "message": t("Participation limits use completed bar volume. Market orders fill at the close.")})
        if self.assumptions["stopFirst"] or self.assumptions["jointExtremes"]:
            self.warnings.append({"code": "adverse_path", "severity": "info", **self.assumptions,
                                  "message": t("Adverse prices first. Stops before targets: {stops}. Joint margin events: {joint}.",
                                               stops=self.assumptions["stopFirst"], joint=self.assumptions["jointExtremes"])})
        stats["bankrupt"] = self.bankrupt
        stats["bankruptcyDeficit"] = self.bankruptcy_deficit if self.bankrupt else 0.0
        stats["intradayMaxDrawdown"] = self._intraday_max_dd
        stats["intradayPeakGrossExposure"] = self._intraday_peak_gross
        stats["intradayPeakMargin"] = self._intraday_peak_margin

        final_eq = float(daily_equity[-1]) if len(daily_equity) else self.config.initial_capital
        net_pnl = final_eq - self.config.initial_capital
        costs_summary = {
            "fees": self.total_fees,
            "tax": self.total_tax,
            "spread": self.total_spread,
            "impact": self.total_impact,
            "funding": self.total_funding,
            "swap": self.total_swap,
            "borrow": self.total_borrow,
            "shortBorrow": max(0.0, self.total_borrow - self.total_margin_interest),
            "marginInterest": self.total_margin_interest,
            "total": total_costs,
            "gross": net_pnl + total_costs,
            "net": net_pnl,
            "incomplete": [w for w in self.warnings if w.get("code") == "funding_gap" and self.config.funding_enabled],
            "fundingIncluded": self.config.funding_enabled and any(r.supports_funding for r in self.rules_by_sym),
            "swapIncluded": self.config.swap_enabled and any(sp.market == "MT5_CFD" for sp in data.specs),
        }
        intraday_metrics = {
            "maxDrawdown": self._intraday_max_dd,
            "peakGrossExposure": self._intraday_peak_gross,
            "peakNetExposureAbs": self._intraday_peak_net_abs,
            "peakMarginUsed": self._intraday_peak_margin,
            "peakMaintMargin": self._intraday_peak_maint_margin,
            "barCount": max(0, last_bar + 1 - self.config.trade_from_bar),
        }

        return RunResult(
            initial_capital=self.config.initial_capital,
            final_equity=final_eq,
            currency=self.config.currency,
            annualization=self.config.annualization,
            bankrupt=self.bankrupt,
            bankruptcy_deficit=self.bankruptcy_deficit,
            bankrupt_bar=self.bankrupt_bar,
            bar_open_times_ns=data.open_times_ns,
            equity_curve=equity_curve,
            daily_times_ns=daily_times_ns,
            daily_equity=daily_equity,
            daily_returns=daily_ret_64,
            stats=stats,
            costs=costs_summary,
            warnings=self.warnings,
            fills=self.fills,
            orders=self.all_orders,
            trades=self.trades,
            ledger=self.ledger,
            plots=list(self.ctx._plots.values()),
            user_stats=dict(self.ctx._stats),
            logs=self.ctx._logs,
            rebalances=self.rebalance_calls,
            gross_exposure=gross_arr,
            net_exposure=net_arr,
            margin_used=margin_arr,
            maint_margin=maint_arr,
            cash_series=cash_arr,
            holdings_daily=holdings_arr,
            bar_close_times_ns=data.close_times_ns,
            daily_close_times_ns=daily_close_times_ns,
            daily_known_times_ns=daily_known_times_ns,
            daily_session_ids=daily_session_ids,
            traded_notional=self.total_traded_notional,
            closed_pnls=list(self.closed_pnls),
            intraday_metrics=intraday_metrics,
        )

    def _record_daily_snapshot(
        self,
        day_idx: int,
        bar_idx: int,
        eq: float,
        gross_arr: np.ndarray,
        net_arr: np.ndarray,
        margin_arr: np.ndarray,
        maint_arr: np.ndarray,
        cash_arr: np.ndarray,
        holdings_arr: np.ndarray,
    ) -> None:
        data = self.data
        prices = self._scratch_prices_a
        long_mv = 0.0
        short_mv = 0.0
        for s, spec in enumerate(data.specs):
            pos = self.positions[(s, PositionSide.NET)]
            holdings_arr[day_idx, s] = pos.qty
            px = float(data.raw_close[bar_idx, s]) if data.valid[bar_idx, s] else pos.last_valid_price
            prices[s] = px
            fx = self.fx_rate_at(bar_idx, s)
            if pos.qty > 0.0:
                long_mv += pos.qty * spec.contract_multiplier * px * fx
            elif pos.qty < 0.0:
                short_mv += abs(pos.qty) * spec.contract_multiplier * px * fx
        if eq > 0.0:
            gross_arr[day_idx] = (long_mv + short_mv) / eq
            net_arr[day_idx] = (long_mv - short_mv) / eq
        cash_arr[day_idx] = self.cash
        margin_arr[day_idx] = self.portfolio_initial_margin(prices)
        maint_arr[day_idx] = self.portfolio_maintenance_margin(prices)

    def _finalize_open_trades(self, last_bar: int) -> None:
        if last_bar < 0:
            return
        data = self.data
        end_ns = int(data.close_times_ns[last_bar])
        for s, spec in enumerate(data.specs):
            pos = self.positions[(s, PositionSide.NET)]
            if pos.qty == 0.0:
                continue
            cm = self.capital_models[s]
            mark_px = float(data.raw_close[last_bar, s]) if data.valid[last_bar, s] else pos.last_valid_price
            fx = self.fx_rate_at(last_bar, s)
            mult = spec.contract_multiplier
            if cm == CapitalModel.MARGIN_WALLET:
                sign = 1.0 if pos.qty > 0.0 else -1.0
                unreal = sign * abs(pos.qty) * mult * (mark_px - pos.avg_entry_price) * fx
                pnl = pos.trade_realized_partial + unreal - pos.trade_fees - pos.trade_tax - pos.trade_funding - pos.trade_swap - pos.trade_borrow
            elif pos.qty > 0.0:
                pnl = (
                    pos.trade_realized_partial
                    + pos.qty * mult * mark_px * fx
                    - pos.cost_basis
                    + pos.trade_dividends
                    + pos.trade_cash_in_lieu
                    - pos.trade_fees
                    - pos.trade_tax
                    - pos.trade_borrow
                    - pos.trade_funding
                    - pos.trade_swap
                )
            else:
                pnl = (
                    pos.trade_realized_partial
                    + pos.cost_basis
                    - abs(pos.qty) * mult * mark_px * fx
                    + pos.trade_dividends
                    + pos.trade_cash_in_lieu
                    - pos.trade_fees
                    - pos.trade_tax
                    - pos.trade_borrow
                    - pos.trade_funding
                    - pos.trade_swap
                )
            entry_notional = pos.trade_invested
            self.trades.append(
                TradeRecord(
                    trade_id=self._next_trade_id,
                    symbol_idx=s,
                    symbol=spec.symbol,
                    instrument_id=spec.instrument_id,
                    side="Long" if pos.qty > 0.0 else "Short",
                    entry_bar=pos.entry_bar,
                    exit_bar=None,
                    entry_time_ns=pos.entry_time_ns,
                    exit_time_ns=None,
                    entry_price=pos.avg_entry_price,
                    exit_price=None,
                    mark_price=mark_px,
                    qty=pos.peak_qty,
                    pnl=pnl,
                    ret=(pnl / entry_notional) if entry_notional > 0.0 else None,
                    fees=pos.trade_fees,
                    spread=pos.trade_spread,
                    impact=pos.trade_impact,
                    funding=pos.trade_funding,
                    borrow=pos.trade_borrow,
                    dividends=pos.trade_dividends,
                    cash_in_lieu=pos.trade_cash_in_lieu,
                    mae=pos.mae,
                    mfe=pos.mfe,
                    bars=max(1, last_bar - pos.entry_bar + 1),
                    days=(end_ns - pos.entry_time_ns) / DAY_NS if pos.entry_time_ns else 0.0,
                    exit_by="open at the end",
                    swap=pos.trade_swap,
                    tax=pos.trade_tax,
                )
            )
            self._next_trade_id += 1

    def _check_tail_shortfall_warnings(self, last_bar: int) -> None:
        """Distinguish short tail shortfall (<20 trading days, yellow warning) from >=20d stale feed."""
        if last_bar < 0:
            return
        data = self.data
        for s, spec in enumerate(data.specs):
            pos = self.positions[(s, PositionSide.NET)]
            if pos.qty == 0.0:
                continue
            if 0 < pos.stale_trading_days < 20:
                self.warnings.append({
                    "code": "tail_shortfall",
                    "severity": "warn",
                    "symbol": spec.symbol,
                    "staleTradingDays": pos.stale_trading_days,
                    "message": t(
                        "{symbol}: missing {days} trailing trading day(s) (<20); marked at last valid close (not treated as delisted).",
                        symbol=spec.symbol,
                        days=pos.stale_trading_days,
                    ),
                })
            elif pos.stale_trading_days >= 20 and not pos.interest_halted_warned:
                self.warnings.append({
                    "code": "stale_feed",
                    "severity": "strong",
                    "symbol": spec.symbol,
                    "staleTradingDays": pos.stale_trading_days,
                    "message": t(
                        "{symbol}: stale feed for {days} trading days (>=20) with no delisting date; held conservatively at last valid price with no synthetic close.",
                        symbol=spec.symbol,
                        days=pos.stale_trading_days,
                    ),
                })
