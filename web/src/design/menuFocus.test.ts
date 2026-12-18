import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, type Browser, type BrowserContext } from "playwright";
import { createServer, type ViteDevServer } from "vite";
import { afterAll, beforeAll, describe, expect, it } from "vitest";

describe("TxContextMenu and TxMenu focus and highlight stability", () => {
  let server: ViteDevServer;
  let browser: Browser;
  let context: BrowserContext;
  let origin: string;
  const cacheDir = mkdtempSync(join(tmpdir(), "talyx-vite-menu-focus-"));

  const contextMenuFixture = `<style>html,body,#root{margin:0;width:100%;height:100%}</style>
    <div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { TxContextMenu, TxRoot } from "@talyx/sdk";

    window.__selected = [];
    function App() {
      const [menu, setMenu] = React.useState(null);
      const items = [
        { id: "alert", label: "Add alert", onSelect: () => window.__selected.push("alert") },
        { id: "reset", label: "Reset chart view", separated: true, onSelect: () => window.__selected.push("reset") },
        { id: "locked", label: "Locked action", disabled: true, onSelect: () => window.__selected.push("locked") },
        { id: "tree", label: "Object tree", onSelect: () => window.__selected.push("tree") },
        { id: "settings", label: "Settings…", separated: true, checked: true, onSelect: () => window.__selected.push("settings") },
      ];
      return React.createElement(TxRoot, null,
        React.createElement("div", {
          "data-testid": "surface",
          tabIndex: 0,
          style: { width: "600px", height: "400px" },
          onContextMenu: event => {
            event.preventDefault();
            setMenu({ x: event.clientX, y: event.clientY });
          },
        }, "Chart surface"),
        React.createElement(TxContextMenu, {
          open: menu !== null,
          onOpenChange: next => { if (!next) setMenu(null); },
          point: menu ?? { x: 0, y: 0 },
          label: "Chart",
          items,
        }),
      );
    }
    createRoot(document.getElementById("root")).render(React.createElement(App));
  </script>`;

  const shadowContextMenuFixture = `<style>html,body,#host{margin:0;width:100%;height:100%}</style>
    <div id="host"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { TxContextMenu, TxRoot } from "@talyx/sdk";

    const host = document.getElementById("host");
    const shadow = host.attachShadow({ mode: "open" });
    const container = document.createElement("div");
    const overlay = document.createElement("div");
    container.setAttribute("data-talyx-container", "");
    overlay.setAttribute("data-talyx-overlays", "");
    shadow.append(container, overlay);
    window.__shadowRoot = shadow;

    function App() {
      const [menu, setMenu] = React.useState(null);
      const items = [
        { id: "first", label: "First shadow item", onSelect: () => undefined },
        { id: "second", label: "Second shadow item", separated: true, onSelect: () => undefined },
        { id: "third", label: "Third shadow item", separated: true, onSelect: () => undefined },
      ];
      return React.createElement(TxRoot, { overlay },
        React.createElement("div", {
          "data-testid": "shadow-surface",
          tabIndex: 0,
          style: { width: "600px", height: "400px" },
          onContextMenu: event => {
            event.preventDefault();
            setMenu({ x: event.clientX, y: event.clientY });
          },
        }, "Shadow surface"),
        React.createElement(TxContextMenu, {
          open: menu !== null,
          onOpenChange: next => { if (!next) setMenu(null); },
          point: menu ?? { x: 0, y: 0 },
          label: "Shadow chart",
          items,
        }),
      );
    }
    createRoot(container).render(React.createElement(App));
  </script>`;

  const actionMenuFixture = `<style>html,body,#root{margin:0;width:100%;height:100%;padding:24px}</style>
    <div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { TxButton, TxMenu, TxRoot } from "@talyx/sdk";

    function App() {
      const items = [
        { id: "one", label: "First action", onSelect: () => undefined },
        { id: "two", label: "Second action", separated: true, onSelect: () => undefined },
        { id: "three", label: "Third action", separated: true, onSelect: () => undefined },
      ];
      return React.createElement(TxRoot, null,
        React.createElement(TxMenu, {
          label: "Actions",
          trigger: React.createElement(TxButton, { "data-testid": "menu-trigger" }, "Open menu"),
          items,
        }),
      );
    }
    createRoot(document.getElementById("root")).render(React.createElement(App));
  </script>`;

  const fixtures: Record<string, string> = {
    "/__mf_context__": contextMenuFixture,
    "/__mf_shadow__": shadowContextMenuFixture,
    "/__mf_action__": actionMenuFixture,
  };

  beforeAll(async () => {
    server = await createServer({
      root: fileURLToPath(new URL("../../", import.meta.url)),
      configFile: fileURLToPath(new URL("../../vite.config.ts", import.meta.url)),
      logLevel: "silent",
      optimizeDeps: { entries: [] },
      cacheDir,
      plugins: [{
        name: "menu-focus-fixtures",
        configureServer(dev) {
          dev.middlewares.use(async (req, res, next) => {
            const path = req.url?.split("?")[0] ?? "";
            const body = fixtures[path];
            if (!body) return next();
            res.setHeader("Content-Type", "text/html");
            res.end(await dev.transformIndexHtml(path, `<!doctype html><html><body>${body}</body></html>`));
          });
        },
      }],
      server: { port: 0, strictPort: false },
    });
    await server.listen();
    const address = server.httpServer?.address();
    if (!address || typeof address === "string") throw new Error("Vite test server failed to bind");
    origin = `http://127.0.0.1:${address.port}`;
    browser = await chromium.launch();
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

  it("never flashes highlight back to item 0 when moving across separators, disabled rows, or outside TxContextMenu", async () => {
    const page = await context.newPage();
    await page.setViewportSize({ width: 800, height: 600 });
    await page.goto(`${origin}/__mf_context__`);

    const surface = page.getByTestId("surface");
    await surface.waitFor({ timeout: 30_000 });
    await surface.focus();
    await page.mouse.click(120, 100, { button: "right" });

    const menu = page.getByRole("menu", { name: "Chart" });
    await menu.waitFor({ timeout: 5_000 });

    const highlightedLabels = () => menu.locator("[data-highlighted]").allTextContents();

    // Right-click open keeps focus on the menu container with zero items highlighted.
    expect(await highlightedLabels()).toEqual([]);
    expect(await page.evaluate(() => document.activeElement?.getAttribute("role"))).toBe("menu");

    // Watch item 0 for any transient data-highlighted flicker while hovering lower items, separators, disabled row, or outside.
    await page.evaluate(() => {
      const first = document.querySelector("[role='menu'] [role^='menuitem']")!;
      (window as unknown as { __firstFlickers: number }).__firstFlickers = 0;
      const obs = new MutationObserver(() => {
        if (first.hasAttribute("data-highlighted")) {
          (window as unknown as { __firstFlickers: number }).__firstFlickers += 1;
        }
      });
      obs.observe(first, { attributes: true, attributeFilter: ["data-highlighted"] });
      (window as unknown as { __obs: MutationObserver }).__obs = obs;
    });

    const resetItem = menu.getByRole("menuitem", { name: "Reset chart view" });
    const lockedItem = menu.getByRole("menuitem", { name: "Locked action" });
    const treeItem = menu.getByRole("menuitem", { name: "Object tree" });
    const settingsItem = menu.getByRole("menuitemcheckbox", { name: "Settings…" });
    const separators = menu.locator("[role='separator']");

    // Move onto "Reset chart view", then across the first separator above it.
    await resetItem.hover();
    expect(await highlightedLabels()).toEqual(["Reset chart view"]);

    const sep0Box = (await separators.nth(0).boundingBox())!;
    await page.mouse.move(sep0Box.x + sep0Box.width / 2, sep0Box.y + sep0Box.height / 2);
    expect(await highlightedLabels()).toEqual([]);

    // Move over disabled item ("Locked action") and verify no jump to item 0.
    const lockedBox = (await lockedItem.boundingBox())!;
    await page.mouse.move(lockedBox.x + lockedBox.width / 2, lockedBox.y + lockedBox.height / 2);
    await page.mouse.move(lockedBox.x + lockedBox.width / 2 + 5, lockedBox.y + lockedBox.height / 2);
    expect(await highlightedLabels()).toEqual([]);

    // Move onto "Object tree", across the second separator, onto "Settings…", and outside the menu.
    await treeItem.hover();
    expect(await highlightedLabels()).toEqual(["Object tree"]);
    const sep1Box = (await separators.nth(1).boundingBox())!;
    await page.mouse.move(sep1Box.x + sep1Box.width / 2, sep1Box.y + sep1Box.height / 2);
    expect(await highlightedLabels()).toEqual([]);

    await settingsItem.hover();
    expect(await highlightedLabels()).toEqual(["Settings…"]);
    const menuBox = (await menu.boundingBox())!;
    // Move onto menu container padding (top edge inside .tx-menu, outside items), then outside the menu.
    await page.mouse.move(menuBox.x + menuBox.width / 2, menuBox.y + 2);
    expect(await highlightedLabels()).toEqual([]);
    await page.mouse.move(menuBox.x + menuBox.width / 2, menuBox.y + menuBox.height + 20);
    expect(await highlightedLabels()).toEqual([]);

    // Item 0 must NEVER have flashed highlighted during any of those pointer transitions.
    expect(await page.evaluate(() => {
      (window as unknown as { __obs: MutationObserver }).__obs.disconnect();
      return (window as unknown as { __firstFlickers: number }).__firstFlickers;
    })).toBe(0);

    // Keyboard navigation from container focus still works: ArrowDown -> item 0, skips disabled, End/Home/ArrowUp, Escape restores opener.
    await page.keyboard.press("ArrowDown");
    expect(await highlightedLabels()).toEqual(["Add alert"]);
    await page.keyboard.press("ArrowDown");
    expect(await highlightedLabels()).toEqual(["Reset chart view"]);
    await page.keyboard.press("ArrowDown");
    expect(await highlightedLabels()).toEqual(["Object tree"]);
    await page.keyboard.press("End");
    expect(await highlightedLabels()).toEqual(["Settings…"]);
    await page.keyboard.press("Home");
    expect(await highlightedLabels()).toEqual(["Add alert"]);

    await page.keyboard.press("Escape");
    await menu.waitFor({ state: "detached", timeout: 5_000 });
    await page.waitForFunction(() => document.activeElement?.getAttribute("data-testid") === "surface", undefined, { timeout: 5_000 });
    await page.close();
  }, 30_000);

  it("keeps TxContextMenu highlight and keyboard navigation consistent inside a Shadow DOM overlay root", async () => {
    const page = await context.newPage();
    await page.setViewportSize({ width: 800, height: 600 });
    await page.goto(`${origin}/__mf_shadow__`);

    const surface = page.locator("[data-testid='shadow-surface']");
    await surface.waitFor({ timeout: 30_000 });
    await surface.focus();
    await page.mouse.click(120, 100, { button: "right" });

    const menu = page.locator("[role='menu']");
    await menu.waitFor({ timeout: 5_000 });

    const highlightedInShadow = () => page.evaluate(() => {
      const shadow = (window as unknown as { __shadowRoot: ShadowRoot }).__shadowRoot;
      return Array.from(shadow.querySelectorAll("[role^='menuitem'][data-highlighted]")).map(el => el.textContent);
    });

    // Neither item 0 nor the last item is spuriously highlighted on open.
    expect(await highlightedInShadow()).toEqual([]);

    // Hover second item, then cross separator: highlight clears cleanly without jumping to item 0 or last item.
    const second = page.locator("[role='menuitem']", { hasText: "Second shadow item" });
    await second.hover();
    expect(await highlightedInShadow()).toEqual(["Second shadow item"]);

    const sepBox = (await page.locator("[role='separator']").first().boundingBox())!;
    await page.mouse.move(sepBox.x + sepBox.width / 2, sepBox.y + sepBox.height / 2);
    expect(await highlightedInShadow()).toEqual([]);

    // Keyboard ArrowDown from container focuses the first item (not the last item) in Shadow DOM.
    await page.keyboard.press("ArrowDown");
    expect(await highlightedInShadow()).toEqual(["First shadow item"]);
    await page.keyboard.press("Escape");
    await menu.waitFor({ state: "detached", timeout: 5_000 });
    await page.waitForFunction(() => {
      const shadow = (window as unknown as { __shadowRoot: ShadowRoot }).__shadowRoot;
      return shadow.activeElement?.getAttribute("data-testid") === "shadow-surface";
    }, undefined, { timeout: 5_000 });
    await page.close();
  }, 30_000);

  it("consumes TxMenu keyboard-open flag once so subsequent mouse separator crossing never jumps back to item 0", async () => {
    const page = await context.newPage();
    await page.setViewportSize({ width: 800, height: 600 });
    await page.goto(`${origin}/__mf_action__`);

    const trigger = page.getByTestId("menu-trigger");
    await trigger.waitFor({ timeout: 30_000 });

    // Open via keyboard Enter: first row highlights immediately.
    await trigger.focus();
    await page.keyboard.press("Enter");
    const menu = page.getByRole("menu", { name: "Actions" });
    await menu.waitFor({ timeout: 5_000 });
    expect(await menu.locator("[data-highlighted]").allTextContents()).toEqual(["First action"]);

    // Switch to mouse: hover second row, then move onto separator and outside menu -> highlight must NOT jump back to item 0.
    await menu.getByRole("menuitem", { name: "Second action" }).hover();
    expect(await menu.locator("[data-highlighted]").allTextContents()).toEqual(["Second action"]);

    const sepBox = (await menu.locator("[role='separator']").first().boundingBox())!;
    await page.mouse.move(sepBox.x + sepBox.width / 2, sepBox.y + sepBox.height / 2);
    expect(await menu.locator("[data-highlighted]").allTextContents()).toEqual([]);

    const menuBox = (await menu.boundingBox())!;
    await page.mouse.move(menuBox.x + menuBox.width + 24, menuBox.y + 10);
    expect(await menu.locator("[data-highlighted]").allTextContents()).toEqual([]);

    // Close via Escape (restores focus to trigger) and reopen via mouse click: zero initial highlight and clean separator hover.
    await page.keyboard.press("Escape");
    await menu.waitFor({ state: "detached", timeout: 5_000 });
    await page.waitForFunction(() => document.activeElement?.getAttribute("data-testid") === "menu-trigger", undefined, { timeout: 5_000 });
    await trigger.click();
    await menu.waitFor({ timeout: 5_000 });
    expect(await menu.locator("[data-highlighted]").allTextContents()).toEqual([]);
    await menu.getByRole("menuitem", { name: "Third action" }).hover();
    expect(await menu.locator("[data-highlighted]").allTextContents()).toEqual(["Third action"]);
    await page.mouse.move(sepBox.x + sepBox.width / 2, sepBox.y + sepBox.height / 2);
    expect(await menu.locator("[data-highlighted]").allTextContents()).toEqual([]);
    await page.close();
  }, 30_000);
});
