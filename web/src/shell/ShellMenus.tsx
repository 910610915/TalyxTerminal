import { intlLocale, translator } from "@talyx/sdk";
import { t } from "./i18n";
import { type ReactNode, useEffect, useMemo, useState } from "react";
import { formatShortcut, TxButton, TxContextMenu, TxDialog, TxField, TxIcon, TxIconButton, TxInput, TxPopover, TxSearch, TxSkeleton, type TxMenuItem } from "@talyx/sdk";
import { platformRuntime } from "../kernel/runtime";
import type { ShellModuleChoice } from "./shellChrome";
import { ModuleIcon } from "./ModuleIcon";
import { modulePreviewUrl, useIsLightTheme } from "./modulePreview";
import { computeEffectivePinned, usePinnedModules } from "./pinnedModules";
import { savedWhen as formatSavedWhen } from "./workspaceSummary";
import "./ShellMenus.css";

/* The shell's own overlays: the workspace menu, the "+" box, the module picker, the empty
   workspace and the dialogs they lead to. Every surface is a component library part; this file only fills them. */

/** Where a menu opened from a control drops: under its left edge. */
export const below = (element: HTMLElement) => {
  const rect = element.getBoundingClientRect();
  return { x: Math.round(rect.left), y: Math.round(rect.bottom + 6) };
};

/* ── The current workspace's menu: actions only ──────────────────────────────────────────────── */

export interface WorkspaceMenuActions {
  saveBusy: boolean;
  autoSave: boolean;
  onToggleAutoSave: () => void;
  savedAt: string | null;
  canDuplicate: boolean;
  duplicateBusy: boolean;
  onDuplicate: () => void;
  /** Work AI started here that is still going; "Stop AI work" shows only while there is some. */
  aiWork: number;
  onStopAiWork: () => void;
  onAddModule: () => void;
  onSave: () => void;
  onRename: () => void;
  onFolder: () => void;
  onOpenNewWindow: () => void;
  onClose: () => void;
}

export function WorkspaceMenu({ name, point, onOpenChange, actions }: {
  name: string;
  point: { x: number; y: number } | null;
  onOpenChange: (open: boolean) => void;
  actions: WorkspaceMenuActions;
}) {
  const lastSavedGroup = actions.savedAt
    ? t("Last saved {time}", { time: formatSavedWhen(actions.savedAt).label })
    : undefined;
  const items: TxMenuItem[] = [
    { id: "add", label: t("Add module…"), icon: "plus", onSelect: actions.onAddModule },
    { id: "save", label: t("Save"), icon: "download", shortcut: formatShortcut("Ctrl S"), separated: true, group: lastSavedGroup, disabled: actions.saveBusy, onSelect: actions.onSave },
    { id: "auto-save", label: t("Auto-save"), icon: "clock", checked: actions.autoSave, onSelect: actions.onToggleAutoSave },
    { id: "rename", label: t("Rename…"), icon: "edit", disabled: actions.saveBusy, onSelect: actions.onRename },
    ...(actions.canDuplicate ? [{ id: "duplicate", label: t("Duplicate"), icon: "copy" as const, disabled: actions.saveBusy || actions.duplicateBusy, onSelect: actions.onDuplicate }] : []),
    { id: "folder", label: t("Folder…"), icon: "folder", onSelect: actions.onFolder },
    ...(actions.aiWork > 0 ? [{ id: "stop-ai", label: t("Stop AI work"), icon: "stop" as const, hint: String(actions.aiWork), onSelect: actions.onStopAiWork }] : []),
    { id: "window", label: t("Open in new window"), icon: "external", separated: true, onSelect: actions.onOpenNewWindow },
    { id: "close", label: t("Close workspace"), icon: "close", onSelect: actions.onClose },
  ];
  return <TxContextMenu open={point !== null} onOpenChange={onOpenChange} point={point ?? { x: 0, y: 0 }} label={t("{name} workspace", { name })} items={items} />;
}

/** Compact context menu for an inactive workspace tab in the top bar. */
export function WorkspaceTabMenu({ tab, point, onOpenChange, onSelect, onOpenNewWindow, onClose }: {
  tab: { id: string; name: string } | null;
  point: { x: number; y: number } | null;
  onOpenChange: (open: boolean) => void;
  onSelect: () => void;
  onOpenNewWindow: () => void;
  onClose: () => void;
}) {
  const items: TxMenuItem[] = tab ? [
    { id: "switch", label: t("Switch to"), icon: "grid", onSelect },
    { id: "window", label: t("Open in new window"), icon: "external", onSelect: onOpenNewWindow },
    { id: "close", label: t("Close workspace"), icon: "close", separated: true, onSelect: onClose },
  ] : [];
  return <TxContextMenu open={tab !== null && point !== null} onOpenChange={onOpenChange}
    point={point ?? { x: 0, y: 0 }} label={tab ? t("{name} workspace", { name: tab.name }) : t("Workspace")} items={items} />;
}

/* ── Adding a module in place ────────────────────────────────────────────────────────────────── */

const choiceId = (item: ShellModuleChoice) => item.kind.replace(/^module:/, "");

function choiceDetails(item: ShellModuleChoice): { id: string; description: string; official: boolean; reason: string | null } {
  const id = choiceId(item);
  const runtime = platformRuntime();
  const def = runtime.kernel.definitions.get(id);
  const rawDesc = def?.description;
  return {
    id,
    description: typeof rawDesc === "string" && rawDesc ? translator(id)(rawDesc) : "",
    official: def ? def.source === "official" : true,
    reason: item.failed ? (def?.problem ?? runtime.faults.get(id) ?? null) : null,
  };
}

function useSplitModuleChoices(modules: ShellModuleChoice[]): { pinned: ShellModuleChoice[]; extra: ShellModuleChoice[] } {
  const { rawPinned } = usePinnedModules();
  return useMemo(() => {
    const candidates = modules.map(item => {
      const info = choiceDetails(item);
      return { id: info.id, name: item.name, official: info.official };
    });
    const pinnedOrder = computeEffectivePinned(rawPinned, candidates);
    const byId = new Map(modules.map(item => [choiceId(item), item]));
    const pinnedSet = new Set(pinnedOrder);
    const pinned = pinnedOrder.map(id => byId.get(id)).filter((item): item is ShellModuleChoice => Boolean(item));
    const extra = modules.filter(item => !pinnedSet.has(choiceId(item)));
    return { pinned, extra };
  }, [modules, rawPinned]);
}

function PopoverModuleRow({ item, light, onPick }: {
  item: ShellModuleChoice;
  light: boolean;
  onPick: (module: ShellModuleChoice) => void;
}) {
  const { id, description, reason } = choiceDetails(item);
  const { src, darkOnly } = modulePreviewUrl(id, light);
  const failedTitle = reason ? `${t("{name} couldn't start", { name: item.name })}: ${reason}` : t("{name} couldn't start", { name: item.name });
  const button = (
    <button
      type="button"
      className="talyx-mod-pick-row"
      disabled={item.failed}
      title={item.failed ? undefined : description || undefined}
      onClick={() => onPick(item)}
    >
      <span className={`talyx-mod-pick-thumb${darkOnly ? " cm-shot-framed" : ""}`} aria-hidden="true">
        {src ? <img src={src} alt="" /> : <span className="talyx-mod-pick-fallback"><ModuleIcon module={item.kind} /></span>}
      </span>
      <span className="talyx-mod-pick-text">
        <span className="talyx-mod-pick-name">
          <span>{item.name}</span>
          {item.failed && <span className="talyx-mod-failed-tag">{t("Failed")}</span>}
        </span>
        {description && <span className="talyx-mod-pick-desc">{description}</span>}
      </span>
    </button>
  );
  return item.failed
    ? <span className="talyx-mod-disabled-wrap" title={failedTitle}>{button}</span>
    : button;
}

/** The modules that can be added, under the control that asked; never leaves the workspace. */
export function ModuleMenu({ anchor, modules, onOpenChange, onPick, onManageModules }: {
  anchor: HTMLElement | null;
  modules: ShellModuleChoice[];
  onOpenChange: (open: boolean) => void;
  onPick: (module: ShellModuleChoice) => void;
  onManageModules?: () => void;
}) {
  const light = useIsLightTheme();
  const { pinned, extra } = useSplitModuleChoices(modules);
  const [showExtra, setShowExtra] = useState(false);
  useEffect(() => { if (!anchor) setShowExtra(false); }, [anchor]);
  const pick = (item: ShellModuleChoice) => { onOpenChange(false); onPick(item); };

  return <TxPopover open={anchor !== null} onOpenChange={onOpenChange} anchor={anchor ?? undefined} label={t("Add module")} className="talyx-module-picker">
    <div className="talyx-module-picker-list" role="group" aria-label={t("Modules")}>
      {pinned.length > 0
        ? pinned.map(item => <PopoverModuleRow key={item.kind} item={item} light={light} onPick={pick} />)
        : <div className="talyx-mod-pick-empty">{t("No pinned modules")}</div>}
      {extra.length > 0 && <>
        <div className="talyx-mod-pick-sep" role="separator" />
        <button type="button" className="talyx-mod-pick-more" aria-expanded={showExtra} onClick={() => setShowExtra(value => !value)}>
          <span>{t("Other installed modules ({count})", { count: extra.length })}</span>
          <TxIcon name={showExtra ? "chevron-down" : "chevron"} />
        </button>
        {showExtra && extra.map(item => <PopoverModuleRow key={item.kind} item={item} light={light} onPick={pick} />)}
      </>}
      {onManageModules && <>
        <div className="talyx-mod-pick-sep" role="separator" />
        <button type="button" className="talyx-mod-pick-more" onClick={() => { onOpenChange(false); onManageModules(); }}>
          <span>{t("Manage pinned modules…")}</span>
          <TxIcon name="arrow-right" />
        </button>
      </>}
    </div>
  </TxPopover>;
}

function EmptyModuleCard({ item, light, onPick }: {
  item: ShellModuleChoice;
  light: boolean;
  onPick: (module: ShellModuleChoice) => void;
}) {
  const { id, description, reason } = choiceDetails(item);
  const { src, darkOnly } = modulePreviewUrl(id, light);
  const failedTitle = reason ? `${t("{name} couldn't start", { name: item.name })}: ${reason}` : t("{name} couldn't start", { name: item.name });
  const button = (
    <button
      type="button"
      className="talyx-mod-card"
      disabled={item.failed}
      title={item.failed ? undefined : description || undefined}
      onClick={() => onPick(item)}
    >
      <span className={`talyx-mod-card-shot${darkOnly ? " cm-shot-framed" : ""}`} aria-hidden="true">
        {src
          ? <img src={src} alt="" />
          : <span className="talyx-mod-card-fallback"><ModuleIcon module={item.kind} /></span>}
      </span>
      <span className="talyx-mod-card-body">
        <span className="talyx-mod-card-title">
          <span>{item.name}</span>
          {item.failed && <span className="talyx-mod-failed-tag">{t("Failed")}</span>}
        </span>
        {description && <span className="talyx-mod-card-desc">{description}</span>}
      </span>
    </button>
  );
  return item.failed
    ? <span className="talyx-mod-disabled-wrap" title={failedTitle}>{button}</span>
    : button;
}

/** A workspace with no panels: pinned 16:9 module cards plus inline expandable other installed modules. */
export function DockEmptyState({ modules, onPick, onManageModules }: {
  modules: ShellModuleChoice[];
  onPick: (module: ShellModuleChoice) => void;
  onManageModules?: () => void;
}) {
  const light = useIsLightTheme();
  const { pinned, extra } = useSplitModuleChoices(modules);
  const [showExtra, setShowExtra] = useState(false);

  return <div className="talyx-dock-empty">
    <div className="talyx-dock-empty-inner">
      <div className="talyx-dock-empty-head">
        <h2 className="talyx-dock-empty-title">{t("Add a module")}</h2>
        {onManageModules && (
          <button type="button" className="talyx-dock-more-link" onClick={onManageModules}>
            <span>{t("Manage pinned modules")}</span>
            <TxIcon name="arrow-right" />
          </button>
        )}
      </div>
      {pinned.length > 0 ? (
        <div className="talyx-mod-cards" role="group" aria-label={t("Modules")}>
          {pinned.map(item => <EmptyModuleCard key={item.kind} item={item} light={light} onPick={onPick} />)}
        </div>
      ) : (
        <div className="talyx-dock-empty-zero">
          <p>{t("No pinned modules yet")}</p>
          {onManageModules && (
            <TxButton size="sm" onClick={onManageModules}>{t("Manage pinned modules in Installed")}</TxButton>
          )}
        </div>
      )}
      {extra.length > 0 && (
        <div className="talyx-dock-extra-wrap">
          <button type="button" className="talyx-dock-extra-toggle" aria-expanded={showExtra} onClick={() => setShowExtra(value => !value)}>
            <TxIcon name={showExtra ? "chevron-down" : "chevron"} />
            <span>{t("Other installed modules ({count})", { count: extra.length })}</span>
          </button>
          {showExtra && (
            <div className="talyx-mod-cards" role="group" aria-label={t("Other installed modules")}>
              {extra.map(item => <EmptyModuleCard key={item.kind} item={item} light={light} onPick={onPick} />)}
            </div>
          )}
        </div>
      )}
    </div>
  </div>;
}

/* ── "+": a new workspace, or a saved one ───────────────────────────────────────────────────── */

export interface ShellSavedWorkspace {
  id: string;
  name: string;
  savedAt: string | null;
  open: boolean;
}


function savedWhen(value: string | null): string {
  if (!value) return "";
  const date = new Date(value), minutes = (Date.now() - date.getTime()) / 60_000;
  if (minutes < 1) return t("Now");
  if (minutes < 60) return t("{minutes}m", { minutes: Math.floor(minutes) });
  if (minutes < 24 * 60) return t("{hours}h", { hours: Math.floor(minutes / 60) });
  if (minutes < 7 * 24 * 60) return date.toLocaleDateString(intlLocale(), { weekday: "short" });
  return date.toLocaleDateString(intlLocale(), { month: "short", day: "numeric" });
}

export function WorkspaceLauncher({ saved, phase, error, onRetry, onNew, onOpen, onDuplicate, onRename, onDelete, duplicateBusy, external }: {
  saved: ShellSavedWorkspace[];
  phase: "loading" | "ready" | "error";
  error: string | null;
  onRetry: () => void;
  onNew: () => void;
  onOpen: (item: ShellSavedWorkspace) => void;
  onDuplicate: (item: ShellSavedWorkspace) => void;
  onRename: (item: ShellSavedWorkspace) => void;
  onDelete: (item: ShellSavedWorkspace) => void;
  duplicateBusy?: boolean;
  /** Lets the command palette open this box. */
  external?: { open: boolean; onOpenChange: (open: boolean) => void };
}) {
  const [ownOpen, setOwnOpen] = useState(false);
  const open = external?.open ?? ownOpen, setOpen = external?.onOpenChange ?? setOwnOpen;
  const [query, setQuery] = useState("");
  const [menu, setMenu] = useState<{ item: ShellSavedWorkspace; x: number; y: number } | null>(null);
  useEffect(() => { if (!open) setQuery(""); }, [open]);
  const shown = useMemo(() => {
    const words = query.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
    return saved.filter(item => words.every(word => item.name.toLocaleLowerCase().includes(word)));
  }, [saved, query]);
  const act = (work: () => void) => { setOpen(false); work(); };
  return <>
    <TxPopover open={open} onOpenChange={setOpen} label={t("Workspaces")} className="talyx-launcher"
      trigger={<button type="button" className="talyx-ws-add" aria-label={t("New or saved workspace")} title={t("New or saved workspace")}><TxIcon name="plus" /></button>}>
      <TxSearch value={query} onValueChange={setQuery} placeholder={t("Search saved workspaces")} aria-label={t("Search saved workspaces")} autoFocus
        onKeyDown={event => { if (event.key === "Enter" && shown[0]) act(() => onOpen(shown[0])); }} />
      <div className="talyx-launcher-list" role="list" aria-label={t("Saved workspaces")}>
        {!query.trim() && <TxButton variant="row" className="talyx-launcher-new" onClick={() => act(onNew)}>
          <TxIcon name="plus" /><span>{t("New workspace")}</span>
        </TxButton>}
        {phase === "loading" && saved.length === 0 && [0, 1, 2, 3].map(index => <div key={index} className="talyx-launcher-skeleton"><TxSkeleton width={`${62 - index * 9}%`} /></div>)}
        {phase === "error" && <div className="talyx-launcher-state" role="alert">
          <span>{t("Couldn't read saved workspaces.")} {error}</span>
          <TxButton size="sm" onClick={onRetry}>{t("Retry")}</TxButton>
        </div>}
        {saved.length > 0 && shown.length === 0 && <div className="talyx-launcher-state">{t("Nothing matches “{query}”.", { query: query.trim() })}</div>}
        {shown.map(item => <div key={item.id} role="listitem" className="talyx-launcher-item">
          <TxButton variant="row" className="talyx-launcher-row"
            title={item.name}
            onClick={() => act(() => onOpen(item))}
            onContextMenu={event => { event.preventDefault(); setMenu({ item, x: event.clientX, y: event.clientY }); }}>
            <span className="talyx-launcher-name">{item.name}</span>
            <span className="talyx-launcher-when">{item.open ? t("Open") : savedWhen(item.savedAt)}</span>
          </TxButton>
          <TxIconButton size="sm" icon="copy" className="talyx-launcher-dup" disabled={duplicateBusy}
            label={t("Duplicate {name}", { name: item.name })}
            onClick={() => act(() => onDuplicate(item))} />
        </div>)}
      </div>
    </TxPopover>
    <TxContextMenu open={menu !== null} onOpenChange={value => { if (!value) setMenu(null); }} point={menu ?? { x: 0, y: 0 }}
      label={menu ? t("{name} actions", { name: menu.item.name }) : t("Workspace actions")} items={menu ? [
        { id: "open", label: menu.item.open ? t("Go to") : t("Open"), onSelect: () => act(() => onOpen(menu.item)) },
        { id: "duplicate", label: t("Duplicate"), icon: "copy", disabled: duplicateBusy, onSelect: () => act(() => onDuplicate(menu.item)) },
        { id: "rename", label: t("Rename…"), icon: "edit", separated: true, onSelect: () => act(() => onRename(menu.item)) },
        { id: "delete", label: t("Delete…"), icon: "trash", tone: "danger", onSelect: () => act(() => onDelete(menu.item)) },
      ] : []} />
  </>;
}

/* ── Dialogs ──────────────────────────────────────────────────────────────────────────────────── */

/** Asking before something is lost: closing a panel with unsaved work, deleting a saved workspace. */
export function ShellConfirm({ open, title, children, confirm, busy, disabled, onCancel, onConfirm }: {
  open: boolean;
  title: string;
  children?: ReactNode;
  confirm: string;
  busy?: boolean;
  disabled?: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  return <TxDialog open={open} onOpenChange={value => { if (!value && !busy) onCancel(); }} title={title} className="talyx-shell-dialog"
    footer={<>
      <TxButton data-autofocus="" disabled={busy} onClick={onCancel}>{t("Cancel")}</TxButton>
      <TxButton variant="primary" loading={busy} disabled={disabled} onClick={onConfirm}>{confirm}</TxButton>
    </>}>
    {children}
  </TxDialog>;
}

/** Naming a workspace: saving it the first time ("Save as") or renaming it. */
export function ShellNameDialog({ open, mode, value, busy, error, onValue, onCancel, onCommit }: {
  open: boolean;
  mode: "save" | "rename";
  value: string;
  busy?: boolean;
  error?: string | null;
  onValue: (value: string) => void;
  onCancel: () => void;
  onCommit: () => void;
}) {
  return <TxDialog open={open} onOpenChange={next => { if (!next && !busy) onCancel(); }} title={mode === "save" ? t("Save workspace") : t("Rename workspace")}
    className="talyx-shell-dialog" footer={<>
      <TxButton disabled={busy} onClick={onCancel}>{t("Cancel")}</TxButton>
      <TxButton variant="primary" loading={busy} disabled={!value.trim()} onClick={onCommit}>{mode === "save" ? t("Save") : t("Rename")}</TxButton>
    </>}>
    <TxField label={t("Name")} error={error ?? undefined}>
      <TxInput aria-label={t("Workspace name")} autoFocus autoComplete="off" spellCheck={false} disabled={busy} value={value}
        onChange={event => onValue(event.target.value)} onFocus={event => event.currentTarget.select()}
        onKeyDown={event => { if (event.key === "Enter" && value.trim()) { event.preventDefault(); onCommit(); } }} />
    </TxField>
  </TxDialog>;
}
