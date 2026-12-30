import { afterEach, describe, expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import { acceptChartTarget, consumePendingIndicator, parseTarget, parseUserIndicatorTarget, pickChartStartInstrument } from "./module";
import { instrumentOpenTargetKey } from "./panel/ChartPanel";
import { ChartFeed } from "./feed";
import { DEFAULT_FAVORITES, store, switchSymbol, withLayoutDefaults, type ChartEntry } from "./store";
import type { ChartDocument, ChartState } from "./wire";

afterEach(() => {
  store.setState({ charts: {}, layouts: {}, ui: {}, overlays: {} });
});

describe("Chart target parser & imported-data selection routing", () => {
  it("parses instrument targets with timeframe, price basis, date (either order), and importId", () => {
    expect(parseTarget("instrument:vi1_abc/1h;basis=mark@2026-03-09")).toEqual({
      instrumentId: "vi1_abc",
      timeframe: "1h",
      priceBasis: "mark",
      date: "2026-03-09",
    });
    expect(parseTarget("instrument:vi1_abc/15m@2026-05-01;basis=index;import=imp-1")).toEqual({
      instrumentId: "vi1_abc",
      timeframe: "15m",
      priceBasis: "index",
      importId: "imp-1",
      date: "2026-05-01",
    });
    expect(parseTarget("instrument:vi1_abc")).toEqual({
      instrumentId: "vi1_abc",
      timeframe: undefined,
      date: undefined,
    });
  });

  it("parses instrument symbols containing slashes with and without trailing timeframe or basis", () => {
    expect(parseTarget("instrument:binance:BTC/USDT")).toEqual({
      instrumentId: "binance:BTC/USDT",
      timeframe: undefined,
      date: undefined,
    });
    expect(parseTarget("instrument:binance:BTC/USDT:USDT;basis=mark")).toEqual({
      instrumentId: "binance:BTC/USDT:USDT",
      timeframe: undefined,
      date: undefined,
      priceBasis: "mark",
    });
    expect(parseTarget("instrument:binance:BTC/USDT/15m")).toEqual({
      instrumentId: "binance:BTC/USDT",
      timeframe: "15m",
      date: undefined,
    });
    expect(parseTarget("instrument:binance:BTC/USDT:USDT/1h@2026-10-30;basis=mark")).toEqual({
      instrumentId: "binance:BTC/USDT:USDT",
      timeframe: "1h",
      date: "2026-10-30",
      priceBasis: "mark",
    });
  });

  it("rejects non-instrument or invalid targets cleanly", () => {
    expect(parseTarget("watchlist:wl-123")).toBeNull();
    expect(parseTarget("screen:sc-456")).toBeNull();
    expect(parseTarget("instrument:vi1_abc;basis=bogus")).toBeNull();
    expect(parseTarget(null)).toBeNull();
  });

  it("clears importId explicitly when opening live targets or switching symbols, and includes ;import= in openTarget keys", async () => {
    const importedDoc = {
      id: "c1",
      instrument: { instrumentId: "us:AAPL", displaySymbol: "AAPL" },
      series: { seriesId: "s-imp", instrumentId: "us:AAPL", timeframe: "1d", priceBasis: "last", importId: "imp-aapl" },
    } as unknown as ChartDocument;
    const liveDoc = {
      id: "c1",
      instrument: { instrumentId: "us:AAPL", displaySymbol: "AAPL" },
      series: { seriesId: "s-live", instrumentId: "us:AAPL", timeframe: "1d", priceBasis: "last", importId: null },
    } as unknown as ChartDocument;

    expect(instrumentOpenTargetKey(importedDoc)).toBe("instrument:us:AAPL/1d;import=imp-aapl");
    expect(instrumentOpenTargetKey(liveDoc)).toBe("instrument:us:AAPL/1d");

    const layout = withLayoutDefaults({
      arrangement: "1",
      charts: ["c1"],
      active: "c1",
      sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: false },
      favorites: { ...DEFAULT_FAVORITES },
    });
    store.setState({
      layouts: { p1: layout },
      charts: {
        c1: {
          chart: { chartId: "c1", revision: 1, drawingGroup: "g", canUndo: false, canRedo: false, document: importedDoc } as ChartState,
          feed: new ChartFeed(),
        } as unknown as ChartEntry,
      },
    });

    const committed: unknown[] = [];
    const ctx = {
      routes: {
        fetch: vi.fn(async (_path: string, init?: { body?: string }) => {
          const body = init?.body ? JSON.parse(init.body) : null;
          if (body?.commands) committed.push(body.commands);
          return {
            ok: true,
            json: async () => ({
              chartId: "c1",
              revision: (body?.baseRevision ?? 1) + 1,
              drawingGroup: "g",
              canUndo: false,
              canRedo: false,
              document: liveDoc,
            }),
          };
        }),
      },
    } as unknown as ModuleContext;

    // Opening live AAPL on a chart showing imported AAPL MUST pass `importId: null` explicitly!
    expect(acceptChartTarget(ctx, "p1", "instrument:us:AAPL/1d")).toBe(true);
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(committed[0]).toEqual([{
      type: "selection.set",
      instrumentId: "us:AAPL",
      timeframe: "1d",
      importId: null,
    }]);

    // Opening imported AAPL passes `importId: "imp-aapl"`.
    expect(acceptChartTarget(ctx, "p1", "instrument:us:AAPL/1h;import=imp-aapl")).toBe(true);
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(committed[1]).toEqual([{
      type: "selection.set",
      instrumentId: "us:AAPL",
      timeframe: "1h",
      importId: "imp-aapl",
    }]);

    // Picking live AAPL via Symbol Search / Watchlist (switchSymbol) also passes explicit `importId: null`.
    switchSymbol(ctx, "p1", "us:AAPL");
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(committed[2]).toEqual([{
      type: "selection.set",
      instrumentId: "us:AAPL",
      timeframe: undefined,
      importId: null,
    }]);
  });

  it("handles indicator:user:<id> with forced catalog refresh, error notice, <8 unlock/new-panel, and >=8 all-locked protection", async () => {
    const mkDoc = (id: string) => ({
      id,
      instrument: { instrumentId: "us:AAPL", displaySymbol: "AAPL" },
      series: { seriesId: `s-${id}`, instrumentId: "us:AAPL", timeframe: "1d", priceBasis: "last", importId: null },
    }) as unknown as ChartDocument;
    const mkEntry = (id: string) => ({
      chart: { chartId: id, revision: 1, drawingGroup: "g", canUndo: false, canRedo: false, document: mkDoc(id) } as ChartState,
      feed: new ChartFeed(),
    }) as unknown as ChartEntry;

    // 1. Unlocked chart pane refreshes catalog and attaches indicator
    const layout1 = withLayoutDefaults({
      arrangement: "1",
      charts: ["c1"],
      active: "c1",
      sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: false },
      favorites: { ...DEFAULT_FAVORITES },
    });
    store.setState({ layouts: { p1: layout1 }, charts: { c1: mkEntry("c1") }, catalog: [] });

    let catalogRefreshes = 0;
    const committed: unknown[] = [];
    const mockCtx = (catalogEntries: unknown[]) => ({
      routes: {
        fetch: vi.fn(async (path: string, init?: { body?: string }) => {
          if (path === "/indicators/catalog") {
            catalogRefreshes += 1;
            return { ok: true, json: async () => ({ entries: catalogEntries, folder: "/indicators" }) };
          }
          const body = init?.body ? JSON.parse(init.body) : null;
          if (body?.commands) committed.push(body.commands);
          return {
            ok: true,
            json: async () => ({
              chartId: body?.chartId ?? "c1",
              revision: (body?.baseRevision ?? 1) + 1,
              drawingGroup: "g",
              canUndo: false,
              canRedo: false,
              document: mkDoc(body?.chartId ?? "c1"),
            }),
          };
        }),
      },
    }) as unknown as ModuleContext;

    const notifications: Array<{ msg: string; failed: boolean }> = [];
    const notify = (msg: string, failed = false) => { notifications.push({ msg, failed }); };

    const okCtx = mockCtx([{
      source: "user",
      id: "rsi_plus.py",
      title: "RSI Plus",
      shortTitle: "RSIP",
      category: "Oscillators",
      overlay: false,
      inputs: [{ id: "period", default: 14 }],
      error: null,
    }]);
    const accepted1 = await acceptChartTarget(okCtx, "p1", "indicator:user:rsi_plus.py", notify);
    expect(accepted1).toBe(true);
    expect(catalogRefreshes).toBe(1);
    expect(committed.length).toBe(1);
    expect((committed[0] as Array<{ type: string; value: { definition: { source: string; id: string } } }>)[0].value.definition)
      .toEqual({ source: "user", id: "rsi_plus.py" });

    // 2. Broken indicator (entry.error non-empty) surfaces readable error notice and returns true without adding
    const errCtx = mockCtx([{
      source: "user",
      id: "broken.py",
      title: "Broken",
      shortTitle: "BRK",
      category: "Other",
      overlay: false,
      inputs: [],
      error: "NameError: bad_var",
    }]);
    const acceptedErr = await acceptChartTarget(errCtx, "p1", "indicator:user:broken.py", notify);
    expect(acceptedErr).toBe(true);
    expect(notifications.at(-1)?.failed).toBe(true);
    expect(notifications.at(-1)?.msg).toContain("NameError: bad_var");

    // 3. All charts locked & workspaceChartCount() < 8 -> returns false so platform opens a new chart panel
    store.setState({
      layouts: {
        p1: withLayoutDefaults({ ...layout1, lockedCharts: { c1: true } }),
      },
      charts: { c1: mkEntry("c1") },
    });
    expect(acceptChartTarget(okCtx, "p1", "indicator:user:rsi_plus.py", notify)).toBe(false);

    // 4. All charts locked & workspaceChartCount() >= 8 -> surfaces clear notice and returns true (blocks broken 9th chart!)
    const eightIds = ["c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8"];
    store.setState({
      layouts: {
        p1: withLayoutDefaults({
          ...layout1,
          arrangement: "8",
          charts: eightIds,
          active: "c1",
          lockedCharts: Object.fromEntries(eightIds.map(id => [id, true])),
        }),
      },
      charts: Object.fromEntries(eightIds.map(id => [id, mkEntry(id)])),
    });
    notifications.length = 0;
    expect(acceptChartTarget(okCtx, "p1", "indicator:user:rsi_plus.py", notify)).toBe(true);
    expect(notifications.length).toBe(1);
    expect(notifications[0].failed).toBe(false);
    expect(notifications[0].msg).toContain("8-chart limit");

    // 5. Two Chart panels totaling 8 charts: panelA all locked (4), panelB has 1 unlocked ->
    //    panelA MUST return false (no false "all locked" toast) so panelB receives and attaches the indicator.
    const aIds = ["a1", "a2", "a3", "a4"];
    const bIds = ["b1", "b2", "b3", "b4"];
    store.setState({
      layouts: {
        panelA: withLayoutDefaults({
          ...layout1,
          arrangement: "4",
          charts: aIds,
          active: "a1",
          lockedCharts: Object.fromEntries(aIds.map(id => [id, true])),
        }),
        panelB: withLayoutDefaults({
          ...layout1,
          arrangement: "4",
          charts: bIds,
          active: "b1",
          lockedCharts: { b1: true, b2: true, b3: true },
        }),
      },
      charts: Object.fromEntries([...aIds, ...bIds].map(id => [id, mkEntry(id)])),
      catalog: [],
    });
    notifications.length = 0;
    committed.length = 0;
    expect(acceptChartTarget(okCtx, "panelA", "indicator:user:rsi_plus.py", notify)).toBe(false);
    expect(notifications).toHaveLength(0);

    const acceptedByB = await acceptChartTarget(okCtx, "panelB", "indicator:user:rsi_plus.py", notify);
    expect(acceptedByB).toBe(true);
    expect(store.getState().layouts.panelB.active).toBe("b4");
    expect(committed).toHaveLength(1);
    expect(notifications).toHaveLength(0);

    // When panelB's last chart is ALSO locked (all 8 across both panels locked), panelA notifies and returns true.
    store.setState(state => ({
      layouts: {
        ...state.layouts,
        panelB: { ...state.layouts.panelB, lockedCharts: { b1: true, b2: true, b3: true, b4: true } },
      },
    }));
    expect(acceptChartTarget(okCtx, "panelA", "indicator:user:rsi_plus.py", notify)).toBe(true);
    expect(notifications).toHaveLength(1);
    expect(notifications[0].msg).toContain("8-chart limit");
  });

  it("preserves pending indicator across ChartStart onPick(instrument) and auto-attaches once created", async () => {
    const createdDoc = {
      id: "c-new",
      instrument: { instrumentId: "us:MSFT", displaySymbol: "MSFT" },
      series: { seriesId: "s-msft", instrumentId: "us:MSFT", timeframe: "1d", priceBasis: "last", importId: null },
    } as unknown as ChartDocument;
    const pendingRef = { current: parseUserIndicatorTarget("indicator:user:rsi_plus.py") };
    expect(pendingRef.current).toBe("rsi_plus.py");

    const committed: unknown[] = [];
    const ctx = {
      routes: {
        fetch: vi.fn(async (path: string, init?: { body?: string }) => {
          if (path === "/charts/create") {
            return {
              ok: true,
              json: async () => ({
                chartId: "c-new",
                revision: 1,
                drawingGroup: "g",
                canUndo: false,
                canRedo: false,
                document: createdDoc,
              }),
            };
          }
          if (path === "/indicators/catalog") {
            return {
              ok: true,
              json: async () => ({
                entries: [{
                  source: "user",
                  id: "rsi_plus.py",
                  title: "RSI Plus",
                  shortTitle: "RSIP",
                  category: "Oscillators",
                  overlay: false,
                  inputs: [{ id: "period", default: 14 }],
                  error: null,
                }],
                folder: "/indicators",
              }),
            };
          }
          const body = init?.body ? JSON.parse(init.body) : null;
          if (body?.commands) committed.push(body.commands);
          return {
            ok: true,
            json: async () => ({
              chartId: "c-new",
              revision: 2,
              drawingGroup: "g",
              canUndo: false,
              canRedo: false,
              document: createdDoc,
            }),
          };
        }),
        websocket: vi.fn(() => ({ close: vi.fn(), send: vi.fn(), addEventListener: vi.fn(), removeEventListener: vi.fn() })),
      },
    } as unknown as ModuleContext;

    let attachPromise: Promise<boolean> | null = null;
    await pickChartStartInstrument(ctx, "p-new", { instrumentId: "us:MSFT" }, layout => {
      store.setState(state => ({ layouts: { ...state.layouts, "p-new": layout } }));
      attachPromise = consumePendingIndicator(pendingRef, ctx, layout.active);
    });
    expect(pendingRef.current).toBeNull();
    expect(attachPromise).not.toBeNull();
    await expect(attachPromise!).resolves.toBe(true);
    expect(committed.length).toBe(1);
    expect((committed[0] as Array<{ value: { definition: { source: string; id: string } } }>)[0].value.definition)
      .toEqual({ source: "user", id: "rsi_plus.py" });
  });
});
