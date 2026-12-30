import { t } from "./i18n";
import { type ReactNode, useEffect, useMemo, useRef, useState } from "react";
import { formatShortcut, TxButton, TxDialog, TxField, TxIcon, TxInput, TxSearch, type IconName } from "@talyx/sdk";

import { ShellTopBar } from "./ShellTopBar";
import { below, ShellNameDialog, WorkspaceMenu, WorkspaceTabMenu } from "./ShellMenus";
import { ModuleIcon } from "./ModuleIcon";
import type { ShellAttention, ShellModuleChoice, ShellWorkspaceTab } from "./shellChrome";
import { stopWorkspaceAI } from "./workspaceActivityData";
import { openPlatformSettings } from "./PlatformControls";
import { platformRuntime } from "../kernel/runtime";

type NameMode = "save" | "rename" | null;

interface WorkspaceCommandHeaderProps {
  tabs: ShellWorkspaceTab[];
  attention: ShellAttention[];
  settingsAlert: boolean;
  modules: ShellModuleChoice[];
  onCommunity: () => void;
  onFault: (item: ShellAttention) => void;
  addWorkspace?: ReactNode;
  onOpenLauncher: () => void;
  workspaceId: string;
  onSelectWorkspace: (tab: ShellWorkspaceTab) => void;
  onReorderWorkspaces?: (workspaceIds: string[]) => void;
  onOpenNewWindow: () => void;
  onCloseWorkspace: () => void;
  onOpenTabInNewWindow: (tab: ShellWorkspaceTab) => void;
  onCloseTab: (tab: ShellWorkspaceTab) => void;
  onError: (message: string) => void;
  onNotice: (message: string) => void;
  name: string;
  saving: boolean;
  autoSave: boolean;
  onToggleAutoSave: () => void;
  savedAt: string | null;
  canDuplicate: boolean;
  duplicateBusy: boolean;
  onDuplicate: () => void;
  nameMode: NameMode;
  nameInput: string;
  nameBusy?: boolean;
  nameError?: string | null;
  onBack: () => void;
  onNavigateBack?: () => void;
  /** Opens the module picker under the given element (the workspace's tab when none). */
  onAddModule: (anchor?: HTMLElement | null) => void;
  onAddModuleKind: (module: ShellModuleChoice) => void;
  onSave: () => void;
  onStartRename: () => void;
  onNameInput: (value: string) => void;
  onCommitName: () => void;
  onCancelName: () => void;
}

/* ── Ctrl+K ─────────────────────────────────────────────────────────────────────────────────── */

interface PaletteCommand { id: string; group: string; label: string; icon?: IconName; module?: string; shortcut?: string; keywords?: string; run: () => void }

/** Every shell action by name, in a library dialog. Modules add theirs through declarations later; nothing here is
    written for one module. */
function CommandPalette({ commands }: { commands: PaletteCommand[] }) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [active, setActive] = useState(0);
  const list = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const toggle = (event: KeyboardEvent) => {
      if ((event.ctrlKey || event.metaKey) && !event.altKey && event.key.toLowerCase() === "k") { event.preventDefault(); setOpen(value => !value); }
    };
    window.addEventListener("keydown", toggle, true);
    return () => window.removeEventListener("keydown", toggle, true);
  }, []);
  useEffect(() => { if (!open) { setQuery(""); setActive(0); } }, [open]);
  const shown = useMemo(() => {
    const words = query.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
    return commands.filter(command => words.every(word => `${command.label} ${command.group} ${command.keywords ?? ""}`.toLocaleLowerCase().includes(word)));
  }, [commands, query]);
  useEffect(() => setActive(0), [query]);
  useEffect(() => { list.current?.querySelector<HTMLElement>("[aria-selected='true']")?.scrollIntoView({ block: "nearest" }); }, [active]);
  const run = (command: PaletteCommand | undefined) => { if (!command) return; setOpen(false); window.setTimeout(command.run, 0); };
  return <TxDialog open={open} onOpenChange={setOpen} title="" label={t("Commands")} className="talyx-palette" footer={<></>}>
    <TxSearch value={query} onValueChange={setQuery} placeholder={t("Search commands and workspaces")} aria-label={t("Search commands")} autoFocus
      onKeyDown={event => {
        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
          event.preventDefault();
          setActive(value => (value + (event.key === "ArrowDown" ? 1 : -1) + shown.length) % Math.max(1, shown.length));
        } else if (event.key === "Enter") { event.preventDefault(); run(shown[active]); }
      }} />
    <div ref={list} className="talyx-palette-list" role="listbox" aria-label={t("Commands")}>
      {shown.length === 0 && <div className="talyx-palette-none">{t("Nothing matches “{query}”.", { query: query.trim() })}</div>}
      {shown.map((command, index) => <PaletteRow key={command.id} command={command} heading={index === 0 || shown[index - 1].group !== command.group}
        active={index === active} onHover={() => setActive(index)} onRun={() => run(command)} />)}
    </div>
  </TxDialog>;
}

function PaletteRow({ command, heading, active, onHover, onRun }: { command: PaletteCommand; heading: boolean; active: boolean; onHover: () => void; onRun: () => void }) {
  return <>
    {heading && <div className="talyx-palette-group" role="presentation">{command.group}</div>}
    <TxButton variant="row" role="option" aria-selected={active} tabIndex={-1} onMouseMove={onHover} onClick={onRun}>
      {command.module ? <ModuleIcon module={command.module} /> : command.icon && <TxIcon name={command.icon} />}
      <span className="talyx-palette-name">{command.label}</span>
      {command.shortcut && <kbd>{command.shortcut}</kbd>}
    </TxButton>
  </>;
}

/* ── The workspace's folder ────────────────────────────────────────────────────────────────── */

function FolderDialog({ workspaceId, name, onClose }: { workspaceId: string; name: string; onClose: () => void }) {
  const [path, setPath] = useState<string | null>(null), [next, setNext] = useState(""), [error, setError] = useState<string | null>(null), [saving, setSaving] = useState(false);
  useEffect(() => {
    platformRuntime().platform["workspace.folder"]({ workspaceId }).then(value => { setPath(value.path); setNext(value.path); }).catch(failure => setError(String(failure)));
  }, [workspaceId]);
  const save = async () => {
    setSaving(true); setError(null);
    try { await platformRuntime().platform["workspace.set_folder"]({ workspaceId, path: next.trim() }); onClose(); }
    catch (failure) { setError(failure instanceof Error ? failure.message : String(failure)); }
    finally { setSaving(false); }
  };
  return <TxDialog open onOpenChange={value => { if (!value) onClose(); }} title={t("{name} folder", { name })} className="talyx-shell-dialog" footer={<>
    <TxButton onClick={onClose}>{t("Cancel")}</TxButton>
    <TxButton variant="primary" loading={saving} disabled={!next.trim() || next.trim() === path} onClick={() => void save()}>{t("Use this folder")}</TxButton>
  </>}>
    <TxField label={t("Folder")} error={error ?? undefined}>
      <TxInput className="talyx-mono-input" spellCheck={false} value={next} disabled={path === null} onChange={event => setNext(event.target.value)} />
    </TxField>
  </TxDialog>;
}

export default function WorkspaceCommandHeader(props: WorkspaceCommandHeaderProps) {
  const { name, saving, workspaceId, onError, onNotice } = props;
  const latest = useRef(props);
  latest.current = props;
  const [folder, setFolder] = useState(false);
  const [menu, setMenu] = useState<{ x: number; y: number } | null>(null);
  const [tabMenu, setTabMenu] = useState<{ tab: ShellWorkspaceTab; x: number; y: number } | null>(null);
  const tabAnchor = () => document.querySelector<HTMLElement>(".talyx-ws-tab[aria-pressed='true']");
  const stopAiWork = () => {
    void stopWorkspaceAI(workspaceId).then(() => onNotice(t("AI work in this workspace stopped"))).catch(error => onError(String(error)));
  };

  const tabKey = props.tabs.map(tab => `${tab.id}:${tab.name}`).join("|");
  const moduleKey = props.modules.map(item => `${item.kind}:${item.failed}`).join("|");
  const commands = useMemo((): PaletteCommand[] => {
    const call = (pick: (value: WorkspaceCommandHeaderProps) => void) => () => pick(latest.current);
    const current = latest.current;
    return [
      { id: "save", group: t("This workspace"), label: t("Save"), icon: "download", shortcut: formatShortcut("Ctrl S"), run: call(value => value.onSave()) },
      { id: "rename", group: t("This workspace"), label: t("Rename…"), icon: "edit", keywords: "name", run: call(value => value.onStartRename()) },
      ...(current.canDuplicate ? [{ id: "duplicate", group: t("This workspace"), label: t("Duplicate"), icon: "copy" as IconName, keywords: "copy clone", run: call(value => value.onDuplicate()) }] : []),
      { id: "folder", group: t("This workspace"), label: t("Folder…"), icon: "folder", run: () => setFolder(true) },
      { id: "window", group: t("This workspace"), label: t("Open in new window"), icon: "external", keywords: "screen monitor", run: call(value => value.onOpenNewWindow()) },
      { id: "close", group: t("This workspace"), label: t("Close workspace"), icon: "close", run: call(value => value.onCloseWorkspace()) },
      ...current.modules.filter(item => !item.failed).map(item => ({
        id: `add.${item.kind}`, group: t("Add module"), label: item.name, module: item.kind, keywords: "add module panel", run: call(value => value.onAddModuleKind(item)),
      })),
      ...current.tabs.filter(tab => tab.id !== current.workspaceId).map(tab => ({
        id: `go.${tab.id}`, group: t("Workspaces"), label: tab.name, icon: "grid" as IconName, keywords: "switch workspace", run: call(value => value.onSelectWorkspace(tab)),
      })),
      { id: "launcher", group: t("Workspaces"), label: t("New or saved workspace…"), icon: "plus", keywords: "open saved new", run: call(value => value.onOpenLauncher()) },
      { id: "home", group: t("Go to"), label: t("Home"), icon: "arrow-left", run: call(value => value.onBack()) },
      { id: "community", group: t("Go to"), label: t("Community"), icon: "globe", keywords: "modules install discover", run: call(value => value.onCommunity()) },
      { id: "settings", group: t("Go to"), label: t("Settings"), icon: "settings", keywords: "preferences options", run: () => openPlatformSettings() },
      { id: "external-signals", group: t("Go to"), label: t("External signals"), icon: "settings", keywords: "signals webhook websocket sse", run: () => openPlatformSettings("external_signals") },
      { id: "external-ai", group: t("Go to"), label: t("External AI"), icon: "settings", keywords: "mcp ai claude codex", run: () => openPlatformSettings("external_ai") },
    ];
  }, [tabKey, moduleKey, props.canDuplicate]);

  return (
    <>
      <ShellTopBar
        tabs={props.tabs}
        currentId={workspaceId}
        attention={props.attention}
        settingsAlert={props.settingsAlert}
        onNavigateBack={props.onNavigateBack}
        onHome={props.onBack}
        onCommunity={props.onCommunity}
        onFault={props.onFault}
        onSelectWorkspace={props.onSelectWorkspace}
        onReorderWorkspaces={props.onReorderWorkspaces}
        onWorkspaceMenu={anchor => { setTabMenu(null); setMenu(below(anchor)); }}
        onWorkspaceContextMenu={(tab, point) => {
          if (tab.id === workspaceId) {
            setTabMenu(null);
            setMenu(point);
          } else {
            setMenu(null);
            setTabMenu({ tab, ...point });
          }
        }}
        onCloseWorkspaceTab={props.onCloseTab}
        addWorkspace={props.addWorkspace}
      />
      <WorkspaceMenu name={name} point={menu} onOpenChange={open => { if (!open) setMenu(null); }} actions={{
        saveBusy: saving,
        autoSave: props.autoSave,
        onToggleAutoSave: props.onToggleAutoSave,
        savedAt: props.savedAt,
        canDuplicate: props.canDuplicate,
        duplicateBusy: props.duplicateBusy,
        onDuplicate: props.onDuplicate,
        aiWork: props.tabs.find(tab => tab.id === workspaceId)?.aiWork ?? 0,
        onStopAiWork: stopAiWork,
        // Opened only after the menu has closed and handed focus back to the capsule (a task the menu queues as it
        // goes); opened sooner, that focus lands outside the picker and dismisses it.
        onAddModule: () => { const anchor = tabAnchor(); window.setTimeout(() => window.setTimeout(() => latest.current.onAddModule(anchor), 0), 0); },
        onSave: props.onSave,
        onRename: props.onStartRename,
        onFolder: () => setFolder(true),
        onOpenNewWindow: props.onOpenNewWindow,
        onClose: props.onCloseWorkspace,
      }} />
      {(() => {
        const liveTab = tabMenu ? props.tabs.find(tab => tab.id === tabMenu.tab.id) ?? null : null;
        return <WorkspaceTabMenu
          tab={liveTab}
          point={liveTab && tabMenu ? { x: tabMenu.x, y: tabMenu.y } : null}
          onOpenChange={open => { if (!open) setTabMenu(null); }}
          onSelect={() => { if (liveTab) props.onSelectWorkspace(liveTab); }}
          onOpenNewWindow={() => { if (liveTab) props.onOpenTabInNewWindow(liveTab); }}
          onClose={() => { if (liveTab) props.onCloseTab(liveTab); }}
        />;
      })()}
      <ShellNameDialog open={props.nameMode !== null} mode={props.nameMode ?? "save"} value={props.nameInput} busy={saving || props.nameBusy}
        error={props.nameError} onValue={props.onNameInput} onCancel={props.onCancelName} onCommit={props.onCommitName} />
      {folder && <FolderDialog workspaceId={workspaceId} name={name} onClose={() => setFolder(false)} />}
      <CommandPalette commands={commands} />
    </>
  );
}
