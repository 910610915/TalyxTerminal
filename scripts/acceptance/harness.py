"""Shared disposable real-app acceptance harness (1 Host + 1 Vite + 1 Chromium per run).

Seeds deterministic offline fixtures (zero external network calls), establishes baseline
preserved state via real Host MCP endpoints, executes browser probes, and verifies
non-destructive preservation after browser checks complete.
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
BROWSER_PILOTS = ("ui_indicator", "stale_race", "save_preserve", "declared_panels")
BACKEND_PILOTS = ("contract_probes", "catalog_sweep")
PHASE1_PILOTS = ("ui_indicator", "stale_race", "save_preserve")
ALL_PILOTS = BROWSER_PILOTS + BACKEND_PILOTS

BASELINE_WORKSPACE_NAME = "Baseline Keep"
BASELINE_UP_COLOR = "red-up"
BASELINE_STOCK = "AAPL"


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


def _write_pilot_indicators(indicators_dir: Path) -> None:
    """Write deterministic user indicators into Chart's real user indicators directory."""
    indicators_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        '"""@pyne"""',
        "from pynecore.lib import close, color, input, plot, script, ta",
        "",
        '@script.indicator("Pilot 20 Params", shorttitle="P20", overlay=True)',
        "def main(",
        '    p1: int = input.int(5, "Length 1", minval=1, maxval=500),',
    ]
    for i in range(2, 21):
        lines.append(f'    p{i}: int = input.int({i}, "Param {i}", minval=1, maxval=500),')
    lines += [
        "):",
        "    avg = ta.sma(close, p1)",
        '    plot(avg, "P20", color=color.rgb(41, 98, 255))',
        "",
    ]
    (indicators_dir / "pilot_20_params.py").write_text("\n".join(lines), encoding="utf-8")

    broken_src = '''"""@pyne"""
from pynecore.lib import script

@script.indicator("Pilot Broken", shorttitle="PBRK", overlay=False)
def main(
    broken_syntax =
'''
    (indicators_dir / "pilot_broken.py").write_text(broken_src, encoding="utf-8")


async def _seed_offline_fixtures(data_dir: Path) -> dict[str, object]:
    """Seed deterministic local bars and indicators; return exact expected values."""
    market_root = data_dir / "modules" / "market"
    market_user = data_dir / "module-files" / "market"
    market = Market(None, market_root, user_dir=market_user)
    try:
        # Seed default watchlist / default chart OKX pairs locally so fresh panels never depend on live network.
        okx_defaults = [
            ("BTC/USDT", "BTC-USDT", "BTC", 91500.0, 91),
            ("ETH/USDT", "ETH-USDT", "ETH", 3150.0, 92),
            ("SOL/USDT", "SOL-USDT", "SOL", 195.0, 93),
        ]
        for sym, vsym, base_ccy, px, seed in okx_defaults:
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
        btc_last_close = float(btc_1d["close"][-1])
        btc_sma5 = float(np.mean(btc_1d["close"][-5:]))

        cn_benchmarks = [
            ("000001.SH", "上证指数", 3385.0),
            ("399001.SZ", "深证成指", 10720.0),
            ("000300.SH", "沪深300", 3980.0),
        ]
        for idx, (code, name, px) in enumerate(cn_benchmarks):
            iid = market.identity.upsert_listings(
                "CN", [{"code": code, "name": name, "assetClass": "index", "currency": "CNY", "active": True}], source="baostock"
            )[0]
            cols = _make_daily_bars(60, px, seed=50 + idx)
            market.store.write(
                SeriesKey(iid, "ohlcv", "last", "regular", "1d"),
                cols,
                fetched=[(int(cols["time"][0]) - DAY_NS, int(cols["close_time"][-1]) + DAY_NS)],
                none=[(0, int(cols["time"][0]) - DAY_NS)],
                source="baostock",
            )

        cn_stocks = [
            ("600519.SH", "贵州茅台", 1560.0, "酿酒行业"),
            ("000858.SZ", "五粮液", 142.0, "酿酒行业"),
            ("600036.SH", "招商银行", 38.5, "银行"),
            ("300750.SZ", "宁德时代", 215.0, "电池"),
        ]
        for idx, (code, name, px, ind) in enumerate(cn_stocks):
            iid = market.identity.upsert_listings(
                "CN", [{"code": code, "name": name, "industry": ind, "currency": "CNY", "active": True}], source="baostock"
            )[0]
            cols = _make_daily_bars(60, px, seed=100 + idx)
            market.store.write(
                SeriesKey(iid, "ohlcv", "last", "regular", "1d"),
                cols,
                fetched=[(int(cols["time"][0]) - DAY_NS, int(cols["close_time"][-1]) + DAY_NS)],
                none=[(0, int(cols["time"][0]) - DAY_NS)],
                source="baostock",
            )

        hk_stocks = [
            ("00700.HK", "Tencent Holdings", 412.0),
            ("09988.HK", "Alibaba Group", 88.5),
            ("03690.HK", "Meituan", 172.0),
        ]
        for idx, (code, name, px) in enumerate(hk_stocks):
            iid = market.identity.upsert_listings(
                "HK", [{"code": code, "name": name, "currency": "HKD", "active": True}], source="yahoo"
            )[0]
            cols = _make_daily_bars(60, px, seed=300 + idx)
            market.store.write(
                SeriesKey(iid, "ohlcv", "last", "regular", "1d"),
                cols,
                fetched=[(int(cols["time"][0]) - DAY_NS, int(cols["close_time"][-1]) + DAY_NS)],
                none=[(0, int(cols["time"][0]) - DAY_NS)],
                source="yahoo",
            )

        us_id = market.identity.upsert_listings(
            "US", [{"code": BASELINE_STOCK, "name": "Apple Inc.", "currency": "USD", "active": True}], source="yahoo"
        )[0]
        aapl_1d = _make_daily_bars(60, 232.0, seed=201)
        market.store.write(
            SeriesKey(us_id, "ohlcv", "last", "regular", "1d"),
            aapl_1d,
            fetched=[(int(aapl_1d["time"][0]) - 2 * DAY_NS, int(aapl_1d["close_time"][-1]) + 2 * DAY_NS)],
            none=[(0, int(aapl_1d["time"][0]) - 2 * DAY_NS)],
            source="yahoo",
        )
        aapl_start = (datetime.fromtimestamp(int(aapl_1d["time"][0]) / NS, UTC) - timedelta(days=1)).strftime("%Y-%m-%d")
        aapl_end = (datetime.fromtimestamp(int(aapl_1d["time"][-1]) / NS, UTC) + timedelta(days=1)).strftime("%Y-%m-%d")

        us_extras = [
            ("NVDA", "NVIDIA Corp.", 138.0, 202),
            ("MSFT", "Microsoft Corp.", 425.0, 203),
            ("TSLA", "Tesla Inc.", 355.0, 204),
            ("AMZN", "Amazon.com Inc.", 210.0, 205),
        ]
        for code, name, px, seed in us_extras:
            eid = market.identity.upsert_listings(
                "US", [{"code": code, "name": name, "currency": "USD", "active": True}], source="yahoo"
            )[0]
            ebars = _make_daily_bars(60, px, seed=seed)
            market.store.write(
                SeriesKey(eid, "ohlcv", "last", "regular", "1d"),
                ebars,
                fetched=[(int(ebars["time"][0]) - 2 * DAY_NS, int(ebars["close_time"][-1]) + 2 * DAY_NS)],
                none=[(0, int(ebars["time"][0]) - 2 * DAY_NS)],
                source="yahoo",
            )
        market.identity.catalog_state("US", "listings", "ready")
        market.identity.catalog_state("CN", "listings", "ready")
        market.identity.catalog_state("HK", "listings", "ready")

        market.merged.ensure_synced()
    finally:
        await market.close()

    _write_pilot_indicators(data_dir / "module-files" / "chart" / "indicators")
    return {
        "btcInstrumentId": btc_id,
        "btcLastClose": btc_last_close,
        "btcSma5": round(btc_sma5, 2),
        "aaplStart": aapl_start,
        "aaplEnd": aapl_end,
        "aaplRows": 60,
        "aaplLastClose": float(aapl_1d["close"][-1]),
    }


async def _seed_baseline_via_mcp(port: int, workspace_id: str) -> dict[str, str]:
    """Create baseline saved workspace and global setting through the live Host MCP endpoint."""
    url = f"http://127.0.0.1:{port}/mcp/workspaces/{workspace_id}"
    session = Session(url, lambda _line: None)
    await session.connect()
    try:
        async def call(tool: str, args: dict | None = None):
            return (await session.call(tool, args or {}))[0]

        for _ in range(90):
            modules_list = await call("platform_modules_list")
            states = {m["id"]: m["state"] for m in modules_list if m.get("enabled", True)}
            if states and all(state == "ready" for state in states.values()):
                break
            await asyncio.sleep(0.5)
        else:
            raise RuntimeError(f"Enabled modules did not all reach ready: {states}")

        await call(
            "platform_settings_write",
            {"module": "platform", "workspaceId": workspace_id, "values": {"upColor": BASELINE_UP_COLOR}},
        )
        panel_id = "baseline-market-panel"
        layout = {
            "grid": {
                "root": {"type": "branch", "data": [{"type": "leaf", "data": {
                    "id": "g1", "views": [panel_id], "activeView": panel_id}}]},
                "width": 1200, "height": 800, "orientation": "HORIZONTAL",
            },
            "panels": {panel_id: {"id": panel_id, "contentComponent": "module", "title": "Market"}},
            "activeGroup": "g1",
        }
        saved = await call(
            "platform_workspace_save",
            {
                "name": BASELINE_WORKSPACE_NAME,
                "workspace": {
                    "version": 6,
                    "panels": [{"id": panel_id, "kind": "module:market", "state": {"panelType": "market.main", "state": {}}}],
                    "layout": layout,
                    "activePanelId": panel_id,
                },
            },
        )
        return {"snapshotId": saved["snapshotId"], "revision": str(saved.get("revision", ""))}
    finally:
        await session.close()


async def _verify_baseline_preserved(port: int, workspace_id: str, baseline: dict[str, str], expected: dict[str, object]) -> dict:
    """Verify baseline workspace, global setting, and seeded Market data survived browser acceptance intact."""
    url = f"http://127.0.0.1:{port}/mcp/workspaces/{workspace_id}"
    session = Session(url, lambda _line: None)
    await session.connect()
    try:
        async def call(tool: str, args: dict | None = None):
            return (await session.call(tool, args or {}))[0]

        loaded = await call("platform_workspace_load", {"snapshotId": baseline["snapshotId"]})
        if loaded.get("name") != BASELINE_WORKSPACE_NAME:
            raise RuntimeError(f"Baseline workspace name changed: {loaded!r}")
        panels = (loaded.get("workspace") or {}).get("panels") or []
        if not panels or panels[0].get("kind") != "module:market":
            raise RuntimeError(f"Baseline workspace panels corrupted: {panels!r}")

        setting = await call(
            "platform_settings_read",
            {"module": "platform", "workspaceId": workspace_id, "keys": ["upColor"]},
        )
        if BASELINE_UP_COLOR not in json.dumps(setting):
            raise RuntimeError(f"Baseline global upColor setting was altered: {setting!r}")

        prices = await call(
            "market_read_data",
            {
                "symbols": [BASELINE_STOCK],
                "timeframe": "1d",
                "adjustment": "raw",
                "start": expected["aaplStart"],
                "end": expected["aaplEnd"],
            },
        )
        rows = prices.get("rows") or []
        if len(rows) != expected["aaplRows"]:
            raise RuntimeError(f"Baseline {BASELINE_STOCK} rows altered: got {len(rows)}, expected {expected['aaplRows']}")
        col_names = [c["name"] if isinstance(c, dict) else str(c) for c in (prices.get("columns") or [])]
        close_idx = col_names.index("close")
        last_close = float(rows[-1][close_idx])
        if abs(last_close - float(expected["aaplLastClose"])) > 1e-6:
            raise RuntimeError(f"Baseline {BASELINE_STOCK} last close altered: got {last_close}, expected {expected['aaplLastClose']}")

        return {
            "baselineWorkspace": loaded["name"],
            "baselineSetting": BASELINE_UP_COLOR,
            "baselineMarketRows": len(rows),
            "baselineLastClose": last_close,
        }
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
    """Start one disposable Host + Vite pair, run selected pilots in Chromium, verify preservation, tear down."""
    t0 = time.perf_counter()
    TMP.mkdir(parents=True, exist_ok=True)
    data_dir = data_dir.resolve()
    _rmtree_retry(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)

    expected = asyncio.run(_seed_offline_fixtures(data_dir))
    gc.collect()
    t_seed = time.perf_counter()

    token = f"acc-{uuid.uuid4().hex[:8]}"
    bootstrap_ws = f"baseline-{uuid.uuid4().hex[:6]}"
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

    vite = None
    host = None
    vite_log = TMP / f"{token}-vite.log"
    host_log = TMP / f"{token}-host.log"
    try:
        if _listening(port):
            raise RuntimeError(f"Backend port {port} is already in use")
        if _listening(web_port):
            raise RuntimeError(f"Web port {web_port} is already in use")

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

        with host_log.open("wb") as hlog:
            host = subprocess.Popen(
                [
                    sys.executable, "-B", "-m", "scripts.dev_host",
                    "--data-dir", str(data_dir),
                    "--port", str(port),
                    "--ui-url", f"http://127.0.0.1:{web_port}/",
                    "--workspace", bootstrap_ws,
                ],
                cwd=ROOT,
                env=env,
                stdout=hlog,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
        _wait_until(lambda: _listening(port), 120, f"Host on {port}")
        baseline = asyncio.run(_seed_baseline_via_mcp(port, bootstrap_ws))
        t_boot = time.perf_counter()

        browser_pilots = [p for p in pilots if p in BROWSER_PILOTS]
        backend_pilots = [p for p in pilots if p in BACKEND_PILOTS]

        report = {"ok": True, "pilots": {}, "diagnostics": {"frameDiagnostics": [], "pageErrors": [], "consoleErrors": [], "httpErrors": []}}
        if browser_pilots:
            opts = {
                "base": f"http://127.0.0.1:{web_port}",
                "pilots": browser_pilots,
                "expected": expected,
                "baselineWorkspaceName": BASELINE_WORKSPACE_NAME,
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
        t_backend = time.perf_counter()

        preserved = asyncio.run(_verify_baseline_preserved(port, bootstrap_ws, baseline, expected))
        t_end = time.perf_counter()
        return {
            "ok": True,
            "pilots": {**report["pilots"], **backend_results},
            "diagnostics": report["diagnostics"],
            "preserved": preserved,
            "timings": {
                "seedSec": round(t_seed - t0, 2),
                "bootSec": round(t_boot - t_seed, 2),
                "browserSec": round(t_browser - t_boot, 2),
                "backendSec": round(t_backend - t_browser, 2),
                "preserveSec": round(t_end - t_backend, 2),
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
        help="Comma-separated probe names, or 'phase1'/'all' (default: all 6 probes).",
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

    if args.pilots.strip().lower() == "phase1":
        pilots = list(PHASE1_PILOTS)
    elif args.pilots.strip().lower() == "all":
        pilots = list(ALL_PILOTS)
    else:
        pilots = [name.strip() for name in args.pilots.split(",") if name.strip()]
    unknown = [name for name in pilots if name not in ALL_PILOTS]
    if unknown:
        raise SystemExit(f"Unknown pilot(s): {unknown}. Available: {list(ALL_PILOTS)}")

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
        f"ACCEPTANCE PASS ({len(results)}/{args.runs} runs, pilots={pilots}): "
        f"total={totals}s browser={browsers}s"
    )
    return 0
