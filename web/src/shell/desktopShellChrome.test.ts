import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, type Browser, type BrowserContext } from "playwright";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { createServer, type ViteDevServer } from "vite";

const fixturePath = "/__desktop_shell_chrome__";
const fixture = `<style>html,body,#root{margin:0;width:100%;height:100%}</style>
<div id="root"></div>
<script type="module">
  import React from "react";
  import { createRoot } from "react-dom/client";
  import { TxRoot } from "@talyx/sdk";
  import { ShellHomeBar, ShellTopBar } from "/src/shell/ShellTopBar.tsx";
  import { UpdateNoticeView } from "/src/shell/UpdateNotice.tsx";
  import "/src/shell/PlatformUi.css";

  window.__copied = [];
  window.__openedExternal = [];
  window.__downloads = 0;
  window.__updatesOpened = 0;

  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText: async text => { window.__copied.push(text); } },
  });

  window.__shellTestRuntime = {
    kernel: {
      definitions: new Map(),
      contributions: () => [],
      statusValues: new Map(),
      modules: new Map(),
      change: { watch: () => () => undefined },
    },
    unreadable: [],
    faults: new Map(),
    bridge: {
      subscribe: async () => ({ id: "s", close: async () => undefined }),
    },
    platform: {
      "network.pac_problem": async () => false,
      "signals.status": async () => ({ configuredPort: 8752, boundPort: 8752, state: "listening", problem: null, hasEnabledWebhooks: false }),
      "updates.read": async () => ({ current: "0.4.0", latest: null, checkedAt: null, problem: null, download: null, notes: null }),
      "updates.download": async () => { window.__downloads += 1; return {}; },
      "updates.open": async () => { window.__updatesOpened += 1; return {}; },
    },
  };

  let stateListeners = new Set();
  let currentChrome = { maximized: false, fullScreen: false, insetLeftPx: 0 };

  window.__setDesktop = (platform, chrome) => {
    currentChrome = chrome;
    stateListeners = new Set();
    window.talyxDesktop = {
      platform,
      setZoom: async () => undefined,
      openWorkspaceWindow: async () => undefined,
      onWorkspaceRequested: () => () => undefined,
      onExitRequested: () => () => undefined,
      minimizeWindow: async () => undefined,
      capturePanel: async () => ({ path: "", bytes: 0, sha256: "" }),
      toggleMaximizeWindow: async () => undefined,
      closeWindow: async () => undefined,
      isWindowMaximized: async () => currentChrome.maximized,
      getWindowChrome: async () => ({ ...currentChrome }),
      onWindowStateChanged: cb => { stateListeners.add(cb); return () => stateListeners.delete(cb); },
      openFolder: async () => undefined,
      openExternal: async url => { window.__openedExternal.push(url); },
      pickPath: async () => null,
      requestExit: async () => undefined,
      installUpdate: async () => undefined,
      confirmExit: async () => undefined,
      cancelExit: async () => undefined,
    };
    window.dispatchEvent(new Event("talyx-desktop-ready"));
  };

  window.__pushChrome = next => {
    currentChrome = next;
    for (const cb of [...stateListeners]) cb(next);
  };

  const root = createRoot(document.getElementById("root"));
  window.__renderMode = (mode, updateState) => {
    if (mode === "workspace") {
      root.render(React.createElement(TxRoot, null,
        React.createElement(ShellTopBar, {
          tabs: [{ id: "ws1", name: "Main", running: false, aiWork: 0 }],
          currentId: "ws1",
          attention: [],
          settingsAlert: false,
          onHome: () => undefined,
          onCommunity: () => undefined,
          onFault: () => undefined,
          onSelectWorkspace: () => undefined,
        }),
      ));
    } else if (mode === "home") {
      root.render(React.createElement(TxRoot, null,
        React.createElement(ShellHomeBar, {
          active: "home",
          attention: [],
          settingsAlert: false,
          onNavigate: () => undefined,
          onFault: () => undefined,
        }),
      ));
    } else if (mode === "update") {
      root.render(React.createElement(TxRoot, null,
        React.createElement(UpdateNoticeView, { state: updateState }),
      ));
    }
  };
</script>`;

describe("Desktop shell chrome and UpdateNotice installMode branches", () => {
  let server: ViteDevServer;
  let browser: Browser;
  let context: BrowserContext;
  let origin: string;
  const tmpRoot = fileURLToPath(new URL("../../../output/tmp", import.meta.url));
  mkdirSync(tmpRoot, { recursive: true });
  const cacheDir = mkdtempSync(join(tmpRoot, "talyx-vite-desktop-chrome-"));

  beforeAll(async () => {
    server = await createServer({
      root: fileURLToPath(new URL("../../", import.meta.url)),
      configFile: fileURLToPath(new URL("../../vite.config.ts", import.meta.url)),
      logLevel: "silent",
      optimizeDeps: { entries: [] },
      cacheDir,
      plugins: [{
        name: "desktop-shell-chrome-fixture",
        enforce: "pre",
        resolveId(source, importer) {
          if (source === "../kernel/runtime" && (
            importer?.includes("UpdateNotice.tsx")
            || importer?.includes("PlatformControls.tsx")
            || importer?.includes("shellChrome.ts")
          )) {
            return "\0desktop-chrome-runtime";
          }
        },
        load(id) {
          if (id === "\0desktop-chrome-runtime") {
            return "export const platformRuntime = () => window.__shellTestRuntime;";
          }
        },
        configureServer(devServer) {
          devServer.middlewares.use(fixturePath, async (request, response) => {
            response.setHeader("Content-Type", "text/html");
            response.end(await devServer.transformIndexHtml(request.originalUrl ?? fixturePath, fixture));
          });
        },
      }],
      server: { host: "127.0.0.1", port: 18583, strictPort: true },
    });
    await server.listen();
    origin = "http://127.0.0.1:18583";
    browser = await chromium.launch({ headless: true });
    context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
  }, 60_000);

  afterAll(async () => {
    await context?.close();
    await browser?.close();
    await server?.close();
    rmSync(cacheDir, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }, 60_000);

  it("renders Win32 window controls + top resize strip, and macOS inset with centered Home capsule", async () => {
    const page = await context.newPage();
    page.setDefaultTimeout(10_000);
    await page.goto(`${origin}${fixturePath}`, { waitUntil: "commit" });
    await page.waitForFunction(() => typeof (window as unknown as { __renderMode?: unknown }).__renderMode === "function", null, { timeout: 120_000 });

    // Windows unmaximized workspace top bar
    await page.evaluate(() => {
      const w = window as unknown as { __setDesktop: (p: string, c: unknown) => void; __renderMode: (m: string) => void };
      w.__setDesktop("win32", { maximized: false, fullScreen: false, insetLeftPx: 0 });
      w.__renderMode("workspace");
    });
    await page.locator(".talyx-topbar[data-desktop='win32']").waitFor();
    expect(await page.locator(".talyx-window-controls button").count()).toBe(3);
    expect(await page.locator(".talyx-window-top-resize").count()).toBe(1);

    // Maximized hides top resize strip and switches Maximize -> Restore
    await page.evaluate(() => {
      (window as unknown as { __pushChrome: (c: unknown) => void }).__pushChrome({ maximized: true, fullScreen: false, insetLeftPx: 0 });
    });
    await page.getByRole("button", { name: "Restore" }).waitFor();
    expect(await page.locator(".talyx-window-top-resize").count()).toBe(0);

    // macOS Home bar: hides Win32 controls, clears 78px inset for brand, keeps Home capsule horizontally centered
    await page.evaluate(() => {
      const w = window as unknown as { __setDesktop: (p: string, c: unknown) => void; __renderMode: (m: string) => void };
      w.__setDesktop("darwin", { maximized: false, fullScreen: false, insetLeftPx: 78 });
      w.__renderMode("home");
    });
    await page.locator(".talyx-topbar[data-desktop='darwin'][data-place='home']").waitFor();
    expect(await page.locator(".talyx-window-controls").count()).toBe(0);
    expect(await page.locator(".talyx-window-top-resize").count()).toBe(0);

    const geometry = await page.evaluate(() => {
      const header = document.querySelector(".talyx-topbar")!.getBoundingClientRect();
      const brand = document.querySelector(".talyx-brand")!.getBoundingClientRect();
      const places = document.querySelector(".talyx-places")!.getBoundingClientRect();
      return {
        brandLeft: brand.left,
        headerCenter: header.left + header.width / 2,
        placesCenter: places.left + places.width / 2,
      };
    });
    expect(geometry.brandLeft).toBeGreaterThanOrEqual(77);
    expect(Math.abs(geometry.placesCenter - geometry.headerCenter)).toBeLessThanOrEqual(2);

    // Fullscreen resets inset to 0
    await page.evaluate(() => {
      (window as unknown as { __pushChrome: (c: unknown) => void }).__pushChrome({ maximized: false, fullScreen: true, insetLeftPx: 0 });
    });
    await page.waitForFunction(() => {
      const brand = document.querySelector(".talyx-brand")!.getBoundingClientRect();
      return brand.left < 20;
    });
  }, 180_000);

  it("renders all three UpdateNotice installMode branches (in_app, command, manual)", async () => {
    const page = await context.newPage();
    page.setDefaultTimeout(10_000);
    await page.goto(`${origin}${fixturePath}`, { waitUntil: "commit" });
    await page.waitForFunction(() => typeof (window as unknown as { __renderMode?: unknown }).__renderMode === "function", null, { timeout: 120_000 });

    // 1) command mode (unsigned macOS)
    const cmdText = "bash -c 'curl -fsSL https://github.com/TalyxTerminal/TalyxTerminal/releases/download/v0.5.0/TALYX-macOS-arm64.dmg'";
    await page.evaluate((installCommand: string) => {
      const w = window as unknown as { __setDesktop: (p: string, c: unknown) => void; __renderMode: (m: string, s: unknown) => void };
      w.__setDesktop("darwin", { maximized: false, fullScreen: false, insetLeftPx: 78 });
      w.__renderMode("update", {
        current: "0.4.0",
        latest: {
          version: "0.5.0",
          url: "https://github.com/TalyxTerminal/TalyxTerminal/releases/tag/v0.5.0",
          notes: "## Changes\n- macOS support",
          publishedAt: "2026-12-25T00:00:00Z",
          installer: false,
          size: 320 * 1024 * 1024,
          installMode: "command",
          installCommand,
        },
        checkedAt: 1700000000000,
        problem: null,
        download: null,
        notes: null,
      });
    }, cmdText);

    await page.locator(".talyx-update-mark").click();
    const dialog = page.getByRole("dialog", { name: "TALYX-Fork 0.5.0 is out" });
    await dialog.waitFor({ state: "visible" });
    expect(await dialog.locator(".talyx-update-command-code").innerText()).toBe(cmdText);
    await dialog.getByRole("button", { name: "Copy command" }).click();
    await dialog.getByRole("button", { name: "Copied" }).waitFor();
    expect(await page.evaluate(() => (window as unknown as { __copied: string[] }).__copied)).toEqual([cmdText]);
    await dialog.getByRole("button", { name: "Open release page" }).click();
    expect(await page.evaluate(() => (window as unknown as { __openedExternal: string[] }).__openedExternal)).toEqual([
      "https://github.com/TalyxTerminal/TalyxTerminal/releases/tag/v0.5.0",
    ]);

    // 2) manual mode
    await page.evaluate(() => {
      const w = window as unknown as { __renderMode: (m: string, s: unknown) => void };
      w.__renderMode("update", {
        current: "0.4.0",
        latest: {
          version: "0.6.0",
          url: "https://github.com/TalyxTerminal/TalyxTerminal/releases/tag/v0.6.0",
          notes: "Manual release",
          publishedAt: "2026-12-25T00:00:00Z",
          installer: false,
          size: null,
          installMode: "manual",
          installCommand: null,
        },
        checkedAt: 1700000000000,
        problem: null,
        download: null,
        notes: null,
      });
    });
    await page.locator(".talyx-update-mark").click();
    const manualDialog = page.getByRole("dialog", { name: "TALYX-Fork 0.6.0 is out" });
    await manualDialog.waitFor({ state: "visible" });
    expect(await manualDialog.locator(".talyx-update-command-code").count()).toBe(0);
    await manualDialog.getByRole("button", { name: "Open download page" }).click();
    expect(await page.evaluate(() => (window as unknown as { __openedExternal: string[] }).__openedExternal)).toContain(
      "https://github.com/TalyxTerminal/TalyxTerminal/releases/tag/v0.6.0",
    );

    // 3) in_app mode (Windows)
    await page.evaluate(() => {
      const w = window as unknown as { __setDesktop: (p: string, c: unknown) => void; __renderMode: (m: string, s: unknown) => void };
      w.__setDesktop("win32", { maximized: false, fullScreen: false, insetLeftPx: 0 });
      w.__renderMode("update", {
        current: "0.4.0",
        latest: {
          version: "0.7.0",
          url: "https://github.com/TalyxTerminal/TalyxTerminal/releases/tag/v0.7.0",
          notes: "Windows release",
          publishedAt: "2026-12-25T00:00:00Z",
          installer: true,
          size: 17 * 1024 * 1024,
          installMode: "in_app",
          installCommand: null,
        },
        checkedAt: 1700000000000,
        problem: null,
        download: null,
        notes: null,
      });
    });
    await page.locator(".talyx-update-mark").click();
    const inAppDialog = page.getByRole("dialog", { name: "TALYX-Fork 0.7.0 is out" });
    await inAppDialog.waitFor({ state: "visible" });
    await inAppDialog.getByRole("button", { name: "Update (about 17 MB)" }).click();
    expect(await page.evaluate(() => (window as unknown as { __downloads: number }).__downloads)).toBe(1);
  }, 180_000);
});
