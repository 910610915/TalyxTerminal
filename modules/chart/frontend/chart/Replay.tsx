import { t } from "../i18n";
/* Bar replay (TradingView): Replay in the top bar arms the active chart; a click on it picks the bar replay starts
   from (a line follows the pointer, what comes after is shaded). While replaying, a bar under the chart plays, pauses
   and steps the bars on, sets the speed, picks another start and goes back to real time. */
import { useEffect, useRef, useState } from "react";
import { TxButton, TxIconButton, TxMenu, TxTooltip, type ModuleContext } from "@talyx/sdk";
import { post } from "../api";
import { chartAction, replaySyncPeersOf, setUi, shownZone, useStore } from "../store";
import { barTimeText } from "../engine/timeZone";
import { isDailyOrLonger } from "./timeframes";
import { ChartGlyph } from "./icons";
import type { ChartBinding } from "./binding";

/** Bars a second, TradingView's speeds. */
const SPEEDS = [0.5, 1, 2, 5, 10];

export function ReplayPicker({ ctx, panelId, chartId, binding }: { ctx: ModuleContext; panelId: string; chartId: string; binding: () => ChartBinding | null }) {
  const [cursor, setCursor] = useState<{ x: number; at: number | null } | null>(null);
  const zone = useStore(state => shownZone(state.charts[chartId]));
  const timeframe = useStore(state => state.charts[chartId]?.chart?.document.series.timeframe ?? "1m");

  // Esc works even when focus is outside the overlay div.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        setUi(panelId, { replayPick: null });
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [panelId]);

  const resolveAt = (clientX: number, clientY: number, offsetX: number): number | null => {
    const view = binding()?.view;
    if (!view) return null;
    if (typeof view.timeAtClient === "function") return view.timeAtClient(clientX, clientY);
    return view.timeAtX(offsetX);
  };

  const pick = (clientX: number, clientY: number, offsetX: number) => {
    const at = resolveAt(clientX, clientY, offsetX);
    if (at === null) return;
    setUi(panelId, { replayPick: null });
    const syncChartIds = replaySyncPeersOf(chartId);
    void chartAction(chartId, () => post(ctx, "/replay/start", syncChartIds.length ? { chartId, at, syncChartIds } : { chartId, at }));
  };

  return <div className="chart-replay-pick" role="button" aria-label={t("Pick the bar replay starts from")} tabIndex={-1}
    onMouseMove={event => {
      const at = resolveAt(event.clientX, event.clientY, event.nativeEvent.offsetX);
      setCursor(at !== null ? { x: event.nativeEvent.offsetX, at } : null);
    }}
    onMouseLeave={() => setCursor(null)}
    onClick={event => pick(event.clientX, event.clientY, event.nativeEvent.offsetX)}
    onContextMenu={event => { event.preventDefault(); setUi(panelId, { replayPick: null }); }}
    onKeyDown={event => { if (event.key === "Escape") setUi(panelId, { replayPick: null }); }}>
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
          {barTimeText(zone, cursor.at, isDailyOrLonger(timeframe))}
        </div>
      )}
    </>}
  </div>;
}

export function ReplayBar({ ctx, panelId, chartId }: { ctx: ModuleContext; panelId: string; chartId: string }) {
  const replay = useStore(state => state.charts[chartId]?.replay);
  const [playing, setPlaying] = useState(false);
  const [speed, setSpeed] = useState(1);
  const step = (bars: number) => {
    const syncChartIds = replaySyncPeersOf(chartId);
    return chartAction(chartId, () => post(ctx, "/replay/step", syncChartIds.length ? { chartId, bars, syncChartIds } : { chartId, bars }));
  };
  const stopReplay = () => {
    const syncChartIds = replaySyncPeersOf(chartId);
    return chartAction(chartId, () => post(ctx, "/replay/stop", syncChartIds.length ? { chartId, syncChartIds } : { chartId }));
  };
  // One step at a time: the next waits for the previous one's answer, so a slow step never piles up requests.
  const busy = useRef(false);
  useEffect(() => {
    if (!playing || !replay?.active) return;
    const timer = setInterval(() => {
      if (busy.current) return;
      busy.current = true;
      step(1).then(ok => { busy.current = false; if (!ok) setPlaying(false); });
    }, 1000 / speed);
    return () => clearInterval(timer);
  // The step and fail helpers only close over the chart, which keys this bar.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [playing, speed, replay?.active]);
  useEffect(() => { if (!replay?.active || replay.end) setPlaying(false); }, [replay?.active, replay?.end]);
  if (!replay?.active) return null;
  return <div className="chart-replay-bar tx-glass" role="toolbar" aria-label={t("Replay")}>
    <TxTooltip label={t("Select bar")}><TxButton variant="tool" size="sm" aria-label={t("Select bar")} onClick={() => {
      setPlaying(false);
      // Restore full history before re-picking so the user can choose any bar (including past the previous cut).
      void stopReplay().then(ok => { if (ok) setUi(panelId, { replayPick: chartId }); });
    }}><ChartGlyph name="replay" /></TxButton></TxTooltip>
    <span className="chart-tb-divider" />
    <TxIconButton variant="tool" size="sm" icon={playing ? "pause" : "play"} label={playing ? t("Pause") : t("Play")} disabled={replay.end} onClick={() => setPlaying(value => !value)} />
    <TxTooltip label={t("Forward")}><TxButton variant="tool" size="sm" aria-label={t("Forward")} disabled={replay.end || playing} onClick={() => void step(1)}><ChartGlyph name="step-forward" /></TxButton></TxTooltip>
    <TxMenu label={t("Replay speed")} items={SPEEDS.map(value => ({ id: String(value), label: value === 1 ? t("1 bar a second") : t("{value} bars a second", { value }), checked: value === speed, onSelect: () => setSpeed(value) }))}
      trigger={<TxButton variant="tool" size="sm" aria-label={t("Replay speed")}>{speed}×</TxButton>} />
    {replay.end && <span className="chart-muted">{t("No more bars")}</span>}
    <span className="chart-tb-divider" />
    <TxButton variant="tool" size="sm" onClick={() => { setPlaying(false); void stopReplay(); }}><ChartGlyph name="return-live" />{t("Jump to real time")}</TxButton>
  </div>;
}
