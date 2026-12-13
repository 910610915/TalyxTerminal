"""Order stepping (`_StepOrders`), target-weight rebalancing, and staged D+1 rebalance collaborators."""
from __future__ import annotations

from decimal import Decimal


class _StepOrders:
    """A strategy's order factory that puts each limit and trigger price on the price step the venue takes (`Strategy.on_step`): code and
    presets work out prices from bars (`make_price` only rounds to the decimal places), and a price off the step is refused by the venue.
    Everything else is Nautilus' factory as it is."""

    def __init__(self, strategy, native):
        self._strategy, self._native = strategy, native

    def __getattr__(self, name):
        return getattr(self._native, name)

    def _put(self, instrument_id, side, price, kind):
        from nautilus_trader.model import OrderSide

        return self._strategy.on_step(instrument_id, price, side == OrderSide.BUY, kind)

    def limit(self, instrument_id, order_side, quantity, price, *args, **kwargs):
        return self._native.limit(instrument_id, order_side, quantity, self._put(instrument_id, order_side, price, "limit"), *args, **kwargs)

    def stop_market(self, instrument_id, order_side, quantity, trigger_price, *args, **kwargs):
        return self._native.stop_market(instrument_id, order_side, quantity, self._put(instrument_id, order_side, trigger_price, "stop"), *args, **kwargs)

    def stop_limit(self, instrument_id, order_side, quantity, price, trigger_price, *args, **kwargs):
        return self._native.stop_limit(
            instrument_id,
            order_side,
            quantity,
            self._put(instrument_id, order_side, price, "limit"),
            self._put(instrument_id, order_side, trigger_price, "stop"),
            *args,
            **kwargs,
        )

    def market_if_touched(self, instrument_id, order_side, quantity, trigger_price, *args, **kwargs):
        return self._native.market_if_touched(instrument_id, order_side, quantity, self._put(instrument_id, order_side, trigger_price, "touch"), *args, **kwargs)

    def limit_if_touched(self, instrument_id, order_side, quantity, price, trigger_price, *args, **kwargs):
        return self._native.limit_if_touched(
            instrument_id,
            order_side,
            quantity,
            self._put(instrument_id, order_side, price, "limit"),
            self._put(instrument_id, order_side, trigger_price, "touch"),
            *args,
            **kwargs,
        )

    def bracket(self, instrument_id, order_side, quantity, *args, **kwargs):
        """The entry on the entry's side; the take-profit and the stop-loss on the other side."""
        from nautilus_trader.model import OrderSide, OrderType

        exit_side = OrderSide.SELL if order_side == OrderSide.BUY else OrderSide.BUY
        entry = str(kwargs.get("entry_order_type", OrderType.MARKET)).rsplit(".", 1)[-1]
        for key, side, kind in (
            ("entry_price", order_side, "limit"),
            ("entry_trigger_price", order_side, "touch" if entry.endswith("IF_TOUCHED") else "stop"),
            ("tp_price", exit_side, "limit"),
            ("tp_trigger_price", exit_side, "touch"),
            ("sl_trigger_price", exit_side, "stop"),
        ):
            if kwargs.get(key) is not None:
                kwargs[key] = self._put(instrument_id, side, kwargs[key], kind)
        return self._native.bracket(instrument_id, order_side, quantity, *args, **kwargs)


def _step_size(instrument):
    increment = getattr(instrument, "size_increment", None)
    if increment is None:
        return 0.0
    return float(increment.as_double() if hasattr(increment, "as_double") else increment)


def _submit_hedge_trade(qmod, strategy, instrument_id, instrument, scale, step, change, tags, *, reduce_only=False):
    from nautilus_trader.model import OrderSide

    positions = [(position, float(str(position.signed_qty))) for position in strategy.cache.positions_open(instrument_id=instrument_id)]
    target = sum(size for _, size in positions) + change
    orders = []

    def send(size, position=None, reduce=False):
        held = float(str(position.signed_qty)) if reduce and position is not None else 0.0
        quantity = qmod._order_quantity(instrument, size, held, share_scale=scale)
        if quantity is None:
            return 0.0
        order = strategy.order_factory.market(instrument_id, OrderSide.BUY if size > 0 else OrderSide.SELL, quantity, reduce_only=reduce, tags=tags)
        strategy.submit_order(order, **({"position_id": position.id} if position is not None else {}))
        orders.append(order)
        qty_value = quantity.as_double() if hasattr(quantity, "as_double") else float(quantity)
        return qty_value * (1 if size > 0 else -1)

    kept = []
    for position, size in positions:
        if abs(target) < step or (size > 0) != (target > 0):
            send(-size, position, reduce=True)
        else:
            kept.append([position, size])
    rest = target - sum(size for _, size in kept)
    for item in kept:
        if abs(rest) < step or (rest > 0) == (target > 0):
            break
        part = -min(abs(item[1]), abs(rest)) if item[1] > 0 else min(abs(item[1]), abs(rest))
        rest -= send(part, item[0], reduce=True)
    if abs(rest) >= step and abs(target) >= step and not reduce_only:
        send(rest, kept[0][0] if kept else None)
    return orders


def _submit_trade(qmod, strategy, instrument_id, change, tags, *, reduce_only=False):
    from nautilus_trader.model import OrderSide

    instrument = strategy.cache.instrument(instrument_id)
    scale = strategy._scale_of(instrument) if hasattr(strategy, "_scale_of") else Decimal(1)
    step = _step_size(instrument)
    if (qmod._run_settings.get("exchange") or {}).get("positionMode") != "hedge":
        quantity = qmod._order_quantity(instrument, change, strategy.position_size(instrument_id), share_scale=scale)
        if quantity is None:
            return []
        order = strategy.order_factory.market(instrument_id, OrderSide.BUY if change > 0 else OrderSide.SELL, quantity, reduce_only=reduce_only, tags=tags)
        strategy.submit_order(order)
        return [order]
    return _submit_hedge_trade(qmod, strategy, instrument_id, instrument, scale, step, change, tags, reduce_only=reduce_only)


def _unit_price_in_account_currency(strategy, instrument_id, close):
    if hasattr(strategy, "price_in_account_currency"):
        return strategy.price_in_account_currency(instrument_id, close)
    return float(close)


def _rebalance_to(qmod, strategy, weights, *, tag="rebalance"):
    if hasattr(strategy, "warming_up") and strategy.warming_up():
        return []
    equity = strategy.equity()
    if qmod._strategy is not None:
        qmod._rebalances.append({"t": qmod._now_ms(), "targets": {str(key): float(weight) for key, weight in weights.items()}})
    reducing, increasing = [], []
    for key, weight in weights.items():
        instrument_id = next((item for item in strategy.instrument_ids if str(item) == str(key)), None)
        if instrument_id is None:
            raise ValueError(f"{key} is not one of this strategy's instruments.")
        close = strategy.last_close(instrument_id)
        if close is None or close <= 0:
            continue
        unit_price = _unit_price_in_account_currency(strategy, instrument_id, close)
        if unit_price is None or unit_price <= 0:
            continue
        held = strategy.position_size(instrument_id)
        change = float(weight) * equity / unit_price - held
        step = _step_size(strategy.cache.instrument(instrument_id))
        if step > 0 and abs(change) < step:
            continue
        if held != 0 and (change > 0) != (held > 0):
            if abs(change) - abs(held) >= step and abs(change) > abs(held):
                # Flipping side: close existing exposure in the reducing stage, open the opposite side in the increasing stage.
                reducing.append((instrument_id, -held, True))
                increasing.append((instrument_id, change + held, False))
            else:
                reducing.append((instrument_id, change, True))
        else:
            increasing.append((instrument_id, change, False))
    orders = []
    tags = ["entry:" + str(tag)]
    trade_fn = (
        strategy._trade
        if hasattr(strategy, "_trade")
        else lambda iid, chg, tgs, *, reduce_only=False: _submit_trade(qmod, strategy, iid, chg, tgs, reduce_only=reduce_only)
    )
    if increasing and (reducing or getattr(getattr(strategy, "_ledger", None), "cn_open", False)) and hasattr(strategy, "_stage_rebalance"):
        for instrument_id, change, reduce_only in reducing:
            orders.extend(trade_fn(instrument_id, change, tags, reduce_only=reduce_only))
        strategy._stage_rebalance(increasing, tags, strategy.clock.timestamp_ns())
        return orders
    for instrument_id, change, reduce_only in (*reducing, *increasing):
        orders.extend(trade_fn(instrument_id, change, tags, reduce_only=reduce_only))
    return orders


def _cash_venue_scales(qmod, strategy, increasing, prior=None):
    by_venue = {}
    for idx, (instrument_id, change, _reduce_only) in enumerate(increasing):
        if change <= 0:
            continue
        instrument = strategy.cache.instrument(instrument_id)
        account = strategy.cache.account_for_venue(instrument.id.venue)
        if not str(account.account_type).endswith("CASH"):
            continue
        close = prior.get(instrument_id) if prior is not None else strategy.last_close(instrument_id)
        if close is None or close <= 0:
            continue
        currency = getattr(instrument, "settlement_currency", None) or instrument.quote_currency
        by_venue.setdefault((instrument.id.venue, currency), []).append((idx, instrument, close, change))
    scales = {}
    costs = qmod._run_settings.get("costs") or {}
    fee_pct = costs.get("feePct")
    comm_bps = costs.get("commissionBps")
    fee_rate = float(fee_pct) / 100.0 if fee_pct is not None else (float(comm_bps) / 1e4 if comm_bps is not None else 0.001)
    for (venue, currency), items in by_venue.items():
        account = strategy.cache.account_for_venue(venue)
        free = float(account.balance_free(currency).as_double())
        needed = sum(change * close * (1.0 + max(fee_rate, 0.001) + 0.002) for _, _, close, change in items)
        if needed > free and needed > 0 and (prior is not None or free > 0):
            ratio = max(0, free) / needed
            for idx, *_ in items:
                scales[idx] = ratio
    return scales


def flush_staged_increasing(qmod, strategy):
    """Submit staged D+1 increasing rebalance orders scaled to available cash free balance."""
    staged = strategy._staged_rebalance
    if staged is None:
        return
    strategy._staged_rebalance = None
    strategy._rebalance_flushing = True
    origin_ns = staged["submitted_at"]
    bar_ts = staged["bar_ts"] if staged["bar_ts"] is not None else strategy.clock.timestamp_ns()
    scales = _cash_venue_scales(qmod, strategy, staged["increasing"], staged.get("prior"))
    for idx, (instrument_id, change, _reduce_only) in enumerate(staged["increasing"]):
        adjusted = change * scales.get(idx, 1.0)
        for order in strategy._trade(instrument_id, adjusted, staged["tags"], reduce_only=False):
            cid = str(order.client_order_id)
            qmod._rebalance_continuations[cid] = (origin_ns, bar_ts)
            qmod._rebalance_origins[cid] = origin_ns
            strategy._rebalance_inflight.add(cid)


def resume_deferred_events(qmod, strategy):
    """Clear staged continuation tracking and replay events deferred during D+1 settlement."""
    strategy._rebalance_flushing = False
    for cid in strategy._rebalance_inflight:
        qmod._rebalance_continuations.pop(cid, None)
    strategy._rebalance_inflight.clear()
    events = list(strategy._deferred_events)
    strategy._deferred_events.clear()
    for kind, args, kw in events:
        getattr(strategy, kind)(*args, **kw)


class RebalanceMixin:
    """Target-weight sizing, position closing, and staged D+1 rebalance continuation methods."""

    def close(self, instrument_id=None, reason="signal"):
        """Close the position in one instrument (all when left out); `reason` is the exit shown with each trade (stop, trail, signal ...)."""
        tags = ["exit:" + str(reason)]
        for item in [instrument_id] if instrument_id is not None else self.instrument_ids:
            if self.cache.positions_open(instrument_id=item):
                self.close_all_positions(item, tags=tags)

    def order_target_weight(self, instrument_id, weight, reason="rebalance"):
        """Trade one instrument to `weight` of the account's equity (negative is short) with a market order; returns the order or None."""
        close = self.last_close(instrument_id)
        if close is None or close <= 0 or self.warming_up():
            return None
        unit_price = self.price_in_account_currency(instrument_id, close)
        if unit_price is None or unit_price <= 0:
            return None
        instrument = self.cache.instrument(instrument_id)
        change = float(weight) * self.equity() / unit_price - self.position_size(instrument_id)
        if abs(change) < float(instrument.size_increment) / 2:
            return None
        orders = self._trade(instrument_id, change, ["entry:" + str(reason)])
        return orders[-1] if orders else None

    def _trade(self, instrument_id, change, tags, *, reduce_only=False):
        """Market orders that change what is held of one instrument by `change` (base units)."""
        return _submit_trade(self._qmod, self, instrument_id, change, tags, reduce_only=reduce_only)

    def _stage_rebalance(self, increasing, tags, submitted_at):
        """Stage increasing rebalance legs until D+1 bars run TradingConditions::observe and reducing sells credit cash/margin."""
        self._staged_rebalance = {
            "increasing": list(increasing),
            "prior": ({iid: self.last_close(iid) for iid, _, _ in increasing}
                      if getattr(getattr(self, "_ledger", None), "cn_open", False) else None),
            "tags": list(tags),
            "submitted_at": int(submitted_at),
            "bar_ts": None,
        }

    def _defer_rebalance_event(self, kind, args, kw):
        staged = self._staged_rebalance
        if staged is None and not self._rebalance_flushing:
            return False
        now = self.clock.timestamp_ns()
        if staged is not None and now <= staged["submitted_at"]:
            return False
        self._deferred_events.append((kind, args, kw))
        if staged is not None and staged["bar_ts"] is None:
            staged["bar_ts"] = now
            self._schedule_rebalance_timers(now)
        return True

    def _schedule_rebalance_timers(self, now):
        timers = self.clock.timer_names()
        open_name = f"talyx-rebalance-open-{now}"
        if open_name not in timers:
            self.clock.set_time_alert_ns(open_name, now, callback=self._flush_staged_increasing, allow_past=True)
        settle_name = f"talyx-rebalance-settle-{now + 1}"
        if settle_name not in timers:
            self.clock.set_time_alert_ns(settle_name, now + 1, callback=lambda _event: None, allow_past=False)
        resume_name = f"talyx-rebalance-resume-{now + 2}"
        if resume_name not in timers:
            self.clock.set_time_alert_ns(resume_name, now + 2, callback=self._resume_deferred_events, allow_past=False)

    def _flush_staged_increasing(self, _event=None):
        flush_staged_increasing(self._qmod, self)

    def _resume_deferred_events(self, _event=None):
        resume_deferred_events(self._qmod, self)

    def rebalance_to(self, weights, *, tag="rebalance"):
        """Trade to target weights of the account's equity, `{instrument id: weight}` (negative is short; instruments left out are not touched)."""
        return _rebalance_to(self._qmod, self, weights, tag=tag)
