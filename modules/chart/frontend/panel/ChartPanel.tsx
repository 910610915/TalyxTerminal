import { t } from "../i18n";
/* A Chart panel is one TradingView layout: one top bar, the drawing toolbar on the left, the charts edge to edge, the
   right rail, the bottom bar; separators are 1px lines. The one overlay a panel has open is rendered here. */
import { useEffect, useMemo, useRef, useState, type KeyboardEvent, type MouseEvent as ReactMouseEvent, type PointerEvent as ReactPointerEvent } from "react";
import { TxButton, type ModuleContext } from "@talyx/sdk";
import { chartEntry, openOverlay, refreshCatalog, registerChartNavigator, registerPanelCommander, setLayout, setUi, store, undo, useStore, chartAction } from "../store";
import { executeChartNavigation, executePanelCommand } from "./panelCommands";
import { ChartCell } from "../chart/ChartCell";
import { FavoriteTools } from "../chart/FavoriteTools";
import { watchWheelZoom } from "../chart/wheelZoomSetting";
import { DEFAULT_WHEEL_ZOOM } from "../engine/ChartView";
import type { ChartBinding, BindingEvents } from "../chart/binding";
import { createLayoutSyncDispatcher } from "../chart/layoutSync";
import {
  MIN_GRID_COL_PX,
  MIN_GRID_ROW_PX,
  arrangement,
  computeResizedWeights,
  dividerOffsetsFraction,
  dividerPositionCss,
  dividerSegments,
  gridTemplateForWeights,
  normalizeWeights,
  trackSpanInsetsCss,
} from "../chart/layouts";
import { useInstrumentCapabilities } from "../chart/capabilities";
import { timeframeLabel } from "../chart/timeframes";
import type { OverlayType } from "../drawings/registry";
import type { ChartDocument } from "../wire";
import { TopBar } from "./TopBar";
import { RightPanelSplit, RightRail } from "../rail/RightRail";
import { DomPanel } from "../rail/DomPanel";
import { BottomBar } from "./BottomBar";
import { BottomPanel } from "../bottom/BottomPanel";
import { DrawingToolbar, TOOL_SHORTCUTS } from "./DrawingToolbar";
import { Overlays } from "./Overlays";
import { ChartMenu, type ChartMenuAt } from "./ChartMenu";

const SHORTCUT_TOOLS = Object.fromEntries(Object.entries(TOOL_SHORTCUTS).map(([tool, keys]) => [keys!.toLowerCase(), tool as OverlayType]));

/** Format the active chart's instrument open target key, preserving non-default priceBasis and importId. */
export function instrumentOpenTargetKey(document: Pick<ChartDocument, "instrument" | "series">): string {
  const basis = document.series.priceBasis && document.series.priceBasis !== "last"
    ? `;basis=${document.series.priceBasis}`
    : "";
  const imported = document.series.importId ? `;import=${document.series.importId}` : "";
  return `instrument:${document.instrument.instrumentId}/${document.series.timeframe!}${basis}${imported}`;
}

export function ChartPanel({ ctx, panelId }: { ctx: ModuleContext; panelId: string }) {
  const layout = useStore(state => state.layouts[panelId]);
  const bindings = useRef(new Map<string, ChartBinding>()).current;
  const wheelZoomRef = useRef(DEFAULT_WHEEL_ZOOM);
  const current = useRef(layout);
  current.current = layout;
  const syncDispatch = useMemo(() => createLayoutSyncDispatcher(bindings, () => current.current.sync), [bindings]);
  useEffect(() => () => syncDispatch.dispose(), [syncDispatch]);
  const shape = layout ? arrangement(layout.arrangement) : arrangement("1");
  const gridRef = useRef<HTMLDivElement>(null);
  const [dragState, setDragState] = useState<{
    axis: "col" | "row";
    index: number;
    weights: number[];
  } | null>(null);
  const dragCleanupRef = useRef<(() => void) | null>(null);
  useEffect(() => () => { dragCleanupRef.current?.(); }, []);
  useEffect(() => {
    dragCleanupRef.current?.();
    setDragState(null);
  }, [layout?.arrangement]);
  const [menu, setMenu] = useState<ChartMenuAt | null>(null);
  // Bindings keep the events they were made with, so these read the layout through a ref.
  const events = useMemo(() => (chartId: string): BindingEvents => ({
    openDrawing: (drawingId, tab) => openOverlay(panelId, { kind: "drawingSettings", chartId, drawingId, tab }),
    drawingMenu: (drawingId, x, y) => setMenu({ chartId, x, y, drawingId }),
    chartMenu: (x, y, price) => setMenu({ chartId, x, y, price }),
    scaleMenu: (x, y) => setMenu({ chartId, x, y, scale: true }),
    toolDone: () => { if (!store.getState().ui[panelId].keepDrawing) setUi(panelId, { tool: null }); },
    crosshair: sync => syncDispatch.crosshair(chartId, sync),
    visibleRange: range => syncDispatch.visibleRange(chartId, range),
    timeClick: time => syncDispatch.timeClick(chartId, time),
    syncDrawings: () => Boolean(current.current && current.current.charts.length > 1 && current.current.sync.drawings),
  }), [panelId, syncDispatch]);
  const activeChartId = layout?.active ?? "";
  const document = useStore(state => (activeChartId ? state.charts[activeChartId]?.chart?.document : undefined));
  const activeReplay = useStore(state => (activeChartId ? state.charts[activeChartId]?.replay ?? null : null));
  useEffect(() => {
    if (!layout || layout.sync.crosshair) return;
    for (const binding of bindings.values()) binding.syncCrosshair(null);
  }, [layout?.sync.crosshair, bindings]);
  const workspaceError = useStore(state => state.workspaceError);
  const catalogError = useStore(state => state.catalogError);
  const domOpen = useStore(state => Boolean(state.ui[panelId]?.dom));
  const drawingsHidden = useStore(state => Boolean(state.ui[panelId]?.drawingsHidden));
  const caps = useInstrumentCapabilities(ctx, document?.instrument.instrumentId);
  const domUnsupported = caps.loaded && !caps.liveOrderBook;
  useEffect(() => {
    if (domOpen && domUnsupported) setUi(panelId, { dom: false });
  }, [panelId, domOpen, domUnsupported]);
  useEffect(
    () => registerPanelCommander(panelId, command => executePanelCommand(ctx, panelId, command), () => ctx.active.get()),
    [ctx, panelId],
  );
  useEffect(() => {
    if (!layout) return;
    const unregisters = layout.charts.map(cid =>
      registerChartNavigator(cid, command => executeChartNavigation(cid, bindings.get(cid), () => syncDispatch.jumpToLatest(cid), command)),
    );
    return () => { for (const stop of unregisters) stop(); };
  }, [layout?.charts, bindings, syncDispatch]);
  // Chart setting for wheel zoom sensitivity (Settings → Chart): every chart in this panel follows it.
  useEffect(() => watchWheelZoom(ctx, value => {
    wheelZoomRef.current = value;
    for (const binding of bindings.values()) binding.setWheelZoom(value);
  }), [ctx, bindings]);
  // The current view: the active chart's symbol, timeframe, panel layout and visible range; refreshed before Agent reads it.
  useEffect(() => {
    if (!document || !layout) return;
    ctx.panel?.setTitle(`${t("Chart")} · ${document.instrument.displaySymbol} · ${timeframeLabel(document.series.timeframe!)}`);
    const report = () => {
      const liveLayout = store.getState().layouts[panelId] ?? layout;
      const liveUi = store.getState().ui[panelId];
      const binding = bindings.get(liveLayout.active), range = binding?.view?.visibleRange();
      const entry = chartEntry(liveLayout.active);
      const times = entry?.feed.bars.time ?? [];
      const first = range ? Math.max(0, Math.ceil(range.from)) : 0;
      const last = range ? Math.min(times.length - 1, Math.floor(range.to)) : -1;
      const from = first <= last ? times[first] : null;
      const to = first <= last ? times[last] : null;
      const visible = from !== null && to !== null ? [`Visible ${new Date(from).toISOString()} to ${new Date(to).toISOString()}`] : [];
      ctx.view.report({
        summary: `${document.instrument.displaySymbol} · ${timeframeLabel(document.series.timeframe!)} · ${(document.instrument.venueName ?? document.instrument.venueId)}`,
        refs: {
          panelId,
          arrangement: liveLayout.arrangement,
          charts: liveLayout.charts,
          sync: { ...liveLayout.sync },
          lockedCharts: { ...(liveLayout.lockedCharts ?? {}) },
          dom: Boolean(liveUi?.dom) && !domUnsupported,
          replay: entry?.replay ? { active: entry.replay.active, at: entry.replay.at, end: entry.replay.end } : null,
          drawingsHidden: Boolean(liveUi?.drawingsHidden),
          chartId: liveLayout.active, chartType: document.chartType, instrumentId: document.instrument.instrumentId,
          symbol: document.instrument.identityVersion === 2 ? document.instrument.symbol : document.instrument.venueId + ":" + document.instrument.symbol,
          timeframe: document.series.timeframe!, priceBasis: document.series.priceBasis,
          ...(document.series.adjustment && document.series.adjustment !== "not_applicable" ? { adjustment: document.series.adjustment } : {}),
          ...(document.series.adjustmentAnchor ? { anchor: document.series.adjustmentAnchor } : {}),
          ...(document.series.sessionScope && document.series.sessionScope !== "continuous" ? { sessionScope: document.series.sessionScope } : {}),
          ...(from !== null && to !== null ? { from, to } : {}),
        },
        facts: visible,
        // The chart on screen, as the open target (the manifest's) that leads here.
        openTargets: [{ kind: "instrument", key: instrumentOpenTargetKey(document), label: document.instrument.displaySymbol },
          ...liveLayout.charts.map(id => ({ kind: "chart", key: `chart:${id}`, label: chartEntry(id)?.chart?.document.instrument.displaySymbol ?? t("Chart") }))],
      });
    };
    report();
    return ctx.view.onFlush(report);
  }, [document, panelId, layout, layout?.active, layout?.arrangement, layout?.charts, layout?.sync, layout?.lockedCharts, domOpen, domUnsupported, drawingsHidden, activeReplay]);

  if (!layout || layout.charts.length === 0) return null;

  const jumpToLatest = (chartId: string) => syncDispatch.jumpToLatest(chartId);

  // TradingView's keys on the chart: typing opens symbol search; Ctrl+Z / Ctrl+Y / Ctrl+Shift+Z; Alt+Shift+Right jumps to latest; Alt+letter arms a drawing tool; Esc disarms.
  const onKey = (event: KeyboardEvent) => {
    const target = event.target as HTMLElement;
    if (target.closest("input, textarea, [contenteditable], [role=dialog], [role=menu]")) return;
    const active = current.current.active;
    const lowerKey = event.key.toLowerCase();
    const keys = `${event.altKey ? "alt+" : ""}${event.shiftKey ? "shift+" : ""}${lowerKey}`;
    if ((event.ctrlKey || event.metaKey) && (lowerKey === "z" || lowerKey === "y")) {
      event.preventDefault();
      const redo = lowerKey === "y" || event.shiftKey;
      const activeChart = chartEntry(active)?.chart;
      if (activeChart && (redo ? activeChart.canRedo : activeChart.canUndo)) {
        void chartAction(active, () => undo(ctx, active, redo));
      }
    } else if (event.altKey && event.shiftKey && event.key === "ArrowRight") {
      event.preventDefault();
      jumpToLatest(active);
    } else if (SHORTCUT_TOOLS[keys]) {
      event.preventDefault();
      setUi(panelId, { tool: SHORTCUT_TOOLS[keys] });
    } else if (event.key === "Escape" && store.getState().ui[panelId].tool) setUi(panelId, { tool: null });
    else if (!event.ctrlKey && !event.metaKey && !event.altKey && /^[a-z0-9]$/i.test(event.key)) {
      if (target.closest(".chart-rail-panel, .chart-rail, .chart-bottom, .chart-bottom-panel")) return;
      event.preventDefault();
      openOverlay(panelId, { kind: "symbol", mode: "symbol", query: event.key });
    }
  };
  const colWeights = dragState?.axis === "col" ? dragState.weights : normalizeWeights(layout.colWeights, shape.cols);
  const rowWeights = dragState?.axis === "row" ? dragState.weights : normalizeWeights(layout.rowWeights, shape.rowsCount);
  const colTemplate = dragState?.axis === "col"
    ? gridTemplateForWeights(shape.cols, dragState.weights)
    : gridTemplateForWeights(shape.cols, layout.colWeights);
  const rowTemplate = dragState?.axis === "row"
    ? gridTemplateForWeights(shape.rowsCount, dragState.weights)
    : gridTemplateForWeights(shape.rowsCount, layout.rowWeights);
  const colDividers = shape.cols > 1 ? dividerOffsetsFraction(colWeights) : [];
  const rowDividers = shape.rowsCount > 1 ? dividerOffsetsFraction(rowWeights) : [];
  const resizerSegments = useMemo(() => dividerSegments(shape), [shape]);

  const startTrackDrag = (axis: "col" | "row", trackIndex: number, event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return;
    event.preventDefault();
    event.stopPropagation();
    const gridEl = gridRef.current;
    if (!gridEl) return;
    const containerSizePx = axis === "col"
      ? (gridEl.clientWidth || gridEl.getBoundingClientRect().width)
      : (gridEl.clientHeight || gridEl.getBoundingClientRect().height);
    if (!(containerSizePx > 0)) return;
    dragCleanupRef.current?.();
    const target = event.currentTarget;
    const pointerId = event.pointerId;
    if (typeof target.setPointerCapture === "function" && Number.isFinite(pointerId)) {
      target.setPointerCapture(pointerId);
    }
    const startPos = axis === "col" ? event.clientX : event.clientY;
    const startWeights = axis === "col"
      ? normalizeWeights(current.current.colWeights, shape.cols)
      : normalizeWeights(current.current.rowWeights, shape.rowsCount);
    const minCellPx = axis === "col" ? MIN_GRID_COL_PX : MIN_GRID_ROW_PX;
    let latestWeights = startWeights;
    let moved = false;
    let rafId = 0;

    setDragState({ axis, index: trackIndex, weights: startWeights });

    const onMove = (moveEvent: PointerEvent) => {
      if (moveEvent.pointerId !== undefined && pointerId !== undefined && moveEvent.pointerId !== pointerId) return;
      moveEvent.stopPropagation();
      const deltaPx = (axis === "col" ? moveEvent.clientX : moveEvent.clientY) - startPos;
      if (!moved && Math.abs(deltaPx) < 1) return;
      moved = true;
      latestWeights = computeResizedWeights({
        weights: startWeights,
        trackIndex,
        deltaPx,
        containerSizePx,
        minCellPx,
      });
      if (!rafId) {
        rafId = requestAnimationFrame(() => {
          rafId = 0;
          setDragState({ axis, index: trackIndex, weights: latestWeights });
        });
      }
    };

    const finish = (commitChanges: boolean) => {
      if (rafId) {
        cancelAnimationFrame(rafId);
        rafId = 0;
      }
      window.removeEventListener("pointermove", onMove, true);
      window.removeEventListener("pointerup", onUp, true);
      window.removeEventListener("pointercancel", onCancel, true);
      if (typeof target.releasePointerCapture === "function" && target.hasPointerCapture?.(pointerId)) {
        target.releasePointerCapture(pointerId);
      }
      dragCleanupRef.current = null;
      setDragState(null);
      if (commitChanges && moved) {
        setLayout(panelId, value => (
          axis === "col" ? { ...value, colWeights: latestWeights } : { ...value, rowWeights: latestWeights }
        ));
      }
    };

    const onUp = (upEvent: PointerEvent) => {
      if (upEvent.pointerId !== undefined && pointerId !== undefined && upEvent.pointerId !== pointerId) return;
      upEvent.stopPropagation();
      finish(true);
    };
    const onCancel = (cancelEvent: PointerEvent) => {
      if (cancelEvent.pointerId !== undefined && pointerId !== undefined && cancelEvent.pointerId !== pointerId) return;
      finish(false);
    };

    dragCleanupRef.current = () => finish(false);
    window.addEventListener("pointermove", onMove, true);
    window.addEventListener("pointerup", onUp, true);
    window.addEventListener("pointercancel", onCancel, true);
  };

  const resetTrackAxis = (axis: "col" | "row", event: ReactMouseEvent<HTMLDivElement>) => {
    event.preventDefault();
    event.stopPropagation();
    setLayout(panelId, value => {
      if (axis === "col") {
        if (!value.colWeights) return value;
        const { colWeights: _resetCols, ...rest } = value;
        return rest;
      }
      if (!value.rowWeights) return value;
      const { rowWeights: _resetRows, ...rest } = value;
      return rest;
    });
  };

  return <div className="chart-panel" onKeyDown={onKey}>
    <TopBar ctx={ctx} panelId={panelId} chartId={layout.active} binding={() => bindings.get(current.current.active)} />
    {workspaceError && <p className="chart-alert-error chart-panel-note" role="alert">{t("Watchlists, alerts and indicators are unavailable:")} {workspaceError}</p>}
    {!workspaceError && catalogError && <div className="chart-alert-error chart-panel-note chart-panel-note-row" role="alert">
      <span>{t("Indicator catalog is unavailable:")} {catalogError}</span>
      <TxButton size="sm" onClick={() => void refreshCatalog(ctx, { force: true }).catch(() => undefined)}>{t("Retry")}</TxButton>
    </div>}
    <div className="chart-body">
      <RightPanelSplit ctx={ctx} panelId={panelId}>
        <div className="chart-main">
          <div className="chart-main-row">
            <DrawingToolbar ctx={ctx} panelId={panelId} />
            <div ref={gridRef} className="chart-grid" style={{ gridTemplateColumns: colTemplate, gridTemplateRows: rowTemplate }} data-count={layout.charts.length}>
              {layout.charts.map((chartId, index) => <div key={chartId} className="chart-grid-cell" style={{ gridArea: shape.areas[index] }}>
                <ChartCell ctx={ctx} panelId={panelId} chartId={chartId}
                  active={chartId === layout.active}
                  showActiveBorder={layout.charts.length > 1 && chartId === layout.active}
                  onActivate={() => { if (current.current.active !== chartId) setLayout(panelId, value => ({ ...value, active: chartId })); }}
                  events={events(chartId)} bindings={bindings} initialWheelZoom={wheelZoomRef.current}
                  onJumpToLatest={() => jumpToLatest(chartId)}
                  onIndicatorSettings={(id, indicatorId) => openOverlay(panelId, { kind: "indicatorSettings", chartId: id, indicatorId })} />
              </div>)}
              {resizerSegments.map(segment => {
                if (segment.axis === "col") {
                  const insets = trackSpanInsetsCss(segment.spanStart, segment.spanEnd, rowWeights);
                  return (
                    <div
                      key={`col-${segment.trackIndex}-${segment.spanStart}-${segment.spanEnd}`}
                      className="chart-grid-resizer"
                      role="separator"
                      aria-orientation="vertical"
                      aria-label={t("Resize column {index}", { index: segment.trackIndex + 1 })}
                      data-axis="col"
                      data-index={segment.trackIndex}
                      data-dragging={dragState?.axis === "col" && dragState.index === segment.trackIndex ? "true" : undefined}
                      style={{
                        left: dividerPositionCss(segment.trackIndex, colDividers[segment.trackIndex], shape.cols),
                        top: insets.start,
                        bottom: insets.end,
                      }}
                      onPointerDown={event => startTrackDrag("col", segment.trackIndex, event)}
                      onDoubleClick={event => resetTrackAxis("col", event)}
                    />
                  );
                }
                const insets = trackSpanInsetsCss(segment.spanStart, segment.spanEnd, colWeights);
                return (
                  <div
                    key={`row-${segment.trackIndex}-${segment.spanStart}-${segment.spanEnd}`}
                    className="chart-grid-resizer"
                    role="separator"
                    aria-orientation="horizontal"
                    aria-label={t("Resize row {index}", { index: segment.trackIndex + 1 })}
                    data-axis="row"
                    data-index={segment.trackIndex}
                    data-dragging={dragState?.axis === "row" && dragState.index === segment.trackIndex ? "true" : undefined}
                    style={{
                      top: dividerPositionCss(segment.trackIndex, rowDividers[segment.trackIndex], shape.rowsCount),
                      left: insets.start,
                      right: insets.end,
                    }}
                    onPointerDown={event => startTrackDrag("row", segment.trackIndex, event)}
                    onDoubleClick={event => resetTrackAxis("row", event)}
                  />
                );
              })}
              <FavoriteTools panelId={panelId} />
            </div>
            {domOpen && !domUnsupported && <DomPanel ctx={ctx} panelId={panelId} chartId={layout.active} />}
          </div>
          <BottomBar ctx={ctx} panelId={panelId} chartId={layout.active} view={() => bindings.get(current.current.active)?.view ?? null} />
          <BottomPanel ctx={ctx} panelId={panelId} />
        </div>
      </RightPanelSplit>
      <RightRail ctx={ctx} panelId={panelId} />
    </div>
    <Overlays ctx={ctx} panelId={panelId} />
    <ChartMenu open={Boolean(menu)} ctx={ctx} panelId={panelId} at={menu} onClose={() => setMenu(null)} view={chartId => bindings.get(chartId)?.view ?? null} />
  </div>;
}
