import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, type Browser, type BrowserContext } from "playwright";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { createServer, type ViteDevServer } from "vite";

describe("Agent narrow Bot/Chat layout", () => {
  let server: ViteDevServer;
  let browser: Browser;
  let context: BrowserContext;
  let origin: string;
  const cacheDir = mkdtempSync(join(tmpdir(), "talyx-vite-agent-layout-"));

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
        name: "agent-layout-fixture",
        enforce: "pre",
        configureServer(dev) {
          dev.middlewares.use("/__agent_layout__", async (req, res) => {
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

  it("prevents overlap in narrow Bot file header, scrolls wide Markdown tables, and keeps Summary and Jump non-occluding", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__agent_layout__`);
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

    expect(metrics.pathOverflow).toBe("ellipsis");
    expect(metrics.pathRight).toBeLessThanOrEqual(metrics.actionsLeft + 0.5);

    expect(metrics.columnWidth).toBeLessThanOrEqual(420.5);
    expect(metrics.tableClientW).toBeLessThanOrEqual(420.5);
    expect(metrics.tableScrollW).toBeGreaterThan(metrics.tableClientW);

    expect(metrics.railPosition).toBe("static");
    expect(metrics.railBottom).toBeLessThanOrEqual(metrics.centerTop + 0.5);
    expect(metrics.streamBottom).toBeLessThanOrEqual(metrics.jumpTop + 0.5);
    expect(metrics.jumpBottom).toBeLessThanOrEqual(metrics.composerTop + 0.5);

    await page.close();
  }, 30_000);
});
