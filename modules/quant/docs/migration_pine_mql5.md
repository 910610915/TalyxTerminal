# Migrating Pine Script Strategies & MQL5 EAs to TALYX Quant

This guide maps **TradingView Pine Script (v5/v6)** `strategy.*` scripts and **MetaTrader 5 (MQL5)** Expert Advisors to TALYX Quant's native Python `Strategy` protocol backed by the Rust execution engine.

Read `strategy` (`platform.ai.guide {module:"quant", topic:"strategy"}`) for the full `ctx` API and `market-rules` (`topic:"market-rules"`) for market rules, costs, margin, and Walk-Forward details.

---

## 1. TradingView Pine Script v5/v6 (`strategy.*`) -> TALYX Quant

### Lifecycle, Series & Built-ins

| Pine Script v5/v6 | TALYX Quant Equivalent | Key Difference / Gotcha |
|---|---|---|
| Top-level script body on closed bar (`barstate.isconfirmed`) | `on_bars(self, ctx, bars)` or `on_bar(self, ctx, bar)` | Pine runs top-down per bar; Quant stores state on `self` and calls `on_bars`/`on_bar` strictly after bar close (Phase 4). |
| `strategy(..., calc_on_every_tick=true)` | `run.eventMode = "quotes"` + `on_tick(self, ctx, tick)` (or bar strategy with `run.intrabar = "tick"`) | Quant uses **real Bid/Ask ticks or real trades** — never interpolated fake OHLC ticks. |
| Bar Magnifier (Premium) | `run.intrabar = "magnifier"`, `run.magnifierTimeframe = "1m"` | Works on all free stock/crypto/FX sources with zero script changes. |
| `input.int` / `input.float` / `input.bool` / `input.string` | `q.param(name, default, min=, max=, step=, label=)` / `q.choice(name, default, options)` | Literal defaults in `__init__` or module scope; exposed automatically to Sweep & Walk-Forward. |
| `bar_index`, `time`, `time_close` | `ctx.bar_index`, `bar.open_time_ns` / `bar.time_ms`, `bar.close_time_ns`, `ctx.now_ns` | UTC epoch nanoseconds (`_ns`) or milliseconds (`time_ms`). |
| `open`, `high`, `low`, `close`, `volume` | `bar.open`, `bar.high`, `bar.low`, `bar.close`, `bar.volume` (plus `buy_volume`, `sell_volume`, `delta`, `spread`) | `bar.*` is raw unadjusted price; use `ctx.history.*` for point-in-time adjusted lookback windows. |
| `close[k]` (lookback `k` bars ago) | `arr = ctx.history.closes(sym, k + 1); prev = arr[-1 - k] if len(arr) >= k + 1 else float("nan")` | **Warmup pitfall:** during the first `k` bars, `len(arr) < k + 1`, so `arr[0]` silently reads bar 0 instead of `NaN`. Always check `len(arr) >= k + 1` before indexing `[-1 - k]`. |
| `ta.sma`, `ta.ema`, `ta.wma`, `ta.atr`, `ta.rsi`, `ta.roc`, `ta.cci`, `ta.dmi` | `ctx.indicators.sma/ema/wma/atr/rsi/roc/cci/adx(...)` in `on_start` -> read via `ctx.indicator(name, sym)` | **Unified in bar & tick modes**: all 23 indicators work identically on `ctx.indicators` with $O(1)$ PIT scaling. |
| `[mid, upper, lower] = ta.bb(close, n, mult)` | Register 3 outputs in `on_start`: `ctx.indicators.bb_mid("bb_m", n)`, `bb_upper("bb_u", n, num_std=mult)`, `bb_lower("bb_l", n, num_std=mult)` | No combined `"bbands"` name; read each band with `ctx.indicator("bb_m"/"bb_u"/"bb_l", sym)`. |
| `[macdLine, signalLine, hist] = ta.macd(close, fast, slow, sig)` | Register 3 outputs in `on_start`: `ctx.indicators.macd("m", fast=fast, slow=slow, signal=sig)`, `macd_signal("ms", ...)`, `macd_hist("mh", ...)` | Read each line separately with `ctx.indicator("m"/"ms"/"mh", sym)`. |
| `ta.highest(high, n)` / `ta.lowest(low, n)` | `ctx.indicators.donchian_high("hi", n)` / `ctx.indicators.donchian_low("lo", n)` (or `np.max(ctx.history.highs(sym, n))`) | Built-in Donchian indicators are $O(1)$ PIT-scaled; check `len >= n` if using `ctx.history`. |
| `ta.stdev(close, n)` / `ta.mom(close, n)` / `ta.linreg` slope | `float(np.std(ctx.history.closes(sym, n), ddof=0))` / `ctx.indicators.momentum(...)` / `ctx.indicators.slope(...)` | For rolling log-return vol use `ctx.indicators.volatility(name, n)`; for z-score use `ctx.indicators.zscore(name, n)`. |
| `ta.crossover(a, b)` / `ta.crossunder(a, b)` | Store `self._prev_a`, `self._prev_b` on `self`; check `prev_a <= prev_b and a > b` (crossover) or `prev_a >= prev_b and a < b` (crossunder) | Guard with `math.isfinite(...)` before comparing. |
| `nz(x, repl=0.0)`, `math.abs/max/min/log` | `x if (x is not None and math.isfinite(x)) else repl`, Python `abs`/`max`/`min`/`math.log` | Standard Python `math` / `numpy` built-ins. |
| `strategy(..., pyramiding=N)` | Track `self._entry_count` on `self` (in `"net"` mode) or check `len(ctx.portfolio.positions(sym)) < N` (in `"ticket"` mode) | Quant has no hidden global pyramiding cap; enforce `N` explicitly before submitting new entries. |
| `plot(val, ...)` | `ctx.plot(name, val, pane="price"|"own", style="line"|"step", instrument=sym)` | Automatically aligned to Chart adjustment coordinates when opened in Chart. |

### Multi-Timeframe Anti-Lookahead (`request.security`)

| Pine Script | TALYX Quant |
|---|---|
| `request.security(syminfo.tickerid, "60", close[1], lookahead=barmerge.lookahead_off)` | Tick/trade mode: `ctx.subscribe_bars(rank, interval_ns, price_basis="mid")` in `on_start`, consume completed higher-TF bars strictly post-close in `on_aggregated_bar(self, ctx, rank, bar)`. Bar mode: track causal session/time-bucket rollups on `self` inside `on_bars` or pass pre-aligned higher-TF signal snapshots via `ctx.signals`. |

### Orders, Stops, Position Sizing & Costs

| Pine Script | TALYX Quant | Notes |
|---|---|---|
| `strategy.entry("L", strategy.long, qty=q)` | `ctx.broker.buy(sym, q, tag="entry:L")` or `ctx.broker.bracket(sym, "buy", q, stop_loss=..., take_profit=...)` | Default `run.fill="nextOpen"` matches Pine's next-bar-open fill; set `fill="nextClose"` for `process_orders_on_close=true`. |
| `strategy.entry("L", strategy.long, limit=p)` | `ctx.broker.limit(sym, "buy", q, p, tag="entry:L")` | Add `post_only=True` for maker-only execution. |
| `strategy.entry("L", strategy.long, stop=p)` | `ctx.broker.stop_market(sym, "buy", q, p, reduce_only=False, tag="entry:L")` | Set `reduce_only=False` for entry stops (`stop_market` defaults to `reduce_only=True`). |
| `strategy.exit("X", "L", stop=sl, limit=tp)` | `ctx.broker.oco(sym, "sell", q, stop_price=sl, take_profit_price=tp)` or `bracket(..., stop_loss=sl, take_profit=tp)` or `modify_position(sym, stop_loss=sl, take_profit=tp)` | Attached SL/TP link as OCO and cancel the sibling on fill. |
| `strategy.exit("X", "L", trail_offset=off)` | `ctx.broker.bracket(sym, "buy", q, trail_offset=off)` or `ctx.broker.trailing_stop(sym, "sell", q, trail_offset=off)` (or `trail_pct=0.02`) | Native Rust trailing stop evaluated on every intrabar tick/bar. |
| `strategy.close("L")` / `strategy.close_all()` | `ctx.broker.close(sym)` / `ctx.broker.close_all()` | In `net` mode; use `close_position(pos.position_id)` in `ticket` mode. |
| `strategy.cancel(id)` / `strategy.cancel_all()` | `ctx.broker.cancel(order_or_id)` / `ctx.broker.cancel_all(sym)` | Supports `latencyMs` delay and same-callback cancellation; query terminal status via `ctx.broker.order(order_id)`. |
| `strategy.position_size` / `position_avg_price` / `equity` | `ctx.portfolio.position(sym).qty`, `.avg_entry_price`, `ctx.portfolio.equity` | Multi-currency converted to `run.currency`. |
| `commission_type=percent`, `slippage=ticks` | `run.costs`: `commissionBps`/`feePct`/`makerPct`, `slippageBps`, `halfSpreadBps`/`halfSpreadAbs`, `limitThroughTicks` | In real quote-tick mode, dynamic Bid/Ask spread is built in (`spreadMode="real_bid_ask"`). |

---

## 2. MetaTrader 5 (MQL5) Expert Advisor -> TALYX Quant

### Lifecycle, Indicators & Market Specifications

| MQL5 EA API | TALYX Quant Equivalent | Notes |
|---|---|---|
| `OnInit()` | `on_start(self, ctx)` | Read `ctx.spec(sym)` for contract specs; register indicators on `ctx.indicators`, bar aggregators, and timers. |
| `OnTick()` | `on_tick(self, ctx, tick)` | Real Bid/Ask ticks (`eventMode="quotes"`). Optional `run.throttleMs` filters callbacks while Rust matches 100% of ticks. |
| `EventSetTimer(sec)` / `OnTimer()` | `ctx.schedule_timer(timer_id, sec * 1_000_000_000)` / `on_timer(self, ctx, timer_id, fire_ns)` | Fires causally on the unified Rust `EventClock`. |
| `OnTradeTransaction(...)` | `on_order_accepted`, `on_order_modified`, `on_order_cancelled`, `on_order_rejected`, `on_fill` | Exact async venue receipt semantics (`order.reject_reason` on rejections). |
| `iMA`/`iRSI`/`iATR`/`iBands`/`iMACD` + `CopyBuffer(handle, ...)` | Register in `on_start`: `ctx.indicators.ema/rsi/atr/bb_upper/macd(...)`; read current value via `ctx.indicator(name, sym)` (all 23 indicators work in both bar & tick modes) | For multi-bar lookback of custom series, append values to a `collections.deque` on `self` inside `on_aggregated_bar` or `on_bars`. |
| `SymbolInfoDouble(..., SYMBOL_BID / SYMBOL_ASK)` | `tick.bid`, `tick.ask`, `tick.spread`, `tick.mid` | Live top-of-book quote tick. |
| `SYMBOL_POINT`, `SYMBOL_TRADE_TICK_SIZE/VALUE`, `SYMBOL_TRADE_CONTRACT_SIZE` | `spec = ctx.spec(sym)` -> `spec.cfd_point`, `spec.price_tick`, `spec.cfd_tick_value`, `ctx.contract_multiplier(sym)` | Auto-populated from Market `terms.cfd`. |
| `SYMBOL_VOLUME_MIN/STEP/MAX` | `spec.min_qty`, `spec.qty_step`, `spec.volume_max` | Enforced natively by Rust venue rules. |
| `CopyRates(_Symbol, PERIOD_M1, ...)` / `CopyTicks(...)` | `ctx.subscribe_bars(1, 60_000_000_000, price_basis="bid")` + `on_aggregated_bar` / `ctx.history.bids(sym, n)` & `asks(sym, n)` | Matches MT5 Bid chart mode with zero lookahead. |

### `CTrade`, Hedging Account (`ticket`) & Position Fields

Set `run.positionMode = "ticket"` on `MT5_CFD` instruments for an MT5 **Hedging** account (`"net"` for **Netting**):

| MQL5 `CTrade` / Position API | TALYX Quant Equivalent |
|---|---|
| `trade.Buy(lots, sym, 0, sl, tp, comment)` | `ctx.broker.bracket(sym, "buy", lots, stop_loss=sl, take_profit=tp, tag=comment)` |
| `trade.Sell(lots, sym, 0, sl, tp, comment)` | `ctx.broker.bracket(sym, "sell", lots, stop_loss=sl, take_profit=tp, tag=comment)` |
| `trade.BuyLimit(lots, price, sym, sl, tp)` | `ctx.broker.limit(sym, "buy", lots, price, stop_loss=sl, take_profit=tp)` |
| `trade.PositionModify(ticket, new_sl, new_tp)` | `ctx.broker.modify_position(ticket, stop_loss=new_sl, take_profit=new_tp)` (pass `0.0` or `None` to remove SL/TP; omit to leave unchanged) |
| `trade.OrderModify(order_ticket, price, ...)` / `OrderDelete` | `ctx.broker.modify(order_id, limit_price=price, trigger_price=...)` / `ctx.broker.cancel(order_id)` |
| `HistoryOrderGetInteger(ticket, ORDER_STATE)` | `ctx.broker.order(order_id)` (returns active or terminal `OrderView`) |
| `trade.PositionClose(ticket)` / partial close | `ctx.broker.close_position(ticket)` / `ctx.broker.close_position(ticket, qty=partial_lots)` |
| `PositionsTotal()` & `PositionGetTicket(i)` | `for pos in ctx.portfolio.positions(sym): ...` (mode-invariant `list[Position]`; `pos.position_id`, `pos.qty`, `pos.avg_entry_price`, `pos.sl_order_id`, `pos.tp_order_id`) |
| `PositionGetString(POSITION_COMMENT)` | `pos.entry_tag` (preserved on every open position across all modes) |
| `PositionGetDouble(POSITION_SWAP)` / `POSITION_COMMISSION` | `pos.trade_swap` / `pos.trade_fees` |
| `AccountInfoDouble(ACCOUNT_EQUITY / BALANCE)` | `ctx.portfolio.equity`, `ctx.portfolio.cash` |

---

## 3. Complete Runnable Migration Examples

### Example A — Pine Script Donchian Breakout + ATR Trailing Stop -> TALYX Quant

```python
"""Migrated Pine Script Donchian Breakout with ATR Trailing Stop."""
import math
import talyx_quant as q


class DonchianAtrBreakout(q.Strategy):
    def __init__(self):
        self.entry_len = q.param("entry_len", 20, min=5, max=200, step=1, label="Entry Channel")
        self.exit_len = q.param("exit_len", 10, min=2, max=100, step=1, label="Exit Channel")
        self.atr_len = q.param("atr_len", 14, min=5, max=100, step=1, label="ATR Period")
        self.trail_mult = q.param("trail_mult", 2.0, min=0.5, max=6.0, step=0.25, label="Trail ATR x")
        self.risk_pct = q.param("risk_pct", 1.0, min=0.1, max=5.0, step=0.1, label="Risk %")
        self._prev_hi: dict[str, float] = {}
        self._prev_lo: dict[str, float] = {}

    def on_start(self, ctx):
        ctx.indicators.donchian_high("dc_hi", self.entry_len)
        ctx.indicators.donchian_low("dc_lo", self.exit_len)
        ctx.indicators.atr("atr", self.atr_len)

    def on_bars(self, ctx, bars):
        for sym, bar in bars.items():
            hi = ctx.indicator("dc_hi", sym)
            lo = ctx.indicator("dc_lo", sym)
            atr = ctx.indicator("atr", sym)
            prev_hi = self._prev_hi.get(sym, float("nan"))
            prev_lo = self._prev_lo.get(sym, float("nan"))
            self._prev_hi[sym] = hi
            self._prev_lo[sym] = lo
            if not (math.isfinite(prev_hi) and math.isfinite(prev_lo) and math.isfinite(atr) and atr > 0.0):
                continue

            ctx.plot("dc_hi", prev_hi, pane="price", instrument=sym)
            ctx.plot("dc_lo", prev_lo, pane="price", instrument=sym)
            pos = ctx.portfolio.position(sym)
            if pos.qty == 0.0 and bar.close > prev_hi:
                stop_dist = self.trail_mult * atr
                qty = q.risk_size(
                    self.risk_pct, ctx.portfolio.equity, stop_dist,
                    bar.close, ctx.max_position, multiplier=ctx.contract_multiplier(sym),
                )
                if qty > 0.0:
                    ctx.broker.bracket(sym, "buy", qty, trail_offset=stop_dist, tag="entry:donchian")
            elif pos.qty > 0.0 and bar.close < prev_lo:
                ctx.broker.cancel_all(sym, reason="channel_exit")
                ctx.broker.close(sym, reason="donchian_low")
```

### Example B — MQL5 XAUUSD Multi-Ticket Scalping EA -> TALYX Quant

```python
"""Migrated MQL5 XAUUSD Multi-Ticket Scalping EA (eventMode='quotes', positionMode='ticket')."""
import math
import talyx_quant as q


class XauTicketScalperEA(q.Strategy):
    def __init__(self):
        self.lots = q.param("lots", 0.10, min=0.01, max=5.0, step=0.01, label="Lot Size")
        self.max_spread = q.param("max_spread", 0.60, min=0.05, max=5.0, step=0.05, label="Max Spread ($)")
        self.sl_dist = q.param("sl_dist", 3.0, min=0.5, max=25.0, step=0.5, label="Stop Loss ($)")
        self.tp_dist = q.param("tp_dist", 6.0, min=0.5, max=50.0, step=0.5, label="Take Profit ($)")
        self.be_trigger = q.param("be_trigger", 2.5, min=0.5, max=20.0, step=0.5, label="Breakeven Trigger ($)")
        self.max_tickets = q.param("max_tickets", 2, min=1, max=10, step=1, label="Max Open Tickets")
        self._be_moved: set[int] = set()
        self._last_entry_ns: int = 0
        self._bar_trend_up: bool = False

    def on_start(self, ctx):
        # Strictly post-close 1m Bid bars + unified O(1) Rust streaming indicators
        ctx.subscribe_bars(1, 60_000_000_000, price_basis="bid")
        ctx.indicators.ema("ema_fast", 8)
        ctx.indicators.ema("ema_slow", 21)

    def on_aggregated_bar(self, ctx, timeframe_rank, bar):
        if timeframe_rank == 1:
            self._bar_trend_up = bar.close > bar.open

    def on_tick(self, ctx, tick):
        sym = tick.symbol
        open_tickets = ctx.portfolio.positions(sym)

        # 1. Manage each ticket independently: move SL to breakeven via modify_position
        for pos in open_tickets:
            if pos.qty > 0.0 and pos.position_id not in self._be_moved:
                if tick.bid - pos.avg_entry_price >= self.be_trigger:
                    if ctx.broker.modify_position(pos, stop_loss=pos.avg_entry_price + 0.10):
                        self._be_moved.add(pos.position_id)

        # 2. Spread filter, pyramiding cap & 60s cooldown
        if tick.spread > self.max_spread or len(open_tickets) >= self.max_tickets:
            return
        if tick.ts_ns - self._last_entry_ns < 60_000_000_000:
            return

        fast = ctx.indicator("ema_fast", sym)
        slow = ctx.indicator("ema_slow", sym)
        if not (math.isfinite(fast) and math.isfinite(slow)):
            return

        if fast > slow and self._bar_trend_up:
            order = ctx.broker.bracket(
                sym, "buy", self.lots,
                stop_loss=tick.ask - self.sl_dist,
                take_profit=tick.ask + self.tp_dist,
                tag="entry:xau_scalp",
            )
            if order is not None:
                self._last_entry_ns = tick.ts_ns

    def on_fill(self, ctx, fill):
        if fill.tag.startswith("exit:") and fill.position_id:
            self._be_moved.discard(fill.position_id)
```
