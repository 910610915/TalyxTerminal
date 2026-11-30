/* Theme bridge and OKLCH bipolar theme derivation.
   The platform publishes its design tokens through CSS custom properties; modules
   can subscribe to theme polarity/contrast/color changes via `watchTheme` and
   derive self-consistent contrast palettes for any custom canvas background via
   `surfacePolarity` and `surfaceContrastColors`. */
import { useEffect, useState, type CSSProperties } from "react";
import { talyxTokensCss } from "./tokens.css";

export const THEME_PREFIX = "--tx-";

export type ThemeVariables = Record<string, string>;
export type ThemePolarity = "dark" | "light";

export interface ThemeConfig {
  preset: ThemePolarity;
  contrast: number;
  background: string | null;
  accent: string | null;
}

export interface SurfaceContrastColors {
  polarity: ThemePolarity;
  text: string;
  textMuted: string;
  vertGrid: string;
  horzGrid: string;
  separator: string;
  crosshair: string;
  crosshairLabel: string;
  watermark: string;
  handleFill: string;
  series: string[];
}

/** Each token's declared value in the `:root` block of the single source stylesheet. */
let declared: Map<string, string> | null = null;
function declaredTokens(): Map<string, string> {
  if (declared) return declared;
  declared = new Map();
  const root = /:root\s*\{([^}]*)\}/.exec(talyxTokensCss.replace(/\/\*[\s\S]*?\*\//g, ""));
  for (const match of (root ? root[1] : "").matchAll(/(--[\w-]+)\s*:\s*([^;]+);/g)) declared.set(match[1], match[2].trim());
  return declared;
}

/** A declared value with every `var(--…)` in it replaced by that token's own declared value, level by level
    (`--tx-up` → `var(--tx-green)` → `#20C08A`). */
function resolveDeclared(name: string): string {
  const value = declaredTokens().get(name);
  if (value === undefined) return "";
  return value.replace(/var\((--[\w-]+)\)/g, (_, inner: string) => resolveDeclared(inner));
}

/**
 * One token's value: the custom property the browser has resolved, or, before the stylesheet is in (tests, start-up),
 * its declared value in the single source stylesheet with every `var()` resolved to a real value, so no value is ever
 * restated in TypeScript.
 */
export function tokenValue(name: string, styles: CSSStyleDeclaration | null = typeof getComputedStyle === "function" ? getComputedStyle(document.documentElement) : null): string {
  if (styles) {
    const resolved = styles.getPropertyValue(name).trim();
    if (resolved) return resolved;
  }
  return resolveDeclared(name);
}

/** The variables the shell publishes to modules at boot. */
export const baseThemeVariables: ThemeVariables = {};

export function isThemeVariable(name: string): boolean {
  return name.startsWith(THEME_PREFIX);
}

/** Copies only `--tx-` entries out of an untrusted theme payload. */
export function pickThemeVariables(value: unknown): ThemeVariables {
  if (!value || typeof value !== "object" || Array.isArray(value)) return {};
  const picked: ThemeVariables = {};
  for (const [name, entry] of Object.entries(value as Record<string, unknown>)) {
    if (isThemeVariable(name) && typeof entry === "string") picked[name] = entry;
  }
  return picked;
}

export function applyThemeVariables(element: HTMLElement, variables: unknown): void {
  for (const [name, value] of Object.entries(pickThemeVariables(variables))) {
    element.style.setProperty(name, value);
  }
}

export function themeVariablesStyle(variables: ThemeVariables): CSSProperties {
  return variables as CSSProperties;
}

/* ── Theme observation (for canvas and editor consumers) ───────────────────── */

/** Notifies when the document theme polarity, contrast or custom colors change. */
export function watchTheme(update: () => void): () => void {
  if (typeof document === "undefined" || typeof MutationObserver === "undefined") return () => {};
  const observer = new MutationObserver(update);
  observer.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme", "data-theme-rev"] });
  return () => observer.disconnect();
}

/** React hook that increments whenever the active platform theme changes. */
export function useThemeVersion(): number {
  const [version, setVersion] = useState(0);
  useEffect(() => watchTheme(() => setVersion(current => current + 1)), []);
  return version;
}

/* ── Color math (sRGB <-> OKLCH & WCAG contrast) ──────────────────────────── */

type Rgb = [number, number, number];
type Oklch = [number, number, number];

const clamp = (value: number, min: number, max: number) => Math.min(max, Math.max(min, value));

/** Parses a CSS hex (`#rgb`, `#rgba`, `#rrggbb`, `#rrggbbaa`) or `rgb()`/`rgba()` string to 0..1 sRGB. */
function parseRgb(input: string): Rgb | null {
  const value = input.trim();
  if (value.startsWith("#")) {
    const hex = value.slice(1);
    if (hex.length === 3 || hex.length === 4) {
      const r = parseInt(hex[0] + hex[0], 16), g = parseInt(hex[1] + hex[1], 16), b = parseInt(hex[2] + hex[2], 16);
      return Number.isNaN(r) || Number.isNaN(g) || Number.isNaN(b) ? null : [r / 255, g / 255, b / 255];
    }
    if (hex.length === 6 || hex.length === 8) {
      const r = parseInt(hex.slice(0, 2), 16), g = parseInt(hex.slice(2, 4), 16), b = parseInt(hex.slice(4, 6), 16);
      return Number.isNaN(r) || Number.isNaN(g) || Number.isNaN(b) ? null : [r / 255, g / 255, b / 255];
    }
    return null;
  }
  const rgb = /^rgba?\(\s*([\d.]+)\s*[,\s]\s*([\d.]+)\s*[,\s]\s*([\d.]+)/i.exec(value);
  if (!rgb) return null;
  return [clamp(Number(rgb[1]) / 255, 0, 1), clamp(Number(rgb[2]) / 255, 0, 1), clamp(Number(rgb[3]) / 255, 0, 1)];
}

/** Normalizes any valid hex color (`#rgb`, `#rgba`, `#rrggbb`, `#rrggbbaa`) to opaque `#RRGGBB`, or null if invalid. */
export function normalizeHexColor(input: string | null | undefined): string | null {
  if (!input) return null;
  const trimmed = input.trim();
  if (!/^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$/.test(trimmed)) return null;
  const hex = trimmed.slice(1);
  if (hex.length === 3 || hex.length === 4) {
    return `#${hex[0]}${hex[0]}${hex[1]}${hex[1]}${hex[2]}${hex[2]}`.toUpperCase();
  }
  return `#${hex.slice(0, 6)}`.toUpperCase();
}

const srgbToLinear = (c: number) => c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
const linearToSrgb = (c: number) => c <= 0.0031308 ? 12.92 * c : 1.055 * (c ** (1 / 2.4)) - 0.055;

function rgbToHex([r, g, b]: Rgb): string {
  const ch = (v: number) => Math.round(clamp(v, 0, 1) * 255).toString(16).padStart(2, "0");
  return `#${ch(r)}${ch(g)}${ch(b)}`.toUpperCase();
}

function rgbToRgba([r, g, b]: Rgb, alpha: number): string {
  const a = Math.round(clamp(alpha, 0, 1) * 1000) / 1000;
  return `rgba(${Math.round(clamp(r, 0, 1) * 255)}, ${Math.round(clamp(g, 0, 1) * 255)}, ${Math.round(clamp(b, 0, 1) * 255)}, ${a})`;
}

function rgbToOklch([r, g, b]: Rgb): Oklch {
  const lr = srgbToLinear(r), lg = srgbToLinear(g), lb = srgbToLinear(b);
  const l = Math.cbrt(0.4122214708 * lr + 0.5363325363 * lg + 0.0514459929 * lb);
  const m = Math.cbrt(0.2119034982 * lr + 0.6806995451 * lg + 0.1073969566 * lb);
  const s = Math.cbrt(0.0883024619 * lr + 0.2817188376 * lg + 0.6299787005 * lb);
  const L = 0.2104542553 * l + 0.7936177850 * m - 0.0040720468 * s;
  const a = 1.9779984951 * l - 2.4285922050 * m + 0.4505937099 * s;
  const b_ = 0.0259040371 * l + 0.7827717662 * m - 0.8086757660 * s;
  const C = Math.hypot(a, b_);
  const H = C < 1e-6 ? 0 : (Math.atan2(b_, a) * 180 / Math.PI + 360) % 360;
  return [L, C, H];
}

function oklchToLinearRgb(L: number, C: number, H: number): Rgb {
  const rad = (H * Math.PI) / 180;
  const a = C * Math.cos(rad), b_ = C * Math.sin(rad);
  const l_ = L + 0.3963377774 * a + 0.2158037573 * b_;
  const m_ = L - 0.1055613458 * a - 0.0638541728 * b_;
  const s_ = L - 0.0894841775 * a - 1.2914855480 * b_;
  const l = l_ * l_ * l_, m = m_ * m_ * m_, s = s_ * s_ * s_;
  return [
    +4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
    -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
    -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s,
  ];
}

function inGamut([r, g, b]: Rgb): boolean {
  return r >= -0.0005 && r <= 1.0005 && g >= -0.0005 && g <= 1.0005 && b >= -0.0005 && b <= 1.0005;
}

/** Converts OKLCH to gamut-mapped sRGB (reducing chroma gently at constant L and H when needed). */
function oklchToRgb(L: number, C: number, H: number): Rgb {
  const l = clamp(L, 0, 1);
  let c = Math.max(0, C);
  let lin = oklchToLinearRgb(l, c, H);
  if (!inGamut(lin) && c > 0) {
    let low = 0, high = c;
    for (let step = 0; step < 14; step++) {
      const mid = (low + high) / 2;
      const test = oklchToLinearRgb(l, mid, H);
      if (inGamut(test)) { low = mid; lin = test; } else { high = mid; }
    }
  }
  return [
    clamp(linearToSrgb(clamp(lin[0], 0, 1)), 0, 1),
    clamp(linearToSrgb(clamp(lin[1], 0, 1)), 0, 1),
    clamp(linearToSrgb(clamp(lin[2], 0, 1)), 0, 1),
  ];
}

function relativeLuminance([r, g, b]: Rgb): number {
  return 0.2126 * srgbToLinear(r) + 0.7152 * srgbToLinear(g) + 0.0722 * srgbToLinear(b);
}

function contrastRatio(a: Rgb, b: Rgb): number {
  const la = relativeLuminance(a), lb = relativeLuminance(b);
  return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05);
}

/** Shifts an OKLCH color's lightness toward higher contrast against `bg` until `minRatio` is met. */
function ensureContrast([L, C, H]: Oklch, bg: Rgb, minRatio: number, lightBg: boolean): Rgb {
  let candidate = oklchToRgb(L, C, H);
  if (contrastRatio(candidate, bg) >= minRatio) return candidate;
  let low = lightBg ? 0.08 : L;
  let high = lightBg ? L : 0.99;
  for (let step = 0; step < 16; step++) {
    const mid = (low + high) / 2;
    const rgb = oklchToRgb(mid, C, H);
    if (contrastRatio(rgb, bg) >= minRatio) {
      candidate = rgb;
      if (lightBg) low = mid; else high = mid;
    } else {
      if (lightBg) high = mid; else low = mid;
    }
  }
  return candidate;
}

/* ── Public surface contrast & polarity helpers ───────────────────────────── */

/** Determines whether a background color is perceptually dark or light (OKLCH lightness threshold 0.62). */
export function surfacePolarity(color: string): ThemePolarity {
  const rgb = parseRgb(color);
  if (!rgb) return "dark";
  const [L] = rgbToOklch(rgb);
  return L >= 0.62 ? "light" : "dark";
}

/** Returns crisp high-contrast ink (`#FFFFFF` or `#160700`) for text drawn directly over `fillColor`. */
export function contrastInk(fillColor: string): string {
  const rgb = parseRgb(fillColor);
  if (!rgb) return "#FFFFFF";
  const white: Rgb = [1, 1, 1];
  const dark: Rgb = [22 / 255, 7 / 255, 0];
  return contrastRatio(dark, rgb) > contrastRatio(white, rgb) ? "#160700" : "#FFFFFF";
}

const DARK_SERIES = ["#83B1F7", "#67C8DE", "#E2A35A", "#C59BEF", "#E3D477"];
const LIGHT_SERIES = ["#2563EB", "#0891B2", "#C27012", "#7C3AED", "#A17A0A"];

/** Derives a self-consistent high-readability palette for any arbitrary canvas background color. */
export function surfaceContrastColors(bgColor: string): SurfaceContrastColors {
  const rgb = parseRgb(bgColor) ?? [11 / 255, 11 / 255, 13 / 255];
  const [L, C, H] = rgbToOklch(rgb);
  const polarity: ThemePolarity = L >= 0.62 ? "light" : "dark";
  const isLight = polarity === "light";
  const tintC = Math.min(C * 0.18, 0.008);
  const inkRgb: Rgb = isLight ? [24 / 255, 21 / 255, 18 / 255] : [1, 1, 1];

  const text = rgbToHex(ensureContrast([isLight ? 0.34 : 0.76, tintC, H], rgb, 5.5, isLight));
  const textMuted = rgbToHex(ensureContrast([isLight ? 0.50 : 0.56, tintC, H], rgb, 3.6, isLight));
  const crosshairLabel = rgbToHex(oklchToRgb(isLight ? clamp(L - 0.14, 0.72, 0.90) : clamp(L + 0.10, 0.16, 0.32), C * 0.7, H));
  const series = (isLight ? LIGHT_SERIES : DARK_SERIES).map(hex => {
    const sRgb = parseRgb(hex)!;
    return rgbToHex(ensureContrast(rgbToOklch(sRgb), rgb, 3.2, isLight));
  });

  return {
    polarity,
    text,
    textMuted,
    vertGrid: rgbToRgba(inkRgb, isLight ? 0.075 : 0.055),
    horzGrid: rgbToRgba(inkRgb, isLight ? 0.075 : 0.055),
    separator: rgbToRgba(inkRgb, isLight ? 0.16 : 0.12),
    crosshair: rgbToHex(ensureContrast([isLight ? 0.46 : 0.56, tintC, H], rgb, 3.5, isLight)),
    crosshairLabel,
    watermark: rgbToRgba(inkRgb, isLight ? 0.07 : 0.06),
    handleFill: rgbToHex(rgb),
    series,
  };
}

/* ── Full bipolar theme + continuous contrast + 2-slot custom derivation ──── */

function deriveAccentTokens(accentHex: string, panelRgb: Rgb, isLight: boolean): ThemeVariables {
  const rgb = parseRgb(accentHex)!;
  const [L, C, H] = rgbToOklch(rgb);
  const textRgb = ensureContrast([isLight ? Math.min(L, 0.54) : Math.max(L, 0.76), Math.max(C * 0.85, 0.08), H], panelRgb, 4.8, isLight);
  return {
    "--tx-ember": rgbToHex(rgb),
    "--tx-ember-text": rgbToHex(textRgb),
    "--tx-ember-ink": contrastInk(accentHex),
    "--tx-ember-wash": rgbToRgba(rgb, isLight ? 0.14 : 0.13),
    "--tx-ember-select": rgbToRgba(rgb, isLight ? 0.09 : 0.07),
    "--tx-ember-line": rgbToRgba(rgb, 0.42),
    "--tx-ember-glow": rgbToRgba(rgb, isLight ? 0.28 : 0.32),
    "--tx-ember-backdrop": rgbToRgba(rgb, isLight ? 0.17 : 0.08),
    "--tx-ember-14": rgbToRgba(rgb, isLight ? 0.11 : 0.14),
    "--tx-ember-20": rgbToRgba(rgb, isLight ? 0.17 : 0.20),
    "--tx-ember-30": rgbToRgba(rgb, isLight ? 0.25 : 0.30),
    "--tx-ember-40": rgbToRgba(rgb, isLight ? 0.42 : 0.40),
    "--tx-ember-55": rgbToRgba(rgb, isLight ? 0.58 : 0.55),
  };
}

function deriveHomeStoneTokens(bgRgb: Rgb, accentRgb: Rgb, isLight: boolean): ThemeVariables {
  const [bgL, bgC, bgH] = rgbToOklch(bgRgb);
  const [, accC, accH] = rgbToOklch(accentRgb);
  const warmC = Math.min(Math.max(accC, 0.08), 0.18);
  if (isLight) {
    // Keep neutral light stone warm alabaster-sand (avoid rosy cast when accent hue is near 40-50 deg)
    const bodyH = bgC > 0.015 ? bgH : 72;
    const veinH = accH >= 30 && accH <= 60 ? accH + 10 : accH;
    const stone = rgbToHex(oklchToRgb(clamp(bgL, 0.84, 0.96), Math.min(bgC, 0.022), bgH));
    const body = rgbToHex(oklchToRgb(clamp(bgL - 0.06, 0.74, 0.90), Math.min(bgC > 0.015 ? bgC * 0.9 : 0.024, 0.036), bodyH));
    const glow = rgbToHex(oklchToRgb(clamp(bgL - 0.085, 0.70, 0.88), Math.min(warmC * 0.36, 0.055), veinH));
    const vein = rgbToHex(oklchToRgb(clamp(bgL - 0.27, 0.48, 0.68), Math.min(warmC * 0.75, 0.12), veinH));
    const sheen = "#FFFFFF";
    const sheenWarm = rgbToHex(oklchToRgb(clamp(bgL - 0.07, 0.78, 0.92), Math.min(warmC * 0.38, 0.055), veinH));
    return {
      "--tx-home-stone": stone,
      "--tx-home-stone-body": body,
      "--tx-home-stone-glow": glow,
      "--tx-home-stone-vein": vein,
      "--tx-home-stone-sheen": sheen,
      "--tx-home-stone-sheen-warm": sheenWarm,
      "--tx-home-stone-fallback": `radial-gradient(120% 90% at 70% 10%, ${body} 0%, ${stone} 55%, ${stone} 100%)`,
    };
  }
  const stone = rgbToHex(oklchToRgb(clamp(bgL - 0.02, 0.04, 0.28), bgC * 0.85, bgH));
  const body = rgbToHex(oklchToRgb(clamp(bgL + 0.08, 0.14, 0.36), Math.min(warmC * 0.35, 0.05), accH));
  const glow = rgbToHex(oklchToRgb(clamp(bgL + 0.14, 0.20, 0.44), Math.min(warmC * 0.55, 0.08), accH));
  const vein = rgbToHex(oklchToRgb(clamp(bgL + 0.36, 0.40, 0.62), Math.min(warmC * 0.88, 0.14), accH));
  const sheen = rgbToHex(oklchToRgb(0.60, Math.min(bgC * 0.4, 0.015), bgH));
  const sheenWarm = rgbToHex(oklchToRgb(0.58, Math.min(warmC * 0.65, 0.10), accH));
  return {
    "--tx-home-stone": stone,
    "--tx-home-stone-body": body,
    "--tx-home-stone-glow": glow,
    "--tx-home-stone-vein": vein,
    "--tx-home-stone-sheen": sheen,
    "--tx-home-stone-sheen-warm": sheenWarm,
    "--tx-home-stone-fallback": `radial-gradient(120% 90% at 70% 10%, ${body} 0%, ${stone} 55%, ${stone} 100%)`,
  };
}

/**
 * Computes the effective polarity and CSS variable overrides for a theme configuration.
 * Standard dark (`dark`, 50, null, null) and standard light (`light`, 50, null, null)
 * return an empty override map so the base stylesheet tokens apply with zero deviation.
 */
export function deriveThemeTokens(config: ThemeConfig): { polarity: ThemePolarity; variables: ThemeVariables } {
  const contrast = clamp(Math.round(Number.isFinite(config.contrast) ? config.contrast : 50), 0, 100);
  const customBg = normalizeHexColor(config.background);
  const customAccent = normalizeHexColor(config.accent);
  const polarity: ThemePolarity = customBg ? surfacePolarity(customBg) : config.preset;

  // Exact preset defaults: zero inline overrides so dark-orange & light-orange match tokens.css pixel-for-pixel.
  if (contrast === 50 && !customBg && !customAccent) {
    return { polarity, variables: {} };
  }

  const isLight = polarity === "light";
  const cNorm = (contrast - 50) / 50; // -1 (soft) .. 0 (standard) .. +1 (sharp)
  const variables: ThemeVariables = {};

  // 1. Surface ladder (--tx-bg / --tx-panel / --tx-card / --tx-raised)
  let bgRgb: Rgb;
  let panelRgb: Rgb;
  let cardRgb: Rgb;
  let raisedRgb: Rgb;

  if (customBg) {
    const raw = parseRgb(customBg)!;
    const [L0, C0, H0] = rgbToOklch(raw);
    const step = 0.032 + cNorm * 0.011;
    if (isLight) {
      const bgL = clamp(L0 + cNorm * 0.02, 0.62, 0.975);
      const panelL = clamp(bgL + step * 0.85, 0.66, 0.996);
      const cardL = clamp(panelL - step * 0.5, 0.63, 0.985);
      const raisedL = clamp(panelL + step * 0.45, 0.68, 1.0);
      bgRgb = cNorm === 0 ? raw : oklchToRgb(bgL, C0, H0);
      panelRgb = oklchToRgb(panelL, C0 * 0.72, H0);
      cardRgb = oklchToRgb(cardL, C0 * 0.86, H0);
      raisedRgb = oklchToRgb(raisedL, C0 * 0.5, H0);
    } else {
      const bgL = clamp(L0 - cNorm * 0.035, 0.04, 0.46);
      bgRgb = cNorm === 0 ? raw : oklchToRgb(bgL, C0, H0);
      panelRgb = oklchToRgb(clamp(bgL + step * 1.1, 0.07, 0.52), C0 * 0.92, H0);
      cardRgb = oklchToRgb(clamp(bgL + step * 2.2, 0.11, 0.56), C0 * 0.88, H0);
      raisedRgb = oklchToRgb(clamp(bgL + step * 3.4, 0.15, 0.60), C0 * 0.82, H0);
    }
  } else if (isLight) {
    // Warm paper-stone continuum centered cleanly on standard light (#F3F1ED / #FBF9F6 / #F5F3EE / #FFFFFF).
    const H0 = 75, C0 = 0.0085;
    if (cNorm < 0) {
      const k = -cNorm;
      bgRgb = oklchToRgb(0.958 - 0.048 * k, C0 + 0.004 * k, H0);
      panelRgb = oklchToRgb(0.984 - 0.036 * k, C0 * 0.7 + 0.004 * k, H0);
      cardRgb = oklchToRgb(0.964 - 0.042 * k, C0 + 0.003 * k, H0);
      raisedRgb = oklchToRgb(1.0 - 0.030 * k, C0 * 0.5 + 0.003 * k, H0);
    } else {
      const k = cNorm;
      bgRgb = oklchToRgb(0.958 - 0.024 * k, C0 * (1 - 0.25 * k), H0);
      panelRgb = oklchToRgb(0.984 + 0.016 * k, C0 * 0.7 * (1 - k), H0);
      cardRgb = oklchToRgb(0.964 - 0.010 * k, C0 * (1 - 0.2 * k), H0);
      raisedRgb = [1, 1, 1];
    }
  } else {
    // Obsidian dark continuum centered cleanly on standard dark (#050506 / #0B0B0D / #111114 / #17171B).
    const H0 = 285, C0 = 0.005;
    if (cNorm < 0) {
      const k = -cNorm;
      bgRgb = oklchToRgb(0.115 + 0.105 * k, C0 * 0.7, H0);
      panelRgb = oklchToRgb(0.148 + 0.102 * k, C0 * 0.8, H0);
      cardRgb = oklchToRgb(0.178 + 0.100 * k, C0 * 0.9, H0);
      raisedRgb = oklchToRgb(0.207 + 0.100 * k, C0, H0);
    } else {
      const k = cNorm;
      bgRgb = oklchToRgb(0.115 - 0.085 * k, C0 * 0.5, H0);
      panelRgb = oklchToRgb(0.148 - 0.050 * k, C0 * 0.6, H0);
      cardRgb = oklchToRgb(0.178 + 0.010 * k, C0 * 0.8, H0);
      raisedRgb = oklchToRgb(0.207 + 0.032 * k, C0, H0);
    }
  }

  const surfaceChanged = Boolean(customBg) || contrast !== 50;
  if (surfaceChanged) {
    variables["--tx-bg"] = rgbToHex(bgRgb);
    variables["--tx-panel"] = rgbToHex(panelRgb);
    variables["--tx-card"] = rgbToHex(cardRgb);
    variables["--tx-raised"] = rgbToHex(raisedRgb);

    const [pL, pC, pH] = rgbToOklch(panelRgb);
    const tintC = Math.min(pC * 0.16, 0.007);
    const inkRgb: Rgb = isLight ? [24 / 255, 21 / 255, 18 / 255] : [1, 1, 1];

    // 2. Text hierarchy with strict readability floor
    const t1Target = isLight ? clamp(0.215 - cNorm * 0.065, 0.13, 0.30) : clamp(0.965 + cNorm * 0.035, 0.87, 1.0);
    const t2Target = isLight ? clamp(0.445 - cNorm * 0.070, 0.34, 0.53) : clamp(0.725 + cNorm * 0.065, 0.64, 0.82);
    const t3Target = isLight ? clamp(0.555 - cNorm * 0.065, 0.45, 0.63) : clamp(0.535 + cNorm * 0.070, 0.46, 0.63);
    const t4Target = isLight ? clamp(0.710 - cNorm * 0.065, 0.60, 0.78) : clamp(0.385 + cNorm * 0.065, 0.33, 0.48);

    const t1Min = isLight ? (cNorm < 0 ? 7.5 : 10.0) : (cNorm < 0 ? 7.5 : 10.5);
    const t2Min = cNorm < 0 ? 4.5 : 5.2;
    const t3Min = cNorm < 0 ? 3.1 : 3.6;

    variables["--tx-text"] = rgbToHex(ensureContrast([t1Target, tintC, pH], panelRgb, t1Min, isLight));
    variables["--tx-text-2"] = rgbToHex(ensureContrast([t2Target, tintC, pH], panelRgb, t2Min, isLight));
    variables["--tx-text-3"] = rgbToHex(ensureContrast([t3Target, tintC, pH], panelRgb, t3Min, isLight));
    variables["--tx-text-4"] = rgbToHex(oklchToRgb(t4Target, tintC, pH));

    // 3. Borders, chart grid, glass & translucent chrome scaled by contrast
    const alphaScale = 1 + cNorm * 0.42;
    variables["--tx-line"] = rgbToRgba(inkRgb, (isLight ? 0.085 : 0.065) * alphaScale);
    variables["--tx-line-2"] = rgbToRgba(inkRgb, (isLight ? 0.135 : 0.11) * alphaScale);
    variables["--tx-line-3"] = rgbToRgba(inkRgb, (isLight ? 0.21 : 0.17) * alphaScale);
    variables["--tx-chart-grid"] = rgbToRgba(inkRgb, (isLight ? 0.065 : 0.055) * alphaScale);
    variables["--tx-chart-legend"] = rgbToRgba(panelRgb, isLight ? 0.86 : 0.80);

    const glassRgb = isLight ? oklchToRgb(clamp(pL + 0.01, 0.70, 0.995), pC * 0.6, pH) : oklchToRgb(clamp(pL + 0.03, 0.10, 0.45), pC * 0.85, pH);
    variables["--tx-glass-fill"] = rgbToRgba(glassRgb, isLight ? 0.36 : 0.68);
    variables["--tx-glass-solid"] = rgbToHex(glassRgb);
    variables["--tx-glass-edge"] = rgbToRgba(inkRgb, (isLight ? 0.10 : 0.10) * alphaScale);
    variables["--tx-tooltip-fill"] = rgbToRgba(raisedRgb, 0.96);
    variables["--tx-hover"] = rgbToRgba(inkRgb, (isLight ? 0.05 : 0.05) * (1 + cNorm * 0.22));
    variables["--tx-press"] = rgbToRgba(inkRgb, (isLight ? 0.09 : 0.085) * (1 + cNorm * 0.22));
    variables["--tx-chosen"] = rgbToRgba(inkRgb, (isLight ? 0.085 : 0.08) * (1 + cNorm * 0.22));
  }

  // 4. Accent family (custom accent, or contrast-adjusted ember text when surface changed)
  const effectiveAccent = customAccent ?? (isLight ? "#E05A14" : "#F36B21");
  if (customAccent || surfaceChanged) {
    Object.assign(variables, deriveAccentTokens(effectiveAccent, panelRgb, isLight));
  }

  // 5. Home stone background tokens follow custom bg / accent / contrast
  Object.assign(variables, deriveHomeStoneTokens(bgRgb, parseRgb(effectiveAccent)!, isLight));

  return { polarity, variables };
}
