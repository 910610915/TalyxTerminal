import { describe, expect, it } from "vitest";
import { parseInlineTokens, parseMarkdownBlocks, stripFrontmatter } from "./DocMarkdown";
import { buildReferenceDocGroups, type HelpSupport } from "./referenceDocs";

describe("buildReferenceDocGroups", () => {
  const identityTranslate = (_modId: string, text: string) => text;

  it("generically aggregates SDK, development_support docs, and enabled module AI guides without hardcoding module names", () => {
    const supports: HelpSupport[] = [
      {
        moduleId: "developer",
        name: "TALYX SDK",
        documentation: [
          { name: "Module development guide", source: { kind: "contribution", providerId: "developer:talyx-sdk", sourceKey: "guide" } },
        ],
      },
      {
        moduleId: "chart",
        name: "Chart",
        documentation: [
          { name: "Writing Chart indicators", source: { kind: "contribution", providerId: "chart:indicator-docs", sourceKey: "indicators" } },
          { name: "Example: Relative Strength Index", source: { kind: "contribution", providerId: "chart:indicator-docs", sourceKey: "builtin/rsi" } },
        ],
      },
    ];
    const definitions = [
      { id: "chart", name: "Chart", enabled: true },
      { id: "quant", name: "Quant", enabled: true },
      { id: "market", name: "Market", enabled: true },
      { id: "alpha_custom", name: "Alpha Custom", enabled: true },
      { id: "disabled_mod", name: "Disabled Mod", enabled: false },
    ];
    const aiModules = [
      {
        module: "chart",
        name: "Chart",
        description: "",
        actions: [],
        guide: { name: "Chart", description: "" },
        docs: [
          { topic: "indicators", title: "Write a chart indicator: the Pine-style API, where it goes, saving and checking" },
          { topic: "pine", title: "Convert Pine scripts" },
        ],
      },
      {
        module: "quant",
        name: "Quant",
        description: "",
        actions: [],
        guide: { name: "Quant Overview", description: "" },
        docs: [
          { topic: "strategy", title: "Write a strategy" },
          { topic: "research", title: "Research workflow" },
        ],
      },
      {
        module: "market",
        name: "Market",
        description: "",
        actions: [],
        guide: { name: "Market Overview", description: "" },
        docs: [{ topic: "screener", title: "Write a screener" }],
      },
      {
        module: "alpha_custom",
        name: "Alpha Custom",
        description: "",
        actions: [],
        guide: null,
        docs: [{ topic: "quickstart", title: "Alpha Quickstart" }],
      },
      {
        module: "disabled_mod",
        name: "Disabled Mod",
        description: "",
        actions: [],
        guide: { name: "Should Not Appear", description: "" },
        docs: [{ topic: "hidden", title: "Hidden Doc" }],
      },
    ];

    const groups = buildReferenceDocGroups(supports, definitions, aiModules, identityTranslate);
    expect(groups.map(g => g.key)).toEqual(["sdk", "mod:chart", "mod:quant", "mod:market", "mod:alpha_custom"]);

    // Chart deduplicates "indicators" against support sourceKey while keeping distinct "pine" with readable title
    const chartGroup = groups.find(g => g.key === "mod:chart")!;
    expect(chartGroup.items.map(i => i.title)).toEqual([
      "Writing Chart indicators",
      "Example: Relative Strength Index",
      "Convert Pine scripts",
    ]);

    // Quant, Market, and arbitrary third-party module all appear with readable doc titles
    const quantGroup = groups.find(g => g.key === "mod:quant")!;
    expect(quantGroup.items.map(i => i.title)).toEqual(["Quant Overview", "Write a strategy", "Research workflow"]);
    expect(quantGroup.items[1]).toMatchObject({ kind: "guide", moduleId: "quant", topic: "strategy" });

    const marketGroup = groups.find(g => g.key === "mod:market")!;
    expect(marketGroup.items.map(i => i.title)).toEqual(["Market Overview", "Write a screener"]);

    const customGroup = groups.find(g => g.key === "mod:alpha_custom")!;
    expect(customGroup.items.map(i => i.title)).toEqual(["Alpha Quickstart"]);
  });

  it("deduplicates cleanly when a module declares both development_support.documentation and ai.docs for the same topic", () => {
    const supports: HelpSupport[] = [
      {
        moduleId: "quant",
        name: "Quant",
        documentation: [
          { name: "Write a strategy", source: { kind: "contribution", providerId: "quant:docs", sourceKey: "strategy" } },
        ],
      },
    ];
    const definitions = [{ id: "quant", name: "Quant", enabled: true }];
    const aiModules = [
      {
        module: "quant",
        name: "Quant",
        description: "",
        actions: [],
        guide: { name: "Quant Guide", description: "" },
        docs: [
          { topic: "strategy", title: "Write a strategy" },
          { topic: "migration", title: "Migrate v1 scripts" },
        ],
      },
    ];
    const groups = buildReferenceDocGroups(supports, definitions, aiModules, identityTranslate);
    expect(groups).toHaveLength(1);
    expect(groups[0].items.map(i => `${i.kind}:${i.title}`)).toEqual([
      "source:Write a strategy",
      "guide:Migrate v1 scripts",
    ]);
  });
});

describe("DocMarkdown parser", () => {
  it("strips YAML frontmatter and parses headings, code blocks, tables, lists, safe links, and non-italic math asterisks", () => {
    const raw = [
      "---",
      "name: Quant",
      "description: Strategy authoring",
      "---",
      "",
      "# Strategy Guide",
      "",
      "Use `ctx.call` with **typed** *models*, formula a * b * c, [Docs](https://example.com/docs) or [Bad](javascript:alert(1)).",
      "",
      "| Key | Purpose |",
      "| --- | --- |",
      "| `guide` | Walkthrough |",
      "",
      "```python",
      "def on_bar(ctx):",
      "    return <script>alert(1)</script>",
      "```",
      "",
      "- Item one",
      "- Item two",
    ].join("\n");

    expect(stripFrontmatter(raw).startsWith("# Strategy Guide")).toBe(true);
    const blocks = parseMarkdownBlocks(raw);
    expect(blocks.map(b => b.type)).toEqual(["heading", "paragraph", "table", "code", "list"]);

    expect(blocks[0]).toEqual({
      type: "heading",
      level: 1,
      tokens: [{ type: "text", text: "Strategy Guide" }],
    });

    const para = blocks[1];
    expect(para.type).toBe("paragraph");
    if (para.type === "paragraph") {
      expect(para.tokens).toContainEqual({ type: "code", text: "ctx.call" });
      expect(para.tokens).toContainEqual({ type: "strong", children: [{ type: "text", text: "typed" }] });
      expect(para.tokens).toContainEqual({ type: "em", children: [{ type: "text", text: "models" }] });
      expect(para.tokens).toContainEqual({ type: "link", label: "Docs", href: "https://example.com/docs" });
      // Unsafe javascript: URL is downgraded to inert code token (never an anchor).
      expect(para.tokens).toContainEqual({ type: "code", text: "Bad" });
      expect(para.tokens.some(tok => tok.type === "link" && tok.href.includes("javascript:"))).toBe(false);
      // Spaced multiplication `a * b * c` stays literal text, not italic <em>.
      expect(para.tokens.some(tok => tok.type === "text" && tok.text.includes("a * b * c"))).toBe(true);
    }

    expect(blocks[2]).toEqual({
      type: "table",
      headers: [[{ type: "text", text: "Key" }], [{ type: "text", text: "Purpose" }]],
      rows: [[[{ type: "code", text: "guide" }], [{ type: "text", text: "Walkthrough" }]]],
    });

    expect(blocks[3]).toEqual({
      type: "code",
      lang: "python",
      code: "def on_bar(ctx):\n    return <script>alert(1)</script>",
    });

    expect(blocks[4]).toEqual({
      type: "list",
      ordered: false,
      items: [[{ type: "text", text: "Item one" }], [{ type: "text", text: "Item two" }]],
    });

    // Edge case: standalone single-character italics work while bare spaced asterisks remain literal.
    expect(parseInlineTokens("*x* and price * qty * 100")).toEqual([
      { type: "em", children: [{ type: "text", text: "x" }] },
      { type: "text", text: " and price * qty * 100" },
    ]);
  });
});
