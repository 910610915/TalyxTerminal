"""Order-flow cold-read & first-screen 1m Footprint performance benchmark (v0.3.0 Block 5).

Seeds a full day (default 500,000 trades, 400k-1.2M realistic range) of BTCUSDT trades on 2026-11-01
into Market's real Parquet store under a disposable trial directory, opens a brand-new cold Market
instance, and measures end-to-end cold-read of first-screen 1m Footprint clusters + orjson wire
serialization. Asserts <= 0.5s (500 ms).

Usage:
    python -B scripts/perf_orderflow.py [--trades 500000] [--budget-ms 500]
"""

from __future__ import annotations

import argparse
import asyncio
import shutil
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import orjson

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "sdk") not in sys.path:
    sys.path.insert(0, str(ROOT / "sdk"))

from modules.market.backend.app import Market  # noqa: E402
from modules.market.backend.common import NS  # noqa: E402

TRIAL_DIR = ROOT / "output" / "trial" / "perf-orderflow"


def _generate_day_trades(trade_count: int, day_start_ns: int) -> dict[str, np.ndarray]:
    """Generate realistic sorted full-day trades (price walk, aggressor sides, skewed sizes)."""
    rng = np.random.default_rng(20261101)
    day_ns = 86_400 * NS
    offsets = np.sort(rng.integers(0, day_ns - 1, size=trade_count, dtype=np.int64))
    times = day_start_ns + offsets
    steps = rng.normal(0.0, 0.35, size=trade_count)
    prices = np.round(96500.0 + np.cumsum(steps), 1)
    sizes = np.round(rng.exponential(0.18, size=trade_count) + 0.002, 5)
    sides = np.where(rng.random(trade_count) >= 0.49, 1, -1).astype(np.int8)
    return {"time": times, "price": prices, "size": sizes, "side": sides}


async def _seed(data_dir: Path, trade_count: int) -> tuple[str, int]:
    market_root = data_dir / "modules" / "market"
    user_dir = data_dir / "user"
    market = Market(None, market_root, user_dir=user_dir)
    try:
        iid = market.identity.upsert_contracts(
            "binance",
            [{
                "venueId": "binance",
                "symbol": "BTCUSDT",
                "displaySymbol": "BTC/USDT",
                "venueSymbol": "BTCUSDT",
                "name": "BTC/USDT",
                "base": "BTC",
                "quote": "USDT",
                "marketType": "spot",
                "assetClass": "crypto",
                "active": True,
            }],
        )[0]
        record = await market.public.record(iid)
        day_start = int(datetime(2026, 11, 1, 0, 0, 0, tzinfo=UTC).timestamp()) * NS
        trades = _generate_day_trades(trade_count, day_start)
        market.microstructure.write_trades(
            record,
            trades,
            source="perf_seed",
            fetched=[(day_start, day_start + 86_400 * NS)],
        )
        market.merged.ensure_synced()
        return iid, day_start
    finally:
        await market.close()


async def _measure_cold(data_dir: Path, symbol: str, day_start_ns: int, window_minutes: int) -> dict[str, float | int]:
    market_root = data_dir / "modules" / "market"
    user_dir = data_dir / "user"
    # Cold Market instance: no warm caches from seeding
    market = Market(None, market_root, user_dir=user_dir)
    try:
        end_dt = datetime(2026, 11, 1, 23, 59, 59, tzinfo=UTC)
        start_dt = datetime.fromtimestamp(end_dt.timestamp() - window_minutes * 60, UTC)
        t0 = time.perf_counter()
        result = await market.microstructure.read_footprint({
            "symbol": symbol,
            "timeframe": "1m",
            "start": start_dt.isoformat().replace("+00:00", "Z"),
            "end": end_dt.isoformat().replace("+00:00", "Z"),
            "priceStep": 5.0,
            "imbalanceRatio": 3.0,
            "minImbalanceRun": 3,
        })
        t_read = time.perf_counter()
        wire_bytes = orjson.dumps(result)
        t_wire = time.perf_counter()

        bars = result["bars"]
        levels_total = sum(len(b["levels"]) for b in bars)
        return {
            "read_ms": (t_read - t0) * 1000.0,
            "wire_ms": (t_wire - t_read) * 1000.0,
            "total_ms": (t_wire - t0) * 1000.0,
            "bars": len(bars),
            "levels": levels_total,
            "wire_kb": round(len(wire_bytes) / 1024.0, 1),
        }
    finally:
        await market.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark cold-read 1m Footprint from a full day of trades.")
    parser.add_argument("--trades", type=int, default=500_000, help="Number of trades in the full day (400k-1.2M).")
    parser.add_argument("--window-minutes", type=int, default=30, help="First-screen 1m footprint bar count.")
    parser.add_argument("--budget-ms", type=float, default=500.0, help="End-to-end budget in ms (default 500).")
    args = parser.parse_args()

    if TRIAL_DIR.exists():
        shutil.rmtree(TRIAL_DIR)
    TRIAL_DIR.mkdir(parents=True, exist_ok=True)
    try:
        t_seed0 = time.perf_counter()
        iid, day_start_ns = asyncio.run(_seed(TRIAL_DIR, args.trades))
        seed_s = time.perf_counter() - t_seed0

        metrics = asyncio.run(_measure_cold(TRIAL_DIR, iid, day_start_ns, args.window_minutes))
        print(
            f"perf_orderflow: seeded {args.trades:,} trades in {seed_s:.2f}s | "
            f"cold first-screen 1m Footprint ({metrics['bars']} bars, {metrics['levels']} levels, {metrics['wire_kb']} KB): "
            f"read={metrics['read_ms']:.1f}ms, wire={metrics['wire_ms']:.1f}ms, total={metrics['total_ms']:.1f}ms "
            f"(budget <= {args.budget_ms:.0f}ms)"
        )
        if metrics["bars"] == 0 or metrics["levels"] == 0:
            print("FAIL: footprint produced empty bars/levels", file=sys.stderr)
            return 1
        if float(metrics["total_ms"]) > args.budget_ms:
            print(f"FAIL: total {metrics['total_ms']:.1f}ms exceeded budget {args.budget_ms:.0f}ms", file=sys.stderr)
            return 1
        print("PASS")
        return 0
    finally:
        shutil.rmtree(TRIAL_DIR, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
