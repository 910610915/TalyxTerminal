import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, type Browser, type BrowserContext } from "playwright";
import { createServer, type ViteDevServer } from "vite";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { isCapabilityOptionEnabled, type CapabilityOption } from "./CapabilityOptionList";
import { extractRunMessage, formatLookaheadBadge, isLookaheadLeak, isRunActive, isRunCompleted, mapTablePage } from "./runApi";
import {
  defaultRunStatusInfo,
  isLookaheadAttention,
  lookaheadStatusText,
  runStateText,
  type RunsDockRow,
} from "./RunsDock";

const repoRoot = fileURLToPath(new URL("../../../../", import.meta.url));
const webRoot = join(repoRoot, "web");
const quantFs = `/@fs/${repoRoot.replace(/\\/g, "/")}modules/quant/frontend`;

describe("M3 unified Quant workbench pure helpers", () => {
  it("computes RunsDock status info and attention semantics consistently for failures and lookahead leaks", () => {
    const failedRun: RunsDockRow = {
      id: "r_fail",
      number: 4,
      state: "failed",
      createdAt: 1700000010000,
      starred: false,
      note: "",
      failure: { error: "ZeroDivisionError", line: 42 },
    };
    const leakRun: RunsDockRow = {
      id: "r_leak",
      number: 2,
      state: "completed",
      createdAt: 1700000005000,
      starred: false,
      note: "",
      lookaheadBadge: { status: "leak_detected" },
    };
    const cleanRun: RunsDockRow = {
      id: "r_ok",
      number: 1,
      state: "completed",
      createdAt: 1700000000000,
      starred: true,
      note: "Baseline",
      lookaheadBadge: { status: "clean" },
    };

    expect(isLookaheadAttention({ status: "leak_detected" })).toBe(true);
    expect(isLookaheadAttention({ status: "mismatch" })).toBe(true);
    expect(isLookaheadAttention({ status: "clean" })).toBe(false);
    expect(lookaheadStatusText({ status: "leak_detected" })).toBe("Code lookahead: mismatch detected");
    expect(runStateText(failedRun)).toBe("Failed at line 42");
    expect(defaultRunStatusInfo(failedRun)).toEqual({
      text: "Failed at line 42",
      attention: true,
      title: "ZeroDivisionError",
    });
    expect(defaultRunStatusInfo(leakRun)).toEqual({
      text: "Code lookahead: mismatch detected",
      attention: true,
    });
    expect(defaultRunStatusInfo(cleanRun)).toEqual({
      text: "Code lookahead: clean",
      attention: false,
    });
  });

  it("evaluates CapabilityOption enablement and shared runApi helpers", () => {
    const disabledOpt: CapabilityOption = {
      id: "1h",
      enabled: false,
      disabled: true,
      reason: "Index constituent universes only support daily bars.",
    };
    const enabledOpt: CapabilityOption = { id: "1d", enabled: true, disabled: false, reason: null };
    expect(isCapabilityOptionEnabled(disabledOpt)).toBe(false);
    expect(isCapabilityOptionEnabled(enabledOpt)).toBe(true);
    expect(isCapabilityOptionEnabled({ enabled: true, disabled: true })).toBe(false);
    expect(isCapabilityOptionEnabled({ enabled: false })).toBe(false);
    expect(isCapabilityOptionEnabled({ enabled: true })).toBe(true);

    expect(isRunActive({ state: "running" })).toBe(true);
    expect(isRunActive({ state: "queued" })).toBe(true);
    expect(isRunActive({ state: "completed" })).toBe(false);
    expect(isRunCompleted({ state: "completed" })).toBe(true);
    expect(isLookaheadLeak({ status: "leak_detected" })).toBe(true);
    expect(isLookaheadLeak({ status: "mismatch" })).toBe(true);
    expect(formatLookaheadBadge({ status: "clean" })).toBe("Code lookahead: clean");
    expect(extractRunMessage({ error: { message: "boom" } })).toBe("boom");

    const mapped = mapTablePage<{ a: number; b: string }>({
      columns: [{ name: "a" }, { name: "b" }],
      rows: [[1, "x"], [2, "y"]],
      total: 10,
      nextCursor: "2",
    });
    expect(mapped).toEqual({
      rows: [{ a: 1, b: "x" }, { a: 2, b: "y" }],
      total: 10,
      offset: 0,
      nextOffset: 2,
      nextCursor: "2",
    });
  });
});

describe("M3 unified Quant workbench real Chromium DOM behavior", () => {
  let server: ViteDevServer;
  let browser: Browser;
  let context: BrowserContext;
  let origin: string;
  let cacheDir: string;

  const workbenchFixture = `<div id="root"></div><script type="module">
    import React, { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { TxRoot, TxToastProvider, TxTooltipProvider } from "@talyx/sdk";
    import { RunsDock } from "${quantFs}/shared/RunsDock.tsx";
    import { useWorkbenchRuntime } from "${quantFs}/shared/useWorkbenchRuntime.ts";
    import { isRunActive, isRunCompleted } from "${quantFs}/shared/runApi.ts";
    import { DerivedSeriesPicker, IntervalPopoverBody } from "${quantFs}/data/DerivedSeriesPicker.tsx";
    import { KeyValueTable, ReportCard, ReportFigure } from "${quantFs}/shared/ReportPrimitives.tsx";

    window.__events = [];

    const fakeCtx = {
      platform: { panels: { openTarget: async () => undefined } },
      events: { subscribe: () => () => undefined },
      actions: {
        async call(action) {
          if (action === "market.read_derived_catalog") return { items: [] };
          return {};
        },
      },
    };
    const fakeApi = {
      settings: async () => ({}),
      apply: async () => ({}),
      read: async () => ({}),
    };

    function makeDetail(id) {
      return {
        id,
        kind: "signal",
        name: "Momentum " + id,
        folder: null,
        preset: null,
        workspaceId: "ws-1",
        version: 1,
        createdAt: 1,
        updatedAt: 1,
        directory: "",
        entry: "signal.py",
        entryUri: "",
        parameters: [],
        errors: [],
        settings: { data: { timeframe: "1d" }, params: {}, run: {} },
      };
    }

    function Harness() {
      const [objId, setObjId] = useState("obj_1");
      const [mode, setMode] = useState("formula");
      const [tick, setTick] = useState(0);
      const [selectedId, setSelectedId] = useState("r_ok");
      const [compareId, setCompareId] = useState(null);
      const [detail] = useState(() => makeDetail("obj_1"));
      const activeDetail = objId === "obj_1" ? detail : makeDetail(objId);

      const rt = useWorkbenchRuntime({
        ctx: fakeCtx,
        api: fakeApi,
        detail: activeDetail,
        onDetail: () => undefined,
        state: { page: "object", objectId: objId, view: "work" },
        update: () => undefined,
        mode,
      });

      const runs = [
        { id: "r_ok", number: 1, kind: "Single", state: "completed", createdAt: 1700000000000, starred: true, note: "Baseline", lookaheadBadge: { status: "clean" }, metric: 1.42 },
        { id: "r_leak", number: 2, kind: "Code", state: "completed", createdAt: 1700000005000, starred: false, note: "", lookaheadBadge: { status: "leak_detected" }, metric: 2.1 },
        { id: "r_fail", number: 3, kind: "Single", state: "failed", createdAt: 1700000010000, starred: false, note: "", failure: { error: "ZeroDivisionError", line: 42 }, metric: null },
        { id: "r_live", number: 4, kind: "Single", state: "running", createdAt: 1700000015000, starred: false, note: "", metric: null },
      ];

      const signalTimeframes = [
        { id: "1h", enabled: false, disabled: true, reason: "Index constituent universes only support daily bars." },
        { id: "1d", enabled: true, disabled: false, reason: null },
      ];

      return React.createElement(React.Fragment, null,
        React.createElement("div", { "data-testid": "runs-open" }, String(rt.runsOpen)),
        React.createElement("div", { "data-testid": "tick-count" }, String(tick)),
        React.createElement("button", { type: "button", "data-testid": "toggle-runs", onClick: rt.toggleRuns }, "Toggle runs"),
        React.createElement("button", { type: "button", "data-testid": "switch-obj", onClick: () => setObjId("obj_2") }, "Switch object"),
        React.createElement("button", { type: "button", "data-testid": "switch-mode", onClick: () => setMode("code") }, "Switch mode"),
        React.createElement("button", { type: "button", "data-testid": "rerender-tick", onClick: () => setTick(n => n + 1) }, "Tick"),

        React.createElement("div", { "data-testid": "dock-host", className: "qx-runs-dock-wrap", style: { height: 240 } },
          React.createElement(RunsDock, {
            runs,
            selectedId,
            compareId,
            checkingLookaheadId: null,
            kindText: r => r.kind,
            columns: [{ key: "metric", header: "Metric", render: r => (r.metric != null ? r.metric.toFixed(2) : "—") }],
            emptyText: "No runs yet.",
            isActive: isRunActive,
            canCompare: (r, sel) => isRunCompleted(r) && !sel,
            canApply: isRunCompleted,
            canCheckLookahead: isRunCompleted,
            onSelect: id => { setSelectedId(id); window.__events.push({ op: "select", id }); },
            onCompare: id => { setCompareId(id ?? null); window.__events.push({ op: "compare", id: id ?? null }); },
            onStar: r => window.__events.push({ op: "star", id: r.id }),
            onNote: (r, note) => window.__events.push({ op: "note", id: r.id, note }),
            onApply: r => window.__events.push({ op: "apply", id: r.id }),
            onDelete: r => window.__events.push({ op: "delete", id: r.id }),
            onCheckLookahead: r => window.__events.push({ op: "lookahead", id: r.id }),
            onClose: () => window.__events.push({ op: "close" }),
          }),
        ),

        React.createElement("div", { "data-testid": "interval-host" },
          React.createElement(IntervalPopoverBody, {
            ctx: fakeCtx,
            data: { timeframe: "5m" },
            ids: [],
            isStrategy: false,
            timeframeOptions: signalTimeframes,
            eventMode: "bars",
            busy: false,
            hasEventModeHandler: false,
            intervalOptions: [],
            verifiedLoaded: true,
            capabilityError: null,
            capabilities: null,
            venueSummary: null,
            fault: null,
            onClose: () => window.__events.push({ op: "interval_close" }),
            onCommit: async next => { window.__events.push({ op: "interval_commit", tf: next.timeframe }); return true; },
            onCommitEventMode: async () => true,
          }),
        ),

        React.createElement("div", { "data-testid": "derived-host" },
          React.createElement(DerivedSeriesPicker, {
            ctx: fakeCtx,
            instrumentId: null,
            selected: [],
            busy: false,
            onChange: next => window.__events.push({ op: "derived_change", next }),
          }),
        ),

        React.createElement("div", { "data-testid": "report-host" },
          React.createElement(ReportCard, { title: "Summary" },
            React.createElement(ReportFigure, { figure: null, ariaLabel: "Chart", empty: "No chart data." }),
            React.createElement(KeyValueTable, { rows: [["Mode", "Formula"]] }),
          ),
        ),
      );
    }

    createRoot(document.getElementById("root")).render(
      React.createElement(
        TxRoot,
        null,
        React.createElement(
          TxTooltipProvider,
          null,
          React.createElement(TxToastProvider, null, React.createElement(Harness)),
        ),
      ),
    );
  </script>`;

  beforeAll(async () => {
    cacheDir = mkdtempSync(join(tmpdir(), "vite-quant-m3-"));
    server = await createServer({
      root: webRoot,
      configFile: join(webRoot, "vite.config.ts"),
      logLevel: "silent",
      optimizeDeps: { entries: [] },
      cacheDir,
      plugins: [{
        name: "quant-m3-fixtures",
        configureServer(dev) {
          dev.middlewares.use("/__quant_m3__", async (req, res) => {
            res.setHeader("Content-Type", "text/html");
            res.end(await dev.transformIndexHtml(req.originalUrl!, workbenchFixture));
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
    context = await browser.newContext();
  }, 60_000);

  afterAll(async () => {
    await context?.close();
    await browser?.close();
    await server?.close();
    try {
      rmSync(cacheDir, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
    } catch {
      // Windows Vite/esbuild may briefly retain a handle inside the temp cache directory.
    }
  }, 60_000);

  it("verifies default-collapsed runsOpen + auto-collapse on object switch, RunsDock fx-attn & actions, disabled Signal intervals, and DerivedSeriesPicker draft stability", async () => {
    const page = await context.newPage();
    const pageErrors: string[] = [];
    page.on("pageerror", err => pageErrors.push(`pageerror: ${String(err)}`));
    page.on("console", msg => {
      if (msg.type() === "error") pageErrors.push(`console.error: ${msg.text()}`);
    });
    await page.goto(`${origin}/__quant_m3__`);
    try {
      await page.getByTestId("runs-open").waitFor({ timeout: 8_000 });
    } catch (err) {
      throw new Error(`Mount failed (${String(err)}). Browser errors:\n${pageErrors.join("\n")}`);
    }
    expect(pageErrors).toEqual([]);

    // 1. useWorkbenchRuntime defaults runsOpen to false, toggles open, and re-collapses on object switch
    expect(await page.getByTestId("runs-open").textContent()).toBe("false");
    await page.getByTestId("toggle-runs").click();
    await page.getByTestId("runs-open").filter({ hasText: "true" }).waitFor({ timeout: 5_000 });
    await page.getByTestId("switch-obj").click();
    await page.getByTestId("runs-open").filter({ hasText: "false" }).waitFor({ timeout: 5_000 });

    // 2. RunsDock uses fx-attn (zero qx-warn), hides delete on running row, and handles note edit + star
    const dock = page.getByTestId("dock-host");
    expect(await dock.locator(".qx-warn").count()).toBe(0);
    expect(await dock.locator("span.fx-attn", { hasText: "Failed at line 42" }).count()).toBe(1);
    expect(await dock.locator("span.fx-attn", { hasText: "Code lookahead: mismatch detected" }).count()).toBe(1);
    expect(await dock.locator("span.fx-t3", { hasText: "Code lookahead: clean" }).count()).toBe(1);
    expect(await dock.getByRole("button", { name: "Delete #4" }).count()).toBe(0);
    expect(await dock.getByRole("button", { name: "Delete #2" }).count()).toBe(1);

    await dock.getByRole("button", { name: "Baseline" }).click({ timeout: 5_000 });
    const noteInput = dock.getByLabel("Note for #1");
    await noteInput.waitFor({ timeout: 5_000 });
    await noteInput.fill("Updated note");
    await noteInput.press("Enter");
    const eventsAfterNote = await page.evaluate(() => (window as unknown as { __events: unknown[] }).__events);
    expect(eventsAfterNote).toContainEqual({ op: "note", id: "r_ok", note: "Updated note" });

    // 3. IntervalPopoverBody greys out unavailable Signal timeframes, prevents clicking disabled, allows enabled
    const intervalHost = page.getByTestId("interval-host");
    const disabledBtn = intervalHost.getByRole("button", { name: "1h" });
    expect(await disabledBtn.isDisabled()).toBe(true);
    expect(await disabledBtn.getAttribute("title")).toBe("Index constituent universes only support daily bars.");
    await intervalHost.getByRole("button", { name: "Daily" }).click({ timeout: 5_000 });
    const eventsAfterInterval = await page.evaluate(() => (window as unknown as { __events: unknown[] }).__events);
    expect(eventsAfterInterval).toContainEqual({ op: "interval_commit", tf: "1d" });

    // 4. DerivedSeriesPicker preserves user's manual input across parent re-renders passing fresh `selected={[]}`
    const derivedInput = page.getByTestId("derived-host").getByLabel("Derived series (provider:key)");
    await derivedInput.waitFor({ timeout: 5_000 });
    await derivedInput.fill("fred:DGS10");
    await page.getByTestId("rerender-tick").click({ timeout: 5_000 });
    await page.getByTestId("rerender-tick").click({ timeout: 5_000 });
    expect(await page.getByTestId("tick-count").textContent()).toBe("2");
    expect(await derivedInput.inputValue()).toBe("fred:DGS10");

    // 5. ReportPrimitives render empty notice + key-value rows cleanly
    const reportHost = page.getByTestId("report-host");
    expect(await reportHost.getByText("No chart data.").isVisible()).toBe(true);
    expect(await reportHost.getByText("Formula").isVisible()).toBe(true);
    expect(pageErrors).toEqual([]);

    await page.close();
  }, 30_000);
});
