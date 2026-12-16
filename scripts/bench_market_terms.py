"""Benchmark ``Terms._session_material`` on real scale: 500 stocks x 10 years.

Verifies the B0 performance target (<= 5.0 s for 500 stocks x 10 years, eliminating
the legacy ~117 s bottleneck) with real exchange calendars, corporate actions,
and strict ``StockExecutionMaterial`` schema validation.
"""

from __future__ import annotations

import argparse
import gc
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "sdk") not in sys.path:
    sys.path.insert(0, str(ROOT / "sdk"))

from modules.market.backend import bars, calendars, terms  # noqa: E402
from modules.market.backend.models.actions import StockExecutionMaterial  # noqa: E402
from vocabulary.instruments import MarketInstrument, ohlcv_series  # noqa: E402


def _make_dataset(
    venue: str,
    calendar_id: str,
    currency: str,
    start_date: str,
    end_date: str,
    n_stocks: int,
    adjustment: str,
    *,
    with_st: bool = False,
):
    days, _, _, _, _ = calendars._schedule(calendar_id)
    i0 = int(np.searchsorted(days, np.datetime64(start_date, "D")))
    i1 = int(np.searchsorted(days, np.datetime64(end_date, "D")))
    d_slice = days[i0:i1]
    t_open, t_close = calendars.daily_times(calendar_id, d_slice)
    n_days = len(d_slice)
    day_strs = [str(d) for d in d_slice]

    rng = np.random.default_rng(20261212 if venue == "US" else 20261213)
    items = []
    for k in range(n_stocks):
        iid = f"vi2_{k:032x}"
        if venue == "CN":
            code = f"{600000 + k:06d}.SH"
        elif venue == "HK":
            code = f"{1 + k:05d}.HK"
        else:
            code = f"SYM{k:03d}"
        rec = {
            "instrumentId": iid,
            "identityVersion": 2,
            "venueId": venue,
            "symbol": code,
            "displaySymbol": code,
            "marketType": "spot",
            "assetClass": "equity",
            "contractOrientation": "none",
            "calendarId": calendar_id,
            "adjustmentEligible": True,
            "currency": currency,
            "listedFrom": str(int(t_open[0]) - 365 * 86_400 * 10**9),
            "active": True,
        }
        stock = (
            terms.hk_terms(rec, {"size": 100, "stampDuty": True, "spreadTable": "01"}, "2025-01-01")
            if venue == "HK"
            else terms.static_terms(rec)
        )
        series = ohlcv_series(MarketInstrument.from_wire(rec), "1d", adjustment=adjustment)
        base = np.maximum(20.0 + (k % 80) + np.cumsum(rng.normal(0.0, 0.35, n_days)), 2.0)
        close_arr = np.round(base, 2)
        open_arr = np.round(np.maximum(close_arr + rng.uniform(-0.2, 0.2, n_days), 1.0), 2)
        high_arr = np.round(np.maximum(open_arr, close_arr) + rng.uniform(0.0, 0.4, n_days), 2)
        low_arr = np.round(np.maximum(np.minimum(open_arr, close_arr) - rng.uniform(0.0, 0.4, n_days), 0.5), 2)
        vol_arr = np.round(rng.uniform(1e5, 5e6, n_days))
        raw = {
            "time": t_open,
            "close_time": t_close,
            "open": open_arr,
            "high": high_arr,
            "low": low_arr,
            "close": close_arr,
            "volume": vol_arr,
        }
        ev_t = np.asarray([t_open[n_days // 4], t_open[n_days // 2], t_open[(3 * n_days) // 4]], dtype=np.int64)
        ev_r = np.asarray([2.0, 1.0, 1.5], dtype=np.float64)
        ev_d = np.asarray([1.0, 0.985, 0.99], dtype=np.float64)
        adjusted = raw if adjustment == "raw" else bars.adjust(raw, ev_t, ev_r, ev_d, adjustment, "latest")
        st_map = {d: False for d in day_strs} if with_st else None
        hk_spread = "01" if venue == "HK" else None
        items.append((rec, series, stock, raw, adjusted, ev_t, ev_r, ev_d, hk_spread, st_map))
    return items, n_days


def run_benchmark(n_stocks: int = 500, limit_sec: float = 5.0) -> int:
    # Warm up calendars as Market.start() does via calendars.prepare().
    calendars.prepare()
    terms._schedule_cache("XNYS")
    terms._schedule_cache("XSHG")
    terms._schedule_cache("XHKG")

    us_items, us_days = _make_dataset("US", "XNYS", "USD", "2015-01-01", "2025-01-01", n_stocks, "split_dividend")
    gc.collect()
    t0 = time.perf_counter()
    sample_us = None
    for rec, series, stock, raw, adj, ev_t, ev_r, ev_d, hk_spread, st_map in us_items:
        sample_us = terms.Terms._session_material(
            rec, series, stock, raw, adj, ev_t, ev_r, ev_d, [], {"source": "bench"}, 1, hk_spread, st_map
        )
    us_elapsed = time.perf_counter() - t0
    assert sample_us is not None
    StockExecutionMaterial.model_validate(sample_us)
    del us_items, sample_us

    cn_items, cn_days = _make_dataset("CN", "XSHG", "CNY", "2015-01-01", "2025-01-01", n_stocks, "raw", with_st=True)
    gc.collect()
    t1 = time.perf_counter()
    sample_cn = None
    for rec, series, stock, raw, adj, ev_t, ev_r, ev_d, hk_spread, st_map in cn_items:
        sample_cn = terms.Terms._session_material(
            rec, series, stock, raw, adj, ev_t, ev_r, ev_d, [], {"source": "bench"}, 1, hk_spread, st_map
        )
    cn_elapsed = time.perf_counter() - t1
    assert sample_cn is not None
    StockExecutionMaterial.model_validate(sample_cn)
    del cn_items, sample_cn

    hk_items, hk_days = _make_dataset("HK", "XHKG", "HKD", "2015-01-01", "2025-01-01", n_stocks, "raw")
    gc.collect()
    t2 = time.perf_counter()
    sample_hk = None
    for rec, series, stock, raw, adj, ev_t, ev_r, ev_d, hk_spread, st_map in hk_items:
        sample_hk = terms.Terms._session_material(
            rec, series, stock, raw, adj, ev_t, ev_r, ev_d, [], {"source": "bench"}, 1, hk_spread, st_map
        )
    hk_elapsed = time.perf_counter() - t2
    assert sample_hk is not None
    StockExecutionMaterial.model_validate(sample_hk)
    del hk_items, sample_hk

    print(
        f"US (XNYS, split_dividend): {n_stocks} stocks x {us_days} sessions "
        f"({n_stocks * us_days:,} total) in {us_elapsed:.3f}s (budget <= {limit_sec:.1f}s)"
    )
    print(
        f"CN (XSHG, raw + daily limits + ST): {n_stocks} stocks x {cn_days} sessions "
        f"({n_stocks * cn_days:,} total) in {cn_elapsed:.3f}s (budget <= {limit_sec:.1f}s)"
    )
    print(
        f"HK (XHKG, raw + 3-phase dynamic tick): {n_stocks} stocks x {hk_days} sessions "
        f"({n_stocks * hk_days:,} total) in {hk_elapsed:.3f}s (budget <= {limit_sec:.1f}s)"
    )
    if us_elapsed > limit_sec or cn_elapsed > limit_sec or hk_elapsed > limit_sec:
        print("FAIL: exceeded performance budget", file=sys.stderr)
        return 1
    print("PASS: within <= 5.0s performance budget")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stocks", type=int, default=500, help="Number of stocks (default 500)")
    parser.add_argument("--budget", type=float, default=5.0, help="Time budget in seconds (default 5.0)")
    args = parser.parse_args()
    return run_benchmark(n_stocks=args.stocks, limit_sec=args.budget)


if __name__ == "__main__":
    raise SystemExit(main())
