import {
  TxButton, TxEmpty, TxIcon, TxIconButton, TxMenu, TxSettingsGroup, TxSettingsNote, TxStateWord, TxTable, TxTd, TxTh,
} from "@talyx/sdk";
import { t } from "./i18n";
import {
  auditOutcomeLabel,
  auditOutcomeTone,
  formatAuditDetail,
  formatAuditHover,
  formatAuditTimestamp,
  type SignalAuditEntry,
  type SignalAuditOutcome,
  type SignalChannel,
} from "./externalSignalForms";

const AUDIT_OUTCOMES: readonly SignalAuditOutcome[] = [
  "accepted",
  "duplicate",
  "rejected",
  "connected",
  "disconnected",
  "reconnecting",
  "error",
  "info",
];

export function SignalAuditLogSection({
  open,
  onToggle,
  channels,
  filterChannelId,
  filterOutcome,
  entries,
  cursor,
  loading,
  loadingMore,
  error,
  onFilterChannelChange,
  onFilterOutcomeChange,
  onRefresh,
  onLoadMore,
}: {
  open: boolean;
  onToggle: () => void;
  channels: SignalChannel[] | null;
  filterChannelId: string;
  filterOutcome: string;
  entries: SignalAuditEntry[];
  cursor: string | null;
  loading: boolean;
  loadingMore: boolean;
  error: string | null;
  onFilterChannelChange: (channelId: string) => void;
  onFilterOutcomeChange: (outcome: string) => void;
  onRefresh: () => void;
  onLoadMore: (cursor: string) => void;
}) {
  if (!open) {
    return <section className="tx-settings-group talyx-signal-audit-collapsed">
      <header className="tx-settings-group-head">
        <div className="tx-settings-group-copy">
          <h4 className="tx-settings-group-title">{t("Audit log")}</h4>
        </div>
        <div className="tx-settings-group-action">
          <TxButton size="sm" variant="quiet" onClick={onToggle}>
            {t("Show")}
            <TxIcon name="chevron" />
          </TxButton>
        </div>
      </header>
    </section>;
  }

  const activeChannelName = filterChannelId
    ? ((channels ?? []).find(item => item.channelId === filterChannelId)?.name ?? t("All channels"))
    : t("All channels");
  const activeOutcomeName = filterOutcome
    ? auditOutcomeLabel(filterOutcome as SignalAuditOutcome)
    : t("All outcomes");

  return <TxSettingsGroup
    title={t("Audit log")}
    action={
      <div className="talyx-signal-audit-controls">
        <TxMenu
          label={t("Filter by channel")}
          align="end"
          trigger={
            <TxButton size="sm" variant="quiet" className="talyx-signal-filter-btn">
              <span>{activeChannelName}</span>
              <TxIcon name="chevron-down" />
            </TxButton>
          }
          items={[
            {
              id: "__all__",
              label: t("All channels"),
              checked: filterChannelId === "",
              onSelect: () => onFilterChannelChange(""),
            },
            ...(channels ?? []).map(item => ({
              id: item.channelId,
              label: item.name,
              checked: filterChannelId === item.channelId,
              onSelect: () => onFilterChannelChange(item.channelId),
            })),
          ]}
        />
        <TxMenu
          label={t("Filter by outcome")}
          align="end"
          trigger={
            <TxButton size="sm" variant="quiet" className="talyx-signal-filter-btn">
              <span>{activeOutcomeName}</span>
              <TxIcon name="chevron-down" />
            </TxButton>
          }
          items={[
            {
              id: "__all__",
              label: t("All outcomes"),
              checked: filterOutcome === "",
              onSelect: () => onFilterOutcomeChange(""),
            },
            ...AUDIT_OUTCOMES.map(outcome => ({
              id: outcome,
              label: auditOutcomeLabel(outcome),
              checked: filterOutcome === outcome,
              onSelect: () => onFilterOutcomeChange(outcome),
            })),
          ]}
        />
        <TxIconButton
          size="sm"
          icon="refresh"
          label={t("Refresh")}
          disabled={loading}
          onClick={onRefresh}
        />
        <TxButton size="sm" variant="quiet" onClick={onToggle}>
          {t("Hide")}
        </TxButton>
      </div>
    }
  >
    {error && <TxSettingsNote tone="error">{t("Couldn't read audit log.")} {error}</TxSettingsNote>}
    {!error && loading && entries.length === 0 && <TxSettingsNote>{t("Loading…")}</TxSettingsNote>}
    {!error && !loading && entries.length === 0 && <TxEmpty title={t("No audit log entries")} />}
    {entries.length > 0 && (
      <div className="talyx-signal-audit-wrap">
        <TxTable density="compact" className="talyx-signal-audit-table">
          <thead>
            <tr>
              <TxTh>{t("Time")}</TxTh>
              <TxTh>{t("Channel")}</TxTh>
              <TxTh>{t("Outcome")}</TxTh>
              <TxTh>{t("Detail")}</TxTh>
            </tr>
          </thead>
          <tbody>
            {entries.map(entry => (
              <tr key={entry.id} data-audit-id={entry.id} title={formatAuditHover(entry)}>
                <TxTd className="talyx-signal-mono">{formatAuditTimestamp(entry.timestamp)}</TxTd>
                <TxTd title={entry.channelName ? undefined : (entry.channelId ?? undefined)}>
                  {entry.channelName ?? (entry.channelId ? t("Unknown channel") : "—")}
                </TxTd>
                <TxTd>
                  <TxStateWord tone={auditOutcomeTone(entry.outcome)}>
                    {auditOutcomeLabel(entry.outcome)}
                  </TxStateWord>
                </TxTd>
                <TxTd className="tx-cell-wrap talyx-signal-audit-detail">{formatAuditDetail(entry)}</TxTd>
              </tr>
            ))}
          </tbody>
        </TxTable>
      </div>
    )}
    {cursor && (
      <div className="talyx-signal-audit-foot">
        <TxButton size="sm" variant="quiet" loading={loadingMore} onClick={() => onLoadMore(cursor)}>
          {t("Load more")}
        </TxButton>
      </div>
    )}
  </TxSettingsGroup>;
}
