"""Performance benchmark for Market's full-market Screener Engine (v0.3.0 Block 4).

Generates a realistic full-market dataset under ``output/trial/perf-screener``:
- 5,500 stocks × ~18M daily bars across yearly merged Parquet files (2014..2026)
- Corporate action factors in ``merged/factors.parquet``
- 5,500 stocks × quarterly PIT financials in ``merged/financials.parquet``
- 400 crypto perpetual swaps × 90d bars with ``buyVolume`` & ``sellVolume``

Verifies all v0.3.0 screener performance lines:
- 1y formula + financials (cold):            <= 1.5s
- 1y formula + financials (warm):            <= 1.0s
- 5y formula:                                <= 4.0s
- 1y Python script (NumPy):                  <= 1.5s
- 1y Python script (pure Python state mach): <= 2.0s
- 400 swaps order-flow columns:              <= 1.0s

Usage:
    python -B scripts/perf_screener.py [--data-dir output/trial/perf-screener] [--keep]
"""

from __future__ import annotations

import argparse
import asyncio
import shutil
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "sdk") not in sys.path:
    sys.path.insert(0, str(ROOT / "sdk"))

from modules.market.backend.app import Market  # noqa: E402
from modules.market.backend.common import DAY_NS, NS  # noqa: E402
from modules.market.backend.merged_store import (  # noqa: E402
    DAILY_SCHEMA,
    FACTORS_SCHEMA,
    FINANCIALS_SCHEMA,
)

N_STOCKS = 5_500
N_SWAPS = 400
YEARS = list(range(2014, 2027))  # 13 years × ~252 trading days × 5,500 ≈ 18.0M rows

LINES: list[tuple[str, float]] = [
    ("1y formula + financials (cold)", 1.5),
    ("1y formula + financials (warm)", 1.0),
    ("5y formula", 4.0),
    ("1y Python script (NumPy)", 1.5),
    ("1y Python script (pure Python state machine)", 2.0),
    ("400 swaps order-flow columns", 1.0),
]


def _trading_days_for_year(year: int) -> list[int]:
    d = datetime(year, 1, 1, tzinfo=UTC)
    end = datetime(year, 12, 31, tzinfo=UTC)
    days: list[int] = []
    while d <= end:
        if d.weekday() < 5:
            days.append(int(d.timestamp()) * NS)
        d += timedelta(days=1)
    # Keep 252 trading days per year to match real market calendars (~18.02M rows for 5,500 × 13y)
    return days[:252]


def _generate_dataset(market: Market) -> tuple[str, int]:
    """Generate 5,500 stocks × ~18M daily bars + factors + 5,500 financials + 400 crypto swaps × 90d."""
    t0 = time.perf_counter()
    rng = np.random.default_rng(2026)

    # 1. Register 5,500 CN stocks in bulk
    stock_rows = [
        {
            "code": f"{600000 + i}.SH" if i < 2750 else f"{1 + (i - 2750):06d}.SZ",
            "name": f"Stock {i:04d}",
            "currency": "CNY",
            "active": True,
        }
        for i in range(N_STOCKS)
    ]
    stock_ids = market.identity.upsert_listings("CN", stock_rows, source="perf")
    stock_syms = [r["code"] for r in stock_rows]

    # 2. Register 400 Binance USDT perpetual swaps in bulk
    swap_rows = [
        {
            "venueId": "binance",
            "symbol": f"COIN{i:03d}USDT",
            "displaySymbol": f"COIN{i:03d}/USDT",
            "venueSymbol": f"COIN{i:03d}USDT",
            "name": f"Coin {i:03d} Perp",
            "base": f"COIN{i:03d}",
            "quote": "USDT",
            "marketType": "swap",
            "assetClass": "crypto",
            "active": True,
        }
        for i in range(N_SWAPS)
    ]
    swap_ids = market.identity.upsert_contracts("binance", swap_rows)
    swap_syms = [r["symbol"] for r in swap_rows]

    # 3. Write yearly merged daily Parquet files (2014..2026)
    daily_dir = market.merged.daily_dir
    daily_dir.mkdir(parents=True, exist_ok=True)
    prices = rng.uniform(5.0, 200.0, size=N_STOCKS).astype(np.float64)
    total_rows = 0
    last_bar_ns = 0

    for year in YEARS:
        days = _trading_days_for_year(year)
        n_days = len(days)
        days_arr = np.asarray(days, dtype=np.int64)
        last_bar_ns = max(last_bar_ns, int(days_arr[-1]))
        n_rows = N_STOCKS * n_days

        # Vectorized price paths: shape (N_STOCKS, n_days)
        rets = rng.normal(0.0003, 0.018, size=(N_STOCKS, n_days))
        cum = np.cumprod(1.0 + rets, axis=1)
        close_mat = np.maximum(0.5, prices[:, None] * cum)
        prices = close_mat[:, -1].copy()
        open_mat = close_mat * (1.0 + rng.normal(0.0, 0.004, size=(N_STOCKS, n_days)))
        high_mat = np.maximum(open_mat, close_mat) * (1.0 + np.abs(rng.normal(0.0, 0.008, size=(N_STOCKS, n_days))))
        low_mat = np.minimum(open_mat, close_mat) * (1.0 - np.abs(rng.normal(0.0, 0.008, size=(N_STOCKS, n_days))))
        vol_mat = rng.uniform(50_000.0, 5_000_000.0, size=(N_STOCKS, n_days))
        to_mat = vol_mat * close_mat

        inst_col = np.repeat(np.asarray(stock_ids, dtype=object), n_days)
        sym_col = np.repeat(np.asarray(stock_syms, dtype=object), n_days)
        venue_col = np.full(n_rows, "CN", dtype=object)
        time_col = np.tile(days_arr, N_STOCKS)
        ctime_col = time_col + (DAY_NS - 1)
        nan_col = np.full(n_rows, np.nan, dtype=np.float64)

        if year == YEARS[-1]:
            # Append 400 crypto swaps × 90d bars with buyVolume & sellVolume to final year
            swap_days = days_arr[-90:]
            sn_days = len(swap_days)
            sn_rows = N_SWAPS * sn_days
            s_px = rng.uniform(0.1, 1000.0, size=(N_SWAPS, sn_days))
            s_vol = rng.uniform(100_000.0, 50_000_000.0, size=(N_SWAPS, sn_days))
            s_buy_ratio = rng.uniform(0.30, 0.70, size=(N_SWAPS, sn_days))
            s_buy = s_vol * s_buy_ratio
            s_sell = s_vol - s_buy

            inst_col = np.concatenate([inst_col, np.repeat(np.asarray(swap_ids, dtype=object), sn_days)])
            sym_col = np.concatenate([sym_col, np.repeat(np.asarray(swap_syms, dtype=object), sn_days)])
            venue_col = np.concatenate([venue_col, np.full(sn_rows, "binance", dtype=object)])
            s_time = np.tile(swap_days, N_SWAPS)
            time_col = np.concatenate([time_col, s_time])
            ctime_col = np.concatenate([ctime_col, s_time + (DAY_NS - 1)])
            open_flat = np.concatenate([open_mat.ravel(), s_px.ravel()])
            high_flat = np.concatenate([high_mat.ravel(), (s_px * 1.02).ravel()])
            low_flat = np.concatenate([low_mat.ravel(), (s_px * 0.98).ravel()])
            close_flat = np.concatenate([close_mat.ravel(), (s_px * 1.005).ravel()])
            vol_flat = np.concatenate([vol_mat.ravel(), s_vol.ravel()])
            to_flat = np.concatenate([to_mat.ravel(), (s_vol * s_px).ravel()])
            buy_flat = np.concatenate([nan_col, s_buy.ravel()])
            sell_flat = np.concatenate([nan_col, s_sell.ravel()])
        else:
            open_flat = open_mat.ravel()
            high_flat = high_mat.ravel()
            low_flat = low_mat.ravel()
            close_flat = close_mat.ravel()
            vol_flat = vol_mat.ravel()
            to_flat = to_mat.ravel()
            buy_flat = nan_col
            sell_flat = nan_col

        tbl = pa.table(
            {
                "instrumentId": pa.array(inst_col, type=pa.string()),
                "symbol": pa.array(sym_col, type=pa.string()),
                "venueId": pa.array(venue_col, type=pa.string()),
                "time": pa.array(time_col, type=pa.int64()),
                "close_time": pa.array(ctime_col, type=pa.int64()),
                "open": pa.array(open_flat, type=pa.float64()),
                "high": pa.array(high_flat, type=pa.float64()),
                "low": pa.array(low_flat, type=pa.float64()),
                "close": pa.array(close_flat, type=pa.float64()),
                "volume": pa.array(vol_flat, type=pa.float64()),
                "turnover": pa.array(to_flat, type=pa.float64()),
                "buyVolume": pa.array(buy_flat, type=pa.float64()),
                "sellVolume": pa.array(sell_flat, type=pa.float64()),
            },
            schema=DAILY_SCHEMA,
        )
        pq.write_table(tbl, daily_dir / f"{year}.parquet", compression="zstd", compression_level=3)
        total_rows += tbl.num_rows

    # 4. Write realistic factors.parquet (splits + annual cash dividends across 2,500 stocks)
    fac_iids: list[str] = []
    fac_ex: list[int] = []
    fac_ratio: list[float] = []
    fac_div: list[float] = []
    fac_basis: list[str] = []
    ex_date_ns = int(datetime(2025, 6, 15, tzinfo=UTC).timestamp()) * NS
    for i in range(0, N_STOCKS, 2):
        fac_iids.append(stock_ids[i])
        fac_ex.append(ex_date_ns)
        fac_ratio.append(1.0 if i % 10 != 0 else 1.5)
        fac_div.append(0.98)
        fac_basis.append("computed")
    fac_tbl = pa.table(
        {
            "instrumentId": pa.array(fac_iids, type=pa.string()),
            "exDate": pa.array(fac_ex, type=pa.int64()),
            "ratio": pa.array(fac_ratio, type=pa.float64()),
            "dividendFactor": pa.array(fac_div, type=pa.float64()),
            "basis": pa.array(fac_basis, type=pa.string()),
        },
        schema=FACTORS_SCHEMA,
    )
    pq.write_table(fac_tbl, market.merged.factors_path, compression="zstd", compression_level=3)

    # 5. Write 5,500 stocks × 4 metrics PIT financials into merged/financials.parquet
    p_end = int(datetime(2026, 9, 30, tzinfo=UTC).timestamp()) * NS
    k_at = int(datetime(2026, 10, 28, tzinfo=UTC).timestamp()) * NS
    fin_metrics = ("roe", "pe_ttm", "rev_yoy", "net_yoy")
    fin_n = N_STOCKS * len(fin_metrics)
    fin_iids = np.repeat(np.asarray(stock_ids, dtype=object), len(fin_metrics))
    fin_mcol = np.tile(np.asarray(fin_metrics, dtype=object), N_STOCKS)
    fin_vals = np.empty(fin_n, dtype=np.float64)
    fin_vals[0::4] = rng.uniform(-0.05, 0.35, size=N_STOCKS)  # roe
    fin_vals[1::4] = rng.uniform(5.0, 80.0, size=N_STOCKS)    # pe_ttm
    fin_vals[2::4] = rng.uniform(-20.0, 60.0, size=N_STOCKS)  # rev_yoy
    fin_vals[3::4] = rng.uniform(-30.0, 80.0, size=N_STOCKS)  # net_yoy
    fin_tbl = pa.table(
        {
            "instrumentId": pa.array(fin_iids, type=pa.string()),
            "metric": pa.array(fin_mcol, type=pa.string()),
            "periodEnd": pa.array(np.full(fin_n, p_end, dtype=np.int64), type=pa.int64()),
            "periodKind": pa.array(np.full(fin_n, "Q3", dtype=object), type=pa.string()),
            "value": pa.array(fin_vals, type=pa.float64()),
            "unit": pa.array(np.full(fin_n, "", dtype=object), type=pa.string()),
            "currency": pa.array(np.full(fin_n, "CNY", dtype=object), type=pa.string()),
            "knownAt": pa.array(np.full(fin_n, k_at, dtype=np.int64), type=pa.int64()),
            "revision": pa.array(np.ones(fin_n, dtype=np.int64), type=pa.int64()),
        },
        schema=FINANCIALS_SCHEMA,
    )
    pq.write_table(fin_tbl, market.merged.financials_path, compression="zstd", compression_level=3)

    gen_s = time.perf_counter() - t0
    as_of_iso = datetime.fromtimestamp(last_bar_ns / NS, tz=UTC).isoformat()
    print(f"Generated {total_rows:,} daily bar rows ({N_STOCKS} stocks × {len(YEARS)}y + {N_SWAPS} swaps × 90d), "
          f"{len(fac_iids):,} factors, {fin_n:,} financial rows in {gen_s:.2f}s")
    return as_of_iso, total_rows


async def _run_benchmarks(data_dir: Path) -> bool:
    market = Market(None, data_dir / "market", user_dir=data_dir / "user")
    try:
        as_of_iso, _total_rows = _generate_dataset(market)

        req_1y_formula = {
            "mode": "formula",
            "scope": {"kind": "market", "market": "CN"},
            "formula": "close > sma(close, 200) and volume > 1.5 * sma(volume, 20) and rsi(close, 14).between(45, 75) and roe > 0.12 and pe_ttm < 40",
            "columns": ["close", "roe", "pe_ttm"],
            "asOf": as_of_iso,
            "fill": "none",
        }
        req_5y_formula = {
            "mode": "formula",
            "scope": {"kind": "market", "market": "CN"},
            "formula": "close > sma(close, 1200) and close >= 0.85 * highest(high, 1200)",
            "asOf": as_of_iso,
            "fill": "none",
        }
        script_numpy = (
            "SCREEN = {'lookback_days': 250, 'fields': ['close', 'volume', 'roe'], 'adjusted': True}\n"
            "def screen(m):\n"
            "    s200 = m.ta.sma(m.close, 200)[:, -1]\n"
            "    v20 = m.ta.sma(m.volume, 20)[:, -1]\n"
            "    r14 = m.ta.rsi(m.close, 14)[:, -1]\n"
            "    roe = m.financials['roe']\n"
            "    return (m.close[:, -1] > s200) & (m.volume[:, -1] > 1.5 * v20) & (r14 >= 45) & (roe > 0.12)\n"
        )
        script_state_machine = (
            "SCREEN = {'lookback_days': 250, 'fields': ['close', 'high', 'low'], 'adjusted': True}\n"
            "def screen(m):\n"
            "    out = []\n"
            "    c_mat = m.close\n"
            "    lens = m.lengths\n"
            "    n, t = c_mat.shape\n"
            "    for i in range(n):\n"
            "        ln = int(lens[i])\n"
            "        if ln < 60:\n"
            "            continue\n"
            "        row = c_mat[i, t - ln : t]\n"
            "        streak = 0\n"
            "        peak = row[0]\n"
            "        for j in range(1, ln):\n"
            "            v = row[j]\n"
            "            if v > peak:\n"
            "                peak = v\n"
            "                streak += 1\n"
            "            elif v < peak * 0.9:\n"
            "                streak = 0\n"
            "        if streak >= 5 and row[-1] >= peak * 0.95:\n"
            "            out.append(i)\n"
            "    return out\n"
        )
        req_swaps_of = {
            "mode": "formula",
            "scope": {"kind": "market", "market": "crypto", "venue": "binance", "marketType": "swap"},
            "formula": "delta > 0 and buyVolume > 1.1 * sellVolume",
            "columns": ["buyVolume", "sellVolume", "delta"],
            "asOf": as_of_iso,
            "fill": "none",
        }

        results: list[tuple[str, float, float, int]] = []

        # 1. 1y formula + financials (cold)
        t0 = time.perf_counter()
        r_cold = await market.screener.run(req_1y_formula)
        results.append(("1y formula + financials (cold)", time.perf_counter() - t0, 1.5, r_cold["total"]))

        # 2. 1y formula + financials (warm)
        t0 = time.perf_counter()
        r_warm = await market.screener.run(req_1y_formula)
        results.append(("1y formula + financials (warm)", time.perf_counter() - t0, 1.0, r_warm["total"]))

        # 3. 5y formula
        t0 = time.perf_counter()
        r_5y = await market.screener.run(req_5y_formula)
        results.append(("5y formula", time.perf_counter() - t0, 4.0, r_5y["total"]))

        # 4. 1y Python script (NumPy) — warm worker once if cold startup isn't part of query, or measure directly
        t0 = time.perf_counter()
        r_np = await market.screener.run({
            "mode": "script",
            "scope": {"kind": "market", "market": "CN"},
            "script": script_numpy,
            "asOf": as_of_iso,
            "fill": "none",
        })
        results.append(("1y Python script (NumPy)", time.perf_counter() - t0, 1.5, r_np["total"]))

        # 5. 1y Python script (pure Python state machine)
        t0 = time.perf_counter()
        r_sm = await market.screener.run({
            "mode": "script",
            "scope": {"kind": "market", "market": "CN"},
            "script": script_state_machine,
            "asOf": as_of_iso,
            "fill": "none",
        })
        results.append(("1y Python script (pure Python state machine)", time.perf_counter() - t0, 2.0, r_sm["total"]))

        # 6. 400 swaps order-flow columns
        t0 = time.perf_counter()
        r_of = await market.screener.run(req_swaps_of)
        results.append(("400 swaps order-flow columns", time.perf_counter() - t0, 1.0, r_of["total"]))

        print("\n=== Screener Performance Report ===")
        all_pass = True
        for label, elapsed, limit, matches in results:
            ok = elapsed <= limit
            if not ok:
                all_pass = False
            verdict = "PASS" if ok else "FAIL"
            print(f"  {label:<45}  {elapsed:6.3f}s  (line <= {limit:.1f}s)  [{verdict}]  matches={matches}")
        return all_pass
    finally:
        await market.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=ROOT / "output" / "trial" / "perf-screener",
        help="Disposable trial directory for generated benchmark dataset.",
    )
    parser.add_argument("--keep", action="store_true", help="Keep generated data directory after run.")
    args = parser.parse_args()

    data_dir = args.data_dir.resolve()
    if data_dir.exists():
        shutil.rmtree(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    try:
        passed = asyncio.run(_run_benchmarks(data_dir))
    finally:
        if not args.keep and data_dir.exists():
            shutil.rmtree(data_dir, ignore_errors=True)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
