/* Shared auto-refresh polling hook & ResizeObserver width hook for live Market Board views. */
import { useContext, useEffect, useLayoutEffect, useRef, useState, type RefObject } from "react";
import { ModuleContextProvider, type SignalValue } from "@talyx/sdk";

export interface PollVisibilityHost {
  isDocumentVisible(): boolean;
  watchDocument(cb: () => void): () => void;
  panelVisible?: SignalValue<boolean> | null;
  setInterval(cb: () => void, ms: number): ReturnType<typeof setInterval>;
  clearInterval(id: ReturnType<typeof setInterval>): void;
  now?: () => number;
}

/** Pure polling lifecycle controller: pauses whenever either the browser document or the Market panel is hidden,
    and fires an immediate catch-up tick only when stale (>= intervalMs since last tick) on resume. */
export function startVisibilityPoll(
  onTick: () => void,
  intervalMs: number,
  host: PollVisibilityHost,
): () => void {
  if (intervalMs <= 0) return () => undefined;
  const now = host.now ?? (() => Date.now());
  let timer: ReturnType<typeof setInterval> | null = null;
  let panelVis = host.panelVisible ? host.panelVisible.get() : true;
  let wasVisible = panelVis && host.isDocumentVisible();
  let lastTickAt = now();

  const runTick = () => {
    lastTickAt = now();
    onTick();
  };

  const clear = () => {
    if (timer != null) {
      host.clearInterval(timer);
      timer = null;
    }
  };
  const isNowVisible = () => panelVis && host.isDocumentVisible();
  const start = () => {
    clear();
    if (!isNowVisible()) return;
    timer = host.setInterval(() => {
      if (isNowVisible()) runTick();
    }, intervalMs);
  };
  const syncVisibility = () => {
    const visibleNow = isNowVisible();
    if (visibleNow && !wasVisible) {
      wasVisible = true;
      if (now() - lastTickAt >= intervalMs) runTick();
      start();
    } else if (!visibleNow && wasVisible) {
      wasVisible = false;
      clear();
    }
  };

  if (wasVisible) start();
  const unwatchDoc = host.watchDocument(syncVisibility);
  const unwatchPanel = host.panelVisible
    ? host.panelVisible.watch(next => {
        panelVis = next;
        syncVisibility();
      })
    : () => undefined;

  return () => {
    clear();
    unwatchDoc();
    unwatchPanel();
  };
}

/** Poll `fn` on an interval ONLY while `enabled` is true and both the document and panel are visible. */
export function useBoardPoll(fn: () => void, intervalMs: number, enabled: boolean): void {
  const ctx = useContext(ModuleContextProvider);
  const fnRef = useRef(fn);
  fnRef.current = fn;

  useEffect(() => {
    if (!enabled || intervalMs <= 0) return;
    return startVisibilityPoll(() => fnRef.current(), intervalMs, {
      isDocumentVisible: () => document.visibilityState === "visible",
      watchDocument: cb => {
        document.addEventListener("visibilitychange", cb);
        return () => document.removeEventListener("visibilitychange", cb);
      },
      panelVisible: ctx?.visible ?? null,
      setInterval: (cb, ms) => window.setInterval(cb, ms),
      clearInterval: id => window.clearInterval(id as number),
    });
  }, [ctx, intervalMs, enabled]);
}

/** Measure an element's inner width via ResizeObserver so SVG charts adapt smoothly across wide & half-screen widths. */
export function useContainerWidth(ref: RefObject<HTMLElement | null>, fallback = 384): number {
  const [width, setWidth] = useState(fallback);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const measure = () => {
      const style = window.getComputedStyle(el);
      const pad = (parseFloat(style.paddingLeft) || 0) + (parseFloat(style.paddingRight) || 0);
      const inner = Math.floor(el.clientWidth - pad);
      if (inner > 60) setWidth(inner);
    };
    measure();
    const obs = new ResizeObserver(measure);
    obs.observe(el);
    return () => obs.disconnect();
  }, [ref]);
  return width;
}
