# Quant

Quant provides four research workflows: **Signal** research measures whether scores predict forward returns, **Allocation** determines portfolio weights across assets or published strategies, **Strategy** backtesting simulates bar-level orders and accounts, and **Notebook** supports interactive exploration and run review. Completed runs can be inspected on their own and manually published as immutable snapshots when ready to reuse. Quant does not connect to live brokerage execution.

## Editing, Running, and Reviewing

Strategy, Signal, and Allocation workbenches share a **Work / Results** view switch and a left-hand section directory for report navigation, with separate controls for single-instrument replacement and multi-instrument lists. Home, All Objects, Notebook, Library, Packages, and read-only projectless reports keep their own dedicated layouts.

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

Bars, trading terms, historical index constituents, industries, corporate actions, and exchange calendars come from Market's public contract. Watchlists can be copied into cross-workspace research pools. Code universes define `select_universe(as_of, candidates)` in `universe.py` and return instrument IDs visible as of that timestamp.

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

Formula, Multi-Factor, Tabular ML, and custom `signal.py` (`compute(data)`) modes share the same filtering and evaluation pipeline (membership, listing age, suspensions, liquidity, cross-sectional processing). Formula mode supports 47 operators; Alpha158 provides 157 features (excluding VWAP0). Tabular ML fits preprocessing strictly on the training split and separates train, validation, and test splits by label realization time.

- **Predictive diagnostics.** Lag and holding horizon are measured in bars (`close_to_close` or `next_open_to_next_open`), with Rank IC (requiring at least 3 valid varying pairs), ICIR, quantile spreads, and historical cross-section inspection.
- **Simulated portfolio.** Long-short portfolios allocate 50% NAV per side across overlapping holding-period cohorts, netting expiring and new positions per symbol before applying trading and borrow costs.

### Portfolio Allocation

Supports daily instruments, published Strategy return snapshots, mixed pools, and custom `allocation.py` (`weights(returns_window, prev_weights, ctx=None)`). Decisions use only point-in-time data and execute at the next shared tradable close.

- **14 built-in methods.** Minimum risk, maximum ratio, maximum utility, maximum return, risk parity, group risk budgets, maximum diversification, and benchmark tracking support planned turnover limits; HRP, HERC, and Schur support single-asset bounds; equal weight, inverse volatility, and NCO take no single-asset bounds (see `read_object(part="options")`).
- **Turnover and costs.** Planned turnover is half the sum of absolute weight changes from drifted non-cash weights (initial funding from cash is exempt from the turnover cap while still incurring transaction costs). Default costs are 0 bps for strategy sleeves, 5 bps for equities/funds/bonds, and 10 bps for other groups.

### Strategy Backtesting

Strategies are written as Python classes in `strategy.py` targeting a single market, calendar, and settlement currency across China A-shares, Hong Kong equities, US equities, crypto spot, linear crypto perpetuals, and standard FX/precious-metal bars (inverse contracts, delivery futures, and MT5 CFDs are not supported).

- **Execution clock and account.** Indicators register during initialization. Market opens handle day rollovers, corporate actions, boundary funding, gaps, and resting orders; intraday fills follow reachable OHLC paths (conservative adverse-first ordering for existing positions); end-of-bar closes trigger decisions whose new market orders execute on the next tradable bar at the earliest. Matching uses unadjusted prices with point-in-time adjusted indicators, per-market commission/stamp-duty rules, and financing/funding accounting.
- **Validation.** Single runs report PSR; parameter sweeps estimate effective independent trials for DSR; lightweight sweep cells can be expanded with `analyze_run(kind="expand_cell")` before publishing; walk-forward validation stitches out-of-sample daily returns with independent warmup per fold.

### Notebook

Runs a Python 3.13 kernel pre-importing `talyx_quant as q` (`q.data`, `q.run`, `q.backtest`, `q.allocate`, `q.library.read`, `q.library.publish`). Notebook cells can be previewed and extracted into standalone Signal, Allocation, or Strategy objects.

## Public Contract and Data Format

The [public contract](public/contract.json) is generated from code. See [GUIDE.md](GUIDE.md) for all 25 public actions, and [docs/strategy.md](docs/strategy.md) / [docs/research.md](docs/research.md) for authoring examples.

Quant's current `data_format` is `5` and migrates existing user data automatically on startup:

- **Format 3** archives legacy v0.2/v0.3.4 scripts, notebooks, database formulas, library value tables, metadata, and frozen source snapshots into `<userDir>/archive-v0.3/` with a checksummed `manifest.json` (preserving any unarchived originals safely in `retained-v0.3/`).
- **Formats 4 and 5** retain existing rebuilt studies, results, and freezes in place while adding project edit records, review notebook bindings, return units on legacy strategy snapshots, and monotonic library version counters.
