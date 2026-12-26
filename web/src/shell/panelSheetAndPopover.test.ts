import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, type Browser, type BrowserContext } from "playwright";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { createServer, type ViteDevServer } from "vite";

describe("Panel-scoped TxSheet and flush TxPopover", () => {
  let server: ViteDevServer;
  let browser: Browser;
  let context: BrowserContext;
  let origin: string;
  const tmpBase = fileURLToPath(new URL("../../../output/tmp", import.meta.url));
  mkdirSync(tmpBase, { recursive: true });
  const cacheDir = mkdtempSync(join(tmpBase, "talyx-vite-sheet-"));

  const fixture = `<style>html,body,#root{margin:0;width:100%;height:100%;overflow:hidden;}</style><div id="root"></div><script type="module">
    import React, { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { ModuleContextProvider, TxButton, TxPopover, TxRoot, TxSheet } from "@talyx/sdk";
    import { FrontendKernel } from "/src/kernel/registry.ts";
    import { RegisteredPanelHost } from "/src/kernel/RegisteredPanelHost.tsx";

    const kernel = new FrontendKernel();
    window.__sheetTestRuntime = { kernel, faults: new Map(), retry: async () => undefined };
    const item = {
      id: "probe", name: "Probe", version: "1.0.0", description: "Fixture", source: "official",
      enabled: true, state: "ready", problem: null, digest: "d1", assetBase: "",
      manifest: {
        manifestVersion: 5, id: "probe", name: "Probe", version: "1.0.0", entries: {},
        panels: { left: { title: "Left" }, right: { title: "Right" } },
      },
      contract: { contractVersion: "1", module: "probe", actions: {}, streams: {}, events: {}, extensionPoints: {}, settings: {}, $defs: {} },
    };
    kernel.setDefinitions([item]);
    await kernel.activate(item, ctx => {
      ctx.panels.provide("left", (element, panelCtx) => {
        const root = createRoot(element);
        element.style.height = "100%";
        function LeftPanel() {
          const [panelSheet, setPanelSheet] = useState(false);
          const [globalSheet, setGlobalSheet] = useState(false);
          const [popOpen, setPopOpen] = useState(false);
          return React.createElement(
            ModuleContextProvider.Provider, { value: panelCtx },
            React.createElement(TxRoot, { overlay: panelCtx.overlayRoot, style: { height: "100%", padding: 12 } },
              React.createElement(TxButton, { onClick: () => setPanelSheet(true) }, "Open panel sheet"),
              React.createElement(TxButton, { onClick: () => setGlobalSheet(true) }, "Open global sheet"),
              React.createElement(TxPopover, {
                flush: true,
                open: popOpen,
                onOpenChange: setPopOpen,
                label: "Flush list",
                trigger: React.createElement(TxButton, null, "Open flush popover"),
              }, React.createElement("div", {
                className: "tx-popover-scroll",
                "data-testid": "flush-scroll",
                style: { width: 220, maxHeight: 160, padding: "4px" },
              }, Array.from({ length: 20 }, (_, i) => React.createElement("div", { key: i }, "Row " + i)))),
              React.createElement(TxSheet, {
                open: panelSheet,
                onOpenChange: setPanelSheet,
                title: "Panel Reference",
              }, React.createElement("p", null, "Scoped inside left panel")),
              React.createElement(TxSheet, {
                open: globalSheet,
                onOpenChange: setGlobalSheet,
                scope: "global",
                title: "Global Drawer",
              }, React.createElement("p", null, "Window-scoped sheet")),
            ),
          );
        }
        root.render(React.createElement(LeftPanel));
        return { dispose() { root.unmount(); } };
      });
      ctx.panels.provide("right", (element, panelCtx) => {
        const root = createRoot(element);
        element.style.height = "100%";
        function RightPanel() {
          const [clicks, setClicks] = useState(0);
          return React.createElement(
            ModuleContextProvider.Provider, { value: panelCtx },
            React.createElement(TxRoot, { overlay: panelCtx.overlayRoot, style: { height: "100%", padding: 12 } },
              React.createElement(TxButton, { onClick: () => setClicks(c => c + 1) }, "Sibling count: " + clicks),
            ),
          );
        }
        root.render(React.createElement(RightPanel));
        return { dispose() { root.unmount(); } };
      });
    });

    createRoot(document.getElementById("root")).render(
      React.createElement("div", { style: { display: "grid", gridTemplateColumns: "1fr 1fr", width: "100vw", height: "100vh" } },
        React.createElement(RegisteredPanelHost, {
          id: "left-1", owner: "probe", state: { panelType: "probe.left", state: null },
          active: true, visible: true, onActivate() {}, registerState() {},
        }),
        React.createElement(RegisteredPanelHost, {
          id: "right-1", owner: "probe", state: { panelType: "probe.right", state: null },
          active: false, visible: true, onActivate() {}, registerState() {},
        }),
      ),
    );
  </script>`;

  beforeAll(async () => {
    server = await createServer({
      root: fileURLToPath(new URL("../../", import.meta.url)),
      configFile: fileURLToPath(new URL("../../vite.config.ts", import.meta.url)),
      logLevel: "silent",
      optimizeDeps: { entries: [] },
      cacheDir,
      plugins: [{
        name: "panel-sheet-fixture",
        enforce: "pre",
        resolveId(source, importer) {
          if (source === "./runtime" && importer?.includes("RegisteredPanelHost.tsx")) return "\0sheet-runtime";
        },
        load(id) {
          if (id === "\0sheet-runtime") return "export const platformRuntime = () => window.__sheetTestRuntime;";
        },
        configureServer(s) {
          s.middlewares.use("/__sheet_fixture__", async (req, res) => {
            res.setHeader("content-type", "text/html");
            res.end(await s.transformIndexHtml(req.originalUrl!, fixture));
          });
        },
      }],
    });
    await server.listen(0);
    const addr = server.httpServer!.address();
    if (!addr || typeof addr === "string") throw new Error("No server address");
    origin = `http://127.0.0.1:${addr.port}`;
    browser = await chromium.launch();
    context = await browser.newContext({ viewport: { width: 1000, height: 640 } });
  }, 60_000);

  afterAll(async () => {
    await context?.close();
    await browser?.close();
    await server?.close();
    rmSync(cacheDir, { recursive: true, force: true });
  });

  it("scopes TxSheet inside its owning panel without blocking sibling panes, supports scope=global, and makes flush TxPopover edge-to-edge", async () => {
    const page = await context.newPage();
    const errors: string[] = [];
    page.on("pageerror", err => errors.push(err.message));
    await page.goto(`${origin}/__sheet_fixture__`);
    await page.getByRole("button", { name: "Open panel sheet" }).waitFor({ timeout: 30_000 });

    // 1. Open default panel-scoped TxSheet in Left panel.
    await page.getByRole("button", { name: "Open panel sheet" }).click();
    const sheet = page.locator('[data-talyx-panel="left-1"] [data-talyx-panel-overlays] .tx-sheet[data-scope="panel"]');
    await sheet.waitFor();

    const leftBox = (await page.locator('[data-talyx-panel="left-1"]').boundingBox())!;
    const rightBox = (await page.locator('[data-talyx-panel="right-1"]').boundingBox())!;
    const sheetBox = (await sheet.boundingBox())!;
    expect(sheetBox.x).toBeGreaterThanOrEqual(leftBox.x);
    expect(sheetBox.x + sheetBox.width).toBeLessThanOrEqual(leftBox.x + leftBox.width + 1);
    expect(sheetBox.x + sheetBox.width).toBeLessThanOrEqual(rightBox.x + 1);

    // 2. Sibling Right panel stays interactive and clicking it does not close Left's reference sheet.
    await page.getByRole("button", { name: "Sibling count: 0" }).click();
    await page.getByRole("button", { name: "Sibling count: 1" }).waitFor();
    expect(await sheet.isVisible()).toBe(true);

    // 3. Clicking Left panel's scoped backdrop closes Left's sheet.
    const backdrop = page.locator('[data-talyx-panel="left-1"] [data-talyx-panel-overlays] .tx-sheet-overlay[data-scope="panel"]');
    await backdrop.click({ position: { x: 8, y: 8 }, force: true });
    await sheet.waitFor({ state: "detached" });

    // 4. scope="global" mounts window-scoped outside panel overlay root.
    await page.getByRole("button", { name: "Open global sheet" }).click();
    const globalSheet = page.locator('body > [data-talyx-overlays] .tx-sheet:not([data-scope="panel"])');
    await globalSheet.waitFor();
    await page.keyboard.press("Escape");
    await globalSheet.waitFor({ state: "detached" });

    // 5. TxPopover flush removes outer padding/scroll so inner .tx-popover-scroll sits flush to the popover border.
    await page.getByRole("button", { name: "Open flush popover" }).click();
    const pop = page.locator(".tx-popover[data-flush]");
    await pop.waitFor();
    const styles = await pop.evaluate(el => {
      const cs = getComputedStyle(el);
      const inner = el.querySelector('[data-testid="flush-scroll"]')!;
      const popRect = el.getBoundingClientRect();
      const innerRect = inner.getBoundingClientRect();
      return {
        paddingLeft: cs.paddingLeft,
        paddingRight: cs.paddingRight,
        overflow: cs.overflow,
        rightDelta: Math.abs((popRect.right - 1) - innerRect.right),
      };
    });
    expect(styles.paddingLeft).toBe("0px");
    expect(styles.paddingRight).toBe("0px");
    expect(styles.overflow).toBe("hidden");
    expect(styles.rightDelta).toBeLessThanOrEqual(2);
    await page.close();
  }, 60_000);
});
