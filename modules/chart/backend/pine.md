# Bring over a TradingView Pine script

The user gives you a Pine script; you write it as a Chart user indicator (saving, checking and the
folder are in the `indicators` topic). Chart runs PyneCore 6.10.7: Pine's API in Python. This page
covers what goes wrong when translating line by line and what PyneCore / TALYX require.

## Before you write anything

- **No source, no conversion.** A protected or invite-only script shows no code: tell the user it
  cannot be brought over. Do not rebuild it from its description.
- **`strategy()`.** Chart runs indicators only (`strategy.entry`, orders, positions, and backtest results do not exist here).
  - If the user wants to backtest or migrate a trading strategy, read `platform.ai.guide {module:"quant", topic:"migration"}` and build a Quant Strategy instead of stopping at indicators.
  - If the user only wants the script's visual overlays or alerts on a chart, rewrite it with `@script.indicator`, keep its plots, and turn its entry conditions into plots or `alertcondition`s.
- **`import user/Lib/1 as lib`.** If you have web search / internet access, proactively search for
  the public library's published source code or official documentation first, and convert it alongside
  the script as a module in the same indicator folder (a multi-file indicator: `main.py` does
  `import lib_name`). If the script uses only one or two of its functions, you may implement those
  from the library's published documentation. Only when the library is closed-source, invite-only,
  or genuinely cannot be found online should you tell the user which library is missing and ask them
  to supply the source — never fabricate or guess its implementation.
- **A helper function PyneCore lacks**: write it explicitly in the script and say which one you added.
- **Different behaviour.** If the code fails here or gives other values where TradingView runs it
  (an index out of range on the first bars, a `na` that TradingView tolerates), tell the user that
  Chart may differ from TradingView here and what you saw. Do not quietly change the logic until
  the error goes away.

## Pine to PyneCore 6.10.7

| Pine | Here |
|---|---|
| `//@version=6` + `indicator("T", "S", overlay=true, format=format.volume, precision=2, max_lines_count=200)` | `"""@pyne"""` first, then `@script.indicator("T", shorttitle="S", overlay=True, ...)` on `def main(...)`; same keyword names |
| `calc_bars_count=500` (or scripts that only need the latest `N` bars, e.g. SMC / structure / order-block scripts) | Declare `@script.indicator(..., calc_bars_count=N)` directly on `main` (do **not** only guard with `if bar_index >= last_bar_index - N:` inside `main()`). Declaring `calc_bars_count=N` trims both main-bar iteration and `request.security` sub-timeframe warmup (`time_from`) to the recent `N`-bar window |
| `indicator(timeframe="W")` | **not supported** (fails at runtime); take the higher timeframe with `request.security` |
| `len = input.int(14, "Length")` | **must** be a parameter default of `main`: `length: int = input.int(14, "Length")` — never inside a function body or at module top-level |
| `input.color`, `input.enum`, `input.time`, `input.source` | same calls; `input.enum` **must** use `StrEnum` (or string enum values — integer enum values are silently ignored by Chart's settings UI); `input.time` takes UTC ms (0 = empty); always use `input.color(...)`, not bare `input(color.red)` |
| `var x = 0` / `varip x = 0` | `x: Persistent[int] = 0` / `x: IBPersistent[int] = 0` (from `pynecore.types`) |
| `var x = 0.0` AND `x[1]` lookback | `x: PersistentSeries[float] = 0.0` (or `IBPersistentSeries[float]` for `varip`); plain `Persistent[T]` is **not** subscriptable |
| `x[1]` on a local variable or `ta.<fn>(...)` result | declare `x: Series[float] = ...` first, then use `x[1]`. PyneCore's `LibrarySeriesTransformer` **only** transforms attribute chains (`close[1]`, `ta.tr[1]`), **never** function calls: `ta.sma(close, 20)[1]` crashes with `'float' object is not subscriptable` |
| `na`, `na(x)`, `nz(x, 0)` | `na(float)` for typed `na`; `na(x)` to test — **never** `x is None` or `x != x` |
| `c ? a : b`, `:=`, `else if` | `a if c else b`, `=`, `elif` |
| `for i = 0 to n` | `for i in range(n + 1)`: Pine's bound is inclusive; `for i = n to 0` is `range(n, -1, -1)` |
| block scope | Python's is the function: a name Pine declares again inside an `if` is a new variable there; rename it |
| last expression is the result; `[a, b] = f()` | `return a, b`; `a, b = f()`; `_` for an unused part |
| `type Pivot` + `Pivot.new(p, 0)` | `@udt class Pivot:` with typed fields and defaults (`from pynecore.core.pine_udt import udt`); `Pivot.new(p, 0)` works |
| `method touch(Pivot this, float v)` + `pivot.touch(v)` | a plain function `def touch(this: Pivot, v: float)` called as `touch(pivot, v)`; the dot form fails on your own types |
| arrays, `a.push(x)`, `array.from(1, 2)` | Python lists with the `array` functions: `array.push(a, x)`, `array.get(a, i)`, `array.from_items(1, 2)` |
| `map.new<string, float>()`, `matrix.new<float>(2, 2, 0)` | `map.new()` (a dict), `matrix.new(2, 2, 0.0)`, with the `map` and `matrix` functions |
| `str.tostring(x, "#.##")`, `str.format("{0}", x)` | `string.tostring(...)`, `string.format(...)` (the module is `string`) |
| `#FF000080`, `color.new(c, 50)` | `color.rgb(255, 0, 0, 50)` (last arg is transparency 0–100), `color.new(c, 50)`, or 6/8-digit `color.Color("#FF000080")` (never 3/4-digit `#F00`, which misparses); **never** pass a raw hex string `"#FF0000"` to color args (`AttributeError` at runtime) |
| `line.new`, `label.new`, `box.new`, `table.new`, `polyline`, `linefill` | same; keep what you draw in `Persistent[list]` to move/delete it. **Default limit is only 50** per family — set `max_lines_count`, `max_labels_count`, `max_boxes_count`, `max_polylines_count` in `@script.indicator(...)` for complex scripts |
| `request.security("BINANCE:ETHUSDT", "D", close)` | symbol is Market's `VENUE:CODE` (`"OKX:ETH/USDT"` or `"OKX:ETHUSDT"`). Look up unfamiliar venues via `market.instruments.search`. **Timeframe must be strict TradingView uppercase** (`"1"`, `"15"`, `"60"`, `"240"`, `"D"`, `"W"`, `"M"`, `"30S"`), **never** `"1h"`/`"4h"`/`"1d"` |
| `request.security(..., close[1], lookahead=barmerge.lookahead_on)` | same call: every chart bar gets the previous closed period's value. PyneCore 6.10.7 never reproduces historical lookahead: without `[1]`, same-symbol `lookahead_on` returns the developing (built-so-far) value on both history and real time, and cross-symbol returns `na` until closed |
| `request.security_lower_tf(...)` | same: returns a list per chart bar |
| `ticker.heikinashi(syminfo.tickerid)` | supported with `request.security(...)` |
| `alertcondition(cond, "Title")` | `alertcondition(cond, title="Title")` directly in `main.py` with a string literal title so Chart's alert picker lists it. `alert()` reaches no alert here |

Plot titles are the output ids users and alerts see: keep the script's. Every plot is called on
every bar, as in Pine.

## Critical PyneCore 6.10.7 & TALYX Runtime Pitfalls

1. **Pine `int` & bare `int(x)` return `float` (and 1-arg only)**: Inside a `@pyne` file, `input.int`, `bar_index`, `time`, `array.size`, `Persistent[int]`, `Series[int]`, and **bare `int(x)`** (rewritten to 1-arg `safe_int`, returning `float`) all produce `float` at runtime. For Python `list` indexing/slicing, `range(a, b)`, `[0] * n`, bitwise ops, `:d` formatting, or `int(s, 16)`, use **`array.get`/`array.set`** or **`from builtins import int as py_int`** / **`builtins.int(x)`** (never bare `int(x)`).
2. **Float tolerance (`1e-10`) & division by zero**:
   - Always use **`x is None` / `x is not None`**, never `x == None` / `x != None` (rewritten to `x - None` -> `TypeError` on floats/Pine ints).
   - Never use `<`, `>`, `<=`, `>=` on non-numbers (`str`, `tuple`, `Color`, `datetime`; rewritten to `a - b` -> `TypeError`); use `operator.lt/gt/le/ge` or numeric keys.
   - Always use **`na(x)`** to test missing values (`x != x` is always `False`). Guard `/` by `0` explicitly: `1.0 / 0.0` yields `inf`, where `na(inf)` is `True` but `inf > 100` is ALSO `True`!
3. **`and` / `or` always return `bool`**: `x = a or default` sets `x = True` instead of `a`. Always write `x = a if a else default` (or `nz(a, default)` for `na`).
4. **Shadowing & `pynecore.lib` subscripts**:
   - Never assign a local/loop/comprehension/lambda variable with the same name as `range`, `float`, or ANY symbol imported via `from pynecore.lib import ...` (`high`, `low`, `line`, `label`, `box`, `color`, `time`, ...) — `ImportNormalizer` silently rewrites reads back to `lib.<name>`.
   - Never subscript `line.all[...]`, `label.all[...]`, `box.all[...]`, `syminfo.ticker[...]`, or `timeframe.period[...]` directly (mis-rewritten as a `Series` circular buffer -> `NA` on `[-1]` or `IndexError`); assign to a local variable first (`items = line.all; items[-1]`).
5. **`Series` & `Persistent` declarations**: Always initialize `Series[T]` at declaration (`x: Series[float] = na(float)` — bare `x: Series[float]` stays `NA` permanently); assign `ta.*` to `Series[float]` before `[1]`; only use `Series`/`Persistent` on function-body `AnnAssign` (and plain positional params for `Series`), never return annotations or module top level.
6. **Call-site & scope rules**:
   - Never call `ta.*` / stateful helpers inside `for`/`while`/comprehensions (iterations share 1 rolled-back state slot), Python `class` methods, or dynamic callees (`fns[k](...)`, `(ta.ema if c else ta.sma)(...)`). Use `@udt` + standalone functions and unrolled calls.
   - `plot*`, `hline`, `fill`, `bgcolor`, `barcolor` **must** be called directly inside `def main()`, never in helper functions.
   - Never use `global`, mutate module-level objects (`OuterWriteTransformer`), or reassign enclosing `Persistent` vars via `nonlocal` inside nested functions (return the new value to `main()` or mutate a `Persistent` dict/list/@udt).
7. **Imports, `math`, & `display`**: Omit `from __future__ import annotations` when using `request.security*` or `@script.strategy` (`SyntaxError`); `pynecore.lib.math` has no `math.inf`/`math.nan` (use `float('inf')`/`na(float)` or `import math as py_math`); never do arithmetic on `display.*` (sequential IntEnum `0..5`, not bitflags — arithmetic collides with `display.none`).
8. **Empty TALYX session hours**: `session.is*` flags are always `False`, and **bare `ta.vwap` / `ta.vwap(hlc3)` always returns `na`**. Always pass an explicit anchor, e.g. `ta.vwap(hlc3, timeframe.change("D"))`.
9. **Unsupported Pine APIs**: `dynamic_requests=True`, `request.security_lower_tf(ticker.heikinashi(...))`, `ticker.renko`/`kagi`/`linebreak`/`pointfigure`, and `request.dividends`/`splits`/`earnings`/`financial`/`economic`/`quandl`.

## A whole script

```pine
//@version=6
indicator("Trend strength", overlay=false)
up = input.color(color.teal, "Up color")
dn = input.color(color.red, "Down color")
var int streak = 0
streak := close > close[1] ? streak + 1 : 0
[macdLine, signalLine, _] = ta.macd(close, 12, 26, 9)
yesterday = request.security(syminfo.tickerid, "D", close[1], lookahead = barmerge.lookahead_on)
spread = macdLine - signalLine
plot(spread, "Spread", spread >= spread[1] ? up : dn, style = plot.style_columns)
plot(streak, "Streak")
plot(100 * (close / yesterday - 1), "From yesterday %")
alertcondition(ta.crossover(macdLine, signalLine), "MACD cross")
```

```python
"""@pyne"""
from pynecore.lib import alertcondition, barmerge, close, color, input, plot, request, script, syminfo, ta
from pynecore.types import Persistent, Series


@script.indicator("Trend strength", overlay=False)
def main(up: color.Color = input.color(color.teal, "Up color"),
         dn: color.Color = input.color(color.red, "Down color")):
    streak: Persistent[int] = 0
    streak = streak + 1 if close > close[1] else 0
    macd_line, signal_line, _ = ta.macd(close, 12, 26, 9)
    yesterday = request.security(syminfo.tickerid, "D", close[1], lookahead=barmerge.lookahead_on)
    spread: Series[float] = macd_line - signal_line
    plot(spread, "Spread", color=up if spread >= spread[1] else dn, style=plot.style_columns)
    plot(streak, "Streak")
    plot(100 * (close / yesterday - 1), "From yesterday %")
    alertcondition(ta.crossover(macd_line, signal_line), title="MACD cross")
```

A type with a method, and a function PyneCore lacks:

```python
"""@pyne"""
from pynecore.core.pine_udt import udt
from pynecore.lib import close, high, math, plot, script, ta
from pynecore.types import Persistent, Series


@udt
class Level:
    price: float = 0.0
    hits: int = 0


def touch(this: Level, value: float) -> Level:  # Pine: method touch(Level this, float value)
    if math.abs(value - this.price) <= this.price * 0.001:
        this.hits += 1
    return this


def clamp(value, lo, hi):  # custom helper
    return math.max(lo, math.min(hi, value))


@script.indicator("Level touches")
def main():
    hi: Series[float] = ta.highest(high, 50)
    level: Persistent[Level] = Level.new(hi, 0)
    if ta.change(hi) != 0:
        level = Level.new(hi, 0)
    touch(level, close)
    plot(clamp(level.hits, 0, 10), "Touches")
```

A library brought over as a module of the indicator's folder. Save `main.py` first, then
`levels/bands.py`; `main.py`'s check reports the missing module until then, so save it again after:

```python
# levels/bands.py -- the converted library
"""@pyne"""
from pynecore.lib import ta


def envelope(source, length, width):
    basis = ta.sma(source, length)
    return basis * (1 + width), basis * (1 - width)
```

```python
# levels/main.py -- Pine: import someone/Bands/2 as bands
"""@pyne"""
from pynecore.lib import close, plot, script

import bands


@script.indicator("Envelope", overlay=True)
def main():
    upper, lower = bands.envelope(close, 20, 0.02)
    plot(upper, "Upper")
    plot(lower, "Lower")
```

## Check before you hand it over

1. Save it with `chart.write_indicator`; inspect `check.error`, `check.line`, `check.warnings`,
   `check.outputs`, `check.allNaOutputs`, and `check.smokeRun`. `write_indicator` automatically runs
   both a static AST pre-check and a 260-bar (+ 1 forming tick) synthetic smoke run (8s timeout,
   including offline `request.security*` feeds, default input round-trip, and wire JSON verification).
   Fix errors and inspect any `warnings` or `allNaOutputs` before attaching to a chart.
2. Put it on a chart and read `chart.read_data`: `indicators[].error` (with `line`) says what failed
   on real bars; verify sample values are finite and sensible, not only that there is no error.
3. If it reads another timeframe or lower-timeframe bars (`request.security`, `lookahead`,
   `security_lower_tf`), ask the user to compare a few signals with TradingView: which bar they land
   on, and whether they move while the bar forms.
4. Tell the user what you changed from the original (functions you wrote, libraries converted,
   strategy parts left out) and anything that may behave differently from TradingView.
