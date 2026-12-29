# Writing a Strategy in Code (`Strategy` Protocol)

A Quant strategy (`kind: "strategy"`) is a Python class in `strategy.py` executed by TALYX's Rust strategy engine (`_talyx_quant_engine`, loaded only inside isolated calculation worker subprocesses). One strategy can trade a single instrument or a multi-market, multi-calendar, multi-currency portfolio across 8 market plugins.

Configure universe, timeframe, and date window in `settings.data`; tunable parameters in `settings.params`; account, execution mode, position accounting, latency, and costs in `settings.run`.

Read `market-rules` (`platform.ai.guide {module:"quant", topic:"market-rules"}`) for the 8 market rules, 3 capital models, margin/cost units, matching/latency/throttling, Sweep, Walk-Forward, and `verify_on_ticks`.

---

## 1. Save, Validate, Run & Paid-Source Precheck

1. **Create**: `quant.create_object {kind:"strategy", name, code, data:{symbols:["US:SPY"], timeframe:"1d", since:"2022-01-01", until:"2024-12-31"}, run:{capital:100000, maxPosition:0.95}}`. Canonical date keys are `since` and `until` (legacy aliases `start`/`end` are accepted and normalized on write). Omit `until` or set `until:"latest"` to follow latest Market coverage; to clear a saved end date via `update_object`, pass `data:{until: null}` explicitly. Check `untilLatest` and `resolvedUntil` on each run.
2. **Inspect defaults & capabilities**: `quant.read_object {objectId, part:"data_defaults"}` returns `strategyCapabilities` (allowed timeframes including `1s`–`30s`, `eventModes`, `intrabarModes`, `positionModes`, `latencyControl`, `spreadControl`, `applicableCosts`, `applicableExchange`, derivative fields) together with real market/venue defaults. `part:"options"` returns the strategy's universe markets and all 23 built-in indicators.
3. **Edit safely**: fetch `version` and `projectDigest` from `quant.read_object`, and send `expectedVersion` and `expectedProjectDigest` to `quant.update_object`. Updating universe/dates/timeframe/extras automatically clears any stale `data.freezeId` unless a new `freezeId` is supplied in the same patch.
4. **Static validation**: call `quant.validate_object {mode:"code", objectId}` to check syntax, `q.param`/`q.choice`/`q.pick`/`q.table` declarations, and valid handlers (`on_bars`, `on_bar`, `on_tick`, `on_trade`, `on_aggregated_bar`, `on_timer`). Legacy `on_quote` is rejected — always use `on_tick(self, ctx, tick)`.
5. **Run & Paid-Source Precheck**: call `quant.start_run {mode:"single"|"sweep"|"walk_forward", objectId, ...}`.
   - Before admitting any run record, Quant runs a local `market.estimate_fetch(includeCost=False)` batch precheck across all symbols and auxiliary series (`mark`, `index`, `funding_rate`, benchmark, `^IRX`, FX, stock daily factors).
   - Usage-billed sources fail immediately with HTTP 402 `payment_required` and **0** failed run records. AI/script callers: call `market.estimate_fetch` (with cost), confirm and call `market.fetch(billing:"paid", maxCostUsd:...)`, then retry `quant.start_run`.
   - When a preferred source starts later than requested while a free source is deeper, interactive callers receive `source_depth_conflict`; headless/AI callers use the deeper source with an info note.
6. **Read results**: `quant.read_run {runId, part}` (`summary`, `results`, `work`, `equity`, `periods`, `rolling`, `longShort`, `trades`, `orders`, `account`, `sectors`, `instruments`, `style`, `costs`, `crisis`, `settings`, `sweep`, `walk_forward`, `monte_carlo`, `lookahead`, `by_year`, `strategy_cost_sensitivity`, `verify_on_ticks`, `materials`, `code`, `chartLayer`) and `quant.read_run_table {runId, table}` (`trades`, `orders`, `fills`, `ledger`, `rebalances`, `daily`, `log`, `cells`, `windows`; `filter` accepts scalar or list values for multi-value matching).

---

## 2. Execution Modes (`run.eventMode`, `run.intrabar`, `run.positionMode`)

| `eventMode` | `data.timeframe` | Primary Callback | Data Source |
|---|---|---|---|
| `"bars"` (default) | `"1s"`–`"30s"`, `"1m"`–`"1d"` | `on_bars(ctx, bars)` or `on_bar(ctx, bar)` | Sparse OHLCV bars (never zero-padded) |
| `"quotes"` | `"quotes"` (or omitted) | `on_tick(ctx, tick)` | Real Bid/Ask top-of-book quote ticks |
| `"trades"` | `"trades"` (or omitted) | `on_trade(ctx, trade)` | Real executed trade prints |

- **Intrabar precision** (`eventMode="bars"` only): `"ohlc"` (default 4-phase adverse-first), `"magnifier"` (replays finer real bars `run.magnifierTimeframe`), `"tick"` (replays real `run.tickKind` `"quotes"` or `"trades"`).
- **Real tick coverage guard**: missing or incomplete real tick coverage blocks before run creation (`no_data`, `details.code == "tick_coverage_gap"`) with explicit exits (`fill_missing_ticks`, `shrink_start`, and `switch_to_bars_or_magnifier` in bar mode). Code-selected universes (`universe="code"`) require bar mode and are rejected cleanly in pure-tick mode.
- **Position modes (`run.positionMode`)**: `"net"` (all 8 markets; supports `target_weight`/`target_value`/`rebalance_weights`), `"dual_side"` (`CRYPTO_PERP` only; separate Long/Short legs), `"ticket"` (`MT5_CFD` only; independent ticket per opening fill).

---

## 3. Native `Strategy` Protocol & `ctx` API

Keep all mutable state on `self` (zero module-level globals). Subclassing `q.Strategy` is optional (duck-typed) and `q.Strategy`, `q.TickView`, `q.TradeTickView`, `q.OrderView` are exported on `talyx_quant`.

```python
"""Dual-EMA trend strategy using unified declarative indicators and ctx.* interfaces."""
import math
import talyx_quant as q


class DualEmaTrend(q.Strategy):
    def __init__(self):
        self.fast = q.param("fast", 10, min=2, max=200, step=1, label="Fast EMA")
        self.slow = q.param("slow", 30, min=5, max=500, step=1, label="Slow EMA")

    def on_start(self, ctx):
        ctx.indicators.ema("ema_fast", self.fast, field="close")
        ctx.indicators.ema("ema_slow", self.slow, field="close")

    def on_bars(self, ctx, bars):
        for symbol, bar in bars.items():
            fast_val = ctx.indicator("ema_fast", symbol)
            slow_val = ctx.indicator("ema_slow", symbol)
            if not (math.isfinite(fast_val) and math.isfinite(slow_val)):
                continue
            ctx.plot("ema_fast", fast_val, pane="price", instrument=symbol)
            ctx.plot("ema_slow", slow_val, pane="price", instrument=symbol)
            pos = ctx.portfolio.position(symbol)
            if fast_val > slow_val and pos.qty <= 0:
                ctx.broker.target_weight(symbol, 0.95 / len(bars), tag="entry:ema_cross")
            elif fast_val < slow_val and pos.qty > 0:
                ctx.broker.close(symbol, reason="ema_cross")

    def on_fill(self, ctx, fill):
        ctx.stat("last_fill_price", fill.price)

    def on_order_rejected(self, ctx, order):
        ctx.log(f"Rejected {order.symbol}: {order.reject_reason}", instrument=order.symbol)
```

### Lifecycle & Event Callbacks

In bar mode (`eventMode="bars"`), every bar executes on a strict causal 4-phase clock:
- **Phase 1 (Open)**: ex-date corporate actions (`on_corporate_action`), CN T+1 unlock, queued `nextOpen` fills.
- **Phase 2 (Intrabar)**: resting limit/stop/trailing-stop fills and intrabar margin checks (`ohlc` / `magnifier` / `tick`).
- **Phase 3 (Close)**: funding/swap/borrow settlement, `nextClose` fills, mark-to-close equity.
- **Phase 4 (Strategy)**: advance `ctx.signals` (`availableAt <= closeTime`), invoke `on_bars` / `on_bar`.

| Callback | Signature | When Invoked |
|---|---|---|
| `on_start` | `on_start(self, ctx)` | Once before event 0. Register indicators on `ctx.indicators`, timers (`ctx.schedule_timer`), and aggregated bars (`ctx.subscribe_bars`). |
| `on_bars` | `on_bars(self, ctx, bars: BarsSlice)` | Bar close (Phase 4) with all valid symbols closing at this timestamp. |
| `on_bar` | `on_bar(self, ctx, bar: BarView)` | Single-symbol alternative when `on_bars` is omitted. |
| `on_tick` | `on_tick(self, ctx, tick: TickView)` | Real Bid/Ask quote tick (`bid`, `ask`, `mid`, `spread`, `bid_size`, `ask_size`, `ts_ns`, `time_ms`). Never name `on_quote`. |
| `on_trade` | `on_trade(self, ctx, trade: TradeTickView)` | Real executed trade print (`price`, `size`, `side`, `ts_ns`, `time_ms`). |
| `on_timer` | `on_timer(self, ctx, timer_id: int, fire_ns: int)` | Periodic timer from `ctx.schedule_timer(timer_id, interval_ns, first_fire_ns=None)`. |
| `on_aggregated_bar` | `on_aggregated_bar(self, ctx, timeframe_rank: int, bar: BarView)` | Strictly **after** a higher-TF aggregated bar closes in tick/trade mode (`ctx.subscribe_bars`, `bar.tick_count`). Zero lookahead. |
| `on_order_accepted` | `on_order_accepted(self, ctx, order: OrderView)` | Order accepted by venue (after `latencyMs` if configured). |
| `on_order_modified` | `on_order_modified(self, ctx, order: OrderView)` | Pending order modified. |
| `on_order_cancelled` | `on_order_cancelled(self, ctx, order: OrderView)` | Pending order cancelled (strategy, OCO sibling, TIF expiry, WF handoff). |
| `on_order_rejected` | `on_order_rejected(self, ctx, order: OrderView)` | Order rejected; inspect `order.reject_reason` / `order.reason` (e.g. `t_plus_1_locked`, `limit_up`, `post_only_would_cross`, `insufficient_margin`, `halted`). |
| `on_order_status` | `on_order_status(self, ctx, order: OrderView)` | Generic status change (`OrderStatus`: `PENDING`, `OPEN`, `TRIGGERED`, `FILLED`, `PARTIALLY_FILLED`, `CANCELLED`, `REJECTED`, `EXPIRED`, `UNFILLED_AT_END`). |
| `on_fill` | `on_fill(self, ctx, fill: Fill)` | Immediate fill receipt (`order_id`, `position_id`, `price`, `qty`, `fee`, `tax`, `spread_cost`, `impact_cost`, `fx_rate`, `side`, `tag`, `fill_time_ns`). |
| `on_corporate_action` | `on_corporate_action(self, ctx, event: dict)` | Ex-date session open before trading so custom `self` state can adjust. |

---

## 4. `ctx.broker` Order & Position API

- **Market**: `market(symbol, side, qty, *, reduce_only=False, tag="", fill_on=None, position_side=PositionSide.NET, position_id=0, stop_loss=0.0, take_profit=0.0, stop_trigger_basis=None, is_full_close=False)` plus `buy(symbol, qty, **kwargs)` and `sell(symbol, qty, **kwargs)`.
- **Limit**: `limit(symbol, side, qty, price, *, tif="GTC"|"GFD"|"IOC", reduce_only=False, tag="", oco_group=0, position_side=..., position_id=0, post_only=False, stop_loss=0.0, take_profit=0.0, is_full_close=None)`. With `post_only=True`, orders that would immediately cross are rejected.
- **Stop / Take-Profit / Stop-Limit / Trailing Stop**:
  - `stop_market(symbol, side, qty, trigger_price, *, trigger_basis=None, tif="GTC", reduce_only=True, tag="exit:stop", oco_group=0, position_side=..., position_id=0, is_full_close=None)`
  - `take_profit(symbol, side, qty, trigger_price, *, ...)`
  - `stop_limit(symbol, side, qty, trigger_price, limit_price, *, ...)`
  - `trailing_stop(symbol, side, qty, *, trail_offset=0.0, trail_pct=0.0, trigger_basis=None, tif="GTC", reduce_only=True, tag="exit:trailing_stop", oco_group=0, position_side=..., position_id=0, is_full_close=None)` (`trail_offset` absolute distance or `trail_pct` fraction, e.g. `0.02` = 2%).
- **Bracket & OCO**:
  - `bracket(symbol, side, qty, *, stop_loss=0.0, take_profit=0.0, stop_limit_price=0.0, trail_offset=0.0, trail_pct=0.0, limit_price=0.0, trigger_basis=None, tag="entry:bracket", fill_on=None, position_side=PositionSide.NET, post_only=False)` — entry with attached OCO stop-loss (fixed, stop-limit via `stop_limit_price`, or trailing stop via `trail_offset`/`trail_pct`) and take-profit bound to the resulting `position_id`.
  - `oco(symbol, side, qty, *, stop_price, take_profit_price, trigger_basis=None, reduce_only=True, position_side=..., position_id=0, is_full_close=None) -> tuple[Order | None, Order | None]`.
- **Modify, Query & Cancel**:
  - `modify_position(position_or_symbol, *, stop_loss=..., take_profit=..., trigger_basis=None, position_side=None) -> bool` — atomically attach, update, or cancel (`None` / `0.0`) SL/TP on an open position (`Position`, `position_id`, or `symbol`). Omit a field to leave it unchanged.
  - `modify(order_or_id, *, qty=None, limit_price=None, trigger_price=None, stop_loss=None, take_profit=None, trail_offset=None, trail_pct=None) -> bool` (honors `latencyMs`).
  - `order(order_or_id) -> OrderView | None` — look up any active **or terminal** (`FILLED`/`CANCELLED`/`REJECTED`/`EXPIRED`) order by ID.
  - `open_orders(symbol=None) -> list[Order]`, `cancel(order_or_id, *, reason="cancelled_by_strategy") -> bool`, `cancel_all(symbol=None, *, reason="cancelled_by_strategy") -> int`.
- **Close & Net Rebalancing**:
  - `close_position(position_id, *, qty=None, reason="signal", fill_on=None)` — full or partial close by exact `position_id` (works in all 3 position modes).
  - `close(symbol, *, reason="signal", fill_on=None, position_side=PositionSide.NET, position_id=0)` and `close_all(symbol=None, *, reason="signal", fill_on=None)`.
  - `target_value(symbol, value, ...)`, `target_weight(symbol, weight, ...)`, `rebalance_weights(weights, *, close_missing=True)` — **`net` mode only** (raises `ValueError` in `dual_side`/`ticket`); reduces execute before increases.

---

## 5. `ctx.portfolio`, `ctx.history`, Unified 23 Indicators & Auxiliary Data

- **`ctx.portfolio`**: `equity`, `cash`, `free_cash`, `cash_by_currency`, `locked_short_proceeds`, `bankrupt`, `bankruptcy_deficit`, `currency`, `position(symbol, position_side=NET, *, position_id=0)`, `position_qty(symbol, position_side=NET)`, `sellable_qty(symbol)` (CN T+1 aware), `position_by_id(position_id)`.
  - **`positions(symbol=None) -> list[Position]`** (alias `positions_list(symbol=None)`): always returns a **mode-invariant `list[Position]`** across `net`, `dual_side`, and `ticket` modes so switching position mode never breaks iteration.
- **`ctx.is_warmup`**: `True` during Walk-Forward warmup replay before the active OOS test window.
- **`ctx.history`** (Point-in-Time dynamic forward-adjusted $P^{\text{pit}}(s \mid t) = P^{\text{bwd}}_s / M_P(t)$, strictly causal, oldest-to-newest NumPy arrays where `[-1]` is current bar):
  - OHLCV: `closes(sym, n)` (alias `pit_close_window`), `opens`, `highs`, `lows`, `volumes`, `turnovers`.
  - Bar order flow & spread: `buy_volumes(sym, n)`, `sell_volumes(sym, n)`, `deltas(sym, n)`, `spreads(sym, n)`.
  - Tick rolling windows (in tick/trade mode): `bids(sym, n)`, `asks(sym, n)` (plus `closes`/`opens`/`highs`/`lows`/`volumes`).
- **Unified 23 Built-in Indicators (`ctx.indicators`, identical in bar & tick mode)**:
  Register in `on_start` via `ctx.indicators.<method>(...)` or `ctx.indicators.register(name, kind, ...)` and read in `on_bars`/`on_bar`/`on_tick`/`on_trade` via `ctx.indicator(name, symbol)` (or `ctx.indicator_row(name)`):
  - **Price-scaled (13)**: `sma`, `ema`, `wma`, `atr`, `bb_mid`, `bb_upper`, `bb_lower`, `donchian_high`, `donchian_low`, `slope`, `macd`, `macd_signal`, `macd_hist`.
  - **Dimensionless (8)**: `rsi`, `roc`, `momentum`, `adx`, `cci`, `zscore`, `volatility`, `turnover_sma`.
  - **Volume-scaled (2)**: `volume_sma`, `obv`.
  - Non-homogeneous formulas (`log_price`, `price_variance`, `price_spread`) cannot use $O(1)$ PIT scaling and must be computed on `ctx.history`. Legacy `ctx.register_stream_indicator` / `ctx.stream_indicator` remain supported aliases in tick mode.
- **Multi-Timeframe Anti-Lookahead (tick/trade mode)**: call `ctx.subscribe_bars(timeframe_rank, interval_ns, price_basis="mid"|"bid"|"ask"|"last")` in `on_start`; consume completed higher-TF bars strictly after close in `on_aggregated_bar(ctx, timeframe_rank, bar)`.
- **Order Flow, Derivatives, `derived_value` & Pinned Signals** (strict `knownAt <= ctx.now_ns` / `availableAt <= ctx.now_ns`):
  - Bar fields: `bar.buy_volume`, `bar.sell_volume`, `bar.delta`, `bar.spread` (`NaN` if unavailable), plus perpetual `bar.mark_open/high/low/close`, `bar.index_open/high/low/close`, and `bar.premium_open/high/low/close` when `"mark"`, `"index"`, or `"premium"` is listed in `data.extras` (or required by `stopTrigger`/`liquidation`).
  - Derivatives (`data.extras`): `ctx.funding_rate(sym=None)`, `ctx.mark_price(sym=None)`, `ctx.index_price(sym=None)`, `ctx.premium(sym=None)`, `ctx.open_interest(sym=None)`, `ctx.open_interest_value(sym=None)` (USD notional `valueQuote`), `ctx.long_short_account_ratio(sym=None)`, `ctx.long_short_ratio(sym=None, *, kind="long_short_account_ratio"|"top_trader_account_ratio"|"top_trader_position_ratio")`, `ctx.taker_volume(sym=None)`, plus bar-mode liquidations (`extras=["liquidations"]`): `ctx.liquidations(sym=None, window=1)` (`{long_usd, short_usd, total_usd, net_usd, count, covered_bars, window_bars}`; returns `NaN` totals when any bar in `window` is uncovered), `ctx.liq_long(sym=None, window=1)`, `ctx.liq_short(sym=None, window=1)`.
  - Custom derived series (`data.derivedSeries`): `ctx.derived(provider, key, symbol=None)`.
  - Pinned snapshot signals (`q.pick("signal", None, kinds=("signal",))` / `libraryInputs`, works in both bar and tick modes): `ctx.signals.cross_section("signal")`, `ctx.signals.get("signal", symbol)`, `ctx.signals.latest_timestamp("signal")`, `ctx.signals.names()`.
  - **PIT Fundamentals (`ctx.fundamentals`)**: referencing `ctx.fundamentals` anywhere in `source/` (or setting `data.extras` / `data.rawFinancials`) auto-freezes `financials`, `shares`, `corporate_actions` (520d lookback + `includePrior=True`), and layered reporting FX (missing >60s triggers `fill_too_large`; rerun interactively with `autoFillFinancials=True` for background download). Call `ctx.fundamentals.get(symbol, metric)` for all 37 canonical metrics (`pe_ttm`, `pb_mrq`, `roe_ttm`, `market_cap`, `dividend_yield`, etc.), `ctx.fundamentals.raw(symbol, alias)` for declared `data.rawFinancials` (max 20), or `ctx.fundamentals.snapshot(symbol)` (`math.nan` for non-equities, missing, or stale filings; zero overhead when unused). Control filing-date routing via `data.filingDateMode` (`"strict"` default vs `"statutory_lag"`).
- **Specs, Plotting & Stateless Helpers**:
  - `ctx.spec(symbol)`, `ctx.contract_multiplier(symbol)`, `ctx.plot(name, value, pane="price"|"own", style="line"|"step", instrument=None)`, `ctx.stat(name, value)`, `ctx.log(text, kind="Info", instrument=None)`.
  - `q.trading_day(moment_ns, timezone=, day_start=)`, `q.rebalance_period_key(day, schedule)`, `q.risk_size(risk_pct, equity, stop_distance, price, max_position, multiplier=1.0)`, `q.fit_size(free, price, margin, fee, room=0.01, multiplier=1.0)`.
