# Writing Signal, Allocation, and Notebook Code (`talyx_quant`)

Research uses Python 3.13. With no extra packages the interpreter comes from the host environment. Use `quant.read_resources {part:"packages"}` to check the active interpreter. Use `quant.install_packages {mode:"add_requirements", requirements:[...]}` to add packages, or `mode:"from_common_file"` to install from `<userDir>/common/requirements.txt`. This creates an isolated environment without changing the host. New runs and new kernels use the prepared environment. Restarting a kernel discards its variables. In-cell `%pip`, `!pip` and `%conda` are blocked.

> **pandas 3.0 rules**: never read bare `DatetimeIndex.asi8` (use `.as_unit("ms").asi8` or `.as_unit("ns").asi8`); never filter string columns with `dtypes == object` (use `pd.api.types.is_string_dtype`).

## Save, Validate, Run

- Use `signal.py` or `allocation.py` for code mode and `notebook.ipynb` for a notebook. Read `quant.read_object` first. Send its `version` as `expectedVersion` and `projectDigest` as `expectedProjectDigest` when updating a project. On conflict read the current contents and reconcile edits.
- Save an editable copy of a signal formula with `quant.create_object {kind: "signal", copyOf, writeAsCode: true}`. In-place conversion uses `quant.update_object` with `expectedVersion`, `expectedProjectDigest` and `writeAsCode: true`. An existing handwritten entry is protected. Multi-factor and tabular models have no equivalent formula conversion.
- Use `quant.validate_object` with `objectId` and the applicable `mode` (formula, code, signal_inputs, universe or sweep). Inspect `valid` and diagnostics. For a normal run use `quant.start_run {mode:"single", objectId}`. Follow the task to completion. Read `quant.read_run` by `runId`, including `part:"materials"` for frozen inputs. `untilLatest` records the date choice and `resolvedUntil` the resolved cutoff. Missing results are distinct from zero.
- Project parameter declarations use literals. For example, `q.param("window", 20, min=2, max=250)`, `q.choice("horizon", 5, [1, 5, 10])`, `q.table("mix", [{"weight": 0.5}], columns=["weight"])` and `q.pick("signal", None, kinds=("signal",))`. Pass numeric choices as numbers, tables as lists of matching row dictionaries and a selected version as `{"versionId": "..."}`. Declarations can be at module scope or inside callbacks.
- For a code-selected pool set `data.universe` to `"code"`, supply one of `symbols`, `list` or `index` inside `data.candidates` and send `universeCode` for `universe.py`. Define `select_universe(as_of, candidates)`. The timestamp is UTC. Return unique `row["instrumentId"]` values from the visible candidates. For a historical index omit `index.at` to follow membership through time.
- On demand, `quant.analyze_run {kind:"lookahead", runId}` replays code on truncated samples. Compare the cutoffs actually checked. An inconclusive result can mean too little evidence or nondeterministic output. Execution errors require separate investigation.

---

## 1. Signal Research (`kind: "signal"`)

Formula, multi-factor, tabular ML and Python signals use the same frozen bars and decision clock. The cross-section is available when its last required bar is known. Within each observation, membership, listing age in trading sessions, halts and the liquidity cutoff are applied before cross-sectional ranking and neutralization. Ties retain their average rank. Individual price windows may use earlier history. Price inputs follow the selected raw, split or split-and-dividend adjustment at the observation. Mixed-currency turnover and capitalization comparisons use known USD rates. Returns use the asset’s economic price change including splits and cash distributions.

- Delay and holding periods count source bars. `close_to_close` and `next_open_to_next_open` use the first permitted event at or after the decision. The open clock always waits for at least the next bar. Pass `run.costBps` as a one-way rate in basis points and `run.borrowPct` as an annual percentage.
- The metrics `predictedDays`, `labelledDays`, `pairedPeriods` and `validIcDays` count periods with scores, labels, both, and defined rank IC respectively. A valid IC needs three paired names and variation on both sides. Daily portfolio statistics compound intraday observations before annualization.
- Group forward returns and the high-minus-low spread describe fixed-horizon outcomes. Event paths span five bars before through twenty after the signal close. Portfolio curves separately follow marked holdings. Each new cohort targets 1/H of equity for holding period H. The long-short portfolio targets half that amount per side. Positions drift until expiry. Fees use the absolute net trade in each instrument, including the initial trade, and borrowing uses actual short exposure and elapsed time. Legacy reports retain the original estimates with full exposure per leg.
- Use `quant.read_run_table {runId, table:"crossSection", date:"2024-06-14", filter:{instrument:instrumentId}}` to inspect `value` and `forwardReturn`. An ISO instant in `date` selects `barOpenAt` for an intraday bar. Continue using `nextCursor`. Published score tables exclude forward labels. `availableAt` is inclusive and `validUntil` exclusive. Internal scores expire at the next expected source update, including when that update produces no score. An import can map an explicit timestamp column to `validUntil`. Otherwise the first applicable decision consumes that observation. Historical queries use `asOf` to limit availability, so an expired score remains available for review.

### 47 Formula Operators and 8 Price Fields
- **Fields (8)**: `$open`, `$high`, `$low`, `$close`, `$volume`, `$turnover`, `$vwap`, `$amount`.
- **Real `$vwap`**: computed as `(raw_turnover / raw_volume) * (adj_close / raw_close)` guarded by `raw_volume > 0`, `raw_close > 0`, `raw_turnover > 0`, and `[raw_low, raw_high]` range check. Missing or degenerate turnover leaves `$vwap` as `NaN`. `$amount` may use close times volume when turnover is unavailable.
- **47 operators**. Signal expressions such as `CSRank($close / Ref($close, 20) - 1)` restrict lags to past or current observations. A training label can explicitly look ahead.
  - Over time (24): `Ref`, `Mean`, `Sum`, `Std`, `Var`, `Skew`, `Kurt`, `Max`, `Min`, `Med`, `Mad`, `Slope`, `Rsquare`, `Resi`, `Rank` (mapped to `[0, 1]`), `Count`, `EMA`, `WMA`, `IdxMax`, `IdxMin`, `Delta`, `Quantile`, `Corr`, `Cov`.
  - Across names (5): `CSRank`, `CSZScore`, `CSDemean`, `IndRank`, `Neutralize`.
  - Math and logic (16): `Abs`, `Log`, `Sign`, `Power`, `If`, `Greater`, `Less`, `Gt`, `Ge`, `Lt`, `Le`, `Eq`, `Ne`, `And`, `Or`, `Not`.
  - Other series (2): `ChangeInstrument`, `TResample`.
- **`Alpha158` (157 columns)**: permanently fixed at **157 columns** (excludes `VWAP0` to prevent feature drift across sources with differing `turnover` availability).
- **Multi-factor**. In `mode:"multi_factor"` bind signal versions in `params.inputs`, for example `[{"versionId":"..."}, {"versionId":"..."}]`. Select `weighting` from `equal`, `rolling_ic` or `rolling_icir`. Rolling weights use only settled labels. `negativeIc` permits sign flips or clips at zero. Weights are normalized by total absolute weight and renormalized for missing inputs subject to `minCoverage`.
- The tabular models `lightgbm`, `xgboost`, `catboost`, `ridge`, `lasso` and `linear` fit transformations exclusively on the training sample. Every training and validation label must settle by the first decision of the next segment. Use `params.labelFormula` for a custom training target such as `Ref($close,-5)/$close-1`. Models need at least 20 training rows. When windows overlap, each decision uses the newest successfully trained model. Window results list the effective dates, coverage, skipped windows and baseline IC.
- Python signals can call `data.formula("Mean($close, 5)")` to share the formula evaluator, warm-up and missing-value rules. Bind `libraryInputs` by name to immutable version IDs, then use `data.library(name)` for aligned scores. An adjusted-price calculation may be evaluated repeatedly at corporate action boundaries. Keep `compute` deterministic and independent of external state.
- **Custom Code (`mode: "code"`, `signal.py`)**:

```python
import talyx_quant as q

WINDOW = q.param("window", 20, min=2, max=250, step=1, label="Lookback")


def compute(data):
    # Return a wide (date x asset) DataFrame of cross-sectional scores known at bar close.
    return data.close.pct_change(WINDOW, fill_method=None)
```

---

## 2. Portfolio Allocation (`kind: "allocation"`)

Choose `mode:"standard"` or `mode:"code"` (`allocation.py`). Use daily data. Combine `data.symbols` with `params.pool` entries such as `{"versionId":"...", "group":"Strategies"}` for published strategy returns. `data.start` and `data.end` also bound strategy-only pools. Prior observations can warm up the estimator.

### Method capabilities and units

Use `quant.read_object` with `part="options"` for the supported fields of each objective.

- `min_risk`, `max_ratio`, `max_utility`, `max_return`, `risk_parity`, `risk_budget`, `max_diversification` and `benchmark_tracking` accept individual and group limits and a planned turnover limit. Homogeneous objectives require a positive scaling budget for that limit.
- `hrp`, `herc` and `schur` support individual bounds only. `equal_weight`, `inverse_volatility` and `nco` reject these constraints.
- Enter weights, exposures, risk budgets and `max_turnover` as percentages. Enter one-way group fees in basis points from 0 through 500, e.g. `params.costs` of `[{"group":"Stocks","bps":10}]`. Defaults are 0 for Strategies, 5 for Stocks, Bonds and Funds, and 10 for other groups. Reported strategy returns retain their published basis. Group fees apply only to trades by the allocation. The default risk-free rate is zero.
- `lookback` and `ew_half_life` are trading days. Cross-market pools default to complete weeks ending on Friday. Missing observations can delay the first rebalance. No estimator changes frequency to fill a short sample. Group risk budgets default to equal shares across groups and then within groups. CVaR and CDaR contributions use the optimization confidence.
- Decisions use only data available at the common close. Execution follows at the next common trading close. Unavailable holdings remain valued and consume budget. Tradable exits incur turnover and fees. A failed solve stops the run without changing constraints.
- Planned turnover is half the sum of absolute changes from the drifted weights visible at decision time. Initial investment from cash is charged but exempt from the limit. Actual turnover reflects price drift through the execution close. Period tables store weights, turnover and costs as fractions. The report converts cost to bps.
- An empty benchmark selects equal weight with the same pool eligibility, currency, dates and group fees. Net performance and attribution include initial trading costs. Shock targets use `asset:<column>` or `group:<name>` to distinguish matching labels.

For a sweep, supply one or two axes to `validate_object` and `start_run` with `mode:"sweep"`. An axis like `{"name":"group_max:Stocks","values":[20,40]}` sets a group cap for a supporting method. Read `table:"cells"` and choose a completed `cell`. Use that cell for apply or publication. Allocation cells already store their period weights.

### Custom Allocation Code (`allocation.py`)
Write a plain free function (no base class required):

```python
import pandas as pd


def weights(returns_window: pd.DataFrame, prev_weights: pd.Series, ctx=None) -> pd.Series:
    """Compute target portfolio weights for the current rebalance date.

    The window contains eligible columns only. Strategy columns use version IDs.
    ctx provides date, decision_at, benchmark_window, groups, prices, locked and
    available_budget. Absolute prices use the decision date as adjustment anchor.
    """
    inv_vol = 1.0 / returns_window.std().replace(0.0, float("nan"))
    inv_vol = inv_vol.fillna(0.0)
    total = float(inv_vol.sum())
    return ctx.available_budget * inv_vol / total
```

---

## 3. Notebook Interactive SDK (`q.*`)

Each active notebook has a Python 3.13 kernel with `talyx_quant` imported as `q`. Variables persist across executions in that session.

### Editing and running cells

1. Read `quant.read_object {objectId, part:"notebook"}`. Follow `nextCursor` with `cursor`. A large cell may have a source preview and a file containing the full cell.
2. Send `quant.write_cell {objectId, expectedVersion, expectedProjectDigest, op:"add", cellType:"code", source:"print(42)"}`. For replace, move or delete, pass the existing `cellId`. For insertion after another cell use `position:"after"` and `afterCellId`. Refresh both baselines after writes.
3. Start `quant.run_cell {objectId, cellId, timeoutSeconds:30}`. A deadline marks `waitExpired` in progress. Continue polling the same `taskId` through `platform.tasks.get`. Cancel queued work through `platform.tasks.cancel`. Do not resubmit on timeout or uncertain execution. A completed calculation may have `saved:false` if the document changed. Check output persistence separately.
4. Read `quant.read_object {objectId, part:"kernel"}` for the session and running executions. Pass `variableName`, `cursor` and `limit` for variable rows. Interrupt the exact execution with `quant.control_notebook_kernel {objectId, op:"interrupt", sessionId, executionId}`. Prior effects can remain. Stop and restart clear in-memory state.

### `q.*` API inside Notebook Cells
- **`q.data(symbols=..., timeframe="1d", start="2024-01-01", end=None, *, list=None, index=None, adjustment="split_dividend", extras=None)`**:
  Supply `start` and exactly one of `symbols`, `list` or `index`. Choose `raw`, `split` or `split_dividend`. Notebook adjusted views use the last available multiplier in the requested range as anchor. Use the formal engine for decision-time replay. Check `data.info["coverage"]` and `data.instruments` for coverage and venue identity. Returns a `ResearchData` object exposing `.open`, `.high`, `.low`, `.close`, `.volume`, `.raw_open`, `.raw_high`, `.raw_low`, `.raw_close`, `.raw_volume`, `.turnover`, `.amount`, real `.vwap` (`NaN` when real turnover is absent), `.timeframe`, `.annualization`, and `.instruments`.
- **`q.run(run_id, *, cell=None)`**:
  Reads a saved summary and materials (`quant.read_run`), preserving the selected sweep cell and returning a `RunHandle` with `.metrics`, `.warnings`, `.data` (lazy `ResearchData`), `.table(name, start=, end=)` (`quant.read_run_table`), `.part(name)`, and `run["trades"]` indexing.
- **`q.backtest(strategy, params=None, *, temp_signal=None, signal_param="signal", timing_rule="closeAt", available_at_col=None)`**:
  Takes a strategy object ID or unique name in the current workspace. Calls `quant.start_run(mode="notebook_backtest")`, stages any `temp_signal` DataFrame as Parquet inside Quant's per-run private staging directory (never system TEMP, cleaned automatically), polls `platform.tasks.get(taskId)` (cancelling via `platform.tasks.cancel(taskId)` on `KeyboardInterrupt`), and returns a `RunHandle`.
- **`q.library.read(name=None, *, version_id=None, version=None, start=None, end=None, as_of=None, date=None, symbols=None, field=None, order=None)`**:
  Returns a `LibraryValues` DataFrame with `.meta`. Pass a fixed `version_id`. Use `date` for an observation day or instant, or `start` and `end` for a range. Supply `as_of` to restrict `availableAt <= asOf`, for example `q.library.read(version_id=vid, date="2024-06-14", as_of="2024-06-14T07:00:00Z")`.
- **`q.library.publish(data, name=None, *, kind="signal", item_id=None, columns=None, market_hint=None, timing_rule=None, non_trading_day="previous_close", timezone=None, currency=None, calendar_id=None, net_of_cost=None, on_unmatched="error", resolutions=None, note=None)`**:
  Publishes a DataFrame/Series (staged as Parquet in Quant's per-run private staging directory and cleaned on exit) or workspace file via `quant.publish_snapshot(source="from_import")`. Always requires explicit timing (`availableAt` column or `timing_rule="closeAt"|"openAt"`) and, for `kind="strategy_returns"`, explicit `currency`, `calendar_id`, and `net_of_cost`.

- **`q.allocate(settings, returns=frame, weights_fn=None, estimator=None, benchmark=None, risk_free=None)`** runs on an in-memory return panel. Use at most one custom fitter. Prepare the calendar, FX conversion and data availability yourself. Provide the selected benchmark and any required risk-free series.

### Extracting notebook cells

1. Preview with `quant.validate_object {mode:"notebook_extract", objectId, cells, targetKind:"signal"}`. Other targets are `allocation` and `strategy`. Choose existing code cell IDs once each. Include imports, helpers and the target entry. Use literal `q.data` inputs. Standalone exploratory plots stay in the notebook.
2. Check `valid`, `conflicts`, `notTaken`, extracted code, data, parameters and pinned `libraryInputs`. Fix missing dependencies in the notebook and preview again. Static checks cannot verify arbitrary runtime dependencies.
3. Send `quant.create_object {kind:"signal", name, fromNotebook:{objectId, cells, previewDigest, expectedVersion, expectedProjectDigest}}` using the same target and cells and all three fields from the preview. Refresh the preview if the source changed. The new project runs independently of the kernel.

### Publishing and maintaining snapshots

- Publish saved values with `quant.publish_snapshot {source:"from_run", runId, name}`. For a sweep include a successful `cell`. Signal snapshots hold scores, strategy snapshots hold daily returns and allocation snapshots hold weights.
- For CSV or Parquet call `quant.preview_snapshot_import` with a workspace file path, kind, column mapping and timing. Preserve codes as strings. Date-only values use the trading day. Map `columns.availableAt` or choose `timingRule` explicitly. For strategy returns include `currency`, `calendarId` and `netOfCost`. Page through unresolved rows with unchanged inputs, `previewId` and `cursor`. Submit `source:"from_import"` with that `previewId` and `resolutions` keyed by `rowKey`. Check skipped counts.
- Inspect `canRerun` and `rerunReason` in `quant.read_library`. Use `quant.publish_snapshot {source:"rerun", itemId, baseVersionId}` to run the selected parent's saved recipe and upstream versions. Omission selects the latest version at admission. A fixed end stays fixed. Imported versions require a new file. To retrieve a committed publication after losing its receipt, use the same original `requestId` and arguments in the same workspace.
- New versions leave downstream bindings unchanged. Use `quant.manage_library {op:"switch_refs", fromVersionId, toVersionId, objectIds}` for the selected objects. Before deleting, page through `quant.read_library {part:"delete_impact", versionId}`. Respect `impact.blocked`. If only independent reports remain, explain the loss of apply and rerun, obtain confirmation, then pass `impact.confirmationToken` as `confirmationToken` to `quant.manage_library {op:"delete_version", versionId, confirmationToken}`. A stale confirmation requires a fresh review.
