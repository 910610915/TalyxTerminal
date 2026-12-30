import { useThemeVersion, type ModuleDefinition } from "@talyx/sdk";
import { platformRuntime } from "../kernel/runtime";

export interface ResolvedPreview {
  src: string | null;
  /** True when only a dark preview exists, so light mode frames it with a subtle border without inverting. */
  darkOnly: boolean;
}

/** True when the effective theme polarity currently applied on the document root is light. */
export function isLightTheme(): boolean {
  return typeof document !== "undefined" && document.documentElement.dataset.theme === "light";
}

/** Subscribes to theme changes (including custom background polarity flips) and returns effective light polarity. */
export function useIsLightTheme(): boolean {
  useThemeVersion();
  return isLightTheme();
}

export function resolvePreview(
  assetBase: string | undefined,
  preview: string | null | undefined,
  previewLight: string | null | undefined,
  light: boolean,
): ResolvedPreview {
  const base = assetBase ?? "";
  const darkRel = typeof preview === "string" && preview.trim() ? preview : null;
  const lightRel = typeof previewLight === "string" && previewLight.trim() ? previewLight : null;
  if (light && lightRel) return { src: `${base}${lightRel}`, darkOnly: false };
  if (darkRel) return { src: `${base}${darkRel}`, darkOnly: !lightRel };
  if (lightRel) return { src: `${base}${lightRel}`, darkOnly: false };
  return { src: null, darkOnly: false };
}

export function resolveDefinitionPreview(
  definition: ModuleDefinition | undefined,
  light: boolean,
): ResolvedPreview {
  if (!definition) return { src: null, darkOnly: false };
  return resolvePreview(definition.assetBase, definition.manifest.preview, definition.manifest.previewLight, light);
}

export function modulePreviewUrl(moduleId: string, light: boolean): ResolvedPreview {
  return resolveDefinitionPreview(platformRuntime().kernel.definitions.get(moduleId), light);
}
