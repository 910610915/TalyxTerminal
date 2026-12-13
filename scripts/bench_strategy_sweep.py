"""Strategy sweep performance & memory benchmark.

Hard acceptance thresholds:
1. 1h 2,208 bars x 1,000 combos (warm 8-worker pool):        <= 5.0 s
2. 50 stocks x 5 years (1,255d) x 1,000 combos (warm 8w):    <= 30.0 s
3. Pool shutdown & shared_memory cleanup:                     <= 1.0 s (0 leaked shm)
4. Single worker peak RSS:                                    <= 80.0 MiB
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ["PYTHONPATH"] = str(ROOT) + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else "")

from modules.quant.backend.worker_pool import WorkspaceWorkerPool  # noqa: E402
from modules.quant.native.strategy_engine.market_data import (  # noqa: E402
    MarketData,
    build_market_data,
)
from modules.quant.native.strategy_engine.sweep import run_sweep  # noqa: E402
from modules.quant.native.strategy_engine.types import (  # noqa: E402
    EngineConfig,
    FundingEvent,
    InstrumentSpec,
)

MA_CROSS_SOURCE = '''
import math


class Strategy:
    __slots__ = ("fast", "slow", "_sym")

    def on_start(self, ctx):
        self.fast = int(ctx.params.get("fast", 10))
        self.slow = int(ctx.params.get("slow", 30))
        self._sym = ctx.instruments[0]
        ctx.indicators.sma("fast", self.fast)
        ctx.indicators.sma("slow", self.slow)

    def on_bars(self, ctx, bars):
        if ctx.bar_index < self.slow:
            return
        fv = ctx.indicator("fast", self._sym)
        sv = ctx.indicator("slow", self._sym)
        if not (math.isfinite(fv) and math.isfinite(sv)):
            return
        qty = ctx.portfolio.position_qty(self._sym)
        if fv > sv and qty <= 0.0:
            ctx.broker.target_weight(self._sym, 0.95)
        elif fv < sv and qty >= 0.0:
            ctx.broker.target_weight(self._sym, -0.95)
'''

MOMENTUM_ROTATION_SOURCE = '''
import numpy as np


class Strategy:
    __slots__ = ("lookback", "top_k", "rebal_days", "_syms")

    def on_start(self, ctx):
        self.lookback = int(ctx.params.get("lookback", 20))
        self.top_k = int(ctx.params.get("top_k", 10))
        self.rebal_days = int(ctx.params.get("rebal_days", 20))
        self._syms = tuple(ctx.instruments)
        ctx.indicators.roc("mom", self.lookback)

    def on_bars(self, ctx, bars):
        i = ctx.bar_index
        if i < self.lookback or (i % self.rebal_days) != 0:
            return
        row = ctx.indicator_row("mom")
        valid_idx = np.flatnonzero(np.isfinite(row))
        if len(valid_idx) == 0:
            return
        scores = row[valid_idx]
        k = min(self.top_k, len(valid_idx))
        top_local = np.argpartition(scores, -k)[-k:] if k < len(valid_idx) else np.arange(len(valid_idx))
        w = 0.95 / k
        targets = {sym: 0.0 for sym in ctx.portfolio.positions()}
        for idx in top_local:
            targets[self._syms[int(valid_idx[idx])]] = w
        ctx.broker.rebalance_weights(targets)
'''


def _build_1h_perp_data(n_bars: int = 2208) -> tuple[MarketData, EngineConfig]:
    rng = np.random.default_rng(20250101)
    hour_ns = 3_600_000_000_000
    start_ns = 1_735_689_600_000_000_000  # 2025-01-01T00:00:00Z
    open_ns = start_ns + np.arange(n_bars, dtype=np.int64) * hour_ns
    close_ns = open_ns + hour_ns

    ret = rng.normal(0.0001, 0.006, size=n_bars)
    close = 80_000.0 * np.exp(np.cumsum(ret))
    open_p = np.empty(n_bars, dtype=np.float64)
    open_p[0] = 80_000.0
    open_p[1:] = close[:-1]
    spread = np.abs(rng.normal(0.0, 0.003, size=n_bars))
    high = np.maximum(open_p, close) * (1.0 + spread)
    low = np.minimum(open_p, close) * (1.0 - spread)
    vol = rng.uniform(50.0, 500.0, size=n_bars)

    spec = InstrumentSpec(
        symbol="OKX:BTC-USDT-SWAP",
        instrument_id="OKX:BTC-USDT-SWAP",
        market="CRYPTO_PERP",
        asset_class="swap",
        currency="USDT",
        timezone="UTC",
        day_start="00:00",
        calendar_id="24_7",
        min_qty=0.001,
        qty_step=0.001,
        price_tick=0.1,
        leverage=3.0,
        maintenance_margin_rate=0.005,
        taker_fee=0.0005,
        maker_fee=0.0002,
    )
    funding = [
        FundingEvent(symbol_idx=0, time_ns=int(open_ns[i]), rate=0.0001, mark_price=float(open_p[i]))
        for i in range(0, n_bars, 8)
    ]
    md = build_market_data(
        specs=[spec],
        open_times_ns=open_ns,
        close_times_ns=close_ns,
        raw_open=open_p[:, None],
        raw_high=high[:, None],
        raw_low=low[:, None],
        raw_close=close[:, None],
        raw_volume=vol[:, None],
        funding_events=[funding],
    )
    cfg = EngineConfig(
        initial_capital=100_000.0,
        currency="USDT",
        fill_mode="nextOpen",
        shorting="allowed",
        max_position=1.0,
        annualization=365,
    )
    return md, cfg


def _build_50_stocks_5y_data(n_syms: int = 50, n_bars: int = 1255) -> tuple[MarketData, EngineConfig]:
    rng = np.random.default_rng(20250501)
    day_ns = 86_400_000_000_000
    start_ord = 737_426  # 2020-01-02
    day_ords: list[int] = []
    cur = start_ord
    while len(day_ords) < n_bars:
        if (cur % 7) not in (6, 0):
            day_ords.append(cur)
        cur += 1
    epoch_ord = 719_163  # 1970-01-01
    open_ns = np.array([(d - epoch_ord) * day_ns for d in day_ords], dtype=np.int64)
    close_ns = open_ns + 6 * 3_600_000_000_000

    rets = rng.normal(0.0003, 0.018, size=(n_bars, n_syms))
    close = 50.0 * np.exp(np.cumsum(rets, axis=0))
    open_p = np.empty_like(close)
    open_p[0] = 50.0
    open_p[1:] = close[:-1]
    band = np.abs(rng.normal(0.0, 0.008, size=(n_bars, n_syms)))
    high = np.maximum(open_p, close) * (1.0 + band)
    low = np.minimum(open_p, close) * (1.0 - band)
    vol = rng.uniform(100_000.0, 2_000_000.0, size=(n_bars, n_syms))

    specs = [
        InstrumentSpec(
            symbol=f"US:STK{i:03d}",
            instrument_id=f"US:STK{i:03d}",
            market="US",
            asset_class="equity",
            currency="USD",
            timezone="America/New_York",
            day_start="00:00",
            calendar_id="NYSE",
            min_qty=1.0,
            qty_step=1.0,
            price_tick=0.01,
            commission_per_share=0.005,
            commission_min=1.0,
            commission_max_rate=0.01,
            leverage=1.0,
            liquidation_enabled=False,
        )
        for i in range(n_syms)
    ]
    md = build_market_data(
        specs=specs,
        open_times_ns=open_ns,
        close_times_ns=close_ns,
        raw_open=open_p,
        raw_high=high,
        raw_low=low,
        raw_close=close,
        raw_volume=vol,
    )
    cfg = EngineConfig(
        initial_capital=1_000_000.0,
        currency="USD",
        fill_mode="nextOpen",
        shorting="off",
        max_position=0.25,
        annualization=252,
    )
    return md, cfg


async def main() -> int:
    n_workers = 8
    pool = WorkspaceWorkerPool("bench-strategy-sweep", max_workers=n_workers)

    # Warm up all 8 spawned workers once so timings measure warm-pool sweep throughput.
    await asyncio.gather(
        *(
            pool.submit("modules.quant.native.strategy_engine.sweep", "_warmup_worker", {})
            for _ in range(n_workers)
        )
    )

    # Benchmark 1: 1h 2,208 bars x 1,000 combos
    md1, cfg1 = _build_1h_perp_data(2208)
    axes1 = [
        {"name": "fast", "values": list(range(5, 25))},       # 20 values
        {"name": "slow", "values": list(range(30, 130, 2))},  # 50 values -> 1,000 combos
    ]
    t0 = time.perf_counter()
    res1 = await run_sweep(md1, axes1, cfg1, source=MA_CROSS_SOURCE, metric="sharpe", pool=pool)
    t1 = time.perf_counter() - t0

    # Benchmark 2: 50 stocks x 5 years (1,255 daily bars) x 1,000 combos
    md2, cfg2 = _build_50_stocks_5y_data(50, 1255)
    axes2 = [
        {"name": "lookback", "values": list(range(10, 110, 10))},                # 10
        {"name": "top_k", "values": [5, 6, 7, 8, 9, 10, 12, 15, 18, 20]},        # 10
        {"name": "rebal_days", "values": [5, 7, 10, 12, 15, 18, 20, 25, 30, 40]},  # 10 -> 1,000 combos
    ]
    t0 = time.perf_counter()
    res2 = await run_sweep(md2, axes2, cfg2, source=MOMENTUM_ROTATION_SOURCE, metric="sharpe", pool=pool)
    t2 = time.perf_counter() - t0

    peak_rss_bytes = max(int(res1.get("workerPeakRssBytes") or 0), int(res2.get("workerPeakRssBytes") or 0))
    peak_rss_mb = peak_rss_bytes / (1024.0 * 1024.0)

    # Benchmark 3: Pool shutdown & shared_memory cleanup
    t0 = time.perf_counter()
    pool.shutdown(timeout_s=2.0)
    t_shutdown = time.perf_counter() - t0
    leaked_shm = len(pool._blocks)

    ok_1h = (t1 <= 5.0) and (res1["completed"] == 1000) and (res1["failed"] == 0)
    ok_50 = (t2 <= 30.0) and (res2["completed"] == 1000) and (res2["failed"] == 0)
    ok_sd = (t_shutdown <= 1.0) and (leaked_shm == 0)
    ok_rss = 0.0 < peak_rss_mb <= 80.0 and all(res["workerPeakRssBytes"] > 0 for res in (res1, res2))

    if res1["failed"]:
        first_err = next((c["error"] for c in res1["cells"] if c["error"]), None)
        print(f"Bench 1 sample error: {first_err}")
    if res2["failed"]:
        first_err = next((c["error"] for c in res2["cells"] if c["error"]), None)
        print(f"Bench 2 sample error: {first_err}")

    print(f"[Bench 1] 1h 2,208 bars x 1,000 combos (8w):    {t1:.3f} s  (target <= 5.000 s)  completed={res1['completed']}/1000  {'PASS' if ok_1h else 'FAIL'}")
    print(f"[Bench 2] 50 stocks x 5y x 1,000 combos (8w):   {t2:.3f} s  (target <= 30.000 s) completed={res2['completed']}/1000  {'PASS' if ok_50 else 'FAIL'}")
    print(f"[Bench 3] Pool shutdown & shm cleanup:          {t_shutdown:.3f} s  (target <= 1.000 s)  leaked_shm={leaked_shm}       {'PASS' if ok_sd else 'FAIL'}")
    print(f"[Bench 4] Single worker peak RSS:               {peak_rss_mb:.2f} MiB (target <= 80.00 MiB)                     {'PASS' if ok_rss else 'FAIL'}")
    return 0 if (ok_1h and ok_50 and ok_sd and ok_rss) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
