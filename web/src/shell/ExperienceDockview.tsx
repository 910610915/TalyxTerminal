import { useProduct } from "../productExtensions";
import { displayedPanelTitle } from "./workspaceSummary";
import { t } from "./i18n";
import { failure, TxTooltipProvider } from "@talyx/sdk";
import { type ReactNode, useCallback, useEffect, useRef } from "react";
import { type IDockviewReactProps, type DockviewGroupPanel, DockviewReact, type DockviewApi, type DockviewReadyEvent, type SerializedDockview } from "dockview-react";
import "dockview-react/dist/styles/dockview.css";
import "./ExperienceDockview.css";

import type { PanelArrangeInput, PanelLayoutInfo, PanelPosition } from "../kernel/registry";
import type { ShellPanel } from "./workspaceChanges";
import type { ShellModuleChoice } from "./shellChrome";
import { panelRects, planDrop, planResize, sameArrangement, type DropPlan, type DropTarget } from "./dockLayout";
import { arrangement, FREE, planFor, useDividers, usePanelDrag, withoutDeclaredMinimums } from "./dockDrag";
import { DockEmptyWatermark, DockGroupAdd, DockGroupRestore, DockModuleTab, DockPreviewContext, dockComponents, noTabMenu, talyxDockTheme } from "./dockParts";

export interface DockController {
  panelLayout(panelId: string): PanelLayoutInfo | null;
  arrange(input: PanelArrangeInput): void;
}

interface ExperienceDockviewProps {
  panels: ShellPanel[];
  activePanelId: string | null;
  initialLayout: SerializedDockview | null;
  renderModule?: (panel: ShellPanel) => ReactNode;
  onActivatePanel: (id: string) => void;
  onRemovePanel: (id: string) => void;
  onRequestRemovePanel: (id: string) => boolean | Promise<boolean>;
  onLayoutChange: (layout: SerializedDockview, source?: "panel-sync") => void;
  registerLayoutReader?: (reader: (() => SerializedDockview) | null) => void;
  registerDockController?: (controller: DockController | null) => void;
  consumePanelPlacement?: (panelId: string) => PanelPosition | undefined;
  onAddModule: (anchor?: HTMLElement | null) => void;
  /** What an empty workspace offers to start with. */
  modules?: ShellModuleChoice[];
  onAddModuleKind?: (module: ShellModuleChoice) => void;
  onManageModules?: () => void;
}

/* The workspace's panels in a dock: groups meet on a 1px line; the layout only scales with the window; a drop lands
   where its one highlight was drawn (dockDrag.ts); the tabs and surfaces are dockParts.tsx. */

/** Narrowest half a newly opened panel splits a group into; a narrower split opens it as a tab there instead. */
const OPEN_MIN_WIDTH = 360;

function addInitialPanels(api: DockviewApi, panels: ShellPanel[]) {
  let previousId: string | undefined;
  panels.forEach((panel, index) => {
    const referencePanel = index === 2 ? panels[1]?.id : previousId;
    const direction = index === 2 ? "below" : "right";
    api.addPanel({
      id: panel.id,
      component: "module",
      title: displayedPanelTitle(panel),
      params: { panel },
      position: referencePanel ? { referencePanel, direction } : undefined,
    });
    previousId = panel.id;
  });
}

const dockMessages: NonNullable<IDockviewReactProps["messages"]> = {
  panelOpened: title => t("{title} opened", { title }),
  panelClosed: title => t("{title} closed", { title }),
  groupMaximized: title => t("{title} maximized", { title }),
  groupRestored: title => t("{title} restored", { title }),
  groupFloated: title => t("{title} floated", { title }),
  groupDocked: title => t("{title} docked", { title }),
  groupPoppedOut: title => t("{title} opened in a new window", { title }),
  movePickTarget: (source, target, current, total) => t("Moving {source}. Target {target}, {current} of {total}. Enter to choose where, Escape to cancel.", { source, target, current, total }),
  movePickEdge: (position, target) => position === "center"
    ? t("Tab into {target}. Arrows to change, Enter to confirm, Escape to go back.", { target })
    : t("Split {side} of {target}. Arrows to change, Enter to confirm, Escape to go back.", { side: dockSide(position), target }),
  moveCommitted: (source, target, position) => position === "center"
    ? t("{source} docked into {target}.", { source, target })
    : t("{source} split {side} of {target}.", { source, side: dockSide(position), target }),
  moveCancelled: () => t("Move cancelled."),
  moveNotAllowed: () => t("That move is not allowed."),
};

function dockSide(side: "left" | "right" | "top" | "bottom"): string {
  return { left: t("left"), right: t("right"), top: t("top"), bottom: t("bottom") }[side];
}

export function ExperienceDockview({
  panels,
  activePanelId,
  initialLayout,
  renderModule,
  onActivatePanel,
  onRemovePanel,
  onRequestRemovePanel,
  onLayoutChange,
  registerLayoutReader,
  registerDockController,
  consumePanelPlacement,
  onAddModule,
  modules = [],
  onAddModuleKind,
  onManageModules,
}: ExperienceDockviewProps) {
  const { groupSheets } = useProduct();
  const apiRef = useRef<DockviewApi | null>(null);
  const disposablesRef = useRef<Array<{ dispose: () => void }>>([]);
  const layoutTimerRef = useRef<number | null>(null);
  const settleTimerRef = useRef<number | null>(null);
  /** The arrangement last published: the one the workspace keeps and saves. Resizing the window only scales it. */
  const durableLayoutRef = useRef<SerializedDockview | null>(initialLayout);
  const panelIdsFingerprintRef = useRef(panels.map((panel) => panel.id).join("\u0000"));
  const hostRef = useRef<HTMLDivElement>(null);
  const syncingRef = useRef(false);
  const hydratedRef = useRef(false);
  const panelsRef = useRef(panels);
  const activePanelIdRef = useRef(activePanelId);
  const initialLayoutRef = useRef(initialLayout);
  const onActivatePanelRef = useRef(onActivatePanel);
  const onRemovePanelRef = useRef(onRemovePanel);
  const onLayoutChangeRef = useRef(onLayoutChange);
  const registerLayoutReaderRef = useRef(registerLayoutReader);
  const registerDockControllerRef = useRef(registerDockController);
  const consumePanelPlacementRef = useRef(consumePanelPlacement);

  panelsRef.current = panels;
  activePanelIdRef.current = activePanelId;
  onActivatePanelRef.current = onActivatePanel;
  onRemovePanelRef.current = onRemovePanel;
  onLayoutChangeRef.current = onLayoutChange;
  registerLayoutReaderRef.current = registerLayoutReader;
  registerDockControllerRef.current = registerDockController;
  consumePanelPlacementRef.current = consumePanelPlacement;


  /** Publishes the live arrangement when it is a real rearrangement, not the same one at another window size. */
  const publishLayout = useCallback((api: DockviewApi, source?: "panel-sync") => {
    const snapshot = api.toJSON();
    const previous = durableLayoutRef.current;
    if (previous && sameArrangement(previous, snapshot)) return;
    durableLayoutRef.current = snapshot;
    onLayoutChangeRef.current(snapshot, source);
  }, []);

  const scheduleLayoutSnapshot = useCallback((api: DockviewApi) => {
    if (syncingRef.current || !hydratedRef.current) return;
    if (layoutTimerRef.current != null) window.clearTimeout(layoutTimerRef.current);
    layoutTimerRef.current = window.setTimeout(() => publishLayout(api), 120);
  }, [publishLayout]);

  const settleDrop = useCallback((target: HTMLElement) => {
    if (settleTimerRef.current != null) window.clearTimeout(settleTimerRef.current);
    target.classList.remove("talyx-dock-drop-settling");
    window.requestAnimationFrame(() => {
      target.classList.add("talyx-dock-drop-settling");
      settleTimerRef.current = window.setTimeout(() => target.classList.remove("talyx-dock-drop-settling"), 180);
    });
  }, []);

  /** Installs a planned arrangement, keeping every mounted panel. */
  const installArrangement = useCallback((api: DockviewApi, planned: SerializedDockview, activeId: string | null) => {
    const live = api.toJSON();
    syncingRef.current = true;
    try {
      api.fromJSON(withoutDeclaredMinimums({ ...planned, panels: live.panels }), { reuseExistingPanels: true });
      (activeId ? api.getPanel(activeId) : undefined)?.api.setActive();
    } finally {
      syncingRef.current = false;
    }
  }, []);

  /** A drop lands where the highlight was drawn. */
  const land = useCallback((api: DockviewApi, plan: DropPlan, activeId: string | null) => {
    installArrangement(api, plan.layout, activeId);
    publishLayout(api);
    const landed = api.groups.find(item => item.id === plan.groupId);
    if (landed) settleDrop(landed.element);
  }, [installArrangement, publishLayout, settleDrop]);
  const { hint, beginDrag } = usePanelDrag(hostRef, land);
  useDividers(hostRef, apiRef);

  const onReady = useCallback((event: DockviewReadyEvent) => {
    const api = event.api;
    apiRef.current = api;
    registerLayoutReaderRef.current?.(() => durableLayoutRef.current ?? api.toJSON());
    registerDockControllerRef.current?.({
      panelLayout: panelId => {
        const panel = api.getPanel(panelId);
        if (!panel) return null;
        const rects = panelRects(api.toJSON());
        return {
          groupId: panel.group.id,
          rect: rects.get(panelId)?.rect ?? null,
          maximized: panel.api.isMaximized(),
        };
      },
      arrange: input => {
        const panel = api.getPanel(input.panelId);
        if (!panel) throw failure("target_gone", t("The panel is not open"));
        const bounds = hostRef.current?.getBoundingClientRect();
        const layout = arrangement(api);
        const width = bounds && bounds.width > 0 ? Math.round(bounds.width) : (layout.grid.width || 1000);
        const height = bounds && bounds.height > 0 ? Math.round(bounds.height) : (layout.grid.height || 1000);
        if (input.op === "maximize") {
          panel.api.setActive();
          if (!panel.api.isMaximized()) panel.api.maximize();
          return;
        }
        if (input.op === "restore") {
          if (panel.api.isMaximized()) panel.api.exitMaximized();
          else if (api.hasMaximizedGroup()) api.exitMaximizedGroup();
          return;
        }
        if (input.op === "move") {
          if (!input.direction) throw failure("invalid_input", t("direction is required for move"));
          if (api.hasMaximizedGroup()) api.exitMaximizedGroup();
          const source = { groupId: panel.group.id, panelId: input.panelId };
          let target: DropTarget;
          if (input.referencePanelId) {
            const refPanel = api.getPanel(input.referencePanelId);
            if (!refPanel) throw failure("target_gone", t("Reference panel is not open"));
            target = {
              kind: "group",
              groupId: refPanel.group.id,
              zone: input.direction === "within" ? "center" : input.direction,
            };
          } else {
            if (input.direction === "within") {
              throw failure("invalid_input", t("referencePanelId is required when direction is within"));
            }
            target = { kind: "edge", side: input.direction };
          }
          const plan = planDrop(arrangement(api), source, target, width, height);
          if (plan) {
            installArrangement(api, plan.layout, input.panelId);
            publishLayout(api);
          } else {
            panel.api.setActive();
          }
          return;
        }
        if (input.op === "resize") {
          if (typeof input.ratio !== "number" || input.ratio <= 0.05 || input.ratio >= 0.95) {
            throw failure("invalid_input", t("ratio must be between 0.05 and 0.95"));
          }
          if (api.hasMaximizedGroup()) api.exitMaximizedGroup();
          const side = input.direction && input.direction !== "within" ? input.direction : undefined;
          const resized = planResize(arrangement(api), panel.group.id, input.ratio, width, height, side);
          if (resized) {
            installArrangement(api, resized, input.panelId);
            publishLayout(api);
          }
        }
      },
    });
    syncingRef.current = true;
    disposablesRef.current.push(api.onDidAddGroup(group => group.api.setConstraints(FREE)));

    const layout = initialLayoutRef.current;
    if (layout) {
      try {
        api.fromJSON(withoutDeclaredMinimums(layout), { reuseExistingPanels: false });
      } catch {
        api.clear();
        addInitialPanels(api, panelsRef.current);
      }
    } else {
      addInitialPanels(api, panelsRef.current);
    }
    for (const group of api.groups) group.api.setConstraints(FREE);

    const active = panelsRef.current.find((panel) => panel.id === activePanelIdRef.current);
    (active ? api.getPanel(active.id) : api.panels[0])?.api.setActive();
    syncingRef.current = false;
    hydratedRef.current = true;
    // The opened arrangement is the kept one, even when this window draws it at another size.
    durableLayoutRef.current = layout ?? api.toJSON();

    disposablesRef.current.push(
      api.onDidActivePanelChange(({ panel }) => {
        if (panel) onActivatePanelRef.current(panel.id);
      }),
      api.onDidRemovePanel((panel) => {
        if (!syncingRef.current) onRemovePanelRef.current(panel.id);
      }),
      api.onWillDragPanel(({ panel }) => beginDrag(api, { groupId: panel.group.id, panelId: panel.id }, panel.api.getWindow())),
      api.onWillDragGroup(({ group }) => beginDrag(api, { groupId: group.id, panelId: null }, group.api.getWindow())),
      api.onWillShowOverlay((dragEvent) => {
        // A pointer drag announces itself through its first overlay (over the tab row it starts from).
        dragEvent.preventDefault();
        const transfer = dragEvent.getData();
        if (transfer?.groupId) beginDrag(api, { groupId: transfer.groupId, panelId: transfer.panelId ?? null }, window);
      }),
      api.onDidLayoutChange(() => scheduleLayoutSnapshot(api)),
    );
  }, [beginDrag, scheduleLayoutSnapshot]);

  useEffect(() => {
    const api = apiRef.current;
    if (!api || !hydratedRef.current) return;
    const panelIdsFingerprint = panels.map((panel) => panel.id).join("\u0000");
    panelIdsFingerprintRef.current = panelIdsFingerprint;
    const desiredIds = new Set(panels.map((panel) => panel.id));
    syncingRef.current = true;
    try {
      api.panels.forEach((panel) => {
        if (!desiredIds.has(panel.id)) api.removePanel(panel);
      });
      const added: { id: string; group: DockviewGroupPanel; placement?: PanelPosition; refGroupId?: string }[] = [];
      panels.forEach((panel) => {
        const existing = api.getPanel(panel.id);
        if (existing) {
          const title = displayedPanelTitle(panel);
          if (existing.title !== title) existing.api.setTitle(title);
          // Dockview keeps an existing portal while its component is unchanged; hand it the current panel.
          existing.api.updateParameters({ panel });
          return;
        }
        const placement = consumePanelPlacementRef.current?.(panel.id);
        const explicitRef = placement?.referencePanelId ? api.getPanel(placement.referencePanelId) : undefined;
        let tabAnchor = panel.tabBeside ? api.getPanel(panel.tabBeside) : undefined;
        const target = (panel.state as { state?: { objectId?: string } } | null)?.state?.objectId;
        if (!placement && groupSheets?.(panel.kind, !!tabAnchor, target)) {
          // Prefer the existing tab strip even if an older result left a lone sheet in another split.
          // Equally populated strips retain the kernel's most recently focused sheet.
          const sheetsIn = (group: DockviewGroupPanel) => group.panels.filter(p => p.params?.panel?.kind === panel.kind);
          let count = tabAnchor ? sheetsIn(tabAnchor.group).length : 0;
          for (const group of api.groups) {
            const sheets = sheetsIn(group);
            if (sheets.length > count) { tabAnchor = sheets[0]; count = sheets.length; }
          }
        }
        const referencePanel = explicitRef ?? tabAnchor ?? api.activePanel ?? api.panels[api.panels.length - 1];
        api.addPanel({
          id: panel.id,
          component: "module",
          title: displayedPanelTitle(panel),
          params: { panel },
          position: referencePanel ? { referencePanel, direction: "within" } : undefined,
        });
        const group = api.getPanel(panel.id)!.group;
        if (referencePanel && (placement || !tabAnchor)) {
          added.push({ id: panel.id, group, placement, refGroupId: explicitRef?.group.id });
        }
      });
      const bounds = hostRef.current?.getBoundingClientRect();
      for (const item of added) {
        if (item.placement) {
          if (item.placement.direction === "within") continue;
          if (api.hasMaximizedGroup()) api.exitMaximizedGroup();
          const layout = arrangement(api);
          const width = bounds && bounds.width > 0 ? Math.round(bounds.width) : (layout.grid.width || 1000);
          const height = bounds && bounds.height > 0 ? Math.round(bounds.height) : (layout.grid.height || 1000);
          const source = { groupId: item.group.id, panelId: item.id };
          const target: DropTarget = item.placement.referencePanelId && item.refGroupId
            ? { kind: "group", groupId: item.refGroupId, zone: item.placement.direction }
            : { kind: "edge", side: item.placement.direction };
          const plan = planDrop(layout, source, target, width, height);
          if (plan) installArrangement(api, plan.layout, item.id);
          continue;
        }
        if (!bounds || bounds.width <= 0 || bounds.height <= 0) break;
        const width = Math.round(bounds.width), height = Math.round(bounds.height);
        const layout = arrangement(api);
        const source = { groupId: item.group.id, panelId: item.id };
        const target: DropTarget = { kind: "group", groupId: item.group.id, zone: "right" };
        const plan = planFor(layout, source, target, width, height, OPEN_MIN_WIDTH);
        if (plan && plan.target.kind === "group" && plan.target.zone === "right") installArrangement(api, plan.layout, item.id);
      }

      const nextActive = activePanelId ? api.getPanel(activePanelId) : undefined;
      nextActive?.api.setActive();
    } finally {
      syncingRef.current = false;
    }
    publishLayout(api, "panel-sync");
  }, [activePanelId, installArrangement, panels, publishLayout]);

  useEffect(() => () => {
    disposablesRef.current.forEach((disposable) => disposable.dispose());
    disposablesRef.current = [];
    if (layoutTimerRef.current != null) window.clearTimeout(layoutTimerRef.current);
    if (settleTimerRef.current != null) window.clearTimeout(settleTimerRef.current);
    registerLayoutReaderRef.current?.(null);
    registerDockControllerRef.current?.(null);
    apiRef.current = null;
  }, []);

  // When a workspace frame (or ancestor) is hidden with `display: none`, Dockview's own ResizeObservers ignore the 0×0
  // transition and skip re-layout when returning at the same size, leaving any overlay positioned while hidden stuck at
  // 0×0. Force a layout pass once the host returns from hidden to visible.
  useEffect(() => {
    const host = hostRef.current;
    if (!host || typeof ResizeObserver === "undefined") return;
    let wasHidden = !host.offsetParent || host.clientWidth === 0 || host.clientHeight === 0;
    let frame = 0;
    const cancel = () => {
      if (frame) {
        window.cancelAnimationFrame(frame);
        frame = 0;
      }
    };
    const observer = new ResizeObserver(entries => {
      const entry = entries[entries.length - 1];
      const width = Math.round(entry?.contentRect.width ?? host.clientWidth);
      const height = Math.round(entry?.contentRect.height ?? host.clientHeight);
      if (!host.offsetParent || width === 0 || height === 0) {
        wasHidden = true;
        cancel();
        return;
      }
      if (!wasHidden) return;
      wasHidden = false;
      cancel();
      frame = window.requestAnimationFrame(() => {
        frame = 0;
        if (!host.offsetParent) return;
        const rect = host.getBoundingClientRect();
        const w = Math.round(rect.width);
        const h = Math.round(rect.height);
        if (w > 0 && h > 0) apiRef.current?.layout(w, h, true);
      });
    });
    observer.observe(host);
    return () => {
      cancel();
      observer.disconnect();
    };
  }, []);

  // Ctrl+Tab steps through the panels of the current group, Ctrl+Shift+Tab back.
  useEffect(() => {
    const step = (event: KeyboardEvent) => {
      if (!event.ctrlKey || event.key !== "Tab") return;
      const group = apiRef.current?.activeGroup;
      if (!group || group.panels.length < 2) return;
      event.preventDefault();
      const index = group.panels.indexOf(group.activePanel!);
      group.panels[(index + (event.shiftKey ? -1 : 1) + group.panels.length) % group.panels.length].api.setActive();
    };
    window.addEventListener("keydown", step, true);
    return () => window.removeEventListener("keydown", step, true);
  }, []);

  return (
    <DockPreviewContext.Provider value={{
      renderModule,
      onAddModule,
      onRequestRemovePanel,
      activePanelId,
      panels,
      modules,
      onAddModuleKind,
      onManageModules,
    }}>
      <div className="experience-dockview-host" ref={hostRef} data-single={panels.length === 1 || undefined}>
        {hint && <div className="talyx-dock-drop-hint" data-line={hint.line || undefined} aria-hidden="true"
          style={{ left: hint.rect.x, top: hint.rect.y, width: hint.rect.width, height: hint.rect.height }} />}
        <TxTooltipProvider>
        <DockviewReact messages={dockMessages}
          components={dockComponents}
          defaultTabComponent={DockModuleTab}
          leftHeaderActionsComponent={DockGroupAdd}
          rightHeaderActionsComponent={DockGroupRestore}
          watermarkComponent={DockEmptyWatermark}
          onReady={onReady}
          theme={talyxDockTheme}
          defaultRenderer="always"
          singleTabMode="default"
          dndStrategy="pointer"
          keyboardNavigation
          scrollbars="native"
          getTabContextMenuItems={noTabMenu}
        />
        </TxTooltipProvider>
      </div>
    </DockPreviewContext.Provider>
  );
}

