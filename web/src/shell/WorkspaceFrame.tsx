import { useWorkspaceBack } from "./workspaceBack";
import { ShellHomeBar } from "./ShellTopBar";
import { isHomeModule } from "./homeModules";
import { t } from "./i18n";
import { lazy, Suspense, useCallback, useContext, useEffect, useRef, useState } from "react";
import type { SerializedDockview } from "dockview-react";
import { failure, translator, useTxToast, type CommunityOpenTarget, type Platform } from "@talyx/sdk";
import type { JsonValue } from "@talyx/sdk-ui";
import { platformRuntime } from "../kernel/runtime";
import { RegisteredPanelHost } from "../kernel/RegisteredPanelHost";
import { ExperienceShellStyles } from "./ExperienceShellStyles";
import { ExperienceDockview, type DockController } from "./ExperienceDockview";
import { ModulePresentationContext } from "./dockParts";
import { ModuleMenu, ShellConfirm, WorkspaceLauncher, type ShellSavedWorkspace } from "./ShellMenus";
import { shellModuleChoices, useShellAlerts, useWorkspaceTabs, type ShellAttention, type ShellWorkspaceTab } from "./shellChrome";
import { SavedWorkspaceDialogs, useSavedWorkspaces, type SavedWorkspace } from "./savedWorkspaces";
import { change, followSaved, saveWorkspace, unsaved, type ShellPanel } from "./workspaceChanges";
import { composeWorkspace, renameSavedWorkspace, rollbackSaved, writeSaved } from "./workspacePersistence";
import { useWorkspaceAutoSave } from "./workspaceAutoSave";
import { detail, useWorkspaceFrameState } from "./workspaceFrameState";
import { useFramePanels, useFrameRequests } from "./workspaceFramePanels";
import { BANNER_WINDOW_ACTIVE_EVENT } from "./InAppNotificationBanner";
import { workspaceFrameId, workspaceWindowChannel, workspaceWindowCommand, type OpenWorkspace, type WorkspaceToastNotice } from "./workspaceWindows";

const WorkspaceCommandHeader = lazy(() => import("./WorkspaceCommandHeader"));

function PanelView({ panel, onActivate, onTitle, onState, registerState }: {
  panel: ShellPanel; onActivate: () => void; onTitle: (title: string) => void;
  onState: (state: JsonValue, how?: { derived: boolean }) => void; registerState: (id: string, read: (() => JsonValue) | null) => void;
}) {
  const presentation = useContext(ModulePresentationContext);
  return <RegisteredPanelHost id={panel.id} owner={panel.kind.slice("module:".length)} state={panel.state} title={panel.title}
    active={presentation.active} visible={presentation.visible} onActivate={onActivate} onTitleChange={onTitle}
    onStateChange={onState} registerState={registerState} />;
}

/** One open workspace in its own frame: its top bar, its panels, and saving it. */
export function WorkspaceFrame() {
  const workspaceId = workspaceFrameId()!;
  const kernel = platformRuntime().kernel;
  const toast = useTxToast();
  const say = useCallback((title: string, failed = false) => toast({ title, tone: failed ? "failed" : "info" }), [toast]);
  const layoutReader = useRef<(() => SerializedDockview) | null>(null);
  const dockControllerRef = useRef<DockController | null>(null);
  const dirtyRef = useRef(false);
  const { workspace, runtimeReady, ref, commit, readers, live, flush, syncDirty, rolledBackSaves } = useWorkspaceFrameState(workspaceId, say, layoutReader, dirtyRef);
  const [saving, setSaving] = useState(false);
  const savingRef = useRef(false);
  const [openWorkspaces, setOpenWorkspaces] = useState<OpenWorkspace[]>([]);
  const [dirtyIds, setDirtyIds] = useState<string[]>([]);
  const [, bumpKernel] = useState(0);
  useEffect(() => kernel.change.watch(() => bumpKernel(value => value + 1)), [kernel]);
  const isDirty = Boolean(workspace && (unsaved(workspace) || kernel.prepareLeave("close").some(decision => decision.decision !== "allow")));
  dirtyRef.current = isDirty;
  useEffect(() => {
    if (!workspace) return;
    void workspaceWindowCommand({ kind: "dirty", id: workspaceId, dirty: isDirty }).catch(() => undefined);
    void syncDirty(isDirty).catch(() => undefined);
  }, [workspace, workspaceId, isDirty, syncDirty]);
  const tabs = useWorkspaceTabs(openWorkspaces.filter(record => !isHomeModule(record.workspaceId)).map(record => ({
    id: record.workspaceId,
    name: record.name,
    dirty: record.workspaceId === workspaceId ? isDirty : dirtyIds.includes(record.workspaceId),
  })));
  const alerts = useShellAlerts();
  const moduleChoices = shellModuleChoices(alerts.faults);
  const catalog = useSavedWorkspaces();
  const [renaming, setRenaming] = useState<SavedWorkspace | null>(null);
  const [deleting, setDeleting] = useState<SavedWorkspace | null>(null);
  const [nameMode, setNameMode] = useState<"save" | "rename" | null>(null);
  const [nameInput, setNameInput] = useState("");
  const [nameError, setNameError] = useState<string | null>(null);
  const [renamingCurrent, setRenamingCurrent] = useState(false);
  const renamingCurrentRef = useRef(false);
  const [duplicating, setDuplicating] = useState(false);
  const duplicatingRef = useRef(false);
  const [launcherOpen, setLauncherOpen] = useState(false);
  const [moduleMenu, setModuleMenu] = useState<HTMLElement | null>(null);

  const save = useCallback(async (nameOverride?: string, options?: { silent?: boolean }): Promise<Platform.Saved> => {
    if (savingRef.current) throw failure("conflict", t("The workspace is already saving"));
    const trimmed = nameOverride?.trim();
    if (nameOverride !== undefined && !trimmed) {
      throw failure("invalid_input", t("Workspace name cannot be empty"));
    }
    savingRef.current = true; setSaving(true);
    try {
      const displayName = (owner: string) => translator(owner)(kernel.definitions.get(owner)?.name ?? owner);
      const prepFailures: string[] = [];
      for (const panel of [...kernel.panels.values()]) {
        if (panel.scope.disposed || !panel.instance.prepareSave) continue;
        try {
          await panel.instance.prepareSave();
        } catch (reason) {
          prepFailures.push(`${displayName(panel.ctx.moduleId)}: ${detail(reason)}`);
        }
      }
      if (prepFailures.length > 0) throw new Error(prepFailures.join("; "));
      const current = ref.current!, captured = current.changes, capturedDerived = current.derivedChanges ?? 0;
      const effectiveName = (trimmed || current.name.trim() || t("Untitled")).trim();
      const composed = composeWorkspace(current, layoutReader.current?.() ?? current.dockLayout, id => readers.current.get(id)?.());
      const receipt = await saveWorkspace(
        commit,
        captured,
        () => writeSaved({ name: effectiveName, workspace: composed,
          replace: current.snapshotId ? { snapshotId: current.snapshotId, revision: current.snapshotRevision } : null }),
        // Each module persists what this Save captured.
        saved => kernel.workspace.saved({ workspaceId, snapshotId: saved.snapshotId, panels: composed.panels }, displayName),
        // Restore prior snapshot (or delete unfinished first snapshot) if any module fails to persist.
        saved => rollbackSaved({ snapshotId: saved.snapshotId, revision: saved.revision }),
        rolledBackSaves.current,
        capturedDerived,
      );
      if (effectiveName !== current.name) {
        commit(latest => latest.name === current.name ? { ...latest, name: effectiveName } : latest);
      }
      void catalog.refresh();
      if (!options?.silent) {
        say(unsaved(ref.current!) ? t("Saved; newer changes remain unsaved.") : t("Workspace saved."));
      }
      return receipt;
    } finally { savingRef.current = false; setSaving(false); }
  }, [catalog.refresh, commit, workspaceId, kernel, readers, ref, rolledBackSaves, say]);

  const renameInMemory = useCallback(async (nextName: string): Promise<{ workspaceId: string; name: string }> => {
    const trimmed = nextName.trim();
    if (!trimmed) throw failure("invalid_input", t("Workspace name cannot be empty"));
    commit(current => current.name === trimmed ? current : change(current, { name: trimmed }));
    return { workspaceId, name: trimmed };
  }, [commit, workspaceId]);

  const goHomeTo = useCallback((event: "talyx:shell-home" | "talyx:shell-community", target: CommunityOpenTarget = null) => {
    void workspaceWindowCommand({ kind: "home" }).then(() => window.parent.dispatchEvent(new CustomEvent(event, { detail: target }))).catch(reason => say(detail(reason), true));
  }, [say]);

  const panels = useFramePanels(ref, commit, workspace !== null, say, {
    dockControllerRef,
    saveWorkspace: name => save(name),
    renameWorkspace: renameInMemory,
    openCommunity: target => goHomeTo("talyx:shell-community", target ?? null),
  });
  const managePinnedModules = useCallback(() => goHomeTo("talyx:shell-community", { half: "installed" }), [goHomeTo]);
  useEffect(() => { if (launcherOpen) void catalog.refresh(); }, [launcherOpen, catalog.refresh]);

  // The open workspaces (for the capsules) and whether this frame is the one shown come from the home window.
  useEffect(() => {
    const receive = (event: MessageEvent) => {
      if (event.origin !== location.origin || event.source !== window.parent || event.data?.channel !== workspaceWindowChannel) return;
      if (event.data.opened && !event.data.requestId) setOpenWorkspaces(event.data.opened);
      if (Array.isArray(event.data.dirtyIds)) setDirtyIds(event.data.dirtyIds);
      if (typeof event.data.displayed === "boolean") kernel.displayed.set(event.data.displayed);
    };
    window.addEventListener("message", receive);
    void workspaceWindowCommand({ kind: "list" }).then(setOpenWorkspaces).catch(reason => say(detail(reason), true));
    return () => window.removeEventListener("message", receive);
  }, [kernel, say]);

  // Propagate iframe focus/pointer activity to the outer shell so multi-window banner ownership tracks active workspaces.
  useEffect(() => {
    if (window.parent === window) return;
    const notify = () => {
      try {
        window.parent.dispatchEvent(new Event(BANNER_WINDOW_ACTIVE_EVENT));
      } catch { /* parent unreachable */ }
    };
    window.addEventListener("focus", notify);
    window.addEventListener("pointerdown", notify, true);
    return () => {
      window.removeEventListener("focus", notify);
      window.removeEventListener("pointerdown", notify, true);
    };
  }, []);

  const showFrameToast = useCallback((notice: WorkspaceToastNotice) => {
    toast({
      title: notice.message,
      tone: notice.tone ?? "info",
      ...(notice.actionLabel && notice.actionTarget
        ? {
          duration: 10000,
          action: {
            label: notice.actionLabel,
            onClick: () => {
              void kernel.openTarget(notice.actionTarget!)
                .then(panelRef => {
                  if (typeof window !== "undefined") window.dispatchEvent(new CustomEvent("talyx:settings-close"));
                  kernel.shell?.activate(panelRef);
                })
                .catch(reason => say(detail(reason), true));
            },
          },
        }
        : {}),
    });
  }, [kernel, say, toast]);

  useFrameRequests(workspaceId, ref, workspace !== null, live, save, flush, showFrameToast);

  // Announce ready only after useFramePanels (kernel.shell) and useFrameRequests (message listener) have mounted
  // and platformRuntime().ready() has finished activating enabled module frontends.
  const announcedReadyFor = useRef<string | null>(null);
  useEffect(() => {
    if (!workspace || !runtimeReady || announcedReadyFor.current === workspaceId) return;
    announcedReadyFor.current = workspaceId;
    void workspaceWindowCommand({ kind: "ready", id: workspaceId }).catch(() => undefined);
  }, [workspace, runtimeReady, workspaceId]);

  const resetAutoSaveRef = useRef<() => void>(() => undefined);
  const reportSaveError = useCallback((reason: unknown) => {
    toast({
      id: "workspace-save-error",
      title: t("Workspace wasn't saved"),
      detail: detail(reason),
      tone: "failed",
      duration: Infinity,
      action: { label: t("Retry"), onClick: () => { resetAutoSaveRef.current(); void save().catch(next => reportSaveError(next)); } },
    });
  }, [save, toast]);

  const { autoSave, toggleAutoSave, resetAutoSaveFailure } = useWorkspaceAutoSave({
    workspace,
    saving,
    blocked: nameMode !== null || renamingCurrent,
    onSaveSilent: useCallback(async () => { await save(undefined, { silent: true }); }, [save]),
    onSaveError: reportSaveError,
    onSettingError: useCallback((reason: unknown) => say(detail(reason), true), [say]),
  });
  resetAutoSaveRef.current = resetAutoSaveFailure;

  const duplicateWorkspace = useCallback(async (sourceWorkspaceId: string, sourceName: string) => {
    if (duplicatingRef.current) return;
    duplicatingRef.current = true;
    setDuplicating(true);
    try {
      const copy = await platformRuntime().platform["workspace.copy"]({ workspaceId: sourceWorkspaceId });
      void catalog.refresh();
      await workspaceWindowCommand({ kind: "open", snapshotId: copy.snapshotId, name: copy.name, presentation: null });
      say(t("Saved {name}", { name: copy.name }));
    } catch (reason) {
      say(`${t("Couldn't duplicate {name}", { name: sourceName })}: ${detail(reason)}`, true);
    } finally {
      duplicatingRef.current = false;
      setDuplicating(false);
    }
  }, [catalog.refresh, say]);

  const saveFromUser = useCallback(() => {
    if (savingRef.current || !ref.current) return;
    if (isHomeModule(workspaceId)) { void flush().catch(reportSaveError); return; }
    resetAutoSaveFailure();
    if (!ref.current.snapshotId) {
      setNameError(null);
      setNameInput(ref.current.name === t("Untitled") ? "" : ref.current.name);
      setNameMode("save");
      return;
    }
    void save().catch(reportSaveError);
  }, [ref, resetAutoSaveFailure, save, reportSaveError, workspaceId, flush]);

  const commitName = useCallback(async () => {
    const name = nameInput.trim();
    const current = ref.current;
    if (!name || !current) return;
    const mode = nameMode;
    if (mode === "rename" && current.snapshotId !== null) {
      if (name === current.name) { setNameMode(null); setNameError(null); return; }
      if (renamingCurrentRef.current || savingRef.current) return;
      renamingCurrentRef.current = true;
      setRenamingCurrent(true);
      setNameError(null);
      try {
        const receipt = await renameSavedWorkspace({
          snapshotId: current.snapshotId,
          expectedRevision: current.snapshotRevision,
          name,
        });
        commit(latest => followSaved(latest, {
          kind: "saved",
          snapshotId: receipt.snapshotId,
          name,
          revision: receipt.revision,
          savedAt: receipt.savedAt,
        }));
        setNameMode(null);
        setNameError(null);
        void catalog.refresh();
        say(t("Workspace renamed."));
      } catch (reason) {
        setNameError(detail(reason));
      } finally {
        renamingCurrentRef.current = false;
        setRenamingCurrent(false);
      }
      return;
    }
    setNameMode(null);
    setNameError(null);
    if (name !== current.name) commit(latest => change(latest, { name }));
    if (mode === "save") void save().catch(reportSaveError);
  }, [catalog.refresh, commit, nameInput, nameMode, ref, save, reportSaveError, say]);
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") { event.preventDefault(); saveFromUser(); }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [saveFromUser]);

  const command = useCallback((value: Parameters<typeof workspaceWindowCommand>[0]) => { void workspaceWindowCommand(value).catch(reason => say(detail(reason), true)); }, [say]);
  const closeWorkspaceTab = useCallback((id: string) => {
    if (id === workspaceId && savingRef.current) { say(t("The workspace is still saving. Close it once that finishes.")); return; }
    command({ kind: "close", id });
  }, [command, say, workspaceId]);
  const openFault = useCallback((item: ShellAttention) => goHomeTo("talyx:shell-community", item.id), [goHomeTo]);
  const selectTab = useCallback((tab: ShellWorkspaceTab) => command({ kind: "select", id: tab.id }), [command]);
  const reorderWorkspaces = useCallback((workspaceIds: string[]) => {
    setOpenWorkspaces(current => {
      const byId = new Map(current.map(item => [item.workspaceId, item]));
      const next: OpenWorkspace[] = [];
      for (const id of workspaceIds) {
        const found = byId.get(id);
        if (found) { next.push(found); byId.delete(id); }
      }
      for (const rest of byId.values()) next.push(rest);
      return next;
    });
    command({ kind: "reorder", workspaceIds });
  }, [command]);
  const openModulePicker = useCallback((anchor?: HTMLElement | null) => {
    setModuleMenu(anchor ?? document.querySelector<HTMLElement>(".talyx-ws-tab[aria-pressed='true']"));
  }, []);

  const standalone = isHomeModule(workspaceId);
  const navigateBack = useWorkspaceBack(workspace, panels.activatePanel, () => goHomeTo("talyx:shell-home"));
  if (!workspace) return <ExperienceShellStyles />;
  const currentSavedAt = workspace.snapshotId
    ? (workspace.lastSavedAt ?? catalog.saved.find(entry => entry.snapshotId === workspace.snapshotId)?.savedAt ?? null)
    : null;
  const openSnapshots = new Set(openWorkspaces.map(record => record.snapshotId).filter(Boolean));
  const launcherItems: ShellSavedWorkspace[] = catalog.saved.map(item => ({ id: item.snapshotId, name: item.name, savedAt: item.savedAt, open: openSnapshots.has(item.snapshotId) }));
  const savedItem = (item: ShellSavedWorkspace) => catalog.saved.find(entry => entry.snapshotId === item.id)!;
  const launcher = <WorkspaceLauncher saved={launcherItems} phase={catalog.phase} error={catalog.error} onRetry={() => void catalog.refresh()}
    onNew={() => command({ kind: "open", snapshotId: null, name: t("Untitled"), presentation: {
      workspaceId: crypto.randomUUID(), snapshotId: null, snapshotRevision: null, name: t("Untitled"), panels: [], activePanelId: null, dockLayout: null, changes: 0, savedChanges: 0,
    } })}
    onOpen={item => command({ kind: "open", snapshotId: item.id, name: item.name, presentation: null })}
    onDuplicate={item => { const entry = savedItem(item); void duplicateWorkspace(entry.workspaceId, entry.name); }}
    onRename={item => setRenaming(savedItem(item))} onDelete={item => setDeleting(savedItem(item))}
    duplicateBusy={duplicating}
    external={{ open: launcherOpen, onOpenChange: setLauncherOpen }} />;
  const { panelConfirm, setPanelConfirm } = panels;

  return <div data-screen="workspace" id="talyx-layout-manager-candidate">
    <ExperienceShellStyles />
    <div className="product">
      <Suspense fallback={null}>
        {standalone ? <ShellHomeBar onNavigateBack={navigateBack} active={null} attention={alerts.faults} settingsAlert={alerts.settings} onFault={openFault}
          onNavigate={target => {
            if (target === "workspace") command({ kind: "home" });
            else goHomeTo(target === "home" ? "talyx:shell-home" : "talyx:shell-community");
          }} /> : <WorkspaceCommandHeader onNavigateBack={navigateBack} tabs={tabs} attention={alerts.faults} settingsAlert={alerts.settings} modules={moduleChoices}
          onCommunity={() => goHomeTo("talyx:shell-community")} onFault={openFault} addWorkspace={launcher} onOpenLauncher={() => setLauncherOpen(true)}
          name={workspace.name} saving={saving} autoSave={autoSave} onToggleAutoSave={toggleAutoSave} savedAt={currentSavedAt}
          canDuplicate={workspace.snapshotId !== null} duplicateBusy={duplicating}
          onDuplicate={() => void duplicateWorkspace(workspaceId, workspace.name)}
          nameMode={nameMode} nameInput={nameInput} nameBusy={renamingCurrent} nameError={nameError}
          onBack={() => goHomeTo("talyx:shell-home")}
          onError={message => say(message, true)} onNotice={message => say(message)} workspaceId={workspaceId} onSelectWorkspace={selectTab}
          onReorderWorkspaces={reorderWorkspaces}
          onOpenNewWindow={() => command({ kind: "new-window", id: workspaceId })}
          onCloseWorkspace={() => closeWorkspaceTab(workspaceId)}
          onOpenTabInNewWindow={tab => command({ kind: "new-window", id: tab.id })}
          onCloseTab={tab => closeWorkspaceTab(tab.id)}
          onAddModule={openModulePicker} onAddModuleKind={panels.addModule} onSave={saveFromUser}
          onStartRename={() => { setNameError(null); setNameInput(workspace.name); setNameMode("rename"); }}
          onNameInput={value => { setNameInput(value); if (nameError) setNameError(null); }}
          onCommitName={() => void commitName()} onCancelName={() => { setNameMode(null); setNameError(null); }} />}
      </Suspense>
      <ModuleMenu anchor={moduleMenu} modules={moduleChoices} onOpenChange={open => { if (!open) setModuleMenu(null); }} onPick={panels.addModule} onManageModules={managePinnedModules} />
      <ShellConfirm open={panelConfirm !== null} title={panelConfirm?.title ?? ""} confirm={t("Close")}
        onCancel={() => { panelConfirm?.resolve(false); setPanelConfirm(null); }}
        onConfirm={() => { panelConfirm?.resolve(true); setPanelConfirm(null); }}>
        <p>{panelConfirm?.message}</p>
      </ShellConfirm>
      <SavedWorkspaceDialogs rename={renaming} remove={deleting} say={say} onClose={() => { setRenaming(null); setDeleting(null); }}
        onRenamed={() => { say(t("Workspace renamed.")); void catalog.refresh(); }}
        onDeleted={() => { say(t("Workspace deleted.")); void catalog.refresh(); }} />
      <main>
        <section className="screen is-active">
          <div aria-label={t("TALYX workspace")} data-workspace-screen="operate"
            style={{ background: "var(--tx-panel)", fontFamily: "var(--tx-font)", height: "100%", minHeight: 0, minWidth: 0, overflow: "hidden" }}>
            {/* Dockview's sashes and drag overlays carry their own z-index; isolating the dock keeps them under dialogs such as Settings. */}
            <div className="workspace-shell workspace-shell-dock-only" aria-label={t("Workspace module dock")} data-workspace-surface="dockview"
              style={{ height: "100%", minHeight: 0, minWidth: 0, overflow: "hidden", isolation: "isolate" }}>
              <ExperienceDockview panels={workspace.panels} activePanelId={workspace.activePanelId} initialLayout={workspace.dockLayout}
                  renderModule={panel => <PanelView panel={panel} onActivate={() => panels.activatePanel(panel.id)}
                    onTitle={title => commit(current => {
                      const target = current.panels.find(item => item.id === panel.id);
                      if (!target || target.title === title) return current;
                      return change(current, { panels: current.panels.map(item => item.id === panel.id ? { ...item, title } : item) }, { derived: true });
                    })}
                    onState={(state, how) => commit(current => {
                      const target = current.panels.find(item => item.id === panel.id);
                      if (!target || JSON.stringify(target.state) === JSON.stringify(state)) return current;
                      return change(current, { panels: current.panels.map(item => item.id === panel.id ? { ...item, state } : item) }, how);
                    })}
                    registerState={(id, read) => { if (read) readers.current.set(id, read); else readers.current.delete(id); }} />}
                  onActivatePanel={panels.activatePanel} onRemovePanel={panels.removePanel} onRequestRemovePanel={id => {
                    if (standalone && id === workspaceId + "-main") { goHomeTo("talyx:shell-home"); return false; }
                    return panels.requestPanelClose(id);
                  }}
                  onLayoutChange={(dockLayout, source) => commit(current => {
                    if (source === "panel-sync" && JSON.stringify(current.dockLayout) === JSON.stringify(dockLayout)) return current;
                    return change(current, { dockLayout }, { derived: source === "panel-sync" });
                  })}
                  registerLayoutReader={reader => { layoutReader.current = reader; }}
                  registerDockController={controller => { dockControllerRef.current = controller; }}
                  consumePanelPlacement={panels.consumePanelPlacement}
                  onAddModule={openModulePicker} modules={moduleChoices} onAddModuleKind={panels.addModule} onManageModules={managePinnedModules} />
            </div>
          </div>
        </section>
      </main>
    </div>
  </div>;
}
