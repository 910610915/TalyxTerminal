"""D1 Fundamentals Real-Scale Performance Benchmark.

Measures all three D1 performance budgets using realistic inline synthetic datasets
(cleaned up on exit):
  (a) Real-scale Market Screener: **2.9M+ rows** (5,000 stocks x 20 quarters x 29 metrics,
      multi-source overlap, PIT shares, splits + cash dividends, cross-currency FX) executed
      through FULL ``market.screener.run(...)`` with 3 fundamental + dynamic valuation
      conditions (``pe_ttm < 20 and roe_ttm > 0.12 and dividend_yield > 0.02``).
      Reports both cold-start and warm-cache timings (target <= 1.5s).
  (b) Real full-pipeline 10-year daily Strategy (2,520 bars x 5 stocks incl. cross-currency):
      reports ``build_fundamentals_dataset`` load time, baseline, unused-fundamentals (~0% /
      zero extra allocation), fast-path (``pe_ttm`` + ``roe_ttm``, target <= 10% overhead),
      slow-path (with ``dividend_yield`` & cross-currency), and Tick cursor mode.
  (c) Real Signal ``align_fundamentals_panel`` benchmark at **200 stocks x 5 years** and
      **500 stocks x 10 years**: reports wall-clock seconds and peak Python memory (MiB)
      for single stored metric, single dynamic metric, and 5-metric combo.
"""
from __future__ import annotations

import asyncio
import gc
import json
import shutil
import statistics
import sys
import tempfile
import time
import tracemalloc
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from modules.market.backend.app import Market  # noqa: E402
from modules.market.backend.common import DAY_NS, NS  # noqa: E402
from modules.market.backend.financials_norm import STANDARD_STORED_METRICS  # noqa: E402
from modules.market.backend.merged_store import (  # noqa: E402
    DAILY_SCHEMA,
    FACTORS_SCHEMA,
    FINANCIALS_SCHEMA,
    SHARES_SCHEMA,
)
from modules.quant.native.fundamentals import (  # noqa: E402
    align_fundamentals_panel,
    build_fundamentals_dataset,
)
from modules.quant.native.strategy_engine.clock import ClockEngine  # noqa: E402
from modules.quant.native.strategy_engine.market_data import build_market_data  # noqa: E402
from modules.quant.native.strategy_engine.runtime import RustClockEngine  # noqa: E402
from modules.quant.native.strategy_engine.types import EngineConfig, InstrumentSpec  # noqa: E402
from modules.quant.quant_api.strategy import Strategy  # noqa: E402

EPOCH_ORD = date(1970, 1, 1).toordinal()


def _utc_ns(y: int, m: int, d: int) -> int:
    return int(datetime(y, m, d, tzinfo=UTC).timestamp()) * NS


def _ord_ns(d: date) -> int:
    return (d.toordinal() - EPOCH_ORD) * DAY_NS


# ── (a) Real-Scale 2.9M-Row Screener Benchmark (Full screener.run()) ─────────


async def bench_screener_real_2_9m(
    tmp_root: Path,
    *,
    n_stocks: int = 5000,
    n_quarters: int = 20,
) -> dict[str, Any]:
    """Benchmark (a): 5,000 stocks x 20 quarters x 29 metrics (>= 2.9M rows) via full ``screener.run()``."""
    market = Market(None, tmp_root / "market_bench_2_9m", sources=[])
    await market.start(load_catalogs=False)
    try:
        listings = [
            {
                "code": f"S{i:05d}",
                "name": f"Stock {i}",
                "assetClass": "equity",
                "currency": "USD",
                "calendarId": "XNYS",
            }
            for i in range(n_stocks)
        ]
        inst_ids = market.identity.upsert_listings("US", listings, source="bench")
        eurusd_id = market.identity.upsert_listings(
            "FX",
            [{
                "code": "EURUSD",
                "name": "EURUSD",
                "assetClass": "fx",
                "marketType": "spot",
                "currency": "USD",
                "calendarId": "24_7",
                "adjustmentEligible": False,
            }],
            source="bench",
        )[0]

        rng = np.random.default_rng(42)
        n_cross_ccy = 250  # 250 US-listed issuers reporting in EUR -> exercises real DuckDB FX join
        n_multi_src = 200  # 200 stocks with secondary source rows -> exercises real multi-source ranking
        n_metrics = len(STANDARD_STORED_METRICS)
        assert n_metrics == 29

        raw_close = rng.uniform(12.0, 260.0, n_stocks).astype(np.float64)
        shares_base = rng.uniform(5e7, 5e9, n_stocks).astype(np.float64)
        nis = rng.uniform(2e8, 2e10, n_stocks).astype(np.float64)
        roes = rng.uniform(0.02, 0.35, n_stocks).astype(np.float64)
        divs_paid = rng.uniform(0.0, 2e9, n_stocks).astype(np.float64)

        market.merged.daily_dir.mkdir(parents=True, exist_ok=True)

        # 1. merged/daily/2025.parquet: 5 recent trading days for all 5,000 stocks + EURUSD FX
        bar_dates = [date(2025, 6, 9) + timedelta(days=d) for d in range(5)]
        n_bd = len(bar_dates)
        daily_iids = np.repeat(np.asarray(inst_ids, dtype=object), n_bd)
        daily_syms = np.repeat(np.asarray([f"S{i:05d}" for i in range(n_stocks)], dtype=object), n_bd)
        daily_venues = np.full(n_stocks * n_bd, "US", dtype=object)
        t_one = np.asarray([_ord_ns(d) + 13 * 3600 * NS + 1800 * NS for d in bar_dates], dtype=np.int64)
        ct_one = t_one + 6 * 3600 * NS + 1800 * NS
        daily_times = np.tile(t_one, n_stocks)
        daily_ctimes = np.tile(ct_one, n_stocks)
        daily_close = np.repeat(raw_close, n_bd)
        # Append 10 days of EURUSD FX bars (1.09)
        fx_dates = [date(2025, 6, 1) + timedelta(days=d) for d in range(15)]
        fx_t = np.asarray([_ord_ns(d) for d in fx_dates], dtype=np.int64)
        fx_ct = fx_t + DAY_NS - 1
        fx_c = np.full(len(fx_dates), 1.09, dtype=np.float64)
        # Also persist EURUSD FX in SeriesStore so real Screener FX lookups resolve 1.09 cleanly
        from modules.market.backend.store import SeriesKey

        market.store.write(
            SeriesKey(eurusd_id, "ohlcv", "last", "continuous", "1d"),
            {
                "time": fx_t,
                "close_time": fx_ct,
                "open": fx_c,
                "high": fx_c,
                "low": fx_c,
                "close": fx_c,
                "volume": np.zeros(len(fx_dates), dtype=np.float64),
                "turnover": np.zeros(len(fx_dates), dtype=np.float64),
            },
            source="bench",
        )

        all_d_iids = np.concatenate([daily_iids, np.full(len(fx_dates), eurusd_id, dtype=object)])
        all_d_syms = np.concatenate([daily_syms, np.full(len(fx_dates), "EURUSD", dtype=object)])
        all_d_venues = np.concatenate([daily_venues, np.full(len(fx_dates), "FX", dtype=object)])
        all_d_times = np.concatenate([daily_times, fx_t])
        all_d_ctimes = np.concatenate([daily_ctimes, fx_ct])
        all_d_close = np.concatenate([daily_close, fx_c])
        n_daily_rows = len(all_d_times)
        daily_tbl = pa.table({
            "instrumentId": pa.array(all_d_iids.tolist(), type=pa.string()),
            "symbol": pa.array(all_d_syms.tolist(), type=pa.string()),
            "venueId": pa.array(all_d_venues.tolist(), type=pa.string()),
            "time": pa.array(all_d_times, type=pa.int64()),
            "close_time": pa.array(all_d_ctimes, type=pa.int64()),
            "open": pa.array(all_d_close, type=pa.float64()),
            "high": pa.array(all_d_close * 1.01, type=pa.float64()),
            "low": pa.array(all_d_close * 0.99, type=pa.float64()),
            "close": pa.array(all_d_close, type=pa.float64()),
            "volume": pa.array(np.full(n_daily_rows, 1_000_000.0, dtype=np.float64), type=pa.float64()),
            "turnover": pa.array(all_d_close * 1_000_000.0, type=pa.float64()),
            "buyVolume": pa.array(np.full(n_daily_rows, np.nan, dtype=np.float64), type=pa.float64()),
            "sellVolume": pa.array(np.full(n_daily_rows, np.nan, dtype=np.float64), type=pa.float64()),
        }, schema=DAILY_SCHEMA)
        pq.write_table(daily_tbl, market.merged.daily_dir / "2025.parquet", compression="zstd")

        # 2. merged/financials.parquet: TRUE 5,000 x 20 quarters x 29 metrics = 2,900,000 rows
        #    (+ multi-source overlap rows -> 2,958,000 total rows!) streamed by quarter row-groups.
        p_end_latest = date(2025, 3, 31)
        inst_arr = np.asarray(inst_ids, dtype=object)
        ccy_per_stock = np.asarray(["EUR" if i < n_cross_ccy else "USD" for i in range(n_stocks)], dtype=object)
        metric_names = list(STANDARD_STORED_METRICS)
        ratio_metrics = {
            "revenue_yoy", "net_income_yoy", "eps_yoy", "roe_ttm", "roa_ttm",
            "gross_margin_ttm", "net_margin_ttm", "operating_margin_ttm",
            "rd_to_revenue_ttm", "debt_to_assets", "debt_to_equity", "current_ratio",
        }
        mrq_metrics = {
            "total_assets_mrq", "total_liabilities_mrq", "book_value_mrq",
            "cash_mrq", "net_debt_mrq", "debt_to_assets", "debt_to_equity", "current_ratio",
        }
        fq_metrics = {"revenue_q", "net_income_q", "revenue_yoy", "net_income_yoy", "eps_yoy"}

        # Precompute per-metric template vectors (length n_stocks)
        base_metric_vecs: dict[str, np.ndarray] = {}
        for met in metric_names:
            if met == "net_income_ttm":
                base_metric_vecs[met] = nis
            elif met == "roe_ttm":
                base_metric_vecs[met] = roes
            elif met == "dividends_paid_ttm":
                base_metric_vecs[met] = divs_paid
            elif met == "eps_ttm":
                base_metric_vecs[met] = nis / shares_base
            elif met in ratio_metrics:
                base_metric_vecs[met] = rng.uniform(0.02, 0.80, n_stocks)
            else:
                base_metric_vecs[met] = nis * rng.uniform(0.5, 4.0, n_stocks)

        q_iid_col = pa.array(np.tile(inst_arr, n_metrics).tolist(), type=pa.string())
        q_met_col = pa.array(np.repeat(np.asarray(metric_names, dtype=object), n_stocks).tolist(), type=pa.string())
        q_pk_arr = np.repeat(
            np.asarray(["MRQ" if m in mrq_metrics else ("FQ" if m in fq_metrics else "TTM") for m in metric_names], dtype=object),
            n_stocks,
        )
        q_pk_col = pa.array(q_pk_arr.tolist(), type=pa.string())
        q_unit_arr = np.repeat(
            np.asarray(["ratio" if m in ratio_metrics else ("per_share" if m == "eps_ttm" else "currency") for m in metric_names], dtype=object),
            n_stocks,
        )
        q_unit_col = pa.array(q_unit_arr.tolist(), type=pa.string())
        ccy_chunks = [
            np.full(n_stocks, "", dtype=object) if m in ratio_metrics else ccy_per_stock
            for m in metric_names
        ]
        q_ccy_col = pa.array(np.concatenate(ccy_chunks).tolist(), type=pa.string())
        n_q_rows = n_stocks * n_metrics
        q_src_col = pa.array(["sec"] * n_q_rows, type=pa.string())
        q_mode_col = pa.array(["strict"] * n_q_rows, type=pa.string())
        q_cad_col = pa.array(["quarterly"] * n_q_rows, type=pa.string())
        q_rev_col = pa.array(np.zeros(n_q_rows, dtype=np.int64), type=pa.int64())
        q_scope_col = pa.array(["standard"] * n_q_rows, type=pa.string())

        total_fin_rows = 0
        with pq.ParquetWriter(market.merged.financials_path, FINANCIALS_SCHEMA, compression="zstd") as writer:
            for q_idx in range(n_quarters):
                pe_d = p_end_latest - timedelta(days=91 * q_idx)
                ka_d = pe_d + timedelta(days=28)
                pe_ns = _ord_ns(pe_d)
                ka_ns = _ord_ns(ka_d)
                decay = 1.0 - 0.01 * q_idx
                val_vec = np.concatenate([base_metric_vecs[m] * decay for m in metric_names]).astype(np.float64)
                batch_tbl = pa.table({
                    "instrumentId": q_iid_col,
                    "sourceId": q_src_col,
                    "filingDateMode": q_mode_col,
                    "reportingCadence": q_cad_col,
                    "metric": q_met_col,
                    "periodEnd": pa.array(np.full(n_q_rows, pe_ns, dtype=np.int64), type=pa.int64()),
                    "periodKind": q_pk_col,
                    "value": pa.array(val_vec, type=pa.float64()),
                    "unit": q_unit_col,
                    "currency": q_ccy_col,
                    "knownAt": pa.array(np.full(n_q_rows, ka_ns, dtype=np.int64), type=pa.int64()),
                    "revision": q_rev_col,
                    "scope": q_scope_col,
                }, schema=FINANCIALS_SCHEMA)
                writer.write_table(batch_tbl)
                total_fin_rows += n_q_rows

            # Add secondary source overlap for n_multi_src stocks across 10 quarters (+58,000 rows)
            ms_iids = inst_ids[:n_multi_src]
            ms_n = n_multi_src * n_metrics
            ms_iid_col = pa.array(np.tile(np.asarray(ms_iids, dtype=object), n_metrics).tolist(), type=pa.string())
            ms_met_col = pa.array(np.repeat(np.asarray(metric_names, dtype=object), n_multi_src).tolist(), type=pa.string())
            ms_pk_col = pa.array(
                np.repeat(
                    np.asarray(["MRQ" if m in mrq_metrics else ("FQ" if m in fq_metrics else "TTM") for m in metric_names], dtype=object),
                    n_multi_src,
                ).tolist(),
                type=pa.string(),
            )
            ms_unit_col = pa.array(
                np.repeat(
                    np.asarray(["ratio" if m in ratio_metrics else ("per_share" if m == "eps_ttm" else "currency") for m in metric_names], dtype=object),
                    n_multi_src,
                ).tolist(),
                type=pa.string(),
            )
            ms_ccy_col = pa.array(
                np.concatenate([
                    np.full(n_multi_src, "", dtype=object) if m in ratio_metrics else ccy_per_stock[:n_multi_src]
                    for m in metric_names
                ]).tolist(),
                type=pa.string(),
            )
            for q_idx in range(10):
                pe_d = p_end_latest - timedelta(days=91 * q_idx)
                ka_d = pe_d + timedelta(days=30)
                val_vec = np.concatenate([base_metric_vecs[m][:n_multi_src] * (1.0 - 0.01 * q_idx) for m in metric_names]).astype(np.float64)
                writer.write_table(pa.table({
                    "instrumentId": ms_iid_col,
                    "sourceId": pa.array(["sharadar"] * ms_n, type=pa.string()),
                    "filingDateMode": pa.array(["strict"] * ms_n, type=pa.string()),
                    "reportingCadence": pa.array(["quarterly"] * ms_n, type=pa.string()),
                    "metric": ms_met_col,
                    "periodEnd": pa.array(np.full(ms_n, _ord_ns(pe_d), dtype=np.int64), type=pa.int64()),
                    "periodKind": ms_pk_col,
                    "value": pa.array(val_vec, type=pa.float64()),
                    "unit": ms_unit_col,
                    "currency": ms_ccy_col,
                    "knownAt": pa.array(np.full(ms_n, _ord_ns(ka_d), dtype=np.int64), type=pa.int64()),
                    "revision": pa.array(np.zeros(ms_n, dtype=np.int64), type=pa.int64()),
                    "scope": pa.array(["standard"] * ms_n, type=pa.string()),
                }, schema=FINANCIALS_SCHEMA))
                total_fin_rows += ms_n

        # 3. merged/shares.parquet: 4 quarterly observations per stock = 20,000 rows + KV meta
        sh_iids: list[str] = []
        sh_dates: list[int] = []
        sh_vals: list[float] = []
        sh_knowns: list[int] = []
        for q_idx in range(4):
            pe_d = p_end_latest - timedelta(days=91 * q_idx)
            ka_d = pe_d + timedelta(days=28)
            sh_iids.extend(inst_ids)
            sh_dates.extend([_ord_ns(pe_d)] * n_stocks)
            sh_vals.extend((shares_base * (1.0 + 0.002 * q_idx)).tolist())
            sh_knowns.extend([_ord_ns(ka_d)] * n_stocks)
        shares_meta = {"sec": "strict"}
        sh_tbl = pa.table({
            "instrumentId": pa.array(sh_iids, type=pa.string()),
            "sourceId": pa.array(["sec"] * len(sh_iids), type=pa.string()),
            "date": pa.array(sh_dates, type=pa.int64()),
            "shares": pa.array(sh_vals, type=pa.float64()),
            "kind": pa.array(["total"] * len(sh_iids), type=pa.string()),
            "knownAt": pa.array(sh_knowns, type=pa.int64()),
        }, schema=SHARES_SCHEMA).replace_schema_metadata({
            b"talyx.shares.meta": json.dumps(shares_meta, separators=(",", ":")).encode("utf-8"),
        })
        pq.write_table(sh_tbl, market.merged.shares_path, compression="zstd")

        # 4. merged/factors.parquet: 2 quarterly cash dividends per stock + 200 splits = 10,200 rows
        n_splits = 200
        div_iids = inst_ids + inst_ids
        div_exs = [_utc_ns(2025, 2, 15)] * n_stocks + [_utc_ns(2025, 5, 15)] * n_stocks
        div_amts = (raw_close * rng.uniform(0.002, 0.025, n_stocks)).tolist() * 2
        sp_iids = inst_ids[:n_splits]
        sp_exs = [_utc_ns(2025, 4, 1)] * n_splits
        fac_iids = div_iids + sp_iids
        fac_exs = div_exs + sp_exs
        fac_ratios = [1.0] * len(div_iids) + [2.0] * n_splits
        fac_dfac = [1.0] * len(fac_iids)
        fac_basis = ["cash_dividend"] * len(div_iids) + ["split"] * n_splits
        fac_kind = ["cash_dividend"] * len(div_iids) + ["factor"] * n_splits
        fac_amt = div_amts + [np.nan] * n_splits
        fac_ccy = ["USD"] * len(div_iids) + [""] * n_splits
        fac_tbl = pa.table({
            "instrumentId": pa.array(fac_iids, type=pa.string()),
            "exDate": pa.array(fac_exs, type=pa.int64()),
            "ratio": pa.array(fac_ratios, type=pa.float64()),
            "dividendFactor": pa.array(fac_dfac, type=pa.float64()),
            "basis": pa.array(fac_basis, type=pa.string()),
            "kind": pa.array(fac_kind, type=pa.string()),
            "amount": pa.array(fac_amt, type=pa.float64()),
            "currency": pa.array(fac_ccy, type=pa.string()),
            "knownAt": pa.array(fac_exs, type=pa.int64()),
        }, schema=FACTORS_SCHEMA)
        pq.write_table(fac_tbl, market.merged.factors_path, compression="zstd")

        # Mark merged store clean so ensure_synced() does not overwrite our prebuilt 2.9M-row Parquet!
        market.merged._dirty_years.clear()
        market.merged._factors_dirty = False
        market.merged._financials_dirty = False
        market.merged._shares_dirty = False

        screen_req = {
            "mode": "formula",
            "scope": {"kind": "market", "market": "US"},
            "formula": "pe_ttm < 20 and roe_ttm > 0.12 and dividend_yield > 0.02",
            "asOf": "2025-06-15",
            "pitMode": "strict",
            "columns": ["pe_ttm", "roe_ttm", "dividend_yield"],
            "limit": 100,
        }

        # Cold run: completely empty Screener caches
        market.screener._scope_cache.clear()
        market.screener._bar_cache.clear()
        market.screener._fin_cache.clear()
        t0 = time.perf_counter()
        cold_res = await market.screener.run(screen_req)
        cold_s = time.perf_counter() - t0
        matched = int(cold_res["total"])

        # Uncached-financials DuckDB re-scan timings (clearing _fin_cache each time, keeping scope/bar warm)
        rescan_timings: list[float] = []
        for _ in range(3):
            market.screener._fin_cache.clear()
            t0 = time.perf_counter()
            await market.screener.run(screen_req)
            rescan_timings.append(time.perf_counter() - t0)

        # Warm runs (all caches hot, median of 5)
        warm_timings: list[float] = []
        for _ in range(5):
            t0 = time.perf_counter()
            await market.screener.run(screen_req)
            warm_timings.append(time.perf_counter() - t0)

        warm_med = statistics.median(warm_timings)
        rescan_med = statistics.median(rescan_timings)
        return {
            "n_stocks": n_stocks,
            "n_quarters": n_quarters,
            "financials_rows": total_fin_rows,
            "shares_rows": len(sh_iids),
            "factors_rows": len(fac_iids),
            "cross_currency_stocks": n_cross_ccy,
            "multi_source_stocks": n_multi_src,
            "cold_seconds": round(cold_s, 4),
            "fin_rescan_median_seconds": round(rescan_med, 4),
            "warm_median_seconds": round(warm_med, 4),
            "warm_min_seconds": round(min(warm_timings), 4),
            "warm_max_seconds": round(max(warm_timings), 4),
            "matched_count": matched,
            "target_seconds": 1.5,
            "passed": cold_s <= 1.5 and warm_med <= 1.5,
        }
    finally:
        await market.close()


# ── (b) Real Full-Pipeline 10-Year Strategy Benchmark ────────────────────────


class _BaselineMaStrategy(Strategy):
    def __init__(self, symbols: list[str]):
        self._symbols = symbols

    def on_start(self, ctx):
        ctx.indicators.sma("fast", 5)
        ctx.indicators.sma("slow", 20)

    def on_bars(self, ctx, bars):
        if ctx.bar_index < 20:
            return
        for sym in self._symbols:
            fast = ctx.indicator("fast", sym)
            slow = ctx.indicator("slow", sym)
            pos = ctx.portfolio.position(sym)
            if fast > slow and pos.qty == 0:
                ctx.broker.buy(sym, 10)
            elif fast < slow and pos.qty > 0:
                ctx.broker.sell(sym, pos.qty)


class _UnusedCheckStrategy(_BaselineMaStrategy):
    def __init__(self, symbols: list[str]):
        super().__init__(symbols)
        self.view_created = False

    def on_bars(self, ctx, bars):
        if getattr(ctx, "_fundamentals", None) is not None:
            self.view_created = True
        super().on_bars(ctx, bars)


class _FastPathStrategy(Strategy):
    def __init__(self, symbols: list[str]):
        self._symbols = symbols

    def on_start(self, ctx):
        ctx.indicators.sma("fast", 5)
        ctx.indicators.sma("slow", 20)

    def on_bars(self, ctx, bars):
        if ctx.bar_index < 20:
            return
        for sym in self._symbols:
            fast = ctx.indicator("fast", sym)
            slow = ctx.indicator("slow", sym)
            pe = ctx.fundamentals.get(sym, "pe_ttm")
            roe = ctx.fundamentals.get(sym, "roe_ttm")
            pos = ctx.portfolio.position(sym)
            if fast > slow and pe > 0.0 and pe < 120.0 and roe > 0.05 and pos.qty == 0:
                ctx.broker.buy(sym, 10)
            elif fast < slow and pos.qty > 0:
                ctx.broker.sell(sym, pos.qty)


class _SlowPathStrategy(Strategy):
    def __init__(self, symbols: list[str]):
        self._symbols = symbols

    def on_start(self, ctx):
        ctx.indicators.sma("fast", 5)
        ctx.indicators.sma("slow", 20)

    def on_bars(self, ctx, bars):
        if ctx.bar_index < 20:
            return
        for sym in self._symbols:
            fast = ctx.indicator("fast", sym)
            slow = ctx.indicator("slow", sym)
            pe = ctx.fundamentals.get(sym, "pe_ttm")
            roe = ctx.fundamentals.get(sym, "roe_ttm")
            dy = ctx.fundamentals.get(sym, "dividend_yield")
            pos = ctx.portfolio.position(sym)
            if fast > slow and pe > 0.0 and pe < 120.0 and roe > 0.05 and dy >= 0.0 and pos.qty == 0:
                ctx.broker.buy(sym, 10)
            elif fast < slow and pos.qty > 0:
                ctx.broker.sell(sym, pos.qty)


class _TickCursorStrategy(Strategy):
    def __init__(self):
        self.count = 0
        self.finite_count = 0

    def on_tick(self, ctx, tick):
        pe = ctx.fundamentals.get(tick.symbol, "pe_ttm")
        dy = ctx.fundamentals.get(tick.symbol, "dividend_yield")
        if pe == pe and dy == dy:
            self.finite_count += 1
        self.count += 1


def _build_arrow_fundamentals_inputs(
    symbols: list[str],
    *,
    n_quarters: int,
    start_year: int,
    cross_ccy_count: int = 1,
) -> tuple[pa.Table, dict[str, Any], pa.Table, dict[str, Any], dict[str, Any]]:
    """Build realistic PyArrow ``financials`` + ``shares`` + ``ca_extra`` + ``fx_extra`` + ``info``."""
    metric_names = list(STANDARD_STORED_METRICS)
    ratio_metrics = {
        "revenue_yoy", "net_income_yoy", "eps_yoy", "roe_ttm", "roa_ttm",
        "gross_margin_ttm", "net_margin_ttm", "operating_margin_ttm",
        "rd_to_revenue_ttm", "debt_to_assets", "debt_to_equity", "current_ratio",
    }

    fin_iids: list[str] = []
    fin_srcs: list[str] = []
    fin_mets: list[str] = []
    fin_pends: list[int] = []
    fin_pkinds: list[str] = []
    fin_vals: list[float] = []
    fin_units: list[str] = []
    fin_ccys: list[str] = []
    fin_knowns: list[int] = []
    fin_revs: list[int] = []
    fin_scopes: list[str] = []

    sh_iids: list[str] = []
    sh_dates: list[int] = []
    sh_vals: list[float] = []
    sh_knowns: list[int] = []
    ca_by_inst: dict[str, list[dict[str, Any]]] = {}

    q0_date = date(start_year - 1, 9, 30)
    for s_idx, sym in enumerate(symbols):
        rep_ccy = "EUR" if s_idx < cross_ccy_count else "USD"
        base_ni = 50e9 + 3e9 * (s_idx % 10)
        base_sh = 10e9 + 1e9 * (s_idx % 5)
        acts: list[dict[str, Any]] = []
        for q_idx in range(n_quarters):
            pe_d = q0_date + timedelta(days=91 * q_idx)
            ka_d = pe_d + timedelta(days=28)
            pe_ns = _ord_ns(pe_d)
            ka_ns = _ord_ns(ka_d)
            g = 1.0 + 0.015 * q_idx
            for m in metric_names:
                fin_iids.append(sym)
                fin_srcs.append("sec")
                fin_mets.append(m)
                fin_pends.append(pe_ns)
                fin_pkinds.append("TTM")
                if m == "net_income_ttm":
                    val = base_ni * g
                elif m == "roe_ttm":
                    val = 0.20 + 0.005 * (s_idx % 10)
                elif m == "dividends_paid_ttm":
                    val = 10e9 * g
                elif m == "book_value_mrq":
                    val = 200e9 * g
                elif m == "ebitda_ttm":
                    val = 75e9 * g
                elif m == "net_debt_mrq":
                    val = 30e9 * g
                elif m in ratio_metrics:
                    val = float(0.15 + 0.001 * (q_idx % 7))
                else:
                    val = base_ni * 2.0 * g
                fin_vals.append(val)
                fin_units.append("ratio" if m in ratio_metrics else "currency")
                fin_ccys.append("" if m in ratio_metrics else rep_ccy)
                fin_knowns.append(ka_ns)
                fin_revs.append(0)
                fin_scopes.append("standard")
            sh_iids.append(sym)
            sh_dates.append(pe_ns)
            sh_vals.append(base_sh)
            sh_knowns.append(ka_ns)
            acts.append({
                "instrumentId": sym,
                "exDate": str(ka_ns),
                "ratio": 1.0,
                "cashDividend": 0.25 + 0.01 * (q_idx % 4),
                "currency": rep_ccy,
                "knownAt": ka_ns // 1_000_000,
            })
        ca_by_inst[sym] = acts

    fin_tbl = pa.table({
        "instrumentId": pa.array(fin_iids, type=pa.string()),
        "sourceId": pa.array(fin_srcs, type=pa.string()),
        "metric": pa.array(fin_mets, type=pa.string()),
        "periodEnd": pa.array(fin_pends, type=pa.int64()),
        "periodKind": pa.array(fin_pkinds, type=pa.string()),
        "value": pa.array(fin_vals, type=pa.float64()),
        "unit": pa.array(fin_units, type=pa.string()),
        "currency": pa.array(fin_ccys, type=pa.string()),
        "knownAt": pa.array(fin_knowns, type=pa.int64()),
        "revision": pa.array(fin_revs, type=pa.int64()),
        "scope": pa.array(fin_scopes, type=pa.string()),
    })
    sh_tbl = pa.table({
        "instrumentId": pa.array(sh_iids, type=pa.string()),
        "sourceId": pa.array(["sec"] * len(sh_iids), type=pa.string()),
        "date": pa.array(sh_dates, type=pa.int64()),
        "shares": pa.array(sh_vals, type=pa.float64()),
        "kind": pa.array(["total"] * len(sh_iids), type=pa.string()),
        "knownAt": pa.array(sh_knowns, type=pa.int64()),
    })

    # Daily EURUSD FX over the full window
    fx_start = date(start_year - 1, 1, 1)
    fx_n_days = (n_quarters * 95) + 400
    fx_rows = [
        {
            "label": (_ord_ns(fx_start + timedelta(days=i))) // 1_000_000,
            "knownAt": (_ord_ns(fx_start + timedelta(days=i))) // 1_000_000,
            "close": float(1.08 + 0.02 * np.sin(i / 180.0)),
        }
        for i in range(0, fx_n_days, 5)
    ]
    fx_extra = {"kind": "fx", "byInstrument": {"FX:EUR_USD": {"invert": False, "rows": fx_rows}}}
    ca_extra = {"kind": "corporate_actions", "byInstrument": ca_by_inst}
    info = {
        "instruments": [
            {
                "instrumentId": sym,
                "symbol": sym,
                "displaySymbol": sym.split(":")[-1],
                "column": sym,
                "venueId": "US",
                "currency": "USD",
                "calendarId": "XNYS",
                "assetClass": "equity",
            }
            for sym in symbols
        ],
        "calendars": {"XNYS": {"timezone": "America/New_York", "dayStart": "00:00"}},
        "extras": {"financials": {"filingDateMode": "strict", "rawSpecs": []}},
        "revisions": {
            sym: {
                "financials": {
                    "sourceId": "sec",
                    "filingDateMode": "strict",
                    "reportingCadence": "quarterly",
                    "functionalCurrency": "EUR" if idx < cross_ccy_count else "USD",
                    "adrGuard": False,
                }
            }
            for idx, sym in enumerate(symbols)
        },
    }
    return fin_tbl, info, sh_tbl, ca_extra, fx_extra


def bench_strategy_10y_full(n_bars: int = 2520, n_stocks: int = 5) -> dict[str, Any]:
    """Benchmark (b): 10-year daily Strategy full pipeline (load + fast + slow + tick cursor)."""
    rng = np.random.default_rng(7)
    start_d = date(2015, 1, 2)
    days = [start_d + timedelta(days=int(i * 365.25 / 252.0)) for i in range(n_bars)]
    open_ns = np.asarray([_ord_ns(d) + 14 * 3600 * NS for d in days], dtype=np.int64)
    close_ns = open_ns + 6 * 3600 * NS
    rets = rng.normal(0.0004, 0.015, (n_bars, n_stocks))
    close = 100.0 * np.exp(np.cumsum(rets, axis=0))
    open_p = close * np.exp(rng.normal(0.0, 0.003, (n_bars, n_stocks)))
    high = np.maximum(open_p, close) * 1.008
    low = np.minimum(open_p, close) * 0.992
    vol = np.full((n_bars, n_stocks), 2_000_000.0, dtype=np.float64)

    symbols = [f"US:S{i:02d}" for i in range(n_stocks)]
    specs = [
        InstrumentSpec(
            symbol=sym,
            instrument_id=sym,
            market="US",
            asset_class="equity",
            currency="USD",
            timezone="America/New_York",
            day_start="00:00",
            calendar_id="XNYS",
            min_qty=1.0,
            qty_step=1.0,
            price_tick=0.01,
        )
        for sym in symbols
    ]

    # Build real PyArrow tables & measure real build_fundamentals_dataset load time (median of 5)
    fin_tbl, info, sh_tbl, ca_extra, fx_extra = _build_arrow_fundamentals_inputs(
        symbols, n_quarters=44, start_year=2015, cross_ccy_count=1
    )
    load_samples: list[float] = []
    ds = None
    for _ in range(5):
        t0 = time.perf_counter()
        ds = build_fundamentals_dataset(
            financials_table=fin_tbl,
            info=info,
            shares_extra=sh_tbl,
            ca_extra=ca_extra,
            fx_extra=fx_extra,
        )
        load_samples.append(time.perf_counter() - t0)
    assert ds is not None
    load_ms = statistics.median(load_samples) * 1000.0

    md_base = build_market_data(
        specs=specs, open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=open_p, raw_high=high, raw_low=low, raw_close=close, raw_volume=vol,
    )
    md_with_ds = build_market_data(
        specs=specs, open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=open_p, raw_high=high, raw_low=low, raw_close=close, raw_volume=vol,
        fundamentals=ds,
    )
    cfg = EngineConfig(initial_capital=1_000_000.0, currency="USD", fill_mode="next_close")

    def _run_once(md, cls) -> tuple[float, int, Any]:
        strat = cls(symbols)
        t0 = time.perf_counter()
        eng = ClockEngine(md, strat, cfg)
        try:
            res = eng.run()
            n_trades = len(res.trades)
        finally:
            eng.dispose()
        return time.perf_counter() - t0, n_trades, strat

    # Warmup all 4 bar variants
    _run_once(md_base, _BaselineMaStrategy)
    _run_once(md_with_ds, _UnusedCheckStrategy)
    _run_once(md_with_ds, _FastPathStrategy)
    _run_once(md_with_ds, _SlowPathStrategy)
    gc.collect()

    base_s, unused_s, fast_s, slow_s = [], [], [], []
    unused_view_created = False
    for _ in range(5):
        dt, _, _ = _run_once(md_base, _BaselineMaStrategy)
        base_s.append(dt)
        dt, _, st_u = _run_once(md_with_ds, _UnusedCheckStrategy)
        unused_s.append(dt)
        unused_view_created = unused_view_created or st_u.view_created
        dt, _, _ = _run_once(md_with_ds, _FastPathStrategy)
        fast_s.append(dt)
        dt, _, _ = _run_once(md_with_ds, _SlowPathStrategy)
        slow_s.append(dt)

    # Tick cursor mode (2,520 quote ticks on cross-currency stock US:S00 querying pe_ttm + dividend_yield)
    tick_cfg = EngineConfig(initial_capital=1_000_000.0, currency="USD", event_mode="quotes", tick_kind="quotes")
    tick_times = close_ns.copy()
    tick_bid = close[:, 0].copy()
    tick_ask = tick_bid * 1.0002
    tick_samples: list[float] = []
    tick_callbacks = 0
    tick_finite = 0
    for _ in range(3):
        t_strat = _TickCursorStrategy()
        t0 = time.perf_counter()
        t_eng = RustClockEngine(None, t_strat, tick_cfg, specs=[specs[0]], fundamentals=ds)
        try:
            t_eng.run_tick_arrays(tick_times, tick_bid, tick_ask, is_trade=False)
        finally:
            t_eng.dispose()
        tick_samples.append(time.perf_counter() - t0)
        tick_callbacks = t_strat.count
        tick_finite = t_strat.finite_count
    assert tick_callbacks == n_bars and tick_finite > 0
    tick_ms = statistics.median(tick_samples) * 1000.0

    t_base = statistics.median(base_s)
    t_unused = statistics.median(unused_s)
    t_fast = statistics.median(fast_s)
    t_slow = statistics.median(slow_s)
    unused_pct = ((t_unused - t_base) / t_base) * 100.0 if t_base > 0 else 0.0
    fast_pct = ((t_fast - t_base) / t_base) * 100.0 if t_base > 0 else 0.0
    slow_pct = ((t_slow - t_base) / t_base) * 100.0 if t_base > 0 else 0.0

    return {
        "n_bars": n_bars,
        "n_stocks": n_stocks,
        "cross_currency_stocks": 1,
        "dataset_load_ms": round(load_ms, 2),
        "baseline_ms": round(t_base * 1000.0, 2),
        "unused_fundamentals_ms": round(t_unused * 1000.0, 2),
        "unused_view_created": unused_view_created,
        "unused_overhead_pct": round(unused_pct, 2),
        "fast_path_ms": round(t_fast * 1000.0, 2),
        "fast_path_overhead_pct": round(fast_pct, 2),
        "slow_path_ms": round(t_slow * 1000.0, 2),
        "slow_path_overhead_pct": round(slow_pct, 2),
        "tick_cursor_2520_ms": round(tick_ms, 2),
        "tick_callbacks": tick_callbacks,
        "tick_finite_reads": tick_finite,
        "target_fast_overhead_pct": 10.0,
        "passed": (not unused_view_created) and (fast_pct <= 10.0) and (tick_callbacks == n_bars) and (tick_finite > 0),
    }


# ── (c) Signal align_fundamentals_panel Real Benchmark (200x5y & 500x10y) ───


def bench_signal_align_panel_scale(
    *,
    n_stocks: int,
    n_years: int,
    target_combo_seconds: float | None = None,
    target_peak_mem_mib: float | None = None,
) -> dict[str, Any]:
    """Benchmark (c): ``align_fundamentals_panel`` wall time & peak memory (tracemalloc)."""
    n_bars = n_years * 252
    n_quarters = n_years * 4 + 4
    start_year = 2025 - n_years
    symbols = [f"US:A{i:04d}" for i in range(n_stocks)]
    fin_tbl, info, sh_tbl, ca_extra, fx_extra = _build_arrow_fundamentals_inputs(
        symbols, n_quarters=n_quarters, start_year=start_year, cross_ccy_count=max(1, n_stocks // 20)
    )

    t0 = time.perf_counter()
    ds = build_fundamentals_dataset(
        financials_table=fin_tbl,
        info=info,
        shares_extra=sh_tbl,
        ca_extra=ca_extra,
        fx_extra=fx_extra,
    )
    build_s = time.perf_counter() - t0

    start_d = date(start_year, 1, 2)
    days = [start_d + timedelta(days=int(i * 365.25 / 252.0)) for i in range(n_bars)]
    close_ms = np.asarray([(_ord_ns(d) + 20 * 3600 * NS) // 1_000_000 for d in days], dtype=np.int64)
    bar_closes_ms = np.broadcast_to(close_ms[:, None], (n_bars, n_stocks)).copy()
    rng = np.random.default_rng(99)
    raw_close = rng.uniform(20.0, 250.0, (n_bars, n_stocks)).astype(np.float64)

    workloads: dict[str, list[str]] = {
        "single_stored_roe_ttm": ["roe_ttm"],
        "single_dynamic_pe_ttm": ["pe_ttm"],
        "multi_combo_5_metrics": ["roe_ttm", "pe_ttm", "pb_mrq", "ev_ebitda", "dividend_yield"],
    }
    results: dict[str, Any] = {}
    for label, req_metrics in workloads.items():
        gc.collect()
        t_start = time.perf_counter()
        grids, _meta = align_fundamentals_panel(
            ds,
            columns=symbols,
            bar_closes_ms=bar_closes_ms,
            close_times_ms=close_ms,
            raw_close=raw_close,
            requested_metrics=req_metrics,
        )
        dt = time.perf_counter() - t_start
        assert set(grids.keys()) == set(req_metrics)
        del grids

        gc.collect()
        tracemalloc.start()
        grids_mem, _meta_mem = align_fundamentals_panel(
            ds,
            columns=symbols,
            bar_closes_ms=bar_closes_ms,
            close_times_ms=close_ms,
            raw_close=raw_close,
            requested_metrics=req_metrics,
        )
        _cur, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        del grids_mem
        results[label] = {
            "seconds": round(dt, 4),
            "peak_mem_mib": round(peak_bytes / (1024 * 1024), 2),
        }

    eff_sec_budget = target_combo_seconds if target_combo_seconds is not None else (2.0 if n_stocks <= 200 else 5.0)
    eff_mem_budget = target_peak_mem_mib if target_peak_mem_mib is not None else (64.0 if n_stocks <= 200 else 128.0)
    combo = results["multi_combo_5_metrics"]
    passed = (combo["seconds"] <= eff_sec_budget) and (combo["peak_mem_mib"] <= eff_mem_budget)

    return {
        "n_stocks": n_stocks,
        "n_years": n_years,
        "n_bars": n_bars,
        "financials_rows": fin_tbl.num_rows,
        "dataset_build_seconds": round(build_s, 4),
        "workloads": results,
        "target_combo_seconds": eff_sec_budget,
        "target_peak_mem_mib": eff_mem_budget,
        "passed": passed,
    }


def main() -> int:
    tmp_parent = REPO_ROOT / "output" / "tmp"
    tmp_parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix="bench_d1_", dir=tmp_parent))
    try:
        screener_res = asyncio.run(bench_screener_real_2_9m(tmp_dir))
        strategy_res = bench_strategy_10y_full()
        signal_200_5y = bench_signal_align_panel_scale(n_stocks=200, n_years=5)
        signal_500_10y = bench_signal_align_panel_scale(n_stocks=500, n_years=10)
        report = {
            "screener_2_9m": screener_res,
            "strategy_10y_full": strategy_res,
            "signal_align_200x5y": signal_200_5y,
            "signal_align_500x10y": signal_500_10y,
        }
        print(json.dumps(report, indent=2))
        all_passed = (
            screener_res["passed"]
            and strategy_res["passed"]
            and signal_200_5y["passed"]
            and signal_500_10y["passed"]
        )
        return 0 if all_passed else 1
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
