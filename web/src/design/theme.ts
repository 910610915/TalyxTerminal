/* The platform visual theme: dark/light preset, continuous contrast (0..100), and optional custom background & accent.
   Mirrors upColor.ts: kept by the Host in global + per-workspace layers, applied onto `document.documentElement` via
   `data-theme`, `data-theme-rev`, and derived `--tx-*` overrides (empty for exact preset defaults so default dark-orange
   matches tokens.css with zero deviation). */
import { useEffect, useState } from "react";
import { deriveThemeTokens, normalizeHexColor, type ThemeConfig, type ThemePolarity } from "@talyx/sdk";

export type { ThemeConfig, ThemePolarity };

export const THEME_SETTING_KEYS = ["themePreset", "themeContrast", "themeBackground", "themeAccent"] as const;

export const DEFAULT_THEME: ThemeConfig = {
  preset: "dark",
  contrast: 50,
  background: null,
  accent: null,
};

let currentConfig: ThemeConfig = { ...DEFAULT_THEME };
let appliedKeys: string[] = [];
let revision = 0;
const listeners = new Set<(config: ThemeConfig, polarity: ThemePolarity) => void>();

function isPreset(value: unknown): value is ThemePolarity {
  return value === "dark" || value === "light";
}

function sanitizeConfig(raw: Partial<ThemeConfig> | null | undefined): ThemeConfig {
  const preset = isPreset(raw?.preset) ? raw.preset : DEFAULT_THEME.preset;
  const num = typeof raw?.contrast === "number" && Number.isFinite(raw.contrast) ? Math.round(raw.contrast) : DEFAULT_THEME.contrast;
  const contrast = Math.min(100, Math.max(0, num));
  const background = normalizeHexColor(typeof raw?.background === "string" ? raw.background : null);
  const accent = normalizeHexColor(typeof raw?.accent === "string" ? raw.accent : null);
  return { preset, contrast, background, accent };
}

export function themeConfig(): ThemeConfig {
  return currentConfig;
}

export function themePolarity(): ThemePolarity {
  const stored = typeof document !== "undefined" ? document.documentElement.dataset.theme : undefined;
  return isPreset(stored) ? stored : "dark";
}

/** Applies a theme configuration to `document.documentElement` and notifies listeners. */
export function applyTheme(raw: Partial<ThemeConfig>): ThemePolarity {
  const next = sanitizeConfig(raw);
  currentConfig = next;
  const { polarity, variables } = deriveThemeTokens(next);
  const root = document.documentElement;

  for (const key of appliedKeys) {
    if (!(key in variables)) root.style.removeProperty(key);
  }
  const nextKeys = Object.keys(variables);
  for (const key of nextKeys) root.style.setProperty(key, variables[key]);
  appliedKeys = nextKeys;

  root.dataset.theme = polarity;
  revision += 1;
  root.dataset.themeRev = String(revision);
  for (const listener of listeners) listener(next, polarity);
  return polarity;
}

/** Default dark theme until the Host settings arrive. */
export function initTheme(): void {
  applyTheme(DEFAULT_THEME);
}

type Bridge = {
  call(name: string, input: unknown): Promise<unknown>;
  subscribe(name: string, params: unknown, callback: (item: unknown) => void): Promise<unknown>;
};

/** Follows theme settings as they apply in `workspaceId` (null: global layer on the home window). */
export async function followTheme(bridge: Bridge, workspaceId: string | null): Promise<void> {
  const layer = workspaceId ?? "global";
  const read = async () => {
    const result = await bridge.call("platform.settings.read", {
      module: "platform",
      keys: [...THEME_SETTING_KEYS],
      workspaceId: layer,
    }) as {
      values: {
        themePreset?: { value: unknown };
        themeContrast?: { value: unknown };
        themeBackground?: { value: unknown };
        themeAccent?: { value: unknown };
      };
    };
    applyTheme({
      preset: isPreset(result.values.themePreset?.value) ? result.values.themePreset.value : DEFAULT_THEME.preset,
      contrast: typeof result.values.themeContrast?.value === "number" ? result.values.themeContrast.value : DEFAULT_THEME.contrast,
      background: typeof result.values.themeBackground?.value === "string" ? result.values.themeBackground.value : null,
      accent: typeof result.values.themeAccent?.value === "string" ? result.values.themeAccent.value : null,
    });
  };
  await bridge.subscribe("platform.settings.changes", {}, item => {
    const change = item as { module: string; workspaceId: string; keys: string[] };
    if (
      change.module === "platform"
      && change.keys.some(key => (THEME_SETTING_KEYS as readonly string[]).includes(key))
      && (change.workspaceId === "global" || change.workspaceId === layer)
    ) {
      void read();
    }
  });
  await read();
}

export function useThemePolarity(): ThemePolarity {
  const [polarity, setPolarity] = useState<ThemePolarity>(themePolarity);
  useEffect(() => {
    setPolarity(themePolarity());
    const onUpdate = (_config: ThemeConfig, nextPolarity: ThemePolarity) => setPolarity(nextPolarity);
    listeners.add(onUpdate);
    return () => { listeners.delete(onUpdate); };
  }, []);
  return polarity;
}
