import { describe, expect, it, vi } from "vitest";
import {
  applyLayoutScale,
  clampLayoutScale,
  DEFAULT_LAYOUT_SCALE,
  followLayoutScale,
  initLayoutScale,
  layoutScale,
  LAYOUT_SCALE_SETTING,
  MAX_LAYOUT_SCALE,
  MIN_LAYOUT_SCALE,
} from "./layoutScale";

function makeFakeEnv(options: { top?: boolean; chromeWebview?: boolean; setZoom?: (factor: number) => Promise<void> } = {}) {
  const props = new Map<string, string>();
  const style = {
    zoom: "",
    setProperty(name: string, value: string) { props.set(name, value); },
    removeProperty(name: string) {
      if (name === "zoom") style.zoom = "";
      props.delete(name);
    },
    getPropertyValue(name: string) { return props.get(name) ?? ""; },
  };
  const dataset: Record<string, string | undefined> = {};
  const listeners = new Map<string, Set<() => void>>();
  const win: Record<string, unknown> = {
    addEventListener(type: string, fn: () => void) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type)!.add(fn);
    },
    dispatch(type: string) {
      for (const fn of listeners.get(type) ?? []) fn();
    },
  };
  win.top = options.top === false ? {} : win;
  if (options.chromeWebview) win.chrome = { webview: {} };
  if (options.setZoom) win.talyxDesktop = { setZoom: options.setZoom };
  const doc = { documentElement: { style, dataset } };
  return { win, doc, props, style, dataset };
}

function withFakeGlobals<T>(win: unknown, doc: unknown, run: () => T): T {
  const g = globalThis as Record<string, unknown>;
  const prevWin = g.window;
  const prevDoc = g.document;
  g.window = win;
  g.document = doc;
  const restore = () => {
    if (prevWin === undefined) delete g.window; else g.window = prevWin;
    if (prevDoc === undefined) delete g.document; else g.document = prevDoc;
  };
  try {
    const result = run();
    if (result && typeof (result as Promise<unknown>).finally === "function") {
      return (result as Promise<unknown>).finally(restore) as T;
    }
    restore();
    return result;
  } catch (error) {
    restore();
    throw error;
  }
}

describe("layout scale", () => {
  it("keeps a whole percentage inside the declared range", () => {
    expect(clampLayoutScale(100)).toBe(100);
    expect(clampLayoutScale(112.4)).toBe(112);
    expect(clampLayoutScale(MIN_LAYOUT_SCALE - 10)).toBe(MIN_LAYOUT_SCALE);
    expect(clampLayoutScale(MAX_LAYOUT_SCALE + 10)).toBe(MAX_LAYOUT_SCALE);
  });

  it("reads anything not a finite number as the standard size", () => {
    expect(clampLayoutScale(undefined)).toBe(DEFAULT_LAYOUT_SCALE);
    expect(clampLayoutScale(null)).toBe(DEFAULT_LAYOUT_SCALE);
    expect(clampLayoutScale("125")).toBe(DEFAULT_LAYOUT_SCALE);
    expect(clampLayoutScale(Number.NaN)).toBe(DEFAULT_LAYOUT_SCALE);
    expect(clampLayoutScale(Number.POSITIVE_INFINITY)).toBe(DEFAULT_LAYOUT_SCALE);
  });

  it("applies the bounded value and remembers it", () => {
    expect(applyLayoutScale(133)).toBe(133);
    expect(layoutScale()).toBe(133);
    expect(applyLayoutScale(999)).toBe(MAX_LAYOUT_SCALE);
    expect(layoutScale()).toBe(MAX_LAYOUT_SCALE);
    expect(applyLayoutScale(DEFAULT_LAYOUT_SCALE)).toBe(DEFAULT_LAYOUT_SCALE);
  });

  it("uses CSS zoom fallback in a plain browser and cleans up at 100%", () => {
    const env = makeFakeEnv();
    withFakeGlobals(env.win, env.doc, () => {
      initLayoutScale();
      expect(env.style.getPropertyValue("--tx-ui-scale")).toBe("1");
      expect(env.style.zoom).toBe("");
      expect("uiScale" in env.dataset).toBe(false);

      applyLayoutScale(140);
      expect(env.style.getPropertyValue("--tx-ui-scale")).toBe("1.4");
      expect(env.style.zoom).toBe("1.4");
      expect(env.dataset.uiScale).toBe("");

      applyLayoutScale(100);
      expect(env.style.getPropertyValue("--tx-ui-scale")).toBe("1");
      expect(env.style.zoom).toBe("");
      expect("uiScale" in env.dataset).toBe(false);
    });
  });

  it("avoids stacking CSS zoom in WebView2 before adapter injection and syncs on talyx-desktop-ready", () => {
    const zooms: number[] = [];
    const env = makeFakeEnv({ chromeWebview: true });
    withFakeGlobals(env.win, env.doc, () => {
      initLayoutScale();
      applyLayoutScale(125);
      expect(env.style.zoom).toBe("");
      expect(env.style.getPropertyValue("--tx-ui-scale")).toBe("");
      expect("uiScale" in env.dataset).toBe(false);

      env.win.talyxDesktop = { setZoom: async (factor: number) => { zooms.push(factor); } };
      (env.win.dispatch as (type: string) => void)("talyx-desktop-ready");
      expect(zooms).toEqual([1.25]);
      expect(env.style.zoom).toBe("");
      expect("uiScale" in env.dataset).toBe(false);
    });
  });

  it("does not scale an embedded workspace iframe and follows changes plus reconnect in a top window", async () => {
    const iframeZooms: number[] = [];
    const iframeEnv = makeFakeEnv({ top: false, setZoom: async f => { iframeZooms.push(f); } });
    const iframeCall = vi.fn();
    await withFakeGlobals(iframeEnv.win, iframeEnv.doc, async () => {
      applyLayoutScale(130);
      expect(iframeZooms).toEqual([]);
      expect(iframeEnv.style.zoom).toBe("");
      await followLayoutScale({ call: iframeCall, subscribe: vi.fn() }, "ws-1");
      expect(iframeCall).not.toHaveBeenCalled();
    });

    const topZooms: number[] = [];
    const topEnv = makeFakeEnv({ setZoom: async f => { topZooms.push(f); } });
    let persisted = 120;
    let onChange: ((item: unknown) => void) | undefined;
    let onReconnectCb: (() => void) | undefined;
    const bridge = {
      call: vi.fn(async () => ({ values: { [LAYOUT_SCALE_SETTING]: { value: persisted } } })),
      subscribe: vi.fn(async (_name: string, _params: unknown, cb: (item: unknown) => void) => { onChange = cb; }),
      onReconnect: vi.fn((cb: () => void) => { onReconnectCb = cb; return () => undefined; }),
    };
    await withFakeGlobals(topEnv.win, topEnv.doc, async () => {
      await followLayoutScale(bridge, null);
      expect(topZooms).toEqual([1.2]);

      // Unrelated setting change is ignored.
      persisted = 135;
      onChange?.({ module: "platform", workspaceId: "global", keys: ["language"] });
      await new Promise(resolve => setTimeout(resolve, 0));
      expect(topZooms).toEqual([1.2]);

      // layoutScale change triggers re-read.
      onChange?.({ module: "platform", workspaceId: "global", keys: [LAYOUT_SCALE_SETTING] });
      await new Promise(resolve => setTimeout(resolve, 0));
      expect(topZooms).toEqual([1.2, 1.35]);

      // Transient reconnect also re-reads layoutScale.
      persisted = 110;
      onReconnectCb?.();
      await new Promise(resolve => setTimeout(resolve, 0));
      expect(topZooms).toEqual([1.2, 1.35, 1.1]);
      applyLayoutScale(DEFAULT_LAYOUT_SCALE);
    });
  });
});
