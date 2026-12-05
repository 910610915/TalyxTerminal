import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, type Browser, type BrowserContext } from "playwright";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { createServer, type ViteDevServer } from "vite";

describe("W1A frontend fixes: DeclaredSettings race, ModuleView ref, narrow Bot/Chat layout", () => {
  let server: ViteDevServer;
  let browser: Browser;
  let context: BrowserContext;
  let origin: string;
  const cacheDir = mkdtempSync(join(tmpdir(), "talyx-vite-w1a-"));

  const settingsFixture = `<div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { TxRoot } from "@talyx/sdk";
    import { DeclaredSettings } from "/src/shell/DeclaredSettings.tsx";

    const deferred = {};
    const makeDeferred = key => {
      let resolve;
      const promise = new Promise(r => { resolve = r; });
      deferred[key] = resolve;
      return promise;
    };
    window.__deferred = deferred;
    window.__configureCalls = [];

    const defs = new Map([
      ["alpha", {
        contract: {
          settings: {
            note: { title: "Note", description: "Workspace note", globalOnly: false, group: "General", schema: { type: "string" }, default: "" },
          },
        },
      }],
      ["platform", {
        contract: {
          settings: {
            proxyMode: { title: "Proxy mode", description: "", globalOnly: true, group: "Network", schema: { type: "string", enum: ["system", "custom", "direct"] }, default: "system" },
            proxyProtocol: { title: "Protocol", description: "", globalOnly: true, group: "Network", schema: { type: "string", enum: ["http", "socks5"] }, default: "http" },
            proxyHost: { title: "Host", description: "", globalOnly: true, group: "Network", schema: { type: "string" }, default: "127.0.0.1" },
            proxyPort: { title: "Port", description: "", globalOnly: true, group: "Network", schema: { type: "integer" }, default: 7890 },
            proxyUsername: { title: "Username", description: "", globalOnly: true, group: "Network", schema: { type: "string" }, default: "" },
          },
        },
      }],
    ]);

    window.__w1aRuntime = {
      kernel: { definitions: defs },
      bridge: {
        call(method, args) {
          if (method === "platform.settings.read") {
            return makeDeferred(\`read:\${args.module}:\${args.workspaceId}\`);
          }
          return Promise.resolve({});
        },
        subscribe() {
          return Promise.resolve({ close: async () => undefined });
        },
      },
      platform: {
        "network.proxy_read"() {
          return makeDeferred("proxy:read");
        },
        "network.proxy_configure"(payload) {
          window.__configureCalls.push(payload);
          return makeDeferred(\`proxy:save:\${window.__configureCalls.length}\`);
        },
        "network.test_proxy"() {
          return Promise.resolve({ ok: true, mode: "direct", route: "direct", latencyMs: 5, status: 200, errorCode: null, message: "ok" });
        },
      },
    };

    function Harness() {
      const [scope, setScope] = React.useState({ moduleId: "alpha", workspaceId: "ws-1" });
      window.__setScope = setScope;
      return React.createElement(TxRoot, null,
        React.createElement(DeclaredSettings, { moduleId: scope.moduleId, workspaceId: scope.workspaceId }),
      );
    }
    createRoot(document.getElementById("root")).render(React.createElement(Harness));
  </script>`;

  const moduleViewFixture = `<div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { ModuleView } from "@talyx/sdk";

    window.__mounts = 0;
    window.__disposes = 0;
    window.__updates = 0;
    window.__events = [];
    let latestHandlers = null;
    window.__firePing = () => latestHandlers?.ping?.({ ok: true });

    const ctx = {
      views: {
        mount(_id, _el, _props, on) {
          window.__mounts += 1;
          latestHandlers = on;
          return {
            update() { window.__updates += 1; },
            dispose() { window.__disposes += 1; },
          };
        },
      },
    };

    function Parent() {
      const [count, setCount] = React.useState(1);
      window.__bump = () => setCount(n => n + 1);
      return React.createElement(ModuleView, {
        id: "demo.view",
        props: { count },
        on: { ping: () => window.__events.push(count) },
        context: ctx,
      });
    }
    createRoot(document.getElementById("root")).render(React.createElement(Parent));
  </script>`;

  const layoutFixture = `<style>html, body, #root { margin: 0; padding: 0; width: 100%; height: 100%; }</style>
  <div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { TxButton, TxIconButton, TxRoot } from "@talyx/sdk";
    import { Markdown } from "/../modules/agent/frontend/cards/markdown.tsx";
    import "/../modules/agent/frontend/chat/chat.css";
    import "/../modules/agent/frontend/bot/bot.css";

    const wideTable = [
      "| Col1 | Col2 | Col3 | Col4 | Col5 | Col6 | Col7 | Col8 |",
      "|---|---|---|---|---|---|---|---|",
      "| ValueAlpha12345 | ValueBeta12345 | ValueGamma12345 | ValueDelta12345 | ValueEpsilon123 | ValueZeta123456 | ValueEta1234567 | ValueTheta12345 |",
    ].join("\\n");

    function LayoutHarness() {
      return React.createElement(TxRoot, null,
        React.createElement("div", { id: "bot-wrap", style: { width: "360px", height: "220px", display: "flex", flexDirection: "column" } },
          React.createElement("div", { className: "bot-exp-file" },
            React.createElement("div", { className: "bot-exp-file-head" },
              React.createElement(TxIconButton, { size: "sm", icon: "arrow-left", label: "Back" }),
              React.createElement("span", { id: "exp-path", className: "bot-exp-path", title: "/workspace/experience/lessons.md" }, "/workspace/experience/lessons.md"),
              React.createElement("div", { id: "exp-actions", className: "bot-exp-file-actions" },
                React.createElement(TxButton, { size: "sm", variant: "quiet" }, "Show in folder"),
                React.createElement(TxButton, { size: "sm", variant: "quiet" }, "Cancel"),
                React.createElement(TxButton, { size: "sm", variant: "primary" }, "Save"),
              ),
            ),
          ),
        ),
        React.createElement("div", { id: "chat-wrap", style: { width: "420px", height: "420px" } },
          React.createElement("div", { className: "chat-panel" },
            React.createElement("div", { className: "chat-main" },
              React.createElement("div", { className: "chat-body" },
                React.createElement("div", { id: "chat-center", className: "chat-center" },
                  React.createElement("div", { id: "chat-stream", className: "chat-stream" },
                    React.createElement("div", { id: "chat-column", className: "chat-column" },
                      React.createElement("div", { className: "chat-item" },
                        React.createElement("div", { className: "chat-answer-block" },
                          React.createElement("div", { className: "chat-answer" },
                            React.createElement(Markdown, { text: wideTable, renderers: { reference: () => null, link: l => l } }),
                          ),
                        ),
                      ),
                    ),
                  ),
                  React.createElement("div", { className: "chat-column chat-foot" },
                    React.createElement("div", { id: "jump-bar", className: "chat-jump-bar" },
                      React.createElement(TxIconButton, { className: "chat-jump", variant: "outline", icon: "arrow-down", label: "Jump to latest" }),
                    ),
                    React.createElement("div", { id: "composer-box", className: "chat-composer", style: { height: "48px" } }, "Composer"),
                  ),
                ),
                React.createElement("aside", { id: "chat-rail", className: "chat-rail" },
                  React.createElement("div", { className: "chat-rail-head" }, "Summary"),
                  React.createElement("div", { className: "chat-rail-body" }, React.createElement("p", { className: "chat-rail-none" }, "Items")),
                ),
              ),
            ),
          ),
        ),
      );
    }
    createRoot(document.getElementById("root")).render(React.createElement(LayoutHarness));
  </script>`;

  beforeAll(async () => {
    const webRoot = fileURLToPath(new URL("../../../../web", import.meta.url));
    server = await createServer({
      root: webRoot,
      configFile: join(webRoot, "vite.config.ts"),
      logLevel: "silent",
      optimizeDeps: { entries: [] },
      cacheDir,
      plugins: [{
        name: "w1a-ui-fixtures",
        enforce: "pre",
        resolveId(source, importer) {
          if (source === "../kernel/runtime" && importer?.includes("DeclaredSettings.tsx")) return "\0w1a-runtime";
        },
        load(id) {
          if (id === "\0w1a-runtime") return "export const platformRuntime=()=>window.__w1aRuntime;";
        },
        configureServer(dev) {
          dev.middlewares.use("/__w1a_settings__", async (req, res) => {
            res.setHeader("Content-Type", "text/html");
            res.end(await dev.transformIndexHtml(req.originalUrl!, settingsFixture));
          });
          dev.middlewares.use("/__w1a_module_view__", async (req, res) => {
            res.setHeader("Content-Type", "text/html");
            res.end(await dev.transformIndexHtml(req.originalUrl!, moduleViewFixture));
          });
          dev.middlewares.use("/__w1a_layout__", async (req, res) => {
            res.setHeader("Content-Type", "text/html");
            res.end(await dev.transformIndexHtml(req.originalUrl!, layoutFixture));
          });
        },
      }],
      server: { host: "127.0.0.1", port: 0 },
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

  it("ignores stale DeclaredSettings reads across rapid switches and locks NetworkProxyGroup before load and during save", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__w1a_settings__`);
    await page.waitForFunction(() => Boolean((window as unknown as { __deferred?: Record<string, unknown> }).__deferred?.["read:alpha:ws-1"]));

    // Switch immediately to ws-2 before ws-1 resolves, resolve ws-2 first, then resolve stale ws-1.
    await page.evaluate(() => {
      const w = window as unknown as {
        __setScope: (s: { moduleId: string; workspaceId: string }) => void;
      };
      w.__setScope({ moduleId: "alpha", workspaceId: "ws-2" });
    });
    await page.waitForFunction(() => Boolean((window as unknown as { __deferred?: Record<string, unknown> }).__deferred?.["read:alpha:ws-2"]));
    await page.evaluate(() => {
      const d = (window as unknown as { __deferred: Record<string, (v: unknown) => void> }).__deferred;
      d["read:alpha:ws-2"]({ values: { note: { value: "fresh-ws-2", source: "workspace", globalOnly: false } } });
    });
    await page.waitForFunction(() => (document.querySelector("input[aria-label='Note']") as HTMLInputElement | null)?.value === "fresh-ws-2");

    // Late ws-1 response must be ignored (must NOT overwrite ws-2 or stick on Loading…)
    await page.evaluate(() => {
      const d = (window as unknown as { __deferred: Record<string, (v: unknown) => void> }).__deferred;
      d["read:alpha:ws-1"]({ values: { note: { value: "stale-ws-1", source: "workspace", globalOnly: false } } });
    });
    await page.waitForTimeout(50);
    const val = await page.locator("input[aria-label='Note']").inputValue();
    expect(val).toBe("fresh-ws-2");

    // Switch to platform global to verify NetworkProxyGroup pre-load & saving locks
    await page.evaluate(() => {
      (window as unknown as { __setScope: (s: { moduleId: string; workspaceId: string }) => void })
        .__setScope({ moduleId: "platform", workspaceId: "global" });
    });
    await page.waitForFunction(() => Boolean((window as unknown as { __deferred?: Record<string, unknown> }).__deferred?.["read:platform:global"]));
    await page.evaluate(() => {
      const d = (window as unknown as { __deferred: Record<string, (v: unknown) => void> }).__deferred;
      d["read:platform:global"]({
        values: {
          proxyMode: { value: "system", source: "default", globalOnly: true },
          proxyProtocol: { value: "http", source: "default", globalOnly: true },
          proxyHost: { value: "127.0.0.1", source: "default", globalOnly: true },
          proxyPort: { value: 7890, source: "default", globalOnly: true },
          proxyUsername: { value: "", source: "default", globalOnly: true },
        },
      });
    });
    await page.waitForFunction(() => Boolean((window as unknown as { __deferred?: Record<string, unknown> }).__deferred?.["proxy:read"]));

    // Before proxy:read finishes (saved === null), Direct button must be disabled
    const directBtn = page.getByRole("button", { name: "Direct" });
    expect(await directBtn.isDisabled()).toBe(true);

    // Resolve proxy:read -> buttons become enabled
    await page.evaluate(() => {
      const d = (window as unknown as { __deferred: Record<string, (v: unknown) => void> }).__deferred;
      d["proxy:read"]({ mode: "system", protocol: "http", host: "127.0.0.1", port: 7890, username: "", passwordConfigured: false });
    });
    await page.waitForFunction(() => !(document.querySelector("[data-setting='proxyMode'] button[aria-pressed='false']") as HTMLButtonElement | null)?.disabled);

    // Click Direct -> triggers save and locks segmented controls while saving is in-flight
    await directBtn.click();
    await page.waitForFunction(() => Boolean((window as unknown as { __deferred?: Record<string, unknown> }).__deferred?.["proxy:save:1"]));
    expect(await page.getByRole("button", { name: "Follow system proxy" }).isDisabled()).toBe(true);

    await page.evaluate(() => {
      const d = (window as unknown as { __deferred: Record<string, (v: unknown) => void> }).__deferred;
      d["proxy:save:1"]({ mode: "direct", protocol: "http", host: "127.0.0.1", port: 7890, username: "", passwordConfigured: false });
    });
    await page.waitForFunction(() => !(document.querySelector("[data-setting='proxyMode'] button") as HTMLButtonElement | null)?.disabled);
    await page.close();
  }, 30_000);

  it("keeps ModuleView mounted across inline on handler updates while invoking the latest callback", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__w1a_module_view__`);
    await page.waitForFunction(() => (window as unknown as { __mounts?: number }).__mounts === 1);

    await page.evaluate(() => {
      const w = window as unknown as { __bump: () => void; __firePing: () => void };
      w.__firePing();
      w.__bump();
    });
    await page.waitForFunction(() => (window as unknown as { __updates?: number }).__updates! >= 1);
    await page.evaluate(() => {
      const w = window as unknown as { __bump: () => void; __firePing: () => void };
      w.__firePing();
      w.__bump();
    });
    await page.waitForTimeout(50);
    await page.evaluate(() => (window as unknown as { __firePing: () => void }).__firePing());

    const stats = await page.evaluate(() => {
      const w = window as unknown as { __mounts: number; __disposes: number; __events: number[] };
      return { mounts: w.__mounts, disposes: w.__disposes, events: w.__events };
    });
    expect(stats.mounts).toBe(1);
    expect(stats.disposes).toBe(0);
    expect(stats.events).toEqual([1, 2, 3]);
    await page.close();
  }, 30_000);

  it("prevents overlap in narrow Bot file header, scrolls wide Markdown tables, and keeps Summary and Jump non-occluding", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__w1a_layout__`);
    await page.waitForSelector(".agent-md-table");

    const metrics = await page.evaluate(() => {
      const pathEl = document.getElementById("exp-path")!;
      const actionsEl = document.getElementById("exp-actions")!;
      const tableWrap = document.querySelector(".agent-md-table") as HTMLElement;
      const column = document.getElementById("chat-column")!;
      const rail = document.getElementById("chat-rail")!;
      const center = document.getElementById("chat-center")!;
      const stream = document.getElementById("chat-stream")!;
      const jumpBar = document.getElementById("jump-bar")!;
      const composer = document.getElementById("composer-box")!;

      return {
        pathRight: pathEl.getBoundingClientRect().right,
        actionsLeft: actionsEl.getBoundingClientRect().left,
        pathOverflow: getComputedStyle(pathEl).textOverflow,
        tableClientW: tableWrap.clientWidth,
        tableScrollW: tableWrap.scrollWidth,
        columnWidth: column.getBoundingClientRect().width,
        railBottom: rail.getBoundingClientRect().bottom,
        centerTop: center.getBoundingClientRect().top,
        railPosition: getComputedStyle(rail).position,
        streamBottom: stream.getBoundingClientRect().bottom,
        jumpTop: jumpBar.getBoundingClientRect().top,
        jumpBottom: jumpBar.getBoundingClientRect().bottom,
        composerTop: composer.getBoundingClientRect().top,
      };
    });

    // 1. Narrow Bot experience file header path truncates cleanly without overlapping actions
    expect(metrics.pathOverflow).toBe("ellipsis");
    expect(metrics.pathRight).toBeLessThanOrEqual(metrics.actionsLeft + 0.5);

    // 2. Wide Markdown table scrolls horizontally inside .agent-md-table without widening column past 420px
    expect(metrics.columnWidth).toBeLessThanOrEqual(420.5);
    expect(metrics.tableClientW).toBeLessThanOrEqual(420.5);
    expect(metrics.tableScrollW).toBeGreaterThan(metrics.tableClientW);

    // 3. Summary rail docks in flow above chat center (no overlap) and Jump bar sits cleanly between stream and composer
    expect(metrics.railPosition).toBe("static");
    expect(metrics.railBottom).toBeLessThanOrEqual(metrics.centerTop + 0.5);
    expect(metrics.streamBottom).toBeLessThanOrEqual(metrics.jumpTop + 0.5);
    expect(metrics.jumpBottom).toBeLessThanOrEqual(metrics.composerTop + 0.5);

    await page.close();
  }, 30_000);
});
