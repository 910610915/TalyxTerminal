"""Limit and stop prices go onto the price step the venue takes: a price worked out from bars (`make_price` only rounds to the decimal places)
was refused whenever it fell between steps, as on Hong Kong's 0.05 and 0.2 or any adjusted stock history. A buy limit, a sell stop and a buy
take-profit go to the step at or below, the others to the step at or above, which is what the unrounded price does on an exchange that
trades only on its steps. Not part of the daily suite: set TALYX_NATIVE_SMOKE=1."""
from __future__ import annotations

import os
from decimal import Decimal

import pytest

from tests.fixtures.strategy import bars as B
from tests.fixtures.strategy import engine as E
from tests.native.test_quant_stock_sessions import run_stocks, stock

pytestmark = pytest.mark.skipif(not os.environ.get("TALYX_NATIVE_SMOKE"), reason="Set TALYX_NATIVE_SMOKE=1 to run native engines")

CODE = '''
import talyx_quant as q
from nautilus_trader.model import OrderSide, Quantity


class LimitThenStop(q.Strategy):
    def __init__(self):
        super().__init__()
        self.sent = False

    def on_start(self):
        self.instrument = self.cache.instrument(self.instrument_id)
        self.subscribe_bars(self.bar_type)

    def on_bar(self, bar):
        if not self.sent:
            self.sent = True
            self.submit_order(self.order_factory.limit(self.instrument_id, OrderSide.BUY, Quantity.from_str(SIZE), self.instrument.make_price(LIMIT)))

    def on_order_filled(self, event):
        if self.position_size(self.instrument_id) and not self.open_orders():
            self.submit_order(self.order_factory.stop_market(self.instrument_id, OrderSide.SELL, Quantity.from_str(SIZE), self.instrument.make_price(STOP),
                                                             reduce_only=True))
'''


def code(size, limit, stop):
    return CODE.replace("SIZE", repr(size)).replace("LIMIT", repr(limit)).replace("STOP", repr(stop))


def on_steps(orders, step):
    return all((Decimal(str(value)) / Decimal(step)) % 1 == 0 for value in orders)


@pytest.mark.parametrize(("step", "scale", "limit", "stop"), [
    ("0.05", "1", "84.0000", "82.5000"),  # Hong Kong, 20 to 100 HKD
    ("0.01", "0.97", "84.0214", "82.5179"),  # a US stock before a dividend: its adjusted tick is 0.0097
])
def test_a_stock_limit_and_stop_go_onto_the_session_step(tmp_path, step, scale, limit, stop):
    item = stock("STEP", 0, 6, step="0.0500" if step == "0.05" else "0.0100", precision=4)
    tick = format(Decimal(step) * Decimal(scale), "f")
    # An order reaches the venue after the next bar: the limit fills on the third bar, the stop works from the fifth.
    days = [("85.0067", "85.4832", "84.5013", "85.0021")] * 2 + [("85.0021", "85.4832", "83.9013", "84.5521"), ("84.5521", "84.8013", "83.5013", "84.0021")] \
        + [("84.0021", "84.3013", "82.0431", "82.3625")] * 2
    for row, ohlc in zip(item["stock"]["sessions"], days, strict=True):
        row.update(rawOHLC=list(ohlc), adjustedOHLC=list(ohlc), priceIncrement=tick, rawPriceIncrement=step,
                   priceMap={"scale": scale, "offset": "0", "maxError": "0.00005"})
    orders = run_stocks(tmp_path, [item], code("10", 84.03, 82.52)).set_index("type")
    assert list(orders["status"]) == ["FILLED", "FILLED"], orders[["status"]].to_string()
    assert orders.loc["LIMIT", "price"] == limit and orders.loc["STOP_MARKET", "trigger_price"] == stop
    assert on_steps([limit, stop], tick)


def test_a_perpetual_limit_and_stop_go_onto_its_increment(tmp_path):
    perpetual = {**E.PERP, "priceIncrement": "0.5"}
    rows = [(100, 101, 99, 100), (100, 100.5, 98.5, 99), (99, 99.5, 98.5, 99), (99, 99.5, 96, 96.5), (96.5, 97, 95, 96), (96, 97, 95, 96)]
    E.prepare(tmp_path, code("0.1", 99.3, 97.2), frame=B.hand_bars(rows), instruments=[perpetual], funding=False)
    E.completed(tmp_path)
    orders = E.orders_table(tmp_path).set_index("type")
    assert list(orders["status"]) == ["Filled", "Filled"], orders[["status", "reason"]].to_string()
    assert orders.loc["Limit", "price"] == 99.0 and orders.loc["Stop market", "trigger"] == 97.0
