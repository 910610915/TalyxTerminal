---
name: Quant research
description: Signal, allocation, Rust strategy backtests, notebooks, and snapshot library via 26 public actions.
---

Use `quant.<action>`. Read `platform.ai.guide` first:
- `strategy`: `Strategy` (`on_bars`/`on_bar`/`on_tick`/`on_trade`/`on_aggregated_bar`/`on_timer`), 23 `ctx.indicators`, `modify_position`, `broker.order`, `positions()`.
- `market-rules`: 8 markets (incl. TW), margin/costs, Bid/Ask, `latencyMs`, Sweep/WF, `verify_on_ticks`.
- `research`: Signal/Allocation/Notebook `q.*`. `migration`: Pine/MQL5.

## Objects
- To inherit the user's Quant defaults, omit unspecified preset, code, dates, capital and fill on creation. Honor explicit requests. Check returned settings and market compatibility before running.
- `list_objects`, `create_object` (`signal`/`allocation`/`strategy`/`notebook`; presets via `read_resources`, e.g. `strategy_ma_cross`, `strategy_trade_flow_momentum`), `read_object` (`summary`/`options`/`data_defaults`/`code`/`notebook`/`kernel`), `delete_object`.
- Pass `expectedVersion` (+`expectedProjectDigest` for code) to `update_object`/`write_cell`/`manage_run(op:"apply")`. Clear end: `data:{until:null}`; edits drop `freezeId`.
- `validate_object`: `formula`/`code`/`universe`/`signal_inputs`/`sweep`/`walk_forward`/`notebook_extract`.

## Runs & Screening
- `start_run`: `single`/`sweep`/`walk_forward`/`notebook_backtest` (`cacheOnly:true` skips fetch). `402`->0 runs: `market.estimate_fetch`->`market.fetch(billing:"paid",maxCostUsd)`->retry. `chartLayer`->`chart.write_chart`.
- `list_runs`, `manage_run` (`cancel`/`annotate`/`apply`/`save_shock`/`delete`), `analyze_run` (`lookahead`/`by_year`/`strategy_cost_sensitivity`/`expand_cell`/`verify_on_ticks`; supports `end`/`cacheOnly`).
- `evaluate_formulas`: read-only batch screening (1–200 formulas) + library correlation (`compareLibraryVersionIds`/`compareAllLibrarySignals`, `cacheOnly`); no objects/runs created.
- `read_run` `part`: `summary`/`results`/`work`/`chartLayer`/`materials`/`code`/`lookahead`, plus kind-specific sections (see schema).
- `read_run_table`: `trades`/`orders`/`fills`/`ledger`/`daily`/`rebalances`/`log`/`cells`/`windows`/`crossSection`/`values`/`periods` (`filter`: scalar/list).

## Library & Resources
- `preview_snapshot_import`, `publish_snapshot` (`from_run`/`from_import`, `onUnmatched`/`rerun`), `read_library`, `read_library_values`, `manage_library`.
- `write_cell`, `run_cell`, `control_notebook_kernel`, `freeze_research_bars`, `write_research_list`, `manage_folders`, `read_resources`, `install_packages`.
