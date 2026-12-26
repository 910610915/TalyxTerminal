import { Fragment, type ReactNode } from "react";
import { TxAlert, TxButton, TxIcon } from "@talyx/sdk";
import type { DocumentSource } from "../documents/service";
import { t } from "../i18n";
import type { LoadedReferenceDoc } from "./referenceDocs";

/**
 * Pure-React Markdown parser & renderer for Developer reference documentation.
 * Strips YAML frontmatter (`--- ... ---`), supports headings, paragraphs, fenced code blocks,
 * GFM pipe tables, bullet/ordered lists, blockquotes, horizontal rules, and safe inline formatting.
 * Never injects raw HTML.
 */

const FRONTMATTER = /^---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)/;
const SAFE_URL = /^(?:https?:\/\/|mailto:)/i;

export type MarkdownInlineToken =
  | { type: "text"; text: string }
  | { type: "code"; text: string }
  | { type: "strong"; children: MarkdownInlineToken[] }
  | { type: "em"; children: MarkdownInlineToken[] }
  | { type: "link"; label: string; href: string };

export type MarkdownBlock =
  | { type: "code"; lang: string; code: string }
  | { type: "heading"; level: 1 | 2 | 3 | 4; tokens: MarkdownInlineToken[] }
  | { type: "hr" }
  | { type: "table"; headers: MarkdownInlineToken[][]; rows: MarkdownInlineToken[][][] }
  | { type: "quote"; lines: MarkdownInlineToken[][] }
  | { type: "list"; ordered: boolean; items: MarkdownInlineToken[][] }
  | { type: "paragraph"; tokens: MarkdownInlineToken[] };

export function stripFrontmatter(source: string): string {
  return source.replace(FRONTMATTER, "").replace(/^\r?\n+/, "");
}

export function parseInlineTokens(text: string): MarkdownInlineToken[] {
  const tokens: MarkdownInlineToken[] = [];
  const pattern = /(`[^`]+`|\*\*[^*]+\*\*|\*[^\s*](?:[^*\n]*[^\s*])?\*|\[([^\]]+)\]\(([^)\s]+)\))/g;
  let last = 0;
  let match: RegExpExecArray | null;
  while ((match = pattern.exec(text)) !== null) {
    if (match.index > last) tokens.push({ type: "text", text: text.slice(last, match.index) });
    const raw = match[0];
    if (raw.startsWith("`")) {
      tokens.push({ type: "code", text: raw.slice(1, -1) });
    } else if (raw.startsWith("**")) {
      tokens.push({ type: "strong", children: parseInlineTokens(raw.slice(2, -2)) });
    } else if (raw.startsWith("*")) {
      tokens.push({ type: "em", children: parseInlineTokens(raw.slice(1, -1)) });
    } else {
      const label = match[2] ?? "";
      const href = match[3] ?? "";
      if (SAFE_URL.test(href)) {
        tokens.push({ type: "link", label, href });
      } else {
        tokens.push({ type: "code", text: label || href });
      }
    }
    last = match.index + raw.length;
  }
  if (last < text.length) tokens.push({ type: "text", text: text.slice(last) });
  return tokens;
}

function renderInlineTokens(tokens: readonly MarkdownInlineToken[]): ReactNode[] {
  return tokens.map((token, key) => {
    switch (token.type) {
      case "text":
        return <Fragment key={key}>{token.text}</Fragment>;
      case "code":
        return <code key={key} className="developer-md-code">{token.text}</code>;
      case "strong":
        return <strong key={key}>{renderInlineTokens(token.children)}</strong>;
      case "em":
        return <em key={key}>{renderInlineTokens(token.children)}</em>;
      case "link":
        return <a key={key} className="developer-md-link" href={token.href} target="_blank" rel="noreferrer">{token.label}</a>;
    }
  });
}

function parseTableRow(line: string): string[] {
  const trimmed = line.trim().replace(/^\|/, "").replace(/\|$/, "");
  const cells: string[] = [];
  let current = "";
  let inCode = false;
  for (let i = 0; i < trimmed.length; i++) {
    const ch = trimmed[i];
    if (ch === "\\" && trimmed[i + 1] === "|") {
      current += "|";
      i++;
    } else if (ch === "`") {
      inCode = !inCode;
      current += ch;
    } else if (ch === "|" && !inCode) {
      cells.push(current.trim());
      current = "";
    } else {
      current += ch;
    }
  }
  cells.push(current.trim());
  return cells;
}

function isTableSeparator(line: string): boolean {
  const trimmed = line.trim();
  if (!trimmed.includes("|")) return false;
  const cells = parseTableRow(trimmed);
  return cells.length > 0 && cells.every(cell => /^:?-{3,}:?$/.test(cell));
}

function isBlockStarter(line: string, nextLine?: string): boolean {
  const trimmed = line.trim();
  if (!trimmed) return true;
  if (/^(?:#{1,6}\s+|`{3,}|~{3,}|>\s?|(?:[-*+]|\d+\.)\s+|(?:---|\*\*\*|___)+$)/.test(trimmed)) return true;
  return trimmed.includes("|") && nextLine !== undefined && isTableSeparator(nextLine);
}

interface ParsedBlock {
  block: MarkdownBlock;
  next: number;
}

function readFenceBlock(lines: string[], start: number): ParsedBlock | null {
  const fence = lines[start].trim().match(/^(`{3,}|~{3,})\s*([^\s`~]*)/);
  if (!fence) return null;
  const [, marker, lang] = fence;
  const closeRe = new RegExp(`^${marker[0]}{${marker.length},}\\s*$`);
  const codeLines: string[] = [];
  let index = start + 1;
  while (index < lines.length && !closeRe.test(lines[index].trim())) {
    codeLines.push(lines[index]);
    index++;
  }
  if (index < lines.length) index++;
  return { next: index, block: { type: "code", lang, code: codeLines.join("\n") } };
}

function readHeadingOrRule(line: string, next: number): ParsedBlock | null {
  const trimmed = line.trim();
  const heading = trimmed.match(/^(#{1,6})\s+(.+?)\s*#*$/);
  if (heading) {
    const level = Math.min(heading[1].length, 4) as 1 | 2 | 3 | 4;
    return { next, block: { type: "heading", level, tokens: parseInlineTokens(heading[2]) } };
  }
  if (/^(?:-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
    return { next, block: { type: "hr" } };
  }
  return null;
}

function readTableBlock(lines: string[], start: number): ParsedBlock | null {
  const trimmed = lines[start].trim();
  if (!trimmed.includes("|") || start + 1 >= lines.length || !isTableSeparator(lines[start + 1])) {
    return null;
  }
  const headers = parseTableRow(lines[start]).map(parseInlineTokens);
  let index = start + 2;
  const rows: MarkdownInlineToken[][][] = [];
  while (index < lines.length && lines[index].trim().includes("|")) {
    const cells = parseTableRow(lines[index]);
    rows.push(headers.map((_, ci) => parseInlineTokens(cells[ci] ?? "")));
    index++;
  }
  return { next: index, block: { type: "table", headers, rows } };
}

function readQuoteBlock(lines: string[], start: number): ParsedBlock | null {
  if (!/^>\s?/.test(lines[start].trim())) return null;
  const quoteLines: MarkdownInlineToken[][] = [];
  let index = start;
  while (index < lines.length && /^>\s?/.test(lines[index].trim())) {
    quoteLines.push(parseInlineTokens(lines[index].trim().replace(/^>\s?/, "")));
    index++;
  }
  return { next: index, block: { type: "quote", lines: quoteLines } };
}

function readListBlock(lines: string[], start: number): ParsedBlock | null {
  const match = lines[start].match(/^\s*(?:([-*+])|(\d+)\.)\s+(.*)$/);
  if (!match) return null;
  const ordered = Boolean(match[2]);
  const itemRe = ordered ? /^\s*\d+\.\s+(.*)$/ : /^\s*[-*+]\s+(.*)$/;
  const items: string[] = [];
  let index = start;
  while (index < lines.length) {
    const itemMatch = lines[index].match(itemRe);
    if (itemMatch) {
      items.push(itemMatch[1]);
      index++;
    } else if (items.length > 0 && /^\s{2,}\S/.test(lines[index]) && !isBlockStarter(lines[index], lines[index + 1])) {
      items[items.length - 1] += " " + lines[index].trim();
      index++;
    } else {
      break;
    }
  }
  return { next: index, block: { type: "list", ordered, items: items.map(parseInlineTokens) } };
}

function readParagraphBlock(lines: string[], start: number): ParsedBlock {
  const para: string[] = [lines[start].trim()];
  let index = start + 1;
  while (index < lines.length && !isBlockStarter(lines[index], lines[index + 1])) {
    para.push(lines[index].trim());
    index++;
  }
  return { next: index, block: { type: "paragraph", tokens: parseInlineTokens(para.join(" ")) } };
}

export function parseMarkdownBlocks(markdown: string): MarkdownBlock[] {
  const lines = stripFrontmatter(markdown).replace(/\r\n/g, "\n").split("\n");
  const blocks: MarkdownBlock[] = [];
  let index = 0;
  while (index < lines.length) {
    if (!lines[index].trim()) {
      index++;
      continue;
    }
    const parsed =
      readFenceBlock(lines, index)
      ?? readHeadingOrRule(lines[index], index + 1)
      ?? readTableBlock(lines, index)
      ?? readQuoteBlock(lines, index)
      ?? readListBlock(lines, index)
      ?? readParagraphBlock(lines, index);
    blocks.push(parsed.block);
    index = parsed.next;
  }
  return blocks;
}

function renderBlock(block: MarkdownBlock, key: number): ReactNode {
  switch (block.type) {
    case "code":
      return (
        <div key={key} className="developer-md-codeblock">
          {block.lang && <div className="developer-md-code-lang">{block.lang}</div>}
          <pre className="developer-md-pre"><code>{block.code}</code></pre>
        </div>
      );
    case "heading": {
      const Tag = (`h${block.level}`) as "h1" | "h2" | "h3" | "h4";
      return <Tag key={key} className={`developer-md-h${block.level}`}>{renderInlineTokens(block.tokens)}</Tag>;
    }
    case "hr":
      return <hr key={key} className="developer-md-hr" />;
    case "table":
      return (
        <div key={key} className="developer-md-table-wrap">
          <table className="tx-table developer-md-table">
            <thead>
              <tr>{block.headers.map((cell, ci) => <th key={ci}>{renderInlineTokens(cell)}</th>)}</tr>
            </thead>
            <tbody>
              {block.rows.map((row, ri) => (
                <tr key={ri}>
                  {row.map((cell, ci) => <td key={ci}>{renderInlineTokens(cell)}</td>)}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      );
    case "quote":
      return (
        <blockquote key={key} className="developer-md-quote">
          {block.lines.map((line, qi) => (
            <Fragment key={qi}>{qi > 0 && <br />}{renderInlineTokens(line)}</Fragment>
          ))}
        </blockquote>
      );
    case "list": {
      const ListTag = block.ordered ? "ol" : "ul";
      return (
        <ListTag key={key} className="developer-md-list">
          {block.items.map((item, ii) => <li key={ii}>{renderInlineTokens(item)}</li>)}
        </ListTag>
      );
    }
    case "paragraph":
      return <p key={key} className="developer-md-p">{renderInlineTokens(block.tokens)}</p>;
  }
}

export function DocMarkdown({ markdown }: { markdown: string }) {
  return <div className="developer-md">{parseMarkdownBlocks(markdown).map(renderBlock)}</div>;
}

export function ReferenceDocReader({
  doc,
  showTitle = false,
  error = null,
  busy = false,
  onBack,
  onOpenInEditor,
}: {
  doc: LoadedReferenceDoc;
  showTitle?: boolean;
  error?: string | null;
  busy?: boolean;
  onBack(): void;
  onOpenInEditor(source: DocumentSource): void;
}) {
  return (
    <div className="developer-doc-reader">
      <div className="developer-doc-reader-bar">
        <TxButton size="sm" variant="quiet" onClick={onBack}>
          <TxIcon name="arrow-left" />
          <span>{t("Back")}</span>
        </TxButton>
        {showTitle && <span className="developer-doc-reader-title" title={doc.title}>{doc.title}</span>}
        {doc.source && (
          <TxButton size="sm" variant="quiet" disabled={busy} onClick={() => onOpenInEditor(doc.source!)}>
            {t("Open in editor")}
          </TxButton>
        )}
      </div>
      {error && <TxAlert title={t("Reference could not be opened")}>{error}</TxAlert>}
      {doc.language === "markdown" ? (
        <DocMarkdown markdown={doc.content} />
      ) : (
        <div className="developer-md-codeblock">
          <div className="developer-md-code-lang">{doc.language}</div>
          <pre className="developer-md-pre"><code>{doc.content}</code></pre>
        </div>
      )}
    </div>
  );
}
