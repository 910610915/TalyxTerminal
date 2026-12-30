import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, type Browser, type BrowserContext } from "playwright";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { createServer, type ViteDevServer } from "vite";

describe("Shell browser widgets: Panel ErrorBoundary, TxSplit, DeclaredSettings, and ModuleView", () => {
  let server: ViteDevServer;
  let browser: Browser;
  let context: BrowserContext;
  let origin: string;
  const cacheDir = mkdtempSync(join(tmpdir(), "talyx-vite-shell-widgets-"));

  const backFixture = `<div id="root"></div><script type="module">
    import React, {useState} from "react";
    import {createRoot} from "react-dom/client";
    import {usePanelBack, requestPanelBack} from "@talyx/sdk";
    import {useWorkspaceBack} from "/src/shell/workspaceBack.ts";
    const h = React.createElement;
    function Page({id}) {
      const ctx = {panelRef:{panelId:id}};
      const [level, set] = useState(2);
      usePanelBack(ctx, () => { if (!level) return false; set(0); return true; });
      usePanelBack(ctx, () => { if (level !== 2) return false; set(1); return true; }, "detail");
      return h("button", {id, onClick:()=>requestPanelBack(ctx)}, id + level);
    }
    function Frame() {
      const [active, choose] = useState("left");
      const back = useWorkspaceBack({activePanelId:active, panels:[{id:"left"},{id:"right"}]}, choose, ()=>choose("home"));
      return h("div", {}, h("button",{id:"global",onClick:back},active),
        h("button",{id:"select",onClick:()=>choose("right")},"select"),
        h(Page,{id:"left"}), h(Page,{id:"right"}), h("input"), h("div",{role:"dialog",hidden:true},"modal"));
    }
    createRoot(document.querySelector("#root")).render(h(React.StrictMode,{},h(Frame)));
  </script>`;

  const boundaryFixture = `<div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { ModuleContextProvider, TxRoot } from "@talyx/sdk";
    import { FrontendKernel } from "/src/kernel/registry.ts";
    import { RegisteredPanelHost } from "/src/kernel/RegisteredPanelHost.tsx";
    const kernel = new FrontendKernel();
    window.__shellTestRuntime = { kernel, faults: new Map(), retry: async () => undefined };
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
    window.__shellTestRuntime = { kernel, faults: new Map(), retry: async () => undefined };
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
    window.__shellTestRuntime = { kernel, faults: new Map(), retry: async () => undefined };
    const item = {
      id: "healthy", name: "Healthy", version: "1.0.0", description: "Fixture", source: "official",
      enabled: true, state: "ready", problem: null, digest: "d3", assetBase: "/m/healthy/assets/",
      manifest: { manifestVersion: 5, id: "healthy", name: "Healthy", version: "1.0.0", entries: {}, panels: { main: { title: "Healthy" } } },
      contract: { contractVersion: "1", module: "healthy", actions: {}, streams: {}, events: {}, extensionPoints: {}, settings: {}, $defs: {} },
    };
    kernel.setDefinitions([item]);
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

  const quantDefaultsFixture = `<div id="root"></div><script type="module">
    import React from "react";
    import {createRoot} from "react-dom/client";
    import {TxRoot, TxToastProvider, TxTooltipProvider, installLanguage} from "@talyx/sdk";
    import {installDesignSystem} from "/src/design/installDesignSystem.ts";
    import {PlatformControls, openPlatformSettings} from "/src/shell/PlatformControls.tsx";
    import {ProductContext} from "/src/productExtensions.ts";
    import {desktop} from "/src/product/desktop.tsx";
    import "/src/shell/PlatformUi.css";
    import {Composer} from "../modules/agent/frontend/chat/Composer.tsx";
    import "../modules/agent/frontend/chat/chat.css";
    import {QuantHome} from "../modules/quant/frontend/home/QuantHome.tsx";
    import contract from "../modules/quant/public/contract.json";
    import quant from "../modules/quant/locales/zh-CN.json";
    import agent from "../modules/agent/locales/zh-CN.json";
    installLanguage("zh-CN",{quant,agent,platform: ${JSON.stringify(JSON.parse(readFileSync(new URL("../../../host/locales/zh-CN.json",import.meta.url),"utf8")))}});
    installDesignSystem();
    const values=Object.fromEntries(Object.entries(contract.settings).map(([key,x])=>[key,{value:x.default,source:"default"}]));
    const def={id:"quant", name:"Quant",contract,state:"ready"};
    window.__shellTestRuntime = {
      kernel: { definitions:new Map([["quant",def]]), contributions:()=>[], statusValues:new Map(),
        modules:new Map(), change:{watch:()=>()=>undefined} },
      faults:new Map(),unreadable:[],
      platform:{"network.pac_problem":async()=>false,"updates.read":async()=>({current:"0.3.5"}),
        "settings.read":async()=>({values:{}})},
      bridge:{subscribe:async()=>({close:async()=>{}}),call:async(action,args)=>{
        if(action==="platform.settings.write"){
          for(const [k,v] of Object.entries(args.values))values[k]={value:v,source:"global"};
        }
        return {values:structuredClone(values)};
      }}
    };
    const h=React.createElement, ctx={platform:{settings:{open:openPlatformSettings}},
      workspace:{identity:{get:()=>null}},events:{subscribe:async()=>({close:async()=>{}})},
      routes:{fetch:async()=>new Response(JSON.stringify({items:[],counts:{}}))}};
    createRoot(document.getElementById("root")).render(h(TxRoot,null,h(TxTooltipProvider,null,h(TxToastProvider,null,
      h(ProductContext.Provider,{value:desktop},h(PlatformControls)),
      h("div",{style:{height:370}},h(QuantHome,{ctx,all:false,presets:[]})),
      h("div",{className:"chat-panel",style:{width:400,height:170}},h(Composer,{
        choices:{permission:"auto",plan:false,model:"",thinking:"high"},models:[],commands:[],queued:[],allowedCount:0,
        onQuantDefaults:()=>ctx.platform.settings.open("quant")
      }))
    ))));
  </script>`;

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

    window.__shellTestRuntime = {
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

  const titleBarFixture = `<div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { TxDialog, TxRoot } from "@talyx/sdk";
    import { pressBelongsToBar } from "/src/shell/titleBarPress.ts";

    window.__drags = 0;
    function App() {
      const [open, setOpen] = React.useState(true);
      const onPointerDown = event => {
        if (event.button !== 0 || !(event.target instanceof Element)) return;
        if (!pressBelongsToBar(event.currentTarget, event.target)) return;
        window.__drags += 1;
      };
      return React.createElement(TxRoot, null,
        React.createElement("header", { className: "talyx-topbar", style: { height: "48px", width: "600px" }, onPointerDown },
          React.createElement("div", { "data-testid": "bar-space", style: { width: "200px", height: "48px" } }, "Bar"),
          React.createElement(TxDialog, {
            open, onOpenChange: setOpen, title: "Portalled dialog",
          }, React.createElement("div", { "data-testid": "portal-body" }, "Inside portal")),
        ),
      );
    }
    createRoot(document.getElementById("root")).render(React.createElement(App));
  </script>`;

  const dialogDragFixture = `<style>html,body,#root{margin:0;width:100%;height:100%}</style>
    <div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { TxButton, TxDialog, TxRoot } from "@talyx/sdk";
    import { applyLayoutScale } from "/src/design/layoutScale.ts";

    window.__applyScale = scale => applyLayoutScale(scale);
    function App() {
      const [open, setOpen] = React.useState(true);
      const [draggable, setDraggable] = React.useState(true);
      const [tall, setTall] = React.useState(false);
      window.__setOpen = setOpen;
      window.__setDraggable = setDraggable;
      window.__setTall = setTall;
      return React.createElement(TxRoot, null,
        React.createElement(TxDialog, {
          open, dim: false, draggable, onOpenChange: setOpen, title: "Floating settings",
          footer: React.createElement(TxButton, { size: "sm", onClick: () => setOpen(false) }, "Done"),
        },
          React.createElement("div", { style: { height: tall ? "360px" : "100px", width: "360px" } },
            React.createElement("button", { type: "button", id: "grow-btn", onClick: () => setTall(v => !v) }, "Toggle height"),
          ),
        ),
      );
    }
    createRoot(document.getElementById("root")).render(React.createElement(App));
  </script>`;

  const dialogHeadControlFixture = `<style>html,body,#root{margin:0;width:100%;height:100%}</style>
    <div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { TxDialog, TxRoot } from "@talyx/sdk";

    function App() {
      const [clicks, setClicks] = React.useState(0);
      window.__headClicks = () => clicks;
      return React.createElement(TxRoot, null,
        React.createElement(TxDialog, {
          open: true, preview: true, draggable: true, onOpenChange: () => undefined,
          title: React.createElement("div", { style: { display: "flex", justifyContent: "space-between", alignItems: "center" } },
            React.createElement("span", null, "Title"),
            React.createElement("button", { type: "button", id: "head-btn", onClick: () => setClicks(n => n + 1) }, "Action"),
          ),
        }, React.createElement("div", { style: { width: "320px", height: "120px" } }, "Body")),
      );
    }
    createRoot(document.getElementById("root")).render(React.createElement(App));
  </script>`;

  const sliderFixture = `<div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { TxField, TxRoot, TxSlider } from "@talyx/sdk";

    window.__changes = [];
    window.__commits = [];
    function App() {
      const [val, setVal] = React.useState(50);
      const [fine, setFine] = React.useState(0.005);
      const [err, setErr] = React.useState(undefined);
      const [tag, setTag] = React.useState("v1");
      window.__setErr = setErr;
      window.__setTag = setTag;
      return React.createElement(TxRoot, null,
        React.createElement(TxField, { label: "Fill opacity", hint: "Adjust fill", error: err },
          React.createElement(TxSlider, {
            min: 0, max: 100, step: 1, suffix: "%", value: val,
            onValueChange: v => { window.__changes.push(v); setVal(v); },
            onValueCommit: v => { window.__commits.push(v); window.__lastCommitTag = tag; },
          }),
        ),
        React.createElement(TxField, { label: "Fine step" },
          React.createElement(TxSlider, {
            min: 0, max: 0.05, step: 0.005, value: fine,
            onValueChange: setFine,
          }),
        ),
        React.createElement(TxSlider, {
          "aria-label": "Locked", min: 0, max: 100, value: 40, disabled: true,
          onValueChange: () => undefined,
        }),
        React.createElement(TxSlider, {
          "aria-label": "Forced focus", min: 0, max: 100, value: 60, "data-force": "focus",
          onValueChange: () => undefined,
        }),
      );
    }
    createRoot(document.getElementById("root")).render(React.createElement(App));
  </script>`;

  const externalAiFixture = `<div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { TxRoot } from "@talyx/sdk";
    import { ExternalAiSection, PlatformControls, openPlatformSettings } from "/src/shell/PlatformControls.tsx";

    let sessions = [
      {
        sessionId: "sess-1",
        client: "claude-code",
        clientVersion: "1.4.0",
        mode: "unified",
        workspaceId: null,
        workspaceName: null,
        workspaceOpen: false,
        connectedAt: new Date().toISOString(),
        lastActiveAt: new Date().toISOString(),
      },
      {
        sessionId: "sess-2",
        client: "codex",
        clientVersion: "0.9.0",
        mode: "locked",
        workspaceId: "ws-alpha",
        workspaceName: "Alpha",
        workspaceOpen: true,
        connectedAt: new Date().toISOString(),
        lastActiveAt: new Date().toISOString(),
      },
    ];
    window.__disconnected = [];
    window.__copied = [];
    window.__aiCallsCount = 0;
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: {
        writeText: async text => { window.__copied.push(text); },
      },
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
      platform: {
        "network.pac_problem": async () => false,
        "signals.status": async () => ({ configuredPort: 8752, boundPort: 8752, state: "listening", problem: null, hasEnabledWebhooks: false }),
        "updates.read": async () => ({ current: "0.3.3", latest: null, checkedAt: null, problem: null, download: null, notes: null }),
        "settings.read": async () => ({ module: "platform", workspaceId: "global", values: {} }),
        "ai.external_status": async () => ({
          port: 18765,
          unifiedUrl: "http://127.0.0.1:18765/mcp",
          jsonConfig: '{"mcpServers":{"talyx":{"type":"http","url":"http://127.0.0.1:18765/mcp"}}}',
          stdioCommand: "python",
          stdioArgs: ["-B", "-m", "host.mcp_bridge"],
          stdioJsonConfig: '{"mcpServers":{"talyx":{"command":"python","args":["-B","-m","host.mcp_bridge"]}}}',
          workspaces: [{ workspaceId: "ws-alpha", name: "Alpha", url: "http://127.0.0.1:18765/mcp/workspaces/ws-alpha" }],
          sessions: [...sessions],
        }),
        "ai.external_disconnect": async ({ sessionId }) => {
          window.__disconnected.push(sessionId);
          sessions = sessions.filter(item => item.sessionId !== sessionId);
          return { sessionId, disconnected: true };
        },
        "ai.calls": async () => {
          window.__aiCallsCount += 1;
          return [
            {
              callId: "c-1",
              capability: "chart.read_chart",
              caller: { origin: "ai", module: null, workspaceId: "ws-alpha", ai: { client: "codex", conversation: "sess-2" } },
              startedAt: new Date().toISOString(),
              endedAt: new Date().toISOString(),
              ok: true,
              error: null,
              summary: '{"charts":1}',
            },
            {
              callId: "c-other",
              capability: "market.read_data",
              caller: { origin: "ai", module: null, workspaceId: "ws-alpha", ai: { client: "other", conversation: "sess-other" } },
              startedAt: new Date().toISOString(),
              endedAt: new Date().toISOString(),
              ok: true,
              error: null,
              summary: "{}",
            },
          ];
        },
      },
    };
    window.__openPlatformSettings = openPlatformSettings;
    createRoot(document.getElementById("root")).render(
      React.createElement(
        TxRoot,
        null,
        React.createElement(ExternalAiSection),
        React.createElement(PlatformControls),
      ),
    );
  </script>`;

  const externalSignalsFixture = `<div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { TxRoot } from "@talyx/sdk";
    import { ExternalSignalsSection } from "/src/shell/ExternalSignalsSettings.tsx";
    import { PlatformControls, openPlatformSettings } from "/src/shell/PlatformControls.tsx";

    let seqCounter = 41;
    let secretVersion = 1;
    let channels = [
      {
        channelId: "sig_out001",
        name: "Remote SSE",
        kind: "sse",
        enabled: true,
        state: "connected",
        problem: null,
        lastReceivedAt: Date.now() - 120_000,
        configured: true,
        hasSecret: true,
        webhookUrl: null,
        authMode: "bearer",
        headerName: "Authorization",
        rateLimitPerMin: null,
        url: "https://feed.example.com/events",
        headers: { "X-Client": "talyx" },
        lastEventId: "10",
        createdAt: "2026-12-14T00:00:00Z",
        updatedAt: "2026-12-14T00:00:00Z",
        revision: 1,
      },
    ];
    const auditPages = {
      initial: [
        { id: 102, timestamp: Date.now() - 30_000, channelId: "sig_out001", channelName: "Remote SSE", direction: "outbound", outcome: "connected", code: "connected", detail: "Connected to stream", statusCode: 200 },
        { id: 101, timestamp: Date.now() - 60_000, channelId: "sig_out001", channelName: "Remote SSE", direction: "outbound", outcome: "rejected", code: "invalid_payload", detail: "Malformed JSON", statusCode: 400 },
      ],
      more: [
        { id: 100, timestamp: Date.now() - 90_000, channelId: "sig_out001", channelName: "Remote SSE", direction: "system", outcome: "info", code: "channel_created", detail: "Created sse channel", statusCode: null },
      ],
    };
    const changeListeners = new Set();
    window.__emitSignalChange = change => {
      for (const fn of changeListeners) fn(change);
    };
    window.__configureCalls = [];
    window.__logCalls = [];
    window.__copied = [];
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: {
        writeText: async text => { window.__copied.push(text); },
      },
    });
    let webhookPort = 8752;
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
        subscribe(stream, _params, onItem) {
          if (stream === "platform.signals.changes") {
            changeListeners.add(onItem);
            return Promise.resolve({ close: async () => { changeListeners.delete(onItem); } });
          }
          return Promise.resolve({ close: async () => undefined });
        },
      },
      platform: {
        "network.pac_problem": async () => false,
        "updates.read": async () => ({ current: "0.3.6", latest: null, checkedAt: null, problem: null, download: null, notes: null }),
        "settings.read": async () => ({ module: "platform", workspaceId: "global", values: { signalWebhookPort: { value: webhookPort, source: "default", globalOnly: true } } }),
        "settings.write": async ({ values }) => {
          if (typeof values?.signalWebhookPort === "number") webhookPort = values.signalWebhookPort;
          return { module: "platform", workspaceId: "global", values: { signalWebhookPort: { value: webhookPort, source: "global", globalOnly: true } } };
        },
        "signals.status": async () => ({
          configuredPort: webhookPort,
          boundPort: webhookPort,
          state: "listening",
          problem: null,
          hasEnabledWebhooks: channels.some(item => item.kind === "webhook" && item.enabled),
        }),
        "signals.channels": async () => channels.map(item => ({ ...item })),
        "signals.configure": async input => {
          window.__configureCalls.push(input);
          if (input.operation === "create") {
            const id = input.kind === "webhook" ? "sig_hook01" : "sig_new01";
            const authMode = input.authMode || (input.kind === "webhook" ? "body_secret" : "none");
            const created = {
              channelId: id,
              name: input.name,
              kind: input.kind,
              enabled: true,
              state: input.kind === "webhook" ? "listening" : "connecting",
              problem: null,
              lastReceivedAt: null,
              configured: true,
              hasSecret: input.kind === "webhook" || authMode !== "none",
              webhookUrl: input.kind === "webhook"
                ? "http://127.0.0.1:" + webhookPort + "/hooks/signals/" + id + (authMode === "query_token" ? "?token=<secret>" : "")
                : null,
              authMode,
              headerName: input.headerName ?? null,
              secretField: authMode === "body_secret" ? (input.secretField || "secret") : null,
              dedupMode: input.dedupMode || "header_only",
              rateLimitPerMin: input.kind === "webhook" ? (input.rateLimitPerMin ?? 60) : null,
              url: input.url ?? null,
              headers: input.headers ?? {},
              subscribeMessage: input.subscribeMessage ?? null,
              lastEventId: null,
              createdAt: "2026-12-14T00:00:00Z",
              updatedAt: "2026-12-14T00:00:00Z",
              revision: 1,
            };
            channels = [...channels, created];
            return {
              channel: created,
              channels: channels.map(item => ({ ...item })),
              secret: input.kind === "webhook" ? (input.secret || "sec_initial_" + secretVersion) : null,
            };
          }
          if (input.operation === "rotate_secret") {
            secretVersion += 1;
            const target = channels.find(item => item.channelId === input.channelId);
            return {
              channel: target,
              channels: channels.map(item => ({ ...item })),
              secret: "sec_rotated_" + secretVersion,
            };
          }
          if (input.operation === "clear_records") {
            const target = channels.find(item => item.channelId === input.channelId);
            return { channel: target, channels: channels.map(item => ({ ...item })), secret: null, clearedCount: 3 };
          }
          if (input.operation === "update") {
            channels = channels.map(item => item.channelId === input.channelId
              ? {
                ...item,
                name: input.name ?? item.name,
                enabled: input.enabled ?? item.enabled,
                state: (input.enabled ?? item.enabled) ? (item.kind === "webhook" ? "listening" : "connected") : "disabled",
                hasSecret: input.clearSecret ? false : item.hasSecret,
                headers: input.headers ?? item.headers,
              }
              : item);
            const target = channels.find(item => item.channelId === input.channelId);
            return { channel: target, channels: channels.map(item => ({ ...item })), secret: null };
          }
          if (input.operation === "delete") {
            channels = channels.filter(item => item.channelId !== input.channelId);
            return { channel: null, channels: channels.map(item => ({ ...item })), secret: null };
          }
          return { channel: null, channels: channels.map(item => ({ ...item })), secret: null };
        },
        "signals.test": async ({ channelId }) => {
          const target = channels.find(item => item.channelId === channelId);
          return {
            ok: true,
            channelId,
            kind: target?.kind ?? "webhook",
            latencyMs: 3,
            status: 200,
            signalId: null,
            seq: null,
            message: target?.kind === "webhook" ? "Webhook endpoint and credentials verified (3 ms)" : "Connected (3 ms)",
          };
        },
        "signals.simulate": async ({ channelId }) => {
          seqCounter += 1;
          return {
            ok: true,
            channelId,
            accepted: 1,
            duplicates: 0,
            ids: ["sig-sim-" + seqCounter],
            seqs: [seqCounter],
            message: "Simulated signal recorded (seq " + seqCounter + ")",
          };
        },
        "signals.log": async input => {
          window.__logCalls.push(input);
          const pool = input.cursor === "101" ? auditPages.more : auditPages.initial;
          const filtered = pool.filter(entry =>
            (!input.channelId || entry.channelId === input.channelId)
            && (!input.outcome || entry.outcome === input.outcome),
          );
          return {
            entries: filtered,
            nextCursor: !input.cursor && !input.outcome ? "101" : null,
          };
        },
      },
    };
    window.__openPlatformSettings = openPlatformSettings;
    function Harness() {
      const [scope, setScope] = React.useState("global");
      window.__setSignalScope = setScope;
      return React.createElement(
        TxRoot,
        null,
        React.createElement(ExternalSignalsSection, { workspaceId: scope, onSwitchToGlobal: () => setScope("global") }),
        React.createElement(PlatformControls),
      );
    }
    createRoot(document.getElementById("root")).render(React.createElement(Harness));
  </script>`;

  const communityFixture = `<style>html,body,#root{margin:0;width:100%;height:100%;overflow:hidden}</style>
    <div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { TxDialog } from "@talyx/sdk";
    import { FrontendKernel } from "/src/kernel/registry.ts";
    import CommunityScreen from "/src/shell/CommunityScreen.tsx";

    const kernel = new FrontendKernel();
    const longParagraph = "Long description line for scrolling verification. ".repeat(60);
    const definitions = [
      {
        id: "chart", name: "Chart", version: "1.0.0", description: longParagraph, source: "official",
        enabled: true, state: "ready", problem: null, pid: 101, digest: "d-chart", assetBase: "",
        manifest: {
          manifestVersion: 5, id: "chart", name: "Chart", version: "1.0.0",
          entries: {}, panels: { main: { title: "Chart", icon: "chart", launcher: true } },
        },
        contract: {
          contractVersion: "1", module: "chart",
          actions: {
            open: { description: "Open a chart panel" },
            read_data: { description: "Read OHLCV bars for an instrument" },
            user_secret_action: { description: "Only for user UI", callers: ["user"] },
          },
          streams: {}, events: {}, extensionPoints: {}, settings: {}, $defs: {},
        },
      },
      {
        id: "legacy_off", name: "Legacy Official", version: "1.0.0", description: "Disabled official module", source: "official",
        enabled: false, state: "stopped", problem: null, pid: null, digest: "d-legacy", assetBase: "",
        manifest: { manifestVersion: 5, id: "legacy_off", name: "Legacy Official", version: "1.0.0", entries: {}, panels: {} },
        contract: { contractVersion: "1", module: "legacy_off", actions: {}, streams: {}, events: {}, extensionPoints: {}, settings: {}, $defs: {} },
      },
      {
        id: "custom_ext", name: "Custom External", version: "0.4.0", description: "Community add-on", source: "installed",
        enabled: true, state: "ready", problem: null, pid: 102, digest: "d-custom", assetBase: "",
        manifest: {
          manifestVersion: 5, id: "custom_ext", name: "Custom External", version: "0.4.0",
          author: "Acme", entries: {}, panels: { main: { title: "Custom Panel", icon: "blocks", launcher: true } },
        },
        contract: { contractVersion: "1", module: "custom_ext", actions: {}, streams: {}, events: {}, extensionPoints: {}, settings: {}, $defs: {} },
      },
    ];
    kernel.setDefinitions(definitions);
    const listed = definitions.map(d => ({
      id: d.id, name: d.name, version: d.version, description: d.description, source: d.source,
      enabled: d.enabled, state: d.state, problem: d.problem, pid: d.pid,
    }));

    let pinnedModules = null;
    let communityMode = "online";
    window.__pinnedWrites = [];
    window.__discoverImports = [];
    window.__setCommunityMode = mode => { communityMode = mode; };
    const discoverCategories = [
      {
        category: "indicator", module: "chart", label: "Indicators", scope: "global",
        hasImage: true, importAction: "chart.import_community", checkConflictAction: "chart.check_community_conflict",
        primaryLabel: "Add to My indicators", openInWorkspaceLabel: "Open in chart…", order: 10,
      },
      {
        category: "strategy", module: "legacy_off", label: "Strategies", scope: "workspace",
        hasImage: true, importAction: "legacy_off.import_community", checkConflictAction: null,
        primaryLabel: "Open in workspace…", openInWorkspaceLabel: null, order: 20,
      },
      {
        category: "screener", module: "custom_ext", label: "Screeners", scope: "workspace",
        hasImage: false, importAction: "custom_ext.import_community", checkConflictAction: null,
        primaryLabel: "Open in workspace…", openInWorkspaceLabel: null, order: 30,
      },
      {
        category: "empty_cat", module: "chart", label: "Empty Category", scope: "global",
        hasImage: true, importAction: "chart.import_community", checkConflictAction: null,
        primaryLabel: "Add", openInWorkspaceLabel: null, order: 40,
      },
    ];
    const discoverItems = [
      {
        id: "chart-vwap", module: "chart", category: "indicator", official: true, featured: 1,
        version: "1.2.0", license: "MIT", minPlatformVersion: "0.4.0",
        author: { name: "TALYX", github: "TalyxTerminal" },
        domains: ["universal"], tags: ["vwap", "trend"], updatedAt: "2026-12-20",
        defaultLocale: "en", locales: { en: { title: "Chart VWAP Bands", summary: "Anchored VWAP with bands." } },
        itemCommit: "a".repeat(40), ruleSnippet: null, compatible: true,
        previewUrl: "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
        previewLightUrl: null, detailCached: true,
      },
      {
        id: "us-momentum", module: "legacy_off", category: "strategy", official: false, featured: 2,
        version: "1.0.0", license: "Apache-2.0", minPlatformVersion: "0.4.0",
        author: { name: "Alice Quant", github: "aliceq" },
        domains: ["us"], tags: ["momentum", "trend"], updatedAt: "2026-12-18",
        defaultLocale: "en", locales: { en: { title: "US Momentum Rotation", summary: "Disabled module strategy." } },
        itemCommit: "b".repeat(40), ruleSnippet: null, compatible: true,
        previewUrl: "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
        previewLightUrl: null, detailCached: true,
      },
      {
        id: "future-ind", module: "chart", category: "indicator", official: false, featured: 3,
        version: "2.0.0", license: "MIT", minPlatformVersion: "9.9.0",
        author: { name: "Bob Dev", github: "bobdev" },
        domains: ["cn"], tags: ["future"], updatedAt: "2026-12-19",
        defaultLocale: "en", locales: { en: { title: "Future Indicator", summary: "Needs newer platform." } },
        itemCommit: "c".repeat(40), ruleSnippet: null, compatible: false,
        previewUrl: "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
        previewLightUrl: null, detailCached: true,
      },
      {
        id: "breakout-screen", module: "custom_ext", category: "screener", official: true, featured: null,
        version: "1.0.0", license: "MIT", minPlatformVersion: "0.4.0",
        author: { name: "TALYX", github: "TalyxTerminal" },
        domains: ["us"], tags: ["breakout"], updatedAt: "2026-12-15",
        defaultLocale: "en", locales: { en: { title: "Volume Breakout", summary: "Imageless screener rule." } },
        itemCommit: "d".repeat(40), ruleSnippet: "pct > 3 and vol_ratio > 2", compatible: true,
        previewUrl: null, previewLightUrl: null, detailCached: false,
      },
    ];
    window.__shellTestRuntime = {
      kernel,
      faults: new Map(),
      refresh: async () => undefined,
      retry: async () => undefined,
      bridge: {
        call: async (name, input) => {
          if (name === "platform.settings.read") {
            return { module: "platform", workspaceId: "global", values: { pinnedModules: { value: pinnedModules, source: pinnedModules === null ? "default" : "global", globalOnly: true } } };
          }
          if (name === "platform.settings.write") {
            pinnedModules = input.values.pinnedModules;
            window.__pinnedWrites.push(pinnedModules);
            return { module: "platform", workspaceId: "global", values: { pinnedModules: { value: pinnedModules, source: "global", globalOnly: true } } };
          }
          return {};
        },
        subscribe: async () => ({ id: "s", close: async () => undefined }),
      },
      platform: {
        "modules.list": async () => listed,
        "modules.sources": async () => [],
        "workspace.list": async () => ({ saved: [] }),
        "workspace.list_open": async () => [],
        "modules.reload": async () => ({}),
        "modules.enable": async () => ({}),
        "modules.disable": async () => ({}),
        "community.catalog": async () => communityMode === "offline_empty"
          ? { status: "offline_empty", platformVersion: "0.4.1", fetchedAt: null, staleReason: "Network unreachable", categories: discoverCategories, items: [] }
          : { status: "online", platformVersion: "0.4.1", fetchedAt: "2026-12-20T00:00:00Z", staleReason: null, categories: discoverCategories, items: discoverItems },
        "community.detail": async ({ itemId }) => {
          if (itemId === "breakout-screen") {
            return {
              itemId, itemCommit: "d".repeat(40), cached: false, staleReason: "Offline",
              dataRequirements: "", extraPackages: [], methodology: null, params: null,
              readmeMarkdown: "", files: [],
            };
          }
          return {
            itemId, itemCommit: "a".repeat(40), cached: true, staleReason: null,
            dataRequirements: "Free daily bars", extraPackages: [],
            methodology: null, params: [{ name: "length", default: "20", description: "Window size" }],
            readmeMarkdown: [
              "### Notes",
              "Read [TALYX Docs](https://github.com/TalyxTerminal/TalyxTerminal) or [Bad](javascript:alert(1)) or [Insecure](http://example.com).",
              "![Blocked Img](https://evil.example/pixel.png)",
              "<script>window.__xss = true;<" + "/script>",
            ].join("\\n\\n"),
            files: [{ path: "vwap.py", content: "def calc(n=20):\\n    return n\\n", size: 28 }],
          };
        },
        "community.check_conflict": async ({ itemId }) => itemId === "chart-vwap"
          ? { hasConflict: true, existingName: "chart-vwap.py", hasUnsavedEdits: true, message: "Existing indicator has unsaved edits." }
          : { hasConflict: false, existingName: null, hasUnsavedEdits: false, message: null },
        "community.import": async input => {
          window.__discoverImports.push(input);
          return { status: "imported", importedName: input.itemId + "_2.py", openTarget: null, missingPackages: [], notice: null };
        },
      },
    };

    function Harness() {
      const [dialogOpen, setDialogOpen] = React.useState(false);
      const [shellHidden, setShellHidden] = React.useState(false);
      window.__setCommunityDialogOpen = setDialogOpen;
      window.__setCommunityHidden = setShellHidden;
      return React.createElement(
        React.Fragment,
        null,
        React.createElement("div", { "data-testid": "community-wrap", hidden: shellHidden },
          React.createElement(CommunityScreen, { onOpenModule: () => undefined, initialTarget: null }),
        ),
        React.createElement(TxDialog, {
          open: dialogOpen,
          onOpenChange: setDialogOpen,
          title: "Overlay dialog",
        }, React.createElement("p", null, "Modal content")),
      );
    }
    createRoot(document.getElementById("root")).render(React.createElement(Harness));
  </script>`;

  const bannersFixture = `<style>html,body,#root{margin:0;width:100%;height:100%}</style>
    <div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { TxRoot } from "@talyx/sdk";
    import "/src/shell/PlatformUi.css";
    import { InAppNotificationBanner } from "/src/shell/InAppNotificationBanner.tsx";

    let emitBanner = null;
    window.__emitBanner = item => emitBanner?.(item);
    window.__navigated = [];
    window.__shellTestRuntime = {
      ready: async () => undefined,
      bridge: {
        subscribe: async (topic, _params, cb) => {
          if (topic === "platform.notifications.banners") emitBanner = cb;
          return { id: "banner-sub", close: async () => { emitBanner = null; } };
        },
      },
    };

    createRoot(document.getElementById("root")).render(
      React.createElement(TxRoot, null,
        React.createElement(InAppNotificationBanner, { onNavigate: target => window.__navigated.push(target) }),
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
        name: "shell-widget-fixtures",
        enforce: "pre",
        resolveId(source, importer) {
          if (source.startsWith("../modules/") && importer?.includes("__sw_quant_defaults__")) {
            return fileURLToPath(new URL("../../" + source, import.meta.url)).replaceAll("\\", "/");
          }
          if (source === "./runtime" && importer?.includes("RegisteredPanelHost.tsx")) return "\0shell-test-runtime";
          if (source === "../kernel/runtime" && importer?.includes("DeclaredSettings.tsx")) return "\0shell-test-runtime";
          if (source === "../kernel/runtime" && importer?.includes("PlatformControls.tsx")) return "\0shell-test-runtime";
          if (source === "../kernel/runtime" && importer?.includes("ExternalSignalsSettings.tsx")) return "\0shell-test-runtime";
          if (source === "../kernel/runtime" && importer?.includes("communityData.ts")) return "\0shell-test-runtime";
          if (source === "../kernel/runtime" && importer?.includes("communityManage.tsx")) return "\0shell-test-runtime";
          if (source === "../kernel/runtime" && importer?.includes("CommunityDiscover.tsx")) return "\0shell-test-runtime";
          if (source === "../kernel/runtime" && importer?.includes("CommunityDiscoverViews.tsx")) return "\0shell-test-runtime";
          if (source === "../kernel/runtime" && importer?.includes("pinnedModules.ts")) return "\0shell-test-runtime";
          if (source === "../kernel/runtime" && importer?.includes("modulePreview.ts")) return "\0shell-test-runtime";
          if (source === "../kernel/runtime" && importer?.includes("ModuleIcon.tsx")) return "\0shell-test-runtime";
          if (source === "../kernel/runtime" && importer?.includes("InAppNotificationBanner.tsx")) return "\0shell-test-runtime";
        },
        load(id) {
          if (id === "\0shell-test-runtime") return "export const platformRuntime=()=>window.__shellTestRuntime;";
        },
        configureServer(dev) {
          const routes: Record<string, string> = {
            "/__sw_back__": backFixture,
            "/__sw_boundary__": boundaryFixture,
            "/__sw_boundary_3m__": boundaryNoProviderFixture,
            "/__sw_cotenant__": coTenantFixture,
            "/__sw_split__": splitFixture,
            "/__sw_quant_defaults__": quantDefaultsFixture,
            "/__sw_settings__": settingsFixture,
            "/__sw_module_view__": moduleViewFixture,
            "/__sw_titlebar__": titleBarFixture,
            "/__sw_dialog_drag__": dialogDragFixture,
            "/__sw_dialog_head_ctrl__": dialogHeadControlFixture,
            "/__sw_slider__": sliderFixture,
            "/__sw_external_ai__": externalAiFixture,
            "/__sw_external_signals__": externalSignalsFixture,
            "/__sw_community__": communityFixture,
            "/__sw_banners__": bannersFixture,
          };
          for (const [path, html] of Object.entries(routes)) {
            dev.middlewares.use(path, async (request, response) => {
              response.setHeader("Content-Type", "text/html");
              response.end(await dev.transformIndexHtml(request.originalUrl!, html));
            });
          }
        },
      }],
      server: { host: "127.0.0.1", port: 18585, strictPort: true },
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

  it("shares new-project defaults between Quant and the Agent composer without losing the draft", async () => {
    const page = await context.newPage();
    const errors: string[] = [];
    page.on("pageerror", e => errors.push(e.message));
    page.setDefaultTimeout(10000);
    page.setDefaultNavigationTimeout(45000);
    try {
      await page.goto(`${origin}/__sw_quant_defaults__`);
      await page.locator(".chat-input").fill("模拟回测");
      await page.locator(".qv2-section-bar button").first().click();
      const strategy = page.locator('[data-setting="defaultStrategy"] select');
      const capital = page.locator('[data-setting="backtestCapital"] input');
      expect(await strategy.inputValue()).toBe("strategy_ma_cross");
      await strategy.selectOption("strategy_mean_reversion");
      await page.locator('[data-setting="backtestMonths"] select').selectOption("3");
      await capital.fill("30000");
      await capital.press("Enter");
      await page.locator(".talyx-settings-close").click();
      await page.locator(".chat-quant-defaults").click();
      expect(await strategy.inputValue()).toBe("strategy_mean_reversion");
      expect(await page.locator('[data-setting="backtestMonths"] select').inputValue()).toBe("3");
      expect(await capital.inputValue()).toBe("30000");
      await page.getByText("恢复默认", {exact:true}).first().click();
      expect(await strategy.inputValue()).toBe("strategy_ma_cross");
      expect(await capital.inputValue()).toBe("30000");
      await page.locator(".talyx-settings-close").click();
      expect(await page.locator(".chat-input").inputValue()).toBe("模拟回测");
    } finally {
      await page.close();
      expect(errors).toEqual([]);
    }
  }, 60000);

  it("routes local, global and keyboard Back to one layer before crossing panels", async () => {
    const page = await context.newPage();
    try {
      await page.goto(`${origin}/__sw_back__`);
      await page.locator("#select").click();
      await page.locator("#global").click();
      expect(await page.locator("#right").innerText()).toBe("right1");
      expect(await page.locator("#left").innerText()).toBe("left2");
      await page.locator("#right").click();
      expect(await page.locator("#right").innerText()).toBe("right0");
      await page.keyboard.press("Alt+ArrowLeft");
      await page.getByText("left", {exact:true}).waitFor();
      await page.keyboard.press("Alt+ArrowLeft");
      await page.getByText("left1", {exact:true}).waitFor();
    } finally { await page.close(); }
  }, 30_000);

  it("leaves editors and visible modal dialogs alone on Alt+Left", async () => {
    const page = await context.newPage();
    try {
      await page.goto(`${origin}/__sw_back__`);
      await page.locator("input").fill("untouched");
      await page.keyboard.press("Alt+ArrowLeft");
      expect(await page.locator("#left").innerText()).toBe("left2");
      await page.locator("#global").focus();
      await page.locator("[role=dialog]").evaluate(el => { (el as HTMLElement).hidden = false; });
      await page.keyboard.press("Alt+ArrowLeft");
      expect(await page.locator("#left").innerText()).toBe("left2");
      expect(await page.locator("input").inputValue()).toBe("untouched");
    } finally { await page.close(); }
  }, 30_000);

  it("catches a module render crash, displays its error reason, and recovers on Retry", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__sw_boundary__`);
    await page.getByText("Boom during module render").waitFor({ timeout: 30_000 });
    await page.evaluate(() => { (window as unknown as { shouldCrash: boolean }).shouldCrash = false; });
    await page.getByRole("button", { name: "Retry" }).click();
    await page.getByText("Recovered panel content").waitFor({ timeout: 30_000 });
    await page.close();
  }, 60_000);

  it("catches a 3m-style TxRoot panel crash without ModuleContextProvider and recovers on Retry", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__sw_boundary_3m__`);
    await page.getByText("Boom from 3m template").waitFor({ timeout: 30_000 });
    await page.evaluate(() => { (window as unknown as { shouldCrash3m: boolean }).shouldCrash3m = false; });
    await page.getByRole("button", { name: "Retry" }).click();
    await page.getByText("Recovered 3m panel").waitFor({ timeout: 30_000 });
    await page.close();
  }, 60_000);

  it("does not fault a healthy empty co-tenant panel on unrelated window errors", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__sw_cotenant__`);
    await page.waitForSelector('[data-talyx-panel="p-empty"]', { timeout: 30_000 });
    await page.evaluate(url => {
      window.dispatchEvent(new ErrorEvent("error", {
        message: "Unrelated crash from another module",
        filename: `${url}/m/other/assets/index.js`,
        error: new Error("Unrelated crash from another module"),
      }));
    }, origin);
    await page.waitForTimeout(200);
    expect(await page.getByRole("button", { name: "Retry" }).count()).toBe(0);
    await page.close();
  }, 60_000);

  it("re-clamps TxSplit side width when viewport shrinks to 500px", async () => {
    const page = await context.newPage();
    await page.setViewportSize({ width: 1200, height: 700 });
    await page.goto(`${origin}/__sw_split__`);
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

  it("ignores stale DeclaredSettings reads across rapid switches and locks NetworkProxyGroup before load and during save", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__sw_settings__`);
    await page.waitForFunction(() => Boolean((window as unknown as { __deferred?: Record<string, unknown> }).__deferred?.["read:alpha:ws-1"]));

    await page.evaluate(() => {
      (window as unknown as { __setScope: (s: { moduleId: string; workspaceId: string }) => void })
        .__setScope({ moduleId: "alpha", workspaceId: "ws-2" });
    });
    await page.waitForFunction(() => Boolean((window as unknown as { __deferred?: Record<string, unknown> }).__deferred?.["read:alpha:ws-2"]));
    await page.evaluate(() => {
      const d = (window as unknown as { __deferred: Record<string, (v: unknown) => void> }).__deferred;
      d["read:alpha:ws-2"]({ values: { note: { value: "fresh-ws-2", source: "workspace", globalOnly: false } } });
    });
    await page.waitForFunction(() => (document.querySelector("input[aria-label='Note']") as HTMLInputElement | null)?.value === "fresh-ws-2");

    await page.evaluate(() => {
      const d = (window as unknown as { __deferred: Record<string, (v: unknown) => void> }).__deferred;
      d["read:alpha:ws-1"]({ values: { note: { value: "stale-ws-1", source: "workspace", globalOnly: false } } });
    });
    await page.waitForTimeout(50);
    expect(await page.locator("input[aria-label='Note']").inputValue()).toBe("fresh-ws-2");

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

    const directBtn = page.getByRole("button", { name: "Direct" });
    expect(await directBtn.isDisabled()).toBe(true);

    await page.evaluate(() => {
      const d = (window as unknown as { __deferred: Record<string, (v: unknown) => void> }).__deferred;
      d["proxy:read"]({ mode: "system", protocol: "http", host: "127.0.0.1", port: 7890, username: "", passwordConfigured: false });
    });
    await page.waitForFunction(() => !(document.querySelector("[data-setting='proxyMode'] button[aria-pressed='false']") as HTMLButtonElement | null)?.disabled);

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
    await page.goto(`${origin}/__sw_module_view__`);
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

  it("ignores pointerdown events bubbling from a portalled dialog in ShellTopBar title-bar handling", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__sw_titlebar__`);
    await page.locator('[data-testid="portal-body"]').waitFor({ timeout: 30_000 });

    // Pressing inside the portalled dialog bubbles in React to <header>, but DOM containment rejects it.
    await page.locator('[data-testid="portal-body"]').click();
    await page.locator(".tx-dialog-head").click();
    expect(await page.evaluate(() => (window as unknown as { __drags: number }).__drags)).toBe(0);

    // Close the dialog so the bar is clickable, then press on the bar itself.
    await page.getByRole("button", { name: "Close" }).click();
    await page.locator('[data-testid="bar-space"]').click();
    expect(await page.evaluate(() => (window as unknown as { __drags: number }).__drags)).toBe(1);
    await page.close();
  }, 30_000);

  it("drags TxDialog via title row, clamps on viewport/resize/ResizeObserver, ignores title controls, and resets on reopen", async () => {
    const page = await context.newPage();
    await page.setViewportSize({ width: 1000, height: 700 });
    await page.goto(`${origin}/__sw_dialog_drag__`);
    const dialog = page.locator(".tx-dialog");
    const head = page.locator(".tx-dialog-head");
    await dialog.waitFor({ timeout: 30_000 });
    expect(await head.getAttribute("data-drag-handle")).toBe("");

    const initial = await dialog.boundingBox();
    expect(initial).not.toBeNull();

    // Drag down-right by (120, 80).
    const startX = initial!.x + initial!.width / 2;
    const startY = initial!.y + 20;
    await page.mouse.move(startX, startY);
    await page.mouse.down();
    await page.mouse.move(startX + 120, startY + 80, { steps: 4 });
    await page.mouse.up();

    const moved = await dialog.boundingBox();
    expect(moved!.x).toBeCloseTo(initial!.x + 120, 0);
    expect(moved!.y).toBeCloseTo(initial!.y + 80, 0);

    // Drag far off bottom-right edge -> must clamp inside 8px margin.
    await page.mouse.move(moved!.x + moved!.width / 2, moved!.y + 20);
    await page.mouse.down();
    await page.mouse.move(2500, 2500, { steps: 4 });
    await page.mouse.up();

    const clamped = await dialog.boundingBox();
    expect(clamped!.x + clamped!.width).toBeLessThanOrEqual(1000 - 7);
    expect(clamped!.y + clamped!.height).toBeLessThanOrEqual(700 - 7);

    // Grow dialog content dynamically -> ResizeObserver must re-clamp bottom edge inside viewport.
    await page.evaluate(() => (window as unknown as { __setTall: (v: boolean) => void }).__setTall(true));
    await page.waitForFunction(() => {
      const r = document.querySelector(".tx-dialog")?.getBoundingClientRect();
      return Boolean(r && r.height > 360 && r.bottom <= window.innerHeight - 7);
    }, null, { timeout: 5_000 });
    const afterGrow = await dialog.boundingBox();
    expect(afterGrow!.y + afterGrow!.height).toBeLessThanOrEqual(700 - 7);

    // Shrink window -> window resize listener must re-clamp right/bottom edges inside new viewport.
    await page.setViewportSize({ width: 700, height: 550 });
    await page.waitForFunction(() => {
      const r = document.querySelector(".tx-dialog")?.getBoundingClientRect();
      return Boolean(r && r.right <= 700 - 7 && r.bottom <= 550 - 7);
    }, null, { timeout: 5_000 });

    // Close and reopen -> offset resets back to centred.
    await page.evaluate(() => {
      const w = window as unknown as { __setOpen: (v: boolean) => void; __setTall: (v: boolean) => void };
      w.__setTall(false);
      w.__setOpen(false);
    });
    await dialog.waitFor({ state: "hidden", timeout: 5_000 });
    await page.setViewportSize({ width: 1000, height: 700 });
    await page.evaluate(() => (window as unknown as { __setOpen: (v: boolean) => void }).__setOpen(true));
    await dialog.waitFor({ timeout: 5_000 });
    const reopened = await dialog.boundingBox();
    expect(reopened!.x).toBeCloseTo(initial!.x, 0);
    expect(reopened!.y).toBeCloseTo(initial!.y, 0);

    // Increasing browser CSS zoom while dragged to an edge re-clamps the dialog inside the zoomed viewport.
    await page.mouse.move(reopened!.x + reopened!.width / 2, reopened!.y + 20);
    await page.mouse.down();
    await page.mouse.move(2500, 2500, { steps: 4 });
    await page.mouse.up();
    await page.evaluate(() => (window as unknown as { __applyScale: (s: number) => void }).__applyScale(150));
    await page.waitForFunction(() => {
      const r = document.querySelector(".tx-dialog")?.getBoundingClientRect();
      return Boolean(r && r.right <= window.innerWidth - 7 && r.bottom <= window.innerHeight - 7);
    }, null, { timeout: 5_000 });
    await page.evaluate(() => (window as unknown as { __applyScale: (s: number) => void }).__applyScale(100));
    await page.evaluate(() => (window as unknown as { __setOpen: (v: boolean) => void }).__setOpen(false));
    await dialog.waitFor({ state: "hidden", timeout: 5_000 });
    await page.evaluate(() => (window as unknown as { __setOpen: (v: boolean) => void }).__setOpen(true));
    await dialog.waitFor({ timeout: 5_000 });

    // Dragging under browser CSS zoom (150% layoutScale) still tracks pointer 1:1 without drift.
    await page.evaluate(() => (window as unknown as { __applyScale: (s: number) => void }).__applyScale(150));
    await page.waitForTimeout(50);
    const zoomedBefore = await dialog.boundingBox();
    await page.mouse.move(zoomedBefore!.x + zoomedBefore!.width / 2, zoomedBefore!.y + 20);
    await page.mouse.down();
    await page.mouse.move(zoomedBefore!.x + zoomedBefore!.width / 2 + 60, zoomedBefore!.y + 20 + 40, { steps: 4 });
    await page.mouse.up();
    const zoomedAfter = await dialog.boundingBox();
    expect(Math.abs((zoomedAfter!.x - zoomedBefore!.x) - 60)).toBeLessThanOrEqual(1.5);
    expect(Math.abs((zoomedAfter!.y - zoomedBefore!.y) - 40)).toBeLessThanOrEqual(1.5);

    // Toggling draggable off while open resets the offset so re-enabling does not jump back to stale coordinates.
    await page.evaluate(() => (window as unknown as { __setDraggable: (v: boolean) => void }).__setDraggable(false));
    await page.waitForTimeout(30);
    await page.evaluate(() => (window as unknown as { __setDraggable: (v: boolean) => void }).__setDraggable(true));
    await page.waitForTimeout(30);
    const afterToggle = await dialog.boundingBox();
    expect(Math.abs(afterToggle!.x - zoomedBefore!.x)).toBeLessThanOrEqual(1.5);
    expect(Math.abs(afterToggle!.y - zoomedBefore!.y)).toBeLessThanOrEqual(1.5);
    await page.evaluate(() => (window as unknown as { __applyScale: (s: number) => void }).__applyScale(100));

    // Interactive control in title row is ignored by drag and still receives clicks.
    await page.goto(`${origin}/__sw_dialog_head_ctrl__`);
    const previewDialog = page.locator(".tx-dialog");
    await previewDialog.waitFor({ timeout: 30_000 });
    const ctrlBefore = await previewDialog.boundingBox();
    const headBtn = page.locator("#head-btn");
    const btnBox = await headBtn.boundingBox();
    await page.mouse.move(btnBox!.x + btnBox!.width / 2, btnBox!.y + btnBox!.height / 2);
    await page.mouse.down();
    await page.mouse.move(btnBox!.x + 80, btnBox!.y + 50, { steps: 3 });
    await page.mouse.up();
    const ctrlAfter = await previewDialog.boundingBox();
    expect(ctrlAfter!.x).toBeCloseTo(ctrlBefore!.x, 0);
    expect(ctrlAfter!.y).toBeCloseTo(ctrlBefore!.y, 0);
    await headBtn.click();
    expect(await page.evaluate(() => (window as unknown as { __headClicks: () => number }).__headClicks())).toBe(1);
    await page.close();
  }, 60_000);

  it("wires TxSlider with TxField aria attributes, fires onValueCommit once per gesture, and preserves fine step precision", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__sw_slider__`);
    const slider = page.getByLabel("Fill opacity");
    await slider.waitFor({ timeout: 30_000 });

    // TxField forwards id, aria-describedby, and aria-invalid.
    const helpId = await slider.getAttribute("aria-describedby");
    expect(helpId).toBeTruthy();
    expect(await page.locator(`[id="${helpId}"]`).textContent()).toBe("Adjust fill");
    expect(await slider.getAttribute("aria-invalid")).toBeNull();
    await page.evaluate(() => (window as unknown as { __setErr: (v: string | undefined) => void }).__setErr("Out of range"));
    expect(await slider.getAttribute("aria-invalid")).toBe("true");
    expect(await page.locator(`[id="${helpId}"]`).textContent()).toBe("Out of range");

    // Keyboard adjustment fires onValueChange and commits once on keyup (no duplicate on blur).
    await slider.focus();
    await page.keyboard.press("ArrowRight");
    await page.keyboard.press("Tab");
    const afterKey = await page.evaluate(() => ({
      changes: [...(window as unknown as { __changes: number[] }).__changes],
      commits: [...(window as unknown as { __commits: number[] }).__commits],
    }));
    expect(afterKey.changes).toEqual([51]);
    expect(afterKey.commits).toEqual([51]);

    // Pointer click on track commits once on pointerup.
    const box = await slider.boundingBox();
    await page.mouse.click(box!.x + box!.width * 0.8, box!.y + box!.height / 2);
    const afterClick = await page.evaluate(() => ({
      changes: [...(window as unknown as { __changes: number[] }).__changes],
      commits: [...(window as unknown as { __commits: number[] }).__commits],
    }));
    expect(afterClick.commits.length).toBe(2);
    expect(afterClick.commits[1]).toBe(afterClick.changes[afterClick.changes.length - 1]);
    expect(afterClick.commits[1]).toBeGreaterThan(60);

    // Pointer drag ending outside the slider element still commits once using the latest onValueCommit callback.
    await page.mouse.move(box!.x + box!.width * 0.8, box!.y + box!.height / 2);
    await page.mouse.down();
    await page.evaluate(() => (window as unknown as { __setTag: (v: string) => void }).__setTag("v2"));
    await page.mouse.move(box!.x + box!.width * 0.25, box!.y + 120, { steps: 4 });
    await page.mouse.up();
    const afterOutsideDrag = await page.evaluate(() => ({
      changes: [...(window as unknown as { __changes: number[] }).__changes],
      commits: [...(window as unknown as { __commits: number[] }).__commits],
      tag: (window as unknown as { __lastCommitTag: string }).__lastCommitTag,
    }));
    expect(afterOutsideDrag.commits.length).toBe(3);
    expect(afterOutsideDrag.commits[2]).toBe(afterOutsideDrag.changes[afterOutsideDrag.changes.length - 1]);
    expect(afterOutsideDrag.commits[2]).toBeLessThan(40);
    expect(afterOutsideDrag.tag).toBe("v2");

    // Fine step < 0.01 preserves 3 decimal places without truncation.
    const fineSlider = page.getByLabel("Fine step");
    const fineOutput = fineSlider.locator("xpath=following-sibling::output");
    expect(await fineOutput.textContent()).toBe("0.005");
    await fineSlider.focus();
    await page.keyboard.press("ArrowRight");
    expect(await fineOutput.textContent()).toBe("0.010");

    // Disabled slider marks container data-disabled and disables input.
    const locked = page.getByLabel("Locked");
    expect(await locked.isDisabled()).toBe(true);
    expect(await locked.locator("xpath=..").getAttribute("data-disabled")).toBe("");

    // data-force="focus" applies to the inner range input only, not the outer .tx-slider wrapper (no double outline).
    const forced = page.getByLabel("Forced focus");
    expect(await forced.getAttribute("data-force")).toBe("focus");
    expect(await forced.locator("xpath=..").getAttribute("data-force")).toBeNull();
    await page.close();
  }, 30_000);

  it("renders ExternalAiSection generic HTTP/JSON/Stdio tabs, copy, and sessions disconnect without vendor or recent-calls sections", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__sw_external_ai__`);

    const code = page.locator(".talyx-extai-code");
    await page.getByText("http://127.0.0.1:18765/mcp", { exact: true }).waitFor({ timeout: 30_000 });
    expect(await code.textContent()).toBe("http://127.0.0.1:18765/mcp");

    // Hint line guides users to their AI client's MCP settings; collapsed by default so ai.calls is not polled yet.
    await page.getByText("Add this in your AI client's MCP settings, then confirm a workspace when prompted.").waitFor({ timeout: 5_000 });
    expect(await page.getByRole("button", { name: "Claude Code", exact: true }).count()).toBe(0);
    expect(await page.getByRole("button", { name: "Codex", exact: true }).count()).toBe(0);
    expect(await page.getByText("Single workspace only").count()).toBe(0);
    expect(await page.getByText("Recent calls").count()).toBe(0);
    expect(await page.evaluate(() => (window as unknown as { __aiCallsCount: number }).__aiCallsCount)).toBe(0);

    // Copy works across HTTP, JSON, and Stdio tabs and resets label on tab change.
    await page.getByRole("button", { name: "Copy" }).click();
    await page.getByRole("button", { name: "Copied" }).waitFor({ timeout: 5_000 });

    await page.getByRole("button", { name: "JSON" }).click();
    const expectedJson = '{"mcpServers":{"talyx":{"type":"http","url":"http://127.0.0.1:18765/mcp"}}}';
    await page.waitForFunction(expected => document.querySelector(".talyx-extai-code")?.textContent === expected, expectedJson);
    await page.getByRole("button", { name: "Copy" }).click();
    await page.getByRole("button", { name: "Copied" }).waitFor({ timeout: 5_000 });

    await page.getByRole("button", { name: "Stdio" }).click();
    const expectedStdio = '{"mcpServers":{"talyx":{"command":"python","args":["-B","-m","host.mcp_bridge"]}}}';
    await page.waitForFunction(expected => document.querySelector(".talyx-extai-code")?.textContent === expected, expectedStdio);
    await page.getByRole("button", { name: "Copy" }).click();
    await page.getByRole("button", { name: "Copied" }).waitFor({ timeout: 5_000 });

    expect(await page.evaluate(() => (window as unknown as { __copied: string[] }).__copied)).toEqual([
      "http://127.0.0.1:18765/mcp",
      expectedJson,
      expectedStdio,
    ]);

    // Connected sessions are flat TxRow items with Disconnect and Disconnect all (no expandable call logs; ai.calls never polled).
    await page.getByText("Choose a workspace", { exact: false }).waitFor({ timeout: 5_000 });
    await page.getByText("Alpha · Locked", { exact: false }).waitFor({ timeout: 5_000 });
    await page.getByRole("button", { name: "Disconnect all" }).waitFor({ timeout: 5_000 });
    const disconnectButtons = page.getByRole("button", { name: "Disconnect", exact: true });
    expect(await disconnectButtons.count()).toBe(2);
    await disconnectButtons.first().click();
    await page.waitForFunction(() => (window as unknown as { __disconnected?: string[] }).__disconnected?.length === 1);
    expect(await page.evaluate(() => (window as unknown as { __disconnected: string[] }).__disconnected)).toEqual(["sess-1"]);
    expect(await disconnectButtons.count()).toBe(1);
    expect(await page.getByRole("button", { name: "Disconnect all" }).count()).toBe(0);
    expect(await page.evaluate(() => (window as unknown as { __aiCallsCount: number }).__aiCallsCount)).toBe(0);

    // Programmatic openPlatformSettings("external_ai") jumps directly to Global > External AI,
    // including when Settings is already open on the "This workspace" scope.
    await page.evaluate(() => (window as unknown as { __openPlatformSettings: (s?: string) => void }).__openPlatformSettings("external_ai"));
    await page.locator('[data-settings-section="external_ai"][data-settings-scope="global"]').waitFor({ timeout: 5_000 });
    await page.getByRole("button", { name: "This workspace" }).click();
    await page.locator('[data-settings-scope="workspace"]').waitFor({ timeout: 5_000 });
    await page.evaluate(() => (window as unknown as { __openPlatformSettings: (s?: string) => void }).__openPlatformSettings("external_ai"));
    await page.locator('[data-settings-section="external_ai"][data-settings-scope="global"]').waitFor({ timeout: 5_000 });
    await page.close();
  }, 30_000);

  it("manages External Signals channels, one-time webhook secret reveal/rotation, live state updates, audit log, and workspace scope", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__sw_external_signals__`);

    // Initial channel list & webhook listener port render; audit log starts collapsed.
    await page.locator('[data-signal-channel="sig_out001"]').waitFor({ timeout: 30_000 });
    await page.locator("[data-signal-listener]").waitFor({ timeout: 5_000 });

    // Create an Inbound Webhook -> one-time secret reveal box appears with URL, secret, PowerShell/Python/cURL examples, and copy buttons.
    await page.getByRole("button", { name: "Add channel" }).click();
    const createDialog = page.locator(".tx-dialog").last();
    await createDialog.getByPlaceholder("e.g. Primary signal feed").fill("Inbound Hook");
    await createDialog.getByRole("button", { name: "Save" }).click();

    const reveal = page.locator("[data-signal-secret-reveal]");
    await reveal.waitFor({ timeout: 5_000 });
    expect(await reveal.locator("[data-signal-reveal-url]").textContent()).toBe("http://127.0.0.1:8752/hooks/signals/sig_hook01");
    expect(await reveal.locator("[data-signal-reveal-secret]").textContent()).toBe("sec_initial_1");
    await reveal.getByText("Example request").click();
    expect(await reveal.locator("[data-signal-reveal-example]").textContent()).toContain('"secret":"sec_initial_1"');

    await reveal.getByRole("button", { name: "Copy URL" }).click();
    await reveal.getByRole("button", { name: "Copy Secret" }).click();
    expect(await page.evaluate(() => (window as unknown as { __copied: string[] }).__copied)).toEqual([
      "http://127.0.0.1:8752/hooks/signals/sig_hook01",
      "sec_initial_1",
    ]);

    // Test button performs dry-run probe; Simulate button sends a simulated signal with warning.
    const hookRow = page.locator('[data-signal-channel="sig_hook01"]');
    await hookRow.getByRole("button", { name: "Test" }).click();
    await hookRow.locator("[data-signal-test-result]").waitFor({ timeout: 5_000 });
    expect(await hookRow.locator("[data-signal-test-result]").textContent()).toBe("Webhook endpoint and credentials verified (3 ms)");

    await hookRow.getByRole("button", { name: "Inbound Hook actions" }).click();
    await page.getByRole("menuitem", { name: "Simulate signal…" }).click();
    const simDialog = page.locator(".tx-dialog").last();
    await simDialog.getByRole("button", { name: "Send simulated signal" }).click();
    await page.waitForFunction(() => document.querySelector('[data-signal-channel="sig_hook01"] [data-signal-test-result]')?.textContent === "Simulated signal recorded (seq 42)");

    // Edit webhook -> kind is immutable read-only; Rotate secret requires confirmation and updates reveal box.
    await hookRow.getByRole("button", { name: "Inbound Hook actions" }).click();
    await page.getByRole("menuitem", { name: "Edit…" }).click();
    const editDialog = page.locator(".tx-dialog").last();
    expect(await editDialog.locator("[data-signal-kind-readonly]").textContent()).toBe("Inbound Webhook");
    await editDialog.getByRole("button", { name: "Rotate secret" }).click();
    const rotateConfirm = page.locator(".tx-dialog").last();
    await rotateConfirm.getByRole("button", { name: "Rotate secret" }).click();
    await page.waitForFunction(() => document.querySelector("[data-signal-reveal-secret]")?.textContent === "sec_rotated_2");

    // Live platform.signals.changes state update reflects problem text in place.
    await page.evaluate(() => {
      (window as unknown as { __emitSignalChange: (c: unknown) => void }).__emitSignalChange({
        kind: "state",
        channelId: "sig_out001",
        channel: {
          channelId: "sig_out001",
          name: "Remote SSE",
          kind: "sse",
          enabled: true,
          state: "error",
          problem: "Remote endpoint returned HTTP 503",
          lastReceivedAt: Date.now() - 120_000,
          configured: true,
          hasSecret: true,
          webhookUrl: null,
          authMode: "bearer",
          headerName: "Authorization",
          rateLimitPerMin: null,
          url: "https://feed.example.com/events",
          headers: { "X-Client": "talyx" },
          lastEventId: "10",
          createdAt: "2026-12-14T00:00:00Z",
          updatedAt: "2026-12-14T00:00:00Z",
          revision: 2,
        },
      });
    });
    const sseRow = page.locator('[data-signal-channel="sig_out001"]');
    await sseRow.locator("[data-signal-problem]").waitFor({ timeout: 5_000 });
    expect(await sseRow.locator("[data-signal-problem]").textContent()).toBe("Remote endpoint returned HTTP 503");

    // Expand audit log, paginate (Load more), and filter by outcome.
    await page.getByRole("button", { name: "Show" }).click();
    await page.locator('[data-audit-id="102"]').waitFor({ timeout: 5_000 });
    await page.getByRole("button", { name: "Load more" }).click();
    await page.locator('[data-audit-id="100"]').waitFor({ timeout: 5_000 });
    await page.getByRole("button", { name: "All outcomes" }).click();
    await page.getByRole("menuitemcheckbox", { name: "Rejected" }).click();
    await page.waitForFunction(() => document.querySelectorAll("[data-audit-id]").length === 1);
    expect(await page.locator('[data-audit-id="101"]').count()).toBe(1);

    // Delete channel with confirmation dialog.
    await hookRow.getByRole("button", { name: "Inbound Hook actions" }).click();
    await page.getByRole("menuitem", { name: "Delete channel" }).click();
    const deleteDialog = page.locator(".tx-dialog").last();
    await deleteDialog.getByRole("button", { name: "Delete" }).click();
    await page.waitForFunction(() => document.querySelector('[data-signal-channel="sig_hook01"]') === null);

    // Workspace scope shows global-only guidance and Switch to Global restores channels.
    await page.evaluate(() => (window as unknown as { __setSignalScope: (s: string) => void }).__setSignalScope("ws-demo"));
    await page.getByRole("button", { name: "Switch to Global" }).waitFor({ timeout: 5_000 });
    await page.getByRole("button", { name: "Switch to Global" }).click();
    await page.locator('[data-signal-channel="sig_out001"]').waitFor({ timeout: 5_000 });

    // Programmatic openPlatformSettings("external_signals") opens Global > External signals between Notifications and External AI.
    await page.evaluate(() => (window as unknown as { __openPlatformSettings: (s?: string) => void }).__openPlatformSettings("external_signals"));
    await page.locator('[data-settings-section="external_signals"][data-settings-scope="global"]').waitFor({ timeout: 5_000 });
    const navTexts = await page.locator(".talyx-settings-nav .talyx-settings-link").allTextContents();
    expect(navTexts.slice(0, 4)).toEqual(["General", "Notifications", "External signals", "External AI"]);
    await page.close();
  }, 30_000);

  it("places detail back link in top header, respects Esc layering, and renders unified Installed grid, pin management, and detail views", async () => {
    const page = await context.newPage();
    await page.setViewportSize({ width: 1280, height: 640 });
    await page.goto(`${origin}/__sw_community__`);

    // Open Chart official module detail page in Discover: Back link sits in .cm-head (no sticky .cm-back-bar).
    await page.locator(".cm-feature", { hasText: "Chart" }).click();
    const headBack = page.locator(".cm-head .cm-head-back");
    await headBack.waitFor({ timeout: 10_000 });
    expect(await page.locator(".cm-back-bar").count()).toBe(0);
    expect(await headBack.textContent()).toContain("Back");
    expect(await headBack.textContent()).toContain("All");

    // Clicking the header Back button returns to the Discover front page.
    await headBack.click();
    await page.locator(".cm-feature", { hasText: "Chart" }).waitFor({ timeout: 5_000 });

    // Re-open Chart detail, then click already-selected Discover segment to return to list.
    await page.locator(".cm-feature", { hasText: "Chart" }).click();
    await headBack.waitFor({ timeout: 5_000 });
    await page.getByRole("group", { name: "Community" }).getByRole("button", { name: "Discover" }).click();
    await page.locator(".cm-feature", { hasText: "Chart" }).waitFor({ timeout: 5_000 });

    // Re-open Chart detail; Esc closes an overlaid dialog first without closing the detail page, then exits detail on next Esc.
    await page.locator(".cm-feature", { hasText: "Chart" }).click();
    await headBack.waitFor({ timeout: 5_000 });
    await page.evaluate(() => (window as unknown as { __setCommunityDialogOpen: (open: boolean) => void }).__setCommunityDialogOpen(true));
    await page.locator(".tx-dialog", { hasText: "Overlay dialog" }).waitFor({ timeout: 5_000 });
    await page.keyboard.press("Escape");
    await page.waitForFunction(() => !document.querySelector(".tx-dialog"));
    expect(await headBack.isVisible()).toBe(true);
    await page.keyboard.press("Escape");
    await page.locator(".cm-feature", { hasText: "Chart" }).waitFor({ timeout: 5_000 });

    // Re-open Chart detail, switch to Installed, verify Esc does not close hidden Discover detail.
    await page.locator(".cm-feature", { hasText: "Chart" }).click();
    await headBack.waitFor({ timeout: 5_000 });
    await page.getByRole("group", { name: "Community" }).getByRole("button", { name: "Installed" }).click();
    await page.locator('.cm-mod-card[data-module="chart"]').waitFor({ timeout: 5_000 });
    await page.keyboard.press("Escape");

    // Installed Manage pinned mode ignores active filters, locks disabled/non-launcher modules, and saves immediately.
    await page.getByRole("group", { name: "Source filter" }).getByRole("button", { name: "Official" }).click();
    expect(await page.locator('.cm-mod-card[data-module="custom_ext"]').count()).toBe(0);
    await page.getByRole("button", { name: "Manage pinned" }).click();
    await page.locator('.cm-mod-card[data-module="custom_ext"]').waitFor({ timeout: 5_000 });
    expect(await page.locator('.cm-mod-card[data-module="legacy_off"]').getAttribute("data-locked")).toBe("true");
    await page.locator('.cm-mod-card[data-module="custom_ext"] .cm-mod-card-btn').click();
    await page.waitForFunction(() => (window as unknown as { __pinnedWrites: string[][] }).__pinnedWrites.length === 1);
    expect(await page.evaluate(() => (window as unknown as { __pinnedWrites: string[][] }).__pinnedWrites[0])).toEqual(["chart"]);
    await page.getByRole("button", { name: "Done" }).click();
    await page.getByRole("group", { name: "Source filter" }).getByRole("button", { name: "All" }).click();

    // Installed detail for Official enabled module (Chart): Pin + Open primary button + ⋯ menu (no Disable…/Uninstall…).
    const installedPane = page.locator(".cm-installed-full");
    await page.locator('.cm-mod-card[data-module="chart"] .cm-mod-card-btn').click();
    await installedPane.locator(".cm-det-page").waitFor({ timeout: 5_000 });
    expect(await headBack.textContent()).toContain("Installed modules");
    await installedPane.locator(".cm-det-actions").getByRole("button", { name: "Open in a new workspace" }).waitFor({ timeout: 5_000 });
    await installedPane.locator(".cm-det-actions .cm-more-btn").click();
    await page.getByRole("menuitem", { name: "Reload module" }).waitFor({ timeout: 5_000 });
    await page.getByRole("menuitem", { name: "Logs" }).waitFor({ timeout: 5_000 });
    expect(await page.getByRole("menuitem", { name: "Disable…" }).count()).toBe(0);
    expect(await page.getByRole("menuitem", { name: "Uninstall…" }).count()).toBe(0);
    await page.keyboard.press("Escape");

    // Panels & capabilities tab exposes AI actions while filtering out callers=["user"] actions.
    await page.getByRole("tab", { name: /Panels & capabilities/ }).click();
    await page.getByText("chart.open", { exact: true }).waitFor({ timeout: 5_000 });
    await page.getByText("chart.read_data", { exact: true }).waitFor({ timeout: 5_000 });
    expect(await page.getByText("chart.user_secret_action").count()).toBe(0);
    await headBack.click();

    // Legacy disabled official module shows Enable primary button, still no Disable…/Uninstall….
    await page.locator('.cm-mod-card[data-module="legacy_off"] .cm-mod-card-btn').click();
    await installedPane.locator(".cm-det-actions").getByRole("button", { name: "Enable" }).waitFor({ timeout: 5_000 });
    await installedPane.locator(".cm-det-actions .cm-more-btn").click();
    expect(await page.getByRole("menuitem", { name: "Disable…" }).count()).toBe(0);
    expect(await page.getByRole("menuitem", { name: "Uninstall…" }).count()).toBe(0);
    await page.keyboard.press("Escape");
    await headBack.click();

    // Third-party module exposes Manual upgrade…, Disable…, Uninstall… in ⋯ menu.
    await page.locator('.cm-mod-card[data-module="custom_ext"] .cm-mod-card-btn').click();
    await installedPane.locator(".cm-det-actions .cm-more-btn").click();
    await page.getByRole("menuitem", { name: "Manual upgrade…" }).waitFor({ timeout: 5_000 });
    await page.getByRole("menuitem", { name: "Disable…" }).waitFor({ timeout: 5_000 });
    await page.getByRole("menuitem", { name: "Uninstall…" }).waitFor({ timeout: 5_000 });
    await page.keyboard.press("Escape");
    await headBack.click();

    // Switching back to Discover confirms Esc while on Installed did not reset Discover's opened detail page.
    await page.getByRole("group", { name: "Community" }).getByRole("button", { name: "Discover" }).click();
    expect(await headBack.isVisible()).toBe(true);

    // Hiding the entire Community container (as WorkspaceWindows does when a workspace is active) must also ignore Esc.
    await page.evaluate(() => (window as unknown as { __setCommunityHidden: (hidden: boolean) => void }).__setCommunityHidden(true));
    await headBack.waitFor({ state: "hidden", timeout: 5_000 });
    await page.keyboard.press("Escape");
    await page.evaluate(() => (window as unknown as { __setCommunityHidden: (hidden: boolean) => void }).__setCommunityHidden(false));
    await page.waitForFunction(() => !document.querySelector('[data-testid="community-wrap"]')?.hasAttribute("hidden"), undefined, { timeout: 5_000 });
    expect(await headBack.isVisible()).toBe(true);
    await page.close();
  }, 30_000);

  it("renders Discover catalog, safe Markdown, reverse lookup, conflict guard, module/version notices, offline_empty rail, and guide links", async () => {
    const page = await context.newPage();
    await page.setViewportSize({ width: 1280, height: 760 });
    await page.goto(`${origin}/__sw_community__`);

    // Featured stage shows top 3 imaged items while grid below keeps all 4 items to match header count.
    await page.locator(".cm-feature", { hasText: "Chart VWAP Bands" }).waitFor({ timeout: 10_000 });
    expect(await page.locator(".cm-head-main .cm-count").textContent()).toBe("4");
    expect(await page.locator(".cm-grid > button").count()).toBe(4);
    // 0-item category is hidden in online mode.
    expect(await page.locator(".cm-rail .cm-rail-item", { hasText: "Empty Category" }).count()).toBe(0);
    // Imageless screener renders monospace rule snippet card.
    expect(await page.locator(".cm-rule-card .cm-rule-snippet").textContent()).toContain("pct > 3");

    // Asset class filter: US Equities matches both US-specific and universal items (3 of 4; excludes CN-only future-ind).
    await page.locator(".cm-menu-trigger-flat", { hasText: "All asset classes" }).click();
    await page.getByRole("menuitemcheckbox", { name: "US Equities" }).click();
    expect(await page.locator(".cm-grid > button").count()).toBe(3);
    await page.getByRole("button", { name: "Reset" }).click();
    expect(await page.locator(".cm-grid > button").count()).toBe(4);

    // Open Chart VWAP Bands detail: Safe Markdown blocks <script>, <img>, javascript:, http:, keeps https://.
    await page.locator('.cm-grid [data-item-id="chart-vwap"]').click();
    await page.locator(".cm-det-page").waitFor({ timeout: 5_000 });
    const mdStats = await page.evaluate(() => {
      const md = document.querySelector(".cm-md");
      const links = [...(md?.querySelectorAll("a") ?? [])].map(a => ({ href: a.getAttribute("href"), rel: a.getAttribute("rel") }));
      return {
        scripts: md?.querySelectorAll("script").length ?? -1,
        imgs: md?.querySelectorAll("img").length ?? -1,
        links,
        xssRan: Boolean((window as unknown as { __xss?: boolean }).__xss),
      };
    });
    expect(mdStats.scripts).toBe(0);
    expect(mdStats.imgs).toBe(0);
    expect(mdStats.xssRan).toBe(false);
    expect(mdStats.links).toEqual([{ href: "https://github.com/TalyxTerminal/TalyxTerminal", rel: "noreferrer" }]);

    // Source tab shows file count 1 and renders file content.
    const sourceTab = page.getByRole("tab", { name: /Source/ });
    expect(await sourceTab.textContent()).toContain("1");
    await sourceTab.click();
    await page.locator(".cm-code-panel").getByText("vwap.py").waitFor({ timeout: 5_000 });
    await page.getByRole("tab", { name: "Overview" }).click();

    // Global conflict dialog disables Overwrite when hasUnsavedEdits is true, and allows Save as copy.
    await page.getByRole("button", { name: "Add to My indicators" }).click();
    const conflictDialog = page.locator(".tx-dialog").last();
    await conflictDialog.waitFor({ timeout: 5_000 });
    expect(await conflictDialog.getByRole("button", { name: "Overwrite" }).isDisabled()).toBe(true);
    await conflictDialog.getByRole("button", { name: "Save as copy" }).click();
    await page.waitForFunction(() => (window as unknown as { __discoverImports: unknown[] }).__discoverImports.length === 1);
    expect(await page.evaluate(() => (window as unknown as { __discoverImports: Array<{ conflictResolution: string }> }).__discoverImports[0].conflictResolution)).toBe("copy");

    // Click #trend tag from detail -> returns to list with active #trend chip.
    await page.locator(".cm-detail-tag-btn", { hasText: "#trend" }).click();
    await page.locator(".cm-filter-active-chip", { hasText: "#trend" }).waitFor({ timeout: 5_000 });
    expect(await page.locator(".cm-grid > button").count()).toBe(2);
    await page.locator(".cm-filter-active-chip", { hasText: "#trend" }).click();
    expect(await page.locator(".cm-grid > button").count()).toBe(4);

    // Incompatible item shows upgrade notice and disables import buttons.
    await page.locator('.cm-grid [data-item-id="future-ind"]').click();
    await page.locator(".cm-det-notice", { hasText: "Upgrade required" }).waitFor({ timeout: 5_000 });
    expect(await page.getByRole("button", { name: "Add to My indicators" }).isDisabled()).toBe(true);

    // Offline uncached item hides source count on Source tab and disables import.
    await page.locator(".cm-rail .cm-rail-item", { hasText: "All" }).click();
    await page.locator('.cm-grid [data-item-id="breakout-screen"]').click();
    await page.locator(".cm-det-notice", { hasText: "not cached locally" }).waitFor({ timeout: 5_000 });
    expect(await page.getByRole("tab", { name: /Source/ }).locator(".cm-det-tab-count").count()).toBe(0);

    // Disabled target module shows notice with Manage module jumping directly to Installed detail.
    await page.locator(".cm-rail .cm-rail-item", { hasText: "All" }).click();
    await page.locator('.cm-grid [data-item-id="us-momentum"]').click();
    await page.locator(".cm-det-notice", { hasText: "Module disabled" }).waitFor({ timeout: 5_000 });
    await page.getByRole("button", { name: "Manage module" }).click();
    await page.locator(".cm-det-page h1", { hasText: "Legacy Official" }).waitFor({ timeout: 5_000 });

    // Switch back to Discover -> verify Guide pages (neutral eyebrow, fixed links).
    await page.getByRole("group", { name: "Community" }).getByRole("button", { name: "Discover" }).click();
    await page.locator(".cm-rail .cm-rail-item", { hasText: "Submit work" }).click();
    const kickerColors = await page.evaluate(() => {
      const kicker = document.querySelector(".cm-editorial-kicker")!;
      const probe = document.createElement("span");
      probe.style.color = "var(--tx-ember)";
      document.querySelector(".cm-root")!.appendChild(probe);
      const ember = getComputedStyle(probe).color;
      probe.style.color = "var(--tx-text-3)";
      const text3 = getComputedStyle(probe).color;
      probe.remove();
      return { actual: getComputedStyle(kicker).color, ember, text3 };
    });
    expect(kickerColors.actual).toBe(kickerColors.text3);
    expect(kickerColors.actual).not.toBe(kickerColors.ember);
    const submitLinks = await page.locator(".cm-editorial a.tx-btn").evaluateAll(els => els.map(el => el.getAttribute("href")));
    expect(submitLinks).toEqual([
      "https://github.com/TalyxTerminal/tt-community",
      "https://github.com/TalyxTerminal/tt-community/issues/new?template=third-party-module.yml",
      "https://github.com/TalyxTerminal/TalyxTerminal/blob/main/docs/developer-guide.md",
    ]);
    await page.locator(".cm-rail .cm-rail-item", { hasText: "Discussions" }).click();
    const forumLinks = await page.locator(".cm-editorial-actions a.tx-btn").evaluateAll(els => els.map(el => el.getAttribute("href")));
    expect(forumLinks).toEqual([
      "https://discord.gg/7GZ87RJ8CU",
      "https://github.com/TalyxTerminal/TalyxTerminal/issues",
    ]);

    // Switch mock to offline_empty and refresh -> left rail shows ALL registered categories with zero fake counts.
    await page.locator(".cm-rail .cm-rail-item", { hasText: "All" }).click();
    await page.evaluate(() => (window as unknown as { __setCommunityMode: (m: string) => void }).__setCommunityMode("offline_empty"));
    await page.locator(".cm-head-main").getByRole("button", { name: "Refresh" }).click();
    await page.locator(".cm-empty-title", { hasText: "Unable to connect" }).waitFor({ timeout: 5_000 });
    await page.locator(".cm-rail .cm-rail-item", { hasText: "Empty Category" }).waitFor({ timeout: 5_000 });
    expect(await page.locator(".cm-rail .cm-rail-count").count()).toBe(0);
    await page.close();
  }, 30_000);

  it("renders minimal single-surface liquid-glass notifications in top-right with inline +N expand and navigation", async () => {
    const page = await context.newPage();
    await page.setViewportSize({ width: 1280, height: 720 });
    await page.goto(`${origin}/__sw_banners__`);
    await page.waitForFunction(() => typeof (window as unknown as { __emitBanner?: unknown }).__emitBanner === "function");

    // Emit one clickable notification and verify minimal liquid-glass presentation without legacy pills/bars/orange stripe.
    await page.evaluate(() => {
      (window as unknown as { __emitBanner: (item: unknown) => void }).__emitBanner({
        id: "n1",
        module: "chart",
        moduleName: "Chart",
        workspaceId: "ws-1",
        title: "BTC/USDT crossed 95,000",
        message: "15m alert triggered",
        createdAt: "2026-12-18T10:00:00Z",
        navigation: { workspaceId: "ws-1", panel: "chart.main", state: { objectId: "chart:c1" } },
      });
    });

    const stack = page.locator(".talyx-banner-stack");
    await stack.waitFor({ timeout: 5_000 });
    expect(await page.locator(".talyx-banner-title").textContent()).toBe("BTC/USDT crossed 95,000");
    expect(await page.locator(".talyx-banner-message").textContent()).toBe("15m alert triggered");
    expect(await page.locator(".talyx-banner-meta, .talyx-banner-module, .talyx-banner-time, .talyx-banner-bar").count()).toBe(0);

    const layout = await page.evaluate(() => {
      const stackEl = document.querySelector(".talyx-banner-stack")!;
      const surfaceEl = document.querySelector(".talyx-banner-surface")!;
      const rect = stackEl.getBoundingClientRect();
      const sStyle = getComputedStyle(surfaceEl);
      return {
        position: getComputedStyle(stackEl).position,
        rightGap: window.innerWidth - rect.right,
        top: rect.top,
        borderLeftWidth: sStyle.borderLeftWidth,
      };
    });
    expect(layout.position).toBe("fixed");
    expect(layout.rightGap).toBeGreaterThanOrEqual(8);
    expect(layout.rightGap).toBeLessThanOrEqual(32);
    expect(layout.top).toBeGreaterThanOrEqual(48);
    expect(layout.borderLeftWidth).not.toBe("3px");

    // Clicking the card's outer padding edge (full-card click target) navigates and dismisses it.
    const itemBox = (await page.locator(".talyx-banner-item").boundingBox())!;
    await page.mouse.click(itemBox.x + 4, itemBox.y + 4);
    await page.waitForFunction(() => document.querySelector(".talyx-banner-stack") === null);
    expect(await page.evaluate(() => (window as unknown as { __navigated: unknown[] }).__navigated)).toEqual([
      { workspaceId: "ws-1", panel: "chart.main", state: { objectId: "chart:c1" } },
    ]);

    // Clicking the Dismiss button on a clickable card dismisses without triggering navigation.
    await page.evaluate(() => {
      (window as unknown as { __emitBanner: (item: unknown) => void }).__emitBanner({
        id: "n2",
        module: "chart",
        moduleName: "Chart",
        workspaceId: "ws-1",
        title: "ETH/USDT crossed 3,500",
        message: "1h alert triggered",
        createdAt: "2026-12-18T10:01:00Z",
        navigation: { workspaceId: "ws-1", panel: "chart.main", state: { objectId: "chart:c2" } },
      });
    });
    await stack.waitFor({ timeout: 5_000 });
    await page.locator(".talyx-banner-close").click();
    await page.waitForFunction(() => document.querySelector(".talyx-banner-stack") === null);
    expect(await page.evaluate(() => (window as unknown as { __navigated: unknown[] }).__navigated)).toEqual([
      { workspaceId: "ws-1", panel: "chart.main", state: { objectId: "chart:c1" } },
    ]);

    // Emit 3 notifications -> collapsed shows latest 1 with inline +2 inside the single glass surface.
    await page.evaluate(() => {
      const emit = (window as unknown as { __emitBanner: (item: unknown) => void }).__emitBanner;
      for (const id of ["m1", "m2", "m3"]) {
        emit({
          id, module: "agent", moduleName: "Agent", workspaceId: "ws-1",
          title: `Alert ${id}`, message: `Detail ${id}`, createdAt: "2026-12-18T10:00:00Z", navigation: null,
        });
      }
    });
    await stack.waitFor({ timeout: 5_000 });
    expect(await stack.getAttribute("data-expanded")).toBe("false");
    expect(await page.locator(".talyx-banner-item").count()).toBe(1);
    expect(await page.locator(".talyx-banner-title").textContent()).toBe("Alert m3");
    expect(await page.locator(".talyx-banner-bar").count()).toBe(0);
    const moreBtn = page.locator(".talyx-banner-more");
    expect(await moreBtn.textContent()).toBe("+2");

    // Expand -> single surface reveals all 3 items with Collapse and Dismiss all actions.
    await moreBtn.click();
    expect(await stack.getAttribute("data-expanded")).toBe("true");
    expect(await page.locator(".talyx-banner-surface").count()).toBe(1);
    expect(await page.locator(".talyx-banner-item").count()).toBe(3);
    await page.getByRole("button", { name: "Collapse" }).click();
    expect(await stack.getAttribute("data-expanded")).toBe("false");
    expect(await page.locator(".talyx-banner-item").count()).toBe(1);

    // Re-expand and Dismiss all -> clears cleanly.
    await moreBtn.click();
    await page.getByRole("button", { name: "Dismiss all" }).click();
    await page.waitForFunction(() => document.querySelector(".talyx-banner-stack") === null);
    await page.close();
  }, 30_000);
});
