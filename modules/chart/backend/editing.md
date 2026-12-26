# Panel edits, multi-chart layouts, navigation and chart windows

## Multi-chart panel management & viewport navigation

- `chart.manage_panel` controls a mounted Chart panel's multi-chart grid, slot charts, active chart, sync switches, chart locks, DOM ladder, and right rail:
  - `arrangement`: `"1"`, `"2h"`, `"2v"`, `"3h"`, `"3v"`, `"3l"`, `"3r"`, `"3t"`, `"3b"`, `"4"`, `"4h"`, `"4v"`, `"4l"`, `"4t"`, `"5"`, `"5h"`, `"5l"`, `"6"`, `"6v"`, `"6h"`, `"7"`, `"8"`, `"8v"`.
  - `charts`: ordered list of 1–8 chart ids to place into the grid slots (if `arrangement` is omitted, picks the default layout for that count).
  - `activeChartId`: focus one chart slot in the panel.
  - `sync`: partial patch `{symbol?, interval?, crosshair?, time?, dateRange?, drawings?, replay?, timeZone?}`.
  - `lockedCharts`: `{chartId: true|false}` locks slots against external symbol jumps.
  - `dom`: `true|false` toggles the DOM ladder; `rightPanel`: `"watchlist"|"alerts"|"objects"|null`.
  - Omit `panelId` to target the workspace's open Chart panel.
- `chart.navigate_chart {chartId, op, ...}` controls an open chart's viewport:
  - `op:"goto_time"` with `at` (ISO-8601 UTC or epoch ms);
  - `op:"goto_range"` with `from` and optional `to` (ISO-8601 UTC or epoch ms);
  - `op:"jump_latest"`, `op:"reset_view"`, or `op:"set_auto_scale"` with `autoScale: true|false`.

## Chart CRUD, undo/redo, retry & panel commands

- `chart.write_chart {operation:{op:"create", symbol, timeframe, chartType?, priceBasis?, adjustment?, indicators?}}` creates a chart (also accepts `importId`, `layers`, or `copyOf` alone).
- `op:"delete"` with `{chartId}` deletes a chart document and closes its slot in mounted panels (undoable via platform change history).
- `op:"undo"` / `op:"redo"` with `{chartId}` steps the chart's in-memory undo stack.
- `chart.retry_indicator {chartId, instanceId?}` recomputes one indicator (or all indicators) on an open chart.
- `chart.read_chart {view:"one", chartId}` includes live `canUndo`, `canRedo`, `replay`, and each indicator's runtime `error` and `outputs`.
- For panel operations pass `commands` in place of `changes`. Each command has a `type`, e.g. `[{type:"display.update",patch:{timeZone:"Asia/Singapore",scale:{mode:"log"}}},{type:"pane.update",id:"price",height:4}]`. Use `display.replace` for full settings and `pane.move` with `id,direction` (-1 or 1).
- `drawing.add` takes `value:{id,tool,points,settings,...}` (panel point times are UTC epoch ms). `drawing.update` takes `id,patch`. `drawing.bulk` takes optional `ids` and one of `locked,visible,remove`. `drawing.duplicate` takes `ids`. `drawing.reorder` takes `id,direction`. `drawings.replace` takes `drawings`.
- `indicator.add` takes `value:{id,definition:{source,id},paneId,params}`. `source` is `"builtin"`, `"user"`, or `"derived"` (for external `derived_value` metrics from data-source modules, `id` is `"<provider>:<key>"` and `params` accepts `style: "line"|"histogram"|"area"`, optional `timeframe`, `label`, `unit`, `binding`). `indicator.update` takes `id,patch` (including `styles` keyed by output id; `"value"` for derived metrics). `indicator.duplicate`, `indicator.reorder`, `indicators.replace` (`indicators` + `panes`). Use `op:"remove"` for batches containing deletions or group replacements.
- External `derived_value` metrics also work in `chart.write_chart` (`{name:"<provider>:<key>", source:"derived", params:{style:"histogram"}}`), `chart.read_data`, `chart.read_indicator` (`source:"derived"`), and `chart.write_alert` (`{kind:"indicator", name:"<provider>:<key>", source:"derived", output:"value"}`). Derived indicators never run in PyneCore subprocesses, align strictly with no-lookahead (`point.time <= bar.closeTime`), support left-scroll backfill, and never falsely trigger `outdated` on alerts.

### Common `display` patch keys (`display.update`)

| Key | Fields |
|---|---|
| `timeZone` | `"exchange"`, `"UTC"`, or IANA zone (`"Asia/Shanghai"`, `"America/New_York"`) |
| `scale` | `{mode: "regular"\|"log"\|"percent"\|"indexed", invert: bool, side: "left"\|"right"}` |
| `appearance` | `{up, down, borderUp, borderDown, wickUp, wickDown, background, vertGrid: bool, horzGrid: bool, watermark: bool}` |
| `precision` | `int \| null` (override price decimals) |
| `scales` | `{lastPriceLabel, lastPriceLine, countdown, indicatorLabels}` (booleans) |
| `alertLine` | `{color, width, style: "solid"\|"dashed"\|"dotted"}` |
| `statusLine` | `{title, ohlc, change, volume, indicatorArguments, indicatorValues}` (booleans) |
| `footprint` | `{mode: "auto"\|"trades", cluster: "bidAsk"\|"delta"\|"profile"\|"deltaProfile", step, poc, stacked, imbalanceRatio, minImbalanceRun, showCandle}` |
| `events` | `{enabled, corporate, earnings, macro}` (booleans) |
| `keepCenterOnTimeframe` | `bool` |

### Common drawing tools & `style` / `settings` keys

- **Lines & channels**: `trendline` (2 pts), `ray` (2), `extended_line` (2), `info_line` (2), `hline` (1), `horizontal_ray` (1), `vline` (1), `cross_line` (1), `arrow` (2), `parallel_channel` (3), `regression_trend` (2).
- **Shapes & annotations**: `rect` (2), `ellipse` (2), `triangle` (3), `path` (2+), `brush` (2+), `text` (1, requires `text`), `note` (1, requires `text`), `callout` (2, requires `text`), `price_label` (1), `arrow_marker` (1).
- **Fib, measurement & trade**: `fib` (2), `fib_extension` (3), `measure` (2), `date_range` (2), `price_range` (2), `date_price_range` (2), `anchored_vwap` (1), `long_position` (3), `short_position` (3), `volume_profile` (2).
- **`style`**: `{color, lineWidth, lineStyle: "solid"\|"dashed"\|"dotted", fillColor, fillOpacity, fontSize, textColor, fontWeight: 400\|600, fontStyle: "normal"\|"italic"}`.
- **Common `settings`**: `extendLeft`/`extendRight` (lines/channels/fib), `showLabel`/`showPrice` (hline/vline), `reverse`/`levels` (fib), `accountSize`/`riskPercent` (long/short position).

## Templates, backfill, replay, export & alerts

- Read global templates with `chart.read_chart {view:"templates"}`, then pass `templateId` for content. `chart.write_template` saves (`kind`: `indicators`/`chart`/`drawing`), applies (`templateId,chartId,baseRevision`), or deletes.
- With the chart open: `chart.backfill_chart {chartId,bars:500}` (or `to`), `chart.replay_chart {operation:{op:"start"|"step"|"stop",chartId,...}}`, `chart.export_chart {chartId,format:"csv"|"json"|"parquet"}`.
- `chart.write_alert {operation:{op:"update_latest",alertId,revision}}` upgrades an outdated alert to the latest on-disk indicator version.
- `chart.read_chart {view:"workspace"}` returns Chart engine/storage health and alert defaults.

## Research overlays

Embed `chart.layer_chart` with `{layer, focusTime?}`. Pass a ResearchLayer or a module's JSON FileRef. The view reads the instrument's candles from Market on the snapshot's timeframe and adjustment. It shares one time axis across price, the panes above it and the panes below it.

`write_chart {operation:{op:"create",layers:[layer]}}` opens a document on the first layer's instrument, timeframe and adjustment. A matching layer id reuses that document. Use the returned openTarget with `platform.panels.open_target`. To add or replace on a particular chart, use `{op:"edit",chartId,baseRevision,changes:[{kind:"layer",layer}]}`. To delete use `{op:"remove",chartId,baseRevision,layers:[id]}`. A saved document keeps its own snapshot even after the caller removes the source file.

Each point belongs to the most recent candle open at or before its timestamp. Coarser candles keep the last series value and every trade marker. A layer can cover up to 200,000 candles, 200,000 points per series and 20,000 trade markers.
