import { describe, expect, it, vi } from "vitest";
import { ContractError, type ModuleContext } from "@talyx/sdk";
import { buildEquityFigure, normalizeRunRow, normalizeRunSummary, normalizeWork, strategyApi, usable, type RunSettings, type RunSettingsView } from "./api";
import { STATS, work } from "./fixtures";
import { paramsLine, settingName } from "./names";
import { dataToText, formatOrderPrice, instrumentCostColumns } from "./Results";
import { rebalanceRowStatus } from "./Holdings";
import { runNoteSummary } from "./RunsDock";
import { exitLabel } from "./TradesTable";
import { differing, leveragePatch, showsCostField } from "./Settings";
import { mergeRun, pruneRunForView, stored_of } from "./StrategyPage";
import { costsText, keyNumbers, lookaheadText } from "./Work";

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
});
