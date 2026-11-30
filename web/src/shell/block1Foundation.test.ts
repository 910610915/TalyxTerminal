import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, type Browser, type BrowserContext } from "playwright";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { createServer, type ViteDevServer } from "vite";
import { WorkspaceContextRuntime } from "../runtime/workspaceContext";
import { change, saveWorkspace, unsaved, type WorkspaceState } from "./workspaceChanges";

describe("Atomic workspace save and null panel state guard (C-P0-03, P-P2-09)", () => {
  const baseState = (): WorkspaceState => ({
    workspaceId: "ws-1",
    snapshotId: "snap-1",
    snapshotRevision: "r1",
    name: "Research",
    panels: [{ id: "p1", kind: "module:alpha", title: "Alpha", state: null }],
    activePanelId: "p1",
    dockLayout: null,
    changes: 1,
    savedChanges: 0,
  });

  it("handles panel.state === null without throwing TypeError and runs all modules even when one fails", async () => {
    const ctx = new WorkspaceContextRuntime();
    const savedBy: string[] = [];
    ctx.onSaved("alpha", async payload => {
      savedBy.push(`alpha:${JSON.stringify(payload.panels)}`);
    });
    ctx.onSaved("beta", async () => {
      throw new Error("disk full");
    });
    ctx.onSaved("gamma", async () => {
      savedBy.push("gamma:ok");
    });

    let state = baseState();
    const commit = (update: (latest: WorkspaceState) => WorkspaceState) => {
      state = update(state);
    };

    await expect(
      saveWorkspace(
        commit,
        state.changes,
        async () => ({ snapshotId: "snap-1", revision: "r2" }),
        receipt =>
          ctx.saved(
            {
              workspaceId: state.workspaceId,
              snapshotId: receipt.snapshotId,
              panels: [
                { kind: "module:alpha", state: null },
                { kind: "module:beta", state: { state: { dirty: true } } },
              ],
            },
            owner => owner.toUpperCase(),
          ),
      ),
    ).rejects.toThrow("BETA: disk full");

    // Successful modules were NOT rolled back; dirty state stays true; snapshotRevision updated for retry.
    expect(savedBy).toEqual(["alpha:[null]", "gamma:ok"]);
    expect(state.snapshotRevision).toBe("r2");
    expect(unsaved(state)).toBe(true);
  });
});

describe("Panel render ErrorBoundary and TxSplit resize clamping (P-P0-01, P-P1-05)", () => {
  let server: ViteDevServer;
  let browser: Browser;
  let context: BrowserContext;
  let origin: string;
  const cacheDir = mkdtempSync(join(tmpdir(), "talyx-vite-b1-"));

  const boundaryFixture = `<div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { ModuleContextProvider, TxRoot } from "@talyx/sdk";
    import { FrontendKernel } from "/src/kernel/registry.ts";
    import { RegisteredPanelHost } from "/src/kernel/RegisteredPanelHost.tsx";
    const kernel = new FrontendKernel();
    window.__b1Runtime = { kernel, faults: new Map(), retry: async () => undefined };
    window.shouldCrash = true;
    const item = {
      id: "crasher", name: "Crasher", version: "1.0.0", description: "Fixture", source: "official",
      enabled: true, state: "ready", problem: null, digest: "d1", assetBase: "",
      manifest: { manifestVersion: 5, id: "crasher", name: "Crasher", version: "1.0.0", entries: {}, panels: { main: { title: "Crasher" } } },
      contract: { contractVersion: "1", module: "crasher", actions: {}, streams: {}, events: {}, extensionPoints: {}, settings: {}, $defs: {} },
    };
    kernel.setDefinitions([item]);
    await kernel.activate(item, ctx => ctx.panels.provide("main", (element, panelCtx) => {
      const root = createRoot(element);
      function Inner() {
        if (window.shouldCrash) throw new Error("Boom during module render");
        return React.createElement("p", null, "Recovered panel content");
      }
      root.render(React.createElement(
        ModuleContextProvider.Provider, { value: panelCtx },
        React.createElement(TxRoot, { overlay: panelCtx.overlayRoot }, React.createElement(Inner)),
      ));
      return { dispose() { root.unmount(); } };
    }));
    createRoot(document.getElementById("root")).render(React.createElement(RegisteredPanelHost, {
      id: "p1", owner: "crasher", state: { panelType: "crasher.main", state: null },
      active: true, visible: true, onActivate() {}, registerState() {},
    }));
  </script>`;

  const boundaryNoProviderFixture = `<div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { TxRoot } from "@talyx/sdk";
    import { FrontendKernel } from "/src/kernel/registry.ts";
    import { RegisteredPanelHost } from "/src/kernel/RegisteredPanelHost.tsx";
    const kernel = new FrontendKernel();
    window.__b1Runtime = { kernel, faults: new Map(), retry: async () => undefined };
    window.shouldCrash3m = true;
    const item = {
      id: "thirdparty", name: "ThirdParty", version: "1.0.0", description: "Fixture", source: "user",
      enabled: true, state: "ready", problem: null, digest: "d2", assetBase: "",
      manifest: { manifestVersion: 5, id: "thirdparty", name: "ThirdParty", version: "1.0.0", entries: {}, panels: { main: { title: "ThirdParty" } } },
      contract: { contractVersion: "1", module: "thirdparty", actions: {}, streams: {}, events: {}, extensionPoints: {}, settings: {}, $defs: {} },
    };
    kernel.setDefinitions([item]);
    await kernel.activate(item, ctx => ctx.panels.provide("main", (element, panelCtx) => {
      const root = createRoot(element);
      function Inner() {
        if (window.shouldCrash3m) throw new Error("Boom from 3m template");
        return React.createElement("p", null, "Recovered 3m panel");
      }
      // Deliberately omit ModuleContextProvider to match 3m template panels.
      root.render(React.createElement(TxRoot, { overlay: panelCtx.overlayRoot }, React.createElement(Inner)));
      return { dispose() { root.unmount(); } };
    }));
    createRoot(document.getElementById("root")).render(React.createElement(RegisteredPanelHost, {
      id: "p3m", owner: "thirdparty", state: { panelType: "thirdparty.main", state: null },
      active: true, visible: true, onActivate() {}, registerState() {},
    }));
  </script>`;

  const coTenantFixture = `<div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { FrontendKernel } from "/src/kernel/registry.ts";
    import { RegisteredPanelHost } from "/src/kernel/RegisteredPanelHost.tsx";
    const kernel = new FrontendKernel();
    window.__b1Runtime = { kernel, faults: new Map(), retry: async () => undefined };
    const item = {
      id: "healthy", name: "Healthy", version: "1.0.0", description: "Fixture", source: "official",
      enabled: true, state: "ready", problem: null, digest: "d3", assetBase: "/m/healthy/assets/",
      manifest: { manifestVersion: 5, id: "healthy", name: "Healthy", version: "1.0.0", entries: {}, panels: { main: { title: "Healthy" } } },
      contract: { contractVersion: "1", module: "healthy", actions: {}, streams: {}, events: {}, extensionPoints: {}, settings: {}, $defs: {} },
    };
    kernel.setDefinitions([item]);
    // Mounts an initially empty container (e.g. loading asynchronously) that must NOT be faulted by unrelated window errors.
    await kernel.activate(item, ctx => ctx.panels.provide("main", () => ({ dispose() {} })));
    createRoot(document.getElementById("root")).render(React.createElement(RegisteredPanelHost, {
      id: "p-empty", owner: "healthy", state: { panelType: "healthy.main", state: null },
      active: true, visible: true, onActivate() {}, registerState() {},
    }));
  </script>`;

  const splitFixture = `<style>html,body,#root{margin:0;width:100%;height:100%}</style>
    <div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { TxRoot, TxSplit } from "@talyx/sdk";
    function App() {
      const [width, setWidth] = React.useState(400);
      return React.createElement(TxRoot, { style: { display: "flex", width: "100%", height: "100%" } },
        React.createElement(TxSplit, {
          width, onWidth: setWidth, sideLabel: "Inspector",
          side: React.createElement("div", null, "Side"),
        }, React.createElement("div", null, "Main")));
    }
    createRoot(document.getElementById("root")).render(React.createElement(App));
  </script>`;

  beforeAll(async () => {
    server = await createServer({
      root: fileURLToPath(new URL("../../", import.meta.url)),
      configFile: fileURLToPath(new URL("../../vite.config.ts", import.meta.url)),
      logLevel: "silent",
      optimizeDeps: { entries: [] },
      cacheDir,
      plugins: [{
        name: "b1-foundation-fixtures",
        enforce: "pre",
        resolveId(source, importer) {
          if (source === "./runtime" && importer?.includes("RegisteredPanelHost.tsx")) return "\0b1-runtime";
        },
        load(id) {
          if (id === "\0b1-runtime") return "export const platformRuntime=()=>window.__b1Runtime;";
        },
        configureServer(dev) {
          dev.middlewares.use("/__b1_boundary__", async (request, response) => {
            response.setHeader("Content-Type", "text/html");
            response.end(await dev.transformIndexHtml(request.originalUrl!, boundaryFixture));
          });
          dev.middlewares.use("/__b1_boundary_3m__", async (request, response) => {
            response.setHeader("Content-Type", "text/html");
            response.end(await dev.transformIndexHtml(request.originalUrl!, boundaryNoProviderFixture));
          });
          dev.middlewares.use("/__b1_cotenant__", async (request, response) => {
            response.setHeader("Content-Type", "text/html");
            response.end(await dev.transformIndexHtml(request.originalUrl!, coTenantFixture));
          });
          dev.middlewares.use("/__b1_split__", async (request, response) => {
            response.setHeader("Content-Type", "text/html");
            response.end(await dev.transformIndexHtml(request.originalUrl!, splitFixture));
          });
        },
      }],
      server: { host: "127.0.0.1", port: 18589, strictPort: true },
    });
    await server.listen();
    origin = "http://127.0.0.1:18589";
    browser = await chromium.launch({ headless: true });
    context = await browser.newContext();
  }, 60_000);

  afterAll(async () => {
    await context?.close();
    await browser?.close();
    await server?.close();
    rmSync(cacheDir, { recursive: true, force: true });
  }, 60_000);

  it("catches a module render crash, displays its error reason, and recovers on Retry", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__b1_boundary__`);
    await page.getByText("Boom during module render").waitFor({ timeout: 30_000 });
    await page.evaluate(() => { (window as unknown as { shouldCrash: boolean }).shouldCrash = false; });
    await page.getByRole("button", { name: "Retry" }).click();
    await page.getByText("Recovered panel content").waitFor({ timeout: 30_000 });
    await page.close();
  }, 60_000);

  it("catches a 3m-style TxRoot panel crash without ModuleContextProvider and recovers on Retry", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__b1_boundary_3m__`);
    await page.getByText("Boom from 3m template").waitFor({ timeout: 30_000 });
    await page.evaluate(() => { (window as unknown as { shouldCrash3m: boolean }).shouldCrash3m = false; });
    await page.getByRole("button", { name: "Retry" }).click();
    await page.getByText("Recovered 3m panel").waitFor({ timeout: 30_000 });
    await page.close();
  }, 60_000);

  it("does not fault a healthy empty co-tenant panel on unrelated window errors", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__b1_cotenant__`);
    await page.waitForSelector('[data-talyx-panel="p-empty"]', { timeout: 30_000 });
    await page.evaluate(() => {
      window.dispatchEvent(new ErrorEvent("error", {
        message: "Unrelated crash from another module",
        filename: "http://127.0.0.1:18589/m/other/assets/index.js",
        error: new Error("Unrelated crash from another module"),
      }));
    });
    await page.waitForTimeout(200);
    expect(await page.getByRole("button", { name: "Retry" }).count()).toBe(0);
    await page.close();
  }, 60_000);

  it("re-clamps TxSplit side width when viewport shrinks to 500px", async () => {
    const page = await context.newPage({ viewport: { width: 1200, height: 700 } });
    await page.goto(`${origin}/__b1_split__`);
    await page.locator(".tx-split-side").waitFor({ timeout: 30_000 });
    const wide = await page.locator(".tx-split-side").evaluate(el => el.getBoundingClientRect().width);
    expect(wide).toBe(400);

    await page.setViewportSize({ width: 500, height: 700 });
    await page.waitForFunction(() => {
      const side = document.querySelector(".tx-split-side")?.getBoundingClientRect().width ?? 999;
      return side < 300;
    }, null, { timeout: 10_000 });
    const narrow = await page.evaluate(() => ({
      side: document.querySelector(".tx-split-side")!.getBoundingClientRect().width,
      main: document.querySelector(".tx-split-main")!.getBoundingClientRect().width,
    }));
    expect(narrow.side).toBeLessThanOrEqual(225);
    expect(narrow.main).toBeGreaterThanOrEqual(270);
    await page.close();
  }, 60_000);
});
