import { t } from "../i18n";
/* One chart of a layout: the engine's canvas with its legend over it. The binding does the drawing; React only places it. */
import { useEffect, useRef, useState } from "react";
import { surfacePolarity, TxButton, TxIcon, TxTooltip, useTxToast, type ModuleContext } from "@talyx/sdk";
import type { PaneRect } from "../engine/paneLayout";
import type { EventBadgeHit } from "../engine/eventMarksPrimitive";
import { openOverlay, retryChart, shownZone, useStore } from "../store";
import { PRICE_PANE } from "../wire";
import { ChartBinding, type BindingEvents } from "./binding";
import { Legend } from "./Legend";
import { DrawingBar } from "./DrawingBar";
import { ReplayBar, ReplayPicker } from "./Replay";
import { PricePlus } from "./PricePlus";
import { AlertLineActions } from "./AlertLineActions";
import { ChartGlyph } from "./icons";
import { EventMarkCard } from "./EventMarks";

export interface CellProps {
  ctx: ModuleContext;
  panelId: string;
  chartId: string;
  active: boolean;
  showActiveBorder?: boolean;
  onActivate(): void;
  events: BindingEvents;
  bindings: Map<string, ChartBinding>;
  initialWheelZoom?: number;
  onJumpToLatest?(): void;
  onIndicatorSettings(chartId: string, indicatorId: string): void;
}

export function ChartCell({ ctx, panelId, chartId, active, showActiveBorder, onActivate, events, bindings, initialWheelZoom, onJumpToLatest, onIndicatorSettings }: CellProps) {
  const toast = useTxToast();
  const canvas = useRef<HTMLDivElement>(null);
  const ui = useStore(state => state.ui[panelId]);
  const entry = useStore(state => state.charts[chartId]);
  const dataLoading = useStore(state => state.charts[chartId]?.dataLoading ?? null);
  const locked = useStore(state => Boolean(state.layouts[panelId]?.lockedCharts?.[chartId]));
  const multiPane = useStore(state => (state.layouts[panelId]?.charts.length ?? 1) > 1);
  const overlayOpen = useStore(state => state.overlays[panelId] !== null && state.overlays[panelId] !== undefined);
  const ready = entry?.chart !== null && entry !== undefined;
  const seriesId = entry?.chart?.document.series.seriesId;
  const instrumentId = entry?.chart?.document.instrument.instrumentId;
  const timeframe = entry?.chart?.document.series.timeframe;
  const binding = useRef<ChartBinding | null>(null);
  const [paneRects, setPaneRects] = useState(new Map<string, PaneRect>());
  const [awayFromLatest, setAwayFromLatest] = useState(false);
  const [loaded, setLoaded] = useState(() => entry?.feed.loaded ?? false);
  const [barCount, setBarCount] = useState(() => entry?.feed.bars.time.length ?? 0);
  const [stalled, setStalled] = useState(false);
  const [hoveredEvent, setHoveredEvent] = useState<EventBadgeHit | null>(null);
  const [pinnedEvent, setPinnedEvent] = useState<EventBadgeHit | null>(null);
  const cardHovered = useRef(false);
  const hoverCloseTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const cancelHoverClose = () => {
    if (hoverCloseTimer.current !== null) {
      clearTimeout(hoverCloseTimer.current);
      hoverCloseTimer.current = null;
    }
  };
  const scheduleHoverClose = () => {
    cancelHoverClose();
    hoverCloseTimer.current = setTimeout(() => {
      hoverCloseTimer.current = null;
      if (!cardHovered.current) setHoveredEvent(null);
    }, 180);
  };
  useEffect(() => () => cancelHoverClose(), []);
  // Auto-close any open EventMarkCard when symbol, timeframe, series changes, or any modal overlay opens.
  useEffect(() => {
    cardHovered.current = false;
    cancelHoverClose();
    setPinnedEvent(null);
    setHoveredEvent(null);
  }, [seriesId, instrumentId, timeframe, overlayOpen]);
  useEffect(() => {
    if (!entry) return;
    setLoaded(entry.feed.loaded);
    setBarCount(entry.feed.bars.time.length);
    return entry.feed.listen(event => {
      if (event.kind === "bars") {
        setLoaded(entry.feed.loaded);
        setBarCount(entry.feed.bars.time.length);
      }
    });
  }, [entry]);
  useEffect(() => {
    if (!ready) { setAwayFromLatest(false); return; }
    const created = new ChartBinding(canvas.current!, ctx, chartId, ui, events, setPaneRects, {
      onHover: hit => {
        if (hit) {
          cancelHoverClose();
          setHoveredEvent(prev => (prev?.key === hit.key ? prev : hit));
        } else if (!cardHovered.current) {
          scheduleHoverClose();
        }
      },
      onClick: hit => {
        cancelHoverClose();
        setPinnedEvent(prev => (hit && prev?.key === hit.key ? null : hit));
      },
    }, active, setAwayFromLatest, (title, detail) => toast({ id: "chart-goto-date", title, detail, tone: "info" }), initialWheelZoom);
    binding.current = created; bindings.set(chartId, created);
    return () => { created.dispose(); bindings.delete(chartId); binding.current = null; setAwayFromLatest(false); };
  }, [ready, chartId]);
  useEffect(() => { binding.current?.setUi(ui); }, [ui]);
  useEffect(() => { binding.current?.setActive(active); }, [active]);
  const statusState = entry?.status?.state ?? null;
  const statusSince = entry?.status?.since ?? null;
  useEffect(() => {
    setStalled(false);
    if (barCount > 0) return;
    if (statusState !== null && statusState !== "connecting" && statusState !== "recovering") return;
    const age = statusSince ? Date.now() - statusSince : 0;
    const wait = Math.max(0, 15_000 - age);
    const timer = setTimeout(() => setStalled(true), wait);
    return () => clearTimeout(timer);
  }, [seriesId, barCount, statusState, statusSince]);
  const shownEvent = pinnedEvent ?? hoveredEvent;
  useEffect(() => { binding.current?.setSelectedEventKey(shownEvent?.key ?? null); }, [shownEvent?.key]);
  const hasStreamProblem = Boolean(entry?.status?.problem) && (statusState === "failed" || statusState === "recovering" || statusState === "connecting");
  const failed = Boolean(entry?.error) || statusState === "failed" || hasStreamProblem || (stalled && barCount === 0);
  const emptyLoaded = loaded && barCount === 0 && statusState !== null && statusState !== "connecting" && statusState !== "recovering";
  const showRecovery = (failed && barCount === 0) || emptyLoaded;
  const loading = !showRecovery && (!loaded || (barCount === 0 && (statusState === null || statusState === "connecting" || statusState === "recovering")));
  // Background backfill or series-switch load shows a quiet, click-through pill while keeping the chart usable.
  const dataLoadingHint = dataLoading !== null && !loading && !showRecovery;
  const sourceLabel = entry?.chart?.document.instrument.venueName ?? entry?.chart?.document.instrument.venueId ?? "";
  const recoveryMessage = entry?.error
    ?? entry?.status?.problem?.message
    ?? (stalled && sourceLabel
      ? t("Can't reach {Source}. Check your network or proxy.", { Source: sourceLabel })
      : t("Market data could not be loaded."));
  const customBg = entry?.chart?.document.display.appearance?.background;
  const surface = customBg ? surfacePolarity(customBg) : undefined;
  const mainRect = paneRects.get(PRICE_PANE);
  const visualActive = showActiveBorder ?? (active && multiPane);
  return <div className="chart-cell" data-active={visualActive} data-locked={locked || undefined} data-tx-surface={surface} onMouseDownCapture={onActivate}>
    <div ref={canvas} className="chart-canvas" />
    {loading && <div className="chart-loading" role="status" aria-live="polite">{t("Loading chart…")}</div>}
    {dataLoadingHint && <div className="chart-data-loading" role="status" aria-live="polite">{t("Loading data…")}</div>}
    {showRecovery && <div className="chart-recovery" role="alert">
      <div className="chart-start-card">
        <TxIcon name="alert" className="chart-start-icon" />
        <p className="chart-start-title">{t("Unable to load chart data")}</p>
        <p className="chart-start-problem">{recoveryMessage}</p>
        <div className="chart-start-actions">
          <TxButton variant="primary" size="sm" onClick={() => {
            if (entry?.retryOperation) entry.retryOperation();
            else retryChart(ctx, chartId);
          }}>
            <TxIcon name="refresh" />{t("Retry")}
          </TxButton>
          <TxButton size="sm" onClick={() => openOverlay(panelId, { kind: "symbol", mode: "symbol", query: "" })}>
            <TxIcon name="search" />{t("Search symbol")}
          </TxButton>
          <TxButton variant="quiet" size="sm" onClick={() => { void ctx.platform?.settings?.open("general"); }}>
            <TxIcon name="settings" />{t("Open network settings")}
          </TxButton>
        </div>
      </div>
    </div>}
    {locked && multiPane && <div className="chart-cell-lock-badge" title={t("Locked against symbol jumps")}><TxIcon name="lock" width={12} height={12} /></div>}
    <Legend ctx={ctx} panelId={panelId} chartId={chartId} onIndicatorSettings={id => onIndicatorSettings(chartId, id)} rects={paneRects} />
    <DrawingBar ctx={ctx} panelId={panelId} chartId={chartId} />
    {ui.replayPick === chartId && <ReplayPicker ctx={ctx} panelId={panelId} chartId={chartId} binding={() => binding.current} />}
    <ReplayBar ctx={ctx} panelId={panelId} chartId={chartId} />
    <PricePlus panelId={panelId} chartId={chartId} binding={() => binding.current} paneTop={mainRect?.top ?? 0} />
    <AlertLineActions panelId={panelId} chartId={chartId} binding={() => binding.current} pane={mainRect} viewReady={Boolean(entry?.viewReady)} />
    {awayFromLatest && barCount > 0 && !showRecovery && !loading && (
      <div className="chart-jump-latest">
        <TxTooltip label={t("Jump to latest (Alt+Shift+Right)")}>
          <TxButton variant="tool" size="sm" className="tx-glass chart-jump-latest-btn" aria-label={t("Jump to latest")} onClick={onJumpToLatest}>
            <ChartGlyph name="return-live" />
          </TxButton>
        </TxTooltip>
      </div>
    )}
    {shownEvent && mainRect && <EventMarkCard ctx={ctx} hit={shownEvent} pinned={Boolean(pinnedEvent)}
      paneWidth={canvas.current?.clientWidth ?? 600} paneTop={mainRect.top} paneHeight={mainRect.height}
      timeZone={shownZone(entry)}
      onPin={() => setPinnedEvent(shownEvent)}
      onPointerEnter={() => { cardHovered.current = true; cancelHoverClose(); }}
      onPointerLeave={() => { cardHovered.current = false; scheduleHoverClose(); }}
      onClose={() => { cardHovered.current = false; cancelHoverClose(); setPinnedEvent(null); setHoveredEvent(null); }} />}
  </div>;
}
