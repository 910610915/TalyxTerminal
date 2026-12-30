# Market Rules, Margin, Costs, Matching & Walk-Forward Reference

This document supplements `strategy` (`platform.ai.guide {module:"quant", topic:"strategy"}`) with Quant's matching engine mechanics, the 8 market rules plugins, 3 capital models, missing-spec policy, cost units, Parameter Sweep, Continuous Walk-Forward, and Tick Verification.

---

## 1. Matching, Bid/Ask Spreads, Latency & Throttling

### Real Bid/Ask Quote Matching (Zero Double-Charging)
- When real quote ticks drive execution (`eventMode="quotes"` or `intrabar="tick"` with `tickKind="quotes"`):
  - **Market Buy** fills at `tick.ask`; **Market Sell** fills at `tick.bid`.
  - **Long Stop-Loss** triggers on `tick.bid <= trigger_price`; **Short Stop-Loss** triggers on `tick.ask >= trigger_price`.
  - **Valuation & Liquidation**: Long positions mark-to-market and check margin on `tick.bid`; Short positions on `tick.ask`.
  - `spreadMode` is `"real_bid_ask"`: fixed `costs.halfSpreadAbs` / `costs.halfSpreadBps` are **never** added on top of real Bid/Ask spreads and are disabled in capability controls.
- When matching against `trades` (`eventMode="trades"` or `tickKind="trades"`), fills execute at `trade.price` with configured fee/slippage/spread costs and honor optional `costs.volumeCapPct` participation caps.
- In `CRYPTO_PERP` tick mode with `exchange.stopTrigger` set to `"mark"` or `"index"`, frozen `mark`/`index` streams feed the engine causally (and `ctx.set_reference_prices(...)` can also supply custom overrides). In `magnifier` mode, `"mark"`/`"index"` stop triggers require real sub-timeframe `mark`/`index` streams (never interpolated from main-bar prices).
- **Coarse OHLC & Limit-Order Execution Realism**:
  - In pure `intrabar="ohlc"` mode, entering from flat does **not** trigger same-bar Take-Profit (same-bar Stop-Loss stays active conservatively); exits on the same bar require `magnifier` or `tick` intrabar.
  - Passive resting Limit orders fill at `limit_price`. Crossing taker `Limit` orders whose slippage/impact-adjusted execution price breaches `limit_price` cancel immediately if `IOC`, or rest on the book requiring `max(limitThroughTicks, 1)` tick trade-through beyond `limit_price` (never filling free of slippage).
- On heterogeneous multi-symbol FX/CFD pools (e.g. `FX:EURUSD` + `FX:XAUUSD`), a single scalar `halfSpreadAbs` is disabled because one absolute value cannot represent disparate price scales; omit it to apply per-instrument defaults (or use `halfSpreadBps`). Every run's `settings.instruments` section records the resolved per-instrument spreads and specs.

### Network Latency (`run.latencyMs`) & Command Queue Isolation
- `run.latencyMs` (`0`–`60000` ms) models round-trip order submit/modify/cancel delay along the nanosecond event clock.
- `latencyMs` is **enabled only when sub-bar timestamps exist** (`eventMode in ("quotes", "trades")` or `intrabar in ("tick", "magnifier")`). In pure `intrabar="ohlc"` mode, `latencyMs` is disabled and normalized to `0` because OHLC bars carry no sub-bar timing.
- Within the **same callback**, `ctx.broker.open_orders()` already sees newly submitted orders and `ctx.broker.cancel(order)` / `ctx.broker.modify(order, ...)` can target them before the queue drains after callback return.

### Pure-Tick Callback Throttling (`run.throttleMs`, `minPriceDelta`, `minTradeSize`)
- Pure Python `on_tick` / `on_trade` callbacks run at full tick resolution when `throttleMs=0`.
- For large parameter sweeps or multi-month tick backtests (20M–50M+ ticks), configure Rust-side callback filters in `run`:
  - `throttleMs`: minimum milliseconds between Python callbacks per symbol (**recommended `500`–`1000` ms** for tick sweeps — delivers **5–10× speedup**);
  - `minPriceDelta`: skip callback if mid/trade price moved by less than this absolute amount;
  - `minTradeSize`: skip `on_trade` callback if trade size is below this threshold.
- **Invariant**: throttling filters *only* Python callbacks; the Rust matching engine, pending Limit/Stop/Trailing Stop orders, and liquidation checks evaluate **100% of ticks**.

---

## 2. 8 Market Rules Plugins & 3 Capital Models

All 8 market plugins execute natively in Rust with `f64::round_ties_even()` banker's rounding:

1. **CN A-shares (`CN`)**: unadjusted prices, board lots (`100/100` mainboard, `200/1` STAR, `100/1` BSE; odd-lot full sell allowed), T+1 lock (`sellable_qty`), daily price limits from Market `terms` (A/TW forced liquidation respects limit-down locks), historical sell-side stamp duty, default friction aligned with US/HK/TW (`halfSpreadBps=2.0`, `impact=0.3`). Default 1× cash, long-only; enabling `leverage > 1` or `shorting="allowed"` automatically enables `exchange.liquidation = True` unless explicitly set to `False`.
2. **US Equities (`US`)**: unadjusted prices, Reg NMS tick size (`\$0.01 >= \$1`, `\$0.0001 < \$1`), splits/dividends/reverse-split cash-in-lieu, default commission `\$0.005/share` (`\$1` min, `1%` cap; replaced by explicit `commissionBps`), stock margin & shorting.
3. **HK Equities (`HK`)**: per-stock `board_lot`, 3-phase HKEX dynamic tick spread table, currency-aware minimum commission (`HKD: 18`, `CNY: 15`, `USD: 2.25`), cumulative daily HKD stamp duty (dual-counter USD/CNY trades convert notional to HKD before computing stamp duty, rounded up to whole HKD).
4. **TW Equities & ETFs (`TW`)**: unadjusted prices, 1,000-share board lots (`oddLotSellOnly=True`, `oddLotSellAll=True` for full residual odd-lot liquidation), T+2 settlement with same-day resale (`sellAfterTradingDays=0`, no T+1 lock), 2-phase TWSE/TPEx Art. 62 left-closed right-open `[lo, hi)` tick table (`<10: 0.01`, `<50: 0.05`, `<100: 0.1`, `<500: 0.5`, `<1000: 1`, `>=1000: 5` through `2027-07-04`; `>=500: 1` from `2027-07-05`; ETF/REIT/ETN `<50: 0.01`, `>=50: 0.05`), daily price limits on `equity` (common/preferred/TDR: `±10%` from `2015-06-01`, `±7%` prior, first 5 IPO days unlimited; `fund`/ETF/REIT/ETN not limit-gated in Phase 1), sell-only STT (`0.3%` equities, `0.1%` ETF/REIT/ETN/TDR; day-trade 0.15% & bond ETF 0% exemption noted in `limitations`), statutory commission cap `14.25 bps` with currency-aware minimum (`TWD: 20`, `USD: 1`, `CNY: 5`), default capital `5,000,000 TWD` (foreign-currency counters use currency defaults such as `10,000 USD`), default benchmark `TW:0050.TW`, stock margin & shorting.
5. **Crypto Spot (`CRYPTO_SPOT`)**: 24/7 calendar, fractional sizes, real venue `terms.fees` (maker/taker) unless manually overridden, default 1× cash (enabling `leverage > 1` or `shorting="allowed"` auto-enables `liquidation=True`).
6. **Linear Crypto Perpetuals (`CRYPTO_PERP`)**: 24/7 margin wallet, real venue `terms.fees`, timestamped funding settlements, `last`/`mark`/`index` stop triggers, cross-margin liquidation, `net` and `dual_side` position modes.
7. **Public FX & Precious Metals (`FX`)**: Dukascopy FX/metal pairs (including `FX:XAUUSD`, `FX:XAGUSD`), `FX_24_5` New York 17:00 rollover calendar, margin wallet, real Bid/Ask tick spread (no overnight swap simulation; use MT5 CFD for swap).
8. **MT5 CFD (`MT5_CFD`)**: full Market `terms.cfd` integration (`contractSize`, `point`, `tickSize`/`tickValue`, `volumeMin`/`Step`/`Max`, `marginRate`/`marginHedged`, all 9 MQL5 `swapMode` values `0`–`8`, `swapRollover3Days`, 5-branch deposit-currency FX conversion), supporting `net` and `ticket` position modes. Passing explicit `costs.halfSpreadAbs = 0.0` is authoritative (zero spread); leaving it unset uses broker `cfd_spread_points`.

### 3 Capital Models & Hedged Margin
- **`cash`**: CN and Crypto Spot defaults (1×, no borrowing).
- **`margin_wallet`**: Crypto Perp, FX, and MT5 CFD. Hedged margin mode configured via `run.hedgedMarginMode`: `"larger_leg"` (default, uses `SYMBOL_MARGIN_HEDGED` / larger leg) or `"both_legs"` (gross margin on both sides).
- **`stock_margin`**: US, HK, TW, and leveraged/shorting CN (locked short proceeds, margin loan interest, short borrow fee, configurable MMR defaults 25% long / 30% short).
- **Multi-currency accounting**: one account base currency (`run.currency`); all fills, PnL, fees, taxes, funding, swap, and dividends convert causally via point-in-time FX rates.

### Cost Units & Venue Fee Defaults
- `*Bps` fields are basis points (`5` = 0.05%).
- `*Pct` fields are percent (`0.05` = 0.05% for `feePct`/`makerPct`; `4` = 4% annual for `riskFree: {basis:"fixed", pct:4}`).
- For crypto exchanges (OKX, Gate, Kraken, Hyperliquid, Binance, Bybit, etc.), real venue `terms.fees` (`maker`/`taker`) apply automatically whenever `costs.feePct` / `costs.makerPct` are not manually overridden.

### Missing Market `instruments.terms` Policy
- **Hard-block core scale-distorting specs** (`ContractError("unavailable")`, `details.code == "missing_instrument_spec"`):
  - `MT5_CFD` missing broker `contractSize` (or `tickValue` flagged unavailable) -> connect and open MT5 once to cache broker specs or supply a manual override.
  - `CRYPTO_PERP` missing `contractMultiplier` when flagged unavailable or on non-1:1 contract venues (OKX, Gate, KuCoin, Bitget, Deribit, etc.) -> refresh Market metadata before running.
- **Hidden non-sidebar specs** (HK `boardLot`, missing `priceIncrement`, MT5 unavailable `swap` rates / `swapRollover3Days`): never pop noisy warning banners; defaults are recorded transparently in `sections.settings.specFootnotes`.

---

## 3. Parameter Sweep, Continuous Walk-Forward & Tick Verification

- **Parameter Sweep**: validate with `quant.validate_object {mode:"sweep", objectId, axes}` and execute via `quant.start_run {mode:"sweep", objectId, axes, metric:"sharpe"}`. Multi-process workers share zero-copy shared memory (bars) or 32-byte-aligned read-only `mmap` files (ticks). Expand a winning cell with `quant.analyze_run {kind:"expand_cell", runId, cell}` before publishing or inspecting its full report.
- **Verify Run or Cell on Real Ticks**: `quant.analyze_run {kind:"verify_on_ticks", runId, cell?, tickKind:"quotes"|"trades", autoFillTicks?:false}` replays a single bar run or sweep cell on real tick data. Single runs write `analyses/verify_on_ticks.json` and sweep cells write `cells/<cell>/analyses/verify_on_ticks.json` without overwriting `report.json`; read via `quant.read_run {runId, part:"verify_on_ticks", cell?}`.
- **Continuous Carried-Position Walk-Forward**:
  - Supports `unit: "hour" | "day" | "week" | "month"` with `trainLength`/`testLength` (legacy `trainMonths`/`testMonths` accepted) and `warmupBars` or `warmupDuration` (e.g. `"2h"`, `"1d"`), for both bar and pure-tick strategies.
  - Across OOS window handoffs, Quant preserves cash, positions, cost basis, CN T+1 `sellable_qty`, peak equity, and protective SL/TP orders attached to carried positions while cancelling unrelated stale resting orders.
  - Short intraday / `unit="hour"` windows automatically switch to equidistant sub-daily return bucketing so Sharpe/DSR/lookahead stay well-defined on single-day spans.
- **Follow-up Analyses & Diagnostics**:
  - `quant.analyze_run`: `lookahead`, `by_year`, `strategy_cost_sensitivity`, `expand_cell`, `verify_on_ticks`.
  - `quant.read_run(part:"monte_carlo")`: pure-memory trade-order permutation simulation.
  - Report diagnostics include `summary.tiles.rejected`, `orders.rejectedByReason`, `trades.byEntryTag`, `account.minMarginLevelPct`, full execution metadata & `specFootnotes` in `settings`, and full `fills` + `ledger` tables via `quant.read_run_table`.

---

## 4. Runtime Environment

Quant runs Python 3.13. The host `.venv` provides core scientific packages; install extra packages into an isolated overlay via `quant.install_packages` without modifying the host `.venv`. Shared helpers live in `<userDir>/common`. Runs freeze source code, common helpers, pinned snapshot versions, data freeze ID, Python environment, `engineBuildId`, and calculation version (`calcEpoch`, current `2`; older completed runs and published non-import snapshots expose `legacyCalc: true` and are never rewritten in place).
