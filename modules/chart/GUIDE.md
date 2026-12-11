---
name: Chart
description: The workspace's charts, multi-chart panels, indicators and alerts. Read, edit, navigate and manage charts and alerts.
---

Find charts with chart.read_chart {view:"list"}. Active panel layout/sync/locks appear in view refs.

Usual calls
- New chart: chart.write_chart {operation:{op:"create", symbol:"AAPL", timeframe:"1d", chartType?, priceBasis?, adjustment?, indicators:[{name:"sma", params:{period:50}}]}} -> chartId and openTarget. Show with platform.panels.open_target {module:"chart", panelType:"main", objectId:"chart:<chartId>"}.
- Edit / delete / undo: chart.read_chart {view:"one", chartId} (includes canUndo, canRedo, replay, indicator errors/outputs), then chart.write_chart {operation:{op:"edit"|"remove"|"delete"|"undo"|"redo", ...}}. Recompute stuck indicators via chart.retry_indicator {chartId, instanceId?}.
- Multi-chart panel: chart.manage_panel {panelId?, arrangement? ("1".."8v"), charts?, activeChartId?, sync?, lockedCharts?, dom?, rightPanel?}.
- Navigate viewport: chart.navigate_chart {chartId, op:"goto_time"|"goto_range"|"jump_latest"|"reset_view"|"set_auto_scale", at?, from?, to?, autoScale?}.
- Indicators: chart.read_indicator {view:"one", name, includeSource?, file?} gives inputs, outputs, visibleRange and source directly (built-in and user).
- Custom indicator: read platform.ai.guide {module:"chart", topic:"indicators"} (Pine: "pine"; MQL5: "mql5"), then chart.write_indicator {operation:{op:"create"|"update"|"delete"|"reload", ...}}. Save automatically runs AST pre-check + 80-bar smoke run; fix check.error and review check.warnings/allNaOutputs.
- Order flow: chartType:"footprint", built-in cvd/delta/liquidity_heatmap, footprint alertconditions (stacked_buy/stacked_sell). Jump to events via objectId:"instrument:<id>/<tf>@YYYY-MM-DD".
- Research overlays: write_chart {operation:{op:"create", layers:[layer]}} (reuses matching layer id); remove via op:"remove".
- Alerts: chart.write_alert {operation:{op:"create"|"update"|"update_latest"|"pause"|"resume"|"delete"|"clear_log", ...}}. Watchlists/screens live in Market.

Editing commands, display/drawing keys, templates, backfill_chart, replay_chart and export_chart: platform.ai.guide {module:"chart", topic:"editing"}.

Conventions
- A-share charts open split+dividend adjusted; state price basis when quoting prices.
- chart.read_data covers the loaded range; report returned dates.
- Alerts monitor live bars while their workspace is open.
