"""Causal order matching on OHLC paths. Interpolate *time*, never interchangeable price bases."""
from __future__ import annotations

import math

from .rules import round_to_tick
from .types import OrderStatus, OrderType, TimeInForce, TriggerBasis


def _buffer(engine, prices):
    return engine.portfolio_equity_at(prices) - engine.portfolio_maintenance_margin(prices)


def check_margin(engine, bar, valuation, execution, phase, *, previous=None, previous_raw=None):
    """At a gap trade at the available price. On a segment solve the affine first crossing.

    On staggered multi-market calendars, if liquidation triggers while some held symbols are
    closed (``not data.valid[bar, s]``), immediately liquidate all currently open held symbols
    and queue closed symbols in ``engine.pending_liquidation_syms`` to liquidate at their next open.
    """
    if not engine.has_positions:
        return False
    if not engine._liquidation_possible:
        equity = engine.portfolio_equity_at(execution)
        if equity <= 0:
            engine._trigger_bankruptcy(bar, equity, phase=phase)
            return True
        return False
    end = _buffer(engine, valuation)
    if end > 0:
        return False
    alpha = 1.0
    if previous is not None:
        start = _buffer(engine, previous)
        alpha = start / (start - end) if start > 0 else 0.0
    open_prices = {}
    deferred_syms = []
    for s in engine._active_pos_syms:
        pos = engine._net_positions[s]
        if not engine.data.valid[bar, s]:
            deferred_syms.append(s)
            continue
        price = float(execution[s])
        if previous_raw is not None:
            before = float(previous_raw[s])
            level = before + alpha * (price - before)
            tick = engine.rules_for(s).tick_size(engine.data.specs[s], level, engine._day_iso(int(engine.data.session_ids[bar, s])))
            price = min(max(before, price), max(min(before, price), round_to_tick(
                level, tick, mode="ceil" if pos.qty > 0 else "floor")))
        open_prices[s] = price
    if len(open_prices) > 1 and previous is not None:
        engine.assumptions["jointExtremes"] += 1
    engine.liquidate_all_positions(bar, open_prices, phase=phase, deferred_syms=deferred_syms)
    return True


def _crossing(engine, order, bar, start, end):
    """Fraction of a monotone segment at which the trigger or executable limit is first reached."""
    side = order.side
    if order.order_type == OrderType.LIMIT:
        s = order.symbol_idx
        spec = engine.data.specs[s]
        rules = engine.rules_for(s)
        tick = rules.tick_size(spec, start, engine._day_iso(int(engine.data.session_ids[bar, s])))
        limit = order.limit_price - side * spec.limit_through_ticks * tick

        def quote(price):
            return rules.execution_price(
                spec, side, price, order.remaining_qty, bar, s, engine.data, is_maker=True,
                cost_multiple=engine.config.cost_multiple)[0]

        first, last = quote(start), quote(end)
        direction = -side
    else:
        limit = order.trigger_price
        first, last = start, end
        direction = -side if order.order_type == OrderType.TAKE_PROFIT else side
    if direction * (first - limit) >= -1e-12:
        return 0.0
    if direction * (last - limit) < 0:
        return None
    return (limit - first) / (last - first)


def _basis(data, bar, basis):
    if basis == TriggerBasis.LAST:
        arrays = data.raw_open, data.raw_low, data.raw_high, data.raw_close
    elif basis == TriggerBasis.MARK:
        arrays = data.mark_open, data.mark_low, data.mark_high, data.mark_close
    elif basis == TriggerBasis.INDEX:
        arrays = data.index_open, data.index_low, data.index_high, data.index_close
    else:
        raise ValueError(f"Unsupported price basis {basis}")
    if any(arr is None for arr in arrays):
        raise ValueError(f"Missing reference prices for basis {basis}")
    return tuple(arr[bar] for arr in arrays)


def _match(engine, order, bar, price, phase):
    if order.order_type == OrderType.STOP_LIMIT:
        order.order_type = OrderType.LIMIT
        order.status = OrderStatus.TRIGGERED
        order.converted_from_stop_limit = True
        return True
    return engine._try_fill_order(
        order, bar, price, phase=phase, keep_open_on_block=True,
        is_maker=order.order_type in (OrderType.LIMIT, OrderType.TAKE_PROFIT))


def _trigger_basis(order):
    return TriggerBasis.LAST if order.order_type == OrderType.LIMIT else order.trigger_basis


def opening_orders(engine, bar):
    data = engine.data
    for order in sorted(engine.open_orders, key=lambda o: (not o.reduce_only, o.order_id)):
        s = order.symbol_idx
        if (order not in engine.open_orders or not engine.eligible(order, bar)
                or not data.valid[bar, s] or data.specs[s].volume_cap_pct):
            continue
        while True:
            price = float(_basis(data, bar, _trigger_basis(order))[0][s])
            if _crossing(engine, order, bar, price, price) is None:
                break
            convert = order.order_type == OrderType.STOP_LIMIT
            _match(engine, order, bar, float(data.raw_open[bar, s]), 1)
            if not convert:
                break


def queued_orders(engine, bar, phase):
    data = engine.data
    batch = engine._queued_open_orders if phase == 1 else engine._queued_close_orders
    if phase == 3 and engine._volume_caps:
        batch = batch + [o for o in engine._queued_open_orders if data.specs[o.symbol_idx].volume_cap_pct]
    if not batch:
        return
    prices = data.raw_open[bar] if phase == 1 else data.raw_close[bar]
    for order in sorted(batch, key=lambda o: (engine._net_positions[o.symbol_idx].qty * o.side >= 0, o.order_id)):
        s = order.symbol_idx
        if order.status != OrderStatus.OPEN or not engine.eligible(order, bar):
            continue
        if phase == 1 and data.specs[s].volume_cap_pct:
            continue
        if not data.valid[bar, s]:
            continue
        engine._try_fill_order(order, bar, float(prices[s]), phase=phase)


def intraday(engine, bar):
    """Re-evaluate a live book after every event, including conversion and new attached orders.

    Without timestamps the first leg is adverse for each held position. Other reference
    paths traverse the same fractions of their own ranges. Newly attached orders only
    see the remaining path. The aggregate-volume model reports fills at bar end.
    """
    data = engine.data
    active = set(engine._active_pos_syms)
    orders = [o for o in engine.open_orders if engine.eligible(o, bar) and data.valid[bar, o.symbol_idx]]
    active.update(o.symbol_idx for o in orders)
    if not active:
        return
    if not orders and not engine._liquidation_possible and engine.cash >= 0:
        for s in active:
            if data.valid[bar, s]:
                pos = engine._net_positions[s]
                engine._update_excursion_at_price(pos, float(data.raw_low[bar, s]))
                engine._update_excursion_at_price(pos, float(data.raw_high[bar, s]))
        return

    last = TriggerBasis.LAST
    mark_syms = {s for s in active if engine._use_mark_by_sym[s]}
    directions = {s: engine._net_positions[s].qty for s in active}
    for order in orders:
        s = order.symbol_idx
        if not directions[s]:
            directions[s] = order.side if order.order_type == OrderType.LIMIT else -order.side
    paths = {}

    def path(basis):
        if basis not in paths:
            rows = _basis(data, bar, basis)
            raw_rows = _basis(data, bar, last) if basis != last else rows
            values = {}
            for s in active:
                if not data.valid[bar, s]:
                    values[s] = (engine._net_positions[s].last_valid_price,) * 4
                    continue
                use_rows = rows if (basis == last or engine.rules_by_sym[s].supports_funding) else raw_rows
                op, lo, hi, cl = (float(row[s]) for row in use_rows)
                if not all(math.isfinite(x) and x > 0 for x in (op, lo, hi, cl)):
                    raise ValueError(f"{data.specs[s].symbol}: invalid reference prices")
                values[s] = (op, hi, lo, cl) if directions[s] < 0 else (op, lo, hi, cl)
            paths[basis] = values
        return paths[basis]

    def at(basis, leg, progress):
        return {s: v[leg] + progress * (v[leg + 1] - v[leg]) for s, v in path(basis).items()}

    def margin_at(leg, progress, raw_vals):
        if not mark_syms:
            return raw_vals
        m_vals = at(TriggerBasis.MARK, leg, progress)
        return {s: (m_vals[s] if s in mark_syms else raw_vals[s]) for s in active}

    raw = at(last, 0, 0.0)
    marks = margin_at(0, 0.0, raw)
    for leg in range(3):
        progress = 0.0
        blocked = set()
        while not engine.bankrupt:
            hits = []
            for order in engine.open_orders:
                s = order.symbol_idx
                if (s not in active or order.order_id in blocked or order.filled_bar == bar
                        or not engine.eligible(order, bar) or not data.valid[bar, s]):
                    continue
                values = path(_trigger_basis(order))[s]
                start = values[leg] + progress * (values[leg + 1] - values[leg])
                delta = _crossing(engine, order, bar, start, values[leg + 1])
                if delta is not None:
                    hits.append((delta, not order.reduce_only, order.order_id, order))
            hit = min(hits) if hits else None
            progress += (hit[0] if hit else 1) * (1 - progress)
            next_raw = at(last, leg, progress)
            next_marks = margin_at(leg, progress, next_raw)
            engine._event_prices = next_raw
            if check_margin(engine, bar, next_marks, next_raw, 2, previous=marks, previous_raw=raw):
                return
            raw, marks = next_raw, next_marks
            for s in engine._active_pos_syms:
                engine._update_excursion_at_price(engine._net_positions[s], raw[s])
            if hit is None:
                break
            order = hit[-1]
            s = order.symbol_idx
            if order.order_type == OrderType.STOP_MARKET:
                for other in engine.open_orders:
                    if (other.symbol_idx != s or other.order_type != OrderType.TAKE_PROFIT
                            or not engine.eligible(other, bar)):
                        continue
                    prices = path(_trigger_basis(other))[s]
                    if any(_crossing(engine, other, bar, x, x) is not None for x in prices[leg + 1:]):
                        engine.assumptions["stopFirst"] += 1
                        break
            if not _match(engine, order, bar, raw[s], 2):
                blocked.add(order.order_id)
        if not engine.has_positions and not engine.open_orders:
            break
    for order in list(engine.open_orders):
        if order.tif == TimeInForce.IOC and engine.eligible(order, bar) and data.valid[bar, order.symbol_idx]:
            engine.expire_order(order, reason="ioc_expired")
