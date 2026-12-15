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

    const longParagraph = "Long analytical message explaining market breadth, liquidity conditions, cross-venue spreads, and risk constraints across multiple lines so the stream genuinely overflows its narrow split container height. ".repeat(3);
    const messages = Array.from({ length: 30 }, (_, index) => ({
      id: "msg-" + (index + 1),
      text: "Message #" + (index + 1) + ": " + longParagraph,
    }));

    function LayoutHarness() {
      const [chatSummaryOpen, setChatSummaryOpen] = React.useState(true);
      const [botRailOpen, setBotRailOpen] = React.useState(true);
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
        React.createElement("div", { id: "narrow-chat-container", style: { width: "680px", height: "600px", overflow: "hidden" } },
          React.createElement("div", { className: "chat-panel", "data-list-hidden": "true" },
            React.createElement("div", { className: "chat-main" },
              React.createElement("div", { className: "chat-head" },
                React.createElement("span", { className: "chat-title-plain" }, "Narrow Chat"),
                React.createElement("span", { className: "chat-spacer" }),
                React.createElement(TxButton, { id: "toggle-chat-summary", size: "sm", onClick: () => setChatSummaryOpen(v => !v) }, chatSummaryOpen ? "Hide summary" : "Show summary"),
              ),
              React.createElement("div", { className: "chat-body" },
                React.createElement("div", { id: "narrow-chat-center", className: "chat-center" },
                  React.createElement("div", { id: "narrow-chat-stream", className: "chat-stream" },
                    React.createElement("div", { className: "chat-column" },
                      messages.map(m => React.createElement("div", { key: m.id, className: "chat-item" },
                        React.createElement("div", { className: "chat-answer-block" },
                          React.createElement("div", { className: "chat-answer" }, m.text),
                        ),
                      )),
                    ),
                  ),
                  React.createElement("div", { className: "chat-column chat-foot" },
                    React.createElement("div", { id: "narrow-chat-composer", className: "chat-box", style: { height: "72px" } }, "Chat Composer"),
                  ),
                ),
                chatSummaryOpen && React.createElement("aside", { id: "narrow-chat-rail", className: "chat-rail" },
                  React.createElement("div", { className: "chat-rail-head" }, "Summary"),
                  React.createElement("div", { className: "chat-rail-body" },
                    Array.from({ length: 8 }, (_, idx) => React.createElement("p", { key: idx, className: "chat-rail-none" }, "Summary item " + (idx + 1))),
                  ),
                ),
              ),
            ),
          ),
        ),
        React.createElement("div", { id: "narrow-bot-container", style: { width: "680px", height: "600px", overflow: "hidden" } },
          React.createElement("div", { className: "bot-panel" },
            React.createElement("aside", { className: "bot-side" }, "Side"),
            React.createElement("div", { className: "bot-main" },
              React.createElement("div", { className: "bot-head" },
                React.createElement("span", { className: "bot-title-name" }, "Signal Bot"),
                React.createElement("span", { className: "bot-spacer" }),
                React.createElement(TxButton, { id: "toggle-bot-rail", size: "sm", onClick: () => setBotRailOpen(v => !v) }, botRailOpen ? "Hide details" : "Show details"),
              ),
              React.createElement("div", { className: "bot-body" },
                React.createElement("div", { id: "narrow-bot-center", className: "bot-center" },
                  React.createElement("div", { id: "narrow-bot-stream", className: "bot-stream" },
                    React.createElement("div", { className: "bot-column" },
                      messages.map(m => React.createElement("div", { key: m.id, className: "bot-said" },
                        React.createElement("div", { className: "bot-said-items" },
                          React.createElement("div", { className: "bot-bubble chat-answer" }, m.text),
                        ),
                      )),
                    ),
                  ),
                  React.createElement("div", { className: "bot-column bot-foot" },
                    React.createElement("div", { id: "narrow-bot-composer", className: "chat-box", style: { height: "72px" } }, "Bot Composer"),
                  ),
                ),
                botRailOpen && React.createElement("aside", { id: "narrow-bot-rail", className: "bot-rail" },
                  React.createElement("div", { className: "bot-rail-body" },
                    Array.from({ length: 8 }, (_, idx) => React.createElement("p", { key: idx, className: "bot-rail-none" }, "Routine " + (idx + 1))),
                  ),
                ),
              ),
            ),
          ),
        ),
        React.createElement("div", { id: "ultra-narrow-bot-container", style: { width: "400px", height: "200px", overflow: "hidden" } },
          React.createElement("div", { className: "bot-panel" },
            React.createElement("aside", { className: "bot-side" }, "Side"),
            React.createElement("div", { className: "bot-main" },
              React.createElement("div", { id: "ultra-narrow-bot-head", className: "bot-head" },
                React.createElement(TxButton, { variant: "tool", size: "sm", className: "bot-title" },
                  React.createElement("span", { className: "bot-title-name" }, "Very Long Signal Monitoring Bot Name"),
                ),
                React.createElement("span", { id: "ultra-narrow-state", className: "bot-head-state" }, "Paused"),
                React.createElement("span", { className: "bot-spacer" }),
                React.createElement("div", { id: "ultra-narrow-actions", className: "bot-head-actions" },
                  React.createElement(TxButton, { size: "sm", variant: "quiet" }, "Resume"),
                  React.createElement(TxIconButton, { size: "sm", icon: "settings", label: "Bot settings" }),
                  React.createElement(TxIconButton, { size: "sm", icon: "columns", label: "Show details" }),
                ),
                React.createElement("span", { id: "ultra-narrow-overflow", className: "bot-head-overflow" },
                  React.createElement(TxIconButton, { size: "sm", icon: "more", label: "Bot actions" }),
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

  it("scrolls genuinely overflowing Chat messages inside 680x600 narrow split with summary expanded and collapsed", async () => {
    const page = await context.newPage();
    await page.setViewportSize({ width: 1280, height: 1400 });
    await page.goto(`${origin}/__agent_layout__`);
    await page.waitForSelector("#narrow-chat-stream");

    const measure = () => page.evaluate(() => {
      const container = document.getElementById("narrow-chat-container")!;
      const center = document.getElementById("narrow-chat-center")!;
      const stream = document.getElementById("narrow-chat-stream")!;
      const composer = document.getElementById("narrow-chat-composer")!;
      const rail = document.getElementById("narrow-chat-rail");
      stream.scrollTop = 0;
      stream.scrollTop = 360;
      const scrolledMid = stream.scrollTop;
      stream.scrollTop = stream.scrollHeight;
      const scrolledEnd = stream.scrollTop;
      return {
        containerBottom: container.getBoundingClientRect().bottom,
        composerBottom: composer.getBoundingClientRect().bottom,
        centerTop: center.getBoundingClientRect().top,
        railBottom: rail ? rail.getBoundingClientRect().bottom : null,
        scrollHeight: stream.scrollHeight,
        clientHeight: stream.clientHeight,
        scrolledMid,
        scrolledEnd,
      };
    });

    // Summary expanded
    const expanded = await measure();
    expect(expanded.railBottom).not.toBeNull();
    expect(expanded.railBottom!).toBeLessThanOrEqual(expanded.centerTop + 0.5);
    expect(expanded.composerBottom).toBeLessThanOrEqual(expanded.containerBottom + 0.5);
    expect(expanded.scrollHeight).toBeGreaterThan(expanded.clientHeight);
    expect(expanded.scrolledMid).toBeGreaterThan(0);
    expect(expanded.scrolledEnd).toBeGreaterThan(expanded.scrolledMid);

    // Collapse summary and re-verify
    await page.click("#toggle-chat-summary");
    await page.waitForSelector("#narrow-chat-rail", { state: "detached" });
    const collapsed = await measure();
    expect(collapsed.railBottom).toBeNull();
    expect(collapsed.composerBottom).toBeLessThanOrEqual(collapsed.containerBottom + 0.5);
    expect(collapsed.scrollHeight).toBeGreaterThan(collapsed.clientHeight);
    expect(collapsed.scrolledMid).toBeGreaterThan(0);
    expect(collapsed.scrolledEnd).toBeGreaterThan(collapsed.scrolledMid);

    await page.close();
  }, 30_000);

  it("scrolls genuinely overflowing Bot messages inside 680x600 narrow split without crushing bot-center when rail is expanded or collapsed", async () => {
    const page = await context.newPage();
    await page.setViewportSize({ width: 1280, height: 1400 });
    await page.goto(`${origin}/__agent_layout__`);
    await page.waitForSelector("#narrow-bot-stream");

    const measure = () => page.evaluate(() => {
      const container = document.getElementById("narrow-bot-container")!;
      const center = document.getElementById("narrow-bot-center")!;
      const stream = document.getElementById("narrow-bot-stream")!;
      const composer = document.getElementById("narrow-bot-composer")!;
      const rail = document.getElementById("narrow-bot-rail");
      stream.scrollTop = 0;
      stream.scrollTop = 360;
      const scrolledMid = stream.scrollTop;
      stream.scrollTop = stream.scrollHeight;
      const scrolledEnd = stream.scrollTop;
      return {
        containerBottom: container.getBoundingClientRect().bottom,
        composerBottom: composer.getBoundingClientRect().bottom,
        centerTop: center.getBoundingClientRect().top,
        centerWidth: center.getBoundingClientRect().width,
        railBottom: rail ? rail.getBoundingClientRect().bottom : null,
        scrollHeight: stream.scrollHeight,
        clientHeight: stream.clientHeight,
        scrolledMid,
        scrolledEnd,
      };
    });

    // Bot details rail expanded
    const expanded = await measure();
    expect(expanded.railBottom).not.toBeNull();
    expect(expanded.railBottom!).toBeLessThanOrEqual(expanded.centerTop + 0.5);
    expect(expanded.centerWidth).toBeGreaterThanOrEqual(500);
    expect(expanded.composerBottom).toBeLessThanOrEqual(expanded.containerBottom + 0.5);
    expect(expanded.scrollHeight).toBeGreaterThan(expanded.clientHeight);
    expect(expanded.scrolledMid).toBeGreaterThan(0);
    expect(expanded.scrolledEnd).toBeGreaterThan(expanded.scrolledMid);

    // Collapse Bot details rail and re-verify
    await page.click("#toggle-bot-rail");
    await page.waitForSelector("#narrow-bot-rail", { state: "detached" });
    const collapsed = await measure();
    expect(collapsed.railBottom).toBeNull();
    expect(collapsed.centerWidth).toBeGreaterThanOrEqual(500);
    expect(collapsed.composerBottom).toBeLessThanOrEqual(collapsed.containerBottom + 0.5);
    expect(collapsed.scrollHeight).toBeGreaterThan(collapsed.clientHeight);
    expect(collapsed.scrolledMid).toBeGreaterThan(0);
    expect(collapsed.scrolledEnd).toBeGreaterThan(collapsed.scrolledMid);

    // Narrow split (<480px) collapses .bot-head actions into compact overflow menu without clipping
    const headMetrics = await page.evaluate(() => {
      const head = document.getElementById("ultra-narrow-bot-head")!;
      const actions = document.getElementById("ultra-narrow-actions")!;
      const overflow = document.getElementById("ultra-narrow-overflow")!;
      const stateEl = document.getElementById("ultra-narrow-state")!;
      return {
        actionsDisplay: getComputedStyle(actions).display,
        stateDisplay: getComputedStyle(stateEl).display,
        overflowDisplay: getComputedStyle(overflow).display,
        headScrollW: head.scrollWidth,
        headClientW: head.clientWidth,
        overflowRight: overflow.getBoundingClientRect().right,
        overflowWidth: overflow.getBoundingClientRect().width,
        headRight: head.getBoundingClientRect().right,
      };
    });
    expect(headMetrics.actionsDisplay).toBe("none");
    expect(headMetrics.stateDisplay).toBe("none");
    expect(headMetrics.overflowDisplay).toBe("flex");
    expect(headMetrics.overflowWidth).toBeGreaterThan(0);
    expect(headMetrics.headScrollW).toBeLessThanOrEqual(headMetrics.headClientW + 1);
    expect(headMetrics.overflowRight).toBeLessThanOrEqual(headMetrics.headRight + 0.5);

    await page.close();
  }, 30_000);
});
