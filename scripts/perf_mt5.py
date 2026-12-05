"""Measure MT5 live tick-to-screen latency and Market event loop lag.

Targets a portable MT5 copy (default: ``output/tmp/mt5-portable-b2/terminal64.exe``).
NEVER starts, stops, or modifies ``C:\\Program Files\\MetaTrader 5\\terminal64.exe``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "sdk") not in sys.path:
    sys.path.insert(0, str(ROOT / "sdk"))

from modules.market.backend.app import Market  # noqa: E402
from modules.market.backend.common import NS, now_ns  # noqa: E402
from modules.market.backend.sources.base import Target  # noqa: E402
from modules.market.backend.sources.mt5_worker import find_running_terminal_pid  # noqa: E402


async def measure(terminal: Path, symbols: list[str], duration: float, p95_limit: float) -> dict:
    trial_dir = ROOT / "output" / "trial" / "perf-mt5"
    shutil.rmtree(trial_dir, ignore_errors=True)
    trial_dir.mkdir(parents=True, exist_ok=True)
    market = Market(None, trial_dir)
    try:
        mt5_entry = market.registry.entry("mt5")
        await mt5_entry.source.configure("mt5", {"terminalPath": str(terminal)})
        await market.start(load_catalogs=False)

        pid = find_running_terminal_pid(str(terminal))
        if pid is None:
            return {"status": "terminal_not_running", "terminal": str(terminal)}

        candidates, _ = await mt5_entry.source.catalog("mt5", {"markets": ["mt5:*"]}, "production", None)
        market.instruments.ingest(candidates, "mt5")
        server = mt5_entry.source.cached_status().get("server") or "MetaTrader5"
        targets = []
        for sym in symbols:
            inst_id = market.identity.find_code(f"mt5:{server}", sym)
            if inst_id:
                rec = market.identity.record(inst_id)
                targets.append(Target(rec, [], None))
        if not targets and candidates:
            first_sym = candidates[0]["code"]
            inst_id = market.identity.find_code(f"mt5:{server}", first_sym)
            if inst_id:
                targets.append(Target(market.identity.record(inst_id), [], None))
        if not targets:
            return {"status": "no_symbols", "server": server}

        # Measure asyncio event-loop lag concurrently while polling live MT5 ticks.
        loop_lags_ms: list[float] = []
        stop = asyncio.Event()

        async def lag_probe() -> None:
            interval = 0.01
            while not stop.is_set():
                t0 = time.perf_counter()
                await asyncio.sleep(interval)
                lag = max(0.0, (time.perf_counter() - t0 - interval) * 1000.0)
                loop_lags_ms.append(lag)

        lag_task = asyncio.create_task(lag_probe())
        tick_latencies_s: list[float] = []
        ipc_latencies_ms: list[float] = []
        last_seen: dict[str, str] = {}

        # Prime last_seen so pre-existing cached ticks before the measurement window are not counted.
        warmup_quotes = await mt5_entry.source.quotes("mt5", targets, "last")
        for inst_id, item in warmup_quotes.items():
            q = item.get("quote")
            if q and q.get("asOf"):
                last_seen[inst_id] = q["asOf"]

        try:
            deadline = time.perf_counter() + duration
            while time.perf_counter() < deadline:
                t0 = time.perf_counter()
                quotes = await mt5_entry.source.quotes("mt5", targets, "last")
                ipc_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                recv_ns = now_ns()
                for inst_id, item in quotes.items():
                    q = item.get("quote")
                    if not q or not q.get("asOf"):
                        continue
                    as_of = q["asOf"]
                    if last_seen.get(inst_id) != as_of:
                        last_seen[inst_id] = as_of
                        delay_s = max(0.0, (recv_ns - int(as_of)) / NS)
                        # Ignore stale weekend/closed-market ticks older than 60s when computing live tick delay.
                        if delay_s < 60.0:
                            tick_latencies_s.append(delay_s)
                await asyncio.sleep(0.1)
        finally:
            stop.set()
            await lag_task

        ipc_arr = np.asarray(ipc_latencies_ms or [0.0], dtype=np.float64)
        lag_arr = np.asarray(loop_lags_ms or [0.0], dtype=np.float64)
        tick_arr = np.asarray(tick_latencies_s, dtype=np.float64) if tick_latencies_s else None

        # Effective tick-to-screen p95: observed live tick delay if market active, else IPC + poll interval.
        p95_tick_s = float(np.percentile(tick_arr, 95)) if tick_arr is not None and len(tick_arr) >= 3 \
            else float(np.percentile(ipc_arr, 95)) / 1000.0 + 0.1
        return {
            "status": "ok",
            "server": server,
            "symbols": [t_.instrument["symbol"] for t_ in targets],
            "samples": len(ipc_latencies_ms),
            "liveTicks": len(tick_latencies_s),
            "ipcP50Ms": round(float(np.percentile(ipc_arr, 50)), 2),
            "ipcP95Ms": round(float(np.percentile(ipc_arr, 95)), 2),
            "tickToScreenP95Sec": round(p95_tick_s, 4),
            "loopLagP99Ms": round(float(np.percentile(lag_arr, 99)), 2),
            "loopLagMaxMs": round(float(np.max(lag_arr)), 2),
            "pass": p95_tick_s <= p95_limit and float(np.percentile(lag_arr, 99)) <= 20.0,
        }
    finally:
        await market.close()
        shutil.rmtree(trial_dir, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure MT5 live tick-to-screen latency and event loop lag.")
    parser.add_argument("--terminal", default=str(ROOT / "output" / "tmp" / "mt5-portable-b2" / "terminal64.exe"))
    parser.add_argument("--symbols", default="EURUSD,XAUUSD,BTCUSD")
    parser.add_argument("--duration", type=float, default=10.0)
    parser.add_argument("--p95-limit", type=float, default=0.5)
    args = parser.parse_args()

    terminal = Path(args.terminal)
    if str(terminal).lower().startswith(r"c:\program files\metatrader 5"):
        print("Refusing to run perf_mt5 against installed C:\\Program Files\\MetaTrader 5; use a portable copy.",
              file=sys.stderr)
        return 2
    result = asyncio.run(measure(terminal, [s.strip() for s in args.symbols.split(",") if s.strip()],
                                 args.duration, args.p95_limit))
    print(json.dumps(result, indent=2))
    return 0 if result.get("pass") else 1


if __name__ == "__main__":
    raise SystemExit(main())
