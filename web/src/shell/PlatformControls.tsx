import { useCallback, useEffect, useRef, useState } from "react";
import {
  ModuleView, TxButton, TxEmpty, TxIconButton, TxRoot, TxRow, TxSegmented, TxSettingsGroup, TxSettingsNote,
  TxSettingsPage, TxDialog, TxToastProvider, TxTooltip, TxTooltipProvider, intlLocale, translator,
  type Json,
} from "@talyx/sdk";
import { platformRuntime } from "../kernel/runtime";
import { DeclaredSettings, declaredSettings } from "./DeclaredSettings";
import { workspaceFrameId, workspaceWindowCommand } from "./workspaceWindows";
import { NotificationsSection } from "./NotificationSettings";
import { copyTextToClipboard } from "./clipboard";
import { ExternalSignalsSection } from "./ExternalSignalsSettings";
import { MigrationGroup } from "./MigrationSettings";
import { hasSignalPortConflictAlert } from "./shellChrome";
import { t } from "./i18n";
import { VersionGroup } from "./UpdateNotice";
import type { TalyxDesktop } from "../../../host/desktop/preload";
import type { Platform } from "@talyx/sdk";
import "./PlatformUi.css";
type ExternalStatus = Platform.ExternalStatus;
type SignalListenerStatus = Platform.SignalListenerStatus;
type PlatformTypes = Platform.ContractTypes;

/** Opens or closes settings from platform events (`talyx:settings` / `talyx:settings-close`). */
function useSettingsRequest(onOpen: (section: string | null) => void, onClose: () => void) {
  useEffect(() => {
    const show = (event: Event) => {
      const detail = (event as CustomEvent<unknown>).detail;
      onOpen(typeof detail === "string" ? detail : null);
    };
    window.addEventListener("talyx:settings", show);
    window.addEventListener("talyx:settings-close", onClose);
    return () => {
      window.removeEventListener("talyx:settings", show);
      window.removeEventListener("talyx:settings-close", onClose);
    };
  }, [onOpen, onClose]);
}

function useKernelChange() {
  const kernel = platformRuntime().kernel;
  const [, redraw] = useState(0);
  useEffect(() => kernel.change.watch(redraw), [kernel]);
  return kernel;
}

/** The desktop API is installed on the top window; workspace frames use it from there. */
function useDesktop(): TalyxDesktop | undefined {
  const host = window.top!;
  const [desktop, setDesktop] = useState(() => host.talyxDesktop);
  useEffect(() => {
    const ready = () => setDesktop(host.talyxDesktop);
    host.addEventListener("talyx-desktop-ready", ready);
    ready();
    return () => host.removeEventListener("talyx-desktop-ready", ready);
  }, [host]);
  return desktop;
}

/** Something a module reports that the user should see: a broken module or a status item at warn or error.
    Modules that couldn't start light the logo and are handled in Community, Installed. */
type Attention = { key: string; title: string; text: string; diagnostic?: string; error: boolean; action?: { run: () => Promise<unknown>; label: string } };

export function attentionItems(): Attention[] {
  const runtime = platformRuntime(), kernel = runtime.kernel;
  const names = new Map([...kernel.definitions.values()].map(item => [item.id, item.name]));
  const broken: Attention[] = [...kernel.definitions.values(), ...runtime.unreadable]
    .filter(item => item.id !== "platform" && item.enabled && (item.state === "failed" || runtime.faults.has(item.id) && !kernel.modules.get(item.id)?.ready))
    .map(item => ({ key: `module:${item.id}`, title: "", diagnostic: item.problem ?? runtime.faults.get(item.id), text: t("{Module} can't start", { Module: translator(item.id)(item.name) }),
      error: true, action: { label: t("Retry"), run: () => runtime.retry(item.id) } }));
  const platformFaults: Attention[] = [...runtime.faults.entries()]
    .filter(([owner]) => !names.has(owner))
    .map(([owner, text]) => ({ key: `fault:${owner}`, title: "", text: t("That didn't go through"), diagnostic: text, error: true }));
  const reported: Attention[] = kernel.contributions<PlatformTypes["point:status_item"]>("platform.status_item").flatMap(item => {
    const key = `${item.moduleId}.${item.id}`;
    const value = kernel.statusValues.get(key);
    if (!value || value.visible === false || (value.level !== "warn" && value.level !== "error")) return [];
    const { title, action } = item.descriptor;
    // A status item's tooltip starts with what its action does ("Retry cleanup", "Data sources").
    return [{ key, title: translator(item.moduleId)(title), text: value.text || t("Needs attention"), diagnostic: value.tooltip?.split("\n").slice(1).join("\n"), error: value.level === "error",
      action: action ? { run: () => kernel.call("platform", action, {}), label: value.tooltip?.split("\n")[0] || t("Retry") } : undefined }];
  });
  return [...broken, ...platformFaults, ...reported];
}

type NavItem = { key: string; title: string };
type NavGroup = { key: string; label: string | null; items: NavItem[] };

/** Real problems the platform or a module reports, with the module's own fix. Shown only while there are any. */
function AttentionGroup({ items }: { items: Attention[] }) {
  const [pending, setPending] = useState<string | null>(null);
  const [failed, setFailed] = useState<{ key: string; message: string } | null>(null);
  const [expanded, setExpanded] = useState(false);
  if (!items.length) return null;
  const ordered = [...items].sort((a,b) => Number(b.error) - Number(a.error));
  return <TxSettingsGroup title={t("Needs attention")} className="talyx-settings-attention" aria-label={t("Needs attention")}>
    {(expanded ? ordered : ordered.slice(0, 1)).map((item, i) => <TxRow key={item.key} tone={item.error ? "failed" : "default"}
      title={<span title={failed?.key === item.key ? failed.message : item.diagnostic ?? item.title}>{item.text}</span>}>
      {item.action && <TxButton size="sm" disabled={pending !== null} aria-busy={pending === item.key || undefined}
        onClick={async () => {
          setPending(item.key); setFailed(null);
          try { await item.action!.run(); }
          catch (reason) { setFailed({ key: item.key, message: reason instanceof Error ? reason.message : String(reason) }); }
          finally { setPending(null); }
        }}>{item.action.label}</TxButton>}
      {i === 0 && items.length > 1 && <TxButton variant="quiet" size="sm" aria-expanded={expanded}
        onClick={() => setExpanded(value => !value)}>+{items.length - 1}</TxButton>}
    </TxRow>)}
  </TxSettingsGroup>;
}

/** General: what needs attention, then the platform's declared settings (up color, sign-in startup,
    keep-awake), in the global layer or one workspace's. */
function GeneralSection({
  attention,
  workspaceId,
  autoOpenImport,
  onAutoOpenImportHandled,
}: {
  attention: Attention[];
  workspaceId: string;
  autoOpenImport?: boolean;
  onAutoOpenImportHandled?: () => void;
}) {
  const [pacProblem, setPacProblem] = useState(false);
  const [signalStatus, setSignalStatus] = useState<SignalListenerStatus | null>(null);
  useEffect(() => {
    if (workspaceId !== "global") return;
    let live = true;
    let closeSub: (() => Promise<void>) | null = null;
    const runtime = platformRuntime();
    const read = () => {
      const platform = runtime.platform;
      void platform["network.pac_problem"]({}).then(problem => {
        if (live) setPacProblem(problem);
      }).catch(() => undefined);
      void platform["signals.status"]({}).then(status => {
        if (live) setSignalStatus(status);
      }).catch(() => undefined);
    };
    read();
    window.addEventListener("focus", read);
    void runtime.bridge.subscribe("platform.signals.changes", {}, () => {
      read();
    }).then(
      sub => {
        if (!live) void sub.close();
        else closeSub = sub.close;
      },
      () => undefined,
    );
    return () => {
      live = false;
      window.removeEventListener("focus", read);
      void closeSub?.();
    };
  }, [workspaceId]);
  const signalAttention: Attention[] = signalStatus && hasSignalPortConflictAlert(signalStatus)
    ? [{
      key: "signal-webhook-port",
      title: "",
      text: t("External signal webhook port {port} is unavailable", { port: signalStatus.configuredPort }),
      diagnostic: signalStatus.problem ?? undefined,
      error: true,
      action: {
        label: t("Fix port"),
        run: async () => { openPlatformSettings("external_signals"); },
      },
    }]
    : [];
  const items = [
    ...(pacProblem ? [{ key: "pac", title: "",
      text: t("TALYX can't use this proxy script. Use a system proxy or TUN instead."), error: true }] : []),
    ...signalAttention,
    ...attention,
  ];
  return <TxSettingsPage>
    {workspaceId === "global" && <AttentionGroup items={items} />}
    <DeclaredSettings moduleId="platform" workspaceId={workspaceId} excludeGroups={["Notifications", "Signals"]} />
    {workspaceId === "global" && <MigrationGroup
      autoOpenImport={autoOpenImport}
      onAutoOpenImportHandled={onAutoOpenImportHandled}
    />}
    {workspaceId === "global" && <VersionGroup />}
  </TxSettingsPage>;
}

/** An ISO timestamp formatted relative to now. */
function when(iso: string): string {
  const date = new Date(iso), now = new Date();
  const ago = (now.getTime() - date.getTime()) / 1000;
  if (ago < 60) return t("just now");
  if (ago < 3600) return t("{minutes} min ago", { minutes: Math.floor(ago / 60) });
  const time = date.toLocaleTimeString(intlLocale(), { hour: "2-digit", minute: "2-digit" });
  return date.toDateString() === now.toDateString() ? time : `${date.toLocaleDateString(intlLocale(), { month: "short", day: "numeric" })} ${time}`;
}

type ConnectTab = "http" | "json" | "stdio";

/** External AI: generic MCP connection snippets and active MCP sessions. */
export function ExternalAiSection() {
  const runtime = platformRuntime();
  const [status, setStatus] = useState<ExternalStatus | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);
  const [tab, setTab] = useState<ConnectTab>("http");
  const [copied, setCopied] = useState<string | null>(null);
  const [copyError, setCopyError] = useState<string | null>(null);
  const [disconnecting, setDisconnecting] = useState<string | null>(null);
  const [disconnectError, setDisconnectError] = useState<string | null>(null);
  const copiedTimer = useRef<number | null>(null);
  const live = useRef(true);
  const refreshSeq = useRef(0);

  const refresh = useCallback(async () => {
    const seq = ++refreshSeq.current;
    try {
      const next = await runtime.platform["ai.external_status"]({});
      if (!live.current || seq !== refreshSeq.current) return;
      setStatus(next);
      setStatusError(null);
    } catch (reason) {
      if (!live.current || seq !== refreshSeq.current) return;
      setStatusError(reason instanceof Error ? reason.message : String(reason));
    }
  }, [runtime]);

  useEffect(() => {
    live.current = true;
    void refresh();
    // Sessions update as external apps connect and disconnect; poll while the page is open.
    const timer = window.setInterval(() => void refresh(), 5000);
    return () => {
      live.current = false;
      window.clearInterval(timer);
      if (copiedTimer.current !== null) window.clearTimeout(copiedTimer.current);
    };
  }, [refresh]);

  const copyText = async (key: string, text: string) => {
    const ok = await copyTextToClipboard(text);
    if (!live.current) return;
    if (ok) {
      setCopyError(null);
      setCopied(key);
      if (copiedTimer.current !== null) window.clearTimeout(copiedTimer.current);
      copiedTimer.current = window.setTimeout(() => { if (live.current) setCopied(null); }, 1500);
    } else {
      setCopyError(t("Couldn't copy to clipboard"));
    }
  };

  const disconnect = async (sessionId: string) => {
    setDisconnecting(sessionId);
    setDisconnectError(null);
    try {
      await runtime.platform["ai.external_disconnect"]({ sessionId });
      if (!live.current) return;
      await refresh();
    } catch (reason) {
      if (live.current) setDisconnectError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      if (live.current) setDisconnecting(null);
    }
  };

  const disconnectAll = async () => {
    const ids = status?.sessions.map(item => item.sessionId) ?? [];
    if (!ids.length) return;
    setDisconnecting("__all__");
    setDisconnectError(null);
    try {
      await Promise.all(ids.map(sessionId => runtime.platform["ai.external_disconnect"]({ sessionId })));
      if (!live.current) return;
      await refresh();
    } catch (reason) {
      if (live.current) setDisconnectError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      if (live.current) setDisconnecting(null);
    }
  };

  const snippet = status
    ? tab === "http" ? status.unifiedUrl
    : tab === "json" ? status.jsonConfig
    : status.stdioJsonConfig
    : "";

  return <TxSettingsPage>
    <TxSettingsGroup
      title={t("Connect")}
      detail={t("Add this in your AI client's MCP settings, then confirm a workspace when prompted.")}
      action={<TxSegmented label={t("Format")} size="sm" value={tab} onChange={next => { setTab(next); setCopyError(null); }} options={[
        { value: "http", label: "HTTP" }, // i18n-ignore
        { value: "json", label: "JSON" }, // i18n-ignore
        { value: "stdio", label: "Stdio" }, // i18n-ignore
      ]} />}
    >
      {statusError && <TxSettingsNote tone="error">{t("Couldn't read external AI status. {error}", { error: statusError })}</TxSettingsNote>}
      {copyError && <TxSettingsNote tone="error">{copyError}</TxSettingsNote>}
      {!statusError && !status && <TxSettingsNote>{t("Loading…")}</TxSettingsNote>}
      {status && <div className="talyx-extai-snippet" data-multiline={tab !== "http" || undefined}>
        <pre className="talyx-extai-code"><code>{snippet}</code></pre>
        <TxButton size="sm" onClick={() => void copyText(`tab:${tab}`, snippet)}>
          {copied === `tab:${tab}` ? t("Copied") : t("Copy")}
        </TxButton>
      </div>}
    </TxSettingsGroup>

    <TxSettingsGroup
      title={t("Connected sessions")}
      action={status && status.sessions.length > 1
        ? <TxButton size="sm" loading={disconnecting === "__all__"} disabled={disconnecting !== null} onClick={() => void disconnectAll()}>
            {t("Disconnect all")}
          </TxButton>
        : undefined}
    >
      {disconnectError && <TxSettingsNote tone="error">{disconnectError}</TxSettingsNote>}
      {!statusError && !status && <TxSettingsNote>{t("Loading…")}</TxSettingsNote>}
      {status && status.sessions.length === 0 && <TxEmpty title={t("No active external AI sessions")} />}
      {status && status.sessions.map(session => {
        const workspaceLabel = !session.workspaceId
          ? t("Choose a workspace")
          : session.workspaceOpen
            ? (session.workspaceName ?? t("Untitled"))
            : t("Closed workspace");
        const meta = [
          workspaceLabel,
          ...(session.mode === "locked" ? [t("Locked")] : []),
          when(session.lastActiveAt),
        ].join(" · ");
        return <TxRow key={session.sessionId}
          title={<span title={session.clientVersion ? `${session.client} ${session.clientVersion}` : session.client}>{session.client}</span>}
          detail={meta}>
          <TxButton size="sm" loading={disconnecting === session.sessionId} disabled={disconnecting !== null}
            onClick={() => void disconnect(session.sessionId)}>{t("Disconnect")}</TxButton>
        </TxRow>;
      })}
    </TxSettingsGroup>
  </TxSettingsPage>;
}

/** A module's management page: `key` is moduleId.sectionId, `view` the module's view drawn as the page. */
type Section = { moduleId: string; key: string; title: string; view: string; workspace: boolean };

/** Sections owned and drawn by the platform. Modules moved to Community, Installed. (Made when drawn: the shell's
    files load before the window knows its language.) */
const platformItems = (): Record<string, NavItem> => ({
  general: { key: "general", title: t("General") },
  notifications: { key: "notifications", title: t("Notifications") },
  external_signals: { key: "external_signals", title: t("External signals") },
  external_ai: { key: "external_ai", title: t("External AI") },
});

type Scope = "global" | "workspace";

/** The platform owns one group; each module with declared settings or a management page owns one more. The
    workspace side lists only declared settings: management pages (sources, connections, keys) are global. */
function navigation(sections: Section[], names: Map<string, string>, scope: Scope): { groups: NavGroup[]; titles: Map<string, string> } {
  const titles = new Map<string, string>();
  const platform = platformItems();
  const groups: NavGroup[] = [{ key: "platform", label: t("Platform"), items: scope === "global"
    ? [platform.general, platform.notifications, platform.external_signals, platform.external_ai]
    : [platform.general, platform.notifications, platform.external_signals] }];
  const owned = new Map<string, Section[]>();
  for (const moduleId of [...names.keys()].sort((a, b) => names.get(a)!.localeCompare(names.get(b)!))) {
    if (moduleId !== "platform" && declaredSettings(moduleId).length) owned.set(moduleId, []);
  }
  for (const section of sections) owned.set(section.moduleId, [...owned.get(section.moduleId) ?? [], section]);
  for (const [moduleId, entries] of owned) {
    const items = [
      ...declaredSettings(moduleId).length ? [{ key: `settings:${moduleId}`, title: t("General") }] : [],
      ...entries.filter(section => scope === "global" || section.workspace).map(section => ({ key: section.key, title: section.title })),
    ];
    groups.push({ key: `module:${moduleId}`, label: names.get(moduleId) ?? moduleId, items });
    titles.set(`settings:${moduleId}`, names.get(moduleId) ?? moduleId);
  }
  for (const section of sections) if (!titles.has(section.key)) titles.set(section.key, section.title);
  for (const entry of Object.values(platform)) titles.set(entry.key, entry.title);
  return { groups: groups.filter(group => group.items.length), titles };
}

const slug = (text: string) => text.toLowerCase().replace(/[^a-z0-9]+/g, "-");

/** The workspace this window shows, if any: a workspace frame's own, or the one the top window has in front.
    `undefined` while it is still being read. */
function useCurrentWorkspace(open: boolean): { id: string; name: string } | null | undefined {
  const [workspace, setWorkspace] = useState<{ id: string; name: string } | null | undefined>(undefined);
  useEffect(() => {
    if (!open) return;
    let live = true;
    const read = () => {
      const id = workspaceFrameId() ?? (window.top === window ? new URL(location.href).searchParams.get("workspaceId") : null);
      if (!id) { setWorkspace(null); return; }
      void workspaceWindowCommand({ kind: "list" }).then(records => {
        const name = records.find(record => record.workspaceId === id)?.name ?? t("Untitled");
        if (live) setWorkspace(current => current?.id === id && current.name === name ? current : { id, name });
      }).catch(() => { if (live) setWorkspace(null); });
    };
    read();
    // The workspace frame may still be loading when the window opens with the page.
    const timer = window.setInterval(read, 1500);
    return () => { live = false; window.clearInterval(timer); };
  }, [open]);
  return workspace;
}

function SettingsDialog({
  open,
  onOpenChange,
  selection,
  onSelectionChange,
  requestId,
  autoOpenImport,
  onAutoOpenImportHandled,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  selection: string | null;
  onSelectionChange: (selection: string) => void;
  requestId: number;
  autoOpenImport: boolean;
  onAutoOpenImportHandled: () => void;
}) {
  const kernel = useKernelChange();
  const desktop = useDesktop();
  const [exitError, setExitError] = useState<string | null>(null);
  const [scope, setScope] = useState<Scope>("global");
  const workspace = useCurrentWorkspace(open);
  const attention = attentionItems();
  const sections = kernel.contributions<PlatformTypes["point:settings_section"]>("platform.settings_section").map((item): Section =>
    ({ moduleId: item.moduleId, key: `${item.moduleId}.${item.id}`, title: translator(item.moduleId)(item.descriptor.title), view: `${item.moduleId}.${item.descriptor.view}`,
      workspace: item.descriptor.workspace === true }));
  // Names stay English for finding a module by its name ("my-module"); they are shown translated with its dictionary.
  const names = new Map([...kernel.definitions.values()].map(item => [item.id, item.name]));
  const shownNames = new Map([...names].map(([id, name]) => [id, translator(id)(name)]));
  const { groups, titles } = navigation(sections, shownNames, scope);
  const selected = selection ?? "general";
  // A module id or name ("my-module") opens that module's first section, as Installed links to it.
  const settingsOf = selected.startsWith("settings:") ? selected.slice("settings:".length)
    : [...names.keys()].find(id => id !== "platform" && (id === selected || slug(id) === selected || slug(names.get(id) ?? "") === selected) && declaredSettings(id).length);
  const visibleSections = sections.filter(section => scope === "global" || section.workspace);
  const current = settingsOf ? undefined : visibleSections.find(item => item.key === selected)
    ?? visibleSections.find(item => item.moduleId === selected || slug(item.moduleId) === selected || slug(names.get(item.moduleId) ?? "") === selected);
  const ctx = current ? kernel.modules.get(current.moduleId)?.ctx : undefined;
  const activeKey = current?.key ?? (settingsOf ? `settings:${settingsOf}`
    : scope === "global" && selected in platformItems() ? selected
    : selected === "notifications" || selected === "external_signals" ? selected : "general");
  const heading = titles.get(activeKey)!;
  const layer = scope === "global" ? "global" : workspace?.id;

  const history = useRef<{scope: Scope; key: string}[]>([]);
  useEffect(() => { history.current = []; if (open) setScope("global"); }, [open, requestId]);
  const visit = (nextScope: Scope, key: string) => {
    if (scope === nextScope && activeKey === key) return;
    history.current = [...history.current.slice(-39), {scope, key: activeKey}];
    setScope(nextScope);
    onSelectionChange(key);
  };
  const back = () => {
    const previous = history.current.pop();
    if (!previous) { onOpenChange(false); return; }
    setScope(previous.scope);
    onSelectionChange(previous.key);
  };
  // The window opens with the page in focus (arrow keys scroll it), not with a ring on the first control.
  const pane = useRef<HTMLElement>(null);
  useEffect(() => {
    if (!open) return;
    const timer = window.setTimeout(() => pane.current?.focus({ preventScroll: true }));
    return () => window.clearTimeout(timer);
  }, [open]); // eslint-disable-line react-hooks/exhaustive-deps

  const page = layer === undefined ? null
    : current ? ctx && <ModuleView key={layer} id={current.view} props={current.workspace ? {scope} : {} as Json} context={ctx} />
    : settingsOf ? <TxSettingsPage><DeclaredSettings key={layer} moduleId={settingsOf} workspaceId={layer} /></TxSettingsPage>
    : activeKey === "external_ai" ? <ExternalAiSection />
    : activeKey === "external_signals" ? <ExternalSignalsSection key={layer} workspaceId={layer} onSwitchToGlobal={() => setScope("global")} />
    : activeKey === "notifications" ? <NotificationsSection key={layer} workspaceId={layer} />
    : <GeneralSection
      key={layer}
      attention={attention}
      workspaceId={layer}
      autoOpenImport={autoOpenImport}
      onAutoOpenImportHandled={onAutoOpenImportHandled}
    />;

  return <TxDialog open={open} onOpenChange={onOpenChange} title={t("Settings")} size="wide" className="talyx-settings" footer={<></>}>
    <div className="talyx-settings-layout">
      <nav className="talyx-settings-nav" aria-label={t("Settings sections")}>
        <div className="talyx-settings-nav-title">
          <TxIconButton size="sm" icon="arrow-left" label={t("Back")} onClick={back} /> {t("Settings")}
        </div>
        <div className="talyx-settings-scope">
          <TxSegmented label={t("Scope")} size="sm" value={scope} onChange={next => visit(next, selected)} options={[
            { value: "global", label: t("Global") },
            { value: "workspace", label: t("This workspace") },
          ]} />
        </div>
        {scope === "global" || workspace ? groups.map(group => <div key={group.key} className="talyx-settings-group">
          {group.label && <div className="talyx-settings-group-label">{group.label}</div>}
          {group.items.map(item => <TxButton key={item.key} variant="row" className="talyx-settings-link"
            aria-current={item.key === activeKey ? "page" : undefined} onClick={() => visit(scope, item.key)}>
            <span>{item.title}</span>
          </TxButton>)}
        </div>) : null}
        {desktop && <div className="talyx-settings-nav-foot">
          {exitError && <span className="tx-error" role="alert">{exitError}</span>}
          <TxButton variant="row" className="talyx-settings-link" onClick={() => {
            setExitError(null);
            // Exit takes the tray's path, so running work is listed before anything stops.
            desktop.requestExit().catch(reason => setExitError(t("TALYX could not exit: {reason}", { reason: reason instanceof Error ? reason.message : String(reason) })));
          }}><span>{t("Exit TALYX")}-Fork</span></TxButton>
        </div>}
      </nav>
      <div className="talyx-settings-main">
        {/* Keyed by section so each page opens at its top. */}
        <section key={`${scope}:${activeKey}`} ref={pane} tabIndex={-1} className="talyx-settings-pane" data-settings-section={activeKey}
          data-settings-scope={scope} aria-label={heading}>
          <div className="talyx-settings-page">
            {scope === "global" || workspace
              ? <><header className="talyx-settings-head"><h3 className="talyx-settings-heading">{heading}</h3></header>{page}</>
              : workspace === null && <div className="talyx-settings-blank"><TxEmpty title={t("No workspace is open")} /></div>}
          </div>
        </section>
      </div>
      <TxIconButton className="talyx-settings-close" label={t("Close settings")} icon="close" onClick={() => onOpenChange(false)} />
    </div>
  </TxDialog>;
}

/** Visible module status items declared via `platform.status_item`, rendered in the top bar. */
export function ShellStatusStrip() {
  const kernel = useKernelChange();
  const items = kernel.contributions<PlatformTypes["point:status_item"]>("platform.status_item").flatMap(item => {
    const key = `${item.moduleId}.${item.id}`;
    const value = kernel.statusValues.get(key);
    if (!value || value.visible === false) return [];
    const title = translator(item.moduleId)(item.descriptor.title);
    const label = value.text?.trim() || title;
    const tooltip = value.tooltip ? `${title}: ${value.tooltip}` : title;
    return [{ key, level: value.level, label, tooltip, action: item.descriptor.action }];
  });
  if (!items.length) return null;
  return <div className="talyx-status-strip" role="status" aria-label={t("Module status")}>
    {items.map(item => <TxTooltip key={item.key} label={item.tooltip}>
      <button type="button" className="talyx-status-chip" data-level={item.level} aria-label={item.tooltip}
        onClick={() => {
          if (item.action) void kernel.call("platform", item.action, {}).catch(() => undefined);
          else openPlatformSettings();
        }}>
        <span className="talyx-status-dot" aria-hidden="true" />
        <span className="talyx-status-chip-text">{item.label}</span>
      </button>
    </TxTooltip>)}
  </div>;
}

export function PlatformControls() {
  const [open, setOpen] = useState(false);
  const openRef = useRef(false);
  openRef.current = open;
  const [selection, setSelection] = useState<string | null>(null);
  const [requestId, setRequestId] = useState(0);
  const [autoOpenImport, setAutoOpenImport] = useState(false);
  const openSettings = useCallback((section: string | null) => {
    setSelection(section);
    setRequestId(value => value + 1);
    openRef.current = true;
    setOpen(true);
  }, []);
  const closeSettings = useCallback(() => {
    setAutoOpenImport(false);
    const wasOpen = openRef.current;
    openRef.current = false;
    setOpen(false);
    if (wasOpen) window.dispatchEvent(new CustomEvent("talyx:settings-closed"));
  }, []);
  const clearAutoOpenImport = useCallback(() => setAutoOpenImport(false), []);
  useSettingsRequest(openSettings, closeSettings);
  useEffect(() => {
    const openImport = () => {
      setAutoOpenImport(true);
      openSettings("general");
    };
    window.addEventListener("talyx:migration-open-import", openImport);
    return () => window.removeEventListener("talyx:migration-open-import", openImport);
  }, [openSettings]);
  // The provider lives inside the component so a caller cannot mount the
  // controls without notification support.
  return <TxToastProvider>
    <TxTooltipProvider>
      <TxRoot className="talyx-platform-controls" data-platform-controls="">
        <TxTooltip label={t("Settings")}>
          <TxIconButton label={t("Settings")} icon="settings" onClick={() => openSettings(null)} />
        </TxTooltip>
      </TxRoot>
      <SettingsDialog
        open={open}
        onOpenChange={next => {
          if (!next) {
            closeSettings();
          } else {
            openRef.current = true;
            setOpen(true);
          }
        }}
        selection={selection}
        onSelectionChange={setSelection}
        requestId={requestId}
        autoOpenImport={autoOpenImport}
        onAutoOpenImportHandled={clearAutoOpenImport}
      />
    </TxTooltipProvider>
  </TxToastProvider>;
}

/** Opens settings programmatically, the same path the toolbar button uses. */
export function openPlatformSettings(section?: string): void {
  window.dispatchEvent(new CustomEvent("talyx:settings", { detail: section ?? null }));
}

