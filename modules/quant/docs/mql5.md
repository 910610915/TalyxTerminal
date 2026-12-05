# Rewriting an MQL5 Expert Advisor (.mq5) for Quant

Quant backtests MT5 broker CFD symbols (`mt5:<server>:<symbol>`) on real Bid/Ask quote ticks by default (or `executionMode: "m1"` for 1-minute OHLC with spread).

> Compiled `.ex5` binaries are not supported: only readable `.mq5` / `.mqh` source files can be rewritten into a `q.Strategy`.

## Run settings for MT5 CFD parity

Match the MT5 Strategy Tester parameters in `run` when creating or updating the strategy:

- `run.capital`: initial deposit (e.g. `10000`)
- `run.currency`: account deposit currency (`"USD"`, `"EUR"`, etc.)
- `run.exchange.leverage`: account leverage (e.g. `100`, `500`)
- `run.exchange.positionMode`: `"hedge"` (MT5 hedging account) or `"oneway"` (MT5 netting account)
- `run.costs.commissionPerLot`: per-lot commission in account currency (default `0`; no stock half-spread, impact, or borrow is added on CFD)
- `run.executionMode`: `"ticks"` (default, real Bid/Ask quote ticks) or `"m1"` (fast 1-minute OHLC with M1 `spread`)

Overnight swaps are calculated automatically at server midnight using the broker's `swap_mode` and `swap_rollover3days` (3× rollover night; `$0` for intraday round-trips) and reported in `read_run` under `costs.swap`.

## MQL5 -> `q.Strategy` mapping

| MQL5 | Quant (`q.Strategy`) |
| --- | --- |
| `input` parameters | `q.param(...)` / `q.choice(...)` in `__init__` |
| `OnInit()` | `on_start(self)`: `self.subscribe_bars(self.bar_type)` and/or `self.subscribe_quotes(self.instrument_id)` |
| `OnTick()` | `on_quote(self, tick)` (or `on_bar(self, bar)` for bar-open/close EAs) |
| `SymbolInfoDouble(_Symbol, SYMBOL_BID / ASK)` | `self.last_bid()` / `self.last_ask()` or `self.last_quote()` |
| `AccountInfoString(ACCOUNT_CURRENCY)` | `self.account_currency()` |
| `AccountInfoDouble(ACCOUNT_BALANCE)` | `self.balance()` |
| `AccountInfoDouble(ACCOUNT_EQUITY)` | `self.equity()` |
| `AccountInfoDouble(ACCOUNT_MARGIN)` | `self.margin_used()` |
| `AccountInfoDouble(ACCOUNT_MARGIN_FREE)` | `self.margin_free()` |
| `OrderCalcMargin(...)` | `self.margin_per_lot(self.instrument_id, price, side="buy")` |
| `SYMBOL_TRADE_CONTRACT_SIZE` | `self.contract_size()` |
| `SYMBOL_POINT` | `self.point()` |
| `SYMBOL_VOLUME_MIN / STEP / MAX` | `self.volume_min()` / `self.volume_step()` / `self.volume_max()` |
| Lot normalization -> order quantity | `qty = self.lots_to_qty(lots)` (returns Nautilus `Quantity` in base units = `round_lots * contract_size`, or `None` if `< volume_min`) |
| Position lots | `self.qty_to_lots(self.position_size(self.instrument_id))` |

## Execution rules

- **Bid/Ask sides**: Buy market orders fill at Ask; Sell market orders fill at Bid. Stop-loss and take-profit trigger on the corresponding closing side (`TriggerType.BID_ASK`: long exits check Bid; short exits check Ask).
- **Bar-open EAs** (like MT5's `Moving Average` example checking `iVolume(..., 0) > 1`): decide on each closed bar in `on_bar(bar)` (which arrives at bar close alongside the opening tick of the next bar) and submit market orders immediately — they fill at the current Ask/Bid quote.
- **Hedging vs netting**: In `"hedge"` mode, close an existing position explicitly with `self.close(self.instrument_id, reason="...")` before opening the opposite side. In `"oneway"` mode, submitting the opposite side nets or reverses.
- **Lot sizing**: Never pass raw MT5 lots directly to `instrument.make_qty(...)` — Nautilus `Cfd` quantities are in base units (`lots * contract_size`). Always convert with `self.lots_to_qty(lots)` and read back with `self.qty_to_lots(...)`.

## Minimal example (Moving Average EA style)

```python
from collections import deque

import talyx_quant as q
from nautilus_trader.model import OrderSide


class MovingAverageEA(q.Strategy):
    def __init__(self):
        super().__init__()
        self.period = q.param("period", 12, min=2, max=200, label="MA period")
        self.max_risk = q.param("max_risk", 0.02, min=0.001, max=1.0, label="Max risk")
        self.closes = deque(maxlen=self.period)

    def on_start(self):
        self.subscribe_bars(self.bar_type)
        self.subscribe_quotes(self.instrument_id)

    def on_bar(self, bar):
        o, c = float(bar.open), float(bar.close)
        self.closes.append(c)
        if len(self.closes) < self.period:
            return
        ma = sum(self.closes) / self.period
        held = self.position_size(self.instrument_id)
        if held == 0:
            side = OrderSide.BUY if (o < ma < c) else OrderSide.SELL if (o > ma > c) else None
            if side is None:
                return
            margin_1 = self.margin_per_lot(self.instrument_id, side="buy" if side == OrderSide.BUY else "sell")
            lots = self.round_lots((self.margin_free() * self.max_risk / margin_1) if margin_1 > 0 else self.volume_min())
            qty = self.lots_to_qty(lots)
            if qty is not None:
                self.submit_order(self.order_factory.market(self.instrument_id, side, qty, tags=["entry:ma"]))
        elif (held > 0 and o > ma > c) or (held < 0 and o < ma < c):
            self.close(self.instrument_id, reason="ma_cross")
```
