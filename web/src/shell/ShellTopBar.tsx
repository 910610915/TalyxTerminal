import { t } from "./i18n";
import { type PointerEvent, type ReactNode, type WheelEvent, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { TxButton, TxIcon, TxMenu, TxTooltip, TxTooltipProvider, type TxMenuItem } from "@talyx/sdk";
import { PlatformControls, ShellStatusStrip } from "./PlatformControls";
import { UpdateNotice } from "./UpdateNotice";
import { useDesktop, useWindowMaximized, type ShellAttention, type ShellWorkspaceTab } from "./shellChrome";
import { pressBelongsToBar } from "./titleBarPress";
import type { TalyxDesktop } from "../../../host/desktop/preload";
import logoMark from "./assets/talyx-logo-round.png";
import "./WorkspaceShell.css";
import "./ShellTopBar.css";

/* The top bar. In a workspace it is the window's title bar: the TALYX mark, the open workspaces, "+", the settings
   gear, and the window's own minimize, maximize and close. Home, Workspaces and Community have the same bar
   with the three places instead. Parts come from the component library; the capsules reuse the library's pill switch
   (its classes and values) because the workspaces also carry a state mark, which the library part does not. */

/** The TALYX mark. Hovering it opens the library menu with Home and Community; a module that couldn't start lights
    an orange dot on the mark and gets its own row, which lands on that module in Community's Installed. */
function ShellLogo({ attention, places, onHome, onCommunity, onFault }: {
  attention: ShellAttention[];
  /** Home and Community rows; the Home bar already has them in its navigation. */
  places: boolean;
  onHome: () => void;
  onCommunity: () => void;
  onFault: (item: ShellAttention) => void;
}) {
  const failing = attention.length > 0;
  const mark = <span className="talyx-logo" data-fault={failing || undefined}
    aria-label={failing ? t("TALYX, a module couldn't start") : "TALYX-Fork"} role={places || failing ? undefined : "img"}>
    <img src={logoMark} alt="" draggable={false} />
    {failing && <span className="talyx-logo-dot" aria-hidden="true" />}
  </span>;
  const faults: TxMenuItem[] = attention.slice(0, 3).map((item, index) => ({
    id: `fault-${item.id}`, label: t("{title} couldn't start", { title: item.title }), tone: "danger",
    separated: places && index === 0, onSelect: () => onFault(item),
  }));
  const items: TxMenuItem[] = [
    ...(places ? [{ id: "home", label: t("Home"), onSelect: onHome }, { id: "community", label: t("Community"), onSelect: onCommunity }] : []),
    ...faults,
  ];
  if (!items.length) return mark;
  return <TxMenu label="TALYX-Fork" openOnHover items={items}
    trigger={<button type="button" className="talyx-logo-trigger" aria-label={failing ? t("TALYX, a module couldn't start") : "TALYX-Fork"}>{mark}</button>} />;
}


/** Guards horizontal wheel handlers against React synthetic events bubbling out of portalled popovers/menus. */
export function isOwnWheelTarget(event: { currentTarget: EventTarget | null; target: EventTarget | null }): boolean {
  return event.currentTarget instanceof Node && event.target instanceof Node && event.currentTarget.contains(event.target);
}

/** Slides the workspaces sideways when they don't fit, without a native scroll (so no scroll bar or scroll hint shows);
    the clipped side fades. */
function useSlidingRow(currentId: string | null, count: number) {
  const clip = useRef<HTMLDivElement>(null), track = useRef<HTMLDivElement>(null);
  const [offset, setOffset] = useState(0);
  const [room, setRoom] = useState(0);
  useLayoutEffect(() => {
    const measure = () => setRoom(Math.max(0, (track.current?.scrollWidth ?? 0) - (clip.current?.clientWidth ?? 0)));
    measure();
    const observer = new ResizeObserver(measure);
    if (clip.current) observer.observe(clip.current);
    if (track.current) observer.observe(track.current);
    return () => observer.disconnect();
  }, [count]);
  // Keeps the current workspace in view.
  useLayoutEffect(() => {
    const button = track.current?.querySelector<HTMLElement>("[aria-pressed='true']"), width = clip.current?.clientWidth ?? 0;
    if (!button || !width) return;
    setOffset(value => Math.min(Math.max(value, button.offsetLeft + button.offsetWidth - width), button.offsetLeft));
  }, [currentId, room]);
  const shown = Math.min(Math.max(offset, 0), room);
  return {
    clip, track, offset: shown, room,
    nudge: (delta: number) => { if (delta && room) setOffset(value => Math.min(Math.max(value + delta, 0), room)); },
    fade: room > 0 ? `${shown > 0 ? "start" : ""} ${shown < room ? "end" : ""}`.trim() || undefined : undefined,
    onWheel: (event: WheelEvent<HTMLDivElement>) => {
      if (!isOwnWheelTarget(event)) return;
      const delta = event.deltaX || event.deltaY;
      if (delta && room) setOffset(Math.min(Math.max(shown + delta, 0), room));
    },
  };
}

const WORKSPACE_DRAG_THRESHOLD = 5;

/** Computes the reordered tab IDs when dragging `draggingId` horizontally past sibling midpoints. */
export function reorderWorkspaceTabIds(
  draggingId: string,
  otherIds: readonly string[],
  otherMidpoints: readonly number[],
  clientX: number,
): string[] {
  let targetIndex = 0;
  for (let i = 0; i < otherMidpoints.length; i++) {
    if (clientX > otherMidpoints[i]) targetIndex = i + 1;
  }
  const next = [...otherIds];
  next.splice(targetIndex, 0, draggingId);
  return next;
}

/** One workspace in the row. The tooltip only says something the tab can't: the whole name when it is cut, or what
    its mark means. */
function WorkspaceTab({ tab, current, dragging, draggingAny, onSelect, onMenu, onContextMenu, onCloseTab, onDragPointerDown, shouldSuppressClick }: {
  tab: ShellWorkspaceTab;
  current: boolean;
  dragging?: boolean;
  draggingAny?: boolean;
  onSelect: (tab: ShellWorkspaceTab) => void;
  onMenu?: (anchor: HTMLElement) => void;
  onContextMenu?: (tab: ShellWorkspaceTab, point: { x: number; y: number }, anchor: HTMLElement) => void;
  onCloseTab?: (tab: ShellWorkspaceTab) => void;
  onDragPointerDown?: (tab: ShellWorkspaceTab, event: PointerEvent<HTMLButtonElement>) => void;
  shouldSuppressClick?: () => boolean;
}) {
  const name = useRef<HTMLSpanElement>(null);
  const [cut, setCut] = useState(false);
  useLayoutEffect(() => { const span = name.current; setCut(Boolean(span && span.scrollWidth > span.clientWidth)); }, [tab.name, current]);
  const label = tab.running
    ? t("{name} · Running", { name: tab.name })
    : tab.dirty
      ? t("{name} · Unsaved changes", { name: tab.name })
      : tab.name;
  const button = <button type="button" className="talyx-ws-tab" data-workspace-id={tab.id} data-dragging={dragging || undefined}
    aria-pressed={current} aria-haspopup={current && onMenu ? "menu" : undefined}
    aria-label={label} data-dirty={tab.dirty || undefined}
    onPointerDown={event => onDragPointerDown?.(tab, event)}
    onClick={event => {
      if (shouldSuppressClick?.()) { event.preventDefault(); return; }
      if (current) onMenu?.(event.currentTarget); else onSelect(tab);
    }}
    onMouseDown={event => { if (event.button === 1 && onCloseTab) event.preventDefault(); }}
    onAuxClick={event => { if (event.button === 1 && onCloseTab) { event.preventDefault(); onCloseTab(tab); } }}
    onContextMenu={event => {
      if (onContextMenu) {
        event.preventDefault();
        const rect = event.currentTarget.getBoundingClientRect();
        const point = event.clientX === 0 && event.clientY === 0
          ? { x: Math.round(rect.left), y: Math.round(rect.bottom + 6) }
          : { x: event.clientX, y: event.clientY };
        onContextMenu(tab, point, event.currentTarget);
        return;
      }
      if (!current || !onMenu) return;
      event.preventDefault();
      onMenu(event.currentTarget);
    }}>
    <span ref={name} className="talyx-ws-name">{tab.name}</span>
    {tab.running
      ? <span className="talyx-ws-mark" data-status="running" aria-hidden="true" />
      : tab.dirty && <span className="talyx-ws-mark" data-status="dirty" aria-hidden="true" />}
    {current && onMenu && <TxIcon name="chevron-down" className="talyx-ws-caret" />}
  </button>;
  return !draggingAny && (tab.running || tab.dirty || cut) ? <TxTooltip label={label}>{button}</TxTooltip> : button;
}

/** The open workspaces as the library's pill switch, "+" its last item. The current one opens its menu; a name is
    followed by a spinner while something runs there. */
function WorkspaceRow({ tabs, currentId, onSelect, onReorder, onMenu, onContextMenu, onCloseTab, add }: {
  tabs: ShellWorkspaceTab[];
  currentId: string | null;
  onSelect: (tab: ShellWorkspaceTab) => void;
  onReorder?: (workspaceIds: string[]) => void;
  onMenu?: (anchor: HTMLElement) => void;
  onContextMenu?: (tab: ShellWorkspaceTab, point: { x: number; y: number }, anchor: HTMLElement) => void;
  onCloseTab?: (tab: ShellWorkspaceTab) => void;
  add?: ReactNode;
}) {
  const row = useSlidingRow(currentId, tabs.length);
  const [draggingId, setDraggingId] = useState<string | null>(null);
  const [draftOrder, setDraftOrder] = useState<string[] | null>(null);
  const suppressClick = useRef(false);
  const suppressTimer = useRef<number | null>(null);
  const teardownDrag = useRef<(() => void) | null>(null);
  const pendingFlip = useRef<{ draggedId: string; rects: Map<string, number> } | null>(null);
  const dragSession = useRef<{
    id: string;
    pointerId: number;
    anchorX: number;
    lastClientX: number;
    baseSlotLeft: number;
    minOffset: number;
    maxOffset: number;
    dragging: boolean;
    initialOrder: string[];
    order: string[];
    el: HTMLButtonElement | null;
  } | null>(null);
  const latestOnReorder = useRef(onReorder);
  latestOnReorder.current = onReorder;

  useEffect(() => () => {
    teardownDrag.current?.();
    if (suppressTimer.current !== null) window.clearTimeout(suppressTimer.current);
  }, []);

  const displayedTabs = useMemo(() => {
    if (!draftOrder) return tabs;
    const byId = new Map(tabs.map(tab => [tab.id, tab]));
    const ordered: ShellWorkspaceTab[] = [];
    for (const id of draftOrder) {
      const found = byId.get(id);
      if (found) { ordered.push(found); byId.delete(id); }
    }
    for (const rest of byId.values()) ordered.push(rest);
    return ordered;
  }, [tabs, draftOrder]);

  useLayoutEffect(() => {
    const flip = pendingFlip.current;
    pendingFlip.current = null;
    const trackEl = row.track.current;
    if (!flip || !trackEl) return;
    const reduced = typeof window !== "undefined" && window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    const elements = Array.from(trackEl.querySelectorAll<HTMLButtonElement>(".talyx-ws-tab"));
    const animated: HTMLButtonElement[] = [];
    for (const el of elements) {
      const id = el.dataset.workspaceId;
      if (!id) continue;
      const prevLeft = flip.rects.get(id);
      if (prevLeft === undefined) continue;
      if (id === flip.draggedId) {
        const session = dragSession.current;
        if (session && session.id === id) {
          const newSlotLeft = el.offsetLeft;
          const slotDelta = newSlotLeft - session.baseSlotLeft;
          session.baseSlotLeft = newSlotLeft;
          session.anchorX += slotDelta;
          session.minOffset = -newSlotLeft;
          session.maxOffset = Math.max(0, trackEl.scrollWidth - (newSlotLeft + el.offsetWidth));
          const dx = Math.max(session.minOffset, Math.min(session.maxOffset, session.lastClientX - session.anchorX));
          el.style.transition = "none";
          el.style.transform = `translate3d(${dx}px, 0, 0)`;
        }
        continue;
      }
      if (reduced) continue;
      const newLeft = el.getBoundingClientRect().left;
      const delta = prevLeft - newLeft;
      if (Math.abs(delta) < 0.5) continue;
      el.style.transition = "none";
      el.style.transform = `translate3d(${delta}px, 0, 0)`;
      animated.push(el);
    }
    if (animated.length > 0) {
      void trackEl.offsetWidth;
      for (const el of animated) {
        el.style.transition = "";
        el.style.transform = "";
      }
    }
  }, [displayedTabs, row.track]);

  const markSuppressClick = () => {
    suppressClick.current = true;
    if (suppressTimer.current !== null) window.clearTimeout(suppressTimer.current);
    suppressTimer.current = window.setTimeout(() => {
      suppressClick.current = false;
      suppressTimer.current = null;
    }, 0);
  };

  const shouldSuppressClick = () => {
    if (!suppressClick.current) return false;
    suppressClick.current = false;
    if (suppressTimer.current !== null) {
      window.clearTimeout(suppressTimer.current);
      suppressTimer.current = null;
    }
    return true;
  };

  const handleDragPointerDown = (tab: ShellWorkspaceTab, event: PointerEvent<HTMLButtonElement>) => {
    if (!latestOnReorder.current || tabs.length < 2 || event.button !== 0) return;
    teardownDrag.current?.();
    const initialOrder = tabs.map(item => item.id);
    const targetEl = event.currentTarget;
    const state = {
      id: tab.id,
      pointerId: event.pointerId,
      anchorX: event.clientX,
      lastClientX: event.clientX,
      baseSlotLeft: targetEl.getBoundingClientRect().left,
      minOffset: -Infinity,
      maxOffset: Infinity,
      dragging: false,
      initialOrder,
      order: initialOrder,
      el: targetEl,
    };
    dragSession.current = state;

    const resetTransform = (animateSettle: boolean) => {
      const el = state.el;
      if (!el) return;
      if (animateSettle && !(typeof window !== "undefined" && window.matchMedia?.("(prefers-reduced-motion: reduce)").matches)) {
        el.style.transition = "";
        el.style.transform = "";
      } else {
        el.style.transition = "none";
        el.style.transform = "";
        void el.offsetWidth;
        el.style.transition = "";
      }
    };

    const cleanup = (animateSettle = false) => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onCancel);
      window.removeEventListener("keydown", onKeyDown);
      if (state.el?.hasPointerCapture?.(state.pointerId)) {
        try { state.el.releasePointerCapture(state.pointerId); } catch { /* ignore */ }
      }
      resetTransform(animateSettle);
      if (dragSession.current === state) dragSession.current = null;
      teardownDrag.current = null;
      setDraggingId(null);
      setDraftOrder(null);
    };

    const onMove = (moveEvent: globalThis.PointerEvent) => {
      if (moveEvent.pointerId !== state.pointerId) return;
      state.lastClientX = moveEvent.clientX;
      if (!state.dragging) {
        if (Math.abs(moveEvent.clientX - state.anchorX) < WORKSPACE_DRAG_THRESHOLD) return;
        state.dragging = true;
        try { state.el?.setPointerCapture?.(state.pointerId); } catch { /* ignore */ }
        const trackEl = row.track.current;
        if (trackEl && state.el) {
          state.baseSlotLeft = state.el.offsetLeft;
          state.minOffset = -state.baseSlotLeft;
          state.maxOffset = Math.max(0, trackEl.scrollWidth - (state.baseSlotLeft + state.el.offsetWidth));
        }
        setDraggingId(state.id);
        setDraftOrder(state.order);
      }
      if (row.room > 0 && row.clip.current) {
        const clipRect = row.clip.current.getBoundingClientRect();
        if (moveEvent.clientX < clipRect.left + 28) row.nudge(-16);
        else if (moveEvent.clientX > clipRect.right - 28) row.nudge(16);
      }
      const trackEl = row.track.current;
      if (!trackEl || !state.el) return;
      const dx = Math.max(state.minOffset, Math.min(state.maxOffset, moveEvent.clientX - state.anchorX));
      state.el.style.transition = "none";
      state.el.style.transform = `translate3d(${dx}px, 0, 0)`;

      const trackLeft = trackEl.getBoundingClientRect().left;
      const siblings = Array.from(trackEl.querySelectorAll<HTMLElement>(".talyx-ws-tab"))
        .filter(el => el.dataset.workspaceId && el.dataset.workspaceId !== state.id);
      const otherIds = siblings.map(el => el.dataset.workspaceId!);
      const otherMidpoints = siblings.map(el => trackLeft + el.offsetLeft + el.offsetWidth / 2);
      const nextOrder = reorderWorkspaceTabIds(state.id, otherIds, otherMidpoints, moveEvent.clientX);
      if (nextOrder.length !== state.order.length || nextOrder.some((id, index) => id !== state.order[index])) {
        const rects = new Map<string, number>();
        for (const el of trackEl.querySelectorAll<HTMLElement>(".talyx-ws-tab")) {
          if (el.dataset.workspaceId) rects.set(el.dataset.workspaceId, el.getBoundingClientRect().left);
        }
        pendingFlip.current = { draggedId: state.id, rects };
        state.order = nextOrder;
        setDraftOrder(nextOrder);
      }
    };

    const onUp = (upEvent: globalThis.PointerEvent) => {
      if (upEvent.pointerId !== state.pointerId) return;
      const wasDragging = state.dragging;
      const finalOrder = state.order;
      const changed = wasDragging && finalOrder.some((id, index) => id !== state.initialOrder[index]);
      cleanup(wasDragging);
      if (wasDragging) markSuppressClick();
      if (changed) latestOnReorder.current?.(finalOrder);
    };

    const onCancel = (cancelEvent: globalThis.PointerEvent) => {
      if (cancelEvent.pointerId !== state.pointerId) return;
      const wasDragging = state.dragging;
      cleanup(false);
      if (wasDragging) markSuppressClick();
    };

    const onKeyDown = (keyEvent: globalThis.KeyboardEvent) => {
      if (keyEvent.key !== "Escape") return;
      const wasDragging = state.dragging;
      cleanup(false);
      if (wasDragging) markSuppressClick();
    };

    teardownDrag.current = () => cleanup(false);
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onCancel);
    window.addEventListener("keydown", onKeyDown);
  };

  return <div className="tx-seg talyx-capsule talyx-ws-row" role="group" aria-label={t("Open workspaces")} data-size="md" data-variant="pill"
    data-dragging-tabs={draggingId !== null || undefined}>
    <div ref={row.clip} className="talyx-ws-clip" data-fade={row.fade} onWheel={row.onWheel}>
      <div ref={row.track} className="talyx-ws-track" style={{ transform: `translateX(${-row.offset}px)` }}>
        {displayedTabs.map(tab => <WorkspaceTab key={tab.id} tab={tab} current={tab.id === currentId}
          dragging={tab.id === draggingId} draggingAny={draggingId !== null}
          onSelect={onSelect} onMenu={onMenu} onContextMenu={onContextMenu} onCloseTab={onCloseTab}
          onDragPointerDown={handleDragPointerDown} shouldSuppressClick={shouldSuppressClick} />)}
      </div>
    </div>
    {add}
  </div>;
}

/** Minimize, maximize (restore), close. The desktop window has no system title bar; these are the shell's own. Close
    is the system's close: the window goes to the tray. */
function WindowControls({ desktop, maximized }: { desktop: TalyxDesktop; maximized: boolean }) {
  return <div className="talyx-window-controls" role="group" aria-label={t("Window")}>
    <button type="button" className="talyx-window-btn" aria-label={t("Minimize")} title={t("Minimize")} onClick={() => void desktop.minimizeWindow()}>
      <svg viewBox="0 0 10 10" aria-hidden="true"><path d="M0 5.5h10" /></svg>
    </button>
    <button type="button" className="talyx-window-btn" aria-label={maximized ? t("Restore") : t("Maximize")} title={maximized ? t("Restore") : t("Maximize")}
      onClick={() => void desktop.toggleMaximizeWindow()}>
      {maximized
        ? <svg viewBox="0 0 10 10" aria-hidden="true"><rect x=".5" y="2.5" width="7" height="7" rx="1" /><path d="M2.5 2.5V1.5a1 1 0 0 1 1-1h5a1 1 0 0 1 1 1v5a1 1 0 0 1-1 1h-1" /></svg>
        : <svg viewBox="0 0 10 10" aria-hidden="true"><rect x=".5" y=".5" width="9" height="9" rx="1" /></svg>}
    </button>
    <button type="button" className="talyx-window-btn" data-close="" aria-label={t("Close")} title={t("Close")} onClick={() => void desktop.closeWindow()}>
      <svg viewBox="0 0 10 10" aria-hidden="true"><path d="M.5.5l9 9M9.5.5l-9 9" /></svg>
    </button>
  </div>;
}

/** Settings, with an orange dot while a module reports an error (listed in Settings under "Needs attention"). */
function SettingsGear({ alert }: { alert: boolean }) {
  return <span className="talyx-gear" data-alert={alert || undefined}>
    <PlatformControls />
    {alert && <span className="talyx-gear-dot" aria-hidden="true" />}
  </span>;
}

function BarEnd({ settingsAlert, desktop, maximized }: { settingsAlert: boolean; desktop: TalyxDesktop | undefined; maximized: boolean }) {
  return <div className="talyx-topbar-end">
    <ShellStatusStrip />
    <UpdateNotice />
    <SettingsGear alert={settingsAlert} />
    {desktop && <>
      <span className="talyx-topbar-divider" aria-hidden="true" />
      <WindowControls desktop={desktop} maximized={maximized} />
    </>}
  </div>;
}

/** On the desktop the bar is the window's title bar: pressing its empty space moves the window (Windows snaps it at
    the screen's edges), a double press maximizes or restores, and its top edge resizes the window. */
function useTitleBar(desktop: TalyxDesktop | undefined) {
  const last = useRef({ time: 0, x: 0, y: 0 });
  const onPointerDown = (event: PointerEvent<HTMLElement>) => {
    if (!desktop || event.button !== 0 || !(event.target instanceof Element)) return;
    // A dialog opened from this bar portals its content to the body, but React still bubbles its pointer events here:
    // pressing or dragging that dialog must not drag the native window (which restores a maximized window).
    if (!pressBelongsToBar(event.currentTarget, event.target)) return;
    if (event.target.closest("button, a, input, [role='group'], [role='menu'], .talyx-platform-controls, .talyx-window-edge")) return;
    const now = { time: event.timeStamp, x: event.clientX, y: event.clientY };
    const double = now.time - last.current.time < 500 && Math.abs(now.x - last.current.x) < 6 && Math.abs(now.y - last.current.y) < 6;
    last.current = double ? { time: 0, x: 0, y: 0 } : now;
    event.preventDefault();
    void (double ? desktop.toggleMaximizeWindow() : desktop.dragWindow());
  };
  return onPointerDown;
}

/** The window's top edge and corners, above the bar; a press there resizes the window. Not while maximized. */
function WindowEdges({ desktop }: { desktop: TalyxDesktop }) {
  return <>{(["top-left", "top", "top-right"] as const).map(edge => <span key={edge} className="talyx-window-edge" data-edge={edge} aria-hidden="true"
    onPointerDown={event => { if (event.button === 0) { event.preventDefault(); void desktop.resizeWindow(edge); } }} />)}</>;
}

/** The workspace's top bar. */
function BackButton({go}: {go?: () => void}) {
  return go ? <TxButton variant="quiet" size="sm" onClick={go} title={t("Go back (Alt+Left)")}>
    <TxIcon name="arrow-left" />{t("Back")}
  </TxButton> : null;
}

export function ShellTopBar({ onNavigateBack, tabs, currentId, attention, settingsAlert, onHome, onCommunity, onFault, onSelectWorkspace, onReorderWorkspaces, onWorkspaceMenu, onWorkspaceContextMenu, onCloseWorkspaceTab, addWorkspace }: {
  onNavigateBack?: () => void;
  tabs: ShellWorkspaceTab[];
  currentId: string | null;
  attention: ShellAttention[];
  settingsAlert: boolean;
  onHome: () => void;
  onCommunity: () => void;
  onFault: (item: ShellAttention) => void;
  onSelectWorkspace: (tab: ShellWorkspaceTab) => void;
  /** Commits a new horizontal order for the open workspace tabs after pointer drag. */
  onReorderWorkspaces?: (workspaceIds: string[]) => void;
  /** Opens the current workspace's menu under its tab. */
  onWorkspaceMenu?: (anchor: HTMLElement) => void;
  /** Opens a context menu for any workspace tab (current or inactive) at the pointer. */
  onWorkspaceContextMenu?: (tab: ShellWorkspaceTab, point: { x: number; y: number }, anchor: HTMLElement) => void;
  /** Closes a workspace tab directly (middle-click). */
  onCloseWorkspaceTab?: (tab: ShellWorkspaceTab) => void;
  /** The "+" after the workspaces: a new workspace or a saved one. */
  addWorkspace?: ReactNode;
}) {
  const desktop = useDesktop();
  const maximized = useWindowMaximized(desktop);
  const onPointerDown = useTitleBar(desktop);
  return <TxTooltipProvider>
    <header className="talyx-topbar" onPointerDown={onPointerDown}>
      {desktop && !maximized && <WindowEdges desktop={desktop} />}
      <ShellLogo attention={attention} places onHome={onHome} onCommunity={onCommunity} onFault={onFault} />
      <BackButton go={onNavigateBack} />
      <nav className="talyx-topbar-workspaces" aria-label={t("Workspaces")}>
        <WorkspaceRow tabs={tabs} currentId={currentId} onSelect={onSelectWorkspace} onReorder={onReorderWorkspaces} onMenu={onWorkspaceMenu} onContextMenu={onWorkspaceContextMenu} onCloseTab={onCloseWorkspaceTab} add={addWorkspace} />
      </nav>
      <div className="talyx-topbar-drag" aria-hidden="true" />
      <BarEnd settingsAlert={settingsAlert} desktop={desktop} maximized={maximized} />
    </header>
  </TxTooltipProvider>;
}

export type HomeBarTarget = "home" | "workspace" | "community";

/** Home, Workspaces and Community, and News as a place that isn't open yet. The same bar as a workspace's (height, mark, edges, right end), so going
    into a workspace doesn't move it; the places are the same glass capsule, centered. */
export function ShellHomeBar({ onNavigateBack, active, attention, settingsAlert, onNavigate, onFault }: {
  onNavigateBack?: () => void;
  active: HomeBarTarget | null;
  attention: ShellAttention[];
  settingsAlert: boolean;
  onNavigate: (target: HomeBarTarget) => void;
  onFault: (item: ShellAttention) => void;
}) {
  const desktop = useDesktop();
  const maximized = useWindowMaximized(desktop);
  const onPointerDown = useTitleBar(desktop);
  return <TxTooltipProvider>
    <header className="talyx-topbar" data-place="home" onPointerDown={onPointerDown}>
      {desktop && !maximized && <WindowEdges desktop={desktop} />}
      <div className="talyx-brand">
        <ShellLogo attention={attention} places={false} onHome={() => onNavigate("home")} onCommunity={() => onNavigate("community")} onFault={onFault} />
        <span className="talyx-wordmark" title="TALYX-Fork · TalyxTerminal 非官方衍生版">TALYX-Fork</span>
        <BackButton go={onNavigateBack} />
      </div>
      <nav className="tx-seg talyx-capsule talyx-places" aria-label={t("Primary navigation")} data-size="md" data-variant="pill">
        {([["home", t("Home")], ["workspace", t("Workspace")], ["community", t("Community")]] as const).map(([target, label]) =>
          <button type="button" key={target}
            aria-pressed={active === target} aria-current={active === target ? "page" : undefined} onClick={() => onNavigate(target)}>{label}</button>)}
        <button type="button" disabled>{t("News")}</button>
      </nav>
      <BarEnd settingsAlert={settingsAlert} desktop={desktop} maximized={maximized} />
    </header>
  </TxTooltipProvider>;
}