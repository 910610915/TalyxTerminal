import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, type Browser, type BrowserContext } from "playwright";
import { createServer, type ViteDevServer } from "vite";
import { afterAll, beforeAll, describe, expect, it } from "vitest";

const repoRoot = fileURLToPath(new URL("../../../../", import.meta.url));
const webRoot = join(repoRoot, "web");
const chartFs = `/@fs/${repoRoot.replace(/\\/g, "/")}modules/chart/frontend`;

/** Real Playwright Chromium + real ChartView + real Lightweight Charts 5.3 integration regressions. */
describe("Chart real-canvas regressions (Playwright Chromium + real ChartView / LWC 5.3)", () => {
  let server: ViteDevServer;
  let browser: Browser;
  let context: BrowserContext;
  let origin: string;
  let cacheDir: string;

  const harnessHtml = `<!doctype html><html><head><meta charset="utf-8" /></head><body><div id="tx-host"></div><div id="canvas-root"></div><div id="react-root"></div><script type="module">
    import React, { useEffect, useRef } from "react";
    import { createRoot } from "react-dom/client";
    import { TxRoot, TxToastProvider, TxTooltipProvider } from "@talyx/sdk";
    import { chartStyles } from "${chartFs}/styles.ts";
    import { ChartView } from "${chartFs}/engine/ChartView.ts";
    import { chartColors } from "${chartFs}/engine/theme.ts";
    import { ChartFeed } from "${chartFs}/feed.ts";
    import {
      DEFAULT_FAVORITES,
      allowReplaySessionDrawings,
      commit,
      focusChart,
      newPanelUi,
      receiveChartItem,
      selectDrawing,
      setAutoScale,
      setUi,
      store,
      withLayoutDefaults,
    } from "${chartFs}/store.ts";
    import {
      BindingSeriesManager,
      createPendingFeedBatch,
      flushFeedBatch,
      recordFeedEvent,
    } from "${chartFs}/chart/bindingStream.ts";
    import { BindingCalendarController } from "${chartFs}/chart/bindingCalendar.ts";
    import { ChartBinding } from "${chartFs}/chart/binding.ts";
    import { DrawingController } from "${chartFs}/drawings/controller.ts";
    import { ReplayBar } from "${chartFs}/chart/Replay.tsx";
    import { ObjectsPanel } from "${chartFs}/rail/ObjectsPanel.tsx";
    import { AlertDialog } from "${chartFs}/panel/AlertDialog.tsx";

    const styleEl = document.createElement("style");
    styleEl.textContent = "html,body{margin:0;padding:0;width:1280px;height:760px;background:#111;}" + chartStyles;
    document.head.appendChild(styleEl);

    // Mount TxRoot once so --tx-* design tokens are injected on :root before any ChartView reads chartColors().
    createRoot(document.getElementById("tx-host")).render(React.createElement(TxRoot, null));
    const canvasRoot = document.getElementById("canvas-root");
    const reactRoot = createRoot(document.getElementById("react-root"));

    const waitFrames = (n = 3) => new Promise(resolve => {
      let left = n;
      const tick = () => {
        if (--left <= 0) resolve();
        else requestAnimationFrame(tick);
      };
      requestAnimationFrame(tick);
    });

    function hexToRgb(hex) {
      const m = hex.match(/^#([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i);
      if (!m) return null;
      return [parseInt(m[1], 16), parseInt(m[2], 16), parseInt(m[3], 16)];
    }

    function parseCssColor(css) {
      if (!css) return null;
      const hex = hexToRgb(css.trim());
      if (hex) return hex;
      const m = css.match(/rgba?\\(\\s*(\\d+)\\s*,\\s*(\\d+)\\s*,\\s*(\\d+)/i);
      return m ? [Number(m[1]), Number(m[2]), Number(m[3])] : null;
    }

    function countCandleAndIndicatorPixels(view) {
      const shot = view.screenshot();
      const ctx = shot.getContext("2d");
      const { width, height } = shot;
      const data = ctx.getImageData(0, 0, width, height).data;
      const upRgb = parseCssColor(view.colors.up);
      const downRgb = parseCssColor(view.colors.down);
      const bgRgb = parseCssColor(view.colors.background);
      const plotW = Math.max(1, Math.floor(view.chart.timeScale().width()));
      const priceH = Math.max(1, Math.floor(view.chart.panes()[0].getHeight()));
      let candlePixels = 0;
      let volPixels = 0;
      const near = (r, g, b, rgb, tol = 28) =>
        rgb && Math.abs(r - rgb[0]) <= tol && Math.abs(g - rgb[1]) <= tol && Math.abs(b - rgb[2]) <= tol;

      // Upper 65% of price pane = candlesticks; bottom 25% of price pane (or subpane) = volume histogram.
      const candleEndY = Math.floor(priceH * 0.72);
      const volStartY = Math.floor(priceH * 0.78);
      for (let y = 8; y < Math.min(height, priceH - 4); y++) {
        for (let x = 8; x < Math.min(width, plotW - 8); x++) {
          const i = (y * width + x) * 4;
          const r = data[i], g = data[i + 1], b = data[i + 2];
          if (near(r, g, b, bgRgb, 12)) continue;
          const isCandleTone = near(r, g, b, upRgb, 42) || near(r, g, b, downRgb, 42);
          if (y < candleEndY && isCandleTone) candlePixels++;
          if (y >= volStartY && (r !== bgRgb[0] || g !== bgRgb[1] || b !== bgRgb[2])) volPixels++;
        }
      }
      return { candlePixels, volPixels, width, height, plotW, priceH };
    }

    function buildContinuousBars(count, startMs, stepMs) {
      const time = new Array(count);
      const closeTime = new Array(count);
      const open = new Array(count);
      const high = new Array(count);
      const low = new Array(count);
      const close = new Array(count);
      const volume = new Array(count);
      let price = 100;
      for (let i = 0; i < count; i++) {
        const t = startMs + i * stepMs;
        const delta = Math.sin(i * 0.13) * 1.4 + (i % 2 === 0 ? 0.8 : -0.65);
        const o = price;
        const c = Math.max(10, o + delta);
        const h = Math.max(o, c) + 0.9;
        const l = Math.min(o, c) - 0.9;
        time[i] = t;
        closeTime[i] = t + stepMs;
        open[i] = Number(o.toFixed(2));
        high[i] = Number(h.toFixed(2));
        low[i] = Number(l.toFixed(2));
        close[i] = Number(c.toFixed(2));
        volume[i] = 100 + (i % 25) * 15;
        price = c;
      }
      return { time, closeTime, open, high, low, close, volume };
    }

    /** Deterministic non-24/7 FX trading bar schedule: skips Fri 22:00 UTC through Sun 21:59 UTC. */
    function isFxOpen(ms) {
      const d = new Date(ms);
      const day = d.getUTCDay();
      const hour = d.getUTCHours();
      if (day === 6) return false;
      if (day === 5 && hour >= 22) return false;
      if (day === 0 && hour < 22) return false;
      return true;
    }

    function generateFxSchedule(startMs, count, stepMs) {
      const open = [];
      const close = [];
      let cursor = startMs;
      while (open.length < count) {
        const d = new Date(cursor);
        const valid = stepMs >= 86_400_000 ? (d.getUTCDay() !== 0 && d.getUTCDay() !== 6) : isFxOpen(cursor);
        if (valid) {
          open.push(cursor);
          close.push(cursor + stepMs);
        }
        cursor += stepMs;
      }
      return { open, close };
    }

    function makeDoc(overrides = {}) {
      const instrumentId = overrides.instrumentId ?? "okx:BTC/USDT";
      const calendarId = overrides.calendarId ?? "24_7";
      const timeframe = overrides.timeframe ?? "1h";
      const seriesId = overrides.seriesId ?? (instrumentId + ":" + timeframe);
      return {
        id: overrides.id ?? "c1",
        instrument: {
          identityVersion: 2,
          instrumentId,
          venueId: calendarId === "24_7" ? "okx" : "mt5:Demo",
          symbol: calendarId === "24_7" ? "BTC/USDT" : "EURUSD",
          displaySymbol: calendarId === "24_7" ? "BTC/USDT" : "EURUSD",
          marketType: calendarId === "24_7" ? "spot" : "cfd",
          assetClass: calendarId === "24_7" ? "crypto" : "fx",
          calendarId,
          adjustmentEligible: false,
        },
        series: {
          identityVersion: 1,
          seriesId,
          instrumentId,
          capability: "ohlcv",
          timeframe,
          priceBasis: "last",
          sessionScope: calendarId === "24_7" ? "continuous" : "regular",
          adjustment: "not_applicable",
          adjustmentAnchor: null,
          importId: null,
        },
        chartType: overrides.chartType ?? "candles",
        projection: { source: "close", boxSize: null, reversalBoxes: 3, lineCount: 3, rangeTicks: null },
        panes: [{ id: "price", height: 3, collapsed: false }],
        indicators: overrides.indicators ?? [],
        comparisons: [],
        drawings: overrides.drawings ?? { g1: [] },
        display: overrides.display ?? {},
        layers: [],
      };
    }

    function createFeedHost({ chartId, view, docRef, series, calendar }) {
      const host = {
        chartId,
        get view() { return view; },
        get document() { return docRef.current; },
        get futureFor() { return calendar ? calendar.seriesId : docRef.current.series.seriesId; },
        barsSeries: docRef.current.series.seriesId,
        barsTimeframe: docRef.current.series.timeframe,
        barsInstrument: docRef.current.series.instrumentId,
        barsBrick: false,
        partialSeriesId: "",
        replayLastBar: null,
        backfilling: false,
        keepCenterAt: null,
        setKeepCenter(t) { host.keepCenterAt = t; },
        clearKeepCenter() { host.keepCenterAt = null; },
        series,
        documentChanged() {},
        scaleStale: () => false,
        build() {},
        format: () => ({ minMove: 0.01, precision: 2 }),
        ensureFutureCoverage(lastBarTime) { calendar?.ensureCoverage(docRef.current, lastBarTime); },
        syncIndicators(all) {
          series.syncIndicators({
            view,
            document: docRef.current,
            visibleLayers: [],
            format: { minMove: 0.01, precision: 2 },
            all,
            ui: store.getState().ui.p1 ?? newPanelUi(),
            onResetResearch() {},
            onSyncResearch() {},
          });
        },
        syncComparisons() {},
        syncResearch() {},
        syncEventMarks() {},
        showDrawings() {
          series.showDrawings(view, store.getState().ui.p1 ?? newPanelUi(), []);
        },
        showFocus() {},
        resendView() {},
        onBarsReplaced() { view.redrawDrawingLayers(); },
        updateAwayFromLatest() {},
      };
      return host;
    }

    let cleanup = null;
    function resetHarness() {
      if (cleanup) { cleanup(); cleanup = null; }
      canvasRoot.innerHTML = "";
      reactRoot.render(null);
      store.setState({ charts: {}, layouts: {}, ui: {}, overlays: {}, alerts: {}, watchlists: {}, templates: {}, catalog: null });
    }

    // ── Scenario 1 & 4: 10,000-bar replay exit + timeframe keep-center + replaceMain / setBarColors ──
    window.__setupScenario10k = async () => {
      resetHarness();
      await waitFrames(2);
      const hostDiv = document.createElement("div");
      hostDiv.id = "canvas-host";
      hostDiv.style.cssText = "width:920px;height:480px;position:relative;";
      canvasRoot.appendChild(hostDiv);

      const step1h = 3_600_000;
      const start1h = Date.UTC(2025, 0, 1, 0, 0, 0);
      const full10k = buildContinuousBars(10_000, start1h, step1h);
      const feed = new ChartFeed();
      feed.takeBars({
        type: "bars",
        op: "replace",
        replay: false,
        ...full10k,
        priceFormat: { precision: 2, minMove: 0.01 },
        hasMoreBefore: false,
        hasMoreAfter: false,
      });
      feed.takeIndicator({
        type: "indicator",
        instanceId: "vol-1",
        op: "replace",
        replay: false,
        meta: [{ id: "vol", kind: "plot", title: "Volume", style: "columns" }],
        time: full10k.time,
        values: { vol: full10k.volume },
        colors: {},
        noScale: true,
        behindChart: true,
      });

      const docRef = {
        current: makeDoc({
          timeframe: "1h",
          indicators: [{ id: "vol-1", definition: { source: "builtin", id: "volume" }, params: {}, paneId: "price", visible: true, styles: {} }],
          display: { keepCenterOnTimeframe: true },
        }),
      };
      const layout = withLayoutDefaults({
        arrangement: "1",
        charts: ["c1"],
        active: "c1",
        sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: false },
        favorites: { ...DEFAULT_FAVORITES },
      });
      store.setState({
        charts: {
          c1: {
            chart: { chartId: "c1", revision: 1, drawingGroup: "g1", canUndo: false, canRedo: false, document: docRef.current },
            status: null, indicatorErrors: {}, replay: null, error: null, feed,
            selectedDrawing: null, replayAllowedDrawings: [], focus: null, exchangeZone: "UTC",
            atStart: false, autoScale: true, footprintDegraded: null, heatmapState: null, domBook: null,
          },
        },
        layouts: { p1: layout },
        ui: { p1: newPanelUi(layout) },
      });

      const view = new ChartView(hostDiv, {
        zone: { zone: "UTC", dateOnly: false, showSeconds: false },
        type: "candles",
        format: { precision: 2, minMove: 0.01 },
        colors: chartColors(),
        magnet: false,
        box: null,
        future: { kind: "continuous", step: step1h },
      }, feed.bars);
      const series = new BindingSeriesManager("c1");
      const flushHost = createFeedHost({ chartId: "c1", view, docRef, series, calendar: null });
      flushHost.syncIndicators(true);
      await waitFrames(3);

      cleanup = () => {
        series.disposeAll();
        view.dispose();
        hostDiv.remove();
      };

      const checkInvariant = () => {
        const data = view.main.data();
        const range = view.visibleRange();
        const firstBarTime = feed.bars.time[view.firstRow];
        const pixels = countCandleAndIndicatorPixels(view);
        const priceRange = view.main.priceScale().getVisibleRange?.() ?? null;
        const centerIdx = range ? Math.max(0, Math.min(feed.bars.time.length - 1, Math.round((range.from + range.to) / 2))) : -1;
        return {
          barCount: feed.bars.time.length,
          firstRow: view.firstRow,
          mainLen: data.length,
          expectedLen: feed.bars.time.length - view.firstRow,
          mainFirstTime: data[0]?.time ?? null,
          expectedFirstTime: firstBarTime ?? null,
          aligned: data.length === feed.bars.time.length - view.firstRow && data[0]?.time === firstBarTime,
          range: range ? { from: range.from, to: range.to } : null,
          priceRange,
          centerBarClose: centerIdx >= 0 ? feed.bars.close[centerIdx] : null,
          centerBarY: centerIdx >= 0 ? view.main.priceToCoordinate(feed.bars.close[centerIdx]) : null,
          autoScaleView: view.autoScale(),
          autoScaleStore: store.getState().charts.c1.autoScale,
          candlePixels: pixels.candlePixels,
          volPixels: pixels.volPixels,
        };
      };

      window.__s10k = {
        checkInvariant,
        async enterReplayAt(barIndex) {
          const sliceLen = barIndex + 1;
          const sliced = {
            time: full10k.time.slice(0, sliceLen),
            closeTime: full10k.closeTime.slice(0, sliceLen),
            open: full10k.open.slice(0, sliceLen),
            high: full10k.high.slice(0, sliceLen),
            low: full10k.low.slice(0, sliceLen),
            close: full10k.close.slice(0, sliceLen),
            volume: full10k.volume.slice(0, sliceLen),
          };
          store.setState(s => ({
            charts: { ...s.charts, c1: { ...s.charts.c1, replay: { active: true, at: sliced.time[sliceLen - 1], end: false } } },
          }));
          const batch = createPendingFeedBatch();
          const un = feed.listen(ev => recordFeedEvent(batch, ev));
          feed.takeBars({ type: "bars", op: "replace", replay: true, ...sliced, priceFormat: { precision: 2, minMove: 0.01 }, hasMoreBefore: false, hasMoreAfter: true });
          feed.takeIndicator({ type: "indicator", instanceId: "vol-1", op: "replace", replay: true, meta: [{ id: "vol", kind: "plot", title: "Volume", style: "columns" }], time: sliced.time, values: { vol: sliced.volume }, colors: {}, noScale: true, behindChart: true });
          un();
          flushFeedBatch(flushHost, batch, null);
          await waitFrames(4);
        },
        disableAutoScaleManually() {
          view.setScale({ auto: false });
          setAutoScale("c1", false);
        },
        async exitReplay() {
          store.setState(s => ({
            charts: { ...s.charts, c1: { ...s.charts.c1, replay: null } },
          }));
          const batch = createPendingFeedBatch();
          const un = feed.listen(ev => recordFeedEvent(batch, ev));
          feed.takeBars({ type: "bars", op: "replace", replay: false, ...full10k, priceFormat: { precision: 2, minMove: 0.01 }, hasMoreBefore: false, hasMoreAfter: false });
          feed.takeIndicator({ type: "indicator", instanceId: "vol-1", op: "replace", replay: false, meta: [{ id: "vol", kind: "plot", title: "Volume", style: "columns" }], time: full10k.time, values: { vol: full10k.volume }, colors: {}, noScale: true, behindChart: true });
          un();
          flushFeedBatch(flushHost, batch, null);
          await waitFrames(4);
        },
        async switchTimeframeKeepCenter() {
          // Scroll to bar 2500 on 1h, then switch to 15m (10,000 bars covering bar 2500 around index 3000) with keepCenterOnTimeframe=true.
          const centerTime = full10k.time[2500];
          view.centerOn(centerTime, false);
          await waitFrames(3);
          const step15m = 900_000;
          const start15m = centerTime - 3000 * step15m;
          const bars15m = buildContinuousBars(10_000, start15m, step15m);
          docRef.current = makeDoc({
            timeframe: "15m",
            seriesId: "okx:BTC/USDT:15m",
            indicators: [{ id: "vol-1", definition: { source: "builtin", id: "volume" }, params: {}, paneId: "price", visible: true, styles: {} }],
            display: { keepCenterOnTimeframe: true },
          });
          flushHost.setKeepCenter(centerTime);
          const batch = createPendingFeedBatch();
          const un = feed.listen(ev => recordFeedEvent(batch, ev));
          feed.takeBars({ type: "bars", op: "replace", replay: false, ...bars15m, priceFormat: { precision: 2, minMove: 0.01 }, hasMoreBefore: false, hasMoreAfter: false });
          feed.takeIndicator({ type: "indicator", instanceId: "vol-1", op: "replace", replay: false, meta: [{ id: "vol", kind: "plot", title: "Volume", style: "columns" }], time: bars15m.time, values: { vol: bars15m.volume }, colors: {}, noScale: true, behindChart: true });
          un();
          flushFeedBatch(flushHost, batch, null);
          await waitFrames(4);
          return { centerTime, targetIndex: 3000 };
        },
        async testBarColorsAndReplaceMainAtTail() {
          // Move near bar 8500 so firstRow > 0, then trigger setBarColors & setType (replaceMain).
          view.centerOn(feed.bars.time[8500], false);
          await waitFrames(4);
          const owner = {};
          view.setBarColors(owner, idx => (idx % 3 === 0 ? "#ff9900" : null));
          await waitFrames(2);
          view.setType("hollow_candles", { precision: 2, minMove: 0.01 });
          await waitFrames(2);
          view.setType("candles", { precision: 2, minMove: 0.01 });
          view.setBarColors(owner, null);
          await waitFrames(3);
        },
      };
      return checkInvariant();
    };

    // ── Scenario 2: Non-24/7 FX calendar re-anchor (3h / 3d / 20d) & position right-edge stability on replay step ──
    window.__setupScenarioFxPosition = async ({ timeframe }) => {
      resetHarness();
      await waitFrames(2);
      const hostDiv = document.createElement("div");
      hostDiv.id = "canvas-host";
      hostDiv.style.cssText = "width:920px;height:480px;position:relative;";
      canvasRoot.appendChild(hostDiv);

      const stepMs = timeframe === "1d" ? 86_400_000 : 3_600_000;
      // Start at a Monday UTC so weekend gaps happen predictably.
      const startMs = Date.UTC(2026, 0, 5, 0, 0, 0);
      const sched = generateFxSchedule(startMs, timeframe === "1d" ? 400 : 1600, stepMs);
      const liveLen = timeframe === "1d" ? 120 : 260;
      const allBars = buildContinuousBars(sched.open.length, startMs, stepMs);
      allBars.time = sched.open;
      allBars.closeTime = sched.close;

      const sliceBars = (n) => ({
        time: allBars.time.slice(0, n),
        closeTime: allBars.closeTime.slice(0, n),
        open: allBars.open.slice(0, n),
        high: allBars.high.slice(0, n),
        low: allBars.low.slice(0, n),
        close: allBars.close.slice(0, n),
        volume: allBars.volume.slice(0, n),
      });

      const feed = new ChartFeed();
      const initialSlice = sliceBars(liveLen);
      feed.takeBars({ type: "bars", op: "replace", replay: false, ...initialSlice, priceFormat: { precision: 4, minMove: 0.0001 } });

      const docRef = {
        current: makeDoc({
          instrumentId: "mt5:EURUSD",
          calendarId: "FX",
          timeframe,
          seriesId: "mt5:EURUSD:" + timeframe,
        }),
      };
      const layout = withLayoutDefaults({
        arrangement: "1",
        charts: ["c1"],
        active: "c1",
        sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: false },
        favorites: { ...DEFAULT_FAVORITES },
      });
      store.setState({
        charts: {
          c1: {
            chart: { chartId: "c1", revision: 1, drawingGroup: "g1", canUndo: false, canRedo: false, document: docRef.current },
            status: null, indicatorErrors: {}, replay: null, error: null, feed,
            selectedDrawing: null, replayAllowedDrawings: [], focus: null, exchangeZone: "UTC",
            atStart: false, autoScale: true, footprintDegraded: null, heatmapState: null, domBook: null,
          },
        },
        layouts: { p1: layout },
        ui: { p1: newPanelUi(layout) },
      });

      let calendarCalls = 0;
      const fakeCtx = {
        actions: {
          call: async (_action, req) => {
            calendarCalls += 1;
            const startQ = Math.round(Number(req.start) / 1e6);
            const endQ = Math.round(Number(req.end) / 1e6);
            const afterQ = req.after ? Math.round(Number(req.after) / 1e6) : null;
            const limit = req.limit ?? 2000;
            const matched = [];
            for (let i = 0; i < sched.open.length; i++) {
              const o = sched.open[i];
              if (o >= startQ && o <= endQ && (afterQ === null || o > afterQ)) {
                matched.push({ o, c: sched.close[i] });
              }
            }
            const page = matched.slice(0, limit);
            return {
              timezone: "UTC",
              evidence: "verified",
              coveredFrom: "2025-01-01",
              coveredUntil: "2028-01-01",
              open: page.map(p => String(p.o) + "000000"),
              close: page.map(p => String(p.c) + "000000"),
              next: matched.length > limit ? String(page[page.length - 1].o) + "000000" : null,
              reason: null,
            };
          },
        },
        routes: {
          fetch: async (_path, init) => {
            const body = JSON.parse(init.body);
            const cur = store.getState().charts.c1.chart;
            let list = [...(cur.document.drawings.g1 ?? [])];
            for (const cmd of body.commands) {
              if (cmd.type === "drawing.add") list.push(cmd.value);
              if (cmd.type === "drawing.update") {
                list = list.map(d => (d.id === cmd.id ? { ...d, ...cmd.patch } : d));
              }
            }
            docRef.current = { ...cur.document, drawings: { g1: list } };
            return {
              ok: true,
              json: async () => ({ ...cur, revision: cur.revision + 1, document: docRef.current }),
            };
          },
        },
      };

      let view = null;
      const calendar = new BindingCalendarController({
        ctx: fakeCtx,
        chartId: "c1",
        isDisposed: () => false,
        currentDocument: () => docRef.current,
        currentBarsSeries: () => docRef.current.series.seriesId,
        onApplied: res => {
          view?.setFuture(res.future);
        },
      });
      calendar.loadForDocument(docRef.current);
      await waitFrames(4);
      await new Promise(r => setTimeout(r, 40));

      view = new ChartView(hostDiv, {
        zone: { zone: "UTC", dateOnly: timeframe === "1d", showSeconds: false },
        type: "candles",
        format: { precision: 4, minMove: 0.0001 },
        colors: chartColors(),
        magnet: false,
        box: null,
        future: calendar.future ?? undefined,
      }, feed.bars);
      const series = new BindingSeriesManager("c1");
      const flushHost = createFeedHost({ chartId: "c1", view, docRef, series, calendar });
      const controller = new DrawingController(view, {
        commit: cmds => commit(fakeCtx, "c1", cmds).then(done => { flushHost.showDrawings(); return done; }),
        select: id => selectDrawing("c1", id),
        toolDone() {},
        open() {},
        menu() {},
      }, { magnet: "off", keepDrawing: false });

      await waitFrames(3);
      cleanup = () => {
        controller.dispose();
        series.disposeAll();
        view.dispose();
        hostDiv.remove();
      };

      let currentCount = liveLen;
      window.__fx = {
        async reselectReplayAt(targetCount) {
          currentCount = targetCount;
          const sliced = sliceBars(targetCount);
          const lastT = sliced.time[targetCount - 1];
          store.setState(s => ({
            charts: { ...s.charts, c1: { ...s.charts.c1, replay: { active: true, at: lastT, end: false } } },
          }));
          const batch = createPendingFeedBatch();
          const un = feed.listen(ev => recordFeedEvent(batch, ev));
          feed.takeBars({ type: "bars", op: "replace", replay: true, ...sliced, priceFormat: { precision: 4, minMove: 0.0001 } });
          un();
          flushFeedBatch(flushHost, batch, null);
          await new Promise(r => setTimeout(r, 50));
          await waitFrames(4);
          return {
            lastBarTime: lastT,
            anchoredAt: calendar.anchoredAt,
            firstFutureOpen: calendar.future?.kind === "calendar" ? calendar.future.open[0] : null,
            expectedNextBar: sched.open[targetCount],
            calendarCalls,
          };
        },
        async createLongPositionInHistory(entryOffsetFromTail, widthBars) {
          const entryIdx = currentCount - 1 - entryOffsetFromTail;
          const rightIdx = Math.min(currentCount - 1, entryIdx + widthBars);
          const entryTime = feed.bars.time[entryIdx];
          const rightTime = feed.bars.time[rightIdx];
          const entryPrice = feed.bars.close[entryIdx];
          const drawing = {
            id: "pos-fx",
            tool: "long_position",
            paneId: "price",
            points: [
              { time: entryTime, price: entryPrice },
              { time: rightTime, price: entryPrice + 4 },
              { time: rightTime, price: entryPrice - 3 },
            ],
            text: null,
            style: {},
            settings: {},
            visibility: {},
            locked: false,
            visible: true,
          };
          await commit(fakeCtx, "c1", [{ type: "drawing.add", value: drawing }]);
          flushHost.showDrawings();
          controller.select("pos-fx");
          await waitFrames(3);
          const paneRect = view.chart.panes()[0].getHTMLElement().getBoundingClientRect();
          const leftScaleW = view.chart.priceScale("left").width();
          const rightTopPx = view.layer(0).toPixel(drawing.points[1]);
          const rightBotPx = view.layer(0).toPixel(drawing.points[2]);
          const targetLogical = currentCount - 1 + 7;
          const targetTime = view.timeMap.toTime(targetLogical);
          const targetPx = view.layer(0).toPixel({ time: targetTime, price: entryPrice + 4 });
          return {
            startClientX: paneRect.left + leftScaleW + rightTopPx.x,
            startClientY: paneRect.top + (rightTopPx.y + rightBotPx.y) / 2,
            targetClientX: paneRect.left + leftScaleW + targetPx.x,
            targetClientY: paneRect.top + (rightTopPx.y + rightBotPx.y) / 2,
          };
        },
        readPositionRightEdge() {
          const pos = store.getState().charts.c1.chart.document.drawings.g1.find(d => d.id === "pos-fx");
          return {
            rightTime: pos.points[1].time,
            rightLogical: view.timeMap.toLogical(pos.points[1].time),
            lastBarIndex: currentCount - 1,
          };
        },
        async createLongPositionInFutureBlank(entryOffsetFromTail, futureBarsRight) {
          const entryIdx = currentCount - 1 - entryOffsetFromTail;
          const entryTime = feed.bars.time[entryIdx];
          const rightLogical = currentCount - 1 + futureBarsRight;
          const rightTime = view.timeMap.toTime(rightLogical);
          const entryPrice = feed.bars.close[entryIdx];
          const drawing = {
            id: "pos-fx",
            tool: "long_position",
            paneId: "price",
            points: [
              { time: entryTime, price: entryPrice },
              { time: rightTime, price: entryPrice + 4 },
              { time: rightTime, price: entryPrice - 3 },
            ],
            text: null,
            style: {},
            settings: {},
            visibility: {},
            locked: false,
            visible: true,
          };
          await commit(fakeCtx, "c1", [{ type: "drawing.add", value: drawing }]);
          flushHost.showDrawings();
          await waitFrames(2);
          const rightPx = view.layer(0).toPixel(drawing.points[1]);
          return {
            rightTime,
            rightLogical: view.timeMap.toLogical(rightTime),
            lastBarIndex: currentCount - 1,
            rightX: rightPx?.x ?? null,
          };
        },
        async stepForwardOnce() {
          const idx = currentCount;
          currentCount += 1;
          const t = allBars.time[idx];
          const batch = createPendingFeedBatch();
          const un = feed.listen(ev => recordFeedEvent(batch, ev));
          feed.takeBars({
            type: "bars",
            op: "append",
            replay: true,
            time: [t],
            closeTime: [allBars.closeTime[idx]],
            open: [allBars.open[idx]],
            high: [allBars.high[idx]],
            low: [allBars.low[idx]],
            close: [allBars.close[idx]],
            volume: [allBars.volume[idx]],
          });
          un();
          store.setState(s => ({
            charts: { ...s.charts, c1: { ...s.charts.c1, replay: { active: true, at: t, end: false } } },
          }));
          flushFeedBatch(flushHost, batch, null);
          await waitFrames(3);
          const pos = store.getState().charts.c1.chart.document.drawings.g1.find(d => d.id === "pos-fx");
          return {
            stepBarTime: t,
            barCount: feed.bars.time.length,
            rightLogical: view.timeMap.toLogical(pos.points[1].time),
          };
        },
      };
      return {
        liveLast: initialSlice.time[liveLen - 1],
        anchoredAt: calendar.anchoredAt,
        firstFutureOpen: calendar.future?.kind === "calendar" ? calendar.future.open[0] : null,
      };
    };

    // ── Scenario 3: Replay anti-spoiler eye switch + session allowlist ──
    window.__setupScenarioReplayDrawings = async () => {
      resetHarness();
      const step = 3_600_000;
      const start = Date.UTC(2026, 2, 1, 0, 0, 0);
      const barsAll = buildContinuousBars(200, start, step);
      const cutIdx = 80;
      const cutTime = barsAll.time[cutIdx];
      const earlierIdx = 50;
      const earlierTime = barsAll.time[earlierIdx];

      const feed = new ChartFeed();
      feed.takeBars({
        type: "bars", op: "replace", replay: true,
        time: barsAll.time.slice(0, cutIdx + 1),
        closeTime: barsAll.closeTime.slice(0, cutIdx + 1),
        open: barsAll.open.slice(0, cutIdx + 1),
        high: barsAll.high.slice(0, cutIdx + 1),
        low: barsAll.low.slice(0, cutIdx + 1),
        close: barsAll.close.slice(0, cutIdx + 1),
        volume: barsAll.volume.slice(0, cutIdx + 1),
        priceFormat: { precision: 2, minMove: 0.01 },
      });

      const dPast = {
        id: "d-past", tool: "trendline", paneId: "price",
        points: [{ time: barsAll.time[30], price: 100 }, { time: barsAll.time[40], price: 104 }],
        text: null, style: {}, settings: {}, visibility: {}, locked: false, visible: true,
      };
      const dOldFuture = {
        id: "d-old-future", tool: "trendline", paneId: "price",
        points: [{ time: barsAll.time[120], price: 102 }, { time: barsAll.time[140], price: 108 }],
        text: null, style: {}, settings: {}, visibility: {}, locked: false, visible: true,
      };

      const doc = makeDoc({ drawings: { g1: [dPast, dOldFuture] } });
      const layout = withLayoutDefaults({
        arrangement: "1",
        charts: ["c1"],
        active: "c1",
        sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: false },
        favorites: { ...DEFAULT_FAVORITES },
      });
      store.setState({
        charts: {
          c1: {
            chart: { chartId: "c1", revision: 1, drawingGroup: "g1", canUndo: false, canRedo: false, document: doc },
            status: null, indicatorErrors: {}, replay: { active: true, at: cutTime, end: false }, error: null, feed,
            selectedDrawing: null, replayAllowedDrawings: [], focus: null, exchangeZone: "UTC",
            atStart: false, autoScale: true, footprintDegraded: null, heatmapState: null, domBook: null,
          },
        },
        layouts: { p1: layout },
        ui: { p1: newPanelUi(layout) },
      });

      const ctx = {
        routes: {
          fetch: async (path, init) => {
            const body = init?.body ? JSON.parse(init.body) : {};
            if (path === "/charts/commit") {
              const cur = store.getState().charts.c1.chart;
              let list = [...(cur.document.drawings.g1 ?? [])];
              for (const cmd of body.commands) {
                if (cmd.type === "drawing.add") list.push(cmd.value);
                if (cmd.type === "drawing.update") {
                  list = list.map(d => (d.id === cmd.id ? { ...d, ...cmd.patch } : d));
                }
              }
              return {
                ok: true,
                json: async () => ({
                  ...cur,
                  revision: cur.revision + 1,
                  document: { ...cur.document, drawings: { g1: list } },
                }),
              };
            }
            return { ok: true, json: async () => ({}) };
          },
        },
      };

      let view = null;
      const series = new BindingSeriesManager("c1");
      const refreshDrawings = () => {
        if (!view) return;
        series.showDrawings(view, store.getState().ui.p1, []);
      };

      function Scene() {
        const hostRef = useRef(null);
        useEffect(() => {
          const el = hostRef.current;
          view = new ChartView(el, {
            zone: { zone: "UTC", dateOnly: false, showSeconds: false },
            type: "candles",
            format: { precision: 2, minMove: 0.01 },
            colors: chartColors(),
            magnet: false,
            box: null,
            future: { kind: "continuous", step },
          }, feed.bars);
          refreshDrawings();
          const unsub = store.subscribe(() => refreshDrawings());
          return () => {
            unsub();
            series.disposeAll();
            view.dispose();
            view = null;
          };
        }, []);
        return React.createElement(
          TxRoot,
          null,
          React.createElement(
            TxTooltipProvider,
            null,
            React.createElement(
              TxToastProvider,
              null,
              React.createElement(
                "div",
                { style: { position: "relative", width: 880, height: 460 } },
                React.createElement("div", { ref: hostRef, style: { position: "absolute", inset: 0 } }),
                React.createElement(ReplayBar, { ctx, panelId: "p1", chartId: "c1" }),
              ),
            ),
          ),
        );
      }

      reactRoot.render(React.createElement(Scene));
      await waitFrames(4);

      const visibleDrawingIds = () => {
        const layer = view?.layer(0);
        if (!layer) return [];
        const all = store.getState().charts.c1.chart.document.drawings.g1 ?? [];
        return all.filter(d => Boolean(layer.drawing(d.id))).map(d => d.id);
      };

      window.__replayDrawings = {
        visibleDrawingIds,
        layoutFlag: () => store.getState().layouts.p1.replayHideFutureDrawings,
        async addNewFutureDrawing() {
          const dNew = {
            id: "d-new-future", tool: "rect", paneId: "price",
            points: [{ time: barsAll.time[95], price: 101 }, { time: barsAll.time[110], price: 106 }],
            text: null, style: {}, settings: {}, visibility: {}, locked: false, visible: true,
          };
          await commit(ctx, "c1", [{ type: "drawing.add", value: dNew }]);
          await waitFrames(2);
        },
        async dragPastDrawingIntoFuture() {
          await commit(ctx, "c1", [{
            type: "drawing.update",
            id: "d-past",
            patch: { points: [{ time: barsAll.time[100], price: 101 }, { time: barsAll.time[115], price: 105 }] },
          }]);
          await waitFrames(2);
        },
        async reselectEarlierAndStep() {
          feed.takeBars({
            type: "bars", op: "replace", replay: true,
            time: barsAll.time.slice(0, earlierIdx + 1),
            closeTime: barsAll.closeTime.slice(0, earlierIdx + 1),
            open: barsAll.open.slice(0, earlierIdx + 1),
            high: barsAll.high.slice(0, earlierIdx + 1),
            low: barsAll.low.slice(0, earlierIdx + 1),
            close: barsAll.close.slice(0, earlierIdx + 1),
            volume: barsAll.volume.slice(0, earlierIdx + 1),
            priceFormat: { precision: 2, minMove: 0.01 },
          });
          view.setBars(feed.bars, null, { anchorLatest: true });
          receiveChartItem(ctx, "c1", { type: "replay", active: true, at: earlierTime, end: false });
          await waitFrames(2);
          // Step forward 2 bars.
          feed.takeBars({
            type: "bars", op: "append", replay: true,
            time: barsAll.time.slice(earlierIdx + 1, earlierIdx + 3),
            closeTime: barsAll.closeTime.slice(earlierIdx + 1, earlierIdx + 3),
            open: barsAll.open.slice(earlierIdx + 1, earlierIdx + 3),
            high: barsAll.high.slice(earlierIdx + 1, earlierIdx + 3),
            low: barsAll.low.slice(earlierIdx + 1, earlierIdx + 3),
            close: barsAll.close.slice(earlierIdx + 1, earlierIdx + 3),
            volume: barsAll.volume.slice(earlierIdx + 1, earlierIdx + 3),
          });
          view.barsChanged();
          receiveChartItem(ctx, "c1", { type: "replay", active: true, at: barsAll.time[earlierIdx + 2], end: false });
          await waitFrames(3);
        },
        async exitAndReenterReplayEarlier() {
          receiveChartItem(ctx, "c1", { type: "replay", active: false, at: null, end: false });
          await waitFrames(2);
          receiveChartItem(ctx, "c1", { type: "replay", active: true, at: earlierTime, end: false });
          await waitFrames(2);
        },
      };
      return visibleDrawingIds();
    };

    // ── Scenario 5: Object tree click drawing -> select & center-jump ──
    window.__setupScenarioObjectsTree = async () => {
      resetHarness();
      const step = 3_600_000;
      const start = Date.UTC(2026, 0, 1, 0, 0, 0);
      const bars = buildContinuousBars(500, start, step);
      const feed = new ChartFeed();
      feed.takeBars({
        type: "bars", op: "replace", replay: false,
        ...bars,
        priceFormat: { precision: 2, minMove: 0.01 },
        hasMoreBefore: false,
        hasMoreAfter: false,
      });

      const dHist = {
        id: "d-hist", name: "Historical Trend", tool: "trendline", paneId: "price",
        points: [{ time: bars.time[80], price: 100 }, { time: bars.time[100], price: 105 }],
        text: null, style: {}, settings: {}, visibility: {}, locked: false, visible: true,
      };
      const dHline = {
        id: "d-hline", name: "Key Support", tool: "hline", paneId: "price",
        points: [{ time: bars.time[40], price: 98 }],
        text: null, style: {}, settings: {}, visibility: {}, locked: false, visible: true,
      };
      const dHidden = {
        id: "d-hidden", name: "Hidden Trend", tool: "trendline", paneId: "price",
        points: [{ time: bars.time[25], price: 99 }, { time: bars.time[35], price: 102 }],
        text: null, style: {}, settings: {}, visibility: {}, locked: false, visible: false,
      };
      const dFuture = {
        id: "d-future", name: "Future Target", tool: "trendline", paneId: "price",
        points: [{ time: bars.time[350], price: 104 }, { time: bars.time[370], price: 109 }],
        text: null, style: {}, settings: {}, visibility: {}, locked: false, visible: true,
      };

      const doc = makeDoc({ drawings: { g1: [dHist, dHline, dHidden, dFuture] } });
      const layout = withLayoutDefaults({
        arrangement: "1",
        charts: ["c1"],
        active: "c1",
        sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: false },
        favorites: { ...DEFAULT_FAVORITES },
      });
      store.setState({
        charts: {
          c1: {
            chart: { chartId: "c1", revision: 1, drawingGroup: "g1", canUndo: false, canRedo: false, document: doc },
            status: null, indicatorErrors: {}, replay: null, error: null, feed,
            selectedDrawing: null, replayAllowedDrawings: [], focus: null, exchangeZone: "UTC",
            atStart: false, autoScale: true, footprintDegraded: null, heatmapState: null, domBook: null,
          },
        },
        layouts: { p1: layout },
        ui: { p1: newPanelUi(layout) },
      });

      const commitLog = [];
      const ctx = {
        routes: {
          fetch: async (path, init) => {
            const body = init?.body ? JSON.parse(init.body) : {};
            if (path === "/charts/commit") {
              commitLog.push(body.commands);
              const cur = store.getState().charts.c1.chart;
              let list = [...(cur.document.drawings.g1 ?? [])];
              for (const cmd of body.commands) {
                if (cmd.type === "drawing.update") {
                  list = list.map(d => (d.id === cmd.id ? { ...d, ...cmd.patch } : d));
                }
              }
              return {
                ok: true,
                json: async () => ({
                  ...cur,
                  revision: cur.revision + 1,
                  document: { ...cur.document, drawings: { g1: list } },
                }),
              };
            }
            return { ok: true, json: async () => ({}) };
          },
        },
        actions: { call: async () => ({}) },
        streams: { subscribe: async () => ({ close: async () => {} }) },
        platform: { settings: { open: async () => {} } },
      };

      let binding = null;
      function Scene() {
        const canvasRef = useRef(null);
        useEffect(() => {
          binding = new ChartBinding(
            canvasRef.current,
            ctx,
            "c1",
            store.getState().ui.p1,
            {
              openDrawing() {},
              drawingMenu() {},
              chartMenu() {},
              scaleMenu() {},
              toolDone() {},
              crosshair() {},
            },
            () => {},
          );
          const unsub = store.subscribe(state => {
            if (state.ui.p1) binding?.setUi(state.ui.p1);
          });
          return () => {
            unsub();
            binding?.dispose();
            binding = null;
          };
        }, []);
        return React.createElement(
          TxRoot,
          null,
          React.createElement(
            TxTooltipProvider,
            null,
            React.createElement(
              TxToastProvider,
              null,
              React.createElement(
                "div",
                { style: { display: "flex", width: 1120, height: 480 } },
                React.createElement("div", { ref: canvasRef, style: { flex: "1 1 auto", position: "relative", height: "100%" } }),
                React.createElement("div", { style: { width: 280, height: "100%", borderLeft: "1px solid #333" } },
                  React.createElement(ObjectsPanel, { ctx, panelId: "p1" }),
                ),
              ),
            ),
          ),
        );
      }

      reactRoot.render(React.createElement(Scene));
      await new Promise(r => setTimeout(r, 80));
      await waitFrames(5);

      window.__objTree = {
        state() {
          const range = binding?.view?.visibleRange();
          const centerLogical = range ? (range.from + range.to) / 2 : null;
          return {
            selectedStore: store.getState().charts.c1.selectedDrawing,
            selectedLayer: binding?.view?.layer(0)?.focus.selected ?? null,
            range: range ? { from: range.from, to: range.to } : null,
            centerLogical,
            commitLog,
          };
        },
        async enterReplayAtBar200() {
          const cutIdx = 200;
          feed.takeBars({
            type: "bars", op: "replace", replay: true,
            time: bars.time.slice(0, cutIdx + 1),
            closeTime: bars.closeTime.slice(0, cutIdx + 1),
            open: bars.open.slice(0, cutIdx + 1),
            high: bars.high.slice(0, cutIdx + 1),
            low: bars.low.slice(0, cutIdx + 1),
            close: bars.close.slice(0, cutIdx + 1),
            volume: bars.volume.slice(0, cutIdx + 1),
            priceFormat: { precision: 2, minMove: 0.01 },
            hasMoreBefore: false,
            hasMoreAfter: true,
          });
          receiveChartItem(ctx, "c1", { type: "replay", active: true, at: bars.time[cutIdx], end: false });
          await waitFrames(5);
        },
      };
      return window.__objTree.state();
    };

    // ── Scenario 6: AlertDialog placeholder popover cleanup & untitled plot fix ──
    window.__setupScenarioAlertPlaceholders = async () => {
      resetHarness();
      const feed = new ChartFeed();
      feed.takeBars({
        type: "bars", op: "replace", replay: false,
        time: [1_700_000_000_000], closeTime: [1_700_003_600_000],
        open: [100], high: [105], low: [98], close: [102], volume: [50],
        priceFormat: { precision: 2, minMove: 0.01 },
      });
      feed.indicators.set("ind-custom", {
        meta: [
          { id: "", kind: "plot", title: "", style: "line" },
          { id: "   ", kind: "plot", title: "   ", style: "line" },
          { id: "sig", kind: "plot", title: "Signal", style: "line" },
          { id: "fast", kind: "plot", title: "Fast MA", style: "line" },
          { id: "slow", kind: "plot", title: "Slow MA", style: "line" },
          { id: "upper", kind: "plot", title: "Upper Band", style: "line" },
          { id: "lower", kind: "plot", title: "Lower Band", style: "line" },
          { id: "tail", kind: "plot", title: "Tail Signal", style: "line" },
        ],
        values: { "": [10], "   ": [20], sig: [30], fast: [31], slow: [32], upper: [33], lower: [34], tail: [35] },
        colors: {},
        drawings: null,
        barIndexOffset: 0,
        behindChart: false,
        noScale: false,
        received: true,
      });
      const doc = makeDoc({
        indicators: [{ id: "ind-custom", definition: { source: "user", id: "my_ind.py" }, params: {}, paneId: "price", visible: true, styles: {} }],
      });
      const existingAlert = {
        id: "a1",
        revision: 1,
        state: "active",
        outdated: false,
        createdAt: 1_700_000_000_000,
        fireCount: 0,
        target: { kind: "series", instrument: doc.instrument, series: doc.series, chartId: "c1" },
        conditions: [{
          left: { kind: "indicator", definition: { source: "user", id: "my_ind.py" }, params: {}, output: "sig" },
          op: "greater",
          right: { kind: "value", value: 0 },
        }],
        frequency: "once",
        expiresAt: null,
        message: "Alert: ",
        name: "My Alert",
        channels: { toast: true, sound: false, mobile: false },
      };
      const layout = withLayoutDefaults({
        arrangement: "1",
        charts: ["c1"],
        active: "c1",
        sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: false },
        favorites: { ...DEFAULT_FAVORITES },
      });
      store.setState({
        charts: {
          c1: {
            chart: { chartId: "c1", revision: 1, drawingGroup: "g1", canUndo: false, canRedo: false, document: doc },
            status: null, indicatorErrors: {}, replay: null, error: null, feed,
            selectedDrawing: null, replayAllowedDrawings: [], focus: null, exchangeZone: "UTC",
            atStart: false, autoScale: true, footprintDegraded: null, heatmapState: null, domBook: null,
          },
        },
        alerts: { a1: existingAlert },
        layouts: { p1: layout },
        ui: { p1: newPanelUi(layout) },
        watchlists: {},
        catalog: [],
        health: { pine: { state: "ok", reason: null }, alertStore: { state: "ok", reason: null } },
      });

      const ctx = {
        routes: {
          fetch: async path => {
            if (path === "/sounds/list") return { ok: true, json: async () => ({ sounds: [] }) };
            return { ok: true, json: async () => ({}) };
          },
        },
        actions: { call: async () => ({}) },
        workspace: { identity: { get: () => ({ workspaceId: "w1" }) } },
      };

      reactRoot.render(
        React.createElement(
          TxRoot,
          null,
          React.createElement(
            TxTooltipProvider,
            null,
            React.createElement(
              TxToastProvider,
              null,
              React.createElement(AlertDialog, { ctx, panelId: "p1", chartId: "c1", alertId: "a1" }),
            ),
          ),
        ),
      );
      await waitFrames(4);
      return true;
    };

    waitFrames(2).then(() => { window.__ready = true; });
  </script></body></html>`;

  beforeAll(async () => {
    cacheDir = mkdtempSync(join(tmpdir(), "vite-chart-canvas-reg-"));
    server = await createServer({
      root: webRoot,
      configFile: join(webRoot, "vite.config.ts"),
      logLevel: "silent",
      optimizeDeps: { entries: [] },
      cacheDir,
      plugins: [{
        name: "chart-canvas-regression-harness",
        configureServer(dev) {
          dev.middlewares.use("/__chart_canvas_reg__", async (req, res) => {
            res.setHeader("Content-Type", "text/html");
            res.end(await dev.transformIndexHtml(req.originalUrl!, harnessHtml));
          });
        },
      }],
      server: { host: "127.0.0.1", port: 0, fs: { allow: [repoRoot] } },
    });
    await server.listen();
    const addr = server.httpServer!.address();
    if (!addr || typeof addr === "string") throw new Error("Expected TCP server address");
    origin = `http://127.0.0.1:${addr.port}`;
    browser = await chromium.launch({ headless: true });
    context = await browser.newContext({ viewport: { width: 1280, height: 760 } });
  }, 60_000);

  afterAll(async () => {
    await context?.close();
    await browser?.close();
    await server?.close();
    try {
      rmSync(cacheDir, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
    } catch {
      // Windows Vite/esbuild temp cleanup tolerance.
    }
  }, 60_000);

  async function openHarness() {
    const page = await context.newPage();
    const errors: string[] = [];
    page.on("pageerror", err => errors.push(`pageerror: ${String(err)}`));
    page.on("console", msg => {
      if (msg.type() === "error") errors.push(`console.error: ${msg.text()}`);
    });
    await page.goto(`${origin}/__chart_canvas_reg__`);
    await page.waitForFunction(() => (window as unknown as { __ready?: boolean }).__ready === true, undefined, { timeout: 15_000 });
    return { page, errors };
  }

  it("1 & 4: keeps main candles + volume visible with aligned firstRow & true autoScale across 10k replay exit, zoom in/out, keep-center timeframe switch, barcolor, and replaceMain", async () => {
    const { page, errors } = await openHarness();
    const initial = await page.evaluate(() => (window as unknown as { __setupScenario10k(): Promise<Record<string, unknown>> }).__setupScenario10k());
    expect(initial.aligned).toBe(true);
    expect(initial.candlePixels as number, JSON.stringify(initial)).toBeGreaterThan(200);
    expect(initial.volPixels as number, JSON.stringify(initial)).toBeGreaterThan(50);

    // Enter replay at bar 2000, manually turn OFF autoScale, then exit replay preserving historical viewport.
    await page.evaluate(async () => {
      const api = (window as unknown as { __s10k: { enterReplayAt(i: number): Promise<void>; disableAutoScaleManually(): void } }).__s10k;
      await api.enterReplayAt(2000);
      api.disableAutoScaleManually();
    });
    const beforeExit = await page.evaluate(() => (window as unknown as { __s10k: { checkInvariant(): Record<string, unknown> } }).__s10k.checkInvariant());
    expect(beforeExit.autoScaleView).toBe(false);
    expect(beforeExit.autoScaleStore).toBe(false);
    expect(beforeExit.aligned).toBe(true);

    await page.evaluate(() => (window as unknown as { __s10k: { exitReplay(): Promise<void> } }).__s10k.exitReplay());
    const afterExit = await page.evaluate(() => (window as unknown as { __s10k: { checkInvariant(): Record<string, unknown> } }).__s10k.checkInvariant());
    expect(afterExit.barCount).toBe(10_000);
    expect(afterExit.aligned).toBe(true);
    expect(afterExit.mainFirstTime).toBe(afterExit.expectedFirstTime);
    expect(afterExit.autoScaleView).toBe(true);
    expect(afterExit.autoScaleStore).toBe(true);
    const exitRange = afterExit.range as { from: number; to: number };
    expect(exitRange.from).toBeLessThan(2100);
    expect(exitRange.to).toBeLessThan(2300);
    expect(afterExit.firstRow as number).toBeLessThanOrEqual(exitRange.from);
    expect(afterExit.candlePixels as number, JSON.stringify({ beforeExit, afterExit })).toBeGreaterThan(200);
    expect(afterExit.volPixels as number, JSON.stringify({ beforeExit, afterExit })).toBeGreaterThan(50);

    // Real wheel zoom IN and zoom OUT over canvas: candles must NEVER disappear.
    const box = (await page.locator("#canvas-host").boundingBox())!;
    const cx = box.x + box.width * 0.45;
    const cy = box.y + box.height * 0.45;
    await page.mouse.move(cx, cy);
    for (let i = 0; i < 4; i++) {
      await page.mouse.wheel(0, -240);
      await page.waitForTimeout(40);
    }
    const afterZoomIn = await page.evaluate(() => (window as unknown as { __s10k: { checkInvariant(): Record<string, unknown> } }).__s10k.checkInvariant());
    expect(afterZoomIn.aligned).toBe(true);
    const zoomInRange = afterZoomIn.range as { from: number; to: number };
    expect(zoomInRange.to - zoomInRange.from).toBeLessThan(exitRange.to - exitRange.from);
    expect(afterZoomIn.candlePixels as number).toBeGreaterThan(200);

    for (let i = 0; i < 7; i++) {
      await page.mouse.wheel(0, 320);
      await page.waitForTimeout(40);
    }
    const afterZoomOut = await page.evaluate(() => (window as unknown as { __s10k: { checkInvariant(): Record<string, unknown> } }).__s10k.checkInvariant());
    expect(afterZoomOut.aligned).toBe(true);
    const zoomOutRange = afterZoomOut.range as { from: number; to: number };
    expect(zoomOutRange.to - zoomOutRange.from).toBeGreaterThan(zoomInRange.to - zoomInRange.from);
    expect(afterZoomOut.candlePixels as number).toBeGreaterThan(100);

    // Scenario 4: large-span timeframe change keep-center (1h -> 15m, 10k bars) + barcolor + replaceMain at firstRow > 0.
    const tfInfo = await page.evaluate(() => (window as unknown as { __s10k: { switchTimeframeKeepCenter(): Promise<{ targetIndex: number }> } }).__s10k.switchTimeframeKeepCenter());
    const afterTf = await page.evaluate(() => (window as unknown as { __s10k: { checkInvariant(): Record<string, unknown> } }).__s10k.checkInvariant());
    expect(afterTf.aligned).toBe(true);
    const tfRange = afterTf.range as { from: number; to: number };
    expect(Math.abs((tfRange.from + tfRange.to) / 2 - tfInfo.targetIndex)).toBeLessThan(5);
    expect(afterTf.candlePixels as number).toBeGreaterThan(200);

    await page.evaluate(() => (window as unknown as { __s10k: { testBarColorsAndReplaceMainAtTail(): Promise<void> } }).__s10k.testBarColorsAndReplaceMainAtTail());
    const afterRestyle = await page.evaluate(() => (window as unknown as { __s10k: { checkInvariant(): Record<string, unknown> } }).__s10k.checkInvariant());
    expect(afterRestyle.firstRow as number).toBeGreaterThan(0);
    expect(afterRestyle.aligned).toBe(true);
    expect(afterRestyle.candlePixels as number).toBeGreaterThan(200);

    expect(errors).toEqual([]);
    await page.close();
  }, 45_000);

  it("2: re-anchors non-24/7 FX calendar on 3h / 3d / 20d backward replay re-selects and keeps future long-position right edge rock-solid across steps", async () => {
    const { page, errors } = await openHarness();

    // 2A: 1h FX chart -> re-select 3 hours earlier, then 3 days earlier (~72 trading hours) -> step forward across bars.
    await page.evaluate(() => (window as unknown as { __setupScenarioFxPosition(opts: { timeframe: string }): Promise<unknown> }).__setupScenarioFxPosition({ timeframe: "1h" }));
    const re3h = await page.evaluate(() => (window as unknown as { __fx: { reselectReplayAt(n: number): Promise<Record<string, number>> } }).__fx.reselectReplayAt(257));
    expect(re3h.anchoredAt).toBe(re3h.lastBarTime);
    expect(re3h.firstFutureOpen).toBe(re3h.expectedNextBar);

    const re3d = await page.evaluate(() => (window as unknown as { __fx: { reselectReplayAt(n: number): Promise<Record<string, number>> } }).__fx.reselectReplayAt(188));
    expect(re3d.anchoredAt).toBe(re3d.lastBarTime);
    expect(re3d.firstFutureOpen).toBe(re3d.expectedNextBar);

    const dragCoords = await page.evaluate(() => (window as unknown as {
      __fx: { createLongPositionInHistory(a: number, b: number): Promise<{ startClientX: number; startClientY: number; targetClientX: number; targetClientY: number }> };
    }).__fx.createLongPositionInHistory(10, 5));
    // Real Playwright mouse drag of the long position's right edge into the future blank area.
    await page.mouse.move(dragCoords.startClientX, dragCoords.startClientY);
    await page.mouse.down();
    await page.mouse.move(dragCoords.targetClientX, dragCoords.targetClientY, { steps: 6 });
    await page.mouse.up();
    await page.waitForTimeout(80);
    const pos1h = await page.evaluate(() => (window as unknown as {
      __fx: { readPositionRightEdge(): { rightTime: number; rightLogical: number; lastBarIndex: number } };
    }).__fx.readPositionRightEdge());
    expect(pos1h.rightLogical).toBeGreaterThan(pos1h.lastBarIndex);
    for (let step = 0; step < 6; step++) {
      const next = await page.evaluate(() => (window as unknown as { __fx: { stepForwardOnce(): Promise<{ rightLogical: number }> } }).__fx.stepForwardOnce());
      expect(next.rightLogical).toBeCloseTo(pos1h.rightLogical, 6);
    }

    // 2B: 1d FX chart -> re-select 20 trading days earlier (previously masked by 50-bar blindspot) -> step forward 5 days across weekend.
    await page.evaluate(() => (window as unknown as { __setupScenarioFxPosition(opts: { timeframe: string }): Promise<unknown> }).__setupScenarioFxPosition({ timeframe: "1d" }));
    const re20d = await page.evaluate(() => (window as unknown as { __fx: { reselectReplayAt(n: number): Promise<Record<string, number>> } }).__fx.reselectReplayAt(100));
    expect(re20d.anchoredAt).toBe(re20d.lastBarTime);
    expect(re20d.firstFutureOpen).toBe(re20d.expectedNextBar);

    const pos1d = await page.evaluate(() => (window as unknown as { __fx: { createLongPositionInFutureBlank(a: number, b: number): Promise<{ rightLogical: number; lastBarIndex: number }> } }).__fx.createLongPositionInFutureBlank(3, 6));
    expect(pos1d.rightLogical).toBeGreaterThan(pos1d.lastBarIndex);
    for (let step = 0; step < 5; step++) {
      const next = await page.evaluate(() => (window as unknown as { __fx: { stepForwardOnce(): Promise<{ rightLogical: number }> } }).__fx.stepForwardOnce());
      expect(next.rightLogical).toBeCloseTo(pos1d.rightLogical, 6);
    }

    expect(errors).toEqual([]);
    await page.close();
  }, 45_000);

  it("3: hides pre-existing future drawings by default, allows current-session created/dragged future drawings across re-select & step, toggles with layout persistence, and resets on exit", async () => {
    const { page, errors } = await openHarness();
    const initialIds = await page.evaluate(() => (window as unknown as { __setupScenarioReplayDrawings(): Promise<string[]> }).__setupScenarioReplayDrawings());
    expect(initialIds).toEqual(["d-past"]);

    const toolbar = page.getByRole("toolbar", { name: "Replay" });
    const eyeBtn = toolbar.getByRole("button", { name: "Show pre-existing future drawings", exact: true });
    await eyeBtn.waitFor({ timeout: 5_000 });
    expect(await eyeBtn.getAttribute("aria-pressed")).toBe("true");

    // Create a brand new drawing in future blank space & drag an existing drawing into future blank space.
    await page.evaluate(async () => {
      const api = (window as unknown as { __replayDrawings: { addNewFutureDrawing(): Promise<void>; dragPastDrawingIntoFuture(): Promise<void> } }).__replayDrawings;
      await api.addNewFutureDrawing();
      await api.dragPastDrawingIntoFuture();
    });
    const afterSessionEdits = await page.evaluate(() => (window as unknown as { __replayDrawings: { visibleDrawingIds(): string[] } }).__replayDrawings.visibleDrawingIds());
    expect(afterSessionEdits).toEqual(["d-past", "d-new-future"]);

    // Re-selecting an earlier replay bar and stepping forward keeps session drawings visible and old future drawing hidden.
    await page.evaluate(() => (window as unknown as { __replayDrawings: { reselectEarlierAndStep(): Promise<void> } }).__replayDrawings.reselectEarlierAndStep());
    const afterReselect = await page.evaluate(() => (window as unknown as { __replayDrawings: { visibleDrawingIds(): string[] } }).__replayDrawings.visibleDrawingIds());
    expect(afterReselect).toEqual(["d-past", "d-new-future"]);

    // Click eye button to turn anti-spoiler OFF: pre-existing future drawing appears and preference persists in Layout.
    await eyeBtn.click();
    const eyeOffBtn = toolbar.getByRole("button", { name: "Hide pre-existing future drawings", exact: true });
    await eyeOffBtn.waitFor({ timeout: 5_000 });
    expect(await eyeOffBtn.getAttribute("aria-pressed")).toBe("false");
    expect(await page.evaluate(() => (window as unknown as { __replayDrawings: { layoutFlag(): boolean } }).__replayDrawings.layoutFlag())).toBe(false);
    expect(await page.evaluate(() => (window as unknown as { __replayDrawings: { visibleDrawingIds(): string[] } }).__replayDrawings.visibleDrawingIds())).toEqual([
      "d-past", "d-old-future", "d-new-future",
    ]);

    // Turn anti-spoiler back ON, exit replay, and re-enter replay earlier: session allowlist is cleared so d-new-future is now hidden.
    await eyeOffBtn.click();
    await eyeBtn.waitFor({ timeout: 5_000 });
    await page.evaluate(() => (window as unknown as { __replayDrawings: { exitAndReenterReplayEarlier(): Promise<void> } }).__replayDrawings.exitAndReenterReplayEarlier());
    expect(await page.evaluate(() => (window as unknown as { __replayDrawings: { visibleDrawingIds(): string[] } }).__replayDrawings.visibleDrawingIds())).toEqual([]);

    expect(errors).toEqual([]);
    await page.close();
  }, 45_000);

  it("5: selects and centers historical drawings from ObjectsPanel while keeping hline stationary, ignoring hidden/replay-spoiler rows, and stopping action button propagation", async () => {
    const { page, errors } = await openHarness();
    const initial = await page.evaluate(() => (window as unknown as { __setupScenarioObjectsTree(): Promise<{ centerLogical: number }> }).__setupScenarioObjectsTree());
    expect(initial.centerLogical).toBeGreaterThan(350);

    const tree = page.getByRole("tree", { name: "Object tree" });
    const histRow = tree.getByRole("treeitem", { name: /Historical Trend/ });
    const hlineRow = tree.getByRole("treeitem", { name: /Key Support/ });
    const hiddenRow = tree.getByRole("treeitem", { name: /Hidden Trend/ });
    const futureRow = tree.getByRole("treeitem", { name: /Future Target/ });

    // 1. Clicking visible historical trendline selects it in both store & canvas layer and centers viewport on midpoint (bar 90).
    await histRow.click();
    await page.waitForTimeout(100);
    const afterHist = await page.evaluate(() => (window as unknown as { __objTree: { state(): { selectedStore: string; selectedLayer: string; centerLogical: number } } }).__objTree.state());
    expect(afterHist.selectedStore).toBe("d-hist");
    expect(afterHist.selectedLayer).toBe("d-hist");
    expect(await histRow.getAttribute("aria-selected")).toBe("true");
    expect(Math.abs(afterHist.centerLogical - 90)).toBeLessThan(6);

    // 2. Clicking hline selects it WITHOUT jumping the viewport away from bar ~90.
    await hlineRow.click();
    await page.waitForTimeout(80);
    const afterHline = await page.evaluate(() => (window as unknown as { __objTree: { state(): { selectedStore: string; selectedLayer: string; centerLogical: number } } }).__objTree.state());
    expect(afterHline.selectedStore).toBe("d-hline");
    expect(afterHline.selectedLayer).toBe("d-hline");
    expect(Math.abs(afterHline.centerLogical - afterHist.centerLogical)).toBeLessThan(1);

    // 3. Clicking hidden drawing row neither selects nor jumps.
    await hiddenRow.click();
    await page.waitForTimeout(80);
    const afterHidden = await page.evaluate(() => (window as unknown as { __objTree: { state(): { selectedStore: string; centerLogical: number } } }).__objTree.state());
    expect(afterHidden.selectedStore).toBe("d-hline");
    expect(Math.abs(afterHidden.centerLogical - afterHline.centerLogical)).toBeLessThan(1);

    // 4. Clicking an action button on Future Target stops propagation (locks drawing without jumping to bar 360).
    await futureRow.hover();
    await futureRow.getByRole("button", { name: "Lock", exact: true }).click();
    await page.waitForTimeout(80);
    const afterLock = await page.evaluate(() => (window as unknown as { __objTree: { state(): { selectedStore: string; centerLogical: number; commitLog: unknown[][] } } }).__objTree.state());
    expect(afterLock.selectedStore).toBe("d-hline");
    expect(Math.abs(afterLock.centerLogical - afterHline.centerLogical)).toBeLessThan(1);
    expect(afterLock.commitLog).toContainEqual([{ type: "drawing.update", id: "d-future", patch: { locked: true } }]);

    // 5. Selecting Future Target in live mode, then entering replay with anti-spoiler ON must clear stale selection,
    //    clicking the hidden row must NOT select or jump, and locking it must NOT leak it onto the replay canvas.
    await futureRow.click();
    await page.waitForTimeout(80);
    const beforeEnterReplay = await page.evaluate(() => (window as unknown as { __objTree: { state(): { selectedStore: string | null; selectedLayer: string | null } } }).__objTree.state());
    expect(beforeEnterReplay.selectedStore).toBe("d-future");
    expect(beforeEnterReplay.selectedLayer).toBe("d-future");

    await page.evaluate(() => (window as unknown as { __objTree: { enterReplayAtBar200(): Promise<void> } }).__objTree.enterReplayAtBar200());
    const beforeReplayClick = await page.evaluate(() => (window as unknown as { __objTree: { state(): { selectedStore: string | null; selectedLayer: string | null; centerLogical: number } } }).__objTree.state());
    expect(beforeReplayClick.selectedStore).toBeNull();
    expect(beforeReplayClick.selectedLayer).toBeNull();
    expect(await futureRow.getAttribute("data-hidden")).not.toBeNull();
    await futureRow.click();
    await page.waitForTimeout(80);
    const afterReplayClick = await page.evaluate(() => (window as unknown as { __objTree: { state(): { selectedStore: string | null; centerLogical: number } } }).__objTree.state());
    expect(afterReplayClick.selectedStore).toBeNull();
    expect(Math.abs(afterReplayClick.centerLogical - beforeReplayClick.centerLogical)).toBeLessThan(1);

    // Toggling Lock on the replay-hidden future drawing in ObjectsPanel must NOT unhide/spoil it.
    await futureRow.hover();
    await futureRow.getByRole("button", { name: "Unlock", exact: true }).click();
    await page.waitForTimeout(80);
    expect(await futureRow.getAttribute("data-hidden")).not.toBeNull();

    expect(errors).toEqual([]);
    await page.close();
  }, 45_000);

  it("6: renders AlertDialog Insert placeholder popover without non-clickable chevron/mask and formats untitled plots as {{plot_N}} instead of {{plot(\"\")}}", async () => {
    const { page, errors } = await openHarness();
    await page.evaluate(() => (window as unknown as { __setupScenarioAlertPlaceholders(): Promise<boolean> }).__setupScenarioAlertPlaceholders());

    const trigger = page.getByRole("button", { name: "Insert placeholder", exact: true });
    await trigger.waitFor({ timeout: 5_000 });
    await trigger.click();

    const menu = page.locator(".chart-placeholder-menu");
    await menu.waitFor({ timeout: 5_000 });

    // Zero bottom chevron cue, zero wrapper fade mask, native overflow-y: auto.
    expect(await page.locator(".chart-placeholder-more").count()).toBe(0);
    expect(await page.locator(".chart-placeholder-wrap").count()).toBe(0);
    const menuStyles = await menu.evaluate(el => {
      const cs = getComputedStyle(el);
      return {
        overflowY: cs.overflowY,
        maskImage: cs.maskImage || cs.webkitMaskImage || "none",
      };
    });
    expect(menuStyles.overflowY).toBe("auto");
    expect(menuStyles.maskImage).toBe("none");

    // No {{plot("")}} anywhere; untitled plots show Plot 1 -> {{plot_0}} and Plot 2 -> {{plot_1}} without duplicate secondary buttons.
    const menuText = await menu.textContent();
    expect(menuText).not.toContain('{{plot("")}}');
    expect(menuText).not.toContain('{{plot("   ")}}');
    expect(menuText).toContain("Plot 1");
    expect(menuText).toContain("{{plot_0}}");
    expect(menuText).toContain("Plot 2");
    expect(menuText).toContain("{{plot_1}}");
    expect(menuText).toContain('{{plot("Signal")}}');

    const plot1Row = menu.locator(".chart-placeholder-row", { hasText: "Plot 1" });
    expect(await plot1Row.locator(".chart-placeholder-alt").count()).toBe(0);

    // Popover inside modal AlertDialog must scroll natively via mouse wheel (not blocked by Dialog's react-remove-scroll).
    const beforeScroll = await menu.evaluate(el => ({
      scrollTop: el.scrollTop,
      scrollHeight: el.scrollHeight,
      clientHeight: el.clientHeight,
    }));
    expect(beforeScroll.scrollHeight).toBeGreaterThan(beforeScroll.clientHeight);
    const menuBox = (await menu.boundingBox())!;
    await page.mouse.move(menuBox.x + menuBox.width / 2, menuBox.y + menuBox.height / 2);
    await page.mouse.wheel(0, 260);
    await page.waitForTimeout(80);
    const afterWheelDown = await menu.evaluate(el => el.scrollTop);
    expect(afterWheelDown).toBeGreaterThan(0);

    await page.mouse.wheel(0, -260);
    await page.waitForTimeout(80);
    const afterWheelUp = await menu.evaluate(el => el.scrollTop);
    expect(afterWheelUp).toBeLessThan(afterWheelDown);

    // Clicking Plot 1 inserts {{plot_0}} into the message textarea cleanly.
    await plot1Row.locator(".chart-placeholder-btn").click();
    const textarea = page.locator("textarea").first();
    expect(await textarea.inputValue()).toBe("Alert: {{plot_0}}");

    expect(errors).toEqual([]);
    await page.close();
  }, 45_000);
});
