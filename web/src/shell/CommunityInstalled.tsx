import { t } from "./i18n";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  TxAlert, TxButton, TxIcon, TxIconButton, TxMenu, TxSearch, TxSkeleton, TxStatus, TxTooltip,
  useTxToast, type TxMenuItem,
} from "@talyx/sdk";
import { openPlatformSettings } from "./PlatformControls";
import { useSavedWorkspaces, workspacesUsing, type ModuleEntry } from "./communityData";
import { InstallDialog, ModuleLogsDialog, StopDialog, useModuleManagement } from "./communityManage";
import { Byline, Linked, failureLine, matches } from "./communityParts";
import { ModuleIcon } from "./ModuleIcon";
import { resolvePreview, useIsLightTheme } from "./modulePreview";
import { MAX_PINNED_MODULES, usePinnedModules } from "./pinnedModules";

/* Installed: full-width module management page (official + third-party modules).
   Supports source/status filtering, sorting, grid/list toggle, immediate-save pinned module management,
   and a unified detail view with top actions + overflow menu covering all 4 runtime states and !readable. */

export type InstalledSourceFilter = "all" | "official" | "third_party";
export type InstalledStatusFilter = "all" | "pinned" | "attention" | "disabled";
export type InstalledSort = "default" | "name" | "status";
export type InstalledView = "grid" | "list";
type DetailTab = "overview" | "capabilities";

const errorMessage = (reason: unknown) =>
  reason instanceof Error ? reason.message : String((reason as { message?: unknown })?.message ?? reason);

function hasOpenOverlay(doc: Document): boolean {
  return Boolean(doc.querySelector('[role="dialog"], [role="alertdialog"], [role="menu"], dialog[open], .tx-dialog, .tx-sheet, .tx-popover'));
}

function defaultRank(item: ModuleEntry, pinnedSet: ReadonlySet<string>): number {
  if (item.state === "failed") return 0;
  if (item.sourceInfo?.hasUpdate) return 1;
  if (pinnedSet.has(item.id)) return 2;
  if (item.state === "running") return 3;
  if (item.state === "starting") return 4;
  return 5;
}

function statusRank(item: ModuleEntry): number {
  if (item.state === "failed") return 0;
  if (item.sourceInfo?.hasUpdate) return 1;
  if (item.state === "starting") return 2;
  if (item.state === "running") return 3;
  return 4;
}

export function filterAndSortInstalledModules(
  modules: readonly ModuleEntry[],
  options: {
    query: string;
    sourceFilter: InstalledSourceFilter;
    statusFilter: InstalledStatusFilter;
    sort: InstalledSort;
    pinnedSet: ReadonlySet<string>;
    editPinned: boolean;
    editOrder: readonly string[] | null;
  },
): ModuleEntry[] {
  const { query, sourceFilter, statusFilter, sort, pinnedSet, editPinned, editOrder } = options;
  if (editPinned) {
    if (!editOrder?.length) {
      return [...modules].sort(
        (a, b) => Number(pinnedSet.has(b.id)) - Number(pinnedSet.has(a.id))
          || defaultRank(a, pinnedSet) - defaultRank(b, pinnedSet)
          || a.name.localeCompare(b.name),
      );
    }
    const orderIndex = new Map(editOrder.map((id, idx) => [id, idx]));
    return [...modules].sort((a, b) => {
      const ia = orderIndex.get(a.id);
      const ib = orderIndex.get(b.id);
      if (ia !== undefined && ib !== undefined) return ia - ib;
      if (ia !== undefined) return -1;
      if (ib !== undefined) return 1;
      return a.name.localeCompare(b.name);
    });
  }

  const ordered = [...modules].sort((a, b) => {
    if (sort === "name") return a.name.localeCompare(b.name);
    if (sort === "status") return statusRank(a) - statusRank(b) || a.name.localeCompare(b.name);
    return defaultRank(a, pinnedSet) - defaultRank(b, pinnedSet) || a.name.localeCompare(b.name);
  });

  return ordered.filter(item => {
    if (sourceFilter === "official" && !item.official) return false;
    if (sourceFilter === "third_party" && item.official) return false;
    if (statusFilter === "pinned" && !pinnedSet.has(item.id)) return false;
    if (statusFilter === "attention" && item.state !== "failed" && !item.sourceInfo?.hasUpdate) return false;
    if (statusFilter === "disabled" && item.state !== "disabled") return false;
    return matches(query, item.name, item.summary, item.author ?? (item.official ? "TALYX" : t("Third-party")));
  });
}

export function pinLockReason(
  item: Pick<ModuleEntry, "readable" | "hasLauncher" | "state">,
  isPinned: boolean,
  pinnedCount: number,
): string | null {
  if (!item.readable) return t("Module manifest could not be read");
  if (!item.hasLauncher) return t("This module has no workspace panel");
  if (item.state === "disabled") return t("Enable this module before pinning it");
  if (!isPinned && pinnedCount >= MAX_PINNED_MODULES) {
    return t("Up to {max} modules can be pinned", { max: MAX_PINNED_MODULES });
  }
  return null;
}

function sourceDisplay(item: ModuleEntry): string {
  if (item.official) return t("Official");
  const info = item.sourceInfo;
  if (info?.sourceType === "github") {
    const kind = info.sourceKind === "tag" ? t("GitHub tag") : t("GitHub release");
    const repo = info.repo ? ` · ${info.repo}` : "";
    const ref = info.installedRef ? ` (${info.installedRef})` : "";
    return `${kind}${repo}${ref}`;
  }
  return t("Local");
}

function shortSourceDisplay(item: ModuleEntry): string {
  if (item.official) return t("Official");
  const info = item.sourceInfo;
  if (info?.sourceType === "github") {
    return info.sourceKind === "tag" ? t("GitHub tag") : t("GitHub release");
  }
  return t("Local");
}

function StatusWord({ item }: { item: ModuleEntry }) {
  if (item.state === "failed") return <span className="cm-mod-state-err">{t("Failed")}</span>;
  if (item.state === "starting") return <TxStatus tone="busy" label={t("Starting")} />;
  if (item.state === "disabled") return <span className="cm-mod-state-muted">{t("Disabled")}</span>;
  if (item.sourceInfo?.hasUpdate) return <span className="cm-mod-state-update">{t("Update available")}</span>;
  return null;
}

export function Installed({
  modules,
  error,
  active = true,
  focus,
  focusSeq = 0,
  closeDetailSignal = 0,
  onDetailChange,
  onOpenModule,
  onChanged,
}: {
  modules: ModuleEntry[] | null;
  error: string | null;
  active?: boolean;
  focus: string | null;
  focusSeq?: number;
  closeDetailSignal?: number;
  onDetailChange?: (open: boolean) => void;
  onOpenModule: (id: string) => void;
  onChanged: () => void;
}) {
  const toast = useTxToast();
  const light = useIsLightTheme();
  const scrollRef = useRef<HTMLDivElement>(null);
  const { effectivePinned, savePinned } = usePinnedModules();
  const pinnedSet = useMemo(() => new Set(effectivePinned), [effectivePinned]);

  const [query, setQuery] = useState("");
  const [sourceFilter, setSourceFilter] = useState<InstalledSourceFilter>("all");
  const [statusFilter, setStatusFilter] = useState<InstalledStatusFilter>("all");
  const [sort, setSort] = useState<InstalledSort>("default");
  const [view, setView] = useState<InstalledView>("grid");
  const [editPinned, setEditPinned] = useState(false);
  const [editOrder, setEditOrder] = useState<string[] | null>(null);
  const [savingPinId, setSavingPinId] = useState<string | null>(null);

  const [detailId, setDetailId] = useState<string | null>(focus);
  const [installModal, setInstallModal] = useState<{ open: boolean; initialSource?: string | null; expectedModuleId?: string | null }>({ open: false });
  const [logsModal, setLogsModal] = useState<{ id: string; name: string } | null>(null);

  const saved = useSavedWorkspaces(modules);
  const manage = useModuleManagement(onChanged, id => setDetailId(id));

  useEffect(() => {
    if (focusSeq === 0) return;
    setDetailId(focus);
    if (focus !== null) {
      setEditPinned(false);
      setEditOrder(null);
    }
  }, [focus, focusSeq]);

  useEffect(() => {
    if (closeDetailSignal > 0) setDetailId(null);
  }, [closeDetailSignal]);

  const currentDetail = useMemo(
    () => (detailId && modules ? modules.find(item => item.id === detailId) ?? null : null),
    [detailId, modules],
  );

  useEffect(() => {
    if (modules !== null && detailId !== null && !currentDetail) {
      setDetailId(null);
    }
  }, [modules, detailId, currentDetail]);

  useEffect(() => {
    onDetailChange?.(Boolean(currentDetail));
  }, [currentDetail, onDetailChange]);

  useEffect(() => {
    scrollRef.current?.scrollTo({ top: 0 });
  }, [currentDetail?.id]);

  // Escape exits edit-pinned mode or detail view when no overlay or input owns the key.
  useEffect(() => {
    if (!active || (!editPinned && !currentDetail)) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented || event.repeat) return;
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      if (!scrollRef.current || scrollRef.current.getClientRects().length === 0) return;
      if (hasOpenOverlay(document)) return;
      const target = event.target as HTMLElement | null;
      if (target && (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName))) return;
      event.preventDefault();
      if (editPinned) {
        setEditPinned(false);
        setEditOrder(null);
      } else if (currentDetail) {
        setDetailId(null);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [active, editPinned, currentDetail]);

  const shown = useMemo(
    () => filterAndSortInstalledModules(modules ?? [], {
      query,
      sourceFilter,
      statusFilter,
      sort,
      pinnedSet,
      editPinned,
      editOrder,
    }),
    [modules, query, sourceFilter, statusFilter, sort, pinnedSet, editPinned, editOrder],
  );

  const hasExternal = Boolean(modules?.some(item => !item.official));
  const hasFilters = Boolean(query.trim() || sourceFilter !== "all" || statusFilter !== "all");

  const toggleEditPinned = () => {
    if (!editPinned) {
      const locked = [...(modules ?? [])]
        .sort((a, b) =>
          Number(pinnedSet.has(b.id)) - Number(pinnedSet.has(a.id))
          || defaultRank(a, pinnedSet) - defaultRank(b, pinnedSet)
          || a.name.localeCompare(b.name),
        )
        .map(item => item.id);
      setEditOrder(locked);
      setEditPinned(true);
      setDetailId(null);
    } else {
      setEditPinned(false);
      setEditOrder(null);
    }
  };

  const togglePin = useCallback(async (item: ModuleEntry, options?: { notify?: boolean }) => {
    if (savingPinId !== null) return;
    const currentlyPinned = pinnedSet.has(item.id);
    const lockReason = pinLockReason(item, currentlyPinned, effectivePinned.length);
    if (lockReason) {
      toast({ title: lockReason, tone: "info" });
      return;
    }
    const nextPinned = currentlyPinned
      ? effectivePinned.filter(id => id !== item.id)
      : [...effectivePinned, item.id];
    setSavingPinId(item.id);
    try {
      await savePinned(nextPinned);
      if (options?.notify) {
        toast({
          title: currentlyPinned
            ? t("Removed {name} from pinned modules", { name: item.name })
            : t("Pinned {name}", { name: item.name }),
        });
      }
    } catch (reason) {
      toast({ title: t("Couldn't update pinned modules"), detail: errorMessage(reason), tone: "failed" });
    } finally {
      setSavingPinId(null);
    }
  }, [effectivePinned, pinnedSet, savePinned, savingPinId, toast]);

  const statusLabels: Record<InstalledStatusFilter, string> = {
    all: t("All statuses"),
    pinned: t("Pinned only"),
    attention: t("Needs attention"),
    disabled: t("Disabled"),
  };
  const sortLabels: Record<InstalledSort, string> = {
    default: t("Pinned first"),
    name: t("Name"),
    status: t("By status"),
  };

  const statusMenuItems: TxMenuItem[] = (["all", "pinned", "attention", "disabled"] as const).map(id => ({
    id,
    label: statusLabels[id],
    checked: statusFilter === id,
    onSelect: () => setStatusFilter(id),
  }));
  const sortMenuItems: TxMenuItem[] = (["default", "name", "status"] as const).map(id => ({
    id,
    label: sortLabels[id],
    checked: sort === id,
    onSelect: () => setSort(id),
  }));

  return <div className="cm-installed-full" ref={scrollRef}>
    <div className="cm-installed-inner">
      {error && !modules && (
        <section className="cm-det-page" aria-label={t("Modules unavailable")}>
          <TxAlert title={t("The module list couldn't be read")} actions={<TxButton size="sm" onClick={onChanged}><TxIcon name="refresh" />{t("Retry")}</TxButton>}>
            {error}
          </TxAlert>
        </section>
      )}

      {currentDetail ? (
        <ModuleDetail
          key={currentDetail.id}
          item={currentDetail}
          light={light}
          isPinned={pinnedSet.has(currentDetail.id)}
          pinnedCount={effectivePinned.length}
          savingPin={savingPinId === currentDetail.id}
          used={workspacesUsing(saved, currentDetail.id)}
          manage={manage}
          onTogglePin={() => void togglePin(currentDetail, { notify: true })}
          onOpenModule={() => onOpenModule(currentDetail.id)}
          onOpenUpgrade={(initialSource?: string | null) =>
            setInstallModal({
              open: true,
              initialSource: initialSource ?? null,
              expectedModuleId: currentDetail.readable ? currentDetail.id : null,
            })}
          onOpenLogs={() => setLogsModal({ id: currentDetail.id, name: currentDetail.name })}
        />
      ) : !error || modules ? (
        <>
          <header className="cm-inst-head">
            {editPinned ? (
              <>
                <h1>{t("Set pinned modules")}</h1>
                <span className="cm-inst-sub-note">
                  {t("Selected {count} / {max}", { count: effectivePinned.length, max: MAX_PINNED_MODULES })}
                </span>
                <div className="cm-inst-tools">
                  <TxButton variant="primary" onClick={toggleEditPinned}>{t("Done")}</TxButton>
                </div>
              </>
            ) : (
              <>
                <h1>{t("Installed modules")}</h1>
                {modules !== null && <span className="cm-count">{shown.length}</span>}
                <div className="cm-inst-tools">
                  <TxSearch className="cm-inst-search" value={query} onValueChange={setQuery} aria-label={t("Search installed")} placeholder={t("Search installed")} />
                  {hasExternal && (
                    <TxTooltip label={t("Check external modules for updates")}>
                      <TxIconButton icon="refresh" label={t("Check updates")} disabled={manage.checkingUpdates} onClick={() => void manage.checkUpdates()} />
                    </TxTooltip>
                  )}
                  <TxButton variant="quiet" onClick={toggleEditPinned}>{t("Manage pinned")}</TxButton>
                  <TxButton onClick={() => setInstallModal({ open: true })}>
                    <TxIcon name="download-box" />{t("Install…")}
                  </TxButton>
                </div>
              </>
            )}
          </header>

          {!editPinned && (
            <div className="cm-filter-row-inst">
              <div className="cm-filter-tabs" role="group" aria-label={t("Source filter")}>
                {([
                  ["all", t("All")],
                  ["official", t("Official")],
                  ["third_party", t("Third-party")],
                ] as const).map(([value, label]) => (
                  <button
                    key={value}
                    type="button"
                    className="cm-ftab"
                    aria-pressed={sourceFilter === value}
                    onClick={() => setSourceFilter(value)}
                  >
                    {label}
                  </button>
                ))}
              </div>
              <span className="cm-filter-sep" aria-hidden="true" />
              <TxMenu
                label={t("Status filter")}
                items={statusMenuItems}
                trigger={
                  <button type="button" className="cm-menu-trigger-flat" data-active={statusFilter !== "all" || undefined}>
                    <span>{statusLabels[statusFilter]}</span>
                    <TxIcon name="chevron-down" />
                  </button>
                }
              />
              {hasFilters && (
                <TxButton variant="quiet" size="sm" onClick={() => { setQuery(""); setSourceFilter("all"); setStatusFilter("all"); }}>
                  {t("Reset")}
                </TxButton>
              )}
              <div className="cm-filter-right">
                <TxMenu
                  label={t("Sort modules")}
                  align="end"
                  items={sortMenuItems}
                  trigger={
                    <button type="button" className="cm-menu-trigger-flat">
                      <span>{sortLabels[sort]}</span>
                      <TxIcon name="chevron-down" />
                    </button>
                  }
                />
                <span className="cm-filter-sep" aria-hidden="true" />
                <div className="cm-view-btns" role="group" aria-label={t("View layout")}>
                  <TxTooltip label={t("Grid view")}>
                    <button type="button" className="cm-vbtn" aria-label={t("Grid view")} aria-pressed={view === "grid"} onClick={() => setView("grid")}>
                      <TxIcon name="grid" />
                    </button>
                  </TxTooltip>
                  <TxTooltip label={t("List view")}>
                    <button type="button" className="cm-vbtn" aria-label={t("List view")} aria-pressed={view === "list"} onClick={() => setView("list")}>
                      <TxIcon name="list" />
                    </button>
                  </TxTooltip>
                </div>
              </div>
            </div>
          )}

          {modules === null && !error ? (
            <div className="cm-inst-grid">
              {Array.from({ length: 6 }, (_, index) => (
                <div key={index} className="cm-mod-card cm-surface-card" aria-hidden="true">
                  <div className="cm-cover-shot cm-mod-shot" />
                  <div className="cm-card-pad">
                    <TxSkeleton width="55%" />
                    <TxSkeleton width="85%" />
                  </div>
                </div>
              ))}
            </div>
          ) : shown.length === 0 ? (
            <div className="cm-nothing">
              {query.trim()
                ? t("No module matches “{query}”", { query: query.trim() })
                : t("No installed modules match the current filters")}
            </div>
          ) : view === "list" && !editPinned ? (
            <div className="cm-list-view" role="list" aria-label={t("Installed modules")}>
              {shown.map(item => {
                const { src, darkOnly } = resolvePreview(item.assetBase, item.preview, item.previewLight, light);
                const isPinned = pinnedSet.has(item.id);
                return (
                  <button
                    key={item.id}
                    type="button"
                    role="listitem"
                    className="cm-list-row cm-surface-card"
                    data-module={item.id}
                    data-status={item.state}
                    onClick={() => setDetailId(item.id)}
                  >
                    <span className={`cm-list-thumb${darkOnly ? " cm-shot-framed" : ""}`}>
                      {src
                        ? <img src={src} alt="" />
                        : <span className="cm-list-thumb-code"><ModuleIcon module={item.id} /></span>}
                    </span>
                    <span className="cm-list-body">
                      <span className="cm-list-title">{item.name}</span>
                      <span className="cm-list-desc">{item.summary}</span>
                    </span>
                    <span className="cm-list-meta">
                      <span className="cm-mod-byline">
                        {item.official
                          ? <span className="cm-author">TALYX<TxIcon name="verified" /></span>
                          : <span>{item.author ?? t("Third-party")}</span>}
                        {item.version && <span className="cm-mono">v{item.version}</span>}
                      </span>
                      <StatusWord item={item} />
                      {isPinned && <span className="cm-mod-pinned-txt">{t("Pinned")}</span>}
                    </span>
                  </button>
                );
              })}
            </div>
          ) : (
            <div className="cm-inst-grid" role="list" aria-label={t("Installed modules")}>
              {shown.map(item => {
                const { src, darkOnly } = resolvePreview(item.assetBase, item.preview, item.previewLight, light);
                const isPinned = pinnedSet.has(item.id);
                const lockReason = editPinned ? pinLockReason(item, isPinned, effectivePinned.length) : null;
                const locked = Boolean(editPinned && lockReason);
                const card = (
                  <div
                    key={item.id}
                    role="listitem"
                    className="cm-mod-card cm-surface-card"
                    data-module={item.id}
                    data-edit={editPinned ? "true" : "false"}
                    data-pinned={isPinned ? "true" : "false"}
                    data-status={item.state}
                    data-locked={locked ? "true" : "false"}
                  >
                    <button
                      type="button"
                      className="cm-mod-card-btn"
                      role={editPinned ? "checkbox" : undefined}
                      aria-checked={editPinned ? isPinned : undefined}
                      disabled={locked || (editPinned && savingPinId === item.id)}
                      onClick={() => {
                        if (editPinned) void togglePin(item);
                        else setDetailId(item.id);
                      }}
                    >
                      <div className={`cm-cover-shot cm-mod-shot${darkOnly ? " cm-shot-framed" : ""}`}>
                        {src
                          ? <img src={src} alt={item.name} />
                          : <span className="cm-mod-fallback-cover"><ModuleIcon module={item.id} /><span>{item.name}</span></span>}
                        {editPinned && (
                          <span className="cm-mod-check" aria-hidden="true" data-checked={isPinned ? "true" : "false"} data-disabled={locked ? "true" : "false"}>
                            {isPinned && <TxIcon name="check" />}
                          </span>
                        )}
                      </div>
                      <div className="cm-card-pad">
                        <div className="cm-card-name">{item.name}</div>
                        {item.summary && <div className="cm-card-summary cm-card-summary-2">{item.summary}</div>}
                        <div className="cm-card-foot-upgrade">
                          <span className="cm-mod-byline">
                            {item.official
                              ? <span className="cm-author">TALYX<TxIcon name="verified" /></span>
                              : <span>{item.author ?? t("Third-party")}</span>}
                            {item.version && <span className="cm-mono">v{item.version}</span>}
                          </span>
                          <span className="cm-mod-foot-right">
                            <StatusWord item={item} />
                            {isPinned && <span className="cm-mod-pinned-txt">{t("Pinned")}</span>}
                          </span>
                        </div>
                      </div>
                    </button>
                  </div>
                );
                return locked && lockReason
                  ? <TxTooltip key={item.id} label={lockReason}>{card}</TxTooltip>
                  : card;
              })}
            </div>
          )}
        </>
      ) : null}
    </div>

    <StopDialog stopping={manage.stopping} busy={manage.busy !== null} onCancel={() => manage.setStopping(null)} onConfirm={() => void manage.stop()} />
    <InstallDialog
      open={installModal.open}
      onOpenChange={open => setInstallModal(prev => open ? { ...prev, open: true } : { open: false })}
      initialSource={installModal.initialSource}
      expectedModuleId={installModal.expectedModuleId}
      onInstalled={id => { onChanged(); setDetailId(id); setQuery(""); }}
    />
    <ModuleLogsDialog
      open={logsModal !== null}
      moduleId={logsModal?.id ?? null}
      moduleName={logsModal?.name ?? ""}
      onOpenChange={open => { if (!open) setLogsModal(null); }}
    />
  </div>;
}

function ModuleDetail({
  item,
  light,
  isPinned,
  pinnedCount,
  savingPin,
  used,
  manage,
  onTogglePin,
  onOpenModule,
  onOpenUpgrade,
  onOpenLogs,
}: {
  item: ModuleEntry;
  light: boolean;
  isPinned: boolean;
  pinnedCount: number;
  savingPin: boolean;
  used: number;
  manage: ReturnType<typeof useModuleManagement>;
  onTogglePin: () => void;
  onOpenModule: () => void;
  onOpenUpgrade: (initialSource?: string | null) => void;
  onOpenLogs: () => void;
}) {
  const [tab, setTab] = useState<DetailTab>("overview");
  const [logExpanded, setLogExpanded] = useState(false);

  const busy = manage.busy !== null;
  const mine = manage.busy === item.id;
  const is3m = !item.official;
  const sourceInfo = item.sourceInfo;
  const repoUrl = item.repository ?? (sourceInfo?.repo ? `https://github.com/${sourceInfo.repo}` : null);
  const { src, darkOnly } = resolvePreview(item.assetBase, item.preview, item.previewLight, light);
  const lockReason = pinLockReason(item, isPinned, pinnedCount);
  const pinDisabled = Boolean(lockReason) || savingPin;
  const pinTooltip = lockReason
    ?? t("Pinned modules ({count} / {max}) appear first in empty workspaces and the Add module menu", {
      count: pinnedCount,
      max: MAX_PINNED_MODULES,
    });

  const usedText = used
    ? (used === 1 ? t("1 saved workspace") : t("{used} saved workspaces", { used }))
    : t("No saved workspace");
  const dependentsDetail = item.dependents.length > 0 ? t("Needed by {join}", { join: item.dependents.join(", ") }) : undefined;

  const overflowItems: TxMenuItem[] = [];
  if (item.settings && item.enabled && item.state === "running") {
    overflowItems.push({
      id: "settings",
      label: t("Module settings"),
      icon: "settings",
      onSelect: () => openPlatformSettings(item.settings!),
    });
  }
  overflowItems.push({
    id: "logs",
    label: t("Logs"),
    icon: "terminal",
    onSelect: onOpenLogs,
  });
  if (item.readable && item.enabled && item.state !== "starting") {
    overflowItems.push({
      id: "reload",
      label: t("Reload module"),
      icon: "refresh",
      disabled: busy,
      onSelect: () => void manage.reload(item),
    });
  }
  if (is3m) {
    let first3m = true;
    const takeSep = () => {
      const sep = first3m && overflowItems.length > 0;
      first3m = false;
      return sep;
    };
    if (repoUrl) {
      overflowItems.push({
        id: "check-updates",
        label: t("Check updates"),
        icon: "refresh",
        separated: takeSep(),
        disabled: manage.checkingUpdates,
        onSelect: () => void manage.checkUpdates(item.id),
      });
    }
    overflowItems.push({
      id: "upgrade",
      label: t("Manual upgrade…"),
      icon: "download-box",
      separated: takeSep(),
      disabled: busy,
      onSelect: () => onOpenUpgrade(null),
    });
    if (item.readable && item.enabled) {
      overflowItems.push({
        id: "disable",
        label: t("Disable…"),
        separated: takeSep(),
        disabled: busy || item.dependents.length > 0,
        detail: dependentsDetail,
        onSelect: () => void manage.askStop(item, "disable"),
      });
    }
    overflowItems.push({
      id: "uninstall",
      label: t("Uninstall…"),
      icon: "trash",
      tone: "danger",
      separated: takeSep(),
      disabled: busy || item.dependents.length > 0,
      detail: dependentsDetail,
      onSelect: () => void manage.askStop(item, "uninstall"),
    });
  }

  let primaryButton: React.ReactNode = null;
  if (item.state === "failed") {
    primaryButton = (
      <TxButton variant="primary" loading={mine} disabled={busy} onClick={() => void manage.retry(item)}>
        <TxIcon name="refresh" />{t("Retry")}
      </TxButton>
    );
  } else if (item.state === "disabled") {
    if (item.readable) {
      primaryButton = (
        <TxButton variant="primary" loading={mine} disabled={busy} onClick={() => void manage.enable(item)}>
          {t("Enable")}
        </TxButton>
      );
    }
  } else if (item.state === "starting") {
    primaryButton = (
      <TxButton variant="primary" disabled loading>
        {t("Starting")}
      </TxButton>
    );
  } else if (item.hasLauncher) {
    primaryButton = (
      <TxButton variant="primary" disabled={busy} onClick={onOpenModule}>
        <TxIcon name="arrow-up-right" />{t("Open in a new workspace")}
      </TxButton>
    );
  } else if (item.settings) {
    primaryButton = (
      <TxButton variant="primary" disabled={busy} onClick={() => openPlatformSettings(item.settings!)}>
        <TxIcon name="settings" />{t("Settings")}
      </TxButton>
    );
  }

  const specRows: Array<{ label: string; value: React.ReactNode; mono?: boolean }> = [
    { label: t("Source"), value: sourceDisplay(item) },
    ...(item.homepage ? [{
      label: t("Homepage"),
      value: <a className="cm-link" href={item.homepage} target="_blank" rel="noreferrer">{item.homepage}</a>,
    }] : []),
    ...(repoUrl ? [{
      label: t("Repository"),
      value: <a className="cm-link" href={repoUrl} target="_blank" rel="noreferrer">{repoUrl}</a>,
    }] : []),
    { label: t("Panels"), value: item.panels.length ? item.panels.join(" · ") : t("None") },
    { label: t("Needs"), value: item.requires.length ? item.requires.join(", ") : t("None") },
    ...(item.dependents.length > 0 ? [{ label: t("Needed by"), value: item.dependents.join(", ") }] : []),
    { label: t("Used in"), value: usedText },
    ...(item.minPlatformVersion ? [{ label: t("Minimum TALYX"), value: `v${item.minPlatformVersion}`, mono: true }] : []),
  ];

  const capabilityCount = item.panels.length + item.actions.length;

  return <article className="cm-det-page" aria-label={item.name}>
    <header className="cm-det-head">
      <div className="cm-det-title-col">
        <h1>{item.name}</h1>
        {item.summary && <p className="cm-det-lead"><Linked text={item.summary} /></p>}
        <div className="cm-det-meta">
          {item.official
            ? <Byline size="sm" />
            : <span>{item.author ?? t("Third-party")}</span>}
          {item.version && <>
            <span className="cm-det-dot" aria-hidden="true">·</span>
            <span className="cm-mono">v{item.version}</span>
          </>}
          <span className="cm-det-dot" aria-hidden="true">·</span>
          <span>{shortSourceDisplay(item)}</span>
          {(item.state !== "running" || item.sourceInfo?.hasUpdate) && <>
            <span className="cm-det-dot" aria-hidden="true">·</span>
            <StatusWord item={item} />
          </>}
          {isPinned && <>
            <span className="cm-det-dot" aria-hidden="true">·</span>
            <span className="cm-mod-pinned-txt">{t("Pinned")}</span>
          </>}
        </div>
      </div>
      <div className="cm-det-actions">
        <TxTooltip label={pinTooltip}>
          <span className="talyx-tip-target">
            <TxButton
              className="cm-pin-toggle"
              data-pinned={isPinned ? "true" : "false"}
              disabled={pinDisabled}
              onClick={onTogglePin}
            >
              {isPinned ? <><TxIcon name="check" /><span>{t("Pinned")}</span></> : <span>{t("Pin")}</span>}
            </TxButton>
          </span>
        </TxTooltip>
        {primaryButton}
        <TxMenu
          label={t("More actions for {name}", { name: item.name })}
          align="end"
          items={overflowItems}
          trigger={<TxIconButton className="cm-more-btn" icon="more" label={t("More actions")} />}
        />
      </div>
    </header>

    {item.state === "failed" && (
      <div className="cm-det-notice" data-tone="danger" role="alert">
        <div className="cm-det-notice-row">
          <span>
            <strong>{t("{name} couldn't start", { name: item.name })}</strong>
            {item.reason && <> · {failureLine(item.reason)}</>}
          </span>
          {item.reason && (
            <TxButton variant="quiet" size="sm" onClick={() => setLogExpanded(value => !value)}>
              {logExpanded ? t("Hide full output") : t("Full output")}
            </TxButton>
          )}
        </div>
        {logExpanded && item.reason && <pre className="cm-sheet-log">{item.reason}</pre>}
      </div>
    )}

    {is3m && sourceInfo?.hasUpdate && sourceInfo.latestVersion && (
      <div className="cm-det-notice" data-tone="ember">
        <div className="cm-det-notice-row">
          <span>
            <strong>{t("Update available")}</strong> · v{item.version} → v{sourceInfo.latestVersion}
          </span>
          <div className="cm-det-notice-actions">
            {sourceInfo.latestUrl && (
              <a className="cm-link" href={sourceInfo.latestUrl} target="_blank" rel="noreferrer">
                {t("Release page")} ↗
              </a>
            )}
            <TxButton variant="primary" size="sm" disabled={busy} onClick={() => onOpenUpgrade(sourceInfo.repo ?? repoUrl)}>
              <TxIcon name="download-box" />{t("Upgrade to v{version}", { version: sourceInfo.latestVersion })}
            </TxButton>
          </div>
        </div>
      </div>
    )}

    <div className="cm-det-tabs" role="tablist">
      <button type="button" className="cm-det-tab" role="tab" aria-selected={tab === "overview"} onClick={() => setTab("overview")}>
        {t("Overview")}
      </button>
      <button type="button" className="cm-det-tab" role="tab" aria-selected={tab === "capabilities"} onClick={() => setTab("capabilities")}>
        {t("Panels & capabilities")}
        <span className="cm-det-tab-count">{capabilityCount}</span>
      </button>
    </div>

    {tab === "capabilities" ? (
      <div className="cm-det-content">
        <section className="cm-det-section" aria-label={t("Workspace panels")}>
          <h2>{t("Workspace panels")}</h2>
          {item.panels.length > 0
            ? <div className="cm-ed-chips">{item.panels.map(panel => <span key={panel} className="cm-ed-chip"><TxIcon name="columns" />{panel}</span>)}</div>
            : <p className="cm-faint">{t("None")}</p>}
        </section>
        <section className="cm-det-section" aria-label={t("AI actions")}>
          <h2>{t("AI actions")}</h2>
          {item.actions.length > 0 ? (
            <table className="cm-param-table">
              <thead>
                <tr>
                  <th>{t("Action")}</th>
                  <th>{t("Description")}</th>
                </tr>
              </thead>
              <tbody>
                {item.actions.map(action => (
                  <tr key={action.name}>
                    <td>{action.name}</td>
                    <td>{action.title}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : (
            <p className="cm-faint">{t("None")}</p>
          )}
        </section>
      </div>
    ) : (
      <>
        {src ? (
          <section className="cm-det-stage cm-surface-panel" data-status={item.state}>
            <div className={`cm-det-stage-media${darkOnly ? " cm-shot-framed" : ""}`}>
              <img src={src} alt={item.name} />
            </div>
            <div className="cm-det-stage-info">
              <div className="cm-det-spec-group">
                <div className="cm-det-spec-heading">{t("Module info")}</div>
                <dl className="cm-det-specs">
                  {specRows.map(row => (
                    <div key={row.label}>
                      <dt>{row.label}</dt>
                      <dd className={row.mono ? "cm-mono" : undefined}>{row.value}</dd>
                    </div>
                  ))}
                </dl>
              </div>
            </div>
          </section>
        ) : (
          <section className="cm-det-stage cm-surface-panel" data-no-media="true">
            <div className="cm-det-stage-flat">
              {specRows.map(row => (
                <div key={row.label}>
                  <span className="cm-det-flat-k">{row.label}</span>
                  <span className={`cm-det-flat-v${row.mono ? " cm-mono" : ""}`}>{row.value}</span>
                </div>
              ))}
            </div>
          </section>
        )}

        {item.summary && (
          <div className="cm-det-content">
            <section className="cm-det-section" aria-label={t("About")}>
              <h2>{t("About")}</h2>
              <p><Linked text={item.summary} /></p>
            </section>
          </div>
        )}
      </>
    )}
  </article>;
}
