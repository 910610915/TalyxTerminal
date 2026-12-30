import { provideSketches } from "@talyx/sdk";
import { bindSketches } from "./monitorDrawings";
import { t } from "./i18n";
/* Chart's frontend entry: the panel (one TradingView layout of up to 8 charts) and the workspace Save hook.
   A panel's saved state is its layout and the revision of each chart; the charts themselves live in the backend. */
import { useEffect, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { ModuleContextProvider, TxRoot, TxToastProvider, failure, useTxToast, type Json, type ModuleContext, type PanelRef } from "@talyx/sdk";
import { post } from "./api";
import { DEFAULT_FAVORITES, MAX_WORKSPACE_CHARTS, commit, createChart, closeChart, focusChart, newPanelUi, onlyActiveChanged, openChart, opensChart, openOverlay, refreshCatalog, registerPanelEmptyHandler, setLayout, settleCharts, setUi, store, watchWorkspace, withLayoutDefaults, workspaceChartCount, type Layout } from "./store";
import { addIndicator } from "./panel/IndicatorsDialog";
import { ChartPanel } from "./panel/ChartPanel";
import { chartStyles } from "./styles";
import { reportHealth } from "./health";
import { LayerChart, type LayerProps } from "./chart/LayerChart";
import { ChartStart } from "./panel/ChartStart";

export type ChartPanelNotify = (message: string, failed?: boolean) => void;

/** Extract user indicator id from canonical `indicator:user:<id>` openTarget string. */
export function parseUserIndicatorTarget(objectId: unknown): string | null {
  if (typeof objectId !== "string") return null;
  const match = /^indicator:user:(.+)$/.exec(objectId);
  return match && match[1].trim() ? match[1] : null;
}

/** Force-refresh the indicator catalog and attach a user indicator to `chartId`, surfacing readable errors via `notify`. */
export async function attachUserIndicator(
  ctx: ModuleContext,
  chartId: string,
  indicatorId: string,
  notify?: ChartPanelNotify,
): Promise<boolean> {
  try {
    await refreshCatalog(ctx, { force: true });
  } catch (reason) {
    const detail = reason instanceof Error ? reason.message : String(reason);
    notify?.(t("Indicator catalog could not be refreshed: {error}", { error: detail }), true);
    return false;
  }
  const entry = (store.getState().catalog ?? []).find(item => item.source === "user" && item.id === indicatorId);
  if (!entry) {
    notify?.(t("Indicator {id} could not be found in My indicators.", { id: indicatorId }), true);
    return false;
  }
  if (entry.error) {
    notify?.(t("Indicator {name} could not be added: {error}", { name: entry.title || indicatorId, error: entry.error }), true);
    return false;
  }
  try {
    return await addIndicator(ctx, chartId, entry);
  } catch (reason) {
    const detail = reason instanceof Error ? reason.message : String(reason);
    notify?.(t("Indicator {name} could not be added: {error}", { name: entry.title || indicatorId, error: detail }), true);
    return false;
  }
}

/** Consume a pending `indicator:user:<id>` once a new chart is created (including after `<ChartStart>` `onPick`). */
export function consumePendingIndicator(
  pendingRef: { current: string | null },
  ctx: ModuleContext,
  chartId: string,
  notify?: ChartPanelNotify,
): Promise<boolean> | null {
  const indId = pendingRef.current;
  if (!indId) return null;
  pendingRef.current = null;
  return attachUserIndicator(ctx, chartId, indId, notify);
}

/** Handle `<ChartStart>` instrument pick: enforce 8-chart limit, create chart, show layout (which attaches any pending indicator). */
export async function pickChartStartInstrument(
  ctx: ModuleContext,
  panelId: string,
  instrument: { instrumentId: string },
  show: (layout: Layout) => void,
): Promise<string> {
  if (workspaceChartCount(panelId) >= MAX_WORKSPACE_CHARTS) {
    throw failure("invalid_input", t("Workspace limit is 8 charts. Close a chart in another panel first."));
  }
  const chartId = await createChart(ctx, { instrumentId: instrument.instrumentId });
  show(withLayoutDefaults({ arrangement: "1", charts: [chartId], active: chartId, sync: NO_SYNC, favorites: DEFAULT_FAVORITES }));
  return chartId;
}

function ToastBridge({ onReady }: { onReady: (notify: ChartPanelNotify | null) => void }) {
  const toast = useTxToast();
  useEffect(() => {
    onReady((title, failed = false) => toast({ title, tone: failed ? "failed" : "info", duration: 8000 }));
    return () => onReady(null);
  }, [onReady, toast]);
  return null;
}

interface PanelState { version: 1; layout: Layout; revisions: Record<string, number> }

const NO_SYNC = { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: false, replay: false, timeZone: false };
const adoptedOriginals = new Map<string, string>();

/** Choose the target chart pane for an incoming external jump: active pane if unlocked, otherwise first unlocked pane (null only when all panes are locked). */
export function resolveTargetChartId(layout: Layout): string | null {
  if (!layout.lockedCharts?.[layout.active]) return layout.active;
  return layout.charts.find(id => !layout.lockedCharts?.[id]) ?? null;
}

/** Handle an incoming `openTarget` for a mounted Chart panel: focus a chart pane, attach a user indicator, open an alert, or route an instrument jump. */
export function acceptChartTarget(
  ctx: ModuleContext,
  panelId: string,
  objectId: string,
  notify?: ChartPanelNotify,
): boolean | Promise<boolean | PanelRef> {
  if (objectId.startsWith("watchlist:") || objectId.startsWith("screen:")) {
    return ctx.platform.panels.openTarget({ module: "market", panelType: "main", objectId });
  }
  const layout = store.getState().layouts[panelId];
  if (!layout) return false;
  const userIndicatorId = parseUserIndicatorTarget(objectId);
  if (userIndicatorId) {
    const targetChartId = resolveTargetChartId(layout);
    if (!targetChartId) {
      const allChartsLocked = Object.values(store.getState().layouts).every(
        panelLayout => resolveTargetChartId(panelLayout) === null,
      );
      if (workspaceChartCount() >= MAX_WORKSPACE_CHARTS && allChartsLocked) {
        notify?.(
          t("Indicator added to My indicators. This workspace has reached the 8-chart limit and all charts are locked. Unlock or close a chart to add it."),
          false,
        );
        return true;
      }
      return false;
    }
    if (targetChartId !== layout.active) {
      setLayout(panelId, current => ({ ...current, active: targetChartId }));
    }
    return attachUserIndicator(ctx, targetChartId, userIndicatorId, notify).then(() => true);
  }
  const chartMatch = /^chart:(.+)$/.exec(objectId);
  if (chartMatch) {
    const chartId = chartMatch[1];
    if (!layout.charts.includes(chartId)) return false;
    if (layout.active !== chartId) setLayout(panelId, current => ({ ...current, active: chartId }));
    return true;
  }
  const object = /^(alert):(.+)$/.exec(objectId);
  if (object) {
    setUi(panelId, { rightPanel: "alerts" });
    openOverlay(panelId, { kind: "alert", chartId: layout.active, alertId: object[2] });
    return true;
  }
  const target = parseTarget(objectId);
  if (!target) return false;
  const matchesTarget = (chartId: string) => {
    const doc = store.getState().charts[chartId]?.chart?.document;
    return Boolean(
      doc
      && doc.instrument.instrumentId === target.instrumentId
      && (!target.timeframe || doc.series.timeframe === target.timeframe)
      && (!target.priceBasis || doc.series.priceBasis === target.priceBasis)
      && (doc.series.importId ?? undefined) === target.importId,
    );
  };
  const existingChartId = matchesTarget(layout.active)
    ? layout.active
    : layout.charts.find(id => id !== layout.active && matchesTarget(id)) ?? null;
  if (existingChartId) {
    if (existingChartId !== layout.active) {
      setLayout(panelId, current => ({ ...current, active: existingChartId }));
    }
    if (target.date) focusChart(existingChartId, { at: Date.parse(`${target.date}T12:00:00Z`), instrumentId: target.instrumentId });
    return true;
  }
  const targetChartId = resolveTargetChartId(layout);
  if (!targetChartId) return false;
  if (targetChartId !== layout.active) {
    setLayout(panelId, current => ({ ...current, active: targetChartId }));
  }
  const selection = {
    type: "selection.set" as const,
    instrumentId: target.instrumentId,
    ...(target.timeframe ? { timeframe: target.timeframe } : {}),
    ...(target.priceBasis ? { priceBasis: target.priceBasis } : {}),
    importId: target.importId ?? null,
  };
  const targets = layout.sync.symbol ? layout.charts.filter(id => !layout.lockedCharts?.[id]) : [targetChartId];
  for (const chartId of targets) void commit(ctx, chartId, [selection], "selection.symbol");
  if (target.date) focusChart(targetChartId, { at: Date.parse(`${target.date}T12:00:00Z`), instrumentId: target.instrumentId });
  return true;
}

/** Market's open target: `instrument:<id>[/<timeframe>][@YYYY-MM-DD][;basis=last|mark|index][;import=<set>]` (date may appear before or after semicolon params). */
export function parseTarget(objectId: unknown): { instrumentId: string; timeframe?: string; date?: string; priceBasis?: "last" | "mark" | "index"; importId?: string } | null {
  if (typeof objectId !== "string" || !objectId.startsWith("instrument:")) return null;
  let body = objectId.slice("instrument:".length);
  let date: string | undefined;
  const dateMatch = /@(\d{4}-\d{2}-\d{2})(?=(?:;|$))/.exec(body);
  if (dateMatch) {
    date = dateMatch[1];
    body = body.slice(0, dateMatch.index) + body.slice(dateMatch.index + dateMatch[0].length);
  }
  const [head, ...params] = body.split(";");
  const match = /^([^\s@;]+?)(?:\/(\d+[a-zA-Z]+))?$/.exec(head);
  if (!match) return null;
  const result: { instrumentId: string; timeframe?: string; date?: string; priceBasis?: "last" | "mark" | "index"; importId?: string } = {
    instrumentId: match[1],
    timeframe: match[2],
    date,
  };
  for (const param of params) {
    if (!param) continue;
    const eq = param.indexOf("=");
    if (eq <= 0) return null;
    const key = param.slice(0, eq), value = param.slice(eq + 1);
    if (key === "import" && /^[\w.-]+$/.test(value)) result.importId = value;
    else if (key === "basis" && (value === "last" || value === "mark" || value === "index")) result.priceBasis = value;
    else return null;
  }
  return result;
}

function isPanelState(value: Json): value is PanelState & Json {
  return typeof value === "object" && value !== null && !Array.isArray(value) && value.version === 1;
}

function objectTarget(input: Json) {
  if (!input || typeof input !== "object" || Array.isArray(input) || typeof input.objectId !== "string") return null;
  return /^(chart|watchlist|alert|screen):(.+)$/.exec(input.objectId);
}

export async function initialLayout(ctx: ModuleContext): Promise<Layout> {
  const input = ctx.initialState;
  if (isPanelState(input)) {
    // A copied workspace's panels name the original's charts; its own copies stand for them.
    const { charts } = await post(ctx, "/charts/adopt", { chartIds: input.layout.charts });
    for (const [originalId, adoptedId] of Object.entries(charts)) adoptedOriginals.set(adoptedId, originalId);
    const lockedCharts = input.layout.lockedCharts
      ? Object.fromEntries(
          Object.entries(input.layout.lockedCharts)
            .filter(([, locked]) => locked)
            .map(([id, locked]) => [charts[id] ?? id, locked]),
        )
      : undefined;
    const layout = withLayoutDefaults({
      ...input.layout,
      charts: input.layout.charts.map(chartId => charts[chartId]),
      active: charts[input.layout.active] ?? input.layout.active,
      ...(lockedCharts ? { lockedCharts } : {}),
    });
    for (const chartId of layout.charts) openChart(ctx, chartId);
    return layout;
  }
  const object = objectTarget(input);
  if (object?.[1] === "chart") {
    const chartId = object[2];
    if (!store.getState().charts[chartId] && workspaceChartCount() >= MAX_WORKSPACE_CHARTS) {
      throw failure("invalid_input", t("Workspace limit is 8 charts. Close a chart in another panel first."));
    }
    openChart(ctx, chartId);
    return withLayoutDefaults({ arrangement: "1", charts: [chartId], active: chartId, sync: NO_SYNC, favorites: DEFAULT_FAVORITES });
  }
  if (workspaceChartCount() >= MAX_WORKSPACE_CHARTS) {
    throw failure("invalid_input", t("Workspace limit is 8 charts. Close a chart in another panel first."));
  }
  const target = parseTarget(typeof input === "object" && input !== null && !Array.isArray(input) ? input.objectId : null);
  const chartId = await createChart(ctx, target ? { instrumentId: target.instrumentId, timeframe: target.timeframe, priceBasis: target.priceBasis, importId: target.importId } : {});
  // Noon UTC falls inside that day's bar on every exchange calendar.
  if (target?.date) focusChart(chartId, { at: Date.parse(`${target.date}T12:00:00Z`), instrumentId: target.instrumentId });
  return withLayoutDefaults({ arrangement: "1", charts: [chartId], active: chartId, sync: NO_SYNC, favorites: DEFAULT_FAVORITES });
}

/** Serialize one mounted panel's state for workspace Save (preserving clean lockedCharts and finite chart revisions). */
export function panelStateOf(panelId: string, initialState: Json): Json {
  const state = store.getState(), layout = state.layouts[panelId];
  if (!layout) return initialState;
  const { lockedCharts, ...layoutRest } = layout;
  const cleanLocked = lockedCharts
    ? Object.fromEntries(Object.entries(lockedCharts).filter(([, locked]) => Boolean(locked)))
    : null;
  const cleanLayout: Layout = cleanLocked && Object.keys(cleanLocked).length
    ? { ...layoutRest, lockedCharts: cleanLocked }
    : layoutRest;
  const saved = isPanelState(initialState) ? initialState.revisions : {};
  const revisions: Record<string, number> = {};
  for (const chartId of cleanLayout.charts) {
    const originalId = adoptedOriginals.get(chartId) ?? chartId;
    const revision = state.charts[chartId]?.chart?.revision ?? saved[chartId] ?? saved[originalId];
    if (typeof revision === "number" && Number.isFinite(revision)) revisions[chartId] = revision;
  }
  return { version: 1, layout: cleanLayout, revisions } as unknown as Json;
}

function mountPanel(element: HTMLElement, ctx: ModuleContext) {
  if (!ctx.panelRef) throw failure("invalid_target", t("Chart requires a mounted panel."));
  const panelId = ctx.panelRef.panelId;
  element.style.height = "100%"; element.style.minHeight = "0";
  const root = createRoot(element);
  let panelNotify: ChartPanelNotify | null = null;
  const notify: ChartPanelNotify = (msg, failed = false) => { panelNotify?.(msg, failed); };
  const render = (body: ReactNode) => root.render(<ModuleContextProvider.Provider value={ctx}>
    <TxRoot overlay={ctx.overlayRoot} style={{ height: "100%", minHeight: 0 }}><TxToastProvider><ToastBridge onReady={fn => { panelNotify = fn; }} /><style>{chartStyles}</style>{body}</TxToastProvider></TxRoot>
  </ModuleContextProvider.Provider>);

  let disposed = false;
  const stops: (() => void)[] = [];
  const pendingIndicatorRef = {
    current: parseUserIndicatorTarget(
      typeof ctx.initialState === "object" && ctx.initialState !== null && !Array.isArray(ctx.initialState)
        ? (ctx.initialState as { objectId?: unknown }).objectId
        : null,
    ),
  };
  const legacy = objectTarget(ctx.initialState);
  if (legacy && (legacy[1] === "watchlist" || legacy[1] === "screen")) {
    const objectId = (ctx.initialState as { objectId: string }).objectId;
    render(<div className="chart-loading">{t("Opening in Market…")}</div>);
    queueMicrotask(() => {
      if (disposed) return;
      void ctx.platform.panels.openTarget({ module: "market", panelType: "main", objectId })
        .then(() => { if (!disposed && ctx.panelRef) void ctx.platform.panels.close(ctx.panelRef).catch(() => undefined); })
        .catch(error => {
          if (!disposed) render(<div className="chart-loading">{error instanceof Error ? error.message : String(error)}</div>);
        });
    });
    return {
      captureState: (): Json => ctx.initialState,
      dispose: () => { disposed = true; root.unmount(); },
    };
  }

  render(<div className="chart-loading">{t("Opening chart…")}</div>);
  stops.push(watchWorkspace(ctx, (chartId, saved) => {
    if (!saved && store.getState().layouts[panelId]?.charts.includes(chartId)) ctx.panel?.stateChanged();
  }));
  stops.push(registerPanelEmptyHandler(panelId, () => {
    if (!disposed && ctx.panelRef) void ctx.platform.panels.close(ctx.panelRef).catch(() => undefined);
  }));
  const show = (rawLayout: Layout) => {
    if (disposed) return;
    const layout = withLayoutDefaults(rawLayout);
    const ui = newPanelUi(layout);
    const object = objectTarget(ctx.initialState);
    if (object?.[1] === "alert") {
      ui.rightPanel = "alerts";
      openOverlay(panelId, { kind: "alert", chartId: layout.active, alertId: object[2] });
    }
    store.setState(state => ({ layouts: { ...state.layouts, [panelId]: layout }, ui: { ...state.ui, [panelId]: ui } }));
    // A new arrangement, chart, sync, favorites, lock or kept-UI change is the user's; switching active only moves focus.
    stops.push(store.subscribe((state, previous) => {
      const next = state.layouts[panelId], before = previous.layouts[panelId];
      if (!next || next === before) return;
      ctx.panel?.stateChanged(before && onlyActiveChanged(before, next) ? { derived: true } : undefined);
    }));
    render(<ChartPanel ctx={ctx} panelId={panelId} />);
    void consumePendingIndicator(pendingIndicatorRef, ctx, layout.active, notify);
  };
  // A chart that cannot open leaves the panel its recovery state: retry, symbol search, or network settings.
  void initialLayout(ctx).then(show, error => {
    if (disposed) return;
    render(<ChartStart ctx={ctx} problem={error instanceof Error ? error.message : String((error as { message?: unknown })?.message ?? error)}
      onRetry={async () => {
        const layout = await initialLayout(ctx);
        show(layout);
      }}
      onPick={async instrument => {
        await pickChartStartInstrument(ctx, panelId, instrument, show);
      }} />);
  });

  return {
    acceptTarget: (objectId: string) => acceptChartTarget(ctx, panelId, objectId, notify),
    prepareSave: async (): Promise<void> => {
      const layout = store.getState().layouts[panelId];
      if (layout) await settleCharts(layout.charts);
    },
    captureState: (): Json => panelStateOf(panelId, ctx.initialState),
    dispose: () => {
      disposed = true;
      for (const stop of stops) stop();
      // The tree goes before what it reads. A panel of a stopped Chart that a restarted one mounted again meanwhile
      // (Retry) leaves the panel's layout and charts to it.
      root.unmount();
      const layout = store.getState().layouts[panelId];
      if (layout?.charts.some(chartId => !opensChart(ctx, chartId))) return;
      for (const chartId of layout?.charts ?? []) closeChart(chartId);
      store.setState(state => {
        const layouts = { ...state.layouts }, ui = { ...state.ui }, overlays = { ...state.overlays };
        delete layouts[panelId]; delete ui[panelId]; delete overlays[panelId];
        return { layouts, ui, overlays };
      });
    },
  };
}

export async function activate(ctx: ModuleContext): Promise<void> {
  ctx.onDispose(provideSketches(host => bindSketches(host)));
  ctx.views.provide("layer_chart", (element, view) => {
    element.style.height = "100%";
    const root = createRoot(element);
    const render = (props: LayerProps) => root.render(<ModuleContextProvider.Provider value={view}>
      <TxRoot overlay={view.overlayRoot} style={{ height: "100%", minHeight: 0 }}><style>{chartStyles}</style>
        <LayerChart ctx={view} {...props} /></TxRoot>
    </ModuleContextProvider.Provider>);
    render(view.props as unknown as LayerProps);
    return { update: props => render(props as unknown as LayerProps), dispose: () => root.unmount() };
  });
  // A verified Save keeps the charts its panels name, at the captured revisions; the backend drops the rest.
  // Adopt any unmounted background-tab chart IDs from a copied workspace before saving, and deduplicate.
  ctx.onDispose(ctx.workspace.onSaved(async saved => {
    const rawEntries = saved.panels.filter(isPanelState).flatMap(panel =>
      Object.entries(panel.revisions).filter(([, revision]) => typeof revision === "number")
        .map(([chartId, revision]) => ({ chartId, revision })));
    const ids = [...new Set(rawEntries.map(item => item.chartId))];
    const adopted = ids.length ? (await post(ctx, "/charts/adopt", { chartIds: ids })).charts : {};
    const byId = new Map<string, number>();
    for (const item of rawEntries) {
      const chartId = adopted[item.chartId] ?? item.chartId;
      byId.set(chartId, item.revision);
    }
    const charts = [...byId.entries()].map(([chartId, revision]) => ({ chartId, revision }));
    await post(ctx, "/charts/save", { charts });
  }));
  ctx.panels.provide("main", mountPanel);
  ctx.onDispose(reportHealth(ctx));
}
