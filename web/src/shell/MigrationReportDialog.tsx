import { useCallback, useEffect, useRef, useState } from "react";
import { TxAlert, TxButton, TxDialog, TxRow } from "@talyx/sdk";
import { platformRuntime } from "../kernel/runtime";
import { t } from "./i18n";
import { openPlatformSettings } from "./PlatformControls";
import { useDesktop } from "./shellChrome";
import {
  copyTextToClipboard,
  parentFolderPath,
  reportHasChecklistItems,
  resolveOwnerDisplayName,
  type MigrationReport,
} from "./migrationHelpers";

/** Pure view of the post-import checklist modal (also unit-testable without a live Host). */
export function MigrationReportDialogView({
  report,
  open,
  onClose,
  onOpenSettings,
  onOpenCommunity,
  onOpenFolder,
  ownerDefinitions,
}: {
  report: MigrationReport;
  open: boolean;
  onClose: () => void;
  onOpenSettings: (target: string | null) => void;
  onOpenCommunity: (moduleId: string) => void;
  onOpenFolder?: (folder: string) => void;
  ownerDefinitions?: ReadonlyMap<string, { name: string }>;
}) {
  const [copied, setCopied] = useState(false);
  const rolledBack = report.status === "rolled_back";
  const backupFolder = report.backupPath ? parentFolderPath(report.backupPath) : null;
  const ownerLabel = (owner: string) => owner === "platform" ? undefined : resolveOwnerDisplayName(owner, ownerDefinitions);

  return <TxDialog
    open={open}
    onOpenChange={next => { if (!next) onClose(); }}
    title={rolledBack ? t("Configuration import rolled back") : t("Configuration import complete")}
    size="wide"
    footer={<TxButton size="sm" variant="primary" onClick={onClose}>{t("Done")}</TxButton>}
  >
    <div className="talyx-migration-dialog">
      {rolledBack ? <TxAlert tone="failed" title={t("Import failed — previous configuration was restored")}>
        {report.error || t("A required module could not start after import. Your previous configuration and files have been restored.")}
      </TxAlert> : <TxAlert tone="info" title={t("Your configuration has been imported")}>
        {t("Review the items below to finish setting up this computer.")}
      </TxAlert>}

      {report.missingSecrets.length > 0 && <section className="talyx-migration-section">
        <h4 className="talyx-migration-section-title">{t("Credentials to re-enter ({count})", { count: report.missingSecrets.length })}</h4>
        {report.missingSecrets.map((item, idx) => <TxRow
          key={`${item.owner}:${item.title}:${idx}`}
          title={item.title}
          detail={item.detail || ownerLabel(item.owner)}
        >
          {item.settingsTarget && <TxButton size="sm" onClick={() => onOpenSettings(item.settingsTarget ?? null)}>
            {t("Configure")}
          </TxButton>}
        </TxRow>)}
      </section>}

      {report.pausedItems.length > 0 && <section className="talyx-migration-section">
        <h4 className="talyx-migration-section-title">{t("Paused for safety")}</h4>
        {report.pausedItems.map((item, idx) => <TxRow
          key={`${item.owner}:${idx}`}
          title={item.label}
          detail={ownerLabel(item.owner)}
        />)}
      </section>}

      {report.reinstallModules.length > 0 && <section className="talyx-migration-section">
        <h4 className="talyx-migration-section-title">{t("Third-party modules to reinstall ({count})", { count: report.reinstallModules.length })}</h4>
        {report.reinstallModules.map(mod => <TxRow
          key={mod.id}
          title={`${mod.name}${mod.version ? ` ${mod.version}` : ""}`}
          detail={mod.repo ?? mod.id}
        >
          <TxButton size="sm" onClick={() => onOpenCommunity(mod.id)}>{t("Open Community")}</TxButton>
        </TxRow>)}
      </section>}

      {report.unboundPaths.length > 0 && <section className="talyx-migration-section">
        <h4 className="talyx-migration-section-title">{t("Unbound external folders")}</h4>
        {report.unboundPaths.map((item, idx) => <TxRow
          key={`${item.owner}:${idx}`}
          title={item.label}
          detail={item.oldPath}
        />)}
      </section>}

      {report.skippedModules.length > 0 && <section className="talyx-migration-section">
        <h4 className="talyx-migration-section-title">{t("Skipped modules")}</h4>
        {report.skippedModules.map(item => <TxRow key={item.id} title={item.name} detail={item.reason} />)}
      </section>}

      {report.warnings.length > 0 && <section className="talyx-migration-section">
        <h4 className="talyx-migration-section-title">{t("Notes and warnings")}</h4>
        {report.warnings.map((warning, idx) => <p key={idx} className="talyx-settings-form-help">{warning}</p>)}
      </section>}

      {report.backupPath && <section className="talyx-migration-section">
        <h4 className="talyx-migration-section-title">{t("Automatic backup")}</h4>
        <div className="talyx-migration-path-row">
          <code className="talyx-signal-mono">{report.backupPath}</code>
          <div className="tx-row tx-nowrap">
            <TxButton size="sm" onClick={() => {
              void copyTextToClipboard(report.backupPath!).then(ok => { if (ok) setCopied(true); });
            }}>{copied ? t("Copied") : t("Copy")}</TxButton>
            {onOpenFolder && backupFolder && <TxButton size="sm" onClick={() => onOpenFolder(backupFolder)}>
              {t("Open folder")}
            </TxButton>}
          </div>
        </div>
      </section>}
    </div>
  </TxDialog>;
}

/** Mounted on the Home window: pops up automatically once after Host restart following configuration import. */
export function MigrationReportModal({ onOpenCommunity }: { onOpenCommunity: (moduleId: string) => void }) {
  const desktop = useDesktop();
  const [report, setReport] = useState<MigrationReport | null>(null);
  const [open, setOpen] = useState(false);
  const reopenAfterSettingsRef = useRef(false);

  const load = useCallback(async (forceOpen: boolean) => {
    try {
      const result = await platformRuntime().platform["migration.last_report"]({});
      const current = result.report ?? null;
      setReport(current);
      if (current && (forceOpen || (!current.acknowledged && reportHasChecklistItems(current)))) {
        setOpen(true);
      }
    } catch { /* ignore when Host is unavailable */ }
  }, []);

  useEffect(() => {
    void load(false);
    const reopen = () => {
      reopenAfterSettingsRef.current = false;
      void load(true);
    };
    const onSettingsClosed = () => {
      if (reopenAfterSettingsRef.current) {
        reopenAfterSettingsRef.current = false;
        setOpen(true);
      }
    };
    window.addEventListener("talyx:migration-report", reopen);
    window.addEventListener("talyx:settings-closed", onSettingsClosed);
    return () => {
      window.removeEventListener("talyx:migration-report", reopen);
      window.removeEventListener("talyx:settings-closed", onSettingsClosed);
    };
  }, [load]);

  const acknowledgeAndClose = useCallback(() => {
    reopenAfterSettingsRef.current = false;
    setOpen(false);
    if (report && !report.acknowledged) {
      void platformRuntime().platform["migration.acknowledge_report"]({})
        .then(result => setReport(result.report ?? null))
        .catch(() => undefined);
    }
  }, [report]);

  if (!report) return null;
  return <MigrationReportDialogView
    report={report}
    open={open}
    onClose={acknowledgeAndClose}
    onOpenSettings={target => {
      // Do not acknowledge the report when jumping to Settings; restore the checklist after Settings closes.
      reopenAfterSettingsRef.current = true;
      setOpen(false);
      openPlatformSettings(target ?? undefined);
    }}
    onOpenCommunity={moduleId => {
      // Do not acknowledge the report when navigating to Community so remaining checklist items stay available.
      reopenAfterSettingsRef.current = false;
      setOpen(false);
      onOpenCommunity(moduleId);
    }}
    onOpenFolder={desktop ? (folder => { void desktop.openFolder(folder).catch(() => undefined); }) : undefined}
    ownerDefinitions={platformRuntime().kernel.definitions}
  />;
}
