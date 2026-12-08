"""Shared disposable real-app acceptance harness (1 Host + optional Vite + Chromium per run).

Seeds minimal deterministic offline market fixtures (zero external network calls), waits for all
enabled modules to reach ready, executes declaration-driven browser and backend probes, and tears
down all spawned processes and trial data cleanly.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import gc
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "sdk") not in sys.path:
    sys.path.insert(0, str(ROOT / "sdk"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from modules.market.backend.app import Market  # noqa: E402
from modules.market.backend.common import DAY_NS, NS  # noqa: E402
from modules.market.backend.store import SeriesKey  # noqa: E402
from scripts import perf_proc as proc  # noqa: E402
from scripts.acceptance.probes import run_catalog_sweep, run_contract_probes  # noqa: E402
from scripts.quant_scenario import Session  # noqa: E402

TMP = ROOT / "output" / "tmp"
BROWSER_SCRIPT = Path(__file__).resolve().with_name("browser.mjs")
BROWSER_PILOTS = ("declared_panels",)
BACKEND_PILOTS = ("contract_probes", "catalog_sweep")
ALL_PILOTS = BROWSER_PILOTS + BACKEND_PILOTS


def _rmtree_retry(path: Path, *, attempts: int = 25, delay: float = 0.2, ignore_errors: bool = False) -> None:
    if not path.exists():
        return
    last_err: OSError | None = None
    for _ in range(attempts):
        try:
            shutil.rmtree(path)
            return
        except OSError as exc:
            last_err = exc
            time.sleep(delay)
    if not ignore_errors and last_err is not None:
        raise last_err


def _listening(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.2)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _wait_until(predicate, timeout: float, label: str) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.2)
    raise RuntimeError(f"Timed out waiting for {label} after {timeout:.0f}s")


def _make_daily_bars(n_days: int, base: float, seed: int, *, weekdays_only: bool = True) -> dict[str, np.ndarray]:
    rng = np.random.default_rng(seed)
    yesterday = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    dates: list[datetime] = []
    cur = yesterday
    while len(dates) < n_days:
        if not weekdays_only or cur.weekday() < 5:
            dates.append(cur)
        cur -= timedelta(days=1)
    dates.reverse()
    times, ctimes, o, h, lo, c, v, to = [], [], [], [], [], [], [], []
    px = base
    for dt in dates:
        ts = int(dt.timestamp()) * NS
        ret = float(rng.normal(0.001, 0.012))
        c1 = max(0.5, px * (1.0 + ret))
        vol = float(rng.integers(300_000, 1_500_000))
        times.append(ts)
        ctimes.append(ts + DAY_NS - 1)
        o.append(round(px, 2))
        c.append(round(c1, 2))
        h.append(round(max(px, c1) * 1.01, 2))
        lo.append(round(min(px, c1) * 0.99, 2))
        v.append(vol)
        to.append(round(vol * c1, 2))
        px = c1
    return {
        "time": np.asarray(times, dtype=np.int64),
        "close_time": np.asarray(ctimes, dtype=np.int64),
        "open": np.asarray(o, dtype=np.float64),
        "high": np.asarray(h, dtype=np.float64),
        "low": np.asarray(lo, dtype=np.float64),
        "close": np.asarray(c, dtype=np.float64),
        "volume": np.asarray(v, dtype=np.float64),
        "turnover": np.asarray(to, dtype=np.float64),
    }


async def _seed_offline_fixtures(data_dir: Path) -> dict[str, str]:
    """Seed minimal local bars for default panels and catalog_sweep so probes run cleanly offline."""
    market_root = data_dir / "modules" / "market"
    market_user = data_dir / "module-files" / "market"
    market = Market(None, market_root, user_dir=market_user)
    try:
        # Default OKX pairs so freshly mounted Chart/Market panels do not require external network.
        for sym, vsym, base_ccy, px, seed in (
            ("BTC/USDT", "BTC-USDT", "BTC", 91500.0, 91),
            ("ETH/USDT", "ETH-USDT", "ETH", 3150.0, 92),
            ("SOL/USDT", "SOL-USDT", "SOL", 195.0, 93),
        ):
            oid = market.identity.upsert_contracts(
                "okx",
                [{
                    "venueId": "okx",
                    "symbol": sym,
                    "displaySymbol": sym,
                    "venueSymbol": vsym,
                    "name": sym,
                    "base": base_ccy,
                    "quote": "USDT",
                    "marketType": "spot",
                    "assetClass": "crypto",
                    "active": True,
                }],
            )[0]
            obars = _make_daily_bars(60, px, seed=seed, weekdays_only=False)
            market.store.write(
                SeriesKey(oid, "ohlcv", "last", "continuous", "1d"),
                obars,
                fetched=[(int(obars["time"][0]) - 2 * DAY_NS, int(obars["close_time"][-1]) + 2 * DAY_NS)],
                none=[(0, int(obars["time"][0]) - 2 * DAY_NS)],
                source="okx",
            )
        market.identity.catalog_state("okx", "contracts", "ready")

        btc_id = market.identity.upsert_contracts(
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
        market.identity.catalog_state("binance", "contracts", "ready")
        btc_1d = _make_daily_bars(60, 92000.0, seed=101, weekdays_only=False)
        market.store.write(
            SeriesKey(btc_id, "ohlcv", "last", "continuous", "1d"),
            btc_1d,
            fetched=[(int(btc_1d["time"][0]) - 2 * DAY_NS, int(btc_1d["close_time"][-1]) + 2 * DAY_NS)],
            none=[(0, int(btc_1d["time"][0]) - 2 * DAY_NS)],
            source="binance",
        )

        # Minimal CN / US / HK listings so Market panels and official screener presets run offline.
        for idx, (code, name, px, asset_class) in enumerate((
            ("000001.SH", "上证指数", 3385.0, "index"),
            ("600519.SH", "贵州茅台", 1560.0, None),
            ("000858.SZ", "五粮液", 142.0, None),
        )):
            rec: dict[str, object] = {"code": code, "name": name, "currency": "CNY", "active": True}
            if asset_class:
                rec["assetClass"] = asset_class
            iid = market.identity.upsert_listings("CN", [rec], source="baostock")[0]
            cols = _make_daily_bars(60, px, seed=100 + idx)
            market.store.write(
                SeriesKey(iid, "ohlcv", "last", "regular", "1d"),
                cols,
                fetched=[(int(cols["time"][0]) - DAY_NS, int(cols["close_time"][-1]) + DAY_NS)],
                none=[(0, int(cols["time"][0]) - DAY_NS)],
                source="baostock",
            )

        us_bars = _make_daily_bars(60, 232.0, seed=201)
        for idx, (code, name, px) in enumerate((("AAPL", "Apple Inc.", 232.0), ("NVDA", "NVIDIA Corp.", 138.0))):
            uid = market.identity.upsert_listings(
                "US", [{"code": code, "name": name, "currency": "USD", "active": True}], source="yahoo"
            )[0]
            ebars = us_bars if idx == 0 else _make_daily_bars(60, px, seed=201 + idx)
            market.store.write(
                SeriesKey(uid, "ohlcv", "last", "regular", "1d"),
                ebars,
                fetched=[(int(ebars["time"][0]) - 2 * DAY_NS, int(ebars["close_time"][-1]) + 2 * DAY_NS)],
                none=[(0, int(ebars["time"][0]) - 2 * DAY_NS)],
                source="yahoo",
            )

        hk_id = market.identity.upsert_listings(
            "HK", [{"code": "00700.HK", "name": "Tencent Holdings", "currency": "HKD", "active": True}], source="yahoo"
        )[0]
        hk_bars = _make_daily_bars(60, 412.0, seed=300)
        market.store.write(
            SeriesKey(hk_id, "ohlcv", "last", "regular", "1d"),
            hk_bars,
            fetched=[(int(hk_bars["time"][0]) - DAY_NS, int(hk_bars["close_time"][-1]) + DAY_NS)],
            none=[(0, int(hk_bars["time"][0]) - DAY_NS)],
            source="yahoo",
        )

        market.identity.catalog_state("US", "listings", "ready")
        market.identity.catalog_state("CN", "listings", "ready")
        market.identity.catalog_state("HK", "listings", "ready")
        market.merged.ensure_synced()

        window_start = (datetime.fromtimestamp(int(us_bars["time"][0]) / NS, UTC) - timedelta(days=1)).strftime("%Y-%m-%d")
        window_end = (datetime.fromtimestamp(int(us_bars["time"][-1]) / NS, UTC) + timedelta(days=1)).strftime("%Y-%m-%d")
    finally:
        await market.close()

    return {"windowStart": window_start, "windowEnd": window_end}


async def _wait_modules_ready(port: int, workspace_id: str) -> None:
    """Wait until every enabled module reports state == 'ready' through Host MCP."""
    url = f"http://127.0.0.1:{port}/mcp/workspaces/{workspace_id}"
    session = Session(url, lambda _line: None)
    await session.connect()
    try:
        states: dict[str, str] = {}
        for _ in range(90):
            modules_list, _ = await session.call("platform_modules_list", {})
            states = {m["id"]: m["state"] for m in modules_list if m.get("enabled", True)}
            if states and all(state == "ready" for state in states.values()):
                return
            await asyncio.sleep(0.5)
        raise RuntimeError(f"Enabled modules did not all reach ready: {states}")
    finally:
        await session.close()


def run_once(
    pilots: list[str],
    *,
    port: int,
    web_port: int,
    data_dir: Path,
    keep: bool = False,
) -> dict:
    """Start one disposable Host (+ Vite when browser probes run), run selected probes, and tear down."""
    t0 = time.perf_counter()
    TMP.mkdir(parents=True, exist_ok=True)
    data_dir = data_dir.resolve()
    _rmtree_retry(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)

    expected = asyncio.run(_seed_offline_fixtures(data_dir))
    gc.collect()
    t_seed = time.perf_counter()

    token = f"acc-{uuid.uuid4().hex[:8]}"
    bootstrap_ws = f"acceptance-{uuid.uuid4().hex[:6]}"
    env = {
        **os.environ,
        "PYTHONPATH": f"{ROOT};{ROOT / 'sdk'}",
        "TEMP": str(TMP),
        "TMP": str(TMP),
        "UV_CACHE_DIR": str(ROOT / "output" / "uv-cache"),
        "npm_config_cache": str(ROOT / "output" / "npm-cache"),
        "TALYX_DATA_DIR": str(data_dir),
        "TALYX_ACCEPTANCE_RUN": token,
    }

    browser_pilots = [p for p in pilots if p in BROWSER_PILOTS]
    backend_pilots = [p for p in pilots if p in BACKEND_PILOTS]

    vite = None
    host = None
    vite_log = TMP / f"{token}-vite.log"
    host_log = TMP / f"{token}-host.log"
    try:
        if _listening(port):
            raise RuntimeError(f"Backend port {port} is already in use")
        if browser_pilots and _listening(web_port):
            raise RuntimeError(f"Web port {web_port} is already in use")

        if browser_pilots:
            with vite_log.open("wb") as vlog:
                vite = subprocess.Popen(
                    ["npm.cmd", "--prefix", "web", "run", "dev", "--", "--port", str(web_port), "--strictPort"],
                    cwd=ROOT,
                    env={**env, "TALYX_DEV_BACKEND": f"http://127.0.0.1:{port}"},
                    stdout=vlog,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                )
            _wait_until(lambda: _listening(web_port), 90, f"Vite on {web_port}")

        ui_url = f"http://127.0.0.1:{web_port}/" if browser_pilots else f"http://127.0.0.1:{port}/"
        with host_log.open("wb") as hlog:
            host = subprocess.Popen(
                [
                    sys.executable, "-B", "-m", "scripts.dev_host",
                    "--data-dir", str(data_dir),
                    "--port", str(port),
                    "--ui-url", ui_url,
                    "--workspace", bootstrap_ws,
                ],
                cwd=ROOT,
                env=env,
                stdout=hlog,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
        _wait_until(lambda: _listening(port), 120, f"Host on {port}")
        asyncio.run(_wait_modules_ready(port, bootstrap_ws))
        t_boot = time.perf_counter()

        report = {
            "ok": True,
            "pilots": {},
            "diagnostics": {"frameDiagnostics": [], "pageErrors": [], "consoleErrors": [], "httpErrors": []},
        }
        if browser_pilots:
            opts = {
                "base": f"http://127.0.0.1:{web_port}",
                "pilots": browser_pilots,
            }
            proc_node = subprocess.run(
                ["node", str(BROWSER_SCRIPT), json.dumps(opts)],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=360,
                check=False,
            )
            parsed = None
            node_logs: list[str] = []
            for line in proc_node.stdout.splitlines():
                if line.startswith("@ "):
                    parsed = json.loads(line[2:])
                elif line.strip():
                    node_logs.append(line)
            if proc_node.stderr.strip():
                node_logs.append("STDERR: " + proc_node.stderr.strip())
            if not parsed or not parsed.get("ok"):
                host_tail = host_log.read_text(encoding="utf-8", errors="replace").splitlines()[-30:] if host_log.exists() else []
                return {
                    "ok": False,
                    "error": (parsed or {}).get("error") or f"browser exited {proc_node.returncode}",
                    "report": parsed,
                    "nodeLogs": node_logs[-20:],
                    "hostTail": host_tail,
                    "timings": {
                        "seedSec": round(t_seed - t0, 2),
                        "bootSec": round(t_boot - t_seed, 2),
                        "browserSec": round(time.perf_counter() - t_boot, 2),
                        "totalSec": round(time.perf_counter() - t0, 2),
                    },
                }
            report = parsed
        t_browser = time.perf_counter()

        backend_results: dict[str, object] = {}
        for bp in backend_pilots:
            if bp == "contract_probes":
                backend_results[bp] = asyncio.run(run_contract_probes(port, bootstrap_ws))
            elif bp == "catalog_sweep":
                backend_results[bp] = asyncio.run(run_catalog_sweep(port, bootstrap_ws, expected))
        t_end = time.perf_counter()
        return {
            "ok": True,
            "pilots": {**report["pilots"], **backend_results},
            "diagnostics": report["diagnostics"],
            "timings": {
                "seedSec": round(t_seed - t0, 2),
                "bootSec": round(t_boot - t_seed, 2),
                "browserSec": round(t_browser - t_boot, 2),
                "backendSec": round(t_end - t_browser, 2),
                "totalSec": round(t_end - t0, 2),
            },
        }
    finally:
        if host is not None:
            proc.kill_tree(host.pid)
            with contextlib.suppress(OSError):
                host.wait(timeout=15)
        if vite is not None:
            proc.kill_tree(vite.pid)
            with contextlib.suppress(OSError):
                vite.wait(timeout=15)
        for _ in range(20):
            strays = [
                pid for pid in proc.processes()
                if pid != os.getpid() and (proc.environment(pid) or {}).get("TALYX_ACCEPTANCE_RUN") == token
            ]
            if not strays:
                break
            for pid in strays:
                proc.kill_tree(pid)
            time.sleep(0.2)
        for lp in (vite_log, host_log):
            with contextlib.suppress(OSError):
                lp.unlink()
        if not keep:
            _rmtree_retry(data_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--pilots",
        default=",".join(ALL_PILOTS),
        help="Comma-separated probe names, or 'all' (default: declared_panels,contract_probes,catalog_sweep).",
    )
    parser.add_argument("--runs", type=int, default=1, help="Number of consecutive full runs (for stability check).")
    parser.add_argument("--port", type=int, default=8171, help="Dedicated backend port.")
    parser.add_argument("--web-port", type=int, default=5187, help="Dedicated Vite port.")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=ROOT / "output" / "trial" / "acceptance-pilot",
        help="Disposable trial data directory.",
    )
    parser.add_argument("--keep", action="store_true", help="Keep trial data directory after run.")
    args = parser.parse_args(argv)

    if args.pilots.strip().lower() == "all":
        pilots = list(ALL_PILOTS)
    else:
        pilots = [name.strip() for name in args.pilots.split(",") if name.strip()]
    unknown = [name for name in pilots if name not in ALL_PILOTS]
    if unknown:
        raise SystemExit(f"Unknown probe(s): {unknown}. Available: {list(ALL_PILOTS)}")

    results = []
    for run_idx in range(1, args.runs + 1):
        res = run_once(
            pilots,
            port=args.port,
            web_port=args.web_port,
            data_dir=args.data_dir,
            keep=args.keep and run_idx == args.runs,
        )
        results.append(res)
        print(f"RUN {run_idx}/{args.runs}: {'PASS' if res['ok'] else 'FAIL'}", json.dumps(res, ensure_ascii=False))
        if not res["ok"]:
            return 1

    totals = [r["timings"]["totalSec"] for r in results]
    browsers = [r["timings"]["browserSec"] for r in results]
    print(
        f"ACCEPTANCE PASS ({len(results)}/{args.runs} runs, probes={pilots}): "
        f"total={totals}s browser={browsers}s"
    )
    return 0
