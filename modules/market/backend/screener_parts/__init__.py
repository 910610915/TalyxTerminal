"""Cohesive 4-stage pipeline components backing the Market Screener engine.

Submodules:
- ``presets`` — official preset definitions, lookups, and localization.
- ``scope`` — scope/universe resolution, asset classification, cold-start live snapshots, missing-history checks.
- ``bar_loader`` — DuckDB daily bar queries, SeriesStore intraday loader, factor adjustments, live-quote stitching, financials.
- ``snapshots`` — columnar data orchestrator and multi-layer snapshot builder.
- ``ast_eval`` — vectorized AST formula evaluator.
- ``worker_pool`` — isolated ``screener_worker`` subprocess pool and script bundle runner.
- ``output`` — request compilation, sorting, grouping, row/table formatting, cursor pagination, Parquet export.
"""

from __future__ import annotations
