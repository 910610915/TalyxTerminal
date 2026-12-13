import { describe, expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import { buildEquityFigure, normalizeRunRow, normalizeRunSummary, normalizeWork, strategyApi, type RunSettings, type RunSettingsView } from "./api";
import { STATS, work } from "./fixtures";
import { paramsLine, settingName } from "./names";
import { dataToText } from "./Results";
import { runNoteSummary } from "./RunsDock";
import { exitLabel } from "./TradesTable";
import { differing } from "./Settings";
import { mergeRun, stored_of } from "./StrategyPage";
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
});
