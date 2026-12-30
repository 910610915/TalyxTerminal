import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import type { FileFilter } from "electron";

export type PickMode = "file" | "folder" | "save_file";

const VALID_MODES = new Set<string>(["file", "folder", "save_file"]);

export interface NormalizedPickOptions {
  mode: PickMode;
  title?: string;
  filters: FileFilter[];
  defaultName?: string;
  defaultExtension?: string;
  initialDir?: string;
}

function expandHome(input: string): string {
  if (input === "~") return os.homedir();
  if (input.startsWith("~/") || input.startsWith("~\\")) {
    return path.join(os.homedir(), input.slice(2));
  }
  return input;
}

/** Strictly validate and normalize `talyxDesktop.pickPath` options from the renderer. */
export function normalizePickOptions(raw: unknown): NormalizedPickOptions {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    throw new Error("pickPath options must be an object");
  }
  const obj = raw as Record<string, unknown>;
  const mode = obj.mode;
  if (typeof mode !== "string" || !VALID_MODES.has(mode)) {
    throw new Error("mode must be 'file', 'folder', or 'save_file'");
  }

  let title: string | undefined;
  if (obj.title !== undefined && obj.title !== null) {
    if (typeof obj.title !== "string") throw new Error("title must be a string");
    const trimmed = obj.title.trim().slice(0, 200);
    if (trimmed) title = trimmed;
  }

  let defaultName: string | undefined;
  if (obj.defaultName !== undefined && obj.defaultName !== null) {
    if (typeof obj.defaultName !== "string") throw new Error("defaultName must be a string");
    const base = path.basename(obj.defaultName.trim());
    if (base && base !== "." && base !== "..") defaultName = base;
  }

  let defaultExtension: string | undefined;
  if (obj.defaultExtension !== undefined && obj.defaultExtension !== null) {
    if (typeof obj.defaultExtension !== "string") throw new Error("defaultExtension must be a string");
    const cleaned = obj.defaultExtension.trim().replace(/^\.+/, "").slice(0, 20);
    if (cleaned) defaultExtension = cleaned;
  }

  let initialDir: string | undefined;
  if (obj.initialDir !== undefined && obj.initialDir !== null) {
    if (typeof obj.initialDir !== "string") throw new Error("initialDir must be a string");
    const candidate = path.resolve(expandHome(obj.initialDir.trim()));
    try {
      if (fs.existsSync(candidate) && fs.statSync(candidate).isDirectory()) {
        initialDir = candidate;
      }
    } catch {
      initialDir = undefined;
    }
  }

  const filters: FileFilter[] = [];
  if (obj.filters !== undefined && obj.filters !== null) {
    if (!Array.isArray(obj.filters)) throw new Error("filters must be a list");
    for (const item of obj.filters.slice(0, 20)) {
      if (!item || typeof item !== "object" || Array.isArray(item)) {
        throw new Error("each filter must be an object");
      }
      const entry = item as Record<string, unknown>;
      if (typeof entry.name !== "string" || !entry.name.trim()) {
        throw new Error("filter.name must be a non-empty string");
      }
      if (!Array.isArray(entry.extensions) || entry.extensions.length === 0) {
        throw new Error("filter.extensions must be a non-empty list");
      }
      const extensions: string[] = [];
      for (const ext of entry.extensions.slice(0, 20)) {
        if (typeof ext !== "string" || !ext.trim()) {
          throw new Error("filter extension must be a non-empty string");
        }
        const cleaned = ext.trim().replace(/^[*./\\]+/, "");
        extensions.push(cleaned === "" || cleaned === "*" ? "*" : cleaned);
      }
      filters.push({
        name: entry.name.trim().slice(0, 120),
        extensions,
      });
    }
  }

  if (!defaultExtension && mode === "save_file" && defaultName && defaultName.includes(".")) {
    const suffix = defaultName.split(".").pop()?.trim();
    if (suffix && suffix.length <= 20) {
      defaultExtension = suffix;
    }
  }

  return {
    mode: mode as PickMode,
    title,
    filters,
    defaultName,
    defaultExtension,
    initialDir,
  };
}

export function buildDefaultPath(options: NormalizedPickOptions): string | undefined {
  if (options.initialDir && options.defaultName) {
    return path.join(options.initialDir, options.defaultName);
  }
  if (options.defaultName) return options.defaultName;
  if (options.initialDir) return options.initialDir;
  return undefined;
}
