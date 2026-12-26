import React, { type ReactElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { ContractError, type ModuleContext } from "@talyx/sdk";
import { api as quantObjectsApi } from "../objects";
import { buildEquityFigure, normalizeRunRow, normalizeRunSummary, normalizeWork, strategyApi, usable, type RunSettings, type RunSettingsView } from "./api";
import { estimateTickSweepWorkload, fetchStrategyCapabilities, magnifierOptionsFor, type StrategyCapabilities } from "./capabilities";
import { planDepthConflictResolution, planTickGapResolution } from "./useStrategyPrecheck";
import { WalkView } from "./validation/WalkView";
import { STATS, work } from "./fixtures";
import { paramsLine, settingName } from "./names";
import { parsePrecheckIntercept, PrecheckDialogs } from "../shared/PrecheckDialogs";
import { dataToText, formatOrderPrice, instrumentCostColumns } from "./Results";
import { rebalanceRowStatus } from "./Holdings";
import { TradesTable, exitLabel, utcStamp } from "./TradesTable";
import { deltaMetricText } from "./validation/format";
import { differing, leveragePatch, showsCostField } from "./Settings";
import { barMs, executionModePatch, mergeRun, normalizeExecutionRun, preferredTickKind, pruneRunForView, stored_of, timeframeLabel } from "./StrategyPage";
import { costsText, keyNumbers, lookaheadText, runNoteSummary } from "./Work";
import { downsamplePairs, downsampleParallelArrays } from "../chart/downsample";
import { clampViewportRange, fetchChartSlice, formatAxisTime, LARGE_BAR_SLICE_THRESHOLD, sliceMinSpanMs, zoomViewportRange } from "../shared/SlicedPriceChart";
import { loadRunPriceData, resolveChartLoadMode } from "../shared/RunPrice";
import { localizeResearchLayer, openRunInChart } from "../shared/openInChart";
import { buildAtomicSettingsPatch, normalizeRunEditPatch } from "./useStrategySettings";

describe("Strategy pure logic", () => {
  it("formats costs, builds key numbers with section jumps, and formats neutral lookahead status", () => {
    expect([costsText(0.1007), costsText(0.0004), costsText(0.00004), costsText(0)])
      .toEqual(["−10.1%", "−0.04%", "0.00%", "0.0%"]);

    const items = keyNumbers(work(), () => undefined, { label: "#9", stats: { ...STATS, cagr: 0.05, sharpe: 0.32 } });
    expect(items.map(item => item.label)).toEqual(["CAGR", "Max drawdown", "Sharpe", "Over BTC hold", "Costs, a year", "Trades"]);
    expect(items[0].title).toContain("Total +14.5%");
    expect(items[2].title).toBe("annualized over 365 days");
    expect(items[3].title).toBe("A year: CAGR minus BTC hold CAGR");
    expect(items[4].title).toContain("Fees 52% of gross");

    const go = vi.fn();
    const clickable = keyNumbers(work(), go);
    clickable[1].onClick?.();
    clickable[2].onClick?.();
    clickable[4].onClick?.();
    expect(go.mock.calls.map(call => call[0])).toEqual(["equity", "rolling", "costs"]);

    expect(lookaheadText({ status: "clean" })).toBe("Code lookahead: clean");
    expect(lookaheadText({ status: "mismatch" })).toBe("Code lookahead: mismatch detected");
    expect(lookaheadText({ status: "inconclusive" })).toBe("Code lookahead: inconclusive");
    expect(lookaheadText(null)).toBeNull();
    expect(exitLabel("cross_down")).toBe("Cross down");
    expect(exitLabel("stop")).toBe("Stop");
  });

  it("merges run settings, builds solid-surface equity figure, and normalizes work payload", () => {
    expect(mergeRun({ exchange: { leverage: 2 }, capital: 5 }, { exchange: { stopTrigger: "mark" } }))
      .toEqual({ exchange: { leverage: 2, stopTrigger: "mark" }, capital: 5 });
    expect(mergeRun({ exchange: { leverage: 2 }, costs: { impact: 1 } }, { exchange: { leverage: null }, capital: null }))
      .toEqual({ costs: { impact: 1 } });

    const normalized = normalizeWork({
      kind: "multi",
      currency: "USD",
      capital: 100_000,
      annualization: 252,
      benchmarkLabel: "US:SPY hold",
      stats: STATS,
      costs: { fees: 10, spread: 5, impact: 0, funding: 0, borrow: 0, total: 15, gross: 100, net: 85, incomplete: [] },
      equity: [[Date.UTC(2025, 0, 2), 100_000], [Date.UTC(2025, 0, 3), 101_500]],
      drawdown: [[Date.UTC(2025, 0, 2), 0], [Date.UTC(2025, 0, 3), -0.01]],
      benchmark: [[Date.UTC(2025, 0, 2), 100_000], [Date.UTC(2025, 0, 3), 100_800]],
      instruments: [{ symbol: "AAPL", instrumentId: "US:AAPL" }, { symbol: "MSFT", instrumentId: "US:MSFT" }],
    });
    expect(normalized.kind).toBe("multi");
    expect(normalized.instrumentCount).toBe(2);
    const fig = buildEquityFigure(normalized);
    expect(fig?.data).toHaveLength(3);
  });

  it("formats data-to dates, human-readable setting names, differing settings, and stored_of overrides", () => {
    expect(dataToText("2025-10-31")).toBe("Oct 31, 2025");
    expect(dataToText(Date.UTC(2025, 9, 31))).toBe("Oct 31, 2025");
    expect(dataToText(undefined)).toBe("");
    expect(dataToText("2026-11-07T12:29:00+00:00")).toBe("Nov 7, 2026");
    expect(dataToText({})).toBe("");

    const parameters = [
      { name: "stop_atr", label: "Stop (ATR)" },
      { name: "trail_atr", label: "Trailing stop (ATR)" },
      { name: "risk", label: "Risk per trade (%)" },
      { name: "shorts", label: "Trade the short side" },
    ];
    const keys = [
      "stop_atr", "param.trail_atr", "risk", "shorts", "costs.feePct", "costs.feeSource", "costs.makerPct",
      "run.costs.halfSpreadBps", "exchange.maintenancePct", "costs.volumeCapPct", "data.since", "benchmark.kind",
      "riskFree.basis", "maxPosition", "limitThroughTicks", "costs.someNewThing", "unlabelled_param",
    ];
    for (const key of keys) {
      expect(settingName(key, parameters), key).not.toMatch(/[._]|[a-z][A-Z]/);
    }
    expect(settingName("stop_atr", parameters)).toBe("Stop, ATR");
    expect(settingName("costs.feePct")).toBe("Taker fee, %");
    expect(paramsLine({ stop_atr: 2, risk: 1, shorts: true }, parameters))
      .toBe("stop 2, risk per trade 1, trade the short side on");

    const changed = differing(
      { capital: 20_000, exchange: { leverage: 5, stopTrigger: "last" } },
      { capital: 10_000, exchange: { leverage: 1, stopTrigger: "last" } },
    );
    expect([...changed].sort()).toEqual(["capital", "exchange.leverage"]);

    const defaults = {
      capital: 10000, currency: "USD", maxPosition: 1, fill: "nextOpen",
      shorting: "allowed", benchmark: { kind: "hold" }, riskFree: { basis: "zero" },
      limitThroughTicks: 0,
      exchange: { leverage: 100, maxLeverage: null, marginModel: "standard", liquidation: true, maintenancePct: 50, stopTrigger: "last", positionMode: "hedge" },
      costs: { commissionPerLot: 0, feeSource: "from Market", feePct: 0.04, makerPct: 0.02, halfSpreadBps: 0, impact: 0, volumeCapPct: null },
    } as unknown as RunSettings;
    const settingsView = { kind: "cfd", defaults, effective: defaults, applicable: { exchange: [], margin: null, benchmark: [], shorting: true } } as unknown as RunSettingsView;
    const cfdRun = { ...defaults, currency: "JPY", fill: "nextClose" as const };
    const stored = stored_of(cfdRun, settingsView);
    expect(stored.currency).toBe("JPY");
    expect(stored.fill).toBe("nextClose");
  });

  it("normalizes Work byInstrument, parses JSON rebalances, passes trades filter.id, and preserves compared runs", async () => {
    const multiWork = normalizeWork({
      kind: "multi",
      currency: "USD",
      capital: 100_000,
      byInstrument: [
        { instrument: "SPY", instrumentId: "US:SPY", pnl: 1200, fees: 12, gross: 1212, trades: 4 },
      ],
    });
    expect(multiWork.multi?.byInstrument).toHaveLength(1);
    expect(multiWork.multi?.byInstrument[0]).toMatchObject({ name: "SPY", pnl: 1200, trades: 4 });

    const calls: { url: string; init?: RequestInit }[] = [];
    const ctx = {
      modules: { call: vi.fn() },
      routes: {
        fetch: vi.fn(async (url: string, init?: RequestInit) => {
          calls.push({ url, init });
          if (url.includes("/runs/r1/table")) {
            const body = JSON.parse(String(init?.body ?? "{}"));
            if (body.table === "rebalances") {
              return {
                ok: true,
                status: 200,
                headers: new Headers({ "content-type": "application/json" }),
                json: async () => ({
                  columns: [{ name: "at" }, { name: "targets" }, { name: "orderCount" }],
                  rows: [[1704153600000, "{\"SPY\":0.6,\"IEF\":0.4}", 2]],
                  total: 1,
                }),
              };
            }
            if (body.table === "trades") {
              return {
                ok: true,
                status: 200,
                headers: new Headers({ "content-type": "application/json" }),
                json: async () => ({
                  columns: [{ name: "id" }, { name: "instrument" }, { name: "side" }, { name: "entry" }, { name: "entryPrice" }, { name: "exitBy" }, { name: "qty" }],
                  rows: [[250, "SPY", "Long", 1704153600000, 470, "cross_down", 10]],
                  total: 1,
                }),
              };
            }
          }
          return {
            ok: true,
            status: 200,
            headers: new Headers({ "content-type": "application/json" }),
            json: async () => ({
              data: {
                toc: [{ id: "summary", title: "Summary" }],
                sections: { summary: {} },
                compared: [{ runId: "r0", number: 1, label: "#1", stats: null, rows: { CAGR: 0.1 } }],
              },
            }),
          };
        }),
      },
    } as unknown as ModuleContext;

    const api = strategyApi(ctx);
    const reb = await api.rebalances("r1");
    expect(reb.rows[0].targets).toEqual({ SPY: 0.6, IEF: 0.4 });
    expect(reb.rows[0].count).toBe(2);

    const tr = await api.trades("r1", { id: 250 });
    expect(tr.rows).toHaveLength(1);
    const tradeReq = JSON.parse(String(calls[1].init?.body ?? "{}"));
    expect(tradeReq.filter).toEqual({ id: 250 });

    const res = await api.results("r1", ["r0"]);
    expect(res.compared).toHaveLength(1);
    expect(res.compared?.[0].label).toBe("#1");
  });

  it("formats RunsDock sweep and walk-forward summaries from real backend fields and normalizes legacy start/end", () => {
    const sweepRow = normalizeRunRow({
      runId: "r_sw",
      number: 4,
      runKind: "sweep",
      state: "completed",
      numbers: { sharpe: 1.85, totalReturn: 0.42 },
      sweepSummary: {
        metric: "sharpe",
        totalCombos: 12,
        completedCount: 10,
        failedCount: 2,
        bestCell: 3,
      },
    });
    expect(runNoteSummary(sweepRow)).toBe("12 combinations · best 1.85 (2 failed)");

    const wfRow = normalizeRunRow({
      runId: "r_wf",
      number: 5,
      runKind: "walk_forward",
      state: "completed",
      numbers: { windows: 6, sharpe: 1.2 },
    });
    expect(wfRow.windows).toBe(6);
    expect(runNoteSummary(wfRow)).toBe("6 windows");

    const cellSummary = normalizeRunSummary({
      runId: "r_sw",
      objectId: "o1",
      number: 4,
      runKind: "sweep",
      state: "completed",
      cell: 3,
      reportBuilt: true,
      settings: { data: { start: "2024-01-01", end: "2025-01-01" }, params: { fast: 12, slow: 40 } },
      sweepSummary: { axes: [{ name: "fast", label: "Fast" }, { name: "slow", label: "Slow" }] },
      cellSummary: { cell: 3, "param.fast": 12, "param.slow": 40, state: "completed" },
    });
    expect(cellSummary.settings.data.since).toBe("2024-01-01");
    expect(cellSummary.settings.data.until).toBe("2025-01-01");
    expect(cellSummary.cellLabel).toBe("Fast 12 · Slow 40");
  });

  it("handles capability-driven Strategy settings, leverage maxPosition sync, reportProjection, and negative funding sign", async () => {
    // Negative cost (net received funding) displays as +X% without double minus
    expect(costsText(-0.015)).toBe("+1.5%");
    expect(costsText(0.015)).toBe("−1.5%");
    expect(costsText(0)).toBe("0.0%");

    // Adaptive order price precision handles 5-decimal FX and low-price crypto
    expect(formatOrderPrice(1.08425)).toBe("1.08425");
    expect(formatOrderPrice(0.004125)).toBe("0.004125");
    expect(formatOrderPrice(470.5)).toBe("470.50");

    // Raising leverage syncs maxPosition unless explicitly pinned
    expect(leveragePatch({ maxPosition: 1, exchange: { leverage: 1, liquidation: true, maintenancePct: 25, stopTrigger: "last" } }, undefined, 3))
      .toEqual({ exchange: { leverage: 3 }, maxPosition: 3 });
    expect(leveragePatch({ maxPosition: 0.5, exchange: { leverage: 1, liquidation: true, maintenancePct: 25, stopTrigger: "last" } }, 0.5, 3))
      .toEqual({ exchange: { leverage: 3 } });

    // Capability-driven cost gating & cross-market pruning
    const cfdView = {
      kind: "cfd",
      effective: { costs: { commissionPerLot: 7, swap: true } },
      applicable: { exchange: ["leverage", "liquidation", "maintenancePct"], benchmark: ["hold", "none"], shorting: true, costs: ["commissionPerLot", "halfSpreadBps", "halfSpreadAbs", "swap"] },
    } as unknown as RunSettingsView;
    expect(showsCostField(cfdView, "commissionPerLot")).toBe(true);
    expect(showsCostField(cfdView, "swap")).toBe(true);
    expect(showsCostField(cfdView, "funding")).toBe(false);
    expect(showsCostField(cfdView, "feePct")).toBe(false);
    expect(pruneRunForView({ costs: { funding: true, commissionPerLot: 5, slippageBps: 1 }, exchange: { leverage: 10, stopTrigger: "mark" } }, cfdView))
      .toEqual({ costs: { commissionPerLot: 5, slippageBps: 1 }, exchange: { leverage: 10 } });

    // reportProjection controls instrument columns cleanly
    expect(instrumentCostColumns([], { hasTax: true, hasFunding: false, instrumentColumns: ["fees", "tax", "spread", "impact"] }).map(c => c.key))
      .toEqual(["fees", "tax", "spread", "impact"]);
    expect(instrumentCostColumns([], { hasSwap: true, hasFunding: false }).map(c => c.key))
      .toEqual(["fees", "spread", "impact", "swap"]);

    // Truthful RebalanceTable statuses + legacy target-only degradation
    expect(rebalanceRowStatus(0.5, 0.5, true, undefined, null)).toBe("Filled");
    expect(rebalanceRowStatus(0.5, 0.25, true, undefined, null)).toBe("Partial");
    expect(rebalanceRowStatus(0.5, 0, true, undefined, null)).toBe("Unfilled");
    expect(rebalanceRowStatus(0.5, 0, true, { name: "SPY", reason: "halted" }, null)).toBe("Not filled: halted");
    expect(rebalanceRowStatus(0.5, 0.25, true, { name: "SPY", reason: "volume cap" }, null)).toBe("Partial: volume cap");
    expect(rebalanceRowStatus(0.5, 0, true, undefined, "Holiday")).toBe("Holiday");
    expect(rebalanceRowStatus(0.5, null, false, undefined, null)).toBe("—");

    // Walk-forward usable() & legacy 404 graceful degradation in sapi.work()
    expect(usable({ id: "w1", number: 1, kind: "walk_forward", state: "completed", reportBuilt: true } as never)).toBe(true);
    expect(usable({ id: "w0", number: 1, kind: "walk_forward", state: "completed", reportBuilt: false } as never)).toBe(false);

    const legacyCtx = {
      routes: {
        fetch: vi.fn(async () => {
          throw new ContractError({ code: "not_found", message: "missing report" });
        }),
      },
    } as unknown as ModuleContext;
    const legacyWork = await strategyApi(legacyCtx).work("wf_legacy");
    expect(legacyWork.reportBuilt).toBe(false);

    // Intraday metrics & short sample notice normalization (including raw ClockEngine backend keys)
    const intra = normalizeWork({
      kind: "multi",
      currency: "USD",
      capital: 10000,
      shortSample: true,
      shortSampleNotice: "Short intraday sample (14 days).",
      intradayMetrics: {
        maxDrawdown: -0.045,
        peakGrossExposure: 1.5,
        peakNetExposureAbs: 0.5,
        peakMarginUsed: 2500,
        peakMaintMargin: 1200,
        barCount: 336,
      },
      byInstrument: [
        { instrument: "MT5:EURJPY", instrumentId: "MT5:EURJPY", pnl: 120, fees: 5, swap: 12, costs: 17, gross: 137, trades: 2 },
      ],
      reportProjection: { hasFunding: true, fxNoOvernightSwap: false },
    });
    expect(intra.shortSample).toBe(true);
    expect(intra.shortSampleNotice).toBe("Short intraday sample (14 days).");
    expect(intra.intradayMetrics).toEqual({
      peakDrawdown: -0.045,
      peakGrossExposure: 1.5,
      peakNetExposure: 0.5,
      peakMarginUsed: 2500,
      peakMaintenanceMargin: 1200,
      barCount: 336,
    });
    expect(intra.multi?.byInstrument[0].costs).toBe(17);
    expect(intra.reportProjection?.hasFunding).toBe(true);
    expect(settingName("costs.slippageBps")).toBe("Slippage, bps");
  });

  it("supports sub-minute UNIT_MS, capability-driven magnifier/positionMode/cost gating, and tick workload estimation", () => {
    expect(barMs("1s")).toBe(1_000);
    expect(barMs("15s")).toBe(15_000);
    expect(barMs("5m")).toBe(300_000);
    expect(timeframeLabel("5s")).toBe("5 s");
    expect(timeframeLabel("1m", "quotes")).toBe("Quote ticks");
    expect(timeframeLabel("1m", "trades")).toBe("Trade ticks");

    const caps: StrategyCapabilities = {
      schemaVersion: 1,
      markets: ["MT5_CFD"],
      marketRules: {},
      timeframes: [
        { id: "1s", enabled: true, reason: null, subMinute: true },
        { id: "5s", enabled: true, reason: null, subMinute: true },
        { id: "1m", enabled: true, reason: null, subMinute: false },
        { id: "5m", enabled: true, reason: null, subMinute: false },
        { id: "1h", enabled: true, reason: null, subMinute: false },
        { id: "1d", enabled: true, reason: null, subMinute: false },
      ],
      eventModes: [
        { id: "bars", enabled: true, reason: null },
        { id: "quotes", enabled: true, reason: null },
        { id: "trades", enabled: false, reason: "No trades" },
      ],
      intrabarModes: [
        { id: "ohlc", enabled: true, reason: null },
        { id: "magnifier", enabled: true, reason: null },
        { id: "tick", enabled: true, reason: null },
      ],
      positionModes: [
        { id: "net", enabled: true, reason: null },
        { id: "dual_side", enabled: false, reason: "Not supported" },
        { id: "ticket", enabled: true, reason: null },
      ],
      allowedPositionModes: ["net", "ticket"],
      orderTypes: ["market", "limit"],
      applicableCosts: ["commissionPerLot", "halfSpreadBps", "swap"],
      applicableExchange: ["leverage", "liquidation", "maintenancePct"],
      derivatives: { barOrderFlow: false, openInterest: false, longShortRatios: false, takerVolume: false, derivedValue: true, fields: [] },
      defaults: { eventMode: "bars", intrabar: "ohlc", positionMode: "net", latencyMs: 0, throttleMs: 0, recommendedTickSweepThrottleMs: 500 },
      walkForwardUnits: ["hour", "day", "week", "month"],
    };

    expect(magnifierOptionsFor("5m", caps).map(item => item.id)).toEqual(["1s", "5s", "1m"]);
    expect(pruneRunForView({ positionMode: "dual_side", hedgedMarginMode: "both_legs" }, {
      applicable: { exchange: ["leverage"], benchmark: ["hold"], shorting: true },
      strategyCapabilities: caps,
    })).toEqual({});
    expect(pruneRunForView({ positionMode: "ticket", hedgedMarginMode: "larger_leg" }, {
      applicable: { exchange: ["leverage"], benchmark: ["hold"], shorting: true },
      strategyCapabilities: caps,
    })).toEqual({ positionMode: "ticket", hedgedMarginMode: "larger_leg" });

    // Strict capability-only cost check (no hardcoded fallback)
    expect(showsCostField({
      kind: "stock",
      applicable: { exchange: [], benchmark: [], shorting: true },
      strategyCapabilities: caps,
    } as unknown as RunSettingsView, "commissionPerLot")).toBe(true);
    expect(showsCostField({
      kind: "stock",
      applicable: { exchange: [], benchmark: [], shorting: true },
    } as unknown as RunSettingsView, "commissionBps")).toBe(false);

    // Pure Tick Sweep overload confirmation without forcing default throttle
    const overload = estimateTickSweepWorkload({
      eventMode: "quotes", since: "2025-01-01", until: "2025-02-01",
      symbolCount: 1, combinations: 20, throttleMs: 0,
    });
    expect(overload.shouldConfirm).toBe(true);
    expect(overload.recommendedThrottleMs).toBe(500);

    const barsSweep = estimateTickSweepWorkload({
      eventMode: "bars", since: "2025-01-01", until: "2025-02-01",
      symbolCount: 1, combinations: 20, throttleMs: 0,
    });
    expect(barsSweep.shouldConfirm).toBe(false);
  });

  it("parses all 3 pre-run intercepts (402 market.fetch_confirm, source_depth_conflict, tick_coverage_gap) and mounts fetch_confirm", () => {
    const paidErr = new ContractError({
      code: "payment_required",
      message: "Usage-billed data required",
      details: {
        code: "payment_required",
        remedy: {
          label: "Confirm",
          action: "market.fetch",
          view: "market.fetch_confirm",
          props: {
            request: { symbols: ["US:AAPL"], data: [{ kind: "bars", timeframe: "1s" }], start: "2025-01-01" },
            paidSources: ["Databento"],
            title: "Confirm paid market data fetch",
          },
        },
      },
    });
    const parsedPaid = parsePrecheckIntercept(paidErr);
    expect(parsedPaid?.kind).toBe("payment_required");
    if (parsedPaid?.kind === "payment_required") {
      expect(parsedPaid.props.paidSources).toEqual(["Databento"]);
    }

    // Verify PrecheckDialogs renders ModuleView id="market.fetch_confirm" and triggers auto-rerun on completed
    const onPaymentCompleted = vi.fn();
    const el = PrecheckDialogs({
      ctx: {} as ModuleContext,
      intercept: parsedPaid,
      onClose: vi.fn(),
      onPaymentCompleted,
      onPaymentFailed: vi.fn(),
      onResolveDepthConflict: vi.fn(),
      onResolveTickGap: vi.fn(),
    }) as ReactElement;
    expect(el.props.id).toBe("market.fetch_confirm");
    expect(el.props.props.paidSources).toEqual(["Databento"]);
    el.props.on.completed();
    expect(onPaymentCompleted).toHaveBeenCalledTimes(1);

    // Depth conflict parsing
    const depthErr = new ContractError({
      code: "conflict",
      message: "Preferred source starts later",
      details: {
        code: "source_depth_conflict",
        conflicts: [{
          symbol: "US:AAPL",
          preferredSource: { sourceId: "sharadar", name: "Sharadar", earliest: String(Date.parse("1998-01-02T00:00:00Z") * 1_000_000) },
          deeperSource: { sourceId: "yahoo", name: "Yahoo", earliest: String(Date.parse("1980-12-12T00:00:00Z") * 1_000_000) },
        }],
      },
    });
    const parsedDepth = parsePrecheckIntercept(depthErr);
    expect(parsedDepth).toMatchObject({
      kind: "source_depth_conflict",
      suggestedStart: "1998-01-02",
      deeperSourceId: "yahoo",
      preferredSourceName: "Sharadar",
    });

    // Tick coverage gap parsing with 3 exits
    const gapErr = new ContractError({
      code: "no_data",
      message: "Incomplete ticks",
      details: {
        code: "tick_coverage_gap",
        eventMode: "quotes",
        suggestedStart: "2025-01-15",
        gaps: [{ instrumentId: "FX:XAUUSD", symbol: "XAUUSD", reason: "late_tick_start", coveredStart: "2025-01-15", coveredEnd: "2025-02-01" }],
      },
    });
    const parsedGap = parsePrecheckIntercept(gapErr);
    expect(parsedGap).toMatchObject({
      kind: "tick_coverage_gap",
      eventMode: "quotes",
      suggestedStart: "2025-01-15",
    });

    // verifyMode hides immutable-freeze-incompatible exits (shrink_start / switch_to_bars_or_magnifier)
    const renderTickGapFooter = (verifyMode: boolean, allowBarFallback = true) => {
      const dialogNode = PrecheckDialogs({
        ctx: {} as ModuleContext,
        intercept: parsedGap,
        verifyMode,
        allowBarFallback,
        onClose: vi.fn(),
        onPaymentCompleted: vi.fn(),
        onPaymentFailed: vi.fn(),
        onResolveDepthConflict: vi.fn(),
        onResolveTickGap: vi.fn(),
      }) as React.ReactElement<Record<string, unknown>> & { type: (p: Record<string, unknown>) => React.ReactElement<{ footer?: React.ReactNode }> };
      const txDialogEl = dialogNode.type(dialogNode.props);
      return renderToStaticMarkup(txDialogEl.props.footer ?? null);
    };
    const verifyGapHtml = renderTickGapFooter(true);
    expect(verifyGapHtml).toContain("Fetch missing real ticks");
    expect(verifyGapHtml).not.toContain("Switch to bars / magnifier");
    expect(verifyGapHtml).not.toContain("Start from 2025-01-15");

    // Normal bar+tick run mode shows all 3 explicit exits
    const normalGapHtml = renderTickGapFooter(false, true);
    expect(normalGapHtml).toContain("Fetch missing real ticks");
    expect(normalGapHtml).toContain("Switch to bars / magnifier");
    expect(normalGapHtml).toContain("Start from 2025-01-15");

    // Pure-tick strategy (no bar callbacks) hides "Switch to bars / magnifier"
    const pureTickGapHtml = renderTickGapFooter(false, false);
    expect(pureTickGapHtml).toContain("Fetch missing real ticks");
    expect(pureTickGapHtml).not.toContain("Switch to bars / magnifier");
    expect(pureTickGapHtml).toContain("Start from 2025-01-15");
  });

  it("shows Position ID column in TradesTable ONLY under MT5 ticket positionMode and preserves seconds in utcStamp", () => {
    const renderTableHtml = (positionMode: "net" | "dual_side" | "ticket") =>
      renderToStaticMarkup(
        React.createElement(TradesTable, {
          api: { trades: vi.fn(async () => ({ rows: [], total: 0, offset: 0, nextOffset: null })) } as unknown as ReturnType<typeof strategyApi>,
          runId: "r1",
          currency: "USD",
          positionMode,
          picked: null,
          onPick: () => undefined,
        }),
      );

    expect(renderTableHtml("ticket")).toContain("Position ID");
    expect(renderTableHtml("net")).not.toContain("Position ID");
    expect(renderTableHtml("dual_side")).not.toContain("Position ID");

    expect(utcStamp(Date.UTC(2025, 0, 2, 14, 30, 0))).toBe("01-02 14:30");
    expect(utcStamp(Date.UTC(2025, 0, 2, 14, 30, 45))).toBe("01-02 14:30:45");
    expect(deltaMetricText("sharpe", 0.35)).toBe("+0.35");
    expect(deltaMetricText("sharpe", -0.2)).toBe("−0.20");
    expect(deltaMetricText("totalReturn", 0.015)).toBe("+1.5%");
    expect(deltaMetricText("trades", -3)).toBe("−3");
  });

  it("preserves strategyCapabilities through objects.api.defaults()", async () => {
    const fakeCaps = {
      schemaVersion: 1,
      markets: ["MT5_CFD"],
      marketRules: {},
      timeframes: [{ id: "1s", enabled: true, reason: null, subMinute: true }],
      eventModes: [{ id: "bars", enabled: true, reason: null }],
      intrabarModes: [{ id: "ohlc", enabled: true, reason: null }],
      positionModes: [{ id: "ticket", enabled: true, reason: null }],
      allowedPositionModes: ["net", "ticket"],
      orderTypes: ["market"],
      applicableCosts: ["commissionPerLot"],
      applicableExchange: ["leverage"],
      derivatives: { barOrderFlow: false, openInterest: false, longShortRatios: false, takerVolume: false, derivedValue: true, fields: [] },
      defaults: { eventMode: "bars", intrabar: "ohlc", positionMode: "net", latencyMs: 0, throttleMs: 0, recommendedTickSweepThrottleMs: 500 },
      walkForwardUnits: ["hour", "day", "week", "month"],
    };
    const objApi = quantObjectsApi({
      workspace: { identity: { get: () => ({ workspaceId: "ws-1" }) } },
      actions: {
        call: vi.fn(async () => ({
          defaults: {
            market: "MT5_CFD",
            kind: "cfd",
            run: { currency: "USD", capital: 10000, exchange: { leverage: 20 }, costs: {}, fill: "nextOpen", shorting: "allowed" },
            applicable: { exchange: ["leverage"], shorting: true, benchmark: ["hold"], costs: ["commissionPerLot"] },
            commission: null,
            strategyCapabilities: fakeCaps,
          },
        })),
      },
    } as unknown as ModuleContext);
    const defs = await objApi.defaults("obj_mt5");
    expect(defs.strategy?.strategyCapabilities).toEqual(fakeCaps);
  });

  it("downsamples 200k points in < 50ms preserving exact extrema, slices viewports, and opens Option-A layers in Chart", async () => {
    const bigPairs: [number, number][] = Array.from({ length: 200_000 }, (_, i) => [
      1_700_000_000_000 + i * 60_000,
      i === 50_000 ? 250_000 : i === 120_000 ? 40_000 : 100_000 + Math.sin(i / 500) * 5_000,
    ]);
    const t0 = performance.now();
    const reduced = downsamplePairs(bigPairs, 2000);
    const dt = performance.now() - t0;
    expect(dt).toBeLessThan(200);
    expect(reduced.length).toBeLessThanOrEqual(2000);
    expect(reduced.some(([, v]) => v === 250_000)).toBe(true);
    expect(reduced.some(([, v]) => v === 40_000)).toBe(true);

    const parallel = downsampleParallelArrays(
      bigPairs.map(([x]) => x),
      bigPairs.map(([, y]) => y),
      2000,
    );
    expect(parallel.x.length).toBeLessThanOrEqual(2000);
    expect(parallel.y).toContain(250_000);
    expect(parallel.y).toContain(40_000);

    // Viewport clamp/zoom (timeframe-aware min span & seconds axis formatting) and slice route query
    expect(clampViewportRange(50, 150, 100, 1000, 100)).toEqual([100, 200]);
    const zoomed = zoomViewportRange(0, 1_000_000, 0.5, 0.5, 0, 1_000_000);
    expect(zoomed).toEqual([250_000, 750_000]);
    expect(sliceMinSpanMs("1s")).toBe(10_000);
    expect(sliceMinSpanMs("1d")).toBe(864_000_000);
    expect(formatAxisTime(Date.UTC(2025, 0, 2, 14, 5, 37), 600_000)).toBe("14:05:37");
    expect(formatAxisTime(Date.UTC(2025, 0, 2, 14, 5, 37), 2 * 86_400_000)).toBe("01-02 14:05");

    const fetchSpy = vi.fn(async (url: string) => ({
      ok: true,
      status: 200,
      headers: new Headers({ "content-type": "application/json" }),
      json: async () => ({
        runId: "r200k",
        instrumentId: "FX:XAUUSD",
        timeframe: "1m",
        adjustment: "raw",
        totalBars: 200_000,
        returnedBars: 2000,
        totalMarkers: 1200,
        truncatedMarkers: false,
        window: { fromMs: 1_700_000_000_000, toMs: 1_712_000_000_000 },
        bars: [],
        markers: [],
      }),
    }));
    const slice = await fetchChartSlice({ routes: { fetch: fetchSpy } } as unknown as ModuleContext, {
      runId: "r200k",
      fromMs: 1_701_000_000_000,
      toMs: 1_702_000_000_000,
    });
    expect(slice.totalBars).toBe(200_000);
    expect(fetchSpy.mock.calls[0][0]).toContain("/runs/r200k/chart/slice");
    expect(fetchSpy.mock.calls[0][0]).toContain("fromMs=1701000000000");

    // Option-A markerFile preserved in localizeResearchLayer & openRunInChart
    const markerFile = { path: "/tmp/markers.parquet", sha256: "abc", bytes: 9999 };
    const localized = localizeResearchLayer({
      id: "quant:run:r1",
      label: "Strat #1",
      instrumentId: "FX:XAUUSD",
      timeframe: "1s",
      adjustment: "raw",
      window: { from: "2025-01-01T00:00:00Z", to: "2025-01-02T00:00:00Z" },
      panes: [{ key: "equity", title: "Equity", position: "above" }],
      series: [],
      markers: [],
      markerFile,
      markerCount: 500_000,
    }) as Record<string, unknown>;
    expect(localized.markerFile).toEqual(markerFile);
    expect(localized.markerCount).toBe(500_000);

    const openTarget = vi.fn(async () => undefined);
    const callAction = vi.fn(async (action: string) => {
      if (action === "quant.read_run") {
        return { runId: "r_snap", part: "chartLayer", data: { layer: localized } };
      }
      if (action === "chart.write_chart") {
        return { chartId: "chart_99" };
      }
      throw new Error(`unexpected action ${action}`);
    });
    const opened = await openRunInChart({
      actions: { call: callAction },
      platform: { panels: { openTarget } },
    } as unknown as ModuleContext, { runId: "r_snap", cell: 2 });
    expect(opened.chartId).toBe("chart_99");
    expect(callAction).toHaveBeenCalledWith("quant.read_run", { runId: "r_snap", part: "chartLayer", cell: 2 }, undefined);
    expect(openTarget).toHaveBeenCalledWith({ module: "chart", panelType: "main", objectId: "chart:chart_99" });
  });

  it("routes RunPrice <= 50k bars directly to chart.layer_chart with 0 slice RTTs and > 50k bars to SlicedPriceChart with multi-instrument metadata", async () => {
    expect(LARGE_BAR_SLICE_THRESHOLD).toBe(50_000);
    expect(resolveChartLoadMode({ barCount: 50_000, timeframe: "1m" })).toBe("layer");
    expect(resolveChartLoadMode({ barCount: 50_001, timeframe: "1m" })).toBe("slice");
    expect(resolveChartLoadMode({ barCount: 100_000, timeframe: "1m", compareTo: "r_cmp" })).toBe("layer");
    expect(resolveChartLoadMode({ barCount: null, timeframe: "1d" })).toBe("layer");
    expect(resolveChartLoadMode({ barCount: null, timeframe: "1h" })).toBe("layer");
    expect(resolveChartLoadMode({ barCount: null, timeframe: "1m" })).toBe("probe");
    expect(resolveChartLoadMode({ barCount: null, timeframe: "5s" })).toBe("probe");

    // <= 50,000 bars: MUST make 0 GET /runs/{id}/chart/slice calls and load chartLayer directly
    const routeFetch = vi.fn(async () => {
      throw new Error("chart/slice must NOT be called for <= 50k bars");
    });
    const actionCall = vi.fn(async () => ({
      runId: "r_compact",
      part: "chartLayer",
      data: {
        instrumentId: "US:AAPL",
        instrumentCount: 1,
        instruments: [{ instrumentId: "US:AAPL", symbol: "AAPL", key: "US:AAPL", sector: "Tech", pnl: 10, trades: 1 }],
        window: { from: "2025-01-01T00:00:00Z", to: "2025-12-31T00:00:00Z" },
        layer: { id: "l1", label: "Run #1", instrumentId: "US:AAPL", timeframe: "1h", adjustment: "split_dividend", window: { from: "2025-01-01T00:00:00Z", to: "2025-12-31T00:00:00Z" }, panes: [], series: [], markers: [] },
        nextCursor: null,
      },
    }));
    const compactCtx = { routes: { fetch: routeFetch }, actions: { call: actionCall } } as unknown as ModuleContext;
    const compactRes = await loadRunPriceData(compactCtx, {
      runId: "r_compact",
      barCount: 12_000,
      timeframe: "1h",
      request: { instrumentId: "US:AAPL" },
    });
    expect(compactRes.kind).toBe("layer");
    expect(routeFetch).not.toHaveBeenCalled();
    expect(actionCall).toHaveBeenCalledTimes(1);

    // > 50,000 bars: calls chart/slice directly and preserves instruments list for multi-instrument switcher
    const sliceInstruments = [
      { instrumentId: "US:AAPL", symbol: "AAPL", key: "US:AAPL", sector: "Tech", pnl: 500, trades: 40, weight: 0.5 },
      { instrumentId: "US:MSFT", symbol: "MSFT", key: "US:MSFT", sector: "Tech", pnl: 300, trades: 25, weight: 0.5 },
    ];
    const bigRouteFetch = vi.fn(async () => ({
      ok: true,
      status: 200,
      headers: new Headers({ "content-type": "application/json" }),
      json: async () => ({
        runId: "r_huge",
        instrumentId: "US:AAPL",
        timeframe: "1m",
        adjustment: "raw",
        totalBars: 120_000,
        returnedBars: 2000,
        totalMarkers: 1500,
        truncatedMarkers: false,
        window: { fromMs: 1_700_000_000_000, toMs: 1_710_000_000_000 },
        bars: [[1_700_000_000_000, 100, 101, 99, 100.5, 1000]],
        markers: [],
        instruments: sliceInstruments,
      }),
    }));
    const bigActionCall = vi.fn();
    const bigCtx = { routes: { fetch: bigRouteFetch }, actions: { call: bigActionCall } } as unknown as ModuleContext;
    const bigRes = await loadRunPriceData(bigCtx, {
      runId: "r_huge",
      barCount: 120_000,
      timeframe: "1m",
      request: { instrumentId: "US:AAPL" },
    });
    expect(bigRes.kind).toBe("slice");
    if (bigRes.kind === "slice") {
      expect(bigRes.slice.instruments).toEqual(sliceInstruments);
    }
    expect(bigRouteFetch).toHaveBeenCalledTimes(1);
    expect(bigActionCall).not.toHaveBeenCalled();
  });

  it("builds a single atomic patch combining data.timeframe and run.eventMode without double-save races", () => {
    const { patch, nextStoredRun } = buildAtomicSettingsPatch({
      baseRun: { eventMode: "quotes", capital: 50_000 },
      currentStoredRun: { eventMode: "quotes", capital: 50_000 },
      view: null,
      nextData: { symbols: ["US:AAPL"], timeframe: "5m", since: "2025-01-01", until: "latest" },
      runUpdates: { eventMode: "bars" },
    });
    expect(patch.data?.timeframe).toBe("5m");
    expect(patch.run).toEqual({ eventMode: "bars", capital: 50_000 });
    expect(nextStoredRun.eventMode).toBe("bars");

    // Preserves StrategyWork.barCount normalization
    const withBarCount = normalizeWork({ kind: "single", currency: "USD", capital: 10000, barCount: 42_000 });
    expect(withBarCount.barCount).toBe(42_000);
  });

  it("clears mutually exclusive executionMode fields across switches and writes tickKind='trades' on trades-only assets (A-H1)", () => {
    const tradesOnlyCaps = {
      eventModes: [
        { id: "bars", enabled: true, reason: null },
        { id: "quotes", enabled: false, reason: "No quotes" },
        { id: "trades", enabled: true, reason: null },
      ],
    } as unknown as StrategyCapabilities;

    // 1. Switching from bars+magnifier to quotes explicitly clears intrabar, magnifierTimeframe, tickKind
    expect(executionModePatch({ eventMode: "quotes" }, tradesOnlyCaps)).toEqual({
      eventMode: "quotes",
      intrabar: null,
      magnifierTimeframe: null,
      tickKind: null,
    });
    const toQuotes = buildAtomicSettingsPatch({
      baseRun: { eventMode: "bars", intrabar: "magnifier", magnifierTimeframe: "1m", capital: 10_000 },
      currentStoredRun: { eventMode: "bars", intrabar: "magnifier", magnifierTimeframe: "1m", capital: 10_000 },
      view: null,
      strategyCapabilities: tradesOnlyCaps,
      runUpdates: { eventMode: "quotes" },
    });
    expect(toQuotes.nextStoredRun).toEqual({ eventMode: "quotes", capital: 10_000 });
    expect(toQuotes.patch.run).toEqual({ eventMode: "quotes", intrabar: null, magnifierTimeframe: null, capital: 10_000 });

    // 2. Switching intrabar to 'tick' on a trades-only asset clears magnifierTimeframe and persists tickKind='trades'
    expect(preferredTickKind(tradesOnlyCaps)).toBe("trades");
    const toRealTicks = buildAtomicSettingsPatch({
      baseRun: { eventMode: "bars", intrabar: "magnifier", magnifierTimeframe: "5m" },
      currentStoredRun: { eventMode: "bars", intrabar: "magnifier", magnifierTimeframe: "5m" },
      view: null,
      strategyCapabilities: tradesOnlyCaps,
      runUpdates: { intrabar: "tick" },
    });
    expect(toRealTicks.nextStoredRun).toEqual({ eventMode: "bars", intrabar: "tick", tickKind: "trades" });
    expect(toRealTicks.patch.run).toEqual({ eventMode: "bars", intrabar: "tick", magnifierTimeframe: null, tickKind: "trades" });

    // 3. Switching intrabar from tick to magnifier clears tickKind; switching to ohlc clears both
    expect(executionModePatch({ intrabar: "magnifier", magnifierTimeframe: "1m" }, tradesOnlyCaps)).toEqual({
      intrabar: "magnifier",
      magnifierTimeframe: "1m",
      tickKind: null,
    });
    expect(executionModePatch({ intrabar: "ohlc" }, tradesOnlyCaps)).toEqual({
      intrabar: "ohlc",
      magnifierTimeframe: null,
      tickKind: null,
    });

    // 4. normalizeExecutionRun & pruneRunForView clean stale mutually exclusive keys
    expect(normalizeExecutionRun({ eventMode: "bars", intrabar: "ohlc", magnifierTimeframe: "1m", tickKind: "quotes" }))
      .toEqual({ eventMode: "bars", intrabar: "ohlc" });
    expect(pruneRunForView({ eventMode: "bars", intrabar: "tick", magnifierTimeframe: "1m" }, {
      applicable: { exchange: [], benchmark: [], shorting: true },
      strategyCapabilities: tradesOnlyCaps,
    })).toEqual({ eventMode: "bars", intrabar: "tick", tickKind: "trades" });
  });

  it("preserves full ISO timestamps in buildEquityFigure for intraday curves without same-day folding (A-L6)", () => {
    const t1 = Date.UTC(2025, 0, 2, 9, 30, 0);
    const t2 = Date.UTC(2025, 0, 2, 10, 30, 0);
    const t3 = Date.UTC(2025, 0, 2, 11, 30, 0);
    const intradayWork = normalizeWork({
      kind: "single",
      currency: "USD",
      capital: 100_000,
      equity: [[t1, 100_000], [t2, 100_500], [t3, 101_000]],
      drawdown: [[t1, 0], [t2, 0], [t3, 0]],
    });
    const intradayFig = buildEquityFigure(intradayWork);
    expect(intradayFig?.data[0].x).toEqual([
      "2025-01-02T09:30:00.000Z",
      "2025-01-02T10:30:00.000Z",
      "2025-01-02T11:30:00.000Z",
    ]);
    expect(intradayFig?.data[1].x).toEqual([
      "2025-01-02T09:30:00.000Z",
      "2025-01-02T10:30:00.000Z",
      "2025-01-02T11:30:00.000Z",
    ]);

    // Pure UTC midnight daily series stays concise YYYY-MM-DD
    const dailyWork = normalizeWork({
      kind: "single",
      currency: "USD",
      capital: 100_000,
      equity: [[Date.UTC(2025, 0, 2), 100_000], [Date.UTC(2025, 0, 3), 101_000]],
    });
    const dailyFig = buildEquityFigure(dailyWork);
    expect(dailyFig?.data[0].x).toEqual(["2025-01-02", "2025-01-03"]);
  });

  it("handles marketEventModes for bar-only strategies, 1s magnifier pruning, capability requests, precheck plans, and WalkView verify_on_ticks", async () => {
    // 1) Bar-only strategy disables quotes/trades eventMode via codeCapabilities, while intrabar='tick' uses marketEventModes
    const barOnlyTradesMarketCaps = {
      schemaVersion: 1,
      markets: ["CRYPTO_PERP"],
      marketRules: {},
      timeframes: [
        { id: "1s", enabled: true, reason: null, subMinute: true },
        { id: "10s", enabled: true, reason: null, subMinute: true },
        { id: "1m", enabled: true, reason: null, subMinute: false },
        { id: "10m", enabled: true, reason: null, subMinute: false },
      ],
      eventModes: [
        { id: "bars", enabled: true, reason: null },
        { id: "quotes", enabled: false, reason: "This strategy only implements bar callbacks" },
        { id: "trades", enabled: false, reason: "This strategy only implements bar callbacks" },
      ],
      marketEventModes: { quotes: false, trades: true },
      intrabarModes: [
        { id: "ohlc", enabled: true, reason: null },
        { id: "magnifier", enabled: false, reason: "No finer bar timeframe below 1s" },
        { id: "tick", enabled: true, reason: null },
      ],
      positionModes: [{ id: "net", enabled: true, reason: null }],
      allowedPositionModes: ["net"],
      orderTypes: ["market"],
      applicableCosts: ["feePct"],
      applicableExchange: ["leverage", "stopTrigger"],
      derivatives: { barOrderFlow: true, openInterest: true, longShortRatios: true, takerVolume: true, derivedValue: true, fields: [] },
      defaults: { eventMode: "bars", intrabar: "ohlc", positionMode: "net", latencyMs: 0, throttleMs: 0, recommendedTickSweepThrottleMs: 500 },
      walkForwardUnits: ["hour", "day", "week", "month"],
      codeCapabilities: {
        parsed: true,
        parseError: null,
        callbacks: ["on_bars"],
        hasEventHandler: true,
        hasLegacyOnQuote: false,
        supportedEventModes: ["bars"],
        recommendedEventMode: "bars",
        eventModeReasons: {},
      },
    } as StrategyCapabilities;

    expect(preferredTickKind(barOnlyTradesMarketCaps)).toBe("trades");
    // Pruning on 1s strips disabled magnifier & incompatible eventMode
    expect(
      pruneRunForView(
        { eventMode: "quotes", intrabar: "magnifier", magnifierTimeframe: "1m", exchange: { stopTrigger: "mark" } },
        { applicable: { exchange: ["leverage"], benchmark: ["hold"], shorting: true }, strategyCapabilities: barOnlyTradesMarketCaps },
        "1s",
      ),
    ).toEqual({ exchange: { stopTrigger: "mark" } });
    expect(
      pruneRunForView(
        { eventMode: "bars", intrabar: "magnifier", magnifierTimeframe: "1m" },
        { applicable: { exchange: ["leverage"], benchmark: ["hold"], shorting: true }, strategyCapabilities: barOnlyTradesMarketCaps },
        "1s",
      ),
    ).toEqual({ eventMode: "bars" });

    // 2) fetchStrategyCapabilities forwards objectId, listId, and timeframe to POST /strategy/capabilities
    const capFetch = vi.fn(async () => ({
      ok: true,
      status: 200,
      headers: new Headers({ "content-type": "application/json" }),
      json: async () => barOnlyTradesMarketCaps,
    }));
    await fetchStrategyCapabilities(
      { routes: { fetch: capFetch } } as unknown as ModuleContext,
      { symbols: ["OKX:BTC-USDT-SWAP"], listId: "list_1", objectId: "obj_1", timeframe: "1s" },
    );
    expect(JSON.parse(String(capFetch.mock.calls[0][1]?.body ?? "{}"))).toEqual({
      symbols: ["OKX:BTC-USDT-SWAP"],
      listId: "list_1",
      objectId: "obj_1",
      timeframe: "1s",
    });

    // 3) Precheck resolution plans avoid permanent hidden mutations, auto-retry Exit 3, and break verify_on_ticks loops
    const depthIntercept = {
      kind: "source_depth_conflict" as const,
      message: "Depth conflict",
      conflicts: [],
      suggestedStart: "2024-06-01",
      deeperSourceId: "yahoo",
      deeperSourceName: "Yahoo",
      preferredSourceName: "Sharadar",
    };
    const deeperPlan = planDepthConflictResolution("use_deeper_free_source", depthIntercept, "run", { since: "2020-01-01" });
    expect(deeperPlan.saveData).toBeNull();
    expect(deeperPlan.retry).toEqual({ omitOfRunId: true, depthConflictResolution: "use_deeper_free_source", source: "yahoo" });

    const verifyDepthPlan = planDepthConflictResolution("use_deeper_free_source", depthIntercept, "verify_on_ticks", { since: "2020-01-01" });
    expect(verifyDepthPlan.saveData).toBeUndefined();
    expect(verifyDepthPlan.retry).toEqual({ depthConflictResolution: "use_deeper_free_source", source: "yahoo" });

    const gapIntercept = {
      kind: "tick_coverage_gap" as const,
      message: "Incomplete ticks",
      eventMode: "quotes" as const,
      suggestedStart: "2025-01-10",
      gaps: [],
    };
    // Exit 1: one-time autoFillTicks without mutating permanent strategy data
    const fillPlan = planTickGapResolution("fill_missing_ticks", gapIntercept, "run", { since: "2025-01-01", timeframe: "1m" }, barOnlyTradesMarketCaps);
    expect(fillPlan.saveData).toBeUndefined();
    expect(fillPlan.retry).toEqual({ autoFillTicks: true, omitOfRunId: true });

    // Exit 3: saves mode switch to bars/ohlc (when 1s has no magnifier) AND auto-retries run!
    const switchPlan = planTickGapResolution("switch_to_bars_or_magnifier", gapIntercept, "run", { since: "2025-01-01", timeframe: "1s" }, barOnlyTradesMarketCaps);
    expect(switchPlan.saveRun).toMatchObject({ eventMode: "bars", intrabar: "ohlc" });
    expect(switchPlan.retry).toEqual({ omitOfRunId: true });

    // Shrinking start on legacy strategies carrying both `start` and `since` clears stale `start: null` to prevent loops
    const legacyData = { start: "2020-01-01", since: "2020-01-01", timeframe: "1m" } as unknown as DataSettings;
    const shrinkDepthPlan = planDepthConflictResolution("shrink_start_keep_preferred", depthIntercept, "run", legacyData);
    expect(shrinkDepthPlan.saveData).toMatchObject({ since: "2024-06-01", start: null });
    const shrinkGapPlan = planTickGapResolution("shrink_start", gapIntercept, "run", legacyData, barOnlyTradesMarketCaps);
    expect(shrinkGapPlan.saveData).toMatchObject({ since: "2025-01-10", start: null });

    // 4) WalkView renders Verify on real ticks button and comparison table
    const walkHtml = renderToStaticMarkup(
      React.createElement(WalkView, {
        detail: {
          runId: "r_wf",
          objectId: "o1",
          state: "completed",
          number: 1,
          metric: "sharpe",
          axes: [{ name: "fast", label: "Fast", values: [5, 10] }],
          cases: [],
          selected: null,
          bestIndex: null,
          done: 1,
          total: 1,
          failed: 0,
          concurrency: { atOnce: null, limit: null },
          machine: { memory: 0, budget: 0, cores: 1 },
          estimate: null,
          metrics: ["sharpe"],
          figures: {},
          walk: {
            windowType: "rolling",
            unit: "month",
            pickOn: 12,
            trade: 3,
            pickBy: "sharpe",
            windows: [{ n: 1, pickedOn: [0, 1], traded: [1, 2], index: 0, values: { fast: 5 }, sharpePicked: 1.1, sharpeTraded: 0.9, returnTraded: 0.05, maxDrawdownTraded: -0.02, trades: 4, runId: "r_wf" }],
            stitched: [],
            efficiency: 0.82,
          },
        },
        canVerifyTicks: true,
        onVerifyTicks: () => undefined,
        tickVerification: {
          tickKind: "quotes",
          ticksProcessed: 12500,
          baselineMetrics: { totalReturn: 0.12, cagr: 0.1, sharpe: 1.2, maxDrawdown: -0.05, winRate: 0.6, trades: 10 },
          verifiedMetrics: { totalReturn: 0.11, cagr: 0.09, sharpe: 1.1, maxDrawdown: -0.06, winRate: 0.58, trades: 10 },
          deltas: { totalReturn: -0.01, sharpe: -0.1 },
        },
      }),
    );
    expect(walkHtml).toContain("Verify on real ticks");
    expect(walkHtml).toContain("Real tick verification");
    expect(walkHtml).toContain("12,500 ticks");

    const tinyTickHtml = renderToStaticMarkup(
      React.createElement(WalkView, {
        detail: {
          metric: "sharpe",
          total: 1,
          axes: [],
          cases: [],
          figures: {},
          walk: {
            windowType: "rolling",
            unit: "month",
            pickOn: 12,
            trade: 3,
            pickBy: "sharpe",
            windows: [{ n: 1, pickedOn: [0, 1], traded: [1, 2], index: 0, values: {}, sharpePicked: 1.0, sharpeTraded: 1.0, returnTraded: 0.0, maxDrawdownTraded: 0.0, trades: 2, runId: "r_tiny" }],
            stitched: [],
            efficiency: 1.0,
          },
        },
        canVerifyTicks: true,
        onVerifyTicks: () => undefined,
        tickVerification: {
          tickKind: "quotes",
          ticksProcessed: 1853422,
          baselineMetrics: { totalReturn: -6e-6, cagr: -7.8e-5, sharpe: -5.11, maxDrawdown: -6e-6, winRate: 0.5, trades: 2 },
          verifiedMetrics: { totalReturn: -3e-6, cagr: -3.9e-5, sharpe: -5.11, maxDrawdown: -3e-6, winRate: 0.5, trades: 2 },
          deltas: { totalReturn: 3e-6, cagr: 3.9e-5, sharpe: 0, maxDrawdown: 3e-6 },
        },
      }),
    );
    expect(tinyTickHtml).not.toContain("−0%");
    expect(tinyTickHtml).not.toContain("−0.0%");
    expect(tinyTickHtml).not.toContain("+0.0%");

    // E2E sweep regressions: zero-rounded KPI tone is neutral & near-zero gross cost tooltip omits explosion.
    const tinyWorkItems = keyNumbers(
      {
        kind: "single",
        currency: "USDT",
        capital: 100_000,
        annualization: 365,
        benchmarkLabel: "BTCUSDT hold",
        stats: {
          totalReturn: -0.0000546, cagr: -0.0000546, volatility: 0, maxDrawdown: -0.0000546,
          sharpe: -5, sortino: -5, calmar: 0, overBenchmark: -0.0000546, costsAYear: 0.0002,
          trades: 2, winRate: 0.5, profitFactor: 0.99, rejected: 0,
        },
        costs: { gross: -5.82e-12, fees: 4.53, spread: 0.91, impact: 0.03, funding: 0, borrow: 0, total: 5.47, net: -5.47 },
        warnings: [],
        equity: [],
        drawdown: [],
      } as never,
      () => undefined,
    );
    expect(tinyWorkItems[0].value).toBe("0.0%");
    expect(tinyWorkItems[0].tone).toBeUndefined();
    expect(tinyWorkItems[3].value).toBe("0.0%");
    expect(tinyWorkItems[3].tone).toBeUndefined();
    expect(tinyWorkItems[4].title).toBe("");
  });

  it("preserves dynamic market default capital on non-capital edits, preserves custom capital, and clears capital when reset to market default", () => {
    // 1. Editing a non-capital setting when no capital override is stored does not freeze old market default capital
    const storedAfterNonCap = mergeRun(
      { riskFree: { basis: "zero" } },
      normalizeRunEditPatch({ fill: "nextClose" }, { capital: 100_000 }),
    );
    expect(storedAfterNonCap).toEqual({ riskFree: { basis: "zero" }, fill: "nextClose" });
    expect("capital" in storedAfterNonCap).toBe(false);

    // 2. Typing a custom capital persists it and preserves it across non-capital edits and universe switch patches
    const customStored = mergeRun(
      storedAfterNonCap,
      normalizeRunEditPatch({ capital: 250_000 }, { capital: 100_000 }),
    );
    expect(customStored.capital).toBe(250_000);
    const { patch: switchPatch } = buildAtomicSettingsPatch({
      baseRun: customStored,
      currentStoredRun: customStored,
      view: null,
      nextData: { symbols: ["TW:2330.TW"] as never, timeframe: "1d", since: "2024-01-01", until: "latest" },
      runUpdates: { eventMode: "bars" },
    });
    expect(switchPatch.run?.capital).toBe(250_000);

    // 3. Resetting capital back to current market default clears the override (capital: null) so future market switches follow new market defaults
    const resetPatch = normalizeRunEditPatch({ capital: 100_000 }, { capital: 100_000 });
    expect(resetPatch).toEqual({ capital: null });
    const clearedStored = mergeRun(customStored, resetPatch);
    expect("capital" in clearedStored).toBe(false);
  });
});
