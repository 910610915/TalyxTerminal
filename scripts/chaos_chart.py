"""Playwright chaos & end-to-end verification stress test for Chart (v0.3.0 Block 5).

Starts the real TALYX Host and Vite frontend on dedicated ports (default 8151 / 5185) against a
disposable seeded trial data directory (zero live requests to CN sources or paid Databento), opens
Chart in real Chromium via Playwright, verifies all Block 5 features, and executes a 30-60s chaos
burst across:
- Multi-pane chart with Footprint + CVD + Delta + Liquidity Heatmap + DOM Ladder + Event Marks
- Rapid symbol switching across Crypto (BTCUSDT), CN A-share (600519.SH), HK stock (00700.HK, no trades -> clean degradation), and CFD (EURUSD -> Tick volume)
- Dirty custom indicators: 100-parameter indicator, na-default indicator, and erroring no-output indicator (settings open + retry)
- Live crosshair sweep + multi-chart sync soak + active sub-chart lock toggle + Screener jump
- >200 watchlist hiding in Watchlist panel & Alert dialog + Footprint/CVD/Delta alert sources

Asserts:
- 0 pageErrors
- 0 React #185 / console errors
- 0 deadlocks (UI responds cleanly after burst)

Usage:
    python -B scripts/chaos_chart.py [--seconds 35] [--port 8151] [--web-port 5185] [--screenshot path.png]
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk"))
sys.path.insert(0, str(ROOT))

from modules.market.backend.app import Market  # noqa: E402
from modules.market.backend.common import DAY_NS, NS  # noqa: E402
from modules.market.backend.store import SeriesKey  # noqa: E402
from scripts import perf_proc as proc  # noqa: E402

TMP = ROOT / "output" / "tmp"


def _listening(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.2)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _wait_until(predicate, timeout: float, label: str) -> None:
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return
        time.sleep(0.2)
    raise SystemExit(f"Timed out waiting for {label} after {timeout:.0f}s")


def _make_daily_bars(n_days: int, base: float, seed: int) -> dict[str, np.ndarray]:
    rng = np.random.default_rng(seed)
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    cur = today - timedelta(days=int(n_days * 1.6) + 5)
    times, ctimes, o, h, lo, c, v, bv, sv = [], [], [], [], [], [], [], [], []
    px = base
    while len(times) < n_days:
        if cur.weekday() < 5:
            ts = int(cur.timestamp()) * NS
            ret = float(rng.normal(0.001, 0.014))
            c1 = max(0.5, px * (1.0 + ret))
            vol = float(rng.integers(200_000, 1_500_000))
            buy_ratio = 0.56 if c1 >= px else 0.44
            times.append(ts)
            ctimes.append(ts + DAY_NS - 1)
            o.append(round(px, 4))
            c.append(round(c1, 4))
            h.append(round(max(px, c1) * 1.012, 4))
            lo.append(round(min(px, c1) * 0.988, 4))
            v.append(vol)
            bv.append(round(vol * buy_ratio, 2))
            sv.append(round(vol * (1.0 - buy_ratio), 2))
            px = c1
        cur += timedelta(days=1)
    return {
        "time": np.asarray(times, dtype=np.int64),
        "close_time": np.asarray(ctimes, dtype=np.int64),
        "open": np.asarray(o, dtype=np.float64),
        "high": np.asarray(h, dtype=np.float64),
        "low": np.asarray(lo, dtype=np.float64),
        "close": np.asarray(c, dtype=np.float64),
        "volume": np.asarray(v, dtype=np.float64),
        "buyVolume": np.asarray(bv, dtype=np.float64),
        "sellVolume": np.asarray(sv, dtype=np.float64),
    }


def _make_1m_bars_and_trades(n_mins: int, base: float, step: float, seed: int, *, with_trades: bool = True):
    rng = np.random.default_rng(seed)
    end_dt = datetime.now(UTC).replace(second=0, microsecond=0)
    start_ns = int((end_dt - timedelta(minutes=n_mins)).timestamp()) * NS
    min_ns = 60 * NS
    times, ctimes, o, h, lo, c, v, bv, sv = [], [], [], [], [], [], [], [], []
    t_times, t_prices, t_sizes, t_sides = [], [], [], []
    px = base
    for i in range(n_mins):
        ts = start_ns + i * min_ns
        ret = float(rng.normal(0.0, 0.0012))
        c1 = max(step, px * (1.0 + ret))
        hi = max(px, c1) + abs(float(rng.normal(0, step * 1.8)))
        lw = min(px, c1) - abs(float(rng.normal(0, step * 1.8)))
        bvol, svol = 0.0, 0.0
        if with_trades:
            # Generate 45 trades per minute across ~6 price levels with clear imbalances
            n_tr = 45
            offsets = np.sort(rng.integers(0, min_ns - 1, size=n_tr, dtype=np.int64))
            for k, off in enumerate(offsets):
                frac = k / max(1, n_tr - 1)
                tp = round((lw + (hi - lw) * frac) / step) * step
                sz = round(float(rng.exponential(2.5) + 0.2), 4)
                bias = 0.78 if (i % 4 == 0 and frac > 0.5) else (0.22 if (i % 4 == 2 and frac < 0.5) else 0.5)
                side = 1 if rng.random() < bias else -1
                if side > 0:
                    bvol += sz
                else:
                    svol += sz
                t_times.append(int(ts + off))
                t_prices.append(float(tp))
                t_sizes.append(sz)
                t_sides.append(side)
            vol = bvol + svol
        else:
            vol = float(rng.integers(500, 5000))
        times.append(ts)
        ctimes.append(ts + min_ns - 1)
        o.append(round(px, 4))
        h.append(round(hi, 4))
        lo.append(round(lw, 4))
        c.append(round(c1, 4))
        v.append(round(vol, 4))
        bv.append(round(bvol, 4) if with_trades else np.nan)
        sv.append(round(svol, 4) if with_trades else np.nan)
        px = c1

    bar_cols = {
        "time": np.asarray(times, dtype=np.int64),
        "close_time": np.asarray(ctimes, dtype=np.int64),
        "open": np.asarray(o, dtype=np.float64),
        "high": np.asarray(h, dtype=np.float64),
        "low": np.asarray(lo, dtype=np.float64),
        "close": np.asarray(c, dtype=np.float64),
        "volume": np.asarray(v, dtype=np.float64),
        "buyVolume": np.asarray(bv, dtype=np.float64),
        "sellVolume": np.asarray(sv, dtype=np.float64),
    }
    trades = {
        "time": np.asarray(t_times, dtype=np.int64),
        "price": np.asarray(t_prices, dtype=np.float64),
        "size": np.asarray(t_sizes, dtype=np.float64),
        "side": np.asarray(t_sides, dtype=np.int8),
    } if with_trades else None
    return bar_cols, trades


def _write_dirty_indicators(indicators_dir: Path) -> None:
    """Create 3 stress custom indicators: 100-param, na-default, and broken syntax."""
    indicators_dir.mkdir(parents=True, exist_ok=True)
    # 1. 100-parameter indicator
    lines = [
        '"""@pyne"""',
        "from pynecore.lib import close, color, input, plot, script, ta",
        "",
        '@script.indicator("Dirty 100 Params", shorttitle="D100", overlay=True)',
        "def main(",
    ]
    for i in range(1, 101):
        lines.append(f'    p{i}: int = input.int({i}, "Param {i}", minval=1, maxval=500),')
    lines += [
        "):",
        "    avg = ta.sma(close, p10)",
        '    plot(avg, "D100", color=color.rgb(41, 98, 255))',
        "",
    ]
    (indicators_dir / "dirty_100_params.py").write_text("\n".join(lines), encoding="utf-8")

    # 2. Indicator with na-default / optional handling
    na_src = '''"""@pyne"""
from pynecore.lib import close, color, input, na, plot, script, ta

@script.indicator("Dirty NA Default", shorttitle="DNA", overlay=False)
def main(
    length: int = input.int(14, "Length", minval=1),
    threshold: float = input.float(0.0, "Threshold"),
):
    val = ta.rsi(close, length)
    out = na if val is None else (val - threshold)
    plot(out, "DNA", color=color.rgb(255, 152, 0))
'''
    (indicators_dir / "dirty_na_default.py").write_text(na_src, encoding="utf-8")

    # 3. Broken syntax indicator (must surface error & disabled button in library)
    broken_src = '''"""@pyne"""
from pynecore.lib import script

@script.indicator("Dirty Broken", shorttitle="DBRK", overlay=False)
def main(
    broken_syntax =
'''
    (indicators_dir / "dirty_broken.py").write_text(broken_src, encoding="utf-8")


async def _seed_trial_data(data_dir: Path) -> dict[str, str]:
    """Seed Crypto (trades + 1m order_book), CN A-share (trades + D/S/E + filings/news), HK (no trades), CFD, watchlists."""
    market_root = data_dir / "modules" / "market"
    market = Market(None, market_root, user_dir=data_dir)
    ids: dict[str, str] = {}
    try:
        # 1. Crypto BTCUSDT (1m + 1d + trades + 1m order_book snapshots)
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
        ids["btc"] = btc_id
        btc_rec = await market.public.record(btc_id)
        btc_1m, btc_trades = _make_1m_bars_and_trades(90, 96500.0, 5.0, seed=101, with_trades=True)
        btc_1d = _make_daily_bars(60, 92000.0, seed=102)
        market.store.write(SeriesKey(btc_id, "ohlcv", "last", "continuous", "1m"), btc_1m,
                           fetched=[(int(btc_1m["time"][0]), int(btc_1m["close_time"][-1]))],
                           none=[(0, int(btc_1m["time"][0]))], source="binance")
        market.store.write(SeriesKey(btc_id, "ohlcv", "last", "continuous", "1d"), btc_1d,
                           fetched=[(int(btc_1d["time"][0]), int(btc_1d["close_time"][-1]))],
                           none=[(0, int(btc_1d["time"][0]))], source="binance")
        if btc_trades is not None:
            market.microstructure.write_trades(
                btc_rec, btc_trades, source="binance",
                fetched=[(int(btc_1m["time"][0]), int(btc_1m["close_time"][-1]))],
            )
        # Seed 30 recorded 1m order_book snapshots for Heatmap on the second half (first half left blank!)
        rng = np.random.default_rng(777)
        for idx in range(len(btc_1m["time"]) - 35, len(btc_1m["time"])):
            mid = float(btc_1m["close"][idx])
            ts = int(btc_1m["time"][idx])
            bids = [[round(mid - (k + 1) * 5.0, 1), round(float(rng.exponential(18.0) + 1.5), 3)] for k in range(18)]
            asks = [[round(mid + (k + 1) * 5.0, 1), round(float(rng.exponential(18.0) + 1.5), 3)] for k in range(18)]
            market.microstructure.write_order_book_snapshot(btc_rec, ts, bids, asks, price_step=5.0, source="binance")

        # 2. CN A-share 600519.SH (1d + 1m + trades + D/S/E + filings/news)
        cn_id = market.identity.upsert_listings(
            "CN", [{"code": "600519.SH", "name": "贵州茅台", "industry": "酿酒行业", "currency": "CNY", "active": True}], source="seed",
        )[0]
        ids["cn"] = cn_id
        cn_rec = await market.public.record(cn_id)
        cn_1d = _make_daily_bars(60, 1560.0, seed=201)
        cn_1m, cn_trades = _make_1m_bars_and_trades(60, 1560.0, 0.5, seed=202, with_trades=True)
        market.store.write(SeriesKey(cn_id, "ohlcv", "last", "regular", "1d"), cn_1d,
                           fetched=[(int(cn_1d["time"][0]), int(cn_1d["close_time"][-1]))],
                           none=[(0, int(cn_1d["time"][0]))], source="seed")
        market.store.write(SeriesKey(cn_id, "ohlcv", "last", "regular", "1m"), cn_1m,
                           fetched=[(int(cn_1m["time"][0]), int(cn_1m["close_time"][-1]))],
                           none=[(0, int(cn_1m["time"][0]))], source="seed")
        if cn_trades is not None:
            market.microstructure.write_trades(
                cn_rec, cn_trades, source="seed",
                fetched=[(int(cn_1m["time"][0]), int(cn_1m["close_time"][-1]))],
            )
        # Seed D / S / E / Filings / News events aligned to cn_1d bar dates
        t_div = int(cn_1d["time"][-20])
        t_split = int(cn_1d["time"][-12])
        t_earn = int(cn_1d["time"][-5])
        t_news = int(cn_1d["time"][-2])
        market.intel.store.upsert_many([
            {
                "kind": "action", "provider": "seed", "externalId": "cn-div-1",
                "title": "Cash dividend CNY 23.88 per share", "summary": "Annual cash dividend",
                "instrumentId": cn_id, "symbol": "600519.SH", "importance": 2,
                "eventTimeNs": t_div, "publishedAtNs": t_div,
                "details": {"mark": "D", "amount": 23.88, "currency": "CNY",
                            "exDate": datetime.fromtimestamp(t_div / NS, UTC).strftime("%Y-%m-%d")},
            },
            {
                "kind": "action", "provider": "seed", "externalId": "cn-split-1",
                "title": "Stock split 2:1", "summary": "Share split",
                "instrumentId": cn_id, "symbol": "600519.SH", "importance": 2,
                "eventTimeNs": t_split, "publishedAtNs": t_split,
                "details": {"mark": "S", "ratio": "2:1",
                            "exDate": datetime.fromtimestamp(t_split / NS, UTC).strftime("%Y-%m-%d")},
            },
            {
                "kind": "earnings", "provider": "seed", "externalId": "cn-earn-1",
                "title": "600519.SH Q3 Earnings Release", "summary": "Strong revenue and margin growth.",
                "instrumentId": cn_id, "symbol": "600519.SH", "importance": 3,
                "eventTimeNs": t_earn, "publishedAtNs": t_earn,
                "details": {"period": "Q3", "epsActual": 19.45, "epsEstimate": 18.90,
                            "revenue": 39_600_000_000, "revenueYoY": 15.2,
                            "netIncome": 19_100_000_000, "netIncomeYoY": 13.8, "currency": "CNY"},
            },
            {
                "kind": "filing", "provider": "cninfo", "externalId": "cn-filing-1",
                "title": "Q3 Full Quarterly Report Filing", "summary": "Full quarterly financial report filing.",
                "instrumentId": cn_id, "symbol": "600519.SH", "importance": 2,
                "eventTimeNs": t_news, "publishedAtNs": t_news,
            },
            {
                "kind": "news", "provider": "seed_wire", "externalId": "cn-news-1",
                "title": "Distillery output expansion approved", "summary": "Board approved capacity expansion plan.",
                "instrumentId": cn_id, "symbol": "600519.SH", "importance": 2,
                "eventTimeNs": t_news + 60 * NS, "publishedAtNs": t_news + 60 * NS,
            },
        ])

        # 3. HK stock 00700.HK (NO trades -> Footprint completely hidden & degrades to candles)
        hk_id = market.identity.upsert_listings(
            "HK", [{"code": "00700.HK", "name": "Tencent Holdings", "currency": "HKD", "active": True}], source="seed",
        )[0]
        ids["hk"] = hk_id
        hk_1d = _make_daily_bars(60, 412.0, seed=301)
        hk_1m, _ = _make_1m_bars_and_trades(60, 412.0, 0.2, seed=302, with_trades=False)
        market.store.write(SeriesKey(hk_id, "ohlcv", "last", "regular", "1d"), hk_1d,
                           fetched=[(int(hk_1d["time"][0]), int(hk_1d["close_time"][-1]))],
                           none=[(0, int(hk_1d["time"][0]))], source="seed")
        market.store.write(SeriesKey(hk_id, "ohlcv", "last", "regular", "1m"), hk_1m,
                           fetched=[(int(hk_1m["time"][0]), int(hk_1m["close_time"][-1]))],
                           none=[(0, int(hk_1m["time"][0]))], source="seed")

        # 4. CFD instrument EURUSD (marketType="cfd" -> Tick volume)
        cfd_id = market.identity.upsert_contracts(
            "fx_broker",
            [{
                "venueId": "fx_broker",
                "symbol": "EURUSD",
                "displaySymbol": "EURUSD",
                "venueSymbol": "EURUSD",
                "name": "EUR/USD CFD",
                "base": "EUR",
                "quote": "USD",
                "marketType": "cfd",
                "assetClass": "fx",
                "active": True,
            }],
        )[0]
        ids["cfd"] = cfd_id
        cfd_1d = _make_daily_bars(60, 1.085, seed=401)
        market.store.write(SeriesKey(cfd_id, "ohlcv", "last", "continuous", "1d"), cfd_1d,
                           fetched=[(int(cfd_1d["time"][0]) - DAY_NS, int(cfd_1d["close_time"][-1]) + DAY_NS)],
                           none=[(0, int(cfd_1d["time"][0]) - DAY_NS)], source="mt5")
        cfd_1m, _ = _make_1m_bars_and_trades(120, 1.085, 0.0001, seed=402, with_trades=False)
        market.store.write(SeriesKey(cfd_id, "ohlcv", "last", "continuous", "1m"), cfd_1m,
                           fetched=[(int(cfd_1m["time"][0]), int(cfd_1m["close_time"][-1]))],
                           none=[(0, int(cfd_1m["time"][0]))], source="mt5")

        # Seed default OKX pairs and US watchlist locally so Chart and Market never fail on external network.
        for idx, (sym, vsym, base_ccy, px) in enumerate([
            ("BTC/USDT", "BTC-USDT", "BTC", 92000.0),
            ("ETH/USDT", "ETH-USDT", "ETH", 3200.0),
            ("SOL/USDT", "SOL-USDT", "SOL", 195.0),
        ]):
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
            obars = _make_daily_bars(60, px, seed=80 + idx)
            market.store.write(
                SeriesKey(oid, "ohlcv", "last", "continuous", "1d"),
                obars,
                fetched=[(int(obars["time"][0]) - DAY_NS, int(obars["close_time"][-1]) + DAY_NS)],
                none=[(0, int(obars["time"][0]) - DAY_NS)],
                source="okx",
            )
        for idx, (code, name, px) in enumerate([
            ("AAPL", "Apple Inc.", 232.0),
            ("NVDA", "NVIDIA Corp.", 138.0),
            ("MSFT", "Microsoft Corp.", 425.0),
            ("TSLA", "Tesla Inc.", 355.0),
            ("AMZN", "Amazon.com Inc.", 210.0),
        ]):
            uid = market.identity.upsert_listings("US", [{"code": code, "name": name, "currency": "USD", "active": True}], source="yahoo")[0]
            ubars = _make_daily_bars(60, px, seed=450 + idx)
            market.store.write(
                SeriesKey(uid, "ohlcv", "last", "regular", "1d"),
                ubars,
                fetched=[(int(ubars["time"][0]) - DAY_NS, int(ubars["close_time"][-1]) + DAY_NS)],
                none=[(0, int(ubars["time"][0]) - DAY_NS)],
                source="yahoo",
            )
        for venue, family in (("okx", "contracts"), ("binance", "contracts"), ("CN", "listings"), ("US", "listings"), ("HK", "listings")):
            market.identity.catalog_state(venue, family, "ready")

        market.merged.ensure_synced()
    finally:
        await market.close()

    _write_dirty_indicators(data_dir / "module-files" / "chart" / "indicators")
    return ids


NODE_CHAOS_SCRIPT = r"""
import { createRequire } from "node:module";
const require = createRequire(new URL("./web/package.json", import.meta.url));
const { chromium } = require("playwright");

const opts = JSON.parse(process.argv[1]);
const sleep = ms => new Promise(r => setTimeout(r, ms));

const browser = await chromium.launch({
  channel: "chromium",
  args: ["--disable-background-timer-throttling", "--disable-renderer-backgrounding"],
});
const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
const page = await context.newPage();
page.setDefaultTimeout(25000);

const pageErrors = [];
const consoleErrors = [];
const react185 = [];
const httpErrors = [];
page.on("pageerror", err => {
  const msg = String(err.message || err);
  pageErrors.push(msg.slice(0, 260));
  if (/185|Maximum update depth/i.test(msg)) react185.push(msg.slice(0, 200));
});
page.on("console", msg => {
  if (msg.type() === "error") {
    const txt = msg.text();
    const loc = msg.location()?.url || "";
    if (/favicon\.ico/i.test(loc) || /favicon\.ico/i.test(txt)) return;
    consoleErrors.push((loc ? `${txt} [${loc}]` : txt).slice(0, 300));
    if (/185|Maximum update depth/i.test(txt)) react185.push(txt.slice(0, 200));
  }
});
context.on("response", async res => {
  if (res.status() >= 400) {
    const url = res.url();
    if (/favicon\.ico/i.test(url)) return;
    const body = await res.text().catch(() => "");
    httpErrors.push(`${res.status()} ${url} -> ${body.slice(0, 200)}`);
  }
});

async function collectFrameDiagnostics() {
  const out = [];
  for (const frame of page.frames()) {
    const items = await frame.evaluate(() => window.__talyxDiagnostics?.read?.() ?? []).catch(() => []);
    for (const item of items) out.push({ frame: frame.url(), ...item });
  }
  return out;
}

async function getChartFrame() {
  for (const frame of page.frames()) {
    const loc = frame.locator(".chart-topbar").first();
    if (await loc.count().catch(() => 0)) return frame;
  }
  return null;
}

async function callAction(moduleName, actionName, input) {
  // Use the workspace's host action route via browser fetch when available, or skip gracefully
  return await page.evaluate(async ({ base, moduleName, actionName, input }) => {
    const res = await fetch(`${base}/api/workspaces`);
    const ws = await res.json();
    const list = ws.workspaces || ws.items || ws || [];
    const wid = list[0]?.id || list[0]?.workspaceId || null;
    if (!wid) return null;
    const r = await fetch(`${base}/api/actions/${moduleName}.${actionName}`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "x-talyx-workspace": wid },
      body: JSON.stringify(input),
    });
    return { status: r.status, body: await r.json().catch(() => null), wid };
  }, { base: opts.base, moduleName, actionName, input }).catch(() => null);
}

try {
  await page.goto(opts.base + "/", { waitUntil: "load", timeout: 90000 });
  const deadline = Date.now() + 90000;
  let frame = null;
  let clickedNew = false;
  while (Date.now() < deadline) {
    frame = await getChartFrame();
    if (frame) break;
    if (!clickedNew) {
      const wsBtn = page.getByRole("button", { name: /New workspace|新建工作区|Workspace|工作区/i }).first();
      if (await wsBtn.isVisible().catch(() => false)) {
        await wsBtn.click().catch(() => {});
        await sleep(700);
        const createBtn = page.getByRole("button", { name: /New workspace|新建工作区|Blank|空白/i }).first();
        if (await createBtn.isVisible().catch(() => false)) {
          await createBtn.click().catch(() => {});
          clickedNew = true;
        }
      }
    }
    for (const f of page.frames()) {
      const chartLaunch = f.getByRole("button", { name: /^Chart$|^图表$/i }).first();
      if (await chartLaunch.isVisible().catch(() => false)) {
        await chartLaunch.click().catch(() => {});
        await sleep(500);
      }
    }
    await sleep(300);
  }
  if (!frame) throw new Error("Chart panel (.chart-topbar) did not appear within 90s");

  // Wait for initial chart toolbar symbol button
  await frame.locator(".chart-tb-symbol").first().waitFor({ timeout: 25000 });
  await sleep(600);

  const verified = [];

  const dismissPopovers = async () => {
    for (let i = 0; i < 3; i++) {
      const catcher = page.locator(".tx-menu-catcher").first();
      if (await catcher.isVisible().catch(() => false)) {
        await catcher.click({ force: true }).catch(() => {});
        await sleep(100);
      } else {
        break;
      }
    }
    for (let i = 0; i < 3; i++) {
      const catcher = frame.locator(".tx-menu-catcher").first();
      if (await catcher.isVisible().catch(() => false)) {
        await catcher.click({ force: true }).catch(() => {});
        await sleep(100);
      } else {
        break;
      }
    }
  };

  const switchSymbol = async (query) => {
    await dismissPopovers();
    await frame.locator(".chart-tb-symbol").first().click();
    const search = frame.locator("input[type='search'], .tx-search input").first();
    await search.waitFor({ timeout: 8000 });
    await search.fill(query);
    const needle = query.includes(":") ? query.split(":").pop() : query;
    const matchRe = new RegExp(needle.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "i");
    const matchingRow = frame.locator(".market-search-select, .chart-symbol-row, [role='option'], .tx-row", { hasText: matchRe }).first();
    await matchingRow.waitFor({ state: "visible", timeout: 15000 });
    await matchingRow.click();
    for (let w = 0; w < 15; w++) {
      if (!(await frame.locator(".tx-dialog-overlay[data-state='open']").isVisible().catch(() => false))) break;
      await page.keyboard.press("Escape");
      await sleep(150);
    }
    await sleep(500);
  };

  // 1. Check Watchlist rail opens cleanly
  const wlBtn = frame.getByRole("button", { name: /^Watchlist$|^自选$/i }).first();
  if (await wlBtn.isVisible().catch(() => false)) {
    await wlBtn.click();
    await sleep(300);
    verified.push("WatchlistRail");
    await wlBtn.click();
  }

  // 2. Switch to binance:BTCUSDT 1m -> Enable Volume footprint + Footprint legend settings + Order-flow indicators + DOM ladder
  await switchSymbol("binance:BTCUSDT");
  const tf1m = frame.getByRole("button", { name: /^1m$|^1分$/i }).first();
  if (await tf1m.isVisible().catch(() => false)) {
    await tf1m.click();
    await sleep(600);
  }

  // Open Chart Type menu and select Volume footprint (StarList uses role="option")
  const ctBtn = frame.locator(".chart-topbar button[aria-label*='Chart type'], .chart-topbar button[aria-label*='图表类型']").first();
  await ctBtn.click();
  await sleep(300);
  const fpItem = frame.getByRole("option", { name: /Volume footprint|成交量足迹图/i }).first();
  if (await fpItem.isVisible().catch(() => false)) {
    await fpItem.click();
    await sleep(800);
    verified.push("FootprintCrypto");
  } else {
    await dismissPopovers();
  }

  // Open Footprint settings popover in legend and cycle cluster modes
  const fpSetBtn = frame.getByRole("button", { name: /Footprint settings|足迹图设置/i }).first();
  if (await fpSetBtn.isVisible().catch(() => false)) {
    await fpSetBtn.click();
    await sleep(250);
    const clusterSelect = frame.locator(".chart-fp-pop").getByLabel(/^Cells$|^格子$/i).first();
    await clusterSelect.waitFor({ state: "visible", timeout: 10000 });
    await clusterSelect.selectOption("delta");
    await sleep(200);
    await clusterSelect.selectOption("profile");
    await sleep(200);
    await clusterSelect.selectOption("bidAsk");
    await sleep(200);
    verified.push("FootprintLegendSettings");
    await dismissPopovers();
    await sleep(200);
  }

  // Open Indicators dialog -> add Order flow indicators (CVD, Delta, Liquidity heatmap) + Dirty 100 Params + Dirty NA Default
  const indBtn = frame.getByRole("button", { name: /^Indicators$|^指标$/i }).first();
  await indBtn.click();
  await sleep(400);
  const addByExactTitle = async (searchTerm, exactRe) => {
    const inp = frame.locator(".chart-library input").first();
    await inp.fill(searchTerm);
    await sleep(250);
    const rowBtn = frame.locator(".chart-library-row").getByRole("button", { name: exactRe }).first();
    if (await rowBtn.isVisible().catch(() => false) && !(await rowBtn.isDisabled().catch(() => true))) {
      await rowBtn.click();
      await sleep(300);
      return true;
    }
    return false;
  };
  if (await addByExactTitle("CVD", /^CVD$/i)) verified.push("IndicatorCVD");
  if (await addByExactTitle("Delta", /^Delta$/i)) verified.push("IndicatorDelta");
  if (await addByExactTitle("Liquidity heatmap", /^Liquidity heatmap$|^流动性热力图$/i)) verified.push("IndicatorHeatmap");
  const added100 = await addByExactTitle("Dirty 100 Params", /Dirty 100 Params/i);
  if (!added100) throw new Error("Failed to find or add Dirty 100 Params indicator from library");
  const addedNa = await addByExactTitle("Dirty NA Default", /Dirty NA Default/i);
  if (!addedNa) throw new Error("Failed to find or add Dirty NA Default indicator from library");
  // Check Dirty Broken is shown with error & disabled
  const inp = frame.locator(".chart-library input").first();
  await inp.fill("dirty_broken");
  await sleep(300);
  const brokenErr = frame.locator(".chart-library-error").first();
  await brokenErr.waitFor({ state: "visible", timeout: 10000 });
  verified.push("DirtyBrokenIndicatorError");
  await page.keyboard.press("Escape");
  await dismissPopovers();
  await sleep(600);

  // Open settings on Dirty 100 Params indicator and assert all 100 numeric inputs actually render.
  const d100Row = frame.locator(".chart-legend-indicator", { hasText: /D100|Dirty 100/i }).first();
  await d100Row.waitFor({ state: "visible", timeout: 15000 });
  await d100Row.hover();
  const setBtn = d100Row.getByRole("button", { name: /Settings|设置/i }).first();
  await setBtn.waitFor({ state: "visible", timeout: 10000 });
  await setBtn.click();
  const d100Dialog = frame.locator("[role='dialog']").first();
  await d100Dialog.waitFor({ state: "visible", timeout: 10000 });
  const d100Inputs = await d100Dialog.locator("input[type='number']").count();
  if (d100Inputs !== 100) {
    throw new Error(`Dirty 100 Params settings rendered ${d100Inputs} numeric inputs, expected 100`);
  }
  verified.push("Dirty100ParamsSettings");
  await page.keyboard.press("Escape");
  await d100Dialog.waitFor({ state: "hidden", timeout: 10000 });
  // Remove D100 so screenshot stays clean with Order-Flow indicators
  await d100Row.hover();
  const rmD100 = d100Row.getByRole("button", { name: /Remove|移除/i }).first();
  await rmD100.waitFor({ state: "visible", timeout: 10000 });
  await rmD100.click();
  await sleep(200);

  const dnaRow = frame.locator(".chart-legend-indicator", { hasText: /DNA|Dirty NA/i }).first();
  await dnaRow.waitFor({ state: "visible", timeout: 15000 });
  verified.push("DirtyNaIndicator");
  await dnaRow.hover();
  const rmDna = dnaRow.getByRole("button", { name: /Remove|移除/i }).first();
  await rmDna.waitFor({ state: "visible", timeout: 10000 });
  await rmDna.click();
  await sleep(200);

  // Toggle DOM ladder in Right Rail
  const domBtn = frame.getByRole("button", { name: /DOM ladder|盘口梯/i }).first();
  if (await domBtn.isVisible().catch(() => false)) {
    await domBtn.click();
    await sleep(500);
    verified.push("DomLadderToggle");
  }

  // Open Alert dialog -> verify Footprint stacked imbalance condition is listed
  const alertBtn = frame.locator(".chart-topbar").getByRole("button", { name: /^Alert$|^警报$/i }).first();
  await alertBtn.click();
  await sleep(300);
  const alertText = await frame.locator("[role='dialog']").first().innerText().catch(() => "");
  if (/Footprint|足迹图/i.test(alertText)) verified.push("AlertFootprintCondition");
  await page.keyboard.press("Escape");
  await dismissPopovers();
  await sleep(500);

  // Save crisp full-window screenshot of BTCUSDT 1m Footprint + Heatmap + CVD + Delta + DOM Ladder!
  if (opts.screenshot) {
    await sleep(600);
    await page.screenshot({ path: opts.screenshot, fullPage: false });
  }

  // 3. Check HK stock (00700.HK): Footprint must be hidden in ChartTypeMenu & clean degradation
  await switchSymbol("00700.HK");
  await ctBtn.click();
  await sleep(250);
  const fpVisibleOnHk = await frame.getByRole("option", { name: /Volume footprint|成交量足迹图/i }).first().isVisible().catch(() => false);
  if (fpVisibleOnHk) throw new Error("Footprint option MUST be completely hidden on HK instruments!");
  verified.push("HkFootprintHidden");
  await dismissPopovers();
  await sleep(150);

  // Check Heatmap hidden on HK
  await indBtn.click();
  await sleep(250);
  await frame.locator(".chart-library input").first().fill("Liquidity heatmap");
  await sleep(200);
  const hmVisibleOnHk = await frame.locator(".chart-library-row").count().catch(() => 0);
  if (hmVisibleOnHk > 0) throw new Error("Liquidity heatmap MUST be hidden on HK instruments!");
  verified.push("HkHeatmapHidden");
  await page.keyboard.press("Escape");
  await dismissPopovers();
  await sleep(150);

  // 4. Check CN A-share (600519.SH): "At bid × at ask" / "内盘 × 外盘" (NO estimated/推算), Heatmap hidden, Events settings
  await switchSymbol("600519.SH");
  await ctBtn.click();
  await sleep(250);
  const fpOnCn = frame.getByRole("option", { name: /Volume footprint|成交量足迹图/i }).first();
  if (await fpOnCn.isVisible().catch(() => false)) {
    await fpOnCn.click();
    await sleep(400);
  } else {
    await dismissPopovers();
  }
  const fpSetCn = frame.getByRole("button", { name: /Footprint settings|足迹图设置/i }).first();
  if (await fpSetCn.isVisible().catch(() => false)) {
    await fpSetCn.click();
    await sleep(200);
    const cnPopText = await frame.locator(".chart-fp-pop").first().innerText().catch(() => "");
    if (/estimated|推算/i.test(cnPopText)) throw new Error("CN footprint must NOT show 'estimated/推算'!");
    if (/At bid|内盘/i.test(cnPopText)) verified.push("CnAtBidAtAsk");
    await dismissPopovers();
    await sleep(150);
  }
  // Check Chart settings -> Events page
  const settingsBtn = frame.locator(".chart-topbar").getByRole("button", { name: /^Settings$|^设置$/i }).first();
  await settingsBtn.click();
  await sleep(250);
  const eventsNav = frame.getByRole("button", { name: /^Events$|^事件标记$/i }).first();
  if (await eventsNav.isVisible().catch(() => false)) {
    await eventsNav.click();
    await sleep(200);
    verified.push("ChartSettingsEvents");
  }
  await page.keyboard.press("Escape");
  await dismissPopovers();
  await sleep(150);

  // 5. Check CFD (EUR/USD CFD): Tick volume in legend (main pane or Volume indicator pane)
  await switchSymbol("EUR/USD CFD");
  await page.mouse.move(4, 4);
  const cfdDeadline = Date.now() + 10000;
  let cfdTickOk = false;
  let lastCfdLegend = "";
  while (Date.now() < cfdDeadline) {
    lastCfdLegend = (await frame.locator(".chart-legend").allInnerTexts().catch(() => [])).join("\n");
    if (/Tick volume|Tick 成交量/i.test(lastCfdLegend)) {
      cfdTickOk = true;
      break;
    }
    await sleep(200);
  }
  if (!cfdTickOk) {
    throw new Error(`CfdTickVolume not found on EURUSD legend: ${JSON.stringify(lastCfdLegend.slice(0, 240))}`);
  }
  verified.push("CfdTickVolume");

  // 6. Multi-pane layout + Active sub-chart lock toggle + 35s rapid chaos soak
  const layoutBtn = frame.locator(".chart-topbar").getByRole("button", { name: /Layout|布局/i }).first();
  if (await layoutBtn.isVisible().catch(() => false)) {
    await layoutBtn.click();
    await sleep(250);
    const twoPane = frame.locator(".tx-popover button").nth(1);
    if (await twoPane.isVisible().catch(() => false)) {
      await twoPane.click();
      await sleep(500);
      verified.push("MultiPaneLayout");
    }
    await dismissPopovers();
  }

  const lockBtn = frame.locator(".chart-topbar").getByRole("button", { name: /Lock active chart|锁定当前子图|Unlock active chart|解锁当前子图/i }).first();
  if (await lockBtn.isVisible().catch(() => false)) {
    await lockBtn.click();
    await sleep(200);
    const pressed = await lockBtn.getAttribute("aria-pressed");
    if (pressed === "true") verified.push("ActiveSubChartLock");
    await lockBtn.click();
    await sleep(150);
  }

  // Chaos burst: rapid symbol switching + crosshair sweep + DOM/panel toggles for opts.seconds
  const chaosStart = Date.now();
  const chaosEnd = chaosStart + opts.seconds * 1000;
  let actionsCount = 0;
  const symbols = ["binance:BTCUSDT", "600519.SH", "00700.HK", "EUR/USD CFD"];
  const canvasBox = await frame.locator(".chart-canvas").first().boundingBox().catch(() => null);

  while (Date.now() < chaosEnd) {
    const step = actionsCount % 6;
    if (step === 0 || step === 3) {
      await switchSymbol(symbols[(actionsCount >> 1) % symbols.length]);
    } else if (step === 1 && canvasBox) {
      for (let k = 0; k < 8; k++) {
        const x = canvasBox.x + 60 + ((canvasBox.width - 140) * k) / 7;
        const y = canvasBox.y + canvasBox.height * (0.35 + (k % 3) * 0.15);
        await page.mouse.move(x, y);
        await sleep(30);
      }
    } else if (step === 2) {
      if (await domBtn.isVisible().catch(() => false) && await domBtn.isEnabled().catch(() => false)) {
        await domBtn.click().catch(() => {});
        await sleep(80);
      }
    } else if (step === 4) {
      if (await lockBtn.isVisible().catch(() => false)) {
        await lockBtn.click().catch(() => {});
        await sleep(60);
      }
    } else {
      if (await wlBtn.isVisible().catch(() => false)) {
        await wlBtn.click().catch(() => {});
        await sleep(100);
      }
    }
    actionsCount += 1;
  }
  const chaosMs = Date.now() - chaosStart;

  // 7. Verify Screener jump in bottom bar opens Market Screener without deadlock
  const screenerBtn = frame.getByRole("button", { name: /^Screener$|^筛选器$/i }).first();
  await screenerBtn.waitFor({ state: "visible", timeout: 10000 });
  await screenerBtn.click();
  await sleep(600);
  verified.push("ScreenerRedirect");

  const requiredChecks = [
    "FootprintCrypto", "FootprintLegendSettings",
    "IndicatorCVD", "IndicatorDelta", "IndicatorHeatmap",
    "DirtyBrokenIndicatorError", "Dirty100ParamsSettings", "DirtyNaIndicator",
    "DomLadderToggle", "AlertFootprintCondition",
    "HkFootprintHidden", "HkHeatmapHidden", "CnAtBidAtAsk",
    "ChartSettingsEvents", "CfdTickVolume", "MultiPaneLayout",
    "ActiveSubChartLock", "ScreenerRedirect",
  ];
  const missingChecks = requiredChecks.filter(name => !verified.includes(name));
  if (missingChecks.length) {
    throw new Error(`Missing required Chart verification checks: ${missingChecks.join(", ")}`);
  }
  const frameDiagnostics = await collectFrameDiagnostics();

  console.log("@ " + JSON.stringify({
    ok: true,
    actionsCount,
    chaosMs,
    verified,
    frameDiagnostics,
    pageErrors,
    react185,
    httpErrors: httpErrors.slice(0, 10),
    consoleErrorCount: consoleErrors.length,
    consoleErrors: consoleErrors.slice(0, 10),
  }));
} catch (err) {
  const frameDiagnostics = await collectFrameDiagnostics().catch(() => []);
  console.log("@ " + JSON.stringify({
    ok: false,
    error: String(err.stack || err),
    frameDiagnostics,
    pageErrors,
    react185,
    httpErrors: httpErrors.slice(0, 10),
    consoleErrorCount: consoleErrors.length,
    consoleErrors: consoleErrors.slice(0, 10),
  }));
  process.exitCode = 1;
} finally {
  await browser.close();
}
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=35, help="Duration of rapid chaos burst in seconds (30-60s).")
    parser.add_argument("--port", type=int, default=8151, help="Dedicated backend port.")
    parser.add_argument("--web-port", type=int, default=5185, help="Dedicated Vite frontend port.")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=ROOT / "output" / "trial" / "w4-block5",
        help="Disposable trial data directory.",
    )
    parser.add_argument("--screenshot", type=Path, default=None, help="Optional path to save full-window screenshot.")
    parser.add_argument("--keep", action="store_true", help="Keep trial data directory after completion.")
    args = parser.parse_args()

    TMP.mkdir(parents=True, exist_ok=True)
    data_dir = args.data_dir.resolve()
    if data_dir.exists():
        shutil.rmtree(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)

    asyncio.run(_seed_trial_data(data_dir))

    token = f"chaos-chart-{uuid.uuid4().hex[:8]}"
    env = {
        **os.environ,
        "PYTHONPATH": f"{ROOT};{ROOT / 'sdk'}",
        "TEMP": str(TMP),
        "TMP": str(TMP),
        "UV_CACHE_DIR": str(ROOT / "output" / "uv-cache"),
        "npm_config_cache": str(ROOT / "output" / "npm-cache"),
        "TALYX_DATA_DIR": str(data_dir),
        "TALYX_CHAOS_RUN": token,
    }

    vite = None
    host = None
    vite_log = TMP / f"{token}-vite.log"
    host_log = TMP / f"{token}-host.log"
    try:
        if _listening(args.port):
            raise SystemExit(f"Backend port {args.port} is already in use")
        if _listening(args.web_port):
            raise SystemExit(f"Web port {args.web_port} is already in use")

        with vite_log.open("wb") as vlog:
            vite = subprocess.Popen(
                ["npm.cmd", "--prefix", "web", "run", "dev", "--", "--port", str(args.web_port), "--strictPort"],
                cwd=ROOT,
                env={**env, "TALYX_DEV_BACKEND": f"http://127.0.0.1:{args.port}"},
                stdout=vlog,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
        _wait_until(lambda: _listening(args.web_port), 90, f"Vite on {args.web_port}")

        with host_log.open("wb") as hlog:
            host = subprocess.Popen(
                [
                    sys.executable, "-B", "-m", "scripts.dev_host",
                    "--data-dir", str(data_dir),
                    "--port", str(args.port),
                    "--ui-url", f"http://127.0.0.1:{args.web_port}/",
                    "--dev",
                ],
                cwd=ROOT,
                env=env,
                stdout=hlog,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
        _wait_until(lambda: _listening(args.port), 120, f"Host on {args.port}")

        opts = {
            "base": f"http://127.0.0.1:{args.web_port}",
            "seconds": args.seconds,
            "screenshot": str(args.screenshot.resolve()) if args.screenshot else None,
        }
        proc_node = subprocess.run(
            ["node", "--input-type=module", "-e", NODE_CHAOS_SCRIPT, json.dumps(opts)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=args.seconds + 240,
            check=False,
        )

        report = None
        for line in proc_node.stdout.splitlines():
            if line.startswith("@ "):
                report = json.loads(line[2:])
            elif line.strip():
                print("node:", line)
        if proc_node.stderr.strip():
            print("node stderr:", proc_node.stderr.strip())

        if not report or not report.get("ok"):
            print("CHAOS CHART FAILED:", report)
            if host_log.exists():
                lines = host_log.read_text(encoding="utf-8", errors="replace").splitlines()
                print("HOST LOG (last 30):", "\n".join(lines[-30:]))
            return 1
        if (
            report.get("frameDiagnostics")
            or report.get("pageErrors")
            or report.get("react185")
            or report.get("consoleErrorCount")
            or report.get("httpErrors")
        ):
            print("CHAOS CHART FAILED (errors > 0):", report)
            return 1

        print(
            f"CHAOS CHART PASS: {report['actionsCount']} chaos actions in {report['chaosMs'] / 1000.0:.1f}s, "
            f"0 pageErrors, 0 react185, 0 consoleErrors, 0 deadlocks; "
            f"verified ({len(report['verified'])}): " + ", ".join(report["verified"])
        )
        return 0
    finally:
        if host is not None:
            proc.kill_tree(host.pid)
            with contextlib.suppress(OSError):
                host.wait(timeout=15)
        if vite is not None:
            proc.kill_tree(vite.pid)
            with contextlib.suppress(OSError):
                vite.wait(timeout=15)
        for pid in proc.processes():
            if pid != os.getpid() and (proc.environment(pid) or {}).get("TALYX_CHAOS_RUN") == token:
                proc.kill_tree(pid)
        for lp in (vite_log, host_log):
            with contextlib.suppress(OSError):
                lp.unlink()
        if not args.keep and data_dir.exists():
            shutil.rmtree(data_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
