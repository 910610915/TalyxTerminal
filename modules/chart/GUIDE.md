---
name: Chart
description: The workspace's charts, multi-chart panels, indicators and alerts. Read, edit, navigate and manage charts and alerts.
---

Find charts via chart.read_chart {view:"list"}. Active layout/sync/locks appear in view refs.

Usual calls
- Create: chart.write_chart {operation:{op:"create", symbol:"AAPL", timeframe:"1d", chartType?, priceBasis?, adjustment?, indicators:[{name:"sma", params:{period:50}}]}} -> chartId, openTarget; open via platform.panels.open_target {module:"chart", panelType:"main", objectId:"chart:<chartId>"}.
- Edit/undo: chart.read_chart {view:"one", chartId} (canUndo/canRedo, replay, errors/outputs), then chart.write_chart {operation:{op:"edit"|"remove"|"delete"|"undo"|"redo", ...}}. Retry stuck indicators via chart.retry_indicator {chartId, instanceId?}.
- Multi-chart: chart.manage_panel {panelId?, arrangement? ("1".."8v"), charts?, activeChartId?, sync?, lockedCharts?, dom?, rightPanel?}.
- Navigate: chart.navigate_chart {chartId, op:"goto_time"|"goto_range"|"jump_latest"|"reset_view"|"set_auto_scale", at?, from?, to?, autoScale?}.
- Indicators & derived: chart.read_indicator {view:"list"|"one", name, source? ("builtin"|"user"|"derived"), includeSource?, file?}. Derived metrics use source:"derived", name:"<provider>:<key>" (market.read_derived_catalog) in write_chart/read_data/write_alert (output:"value") or PyneCore "@<provider>/<key>".
- External signals: builtin external_signals (params:{channel:"<channelId>"}) or pynecore.lib.signals (topic:"indicators"); signal-reading indicators cannot back alerts.
- Custom script: read platform.ai.guide {module:"chart", topic:"indicators"} ("pine"/"mql5"), then chart.write_indicator {operation:{op:"create"|"update"|"delete"|"reload", ...}} (AST pre-check + smoke).
- Order flow: chartType:"footprint", cvd/delta/liquidity_heatmap, footprint alertconditions (stacked_buy/stacked_sell). Jump to events: objectId:"instrument:<id>/<tf>@YYYY-MM-DD".
- Research overlays: write_chart {operation:{op:"create", layers:[layer]}} (reuses id); op:"remove" removes.
- Alerts: chart.write_alert {operation:{op:"create"|"update"|"update_latest"|"pause"|"resume"|"delete"|"clear_log", ...}}. Watchlists/screens live in Market.

Editing, drawings, templates, backfill_chart, replay_chart, export_chart: platform.ai.guide {module:"chart", topic:"editing"}.

Conventions
- A-share charts open split+dividend adjusted; state price basis when quoting prices.
- chart.read_data covers the loaded range; report returned dates.
- Alerts monitor live bars while their workspace is open.
