"""Strategy state initialization, callback wrapping, halted/delisted cleanup, and universe/calendar helpers."""
from __future__ import annotations

import functools

from . import import_native

_WRAPPED_HOOKS = (
    "on_bar",
    "on_data",
    "on_order_filled",
    "on_order_rejected",
    "on_order_denied",
    "on_order_canceled",
    "on_order_expired",
)
_ORDER_EVENT_HOOKS = (
    "on_order_filled",
    "on_order_rejected",
    "on_order_denied",
    "on_order_canceled",
    "on_order_expired",
)


def init_strategy_state(strategy):
    """Initialize all standard TALYX strategy runtime attributes."""
    strategy.instrument_ids = []
    strategy.bar_types = []
    strategy.failure = None
    strategy._universe_key = None
    strategy._universe_ids = ()
    strategy._staged_rebalance = None
    strategy._rebalance_inflight = set()
    strategy._rebalance_flushing = False
    strategy._deferred_events = []
    strategy._liquidation_orders = {}  # instrument id -> the liquidation stop this strategy keeps there
    strategy._inflight_cfd_liq = {}  # str(pos.id) -> ClientOrderId of in-flight/open CFD liquidation close order
    strategy._recent_bars = {}  # instrument id -> the last two bars seen: [(ts_event, high, low)]
    strategy._stops_checked = set()  # positions whose opening bar was checked against their stop
    strategy._halted = None  # the run's (prices, ids of the closes sent for halted names), bound when it runs
    strategy._halted_checked = None  # the moment halted names were last looked for
    strategy._halted_closing = {}  # instrument -> the order closing it at its next price
    strategy._delisted_checked = None  # the moment names whose prices stopped were last looked for
    strategy._delisted_closing = {}  # instrument -> the order selling what is held of it at its last close
    strategy._ledger = None  # the run's cost ledger, bound when it runs: its funding and borrow entries change the balance
    strategy._balances = {}  # (venue, currency) -> (when it was read, the account's total balance)
    strategy._balance_changed = -1  # the moment a fill, funding or borrow last changed a balance
    strategy._entries_seen = 0
    strategy._fills = 0
    strategy._liquidation_seen = None  # what the liquidation stops were last set from
    strategy._perpetual_ids = (None, [])
    strategy._cfd_ids = (None, [])
    strategy._crowded = False  # a venue holds more than one instrument
    strategy._price_steps = None  # the run's price steps (`strategy_costs.PriceSteps`), bound when it runs


def _wrap_hook(original, name):
    @functools.wraps(original)
    def wrapped(self, *args, **kw):
        if name in ("on_bar", "on_data") and self._defer_rebalance_event(name, args, kw):
            return None
        if name in _ORDER_EVENT_HOOKS and args:
            self._prune_inflight_cfd_liq(client_order_id=getattr(args[0], "client_order_id", None))
        if name == "on_order_filled":
            self._filled()
        result = original(self, *args, **kw)
        if name == "on_bar" and args:
            self._stop_in_entry_bar(args[0])
        if name in ("on_bar", "on_order_filled"):
            self._sync_liquidation()
            self._close_delisted()
            self._close_halted()
        return result

    return wrapped


def wrap_strategy_hooks(cls):
    """Wrap authored subclass callbacks with rebalance deferral, liquidation sync, and halted/delisted upkeep."""
    for name in _WRAPPED_HOOKS:
        original = cls.__dict__.get(name)
        if original is not None:
            setattr(cls, name, _wrap_hook(original, name))


def close_delisted(qmod, strategy):
    """Close held positions whose prices ended before peer instruments at their last close (`exit:delisted`)."""
    if strategy._halted is None:
        return
    now = strategy.clock.timestamp_ns()
    if now == strategy._delisted_checked:
        return
    strategy._delisted_checked = now
    from nautilus_trader.model import OrderSide

    prices = strategy._halted[0]
    for position in strategy.cache.positions_open():
        name = str(position.instrument_id)
        pending = strategy._delisted_closing.get(name)
        if not strategy._ended(name, now) or (pending is not None and not strategy.cache.order(pending).is_closed):
            continue
        if getattr(getattr(strategy, "_ledger", None), "cn_open", False):
            # A missing suffix cannot establish a delisting or a realizable price.
            strategy._ledger.stale_positions = getattr(strategy._ledger, "stale_positions", set())
            strategy._ledger.stale_positions.add(name)
            continue
        size = float(str(position.signed_qty))
        order = strategy.order_factory.market(
            position.instrument_id,
            OrderSide.SELL if size > 0 else OrderSide.BUY,
            strategy.cache.instrument(position.instrument_id).make_qty(abs(size)),
            reduce_only=True,
            tags=["exit:delisted"],
        )
        qmod._delisted_exits[str(order.client_order_id)] = int(prices.by[name]["times"][prices.ended(name)])
        strategy._delisted_closing[name] = order.client_order_id
        strategy.submit_order(order, position_id=position.id)


def close_halted(qmod, strategy):
    """Close held positions in halted names at their next available price (`exit:halted`) when configured."""
    if qmod._run_settings.get("halted") != "close" or strategy._halted is None:
        return
    now = strategy.clock.timestamp_ns()
    if now == strategy._halted_checked:
        return
    strategy._halted_checked = now
    from nautilus_trader.model import OrderSide

    prices, closing = strategy._halted
    for position in strategy.cache.positions_open():
        name = str(position.instrument_id)
        pending = strategy._halted_closing.get(name)
        if not prices.halted_at(name, now) or strategy._ended(name, now) or (pending is not None and not strategy.cache.order(pending).is_closed):
            continue
        size = float(str(position.signed_qty))
        order = strategy.order_factory.market(
            position.instrument_id,
            OrderSide.SELL if size > 0 else OrderSide.BUY,
            strategy.cache.instrument(position.instrument_id).make_qty(abs(size)),
            reduce_only=True,
            tags=["exit:halted"],
        )
        strategy._halted_closing[name] = order.client_order_id
        closing.add(str(order.client_order_id))
        strategy.submit_order(order, position_id=position.id)


class LifecycleMixin:
    """Default event hooks, halted/delisted cleanup, universe eligibility, and trading-day helpers."""

    def on_quote(self, quote):
        pass

    def on_order_filled(self, event):
        self._prune_inflight_cfd_liq(client_order_id=getattr(event, "client_order_id", None))
        self._filled()
        self._sync_liquidation()

    def on_order_rejected(self, event):
        self._prune_inflight_cfd_liq(client_order_id=getattr(event, "client_order_id", None))

    def on_order_denied(self, event):
        self._prune_inflight_cfd_liq(client_order_id=getattr(event, "client_order_id", None))

    def on_order_canceled(self, event):
        self._prune_inflight_cfd_liq(client_order_id=getattr(event, "client_order_id", None))

    def on_order_expired(self, event):
        self._prune_inflight_cfd_liq(client_order_id=getattr(event, "client_order_id", None))

    def on_data(self, data):
        if self._defer_rebalance_event("on_data", (data,), {}):
            return

    def on_bar(self, bar):
        """A strategy without its own `on_bar` (one that trades on library values) still has the run's upkeep after each bar: entry-bar
        stops, liquidation checks, delisted closes and halted closes."""
        if self._defer_rebalance_event("on_bar", (bar,), {}):
            return
        self._stop_in_entry_bar(bar)
        self._sync_liquidation()
        self._close_delisted()
        self._close_halted()

    def _ended(self, name, moment):
        """Whether `name`'s prices stopped before the run's (delisted, or the source has none after) and `moment` (ns) is past its last bar."""
        if self._halted is None:
            return False
        prices = self._halted[0]
        last = prices.ended(name)
        return last is not None and moment > int(prices.by[name]["known"][last])

    def _close_delisted(self):
        close_delisted(self._qmod, self)

    def _filled(self):
        self._fills += 1
        self._balance_changed = self.clock.timestamp_ns()

    def _close_halted(self):
        close_halted(self._qmod, self)

    def universe(self, at=None):
        """Members with prices at this UTC millisecond; explicit symbol lists retain every symbol."""
        qmod = self._qmod
        if qmod._index is None:
            return list(self.instrument_ids)
        index_data = import_native("index_data")
        moment = self.clock.timestamp_ns() // 1_000_000 if at is None else at
        key = id(qmod._index), moment
        if self._universe_key != key:
            self._universe_ids = tuple(item for item in self.instrument_ids if index_data.eligible(qmod._index, str(item), moment))
            self._universe_key = key
        return list(self._universe_ids)

    def trading_day(self, moment_ns=None, instrument_id=None):
        """Exchange-local trading day (`datetime.date`) for `instrument_id` at `moment_ns` (defaults to current simulation clock)."""
        ts = self.clock.timestamp_ns() if moment_ns is None else int(moment_ns)
        key = str(instrument_id) if instrument_id is not None else (str(self.instrument_ids[0]) if self.instrument_ids else "")
        tz, day_start = self._qmod._instrument_calendars.get(key, ("UTC", "00:00"))
        if tz == "UTC" and key:
            inst = self.cache.instrument(instrument_id) if instrument_id is not None else None
            info = getattr(inst, "info", None) or {}
            if isinstance(info, dict):
                tz = info.get("timezone") or tz
                day_start = info.get("dayStart") or day_start
        return self._qmod.trading_day(ts, timezone=tz, day_start=day_start)

    def is_tradable(self, instrument_id, at=None):
        """False before the name's first bar, after its last one when its prices stop before the run's, and for disclosed missing-price intervals."""
        if self.last_close(instrument_id) is None:
            return False
        if self._ended(str(instrument_id), self.clock.timestamp_ns() if at is None else int(at) * 1_000_000):
            return False
        if self._qmod._index is None:
            return True
        index_data = import_native("index_data")
        moment = self.clock.timestamp_ns() // 1_000_000 if at is None else at
        return index_data.can_trade(self._qmod._index, str(instrument_id), moment)
