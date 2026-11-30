import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

vi.mock("@talyx/sdk", async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  TxSheet: ({ children, footer }: { children: unknown; footer: unknown }) =>
    createElement("div", null, children as never, footer as never),
}));

import { FailedBlock, FailureLocals } from "./strategy/FailedBlock";
import { TradesTable } from "./allocation/ThisPeriod";
import { ExtractSheet } from "./notebook/ExtractSheet";
import type { StrategyRun } from "./strategy/api";

describe("Block 3 frontend fixes", () => {
  it("treats null-line strategy failure as engine failure instead of rendering 'line null'", () => {
    const run = {
      id: "r1",
      number: 4,
      state: "failed",
      failure: {
        stage: "run",
        inEngine: false,
        line: null,
        file: null,
        function: null,
        sourceLine: null,
        error: "Margin call exceeded",
        cause: "Margin call exceeded",
        locals: [],
        simulatedAt: null,
        instrument: null,
        tradesBefore: 0,
        equityBefore: 10000,
      },
    } as unknown as StrategyRun;
    const html = renderToStaticMarkup(
      createElement(FailedBlock, { run, onLine: () => undefined, onRetry: () => undefined }),
    );
    expect(html).not.toContain("line null");
    expect(html).toContain("Stopped inside the engine");
    const localsHtml = renderToStaticMarkup(createElement(FailureLocals, { run }));
    expect(localsHtml).toContain("No frame of your code on the stack");
  });

  it("computes actual net exposure in allocation TradesTable instead of hardcoding 100%", () => {
    const html = renderToStaticMarkup(
      createElement(TradesTable, {
        lead: "Target",
        groups: ["Equity", "Bond"],
        capital: 100000,
        costBps: { Equity: 5, Bond: 5 },
        rows: [
          { asset: "SPY", group: "Equity", weight: 0.4, drifted: 0.3, riskShare: 0.7 },
          { asset: "IEF", group: "Bond", weight: 0.2, drifted: 0.2, riskShare: 0.3 },
        ],
      }),
    );
    expect(html).toContain("50%");
    expect(html).toContain("60%");
    expect(html).not.toContain(">100%<");
  });

  it("extracts notebook object using internal kind value decoupled from translated label", () => {
    const html = renderToStaticMarkup(
      createElement(ExtractSheet, {
        open: true,
        count: 1,
        total: 1,
        kind: "strategy",
        onKind: () => undefined,
        preview: {
          code: "x = 1",
          notTaken: [],
          heldOutFrom: null,
          dataSettings: {
            runs: [],
            libraryInputs: [],
            universe: null,
            symbols: ["AAPL"],
            timeframe: "1d",
            since: "2024-01-01",
            until: null,
            heldOutStudied: false,
            conflicts: [],
            found: true,
          },
        },
        failure: null,
        onClose: () => undefined,
        onCreate: () => undefined,
      }),
    );
    expect(html).toContain("Create strategy");
  });
});
