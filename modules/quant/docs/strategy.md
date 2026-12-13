# Writing a Strategy in Code

A strategy (`kind:"strategy"`) uses a Python class in `strategy.py` with `on_bars` or `on_bar`. Use one market, trading calendar and settlement currency per strategy. The 4-phase bar clock separates execution from decisions. Select instruments and dates in `data`, strategy parameters in `params`, and account, execution and comparison settings in `run`.

## Save, Validate, Run

1. Create a project with `quant.create_object {kind:"strategy", name, code, data:{symbols:["US:SPY"], timeframe:"1d", start:"2022-01-01", end:"2024-12-31"}, run:{capital:100000, maxPosition:0.95}}`. Omit the end to follow the latest coverage on new runs. Inspect `untilLatest` and `resolvedUntil` in each run.
2. Before editing, get `version` and `projectDigest` from `quant.read_object`. Send them as `expectedVersion` and `expectedProjectDigest` to `quant.update_object` with the changed fields. Reconcile any conflict against a fresh read. Use `part:"options"` for code declarations and `part:"data_defaults"` for market-specific defaults and applicable settings.
3. Check `valid` and `errors` from `quant.validate_object {mode:"code", objectId}`. This checks syntax, the entry and parameter declarations without running the strategy. Start `quant.start_run {mode:"single", objectId}` and follow the task. A stop request is pending until the task ends. Check the original task after a disconnect.
4. Use `quant.read_run {runId}` for state, settings, warnings and metrics. Use `part:"materials"` for the saved source identity, interpreter and input manifest. Large manifests return `data.file`. Use `quant.read_run_table` for trades, orders, rebalances, daily or log, following `nextCursor` or requesting `format:"file"`.

## Native `Strategy` Protocol

Keep mutable state on the strategy instance. Use `ctx` for market data, the account, orders and diagnostics.

```python
"""Dual-EMA trend strategy using declarative causal indicators and ctx.* interfaces."""
import math
import talyx_quant as q


class DualEmaTrend:
    def __init__(self):
        self.fast = q.param("fast", 10, min=2, max=200, step=1, label="Fast EMA")
        self.slow = q.param("slow", 30, min=5, max=500, step=1, label="Slow EMA")

    def on_start(self, ctx):
        # Declarative causal indicators: batch-precomputed in backtest with O(1) PIT scaling.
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
        ctx.log(f"Rejected {order.symbol}: {order.reason}")
```

### Lifecycle Callbacks
- `on_start(self, ctx)`: register declarative causal indicators on `ctx.indicators` and initialize per-instance state.
- `on_bars(self, ctx, bars)`: multi-instrument time-step callback receiving the full cross-section `bars` (`BarsSlice`) at bar close (Phase 4).
- `on_bar(self, ctx, bar)`: convenience single-instrument bar callback (`BarView`, called per valid symbol when `on_bars` is not defined).
- `on_fill(self, ctx, fill)`: invoked when an order fills (`fill.price`, `fill.qty`, `fill.fee`, `fill.tax`, `fill.side`, `fill.tag`, `fill.fill_time_ns`).
- `on_order_status(self, ctx, order)`: invoked on order state transitions (`OrderStatus`: `OPEN`, `TRIGGERED`, `FILLED`, `PARTIALLY_FILLED`, `CANCELLED`, `EXPIRED`, `UNFILLED_AT_END`).
- `on_order_rejected(self, ctx, order)`: invoked when market rules reject an order; read `order.reason` (e.g. `t_plus_1_locked`, `limit_up`, `limit_down`, `insufficient_margin`, `halted`).
- `on_corporate_action(self, ctx, event)`: invoked on ex-date session open before trading so any custom recursive state stored on `self` can be rescaled alongside splits/dividends.

### Context Interfaces (`ctx`)
- **Run & bar metadata**: `ctx.bar_index`, `ctx.now_ns` (current event time in ns), `ctx.open_time_ns`, `ctx.instruments`, `ctx.max_position`, `ctx.params`.
- **`ctx.indicators` & `ctx.indicator`**:
  - Register in `on_start`: `ctx.indicators.register(name, kind, window=..., ...)` or helpers `sma`, `ema`, `wma`, `atr`, `rsi`, `roc`, `momentum`, `zscore`, `volatility`, `donchian_high`, `donchian_low`, `volume_sma`, `obv`.
  - Read in `on_bars`/`on_bar`: `ctx.indicator(name, symbol=None) -> float` (returns `NaN` during warmup; check `math.isfinite`) or `ctx.indicator_row(name) -> np.ndarray` across all `ctx.instruments`.
- **`ctx.broker`**:
  - Explicit orders: `market`, `buy`, `sell`, `limit`, `stop_market(symbol, side, qty, trigger_price, ...)`, `take_profit(symbol, side, qty, trigger_price, ...)`, `stop_limit(symbol, side, qty, trigger_price, limit_price, ...)`, `bracket(symbol, side, qty, *, stop_loss=..., take_profit=..., limit_price=..., trigger_basis=...)`, and `oco(symbol, side, qty, *, stop_price=..., take_profit_price=...)`.
  - High-level sizing & rebalancing: `target_weight(symbol, weight)`, `target_value(symbol, value)`, `rebalance_weights(weights_dict)` (executes reduces before increases).
  - Closing & order management: `close(symbol, reason=...)`, `close_all(reason=...)`, `cancel(order_or_id)`, `cancel_all(symbol=None)`, `open_orders(symbol=None)`.
- **`ctx.portfolio`**: `equity`, `cash`, `free_cash`, `cash_by_currency`, `locked_short_proceeds`, `bankrupt`, `bankruptcy_deficit`, `currency`, `positions()` (active `{symbol: Position}` dict), `position(symbol)`, `position_qty(symbol)`, `sellable_qty(symbol)` (respects T+1).
- **`ctx.history`**: `closes(symbol, n)` (alias `pit_close_window`), `opens`, `highs`, `lows`, `volumes`, `turnovers` — point-in-time dynamic forward-adjusted history $P^{\text{pit}}(s \mid t) = P^{\text{bwd}}_s / M_P(t)$ at each event. `bar.close` is the raw close. Respect the **4 indicator scaling boundaries**:
  1. **1-homogeneous price indicators** (SMA, EMA, WMA, ATR, Bollinger, Donchian, Slope, MACD): scale by dividing by price multiplier $M_P(t)$.
  2. **0-homogeneous dimensionless indicators** (RSI, ROC, ADX, CCI, Z-score, Volatility): scale factor is **1** (never divide by $M_P(t)$).
  3. **Volume indicators** (Volume SMA, OBV): scale using pure-split multiplier $M_V(t)$ only (never mix cash dividends; `turnover` is split-invariant).
  4. **Non-homogeneous operations** (`log(P)`, `Var(P)`, absolute price thresholds, cross-asset spreads): never $O(1)$-rescaled; compute directly over a `ctx.history` window. Rescale manual recursive variables in `on_corporate_action`.
- **`ctx.signals`** reads immutable versions. For example, `pick = q.pick("signal", None, kinds=("signal",))` receives a dictionary containing `versionId`. Call `ctx.signals.cross_section("signal")` using the declaration name. Scores must be available, unexpired and members at the decision. Without an expiry a score is valid for its first eligible decision. `latest_timestamp(name)` returns the source availability time in nanoseconds. `get(name, symbol, field=None)` returns `None` for a missing score.
- **`ctx.plot(name, value, *, pane="price"|"own", style="line", instrument=None)`**: records indicator series (multi-instrument aware; `pane="price"` aligns to the Chart adjustment basis).
- **`ctx.stat(name, value)`** and **`ctx.log(text, *, kind="Info", instrument=None)`**: recorded in run metrics and logs.

### Static Declarations & Pure Helpers (`talyx_quant as q`)
- Define one class with `on_bars` or `on_bar`. Other callbacks are optional. Use literal names, defaults and options. A declaration at module level or in a callback receives the selected value for that run.
- `q.param("lookback", 20, min=2, max=250, step=1, unit="bars")`
- `q.choice("horizon", 5, [1, 5, 10])` keeps numeric choices numeric.
- `q.pick("signal", None, kinds=("signal",))` accepts a pinned `{"versionId":"..."}` in `params.signal`. You can also bind `libraryInputs` by name to a version ID.
- `q.table("levels", [{"limit": 0.5}], columns=["limit"])` takes a list of dictionaries with matching columns.
- Pure stateless helpers: `q.trading_day(moment_ns, timezone=, day_start=)`, `q.rebalance_period_key(day, schedule)`, `q.risk_size(...)`, `q.fit_size(...)`.

## 4-Phase Deterministic Bar Clock

At initialization, register indicators with `on_start`. No completed bars are visible yet, so historical windows are empty and indicator reads return NaN. A fixed-quantity order can wait for the first tradable bar. During warm-up only indicator history advances.

1. **Phase 1 · Open.** Apply splits and distributions together, unlock eligible lots, settle boundary funding on the previous position, check gap liquidation and existing conditional orders, then execute queued reductions before increases. Fill callbacks use the event price, previous completed history and indicators. A target already reached at this open takes priority over a later stop.
2. **Phase 2 · Intrabar.** When only OHLC is available, the price path moves first towards the adverse extreme of each held asset, then the opposite extreme, then the close. All price bases follow the same fractional progress through their own ranges. A resting stop, limit, newly activated child or margin crossing only sees the unconsumed path. Cross margin can therefore assume simultaneous adverse prices. A held perpetual requires a mark at every funding event. On a daily bar, 00:00 settles before opening trades. In the absence of timestamped intrabar executions, 08:00 and 16:00 settle on the post-open position before simulated OHLC fills, with a margin check after each debit.
3. **Phase 3 · Close.** Process queued `nextClose` orders, interest and expiring orders before recording equity. A volume participation limit uses completed volume, shared across the instrument and bar. Market orders with this limit execute at close. Intrabar fills use the close timestamp as their reporting boundary. Exact opens and closes are distinct from chart labels.
4. **Phase 4 · Decision.** Only complete observations are visible. `ctx.now_ns` is the latest availability time required for this decision. Ordinary orders start on the next eligible bar. The engine rejects overlapping input clocks that cannot be synchronized at bar boundaries.

## Validation and publication

- Validate the grid with `quant.validate_object {mode:"sweep", objectId, axes}`. For the example above, `axes` could be `[{"name":"fast","values":[5,10,15]}]`. Run `quant.start_run {mode:"sweep", objectId, axes}`. Add `ofRunId` to base the sweep on the saved inputs of a completed run from that project.
- Choose a completed `cell` from `quant.read_run_table {runId, table:"cells"}`. Pass it with the run ID for cell-specific reads, analysis, apply and publication. If only a lightweight result exists, execute `quant.analyze_run {kind:"expand_cell", runId, cell}` and wait for the report. Publish via `quant.publish_snapshot {source:"from_run", runId, cell, name}`. Applying the cell with `quant.manage_run` requires `op:"apply"`, the run ID, cell and current edit baselines. Inspect `commonCodeDiff`, `extraFiles` and `nonTextFiles` for material left unchanged.
- For walk-forward preflight put `windowType`, `trainMonths`, `testMonths` and optional `warmupBars` in `window` alongside `mode:"walk_forward"`, `objectId` and `axes`. To execute, send the window fields at the top level, e.g. `quant.start_run {mode:"walk_forward", objectId, axes, windowType:"rolling", trainMonths:12, testMonths:3, pickBy:"sharpe"}`. Use `"anchored"` for expanding training.
- `quant.analyze_run` executes code for `lookahead`, `by_year` and `strategy_cost_sensitivity`. An inconclusive truncation check may indicate short history or nondeterminism. A clean result covers the tested decisions only. `quant.read_run` with `part:"monte_carlo"` simulates trade order from the existing report.

`maxPosition` is a fraction of pre-fill equity. It limits absolute single-instrument exposure including the contract multiplier. Reductions remain possible above the cap. Reversals first release the old exposure, then check the new exposure and margin.

Daily risk-free rates enter each training, validation and annual slice independently. Walk-forward windows share one original trading-date anchor. They start flat and close any remaining position through the normal matcher, including fees and execution costs. A blocked exit or a training window with no comparable score stops validation. The published return table contains only the stitched out-of-sample periods. Each row carries its own availability instant.

Sweeps report an estimate of independent trials based on the squared Frobenius norm of the correlation matrix after dropping failed, constant, idle and duplicate paths. The estimate can be unstable in short samples. Sensitivity reruns vary trading costs or starting capital, with financing and funding rates held fixed.

## 6 Market Rules Plugins & 3 Capital Models

- **6 Market Rules**:
  1. **CN A-shares**: real unadjusted prices, board lot rounding (`min=100, inc=100` mainboard; `min=200, inc=1` STAR; `min=100, inc=1` BSE; full-close odd lots allowed), T+1 lock, daily price limits from Market `terms`, sell-side stamp duty.
  2. **US Equities**: real unadjusted prices, historical corporate actions & splits, margin/shorting support.
  3. **HK Equities**: per-stock `board_lot`, 3-tier dynamic tick spread, historical stamp duty from Market `terms`.
  4. **Crypto Spot**: 24/7 calendar, fractional sizes, full-cash accounting.
  5. **Linear crypto perpetuals**: 24/7 margin wallet, timestamped funding settlements, optional mark/index trigger series, cross-margin liquidation.
  6. **FX / Precious Metals (Standard Bars)**: supports public spot symbols (`FX:XAUUSD`, `FX:XAGUSD`) and direct quote pairs where quote currency equals account currency (mid-price fills apply `+/- half_spread`).
- **3 Capital Models**:
  1. **Full Cash** (CN A-shares, Crypto Spot).
  2. **Margin Wallet** (Crypto Perpetuals, FX/Precious Metals).
  3. **Stock Margin & Short Selling** (US/HK Equities: short proceeds locked from buying power, debit interest on negative cash, borrow fee on `|short_qty| * close` accrued on calendar days, configurable MMR defaults 25% long / 30% short).
- **Halted / Delisted Rules**: `halted="close"` is not supported; halted instruments mark at last valid price. Delistings settle once the event has been reached using the last valid price (`exit:delisted`).
- **Whole-Lot Rounding**: both high-level rebalancing and raw share orders round down to valid lot increments automatically (full exits allow odd-lot liquidation).

Use `run.costs` for market-specific costs. Fields ending in `Bps` use basis points (`5` = 0.05%). Fields ending in `Pct` use percent (`5` = 5%). The default risk-free basis is zero. A fixed 4% annual rate uses `run.riskFree` of `{"basis":"fixed","pct":4}`.

US commission defaults to $0.005 per share with a $1 minimum and a 1% cap. An explicit `commissionBps` replaces that schedule, including `0` for no commission. Hong Kong stock stamp duty uses the Market tax period and exemption for each instrument. In HKD it rounds up to the next dollar on the cumulative consideration of an order for the trading day, charging only the increment on a partial fill.

## Runtime Environment

Use Python 3.13. The host provides the base packages. `quant.install_packages` prepares a separate environment for extra packages. Put shared Python helpers in `<userDir>/common`. Runs capture the project, shared files, selected versions and environment at submission. A later edit affects new work. Analysis of an old run needs its recorded environment and dependencies.
