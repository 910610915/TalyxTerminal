"""Strategy base class and order/rebalance helpers lazily exposed as `talyx_quant.Strategy`.

Kept separate from `talyx_quant.py` so importing `talyx_quant` in research/formula/notebook
environments never eagerly loads NautilusTrader until `q.Strategy` is accessed.
"""
from __future__ import annotations

if __package__:
    from .strategy_helpers import lifecycle, sizing
    from .strategy_helpers.lifecycle import LifecycleMixin
    from .strategy_helpers.liquidation import LiquidationMixin
    from .strategy_helpers.rebalance import (
        RebalanceMixin,
        _rebalance_to,
        _step_size,
        _StepOrders,
        _submit_trade,
        _unit_price_in_account_currency,
    )
    from .strategy_helpers.sizing import SizingMixin
else:
    from strategy_helpers import lifecycle, sizing
    from strategy_helpers.lifecycle import LifecycleMixin
    from strategy_helpers.liquidation import LiquidationMixin
    from strategy_helpers.rebalance import (
        RebalanceMixin,
        _rebalance_to,
        _step_size,
        _StepOrders,
        _submit_trade,
        _unit_price_in_account_currency,
    )
    from strategy_helpers.sizing import SizingMixin

__all__ = [
    "_StepOrders",
    "_rebalance_to",
    "_step_size",
    "_submit_trade",
    "_unit_price_in_account_currency",
    "build_strategy_class",
]


def build_strategy_class(qmod):
    """Build `TalyxStrategy` subclassing Nautilus `Strategy` on first access."""
    from nautilus_trader.model import StrategyId
    from nautilus_trader.trading import Strategy, StrategyConfig

    class TalyxStrategy(SizingMixin, RebalanceMixin, LiquidationMixin, LifecycleMixin, Strategy):
        """Base for strategies written in TALYX: the data settings supply `instrument_ids` and `bar_types`."""

        _qmod = qmod

        def __init__(self):
            super().__init__(StrategyConfig(strategy_id=StrategyId("TALYX-001")))
            lifecycle.init_strategy_state(self)

        def subscribe_bars(self, bar_type, *args, **kwargs):
            """Nautilus' own subscription, noting a bar type built from smaller bars so the run can say which periods it built."""
            text = str(bar_type)
            if "INTERNAL@" in text:
                built, source = text.split("@")[0], text.split("@")[1]
                self._qmod._built[self._qmod._period_name(built)] = self._qmod._period_name(source)
            return super().subscribe_bars(bar_type, *args, **kwargs)

        def warming_up(self):
            """Whether the run is still only warming its indicators up (before its `tradeFrom`): no order is placed, and the log says so once."""
            if self._qmod._trade_from is None or self.clock.timestamp_ns() // 1_000_000 >= self._qmod._trade_from:
                return False
            if not self._qmod._skipped:
                self._qmod._skipped.append(True)
                self._qmod.log("Skip: warm-up (orders are placed from the start of the period)", kind="Skip")
            return True

        def submit_order(self, order, *args, **kwargs):
            """Nautilus' own, except that nothing is placed while the run warms up."""
            if self.warming_up():
                return None
            return super().submit_order(order, *args, **kwargs)

        @property
        def order_factory(self):
            """Nautilus' order factory, with every limit and trigger price put on the price step the venue takes then (`on_step`)."""
            return _StepOrders(self, super().order_factory)

        def modify_order(self, client_order_id, quantity=None, price=None, trigger_price=None, *args, **kwargs):
            """Nautilus' own, with the new limit and trigger prices put on the price step the venue takes then (`on_step`)."""
            from nautilus_trader.model import OrderSide

            order = self.cache.order(client_order_id)
            buy, kind = order.side == OrderSide.BUY, str(order.order_type).rsplit(".", 1)[-1]
            return super().modify_order(
                client_order_id,
                quantity,
                self.on_step(order.instrument_id, price, buy, "limit"),
                self.on_step(order.instrument_id, trigger_price, buy, "touch" if kind.endswith("IF_TOUCHED") else "stop"),
                *args,
                **kwargs,
            )

        def on_step(self, instrument_id, price, buy, kind):
            """`price` (a number or Price; None stays None) on the price step the venue takes for this instrument now."""
            return sizing.on_step(self, instrument_id, price, buy, kind)

        @property
        def instrument_id(self):
            return self.instrument_ids[0]

        @property
        def bar_type(self):
            return self.bar_types[0]

        def reports(self, engine, frame):
            return {}

        def open_orders(self):
            """This strategy's orders that have not finished, those still on their way to the venue included (not the liquidation stop TALYX
            keeps for a leveraged perpetual)."""
            orders = self.cache.orders_inflight(strategy_id=self.strategy_id) + self.cache.orders_open(strategy_id=self.strategy_id)
            if getattr(getattr(self, "_ledger", None), "cn_open", False):
                # Expire only prior-session rebalance market orders. Never cancel user limits.
                now = self.clock.timestamp_ns()
                active = []
                for order in orders:
                    if (order.ts_init // 86_400_000_000_000 < now // 86_400_000_000_000
                            and "entry:rebalance" in (order.tags or [])
                            and getattr(order.order_type, "name", "") == "MARKET"):
                        if order.is_open:
                            self.cancel_order(order)
                    else:
                        active.append(order)
                orders = active
            return [order for order in orders if not any(str(tag) == "exit:liquidation" or str(tag).startswith("LIQUIDATION_") for tag in order.tags or [])]

        def __init_subclass__(cls, **kwargs):
            super().__init_subclass__(**kwargs)
            lifecycle.wrap_strategy_hooks(cls)

    return TalyxStrategy
