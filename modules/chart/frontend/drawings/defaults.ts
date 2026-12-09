/* The factory look of the drawing tools, and the look each tool was last drawn with.
   The factory values are front-end constants, like statisticalOverlays' DEFAULT_REGRESSION_SETTINGS,
   so they never join the template list and never land in an undo step by themselves. The look the
   user settles on lives in the chart document's free-JSON `display.drawingDefaults` (it travels with
   undo, is excluded from chart templates, and needs no contract change). */
import { OVERLAY_TOOL_REGISTRY, type OverlayType } from "./registry";
import type { DrawingStyle, OverlaySettings } from "./types";
import {
  DEFAULT_VOLUME_PROFILE_BINS,
  DEFAULT_VOLUME_PROFILE_OPACITY,
  DEFAULT_VOLUME_PROFILE_VALUE_AREA,
} from "./volumeProfile";

/** One tool's look: what its new drawings are created with. */
export interface ToolDrawingDefaults {
  style: DrawingStyle;
  settings: OverlaySettings;
}

/** `display.drawingDefaults`: per tool, the style and settings the user last settled on. */
export type DrawingDefaults = Record<string, { style?: DrawingStyle; settings?: OverlaySettings }>;

/** The part of the chart document's display this module reads and writes (the display is free JSON). */
export interface DrawingDisplay { drawingDefaults?: unknown; [key: string]: unknown }

export const POSITION_TOOLS: ReadonlySet<OverlayType> = new Set<OverlayType>(["long_position", "short_position"]);

/** The position tools' factory look: aligned with DrawingSettings UI defaults. */
export const DEFAULT_POSITION_SETTINGS: OverlaySettings = {
  textPosition: "right",
  showBorder: true,
  showCost: true,
};
export const DEFAULT_POSITION_STYLE: DrawingStyle = {};

/** The line brush's factory look: the straight two-point line's own width (the theme decides the colour). */
export const DEFAULT_LINE_BRUSH_STYLE: DrawingStyle = { lineWidth: 2 };

/** The volume profile's non-colour factory settings; colours resolve lazily from design tokens at render time. */
export const DEFAULT_VOLUME_PROFILE_SETTINGS: OverlaySettings = {
  volumeProfileBins: DEFAULT_VOLUME_PROFILE_BINS,
  volumeProfileValueArea: DEFAULT_VOLUME_PROFILE_VALUE_AREA,
  volumeProfileOpacity: DEFAULT_VOLUME_PROFILE_OPACITY,
};

/** The factory look of one tool: empty (the theme and the geometry defaults decide) unless it has
    constants of its own. Front-end constant, not a template: it never appears in the template list. */
export function factoryDrawingDefaults(tool: OverlayType): ToolDrawingDefaults {
  if (POSITION_TOOLS.has(tool)) return { style: { ...DEFAULT_POSITION_STYLE }, settings: { ...DEFAULT_POSITION_SETTINGS } };
  if (tool === "volume_profile") return { style: {}, settings: { ...DEFAULT_VOLUME_PROFILE_SETTINGS } };
  if (tool === "line_brush") return { style: { ...DEFAULT_LINE_BRUSH_STYLE }, settings: {} };
  return { style: {}, settings: {} };
}

function object(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : null;
}

/** What the document holds under `display.drawingDefaults`, read defensively: the field is free JSON
    written by any front end, so an old or hand-edited document must not break the tools. */
export function savedDrawingDefaults(display?: DrawingDisplay | null): DrawingDefaults {
  const raw = object(display?.drawingDefaults);
  const map: DrawingDefaults = {};
  if (!raw) return map;
  for (const [tool, value] of Object.entries(raw)) {
    const entry = object(value);
    if (!entry) continue;
    const style = object(entry.style), settings = object(entry.settings);
    if (!style && !settings) continue;
    // Copied, so the look a caller holds and the look the document holds never share a mutable object.
    map[tool] = {
      ...(style ? { style: { ...style } as DrawingStyle } : {}),
      ...(settings ? { settings: { ...settings } as OverlaySettings } : {}),
    };
  }
  return map;
}

/** Every tool's look: the saved one over the factory constants, so a tool the user never touched still
    starts from its factory values. The backend never reads this; the controller applies it when a
    drawing is created. */
export function drawingDefaults(display?: DrawingDisplay | null): Record<string, ToolDrawingDefaults> {
  const saved = savedDrawingDefaults(display);
  const tools = new Set<string>([...OVERLAY_TOOL_REGISTRY.map(tool => tool.id), ...Object.keys(saved)]);
  const merged: Record<string, ToolDrawingDefaults> = {};
  for (const tool of tools) {
    const factory = factoryDrawingDefaults(tool as OverlayType), own = saved[tool];
    merged[tool] = {
      style: { ...factory.style, ...(own?.style ?? {}) },
      settings: { ...factory.settings, ...(own?.settings ?? {}) },
    };
  }
  return merged;
}

/** Record `look` as the tool's last look (a full replacement of that tool's entry). */
export function withDrawingDefaults(display: DrawingDisplay | null | undefined, tool: string, look: ToolDrawingDefaults): DrawingDefaults {
  return { ...savedDrawingDefaults(display), [tool]: { style: { ...look.style }, settings: { ...look.settings } } };
}

/** Forget the tool's saved look, so its drawings start from the factory constants again. */
export function withoutDrawingDefaults(display: DrawingDisplay | null | undefined, tool: string): DrawingDefaults {
  const map = { ...savedDrawingDefaults(display) };
  delete map[tool];
  return map;
}

/** Whether the user customized this tool (the restore-defaults control is enabled only then). */
export function hasDrawingDefaults(display: DrawingDisplay | null | undefined, tool: string): boolean {
  return savedDrawingDefaults(display)[tool] !== undefined;
}
