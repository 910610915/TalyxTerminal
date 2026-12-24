# Writing Signal, Allocation, and Notebook Code (`talyx_quant`)

Research runs on Python 3.13. Without extra packages, runs and kernels use the host interpreter. Inspect the environment with `quant.read_resources {part:"packages"}` and install extra packages into an isolated overlay via `quant.install_packages {mode:"add_requirements", requirements:[...]}` or `mode:"from_common_file"` (`<userDir>/common/requirements.txt`). New runs and new kernels pick up the overlay; existing kernels require restart. In-cell `%pip`, `!pip`, and `%conda` are blocked.

> **pandas 3.0 rules**: never read bare `DatetimeIndex.asi8` (use `.as_unit("ms").asi8` or `.as_unit("ns").asi8`); never check string columns with `dtypes == object` (use `pd.api.types.is_string_dtype`).

---

## Save, Validate, Run

- Entry files: `signal.py` (signal code mode), `allocation.py` (allocation code mode), `universe.py` (optional code universe), and `notebook.ipynb` (notebook).
- Read `quant.read_object` first and pass `version` as `expectedVersion` and `projectDigest` as `expectedProjectDigest` to `quant.update_object` or `quant.write_cell`. Reread on conflict.
- Formula-to-code conversion: `quant.create_object {kind:"signal", copyOf, writeAsCode:true}` creates a code copy; `quant.update_object {..., writeAsCode:true}` converts in place without overwriting an existing handwritten script. Multi-factor and tabular ML signals do not convert from a single formula.
- Validate before running with `quant.validate_object {mode:"formula"|"code"|"universe"|"signal_inputs"|"sweep"|"notebook_extract", ...}`. Start runs with `quant.start_run {mode:"single"|"sweep", objectId, ...}`. If `start_run` returns `payment_required` (HTTP 402), no failed run record is created — estimate and fetch the paid batch via `market.estimate_fetch` + `market.fetch(billing="paid", maxCostUsd=...)`, then retry.
- Parameter declarations use literals (`q.param`, `q.choice`, `q.table`, `q.pick`) at module scope or inside callbacks.
- **Code-selected universe (`universe.py`)**: set `data.universe = "code"`, supply one of `symbols`, `list`, or `index` under `data.candidates`, and define `select_universe(as_of, candidates, facts)` (backward-compatible with 2-arg `select_universe(as_of, candidates)`). `as_of` is UTC; `facts` is a strictly causal `MarketFactsView` (backed by frozen `shares`/`st`/`fx`). Return unique `row["instrumentId"]` values present in `candidates`.
- Check for unintended future leakage on demand via `quant.analyze_run {kind:"lookahead", runId}`.

---

## 1. Signal Research (`kind: "signal"`)

Formula (`mode:"formula"`), multi-factor (`mode:"multi_factor"`), tabular ML (`mode:"tabular_ml"`), and Python code (`mode:"code"`, `signal.py`) share the same frozen bar panel, universe filtering, causal FX conversion, and evaluation engine.

- Within each cross-section, membership, listing age (trading sessions), halts (zero-volume FX symbols are not misclassified as halted), and liquidity filters are applied before ranking or neutralization. Ties receive average rank.
- Delay and holding periods count source bars. `returnClock` supports `close_to_close` and `next_open_to_next_open` (never fills halted stocks). `run.costBps` is a one-way rate in bps; `run.borrowPct` is annual short-borrow percent.
- Inspect coverage via `predictedDays`, `labelledDays`, `pairedPeriods`, and `validIcDays` (rank IC requires at least 3 valid pairs with variation on both sides).
- Simulated portfolios open a fresh `1/H` cohort each period (for long-short, `1/(2H)` per side) while existing cohorts drift until expiry; fees charge on net traded notional per instrument (including initial entry), and borrow accrues on actual short exposure.
- Inspect per-date scores and realized forward returns via `quant.read_run_table {runId, table:"crossSection", date:"2024-06-14"}`. Published signal snapshots exclude forward labels and enforce strict `availableAt <= asOf` and exclusive `validUntil`.
- **Read-only batch formula screening (`quant.evaluate_formulas`)**: evaluate 1–200 candidate formulas in one call against an existing `freezeId` or inline `data` (supports `cacheOnly: true`), returning ranked IC/ICIR/Newey-West t/long-short/turnover metrics with per-formula error isolation and optional cross-sectional rank correlation against published Library signal snapshots (`compareLibraryVersionIds` or `compareAllLibrarySignals`) without creating objects or runs.

### Formula Fields (17 Market Fields + 37 PIT Fundamental Metrics + Raw & Derived Series) & 47 Operators

- **Standard OHLCV & Valuation Fields (8)**: `$open`, `$high`, `$low`, `$close`, `$volume`, `$turnover`, `$vwap`, `$amount` (`$industry`, `$size`, `$shares` for neutralization/grouping).
  - Real `$vwap` computes `(raw_turnover / raw_volume) * (adj_close / raw_close)` and stays `NaN` whenever real `turnover` is missing, degenerate, or outside `[low, high]` — never approximated by `(H+L+C)/3`.
- **37 PIT Fundamental Fields (strict `knownAt <= barCloseAt`, stale-decayed at 195/230d quarterly or 400/510d annual)**:
  - **29 Market-stored accounting metrics**: `$revenue_ttm`, `$revenue_q`, `$gross_profit_ttm`, `$operating_income_ttm`, `$ebitda_ttm`, `$net_income_ttm`, `$net_income_q`, `$eps_ttm`, `$ocf_ttm`, `$fcf_ttm`, `$rd_expense_ttm`, `$dividends_paid_ttm`, `$revenue_yoy`, `$net_income_yoy`, `$eps_yoy`, `$total_assets_mrq`, `$total_liabilities_mrq`, `$book_value_mrq`, `$cash_mrq`, `$net_debt_mrq`, `$roe_ttm`, `$roa_ttm`, `$gross_margin_ttm`, `$net_margin_ttm`, `$operating_margin_ttm`, `$rd_to_revenue_ttm`, `$debt_to_assets`, `$debt_to_equity`, `$current_ratio`. Pure stored metrics freeze only `financials` (plus `corporate_actions` for `$eps_yoy`).
  - **8 Dynamic valuation metrics**: `$market_cap`, `$pe_ttm`, `$pb_mrq`, `$ps_ttm`, `$pcf_ttm`, `$ev_ebitda`, `$fcf_yield`, `$dividend_yield` (auto-bind `shares` & `corporate_actions`; reporting-to-trading FX converts causally; SEC 20-F ADRs blank #30–#36 to `NaN` while preserving cash `$dividend_yield`).
  - **Filing dates (`data.filingDateMode`) & raw fields (`data.rawFinancials`)**: set `data.filingDateMode` to `"strict"` (default, actual filing date only) or `"statutory_lag"` (statutory deadline when unavailable). Declare up to 20 source-native metrics in `data.rawFinancials` (`[{"alias": "def_rev", "metric": "raw:sec:us-gaap:DeferredRevenue", "source": "sec", "periodKind": "MRQ"}]`) and reference them in formulas as `$raw_fin.<alias>`.
  - **60 s background download guard**: runs whose missing financials/shares exceed 60 s return `fill_too_large`; interactive callers can re-invoke `quant.start_run(..., autoFillFinancials=true)` to run a visible `market.fetch(billing="free")` job and start automatically upon completion.
- **Bar Order-Flow & Spread Fields (4, newly plumbed from Market)**:
  - `$buy_volume` — taker buy volume per bar (`NaN` when not supplied by Market).
  - `$sell_volume` — taker sell volume per bar (`NaN` when not supplied by Market).
  - `$delta` — order-flow volume delta (`$buy_volume - $sell_volume`).
  - `$spread` — bar bid-ask price spread (`NaN` when not supplied by Market).
- **Derivatives & Custom Market Series (point-in-time `knownAt <= closeAt`)**:
  - Request in `data.extras`: `$open_interest`, `$long_short_account_ratio`, `$top_trader_account_ratio`, `$top_trader_position_ratio`, `$taker_volume`.
  - Request custom Market `derived_value` series in `data.derivedSeries` (`[{"provider": "demo", "key": "alpha", "scope": "instrument"|"global"}]`) and reference them in formulas as `$derived.<provider>.<key>` (or `$derived.<alias>`).
- **47 Operators**:
  - Over time (24): `Ref`, `Mean`, `Sum`, `Std`, `Var`, `Skew`, `Kurt`, `Max`, `Min`, `Med`, `Mad`, `Slope`, `Rsquare`, `Resi`, `Rank` (`[0, 1]`), `Count`, `EMA`, `WMA`, `IdxMax`, `IdxMin`, `Delta`, `Quantile`, `Corr`, `Cov`.
  - Across names (5): `CSRank`, `CSZScore`, `CSDemean`, `IndRank`, `Neutralize`.
  - Math & logic (16): `Abs`, `Log`, `Sign`, `Power`, `If`, `Greater`, `Less`, `Gt`, `Ge`, `Lt`, `Le`, `Eq`, `Ne`, `And`, `Or`, `Not`.
  - Other series (2): `ChangeInstrument`, `TResample`.
- **Alpha158 (157 columns)**: permanently fixed at 157 columns (`VWAP0` excluded to avoid cross-source feature drift).
- **Multi-Factor (`mode:"multi_factor"`)**: bind signal snapshot versions in `params.inputs` (`[{"versionId":"..."}, ...]`); choose `equal`, `rolling_ic`, or `rolling_icir` (rolling weights use only settled labels).
- **Tabular ML (`mode:"tabular_ml"`)**: `lightgbm`, `xgboost`, `catboost`, `ridge`, `lasso`, `linear`. Preprocessing fits strictly inside each training fold, and train/validation/test splits isolate by label settlement time. Supports custom `params.labelFormula` (e.g. `Ref($close, -5) / $close - 1`).

### Custom Signal Code (`mode: "code"`, `signal.py`)

`compute(data)` receives a `ResearchData`-like panel exposing `.open`, `.high`, `.low`, `.close`, `.volume`, `.raw_*`, `.turnover`, `.vwap`, `.amount`, `.size`, `.shares`, `.industry`, `.buy_volume`, `.sell_volume`, `.delta`, `.spread`, `.extra(name)`, `.formula("...")`, and `.library(name)` (for pinned `libraryInputs`):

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

Choose `mode:"standard"` or `mode:"code"` (`allocation.py`) on daily data. Market prices always use total-return (`split_dividend`) coordinates. Mix `data.symbols` with `params.pool` entries referencing published `strategy_returns` snapshots (`{"versionId":"...", "group":"Strategies"}`) or workspace strategy objects (which pin their latest completed single run as `resolvedRunId`; publish the strategy snapshot before publishing the allocation snapshot).

### Standard Methods & Units

Check `quant.read_object {objectId, part:"options"}` for exact field support:
- **14 standard methods**:
  - Support individual bounds, group limits, and planned `max_turnover`: `min_risk`, `max_ratio`, `max_utility`, `max_return`, `risk_parity`, `risk_budget`, `max_diversification`, `benchmark_tracking`.
  - Support individual bounds only: `hrp`, `herc`, `schur`.
  - Reject bounds/turnover caps: `equal_weight`, `inverse_volatility`, `nco`.
- Weights, exposures, risk budgets, and `max_turnover` are entered in **percent**; one-way group fees in **bps** (`0`–`500`, defaults: 0 Strategies, 5 Stocks/Bonds/Funds, 10 other). Cash (`sum(w) <= net`) earns 0% unless `riskFree` is configured.
- Decisions use only data known at the common close and execute at the next common trading close. Rebalance cadence supports `daily`, `weekly`, `monthly`, `quarterly`, `yearly`. Cross-timezone pools default to complete weeks ending Friday.
- Parameter sweeps accept one or two axes (including group caps like `{"name":"group_max:Stocks","values":[20,40]}`).

### Custom Allocation Code (`allocation.py`)

Write a plain free function (no base class required):

```python
import pandas as pd


def weights(returns_window: pd.DataFrame, prev_weights: pd.Series, ctx=None) -> pd.Series:
    """Compute target portfolio weights for the current rebalance date.

    ctx provides date, decision_at, benchmark_window, groups, prices (adjusted to decision_at),
    locked, and available_budget.
    """
    inv_vol = 1.0 / returns_window.std().replace(0.0, float("nan"))
    inv_vol = inv_vol.fillna(0.0)
    total = float(inv_vol.sum())
    if total <= 0.0:
        return pd.Series(0.0, index=returns_window.columns)
    return ctx.available_budget * inv_vol / total
```

---

## 3. Notebook Interactive SDK (`q.*`)

Each active notebook runs a Python 3.13 kernel with `talyx_quant` pre-imported as `q` (and the Rust strategy engine available on `sys.path` inside the kernel process).

### Editing & Executing Cells via Public Actions
1. `quant.read_object {objectId, part:"notebook"}` (follow `nextCursor`).
2. `quant.write_cell {objectId, expectedVersion, expectedProjectDigest, op:"add"|"replace"|"delete"|"move", ...}`.
3. `quant.run_cell {objectId, cellId, timeoutSeconds:30}`. If `waitExpired` is reported in progress, keep polling the **same** `taskId` via `platform.tasks.get` (or cancel via `platform.tasks.cancel`); never resubmit on timeout.
4. `quant.read_object {objectId, part:"kernel"}` inspects variables and running executions; interrupt an exact execution via `quant.control_notebook_kernel {objectId, op:"interrupt", sessionId, executionId}`.

### `q.*` API Inside Notebook Cells
- **`q.data(symbols=..., timeframe="1d", start="2024-01-01", end=None, *, list=None, index=None, adjustment="split_dividend", extras=None, filing_date="strict", raw_financials=None)`**: freezes via `quant.freeze_research_bars` (supports `1s`–`1d` and extras including `financials`, `shares`, `corporate_actions`, `open_interest`, `long_short_account_ratio`, `top_trader_account_ratio`, `top_trader_position_ratio`, `taker_volume`, `derived_value`) and returns `ResearchData` with `.open`/`.high`/`.low`/`.close`/`.volume`, `.raw_*`, `.turnover`, `.vwap`, `.amount`, `.buy_volume`, `.sell_volume`, `.delta`, `.spread`, `.fundamentals` (dict of aligned `(date x symbol)` DataFrames for all 37 metrics + declared `raw_fin.<alias>`), `.extra(name)`, `.timeframe`, `.annualization`, `.instruments`.
- **`q.run(run_id, *, cell=None)`**: returns a `RunHandle` with `.metrics`, `.warnings`, `.data` (including frozen extras & `.fundamentals`), `.table(name, ...)`, `.part(name)`, and `run["trades"]` indexing.
- **`q.backtest(strategy, params=None, *, data=None, symbols=None, timeframe="1d", start=None, end=None, run_settings=None, temp_signal=None, filing_date="strict", raw_financials=None, ...)`**:
  - Pass a Python `Strategy` class/instance to run the Rust strategy engine directly in-kernel (preserving cell closures and auto-detecting `ctx.fundamentals` to freeze `financials`/`shares`/`corporate_actions` with `filing_date`/`raw_financials`) over `data` (or auto-frozen `symbols`);
  - Or pass a saved strategy `objectId`/name string to run `quant.start_run(mode="notebook_backtest")` (staging `temp_signal` in Quant's private per-run directory and forwarding `filingDateMode`/`rawFinancials`).
- **`q.evaluate_signal(signal, research_data, *, holding=5, delay=1, return_clock="close_to_close", groups=5, cost_bps=5.0, borrow_pct=0.0, ...)`**: evaluates a cross-sectional signal DataFrame in-kernel and returns a rich `SignalEvaluation`.
- **`q.show_in_chart(target, *, symbol=None, timeframe=None, chart_id=None, title=None)`**: sends a `RunHandle` or custom layer dict to the optional Chart module (large layers transfer via `FileRef`).
- **`q.allocate(settings, returns=frame, weights_fn=None, estimator=None, benchmark=None, risk_free=None)`**: runs an in-memory allocation backtest.
- **`q.library.read(...)`** and **`q.library.publish(...)`**: read (`availableAt <= asOf`) or publish immutable snapshots (`signal` or `strategy_returns`, requiring explicit timing and, for `strategy_returns`, `currency`, `calendar_id`, and `net_of_cost`).

### Extracting Notebook Cells & Managing Snapshots
- **Extract to formal project**: preview with `quant.validate_object {mode:"notebook_extract", objectId, cells, targetKind:"signal"|"allocation"|"strategy"}`, resolve any `conflicts`/`notTaken`, then call `quant.create_object {kind, name, fromNotebook:{objectId, cells, previewDigest, expectedVersion, expectedProjectDigest}}`.
- **Publish & maintain snapshots**: `quant.publish_snapshot` (`from_run` with completed `cell` for sweeps, `from_import` after `preview_snapshot_import`, or `rerun` with optional `baseVersionId` and `requestId` for idempotent recovery). Switch downstream bindings with `quant.manage_library {op:"switch_refs", fromVersionId, toVersionId, objectIds}`. Before deleting, check `quant.read_library {part:"delete_impact", versionId}` and pass `impact.confirmationToken` to `quant.manage_library {op:"delete_version", versionId, confirmationToken}`.
