export const DARK_BACKGROUND = "#050506";
export const LIGHT_BACKGROUND = "#f3f1ed";
export const MIN_LAYOUT_SCALE = 80;
export const MAX_LAYOUT_SCALE = 150;
export const DEFAULT_LAYOUT_SCALE = 100;
export const TOPBAR_HEIGHT_PX = 48;
const TRAFFIC_LIGHT_HEIGHT_PX = 12;
const TRAFFIC_LIGHT_X_PX = 16;
/** Right edge of macOS traffic lights (16 + 52 = 68pt) plus 10pt breathing room before the TALYX mark. */
const MAC_TRAFFIC_LIGHT_CLEARANCE_PT = 78;

export type ThemePolarity = "dark" | "light";

/** Resolve initial BrowserWindow background hex and polarity ('dark' | 'light') before first paint. */
export function resolveThemeBackground(
  customColor: unknown,
  preset: unknown,
): { color: string; polarity: ThemePolarity } {
  if (typeof customColor === "string") {
    const raw = customColor.trim();
    if (/^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/.test(raw)) {
      const hex = raw.length === 4
        ? `${raw[1]}${raw[1]}${raw[2]}${raw[2]}${raw[3]}${raw[3]}`
        : raw.slice(1);
      const r = Number.parseInt(hex.slice(0, 2), 16) / 255;
      const g = Number.parseInt(hex.slice(2, 4), 16) / 255;
      const b = Number.parseInt(hex.slice(4, 6), 16) / 255;
      const linear = [r, g, b].map((c) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
      const luminance = 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2];
      return {
        color: `#${hex.toLowerCase()}`,
        polarity: luminance >= 0.30 ? "light" : "dark",
      };
    }
  }
  if (preset === "light") {
    return { color: LIGHT_BACKGROUND, polarity: "light" };
  }
  return { color: DARK_BACKGROUND, polarity: "dark" };
}

/** Convert a persisted layoutScale percentage (80..150) to a Chromium zoomFactor (0.8..1.5). */
export function layoutScaleToZoom(raw: unknown): number {
  if (typeof raw !== "number" || !Number.isFinite(raw)) {
    return DEFAULT_LAYOUT_SCALE / 100;
  }
  const clamped = Math.min(MAX_LAYOUT_SCALE, Math.max(MIN_LAYOUT_SCALE, Math.round(raw)));
  return clamped / 100;
}

/** Validate a zoom factor passed from the renderer via `talyxDesktop.setZoom`. */
export function validateZoomFactor(raw: unknown): number {
  if (typeof raw !== "number" || !Number.isFinite(raw)) {
    throw new Error("Zoom factor must be a number");
  }
  if (raw < 0.5 || raw > 2.5) {
    throw new Error("Zoom factor must be between 0.5 and 2.5");
  }
  return raw;
}

/** Vertically center native macOS traffic lights inside the 48px unified top bar at any zoom factor. */
export function computeTrafficLightPosition(zoomFactor: number): { x: number; y: number } {
  const safeZoom = Number.isFinite(zoomFactor) && zoomFactor > 0 ? zoomFactor : 1;
  return {
    x: TRAFFIC_LIGHT_X_PX,
    y: Math.max(4, Math.round((TOPBAR_HEIGHT_PX * safeZoom - TRAFFIC_LIGHT_HEIGHT_PX) / 2)),
  };
}

/** Compute the CSS-pixel left inset needed for macOS traffic lights (0 on Windows or macOS fullscreen). */
export function computeInsetLeftPx(
  platform: NodeJS.Platform,
  zoomFactor: number,
  fullScreen: boolean,
): number {
  if (platform !== "darwin" || fullScreen) return 0;
  const safeZoom = Number.isFinite(zoomFactor) && zoomFactor > 0 ? zoomFactor : 1;
  return Math.ceil(MAC_TRAFFIC_LIGHT_CLEARANCE_PT / safeZoom);
}
