---
name: Quant research
description: Signal research, portfolio allocation, strategy backtests, notebooks, and immutable snapshot library via 25 public actions.
---

Use `quant.<action>`. Read the `strategy` or `research` topic before coding.

## Objects
- To inherit the user's Quant defaults, omit unspecified preset, code, dates, capital and fill on creation. Honor explicit requests. Check returned settings and market compatibility before running.
- `list_objects` in the active workspace (or scope "all"). Use `create_object` for signal (formula, multi_factor, tabular_ml, code), allocation (standard, code), strategy or notebook.
- `read_object` for settings, options, data_defaults, code or notebook. Send version as expectedVersion and projectDigest as expectedProjectDigest to `update_object`, `write_cell` and `manage_run` apply. Reread on conflict. `delete_object` requires an idle project.
- `validate_object` checks formula, code, universe, signal_inputs, sweep, walk_forward or notebook_extract. Only formulas support writeAsCode.

## Runs
- `start_run` single, sweep (strategy or allocation), walk_forward (strategy) or notebook_backtest. Follow the task to completion. Use `list_runs` by objectId. Call `read_run` and `read_run_table` with the exact runId and selected cell where applicable. Check state, effective settings, units, warnings and coverage. Follow nextCursor or request file format for tables.
- `analyze_run` executes code for lookahead, by_year, strategy_cost_sensitivity or expand_cell. Expand a successful lightweight strategy cell before publishing. For strategy or signal charts, pass data.layer from `read_run` part chartLayer to `chart.write_chart` as operation {op:"create", layers:[layer]}.

## Snapshots
- `publish_snapshot` from_run, from_import (first `preview_snapshot_import`) or rerun (itemId and chosen baseVersionId). Pin versionId downstream. `read_library_values` filters observations by date and availability by asOf. Use `read_library` part delete_impact before `manage_library` delete_version. Confirm losses first. Use switch_refs to change bindings.

## Notebooks and resources
- `run_cell` executes saved code. On timeout follow the same task. Read kernel status and use sessionId and executionId to interrupt via `control_notebook_kernel`. For fromNotebook include previewDigest and both baselines from notebook_extract. Use fromRun for review.
- `read_resources` lists presets, packages, common_code or research_lists. Use `freeze_research_bars`, `write_research_list`, `manage_folders` and `install_packages` as needed.
