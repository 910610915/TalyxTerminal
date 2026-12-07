"""Playwright rapid-switch & mid-flight cancel chaos stress test for Market (v0.3.0 Block 4).

Starts the real TALYX Host and Vite frontend on dedicated ports (default 8141 / 5184) against a
disposable seeded trial data directory (zero live requests to CN sources), opens the Market panel
in real Chromium via Playwright, and executes a 30-60s rapid-switch & mid-flight cancel stress
test across:
- Markets (Global, CN Overview / Sectors / Dragon-Tiger, US, HK treemap, Crypto Spot / Perp)
- Watchlists
- Screener (preset switches, mode switches, condition edits)
- Events (filter & watchlist toggles)
- Data (Library / Sources / Get data)
- Search & Shared Detail

Asserts:
- 0 pageErrors
- 0 deadlocks (UI responds cleanly after rapid burst)
- 0 stale cross-view bleed across every settled zone

Usage:
    python -B scripts/chaos_market.py [--seconds 35] [--port 8141] [--web-port 5184] [--screenshot path.png]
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
from modules.market.backend.common import DAY_NS, NS, now_ns  # noqa: E402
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


def _make_bars(n_days: int, base: float, seed: int) -> dict[str, np.ndarray]:
    rng = np.random.default_rng(seed)
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    cur = today - timedelta(days=int(n_days * 1.6) + 5)
    times, ctimes, o, h, lo, c, v, to = [], [], [], [], [], [], [], []
    px = base
    while len(times) < n_days:
        if cur.weekday() < 5:
            ts = int(cur.timestamp()) * NS
            ret = float(rng.normal(0.001, 0.015))
            c1 = max(0.5, px * (1.0 + ret))
            times.append(ts)
            ctimes.append(ts + DAY_NS - 1)
            o.append(round(px, 4))
            c.append(round(c1, 4))
            h.append(round(max(px, c1) * 1.01, 4))
            lo.append(round(min(px, c1) * 0.99, 4))
            vol = float(rng.integers(500_000, 5_000_000))
            v.append(vol)
            to.append(round(vol * c1, 2))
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
        "turnover": np.asarray(to, dtype=np.float64),
    }


async def _seed_trial_data(data_dir: Path) -> None:
    """Seed realistic local Market data (stocks, crypto, bars, financials, events, intel) with zero network."""
    market_root = data_dir / "modules" / "market"
    user_dir = data_dir / "user"
    market = Market(None, market_root, user_dir=user_dir)
    try:
        cn_benchmarks = [
            ("000001.SH", "上证指数", 3385.0),
            ("399001.SZ", "深证成指", 10720.0),
            ("399006.SZ", "创业板指", 2240.0),
            ("000300.SH", "沪深300", 3980.0),
            ("000688.SH", "科创50", 1015.0),
            ("000852.SH", "中证1000", 6180.0),
        ]
        for idx, (code, name, px) in enumerate(cn_benchmarks):
            iid = market.identity.upsert_listings("CN", [{"code": code, "name": name, "assetClass": "index", "currency": "CNY", "active": True}], source="baostock")[0]
            cols = _make_bars(60, px, seed=50 + idx)
            market.store.write(SeriesKey(iid, "ohlcv", "last", "regular", "1d"), cols, fetched=[(int(cols["time"][0]) - DAY_NS, int(cols["close_time"][-1]) + DAY_NS)], source="baostock")

        cn_stocks = [
            ("600519.SH", "贵州茅台", 1560.0, "酿酒行业"),
            ("000858.SZ", "五粮液", 142.0, "酿酒行业"),
            ("000001.SZ", "平安银行", 11.8, "银行"),
            ("600036.SH", "招商银行", 38.5, "银行"),
            ("601398.SH", "工商银行", 6.45, "银行"),
            ("300750.SZ", "宁德时代", 215.0, "电池"),
            ("002594.SZ", "比亚迪", 286.0, "电池"),
            ("601318.SH", "中国平安", 54.0, "保险"),
            ("601628.SH", "中国人寿", 41.2, "保险"),
            ("600276.SH", "恒瑞医药", 48.6, "化学制药"),
            ("002415.SZ", "海康威视", 31.4, "电子"),
            ("600900.SH", "长江电力", 29.8, "电力"),
        ]
        us_stocks = [
            ("AAPL", "Apple Inc.", 232.0),
            ("MSFT", "Microsoft Corp.", 428.0),
            ("NVDA", "NVIDIA Corp.", 138.0),
            ("TSLA", "Tesla Inc.", 355.0),
            ("AMZN", "Amazon.com Inc.", 212.0),
            ("GOOGL", "Alphabet Inc.", 178.0),
        ]
        hk_stocks = [
            ("00700.HK", "Tencent Holdings", 412.0),
            ("09988.HK", "Alibaba Group", 88.5),
            ("03690.HK", "Meituan", 172.0),
            ("01810.HK", "Xiaomi Corp.", 28.6),
        ]
        for idx, (code, name, px, ind) in enumerate(cn_stocks):
            iid = market.identity.upsert_listings("CN", [{"code": code, "name": name, "industry": ind, "currency": "CNY", "active": True}], source="baostock")[0]
            cols = _make_bars(60, px, seed=100 + idx)
            market.store.write(SeriesKey(iid, "ohlcv", "last", "regular", "1d"), cols, fetched=[(int(cols["time"][0]) - DAY_NS, int(cols["close_time"][-1]) + DAY_NS)], source="baostock")
            market.research.write_financials(iid, {"revision": 1, "rows": [{"metric": "roe", "periodEnd": int(cols["time"][-1]), "periodKind": "FY", "value": 0.18 + idx * 0.01, "knownAt": int(cols["time"][0]), "currency": "CNY"}]})

        for idx, (code, name, px) in enumerate(us_stocks):
            iid = market.identity.upsert_listings("US", [{"code": code, "name": name, "currency": "USD", "active": True}], source="yahoo")[0]
            cols = _make_bars(60, px, seed=200 + idx)
            market.store.write(SeriesKey(iid, "ohlcv", "last", "regular", "1d"), cols, fetched=[(int(cols["time"][0]) - DAY_NS, int(cols["close_time"][-1]) + DAY_NS)], source="yahoo")

        for idx, (code, name, px) in enumerate(hk_stocks):
            iid = market.identity.upsert_listings("HK", [{"code": code, "name": name, "currency": "HKD", "active": True}], source="yahoo")[0]
            cols = _make_bars(60, px, seed=300 + idx)
            market.store.write(SeriesKey(iid, "ohlcv", "last", "regular", "1d"), cols, fetched=[(int(cols["time"][0]) - DAY_NS, int(cols["close_time"][-1]) + DAY_NS)], source="yahoo")

        for idx, (sym, vsym, base, px) in enumerate([
            ("BTC/USDT", "BTC-USDT", "BTC", 96500.0),
            ("ETH/USDT", "ETH-USDT", "ETH", 3450.0),
            ("SOL/USDT", "SOL-USDT", "SOL", 215.0),
        ]):
            iid = market.identity.upsert_contracts(
                "okx",
                [{
                    "venueId": "okx",
                    "symbol": sym,
                    "displaySymbol": sym,
                    "venueSymbol": vsym,
                    "name": sym,
                    "base": base,
                    "quote": "USDT",
                    "marketType": "spot",
                    "assetClass": "crypto",
                    "active": True,
                }],
            )[0]
            cols = _make_bars(40, px, seed=350 + idx)
            market.store.write(SeriesKey(iid, "ohlcv", "last", "continuous", "1d"), cols, fetched=[(int(cols["time"][0]) - DAY_NS, int(cols["close_time"][-1]) + DAY_NS)], source="okx")

        for idx, (sym, base, px, mtype) in enumerate([
            ("BTCUSDT", "BTC", 96500.0, "spot"),
            ("ETHUSDT", "ETH", 3450.0, "spot"),
            ("SOLUSDT", "SOL", 215.0, "spot"),
            ("BTCUSDT-PERP", "BTC", 96520.0, "swap"),
            ("ETHUSDT-PERP", "ETH", 3452.0, "swap"),
        ]):
            iid = market.identity.upsert_contracts(
                "binance",
                [{
                    "venueId": "binance",
                    "symbol": sym,
                    "displaySymbol": f"{base}/USDT",
                    "venueSymbol": sym,
                    "name": f"{base}/USDT",
                    "base": base,
                    "quote": "USDT",
                    "marketType": mtype,
                    "assetClass": "crypto",
                    "active": True,
                }],
            )[0]
            cols = _make_bars(40, px, seed=400 + idx)
            market.store.write(SeriesKey(iid, "ohlcv", "last", "continuous", "1d"), cols, fetched=[(int(cols["time"][0]) - DAY_NS, int(cols["close_time"][-1]) + DAY_NS)], source="binance")

        for venue, family in (("okx", "contracts"), ("binance", "contracts"), ("CN", "listings"), ("US", "listings"), ("HK", "listings")):
            market.identity.catalog_state(venue, family, "ready")

        market.merged.ensure_synced()

        # Seed intel events (macro, central bank, earnings, filing, flash)
        now = now_ns()
        market.intel.store.upsert_many([
            {"kind": "macro", "provider": "forexfactory", "externalId": "seed-cpi", "title": "US CPI YoY", "country": "US", "currency": "USD", "importance": 3, "eventTimeNs": now + 3600 * NS, "publishedAtNs": now, "forecast": "2.6%", "previous": "2.7%"},
            {"kind": "central_bank", "provider": "forexfactory", "externalId": "seed-fomc", "title": "FOMC Rate Decision", "country": "US", "currency": "USD", "importance": 3, "eventTimeNs": now + 6 * 3600 * NS, "publishedAtNs": now, "forecast": "4.25%", "previous": "4.50%"},
            {"kind": "earnings", "provider": "nasdaq_earnings", "externalId": "AAPL:seed", "title": "Apple Inc. (AAPL) Q1 Earnings", "country": "US", "currency": "USD", "symbol": "AAPL", "importance": 2, "eventTimeNs": now + 2 * 3600 * NS, "publishedAtNs": now, "forecast": "$2.35", "previous": "$2.18"},
            {"kind": "filing", "provider": "sec_edgar", "externalId": "seed-10q", "title": "NVDA Quarterly Report Form 10-Q", "country": "US", "symbol": "NVDA", "importance": 2, "eventTimeNs": now - 1800 * NS, "publishedAtNs": now - 1800 * NS},
            {"kind": "news", "provider": "cnbc", "externalId": "seed-flash-1", "title": "Semiconductor equities lead morning session higher", "importance": 3, "eventTimeNs": now - 600 * NS, "publishedAtNs": now - 600 * NS},
        ])
    finally:
        await market.close()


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
const httpErrors = [];
page.on("pageerror", err => pageErrors.push(String(err.message || err).slice(0, 240)));
page.on("console", msg => {
  if (msg.type() !== "error") return;
  const txt = msg.text();
  const loc = msg.location()?.url || "";
  if (/favicon\.ico/i.test(loc) || /favicon\.ico/i.test(txt)) return;
  consoleErrors.push((loc ? `${txt} [${loc}]` : txt).slice(0, 260));
});
context.on("response", async res => {
  if (res.status() >= 400) {
    const url = res.url();
    if (/favicon\.ico/i.test(url)) return;
    const txt = await res.text().catch(() => "");
    httpErrors.push(`${res.status()} ${url} -> ${txt.slice(0, 200)}`);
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

async function getMarketRoot() {
  for (const frame of page.frames()) {
    const loc = frame.locator(".mkb").first();
    if (await loc.count().catch(() => 0)) return { frame, root: loc };
  }
  return null;
}

try {
  await page.goto(opts.base + "/", { waitUntil: "load", timeout: 90000 });
  // Create/open a workspace if on home screen, or attach directly if workspace opens
  const deadline = Date.now() + 90000;
  let market = null;
  let clickedNew = false;
  while (Date.now() < deadline) {
    market = await getMarketRoot();
    if (market) break;
    // Try opening Market launcher or creating a new workspace
    if (!clickedNew) {
      const wsBtn = page.getByRole("button", { name: /New workspace|新建工作区|Workspace|工作区/i }).first();
      if (await wsBtn.isVisible().catch(() => false)) {
        await wsBtn.click().catch(() => {});
        await sleep(800);
        const createBtn = page.getByRole("button", { name: /New workspace|新建工作区|Blank|空白/i }).first();
        if (await createBtn.isVisible().catch(() => false)) {
          await createBtn.click().catch(() => {});
          clickedNew = true;
        }
      }
    }
    // Check if inside workspace without Market panel yet -> click Market launcher button
    for (const frame of page.frames()) {
      const mktLaunch = frame.getByRole("button", { name: /^Market$|^行情$/i }).first();
      if (await mktLaunch.isVisible().catch(() => false)) {
        await mktLaunch.click().catch(() => {});
        await sleep(500);
      }
    }
    await sleep(300);
  }
  if (!market) throw new Error("Market panel (.mkb) did not appear within 90s");

  const { frame } = market;
  const clickTab = async (regex, waitMs = 60) => {
    const el = frame.locator(".mkb").getByRole("tab", { name: regex }).first();
    if (await el.isVisible().catch(() => false)) {
      await el.click({ timeout: 5000 }).catch(() => {});
      if (waitMs > 0) await sleep(waitMs);
      return true;
    }
    const btn = frame.locator(".mkb").getByRole("button", { name: regex }).first();
    if (await btn.isVisible().catch(() => false)) {
      await btn.click({ timeout: 5000 }).catch(() => {});
      if (waitMs > 0) await sleep(waitMs);
      return true;
    }
    return false;
  };

  // Phase 1: Rapid-switch & mid-flight cancel chaos loop for opts.seconds
  const chaosStart = Date.now();
  const chaosEnd = chaosStart + opts.seconds * 1000;
  let switches = 0;
  const sequence = [
    () => clickTab(/^Markets$|^市场$/i, 40),
    () => clickTab(/^A-shares$|^A股$/i, 40),
    () => clickTab(/^Sectors$|^板块$/i, 35),
    () => clickTab(/^Dragon-Tiger$|^龙虎榜$/i, 35),
    () => clickTab(/^Overview$|^概览$/i, 35),
    () => clickTab(/^HK$|^港股$/i, 40),
    () => clickTab(/^US$|^美股$/i, 40),
    () => clickTab(/^Crypto$|^加密$/i, 40),
    () => clickTab(/^Global$|^全球$/i, 40),
    () => clickTab(/^Screener$|^筛选$/i, 45),
    () => clickTab(/^Formula$|^公式$/i, 35),
    () => clickTab(/^Script$|^脚本$/i, 35),
    () => clickTab(/^Conditions$|^条件$/i, 35),
    () => clickTab(/^Watchlists$|^自选$/i, 45),
    () => clickTab(/^Events$|^事件$/i, 45),
    () => clickTab(/^Data$|^数据$/i, 45),
    () => clickTab(/^Sources$|^数据源$/i, 35),
    () => clickTab(/^Library$|^数据$/i, 35),
    () => clickTab(/^Back$|^返回$/i, 40),
  ];

  while (Date.now() < chaosEnd) {
    const fn = sequence[switches % sequence.length];
    await fn();
    // Periodically type into search box to trigger rapid abort/debounce cycles
    if (switches % 12 === 0) {
      const search = frame.locator(".mkb input[type='search'], .mkb .tx-search input").first();
      if (await search.isVisible().catch(() => false)) {
        await search.fill(switches % 24 === 0 ? "AAPL" : "600519").catch(() => {});
        await sleep(30);
        await search.fill("").catch(() => {});
      }
    }
    switches += 1;
  }
  const chaosMs = Date.now() - chaosStart;
  // Ensure we exit Data sub-shell if chaos ended there
  await clickTab(/^Back$|^返回$/i, 150);

  // Phase 2: Settle verification on EVERY top-level zone to prove 0 deadlocks & 0 stale cross-view bleed
  const verified = [];
  const checkZone = async (label, actions, expectSelector, forbidSelectors = []) => {
    for (const act of actions) await act();
    await sleep(600);
    const hasExpected = await frame.locator(expectSelector).first().isVisible().catch(() => false);
    if (!hasExpected) throw new Error(`Zone ${label}: expected selector ${expectSelector} not visible`);
    for (const bad of forbidSelectors) {
      const leaked = await frame.locator(bad).first().isVisible().catch(() => false);
      if (leaked) throw new Error(`Zone ${label}: stale cross-view bleed detected (${bad})`);
    }
    verified.push(label);
  };

  await checkZone("Markets/CN/Overview", [() => clickTab(/^Markets$|^市场$/i, 150), () => clickTab(/^A-shares$|^A股$/i, 150), () => clickTab(/^Overview$|^概览$/i, 150)], ".mkb-o3", [".mkb-ev2", ".mkb-sc-side", ".mkb-w", ".mkb-dp", ".mkb-pg3", ".mkb-sx"]);
  await checkZone("Markets/CN/Sectors", [() => clickTab(/^Sectors$|^板块$/i, 150)], ".mkb-sx", [".mkb-o3", ".mkb-ev2", ".mkb-sc-side", ".mkb-w", ".mkb-dp"]);
  await checkZone("Markets/CN/Dragon-Tiger", [() => clickTab(/^Dragon-Tiger$|^龙虎榜$/i, 150)], ".mkb-sx", [".mkb-o3", ".mkb-ev2", ".mkb-sc-side", ".mkb-w", ".mkb-dp"]);
  await checkZone("Markets/US", [() => clickTab(/^US$|^美股$/i, 150)], ".mkb-o3", [".mkb-ev2", ".mkb-sc-side", ".mkb-w", ".mkb-dp", ".mkb-pg3", ".mkb-sx"]);
  await checkZone("Markets/HK", [() => clickTab(/^HK$|^港股$/i, 150)], ".mkb-o3", [".mkb-ev2", ".mkb-sc-side", ".mkb-w", ".mkb-dp", ".mkb-pg3", ".mkb-sx"]);
  await checkZone("Markets/Crypto", [() => clickTab(/^Crypto$|^加密$/i, 150)], ".mkb-o3", [".mkb-ev2", ".mkb-sc-side", ".mkb-w", ".mkb-dp", ".mkb-pg3", ".mkb-sx"]);
  await checkZone("Markets/Global", [() => clickTab(/^Global$|^全球$/i, 150)], ".mkb-pg3", [".mkb-o3", ".mkb-ev2", ".mkb-sc-side", ".mkb-w", ".mkb-dp"]);
  await checkZone("Watchlists", [() => clickTab(/^Watchlists$|^自选$/i, 200)], ".mkb-w", [".mkb-o3", ".mkb-ev2", ".mkb-sc-side", ".mkb-dp", ".mkb-pg3"]);
  await checkZone("Screener", [() => clickTab(/^Screener$|^筛选$/i, 200)], ".mkb-sc-side", [".mkb-o3", ".mkb-ev2", ".mkb-w", ".mkb-dp", ".mkb-pg3"]);
  await checkZone("Events", [() => clickTab(/^Events$|^事件$/i, 200)], ".mkb-ev2", [".mkb-o3", ".mkb-sc-side", ".mkb-w", ".mkb-dp", ".mkb-pg3"]);
  await checkZone("Data", [() => clickTab(/^Data$|^数据$/i, 200)], ".mkb-dp", [".mkb-o3", ".mkb-ev2", ".mkb-sc-side", ".mkb-w", ".mkb-pg3"]);

  // Verify live data renders cleanly on Markets/CN/Overview after the chaos burst
  await clickTab(/^Back$|^返回$/i, 150).catch(() => {});
  await clickTab(/^Markets$|^市场$/i, 200);
  await clickTab(/^A-shares$|^A股$/i, 200);
  await clickTab(/^Overview$|^概览$/i, 200);
  await frame.locator(".mkb-tile").first().waitFor({ timeout: 8000 });
  await frame.locator(".mkb-idx-cell").first().waitFor({ timeout: 8000 });
  const benchCount = await frame.locator(".mkb-idx-cell").count().catch(() => 0);
  const tileCount = await frame.locator(".mkb-tile").count().catch(() => 0);
  if (benchCount <= 0 || tileCount <= 0) {
    throw new Error(`Overview did not render seeded live data (bench=${benchCount}, tiles=${tileCount})`);
  }

  // Optional screenshot on live Markets/CN/Overview
  if (opts.screenshot) {
    await sleep(300);
    await page.screenshot({ path: opts.screenshot, fullPage: false });
  }

  // Verify shared Detail opens cleanly on tile click without crashing (hard requirement).
  await frame.locator(".mkb-tile").first().click();
  await frame.locator(".mkb-focus").first().waitFor({ state: "visible", timeout: 10000 });
  verified.push("Detail");

  const requiredZones = [
    "Markets/CN/Overview", "Markets/CN/Sectors", "Markets/CN/Dragon-Tiger",
    "Markets/US", "Markets/HK", "Markets/Crypto", "Markets/Global",
    "Watchlists", "Screener", "Events", "Data", "Detail",
  ];
  const missingZones = requiredZones.filter(z => !verified.includes(z));
  if (missingZones.length) {
    throw new Error(`Missing required Market verification zones: ${missingZones.join(", ")}`);
  }
  const frameDiagnostics = await collectFrameDiagnostics();

  console.log("@ " + JSON.stringify({
    ok: true,
    switches,
    chaosMs,
    verified,
    benchCount,
    tileCount,
    frameDiagnostics,
    pageErrors,
    consoleErrorCount: consoleErrors.length,
    consoleErrors: consoleErrors.slice(0, 10),
    httpErrors: httpErrors.slice(0, 10),
  }));
} catch (err) {
  const frameDiagnostics = await collectFrameDiagnostics().catch(() => []);
  console.log("@ " + JSON.stringify({
    ok: false,
    error: String(err.stack || err),
    frameDiagnostics,
    pageErrors,
    consoleErrorCount: consoleErrors.length,
    consoleErrors: consoleErrors.slice(0, 10),
    httpErrors: httpErrors.slice(0, 10),
  }));
  process.exitCode = 1;
} finally {
  await browser.close();
}
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=35, help="Duration of rapid chaos burst in seconds (30-60s).")
    parser.add_argument("--port", type=int, default=8141, help="Dedicated backend port.")
    parser.add_argument("--web-port", type=int, default=5184, help="Dedicated Vite frontend port.")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=ROOT / "output" / "trial" / "w3-block4",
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

    token = f"chaos-market-{uuid.uuid4().hex[:8]}"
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
            timeout=args.seconds + 180,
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
            print("CHAOS TEST FAILED:", report)
            return 1
        if (
            report.get("frameDiagnostics")
            or report.get("pageErrors")
            or report.get("consoleErrorCount")
            or report.get("httpErrors")
        ):
            print("CHAOS TEST FAILED (diagnostics/errors > 0):", report)
            return 1

        print(
            f"CHAOS MARKET PASS: {report['switches']} switches in {report['chaosMs'] / 1000.0:.1f}s, "
            f"bench={report.get('benchCount')} tiles={report.get('tileCount')}, "
            f"0 pageErrors, 0 stale cross-view bleed, 0 deadlocks; verified={len(report['verified'])} zones: "
            + ", ".join(report["verified"])
        )
        if not report.get("benchCount") and host_log.exists():
            lines = host_log.read_text(encoding="utf-8", errors="replace").splitlines()
            print("HOST LOG (last 30):", "\n".join(lines[-30:]))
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
