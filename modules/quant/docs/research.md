# Writing Signal, Allocation, and Notebook Code (`talyx_quant`)

Research runs on Python 3.13 (host interpreter unless extra packages are added). Inspect packages via `quant.read_resources {part:"packages"}`; install into an isolated overlay via `quant.install_packages {mode:"add_requirements", requirements:[...]}` or `mode:"from_common_file"` (`<userDir>/common/requirements.txt`). New runs/kernels pick up overlays; existing kernels need restart. `%pip`/`!pip`/`%conda` are blocked.

> **pandas 3.0**: use `DatetimeIndex.as_unit("ms"|"ns").asi8` (never bare `.asi8`); check strings with `pd.api.types.is_string_dtype` (never `dtypes == object`).

---

## Save, Validate, Run

- Entry files: `signal.py`, `allocation.py`, `universe.py` (optional code universe), `notebook.ipynb`.
- Read `quant.read_object` first and pass `version` (`expectedVersion`) + `projectDigest` (`expectedProjectDigest`) to `quant.update_object` or `quant.write_cell`; reread on conflict.
- Formula-to-code: `quant.create_object {kind:"signal", copyOf, writeAsCode:true}` creates a code copy; `quant.update_object {..., writeAsCode:true}` converts in place without clobbering handwritten code. Multi-factor/tabular ML do not convert from one formula.
- Validate via `quant.validate_object {mode:"formula"|"code"|"universe"|"signal_inputs"|"sweep"|"notebook_extract", ...}`. Run via `quant.start_run {mode:"single"|"sweep", objectId, ...}`. On `payment_required` (402), no failed run is recorded — run `market.estimate_fetch` + `market.fetch(billing="paid", maxCostUsd=...)`, then retry.
- Literal parameter declarations (`q.param`, `q.choice`, `q.table`, `q.pick`) belong at module scope or in callbacks.
- **Code universe (`universe.py`)**: set `data.universe="code"`, provide `data.candidates` (`symbols`|`list`|`index`), define `select_universe(as_of, candidates, facts)` (2-arg compatible). `as_of` is UTC; `facts` is causal `MarketFactsView` (`shares`/`st`/`fx`). Return unique `row["instrumentId"]` values in `candidates`.
- Lookahead check: `quant.analyze_run {kind:"lookahead", runId}`.

---

## 1. Signal Research (`kind: "signal"`)

`formula`, `multi_factor`, `tabular_ml`, and `code` (`signal.py`) share the frozen bar panel, universe filters, causal FX, and evaluation engine.

- Per cross-section, membership, listing age, halts (zero-volume FX not marked halted), CN ST/*ST (`run.filters.excludeSt`, default `true`, CN only), and liquidity filters run before ranking/neutralization. Ties take average rank.
- Delay/holding count source bars. `returnClock`: `close_to_close` or `next_open_to_next_open` (skips halted stocks). `run.costBps`: one-way bps; `run.borrowPct`: annual short-borrow % (skipped on perpetuals).
- **Execution rules (`run.*`)**:
  - `portfolioMode`: `"auto"` (CN A-shares & crypto spot -> `"long_only"`; shortable US/perps -> `"long_short"`), `"long_short"`, or `"long_only"` (reports Top Group net return, equal-weight benchmark, excess return, IR; keeps L/S as reference).
  - `includeFunding` (default `true`): settles bidirectional perp funding over `(entry_time, exit_time]` at mark price (bar close fallback), reported in `fundingCost`.
  - `includeStampDuty` (default `true`): applies Market historical `stock.taxes` (CN sell 10/5 bps, HK tiered two-sided, TW 30/10 bps; ETF rules), reported in `stampDutyCost`.
  - `enforcePriceLimits` (default `true`): enforces CN/TW `rawLower`/`rawUpper` locks (limit-up blocks buys; limit-down defers sells).
  - **Missing rule extras**: reusing an older freeze lacking required `st`/`limits`/`funding` auto-hydrates them in memory from local cache/free sources (no freeze hash mutation; skipped on `cacheOnly:true`; never triggers paid fetches) and fails with `ContractError("unavailable")` if the source lacks the data.
- Check `predictedDays`, `labelledDays`, `pairedPeriods`, `validIcDays` (rank IC needs >=3 varied pairs). Cohorts open `1/H` (`1/(2H)`/side L/S) each period; fees apply on net traded notional; borrow accrues on non-perp short exposure. Annualized returns use geometric CAGR with `shortSample: true` flagged below 60 trading days; Newey-West t-stats automatically apply overlap-aware Bartlett bandwidth (`4*(holding-1)` floor, capped for small samples) while preserving NaN spacing.
- Cross-section table: `quant.read_run_table {runId, table:"crossSection", date:"2024-06-14"}`. Published signal snapshots exclude forward labels and enforce `availableAt <= asOf` and exclusive `validUntil`. Completed runs and snapshots record `calcEpoch` (`2` current; older runs expose `legacyCalc: true`).
- **Batch screening (`quant.evaluate_formulas`)**: evaluate 1–200 formulas against a `freezeId` or inline `data` (`cacheOnly`, `portfolioMode`, `includeFunding`, `includeStampDuty`, `enforcePriceLimits`, `filters.excludeSt`), returning ranked IC/ICIR/NW-t/BH-FDR (`fdrQValue`, `passesFdr`)/L-S/turnover + optional rank correlation vs Library snapshots (`compareLibraryVersionIds` / `compareAllLibrarySignals`).

### Formula Fields & 47 Operators

- **OHLCV & Valuation (8)**: `$open`, `$high`, `$low`, `$close`, `$volume`, `$turnover`, `$vwap`, `$amount` (`$industry`, `$size`, `$shares` for neutralization/grouping). `$vwap` = `(raw_turnover / raw_volume) * (adj_close / raw_close)`, strictly `NaN` when real `turnover` is missing or outside `[low, high]`.
- **37 PIT Fundamentals (`knownAt <= barCloseAt`, stale after 195/230d quarterly or 400/510d annual)**:
  - **29 stored metrics**: `$revenue_ttm`, `$revenue_q`, `$gross_profit_ttm`, `$operating_income_ttm`, `$ebitda_ttm`, `$net_income_ttm`, `$net_income_q`, `$eps_ttm`, `$ocf_ttm`, `$fcf_ttm`, `$rd_expense_ttm`, `$dividends_paid_ttm`, `$revenue_yoy`, `$net_income_yoy`, `$eps_yoy`, `$total_assets_mrq`, `$total_liabilities_mrq`, `$book_value_mrq`, `$cash_mrq`, `$net_debt_mrq`, `$roe_ttm`, `$roa_ttm`, `$gross_margin_ttm`, `$net_margin_ttm`, `$operating_margin_ttm`, `$rd_to_revenue_ttm`, `$debt_to_assets`, `$debt_to_equity`, `$current_ratio`.
  - **8 dynamic valuation metrics** (bind `shares` & `corporate_actions`, causal FX; SEC 20-F ADRs blank #30–#36 while keeping `$dividend_yield`): `$market_cap`, `$pe_ttm`, `$pb_mrq`, `$ps_ttm`, `$pcf_ttm`, `$ev_ebitda`, `$fcf_yield`, `$dividend_yield`.
  - **`data.filingDateMode`** (`"strict"` default | `"statutory_lag"`) & **`data.rawFinancials`** (<=20 native metrics `[{"alias":"def_rev","metric":"raw:sec:us-gaap:DeferredRevenue","source":"sec","periodKind":"MRQ"}]` -> `$raw_fin.<alias>`).
  - Missing financials/shares >60s return `fill_too_large`; retry with `quant.start_run(..., autoFillFinancials=true)` to fetch free batch automatically.
- **Order Flow & Spread (4)**: `$buy_volume`, `$sell_volume`, `$delta` (`$buy_volume - $sell_volume`), `$spread` (`NaN` if absent).
- **Perpetual Derivatives (`knownAt <= closeAt`)**:
  - Reference & funding (auto-frozen): `$funding_rate`, `$mark_open`/`$mark_high`/`$mark_low`/`$mark_close`, `$index_open`/`$index_high`/`$index_low`/`$index_close`, `$premium` (`$premium_close`) and `$premium_open`/`$premium_high`/`$premium_low`/`$premium_close` (Binance native; others derive `(mark - index) / index`).
  - Positioning & ratios: `$open_interest`, `$open_interest_value` (`valueQuote` USD), `$taker_volume`, `$long_short_account_ratio`, `$long_account_ratio`, `$short_account_ratio`, `$top_trader_account_ratio`, `$top_trader_long_account`, `$top_trader_short_account`, `$top_trader_position_ratio`, `$top_trader_long_position`, `$top_trader_short_position`.
  - Liquidation flow (bar-aligned Parquet sidecar, strict `liq_open >= bar_open and liq_close <= bar_close`; `0.0` on quiet covered bars vs `NaN` on uncovered/coarser bars): `$liq_long`, `$liq_short`, `$liq_total` (`long + short`), `$liq_net` (`short - long`), `$liq_count` (`tickCoveredSpans` only; `NaN` for periodic aggregators).
- **CN A-Share Rules & Margin**: `$is_st` (`1.0`/`0.0`/`NaN`); T+1 15:00 CST `$margin_balance`, `$margin_buy`, `$margin_net_buy`, `$short_balance`, `$margin_total`.
- **Custom Derived Series (`data.derivedSeries`)**: `[{"provider":"demo","key":"alpha","scope":"instrument"|"global"}]` -> `$derived.<provider>.<key>` (or `$derived.<alias>`).
- **47 Operators**:
  - Time-series (24): `Ref`, `Mean`, `Sum`, `Std`, `Var`, `Skew`, `Kurt`, `Max`, `Min`, `Med`, `Mad`, `Slope`, `Rsquare`, `Resi`, `Rank` (`[0,1]`), `Count`, `EMA`, `WMA`, `IdxMax`, `IdxMin`, `Delta`, `Quantile`, `Corr`, `Cov`.
  - Cross-sectional (5): `CSRank`, `CSZScore`, `CSDemean`, `IndRank`, `Neutralize`.
  - Math/logic (16): `Abs`, `Log`, `Sign`, `Power`, `If`, `Greater`, `Less`, `Gt`, `Ge`, `Lt`, `Le`, `Eq`, `Ne`, `And`, `Or`, `Not`.
  - Other (2): `ChangeInstrument`, `TResample`.
- **Alpha158 (157 cols)**: fixed (`VWAP0` excluded).
- **Multi-Factor (`mode:"multi_factor"`)**: `params.inputs` (`[{"versionId":"..."}]`); `equal`, `rolling_ic`, or `rolling_icir` (settled labels only).
- **Tabular ML (`mode:"tabular_ml"`)**: built-in `lightgbm`, `linear`, `ridge`, `lasso`; optional on-demand `xgboost`, `catboost` (check via `quant.optional_packages.status`; uninstalled raises `optional_package_missing` without failed run). Fold-scoped preprocessing, settlement-isolated splits, optional `params.labelFormula`.

### Custom Signal Code (`mode: "code"`, `signal.py`)

`compute(data)` receives a `ResearchData`-like panel with `.open`, `.high`, `.low`, `.close`, `.volume`, `.raw_close`, `.raw_volume`, `.turnover`, `.vwap`, `.amount`, `.size`, `.shares`, `.industry`, `.buy_volume`, `.sell_volume`, `.delta`, `.spread`, `.funding_rate`, `.mark_*`, `.index_*`, `.premium*`, `.open_interest`, `.open_interest_value`, `.taker_volume`, `.long_short_account_ratio`, `.long_account_ratio`, `.short_account_ratio`, `.top_trader_*`, `.liq_long`, `.liq_short`, `.liq_total`, `.liq_net`, `.liq_count`, `.is_st`, `.margin_*`, `.short_balance`, `.fundamentals`, `.extra(name)`, `.derived(provider, key)`, `.formula("...")`, `.library(name)`:

```python
import talyx_quant as q

WINDOW = q.param("window", 20, min=2, max=250, step=1, label="Lookback")


def compute(data):
    """Return a wide (date x asset) DataFrame of causal cross-sectional scores."""
    mom = data.close.pct_change(WINDOW, fill_method=None)
    imbalance = data.delta / data.volume.replace(0.0, float("nan"))
    return q.ops.CSRank(mom) + 0.25 * q.ops.CSRank(imbalance.fillna(0.0))
```

---

## 2. Portfolio Allocation (`kind: "allocation"`)

`mode:"standard"` or `mode:"code"` (`allocation.py`) on daily `split_dividend` prices. Mix `data.symbols` with `params.pool` referencing published `strategy_returns` snapshots (`{"versionId":"...","group":"Strategies"}`) or workspace strategies (pinned via `resolvedRunId`; publish before publishing allocation).

### Standard Methods & Units

Check `quant.read_object {objectId, part:"options"}` for exact support:
- **14 methods**: bounds + group limits + `max_turnover`: `min_risk`, `max_ratio`, `max_utility`, `max_return`, `risk_parity`, `risk_budget`, `max_diversification`, `benchmark_tracking`; individual bounds only: `hrp`, `herc`, `schur`; no bounds/turnover caps: `equal_weight`, `inverse_volatility`, `nco`.
- Weights, exposures, risk budgets, `max_turnover` in **percent**; one-way group fees in **bps** (`0`–`500`; defaults: 0 Strategies, 5 Stocks/Bonds/Funds, 10 other). Own uninvested cash earns 0% unless `riskFree` is set (short proceeds earn no interest).
- **Borrow, margin interest & perp funding**: when `short_cap > 0`, `borrow_pct` (default `0.3`%/yr) accrues on non-perp short notional; when leveraged (`long_cap > 100` or `net > 100`), `margin_interest_pct` (default `6.0`%/yr) accrues on non-perp long margin borrowing `(long_notional - equity)` and closes inside Brinson attribution. Perpetuals auto-freeze `funding` when `include_funding=true` (default).
- Rebalance cadence: `daily`, `weekly`, `monthly`, `quarterly`, `yearly` (decisions at common close, execution next close; cross-TZ pools end Friday). Sweeps accept 1–2 axes (e.g. `{"name":"group_max:Stocks","values":[20,40]}`).

### Custom Allocation Code (`allocation.py`)

```python
import pandas as pd


def weights(returns_window: pd.DataFrame, prev_weights: pd.Series, ctx=None) -> pd.Series:
    """Target weights at rebalance. ctx: date, decision_at, benchmark_window, groups, prices, locked, available_budget."""
    inv_vol = (1.0 / returns_window.std().replace(0.0, float("nan"))).fillna(0.0)
    total = float(inv_vol.sum())
    return pd.Series(0.0, index=returns_window.columns) if total <= 0.0 else ctx.available_budget * inv_vol / total
```

---

## 3. Notebook Interactive SDK (`q.*`)

Notebooks run a Python 3.13 kernel with `talyx_quant` pre-imported as `q` (Rust strategy engine on `sys.path`).

### Cell Actions
1. `quant.read_object {objectId, part:"notebook"}` (follow `nextCursor`).
2. `quant.write_cell {objectId, expectedVersion, expectedProjectDigest, op:"add"|"replace"|"delete"|"move", ...}`.
3. `quant.run_cell {objectId, cellId, timeoutSeconds:30}`. On `waitExpired`, keep polling the same `taskId` via `platform.tasks.get` (or cancel via `platform.tasks.cancel`); never resubmit.
4. `quant.read_object {objectId, part:"kernel"}` inspects variables/executions; interrupt via `quant.control_notebook_kernel {objectId, op:"interrupt", sessionId, executionId}`.

### `q.*` API Inside Cells
- **`q.data(symbols=..., timeframe="1d", start="2024-01-01", end=None, *, list=None, index=None, adjustment="split_dividend", extras=None, derived_series=None, filing_date="strict", raw_financials=None)`**: freezes via `quant.freeze_research_bars` (`1s`–`1d`; extras: `financials`, `shares`, `corporate_actions`, `fx`, `funding`, `mark`, `index`, `premium`, `limits`, `st`, `margin`, `open_interest`, `long_short_account_ratio`, `top_trader_account_ratio`, `top_trader_position_ratio`, `taker_volume`, `liquidations`, `derived_value`). Returns `ResearchData` with `.open`/`.high`/`.low`/`.close`/`.volume`, `.raw_*`, `.turnover`, `.vwap`, `.amount` (causal FX when `"fx"` included), `.buy_volume`, `.sell_volume`, `.delta`, `.spread`, `.funding_rate`, `.mark_close`, `.index_close`, `.premium`, `.open_interest`, `.open_interest_value`, `.liq_long`, `.liq_short`, `.liq_total`, `.liq_net`, `.liq_count`, `.is_st`, `.margin_*`, `.short_balance`, `.derived(provider, key)`, `.fundamentals` (37 metrics + `raw_fin.<alias>`), `.extra(name)`, `.timeframe`, `.annualization`, `.instruments`.
- **`q.run(run_id, *, cell=None)`**: `RunHandle` with `.metrics`, `.warnings`, `.data`, `.table(name, ...)`, `.part(name)`, `run["trades"]`.
- **`q.backtest(strategy, params=None, *, data=None, symbols=None, timeframe="1d", start=None, end=None, run_settings=None, temp_signal=None, filing_date="strict", raw_financials=None, ...)`**: pass a Python `Strategy` class/instance (runs Rust engine in-kernel; auto-freezes `ctx.fundamentals` only — for `liquidations` and other extras, pass `data=q.data(..., extras=[...])`) or a saved strategy `objectId`/name (`mode="notebook_backtest"`).
- **`q.evaluate_signal(signal, research_data, *, holding=5, delay=1, return_clock="close_to_close", groups=5, cost_bps=5.0, borrow_pct=0.3, portfolio_mode="auto", include_funding=True, include_stamp_duty=True, enforce_price_limits=True, exclude_st=True, ...)`**: evaluates a signal DataFrame in-kernel with all frozen extras.
- **`q.show_in_chart(target, *, symbol=None, timeframe=None, chart_id=None, title=None)`**: sends a `RunHandle` or custom layer dict to Chart (large layers via `FileRef`).
- **`q.allocate(settings, returns=frame, weights_fn=None, estimator=None, benchmark=None, risk_free=None)`**: in-memory allocation backtest.
- **`q.library.read(...)` / `q.library.publish(...)`**: read (`availableAt <= asOf`) or publish immutable `signal`/`strategy_returns` snapshots (requiring explicit timing and, for `strategy_returns`, `currency`, `calendar_id`, and `net_of_cost`).

### Extracting Cells & Snapshots
- Preview extraction via `quant.validate_object {mode:"notebook_extract", objectId, cells, targetKind:"signal"|"allocation"|"strategy"}`, resolve any `conflicts`/`notTaken`, then call `quant.create_object {kind, name, fromNotebook:{objectId, cells, previewDigest, expectedVersion, expectedProjectDigest}}`.
- Publish/maintain: `quant.publish_snapshot` (`from_run` with completed `cell` for sweeps, `from_import` after `preview_snapshot_import`, or `rerun` with optional `baseVersionId`/`requestId` for idempotent recovery); switch refs via `quant.manage_library {op:"switch_refs", fromVersionId, toVersionId, objectIds}`; delete after `quant.read_library {part:"delete_impact", versionId}` with `impact.confirmationToken`.
