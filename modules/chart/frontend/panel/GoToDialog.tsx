import { t } from "../i18n";
/* Go to (TradingView): a date, or a custom range, brought into view on the chart (older bars are fetched first). */
import { useState } from "react";
import { TxButton, TxDialog, TxField, TxInput, TxTabs } from "@talyx/sdk";
import { chartEntry, effectiveCutoff, focusChart, openOverlay, shownZone, useStore } from "../store";
import { wallClock, zoneOffset } from "../engine/timeZone";

const dayInZone = (ms: number, zone: string) => wallClock(zone, ms).toISOString().slice(0, 10);

export function GoToDialog({ panelId, chartId }: { panelId: string; chartId: string }) {
  const zone = useStore(state => shownZone(state.charts[chartId]));
  const cutoff = useStore(state => effectiveCutoff(state.charts[chartId]));
  const defaultDay = dayInZone(cutoff ?? Date.now(), zone);
  const maxDay = cutoff !== null ? dayInZone(cutoff, zone) : undefined;
  const [tab, setTab] = useState<"date" | "range">("date");
  const [date, setDate] = useState(defaultDay), [time, setTime] = useState("");
  const [from, setFrom] = useState(defaultDay), [to, setTo] = useState(defaultDay);
  // The dates are read on the chart's clock.
  const at = (wall: string) => { const ms = Date.parse(`${wall}Z`); return ms - zoneOffset(zone, ms); };
  const close = () => openOverlay(panelId, null);
  const go = () => {
    const liveCutoff = effectiveCutoff(chartEntry(chartId));
    if (tab === "date") {
      const target = at(`${date}T${time || "12:00"}:00`);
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
        <TxField label={t("Time")} layout="inline"><TxInput type="time" value={time} onChange={event => setTime(event.target.value)} /></TxField>
      </> : <>
        <TxField label={t("Start")} layout="inline"><TxInput type="date" max={maxDay} value={from} onChange={event => setFrom(event.target.value)} /></TxField>
        <TxField label={t("End")} layout="inline"><TxInput type="date" max={maxDay} value={to} onChange={event => setTo(event.target.value)} /></TxField>
      </>}
    </div>
  </TxDialog>;
}
