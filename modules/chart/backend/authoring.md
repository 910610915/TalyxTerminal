# Writing Chart indicators

A Chart indicator is a Python script run by PyneCore 6.10.7, which follows TradingView's indicator
API (`ta`, `plot`, `input`, `request.security`, ...).

## Put a new indicator on a new chart

1. Write the script using the examples below. Save the whole file in one call:
   `chart.write_indicator {"operation":{"op":"create","name":"new_high.py","content":"<Python source>"}}`.
   `write_indicator` works even when the optional Developer module is disabled, and automatically runs:
   - **Layer 1 static AST pre-check** (catches fatal PyneCore traps with line numbers and fix hints, plus semantic `check.warnings`);
   - **Load check** (`title`, `shortTitle`, `overlay`, `inputs`, `alertConditions`);
   - **Layer 2 synthetic smoke run** (260 synthetic 1h bars + 1 forming tick, zero network, 8s timeout, including offline `request.security*` feeds, default input round-trip, and wire JSON verification), returning `check.outputs`, `check.allNaOutputs`, and `check.smokeRun`.
   If `check.error` is non-null, fix that line and save again with `"op":"update"`. Check `check.warnings` and `check.allNaOutputs` before attaching.
2. Use that name when creating the chart:
   `chart.write_chart {"operation":{"op":"create","symbol":"AAPL","timeframe":"1d","indicators":[{"name":"new_high.py"}]}}`.
3. Show the chart with `platform.panels.open_target` using the returned `openTarget` object;
   in the same step, read `chart.read_data {"chartId":"<returned id>","limit":30}` to check values on real bars.

## Where your indicators live & reading source

Chart resolves the relative name in `write_indicator` inside its indicator library
(`user/indicators/` in the personal files directory). Each indicator is either:

- one `.py` file (its name is the file name, `chan.py`), or
- a folder with a `main.py` (a multi-file project, named after the folder, `chan`). `main.py`
  imports its other modules by name (`import helpers`).

Create a multi-file indicator's `main.py` first, then save its helpers by relative name.
To read any built-in or user indicator's source directly without Developer, call:
`chart.read_indicator {"view":"one","name":"rsi","includeSource":true}` (pass `"file":"helpers.py"` for a helper inside a multi-file folder; the reply lists all `files` and known `outputs`).
To hot-reload the indicator catalog and open charts after external edits, call
`chart.write_indicator {"operation":{"op":"reload"}}`.

## A script

```python
"""@pyne"""
from pynecore.lib import close, color, input, plot, script, ta

DESCRIPTION = "Distance of the close from its moving average, in percent."
CATEGORY = "Trend"

@script.indicator("Distance from MA", shorttitle="Dist", overlay=False)
def main(length: int = input.int(50, "Length", minval=1)):
    average = ta.sma(close, length)
    plot(100 * (close - average) / average, "Distance", color=color.teal)
```

- Start the file with `"""@pyne"""`. Helper modules that use series values (`close[1]`, `ta.*`) need it too; plain Python helpers do not.
- `@script.indicator(title, shorttitle=..., overlay=...)` declares it (`overlay=True` draws on price, `False` in its own pane; `scale=scale.none` hides its scale at the pane's bottom fifth). Do not pass `timeframe=...` here — use `request.security` instead.
- All `input.*` calls **must** be default values of `def main(...)` parameters, never statements in function bodies or at module top-level. `input.enum` must use `StrEnum` (string values).
- `DESCRIPTION` and `CATEGORY` are optional metadata shown in the indicator library.
- `alertcondition(condition, title="Literal Title")` directly in `main.py` exposes alert triggers.
- User-configurable dynamic colors belong in inputs (`up: color.Color = input.color(color.teal, "Up")`).

## State across bars & Core PyneCore 6.10.7 Pitfalls

`main` runs once per bar, oldest first. Local variables reset each bar unless annotated:

- `Persistent[T]` (Pine `var`): preserves state across bars (`count: Persistent[int] = 0`, `items: Persistent[list] = []`). Never reassign enclosing `Persistent` vars with `nonlocal` inside nested functions (return the new value or mutate a `Persistent` dict/list/@udt).
- `Series[T]`: enables historical lookback `x[1]`, `x[2]`. Always initialize at declaration (`x: Series[float] = na(float)` — bare `x: Series[float]` stays `NA` permanently), and assign `ta.*` calls to `Series[float]` before indexing (`s: Series[float] = ta.sma(close, 20)`, then `s[1]`). Only use `Series`/`Persistent` on local `AnnAssign` (never return annotations).
- `PersistentSeries[T]` / `IBPersistentSeries[T]`: use when a variable must **both** persist across bars AND support `[1]` lookback.
- `na(float)` creates typed `na`; test with `na(x)` (never `x != x`). Always use `x is None` / `x is not None` (never `== None`/`!= None`), never `<`/`>` on non-numbers (`str`/`tuple`/`Color`), and guard `/` by `0` (`1.0 / 0.0` yields `inf`, where `inf > 0` is `True`).
- `and` / `or` are coerced to `bool`: write `a if a else default` or `nz(a, default)`, never `a or default`.
- `plot*`, `hline`, `fill`, `bgcolor`, `barcolor` must be called directly inside `def main()`, never in helper functions.
- Never call `ta.*` / stateful helpers in `for`/`while`/comprehensions, `class` methods, or dynamic callees (`fns[k](...)`); never use `global` or mutate module-level objects inside functions.
- Never shadow `range`, `float`, or ANY name imported via `from pynecore.lib import ...` (`high`, `low`, `line`, `label`, `box`, `color`, `time`, ...); never subscript `line.all[...]` / `syminfo.ticker[...]` directly (assign to a local variable first).
- `Pine int` (`input.int`, `bar_index`, `Persistent[int]`, `Series[int]`, and bare `int(x)`, rewritten to 1-arg `safe_int` returning `float`) is `float` at runtime: for Python `list` indexing/slicing `lst[i]`/`lst[a:b]`, `range(...)`, `[0] * n`, bitwise ops, or `:d`, use `array.get`/`array.set` or `from builtins import int as py_int` / `builtins.int(x)` (never bare `int(x)`).
- Colors require `Color` objects (`color.*`, `color.rgb(...)`, `color.new(...)`, 6/8-digit `color.Color("#RRGGBB")`), never raw hex strings or 3/4-digit `#F00`; never do arithmetic on `display.*`.
- Drawing counts (`max_lines_count`, `max_labels_count`, `max_boxes_count`, `max_polylines_count`) default to **50** — raise them in `@script.indicator(...)` when drawing many objects.
- `request.security` / `timeframe.change` require strict TradingView uppercase timeframes (`"1"`, `"15"`, `"60"`, `"240"`, `"D"`, `"W"`, `"M"`), never `"1h"`/`"1d"`; omit `from __future__ import annotations` when using `request.security*`.
- Exchange sessions are empty in TALYX: `session.is*` flags are always `False`, and bare `ta.vwap` always returns `na` — pass an explicit anchor (`ta.vwap(hlc3, timeframe.change("D"))`).

```python
"""@pyne"""
from pynecore.lib import color, high, na, plot, script
from pynecore.types import Persistent

@script.indicator("New high", overlay=True)
def main():
    highest: Persistent[float] = na(float)
    fresh = na(highest) or high > highest
    if fresh:
        highest = high
    plot(highest if fresh else na(float), "New high", color=color.green, style=plot.style_circles, linewidth=2)
```

Drawings follow `bar_index`: `line.new(x1, y1, x2, y2, color=..., width=2)` and `label.new(x, y, text, style=label.style_label_down)`; keep handles in a `Persistent[list]` to move or delete them.

## What a script can use

- `pynecore.lib`: price series, `ta`, `math`, `input`, plots (`plot`, `plotshape`, `plotcandle`, `hline`, `fill`, `bgcolor`, ...), drawings (`line`, `label`, `box`, `table`, `polyline`, `linefill`) and `alertcondition`.
- Python standard library and sibling modules in the indicator's folder.
- `request.security` (including `ticker.heikinashi(syminfo.tickerid)`) and `request.security_lower_tf`. A symbol is `VENUE:CODE` (e.g. `"OKX:ETH/USDT"`). Raw-field `request.security_lower_tf(syminfo.tickerid, "1", (high, low, volume))` is fast-pathed.
- `chart.left_visible_bar_time` and `chart.right_visible_bar_time` (runs on charts only, not alerts).

### Market's derived data

| Suffix | Series |
|---|---|
| `_OI` | Open interest |
| `_FR` | Funding rate (settled rates only) |
| `_MARK` | Mark price (futures/perpetuals only) |
| `_INDEX` | Index price (futures/perpetuals only) |

```python
oi = request.security(syminfo.tickerid + "_OI", timeframe.period, close)
```

## Examples

Inspect any built-in directly via `chart.read_indicator {"view":"one","name":"<id>","includeSource":true}`:
- `rsi`: inputs, plot, bands and fill
- `open_interest`: `_OI` candles
- `derivatives_basis`: `_MARK` and `_INDEX`
- `fixed_range_volume_profile`: boxes and lines kept in `Persistent` lists

## Limits

- Chart window: latest 10,000 bars (up to 30,000 when backfilled). Alerts always use latest 10,000.
- At most 40 `(symbol, timeframe)` pairs per script.
- Timeout: 120s for history, 10s per live bar (8s for `write_indicator` synthetic smoke run).
- Alerts pin the indicator digest at creation; after updating an indicator, call `chart.write_alert {"operation":{"op":"update_latest","alertId":...,"revision":...}}` to upgrade an outdated alert.
