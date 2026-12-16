import { useCallback, useEffect, useRef, useState } from "react";
import {
  TxAlert, TxButton, TxCheckbox, TxDialog, TxField, TxInput, TxProgress, TxRow,
  TxSettingsGroup, TxSettingsNote, translator,
} from "@talyx/sdk";
import { platformRuntime } from "../kernel/runtime";
import { t } from "./i18n";
import { useDesktop } from "./shellChrome";
import { workspaceFrameId, workspaceWindowCommand } from "./workspaceWindows";
import {
  applyImportReadiness,
  buildSelectedExtrasMap,
  canConfirmImport,
  copyTextToClipboard,
  formatMigrationBytes,
  migrationErrorText,
  parentFolderPath,
  selectedExtraKey,
  taskProgressPercent,
  totalEstimatedExportBytes,
  type MigrationExportInspectOutput,
  type MigrationInspectImportOutput,
  type MigrationReport,
} from "./migrationHelpers";

function usePlatformTask<TResult>({
  open,
  taskId,
  fallbackError,
  onProgress,
  onCompleted,
  onFailed,
  onConnectionLost,
}: {
  open: boolean;
  taskId: string | null;
  fallbackError: string;
  onProgress: (progress: { percent: number | null; detail: string }) => void;
  onCompleted: (result: TResult) => void;
  onFailed: (message: string) => void;
  onConnectionLost?: () => void;
}) {
  const callbacks = useRef({ onProgress, onCompleted, onFailed, onConnectionLost });
  callbacks.current = { onProgress, onCompleted, onFailed, onConnectionLost };

  useEffect(() => {
    if (!open || !taskId) return;
    let active = true;
    const poll = async () => {
      while (active) {
        try {
          const task = await platformRuntime().platform["tasks.get"]({ taskId });
          if (!active) return;
          callbacks.current.onProgress(taskProgressPercent(task.progress));
          if (task.state === "completed") {
            callbacks.current.onCompleted(task.result as TResult);
            return;
          }
          if (task.state === "failed" || task.state === "cancelled") {
            const msg = (task.error as { message?: string } | null)?.message ?? fallbackError;
            callbacks.current.onFailed(msg);
            return;
          }
        } catch (reason) {
          if (!active) return;
          const code = (reason as { code?: string } | null)?.code;
          if (code === "connection_lost" && callbacks.current.onConnectionLost) {
            callbacks.current.onConnectionLost();
            return;
          }
          callbacks.current.onFailed(migrationErrorText(reason));
          return;
        }
        await new Promise(resolve => setTimeout(resolve, 200));
      }
    };
    void poll();
    return () => { active = false; };
  }, [open, taskId, fallbackError]);
}

function ExportConfigDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const desktop = useDesktop();
  const [inspect, setInspect] = useState<MigrationExportInspectOutput | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [outputPath, setOutputPath] = useState("");
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const [taskId, setTaskId] = useState<string | null>(null);
  const [progress, setProgress] = useState<{ percent: number | null; detail: string }>({ percent: null, detail: "" });
  const [completed, setCompleted] = useState<{ outputPath: string; bytes: number; fileCount: number } | null>(null);
  const [copied, setCopied] = useState(false);
  const live = useRef(true);

  useEffect(() => {
    if (!open) return;
    live.current = true;
    setInspect(null);
    setLoading(true);
    setError(null);
    setSelected(new Set());
    setTaskId(null);
    setProgress({ percent: null, detail: "" });
    setCompleted(null);
    setCopied(false);
    void platformRuntime().platform["migration.inspect_export"]({})
      .then(result => {
        if (!live.current) return;
        setInspect(result);
        setOutputPath(result.defaultOutputPath);
      })
      .catch(reason => {
        if (live.current) setError(migrationErrorText(reason));
      })
      .finally(() => {
        if (live.current) setLoading(false);
      });
    return () => { live.current = false; };
  }, [open]);

  usePlatformTask<{ outputPath: string; bytes: number; fileCount: number }>({
    open,
    taskId,
    fallbackError: t("Export did not finish."),
    onProgress: setProgress,
    onCompleted: res => {
      setCompleted(res);
      setTaskId(null);
    },
    onFailed: msg => {
      setError(msg);
      setTaskId(null);
    },
  });

  const toggleExtra = (key: string, checked: boolean) => {
    setSelected(prev => {
      const next = new Set(prev);
      if (checked) next.add(key); else next.delete(key);
      return next;
    });
  };

  const browseSavePath = async () => {
    if (!desktop || !inspect) return;
    try {
      const picked = await desktop.pickPath({
        mode: "save_file",
        title: t("Export configuration archive"),
        defaultName: inspect.defaultFileName,
        defaultExtension: "zip",
        filters: [{ name: "ZIP", extensions: ["zip"] }],
      });
      if (picked && live.current) setOutputPath(picked);
    } catch (reason) {
      if (live.current) setError(migrationErrorText(reason));
    }
  };

  const startExport = async () => {
    if (!inspect || !outputPath.trim()) return;
    setError(null);
    setCompleted(null);
    setProgress({ percent: 0, detail: t("Preparing export…") });
    try {
      const started = await platformRuntime().platform["migration.export"]({
        outputPath: outputPath.trim(),
        selectedExtras: buildSelectedExtrasMap(selected, inspect.extras),
      });
      if (live.current) setTaskId(started.taskId);
    } catch (reason) {
      if (live.current) setError(migrationErrorText(reason));
    }
  };

  const cancelExport = async () => {
    if (!taskId) return;
    await platformRuntime().platform["tasks.cancel"]({ taskId }).catch(() => undefined);
  };

  const running = taskId !== null;
  const totalBytes = inspect ? totalEstimatedExportBytes(inspect.baseEstimatedBytes, inspect.extras, selected) : 0;

  return <TxDialog
    open={open}
    onOpenChange={next => { if (!running) onOpenChange(next); }}
    title={t("Export configuration")}
    size="wide"
    footer={completed ? <>
      {desktop && parentFolderPath(completed.outputPath) && <TxButton size="sm" onClick={() => {
        const dir = parentFolderPath(completed.outputPath);
        if (dir) void desktop.openFolder(dir).catch(() => undefined);
      }}>{t("Open folder")}</TxButton>}
      <TxButton size="sm" variant="primary" onClick={() => onOpenChange(false)}>{t("Done")}</TxButton>
    </> : <>
      <TxButton size="sm" variant="quiet" onClick={() => {
        if (running) void cancelExport(); else onOpenChange(false);
      }}>{running ? t("Cancel") : t("Close")}</TxButton>
      <TxButton size="sm" variant="primary" disabled={loading || running || !inspect || !outputPath.trim()}
        aria-busy={running || undefined} onClick={() => void startExport()}>
        {running ? t("Exporting…") : t("Export archive")}
      </TxButton>
    </>}
  >
    <div className="talyx-migration-dialog">
      {loading && <TxSettingsNote>{t("Inspecting local configuration…")}</TxSettingsNote>}
      {error && <p className="tx-error" role="alert">{error}</p>}

      {completed && <div className="talyx-migration-done">
        <TxAlert tone="info" title={t("Configuration exported")}>
          {t("Saved {files} files ({size}) to:", {
            files: completed.fileCount,
            size: formatMigrationBytes(completed.bytes),
          })}
        </TxAlert>
        <div className="talyx-migration-path-row">
          <code className="talyx-signal-mono">{completed.outputPath}</code>
          <TxButton size="sm" onClick={() => {
            void copyTextToClipboard(completed.outputPath).then(ok => { if (ok && live.current) setCopied(true); });
          }}>{copied ? t("Copied") : t("Copy")}</TxButton>
        </div>
      </div>}

      {inspect && !completed && <>
        <div className="talyx-migration-summary">
          <div className="talyx-migration-section-title">
            <span>{t("Included by default (lightweight configuration)")}</span>
            <span className="talyx-signal-mono">{formatMigrationBytes(inspect.baseEstimatedBytes)}</span>
          </div>
          <p className="talyx-settings-form-help">
            {t("Includes settings, {workspaces} saved workspaces and lightweight workspace rules, {notifications} notification channels, {signals} external signal channels, and module configurations. API keys, credentials, and historical caches are never exported.", {
              workspaces: inspect.workspaceCount,
              notifications: inspect.notificationChannelCount,
              signals: inspect.signalChannelCount,
            })}
          </p>
          {inspect.modules.length > 0 && <div className="talyx-migration-mod-list">
            {inspect.modules.map(mod => <div key={mod.id} className="talyx-migration-mod-row">
              <span className="talyx-migration-mod-name">{translator(mod.id)(mod.name)}</span>
              <span className="talyx-migration-mod-detail">{mod.summary}</span>
              <span className="talyx-signal-mono">{formatMigrationBytes(mod.estimatedBytes)}</span>
            </div>)}
          </div>}
        </div>

        {inspect.extras.length > 0 && <div className="talyx-migration-extras">
          <div className="talyx-migration-section-title">
            <span>{t("Optional large items")}</span>
            <span className="talyx-signal-mono">{t("Total: {size}", { size: formatMigrationBytes(totalBytes) })}</span>
          </div>
          {inspect.extras.map(extra => {
            const key = selectedExtraKey(extra.owner, extra.id);
            const checked = selected.has(key);
            const ownerTitle = extra.owner === "platform" ? "TALYX" : translator(extra.owner)(extra.ownerName);
            return <div key={key} className="talyx-migration-extra-row">
              <TxCheckbox
                label={`${extra.title} (${ownerTitle})`}
                checked={checked}
                disabled={running}
                onCheckedChange={value => toggleExtra(key, value)}
              />
              <span className="talyx-signal-mono">{formatMigrationBytes(extra.estimatedBytes)}</span>
              {extra.description && <div className="talyx-migration-extra-desc">{extra.description}</div>}
            </div>;
          })}
        </div>}

        <TxField label={t("Destination archive (.zip)")}>
          <div className="talyx-secret-field-row">
            <TxInput
              value={outputPath}
              disabled={running}
              onChange={event => setOutputPath(event.target.value)}
              placeholder={inspect.defaultOutputPath}
            />
            {desktop && <TxButton size="sm" disabled={running} onClick={() => void browseSavePath()}>
              {t("Browse…")}
            </TxButton>}
          </div>
        </TxField>

        {running && <TxProgress value={progress.percent} label={progress.detail || t("Exporting…")} />}
      </>}
    </div>
  </TxDialog>;
}

function ImportConfigDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const desktop = useDesktop();
  const [archivePath, setArchivePath] = useState("");
  const [inspecting, setInspecting] = useState(false);
  const [preview, setPreview] = useState<MigrationInspectImportOutput | null>(null);
  const [openWorkspaces, setOpenWorkspaces] = useState<MigrationInspectImportOutput["openWorkspaces"]>([]);
  const [refreshingReadiness, setRefreshingReadiness] = useState(false);
  const [closingWorkspaces, setClosingWorkspaces] = useState(false);
  const [acceptThirdParty, setAcceptThirdParty] = useState(false);
  const [taskId, setTaskId] = useState<string | null>(null);
  const [progress, setProgress] = useState<{ percent: number | null; detail: string }>({ percent: null, detail: "" });
  const [restarting, setRestarting] = useState<"auto" | "manual" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const live = useRef(true);

  useEffect(() => {
    if (!open) return;
    live.current = true;
    setArchivePath("");
    setInspecting(false);
    setPreview(null);
    setOpenWorkspaces([]);
    setClosingWorkspaces(false);
    setAcceptThirdParty(false);
    setTaskId(null);
    setProgress({ percent: null, detail: "" });
    setRestarting(null);
    setError(null);
    return () => { live.current = false; };
  }, [open]);

  const refreshReadiness = useCallback(async () => {
    setRefreshingReadiness(true);
    try {
      const readiness = await platformRuntime().platform["migration.import_readiness"]({});
      if (!live.current) return;
      setOpenWorkspaces(readiness.openWorkspaces);
      setPreview(current => (current ? applyImportReadiness(current, readiness) : current));
    } catch { /* ignore transient disconnect */ }
    finally {
      if (live.current) setRefreshingReadiness(false);
    }
  }, []);

  const hasPreview = preview !== null;
  useEffect(() => {
    if (!open || !hasPreview) return;
    let closed = false;
    let unsub: (() => Promise<void>) | null = null;
    void platformRuntime().bridge.subscribe("platform.workspace.changes", {}, () => {
      void refreshReadiness();
    }).then(sub => {
      if (closed) void sub.close(); else unsub = sub.close;
    }, () => undefined);
    return () => { closed = true; void unsub?.(); };
  }, [open, hasPreview, refreshReadiness]);

  usePlatformTask<{ restartMode: "auto" | "manual" }>({
    open,
    taskId,
    fallbackError: t("Import did not finish."),
    onProgress: setProgress,
    onCompleted: res => {
      setTaskId(null);
      setRestarting(res.restartMode);
    },
    onFailed: msg => {
      setError(msg);
      setTaskId(null);
    },
    onConnectionLost: () => {
      // Host already initiated reboot; BridgeClient will reload automatically on reconnect.
      setTaskId(null);
      setRestarting("auto");
    },
  });

  const runInspect = useCallback(async (targetPath: string) => {
    const clean = targetPath.trim();
    if (!clean) return;
    setInspecting(true);
    setError(null);
    setPreview(null);
    setAcceptThirdParty(false);
    try {
      const result = await platformRuntime().platform["migration.inspect_import"]({ path: clean });
      if (!live.current) return;
      setPreview(result);
      setOpenWorkspaces(result.openWorkspaces);
    } catch (reason) {
      if (live.current) setError(migrationErrorText(reason));
    } finally {
      if (live.current) setInspecting(false);
    }
  }, []);

  const browseImportFile = async () => {
    if (!desktop) return;
    try {
      const picked = await desktop.pickPath({
        mode: "file",
        title: t("Choose configuration archive"),
        filters: [{ name: "ZIP", extensions: ["zip"] }],
      });
      if (picked && live.current) {
        setArchivePath(picked);
        void runInspect(picked);
      }
    } catch (reason) {
      if (live.current) setError(migrationErrorText(reason));
    }
  };

  const closeAllOpenWorkspaces = async () => {
    setClosingWorkspaces(true);
    setError(null);
    try {
      const attempted = new Set<string>();
      while (live.current) {
        const current = await platformRuntime().platform["workspace.list_open"]({});
        if (!live.current) return;
        setOpenWorkspaces(current.map(r => ({ workspaceId: r.workspaceId, name: r.name, unsaved: r.unsaved })));
        const next = current.find(item => !attempted.has(item.workspaceId));
        if (!next) break;
        attempted.add(next.workspaceId);
        await workspaceWindowCommand({ kind: "close", id: next.workspaceId });
        if (!live.current) return;
        const after = await platformRuntime().platform["workspace.list_open"]({});
        if (!live.current) return;
        setOpenWorkspaces(after.map(r => ({ workspaceId: r.workspaceId, name: r.name, unsaved: r.unsaved })));
        if (after.some(r => r.workspaceId === next.workspaceId)) {
          // User cancelled closing this workspace; stop prompting for remaining ones.
          break;
        }
      }
    } catch (reason) {
      if (live.current) setError(migrationErrorText(reason));
    } finally {
      if (live.current) setClosingWorkspaces(false);
    }
  };

  const startImport = async () => {
    if (!preview) return;
    setError(null);
    setProgress({ percent: 0, detail: t("Starting automatic backup…") });
    try {
      const started = await platformRuntime().platform["migration.apply_import"]({
        stagingToken: preview.stagingToken,
        acceptThirdPartyWarning: acceptThirdParty,
      });
      if (live.current) setTaskId(started.taskId);
    } catch (reason) {
      if (live.current) setError(migrationErrorText(reason));
    }
  };

  const cancelImport = async () => {
    if (!taskId) return;
    await platformRuntime().platform["tasks.cancel"]({ taskId }).catch(() => undefined);
  };

  const busy = taskId !== null || restarting !== null;
  const gate = preview ? canConfirmImport(preview, openWorkspaces.length, acceptThirdParty) : null;

  return <TxDialog
    open={open}
    onOpenChange={next => { if (!busy) onOpenChange(next); }}
    title={t("Import configuration")}
    size="wide"
    footer={restarting ? <TxButton size="sm" disabled={restarting === "auto"} onClick={() => onOpenChange(false)}>
      {restarting === "auto" ? t("Restarting…") : t("Close")}
    </TxButton> : <>
      <TxButton size="sm" variant="quiet" onClick={() => {
        if (taskId) void cancelImport(); else onOpenChange(false);
      }}>{taskId ? t("Cancel") : t("Close")}</TxButton>
      {preview && <TxButton size="sm" variant="primary"
        disabled={busy || !gate?.ready}
        aria-busy={busy || undefined}
        onClick={() => void startImport()}>
        {taskId ? t("Importing…") : t("Import and restart")}
      </TxButton>}
    </>}
  >
    <div className="talyx-migration-dialog">
      {restarting === "auto" && <TxAlert tone="info" title={t("Restarting background service")}>
        {t("Configuration files were replaced safely. TALYX is restarting and this window will reload automatically in a moment.")}
      </TxAlert>}

      {restarting === "manual" && <TxAlert tone="info" title={t("Configuration applied")}>
        {t("Files have been swapped cleanly. Restart the TALYX process to finish applying the imported configuration.")}
      </TxAlert>}

      {!restarting && <>
        <TxField label={t("Configuration archive (.zip)")}>
          <div className="talyx-secret-field-row">
            <TxInput
              value={archivePath}
              disabled={busy || inspecting}
              onChange={event => setArchivePath(event.target.value)}
              placeholder={t("Path to exported talyx-config-*.zip")}
            />
            {desktop && <TxButton size="sm" disabled={busy || inspecting} onClick={() => void browseImportFile()}>
              {t("Browse…")}
            </TxButton>}
            <TxButton size="sm" disabled={busy || inspecting || !archivePath.trim()} aria-busy={inspecting || undefined}
              onClick={() => void runInspect(archivePath)}>
              {inspecting ? t("Inspecting…") : t("Inspect")}
            </TxButton>
          </div>
        </TxField>

        {error && <p className="tx-error" role="alert">{error}</p>}

        {preview && <>
          <TxAlert tone="info" title={t("Full replacement with automatic backup")}>
            {t("Importing replaces this computer's configuration and restarts TALYX for 1–2 seconds. Your current configuration will be backed up automatically first (about {backup}). Existing local data caches remain usable.", {
              backup: formatMigrationBytes(preview.estimatedBackupBytes),
            })}
          </TxAlert>

          <div className="talyx-migration-meta">
            <span>{t("Source version: {version}", { version: preview.appVersion || "—" })}</span>
            {(preview.willUpgradePlatform || preview.modules.some(m => m.willUpgrade)) && (
              <span>{t("Older format detected — will upgrade automatically after restart")}</span>
            )}
          </div>

          <div className="talyx-migration-mod-list">
            {preview.modules.map(mod => {
              const statusText = mod.status === "upgrade"
                ? t("Upgrade v{from} → v{to}", { from: mod.formatVersion, to: mod.currentFormatVersion ?? mod.formatVersion })
                : mod.status === "skipped"
                  ? t("Skipped")
                  : mod.status === "bundled"
                    ? t("Install bundled")
                    : t("Ready");
              return <div key={mod.id} className="talyx-migration-mod-row">
                <span className="talyx-migration-mod-name">{translator(mod.id)(mod.name)}</span>
                <span className="talyx-migration-mod-detail">{mod.summary}</span>
                <span className="talyx-signal-mono">{statusText}</span>
              </div>;
            })}
          </div>

          {openWorkspaces.length > 0 && <TxAlert tone="watch"
            title={t("{count} open workspaces must be closed first", { count: openWorkspaces.length })}
            actions={<div className="tx-row tx-nowrap">
              <TxButton size="sm" variant="quiet" disabled={closingWorkspaces || busy} loading={refreshingReadiness}
                onClick={() => void refreshReadiness()}>
                {t("Refresh")}
              </TxButton>
              <TxButton size="sm" disabled={closingWorkspaces || busy} aria-busy={closingWorkspaces || undefined}
                onClick={() => void closeAllOpenWorkspaces()}>
                {closingWorkspaces ? t("Closing…") : t("Close open workspaces")}
              </TxButton>
            </div>}
          >
            {t("Importing will close all open workspaces (unsaved workspaces will ask to save or discard) and restart the background service.")}
          </TxAlert>}

          {preview.activeMcpWriteCalls > 0 && <TxAlert tone="watch"
            title={t("{count} active external AI write operations in progress", { count: preview.activeMcpWriteCalls })}
            actions={<TxButton size="sm" disabled={busy} loading={refreshingReadiness}
              onClick={() => void refreshReadiness()}>
              {t("Refresh")}
            </TxButton>}
          >
            {t("Wait for active external AI write operations to finish, then click Refresh without re-unpacking the archive.")}
          </TxAlert>}

          {preview.warnings.length > 0 && <div className="talyx-migration-warnings">
            {preview.warnings.map((warning, idx) => <p key={idx} className="tx-error" role="alert">{warning}</p>)}
          </div>}

          {preview.containsThirdPartySource && <div className="talyx-migration-3m-guard">
            <TxAlert tone="watch" title={t("Archive includes third-party module code")}>
              {t("Third-party modules run locally in Python without a sandbox. Only import third-party module code from sources you trust.")}
            </TxAlert>
            <TxCheckbox
              label={t("I understand and trust the third-party module code in this archive")}
              checked={acceptThirdParty}
              disabled={busy}
              onCheckedChange={setAcceptThirdParty}
            />
          </div>}

          {gate?.blockingReason && !busy && openWorkspaces.length === 0 && preview.activeMcpWriteCalls === 0 && (
            <TxSettingsNote>{gate.blockingReason}</TxSettingsNote>
          )}
        </>}

        {taskId && <TxProgress value={progress.percent} label={progress.detail || t("Importing…")} />}
      </>}
    </div>
  </TxDialog>;
}

/** Settings, General: one-click configuration export, import, and reopening the last import checklist. */
export function MigrationGroup({
  autoOpenImport = false,
  onAutoOpenImportHandled,
}: {
  autoOpenImport?: boolean;
  onAutoOpenImportHandled?: () => void;
} = {}) {
  const [exportOpen, setExportOpen] = useState(false);
  const [importOpen, setImportOpen] = useState(false);
  const [lastReport, setLastReport] = useState<MigrationReport | null>(null);

  useEffect(() => {
    let live = true;
    void platformRuntime().platform["migration.last_report"]({})
      .then(result => { if (live) setLastReport(result.report ?? null); })
      .catch(() => undefined);
    return () => { live = false; };
  }, []);

  useEffect(() => {
    if (!autoOpenImport) return;
    setImportOpen(true);
    onAutoOpenImportHandled?.();
  }, [autoOpenImport, onAutoOpenImportHandled]);

  const openLastReport = () => {
    window.dispatchEvent(new CustomEvent("talyx:settings-close"));
    if (workspaceFrameId()) {
      void workspaceWindowCommand({ kind: "home" })
        .then(() => { window.parent.dispatchEvent(new CustomEvent("talyx:migration-report")); })
        .catch(() => undefined);
      return;
    }
    window.dispatchEvent(new CustomEvent("talyx:migration-report"));
  };

  const openImportWizard = () => {
    if (workspaceFrameId()) {
      // Import may close open workspace iframes; host the wizard on the Home window so it survives frame teardown.
      window.dispatchEvent(new CustomEvent("talyx:settings-close"));
      void workspaceWindowCommand({ kind: "home" })
        .then(() => { window.parent.dispatchEvent(new CustomEvent("talyx:migration-open-import")); })
        .catch(() => undefined);
      return;
    }
    setImportOpen(true);
  };

  return <TxSettingsGroup
    title={t("Configuration migration")}
    detail={t("Move workspaces, settings, channels, and module configurations to another computer without exporting API keys or caches.")}
  >
    <TxRow
      title={t("Export or import configuration")}
      detail={lastReport
        ? (lastReport.status === "rolled_back"
          ? t("Last import was rolled back to the previous configuration.")
          : t("Last import completed — review remaining checklist items anytime."))
        : t("Creates a portable ZIP archive; importing backs up this computer automatically.")}
    >
      <div className="tx-row tx-nowrap">
        {lastReport && <TxButton size="sm" variant="quiet" onClick={openLastReport}>{t("Last report")}</TxButton>}
        <TxButton size="sm" onClick={() => setExportOpen(true)}>{t("Export…")}</TxButton>
        <TxButton size="sm" onClick={openImportWizard}>{t("Import…")}</TxButton>
      </div>
    </TxRow>
    <ExportConfigDialog open={exportOpen} onOpenChange={setExportOpen} />
    <ImportConfigDialog open={importOpen} onOpenChange={setImportOpen} />
  </TxSettingsGroup>;
}
