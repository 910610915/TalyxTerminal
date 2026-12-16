import { useLayoutEffect, useRef } from "react";
import type { ModuleContext } from "./linkage";

type Handler = () => boolean;
type Layer = "page" | "section" | "detail" | "overlay";
const layers: Layer[] = ["overlay", "detail", "section", "page"];

// Resolve one destination in the active panel. Mount order alone is not enough: a parent
// effect may register after its child, and a detail can be mounted inside a split view.
export class BackTargets {
  private entries = new Set<{ panel: string; layer: Layer; handle: Handler }>();

  add(panel: string, layer: Layer, handle: Handler) {
    const entry = { panel, layer, handle };
    this.entries.add(entry);
    return () => { this.entries.delete(entry); };
  }

  back(panel: string) {
    const candidates = Array.from(this.entries).reverse().filter(item => item.panel === panel);
    return layers.some(layer => candidates.some(item => item.layer === layer && item.handle()));
  }
}

const targets = new BackTargets();
let listeners = 0;
function route(event: Event) {
  if (!event.defaultPrevented && targets.back((event as CustomEvent<string>).detail)) event.preventDefault();
}

/** Send local buttons through the same dispatcher as the workspace shortcut. */
export function requestPanelBack(ctx: ModuleContext) {
  const id = ctx.panelRef?.panelId;
  return !!id && !window.dispatchEvent(new CustomEvent("talyx:panel-back", {cancelable: true, detail: id}));
}

/** Returning false lets a parent page handle Back. Never put editing state in navigation history. */
export function usePanelBack(ctx: ModuleContext | null, handle: Handler, layer: Layer = "page") {
  const id = ctx?.panelRef?.panelId;
  const latest = useRef(handle);
  useLayoutEffect(() => { latest.current = handle; });
  useLayoutEffect(() => {
    if (!id) return;
    const remove = targets.add(id, layer, () => latest.current());
    if (++listeners === 1) window.addEventListener("talyx:panel-back", route);
    return () => {
      remove();
      if (--listeners === 0) window.removeEventListener("talyx:panel-back", route);
    };
  }, [id, layer]);
}
