import { t } from "../i18n";
/* The floating favorite-tools toolbar: the drawing tools starred in the drawing toolbar, in the user's own order. Its
   handle moves it: the place and whether it is shown are kept in the panel's layout (beside lockedCharts), so a reopened
   panel and a restarted program keep them; setUi keeps the layout in step. Pressing a tool and dragging it sideways
   previews the new order locally and commits to the layout on drop only if the order changed; a press without movement
   arms the tool. */
import { useEffect, useRef, useState, type PointerEvent as ReactPointerEvent } from "react";
import { TxButton, TxTooltip } from "@talyx/sdk";
import { OVERLAY_TOOL_REGISTRY, overlayTool, type OverlayType } from "../drawings/registry";
import { DEFAULT_FAVORITES, DEFAULT_FAVORITE_TOOLS, setLayout, setUi, useStore } from "../store";
import { ChartGlyph, DrawingToolGlyph } from "./icons";
import { clampFloatingBar, useFloatingBarPosition } from "./floatingBar";

/** A press that travels this far (either way) is a drag, not a click: below it the tool is armed. */
export const DRAG_THRESHOLD = 6;

/** Whether a saved favorite is still a drawing tool this build knows (a tool removed from the registry leaves its id). */
export function isOverlayTool(id: string): id is OverlayType {
  return OVERLAY_TOOL_REGISTRY.some(tool => tool.id === id);
}

/** The favorite list with `tool` moved to `target` places among the other tools; everything else keeps its order. */
export function reorderFavorites(order: string[], tool: string, target: number): string[] {
  if (!order.includes(tool)) return order;
  const rest = order.filter(item => item !== tool);
  const place = Math.max(0, Math.min(rest.length, target));
  return [...rest.slice(0, place), tool, ...rest.slice(place)];
}

/** Where a tool dropped at `pointerX` goes: how many OTHER tools' centres the pointer has passed. */
export function favoriteDropIndex(items: { id: string; center: number }[], tool: string, pointerX: number): number {
  return items.reduce((count, item) => count + (item.id !== tool && pointerX > item.center ? 1 : 0), 0);
}

/** The tools the floating bar shows: the favorites this build still knows, or none while it is hidden. */
export function favoriteToolsOf(favorites: string[] | undefined, ui: { hidden: boolean }): OverlayType[] {
  return ui.hidden ? [] : (favorites ?? DEFAULT_FAVORITES.drawingTools).filter(isOverlayTool);
}

/** A floating bar kept inside the room it has: its top-left leaves the chart area only when the bar is bigger than it. */
export const clampFavoriteTools = clampFloatingBar;

export function FavoriteTools({ panelId }: { panelId: string }) {
  const favorites = useStore(state => state.layouts[panelId]?.favorites?.drawingTools);
  const armed = useStore(state => state.ui[panelId]?.tool ?? null);
  const ui = useStore(state => state.ui[panelId]?.favoriteTools) ?? DEFAULT_FAVORITE_TOOLS;
  const root = useRef<HTMLDivElement>(null);
  const slots = useRef<HTMLDivElement>(null);
  const suppressClick = useRef(false);
  const suppressTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const reorderCleanup = useRef<(() => void) | null>(null);
  const [dragging, setDragging] = useState<string | null>(null);
  const [previewOrder, setPreviewOrder] = useState<string[] | null>(null);

  const tools = favoriteToolsOf(previewOrder ?? favorites, ui);
  const { position, moving, startMove } = useFloatingBarPosition({
    barRef: root,
    active: tools.length > 0,
    savedPosition: { x: ui.x, y: ui.y },
    onCommit: next => setUi(panelId, { favoriteTools: { hidden: ui.hidden, x: next.x, y: next.y } }),
  });

  useEffect(() => () => {
    reorderCleanup.current?.();
    reorderCleanup.current = null;
    if (suppressTimer.current !== null) {
      clearTimeout(suppressTimer.current);
      suppressTimer.current = null;
    }
  }, []);

  if (!tools.length) return null;
  const placed = position ?? ui;

  /** The tool buttons' centres right now: the geometry a reorder is measured against. */
  const centres = (): { id: string; center: number }[] => {
    const bar = slots.current;
    if (!bar) return [];
    return [...bar.querySelectorAll<HTMLElement>("[data-tool]")].map(element => {
      const rect = element.getBoundingClientRect();
      return { id: element.dataset.tool!, center: rect.left + rect.width / 2 };
    });
  };

  const startReorder = (event: ReactPointerEvent<HTMLButtonElement>, tool: OverlayType) => {
    if (event.button !== 0) return;
    reorderCleanup.current?.();
    if (suppressTimer.current !== null) {
      clearTimeout(suppressTimer.current);
      suppressTimer.current = null;
    }
    suppressClick.current = false;
    const measured = centres();
    if (!measured.length) return;
    const originalOrder = [...(favorites ?? DEFAULT_FAVORITES.drawingTools)];
    const startX = event.clientX, startY = event.clientY;
    let dragged = false, lastOrder = originalOrder;
    const markSuppressClick = () => {
      suppressClick.current = true;
      suppressTimer.current = setTimeout(() => {
        suppressTimer.current = null;
        suppressClick.current = false;
      }, 0);
    };
    const detach = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", finish);
      window.removeEventListener("pointercancel", cancel);
      if (reorderCleanup.current === detach) reorderCleanup.current = null;
    };
    const move = (moveEvent: PointerEvent) => {
      const dx = moveEvent.clientX - startX, dy = moveEvent.clientY - startY;
      if (!dragged && Math.abs(dx) < DRAG_THRESHOLD && Math.abs(dy) < DRAG_THRESHOLD) return;
      if (!dragged) { dragged = true; setDragging(tool); }
      const next = reorderFavorites(originalOrder, tool, favoriteDropIndex(measured, tool, moveEvent.clientX));
      if (next.join("\n") === lastOrder.join("\n")) return;
      lastOrder = next;
      setPreviewOrder(next);
    };
    const finish = () => {
      detach();
      setDragging(null);
      setPreviewOrder(null);
      if (dragged) markSuppressClick();
      if (lastOrder.join("\n") !== originalOrder.join("\n")) {
        setLayout(panelId, layout => ({
          ...layout,
          favorites: { ...layout.favorites, drawingTools: lastOrder },
        }));
      }
    };
    const cancel = () => {
      detach();
      setDragging(null);
      setPreviewOrder(null);
      if (dragged) markSuppressClick();
    };
    reorderCleanup.current = detach;
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", finish);
    window.addEventListener("pointercancel", cancel);
  };

  return <div ref={root} className="chart-favtools tx-glass" role="toolbar" aria-label={t("Favorite tools")}
    data-dragging={dragging || moving ? "" : undefined}
    style={{ left: placed.x, top: placed.y }} onPointerDown={startMove}>
    <span className="chart-ft-handle" title={t("Drag to move")} aria-hidden="true"><ChartGlyph name="grip" /></span>
    <div ref={slots} className="chart-ft-tools">
      {tools.map(tool => <span key={tool} data-tool={tool} className="chart-ft-slot" data-dragging={dragging === tool ? "" : undefined}>
        <TxTooltip label={overlayTool(tool).label}>
          <TxButton variant="tool" size="sm" aria-pressed={armed === tool} aria-label={overlayTool(tool).label}
            onPointerDown={event => startReorder(event, tool)}
            onClick={() => { if (suppressClick.current) { suppressClick.current = false; return; } setUi(panelId, { tool: armed === tool ? null : tool }); }}>
            <DrawingToolGlyph type={tool} />
          </TxButton>
        </TxTooltip>
      </span>)}
    </div>
  </div>;
}
