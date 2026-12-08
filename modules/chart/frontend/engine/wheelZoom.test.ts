import { describe, expect, it, vi } from "vitest";
import {
  clampWheelZoom,
  computeWheelRange,
  DEFAULT_WHEEL_ZOOM,
  MAX_WHEEL_ZOOM,
  MIN_WHEEL_ZOOM,
} from "./chartViewScale";
import { readWheelZoom, watchWheelZoom } from "../chart/wheelZoomSetting";
import type { ModuleContext } from "@talyx/sdk";

describe("pointer-anchored wheel zoom & wheelZoomSensitivity", () => {
  it("defaults sensitivity to 1.0 and clamps to [0.1, 3.0]", () => {
    expect(DEFAULT_WHEEL_ZOOM).toBe(1);
    expect(MIN_WHEEL_ZOOM).toBe(0.1);
    expect(MAX_WHEEL_ZOOM).toBe(3);
    expect(clampWheelZoom(0)).toBe(0.1);
    expect(clampWheelZoom(10)).toBe(3);
    expect(clampWheelZoom(Number.NaN)).toBe(1);
  });

  it("keeps the exact bar under the cursor stationary across standard and tightly zoomed Footprint views", () => {
    // Tightly zoomed Footprint: width=600, spacing=150 -> visibleBars=4, span=3, range=[50, 53].
    const range = { from: 50, to: 53 };
    const ratio = 0.25;
    const anchor = (range.from - 0.5) + ratio * (range.to - range.from + 1);
    const zoomed = computeWheelRange({
      range,
      spacing: 150,
      width: 600,
      appliedBars: 200,
      deltaX: 0,
      deltaY: -120,
      deltaMode: 0,
      sensitivity: 1,
      anchor,
      anchorRatio: ratio,
    });
    const recomputedAnchor = (zoomed.from - 0.5) + ratio * (zoomed.to - zoomed.from + 1);
    expect(recomputedAnchor).toBeCloseTo(anchor, 9);
    expect(zoomed.spacing).toBeGreaterThan(150);
  });

  it("clamps from >= 0 near the left edge so zooming out never fights fixLeftEdge", () => {
    const zoomed = computeWheelRange({
      range: { from: 1, to: 11 },
      spacing: 60,
      width: 660,
      appliedBars: 500,
      deltaX: 0,
      deltaY: 400,
      deltaMode: 0,
      sensitivity: 1,
      anchor: 6,
      anchorRatio: 0.5,
    });
    expect(zoomed.from).toBeGreaterThanOrEqual(0);
    expect(zoomed.to - zoomed.from).toBeGreaterThan(10);
  });

  it("reads and watches wheelZoomSensitivity via typed Platform.createClient without global singleton leakage", async () => {
    let onStreamItem: ((item: unknown) => void) | null = null;
    const close = vi.fn(async () => undefined);
    let settingValue = 0.7;
    const call = vi.fn(async (action: string) => {
      if (action === "platform.settings.read") {
        return { values: { wheelZoomSensitivity: { value: settingValue } } };
      }
      throw new Error(`unexpected action ${action}`);
    });
    const ctx = {
      workspace: { identity: { get: () => ({ workspaceId: "ws-1" }) } },
      actions: { call },
      streams: {
        subscribe: vi.fn(async (_name: string, _params: unknown, cb: (item: unknown) => void) => {
          onStreamItem = cb;
          return { close };
        }),
      },
    } as unknown as ModuleContext;

    expect(await readWheelZoom(ctx, "ws-1")).toBe(0.7);
    const applied: number[] = [];
    const stop = watchWheelZoom(ctx, v => applied.push(v));
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(applied).toEqual([0.7]);

    settingValue = 1.8;
    onStreamItem?.({ module: "chart", workspaceId: "ws-1", keys: ["wheelZoomSensitivity"] });
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(applied).toEqual([0.7, 1.8]);

    stop();
    expect(close).toHaveBeenCalled();
  });
});
