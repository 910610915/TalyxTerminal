"""Pluggable ``MarketRules`` lifecycle hooks for all 6 markets (E2).

Zero market-name hardcoding lives inside ``ClockEngine``: all market-specific
conventions (lot sizes, T+1, daily limits, dynamic ticks, historical taxes,
8h perp funding, margin/short lockup & calendar-day interest, Cross Margin
liquidation, FX +/- half_spread) are encapsulated here.
"""
from __future__ import annotations

import math
from abc import ABC, abstractmethod
from typing import Any

import numpy as np

from ..i18n import t
from .market_data import MarketData
from .types import (
    CapitalModel,
    CorporateAction,
    InstrumentSpec,
    LedgerEntry,
    Order,
    OrderSide,
    OrderStatus,
    PositionSide,
    TimeInForce,
    TradeRecord,
)

DAY_NS = 86_400_000_000_000

# ── HKEX 3-phase dynamic spread tables (mirroring modules/market/backend/terms.py) ──

_HK_PART_A_PRE: tuple[tuple[float, float], ...] = (
    (0.25, 0.001), (0.5, 0.005), (10.0, 0.01), (20.0, 0.02), (100.0, 0.05),
    (200.0, 0.1), (500.0, 0.2), (1000.0, 0.5), (2000.0, 1.0), (5000.0, 2.0), (9995.0, 5.0),
)
_HK_PART_A_P1: tuple[tuple[float, float], ...] = (
    (0.25, 0.001), (0.5, 0.005), (10.0, 0.01), (20.0, 0.01), (50.0, 0.02),
    (100.0, 0.05), (200.0, 0.1), (500.0, 0.2), (1000.0, 0.5), (2000.0, 1.0),
    (5000.0, 2.0), (9995.0, 5.0),
)
_HK_PART_A_P2: tuple[tuple[float, float], ...] = (
    (0.25, 0.001), (10.0, 0.005), (20.0, 0.01), (50.0, 0.02), (100.0, 0.05),
    (200.0, 0.1), (500.0, 0.2), (1000.0, 0.5), (2000.0, 1.0), (5000.0, 2.0), (9995.0, 5.0),
)
_HK_PART_D: tuple[tuple[float, float], ...] = (
    (1.0, 0.001), (5.0, 0.002), (10.0, 0.005), (20.0, 0.01), (100.0, 0.02),
    (200.0, 0.05), (500.0, 0.1), (1000.0, 0.2), (2000.0, 0.5), (9999.0, 1.0),
)


def hk_tick_size(price: float, day_iso: str, spread_table: str = "01") -> float:
    """HKEX 3-phase dynamic minimum tick matching ``modules/market/backend/terms.py:tick``."""
    p = round(float(price), 9)
    code = (spread_table or "01").strip().upper()
    if code in ("03", "3", "B", "PART B"):
        return 0.05
    if code in ("05", "5", "D", "PART D"):
        table = _HK_PART_D if day_iso >= "2020-06-01" else _HK_PART_A_PRE
    elif day_iso >= "2026-08-03":
        table = _HK_PART_A_P2
    elif day_iso >= "2025-08-04":
        table = _HK_PART_A_P1
    else:
        table = _HK_PART_A_PRE
    for bound, step in table:
        if p <= bound:
            return step
    return table[-1][1]


def us_tick_size(price: float) -> float:
    """US Reg NMS Rule 612 minimum tick ($0.01 >= $1.00, $0.0001 < $1.00)."""
    return 0.01 if round(float(price), 9) >= 1.0 else 0.0001


def round_to_tick(price: float, tick: float, *, mode: str = "nearest") -> float:
    if tick <= 0.0 or not math.isfinite(price):
        return price
    scaled = price / tick
    if mode == "ceil":
        return math.ceil(scaled - 1e-12) * tick
    if mode == "floor":
        return math.floor(scaled + 1e-12) * tick
    return round(scaled) * tick


def _lookup_tax_rate(
    schedule: tuple[tuple[Any, ...], ...],
    day_iso: str,
    side: int,
) -> float:
    for row in schedule:
        start, end, buy_rate, sell_rate = row[0], row[1], row[2], row[3]
        if start <= day_iso and (end is None or day_iso <= end):
            return buy_rate if side == OrderSide.BUY else sell_rate
    return 0.0


def _lookup_tax_rounding(
    schedule: tuple[tuple[Any, ...], ...],
    day_iso: str,
) -> tuple[bool, float | None]:
    for row in schedule:
        start, end = row[0], row[1]
        if start <= day_iso and (end is None or day_iso <= end):
            if len(row) >= 5:
                return True, row[4]
            return False, None
    return False, None


# ── Base abstract MarketRules plugin ──────────────────────────────────────────

class MarketRules(ABC):
    """Generic lifecycle hooks invoked by ``ClockEngine`` without market-name branching."""

    market_name: str = "GENERIC"
    is_t_plus_1: bool = False
    strict_quote_currency: bool = False
    supports_funding: bool = False
    has_session_close_hook: bool = False

    @abstractmethod
    def capital_model(self, spec: InstrumentSpec, *, shorting: str, leverage: float) -> str:
        """Return one of ``CapitalModel.{CASH, MARGIN_WALLET, STOCK_MARGIN}``."""

    def tick_size(self, spec: InstrumentSpec, price: float, day_iso: str) -> float:
        return spec.price_tick if spec.price_tick > 0.0 else 0.01

    def round_qty(
        self,
        spec: InstrumentSpec,
        raw_qty: float,
        *,
        is_full_close: bool = False,
        current_pos_qty: float = 0.0,
        side: int = OrderSide.BUY,
    ) -> tuple[float, str | None]:
        """Floor ``raw_qty`` to valid lot size. Odd-lot allowed ONLY on full close when permitted."""
        if not math.isfinite(raw_qty) or raw_qty <= 0.0:
            return 0.0, "non_positive_qty"
        abs_pos = abs(current_pos_qty)
        is_reducing_all = (
            is_full_close
            and abs_pos > 0.0
            and ((current_pos_qty > 0.0 and side == OrderSide.SELL) or (current_pos_qty < 0.0 and side == OrderSide.BUY))
            and abs(raw_qty - abs_pos) <= 1e-9
        )
        if is_reducing_all and spec.odd_lot_sell_all:
            return abs_pos, None
        min_q = spec.min_qty if spec.min_qty > 0.0 else 1.0
        step = spec.qty_step if spec.qty_step > 0.0 else min_q
        if raw_qty < min_q - 1e-12:
            return 0.0, "below_min_lot"
        steps = math.floor((raw_qty - min_q) / step + 1e-12)
        rounded = min_q + steps * step
        # Snap near-integer quantities to exact float integer to prevent 199.99999999999997 artifacts
        nearest_int = round(rounded)
        if abs(rounded - nearest_int) < 1e-10:
            rounded = float(nearest_int)
        if rounded < min_q - 1e-12:
            return 0.0, "below_min_lot"
        return rounded, None

    def sellable_qty(self, engine: Any, sym_idx: int, order: Order) -> float:
        """Maximum quantity that may be sold on bar ``t`` for ``order``."""
        pos = engine.positions[(sym_idx, order.position_side)]
        if order.is_delisting_exit:
            return abs(pos.qty)
        if order.side == OrderSide.SELL and pos.qty > 0.0 and order.reduce_only:
            return pos.qty
        return math.inf

    def can_fill(
        self,
        engine: Any,
        order: Order,
        bar_idx: int,
        fill_px: float,
        *,
        phase: int,
    ) -> tuple[bool, str | None]:
        """Check whether ``order`` is permitted to fill on ``bar_idx`` at ``fill_px``."""
        s = order.symbol_idx
        if order.is_delisting_exit:
            return True, None
        if not engine.data.valid[bar_idx, s]:
            return False, "halted"
        if phase == 3 or engine.data.specs[s].volume_cap_pct:
            vol = float(engine.data.raw_volume[bar_idx, s])
            if math.isfinite(vol) and vol <= 0.0:
                return False, "halted"
        return True, None

    def execution_price(
        self,
        spec: InstrumentSpec,
        side: int,
        base_price: float,
        qty: float,
        bar_idx: int,
        sym_idx: int,
        data: MarketData,
        *,
        is_maker: bool = False,
        cost_multiple: float = 1.0,
    ) -> tuple[float, float, float]:
        """Return ``(exec_price, spread_cost, impact_cost)``."""
        if is_maker:
            return base_price, 0.0, 0.0
        half_bps = (spec.half_spread_bps + spec.slippage_bps) * cost_multiple
        has_impact = spec.impact_coeff > 0.0 and data.impact_adv is not None and cost_multiple > 0.0
        if half_bps == 0.0 and not has_impact:
            return base_price, 0.0, 0.0

        notional = abs(qty) * spec.contract_multiplier * base_price
        spread_frac = half_bps / 10_000.0
        impact_frac = 0.0
        if has_impact:
            adv = float(data.impact_adv[bar_idx, sym_idx])
            vol = float(data.impact_vol[bar_idx, sym_idx])
            if adv > 0.0 and vol > 0.0 and notional > 0.0:
                impact_frac = spec.impact_coeff * vol * math.sqrt(notional / adv) * cost_multiple
        total_frac = spread_frac + impact_frac
        exec_px = base_price * (1.0 + total_frac) if side == OrderSide.BUY else base_price * (1.0 - total_frac)
        return exec_px, notional * spread_frac, notional * impact_frac

    @abstractmethod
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
        """Return ``(commission, tax)`` in account currency."""

    def on_session_open(
        self,
        engine: Any,
        sym_idx: int,
        bar_idx: int,
        prev_session_id: int,
        curr_session_id: int,
    ) -> None:
        """Unlock T+1 holdings and apply all unapplied corporate actions with ``ex_session_id <= curr_session_id``."""
        pos = engine.positions[(sym_idx, PositionSide.NET)]
        if pos.qty > 0.0:
            pos.sellable_qty = pos.qty

        actions = engine.data.corporate_actions[sym_idx]
        idx = engine._next_ca_idx[sym_idx]
        n_act = len(actions)
        while idx < n_act and actions[idx].ex_session_id <= curr_session_id:
            act = actions[idx]
            idx += 1
            self._apply_corporate_action(engine, sym_idx, act, bar_idx)
        engine._next_ca_idx[sym_idx] = idx

    def _apply_corporate_action(
        self,
        engine: Any,
        sym_idx: int,
        action: CorporateAction,
        bar_idx: int,
    ) -> None:
        """Enforce all 4 E6 corporate-action invariants (long & short, cash-in-lieu, re-anchor, GTC)."""
        spec = engine.data.specs[sym_idx]
        pos = engine.positions[(sym_idx, PositionSide.NET)]
        r = float(action.split_ratio)
        d = float(action.cash_dividend)
        if not (math.isfinite(r) and r > 0.0):
            raise ValueError(f"{spec.symbol} on {action.ex_date}: invalid split_ratio={r}")

        # Scan backward past NaN/invalid bars to find the latest valid raw close strictly before bar_idx
        prev_close = 0.0
        for k in range(bar_idx - 1, -1, -1):
            if engine.data.valid[k, sym_idx]:
                cand = float(engine.data.raw_close[k, sym_idx])
                if math.isfinite(cand) and cand > 0.0:
                    prev_close = cand
                    break
        if prev_close <= 0.0:
            prev_close = pos.last_valid_price
        p_ex = (prev_close - d) / r if prev_close > 0.0 else 0.0
        if prev_close > 0.0 and p_ex <= 0.0:
            raise ValueError(
                f"{spec.symbol} on {action.ex_date}: ex-price {p_ex} <= 0 (prev_close={prev_close}, d={d}, r={r})."
            )
        price_scale = (p_ex / prev_close) if prev_close > 0.0 else (1.0 / r)

        ex_ns = int(engine.data.open_times_ns[bar_idx])
        mult = spec.contract_multiplier
        if pos.qty != 0.0:
            old_qty = pos.qty
            is_long = old_qty > 0.0
            abs_old = abs(old_qty)

            # Invariant #2 & #3: dividend on PRE-split shares (+ for long, - for short)
            if d != 0.0:
                div_cash = (abs_old * mult * d) if is_long else -(abs_old * mult * d)
                engine.adjust_cash(div_cash)
                pos.trade_dividends += div_cash
                if not engine.config.lightweight:
                    engine.ledger.append(
                        LedgerEntry(
                            time_ns=ex_ns,
                            bar_idx=bar_idx,
                            symbol_idx=sym_idx,
                            symbol=spec.symbol,
                            kind="dividend" if is_long else "short_dividend",
                            amount=div_cash,
                            currency=engine.config.currency,
                            rate=d,
                            detail=f"Dividend {d:g} x {abs_old:g} pre-split shares",
                        )
                    )

            # Invariant #3 & #4: split shares + fractional cash-in-lieu at P_ex
            if r != 1.0:
                raw_new = old_qty * r
                if is_long:
                    new_qty = float(math.floor(raw_new + 1e-12))
                    frac = raw_new - new_qty
                    cil_cash = frac * mult * p_ex if frac > 1e-12 else 0.0
                else:
                    # Truncate toward zero for short positions and debit fractional obligation
                    new_qty = float(math.trunc(raw_new - 1e-12)) if raw_new < 0.0 else 0.0
                    frac = abs(raw_new) - abs(new_qty)
                    cil_cash = -(frac * mult * p_ex) if frac > 1e-12 else 0.0

                pos.qty = new_qty
                if is_long:
                    pos.sellable_qty = new_qty
                pos.peak_qty = max(float(math.floor(pos.peak_qty * r + 1e-12)), abs(new_qty))

                if cil_cash != 0.0:
                    engine.adjust_cash(cil_cash)
                    pos.trade_cash_in_lieu += cil_cash
                    if not engine.config.lightweight:
                        engine.ledger.append(
                            LedgerEntry(
                                time_ns=ex_ns,
                                bar_idx=bar_idx,
                                symbol_idx=sym_idx,
                                symbol=spec.symbol,
                                kind="cash_in_lieu" if is_long else "short_cash_in_lieu",
                                amount=cil_cash,
                                currency=engine.config.currency,
                                rate=p_ex,
                                detail=f"Fractional {frac:.6g} shares @ P_ex={p_ex:.6g}",
                            )
                        )

            # Invariant #4: re-anchor avg_entry_price & MAE/MFE basis so split/div never triggers false MAE
            pos.avg_entry_price = pos.avg_entry_price * price_scale
            pos.excursion_anchor = pos.excursion_anchor * price_scale
            if p_ex > 0.0:
                pos.last_valid_price = p_ex

            if pos.qty == 0.0:
                # Reverse-split-to-zero: release any locked short proceeds back into cash & record closed trade!
                if pos.locked_short_proceeds != 0.0:
                    engine.adjust_cash(pos.locked_short_proceeds)
                    pos.locked_short_proceeds = 0.0

                if engine.capital_model == CapitalModel.MARGIN_WALLET:
                    net_pnl = (
                        pos.trade_realized_partial
                        + pos.trade_dividends
                        + pos.trade_cash_in_lieu
                        - pos.trade_fees
                        - pos.trade_funding
                        - pos.trade_borrow
                    )
                elif is_long:
                    net_pnl = (
                        pos.trade_realized_partial
                        - pos.cost_basis
                        + pos.trade_dividends
                        + pos.trade_cash_in_lieu
                        - pos.trade_fees
                        - pos.trade_borrow
                        - pos.trade_funding
                    )
                else:
                    net_pnl = (
                        pos.trade_realized_partial
                        + pos.cost_basis
                        + pos.trade_dividends
                        + pos.trade_cash_in_lieu
                        - pos.trade_fees
                        - pos.trade_borrow
                        - pos.trade_funding
                    )
                engine.closed_pnls.append(net_pnl)
                if not engine.config.lightweight:
                    entry_notional = pos.trade_invested
                    ret = (net_pnl / entry_notional) if entry_notional > 0.0 else None
                    engine.trades.append(
                        TradeRecord(
                            trade_id=engine._next_trade_id,
                            symbol_idx=sym_idx,
                            symbol=spec.symbol,
                            instrument_id=spec.instrument_id,
                            side="Long" if is_long else "Short",
                            entry_bar=pos.entry_bar,
                            exit_bar=bar_idx,
                            entry_time_ns=pos.entry_time_ns,
                            exit_time_ns=ex_ns,
                            entry_price=pos.avg_entry_price,
                            exit_price=p_ex if p_ex > 0.0 else None,
                            mark_price=None,
                            qty=pos.peak_qty if pos.peak_qty > 0.0 else abs_old,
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
                            bars=max(1, bar_idx - pos.entry_bar),
                            days=(ex_ns - pos.entry_time_ns) / DAY_NS if pos.entry_time_ns else 0.0,
                            exit_by="corporate_action",
                        )
                    )
                    engine._next_trade_id += 1
                pos.reset_trade_state()
                engine._recompute_has_positions()

        # Invariant #4: adjust cross-day GTC, queued market, and bracket orders
        self.on_corporate_action_orders(engine, sym_idx, action, bar_idx, prev_close=prev_close, p_ex=p_ex)

        # Notify strategy callback so hand-rolled recursive state can adjust
        if engine._has_on_corporate_action:
            engine.strategy.on_corporate_action(
                engine.ctx,
                {
                    "symbol": spec.symbol,
                    "instrumentId": spec.instrument_id,
                    "exDate": action.ex_date,
                    "splitRatio": r,
                    "cashDividend": d,
                    "prevClose": prev_close,
                    "exPrice": p_ex,
                    "priceScale": price_scale,
                    "source": action.source,
                },
            )

    def on_corporate_action_orders(
        self,
        engine: Any,
        sym_idx: int,
        action: CorporateAction,
        bar_idx: int,
        *,
        prev_close: float,
        p_ex: float,
    ) -> None:
        """Adjust open GTC, queued nextOpen/nextClose, and bracket orders on corporate action."""
        spec = engine.data.specs[sym_idx]
        r = float(action.split_ratio)
        d = float(action.cash_dividend)
        price_scale = (p_ex / prev_close) if (prev_close > 0.0 and p_ex > 0.0) else (1.0 / r)
        pos = engine.positions[(sym_idx, PositionSide.NET)]

        def _adj_px(px: float) -> float:
            if px <= 0.0:
                return px
            candidate = (px - d) / r if px > d else px * price_scale
            tick = self.tick_size(spec, candidate, action.ex_date)
            return max(tick, round_to_tick(candidate, tick))

        for bucket in (engine.open_orders, engine._queued_open_orders, engine._queued_close_orders):
            for order in list(bucket):
                if order.symbol_idx != sym_idx:
                    continue
                if order.status not in (OrderStatus.OPEN, OrderStatus.TRIGGERED, OrderStatus.PARTIALLY_FILLED):
                    continue
                if order.limit_price > 0.0:
                    order.limit_price = _adj_px(order.limit_price)
                if order.trigger_price > 0.0:
                    order.trigger_price = _adj_px(order.trigger_price)
                if order.stop_loss > 0.0:
                    order.stop_loss = _adj_px(order.stop_loss)
                if order.take_profit > 0.0:
                    order.take_profit = _adj_px(order.take_profit)
                if order.stop_limit_price > 0.0:
                    order.stop_limit_price = _adj_px(order.stop_limit_price)

                if r != 1.0:
                    rem_qty = order.remaining_qty
                    scaled_rem = rem_qty * r
                    if order.reduce_only:
                        if pos.qty == 0.0:
                            engine.cancel_order(order, reason="corporate_action_position_zero")
                            continue
                        new_rem = min(float(math.floor(scaled_rem + 1e-12)), abs(pos.qty))
                        if new_rem <= 0.0:
                            engine.cancel_order(order, reason="corporate_action_zero_qty")
                            continue
                        order.qty = order.filled_qty + new_rem
                    else:
                        rounded, reason = self.round_qty(
                            spec,
                            scaled_rem,
                            is_full_close=order.is_full_close,
                            current_pos_qty=pos.qty,
                            side=order.side,
                        )
                        if rounded <= 0.0:
                            engine.cancel_order(order, reason=f"corporate_action_{reason or 'invalid_qty'}")
                            continue
                        order.qty = order.filled_qty + rounded

    def settle_periodic(self, engine: Any, bar_idx: int, up_to_ns: int, *, inclusive: bool = False) -> None:
        """Periodic cash-flow settlements up to ``up_to_ns`` (inclusive or exclusive)."""
        return None

    def tax_rounding(self, spec: InstrumentSpec, day_iso: str) -> float | None:
        if not spec.stamp_duty_enabled:
            return None
        if spec.tax_schedule:
            found, unit = _lookup_tax_rounding(spec.tax_schedule, day_iso)
            if found:
                return unit
        return spec.tax_rounding

    def on_session_close(
        self,
        engine: Any,
        bar_idx: int,
        closed_symbols: list[int],
    ) -> None:
        """Session-end lifecycle hook: expire exchange GFD orders on all markets; preserve strategy GTC risk orders."""
        if not engine.open_orders:
            return
        closed_set = set(closed_symbols)
        data = engine.data
        for order in list(engine.open_orders):
            s = order.symbol_idx
            if s not in closed_set:
                continue
            if order.tif == TimeInForce.GFD and engine.eligible(order, bar_idx):
                if data.valid[bar_idx, s]:
                    session_occurred = True
                else:
                    sess = int(data.session_ids[bar_idx, s])
                    session_occurred = False
                    k = bar_idx - 1
                    while k >= 0 and int(data.session_ids[k, s]) == sess:
                        if data.valid[k, s]:
                            session_occurred = True
                            break
                        k -= 1
                if session_occurred:
                    engine.expire_order(order, reason="gfd_session_close")

    def maintenance_margin(self, engine: Any, prices: np.ndarray) -> float:
        """Total portfolio maintenance margin requirement at given ``prices`` vector."""
        return 0.0

    def initial_margin(self, engine: Any, prices: np.ndarray) -> float:
        """Total portfolio initial margin requirement at given ``prices`` vector."""
        return 0.0

# ── Plugin 1: A-Share (CN Stock) ──────────────────────────────────────────────

class CNStockRules(MarketRules):
    """China A-share rules: T+1, mainboard 100/100 + STAR 200/1 + BSE 100/1, daily price limits,
    min 5 CNY commission, dated sell stamp duty (0.05% from 2023-08-28), zero-spread, EOD GFD cancel.
    """

    market_name = "CN"
    is_t_plus_1 = True
    has_session_close_hook = True

    def execution_price(
        self,
        spec: InstrumentSpec,
        side: int,
        base_price: float,
        qty: float,
        bar_idx: int,
        sym_idx: int,
        data: MarketData,
        *,
        is_maker: bool = False,
        cost_multiple: float = 1.0,
    ) -> tuple[float, float, float]:
        """A-share order book: ZERO artificial spread; optional slippage & impact still honored."""
        if is_maker:
            return base_price, 0.0, 0.0
        slip_bps = spec.slippage_bps * cost_multiple
        has_impact = spec.impact_coeff > 0.0 and data.impact_adv is not None and cost_multiple > 0.0
        if slip_bps == 0.0 and not has_impact:
            return base_price, 0.0, 0.0
        notional = abs(qty) * spec.contract_multiplier * base_price
        slip_frac = slip_bps / 10_000.0
        impact_frac = 0.0
        if has_impact:
            adv = float(data.impact_adv[bar_idx, sym_idx])
            vol = float(data.impact_vol[bar_idx, sym_idx])
            if adv > 0.0 and vol > 0.0 and notional > 0.0:
                impact_frac = spec.impact_coeff * vol * math.sqrt(notional / adv) * cost_multiple
        total_frac = slip_frac + impact_frac
        exec_px = base_price * (1.0 + total_frac) if side == OrderSide.BUY else base_price * (1.0 - total_frac)
        return exec_px, notional * slip_frac, notional * impact_frac

    _DEFAULT_TAXES = (
        ("2008-09-19", "2023-08-27", 0.0, 0.001),
        ("2023-08-28", None, 0.0, 0.0005),
    )

    def capital_model(self, spec: InstrumentSpec, *, shorting: str, leverage: float) -> str:
        return CapitalModel.CASH

    def tick_size(self, spec: InstrumentSpec, price: float, day_iso: str) -> float:
        if spec.price_tick > 0.0:
            return spec.price_tick
        return 0.001 if spec.asset_class in ("fund", "etf") else 0.01

    def sellable_qty(self, engine: Any, sym_idx: int, order: Order) -> float:
        pos = engine.positions[(sym_idx, order.position_side)]
        if order.is_delisting_exit:
            return abs(pos.qty)
        if order.side == OrderSide.SELL:
            return max(0.0, pos.sellable_qty)
        return math.inf

    def can_fill(
        self,
        engine: Any,
        order: Order,
        bar_idx: int,
        fill_px: float,
        *,
        phase: int,
    ) -> tuple[bool, str | None]:
        ok, reason = super().can_fill(engine, order, bar_idx, fill_px, phase=phase)
        if not ok:
            return False, reason
        if order.is_delisting_exit:
            return True, None
        s = order.symbol_idx
        data = engine.data
        eps = 1e-9
        if order.side == OrderSide.SELL and data.lower_limit is not None:
            lower = float(data.lower_limit[bar_idx, s])
            if math.isfinite(lower):
                if phase == 1 and float(data.raw_open[bar_idx, s]) <= lower + eps:
                    return False, "limit_down"
                if phase == 3 and float(data.raw_close[bar_idx, s]) <= lower + eps:
                    return False, "limit_down"
                if phase == 2 and (float(data.raw_high[bar_idx, s]) <= lower + eps or fill_px <= lower + eps):
                    return False, "limit_down"
                if fill_px <= lower + eps:
                    return False, "limit_down"
        if order.side == OrderSide.BUY and data.upper_limit is not None:
            upper = float(data.upper_limit[bar_idx, s])
            if math.isfinite(upper):
                if phase == 1 and float(data.raw_open[bar_idx, s]) >= upper - eps:
                    return False, "limit_up"
                if phase == 3 and float(data.raw_close[bar_idx, s]) >= upper - eps:
                    return False, "limit_up"
                if phase == 2 and (float(data.raw_low[bar_idx, s]) >= upper - eps or fill_px >= upper - eps):
                    return False, "limit_up"
                if fill_px >= upper - eps:
                    return False, "limit_up"
        return True, None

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
        notional = abs(qty) * spec.contract_multiplier * exec_price
        if notional <= 0.0:
            return 0.0, 0.0
        fee = max(spec.commission_min, notional * spec.commission_rate) * cost_multiple if (spec.commission_rate > 0.0 or spec.commission_min > 0.0) else 0.0
        tax = 0.0
        if spec.stamp_duty_enabled and spec.asset_class not in ("fund", "etf"):
            sched = spec.tax_schedule if spec.tax_schedule else self._DEFAULT_TAXES
            tax_rate = _lookup_tax_rate(sched, day_iso, side)
            if tax_rate > 0.0:
                unit = self.tax_rounding(spec, day_iso)
                if unit and unit > 0.0:
                    tax = math.ceil(notional * tax_rate / unit - 1e-12) * unit * cost_multiple
                else:
                    tax = notional * tax_rate * cost_multiple
        return fee, tax


# ── Shared Stock Margin / Borrow Interest Mixin (US & HK) ─────────────────────

class _StockMarginRulesBase(MarketRules):
    """Shared US/HK stock margin & short-sale accounting, calendar-day interest, stale halt, MMR liquidation."""

    has_session_close_hook = True

    def capital_model(self, spec: InstrumentSpec, *, shorting: str, leverage: float) -> str:
        if shorting == "allowed" or leverage > 1.0:
            return CapitalModel.STOCK_MARGIN
        return CapitalModel.CASH

    def maintenance_margin(self, engine: Any, prices: np.ndarray) -> float:
        if engine.capital_model != CapitalModel.STOCK_MARGIN:
            return 0.0
        total = 0.0
        specs = engine.data.specs
        for s in engine._active_pos_syms:
            pos = engine.positions[(s, PositionSide.NET)]
            if pos.qty == 0.0:
                continue
            px = float(prices[s])
            if not math.isfinite(px) or px <= 0.0:
                px = pos.last_valid_price
            spec = specs[s]
            mv = abs(pos.qty) * spec.contract_multiplier * px
            rate = spec.maintenance_margin_rate if pos.qty > 0.0 else spec.short_maintenance_rate
            total += mv * rate
        return total

    def initial_margin(self, engine: Any, prices: np.ndarray) -> float:
        if engine.capital_model != CapitalModel.STOCK_MARGIN:
            return 0.0
        total = 0.0
        specs = engine.data.specs
        for s in engine._active_pos_syms:
            pos = engine.positions[(s, PositionSide.NET)]
            if pos.qty == 0.0:
                continue
            px = float(prices[s])
            if not math.isfinite(px) or px <= 0.0:
                px = pos.last_valid_price
            spec = specs[s]
            lev = max(spec.leverage, 1.0)
            total += abs(pos.qty) * spec.contract_multiplier * px / lev
        return total

    def on_session_close(
        self,
        engine: Any,
        bar_idx: int,
        closed_symbols: list[int],
    ) -> None:
        # Expire exchange GFD orders on all closed symbols first (even on CASH or flat accounts).
        super().on_session_close(engine, bar_idx, closed_symbols)
        if engine.capital_model != CapitalModel.STOCK_MARGIN or not engine.has_positions or not closed_symbols:
            return
        data = engine.data
        close_ns = int(data.close_times_ns[bar_idx])
        specs = data.specs

        def interest_days(symbol_idx):
            # The immutable calendar includes the next session even when the
            # test ends or the position is closed at the next open.
            day = int(data.session_ids[bar_idx, symbol_idx])
            if day not in data.interest_days:
                raise ValueError(t("This historical freeze lacks the metadata required to rerun."))
            return data.interest_days[day]

        # Capture pre-borrow free cash so newly booked same-day borrow fees do not trigger same-day margin loan interest
        free_cash = engine.cash

        # Iterate strictly over closed_symbols (never double-charge across staggered calendars)
        for s in closed_symbols:
            pos = engine.positions[(s, PositionSide.NET)]
            if pos.qty == 0.0:
                continue
            spec = specs[s]
            px = float(data.raw_close[bar_idx, s]) if data.valid[bar_idx, s] else pos.last_valid_price
            if pos.stale_trading_days >= 20:
                pos.interest_halted = True
                if not pos.interest_halted_warned:
                    pos.interest_halted_warned = True
                    engine.warnings.append({
                        "code": "stale_feed_interest_halted",
                        "severity": "warn",
                        "symbol": spec.symbol,
                        "bar": bar_idx,
                        "staleTradingDays": pos.stale_trading_days,
                        "message": t(
                            "{symbol}: no bars for {days} trading days (>=20); position marked at last valid price and margin/borrow interest accrual halted.",
                            symbol=spec.symbol,
                            days=pos.stale_trading_days,
                        ),
                    })
                continue

            if pos.qty < 0.0 and spec.borrow_rate_annual > 0.0:
                cal_days = interest_days(s)
                # Short stock borrow interest on |short_qty| * close over causal calendar days
                borrow_cost = abs(pos.qty) * spec.contract_multiplier * px * (spec.borrow_rate_annual / 365.0) * cal_days
                if borrow_cost > 0.0:
                    engine.adjust_cash(-borrow_cost)
                    engine.total_borrow += borrow_cost
                    pos.trade_borrow += borrow_cost
                    if not engine.config.lightweight:
                        engine.ledger.append(
                            LedgerEntry(
                                time_ns=close_ns,
                                bar_idx=bar_idx,
                                symbol_idx=s,
                                symbol=spec.symbol,
                                kind="borrow",
                                amount=-borrow_cost,
                                currency=engine.config.currency,
                                rate=spec.borrow_rate_annual,
                                detail=f"Short borrow {cal_days}d @ {spec.borrow_rate_annual * 100:.2f}%",
                            )
                        )

        # Margin loan interest on negative free cash (excl. locked short proceeds), once per session
        ref_sym = 0 if 0 in closed_symbols else closed_symbols[0]
        if free_cash < 0.0:
            any_stale_halted = False
            active_long_notional = 0.0
            stale_long_notional = 0.0
            for s in engine._active_pos_syms:
                pos = engine.positions[(s, PositionSide.NET)]
                if pos.qty <= 0.0:
                    continue
                px = float(data.raw_close[bar_idx, s]) if data.valid[bar_idx, s] else pos.last_valid_price
                notional_l = pos.qty * specs[s].contract_multiplier * px
                if pos.stale_trading_days >= 20:
                    any_stale_halted = True
                    stale_long_notional += notional_l
                else:
                    active_long_notional += notional_l
            # If ALL long holdings are frozen stale (>=20 trading days), halt margin loan interest!
            total_long = active_long_notional + stale_long_notional
            active_share = 0.0 if (any_stale_halted and active_long_notional <= 0.0) else (
                active_long_notional / total_long if total_long > 0.0 else 1.0
            )
            margin_rate = specs[ref_sym].margin_interest_rate_annual
            if active_share > 0.0 and margin_rate > 0.0:
                cal_days = interest_days(ref_sym)
                loan_cost = abs(free_cash) * active_share * (margin_rate / 365.0) * cal_days
                if loan_cost > 0.0:
                    engine.adjust_cash(-loan_cost)
                    engine.total_borrow += loan_cost
                    if not engine.config.lightweight:
                        engine.ledger.append(
                            LedgerEntry(
                                time_ns=close_ns,
                                bar_idx=bar_idx,
                                symbol_idx=ref_sym,
                                symbol=specs[ref_sym].symbol,
                                kind="margin_interest",
                                amount=-loan_cost,
                                currency=engine.config.currency,
                                rate=margin_rate,
                                detail=f"Margin loan {cal_days}d @ {margin_rate * 100:.2f}%",
                            )
                        )


# ── Plugin 2: US Stock ────────────────────────────────────────────────────────

class USStockRules(_StockMarginRulesBase):
    """US stock rules: 1-share lot, T+0, Reg NMS ticks, IBKR/bps commission, Reg T / short margin."""

    market_name = "US"

    def tick_size(self, spec: InstrumentSpec, price: float, day_iso: str) -> float:
        return us_tick_size(price)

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
        notional = abs(qty) * spec.contract_multiplier * exec_price
        if notional <= 0.0:
            return 0.0, 0.0
        if spec.commission_rate > 0.0:
            fee = max(spec.commission_min, notional * spec.commission_rate)
        elif spec.commission_per_share > 0.0 or spec.commission_min > 0.0:
            fee = max(spec.commission_min, abs(qty) * spec.commission_per_share)
        else:
            fee = 0.0
        if fee > 0.0 and spec.commission_max_rate is not None and spec.commission_max_rate > 0.0:
            fee = min(fee, notional * spec.commission_max_rate)
        return fee * cost_multiple, 0.0


# ── Plugin 3: HK Stock ────────────────────────────────────────────────────────

class HKStockRules(_StockMarginRulesBase):
    """Hong Kong stock rules: per-stock board_lot, 3-phase dynamic tick, historical stamp duty, margin/short."""

    market_name = "HK"

    _DEFAULT_TAXES = (
        ("2001-09-01", "2021-07-31", 0.001, 0.001),
        ("2021-08-01", "2023-11-16", 0.0013, 0.0013),
        ("2023-11-17", None, 0.001, 0.001),
    )

    def tick_size(self, spec: InstrumentSpec, price: float, day_iso: str) -> float:
        return hk_tick_size(price, day_iso, spec.spread_table)

    def tax_rounding(self, spec: InstrumentSpec, day_iso: str) -> float | None:
        if not spec.stamp_duty_enabled:
            return None
        if spec.tax_schedule:
            for row in spec.tax_schedule:
                start, end = row[0], row[1]
                if start <= day_iso and (end is None or day_iso <= end):
                    if len(row) >= 5:
                        return row[4]
                    return spec.tax_rounding if spec.tax_rounding is not None else 1.0
            return None
        return spec.tax_rounding if spec.tax_rounding is not None else 1.0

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
        notional = abs(qty) * spec.contract_multiplier * exec_price
        if notional <= 0.0:
            return 0.0, 0.0
        fee = (
            max(spec.commission_min, notional * spec.commission_rate) * cost_multiple
            if (spec.commission_rate > 0.0 or spec.commission_min > 0.0)
            else 0.0
        )
        tax = 0.0
        if spec.stamp_duty_enabled:
            sched = spec.tax_schedule if spec.tax_schedule else self._DEFAULT_TAXES
            tax_rate = _lookup_tax_rate(sched, day_iso, side)
            if tax_rate > 0.0:
                unit = self.tax_rounding(spec, day_iso)
                if unit and unit > 0.0:
                    tax = math.ceil(notional * tax_rate / unit - 1e-12) * unit * cost_multiple
                else:
                    tax = notional * tax_rate * cost_multiple
        return fee, tax


# ── Plugin 4: Crypto Spot ─────────────────────────────────────────────────────

class CryptoSpotRules(MarketRules):
    """Crypto spot rules: cash-only, no shorting, maker/taker fees, 24/7."""

    market_name = "CRYPTO_SPOT"

    def capital_model(self, spec: InstrumentSpec, *, shorting: str, leverage: float) -> str:
        return CapitalModel.CASH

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
        notional = abs(qty) * spec.contract_multiplier * exec_price
        rate = spec.maker_fee if is_maker else spec.taker_fee
        return notional * rate * cost_multiple, 0.0


# ── Plugin 5: Crypto USDT-Margined Linear Perpetual ───────────────────────────

class CryptoPerpRules(MarketRules):
    """Crypto USDT-margined linear perpetual rules: contract multiplier, 8h funding split
    (00:00 on old pos, 08:00/16:00 on new pos inside 1d bars), mark fallback logging,
    and Cross Margin worst-case multi-symbol liquidation.
    """

    market_name = "CRYPTO_PERP"
    supports_funding = True

    def capital_model(self, spec: InstrumentSpec, *, shorting: str, leverage: float) -> str:
        return CapitalModel.MARGIN_WALLET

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
        notional = abs(qty) * spec.contract_multiplier * exec_price
        rate = spec.maker_fee if is_maker else spec.taker_fee
        return notional * rate * cost_multiple, 0.0

    def maintenance_margin(self, engine: Any, prices: np.ndarray) -> float:
        total = 0.0
        specs = engine.data.specs
        for s in engine._active_pos_syms:
            pos = engine.positions[(s, PositionSide.NET)]
            if pos.qty == 0.0:
                continue
            px = float(prices[s])
            if not math.isfinite(px) or px <= 0.0:
                px = pos.last_valid_price
            spec = specs[s]
            total += abs(pos.qty) * spec.contract_multiplier * px * spec.maintenance_margin_rate
        return total

    def initial_margin(self, engine: Any, prices: np.ndarray) -> float:
        total = 0.0
        specs = engine.data.specs
        for s in engine._active_pos_syms:
            pos = engine.positions[(s, PositionSide.NET)]
            if pos.qty == 0.0:
                continue
            px = float(prices[s])
            if not math.isfinite(px) or px <= 0.0:
                px = pos.last_valid_price
            spec = specs[s]
            lev = max(spec.leverage, 1.0)
            total += abs(pos.qty) * spec.contract_multiplier * px / lev
        return total

    def settle_periodic(self, engine: Any, bar_idx: int, up_to_ns: int, *, inclusive: bool = False) -> None:
        """Settle by event time across instruments, checking margin after every debit."""
        from .matching import check_margin

        data = engine.data
        opened = int(data.open_times_ns[bar_idx])
        prices = data.raw_open[bar_idx]
        marks = (data.mark_open[bar_idx] if engine._use_mark else prices).copy()
        while not engine.bankrupt:
            when = engine._next_funding_ns
            if when > up_to_ns or (not inclusive and when == up_to_ns):
                break
            next_time = 1 << 62
            due = []
            for s, events in enumerate(data.funding_events):
                idx = engine._next_funding_idx[s]
                while idx < len(events) and events[idx].time_ns == when:
                    event = events[idx]
                    idx += 1
                    if when < opened and bar_idx == 0:
                        continue
                    if engine._net_positions[s].qty:
                        if not math.isfinite(event.mark_price) or event.mark_price <= 0:
                            raise ValueError(t("Missing funding settlement mark for {symbol} at {time}.",
                                               symbol=data.specs[s].symbol, time=when // 1_000_000))
                        due.append((s, event))
                        marks[s] = event.mark_price
                engine._next_funding_idx[s] = idx
                if idx < len(events):
                    next_time = min(next_time, events[idx].time_ns)
            engine._next_funding_ns = next_time
            engine.event_ns = when
            for s, event in due:
                spec = data.specs[s]
                pos = engine._net_positions[s]
                cost = pos.qty * spec.contract_multiplier * event.mark_price * event.rate
                engine.adjust_cash(-cost)
                engine.total_funding += cost
                pos.trade_funding += cost
                if not engine.config.lightweight:
                    engine.ledger.append(LedgerEntry(
                        time_ns=when, bar_idx=bar_idx, symbol_idx=s, symbol=spec.symbol, kind="funding",
                        amount=-cost, currency=engine.config.currency, rate=event.rate,
                        detail=f"mark={event.mark_price:g}"))
            if due:
                exec_prices = prices if when == opened else marks
                check_margin(engine, bar_idx, marks, exec_prices, 1 if when == opened else 2)
        engine.event_ns = opened


# ── Plugin 6: FX & Precious Metals Standard K-line ────────────────────────────

_FX_METAL_DEFAULTS: dict[str, dict[str, float | str]] = {
    "XAUUSD": {"price_tick": 0.01, "min_qty": 0.01, "qty_step": 0.01, "half_spread_abs": 0.15, "leverage": 20.0, "mmr": 0.01},
    "XAGUSD": {"price_tick": 0.001, "min_qty": 0.1, "qty_step": 0.1, "half_spread_abs": 0.015, "leverage": 20.0, "mmr": 0.01},
    "EURUSD": {"price_tick": 0.00001, "min_qty": 1.0, "qty_step": 1.0, "half_spread_abs": 0.00005, "leverage": 30.0, "mmr": 0.01},
    "GBPUSD": {"price_tick": 0.00001, "min_qty": 1.0, "qty_step": 1.0, "half_spread_abs": 0.00006, "leverage": 30.0, "mmr": 0.01},
    "AUDUSD": {"price_tick": 0.00001, "min_qty": 1.0, "qty_step": 1.0, "half_spread_abs": 0.00005, "leverage": 30.0, "mmr": 0.01},
    "NZDUSD": {"price_tick": 0.00001, "min_qty": 1.0, "qty_step": 1.0, "half_spread_abs": 0.00007, "leverage": 30.0, "mmr": 0.01},
}


def fx_default_spec(symbol: str, *, currency: str = "USD") -> InstrumentSpec:
    """Build default FX / Precious-Metal spec when Market only supplies ``priceIncrement``."""
    pair = symbol.split(":")[-1].replace("/", "").replace("_", "").replace("-", "").upper()
    preset = _FX_METAL_DEFAULTS.get(pair, {"price_tick": 0.0001, "min_qty": 1.0, "qty_step": 1.0, "half_spread_abs": 0.0, "leverage": 30.0, "mmr": 0.01})
    quote_ccy = pair[-3:] if len(pair) == 6 else currency
    if quote_ccy != currency.upper():
        raise ValueError(
            f"FX/Metal symbol '{symbol}' quote currency ({quote_ccy}) must match account currency ({currency.upper()})."
        )
    return InstrumentSpec(
        symbol=symbol,
        market="FX",
        asset_class="metal" if pair.startswith(("XAU", "XAG")) else "fx",
        currency=quote_ccy,
        timezone="America/New_York",
        day_start="17:00",
        calendar_id="FX_24_5",
        min_qty=float(preset["min_qty"]),
        qty_step=float(preset["qty_step"]),
        price_tick=float(preset["price_tick"]),
        contract_multiplier=1.0,
        leverage=float(preset["leverage"]),
        maintenance_margin_rate=float(preset["mmr"]),
        half_spread_abs=float(preset["half_spread_abs"]),
    )


class FXMetalRules(MarketRules):
    """FX & Precious-Metal standard K-line plugin (FX:XAUUSD, FX:XAGUSD, direct majors).

    Dukascopy / mid-price spread model: Buy at ``price + half_spread``, Sell at ``price - half_spread``.
    Enforces quote currency == account currency (no cross-currency FX conversion or overnight swap in v1).
    """

    market_name = "FX"
    strict_quote_currency = True

    def capital_model(self, spec: InstrumentSpec, *, shorting: str, leverage: float) -> str:
        return CapitalModel.MARGIN_WALLET

    def execution_price(
        self,
        spec: InstrumentSpec,
        side: int,
        base_price: float,
        qty: float,
        bar_idx: int,
        sym_idx: int,
        data: MarketData,
        *,
        is_maker: bool = False,
        cost_multiple: float = 1.0,
    ) -> tuple[float, float, float]:
        # Mid-price K-line: Buy pays +half_spread (+ slippage/impact), Sell receives -half_spread (- slippage/impact)
        abs_half = spec.half_spread_abs * cost_multiple if spec.half_spread_abs > 0.0 else 0.0
        bps_rate = (spec.half_spread_bps + spec.slippage_bps) * cost_multiple
        bps_half = base_price * (bps_rate / 10_000.0) if bps_rate > 0.0 else 0.0
        spread_shift = abs_half + bps_half
        notional = abs(qty) * spec.contract_multiplier * base_price
        impact_frac = 0.0
        if spec.impact_coeff > 0.0 and data.impact_adv is not None and cost_multiple > 0.0:
            adv = float(data.impact_adv[bar_idx, sym_idx])
            vol = float(data.impact_vol[bar_idx, sym_idx])
            if adv > 0.0 and vol > 0.0 and notional > 0.0:
                impact_frac = spec.impact_coeff * vol * math.sqrt(notional / adv) * cost_multiple
        impact_shift = base_price * impact_frac
        total_shift = spread_shift + impact_shift
        exec_px = (base_price + total_shift) if side == OrderSide.BUY else (base_price - total_shift)
        spread_cost = abs(qty) * spec.contract_multiplier * spread_shift
        impact_cost = notional * impact_frac
        return exec_px, spread_cost, impact_cost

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
        notional = abs(qty) * spec.contract_multiplier * exec_price
        if spec.commission_rate <= 0.0 and spec.commission_min <= 0.0:
            return 0.0, 0.0
        fee = max(spec.commission_min, notional * spec.commission_rate) * cost_multiple
        return fee, 0.0

    def maintenance_margin(self, engine: Any, prices: np.ndarray) -> float:
        total = 0.0
        specs = engine.data.specs
        for s in engine._active_pos_syms:
            pos = engine.positions[(s, PositionSide.NET)]
            if pos.qty == 0.0:
                continue
            px = float(prices[s])
            if not math.isfinite(px) or px <= 0.0:
                px = pos.last_valid_price
            spec = specs[s]
            total += abs(pos.qty) * spec.contract_multiplier * px * spec.maintenance_margin_rate
        return total

    def initial_margin(self, engine: Any, prices: np.ndarray) -> float:
        total = 0.0
        specs = engine.data.specs
        for s in engine._active_pos_syms:
            pos = engine.positions[(s, PositionSide.NET)]
            if pos.qty == 0.0:
                continue
            px = float(prices[s])
            if not math.isfinite(px) or px <= 0.0:
                px = pos.last_valid_price
            spec = specs[s]
            lev = max(spec.leverage, 1.0)
            total += abs(pos.qty) * spec.contract_multiplier * px / lev
        return total

# ── Plugin Registry ───────────────────────────────────────────────────────────

MARKET_RULES_REGISTRY: dict[str, type[MarketRules]] = {
    "CN": CNStockRules,
    "US": USStockRules,
    "HK": HKStockRules,
    "CRYPTO_SPOT": CryptoSpotRules,
    "CRYPTO_PERP": CryptoPerpRules,
    "FX": FXMetalRules,
}


def rules_for_market(market: str) -> MarketRules:
    """Instantiate the ``MarketRules`` plugin for ``market`` (raises ``ValueError`` if unknown)."""
    key = (market or "").strip().upper()
    cls = MARKET_RULES_REGISTRY.get(key)
    if cls is None:
        raise ValueError(f"Unsupported strategy market plugin: {market!r}; expected one of {sorted(MARKET_RULES_REGISTRY)}")
    return cls()
