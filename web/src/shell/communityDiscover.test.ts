import { describe, expect, it, vi } from "vitest";
import type { ModuleEntry } from "./communityData";
import {
  checkTargetModuleAvailability,
  filterAndSortDiscoverItems,
  matchesDomainFilter,
  orchestrateDiscoverImport,
  parseSafeMarkdown,
  resolveDiscoverPreview,
  sanitizeExternalHref,
  selectFeaturedStageItems,
  tokenizeCodeLine,
  visibleRailCategories,
  type CommunityCatalogItem,
  type CommunityCategory,
} from "./communityDiscoverModel";
import type { Command, OpenWorkspace } from "./workspaceWindows";

const makeCategory = (patch: Partial<CommunityCategory> & Pick<CommunityCategory, "category" | "module" | "label">): CommunityCategory => ({
  scope: "workspace",
  hasImage: true,
  importAction: `${patch.module}.import_community`,
  checkConflictAction: null,
  primaryLabel: "Open in workspace…",
  openInWorkspaceLabel: null,
  order: 10,
  ...patch,
});

const makeItem = (id: string, patch: Partial<CommunityCatalogItem> = {}): CommunityCatalogItem => ({
  id,
  module: "alpha",
  category: "indicator",
  official: true,
  featured: null,
  version: "1.0.0",
  license: "MIT",
  minPlatformVersion: "0.4.0",
  author: { name: "TALYX", github: "TalyxTerminal" },
  domains: ["universal"],
  tags: ["momentum"],
  updatedAt: "2026-12-20",
  defaultLocale: "en",
  locales: {
    en: { title: `Title ${id}`, summary: `Summary ${id}` },
    "zh-CN": { title: `标题 ${id}`, summary: `简介 ${id}` },
  },
  itemCommit: "a".repeat(40),
  ruleSnippet: null,
  compatible: true,
  previewUrl: `/api/platform/community/preview/${id}/dark?v=111111111111`,
  previewLightUrl: `/api/platform/community/preview/${id}/light?v=222222222222`,
  detailCached: true,
  ...patch,
});

const makeModuleEntry = (id: string, patch: Partial<ModuleEntry> = {}): ModuleEntry => ({
  id,
  name: id,
  summary: "",
  version: "1.0.0",
  author: null,
  homepage: null,
  repository: null,
  minPlatformVersion: null,
  assetBase: "",
  preview: null,
  previewLight: null,
  official: true,
  readable: true,
  enabled: true,
  state: "running",
  reason: null,
  panels: [id],
  hasLauncher: true,
  actions: [],
  settings: null,
  requires: [],
  dependents: [],
  sourceInfo: null,
  ...patch,
});

describe("Safe Markdown & link sanitization", () => {
  it("allows only https:// URLs and rejects http, javascript, data, and file schemes", () => {
    expect(sanitizeExternalHref("https://github.com/TalyxTerminal/tt-community")).toBe(
      "https://github.com/TalyxTerminal/tt-community",
    );
    expect(sanitizeExternalHref("http://example.com")).toBeNull();
    expect(sanitizeExternalHref("javascript:alert(1)")).toBeNull();
    expect(sanitizeExternalHref("data:text/html,<script>alert(1)</script>")).toBeNull();
    expect(sanitizeExternalHref("file:///etc/passwd")).toBeNull();
    expect(sanitizeExternalHref("/relative/path")).toBeNull();
  });

  it("parses headings, lists, code blocks, and safe links while neutralizing raw HTML, XSS, and remote images", () => {
    const md = [
      "## Overview",
      "Safe [Docs](https://github.com/TalyxTerminal/TalyxTerminal) and bad [XSS](javascript:alert(1)) and [HTTP](http://evil.test).",
      "Image blocked: ![Chart screenshot](https://evil.test/track.png)",
      "Raw HTML: <script>alert(1)</script> <img src=x onerror=alert(1)>",
      "- Item **one** with `inline_code`",
      "- Item *two*",
      "1. First step",
      "2. Second step",
      "```python",
      "def run(x):",
      "    return x + 1",
      "```",
    ].join("\n");

    const blocks = parseSafeMarkdown(md);
    expect(blocks.map(b => b.kind)).toEqual(["heading", "paragraph", "ul", "ol", "code"]);

    const para = blocks[1];
    expect(para.kind).toBe("paragraph");
    if (para.kind === "paragraph") {
      const links = para.inlines.filter(n => n.kind === "link");
      expect(links).toEqual([{ kind: "link", text: "Docs", href: "https://github.com/TalyxTerminal/TalyxTerminal" }]);
      const fullText = para.inlines.map(n => n.text).join("");
      expect(fullText).toContain("XSS");
      expect(fullText).toContain("HTTP");
      expect(fullText).toContain("Chart screenshot");
      expect(fullText).not.toContain("evil.test/track.png");
      // Raw HTML remains plain text (never parsed into HTML elements)
      expect(fullText).toContain("<script>alert(1)</script>");
    }

    const code = blocks[4];
    expect(code).toEqual({ kind: "code", lang: "python", text: "def run(x):\n    return x + 1" });
  });

  it("parses GFM pipe tables safely while keeping non-table pipe lines as paragraphs", () => {
    const md = [
      "| Asset | Weight | Link |",
      "| --- | :---: | --- |",
      "| `SPY` | **30%** | [Docs](https://github.com/TalyxTerminal/TalyxTerminal) |",
      "| `TLT` | 40% | [Bad](http://evil.test) |",
      "",
      "Plain pipe text a | b without separator row.",
    ].join("\n");

    const blocks = parseSafeMarkdown(md);
    expect(blocks.map(b => b.kind)).toEqual(["table", "paragraph"]);
    const table = blocks[0];
    expect(table.kind).toBe("table");
    if (table.kind === "table") {
      expect(table.headers.map(h => h.map(n => n.text).join(""))).toEqual(["Asset", "Weight", "Link"]);
      expect(table.rows).toHaveLength(2);
      expect(table.rows[0][0]).toEqual([{ kind: "code", text: "SPY" }]);
      expect(table.rows[0][1]).toEqual([{ kind: "strong", text: "30%" }]);
      expect(table.rows[0][2]).toEqual([{ kind: "link", text: "Docs", href: "https://github.com/TalyxTerminal/TalyxTerminal" }]);
      expect(table.rows[1][2]).toEqual([{ kind: "text", text: "Bad" }]);
    }
  });

  it("tokenizes Python lines without emitting HTML", () => {
    const tokens = tokenizeCodeLine('def calc(n=10): # note "x"');
    expect(tokens.some(t => t.kind === "kw" && t.text === "def")).toBe(true);
    expect(tokens.some(t => t.kind === "num" && t.text === "10")).toBe(true);
    expect(tokens.some(t => t.kind === "cm" && t.text.startsWith("# note"))).toBe(true);
  });
});

describe("Discover filtering, featured stage, rail visibility, and previews", () => {
  it("matches concrete domain filters against both that domain and universal, while universal matches universal only", () => {
    expect(matchesDomainFilter(["universal"], "all")).toBe(true);
    expect(matchesDomainFilter(["us"], "all")).toBe(true);
    expect(matchesDomainFilter(["universal"], "universal")).toBe(true);
    expect(matchesDomainFilter(["us"], "universal")).toBe(false);
    expect(matchesDomainFilter(["universal"], "us")).toBe(true);
    expect(matchesDomainFilter(["us", "hktw"], "us")).toBe(true);
    expect(matchesDomainFilter(["cn"], "us")).toBe(false);
    expect(matchesDomainFilter(["crypto"], "fx")).toBe(false);
    expect(matchesDomainFilter(["universal"], "fx")).toBe(true);
  });

  it("selects top 3 featured imaged items for stage while keeping all items in the grid to match total count", () => {
    const categories = [
      makeCategory({ category: "indicator", module: "alpha", label: "Indicators", hasImage: true }),
      makeCategory({ category: "screener", module: "beta", label: "Screeners", hasImage: false }),
    ];
    const items = [
      makeItem("f2", { featured: 2 }),
      makeItem("f1", { featured: 1 }),
      makeItem("f3", { featured: 3 }),
      makeItem("f4", { featured: 4 }),
      makeItem("f0-no-img", { category: "screener", module: "beta", featured: 0, previewUrl: null, previewLightUrl: null, ruleSnippet: "pct > 0" }),
      makeItem("regular", { featured: null, updatedAt: "2026-12-25" }),
    ];

    const stage = selectFeaturedStageItems(items, categories);
    expect(stage.map(i => i.id)).toEqual(["f1", "f2", "f3"]);

    const grid = filterAndSortDiscoverItems(items, {
      section: "all",
      query: "",
      sourceFilter: "all",
      domainFilter: "all",
      tagFilter: null,
      authorFilter: null,
      sort: "featured",
      locale: "en",
    });
    expect(grid).toHaveLength(items.length);
    expect(grid.map(i => i.id)).toEqual(["f0-no-img", "f1", "f2", "f3", "f4", "regular"]);
  });

  it("supports #tag and author reverse lookup alongside source, domain, and sort modes", () => {
    const items = [
      makeItem("a", { official: true, domains: ["us"], tags: ["rsi", "trend"], author: { name: "TALYX", github: "TalyxTerminal" }, updatedAt: "2026-12-01" }),
      makeItem("b", { official: false, domains: ["universal"], tags: ["rsi"], author: { name: "Alice Quant", github: "aliceq" }, updatedAt: "2026-12-15" }),
      makeItem("c", { official: false, domains: ["cn"], tags: ["value"], author: { name: "Alice Quant", github: "aliceq" }, updatedAt: "2026-12-10" }),
    ];

    expect(filterAndSortDiscoverItems(items, {
      section: "all", query: "", sourceFilter: "all", domainFilter: "us",
      tagFilter: "RSI", authorFilter: null, sort: "updated", locale: "en",
    }).map(i => i.id)).toEqual(["b", "a"]);

    expect(filterAndSortDiscoverItems(items, {
      section: "all", query: "", sourceFilter: "community", domainFilter: "all",
      tagFilter: null, authorFilter: "Alice Quant", sort: "name", locale: "en",
    }).map(i => i.id)).toEqual(["b", "c"]);
  });

  it("shows all registered categories without counts on offline_empty and hides 0-count categories online/cached", () => {
    const categories = [
      makeCategory({ category: "indicator", module: "alpha", label: "Indicators" }),
      makeCategory({ category: "strategy", module: "beta", label: "Strategies" }),
      makeCategory({ category: "screener", module: "gamma", label: "Screeners", hasImage: false }),
    ];
    const items = [makeItem("one", { module: "alpha", category: "indicator" })];

    const offline = visibleRailCategories(categories, [], "offline_empty");
    expect(offline.map(e => [e.category.category, e.count])).toEqual([
      ["indicator", undefined],
      ["strategy", undefined],
      ["screener", undefined],
    ]);

    const online = visibleRailCategories(categories, items, "online");
    expect(online.map(e => [e.category.category, e.count])).toEqual([["indicator", 1]]);

    const cached = visibleRailCategories(categories, items, "cached");
    expect(cached.map(e => [e.category.category, e.count])).toEqual([["indicator", 1]]);
  });

  it("resolves dark/light previews and flags dark-only items on light theme without inverting", () => {
    const dual = makeItem("dual");
    expect(resolveDiscoverPreview(dual, false)).toEqual({ src: dual.previewUrl, darkOnly: false });
    expect(resolveDiscoverPreview(dual, true)).toEqual({ src: dual.previewLightUrl, darkOnly: false });

    const darkOnly = makeItem("dark", { previewLightUrl: null });
    expect(resolveDiscoverPreview(darkOnly, false)).toEqual({ src: darkOnly.previewUrl, darkOnly: true });
    expect(resolveDiscoverPreview(darkOnly, true)).toEqual({ src: darkOnly.previewUrl, darkOnly: true });
  });

  it("reports target module availability states accurately", () => {
    const mods = [
      makeModuleEntry("ok", { state: "running", enabled: true }),
      makeModuleEntry("off", { state: "disabled", enabled: false }),
      makeModuleEntry("bad", { state: "failed", enabled: true }),
      makeModuleEntry("boot", { state: "starting", enabled: true }),
    ];
    expect(checkTargetModuleAvailability("ok", mods)).toMatchObject({ ready: true, kind: "ready" });
    expect(checkTargetModuleAvailability("off", mods)).toMatchObject({ ready: false, kind: "disabled" });
    expect(checkTargetModuleAvailability("bad", mods)).toMatchObject({ ready: false, kind: "failed" });
    expect(checkTargetModuleAvailability("boot", mods)).toMatchObject({ ready: false, kind: "starting" });
    expect(checkTargetModuleAvailability("absent", mods)).toMatchObject({ ready: false, kind: "missing" });
  });
});

describe("Cross-workspace Discover import orchestration", () => {
  const globalCategory = makeCategory({
    category: "indicator",
    module: "alpha",
    label: "Indicators",
    scope: "global",
    checkConflictAction: "alpha.check_community_conflict",
    primaryLabel: "Add to library",
    openInWorkspaceLabel: "Open in workspace…",
  });
  const workspaceCategory = makeCategory({
    category: "strategy",
    module: "beta",
    label: "Strategies",
    scope: "workspace",
    primaryLabel: "Open in workspace…",
  });

  it("stops with conflict and zero workspace side effects when precheck detects existing item with unsaved edits", async () => {
    const runWindowCommand = vi.fn<(_: Command) => Promise<OpenWorkspace[]>>();
    const importItem = vi.fn();
    const outcome = await orchestrateDiscoverImport({
      item: makeItem("ind-1", { module: "alpha", category: "indicator" }),
      category: globalCategory,
      choice: { kind: "new" },
      openInWorkspace: true,
      deps: {
        checkConflict: async () => ({
          hasConflict: true,
          existingName: "ind-1.py",
          hasUnsavedEdits: true,
          message: "Unsaved edits exist",
        }),
        importItem,
        runWindowCommand,
        untitledName: "Untitled",
        formatError: e => String(e),
      },
    });
    expect(outcome.kind).toBe("conflict");
    if (outcome.kind === "conflict") {
      expect(outcome.conflict.hasUnsavedEdits).toBe(true);
      expect(outcome.conflict.existingName).toBe("ind-1.py");
    }
    expect(importItem).not.toHaveBeenCalled();
    expect(runWindowCommand).not.toHaveBeenCalled();
  });

  it("writes global item first and only then opens workspace and dispatches open-target", async () => {
    const calls: string[] = [];
    const commands: Command[] = [];
    const outcome = await orchestrateDiscoverImport({
      item: makeItem("ind-2", { module: "alpha", category: "indicator" }),
      category: globalCategory,
      choice: { kind: "new" },
      openInWorkspace: true,
      deps: {
        checkConflict: async () => {
          calls.push("check");
          return { hasConflict: false, hasUnsavedEdits: false };
        },
        importItem: async input => {
          calls.push(`import:${input.openInWorkspace}`);
          return {
            status: "imported",
            importedName: "ind-2.py",
            openTarget: { module: "alpha", panelType: "main", objectId: "item:ind-2" },
            notice: { message: "Added ind-2" },
          };
        },
        runWindowCommand: async cmd => {
          calls.push(`cmd:${cmd.kind}`);
          commands.push(cmd);
          return [];
        },
        makeWorkspaceId: () => "ws-new-1",
        untitledName: "Untitled",
        formatError: e => String(e),
      },
    });

    expect(outcome.kind).toBe("imported");
    expect(calls).toEqual(["check", "import:true", "cmd:open", "cmd:open-target"]);
    expect(commands[1]).toEqual({
      kind: "open-target",
      workspaceId: "ws-new-1",
      target: { module: "alpha", panelType: "main", objectId: "item:ind-2" },
      notice: { message: "Added ind-2", tone: "info", actionLabel: null, actionTarget: null },
    });
  });

  it("opens saved workspace, imports workspace-scoped item, and forwards module notice with actionTarget", async () => {
    const commands: Command[] = [];
    const outcome = await orchestrateDiscoverImport({
      item: makeItem("strat-1", { module: "beta", category: "strategy" }),
      category: workspaceCategory,
      choice: { kind: "saved", snapshotId: "snap-1", name: "Research" },
      openInWorkspace: true,
      deps: {
        checkConflict: async () => ({ hasConflict: false }),
        importItem: async input => {
          expect(input.workspaceId).toBe("ws-saved-1");
          return {
            status: "imported",
            importedName: "Momentum",
            openTarget: { module: "beta", panelType: "workspace", objectId: "object:obj-1" },
            missingPackages: ["xgboost"],
            notice: {
              message: "Missing optional package: xgboost",
              actionLabel: "Install packages",
              actionTarget: { module: "beta", panelType: "workspace", objectId: "packages" },
            },
          };
        },
        runWindowCommand: async cmd => {
          commands.push(cmd);
          return [{ workspaceId: "ws-saved-1", snapshotId: "snap-1", name: "Research" } as OpenWorkspace];
        },
        untitledName: "Untitled",
        formatError: e => String(e),
      },
    });

    expect(outcome.kind).toBe("imported");
    expect(commands).toHaveLength(2);
    expect(commands[0]).toMatchObject({ kind: "open", snapshotId: "snap-1", name: "Research" });
    expect(commands[1]).toEqual({
      kind: "open-target",
      workspaceId: "ws-saved-1",
      target: { module: "beta", panelType: "workspace", objectId: "object:obj-1" },
      notice: {
        message: "Missing optional package: xgboost",
        tone: "info",
        actionLabel: "Install packages",
        actionTarget: { module: "beta", panelType: "workspace", objectId: "packages" },
      },
    });
  });

  it("forwards workspace-scoped import failure via show-toast to the visible target workspace", async () => {
    const commands: Command[] = [];
    const outcome = await orchestrateDiscoverImport({
      item: makeItem("strat-bad", { module: "beta", category: "strategy" }),
      category: workspaceCategory,
      choice: { kind: "new" },
      openInWorkspace: true,
      deps: {
        checkConflict: async () => ({ hasConflict: false }),
        importItem: async () => {
          throw new Error("Disallowed private reference");
        },
        runWindowCommand: async cmd => {
          commands.push(cmd);
          return [];
        },
        makeWorkspaceId: () => "ws-new-2",
        untitledName: "Untitled",
        formatError: e => (e instanceof Error ? e.message : String(e)),
      },
    });

    expect(outcome).toEqual({
      kind: "failed",
      message: "Disallowed private reference",
      shownInTargetWorkspace: true,
    });
    expect(commands).toHaveLength(2);
    expect(commands[0].kind).toBe("open");
    expect(commands[1]).toEqual({
      kind: "show-toast",
      workspaceId: "ws-new-2",
      toast: { message: "Disallowed private reference", tone: "failed" },
    });
  });

  it("routes open-target failure on an already-open workspace via show-toast instead of hidden HomeWindow", async () => {
    const commands: Command[] = [];
    const outcome = await orchestrateDiscoverImport({
      item: makeItem("ind-open-fail", { module: "alpha", category: "indicator" }),
      category: globalCategory,
      choice: { kind: "open", workspaceId: "ws-existing", name: "Main Desk" },
      openInWorkspace: true,
      deps: {
        checkConflict: async () => ({ hasConflict: false }),
        importItem: async () => ({
          status: "imported",
          importedName: "ind.py",
          openTarget: { module: "alpha", panelType: "main", objectId: "item:ind" },
        }),
        runWindowCommand: async cmd => {
          commands.push(cmd);
          if (cmd.kind === "open-target") throw new Error("Panel failed to open");
          return [];
        },
        untitledName: "Untitled",
        formatError: e => (e instanceof Error ? e.message : String(e)),
      },
    });

    expect(outcome).toEqual({
      kind: "failed",
      message: "Panel failed to open",
      shownInTargetWorkspace: true,
    });
    expect(commands.map(c => c.kind)).toEqual(["open-target", "show-toast"]);
    expect(commands[1]).toEqual({
      kind: "show-toast",
      workspaceId: "ws-existing",
      toast: { message: "Panel failed to open", tone: "failed" },
    });
  });
});
