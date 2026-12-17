import { usePanelBack } from "@talyx/sdk";
import { t } from "../i18n";
/* The alerts panel (TradingView): Alerts lists every alert of the workspace with its state, last modified time,
   health status, outdated update action, row hover + right-click actions, and header batch actions; Log lists what fired. */
import { useEffect, useRef, useState } from "react";
import { intlLocale, TxButton, TxContextMenu, TxDialog, TxEmpty, TxIconButton, TxMenu, TxTabs, TxTag, type ModuleContext, type TxMenuItem } from "@talyx/sdk";
import { post } from "../api";
import { message, openOverlay, store, useStore } from "../store";
import type { Alert, Fired } from "../wire";
import { timeframeLabel } from "../chart/timeframes";
import { alertHasDrawingOperand, cloneAlertSpec } from "../panel/AlertDialog";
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

export interface AlertPrimaryAction {
  kind: "pause" | "resume" | "retry" | "restart" | "edit-expired";
  icon: "pause" | "play" | "refresh";
  label: string;
}

/** Resolve the best open chartId for editing or cloning an alert (original chart -> matching open chart -> active chart -> ""). */
export function resolveAlertChartId(
  alert: Pick<Alert, "target">,
  charts: Record<string, { chart: { document: { instrument: { instrumentId: string } } } | null }>,
  activeChartId?: string,
): string {
  if (alert.target.kind === "series") {
    if (alert.target.chartId && charts[alert.target.chartId]?.chart) {
      return alert.target.chartId;
    }
    const targetInst = alert.target.instrument.instrumentId;
    if (activeChartId && charts[activeChartId]?.chart?.document.instrument.instrumentId === targetInst) {
      return activeChartId;
    }
    const matching = Object.keys(charts).find(
      id => charts[id]?.chart?.document.instrument.instrumentId === targetInst,
    );
    if (matching) return matching;
  }
  return activeChartId && charts[activeChartId] ? activeChartId : "";
}

/** Primary toggle action for an alert across hover controls and right-click context menu. */
export function alertPrimaryAction(
  alert: Pick<Alert, "state" | "reason" | "expiresAt">,
  nowMs = Date.now(),
): AlertPrimaryAction {
  if (alert.state === "active") return { kind: "pause", icon: "pause", label: t("Pause") };
  if (alert.state === "expired" || (alert.expiresAt != null && alert.expiresAt <= nowMs)) {
    return { kind: "edit-expired", icon: "play", label: t("Restart") };
  }
  if (alert.state === "paused" && alert.reason) return { kind: "retry", icon: "refresh", label: t("Retry") };
  if (alert.state === "paused") return { kind: "resume", icon: "play", label: t("Resume") };
  return { kind: "restart", icon: "play", label: t("Restart") };
}

/** Localized notice banner for skipped expired or failed alerts after "Restart all inactive", or null on clean success. */
export function formatRestartInactiveNotice(result: {
  restarted: number;
  skippedExpired: number;
  failed: number;
}): string | null {
  const { skippedExpired, failed } = result;
  if (skippedExpired === 0 && failed === 0) return null;
  if (skippedExpired > 0 && failed > 0) {
    return t("Skipped {expired} expired alert(s); {failed} could not be restarted.", {
      expired: skippedExpired,
      failed,
    });
  }
  if (skippedExpired > 0) {
    return skippedExpired === 1
      ? t("Skipped 1 expired alert — edit its expiration date to restart.")
      : t("Skipped {count} expired alerts — edit expiration dates to restart.", { count: skippedExpired });
  }
  return failed === 1
    ? t("1 alert could not be restarted.")
    : t("{count} alerts could not be restarted.", { count: failed });
}

/** Batch alert actions shared between the Alerts tab header menu and each alert row's context menu. */
export function buildBatchAlertMenuItems(options: {
  hasActive: boolean;
  hasInactive: boolean;
  busy: boolean;
  separatedFirst?: boolean;
  onRestartInactive: () => void;
  onPauseAll: () => void;
  onRemoveInactive: () => void;
}): TxMenuItem[] {
  return [
    {
      id: "restart-all",
      label: t("Restart all inactive"),
      icon: "play",
      separated: options.separatedFirst,
      disabled: !options.hasInactive || options.busy,
      onSelect: options.onRestartInactive,
    },
    {
      id: "pause-all",
      label: t("Pause all"),
      icon: "pause",
      disabled: !options.hasActive || options.busy,
      onSelect: options.onPauseAll,
    },
    {
      id: "remove-inactive",
      label: t("Remove all inactive alerts"),
      icon: "trash",
      tone: "danger",
      disabled: !options.hasInactive || options.busy,
      onSelect: options.onRemoveInactive,
    },
  ];
}

/** Full right-click context menu items for one alert row (per-alert actions + separated batch actions). */
export function buildAlertContextMenuItems(
  alert: Pick<Alert, "state" | "reason" | "expiresAt">,
  options: {
    nowMs?: number;
    hasActive: boolean;
    hasInactive: boolean;
    busy: boolean;
    onPrimary: () => void;
    onEdit: () => void;
    onClone: () => void;
    onDelete: () => void;
    onRestartInactive: () => void;
    onPauseAll: () => void;
    onRemoveInactive: () => void;
  },
): TxMenuItem[] {
  const primary = alertPrimaryAction(alert, options.nowMs);
  return [
    { id: "primary", label: primary.label, icon: primary.icon, onSelect: options.onPrimary },
    { id: "edit", label: t("Edit…"), icon: "edit", onSelect: options.onEdit },
    { id: "clone", label: t("Clone"), icon: "copy", onSelect: options.onClone },
    { id: "delete", label: t("Delete"), icon: "trash", tone: "danger", onSelect: options.onDelete },
    ...buildBatchAlertMenuItems({
      hasActive: options.hasActive,
      hasInactive: options.hasInactive,
      busy: options.busy,
      separatedFirst: true,
      onRestartInactive: options.onRestartInactive,
      onPauseAll: options.onPauseAll,
      onRemoveInactive: options.onRemoveInactive,
    }),
  ];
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
  const alerts = useStore(state => state.alerts);
  const [tab, setTab] = useState<"alerts" | "log">("alerts");
  const [logCount, setLogCount] = useState(0);
  const [confirmClear, setConfirmClear] = useState(false);
  const [clearing, setClearing] = useState(false);
  const [clearError, setClearError] = useState<string | null>(null);
  const [alertError, setAlertError] = useState<string | null>(null);
  const [alertNotice, setAlertNotice] = useState<string | null>(null);
  const [batchBusy, setBatchBusy] = useState(false);
  const [confirmRemoveInactive, setConfirmRemoveInactive] = useState(false);
  const [removingInactive, setRemovingInactive] = useState(false);
  const [removingCount, setRemovingCount] = useState<number | null>(null);
  const [removeInactiveError, setRemoveInactiveError] = useState<string | null>(null);
  const batchInFlightRef = useRef(false);
  useEffect(() => {
    void post(ctx, "/alerts/check-health", {}).catch(() => undefined);
  }, [ctx]);
  const alertValues = Object.values(alerts);
  const hasActive = alertValues.some(item => item.state === "active");
  const inactiveCount = alertValues.filter(item => item.state !== "active").length;
  const hasInactive = inactiveCount > 0;
  useEffect(() => {
    if (confirmRemoveInactive && !removingInactive && inactiveCount === 0 && !removeInactiveError) {
      setConfirmRemoveInactive(false);
    }
  }, [confirmRemoveInactive, removingInactive, inactiveCount, removeInactiveError]);

  const restartAllInactive = () => {
    if (batchInFlightRef.current) return;
    batchInFlightRef.current = true;
    setAlertError(null);
    setAlertNotice(null);
    setBatchBusy(true);
    void post(ctx, "/alerts/restart-inactive", {})
      .then(result => {
        setAlertNotice(formatRestartInactiveNotice(result));
      })
      .catch(failed => { setAlertError(message(failed)); })
      .finally(() => {
        batchInFlightRef.current = false;
        setBatchBusy(false);
      });
  };

  const pauseAll = () => {
    if (batchInFlightRef.current) return;
    batchInFlightRef.current = true;
    setAlertError(null);
    setAlertNotice(null);
    setBatchBusy(true);
    void post(ctx, "/alerts/pause-all", {})
      .catch(failed => { setAlertError(message(failed)); })
      .finally(() => {
        batchInFlightRef.current = false;
        setBatchBusy(false);
      });
  };

  const openRemoveInactiveConfirm = () => {
    setRemoveInactiveError(null);
    setRemovingCount(null);
    setConfirmRemoveInactive(true);
  };

  const removeAllInactive = () => {
    if (batchInFlightRef.current || inactiveCount === 0) return;
    batchInFlightRef.current = true;
    setRemovingCount(inactiveCount);
    setRemovingInactive(true);
    setRemoveInactiveError(null);
    setAlertError(null);
    setAlertNotice(null);
    void post(ctx, "/alerts/delete-inactive", {})
      .then(() => { setConfirmRemoveInactive(false); })
      .catch(failed => { setRemoveInactiveError(message(failed)); })
      .finally(() => {
        batchInFlightRef.current = false;
        setRemovingInactive(false);
        setRemovingCount(null);
      });
  };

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

  const headerBatchItems = buildBatchAlertMenuItems({
    hasActive,
    hasInactive,
    busy: batchBusy || removingInactive,
    onRestartInactive: restartAllInactive,
    onPauseAll: pauseAll,
    onRemoveInactive: openRemoveInactiveConfirm,
  });

  return <div className="chart-rail-panel">
    <div className="chart-rail-head">
      <TxTabs value={tab} onChange={next => { setTab(next); setAlertNotice(null); }} label={t("Alerts")} options={[{ value: "alerts", label: t("Alerts") }, { value: "log", label: t.c("alerts", "Log") }]} />
      {tab === "alerts" && (
        <span className="chart-rail-head-end">
          <TxMenu label={t("Alert actions")} align="end" items={headerBatchItems}
            trigger={<TxIconButton size="sm" icon="more" label={t("More alert actions")} />} />
        </span>
      )}
      {tab === "log" && logCount > 0 && (
        <span className="chart-rail-head-end">
          <TxButton variant="quiet" size="sm" onClick={() => { setClearError(null); setConfirmClear(true); }}>{t("Clear")}</TxButton>
        </span>
      )}
    </div>
    {tab === "alerts"
      ? <AlertList
          ctx={ctx}
          panelId={panelId}
          error={alertError}
          notice={alertNotice}
          onError={setAlertError}
          onNotice={setAlertNotice}
          hasActive={hasActive}
          hasInactive={hasInactive}
          batchBusy={batchBusy || removingInactive}
          onRestartInactive={restartAllInactive}
          onPauseAll={pauseAll}
          onRemoveInactive={openRemoveInactiveConfirm}
        />
      : <AlertLog ctx={ctx} onCountChange={setLogCount} />}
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
    {confirmRemoveInactive && (() => {
      const shownCount = removingInactive && removingCount !== null ? removingCount : inactiveCount;
      return (
        <TxDialog open onOpenChange={open => { if (!open && !removingInactive) setConfirmRemoveInactive(false); }} title={t("Remove inactive alerts")}
          footer={<>
            <span className="chart-alert-error chart-alert-footer-error" role={removeInactiveError ? "alert" : undefined}>{removeInactiveError}</span>
            <TxButton size="sm" disabled={removingInactive} onClick={() => setConfirmRemoveInactive(false)}>{t("Cancel")}</TxButton>
            <TxButton size="sm" variant="primary" disabled={shownCount === 0} loading={removingInactive} onClick={removeAllInactive}>{t("Remove")}</TxButton>
          </>}>
          <p className="chart-muted">
            {shownCount === 1
              ? t("Remove 1 inactive alert? Active alerts will not be affected.")
              : t("Remove {count} inactive alerts? Active alerts will not be affected.", { count: shownCount })}
          </p>
        </TxDialog>
      );
    })()}
  </div>;
}

function AlertList({
  ctx,
  panelId,
  error,
  notice,
  onError,
  onNotice,
  hasActive,
  hasInactive,
  batchBusy,
  onRestartInactive,
  onPauseAll,
  onRemoveInactive,
}: {
  ctx: ModuleContext;
  panelId: string;
  error: string | null;
  notice: string | null;
  onError: (value: string | null) => void;
  onNotice: (value: string | null) => void;
  hasActive: boolean;
  hasInactive: boolean;
  batchBusy: boolean;
  onRestartInactive: () => void;
  onPauseAll: () => void;
  onRemoveInactive: () => void;
}) {
  const alerts = useStore(state => state.alerts);
  const watchlists = useStore(state => state.watchlists);
  const active = useStore(state => state.layouts[panelId]?.active);
  const [updatingId, setUpdatingId] = useState<string | null>(null);
  const [contextMenu, setContextMenu] = useState<{ alertId: string; x: number; y: number } | null>(null);
  useEffect(() => {
    if (contextMenu && !alerts[contextMenu.alertId]) setContextMenu(null);
  }, [contextMenu, alerts]);
  const list = Object.values(alerts).sort((a, b) => (b.updatedAt ?? b.createdAt) - (a.updatedAt ?? a.createdAt));
  const fail = (failed: unknown) => onError(message(failed));
  const editChartIdFor = (alert: Alert) => resolveAlertChartId(alert, store.getState().charts, active);
  const openEdit = (alert: Alert, initialError?: string) => {
    openOverlay(panelId, {
      kind: "alert",
      chartId: editChartIdFor(alert),
      alertId: alert.id,
      ...(initialError ? { initialError } : {}),
    });
  };
  const runPrimaryAction = (alert: Alert) => {
    onError(null);
    onNotice(null);
    const primary = alertPrimaryAction(alert);
    if (primary.kind === "edit-expired") {
      openEdit(alert, t("This alert has expired; edit its expiration date to restart it"));
      return;
    }
    const nextState = primary.kind === "pause" ? "paused" : "active";
    void post(ctx, "/alerts/state", { alertId: alert.id, revision: alert.revision, state: nextState }).catch(fail);
  };
  const runClone = (alert: Alert) => {
    onError(null);
    onNotice(null);
    const chartId = editChartIdFor(alert);
    if (alert.reason?.code === "drawing_deleted") {
      openOverlay(panelId, {
        kind: "alert",
        chartId,
        cloneFromAlertId: alert.id,
        initialError: t("The drawing was deleted; edit the alert to pick another"),
      });
      return;
    }
    void post(ctx, "/alerts/create", { spec: cloneAlertSpec(alert) }).catch(failed => {
      const code = (failed as { code?: unknown })?.code;
      if (alertHasDrawingOperand(alert) && code === "not_found") {
        openOverlay(panelId, {
          kind: "alert",
          chartId,
          cloneFromAlertId: alert.id,
          initialError: message(failed),
        });
        return;
      }
      fail(failed);
    });
  };
  const runDelete = (alert: Alert) => {
    onError(null);
    onNotice(null);
    void post(ctx, "/alerts/delete", { alertId: alert.id }).catch(fail);
  };
  const updateToLatest = (alert: Alert) => {
    onError(null);
    onNotice(null);
    setUpdatingId(alert.id);
    void post(ctx, "/alerts/update-latest", { alertId: alert.id, revision: alert.revision })
      .catch(fail)
      .finally(() => setUpdatingId(cur => cur === alert.id ? null : cur));
  };
  const menuAlert = contextMenu ? alerts[contextMenu.alertId] : undefined;
  const menuItems = menuAlert
    ? buildAlertContextMenuItems(menuAlert, {
        hasActive,
        hasInactive,
        busy: batchBusy,
        onPrimary: () => runPrimaryAction(menuAlert),
        onEdit: () => openEdit(menuAlert),
        onClone: () => runClone(menuAlert),
        onDelete: () => runDelete(menuAlert),
        onRestartInactive,
        onPauseAll,
        onRemoveInactive,
      })
    : [];
  if (!list.length) {
    return <>
      {error && <p className="chart-alert-error chart-rail-note" role="alert" title={error}>{error}</p>}
      {notice && <p className="chart-muted chart-rail-note" role="status" title={notice}>{notice}</p>}
      <TxEmpty title={t("No alerts")} />
    </>;
  }
  return <>
    {error && <p className="chart-alert-error chart-rail-note" role="alert" title={error}>{error}</p>}
    {notice && <p className="chart-muted chart-rail-note" role="status" title={notice}>{notice}</p>}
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
        const primary = alertPrimaryAction(alert);
        return <div key={alert.id} className="chart-alert-item" role="listitem"
          onContextMenu={event => { event.preventDefault(); setContextMenu({ alertId: alert.id, x: event.clientX, y: event.clientY }); }}>
          <div className="chart-alert-head">
            <span className="chart-alert-title" title={target}>{target}</span>
            <span className="chart-alert-tags">
              <TxTag tone={running ? (alert.source ? "watch" : undefined) : alert.state === "triggered" ? "watch" : "muted"}>{alertStateLabel(alert.state)}</TxTag>
            </span>
            <span className="chart-alert-actions">
              <TxIconButton size="sm" icon={primary.icon} label={primary.label} onClick={() => runPrimaryAction(alert)} />
              <TxIconButton size="sm" icon="edit" label={t("Edit")} onClick={() => openEdit(alert)} />
              <TxIconButton size="sm" icon="trash" label={t("Delete")} onClick={() => runDelete(alert)} />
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
    <TxContextMenu
      open={Boolean(contextMenu && menuAlert)}
      onOpenChange={open => { if (!open) setContextMenu(null); }}
      point={contextMenu ? { x: contextMenu.x, y: contextMenu.y } : { x: 0, y: 0 }}
      label={t("Alert actions")}
      items={menuItems}
    />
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
