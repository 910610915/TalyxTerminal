import { copyTextToClipboard } from "./clipboard";
import { t } from "./i18n";
import { useCallback, useEffect, useState } from "react";
import {
  TxAlert, TxButton, TxCheckbox, TxDetails, TxDialog, TxField, TxIcon, TxInput, TxSegmented, useTxToast,
  type Platform,
} from "@talyx/sdk";
import { platformRuntime } from "../kernel/runtime";
import {
  acceptThirdPartyWarning, checkModuleUpdates, disableModule, enableModule, inspectModuleSource,
  installModuleFromToken, openPanelsOf, readModuleLogs, readTrustState, reloadModule, retryModule,
  uninstallModule, upgradeModuleFromToken, type ModuleEntry,
} from "./communityData";

/* Installed's module management: install/upgrade from local file, folder or GitHub Release/SemVer tag,
   first-time third-party security acknowledgement, update checks, logs viewer, enable, disable, reload, retry,
   and uninstall. */

const message = (reason: unknown) => reason instanceof Error ? reason.message : String((reason as { message?: unknown })?.message ?? reason);

export type Stopping = { module: ModuleEntry; how: "disable" | "uninstall"; panels: number };

export function useModuleManagement(onChanged: () => void, onPicked: (id: string | null) => void) {
  const toast = useTxToast();
  const [busy, setBusy] = useState<string | null>(null);
  const [stopping, setStopping] = useState<Stopping | null>(null);
  const [checkingUpdates, setCheckingUpdates] = useState(false);

  const run = async (item: ModuleEntry, work: () => Promise<unknown>, failed: string, done?: string) => {
    setBusy(item.id);
    try { await work(); if (done) toast({ title: done }); return true; }
    catch (reason) { toast({ title: failed, detail: message(reason), tone: "failed" }); return false; }
    finally { setBusy(null); onChanged(); }
  };
  const beforeStop = (item: ModuleEntry, reason: string) => platformRuntime().kernel.prepareStop(item.id, reason);

  const checkUpdates = async (moduleId?: string) => {
    setCheckingUpdates(true);
    try {
      const result = await checkModuleUpdates(moduleId);
      onChanged();
      if (result.problem) {
        toast({ title: t("Couldn't check all module updates"), detail: result.problem, tone: "failed" });
      } else {
        const available = result.updates.filter(entry => entry.hasUpdate).length;
        if (available > 0) {
          toast({
            title: available === 1
              ? t("1 module update available")
              : t("{count} module updates available", { count: available }),
          });
        } else if (result.updates.length === 0) {
          toast({ title: t("No external modules with a GitHub repository are installed") });
        } else {
          toast({ title: t("External modules are up to date") });
        }
      }
      return result;
    } catch (reason) {
      toast({ title: t("Couldn't check for module updates"), detail: message(reason), tone: "failed" });
      return null;
    } finally {
      setCheckingUpdates(false);
    }
  };

  return {
    busy, stopping, setStopping, checkingUpdates, checkUpdates,
    retry: (item: ModuleEntry) => run(item, () => retryModule(item.id), t("{name} still couldn't start", { name: item.name })),
    enable: (item: ModuleEntry) => run(item, () => enableModule(item.id), t("Couldn't enable {name}", { name: item.name })),
    reload: (item: ModuleEntry) => run(item, async () => { await beforeStop(item, "reload"); await reloadModule(item.id); },
      t("Couldn't reload {name}", { name: item.name }), t("Reloaded {name}", { name: item.name })),
    askStop: async (item: ModuleEntry, how: Stopping["how"]) => setStopping({ module: item, how, panels: await openPanelsOf(item.id) }),
    stop: async () => {
      const { module, how } = stopping!;
      const ok = await run(module, async () => {
        await beforeStop(module, how);
        await (how === "uninstall" ? uninstallModule(module.id) : disableModule(module.id));
      }, how === "uninstall" ? t("Couldn't uninstall {name}", { name: module.name }) : t("Couldn't disable {name}", { name: module.name }), how === "uninstall" ? t("Uninstalled {name}", { name: module.name }) : t("Disabled {name}", { name: module.name }));
      if (ok) { setStopping(null); if (how === "uninstall") onPicked(null); }
    },
  };
}

/** Asks before disabling or uninstalling: the module's open panels show that it isn't available until it is back. */
export function StopDialog({ stopping, busy, onCancel, onConfirm }: {
  stopping: Stopping | null; busy: boolean; onCancel: () => void; onConfirm: () => void;
}) {
  const uninstall = stopping?.how === "uninstall";
  return <TxDialog open={stopping !== null} onOpenChange={next => { if (!next && !busy) onCancel(); }} title={stopping ? uninstall ? t("Uninstall {name}?", { name: stopping.module.name }) : t("Disable {name}?", { name: stopping.module.name }) : ""}
    footer={<>
      <TxButton disabled={busy} onClick={onCancel}>{t("Cancel")}</TxButton>
      <TxButton variant="primary" loading={busy} onClick={onConfirm}>{uninstall ? t("Uninstall") : t("Disable")}</TxButton>
    </>}>
    {stopping && stopping.panels > 0 && <div className="cm-remove">
      <p>{uninstall
        ? stopping.panels === 1 ? t("Its open panel shows that the module isn't available until it is installed again.") : t("Its {count} open panels show that the module isn't available until it is installed again.", { count: stopping.panels })
        : stopping.panels === 1 ? t("Its open panel shows that the module isn't available until it is enabled again.") : t("Its {count} open panels show that the module isn't available until it is enabled again.", { count: stopping.panels })}</p>
    </div>}
  </TxDialog>;
}

type SourceTab = "local" | "github";
type DialogStep = "input" | "warning" | "preview";

/** Two-step external module install and in-place upgrade dialog (local folder/ZIP or GitHub Release/SemVer tag). */
export function InstallDialog({ open, onOpenChange, onInstalled, initialSource, expectedModuleId }: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onInstalled: (id: string) => void;
  initialSource?: string | null;
  expectedModuleId?: string | null;
}) {
  const toast = useTxToast();
  const desktop = typeof window !== "undefined" ? window.top?.talyxDesktop : undefined;
  const canPick = Boolean(desktop?.pickPath);

  const [tab, setTab] = useState<SourceTab>("local");
  const [source, setSource] = useState("");
  const [step, setStep] = useState<DialogStep>("input");
  const [warningAccepted, setWarningAccepted] = useState<boolean | null>(null);
  const [preview, setPreview] = useState<Platform.SourceInspection | null>(null);
  const [tokenConsumed, setTokenConsumed] = useState(false);
  const [downgradeConfirmed, setDowngradeConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const reset = useCallback(() => {
    setTab("local");
    setSource("");
    setStep("input");
    setPreview(null);
    setTokenConsumed(false);
    setDowngradeConfirmed(false);
    setError(null);
    setBusy(false);
  }, []);

  const runInspect = useCallback(async (raw: string, acceptedOverride?: boolean) => {
    const trimmed = raw.trim();
    if (!trimmed) return;
    setBusy(true);
    setError(null);
    try {
      const [inspected, trust] = await Promise.all([
        inspectModuleSource(trimmed),
        acceptedOverride !== undefined
          ? Promise.resolve({ thirdPartyWarningAccepted: acceptedOverride })
          : readTrustState(),
      ]);
      const accepted = trust.thirdPartyWarningAccepted;
      setWarningAccepted(accepted);
      setPreview(inspected);
      setTokenConsumed(false);
      setDowngradeConfirmed(false);
      setStep(accepted ? "preview" : "warning");
    } catch (reason) {
      setError(message(reason));
      setStep("input");
    } finally {
      setBusy(false);
    }
  }, []);

  useEffect(() => {
    if (!open) {
      reset();
      return;
    }
    let live = true;
    void readTrustState()
      .then(state => { if (live) setWarningAccepted(state.thirdPartyWarningAccepted); })
      .catch(() => { if (live) setWarningAccepted(false); });
    if (initialSource) {
      const looksGitHub = initialSource.startsWith("https://github.com/") || /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(initialSource);
      setTab(looksGitHub ? "github" : "local");
      setSource(initialSource);
      void runInspect(initialSource);
    }
    return () => { live = false; };
  }, [open, initialSource, reset, runInspect]);

  const pickLocal = async (mode: "file" | "folder") => {
    if (!desktop?.pickPath) return;
    setError(null);
    try {
      const picked = await desktop.pickPath(mode === "file"
        ? { mode: "file", title: t("Select module ZIP"), filters: [{ name: t("ZIP archives"), extensions: ["zip"] }] }
        : { mode: "folder", title: t("Select module folder") });
      if (picked) setSource(picked);
    } catch (reason) {
      setError(message(reason));
    }
  };

  const acknowledgeWarning = async () => {
    setBusy(true);
    setError(null);
    try {
      await acceptThirdPartyWarning();
      setWarningAccepted(true);
      setStep("preview");
    } catch (reason) {
      setError(message(reason));
    } finally {
      setBusy(false);
    }
  };

  const applyPackage = async () => {
    if (!preview) return;
    setBusy(true);
    setError(null);
    try {
      let current = preview;
      if (tokenConsumed) {
        const trimmed = source.trim();
        if (!trimmed) {
          setStep("input");
          setPreview(null);
          setTokenConsumed(false);
          return;
        }
        const refreshed = await inspectModuleSource(trimmed);
        setPreview(refreshed);
        setTokenConsumed(false);
        if (refreshed.id !== preview.id || refreshed.version !== preview.version || refreshed.action !== preview.action || !refreshed.compatible) {
          setDowngradeConfirmed(false);
          return;
        }
        current = refreshed;
      }
      const sourceKind = current.sourceType === "github" ? "remote" : "local";
      let result: Platform.ModuleState;
      if (current.action === "install") {
        result = await installModuleFromToken(current.stagingToken, sourceKind);
        if (result.state === "failed") {
          toast({ title: t("{name} is installed but couldn't start", { name: result.name }), detail: result.problem ?? undefined, tone: "failed" });
        } else {
          toast({ title: t("Installed {name} {version}", { name: result.name, version: result.version }) });
        }
      } else {
        result = await upgradeModuleFromToken(current.stagingToken, sourceKind, {
          allowDowngrade: current.action === "downgrade",
          expectedId: expectedModuleId ?? current.id,
        });
        if (current.existingEnabled === false) {
          toast({ title: t("Upgraded {name} to {version} (currently disabled)", { name: result.name, version: result.version }) });
        } else {
          toast({ title: t("Upgraded {name} to {version}", { name: result.name, version: result.version }) });
        }
      }
      onOpenChange(false);
      onInstalled(result.id);
    } catch (reason) {
      setTokenConsumed(true);
      setError(message(reason));
    } finally {
      setBusy(false);
    }
  };

  const title = step === "warning"
    ? t("Third-party module security notice")
    : expectedModuleId
      ? t("Upgrade module")
      : preview && preview.action !== "install"
        ? t("Upgrade {name}", { name: preview.name })
        : t("Install a module");

  const confirmLabel = !preview ? t("Install")
    : preview.action === "install" ? t("Install")
    : preview.action === "downgrade" ? t("Downgrade")
    : preview.action === "same" ? t("Reinstall")
    : t("Upgrade");

  const canConfirm = Boolean(
    preview
    && preview.compatible
    && (preview.action !== "downgrade" || downgradeConfirmed)
    && (!expectedModuleId || preview.id === expectedModuleId),
  );

  const footer = step === "input" ? <>
    <TxButton disabled={busy} onClick={() => onOpenChange(false)}>{t("Cancel")}</TxButton>
    <TxButton variant="primary" loading={busy} disabled={!source.trim()} onClick={() => void runInspect(source, warningAccepted ?? undefined)}>{t("Inspect")}</TxButton>
  </> : step === "warning" ? <>
    <TxButton disabled={busy} onClick={() => onOpenChange(false)}>{t("Cancel")}</TxButton>
    <TxButton variant="primary" loading={busy} onClick={() => void acknowledgeWarning()}>{t("I understand, continue")}</TxButton>
  </> : <>
    <TxButton disabled={busy} onClick={() => { setStep("input"); setPreview(null); setError(null); }}>{t("Back")}</TxButton>
    <TxButton variant="primary" loading={busy} disabled={!canConfirm} onClick={() => void applyPackage()}>{confirmLabel}</TxButton>
  </>;

  return <TxDialog open={open} onOpenChange={next => { if (!busy) onOpenChange(next); }} title={title} className="talyx-shell-dialog cm-install-dialog" footer={footer}>
    {step === "input" && <div className="cm-install-body">
      <TxSegmented label={t("Module source")} size="sm" value={tab} onChange={next => { setTab(next); setError(null); }} options={[
        { value: "local", label: t("Local folder / ZIP") },
        { value: "github", label: "GitHub" }, // i18n-ignore
      ]} />
      {tab === "local" ? <>
        <TxField label={t("Module folder or zip file")} error={error ?? undefined}>
          <TxInput className="talyx-mono-input" spellCheck={false} autoFocus value={source} placeholder={t("D:\\modules\\my-module.zip")}
            onChange={event => setSource(event.target.value)}
            onKeyDown={event => { if (event.key === "Enter" && source.trim() && !busy) void runInspect(source, warningAccepted ?? undefined); }} />
        </TxField>
        {canPick && <div className="cm-pick-row">
          <TxButton size="sm" disabled={busy} onClick={() => void pickLocal("file")}><TxIcon name="archive" />{t("Browse ZIP…")}</TxButton>
          <TxButton size="sm" disabled={busy} onClick={() => void pickLocal("folder")}><TxIcon name="folder" />{t("Browse folder…")}</TxButton>
        </div>}
      </> : <TxField label={t("GitHub repository or release URL")} error={error ?? undefined}
        hint={t("Resolves the latest published Release or strict semantic version tag (vX.Y.Z).")}>
        <TxInput className="talyx-mono-input" spellCheck={false} autoFocus value={source} placeholder="owner/repo" // i18n-ignore
          onChange={event => setSource(event.target.value)}
          onKeyDown={event => { if (event.key === "Enter" && source.trim() && !busy) void runInspect(source, warningAccepted ?? undefined); }} />
      </TxField>}
    </div>}

    {step === "warning" && <div className="cm-install-body">
      <TxAlert title={t("Third-party modules run with full local permissions")}>
        {t("External modules execute Python and frontend code on your computer without a security sandbox.")}
      </TxAlert>
      <ul className="cm-security-list">
        <li>{t("TALYX is financial software. Only install modules from authors and repositories you explicitly trust.")}</li>
        <li>{t("External module installation is currently in a transition period. Once the official online Community launches, listed modules will go through official review.")}</li>
        <li>{t("You will only see this full notice once; a collapsible reminder stays available on future installs and upgrades.")}</li>
      </ul>
      {error && <p className="tx-error" role="alert">{error}</p>}
    </div>}

    {step === "preview" && preview && <div className="cm-install-body">
      {expectedModuleId && preview.id !== expectedModuleId && <TxAlert title={t("Module mismatch")}>
        {t("This package is for {actual}, not {expected}.", { actual: preview.id, expected: expectedModuleId })}
      </TxAlert>}
      {!preview.compatible && preview.warnings.length > 0 && <TxAlert title={t("This package cannot be installed")}>
        {preview.warnings[0]}
      </TxAlert>}
      <dl className="cm-facts cm-preview-facts">
        <div><dt>{t("Module")}</dt><dd><strong>{preview.name}</strong><span className="cm-mono">{preview.id}</span></dd></div>
        <div><dt>{t("Version")}</dt><dd className="cm-mono">
          {preview.existingVersion ? `${preview.existingVersion} → ${preview.version}` : preview.version}
        </dd></div>
        {preview.author && <div><dt>{t("Author")}</dt><dd>{preview.author}</dd></div>}
        <div><dt>{t("Source")}</dt><dd>
          <span>{preview.sourceType === "github"
            ? preview.sourceKind === "tag" ? t("GitHub tag") : t("GitHub release")
            : t("Local")}</span>
          <span className="cm-mono cm-faint">{preview.sourceDisplay}</span>
        </dd></div>
        {preview.repository && <div><dt>{t("Repository")}</dt><dd>
          <a className="cm-link" href={preview.repository} target="_blank" rel="noreferrer">{preview.repository}</a>
        </dd></div>}
        {preview.pythonRequirements.length > 0 && <div><dt>{t("Python packages")}</dt><dd className="cm-mono">{preview.pythonRequirements.join(", ")}</dd></div>}
        {!preview.hasContract && <div><dt>{t("Contract")}</dt><dd>{t("Will be generated automatically before starting")}</dd></div>}
        {preview.action !== "install" && preview.existingEnabled === false && <div><dt>{t("State")}</dt><dd>{t("Currently disabled; will remain disabled after upgrade")}</dd></div>}
      </dl>
      {preview.compatible && preview.warnings.length > 0 && <div className="cm-preview-warnings">
        {preview.warnings.map((warning, idx) => <p key={idx} className="cm-faint">{warning}</p>)}
      </div>}
      {preview.action === "downgrade" && preview.compatible && <TxCheckbox
        label={t("I understand downgrading may not be compatible with data saved by the newer version")}
        checked={downgradeConfirmed}
        onCheckedChange={setDowngradeConfirmed}
      />}
      {error && <p className="tx-error" role="alert">{error}</p>}
      <TxDetails label={t("Security notice")}>
        {t("Third-party modules run with the same local permissions as TALYX without a sandbox. Only install or upgrade code from trusted sources.")}
      </TxDetails>
    </div>}
  </TxDialog>;
}

/** Secret-redacted runtime & startup log viewer dialog for any installed module. */
export function ModuleLogsDialog({ moduleId, moduleName, open, onOpenChange }: {
  moduleId: string | null;
  moduleName: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const [data, setData] = useState<Platform.ModuleLogsOutput | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  const load = useCallback(async () => {
    if (!moduleId) return;
    setLoading(true);
    setError(null);
    try {
      setData(await readModuleLogs(moduleId, 300));
    } catch (reason) {
      setError(message(reason));
    } finally {
      setLoading(false);
    }
  }, [moduleId]);

  useEffect(() => {
    if (open && moduleId) void load();
    else { setData(null); setError(null); setCopied(false); }
  }, [open, moduleId, load]);

  const copyAll = async () => {
    if (!data) return;
    const text = data.lines.map(line => `${line.ts}  ${line.text}`).join("\n");
    if (await copyTextToClipboard(text)) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    }
  };

  return <TxDialog open={open} onOpenChange={onOpenChange} size="wide" title={t("{name} logs", { name: moduleName })} footer={<>
    <TxButton size="sm" disabled={loading || !data?.lines.length} onClick={() => void copyAll()}>
      <TxIcon name={copied ? "check" : "copy"} />{copied ? t("Copied") : t("Copy")}
    </TxButton>
    <TxButton size="sm" loading={loading} onClick={() => void load()}><TxIcon name="refresh" />{t("Refresh")}</TxButton>
    <TxButton variant="primary" size="sm" onClick={() => onOpenChange(false)}>{t("Close")}</TxButton>
  </>}>
    <div className="cm-logs-body">
      {error && <p className="tx-error" role="alert">{error}</p>}
      {data && (data.truncatedLines > 0 || data.truncatedChars) && <p className="cm-faint cm-logs-meta">
        {t("Showing the latest {shown} of {total} lines (older output truncated; secrets redacted).", {
          shown: data.lines.length,
          total: data.totalLines,
        })}
      </p>}
      {data && data.lines.length === 0 && <p className="cm-faint">{t("No log output recorded yet.")}</p>}
      {data && data.lines.length > 0 && <pre className="cm-code cm-logs-pre"><code>
        {data.lines.map(line => `${line.ts}  ${line.text}`).join("\n")}
      </code></pre>}
    </div>
  </TxDialog>;
}
