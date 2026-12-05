---
name: Chart
description: The workspace's charts, indicators and alerts. Read what a chart shows, make and edit charts, set alerts.
---

Find charts with chart.read_chart {view:"list"}.

Usual calls
- New chart: chart.write_chart {operation:{op:"create", symbol:"AAPL", timeframe:"1d", indicators:[{name:"sma", params:{period:50}}]}} -> chartId and openTarget. Show with platform.panels.open_target {module:"chart", panelType:"main", objectId:"chart:<chartId>"}.
- Edit chart: chart.read_chart {view:"one", chartId}, then chart.write_chart {operation:{op:"edit", chartId, baseRevision, changes}}. Batch related changes; on revision conflict, read again.
- Indicators: chart.read_indicator {view:"one", name} gives inputs and output ids (built-in and user).
- Custom indicator: read platform.ai.guide {module:"chart", topic:"indicators"} (Pine: "pine"; MQL5 .mq5: "mql5"), then chart.write_indicator {operation:{op:"create", name, content}}. Fix check.error via op:"update".
- Order flow: set chartType:"footprint" via write_chart, add built-in cvd, delta or liquidity_heatmap, and create alerts on cvd, delta or footprint alertconditions (stacked_buy/stacked_sell). Jump to an earnings/event date via objectId:"instrument:<id>/<tf>@YYYY-MM-DD" and read details via market.read_events.
- Research overlays: chart.write_chart {operation:{op:"create", layers:[layer]}} takes a ResearchLayer or FileRef, reuses matching layer id, returns openTarget. Remove with {op:"remove", chartId, baseRevision, layers:[id]}.
- Alerts: chart.write_alert {operation:{op:"create", target, conditions, frequency}} using indicator output ids. Updates merge fields. Watchlists and screens live in Market (market.read_watchlist / write_watchlist / read_screen / write_screen).

Editing commands, templates, backfill_chart, replay_chart and export_chart: platform.ai.guide {module:"chart", topic:"editing"}.

Conventions
- A-share charts open split+dividend adjusted (unlike Market's split-only default); state the price basis when quoting prices.
- chart.read_data covers the loaded range; report returned dates.
- Alerts monitor live bars while their workspace is open.
