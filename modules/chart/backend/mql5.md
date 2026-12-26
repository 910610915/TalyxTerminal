# Rewriting an MQL5 Indicator (`.mq5`) for Chart

Read `platform.ai.guide {module:"chart", topic:"indicators"}` first for Chart's indicator header, `input.*`, `plot`, and `write_indicator` workflow.

> **Expert Advisors (`OnTick` / `CTrade` / `OrderSend`)**: Chart runs indicators only. When the user brings an MQL5 Expert Advisor or trading strategy to backtest or migrate, read `platform.ai.guide {module:"quant", topic:"migration"}` and build it as a Quant Strategy instead. Only use this guide when porting indicator buffers/plots to Chart.

## Source & `#include` Requirements
- Only `.mq5` source files can be converted. Compiled `.ex5` binaries are not supported — ask the user for the `.mq5` source code.
- **`#include <...>` / `#include "..."` dependencies**: If you have web search / internet access, proactively search for the public or open-source include library's source or official documentation (such as standard MQL5 `<MovingAverages.mqh>` or published GitHub/MQL5 CodeBase libraries) and port the needed functions alongside the indicator (inline or as a helper module in the same multi-file folder). Only when an included file is closed-source, private, or genuinely cannot be found online should you tell the user which include is missing and ask them to provide it — never fabricate or guess its logic.

## Structure Mapping

| MQL5 (`.mq5`) | Chart Indicator (PyneCore Python) |
| --- | --- |
| `#property indicator_chart_window` | `overlay=True` in `@script.indicator(...)` |
| `#property indicator_separate_window` | `overlay=False` in `@script.indicator(...)` |
| `input int Period = 14;` | Parameter of `def main(...)`: `period: int = input.int(14, "Period", minval=1)` |
| `input double Factor = 2.0;` | Parameter of `def main(...)`: `factor: float = input.float(2.0, "Factor")` |
| `input bool ShowSignal = true;` | Parameter of `def main(...)`: `show_signal: bool = input.bool(True, "Show Signal")` |
| `input ENUM_APPLIED_PRICE` | Parameter of `def main(...)`: `src = input.source(close, "Source")` |
| `input enum` (custom MQL5 enum) | `StrEnum` class with `input.enum(Mode.FAST, "Mode")` (never integer enum values) |
| `OnCalculate(rates_total, prev_calculated, ...)` | `def main(...)` is invoked automatically once per bar in chronological order (oldest to newest) |
| `SetIndexBuffer` + `DRAW_LINE` / `DRAW_COLOR_LINE` / `DRAW_HISTOGRAM` | `plot(value, "Title", color=..., style=plot.style_histogram)` directly in `main()` (pass dynamic per-bar `Color` for `DRAW_COLOR_LINE`) |
| `DRAW_HISTOGRAM2` / `DRAW_FILLING` / `DRAW_CANDLES` | `p1 = plot(v1, ...); p2 = plot(v2, ...); fill(p1, p2, color=...)` / `plotcandle(o, h, l, c, "Title", color=...)` directly in `main()` |
| `DRAW_ARROW` / `DRAW_SECTION` / `ObjectCreate` (`OBJ_TREND`, `OBJ_RECTANGLE`, `OBJ_TEXT`) | `plotshape(...)` / `plotchar(...)` for arrows; `line.new` / `box.new` / `label.new` kept in `Persistent[list]` for chart objects |
| `EMPTY_VALUE` / `0.0` sentinel | `na(float)` (never emit `0.0` for missing bars); test with `na(x)` |
| `ArraySetAsSeries(buf, true)` (`buf[0]` is newest) | Historical lookback is `series[1]`, `series[2]`, ... (`series` or `series[0]` is current bar); declare `x: Series[float] = ...` (or `PersistentSeries[float]`) |
| `tick_volume` / `volume` | `volume` (CFD instruments automatically display Tick volume on Chart) |
| `Alert(...)` / `SendNotification(...)` | `alertcondition(cond, title="Literal Title", message="...")` directly in `main.py` |

## High-Frequency MQL5 Porting Rules

1. **NEVER wrap `main()` in an `OnCalculate` full-history `for` loop**: PyneCore already calls `main()` once per bar from oldest to newest. Looping over `0..bar_index` inside `main()` turns the indicator $O(N^2)$ and triggers the timeout. Compute only the current bar using `Series[T]` lookback (`x[1]`) and `Persistent[T]` accumulators.
2. **Global arrays & helper state**: PyneCore forbids `global` and mutating module-level bindings inside functions. Replace MQL5 global buffers/arrays with `Persistent[list]` (e.g. `buf: Persistent[list] = []`) or `PersistentSeries[float]` declared in `main()`, and pass them into helper functions as arguments.
3. **Historical back-writes (`buf[i - k] = val`)**: `plot()` only emits the value for the current bar.
   - For fixed-lag signals/pivots (e.g. fractals confirmed `k` bars later), use `plot(val, "Pivot", offset=-k)` or `plotshape(..., offset=-k)`.
   - For arbitrary historical edits (ZigZag legs, swing boxes, zones), draw with `line.new` / `label.new` / `box.new` kept in a `Persistent[list]`, and raise `max_lines_count` / `max_labels_count` / `max_boxes_count` in `@script.indicator(...)` (default is only 50).
4. **Colors (MQL5 BGR vs RGB)**: MQL5 integer color literals (`0x00BBGGRR`) are BGR; convert to `color.rgb(r, g, b)` or 6/8-digit `color.Color("#RRGGBB")` (never 3/4-digit `#F00`). Never pass a raw hex string `"#FF0000"` to color parameters (`AttributeError` at runtime).
5. **Indicator handles & MTF calls (`iMA`/`iATR`/`CopyBuffer`/`CopyClose`)**: Never place `ta.*` or `request.security(...)` inside conditional branches or `for` loops (loop iterations share one rolled-back state slot / one security context). Call them unconditionally on every bar at fixed call sites.
6. **Timeframes (`PERIOD_*` -> TradingView uppercase strings)**:

| MQL5 `PERIOD_*` | `request.security` timeframe |
| --- | --- |
| `PERIOD_M1` / `M5` / `M15` / `M30` | `"1"` / `"5"` / `"15"` / `"30"` |
| `PERIOD_H1` / `H2` / `H4` / `H12` | `"60"` / `"120"` / `"240"` / `"720"` |
| `PERIOD_D1` / `W1` / `MN1` | `"D"` / `"W"` / `"M"` |

Never pass `"1h"`, `"4h"`, or `"1d"` to `request.security` or `timeframe.change`.

7. **C/MQL5 integer division**: Python `/` returns `float` (and `a / 0` yields `inf`, where `inf > 0` is `True` even though `na(inf)` is `True`), and `//` floors toward $-\infty$ (differs from C on negatives). Guard zero denominators and use `builtins.int(a / b)` (`import builtins`) for C-style integer division.
8. **PyneCore 6.10.7 runtime traps**:
   - All `input.*` calls **must** be normal parameter defaults of `def main(...)` (no `*`/`/` params, never inside `main()`).
   - `plot*` / `hline` / `fill` / `bgcolor` / `barcolor` **must** be called directly in `main()`, never in helpers.
   - Always initialize `Series[T]` at declaration (`x: Series[float] = na(float)` — bare `x: Series[float]` stays `NA` permanently), and assign `ta.*` to `Series[float]` before `[1]`.
   - `Pine int` (`input.int`, `bar_index`, `Persistent[int]`, `Series[int]`, and bare `int(x)`, rewritten to 1-arg `safe_int` returning `float`) is `float` at runtime: for Python `list` indexing/slicing, `range(...)`, `[0] * n`, bitwise ops, or `:d`, use `array.get`/`array.set` or `from builtins import int as py_int` / `builtins.int(x)` (never bare `int(x)`).
   - Always use `x is None` / `x is not None` (never `== None`/`!= None`), never `<`/`>` on strings/tuples/Colors, and use `na(x)` (never `x != x`).
   - `and` / `or` always return `bool`: write `a if a else default` or `nz(a, default)`, never `a or default`.
   - Never shadow `range`, `float`, or ANY name imported via `from pynecore.lib import ...` (`high`, `low`, `line`, `label`, `box`, `color`, `time`, ...); never subscript `line.all[...]` / `syminfo.ticker[...]` directly (bind to a local var first).
   - Never call `ta.*` in `class` methods, loops, or dynamic callees (`fns[k](...)`), never reassign `Persistent` vars with `nonlocal` in nested functions, omit `from __future__ import annotations` with `request.security*`, and pass an explicit anchor to `ta.vwap` (`timeframe.change("D")`).

## Built-in TA Equivalents
- `iMA(..., MODE_SMA / EMA / SMMA / LWMA)` -> `ta.sma` / `ta.ema` / `ta.rma` / `ta.wma`
- `iRSI` -> `ta.rsi(src, period)`; `iATR` -> `ta.atr(period)`; `iBands` -> `ta.bb(src, period, mult)`
- `iMACD(fast, slow, signal)` -> `macd, _, _ = ta.macd(src, fast, slow, signal)` (note: MQL5 uses **SMA** for the signal line `ta.sma(macd, signal)`, whereas Pine `ta.macd` uses EMA)
- `iStochastic(k, d, slowing)` -> `raw_k = ta.stoch(close, high, low, k); k_line = ta.sma(raw_k, slowing); d_line = ta.sma(k_line, d)`
- `iHighest` / `iLowest` -> returns bar shift: `-ta.highestbars(high, period)` / `-ta.lowestbars(low, period)` (price value: `ta.highest(high, period)` / `ta.lowest(low, period)`)
- SuperTrend: `ta.supertrend(factor, atr_len)` returns `(line, direction)` with **`-1 = uptrend, +1 = downtrend`** (opposite of common MQL5 `+1 = up` conventions).

## Stateful & Recursive Buffers
- Replace `static` variables or recursive `buf[i] = alpha * x + (1 - alpha) * buf[i-1]` with `Persistent` state (e.g. `prev: Persistent[float] = na(float)`) or `PersistentSeries[float]` (when `[1]` indexing is needed) updated once per bar in `main()`.
- Never peek ahead (`buf[i + 1]` in chronological order) unless explicitly porting a repainting ZigZag; note any repainting behavior clearly to the user.
- For multi-timeframe `iMA(NULL, PERIOD_H1, ...)`, write a helper `def htf_sma(n): s: Series[float] = ta.sma(close, n); return s[1]` and call `request.security(syminfo.tickerid, "60", htf_sma(period), lookahead=barmerge.lookahead_on)` (never `ta.sma(...)[1]` directly) for non-repainting closed-bar semantics.

## Verification
- Save with `chart.write_indicator {operation:{op:"create", name:"<slug>.py", content}}` and inspect `check.error`, `check.line`, `check.warnings`, `check.outputs`, `check.allNaOutputs`, and `check.smokeRun`.
- Attach to a chart via `chart.write_chart` and read sample values with `chart.read_data` to confirm finite outputs and no unexpected `na` tail.
