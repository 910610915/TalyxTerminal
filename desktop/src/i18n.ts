import fs from "node:fs";
import path from "node:path";

let activeLanguage = "en";
let dictionary: Record<string, string> = {};

function formatTemplate(template: string, values?: Record<string, string | number>): string {
  if (!values) return template;
  return template.replace(/\{([A-Za-z0-9_]+)\}/g, (match, key: string) =>
    Object.prototype.hasOwnProperty.call(values, key) ? String(values[key]) : match,
  );
}

/** Load the platform locale file for the Electron main process (English is the source key language). */
export function configureLanguage(installRoot: string, language: string): boolean {
  const next = language === "zh-CN" ? "zh-CN" : "en";
  const changed = next !== activeLanguage;
  activeLanguage = next;
  if (next === "en") {
    dictionary = {};
    return changed;
  }
  const localePath = path.join(installRoot, "host", "locales", `${next}.json`);
  try {
    const raw = JSON.parse(fs.readFileSync(localePath, "utf8")) as Record<string, unknown>;
    const loaded: Record<string, string> = {};
    for (const [key, value] of Object.entries(raw)) {
      if (key !== "@context" && typeof value === "string") {
        loaded[key] = value;
      }
    }
    dictionary = loaded;
  } catch (error) {
    console.warn(`Failed to load desktop locale ${localePath}:`, error);
    dictionary = {};
  }
  return changed;
}

export function currentLanguage(): string {
  return activeLanguage;
}

/** Translate a platform desktop string using the active Host locale dictionary. */
export function t(text: string, values?: Record<string, string | number>): string {
  const translated = activeLanguage === "en" ? text : (dictionary[text] ?? text);
  return formatTemplate(translated, values);
}
