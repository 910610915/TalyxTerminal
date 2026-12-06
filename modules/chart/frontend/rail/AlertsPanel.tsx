import { t } from "../i18n";
/* The alerts panel (TradingView): Alerts lists every alert of the workspace with its state, last modified time,
   health status, outdated update action, and on hover pause/resume, edit and delete; Log lists what fired. */
import { useEffect, useState } from "react";
import { intlLocale, TxButton, TxEmpty, TxIconButton, TxTabs, TxTag, type ModuleContext } from "@talyx/sdk";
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

export function AlertsPanel({ ctx, panelId }: { ctx: ModuleContext; panelId: string }) {
  const [tab, setTab] = useState<"alerts" | "log">("alerts");
  useEffect(() => {
    void post(ctx, "/alerts/check-health", {}).catch(() => undefined);
  }, [ctx]);
  return <div className="chart-rail-panel">
    <div className="chart-rail-head"><TxTabs value={tab} onChange={setTab} label={t("Alerts")} options={[{ value: "alerts", label: t("Alerts") }, { value: "log", label: t.c("alerts", "Log") }]} /></div>
    {tab === "alerts" ? <AlertList ctx={ctx} panelId={panelId} /> : <AlertLog ctx={ctx} />}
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

/** The log the backend keeps, then what fires while the panel is open (the workspace stream). */
function AlertLog({ ctx }: { ctx: ModuleContext }) {
  const live = useStore(state => state.fired);
  const [earlier, setEarlier] = useState<Fired[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => { post(ctx, "/alerts/log", { limit: 200 }).then(page => setEarlier(page.events), failed => setError(message(failed))); }, [ctx]);
  if (error) return <p className="chart-alert-error chart-rail-note" role="alert">{error}</p>;
  const seen = new Set(live.map(event => event.id));
  const events = [...live, ...(earlier ?? []).filter(event => !seen.has(event.id))].sort((a, b) => b.at - a.at);
  if (!earlier) return <p className="chart-muted chart-rail-note">{t("Loading…")}</p>;
  if (!events.length) return <TxEmpty title={t("Nothing fired yet")} />;
  return <div className="chart-rail-list" role="list">
    {events.map(event => <div key={event.id} className="chart-alert-log-item" role="listitem">
      <div className="chart-alert-text">
        <span className="chart-alert-title">{event.symbol}</span>
        <span className="chart-muted">{event.message}</span>
      </div>
      <time className="chart-muted chart-alert-time" dateTime={new Date(event.at).toISOString()}>{formatAlertTime(event.at)}</time>
    </div>)}
  </div>;
}
