import { createElement, Fragment, isValidElement, type ReactNode } from "react";
import { describe, expect, it } from "vitest";
import { Markdown, type InlineRenderers } from "./markdown";

const renderers: InlineRenderers = {
  reference: (id, key) => createElement("mark", { key }, id),
  link: (label, url, key) => createElement("a", { key, "data-url": url }, label),
};

const escapeText = (value: string) => value.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

function serializeTree(node: ReactNode): string {
  if (node == null || typeof node === "boolean") return "";
  if (typeof node === "string" || typeof node === "number") return escapeText(String(node));
  if (Array.isArray(node)) return node.map(serializeTree).join("");
  if (isValidElement<Record<string, unknown>>(node)) {
    if (node.type === Fragment) return serializeTree(node.props.children as ReactNode);
    const tag = String(node.type);
    const attrs = Object.entries(node.props)
      .filter(([k, v]) => k !== "children" && v !== undefined && v !== null)
      .map(([k, v]) => ` ${k === "className" ? "class" : k}="${String(v)}"`)
      .join("");
    const inner = serializeTree(node.props.children as ReactNode);
    return tag === "br" || tag === "hr" ? `<${tag}${attrs}/>` : `<${tag}${attrs}>${inner}</${tag}>`;
  }
  return "";
}

const parse = (text: string) => serializeTree(Markdown({ text, renderers }));

describe("answer markdown", () => {
  it("parses blocks and inline marks without treating text as HTML", () => {
    expect(parse("**1. Oct 9** [[ref:abc]] <b>x</b>\nnext line")).toBe("<p><strong>1. Oct 9</strong> <mark>abc</mark> &lt;b&gt;x&lt;/b&gt;<br/>next line</p>");
    expect(parse("- one\n- two `code`\n\n1. first")).toBe("<ul><li>one</li><li>two <code>code</code></li></ul><ol start=\"1\"><li>first</li></ol>");
    expect(parse("```py\nx = 1\n```")).toBe("<pre class=\"agent-code\"><code>x = 1</code></pre>");
  });

  it("hands links to the caller and parses tables", () => {
    expect(parse("See [ETF flows](https://farside.co.uk/btc) here")).toBe("<p>See <a data-url=\"https://farside.co.uk/btc\">ETF flows</a> here</p>");
    expect(parse("| Day | Flow |\n|---|---:|\n| Oct 13 | −412 |")).toContain("<th>Day</th><th>Flow</th></tr></thead><tbody><tr><td>Oct 13</td><td>−412</td>");
  });

  it("drops a provider's own citation markers", () => {
    expect(parse("Inflows rose[citation:2] on Monday[citation:a-1].")).toBe("<p>Inflows rose on Monday.</p>");
  });

  it("starts a table immediately after prose and keeps fenced pipes literal", () => {
    expect(parse("Support levels\n| Level | Price |\n|---|---:|\n| Support | 10 |"))
      .toContain('<p>Support levels</p><div class="agent-md-table"><table>');
    expect(parse("```\nText\n| a | b |\n|---|---|\n```"))
      .not.toContain("<table>");
  });
});
