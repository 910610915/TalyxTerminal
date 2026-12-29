import { translator, type Platform } from "@talyx/sdk";
import type { ModuleEntry } from "./communityData";
import { matches } from "./communityParts";
import type { ResolvedPreview } from "./modulePreview";
import type { Command, OpenWorkspace, WorkspaceToastNotice } from "./workspaceWindows";

export type CommunityCategory = Platform.CommunityCategory;
export type CommunityCatalogItem = Platform.CommunityCatalogItem;
export type CommunityCatalogOutput = Platform.CommunityCatalogOutput;
export type CommunityDetailOutput = Platform.CommunityDetailOutput;
export type CommunityConflict = Platform.CommunityConflict;
export type CommunityImportOutput = Platform.CommunityImportOutput;
export type DomainCode = CommunityCatalogItem["domains"][number];

export type DiscoverGuideSection = "3m" | "submit" | "forum";
export type DiscoverSection = "all" | DiscoverGuideSection | (string & {});
export type DiscoverSourceFilter = "all" | "official" | "community";
export type DiscoverDomainFilter = "all" | DomainCode;
export type DiscoverSort = "featured" | "updated" | "name";
export type DiscoverView = "grid" | "list";

export const GUIDE_SECTIONS: readonly DiscoverGuideSection[] = ["3m", "submit", "forum"];

export const DOMAIN_FILTER_OPTIONS: readonly DiscoverDomainFilter[] = [
  "all",
  "universal",
  "us",
  "cn",
  "hktw",
  "crypto",
  "fx",
];

/** Fixed official community URLs. */
export const COMMUNITY_REPO_URL = "https://github.com/TalyxTerminal/tt-community";
export const COMMUNITY_3M_LEAD_URL = "https://github.com/TalyxTerminal/tt-community/issues/new?template=third-party-module.yml";
export const COMMUNITY_DEV_GUIDE_URL = "https://github.com/TalyxTerminal/TalyxTerminal/blob/main/docs/developer-guide.md";
export const COMMUNITY_DISCORD_URL = "https://discord.gg/7GZ87RJ8CU";
export const COMMUNITY_ISSUES_URL = "https://github.com/TalyxTerminal/TalyxTerminal/issues";

export function isGuideSection(section: string): section is DiscoverGuideSection {
  return section === "3m" || section === "submit" || section === "forum";
}

export function pickLocaleText(
  item: Pick<CommunityCatalogItem, "id" | "defaultLocale" | "locales">,
  locale: string,
): { title: string; summary: string } {
  const map = item.locales;
  if (map) {
    if (locale && map[locale]) return map[locale];
    if (locale && locale.includes("-")) {
      const prefix = locale.split("-", 1)[0];
      const prefixMatch = Object.entries(map).find(([key]) => key === prefix || key.startsWith(`${prefix}-`));
      if (prefixMatch) return prefixMatch[1];
    }
    if (item.defaultLocale && map[item.defaultLocale]) return map[item.defaultLocale];
    if (map.en) return map.en;
    const first = Object.values(map)[0];
    if (first) return first;
  }
  return { title: item.id, summary: "" };
}

export function translateCategoryField(category: CommunityCategory, text: string): string {
  return translator(category.module)(text);
}

export function categoryOfItem(
  item: Pick<CommunityCatalogItem, "module" | "category">,
  categories: readonly CommunityCategory[],
): CommunityCategory | null {
  return (
    categories.find(cat => cat.category === item.category && cat.module === item.module)
    ?? categories.find(cat => cat.category === item.category)
    ?? null
  );
}

/** Matching rule: "universal" matches universal items only; a concrete domain matches items targeting that domain OR universal. */
export function matchesDomainFilter(
  domains: readonly DomainCode[],
  filter: DiscoverDomainFilter,
): boolean {
  if (filter === "all") return true;
  if (filter === "universal") return domains.includes("universal");
  return domains.includes(filter) || domains.includes("universal");
}

export function formatDomainsLabel(
  domains: readonly DomainCode[],
  labelOf: (code: DomainCode) => string,
): string {
  return domains.map(labelOf).join(" · ");
}

export interface RailCategoryEntry {
  category: CommunityCategory;
  count: number | undefined;
}

/** Left rail categories:
 * - In `offline_empty`, show all registered categories with NO count (never fake counts).
 * - In `online` / `cached`, hide categories with 0 items. */
export function visibleRailCategories(
  categories: readonly CommunityCategory[],
  items: readonly CommunityCatalogItem[],
  status: CommunityCatalogOutput["status"],
): RailCategoryEntry[] {
  if (status === "offline_empty") {
    return categories.map(category => ({ category, count: undefined }));
  }
  const counts = new Map<string, number>();
  for (const item of items) {
    const key = `${item.module}\0${item.category}`;
    counts.set(key, (counts.get(key) ?? 0) + 1);
  }
  return categories
    .map(category => ({
      category,
      count: counts.get(`${category.module}\0${category.category}`) ?? 0,
    }))
    .filter(entry => entry.count > 0);
}

export function filterAndSortDiscoverItems(
  items: readonly CommunityCatalogItem[],
  options: {
    section: DiscoverSection;
    query: string;
    sourceFilter: DiscoverSourceFilter;
    domainFilter: DiscoverDomainFilter;
    tagFilter: string | null;
    authorFilter: string | null;
    sort: DiscoverSort;
    locale: string;
  },
): CommunityCatalogItem[] {
  const { section, query, sourceFilter, domainFilter, tagFilter, authorFilter, sort, locale } = options;
  if (isGuideSection(section)) return [];

  const tagNeedle = tagFilter ? tagFilter.trim().toLowerCase() : null;
  const authorNeedle = authorFilter ? authorFilter.trim().toLowerCase() : null;

  const filtered = items.filter(item => {
    if (section !== "all" && item.category !== section) return false;
    if (sourceFilter === "official" && !item.official) return false;
    if (sourceFilter === "community" && item.official) return false;
    if (!matchesDomainFilter(item.domains, domainFilter)) return false;
    if (tagNeedle && !item.tags.some(tag => tag.toLowerCase() === tagNeedle)) return false;
    if (authorNeedle) {
      const nameMatch = item.author.name.toLowerCase() === authorNeedle;
      const ghMatch = item.author.github.toLowerCase() === authorNeedle;
      if (!nameMatch && !ghMatch) return false;
    }
    if (query.trim()) {
      const loc = pickLocaleText(item, locale);
      if (!matches(query, loc.title, loc.summary, item.author.name, item.author.github, item.id, ...item.tags)) {
        return false;
      }
    }
    return true;
  });

  const titleCache = new Map<string, string>();
  const titleOf = (item: CommunityCatalogItem) => {
    let cached = titleCache.get(item.id);
    if (cached === undefined) {
      cached = pickLocaleText(item, locale).title;
      titleCache.set(item.id, cached);
    }
    return cached;
  };

  return [...filtered].sort((a, b) => {
    if (sort === "name") {
      return titleOf(a).localeCompare(titleOf(b));
    }
    if (sort === "updated") {
      return b.updatedAt.localeCompare(a.updatedAt) || titleOf(a).localeCompare(titleOf(b));
    }
    const fa = typeof a.featured === "number" ? a.featured : Number.POSITIVE_INFINITY;
    const fb = typeof b.featured === "number" ? b.featured : Number.POSITIVE_INFINITY;
    if (fa !== fb) return fa - fb;
    return b.updatedAt.localeCompare(a.updatedAt) || titleOf(a).localeCompare(titleOf(b));
  });
}

/** First 3 featured items with images for the All front-page stage (below-stage grid still keeps all items). */
export function selectFeaturedStageItems(
  items: readonly CommunityCatalogItem[],
  categories: readonly CommunityCategory[],
): CommunityCatalogItem[] {
  return items
    .filter(item => {
      if (typeof item.featured !== "number") return false;
      const cat = categoryOfItem(item, categories);
      if (cat && !cat.hasImage) return false;
      return Boolean(item.previewUrl || item.previewLightUrl);
    })
    .sort((a, b) => (a.featured! - b.featured!) || b.updatedAt.localeCompare(a.updatedAt))
    .slice(0, 3);
}

/** Resolve dark/light preview image URLs; dark-only covers get subtle framing on light mode (never inverted). */
export function resolveDiscoverPreview(
  item: Pick<CommunityCatalogItem, "previewUrl" | "previewLightUrl">,
  light: boolean,
): ResolvedPreview {
  const darkUrl = item.previewUrl || null;
  const lightUrl = item.previewLightUrl || null;
  if (light && lightUrl) return { src: lightUrl, darkOnly: false };
  if (darkUrl) return { src: darkUrl, darkOnly: !lightUrl };
  if (lightUrl) return { src: lightUrl, darkOnly: false };
  return { src: null, darkOnly: false };
}

export type TargetModuleAvailability =
  | { ready: true; kind: "ready"; module: ModuleEntry }
  | { ready: false; kind: "missing"; module: null }
  | { ready: false; kind: "disabled" | "failed" | "starting"; module: ModuleEntry };

export function checkTargetModuleAvailability(
  moduleId: string,
  modules: readonly ModuleEntry[],
): TargetModuleAvailability {
  const found = modules.find(entry => entry.id === moduleId) ?? null;
  if (!found) return { ready: false, kind: "missing", module: null };
  if (!found.enabled || found.state === "disabled") return { ready: false, kind: "disabled", module: found };
  if (found.state === "failed") return { ready: false, kind: "failed", module: found };
  if (found.state === "starting") return { ready: false, kind: "starting", module: found };
  return { ready: true, kind: "ready", module: found };
}

/* ── Safe Markdown Subset Parser ───────────────────────────────────────────
   Supports only headings (#..####), paragraphs, unordered/ordered lists, fenced code blocks,
   GFM pipe tables, inline code, emphasis, and strictly `https://` links.
   Never renders raw HTML, dangerous URL schemes, or remote <img> tags. */

export type SafeInlineNode =
  | { kind: "text"; text: string }
  | { kind: "code"; text: string }
  | { kind: "strong"; text: string }
  | { kind: "em"; text: string }
  | { kind: "link"; text: string; href: string };

export type SafeMarkdownBlock =
  | { kind: "heading"; level: 1 | 2 | 3 | 4; inlines: SafeInlineNode[] }
  | { kind: "paragraph"; inlines: SafeInlineNode[] }
  | { kind: "ul"; items: SafeInlineNode[][] }
  | { kind: "ol"; items: SafeInlineNode[][] }
  | { kind: "table"; headers: SafeInlineNode[][]; rows: SafeInlineNode[][][] }
  | { kind: "code"; lang: string; text: string };

/** Allows strictly https:// URLs (rejects http:, javascript:, data:, vbscript:, relative paths, etc.). */
export function sanitizeExternalHref(raw: string): string | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "https:") return null;
    return parsed.href;
  } catch {
    return null;
  }
}

export function parseSafeInlines(text: string): SafeInlineNode[] {
  const out: SafeInlineNode[] = [];
  let cursor = 0;
  const pushText = (chunk: string) => {
    if (!chunk) return;
    const prev = out[out.length - 1];
    if (prev && prev.kind === "text") prev.text += chunk;
    else out.push({ kind: "text", text: chunk });
  };

  while (cursor < text.length) {
    // 1. Inline code: `...`
    if (text[cursor] === "`") {
      const end = text.indexOf("`", cursor + 1);
      if (end > cursor + 1) {
        out.push({ kind: "code", text: text.slice(cursor + 1, end) });
        cursor = end + 1;
        continue;
      }
    }

    // 2. Markdown image syntax ![alt](url): NEVER render <img>; drop image URL and keep alt text only if plain.
    if (text[cursor] === "!" && text[cursor + 1] === "[") {
      const closeBracket = text.indexOf("]", cursor + 2);
      if (closeBracket > cursor + 1 && text[closeBracket + 1] === "(") {
        const closeParen = text.indexOf(")", closeBracket + 2);
        if (closeParen > closeBracket + 1) {
          const alt = text.slice(cursor + 2, closeBracket).trim();
          if (alt) pushText(alt);
          cursor = closeParen + 1;
          continue;
        }
      }
    }

    // 3. Markdown link [label](url): strictly https:// only; non-https renders as plain text.
    if (text[cursor] === "[") {
      const closeBracket = text.indexOf("]", cursor + 1);
      if (closeBracket > cursor + 1 && text[closeBracket + 1] === "(") {
        const closeParen = text.indexOf(")", closeBracket + 2);
        if (closeParen > closeBracket + 1) {
          const label = text.slice(cursor + 1, closeBracket);
          const rawUrl = text.slice(closeBracket + 2, closeParen);
          const safeHref = sanitizeExternalHref(rawUrl);
          if (safeHref) {
            out.push({ kind: "link", text: label, href: safeHref });
          } else {
            pushText(label);
          }
          cursor = closeParen + 1;
          continue;
        }
      }
    }

    // 4. Bare https:// URL
    if (text.startsWith("https://", cursor)) {
      const match = /^https:\/\/[^\s<>()[\]"'`]+/.exec(text.slice(cursor));
      if (match) {
        const raw = match[0].replace(/[.,;:!?]+$/, "");
        const safeHref = sanitizeExternalHref(raw);
        if (safeHref) {
          out.push({ kind: "link", text: raw, href: safeHref });
          cursor += raw.length;
          continue;
        }
      }
    }

    // 5. Bold **...**
    if (text.startsWith("**", cursor)) {
      const end = text.indexOf("**", cursor + 2);
      if (end > cursor + 2) {
        out.push({ kind: "strong", text: text.slice(cursor + 2, end) });
        cursor = end + 2;
        continue;
      }
    }

    // 6. Italic *...* (avoid matching lone asterisks or spaces)
    if (text[cursor] === "*" && text[cursor + 1] && text[cursor + 1] !== " " && text[cursor + 1] !== "*") {
      const end = text.indexOf("*", cursor + 1);
      if (end > cursor + 1 && text[end - 1] !== " ") {
        out.push({ kind: "em", text: text.slice(cursor + 1, end) });
        cursor = end + 1;
        continue;
      }
    }

    pushText(text[cursor]);
    cursor += 1;
  }

  return out;
}

function splitTableCells(line: string): string[] | null {
  const trimmed = line.trim();
  if (!trimmed.includes("|")) return null;
  let body = trimmed;
  if (body.startsWith("|")) body = body.slice(1);
  if (body.endsWith("|") && !body.endsWith("\\|")) body = body.slice(0, -1);
  const cells: string[] = [];
  let cur = "";
  let inCode = false;
  for (let idx = 0; idx < body.length; idx += 1) {
    const ch = body[idx];
    if (ch === "\\" && !inCode && body[idx + 1] === "|") {
      cur += "|";
      idx += 1;
      continue;
    }
    if (ch === "`") {
      inCode = !inCode;
      cur += ch;
      continue;
    }
    if (ch === "|" && !inCode) {
      cells.push(cur.trim());
      cur = "";
      continue;
    }
    cur += ch;
  }
  cells.push(cur.trim());
  return cells.length >= 2 ? cells : null;
}

function isTableSeparatorRow(line: string, expectedCols: number): boolean {
  const cells = splitTableCells(line);
  if (!cells || cells.length !== expectedCols) return false;
  return cells.every(cell => /^:?-{3,}:?$/.test(cell));
}

export function parseSafeMarkdown(markdown: string): SafeMarkdownBlock[] {
  const lines = markdown.replace(/\r\n?/g, "\n").split("\n");
  const blocks: SafeMarkdownBlock[] = [];
  let i = 0;

  while (i < lines.length) {
    const raw = lines[i];
    const trimmed = raw.trim();

    if (!trimmed) {
      i += 1;
      continue;
    }

    // Fenced code block
    const fence = /^```([A-Za-z0-9_-]*)\s*$/.exec(trimmed);
    if (fence) {
      const lang = fence[1] ?? "";
      const codeLines: string[] = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith("```")) {
        codeLines.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1; // skip closing fence
      blocks.push({ kind: "code", lang, text: codeLines.join("\n") });
      continue;
    }

    // Heading (# .. ####)
    const heading = /^(#{1,4})\s+(.+)$/.exec(trimmed);
    if (heading) {
      const level = heading[1].length as 1 | 2 | 3 | 4;
      blocks.push({ kind: "heading", level, inlines: parseSafeInlines(heading[2].trim()) });
      i += 1;
      continue;
    }

    // Unordered list
    if (/^[-*+]\s+/.test(trimmed)) {
      const items: SafeInlineNode[][] = [];
      while (i < lines.length && /^[-*+]\s+/.test(lines[i].trim())) {
        items.push(parseSafeInlines(lines[i].trim().replace(/^[-*+]\s+/, "")));
        i += 1;
      }
      blocks.push({ kind: "ul", items });
      continue;
    }

    // Ordered list
    if (/^\d+\.\s+/.test(trimmed)) {
      const items: SafeInlineNode[][] = [];
      while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
        items.push(parseSafeInlines(lines[i].trim().replace(/^\d+\.\s+/, "")));
        i += 1;
      }
      blocks.push({ kind: "ol", items });
      continue;
    }

    // GFM pipe table (header row + separator row + 0+ body rows)
    const headerCells = splitTableCells(trimmed);
    if (headerCells && i + 1 < lines.length && isTableSeparatorRow(lines[i + 1], headerCells.length)) {
      const colCount = headerCells.length;
      const headers = headerCells.map(parseSafeInlines);
      const rows: SafeInlineNode[][][] = [];
      i += 2;
      while (i < lines.length && lines[i].trim() !== "") {
        const rowCells = splitTableCells(lines[i]);
        if (!rowCells) break;
        const normalized = Array.from({ length: colCount }, (_, colIdx) => parseSafeInlines(rowCells[colIdx] ?? ""));
        rows.push(normalized);
        i += 1;
      }
      blocks.push({ kind: "table", headers, rows });
      continue;
    }

    // Paragraph (collect consecutive non-special lines)
    const paraLines: string[] = [];
    while (
      i < lines.length
      && lines[i].trim() !== ""
      && !lines[i].trim().startsWith("```")
      && !/^#{1,4}\s+/.test(lines[i].trim())
      && !/^[-*+]\s+/.test(lines[i].trim())
      && !/^\d+\.\s+/.test(lines[i].trim())
      && !(splitTableCells(lines[i]) && i + 1 < lines.length && isTableSeparatorRow(lines[i + 1], splitTableCells(lines[i])!.length))
    ) {
      paraLines.push(lines[i].trim());
      i += 1;
    }
    if (paraLines.length > 0) {
      blocks.push({ kind: "paragraph", inlines: parseSafeInlines(paraLines.join(" ")) });
    }
  }

  return blocks;
}

/* ── Safe Code Line Tokenizer (React-node based, zero HTML injection) ─────── */

export type CodeTokenKind = "plain" | "kw" | "str" | "cm" | "num";
export interface CodeToken { kind: CodeTokenKind; text: string }

const CODE_KEYWORDS = new Set([
  "def", "class", "return", "if", "elif", "else", "for", "in", "import", "from", "as",
  "with", "try", "except", "and", "or", "not", "None", "True", "False", "lambda", "pass",
  "break", "continue", "yield", "raise", "while", "async", "await",
]);

export function tokenizeCodeLine(line: string): CodeToken[] {
  const tokens: CodeToken[] = [];
  const push = (kind: CodeTokenKind, text: string) => {
    if (!text) return;
    const prev = tokens[tokens.length - 1];
    if (prev && prev.kind === kind) prev.text += text;
    else tokens.push({ kind, text });
  };

  let i = 0;
  while (i < line.length) {
    const ch = line[i];

    // Python / YAML comment
    if (ch === "#") {
      push("cm", line.slice(i));
      break;
    }

    // String literal
    if (ch === "\"" || ch === "'") {
      let j = i + 1;
      while (j < line.length) {
        if (line[j] === "\\" && j + 1 < line.length) {
          j += 2;
          continue;
        }
        if (line[j] === ch) {
          j += 1;
          break;
        }
        j += 1;
      }
      push("str", line.slice(i, j));
      i = j;
      continue;
    }

    // Number literal
    if (/[0-9]/.test(ch) && (i === 0 || !/[A-Za-z0-9_]/.test(line[i - 1]))) {
      let j = i;
      while (j < line.length && /[0-9._]/.test(line[j])) j += 1;
      push("num", line.slice(i, j));
      i = j;
      continue;
    }

    // Identifier / keyword
    if (/[A-Za-z_]/.test(ch)) {
      let j = i;
      while (j < line.length && /[A-Za-z0-9_]/.test(line[j])) j += 1;
      const word = line.slice(i, j);
      push(CODE_KEYWORDS.has(word) ? "kw" : "plain", word);
      i = j;
      continue;
    }

    push("plain", ch);
    i += 1;
  }

  return tokens;
}

/* ── Cross-Workspace Discover Import Orchestration ───────────────────────── */

export type WorkspaceChoice =
  | { kind: "new" }
  | { kind: "open"; workspaceId: string; name: string }
  | { kind: "saved"; snapshotId: string; name: string };

export interface ImportOrchestrationDeps {
  checkConflict: (itemId: string) => Promise<Platform.CommunityCheckConflictOutput>;
  importItem: (input: Platform.CommunityImportInput) => Promise<Platform.CommunityImportOutput>;
  runWindowCommand: (command: Command) => Promise<OpenWorkspace[]>;
  makeWorkspaceId?: () => string;
  untitledName: string;
  formatError: (reason: unknown) => string;
}

export type ImportOrchestrationOutcome =
  | { kind: "conflict"; conflict: CommunityConflict; choice: WorkspaceChoice | null; openInWorkspace: boolean }
  | { kind: "imported"; result: CommunityImportOutput; workspaceId: string | null; navigatedToWorkspace: boolean }
  | { kind: "failed"; message: string; shownInTargetWorkspace: boolean };

function toFrameToast(notice: Platform.CommunityNotice): WorkspaceToastNotice {
  return {
    message: notice.message,
    tone: "info",
    actionLabel: notice.actionLabel ?? null,
    actionTarget: notice.actionTarget ?? null,
  };
}

/** Execute Community Discover import timing for global and workspace scopes without hardcoded module names. */
export async function orchestrateDiscoverImport(params: {
  item: CommunityCatalogItem;
  category: CommunityCategory;
  choice: WorkspaceChoice | null;
  openInWorkspace: boolean;
  conflictResolution?: "ask" | "overwrite" | "copy";
  skipConflictPrecheck?: boolean;
  deps: ImportOrchestrationDeps;
}): Promise<ImportOrchestrationOutcome> {
  const {
    item,
    category,
    choice,
    openInWorkspace,
    conflictResolution = "ask",
    skipConflictPrecheck = false,
    deps,
  } = params;

  // Step 1: While still on Community page, run declared conflict precheck (zero workspace side effects).
  if (!skipConflictPrecheck && conflictResolution === "ask" && category.checkConflictAction) {
    try {
      const check = await deps.checkConflict(item.id);
      if (check.hasConflict) {
        return {
          kind: "conflict",
          conflict: {
            existingName: check.existingName || item.id,
            hasUnsavedEdits: Boolean(check.hasUnsavedEdits),
            message: check.message || "",
          },
          choice,
          openInWorkspace,
        };
      }
    } catch (reason) {
      return { kind: "failed", message: deps.formatError(reason), shownInTargetWorkspace: false };
    }
  }

  const openChosenWorkspace = async (picked: WorkspaceChoice): Promise<{ workspaceId: string; switched: boolean }> => {
    if (picked.kind === "open") {
      return { workspaceId: picked.workspaceId, switched: false };
    }
    if (picked.kind === "new") {
      const workspaceId = (deps.makeWorkspaceId ?? (() => crypto.randomUUID()))();
      await deps.runWindowCommand({
        kind: "open",
        snapshotId: null,
        name: deps.untitledName,
        presentation: {
          workspaceId,
          snapshotId: null,
          snapshotRevision: null,
          name: deps.untitledName,
          panels: [],
          activePanelId: null,
          dockLayout: null,
          changes: 0,
          savedChanges: 0,
        },
      });
      return { workspaceId, switched: true };
    }
    const opened = await deps.runWindowCommand({
      kind: "open",
      snapshotId: picked.snapshotId,
      name: picked.name,
      presentation: null,
    });
    const matched = opened.find(entry => entry.snapshotId === picked.snapshotId);
    if (!matched) {
      throw new Error(picked.name);
    }
    return { workspaceId: matched.workspaceId, switched: true };
  };

  // Step 2: Global scope (write global catalog FIRST; only open/focus workspace after write succeeds).
  if (category.scope === "global") {
    let result: CommunityImportOutput;
    try {
      result = await deps.importItem({
        itemId: item.id,
        conflictResolution,
        openInWorkspace,
      });
    } catch (reason) {
      return { kind: "failed", message: deps.formatError(reason), shownInTargetWorkspace: false };
    }

    if (result.status === "conflict" && result.conflict) {
      return { kind: "conflict", conflict: result.conflict, choice, openInWorkspace };
    }

    if (!openInWorkspace || !choice) {
      return { kind: "imported", result, workspaceId: null, navigatedToWorkspace: false };
    }

    let workspaceId: string | null = null;
    let switched = false;
    try {
      const opened = await openChosenWorkspace(choice);
      workspaceId = opened.workspaceId;
      switched = opened.switched;
      const notice = result.notice ? toFrameToast(result.notice) : null;
      if (result.openTarget) {
        switched = true;
        await deps.runWindowCommand({
          kind: "open-target",
          workspaceId,
          target: result.openTarget,
          ...(notice ? { notice } : {}),
        });
      } else if (notice) {
        switched = true;
        await deps.runWindowCommand({ kind: "show-toast", workspaceId, toast: notice });
      }
      return { kind: "imported", result, workspaceId, navigatedToWorkspace: switched };
    } catch (reason) {
      const message = deps.formatError(reason);
      if (switched && workspaceId) {
        try {
          await deps.runWindowCommand({
            kind: "show-toast",
            workspaceId,
            toast: { message, tone: "failed" },
          });
          return { kind: "failed", message, shownInTargetWorkspace: true };
        } catch {
          return { kind: "failed", message, shownInTargetWorkspace: false };
        }
      }
      return { kind: "failed", message, shownInTargetWorkspace: false };
    }
  }

  // Step 3: Workspace scope (ensure target workspace is open -> call community.import -> open-target / show-toast).
  if (!choice) {
    return { kind: "failed", message: "", shownInTargetWorkspace: false };
  }

  let workspaceId: string | null = null;
  let switched = false;
  try {
    const opened = await openChosenWorkspace(choice);
    workspaceId = opened.workspaceId;
    switched = opened.switched;
  } catch (reason) {
    return { kind: "failed", message: deps.formatError(reason), shownInTargetWorkspace: false };
  }

  try {
    const result = await deps.importItem({
      itemId: item.id,
      workspaceId,
      conflictResolution,
      openInWorkspace: true,
    });
    if (result.status === "conflict" && result.conflict) {
      return { kind: "conflict", conflict: result.conflict, choice, openInWorkspace: true };
    }
    const notice = result.notice ? toFrameToast(result.notice) : null;
    if (result.openTarget) {
      switched = true;
      await deps.runWindowCommand({
        kind: "open-target",
        workspaceId,
        target: result.openTarget,
        ...(notice ? { notice } : {}),
      });
    } else if (notice) {
      switched = true;
      await deps.runWindowCommand({ kind: "show-toast", workspaceId, toast: notice });
    }
    return { kind: "imported", result, workspaceId, navigatedToWorkspace: switched };
  } catch (reason) {
    const message = deps.formatError(reason);
    if (switched && workspaceId) {
      try {
        await deps.runWindowCommand({
          kind: "show-toast",
          workspaceId,
          toast: { message, tone: "failed" },
        });
        return { kind: "failed", message, shownInTargetWorkspace: true };
      } catch {
        return { kind: "failed", message, shownInTargetWorkspace: false };
      }
    }
    return { kind: "failed", message, shownInTargetWorkspace: false };
  }
}
