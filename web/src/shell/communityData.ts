import { t } from "./i18n";
import { translator } from "@talyx/sdk";
import { useCallback, useEffect, useState } from "react";
import type { Json } from "@talyx/sdk";
import type { Platform } from "@talyx/sdk";
import { platformRuntime } from "../kernel/runtime";
type Listed = Platform.ModuleState;
type SavedInfo = Platform.SavedInfo;
type Windows = Platform.Windows;

/* Community's data: the modules on this computer (platform.modules.list, with each one's declarations from
   platform.modules.definitions), how many saved workspaces use each, and the platform's module management. */

export type ModuleState = "running" | "starting" | "failed" | "disabled";

export interface ModuleAction { name: string; title: string }

export interface ModuleEntry {
  id: string;
  name: string;
  summary: string;
  version: string;
  author: string | null;
  homepage: string | null;
  repository: string | null;
  minPlatformVersion: string | null;
  assetBase: string;
  preview: string | null;
  previewLight: string | null;
  official: boolean;
  readable: boolean;
  enabled: boolean;
  state: ModuleState;
  /** Why it isn't running, as the platform or its frontend said it. */
  reason: string | null;
  panels: string[];
  /** Whether the module declares at least one `launcher: true` workspace panel. */
  hasLauncher: boolean;
  /** Its public actions, which AI can call (each in its declaration's words). */
  actions: ModuleAction[];
  /** Where its settings open: its declared settings, else its first settings section. */
  settings: string | null;
  /** The modules it needs, by name. */
  requires: string[];
  /** Enabled modules that need it, by name: it can't be disabled or uninstalled while they are there. */
  dependents: string[];
  /** Persisted source & update info for external modules, if recorded. */
  sourceInfo: Platform.ModuleSourceInfo | null;
}

function actionSummary(description: string): string {
  const firstParagraph = description.split(/\r?\n\s*\r?\n/, 1)[0] ?? description;
  return firstParagraph.replace(/\s*\r?\n\s*/g, " ").trim();
}
export function workspacesUsing(workspaces: readonly { summary?: SavedInfo["summary"] }[], moduleId: string): number {
  return workspaces.filter(item => item.summary?.tiles.some(tile => tile.module === moduleId)).length;
}

function stateOf(row: Listed): { state: ModuleState; reason: string | null } {
  const runtime = platformRuntime();
  if (!row.enabled) return { state: "disabled", reason: null };
  if (row.state === "failed") return { state: "failed", reason: row.problem ?? t("It couldn't start.") };
  if (row.state === "stopped") return { state: "failed", reason: row.problem ?? t("It isn't running.") };
  if (row.state === "starting") return { state: "starting", reason: null };
  const fault = runtime.faults.get(row.id);
  if (fault) return { state: "failed", reason: fault };
  if (runtime.kernel.definitions.get(row.id)?.manifest.entries.frontend && !runtime.kernel.modules.get(row.id)?.ready) return { state: "starting", reason: null };
  return { state: "running", reason: null };
}

export function readModules(rows: readonly Listed[], sources: readonly Platform.ModuleSourceInfo[] = []): ModuleEntry[] {
  const kernel = platformRuntime().kernel;
  const nameOf = (id: string) => translator(id)(kernel.definitions.get(id)?.name ?? id);
  const byId = new Map(sources.map(item => [item.moduleId, item]));
  return rows.filter(row => row.id !== "platform").map(row => {
    const definition = kernel.definitions.get(row.id);
    const manifest = definition?.manifest, contract = definition?.contract;
    const section = manifest?.provides?.["platform.settings_section"]?.[0];
    return {
      id: row.id,
      name: translator(row.id)(row.name),
      summary: translator(row.id)(row.description),
      version: row.version,
      author: manifest?.author ?? null,
      homepage: manifest?.homepage ?? null,
      repository: manifest?.repository ?? null,
      minPlatformVersion: manifest?.minPlatformVersion ?? null,
      assetBase: definition?.assetBase ?? "",
      preview: typeof manifest?.preview === "string" && manifest.preview ? manifest.preview : null,
      previewLight: typeof manifest?.previewLight === "string" && manifest.previewLight ? manifest.previewLight : null,
      readable: Boolean(definition),
      official: row.source === "official",
      enabled: row.enabled,
      ...stateOf(row),
      panels: Object.values(manifest?.panels ?? {}).map(panel => translator(row.id)(panel.title)),
      hasLauncher: Object.values(manifest?.panels ?? {}).some(panel => panel.launcher === true),
      actions: Object.entries(contract?.actions ?? {})
        .filter(([, spec]) => !spec.callers || spec.callers.includes("ai"))
        .map(([local, spec]) =>
          ({ name: `${row.id}.${local}`, title: translator(row.id)(actionSummary(spec.description)) })),
      settings: Object.keys(contract?.settings ?? {}).length ? `settings:${row.id}` : section ? `${row.id}.${section.id}` : null,
      requires: Object.entries(manifest?.requires ?? {}).filter(([, value]) => !value.optional).map(([id]) => nameOf(id)),
      dependents: [...kernel.definitions.values()]
        .filter(item => item.id !== row.id && item.enabled && item.manifest.requires?.[row.id] && !item.manifest.requires[row.id].optional)
        .map(item => translator(item.id)(item.name)),
      sourceInfo: byId.get(row.id) ?? null,
    };
  });
}

/** The modules on this computer, read again whenever the window's module list changes (platform.modules.changes). */
export function useModules() {
  const kernel = platformRuntime().kernel;
  const [rows, setRows] = useState<Listed[] | null>(null);
  const [sources, setSources] = useState<Platform.ModuleSourceInfo[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [revision, setRevision] = useState(0);
  const [changes, setChanges] = useState(kernel.change.get());
  const reload = useCallback(() => setRevision(value => value + 1), []);
  useEffect(() => kernel.change.watch(() => setChanges(kernel.change.get())), [kernel]);
  useEffect(() => {
    let live = true;
    const platform = platformRuntime().platform;
    Promise.all([
      platform["modules.list"]({}),
      platform["modules.sources"]({}).catch(() => [] as Platform.ModuleSourceInfo[]),
    ])
      .then(([listed, sourceList]) => { if (live) { setRows(listed); setSources(sourceList); setError(null); } })
      .catch(reason => { if (live) setError(reason instanceof Error ? reason.message : String(reason)); });
    return () => { live = false; };
  }, [revision, changes]);
  return { modules: rows ? readModules(rows, sources) : null, error, reload };
}

/** The saved workspaces, with their layout summaries. */
export function useSavedWorkspaces(revision: unknown) {
  const [items, setItems] = useState<SavedInfo[]>([]);
  useEffect(() => {
    let live = true;
    platformRuntime().platform["workspace.list"]({})
      .then(value => { if (live) setItems(value.saved); })
      .catch(() => { if (live) setItems([]); });
    return () => { live = false; };
  }, [revision]);
  return items;
}

/* ── Managing a module: the window's frontends follow (platform.modules.changes) ─────── */

const managed = async <T,>(change: Promise<T>): Promise<T> => {
  try { return await change; }
  finally { await platformRuntime().refresh(); }
};

/** Installs a module from a folder holding talyx.module.json, or a zip file of one, and starts it. */
export const installModule = (path: string) => managed(platformRuntime().platform["modules.install"]({ path }));
export const inspectModuleSource = (source: string) => platformRuntime().platform["modules.inspect_source"]({ source });
export const installModuleFromToken = (stagingToken: string, sourceKind: "local" | "remote") =>
  managed(platformRuntime().platform["modules.install"]({ stagingToken, sourceKind }));
export const upgradeModuleFromToken = (
  stagingToken: string,
  sourceKind: "local" | "remote",
  options?: { allowDowngrade?: boolean; expectedId?: string },
) => managed(platformRuntime().platform["modules.upgrade"]({
  stagingToken,
  sourceKind,
  ...(options?.allowDowngrade ? { allowDowngrade: true } : {}),
  ...(options?.expectedId ? { expectedId: options.expectedId } : {}),
}));
export const checkModuleUpdates = (moduleId?: string) =>
  platformRuntime().platform["modules.check_updates"](moduleId ? { moduleId } : {});
export const readModuleLogs = (id: string, tail = 300) =>
  platformRuntime().platform["modules.logs"]({ id, tail });
export const readTrustState = () => platformRuntime().platform["modules.trust_state"]({});
export const acceptThirdPartyWarning = () => platformRuntime().platform["modules.accept_third_party_warning"]({});
export const uninstallModule = (id: string) => managed(platformRuntime().platform["modules.uninstall"]({ id }));
export const enableModule = (id: string) => managed(platformRuntime().platform["modules.enable"]({ id }));
export const disableModule = (id: string) => managed(platformRuntime().platform["modules.disable"]({ id }));
/** Reads the module's code again (its contract too) and restarts only it. */
export const reloadModule = (id: string) => managed(platformRuntime().platform["modules.reload"]({ id }));
/** Starts a module again; the platform answers with why when it still can't. */
export const retryModule = (id: string) => platformRuntime().retry(id);

/** Panels of this module open in any window now, as each window reports them (platform.workspace.windows). */
export async function openPanelsOf(moduleId: string): Promise<number> {
  const windows = await new Promise<Windows>((resolve, reject) => {
    const subscription = platformRuntime().bridge.subscribe("platform.workspace.windows", {}, (value: Json) => {
      resolve(value as unknown as Windows);
      void subscription.then(opened => opened.close());
    });
    subscription.catch(reject);
  });
  return windows.workspaces.reduce((total, workspace) => total + (workspace.moduleInstances[moduleId] ?? 0), 0);
}
