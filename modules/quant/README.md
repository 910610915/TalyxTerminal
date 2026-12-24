# Quant

Quant provides four research workflows: **Signal** research measures whether scores predict forward returns, **Allocation** determines portfolio weights across assets or published strategies, **Strategy** backtesting simulates bar-level orders and accounts, and **Notebook** supports interactive exploration and run review. Completed runs can be inspected on their own and manually published as immutable snapshots when ready to reuse. Quant does not connect to live brokerage execution.

## Editing, Running, and Reviewing

Strategy, Signal, and Allocation workbenches share a **Work / Results** view switch and a left-hand section directory for report navigation, with separate controls for single-instrument replacement and multi-instrument lists. Home, All Objects, Notebook, Library, Packages, and read-only projectless reports keep their own dedicated layouts. Report charts use the platform's module-neutral analytical palette tokens `--tx-plot-*` (`--tx-plot-1..6`, `--tx-plot-order-1..4`, `--tx-plot-ref`, `--tx-plot-neutral`, `--tx-plot-wash`, synced to SDK for both dark and light themes and isolated from Chart's `--tx-series-*`), while directional PnL and drawdowns follow the user's up/down color preference.

### Stratified Capability Registry (`capabilities.py`)

Quant separates market-data structure from per-workbench admission through a two-tier capability registry:

- **Asset/data capability layer:** Derives market identity, matching mechanics, corporate actions, volume semantics, cost items, and available formula fields from Market instrument metadata and trading terms; unknown equity markets are rejected explicitly rather than silently falling back to US equities.
- **Workbench capability layer:** `freeze` admits any valid bar- or tick-bearing instrument; `Signal`, `Allocation`, and `Notebook` support CN/HK/US/TW equities, indices/rates, FX, crypto, tokenized equities, and MT5 CFDs for return research; `Strategy` admits **8 market rule sets** — CN/HK/US/TW equities & ETFs, crypto spot, linear crypto perpetuals, all 13 Dukascopy FX/precious-metal pairs, and MT5 CFDs (plus exchange tokenized equities), while explicitly excluding indices/rates, Yahoo `=F`/`=X`, and inverse/delivery/option crypto contracts. The registry drives search filtering, settings visibility, backend-authored timeframe options, cross-market parameter pruning, formula preflight checks, on-demand `industry`/`shares`/financial fetching, and report row/column projection.

| Goal | Action | Scope |
| --- | --- | --- |
| Adjust the next experiment | Edit the object's mode, parameters, upstream snapshot versions, and project files in **Work** | Saving updates only the current object. Switching modes preserves hand-written files. Only formula signals support equivalent conversion to code (optionally as a copy). |
| Inspect an experiment | Select a run in **Results** (and a completed grid cell for parameter sweeps) | Summary metrics, comparisons, and reports read from the selected run. Review notebooks bind to a run in the same workspace via `fromRun` and optional `cell`. |
| Restore an earlier run | Choose **Apply run** | Restores editable settings, mode, upstream bindings, and restorable project text files; lists shared-code differences, extra files, and binary files without overwriting them. |
| Reuse research outputs | Publish a run to the global snapshot **Library** | Creates a new version with its own value table and provenance. Downstream research stays pinned to its chosen version until explicitly switched. |

Each object's `version` and `projectDigest` identify its edit baseline. When integrated with Developer, replacing project files also verifies shared editor buffers and on-disk versions so unsaved edits are never overwritten silently.

Every formal run records its workspace, object version, parameters, project and shared code, Python environment, and upstream snapshot versions at submission time, then attaches the frozen market-data manifest and effective settings after fetching. `read_run(part="materials")` inspects the recorded inputs, and `read_run(part="chartLayer")` passes Signal and Strategy overlays to Chart.

- **Lifecycle.** Queued, preparing, and running jobs can be cancelled (`cancel_requested` transitions to `completed`, `failed`, `cancelled`, or `interrupted`). Unfinished runs are marked `interrupted` after an application restart.
- **Python runtime.** Quant runs on the unified Python 3.13 environment. Shared code and `requirements.txt` live under `<userDir>/common`. Installing extra packages via `install_packages` creates an isolated overlay environment via `ctx.environments` without modifying the host `.venv`.
- **Resource scheduling.** Signal, Allocation, and Strategy compute and post-run analyses share one execution queue with memory reservations capped at half of physical RAM based on frozen data dimensions.
- **Lookahead check.** `analyze_run(kind="lookahead")` truncates data and reruns to test whether future data altered earlier outputs, reporting whether differences were found, checkpoints matched, evidence was insufficient, or execution failed.

## Data, Timing, and Missing Bars

Bars, trading terms, historical index constituents, industries, corporate actions, and exchange calendars come from Market's public contract. Watchlists can be copied into cross-workspace research pools. Code universes define `select_universe(as_of, candidates, facts)` in `universe.py` (backward compatible with the legacy 2-argument signature), where `facts` exposes a strict no-lookahead `MarketFactsView` with `shares`/`st`/`fx` frozen on demand; the function returns instrument IDs visible as of that timestamp.

- **Market-data freezes.** Each `freezeId` references a shared read-only manifest recording instrument identities, ranges, source revisions, and file digests. Raw OHLCV, turnover, and adjustment multipliers are stored by partition alongside terms, funding rates, reference prices, and FX rates as needed; identical freezes are reused without mutating prior versions.
- **Time semantics.** Open and close timestamps follow each instrument's timezone, trading-day boundary, and exchange calendar, separating observation time, availability time, decision time, and fill time. Fixed end dates stay fixed; selecting "Until latest" advances `resolvedUntil` as new bars arrive.
- **Trading halts and delistings.** Regular market closures are not treated as missing data. Missing prices can be valued at the last valid price without fabricating fills. After 20 consecutive expected trading days of missing prices without a delisting record, Strategy freezes valuation and halts daily financing charges while Signal and Allocation exclude the symbol from that point forward. Real delistings settle at the last valid post-event close.

## Snapshot Library

Signals publish cross-sectional scores (for multi-factor blends, tabular ML models, or strategies); Strategies publish net daily returns (for Allocation); Allocations publish period weights. Downstream inputs pin an explicit `versionId`. Imported strategy returns also record currency, trading calendar, and fee basis.

- **Point-in-time reads.** Historical queries filter by `date` or `start`/`end` and accept `asOf` (`availableAt <= asOf`) to reproduce what was known at the time. Active decisions also enforce membership and `validUntil` expiry.
- **Updates and deletion.** Updating a version reruns from the chosen parent version (`baseVersionId`) keeping settings, code, environment, and upstream bindings while incorporating revised market data. Before deleting a version, inspect `read_library(part="delete_impact", versionId=...)`; active objects, in-flight tasks, and dependent rerunnable versions block deletion.
- **CSV / Parquet import.** Supports importing external Signal scores or Strategy daily returns with explicit column mapping, timezone, calendar, availability time (`availableAt` or `openAt`/`closeAt`), and symbol disambiguation.

## Reading Reports

### Signal Research

Formula, Multi-Factor, Tabular ML, and custom `signal.py` (`compute(data)`) modes share the same filtering and evaluation pipeline (membership, listing age, suspensions, liquidity, cross-sectional processing) and read-only batch formula evaluation (`evaluate_formulas`, 1–200 formulas). Zero-volume FX instruments are not misclassified as halted, suspended stocks are not filled under `next_open_to_next_open`, and small pools are not wiped by default liquidity filters. `ResearchData` and `SignalPanel` use unified forward-adjusted prices with layered transaction/reporting FX conversion, 37 standardized point-in-time financial & dynamic valuation metrics (`$pe_ttm`…`$roe_ttm`, plus up to 20 `$raw_fin.<alias>` aliases) shared with Market Screener, `filingDateMode` (`strict` / `statutory_lag`), and `cacheOnly` support. Formula mode supports 47 operators; Alpha158 provides 157 features (excluding VWAP0). Tabular ML fits preprocessing strictly on the training split, separates train, validation, and test splits by label realization time, and supports custom `labelFormula` with consistent per-window and summary IC statistics.

- **Predictive diagnostics.** Lag and holding horizon are measured in bars (`close_to_close` or `next_open_to_next_open`), with Rank IC (requiring at least 3 valid varying pairs), ICIR, quantile spreads, and historical cross-section inspection.
- **Simulated portfolio.** Long-short portfolios allocate 50% NAV per side across overlapping holding-period cohorts, netting expiring and new positions per symbol before applying trading and borrow costs.

### Portfolio Allocation

Supports daily instruments, published Strategy return snapshots, workspace Strategy references, mixed pools, and custom `allocation.py` (`weights(returns_window, prev_weights, ctx=None)`). Market data uses total-return adjustment (silently stripping legacy `data.adjustment`). Decisions use only point-in-time data and execute at the next shared tradable close across `daily`, weekly, monthly, quarterly, or annual rebalance schedules. Supports holding cash (`sum(w) <= net`, accruing 0% unless a risk-free rate is configured), retains zero-variance/flat strategies without dropping them, and locks only halted symbols during single-symbol halts. Referencing a workspace Strategy pins its latest completed `single` run (`resolvedRunId`) with copy rebinding and delete protection, requiring the referenced Strategy to be published before publishing the Allocation snapshot. A preset "Allocation snapshot → Strategy" template automatically inherits the upstream pool, date range, and frequency.

- **14 built-in methods.** Minimum risk, maximum ratio, maximum utility, maximum return, risk parity, group risk budgets, maximum diversification, and benchmark tracking support planned turnover limits; HRP, HERC, and Schur support single-asset bounds; equal weight, inverse volatility, and NCO take no single-asset bounds (see `read_object(part="options")`).
- **Turnover and costs.** Planned turnover is half the sum of absolute weight changes from drifted non-cash weights (initial funding from cash is exempt from the turnover cap while still incurring transaction costs). Default costs are 0 bps for strategy sleeves, 5 bps for equities/funds/bonds, and 10 bps for other groups.

### Strategy Backtesting

Strategies are written as Python classes in `strategy.py` and executed by a compiled native Rust core (`crates/talyx_quant_engine`, loaded only inside isolated worker subprocesses) supporting multi-market, multi-calendar, and multi-currency portfolios across **8 market rule sets**: China A-shares, Hong Kong equities, US equities & ETFs, Taiwan equities & ETFs, crypto spot, linear crypto perpetuals, all 13 Dukascopy FX/precious-metal pairs, and **MT5 CFDs** (plus exchange tokenized equities).

- **Multi-granularity & tick-level execution.** Supports `1s`–`1d` bars (`on_bars`/`on_bar`), real Bid/Ask quotes (`on_tick`), trade ticks (`on_trade`), timers (`on_timer`), and lookahead-free multi-timeframe aggregation (`on_aggregated_bar`), with orthogonal `ohlc` / lower-timeframe `magnifier` / real `tick` intrabar modes, `net` / `dual_side` / `ticket` position accounting, all 23 built-in indicators (`ctx.indicators`) aligned across bar and tick modes, causal `ctx.signals`, strict PIT `ctx.fundamentals`, trailing stops, Post-Only, OCO, bracket orders, order latency, and single-run/sweep/walk-forward `verify_on_ticks` verification. Statutory trading rules are consumed from Market `instruments.terms` as the single source of truth; streaming Parquet reports deliver large trade sets to Chart via viewport-sliced markers.
- **Multi-currency accounting, rules, and MT5 CFDs.** A single base-currency cash pool converts fills, PnL, commissions, taxes, funding, overnight swaps, and dividends using causal point-in-time FX rates (with currency-aware default capital such as `1,000,000 JPY`, `100,000 CNY/HKD`, or `1 BTC` and true trading-day annualization). `MT5CfdRules` integrates Market `cfd` specifications (`contractSize`, `tickSize`/`tickValue`, `volumeMin/Step/Max`, `spread`, `marginRate`, all 9 MQL5 `swapMode` variants, and triple-swap day) with cross-currency `tickValueCurrency` and `currencyMargin` conversion. Margin accounts round opening legs symmetrically to affordable quantity; `rebalance_weights` defaults to `close_missing=True`; `RebalanceTable` reports `actual`, `unfilled`, and `skipped` rows accurately.
- **Intraday risk metrics and short samples.** Tracks bar-level equity, intraday maximum drawdown, peak exposure, and peak margin utilization, removing the legacy 60-trading-day cutoff so short samples compute complete metrics and sweep rankings (with a light short-sample tag).
- **Validation and continuous carried-position Walk-Forward.** Single runs report PSR; parameter sweeps estimate effective independent trials for DSR; lightweight sweep cells can be expanded with `analyze_run(kind="expand_cell")` before publishing. Walk-Forward validation supports `day` / `week` / `month` window units (backward compatible with legacy `trainMonths`/`testMonths`, enforcing `known_times_ns[tr_e - 1] <= open_times_ns[te_s]`) with **continuous carried-position compounding**: at each fold boundary `te_s`, real account cash, positions, cost basis, and A-share T+1 `sellable_qty` carry over without forced liquidation, stale resting orders cancel, and the newly selected parameters warm up on `[te_s - warmup, te_s)` before taking over live positions—producing a complete `report.json`, full `trades`/`orders`/`fills`, Chart buy/sell markers, run comparison, `by_year`, `cost_sensitivity`, and `lookahead`.

### Notebook

Runs a Python 3.13 kernel pre-importing `talyx_quant as q` (`q.data`, `q.run`, `q.backtest(StrategyClass, ...)` running `ClockEngine` in-process on `freeze_bars` with full closure/cell-variable support and returning a standard `RunHandle`, `q.evaluate_signal(...)`, `q.show_in_chart(...)` sending series or events to Chart research layers with `FileRef` support for large layers, `q.allocate`, `q.library.read`, `q.library.publish`). Notebook cells can be previewed and extracted into standalone Signal, Allocation, or Strategy objects.

## Public Contract and Data Format

The [public contract](public/contract.json) is generated from code. See [GUIDE.md](GUIDE.md) for all 26 public actions, and [docs/strategy.md](docs/strategy.md), [docs/market_rules.md](docs/market_rules.md), [docs/research.md](docs/research.md), and [docs/migration_pine_mql5.md](docs/migration_pine_mql5.md) for authoring and migration guides.

Quant's current `data_format` is `7` and migrates existing user data automatically on startup:

- **Format 3** archives legacy v0.2/v0.3.4 scripts, notebooks, database formulas, library value tables, metadata, and frozen source snapshots into `<userDir>/archive-v0.3/` with a checksummed `manifest.json` (preserving any unarchived originals safely in `retained-v0.3/`).
- **Formats 4 and 5** retain existing rebuilt studies, results, and freezes in place while adding project edit records, review notebook bindings, return units on legacy strategy snapshots, and monotonic library version counters.
- **Format 6 (`v0.3.90`)** performs a non-destructive in-place compatibility upgrade that normalizes deprecated fields and cross-market residual keys in existing objects, runs, and snapshots without ever modifying existing `freeze.sqlite3` or `info.json` files (preserving SHA-256 `keyHash`), while legacy walk-forward reports and rebalance tables degrade gracefully in the UI.
- **Format 7 (`v0.4.0`)** fills explicit default execution fields (`eventMode="bars"`, `intrabar="ohlc"`, `positionMode="net"`, `latencyMs=0`) on existing strategy objects while leaving all v1/v2 freezes, historical reports, and snapshots untouched.
