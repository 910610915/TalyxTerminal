---
name: Quant research
description: Strategies (backtests), factors, models, allocations and notebooks. Build one, run it on a defined sample, read and compare its results.
---

Use quant.<action>. Updates merge; null resets. list_objects defaults to this workspace; scope:"all" searches all.

Usual order
- Backtest: create_object {kind:"strategy", preset:"crossover", data:{symbols:["binance:BTC/USDT"], timeframe:"1d", start:"2020-01-01"}, params:{fast:20, slow:100}} -> start_run {objectId}
- CFD / MQL5 EA: read the mql5 doc; symbols use mt5:<server>:<symbol>. Set run.{capital, currency, exchange:{leverage, positionMode}, costs:{commissionPerLot}, executionMode:"ticks"|"m1"}. Overnight swaps appear in read_run costs.swap.
- Factor: create_object {kind:"factor", formula:"-($close/Ref($close,5)-1)", data:{index:{symbol:"^GSPC"}, timeframe:"1d", start:"2018-01-01"}, run:{holding:5}} -> start_run. read_object options lists formula fields/operators.
- Change & compare: update_object -> start_run -> read_run {runId, compareTo}. Sweep: start_sweep {objectId, axes:[{name:"slow", values:[100,150]}]}
- Model: create_object {kind:"model", data} -> read_object options -> update_object {params} -> check_model -> start_run
- Allocation: create_object {kind:"allocation", data:{symbols}, params} -> trial_allocation {objectId} -> start_run
- Own code: read the strategy/research/mql5 doc, save via create_object/update_object, fix codeErrors, then start_run.
- Notebook: create_object {kind:"notebook", name} -> write_cell {objectId, op:"add", source} -> run_cell {objectId, cellId}.
- Held-out: set run.heldOutFrom before tuning; finally plan_held_out -> validate_held_out {runId}, once.
- Deeper: read_run {runId, part}; rows/series: read_run_table {runId, table, start, end}, format:"file" for code.

Chart fills: quant.read_run {runId, part:"chartLayer"}, chart.write_chart {operation:{op:"create", layers:[data.layer]}}, then platform.panels.open_target with openTarget. Pass data.layer unchanged.

start_run returns its result. Pin inputs via libraryInputs {name:versionId} (read_object gives saved pins; read_run {part:"inputVersions"} gives frozen ones).

Numbers
- start/end are inclusive; omitted end = latest close (or earlier stale signal date). tested.start/end = days tested.
- Fractions unless name ends in Pct/Bps; declared params show unit in options.
- Factor group returns are demeaned by default; turnover = share replaced. Annualization uses the trading calendar.
