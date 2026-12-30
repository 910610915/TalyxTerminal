import { t } from "../i18n";
/* Bar replay (TradingView): Replay in the top bar arms the active chart; a click on it picks the bar replay starts
   from (a line follows the pointer, what comes after is shaded). A draggable bottom-center bar plays, pauses and steps
   the bars on, sets the speed, picks another bar or date, and exits replay in place. */
import { useEffect, useRef, useState } from "react";
import { TxButton, TxIcon, TxIconButton, TxMenu, TxTooltip, useTxToast, type ModuleContext } from "@talyx/sdk";
import { post } from "../api";
import { chartAction, chartBarZone, message, openOverlay, replaySyncPeersOf, setUi, store, useStore } from "../store";
import { barTimeText } from "../engine/timeZone";
import { isDailyOrLonger, isSubMinuteTimeframe } from "./timeframes";
import { useRelativeFloatingBarPosition } from "./floatingBar";
import { ChartGlyph } from "./icons";
import type { ChartBinding } from "./binding";
import type { ChartView } from "../engine/ChartView";

/** Bars a second, TradingView's speeds. */
const SPEEDS = [0.5, 1, 2, 5, 10];

export type ReplayTimeSource = Pick<ChartView, "timeAtX"> & Partial<Pick<ChartView, "timeAtClient">>;

/** Clear `replayPick` on any panel currently picking for `chartIds`. */
export function clearReplayPick(chartIds: string | readonly string[]): void {
  const targets = new Set(typeof chartIds === "string" ? [chartIds] : chartIds);
  for (const [panelId, panelUi] of Object.entries(store.getState().ui)) {
    if (panelUi?.replayPick && targets.has(panelUi.replayPick)) {
      setUi(panelId, { replayPick: null });
    }
  }
}

export interface StartReplayOptions {
  onWarning?: (warning: string) => void;
  /** When provided, errors are surfaced inline to the caller instead of setting chart-level error state. */
  onError?: (errorText: string) => void;
}

/** Start bar replay on `chartId` (plus synced peers when enabled) and surface any peer startup warnings. */
export async function startChartReplay(
  ctx: ModuleContext,
  chartId: string,
  at: number,
  onWarningOrOptions?: ((warning: string) => void) | StartReplayOptions,
): Promise<boolean> {
  const options: StartReplayOptions = typeof onWarningOrOptions === "function"
    ? { onWarning: onWarningOrOptions }
    : (onWarningOrOptions ?? {});
  const syncChartIds = replaySyncPeersOf(chartId);
  const run = async () => {
    const result = await post(
      ctx,
      "/replay/start",
      syncChartIds.length ? { chartId, at, syncChartIds } : { chartId, at },
      { timeoutMs: 60_000 },
    );
    if (options.onWarning && result?.warnings?.length) {
      for (const warning of result.warnings) options.onWarning(warning);
    }
  };
  if (options.onError) {
    try {
      await run();
      return true;
    } catch (error) {
      options.onError(message(error));
      return false;
    }
  }
  return chartAction(chartId, run);
}

/** Stop bar replay on `chartId` (plus synced peers when enabled) and clear any active replay pick overlay. */
export function stopChartReplay(ctx: ModuleContext, chartId: string): Promise<boolean> {
  const syncChartIds = replaySyncPeersOf(chartId);
  clearReplayPick(syncChartIds.length ? [chartId, ...syncChartIds] : [chartId]);
  return chartAction(chartId, () => post(ctx, "/replay/stop", syncChartIds.length ? { chartId, syncChartIds } : { chartId }));
}

/** Toggle replay bar picking for `chartId` on `panelId` without stopping an active replay session. */
export function toggleReplayPick(panelId: string, chartId: string): boolean {
  const picking = store.getState().ui[panelId]?.replayPick === chartId;
  const next = picking ? null : chartId;
  setUi(panelId, { replayPick: next });
  return next === chartId;
}

/** Resolve the pickable bar timestamp under the pointer; blocks extrapolated future timestamps while replaying. */
export function resolveReplayPickTime(
  view: ReplayTimeSource | null | undefined,
  clientX: number,
  clientY: number,
  offsetX: number,
  replay: { active: boolean; at: number | null } | null | undefined,
): number | null {
  if (!view) return null;
  const at = typeof view.timeAtClient === "function" ? view.timeAtClient(clientX, clientY) : view.timeAtX(offsetX);
  if (at === null) return null;
  if (replay?.active && replay.at !== null && at > replay.at) return null;
  return at;
}

export function ReplayPicker({ ctx, panelId, chartId, binding }: { ctx: ModuleContext; panelId: string; chartId: string; binding: () => ChartBinding | null }) {
  const toast = useTxToast();
  const [cursor, setCursor] = useState<{ x: number; at: number | null } | null>(null);
  const zone = useStore(state => chartBarZone(state.charts[chartId]));
  const timeframe = useStore(state => state.charts[chartId]?.chart?.document.series.timeframe ?? "1m");
  const replay = useStore(state => state.charts[chartId]?.replay);

  // Esc works even when focus is outside the overlay div, but yields when a dialog/menu already handled Esc
  // (Radix closes dialogs on `document` before `window` fires, setting `defaultPrevented`) or an overlay is open.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      if (store.getState().overlays[panelId]) return;
      if (event.target instanceof Element && event.target.closest("[role=dialog], [role=menu]")) return;
      event.preventDefault();
      setUi(panelId, { replayPick: null });
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [panelId]);

  const resolveAt = (clientX: number, clientY: number, offsetX: number): number | null =>
    resolveReplayPickTime(binding()?.view, clientX, clientY, offsetX, replay);

  const pick = (clientX: number, clientY: number, offsetX: number) => {
    const at = resolveAt(clientX, clientY, offsetX);
    if (at === null) return;
    setUi(panelId, { replayPick: null });
    void startChartReplay(ctx, chartId, at, detail => {
      toast({ id: "chart-replay-sync-warning", title: t("Replay"), detail, tone: "info" });
    });
  };

  return <div className="chart-replay-pick" role="button" aria-label={t("Pick the bar replay starts from")} tabIndex={-1}
    onMouseMove={event => {
      const at = resolveAt(event.clientX, event.clientY, event.nativeEvent.offsetX);
      setCursor(at !== null ? { x: event.nativeEvent.offsetX, at } : null);
    }}
    onMouseLeave={() => setCursor(null)}
    onClick={event => pick(event.clientX, event.clientY, event.nativeEvent.offsetX)}
    onContextMenu={event => { event.preventDefault(); setUi(panelId, { replayPick: null }); }}>
    {cursor !== null && <>
      <div className="chart-replay-line" style={{ left: cursor.x }} />
      <div className="chart-replay-shade" style={{ left: cursor.x }} />
      {cursor.at !== null && (
        <div
          className="tx-glass"
          style={{
            position: "absolute",
            left: cursor.x,
            bottom: 32,
            transform: "translateX(-50%)",
            padding: "2px 6px",
            borderRadius: "var(--tx-radius-sm)",
            fontSize: "var(--tx-size-xs)",
            pointerEvents: "none",
            whiteSpace: "nowrap",
          }}
        >
          {barTimeText(zone, cursor.at, isDailyOrLonger(timeframe), isSubMinuteTimeframe(timeframe))}
        </div>
      )}
    </>}
  </div>;
}

export function ReplayBar({ ctx, panelId, chartId }: { ctx: ModuleContext; panelId: string; chartId: string }) {
  const replay = useStore(state => state.charts[chartId]?.replay);
  const picking = useStore(state => state.ui[panelId]?.replayPick === chartId);
  const dateDialogOpen = useStore(state => {
    const overlay = state.overlays[panelId];
    if (overlay?.kind !== "replayDate") return false;
    if (overlay.chartId === chartId) return true;
    const layout = state.layouts[panelId];
    return Boolean(layout?.sync.replay && layout.charts.includes(chartId) && layout.charts.includes(overlay.chartId));
  });
  const savedPos = useStore(state => state.ui[panelId]?.replayBarPosByChart?.[chartId] ?? null);
  const hideFutureDrawings = useStore(state => state.ui[panelId]?.replayHideFutureDrawings !== false);
  const root = useRef<HTMLDivElement>(null);
  const [playing, setPlaying] = useState(false);
  const [speed, setSpeed] = useState(1);
  const active = Boolean(replay?.active);
  const visible = active || picking;
  const { position, moving, startMove } = useRelativeFloatingBarPosition({
    barRef: root,
    active: visible,
    savedPosition: savedPos,
    onCommit: next => {
      const current = store.getState().ui[panelId]?.replayBarPosByChart ?? {};
      setUi(panelId, { replayBarPosByChart: { ...current, [chartId]: next } });
    },
  });
  const resetPosition = () => {
    const current = store.getState().ui[panelId]?.replayBarPosByChart;
    if (!current || !(chartId in current)) return;
    const next = { ...current };
    delete next[chartId];
    setUi(panelId, { replayBarPosByChart: next });
  };
  const step = (bars: number) => {
    const syncChartIds = replaySyncPeersOf(chartId);
    return chartAction(chartId, () => post(ctx, "/replay/step", syncChartIds.length ? { chartId, bars, syncChartIds } : { chartId, bars }));
  };
  // One step at a time: the next waits for the previous one's answer, so a slow step never piles up requests.
  const busy = useRef(false);
  useEffect(() => {
    if (!playing || !active) return;
    const timer = setInterval(() => {
      if (busy.current) return;
      busy.current = true;
      step(1).then(ok => { busy.current = false; if (!ok) setPlaying(false); });
    }, 1000 / speed);
    return () => clearInterval(timer);
  // The step and fail helpers only close over the chart, which keys this bar.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [playing, speed, active]);
  useEffect(() => { if (!active || replay?.end) setPlaying(false); }, [active, replay?.end]);
  useEffect(() => { if (picking || dateDialogOpen) setPlaying(false); }, [picking, dateDialogOpen]);
  if (!visible) return null;
  const atEnd = Boolean(replay?.end);
  return <div
    ref={root}
    className="chart-replay-bar tx-glass"
    role="toolbar"
    aria-label={t("Replay")}
    data-positioned={position ? "" : undefined}
    data-dragging={moving ? "" : undefined}
    style={position ? { left: position.x, top: position.y } : undefined}
    onPointerDown={startMove}
  >
    <span
      className="chart-replay-handle"
      title={t("Drag to move (double-click to reset)")}
      aria-hidden="true"
      onDoubleClick={resetPosition}
    />
    <TxTooltip label={t("Select bar")}><TxButton variant="tool" size="sm" className="chart-replay-icon-btn chart-replay-pick-btn" aria-label={t("Select bar")} aria-pressed={picking} onClick={() => {
      setPlaying(false);
      toggleReplayPick(panelId, chartId);
    }}><ChartGlyph name="replay" /></TxButton></TxTooltip>
    <TxTooltip label={t("Select date…")}><TxButton variant="tool" size="sm" className="chart-replay-icon-btn" aria-label={t("Select date…")} onClick={() => {
      setPlaying(false);
      openOverlay(panelId, { kind: "replayDate", chartId });
    }}><TxIcon name="calendar" /></TxButton></TxTooltip>
    <span className="chart-replay-sep" />
    <TxTooltip label={playing ? t("Pause") : t("Play")}><TxButton variant="tool" size="sm" className="chart-replay-icon-btn" aria-label={playing ? t("Pause") : t("Play")} disabled={!active || atEnd} onClick={() => {
      if (picking) setUi(panelId, { replayPick: null });
      setPlaying(value => !value);
    }}><TxIcon name={playing ? "pause" : "play"} /></TxButton></TxTooltip>
    <TxTooltip label={t("Forward")}><TxButton variant="tool" size="sm" className="chart-replay-icon-btn" aria-label={t("Forward")} disabled={!active || atEnd || playing} onClick={() => {
      if (picking) setUi(panelId, { replayPick: null });
      void step(1);
    }}><ChartGlyph name="step-forward" /></TxButton></TxTooltip>
    <TxMenu label={t("Replay speed")} items={SPEEDS.map(value => ({ id: String(value), label: value === 1 ? t("1 bar a second") : t("{value} bars a second", { value }), checked: value === speed, onSelect: () => setSpeed(value) }))}
      trigger={<TxButton variant="tool" size="sm" className="chart-replay-speed" aria-label={t("Replay speed")}>{speed}×</TxButton>} />
    {active && atEnd && <span className="chart-replay-end">{t("No more bars")}</span>}
    <span className="chart-replay-sep" />
    <TxTooltip label={hideFutureDrawings ? t("Show pre-existing future drawings") : t("Hide pre-existing future drawings")}>
      <TxIconButton
        variant="tool"
        size="sm"
        className="chart-replay-icon-btn"
        icon={hideFutureDrawings ? "eye-off" : "eye"}
        tone={hideFutureDrawings ? "active" : "default"}
        aria-pressed={hideFutureDrawings}
        label={hideFutureDrawings ? t("Show pre-existing future drawings") : t("Hide pre-existing future drawings")}
        title={undefined}
        onClick={() => setUi(panelId, { replayHideFutureDrawings: !hideFutureDrawings })}
      />
    </TxTooltip>
    <span className="chart-replay-sep" />
    <TxButton variant="tool" size="sm" className="chart-replay-exit" onClick={() => {
      setPlaying(false);
      if (active) {
        void stopChartReplay(ctx, chartId);
      } else {
        setUi(panelId, { replayPick: null });
      }
    }}><TxIcon name="close" />{t("Exit replay")}</TxButton>
  </div>;
}
