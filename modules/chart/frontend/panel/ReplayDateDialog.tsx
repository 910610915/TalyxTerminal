import { t } from "../i18n";
/* Replay from date: jump bar replay directly to a date/time in the chart's displayed timezone. */
import { useEffect, useId, useRef, useState } from "react";
import { TxButton, TxDialog, TxField, TxInput, useTxToast, type ModuleContext } from "@talyx/sdk";
import { chartBarZone, openOverlay, setUi, store, useStore } from "../store";
import { isDailyOrLonger } from "../chart/timeframes";
import { startChartReplay } from "../chart/Replay";
import { dayInZone, parseGoToDateTime, timeInZone } from "./GoToDialog";

export type ReplayDateResolution =
  | { ok: true; at: number }
  | { ok: false; error: string };

/** Parse a Replay-from-date input in `zone` into UTC ms and reject future timestamps clearly. */
export function resolveReplayDateTarget(
  date: string,
  time: string,
  zone: string,
  nowMs = Date.now(),
): ReplayDateResolution {
  if (!date) return { ok: false, error: t("Choose a valid date") };
  const today = dayInZone(nowMs, zone);
  const effectiveTime = time.trim() ? time : (date === today ? timeInZone(nowMs, zone) : "");
  const target = parseGoToDateTime(date, effectiveTime, zone);
  if (!Number.isFinite(target)) {
    return { ok: false, error: t("Choose a valid date and time") };
  }
  if (target > nowMs) {
    return { ok: false, error: t("Choose a date and time in the past") };
  }
  return { ok: true, at: target };
}

export function ReplayDateDialog({ ctx, panelId, chartId }: { ctx: ModuleContext; panelId: string; chartId: string }) {
  const toast = useTxToast();
  const formId = useId();
  const entry = useStore(state => state.charts[chartId]);
  const zone = useStore(state => chartBarZone(state.charts[chartId]));
  const timeframe = entry?.chart?.document.series.timeframe ?? "1m";
  const now = Date.now();
  const todayInZone = dayInZone(now, zone);
  const initialTimestamp = (() => {
    if (entry?.replay?.active && entry.replay.at !== null) return Math.min(entry.replay.at, now);
    const times = entry?.feed.bars.time;
    if (times && times.length > 0) return Math.min(times[times.length - 1], now);
    return now;
  })();

  const [date, setDate] = useState(() => dayInZone(initialTimestamp, zone));
  const [time, setTime] = useState(() => (isDailyOrLonger(timeframe) ? "" : timeInZone(initialTimestamp, zone)));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const mountedRef = useRef(true);

  useEffect(() => () => { mountedRef.current = false; }, []);

  const close = () => openOverlay(panelId, null);

  const submit = async () => {
    if (busy) return;
    const resolved = resolveReplayDateTarget(date, time, zone);
    if (!resolved.ok) {
      setError(resolved.error);
      return;
    }
    setError(null);
    setBusy(true);
    let backendError: string | null = null;
    const ok = await startChartReplay(ctx, chartId, resolved.at, {
      onWarning: detail => {
        toast({ id: "chart-replay-sync-warning", title: t("Replay"), detail, tone: "info" });
      },
      onError: text => {
        backendError = text;
      },
    });
    if (ok && store.getState().ui[panelId]?.replayPick === chartId) {
      setUi(panelId, { replayPick: null });
    }
    if (!mountedRef.current) return;
    setBusy(false);
    if (ok) {
      close();
    } else {
      setError(backendError ?? t("That didn't go through"));
    }
  };

  return <TxDialog open onOpenChange={open => { if (!open && !busy) close(); }} title={t("Replay from date")}
    footer={<>
      <TxButton size="sm" disabled={busy} onClick={close}>{t("Cancel")}</TxButton>
      <TxButton size="sm" type="submit" form={formId} variant="primary" loading={busy} disabled={!date}>{t("Start replay")}</TxButton>
    </>}>
    <form id={formId} className="chart-form" noValidate onSubmit={event => { event.preventDefault(); void submit(); }}>
      <TxField label={t("Date")} layout="inline">
        <TxInput type="date" max={todayInZone} value={date} onChange={event => { setDate(event.target.value); setError(null); }} />
      </TxField>
      <TxField label={t("Time")} layout="inline">
        <TxInput type="time" step={1} value={time} onChange={event => { setTime(event.target.value); setError(null); }} />
      </TxField>
      {error && <div className="chart-alert-error" role="alert">{error}</div>}
    </form>
  </TxDialog>;
}
