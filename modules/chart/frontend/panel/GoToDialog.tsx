import { t } from "../i18n";
/* Go to (TradingView): a date, or a custom range, brought into view on the chart (older bars are fetched first). */
import { useState } from "react";
import { TxButton, TxDialog, TxField, TxInput, TxTabs } from "@talyx/sdk";
import { chartEntry, effectiveCutoff, focusChart, openOverlay, shownZone, useStore } from "../store";
import { wallClock, zoneOffset } from "../engine/timeZone";

export const dayInZone = (ms: number, zone: string) => wallClock(zone, ms).toISOString().slice(0, 10);
export const timeInZone = (ms: number, zone: string) => wallClock(zone, ms).toISOString().slice(11, 19);

/** Convert an ISO wall-clock string (`YYYY-MM-DDTHH:MM:SS`, no trailing Z) in `zone` into UTC ms,
    using a second offset lookup so DST spring-forward and fall-back transitions resolve accurately. */
export function wallClockToUtcMs(wall: string, zone: string): number {
  const ms = Date.parse(`${wall}Z`);
  if (!Number.isFinite(ms)) return Number.NaN;
  const guess = ms - zoneOffset(zone, ms);
  return ms - zoneOffset(zone, guess);
}

/** Parse Go-to date + optional HH:MM or HH:MM:SS time in `zone` into UTC ms without double-appending `:00`. */
export function parseGoToDateTime(date: string, time: string, zone: string): number {
  const raw = time.trim() || "12:00:00";
  const normalized = /^\d{2}:\d{2}$/.test(raw) ? `${raw}:00` : raw;
  return wallClockToUtcMs(`${date}T${normalized}`, zone);
}

export function GoToDialog({ panelId, chartId }: { panelId: string; chartId: string }) {
  const zone = useStore(state => shownZone(state.charts[chartId]));
  const cutoff = useStore(state => effectiveCutoff(state.charts[chartId]));
  const defaultDay = dayInZone(cutoff ?? Date.now(), zone);
  const maxDay = cutoff !== null ? dayInZone(cutoff, zone) : undefined;
  const [tab, setTab] = useState<"date" | "range">("date");
  const [date, setDate] = useState(defaultDay), [time, setTime] = useState("");
  const [from, setFrom] = useState(defaultDay), [to, setTo] = useState(defaultDay);
  // The dates are read on the chart's clock.
  const at = (wall: string) => wallClockToUtcMs(wall, zone);
  const close = () => openOverlay(panelId, null);
  const go = () => {
    const liveCutoff = effectiveCutoff(chartEntry(chartId));
    if (tab === "date") {
      const target = parseGoToDateTime(date, time, zone);
      if (!Number.isFinite(target)) return;
      focusChart(chartId, { at: liveCutoff !== null ? Math.min(target, liveCutoff) : target });
    } else {
      const start = at(`${from}T00:00:00`);
      const rawEnd = at(`${to}T23:59:59`);
      const end = liveCutoff !== null ? Math.min(rawEnd, liveCutoff) : rawEnd;
      focusChart(chartId, { from: Math.min(start, end), to: end });
    }
    close();
  };
  const valid = tab === "date" ? Boolean(date) : Boolean(from && to && from <= to);
  return <TxDialog open onOpenChange={open => { if (!open) close(); }} title={t("Go to")}
    footer={<><TxButton size="sm" onClick={close}>{t("Cancel")}</TxButton><TxButton size="sm" variant="primary" disabled={!valid} onClick={go}>{t("Go to")}</TxButton></>}>
    <TxTabs value={tab} onChange={setTab} label={t("Go to")} options={[{ value: "date", label: t("Date") }, { value: "range", label: t("Custom range") }]} />
    <div className="chart-form">
      {tab === "date" ? <>
        <TxField label={t("Date")} layout="inline"><TxInput type="date" max={maxDay} value={date} onChange={event => setDate(event.target.value)} /></TxField>
        <TxField label={t("Time")} layout="inline"><TxInput type="time" step={1} value={time} onChange={event => setTime(event.target.value)} /></TxField>
      </> : <>
        <TxField label={t("Start")} layout="inline"><TxInput type="date" max={maxDay} value={from} onChange={event => setFrom(event.target.value)} /></TxField>
        <TxField label={t("End")} layout="inline"><TxInput type="date" max={maxDay} value={to} onChange={event => setTo(event.target.value)} /></TxField>
      </>}
    </div>
  </TxDialog>;
}
