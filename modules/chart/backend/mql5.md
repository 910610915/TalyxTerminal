# Rewriting an MQL5 Indicator (`.mq5`) for Chart

Read `platform.ai.guide {module:"chart", topic:"indicators"}` first for Chart's indicator header, `input.*`, `plot`, and `write_indicator` workflow.

## Source Requirement
- Only `.mq5` source files can be converted. Compiled `.ex5` binaries are not supported — ask the user for the `.mq5` source code.

## Structure Mapping

| MQL5 (`.mq5`) | Chart Indicator (PyneCore Python) |
| --- | --- |
| `#property indicator_chart_window` | `overlay=True` in `@script.indicator(...)` |
| `#property indicator_separate_window` | `overlay=False` in `@script.indicator(...)` |
| `input int Period = 14;` | `period = input.int(14, "Period", minval=1)` |
| `input double Factor = 2.0;` | `factor = input.float(2.0, "Factor")` |
| `input bool ShowSignal = true;` | `show_signal = input.bool(true, "Show Signal")` |
| `input ENUM_APPLIED_PRICE` | `src = input.source(close, "Source")` |
| `OnCalculate(rates_total, prev_calculated, ...)` | Top-level `main()` executed bar-by-bar in chronological order (oldest to newest) |
| `SetIndexBuffer` + `DRAW_LINE` / `DRAW_HISTOGRAM` | `plot(value, "Title", color=..., style=plot.style_histogram)` |
| `DRAW_ARROW` / `DRAW_SECTION` | `plotshape(...)` or `plotchar(...)` |
| `EMPTY_VALUE` / `0.0` sentinel | `na` (never emit `0.0` for missing bars) |
| `ArraySetAsSeries(buf, true)` (`buf[0]` is newest) | Historical lookback is `series[1]`, `series[2]`, ... (`series` or `series[0]` is current bar) |
| `tick_volume` / `volume` | `volume` (CFD instruments automatically display Tick volume on Chart) |
| `Alert(...)` / `SendNotification(...)` | `alertcondition(cond, title="...", message="...")` |

## Built-in TA Equivalents
- `iMA(..., MODE_SMA)` -> `ta.sma(src, period)`
- `iMA(..., MODE_EMA)` -> `ta.ema(src, period)`
- `iMA(..., MODE_SMMA)` -> `ta.rma(src, period)`
- `iMA(..., MODE_LWMA)` -> `ta.wma(src, period)`
- `iRSI` -> `ta.rsi(src, period)`
- `iATR` -> `ta.atr(period)`
- `iBands` -> `ta.bb(src, period, mult)`
- `iMACD` -> `ta.macd(src, fast, slow, signal)`
- `iStochastic` -> `ta.stoch(close, high, low, k_period)`
- `iHighest` / `iLowest` -> `ta.highest(high, period)` / `ta.lowest(low, period)`

## Stateful & Recursive Buffers
- Replace `static` variables or recursive `buf[i] = alpha * x + (1 - alpha) * buf[i-1]` with `Persistent` state (e.g. `prev: Persistent[float] = na`) updated once per bar in `main()`.
- Never peek ahead (`buf[i + 1]` in chronological order) unless explicitly porting a repainting ZigZag; note any repainting behavior clearly to the user.
- For multi-timeframe `iMA(NULL, PERIOD_H1, ...)`, use `request.security(syminfo.tickerid, "60", ...)` with non-repainting closed-bar semantics.

## Verification
- Save with `chart.write_indicator {operation:{op:"create", name:"<slug>.py", content}}` and inspect `check.error` / `check.line`.
- Attach to a chart via `chart.write_chart` and read sample values with `chart.read_data` to confirm finite outputs and no unexpected `na` tail.
