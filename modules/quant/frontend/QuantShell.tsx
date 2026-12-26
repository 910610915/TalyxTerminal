import { requestPanelBack, usePanelBack } from "@talyx/sdk";
import { SnapshotReport } from "./shared/SnapshotReport";
import { reviewName } from "./shared/Workbench";
import { FlushContext } from "./shared/draft";
import { t } from "./i18n";
import { QuantTrail } from "./quantTrail";
import { usePanelLabel } from "./panelLabel";
import { useEffect, useMemo, useRef, useState, type MutableRefObject } from "react";
import { ContractError, TxButton, TxDialog, TxIcon, TxInput, TxPopover, TxSelect, TxToastProvider, type Json, type LeaveDecision, type ModuleContext, type TxMenuItem } from "@talyx/sdk";
import "./ui/research.css";
import "./shared/researchLayout.css";
import "./quantShell.css";
import { ObjectNavigation, type FolderAction, type ObjectAction } from "./ObjectNavigation";
import { QuantHome } from "./home/QuantHome";
import { ObjectsPage } from "./home/ObjectsPage";
import { LibraryPage, useLibrary } from "./library/LibraryPage";
import { NotebookPage } from "./NotebookPage";
import { PackagesPage } from "./PackagesPage";
import { SignalPage } from "./signal/SignalPage";
import { StrategyPage } from "./strategy/StrategyPage";
import { AllocationPage } from "./allocation/AllocationPage";
import { KINDS, api as objectApi, legacyArchiveFromError, useEvent, useThrottled, type Kind, type LegacyArchiveInfo, type ObjectDetail, type ObjectList, type ObjectRow, type ObjectSummary, type RunView, type Preset } from "./objects";
import { libraryApi } from "./library/api";
import type { SweepFields } from "./sweep";

/** Scheme Y panel state: clean generic keys for QuantShell and flagship pages. */
export interface ShellState {
  objectId?: string;
  runId?: string;
  runCell?: number;
  compareRunId?: string;
  view?: "work" | "results";
  tab?: string;
  side?: "setup" | "code" | "both" | "none" | "runs";
  sideSize?: number;
  setupWidth?: number;
  bottom?: number;
  section?: string;
  all?: boolean;
  /** Parameter sweep setup fields (range toggles per numeric param). */
  sweep?: {on: boolean; fields: SweepFields};
  /** Top-level section routes (Home is the default when none of these or objectId are set). */
  library?: boolean;
  itemId?: string;
  versionId?: string;
  libraryTab?: string;
  objects?: boolean;
  objectsSort?: {kind: Kind; label: string; direction: 1 | -1};
  packages?: boolean;
  from?: string;
}

export interface ShellHandle { navigate(state: ShellState): void }

/** Navigation/browsing keys that do not dirty the saved workspace state. */
const BROWSING = new Set<string>([
  "runId", "runCell", "compareRunId", "view", "tab", "section", "all", "libraryTab",
]);

export function browsingOnly(before: ShellState, after: ShellState): boolean {
  const keys = new Set([...Object.keys(before), ...Object.keys(after)]) as Set<keyof ShellState>;
  return [...keys].every(key => BROWSING.has(key) || JSON.stringify(before[key]) === JSON.stringify(after[key]));
}

export interface PanelHost {
  module: ModuleContext;
  flush: {current: (() => boolean | Promise<boolean>) | null};
  leave: {reason: "close" | "detach"; confirmed: boolean; guard: (() => LeaveDecision) | null};
  detached: Map<string, {name: string; running: number}>;
}

/** Parse a canonical `openTarget` string into a clean Scheme Y ShellState. */
export function parseOpenTarget(target: string): ShellState {
  if (target === "home" || target === "research") return {};
  if (target === "objects") return {objects: true};
  if (target === "packages") return {packages: true};
  if (target === "library") return {library: true};
  if (target.startsWith("library:")) {
    const rest = target.slice(8);
    const sep = rest.indexOf(":");
    if (sep >= 0) {
      const itemId = rest.slice(0, sep);
      const versionId = rest.slice(sep + 1);
      return {library: true, ...(itemId ? {itemId} : {}), ...(versionId ? {versionId} : {})};
    }
    return {library: true, ...(rest ? {itemId: rest} : {})};
  }
  if (target.startsWith("run:")) return {runId: target.slice(4), view: "results"};
  if (target.startsWith("object:")) return {objectId: target.slice(7)};
  return target ? {objectId: target} : {};
}

const KNOWN_KEYS: (keyof ShellState)[] = [
  "objectId", "runId", "runCell", "compareRunId", "view", "tab", "side", "sideSize", "setupWidth", "bottom", "section", "all",
  "sweep", "library", "itemId", "versionId", "libraryTab", "objects", "objectsSort", "packages", "from",
];

/** Reads a saved panel state or canonical openTarget; drops legacy pre-v0.4 research shell state. */
export function readShellState(value: Json): ShellState {
  if (value === null || typeof value !== "object" || Array.isArray(value)) return {};
  if ("workId" in value || "topicId" in value || "workbench" in value) return {};
  const target = value.objectId;
  if (typeof target === "string" && Object.keys(value).length === 1) {
    return parseOpenTarget(target);
  }
  const state = Object.fromEntries(KNOWN_KEYS.filter(key => key in value).map(key => [key, value[key]])) as ShellState;
  const legacyView = (value as Record<string, unknown>).strategyView;
  if (!state.view && (legacyView === "work" || legacyView === "results")) state.view = legacyView;
  return state;
}

/** Leaving one object for another keeps workspace scope and user-sized pane geometry. */
const forObject = (state: ShellState, objectId: string | undefined, runId?: string): ShellState => ({
  ...(state.all !== undefined ? {all: state.all} : {}),
  ...(state.bottom !== undefined ? {bottom: state.bottom} : {}),
  ...(state.setupWidth !== undefined ? {setupWidth: state.setupWidth} : {}),
  ...(state.sideSize !== undefined ? {sideSize: state.sideSize} : {}),
  ...(objectId ? {objectId} : {}),
  ...(runId ? {runId, view: "results" as const} : {}),
});

type Dialog = {kind: "rename" | "move" | "delete"; item: ObjectSummary} | {kind: "folder"; action: FolderAction; folderKind: Kind; name?: string};

export function QuantShell({ctx, host, stateRef, register}: {ctx: ModuleContext; host: PanelHost; stateRef: MutableRefObject<ShellState>; register(handle: ShellHandle | null): void}) {
  const api = useMemo(() => objectApi(ctx), [ctx]);
  const libraryApiOf = useMemo(() => libraryApi(ctx), [ctx]);
  const [state, setState] = useState(stateRef.current);
  const [list, setList] = useState<ObjectList | null>(null);
  const [query, setQuery] = useState("");
  const [detail, setDetail] = useState<ObjectDetail | null>(null);
  const [snapshot, setSnapshot] = useState<RunView | null>(null);
  const report = snapshot && snapshot.id === state.runId && (snapshot.cell ?? null) === (state.runCell ?? null) ? snapshot : null;
  const detailRef = useRef<ObjectDetail | null>(null);
  detailRef.current = detail;
  const listSeq = useRef(0);
  const [error, setError] = useState<string | null>(null);
  const [archiveNotice, setArchiveNotice] = useState<LegacyArchiveInfo | null>(null);
  const [navOpen, setNavOpen] = useState(false);
  const [dialog, setDialog] = useState<Dialog | null>(null);
  const [wide, setWide] = useState(false);
  const [presets, setPresets] = useState<Preset[]>([]);
  const root = useRef<HTMLDivElement>(null);
  const fail = (reason: unknown) => setError(reason instanceof Error ? reason.message : String(reason));

  const receive = (value: ObjectDetail) => {
    if (value.id !== stateRef.current.objectId || (detailRef.current?.id === value.id && value.version < detailRef.current.version)) return;
    detailRef.current = value;
    setDetail(value);
  };
  useEffect(() => {void api.presets().then(value => setPresets(value.items), fail);}, [api]);

  const trail = useRef(new QuantTrail());
  const replace = (next: ShellState, remember = true) => {
    if (remember) {
      const from = stateRef.current;
      const order = from.view === "results" && next.view === "work" && next.section === "orders" && next.tab === "log";
      trail.current.visit(order ? {...from, section: "orders"} : from, next);
    }
    const clean = Object.fromEntries(Object.entries(next).filter(([, value]) => value !== undefined)) as ShellState;
    const derived = browsingOnly(stateRef.current, clean);
    stateRef.current = clean; setState(clean); ctx.panel?.stateChanged({derived});
  };
  const update = (patch: Partial<ShellState>) => {
    const current = stateRef.current;
    if (state.objectId !== current.objectId || state.library !== current.library || state.itemId !== current.itemId) return;
    if ("runId" in patch && (current.runId !== state.runId || current.view !== state.view || current.runCell !== state.runCell)) return;
    const next = {...current, ...patch};
    if (current.runId !== next.runId && !("runCell" in patch)) delete next.runCell;
    if ((current.runId !== next.runId || current.runCell !== next.runCell) && !("section" in patch)) delete next.section;
    if (next.runId && next.runId === next.compareRunId) delete next.compareRunId;
    replace(next);
  };

  const destination = useRef(0);
  const leave = async (go: () => void) => {
    const ticket = ++destination.current;
    if (host.flush.current && !await host.flush.current()) return;
    if (ticket === destination.current) go();
  };
  const previous = trail.current.previous(state);
  const back = () => {
    const from = stateRef.current;
    const page = trail.current.previous(from);
    const restore = () => {
      setNavOpen(false);
      setError(null);
      replace(page ? trail.current.pop(from) : forObject(from, from.packages ? from.from : undefined), false);
    };
    if (page?.objectId && page.objectId === from.objectId) {
      ++destination.current;
      restore();
    } else void leave(restore);
  };
  usePanelBack(ctx, () => {
    if (!previous) return false;
    back();
    return true;
  });
  const unavailable = (id?: string) => {
    if (id) trail.current.forget(id);
    setError(null);
    replace(forObject(stateRef.current, undefined), false);
  };
  const openObject = (objectId: string | undefined, runId?: string, runCell?: number) => {
    setNavOpen(false); setError(null);
    if (objectId !== undefined && objectId === stateRef.current.objectId && runId === undefined && !stateRef.current.packages && !stateRef.current.library && !stateRef.current.objects) return;
    void leave(() => replace({...forObject(stateRef.current, objectId, runId), runCell}));
  };
  const openLibrary = (itemId?: string, versionId?: string) => {
    setNavOpen(false); setError(null);
    void leave(() => replace({...forObject(stateRef.current, undefined), library: true, ...(itemId ? {itemId} : {}), ...(versionId ? {versionId} : {})}));
  };
  const openObjects = () => {
    setNavOpen(false); setError(null);
    void leave(() => replace({...forObject(stateRef.current, undefined), objects: true}));
  };
  const openPackages = () => {
    setNavOpen(false); setError(null);
    const from = stateRef.current.objectId;
    void leave(() => replace({...forObject(stateRef.current, undefined), packages: true, ...(from !== undefined ? {from} : {})}));
  };
  const showVersion = (versionId: string) => void api.libraryVersion(versionId).then(version => openLibrary(version.itemId, versionId), fail);
  const openRun = (runId: string, cell?: number) => openObject(undefined, runId, cell);
  const openBeside = (objectId: string, runId?: string, runCell?: number) =>
    void ctx.platform.panels.open({type: "quant.workspace", state: runId ? {runId, view: "results", ...(runCell != null ? {runCell} : {})} : {objectId}}).catch(fail);

  useEffect(() => {
    register({
      navigate: next => {
        if (next.library) openLibrary(next.itemId, next.versionId);
        else if (next.objects) openObjects();
        else if (next.packages) openPackages();
        else openObject(next.objectId, next.runId, next.runCell);
      },
    });
    return () => register(null);
  }, []);

  useEffect(() => {
    const element = root.current!;
    const observer = new ResizeObserver(() => setWide(element.clientWidth >= 1150));
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  // Navigation list: this workspace or all workspaces, throttled to <= 1 refresh/sec on run events.
  const all = state.all === true;
  const workspaceId = ctx.workspace.identity.get()?.workspaceId ?? null;
  const loadList = () => {
    const seq = ++listSeq.current;
    return api.list({all, ...(query.trim() ? {query: query.trim()} : {})}).then(
      value => {if (seq === listSeq.current) setList(value);},
      reason => {if (seq === listSeq.current) fail(reason);},
    );
  };
  useEffect(() => {void loadList();}, [all, query]);
  const library = useLibrary(ctx, libraryApiOf, query);
  const listChanged = useThrottled(() => void loadList());
  useEvent(ctx, "quant.object_changed", listChanged, () => {
    setError(null);
    void loadList();
    const objectId = stateRef.current.objectId;
    if (objectId !== undefined) void api.read(objectId).then(receive, fail);
  });
  useEvent(ctx, "quant.object_run_changed", listChanged);
  useEvent(ctx, "quant.library_changed", () => {
    listChanged();
    const current = detailRef.current;
    if (current?.refs?.length) void api.read(current.id).then(receive, fail);
  });

  // A saved run can outlive its project. Resolve ownership before opening any editable files.
  useEffect(() => {
    if (state.objectId && detailRef.current?.id === state.objectId) return;
    let live = true;
    setDetail(null);
    setSnapshot(null);
    const resolve = async () => {
      let objectId = state.objectId;
      if (state.runId) {
        const run = await api.run(state.runId, state.runCell);
        if (!live) return;
        if (!run.editableObjectId) {
          if (workspaceId && run.workspaceId !== workspaceId) {
            throw new Error(t("Open this report in the workspace that ran it."));
          }
          setSnapshot(run);
          if (objectId) replace({...stateRef.current, objectId: undefined, view: "results"}, false);
          return;
        }
        objectId = run.editableObjectId;
      }
      if (!objectId) return;
      const value = await api.open(objectId);
      if (!live) return;
      setDetail(value);
      if (objectId !== state.objectId) replace({...stateRef.current, objectId, view: "results"}, false);
    };
    void resolve().catch(reason => {
      if (!live) return;
      if (!state.runId && reason instanceof ContractError && reason.code === "not_found") {
        const archive = legacyArchiveFromError(reason);
        if (archive) setArchiveNotice(archive);
        unavailable(state.objectId);
      } else fail(reason);
    });
    return () => {live = false;};
  }, [state.objectId, state.runId, state.runCell, workspaceId]);

  useEvent(ctx, "quant.object_changed", payload => {
    const change = payload as {objectId?: string; version?: number};
    if (detail === null || change.objectId !== detail.id || (typeof change.version === "number" && change.version <= detail.version)) return;
    void api.read(detail.id).then(receive, reason => {
      if (reason instanceof ContractError && reason.code === "not_found" && stateRef.current.objectId === detail.id) unavailable(detail.id);
      else fail(reason);
    });
  });

  const libraryItem = state.library && state.itemId !== undefined && library.items !== null
    ? library.items.find(item => item.itemId === state.itemId) ?? null
    : null;
  const name = state.packages ? t("Packages") : state.objects ? t("Quant") : state.library ? t("Library")
    : report ? reviewName(report.summary.name, report.number, report.cellLabel) : detail === null ? t("Quant") : detail.name;

  const kind = state.packages || state.objects || state.library ? undefined
    : report?.objectKind ?? (detail?.id === state.objectId ? detail?.kind : undefined);
  const displayTitle = usePanelLabel(ctx, kind, !!report || state.view === "results", name);
  const tooltip = displayTitle === name ? name : displayTitle + "\n" + name;
  // Only the presentation changes. Keep canonical object names in references and Agent context.
  useEffect(() => { ctx.panel?.setTitle(displayTitle); }, [ctx, displayTitle]);

  useEffect(() => {
    if (report) {
      ctx.view.report({summary: name, refs: {objectId: null, runId: report.id}, facts: [name, t("Read only")],
        openTargets: [{kind: "run", key: `run:${report.id}`, label: name}]});
      return;
    }
    if (state.packages) {
      ctx.view.report({summary: t("Quant packages"), refs: {objectId: null, runId: null}, facts: [t("Quant packages")], openTargets: [{kind: "packages", key: "packages", label: t("Packages")}]});
      return;
    }
    if (state.objects) {
      ctx.view.report({summary: t("All objects"), refs: {objectId: null, runId: null}, facts: [t("All objects")], openTargets: [{kind: "objects", key: "objects", label: t("All objects")}]});
      return;
    }
    if (state.library) {
      const libKey = state.itemId ? (state.versionId ? `library:${state.itemId}:${state.versionId}` : `library:${state.itemId}`) : "library";
      ctx.view.report({
        summary: libraryItem === null ? t("Quant library") : t("Library item {name}", { name: libraryItem.name }),
        refs: {objectId: null, runId: null},
        facts: libraryItem === null ? [t("Quant library")] : [t("Library item: {name}", { name: libraryItem.name }), t("Status: {state}", { state: libraryItem.stateLabel })],
        openTargets: [{kind: "library", key: libKey, label: libraryItem === null ? t("Library") : libraryItem.name}],
      });
      return;
    }
    ctx.view.report({
      summary: detail === null ? t("Quant home") : `${KINDS[detail.kind].label} ${detail.name}`,
      refs: {objectId: detail === null ? null : detail.id, runId: state.runId ?? null},
      facts: detail === null ? [t("Quant home")] : [`${KINDS[detail.kind].label}: ${detail.name}`],
      openTargets: detail === null
        ? [{kind: "home", key: "home", label: t("Quant home")}]
        : [{kind: detail.kind, key: `object:${detail.id}`, label: detail.name}, ...(state.runId ? [{kind: "run", key: `run:${state.runId}`, label: t("{name} run", { name: detail.name })}] : [])],
    });
  }, [detail?.id, report, name, state.runId, state.library, state.itemId, state.versionId, state.packages, state.objects]);

  const create = async (kind: Kind, folder?: string, preset?: string) => {
    const ticket = ++destination.current;
    if (host.flush.current && !await host.flush.current()) return;
    const created = await api.create(kind, folder, preset);
    if (ticket !== destination.current) return;
    detailRef.current = created;
    setDetail(created);
    // Open cleanly in Work view with Setup open by default for Strategy (no stale tab:"code" bug).
    setNavOpen(false); setError(null);
    replace({
      ...forObject(stateRef.current, created.id),
      view: "work",
      ...(kind === "strategy" ? {side: "setup"} : {}),
    });
  };
  const onFolder = (action: FolderAction, folderKind: Kind, folderName?: string) => {
    if (action === "delete") void api.deleteFolder(folderKind, folderName!).catch(fail);
    else setDialog({kind: "folder", action, folderKind, name: folderName});
  };
  const onObject = (action: ObjectAction, item: ObjectSummary) => void leave(() => setDialog({kind: action, item: detailRef.current?.id === item.id ? detailRef.current : item}));
  const menu: TxMenuItem[] = detail === null ? [] : [
    {id: "quant-defaults", label: t("Quant defaults"), icon: "settings", onSelect: () => ctx.platform.settings.open("quant")},
    {id: "packages", label: t("Packages"), icon: "box", detail: t("Python packages for notebooks, research and strategies"), separated: true, onSelect: openPackages},
    {id: "rename", label: t("Rename…"), icon: "edit", separated: true, onSelect: () => onObject("rename", detail)},
    {id: "move", label: t("Move to folder…"), icon: "folder", onSelect: () => onObject("move", detail)},
    {id: "delete", label: t("Delete…"), icon: "trash", tone: "danger", onSelect: () => onObject("delete", detail)},
  ];

  const navigation = <ObjectNavigation list={list} all={all} onAll={value => update({all: value})} query={query} onQuery={setQuery} current={state.library ? undefined : state.objectId}
    workspaceId={workspaceId} onOpen={id => openObject(id)} onCreate={(kind, folder, preset) => void create(kind, folder, preset).catch(fail)} presets={presets} onFolder={onFolder} onObject={onObject}
    library={library.items} libraryCurrent={state.library ? state.itemId ?? null : undefined} onLibrary={itemId => openLibrary(itemId)} onExpand={openObjects}
    onHome={() => {setNavOpen(false); openObject(undefined);}} />;

  const icon = state.packages ? "box" : state.objects ? "list" : state.library ? "bookmark" : detail === null ? "flask" : KINDS[detail.kind].icon;
  const titleText = <><TxIcon name={icon} /><span className="qx-title-name">{name}</span></>;
  const onObjectPage = state.objectId !== undefined && !state.library && !state.packages && !state.objects;
  const backText = previous?.view === "results" && previous.objectId === state.objectId
    ? (previous.section === "orders" ? t("Back to orders") : t("Back to results"))
    : previous ? t("Back") : t("Quant home");
  const title = onObjectPage
    ? <><TxButton size="sm" variant="quiet" className="qx-back" aria-label={backText} title={backText} onClick={() => { if (!requestPanelBack(ctx)) back(); }}>
        <TxIcon name="arrow-left" /><span>{backText}</span>
      </TxButton><TxPopover flush open={navOpen} onOpenChange={setNavOpen} label={t("Quant navigation")} className="qx-nav-pop"
        trigger={<TxButton size="sm" variant="quiet" className="qx-title" title={tooltip}>
          <span className="qx-title-name">{displayTitle}</span><TxIcon name="chevron-down" />
        </TxButton>}>{navigation}</TxPopover></>
    : wide
    ? <TxButton size="sm" variant="quiet" className="qx-title" onClick={() => {if (detail !== null && !state.library && !state.packages) onObject("rename", detail); else if (!state.library) openObject(undefined);}}
      title={detail !== null && !state.library && !state.packages ? t("Rename") : name}>{titleText}</TxButton>
    : <TxPopover flush open={navOpen} onOpenChange={setNavOpen} label={t("Quant navigation")} className="qx-nav-pop"
      trigger={<TxButton size="sm" variant="quiet" className="qx-title">{titleText}<TxIcon name="chevron" className="qx-title-chevron" /></TxButton>}>{navigation}</TxPopover>;

  return <FlushContext.Provider value={host.flush}><TxToastProvider><div className="qx" ref={root}>
    {wide && state.packages && <aside className="qx-nav">{navigation}</aside>}
    <main className="qx-main">
      {error && <div className="qx-page-error" role="alert"><span>{error}</span><TxButton size="sm" variant="quiet" onClick={() => setError(null)}>{t("Dismiss")}</TxButton></div>}
      {state.packages ? <PackagesPage ctx={ctx} api={api} title={title} onBack={back} />
        : state.objects ? <ObjectsPage initialSort={state.objectsSort} rows={(list?.items ?? []) as ObjectRow[]} all={all} onAll={value => update({all: value})} onBack={back}
          onLibrary={() => openLibrary()} onOpen={row => openObject(row.id, row.representative.run ?? undefined)} />
        : state.library ? <LibraryPage ctx={ctx} state={state} update={update} onHome={back} onOpenObject={id => openObject(id)} onOpenVersion={showVersion} onOpenRun={openRun} />
        : report ? <SnapshotReport key={`${report.id}:${state.runCell ?? ""}`} ctx={ctx} run={report} title={displayTitle} state={state} update={update}
            onHome={back} onNotebook={id => openObject(id)} />
        : state.objectId !== undefined && detail?.id === state.objectId ? detail.kind === "notebook"
          ? <NotebookPage key={detail.id} ctx={ctx} host={host} api={api} detail={detail} title={title} menu={menu} onOpenObject={openBeside}
            panelKey={ctx.panelRef ? ctx.panelRef.panelId : ctx.viewRef!.viewInstanceId} onPackages={openPackages} />
          : detail.kind === "strategy"
          ? <StrategyPage key={detail.id} ctx={ctx} api={api} detail={detail} onDetail={receive} state={state} update={update} title={title} menu={menu}
            onLibrary={showVersion}
            onOpenObject={id => openObject(id)} />
          : detail.kind === "allocation"
          ? <AllocationPage key={detail.id} ctx={ctx} api={api} detail={detail} onDetail={receive} state={state} update={update} title={title} menu={menu}
            onOpenObject={id => openObject(id)} />
          : <SignalPage key={detail.id} ctx={ctx} api={api} detail={detail} onDetail={receive} state={state} update={update} title={title} menu={menu}
            onLibrary={showVersion}
            onOpenObject={id => openObject(id)} />
        : state.runId ? <div className="qx-bar"><TxButton size="sm" variant="quiet" onClick={back}>{t("Back")}</TxButton></div>
        : state.objectId !== undefined ? <div className="qx-bar">{title}</div>
          : <QuantHome ctx={ctx} all={all} onAll={value => update({all: value})} presets={presets}
              archiveNotice={archiveNotice} onDismissArchiveNotice={() => setArchiveNotice(null)}
              onOpen={(id, runId) => openObject(id, runId)}
              onCreate={(kind, preset) => void create(kind, undefined, preset).catch(fail)}
              onOpenObjects={openObjects} onOpenLibrary={openLibrary} onOpenPackages={openPackages} />}
    </main>
    {dialog !== null && <ShellDialog dialog={dialog} list={list} onClose={() => setDialog(null)} onDone={action => action.then(() => setDialog(null), fail)} api={api}
      onDeleted={id => {if (id === stateRef.current.objectId) unavailable(id); else trail.current.forget(id);}} />}
  </div></TxToastProvider></FlushContext.Provider>;
}

function ShellDialog({dialog, list, api, onClose, onDone, onDeleted}: {dialog: Dialog; list: ObjectList | null; api: ReturnType<typeof objectApi>;
  onClose(): void; onDone(action: Promise<unknown>): void; onDeleted(id: string): void}) {
  const folders = list === null ? [] : list.folders.filter(item => item.kind === (dialog.kind === "folder" ? dialog.folderKind : dialog.item.kind));
  const initial = dialog.kind === "rename" ? dialog.item.name : dialog.kind === "move" ? dialog.item.folder ?? "" : dialog.kind === "folder" ? dialog.name ?? "" : "";
  const [text, setText] = useState(initial);
  const [fresh, setFresh] = useState(false);
  const [asked, setAsked] = useState(false);
  const field = useRef<HTMLInputElement>(null);
  const valid = dialog.kind === "delete" || dialog.kind === "move" || text.trim().length > 0;
  const submit = () => {
    if (!valid) {setAsked(true); field.current?.focus(); return;}
    if (dialog.kind === "folder") onDone(dialog.action === "create" ? api.createFolder(dialog.folderKind, text.trim()) : api.renameFolder(dialog.folderKind, dialog.name!, text.trim()));
    else if (dialog.kind === "rename") onDone(api.update(dialog.item, {name: text.trim()}));
    else if (dialog.kind === "move") onDone(api.update(dialog.item, {folder: text.trim() || null}));
    else {const id = dialog.item.id; onDone(api.remove(id).then(() => onDeleted(id)));}
  };
  const titles = {rename: t("Rename"), move: t("Move to folder"), delete: t("Delete"), folder: dialog.kind === "folder" && dialog.action === "rename" ? t("Rename folder") : t("New folder")};
  return <TxDialog open onOpenChange={open => {if (!open) onClose();}} title={titles[dialog.kind]}
    footer={<><TxButton onClick={onClose}>{t("Cancel")}</TxButton><TxButton variant="primary" onClick={submit}>{dialog.kind === "delete" ? t("Delete") : dialog.kind === "move" ? t("Move") : dialog.kind === "folder" && dialog.action === "create" ? t("Create") : t("Rename")}</TxButton></>}>
    {dialog.kind === "delete" ? <p>{t("Delete {name}? Its code is removed with it.", { name: dialog.item.name })}</p>
      : dialog.kind === "move" && !fresh ? <TxSelect aria-label={t("Folder")} value={text} onChange={event => {if (event.target.value === "\u0000new") {setFresh(true); setText("");} else setText(event.target.value);}}>
        <option value="">{t("No folder")}</option>{folders.map(item => <option key={item.name} value={item.name}>{item.name}</option>)}<option value={"\u0000new"}>{t("New folder…")}</option>
      </TxSelect>
        : <TxInput ref={field} autoFocus aria-label={t("Name")} placeholder={dialog.kind === "move" || dialog.kind === "folder" ? t("Folder name") : t("Name")} value={text} aria-invalid={asked && !valid || undefined}
          onChange={event => setText(event.target.value)} onKeyDown={event => {if (event.key === "Enter") submit();}} />}
  </TxDialog>;
}
