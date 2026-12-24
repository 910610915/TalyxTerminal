import { Platform, translator, type ModuleContext } from "@talyx/sdk";
import { createClient } from "../../public/ts/types";
import type { DocumentSource } from "../documents/service";

export interface HelpSupport {
  moduleId: string;
  name: string;
  documentation: { name: string; source: DocumentSource }[];
}

export type ReferenceDocItem =
  | {
      key: string;
      title: string;
      kind: "source";
      moduleId: string;
      source: DocumentSource;
    }
  | {
      key: string;
      title: string;
      kind: "guide";
      moduleId: string;
      topic?: string;
    };

export interface ReferenceDocGroup {
  key: string;
  moduleId: string;
  title: string;
  items: ReferenceDocItem[];
}

export interface LoadedReferenceDoc {
  title: string;
  content: string;
  language: string;
  source?: DocumentSource;
}

type TranslateFn = (moduleId: string, text: string) => string;

interface GroupBuilder {
  groups: ReferenceDocGroup[];
  moduleGroups: Map<string, ReferenceDocGroup>;
  seenTitles: Map<string, Set<string>>;
  seenTopics: Map<string, Set<string>>;
}

function normalizeKey(text: string): string {
  return text.trim().toLowerCase().replace(/[^a-z0-9\u4e00-\u9fff]+/g, "");
}

function sourceKeyTokens(source: DocumentSource): string[] {
  if (source.kind === "contribution") {
    const raw = source.sourceKey;
    const base = raw.split("/").pop()?.replace(/\.[^.]+$/, "") ?? raw;
    return [normalizeKey(raw), normalizeKey(base)];
  }
  const base = source.uri.split("/").pop()?.replace(/\.[^.]+$/, "") ?? source.uri;
  return [normalizeKey(base)];
}

function markSeen(state: GroupBuilder, groupKey: string, title: string, extraTokens: string[] = []): void {
  const titles = state.seenTitles.get(groupKey) ?? new Set<string>();
  state.seenTitles.set(groupKey, titles);
  const normTitle = normalizeKey(title);
  if (normTitle) titles.add(normTitle);
  const topics = state.seenTopics.get(groupKey) ?? new Set<string>();
  state.seenTopics.set(groupKey, topics);
  for (const token of extraTokens) {
    if (token) topics.add(token);
  }
}

function ensureModuleGroup(state: GroupBuilder, moduleId: string, fallbackTitle: string): ReferenceDocGroup {
  const existing = state.moduleGroups.get(moduleId);
  if (existing) return existing;
  const created: ReferenceDocGroup = { key: `mod:${moduleId}`, moduleId, title: fallbackTitle, items: [] };
  state.moduleGroups.set(moduleId, created);
  state.groups.push(created);
  return created;
}

function appendSupportGroups(state: GroupBuilder, supports: readonly HelpSupport[], translate: TranslateFn): void {
  for (const support of supports) {
    if (!support.documentation.length) continue;
    const isSdk = support.moduleId === "developer" && support.name === "TALYX SDK";
    const group = isSdk
      ? (() => {
          const sdk: ReferenceDocGroup = { key: "sdk", moduleId: support.moduleId, title: translate(support.moduleId, support.name), items: [] };
          state.groups.push(sdk);
          return sdk;
        })()
      : ensureModuleGroup(state, support.moduleId, translate(support.moduleId, support.name));

    for (const doc of support.documentation) {
      const title = translate(support.moduleId, doc.name);
      if (state.seenTitles.get(group.key)?.has(normalizeKey(title))) continue;
      group.items.push({
        key: `source:${support.moduleId}:${JSON.stringify(doc.source)}`,
        title,
        kind: "source",
        moduleId: support.moduleId,
        source: doc.source,
      });
      markSeen(state, group.key, title, [normalizeKey(doc.name), ...sourceKeyTokens(doc.source)]);
    }
  }
}

function appendAiModuleDocs(
  state: GroupBuilder,
  aiMod: Platform.CatalogModule,
  groupTitle: string,
  translate: TranslateFn,
): void {
  const hadSupportDocs = (state.moduleGroups.get(aiMod.module)?.items.length ?? 0) > 0;
  const group = ensureModuleGroup(state, aiMod.module, groupTitle);
  const titles = state.seenTitles.get(group.key);
  const topics = state.seenTopics.get(group.key);

  if (aiMod.guide && !hadSupportDocs) {
    const guideTitle = translate(aiMod.module, aiMod.guide.name || "") || `${groupTitle} · ${translate("developer", "Guide")}`;
    if (!titles?.has(normalizeKey(guideTitle)) && !topics?.has("guide")) {
      group.items.push({ key: `guide:${aiMod.module}`, title: guideTitle, kind: "guide", moduleId: aiMod.module });
      markSeen(state, group.key, guideTitle, ["guide"]);
    }
  }

  for (const doc of aiMod.docs ?? []) {
    const rawTitle = doc.title?.trim() || doc.topic;
    const title = translate(aiMod.module, rawTitle);
    const normTitle = normalizeKey(title);
    const normRaw = normalizeKey(rawTitle);
    const normTopic = normalizeKey(doc.topic);
    const currentTitles = state.seenTitles.get(group.key);
    const currentTopics = state.seenTopics.get(group.key);
    if (
      (normTitle && currentTitles?.has(normTitle))
      || (normRaw && currentTopics?.has(normRaw))
      || (normTopic && currentTopics?.has(normTopic))
    ) {
      continue;
    }
    group.items.push({
      key: `guide:${aiMod.module}:${doc.topic}`,
      title,
      kind: "guide",
      moduleId: aiMod.module,
      topic: doc.topic,
    });
    markSeen(state, group.key, title, [normRaw, normTopic]);
  }
}

/**
 * Generically collects all declared documentation across enabled modules without hardcoding
 * module names: combines Developer `/help` (`TALYX SDK` + `development_support.documentation`)
 * with enabled modules' declared `ai.guide` / `ai.docs` entries from `platform.ai.catalog`,
 * deduplicating overlapping entries cleanly.
 */
export function buildReferenceDocGroups(
  supports: readonly HelpSupport[],
  definitions: readonly Pick<Platform.ModuleDefinition, "id" | "name" | "enabled">[],
  aiModules: readonly Platform.CatalogModule[],
  translate: TranslateFn = (modId, text) => translator(modId)(text),
): ReferenceDocGroup[] {
  const state: GroupBuilder = {
    groups: [],
    moduleGroups: new Map(),
    seenTitles: new Map(),
    seenTopics: new Map(),
  };

  appendSupportGroups(state, supports, translate);

  const enabledMap = new Map(definitions.filter(def => def.enabled).map(def => [def.id, def]));
  const filterByEnabled = definitions.length > 0;
  for (const aiMod of aiModules) {
    if (filterByEnabled && !enabledMap.has(aiMod.module)) continue;
    if (!aiMod.guide && !(aiMod.docs?.length)) continue;
    const def = enabledMap.get(aiMod.module);
    const groupTitle = def ? translate(def.id, def.name) : translate(aiMod.module, aiMod.name || aiMod.module);
    appendAiModuleDocs(state, aiMod, groupTitle, translate);
  }

  return state.groups.filter(group => group.items.length > 0);
}

/** Reads an AI guide or topic document completely via `platform.ai.guide`. */
export async function loadModuleGuide(
  ctx: ModuleContext,
  moduleId: string,
  title: string,
  topic?: string,
): Promise<LoadedReferenceDoc> {
  const plat = Platform.createClient(ctx);
  let cursor = 0;
  const chunks: string[] = [];
  for (let i = 0; i < 16; i++) {
    const page = await plat["ai.guide"]({ module: moduleId, ...(topic ? { topic } : {}), cursor });
    chunks.push(page.text);
    if (page.nextCursor == null) break;
    cursor = page.nextCursor;
  }
  return { title, content: chunks.join(""), language: "markdown" };
}

/** Reads a `DocumentSource` completely via `developer.documents.read_source` for in-sheet viewing. */
export async function loadDocumentSource(
  ctx: ModuleContext,
  source: DocumentSource,
  title: string,
): Promise<LoadedReferenceDoc> {
  const client = createClient(ctx);
  const first = await client["documents.read_source"]({ source, full: true });
  const isMarkdown = first.language === "markdown" || first.name.toLowerCase().endsWith(".md");
  return {
    title,
    content: first.content,
    language: isMarkdown ? "markdown" : first.language || "plaintext",
    source,
  };
}
