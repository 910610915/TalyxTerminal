import { t } from "../i18n";
/* One chart of a layout: the engine's canvas with its legend over it. The binding does the drawing; React only places it. */
import { useEffect, useRef, useState } from "react";
import { surfacePolarity, TxButton, TxIcon, TxTooltip, useTxToast, type ModuleContext } from "@talyx/sdk";
import type { PaneRect } from "../engine/paneLayout";
import type { EventBadgeHit } from "../engine/eventMarksPrimitive";
import { executeChartRemedy, openOverlay, retryChart, shownZone, useStore } from "../store";
import { PRICE_PANE } from "../wire";
import { ChartBinding, type BindingEvents, type PaneLabelHoverHit } from "./binding";
import { isSubMinuteTimeframe } from "./timeframes";
import { Legend } from "./Legend";
import { DrawingBar } from "./DrawingBar";
import { ReplayBar, ReplayPicker } from "./Replay";
import { PricePlus } from "./PricePlus";
import { AlertLineActions } from "./AlertLineActions";
import { ChartGlyph } from "./icons";
import { EventMarkCard } from "./EventMarks";

export interface LabelTooltipStyle {
  left?: string;
  right?: string;
  top: string;
  maxWidth: string;
  maxHeight: string;
  transform?: string;
}

export function labelTooltipPlacement(
  hit: Pick<PaneLabelHoverHit, "x" | "top" | "bottom">,
  paneRect: Pick<PaneRect, "top" | "height">,
  cellWidth: number,
  cellHeight: number,
): LabelTooltipStyle {
  const pad = 8;
  const gap = 8;
  const maxWidth = Math.min(320, Math.max(120, cellWidth - pad * 2));
  const absTop = paneRect.top + hit.top;
  const absBottom = paneRect.top + hit.bottom;
  const spaceAbove = Math.max(0, absTop - gap - pad);
  const spaceBelow = Math.max(0, cellHeight - absBottom - gap - pad);
  const placeAbove = spaceAbove >= 180 || spaceAbove >= spaceBelow;
  const top = placeAbove
    ? Math.max(pad, absTop - gap)
    : Math.min(Math.max(pad, cellHeight - pad), absBottom + gap);
  const maxHeight = Math.min(280, Math.max(64, placeAbove ? spaceAbove : spaceBelow));
  const half = maxWidth / 2;
  let left: string | undefined;
  let right: string | undefined;
  let translateX = "";
  if (hit.x <= pad + half) {
    left = `${pad}px`;
  } else if (hit.x >= cellWidth - pad - half) {
    right = `${pad}px`;
  } else {
    left = `${hit.x}px`;
    translateX = "translateX(-50%)";
  }
  const translateY = placeAbove ? "translateY(-100%)" : "";
  const transform = [translateX, translateY].filter(Boolean).join(" ") || undefined;
  return {
    ...(left !== undefined ? { left } : {}),
    ...(right !== undefined ? { right } : {}),
    top: `${top}px`,
    maxWidth: `${maxWidth}px`,
    maxHeight: `${maxHeight}px`,
    ...(transform ? { transform } : {}),
  };
}

export interface FormattedLabelTooltip {
  text: string;
  hiddenNote: string | null;
}

/** Gracefully truncate tall multi-signal or multi-line hover tooltips to fit inside `maxHeightPx` with a remaining count. */
export function formatLabelTooltip(tooltip: string, maxHeightPx: number): FormattedLabelTooltip {
  const maxLines = Math.max(3, Math.floor((maxHeightPx - 14) / 17));
  const blocks = tooltip.split("\n---\n");
  if (blocks.length > 1) {
    const budget = Math.max(2, maxLines - 1);
    const kept: string[] = [];
    let usedLines = 0;
    for (const block of blocks) {
      const blockLines = block.split("\n");
      const cost = kept.length > 0 ? blockLines.length + 1 : blockLines.length;
      if (kept.length > 0 && usedLines + cost > budget) break;
      if (kept.length === 0 && blockLines.length > budget) {
        kept.push(blockLines.slice(0, budget).join("\n"));
        usedLines = budget;
        break;
      }
      kept.push(block);
      usedLines += cost;
    }
    const omitted = blocks.length - kept.length;
    if (omitted > 0) {
      return {
        text: kept.join("\n---\n"),
        hiddenNote: t("+{count} more", { count: omitted }),
      };
    }
    return { text: tooltip, hiddenNote: null };
  }
  const lines = tooltip.split("\n");
  if (lines.length <= maxLines) {
    return { text: tooltip, hiddenNote: null };
  }
  const keepCount = Math.max(2, maxLines - 1);
  return {
    text: lines.slice(0, keepCount).join("\n"),
    hiddenNote: t("+{count} more lines", { count: lines.length - keepCount }),
  };
}

export interface ChartCellOverlayInput {
  loaded: boolean;
  barCount: number;
  statusState: string | null;
  hasStreamProblem: boolean;
  hasError: boolean;
  stalled: boolean;
  liveOnly: boolean;
  timeframe: string | null | undefined;
  replayActive: boolean;
}

/** Pure visibility state for ChartCell's loading vs recovery overlays (handles 0-closed-bar replay cleanly). */
export function resolveChartCellOverlayState(input: ChartCellOverlayInput): {
  failed: boolean;
  emptyLoaded: boolean;
  showRecovery: boolean;
  loading: boolean;
} {
  const { loaded, barCount, statusState, hasStreamProblem, hasError, stalled, liveOnly, timeframe, replayActive } = input;
  const failed = hasError || statusState === "failed" || hasStreamProblem || (stalled && barCount === 0 && !replayActive);
  const waitingLiveSubMinute = loaded && barCount === 0 && !failed
    && (statusState === "live" || statusState === "delayed")
    && (liveOnly || Boolean(timeframe && isSubMinuteTimeframe(timeframe)));
  const replayAwaitingFirstBar = replayActive && loaded && barCount === 0 && !failed;
  const emptyLoaded = loaded && barCount === 0 && !waitingLiveSubMinute && !replayAwaitingFirstBar
    && statusState !== null && statusState !== "connecting" && statusState !== "recovering";
  const showRecovery = (failed && barCount === 0) || emptyLoaded;
  const loading = !showRecovery && !replayAwaitingFirstBar && (
    !loaded || (barCount === 0 && (statusState === null || statusState === "connecting" || statusState === "recovering" || waitingLiveSubMinute))
  );
  return { failed, emptyLoaded, showRecovery, loading };
}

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
  const [partial, setPartial] = useState(() => entry?.feed.partial ?? false);
  const [liveOnly, setLiveOnly] = useState(() => entry?.feed.liveOnly ?? false);
  const [stalled, setStalled] = useState(false);
  const [remedyBusy, setRemedyBusy] = useState(false);
  const [hoveredEvent, setHoveredEvent] = useState<EventBadgeHit | null>(null);
  const [pinnedEvent, setPinnedEvent] = useState<EventBadgeHit | null>(null);
  const [hoveredLabel, setHoveredLabel] = useState<PaneLabelHoverHit | null>(null);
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
    setHoveredLabel(null);
  }, [seriesId, instrumentId, timeframe, overlayOpen]);
  const feed = entry?.feed;
  useEffect(() => {
    if (!feed) return;
    setLoaded(feed.loaded);
    setBarCount(feed.bars.time.length);
    setPartial(feed.partial);
    setLiveOnly(feed.liveOnly);
    return feed.listen(event => {
      if (event.kind === "bars") {
        setLoaded(feed.loaded);
        setBarCount(feed.bars.time.length);
        setPartial(feed.partial);
        setLiveOnly(feed.liveOnly);
      }
    });
  }, [feed]);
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
    }, active, setAwayFromLatest, (title, detail) => toast({ id: "chart-goto-date", title, detail, tone: "info" }), initialWheelZoom,
    hit => setHoveredLabel(prev => (prev?.key === hit?.key && prev?.x === hit?.x && prev?.top === hit?.top ? prev : hit)));
    binding.current = created; bindings.set(chartId, created);
    return () => { created.dispose(); bindings.delete(chartId); binding.current = null; setAwayFromLatest(false); };
  }, [ready, chartId]);
  useEffect(() => { binding.current?.setUi(ui); }, [ui]);
  useEffect(() => { binding.current?.setActive(active); }, [active]);
  const statusState = entry?.status?.state ?? null;
  const statusSince = entry?.status?.since ?? null;
  const replayActive = Boolean(entry?.replay?.active);
  useEffect(() => {
    setStalled(false);
    if (barCount > 0 || replayActive) return;
    if (statusState !== null && statusState !== "connecting" && statusState !== "recovering") return;
    const age = statusSince ? Date.now() - statusSince : 0;
    const wait = Math.max(0, 15_000 - age);
    const timer = setTimeout(() => setStalled(true), wait);
    return () => clearTimeout(timer);
  }, [seriesId, barCount, statusState, statusSince, replayActive]);
  const shownEvent = pinnedEvent ?? hoveredEvent;
  useEffect(() => { binding.current?.setSelectedEventKey(shownEvent?.key ?? null); }, [shownEvent?.key]);
  const hasStreamProblem = Boolean(entry?.status?.problem) && (statusState === "failed" || statusState === "recovering" || statusState === "connecting");
  const { showRecovery, loading } = resolveChartCellOverlayState({
    loaded,
    barCount,
    statusState,
    hasStreamProblem,
    hasError: Boolean(entry?.error),
    stalled,
    liveOnly,
    timeframe,
    replayActive,
  });
  // Background backfill, partial window fill, or series-switch load shows a quiet, click-through pill while keeping the chart usable.
  const dataLoadingHint = (dataLoading !== null || partial) && !loading && !showRecovery;
  const sourceLabel = entry?.chart?.document.instrument.venueName ?? entry?.chart?.document.instrument.venueId ?? "";
  const recoveryRemedy = entry?.status?.problem?.remedy ?? entry?.errorRemedy ?? null;
  const recoveryMessage = entry?.error
    ?? entry?.status?.problem?.message
    ?? (stalled && sourceLabel
      ? t("Can't reach {Source}. Check your network or proxy.", { Source: sourceLabel })
      : t("Market data could not be loaded."));
  const customBg = entry?.chart?.document.display.appearance?.background;
  const surface = customBg ? surfacePolarity(customBg) : undefined;
  const mainRect = paneRects.get(PRICE_PANE);
  const visualActive = showActiveBorder ?? (active && multiPane);
  const runRecoveryRemedy = () => {
    if (!recoveryRemedy) return;
    void executeChartRemedy(ctx, panelId, chartId, recoveryRemedy, {
      fromStreamProblem: Boolean(entry?.status?.problem?.remedy),
      onBusyChange: setRemedyBusy,
    });
  };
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
          {recoveryRemedy && (
            <TxButton variant="primary" size="sm" loading={remedyBusy} onClick={runRecoveryRemedy}>
              {recoveryRemedy.label}
            </TxButton>
          )}
          <TxButton variant={recoveryRemedy ? "default" : "primary"} size="sm" onClick={() => {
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
    {!entry?.replay?.active && (
      <AlertLineActions panelId={panelId} chartId={chartId} binding={() => binding.current} pane={mainRect} viewReady={Boolean(entry?.viewReady)} />
    )}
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
    {!shownEvent && hoveredLabel && (() => {
      const hitRect = paneRects.get(hoveredLabel.paneId);
      if (!hitRect) return null;
      const cellWidth = canvas.current?.clientWidth ?? 600;
      const cellHeight = canvas.current?.clientHeight ?? (hitRect.top + hitRect.height);
      const style = labelTooltipPlacement(hoveredLabel, hitRect, cellWidth, cellHeight);
      const maxHeightPx = Number.parseInt(style.maxHeight, 10) || 280;
      const formatted = formatLabelTooltip(hoveredLabel.tooltip, maxHeightPx);
      return (
        <div
          className="tx-glass chart-label-tooltip"
          role="tooltip"
          style={style}
        >
          <div className="chart-label-tooltip-body">{formatted.text}</div>
          {formatted.hiddenNote && <div className="chart-label-tooltip-more">{formatted.hiddenNote}</div>}
        </div>
      );
    })()}
  </div>;
}
