import { useEffect, useState } from "react";
import { useDesktop } from "./shellChrome";

/** Exact interactive & resize-strip controls inside `.talyx-topbar` that must remain clickable (`no-drag`).
 *  Kept aligned with the `no-drag` selector in `ShellTopBar.css`. */
export const TOPBAR_NO_DRAG_SELECTOR = [
  "button",
  "a",
  "input",
  "select",
  "textarea",
  '[role="button"]',
  '[role="menu"]',
  '[role="menuitem"]',
  ".talyx-logo-trigger",
  ".talyx-capsule",
  ".talyx-ws-row",
  ".talyx-ws-clip",
  ".talyx-ws-tab",
  ".talyx-places",
  ".talyx-topbar-end",
  ".talyx-status-strip",
  ".talyx-update-mark",
  ".talyx-gear",
  ".talyx-platform-controls",
  ".talyx-window-controls",
  ".talyx-window-top-resize",
].join(", ");

/** Interactive overlays that must suspend window dragging while open (excludes non-interactive tooltips). */
export const BLOCKING_OVERLAY_SELECTOR = [
  ".tx-dialog-overlay",
  ".tx-dialog",
  ".tx-sheet-overlay",
  ".tx-sheet",
  ".tx-menu-catcher",
  ".tx-menu",
  ".tx-popover",
  ".tx-multiselect",
  ".tx-color-picker",
  '[role="dialog"]',
  '[role="alertdialog"]',
  '[role="menu"]',
].join(", ");

export interface DragRect {
  left: number;
  top: number;
  width: number;
  height: number;
}

export interface WorkspaceDragGeometry {
  bar: DragRect;
  cutouts: DragRect[];
}

interface RawRect {
  left: number;
  top: number;
  right: number;
  bottom: number;
  width: number;
  height: number;
}

function clampRect(rect: RawRect, bounds: RawRect): DragRect | null {
  const left = Math.max(bounds.left, Math.floor(rect.left));
  const top = Math.max(bounds.top, Math.floor(rect.top));
  const right = Math.min(bounds.right, Math.ceil(rect.right));
  const bottom = Math.min(bounds.bottom, Math.ceil(rect.bottom));
  const width = right - left;
  const height = bottom - top;
  if (width <= 0 || height <= 0) return null;
  return { left, top, width, height };
}

function containsRect(outer: DragRect, inner: DragRect): boolean {
  return (
    inner.left >= outer.left
    && inner.top >= outer.top
    && inner.left + inner.width <= outer.left + outer.width
    && inner.top + inner.height <= outer.top + outer.height
  );
}

/** Drop redundant nested cutouts completely covered by a larger cutout. */
export function compactCutouts(rects: readonly DragRect[]): DragRect[] {
  const unique: DragRect[] = [];
  for (const candidate of rects) {
    if (unique.some(existing => containsRect(existing, candidate))) continue;
    for (let i = unique.length - 1; i >= 0; i -= 1) {
      if (containsRect(candidate, unique[i])) unique.splice(i, 1);
    }
    unique.push(candidate);
  }
  return unique;
}

export function sameDragGeometry(
  left: WorkspaceDragGeometry | null,
  right: WorkspaceDragGeometry | null,
): boolean {
  if (left === right) return true;
  if (!left || !right) return false;
  if (
    left.bar.left !== right.bar.left
    || left.bar.top !== right.bar.top
    || left.bar.width !== right.bar.width
    || left.bar.height !== right.bar.height
    || left.cutouts.length !== right.cutouts.length
  ) {
    return false;
  }
  for (let i = 0; i < left.cutouts.length; i += 1) {
    const a = left.cutouts[i];
    const b = right.cutouts[i];
    if (a.left !== b.left || a.top !== b.top || a.width !== b.width || a.height !== b.height) {
      return false;
    }
  }
  return true;
}

function isElementVisible(el: Element): boolean {
  if (el instanceof HTMLElement && el.hidden) return false;
  const rect = el.getBoundingClientRect();
  if (rect.width <= 0 || rect.height <= 0) return false;
  const view = el.ownerDocument.defaultView;
  if (view) {
    const style = view.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden") return false;
  }
  return true;
}

/** True when a modal dialog, sheet, menu, popover, or active tab reorder should suspend window dragging. */
export function hasBlockingOverlay(doc: Document): boolean {
  if (doc.body?.hasAttribute("data-scroll-locked")) return true;
  if (doc.querySelector('.talyx-ws-row[data-dragging-tabs="true"]')) return true;
  for (const el of doc.querySelectorAll(BLOCKING_OVERLAY_SELECTOR)) {
    if (isElementVisible(el)) return true;
  }
  return false;
}

/** Pure helper: convert a measured top bar + no-drag control rects into parent-document fixed coordinates. */
export function buildWorkspaceDragGeometry(
  frameRect: Pick<RawRect, "left" | "top" | "width" | "height">,
  barRect: RawRect,
  noDragRects: readonly RawRect[],
): WorkspaceDragGeometry | null {
  if (frameRect.width <= 0 || frameRect.height <= 0 || barRect.width <= 0 || barRect.height <= 0) {
    return null;
  }
  const barLeft = Math.floor(frameRect.left + barRect.left);
  const barTop = Math.floor(frameRect.top + barRect.top);
  const barRight = Math.ceil(frameRect.left + barRect.right);
  const barBottom = Math.ceil(frameRect.top + barRect.bottom);
  const barWidth = barRight - barLeft;
  const barHeight = barBottom - barTop;
  if (barWidth <= 0 || barHeight <= 0) return null;

  const barBounds: RawRect = {
    left: barLeft,
    top: barTop,
    right: barRight,
    bottom: barBottom,
    width: barWidth,
    height: barHeight,
  };

  const cutouts: DragRect[] = [];
  for (const rect of noDragRects) {
    if (rect.width <= 0 || rect.height <= 0) continue;
    const translated: RawRect = {
      left: frameRect.left + rect.left,
      top: frameRect.top + rect.top,
      right: frameRect.left + rect.right,
      bottom: frameRect.top + rect.bottom,
      width: rect.width,
      height: rect.height,
    };
    const clamped = clampRect(translated, barBounds);
    if (clamped) cutouts.push(clamped);
  }

  return {
    bar: { left: barLeft, top: barTop, width: barWidth, height: barHeight },
    cutouts: compactCutouts(cutouts),
  };
}

/** Measure the active workspace iframe's desktop top bar and interactive cutouts in top-window CSS coordinates. */
export function measureWorkspaceFrameDrag(
  frame: HTMLIFrameElement,
  topDocument: Document = document,
): WorkspaceDragGeometry | null {
  if (!frame.isConnected) return null;
  const topView = topDocument.defaultView;
  if (topView && topView.getComputedStyle(frame).display === "none") return null;
  if (hasBlockingOverlay(topDocument)) return null;

  let doc: Document | null = null;
  try {
    doc = frame.contentDocument;
  } catch {
    return null;
  }
  if (!doc || !doc.body) return null;
  if (hasBlockingOverlay(doc)) return null;

  const bar = doc.querySelector<HTMLElement>(".talyx-topbar[data-desktop]");
  if (!bar) return null;

  const frameRect = frame.getBoundingClientRect();
  const barRect = bar.getBoundingClientRect();
  const noDragRects: RawRect[] = [];
  for (const control of bar.querySelectorAll(TOPBAR_NO_DRAG_SELECTOR)) {
    // Skip descendants already enclosed by another matched no-drag container inside the bar.
    const parentNoDrag = control.parentElement?.closest(TOPBAR_NO_DRAG_SELECTOR);
    if (parentNoDrag && bar.contains(parentNoDrag)) continue;
    const rect = control.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      noDragRects.push(rect);
    }
  }
  return buildWorkspaceDragGeometry(frameRect, barRect, noDragRects);
}

/** Mirrors the active workspace iframe's top bar drag region onto the top-level document so Electron/Chromium
 *  honors native window dragging, double-click maximize, and Windows/macOS snapping while passing all pointer
 *  events cleanly through to the iframe underneath. */
export function WorkspaceDragProxy({ frame }: { frame: HTMLIFrameElement | null }) {
  const desktop = useDesktop();
  const [geometry, setGeometry] = useState<WorkspaceDragGeometry | null>(null);

  useEffect(() => {
    if (!desktop || !frame) {
      setGeometry(null);
      return;
    }

    let disposed = false;
    let rafId: number | null = null;
    let barObserver: MutationObserver | null = null;
    let bodyObserver: MutationObserver | null = null;
    let bootstrapObserver: MutationObserver | null = null;
    let resizeObserver: ResizeObserver | null = null;
    let observedDoc: Document | null = null;
    let observedBar: HTMLElement | null = null;
    let observedBarChildren = new Set<Element>();

    const clearFrameObservers = () => {
      barObserver?.disconnect();
      barObserver = null;
      bodyObserver?.disconnect();
      bodyObserver = null;
      bootstrapObserver?.disconnect();
      bootstrapObserver = null;
      resizeObserver?.disconnect();
      resizeObserver = null;
      observedDoc = null;
      observedBar = null;
      observedBarChildren.clear();
    };

    const syncBarChildrenResize = (bar: HTMLElement) => {
      if (!resizeObserver) return;
      const currentChildren = new Set<Element>(Array.from(bar.children));
      for (const prev of observedBarChildren) {
        if (!currentChildren.has(prev)) resizeObserver.unobserve(prev);
      }
      for (const child of currentChildren) {
        if (!observedBarChildren.has(child)) resizeObserver.observe(child);
      }
      observedBarChildren = currentChildren;
    };

    const attachFrameObservers = () => {
      let doc: Document | null = null;
      try {
        doc = frame.contentDocument;
      } catch {
        clearFrameObservers();
        return;
      }
      if (!doc || !doc.body) {
        clearFrameObservers();
        return;
      }
      if (doc !== observedDoc) {
        clearFrameObservers();
        observedDoc = doc;
        bodyObserver = new MutationObserver(() => scheduleSync());
        bodyObserver.observe(doc.body, {
          childList: true,
          attributes: true,
          attributeFilter: ["data-scroll-locked"],
        });
        resizeObserver = new ResizeObserver(() => scheduleSync());
        resizeObserver.observe(frame);
      }

      const bar = doc.querySelector<HTMLElement>(".talyx-topbar[data-desktop]");
      if (bar && bar !== observedBar) {
        bootstrapObserver?.disconnect();
        bootstrapObserver = null;
        barObserver?.disconnect();
        if (observedBar && resizeObserver) {
          resizeObserver.unobserve(observedBar);
          for (const child of observedBarChildren) resizeObserver.unobserve(child);
          observedBarChildren.clear();
        }
        observedBar = bar;
        barObserver = new MutationObserver(() => {
          if (observedBar) syncBarChildrenResize(observedBar);
          scheduleSync();
        });
        barObserver.observe(bar, {
          childList: true,
          subtree: true,
          attributes: true,
          attributeFilter: ["class", "style", "hidden", "data-desktop", "data-dragging-tabs", "data-state"],
        });
        resizeObserver?.observe(bar);
        syncBarChildrenResize(bar);
      } else if (!bar && !bootstrapObserver) {
        if (observedBar && resizeObserver) {
          resizeObserver.unobserve(observedBar);
          for (const child of observedBarChildren) resizeObserver.unobserve(child);
          observedBarChildren.clear();
        }
        observedBar = null;
        barObserver?.disconnect();
        barObserver = null;
        const rootTarget = doc.getElementById("root") ?? doc.body;
        bootstrapObserver = new MutationObserver(() => scheduleSync());
        bootstrapObserver.observe(rootTarget, { childList: true, subtree: true });
      }
    };

    const syncNow = () => {
      if (disposed) return;
      attachFrameObservers();
      const next = measureWorkspaceFrameDrag(frame, document);
      setGeometry(prev => (sameDragGeometry(prev, next) ? prev : next));
    };

    const scheduleSync = () => {
      if (disposed || rafId !== null) return;
      rafId = window.requestAnimationFrame(() => {
        rafId = null;
        syncNow();
      });
    };

    const topBodyObserver = new MutationObserver((records) => {
      // Ignore our own drag proxy DOM updates inside #root; only react to top-level overlay/body changes.
      const relevant = records.some(record => {
        if (record.type === "attributes") return true;
        for (const node of [...record.addedNodes, ...record.removedNodes]) {
          if (node instanceof Element && node.hasAttribute("data-talyx-drag-proxy")) continue;
          return true;
        }
        return false;
      });
      if (relevant) scheduleSync();
    });
    topBodyObserver.observe(document.body, {
      childList: true,
      attributes: true,
      attributeFilter: ["data-scroll-locked"],
    });

    const onFrameLoad = () => {
      clearFrameObservers();
      scheduleSync();
    };
    const onResize = () => scheduleSync();

    frame.addEventListener("load", onFrameLoad);
    window.addEventListener("resize", onResize);
    const stopWindowState = desktop.onWindowStateChanged(() => scheduleSync());

    syncNow();

    return () => {
      disposed = true;
      if (rafId !== null) window.cancelAnimationFrame(rafId);
      frame.removeEventListener("load", onFrameLoad);
      window.removeEventListener("resize", onResize);
      stopWindowState();
      topBodyObserver.disconnect();
      clearFrameObservers();
    };
  }, [desktop, frame]);

  if (!desktop || !geometry) return null;

  return <div data-talyx-drag-proxy="" aria-hidden="true">
    <div
      className="talyx-iframe-drag-bar"
      style={{
        left: `${geometry.bar.left}px`,
        top: `${geometry.bar.top}px`,
        width: `${geometry.bar.width}px`,
        height: `${geometry.bar.height}px`,
      }}
    />
    {geometry.cutouts.map((cutout, index) => (
      <div
        key={index}
        className="talyx-iframe-drag-cutout"
        style={{
          left: `${cutout.left}px`,
          top: `${cutout.top}px`,
          width: `${cutout.width}px`,
          height: `${cutout.height}px`,
        }}
      />
    ))}
  </div>;
}
