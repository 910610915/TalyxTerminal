import { describe, expect, it, vi } from "vitest";
import { ContractError, type Json, type ModuleContext } from "@talyx/sdk";
import { libraryApi, type ImportPreviewView } from "./api";
import { deleteBlockReason, extractConflictRefs } from "./ArchiveSheet";
import { bindingLabel, ownerLabel } from "./format";
import {
  buildPreviewRequest,
  canAdvanceStep1,
  canAdvanceStep2,
  defaultSnapshotName,
  initialWizardState,
  unresolvedImportIssues,
} from "./ImportWizard";
import { buildValuesQuery } from "./ItemValues";
import { buildDownstreamOptions, tabsFor } from "./LibraryItem";
import { clampSplit, neighbour } from "./LibraryPage";
import { formatSnapshotMeta, KIND_LABEL } from "./LibraryTable";
import { openRunInChart } from "../shared/openInChart";

function fakeContext(
  callImpl: (name: string, input: Json) => Promise<Json>,
  fetchImpl?: (path: string, init?: RequestInit) => Promise<Response>,
): ModuleContext {
  return {
    actions: {
      call: callImpl as ModuleContext["actions"]["call"],
      handle: () => undefined,
    },
    routes: {
      fetch: (fetchImpl ?? (() => Promise.resolve(new Response("{}")))) as ModuleContext["routes"]["fetch"],
      websocket: () => ({} as WebSocket),
    },
  } as unknown as ModuleContext;
}

describe("Passive Library pure helpers", () => {
  it("shows reference owners and one-based binding positions without rewriting parameter names", () => {
    expect(ownerLabel("run")).toBe("Research run");
    expect(ownerLabel("allocation")).toBe("Allocation");
    expect(ownerLabel("snapshot")).toBe("Snapshot");
    expect(bindingLabel("pool:0")).toBe("Pool item 1");
    expect(bindingLabel("multi_factor:2")).toBe("Factor input 3");
    expect(bindingLabel("tabular_ml:10")).toBe("Model input 11");
    expect(bindingLabel("libraryInput:MA:20")).toBe("Library input MA:20");
    expect(bindingLabel("pick:risk")).toBe("Code parameter risk");
  });

  it("computes tabs, downstream targets, keyboard navigation, split clamping, and metadata", () => {
    expect(KIND_LABEL).toEqual({
      signal: "Signal",
      strategy_returns: "Strategy returns",
      allocation: "Allocation",
    });

    expect(tabsFor({ kind: "signal", versions: 2 }).map(tab => tab.id)).toEqual(["overview", "values", "versions"]);
    expect(tabsFor({ kind: "allocation", versions: 1 }).map(tab => tab.label)).toContain("Weights");

    expect(buildDownstreamOptions("signal", 2).map(o => o.target)).toEqual([
      { kind: "signal", mode: "multi_factor" },
      { kind: "strategy" },
      { kind: "notebook" },
    ]);
    expect(buildDownstreamOptions("strategy_returns", 1).map(o => o.target)).toEqual([
      { kind: "allocation" },
      { kind: "notebook" },
    ]);
    expect(buildDownstreamOptions("allocation", 3).map(o => o.target)).toEqual([
      { kind: "strategy" },
      { kind: "notebook" },
    ]);

    expect(
      formatSnapshotMeta({
        itemId: "i1",
        name: "Alpha",
        kind: "strategy_returns",
        createdAt: 0,
        updatedAt: 0,
        latestVersion: 2,
        latestVersionId: "sv_2",
        versionCount: 2,
        refCount: 1,
        rowCount: 252,
        currency: "USD",
        calendarId: "XNYS",
        netOfCost: true,
        stateLabel: "v2",
        attention: false,
      }),
    ).toBe("Strategy returns · USD · XNYS · Net of cost");

    const ids = ["a", "b", "c"];
    expect(neighbour(ids, "b", 1)).toBe("c");
    expect(neighbour(ids, "b", -1)).toBe("a");
    expect(neighbour(ids, "c", 1)).toBe("c");
    expect(neighbour(ids, "a", -1)).toBe("a");

    expect(clampSplit(1200, 5000)).toBeLessThanOrEqual(1200 - 480);
    expect(clampSplit(1200, 10)).toBeGreaterThanOrEqual(300);
  });

  it("builds read_library_values queries with asOf, date, order, symbols, and cursor", () => {
    expect(
      buildValuesQuery({
        date: "2024-06-14",
        asOf: "2024-06-14T07:00:00Z",
        order: "top",
        symbolText: "000001.SZ, 600519.SH",
        cursor: "50",
        limit: 50,
      }),
    ).toEqual({
      date: "2024-06-14",
      asOf: "2024-06-14T07:00:00Z",
      order: "top",
      symbols: ["000001.SZ", "600519.SH"],
      cursor: "50",
      limit: 50,
    });

    expect(buildValuesQuery({ date: "", asOf: "", order: "", symbolText: "", cursor: null })).toEqual({ limit: 50 });
  });

  it("enforces ref-protected deletion blocks and extracts conflict refs from ContractError", () => {
    expect(deleteBlockReason([])).toBe("");
    expect(
      deleteBlockReason([
        { versionId: "sv_1", version: 1, ownerId: "o1", workspaceId: "ws", ownerKind: "strategy", ownerName: "Strat", bindingKind: "libraryInputs:sig" },
      ]),
    ).toBe("Referenced by 1 object; switch or remove that reference first.");

    const conflict = new ContractError({
      code: "conflict",
      message: "still referenced",
      execution: "failed",
      effects: "none",
      details: {
        refs: [{ versionId: "sv_1", version: 1, ownerId: "o2", workspaceId: "ws2", ownerKind: "allocation", ownerName: "Core", bindingKind: "pool:0" }],
      },
    });
    expect(extractConflictRefs(conflict)).toHaveLength(1);
    expect(extractConflictRefs(conflict)[0].ownerName).toBe("Core");
    expect(extractConflictRefs(new Error("other"))).toEqual([]);
  });
});

describe("3-Step CSV/Parquet Import Wizard helpers & API dispatch", () => {
  it("validates Step 1 & Step 2 fields, derives default names, and tracks unresolved PIT symbols", () => {
    expect(defaultSnapshotName("C:\\data\\momentum_20d.parquet")).toBe("momentum_20d");
    expect(defaultSnapshotName("signals/reversal.csv")).toBe("reversal");

    const sig = initialWizardState();
    expect(canAdvanceStep1(sig)).toBe(false);
    const sigReady = { ...sig, filePath: "data/alpha.csv" };
    expect(canAdvanceStep1(sigReady)).toBe(true);
    expect(canAdvanceStep2(sigReady)).toBe(true);

    const previewReq = buildPreviewRequest({ ...sigReady, marketHint: "CN", timingRule: "closeAt", nonTradingDay: "previous_close" });
    expect(previewReq).toMatchObject({
      filePath: "data/alpha.csv",
      kind: "signal",
      columns: { date: "date", symbol: "symbol", value: "value" },
      marketHint: "CN",
      timingRule: "closeAt",
      nonTradingDay: "previous_close",
      outsideWorkspace: false,
    });

    const ret = initialWizardState({ itemId: "si_1", name: "Ext Strategy", kind: "strategy_returns" });
    expect(canAdvanceStep1({ ...ret, filePath: "returns.csv" })).toBe(true);
    expect(canAdvanceStep2({ ...ret, currency: "" })).toBe(false);
    expect(canAdvanceStep2(ret)).toBe(true);

    const retReq = buildPreviewRequest({ ...ret, filePath: "returns.csv", outsideWorkspace: true });
    expect(retReq).toMatchObject({
      kind: "strategy_returns",
      currency: "USD",
      calendarId: "XNYS",
      netOfCost: true,
      outsideWorkspace: true,
    });

    const preview: ImportPreviewView = {
      previewId: "imp_1",
      kind: "signal",
      counts: {
        rows: 10,
        start: "2024-01-02",
        end: "2024-01-10",
        calendarId: "XSHG",
        timingRule: "closeAt",
        nonTradingAligned: 0,
        matched: 8,
        ambiguous: 1,
        unmatched: 1,
      },
      matched: [],
      ambiguous: [{ date: "2024-01-02", input: "AMB", candidates: [{ instrumentId: "CN:000001.SZ", displaySymbol: "000001.SZ" }] }],
      unmatched: [{ date: "2024-01-02", input: "MISSING" }],
      alignedNonTrading: [],
    };
    expect(unresolvedImportIssues(preview, {}, false)).toEqual({ ambiguousLeft: 1, unmatchedLeft: 1, ready: false });
    expect(unresolvedImportIssues(preview, { AMB: "CN:000001.SZ" }, false)).toEqual({ ambiguousLeft: 0, unmatchedLeft: 1, ready: false });
    expect(unresolvedImportIssues(preview, { AMB: "CN:000001.SZ" }, true)).toEqual({ ambiguousLeft: 0, unmatchedLeft: 1, ready: true });
    expect(unresolvedImportIssues(preview, { AMB: "CN:000001.SZ", MISSING: "CN:600519.SH" }, false)).toEqual({
      ambiguousLeft: 0,
      unmatchedLeft: 0,
      ready: true,
    });
  });

  it("routes workspace imports through public tasks and outside-workspace imports through desktop private routes", async () => {
    const calls: { name: string; input: Json }[] = [];
    const fetchCalls: { path: string; body: unknown }[] = [];

    const ctx = fakeContext(
      async (name, input) => {
        calls.push({ name, input });
        if (name === "quant.preview_snapshot_import") return { taskId: "t_prev" };
        if (name === "quant.publish_snapshot") return { taskId: "t_pub" };
        if (name === "platform.tasks.get") {
          const tid = (input as { taskId: string }).taskId;
          if (tid === "t_prev") {
            return {
              state: "completed",
              result: {
                previewId: "imp_ws",
                kind: "signal",
                counts: { rows: 4, start: "2024-06-14", end: "2024-06-14", calendarId: "XSHG", timingRule: "closeAt", nonTradingAligned: 0, matched: 4, ambiguous: 0, unmatched: 0 },
                matched: [],
                ambiguous: [],
                unmatched: [],
                alignedNonTrading: [],
              },
            };
          }
          return {
            state: "completed",
            result: { itemId: "si_1", versionId: "sv_2", name: "Alpha", kind: "signal", version: 2, rowCount: 4, publishedAt: 1000 },
          };
        }
        if (name === "quant.manage_library") {
          return { op: "switch_refs", switchedCount: 2, objectIds: ["o1", "o2"] };
        }
        return {};
      },
      async (path, init) => {
        const body = init?.body ? JSON.parse(String(init.body)) : null;
        fetchCalls.push({ path, body });
        if (path === "/library/import/desktop-preview") {
          return new Response(
            JSON.stringify({
              previewId: "imp_desk",
              kind: "strategy_returns",
              counts: { rows: 5, start: "2024-01-02", end: "2024-01-08", calendarId: "XNYS", timingRule: "closeAt", nonTradingAligned: 0, matched: 0, ambiguous: 0, unmatched: 0 },
              matched: [],
              ambiguous: [],
              unmatched: [],
              alignedNonTrading: [],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        return new Response(
          JSON.stringify({ itemId: "si_2", versionId: "sv_1", name: "DeskStrat", kind: "strategy_returns", version: 1, rowCount: 5, publishedAt: 2000 }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      },
    );

    const api = libraryApi(ctx);

    // 1) Workspace-local import uses public task actions
    const wsPreview = await api.previewImport({
      filePath: "data/alpha.csv",
      kind: "signal",
      columns: { date: "date", symbol: "symbol", value: "value" },
      outsideWorkspace: false,
    });
    expect(wsPreview.previewId).toBe("imp_ws");
    const wsPub = await api.publishImport({ previewId: "imp_ws", name: "Alpha", outsideWorkspace: false });
    expect(wsPub.versionId).toBe("sv_2");
    expect(calls.map(c => c.name)).toContain("quant.preview_snapshot_import");
    expect(calls.map(c => c.name)).toContain("quant.publish_snapshot");

    // 2) Desktop outside-workspace import uses controlled private routes
    const deskPreview = await api.previewImport({
      filePath: "D:\\external\\returns.parquet",
      kind: "strategy_returns",
      columns: { date: "date", value: "return" },
      currency: "USD",
      calendarId: "XNYS",
      netOfCost: true,
      outsideWorkspace: true,
    });
    expect(deskPreview.previewId).toBe("imp_desk");
    const deskPub = await api.publishImport({ previewId: "imp_desk", name: "DeskStrat", outsideWorkspace: true });
    expect(deskPub.itemId).toBe("si_2");
    expect(fetchCalls.map(c => c.path)).toEqual(["/library/import/desktop-preview", "/library/import/desktop-publish"]);

    // 3) Manual rerun & switchRefs
    const rerunRes = await api.rerun("si_1", { baseVersionId: "sv_1" });
    expect(rerunRes.version).toBe(2);
    const switched = await api.switchRefs("sv_1", "sv_2");
    expect(switched).toEqual({ switchedCount: 2, objectIds: ["o1", "o2"] });
    expect(vi.fn()).toBeDefined();
  });

  it("opens a strategy snapshot's source run in Chart via shared openRunInChart helper", async () => {
    const calls: { name: string; input: Json }[] = [];
    const openedTargets: unknown[] = [];
    const ctx = {
      ...fakeContext(async (name, input) => {
        calls.push({ name, input });
        if (name === "quant.read_run") {
          return {
            runId: "r_snap",
            part: "chartLayer",
            data: {
              layer: {
                symbol: "CRYPTO:BTC-USDT",
                timeframe: "1m",
                title: "Tick Run",
                markerFile: "runs/r_snap/markers.parquet",
                markerCount: 12000,
                panes: [{ id: "main", title: "Price" }],
                series: [{ name: "BTC hold", kind: "line", points: [[1_700_000_000_000, 35000]] }],
              },
            },
          };
        }
        if (name === "chart.write_chart") {
          return { chartId: "ch_42" };
        }
        return {};
      }),
      platform: {
        panels: {
          openTarget: async (target: unknown) => {
            openedTargets.push(target);
          },
        },
      },
    } as unknown as ModuleContext;

    const res = await openRunInChart(ctx, { runId: "r_snap", cell: 3 });
    expect(res).toEqual({ chartId: "ch_42" });
    expect(calls.map(c => c.name)).toEqual(["quant.read_run", "chart.write_chart"]);
    expect(calls[0].input).toMatchObject({ runId: "r_snap", part: "chartLayer", cell: 3 });
    const createdLayer = (calls[1].input as { operation: { layers: Array<Record<string, unknown>> } }).operation.layers[0];
    expect(createdLayer.markerFile).toBe("runs/r_snap/markers.parquet");
    expect(createdLayer.markerCount).toBe(12000);
    expect(openedTargets).toEqual([{ module: "chart", panelType: "main", objectId: "chart:ch_42" }]);
  });

  it("cancels backend task via platform.tasks.cancel and rejects with AbortError when Library rerun signal aborts", async () => {
    const cancelledTaskIds: string[] = [];
    let polls = 0;
    const controller = new AbortController();
    const ctx = fakeContext(async (name, input) => {
      if (name === "quant.publish_snapshot") {
        return { taskId: "t_rerun_cancel" };
      }
      if (name === "platform.tasks.get") {
        polls += 1;
        if (polls === 1) {
          setTimeout(() => controller.abort(), 5);
        }
        return { state: "running", progress: { stage: "running", pct: 0.2 } };
      }
      if (name === "platform.tasks.cancel") {
        cancelledTaskIds.push(String((input as { taskId: string }).taskId));
        return { cancelled: true };
      }
      return {};
    });

    const api = libraryApi(ctx);
    await expect(
      api.rerun("si_1", { baseVersionId: "sv_1", signal: controller.signal }),
    ).rejects.toMatchObject({ name: "AbortError" });
    expect(cancelledTaskIds).toEqual(["t_rerun_cancel"]);
  });
});
