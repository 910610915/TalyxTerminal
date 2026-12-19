import { t } from "./i18n";
import { useEffect, useLayoutEffect, type MutableRefObject, useMemo, useRef, useState } from "react";
import { TxAlert, TxButton, TxDetails, TxDisclosure, TxIcon, TxSearch, TxSkeleton, TxStatus, TxTooltip } from "@talyx/sdk";
import { openPlatformSettings } from "./PlatformControls";
import { useSavedWorkspaces, workspacesUsing, type ModuleEntry } from "./communityData";
import { InstallDialog, ModuleLogsDialog, StopDialog, useModuleManagement } from "./communityManage";
import { Linked, Tile, failureLine, matches } from "./communityParts";

/* Installed: every module on this computer. A narrow list on the left (the ones that couldn't start first),
   the picked module on the right: what is wrong with it, its version, updates, logs, what it adds, and managing it. */

export function Installed({ modules, error, onChanged, focus, backRef }: {
  backRef?: MutableRefObject<(() => boolean) | null>;
  modules: ModuleEntry[] | null;
  error: string | null;
  onChanged: () => void;
  focus: string | null;
}) {
  const [query, setQuery] = useState("");
  const ordered = useMemo(() => [...modules ?? []].sort((a, b) =>
    Number(b.state === "failed") - Number(a.state === "failed") || a.name.localeCompare(b.name)), [modules]);
  const [picked, setPicked] = useState<string | null>(focus);
  const [installModal, setInstallModal] = useState<{ open: boolean; initialSource?: string | null; expectedModuleId?: string | null }>({ open: false });
  const [logsModal, setLogsModal] = useState<{ id: string; name: string } | null>(null);
  const manage = useModuleManagement(onChanged, setPicked);
  const list = useRef<HTMLDivElement>(null);
  const saved = useSavedWorkspaces(modules);
  const shown = ordered.filter(item => matches(query, item.name, item.author ?? (item.official ? "TALYX" : "Third-party")));
  const current = ordered.find(item => item.id === picked) ?? ordered[0] ?? null;
  const hasExternal = ordered.some(item => !item.official);

  const trail = useRef<string[]>([]);
  useLayoutEffect(() => {
    if (!backRef) return;
    backRef.current = () => {
      while (trail.current.length) {
        const id = trail.current.pop()!;
        if (current?.id !== id && ordered.some(item => item.id === id)) { setPicked(id); return true; }
      }
      if (query) { setQuery(""); return true; }
      return false;
    };
    return () => { backRef.current = null; };
  });

  // The module the logo pointed at is in view in the list.
  useEffect(() => {
    list.current?.querySelector(`[data-module="${CSS.escape(current?.id ?? "")}"]`)?.scrollIntoView({ block: "nearest" });
  }, [current?.id]);

  return <div className="cm-installed">
    <aside className="cm-mods" aria-label={t("Installed modules")}>
      <div className="cm-mods-tools">
        <div className="cm-mods-tool-row">
          <TxButton className="cm-mods-file" onClick={() => setInstallModal({ open: true })}><TxIcon name="download-box" />{t("Install module…")}</TxButton>
          {hasExternal && <TxTooltip label={t("Check external modules for updates")}>
            <TxButton size="sm" loading={manage.checkingUpdates} onClick={() => void manage.checkUpdates()} aria-label={t("Check updates")}>
              <TxIcon name="refresh" />
            </TxButton>
          </TxTooltip>}
        </div>
        <TxSearch value={query} onValueChange={setQuery} aria-label={t("Search installed")} placeholder={t("Search installed")} />
      </div>
      <div className="cm-mods-list" role="listbox" aria-label={t("Modules")} ref={list}>
        {modules === null && !error && Array.from({ length: 6 }, (_, index) => <div key={index} className="cm-mod-row cm-mod-skeleton" aria-hidden="true">
          <TxSkeleton width="60%" />
        </div>)}
        {shown.map(item => <TxButton key={item.id} variant="row" role="option" data-module={item.id} className="cm-mod-row"
          aria-selected={item.id === current?.id} onClick={() => {
            if (current && current.id !== item.id) trail.current = [...trail.current.slice(-39), current.id];
            setPicked(item.id);
          }}>
          <Tile module={item.id} />
          <span className="cm-mod-name">{item.name}</span>
          {item.state === "failed" && <span className="cm-dot" role="img" aria-label={t("Couldn't start")} />}
          {item.sourceInfo?.hasUpdate && item.sourceInfo.latestVersion && <span className="cm-mod-update-hint">↑ {item.sourceInfo.latestVersion}</span>}
          <span className="cm-mod-version">{item.state === "disabled" ? t("Disabled") : item.version}</span>
        </TxButton>)}
        {modules !== null && !shown.length && query.trim() && <div className="cm-nothing">{t("No module matches “{query}”", { query: query.trim() })}</div>}
      </div>
    </aside>

    {error && !modules && <section className="cm-mod" aria-label={t("Modules unavailable")}>
      <TxAlert title={t("The module list couldn't be read")} actions={<TxButton size="sm" onClick={onChanged}><TxIcon name="refresh" />{t("Retry")}</TxButton>}>{error}</TxAlert>
    </section>}

    {current && <ModuleDetail
      key={current.id}
      item={current}
      used={workspacesUsing(saved, current.id)}
      manage={manage}
      onOpenUpgrade={(initialSource?: string | null) => setInstallModal({ open: true, initialSource: initialSource ?? null, expectedModuleId: current.id })}
      onOpenLogs={() => setLogsModal({ id: current.id, name: current.name })}
    />}

    <StopDialog stopping={manage.stopping} busy={manage.busy !== null} onCancel={() => manage.setStopping(null)} onConfirm={() => void manage.stop()} />
    <InstallDialog
      open={installModal.open}
      onOpenChange={open => setInstallModal(prev => open ? { ...prev, open: true } : { open: false })}
      initialSource={installModal.initialSource}
      expectedModuleId={installModal.expectedModuleId}
      onInstalled={id => { onChanged(); setPicked(id); setQuery(""); }}
    />
    <ModuleLogsDialog
      open={logsModal !== null}
      moduleId={logsModal?.id ?? null}
      moduleName={logsModal?.name ?? ""}
      onOpenChange={open => { if (!open) setLogsModal(null); }}
    />
  </div>;
}

/** A button that can't be used while other modules need this one; the tooltip names them. */
function NeededBy({ item, children }: { item: ModuleEntry; children: React.ReactElement }) {
  if (!item.dependents.length) return children;
  return <TxTooltip label={t("Needed by {join}", { join: item.dependents.join(", ") })}><span className="talyx-tip-target" tabIndex={0}>{children}</span></TxTooltip>;
}

function ModuleDetail({ item, used, manage, onOpenUpgrade, onOpenLogs }: {
  item: ModuleEntry;
  used: number;
  manage: ReturnType<typeof useModuleManagement>;
  onOpenUpgrade: (initialSource?: string | null) => void;
  onOpenLogs: () => void;
}) {
  const busy = manage.busy !== null, mine = manage.busy === item.id;
  const sourceInfo = item.sourceInfo;
  const repoUrl = item.repository ?? (sourceInfo?.repo ? `https://github.com/${sourceInfo.repo}` : null);
  return <section className="cm-mod" aria-label={item.name}>
    {item.state === "failed" && <TxAlert title={t("{name} couldn't start", { name: item.name })} actions={<>
      <TxButton size="sm" variant="primary" loading={mine} disabled={busy} onClick={() => void manage.retry(item)}>{t("Retry")}</TxButton>
      {item.reason && item.reason !== failureLine(item.reason) && <TxDetails label={t("Full output")}>{item.reason}</TxDetails>}</>}>
      {item.reason && failureLine(item.reason)}
    </TxAlert>}

    {!item.official && sourceInfo?.hasUpdate && sourceInfo.latestVersion && <div className="cm-update">
      <div className="cm-update-head">
        <strong>{t("Update available: {current} → {latest}", { current: item.version, latest: sourceInfo.latestVersion })}</strong>
        {sourceInfo.latestUrl && <a className="cm-link" href={sourceInfo.latestUrl} target="_blank" rel="noreferrer">{t("Release page")}</a>}
        <TxButton size="sm" variant="primary" disabled={busy} onClick={() => onOpenUpgrade(sourceInfo.repo ?? repoUrl)}>{t("Upgrade…")}</TxButton>
      </div>
    </div>}

    <header className="cm-mod-head">
      <Tile module={item.id} size="lg" />
      <div className="cm-item-title">
        <h1>{item.name}</h1>
        <div className="cm-item-meta">
          {item.official
            ? <span className="cm-author">TALYX<TxIcon name="verified" /></span>
            : <span>{item.author ?? t("Third-party")}</span>}
          <span className="cm-mono">{item.version}</span>
          {item.state === "starting" && <TxStatus tone="busy" label={t("Starting")} />}
          {item.state === "disabled" && <TxStatus tone="off" label={t("Disabled")} />}
        </div>
      </div>
      <div className="cm-item-actions">
        {item.settings && item.enabled && <TxButton onClick={() => openPlatformSettings(item.settings!)}><TxIcon name="settings" />{t("Settings")}</TxButton>}
        <TxButton onClick={onOpenLogs}><TxIcon name="terminal" />{t("Logs")}</TxButton>
        {!item.official && <TxButton disabled={busy} onClick={() => onOpenUpgrade(null)}><TxIcon name="download-box" />{t("Upgrade…")}</TxButton>}
        {item.readable && (item.enabled
          ? <>
            <TxButton loading={mine} disabled={busy} onClick={() => void manage.reload(item)}><TxIcon name="refresh" />{t("Reload")}</TxButton>
            {!item.official && <NeededBy item={item}><TxButton disabled={busy || item.dependents.length > 0} onClick={() => void manage.askStop(item, "disable")}>{t("Disable…")}</TxButton></NeededBy>}
          </>
          : <TxButton variant="primary" loading={mine} disabled={busy} onClick={() => void manage.enable(item)}>{t("Enable")}</TxButton>)}
        {!item.official && <NeededBy item={item}>
          <TxButton disabled={busy || item.dependents.length > 0} onClick={() => void manage.askStop(item, "uninstall")}><TxIcon name="trash" />{t("Uninstall…")}</TxButton>
        </NeededBy>}
      </div>
    </header>
    {item.summary && <p className="cm-mod-summary"><Linked text={item.summary} /></p>}

    <section className="cm-mod-section" aria-label={t("Panels")}>
      <h2>{t("Panels")}<span className="cm-count">{item.panels.length || ""}</span></h2>
      {item.panels.length
        ? <div className="cm-chips">{item.panels.map(panel => <span key={panel} className="cm-chip"><TxIcon name="columns" />{panel}</span>)}</div>
        : <p className="cm-faint">{t("None")}</p>}
    </section>

    <section className="cm-mod-section" aria-label={t("Use")}>
      <h2>{t("On this computer")}</h2>
      <dl className="cm-facts cm-facts-wide">
        {!item.official && <div><dt>{t("Source")}</dt><dd>
          {sourceInfo?.sourceType === "github"
            ? `${sourceInfo.sourceKind === "tag" ? t("GitHub tag") : t("GitHub release")} · ${sourceInfo.repo ?? ""}${sourceInfo.installedRef ? ` (${sourceInfo.installedRef})` : ""}`
            : t("Local")}
          {repoUrl && <TxButton size="sm" variant="quiet" loading={manage.checkingUpdates} onClick={() => void manage.checkUpdates(item.id)}>{t("Check updates")}</TxButton>}
        </dd></div>}
        {item.author && <div><dt>{t("Author")}</dt><dd>{item.author}</dd></div>}
        {item.homepage && <div><dt>{t("Homepage")}</dt><dd><a className="cm-link" href={item.homepage} target="_blank" rel="noreferrer">{item.homepage}</a></dd></div>}
        {repoUrl && <div><dt>{t("Repository")}</dt><dd><a className="cm-link" href={repoUrl} target="_blank" rel="noreferrer">{repoUrl}</a></dd></div>}
        {item.minPlatformVersion && <div><dt>{t("Minimum TALYX")}</dt><dd className="cm-mono">{item.minPlatformVersion}</dd></div>}
        {item.requires.length > 0 && <div><dt>{t("Needs")}</dt><dd>{item.requires.join(", ")}</dd></div>}
        <div><dt>{t("Used in")}</dt><dd>{used ? used === 1 ? t("1 saved workspace") : t("{used} saved workspaces", { used }) : t("No saved workspace")}</dd></div>
      </dl>
    </section>

    <section className="cm-mod-section" aria-label={t("AI actions")}>
      {item.actions.length > 0
        ? <TxDisclosure
          className="cm-actions-disclosure"
          label={<><span className="cm-actions-label">{t("AI actions")}</span><span className="cm-count">{item.actions.length}</span></>}
        >
          <div className="cm-actions">{item.actions.map(action => <div key={action.name} className="cm-action">
            <code>{action.name}</code>
            <span>{action.title}</span>
          </div>)}</div>
        </TxDisclosure>
        : <>
          <h2>{t("AI actions")}</h2>
          <p className="cm-faint">{t("None")}</p>
        </>}
    </section>
  </section>;
}
