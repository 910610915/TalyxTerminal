import { usePanelBack } from "@talyx/sdk";
import { t } from "../i18n";
/* The alerts panel (TradingView): Alerts lists every alert of the workspace with its state, last modified time,
   health status, outdated update action, and on hover pause/resume, edit and delete; Log lists what fired. */
import { useEffect, useRef, useState } from "react";
import { intlLocale, TxButton, TxDialog, TxEmpty, TxIconButton, TxTabs, TxTag, type ModuleContext } from "@talyx/sdk";
import { post } from "../api";
import { message, openOverlay, useStore } from "../store";
import type { Alert, Fired } from "../wire";
import { timeframeLabel } from "../chart/timeframes";
import { watchlistDisplayName } from "./watchlists";

function alertStateLabel(state: Alert["state"]): string {
  switch (state) {
    case "active": return t("Active");
    case "paused": return t("Paused");
    case "triggered": return t("Triggered");
    case "expired": return t("Expired");
  }
}

function formatAlertTime(ms: number): string {
  return new Date(ms).toLocaleString(intlLocale(), { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

const DELIVERY_ORDER = ["toast", "sound", "mobile"] as const;

function failedChannelLabel(channel: string): string {
  switch (channel) {
    case "toast": return t("Popup failed");
    case "sound": return t("Sound failed");
    case "mobile": return t("Channel push failed");
    default: return t("{channel} failed", { channel });
  }
}

/** Compact summary of failed notification channels on a fired alert log entry, or null when every channel succeeded. */
export function failedDeliverySummary(delivered?: Record<string, "sent" | "failed"> | null): string | null {
  if (!delivered) return null;
  const failed = Object.entries(delivered)
    .filter(([, status]) => status === "failed")
    .map(([channel]) => channel);
  if (!failed.length) return null;
  failed.sort((a, b) => {
    const ia = DELIVERY_ORDER.indexOf(a as (typeof DELIVERY_ORDER)[number]);
    const ib = DELIVERY_ORDER.indexOf(b as (typeof DELIVERY_ORDER)[number]);
    return (ia === -1 ? DELIVERY_ORDER.length : ia) - (ib === -1 ? DELIVERY_ORDER.length : ib) || a.localeCompare(b);
  });
  return failed.map(failedChannelLabel).join(" · ");
}

export function AlertsPanel({ ctx, panelId }: { ctx: ModuleContext; panelId: string }) {
  const [tab, setTab] = useState<"alerts" | "log">("alerts");
  const [logCount, setLogCount] = useState(0);
  const [confirmClear, setConfirmClear] = useState(false);
  const [clearing, setClearing] = useState(false);
  const [clearError, setClearError] = useState<string | null>(null);
  useEffect(() => {
    void post(ctx, "/alerts/check-health", {}).catch(() => undefined);
  }, [ctx]);
  const clearAll = () => {
    setClearing(true);
    setClearError(null);
    void post(ctx, "/alerts/log/clear", {})
      .then(() => { setConfirmClear(false); })
      .catch(failed => { setClearError(message(failed)); })
      .finally(() => { setClearing(false); });
  };
  const back = () => {
    if (tab !== "log") return false;
    setTab("alerts");
    return true;
  };
  usePanelBack(ctx, back, "detail");
  return <div className="chart-rail-panel">
    <div className="chart-rail-head">
      <TxTabs value={tab} onChange={setTab} label={t("Alerts")} options={[{ value: "alerts", label: t("Alerts") }, { value: "log", label: t.c("alerts", "Log") }]} />
      {tab === "log" && logCount > 0 && (
        <span className="chart-rail-head-end">
          <TxButton variant="quiet" size="sm" onClick={() => { setClearError(null); setConfirmClear(true); }}>{t("Clear")}</TxButton>
        </span>
      )}
    </div>
    {tab === "alerts" ? <AlertList ctx={ctx} panelId={panelId} /> : <AlertLog ctx={ctx} onCountChange={setLogCount} />}
    {confirmClear && (
      <TxDialog open onOpenChange={open => { if (!open && !clearing) setConfirmClear(false); }} title={t("Clear alert log")}
        footer={<>
          <span className="chart-alert-error chart-alert-footer-error" role={clearError ? "alert" : undefined}>{clearError}</span>
          <TxButton size="sm" disabled={clearing} onClick={() => setConfirmClear(false)}>{t("Cancel")}</TxButton>
          <TxButton size="sm" variant="primary" loading={clearing} onClick={clearAll}>{t("Clear")}</TxButton>
        </>}>
        <p className="chart-muted">{t("Remove all entries from the alert log? Active alerts will not be affected.")}</p>
      </TxDialog>
    )}
  </div>;
}

function AlertList({ ctx, panelId }: { ctx: ModuleContext; panelId: string }) {
  const alerts = useStore(state => state.alerts);
  const watchlists = useStore(state => state.watchlists);
  const active = useStore(state => state.layouts[panelId]?.active);
  const [error, setError] = useState<string | null>(null);
  const [updatingId, setUpdatingId] = useState<string | null>(null);
  const list = Object.values(alerts).sort((a, b) => (b.updatedAt ?? b.createdAt) - (a.updatedAt ?? a.createdAt));
  const fail = (failed: unknown) => setError(message(failed));
  const updateToLatest = (alert: Alert) => {
    setError(null);
    setUpdatingId(alert.id);
    void post(ctx, "/alerts/update-latest", { alertId: alert.id, revision: alert.revision })
      .catch(fail)
      .finally(() => setUpdatingId(cur => cur === alert.id ? null : cur));
  };
  if (!list.length) return <TxEmpty title={t("No alerts")} />;
  return <>
    {error && <p className="chart-alert-error chart-rail-note" role="alert" title={error}>{error}</p>}
    <div className="chart-rail-list" role="list">
      {list.map(alert => {
        const target = alert.target.kind === "series"
          ? `${alert.target.instrument.displaySymbol}, ${timeframeLabel(alert.target.series.timeframe!)}`
          : `${watchlists[alert.target.watchlistId] ? watchlistDisplayName(watchlists[alert.target.watchlistId].name) : t("Watchlist")}, ${timeframeLabel(alert.target.timeframe)}`;
        const running = alert.state === "active";
        // A source or indicator error pauses the alert with its reason; Retry starts it again.
        const failed = alert.state === "paused" && alert.reason;
        const reasonText = failed
          ? (alert.reason!.line != null ? t("Line {line}: {message}", { line: alert.reason!.line, message: alert.reason!.message }) : alert.reason!.message)
          : null;
        const sourceText = running && alert.source ? alert.source.message : null;
        const modifiedAt = alert.updatedAt ?? alert.createdAt;
        const editChartId = (alert.target.kind === "series" && alert.target.chartId) ? alert.target.chartId : active!;
        return <div key={alert.id} className="chart-alert-item" role="listitem">
          <div className="chart-alert-head">
            <span className="chart-alert-title" title={target}>{target}</span>
            <span className="chart-alert-tags">
              <TxTag tone={running ? (alert.source ? "watch" : undefined) : alert.state === "triggered" ? "watch" : "muted"}>{alertStateLabel(alert.state)}</TxTag>
            </span>
            <span className="chart-alert-actions">
              {(alert.state === "active" || alert.state === "paused") && <TxIconButton size="sm" icon={running ? "pause" : failed ? "refresh" : "play"} label={running ? t("Pause") : failed ? t("Retry") : t("Resume")}
                onClick={() => { setError(null); post(ctx, "/alerts/state", { alertId: alert.id, revision: alert.revision, state: running ? "paused" : "active" }).catch(fail); }} />}
              <TxIconButton size="sm" icon="edit" label={t("Edit")} onClick={() => openOverlay(panelId, { kind: "alert", chartId: editChartId, alertId: alert.id })} />
              <TxIconButton size="sm" icon="trash" label={t("Delete")} onClick={() => { setError(null); post(ctx, "/alerts/delete", { alertId: alert.id }).catch(fail); }} />
            </span>
          </div>
          <div className="chart-alert-sub">
            <span className="chart-muted chart-alert-msg" title={alert.name || alert.message}>{alert.name || alert.message}</span>
            <time className="chart-muted chart-alert-meta" title={t("Updated {time}", { time: formatAlertTime(modifiedAt) })} dateTime={new Date(modifiedAt).toISOString()}>{formatAlertTime(modifiedAt)}</time>
          </div>
          {sourceText && <span className="chart-muted chart-alert-source" title={sourceText}>{sourceText}</span>}
          {reasonText && <span className="chart-alert-error chart-alert-reason" title={reasonText}>{reasonText}</span>}
          {alert.outdated && <div className="chart-alert-outdated-row">
            <span className="chart-alert-outdated-label" title={t("Uses an older version")}>{t("Uses an older version")}</span>
            <TxButton size="sm" variant="quiet" loading={updatingId === alert.id} onClick={() => updateToLatest(alert)}>
              {t("Update to latest")}
            </TxButton>
          </div>}
        </div>;
      })}
    </div>
  </>;
}

/** Format a fired alert log entry with symbol + timeframe header, alert name, and optional custom message detail. */
export function formatAlertLogEntry(
  event: Fired,
  alerts: Record<string, Alert>,
): { title: string; primary: string; detail: string | null } {
  const fallback = alerts[event.alertId];
  const fallbackTf = fallback
    ? (fallback.target.kind === "series" ? fallback.target.series.timeframe : fallback.target.timeframe)
    : null;
  const tf = event.timeframe ?? fallbackTf ?? null;
  const title = tf ? `${event.symbol}, ${timeframeLabel(tf)}` : event.symbol;
  const rawName = event.alertName !== undefined ? event.alertName : (fallback?.name ?? null);
  const name = rawName?.trim() || null;
  const msg = event.message.trim();
  if (name) {
    return { title, primary: name, detail: msg && msg !== name ? msg : null };
  }
  return { title, primary: msg || event.symbol, detail: null };
}

/** The log the backend keeps, then what fires while the panel is open (the workspace stream). */
function AlertLog({ ctx, onCountChange }: { ctx: ModuleContext; onCountChange(count: number): void }) {
  const alerts = useStore(state => state.alerts);
  const live = useStore(state => state.fired);
  const clearedAll = useStore(state => state.firedClearedAll);
  const clearedIds = useStore(state => state.clearedFiringIds);
  const [earlier, setEarlier] = useState<Fired[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const requestGenRef = useRef(0);
  const prevClearedAllRef = useRef(clearedAll);
  useEffect(() => {
    let cancelled = false;
    const gen = ++requestGenRef.current;
    setEarlier(null);
    setError(null);
    post(ctx, "/alerts/log", { limit: 200 }).then(
      page => {
        if (cancelled || gen !== requestGenRef.current) return;
        setEarlier(page.events);
      },
      failed => {
        if (cancelled || gen !== requestGenRef.current) return;
        setError(message(failed));
      },
    );
    return () => { cancelled = true; };
  }, [ctx]);
  useEffect(() => {
    if (clearedAll === prevClearedAllRef.current) return;
    prevClearedAllRef.current = clearedAll;
    requestGenRef.current += 1;
    setEarlier([]);
    setError(null);
  }, [clearedAll]);
  const seen = new Set(live.map(event => event.id));
  const events = [...live, ...(earlier ?? []).filter(event => !seen.has(event.id) && !clearedIds[event.id])].sort((a, b) => b.at - a.at);
  useEffect(() => {
    onCountChange(events.length);
  }, [events.length, onCountChange]);
  const removeOne = (id: string) => {
    setError(null);
    void post(ctx, "/alerts/log/clear", { id }).then(() => {
      setEarlier(prev => prev ? prev.filter(item => item.id !== id) : prev);
    }, failed => setError(message(failed)));
  };
  if (error) return <p className="chart-alert-error chart-rail-note" role="alert">{error}</p>;
  if (!earlier) return <p className="chart-muted chart-rail-note">{t("Loading…")}</p>;
  if (!events.length) return <TxEmpty title={t("Nothing fired yet")} />;
  return <div className="chart-rail-list" role="list">
    {events.map(event => {
      const failedText = failedDeliverySummary(event.delivered);
      const { title, primary, detail } = formatAlertLogEntry(event, alerts);
      return <div key={event.id} className="chart-alert-log-item" role="listitem">
        <div className="chart-alert-head">
          <span className="chart-alert-title" title={title}>{title}</span>
          <time className="chart-muted chart-alert-time" dateTime={new Date(event.at).toISOString()}>{formatAlertTime(event.at)}</time>
          <span className="chart-alert-log-actions">
            <TxIconButton size="sm" icon="trash" label={t("Remove")} onClick={() => removeOne(event.id)} />
          </span>
        </div>
        <span className="chart-alert-log-name" title={primary}>{primary}</span>
        {detail && <span className="chart-alert-log-detail" title={detail}>{detail}</span>}
        {failedText && <span className="chart-alert-error chart-alert-delivery-fail" title={failedText}>{failedText}</span>}
      </div>;
    })}
  </div>;
}
