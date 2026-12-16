import { lazy, Suspense, useCallback, useContext, useEffect, useRef, useState } from "react";
import { useBackShortcut } from "./workspaceBack";
import { intlLocale, language, TxIcon, useTxToast } from "@talyx/sdk";
import { ExperienceShellStyles } from "./ExperienceShellStyles";
import { HomeRankings } from "./HomeRankings";
import { HomeStone } from "./HomeStone";
import { LauncherArtwork } from "./LauncherArtwork";
import { ModuleIcon } from "./ModuleIcon";
import { ShellHomeBar, type HomeBarTarget } from "./ShellTopBar";
import { MigrationReportModal } from "./MigrationReportDialog";
import { useShellAlerts, type ShellAttention } from "./shellChrome";
import { SavedWorkspaceDialogs, useSavedWorkspaces, type SavedWorkspace } from "./savedWorkspaces";
import { workspaceEntries, type WorkspaceEntry } from "./workspaceCatalog";
import { OpenWorkspacesContext, workspaceWindowCommand } from "./workspaceWindows";
import { moduleLine, moduleName, savedWhen, type LayoutTile } from "./workspaceSummary";
import { homeModuleId } from "./homeModules";
import { freshPanel } from "./workspacePersistence";
import type { WorkspaceState } from "./workspaceChanges";
import { platformRuntime } from "../kernel/runtime";
import { t } from "./i18n";
import "./HomeScreen.css";

const ManagerScreen = lazy(() => import("./ManagerScreen"));
const CommunityScreen = lazy(() => import("./CommunityScreen"));

type Screen = "home" | "manager" | "community";

/** The modules on this computer that offer a panel to open: Community's plane and its count. */
function moduleTiles(): { id: string; name: string }[] {
  return [...platformRuntime().kernel.definitions.values()]
    .filter(item => item.id !== "platform" && Object.values(item.manifest.panels ?? {}).some(panel => panel.launcher))
    .map(item => ({ id: item.id, name: moduleName(item.id) })).sort((a, b) => a.name.localeCompare(b.name));
}

function homeEntries(modules: ReturnType<typeof moduleTiles>) {
  const order = ["market", "chart", "market.intelligence", "quant", "agent", "developer", "market.monitor"];
  const entries = modules.map(({ id, name }) => ({ id, owner: id, name: id === "quant" ? t("Quant & backtests") : name }));
  if (platformRuntime().kernel.panelType("market.intelligence"))
    entries.push({ id: "market.intelligence", owner: "market", name: t("Market intelligence") });
  if (platformRuntime().kernel.panelType("market.monitor"))
    entries.push({ id: "market.monitor", owner: "market", name: t("Stock monitor") });
  const rank = (id: string) => order.includes(id) ? order.indexOf(id) : order.length;
  return entries.sort((a, b) => rank(a.id) - rank(b.id));
}

function Miniature({ workspaceId, tiles }: { workspaceId: string; tiles: LayoutTile[] | null }) {
  const [image, setImage] = useState<string | null>(null);
  useEffect(() => {
    let generation = 0;
    const load = () => {
      const current = ++generation;
      void window.talyxDesktop?.getWorkspacePreview?.(workspaceId).then(value => {
        if (generation === current) setImage(value);
      }).catch(() => {});
    };
    const updated = (event: Event) => { if ((event as CustomEvent).detail === workspaceId) load(); };
    load();
    window.addEventListener("talyx-desktop-ready", load);
    window.addEventListener("talyx:workspace-preview", updated);
    return () => {
      generation++;
      window.removeEventListener("talyx-desktop-ready", load);
      window.removeEventListener("talyx:workspace-preview", updated);
    };
  }, [workspaceId]);
  return <span className="talyx-home-mini" aria-hidden="true">
    {image ? <img alt="" draggable={false} src={image} onError={() => setImage(null)} /> : tiles?.map((tile, index) => {
      const left = tile.x > 0 ? 1 : 0, top = tile.y > 0 ? 1 : 0;
      return <span className="talyx-home-mini-panel" key={index} style={{
        left: `calc(${tile.x * 100}% + ${left}px)`, top: `calc(${tile.y * 100}% + ${top}px)`,
        width: `calc(${tile.w * 100}% - ${left}px)`, height: `calc(${tile.h * 100}% - ${top}px)`,
      }}>
        <span className="talyx-home-mini-tab"><span><ModuleIcon module={tile.module} />{moduleName(tile.module)}</span></span>
        <span className="talyx-home-mini-body"><ModuleIcon module={tile.module} /></span>
      </span>;
    })}
  </span>;
}

const cities = () => [[t("New York"), "America/New_York"], [t("London"), "Europe/London"], [t("Frankfurt"), "Europe/Berlin"],
  [t("Hong Kong"), "Asia/Hong_Kong"], [t("Tokyo"), "Asia/Tokyo"], [t("Sydney"), "Australia/Sydney"]] as const;

const localCityNames = (): Record<string, string> => ({
  "America/New_York": t("New York"),
  "America/Chicago": t("Chicago"),
  "America/Los_Angeles": t("Los Angeles"),
  "America/Toronto": t("Toronto"),
  "Europe/London": t("London"),
  "Europe/Berlin": t("Frankfurt"),
  "Europe/Paris": t("Paris"),
  "Europe/Zurich": t("Zurich"),
  "Asia/Hong_Kong": t("Hong Kong"),
  "Asia/Shanghai": t("Shanghai"),
  "Asia/Chongqing": t("Shanghai"),
  "Asia/Taipei": t("Taipei"),
  "Asia/Singapore": t("Singapore"),
  "Asia/Seoul": t("Seoul"),
  "Asia/Tokyo": t("Tokyo"),
  "Australia/Sydney": t("Sydney"),
});

/** "Saturday, 21 November" (English) or the language's own long date. */
const longDate = (date: Date) => language() === "en"
  ? date.toLocaleDateString("en-GB", { weekday: "long", day: "numeric", month: "long" }).replace(" ", ", ")
  : date.toLocaleDateString(intlLocale(), { weekday: "long", day: "numeric", month: "long" });

/** Minutes the zone is ahead of UTC at this instant. */
function offsetMinutes(zone: string, at: Date) {
  const parts = Object.fromEntries(new Intl.DateTimeFormat("en-US", { timeZone: zone, hourCycle: "h23", year: "numeric", month: "2-digit",
    day: "2-digit", hour: "2-digit", minute: "2-digit" }).formatToParts(at).map(part => [part.type, part.value]));
  return Math.round((Date.UTC(+parts.year, +parts.month - 1, +parts.day, +parts.hour, +parts.minute) - at.getTime()) / 60_000);
}
const signed = (minutes: number) => {
  const size = Math.abs(minutes), rest = size % 60;
  return `${minutes < 0 ? "−" : "+"}${Math.floor(size / 60)}${rest ? `:${String(rest).padStart(2, "0")}` : ""}`;
};

/** Local time with small seconds, the date and zone, and six cities' times with their offset from here. */
function Clock() {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    let timer = 0;
    const next = () => { setNow(new Date()); timer = window.setTimeout(next, 1000 - Date.now() % 1000); };
    timer = window.setTimeout(next, 1000 - Date.now() % 1000);
    return () => window.clearTimeout(timer);
  }, []);
  const local = Intl.DateTimeFormat().resolvedOptions().timeZone;
  const minute = new Date(Math.floor(now.getTime() / 60_000) * 60_000), here = offsetMinutes(local, minute);
  const [hours, minutes, seconds] = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" }).format(now).split(":");
  const today = now.toLocaleDateString("en-CA", { timeZone: local });
  return <section className="talyx-home-clock" aria-label={t("Time")}>
    <div className="talyx-home-now"><span className="talyx-home-hm">{hours}:{minutes}</span><span className="talyx-home-sec">{seconds}</span></div>
    <div className="talyx-home-today">
      <span className="talyx-home-date">{longDate(now)}</span>
      <span className="talyx-home-zone">{localCityNames()[local] ?? local.split("/").pop()!.replace(/_/g, " ")} · UTC{signed(here)}</span>
    </div>
    <div className="talyx-home-zones">{cities().map(([name, zone]) => {
      const day = now.toLocaleDateString("en-CA", { timeZone: zone }), ahead = offsetMinutes(zone, minute) - here;
      const note = day !== today ? (day < today ? t("Yesterday") : t("Tomorrow")) : ahead === 0 ? t("Same time") : t("{offset}h", { offset: signed(ahead) });
      return <div className="talyx-home-city" key={zone}>
        <span className="talyx-home-city-name">{name}</span>
        <span className="talyx-home-city-time">
          <span>{new Intl.DateTimeFormat("en-GB", { timeZone: zone, hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).format(now)}</span>
          <span className="talyx-home-city-note">{note}</span>
        </span>
      </div>;
    })}</div>
  </section>;
}

function HomeScreen({ recent, onOpenRecent, onNew, onOpenLayouts, onOpenCommunity, onModule, onChart }: {
  recent: WorkspaceEntry | null; onOpenRecent: () => void; onNew: () => void; onOpenLayouts: () => void; onOpenCommunity: () => void; onModule: (id: string) => void; onChart: (symbol: string) => void;
}) {
  const modules = moduleTiles();
  const tiles = recent?.tiles ?? null;
  const saved = recent?.saved && savedWhen(recent.saved.savedAt);
  return <div className="talyx-home">
    <HomeStone />
    <div className="talyx-home-top"><Clock /><HomeRankings onChart={onChart} /></div>
    <div className="talyx-home-cards">
      <section className="talyx-home-card" aria-label={recent ? t("Recent workspace") : t("Workspaces")}>
        <button type="button" className="talyx-home-head" onClick={onOpenLayouts}>
          <span className="talyx-home-head-title">{recent ? t("Recent workspace") : t("Workspaces")}</span>
          <span className="talyx-home-all">{t("All workspaces")}<TxIcon name="chevron" /></span>
        </button>
        {recent
          ? <button type="button" className="talyx-home-body" aria-label={t("Open {name}", { name: recent.name })} onClick={onOpenRecent}>
            <Miniature key={recent.workspaceId} workspaceId={recent.workspaceId} tiles={tiles} />
            <span>
              <span className="talyx-home-foot"><span className="talyx-home-name">{recent.name}</span><span className="talyx-home-saved" title={saved?.full}>{saved?.label ?? t("Active")}</span></span>
              <span className="talyx-home-modules">{tiles ? moduleLine(tiles) : ""}</span>
            </span>
          </button>
          : <button type="button" className="talyx-home-body" data-new="" onClick={onNew}>
            <span className="talyx-home-new">
              <span className="talyx-home-plus"><TxIcon name="plus" /></span>
              <b>{t("New workspace")}</b><span>{t("Start with an empty layout")}</span>
            </span>
          </button>}
      </section>
      <nav className="talyx-home-launchers" aria-label={t("Modules")}>
        {homeEntries(modules).map(({ id, owner, name }) =>
          <button type="button" key={id} className="talyx-home-card talyx-home-launcher" onClick={() => onModule(id)}>
            <LauncherArtwork module={id} />
            {id === "market.monitor" ? <TxIcon name="bell" /> : <ModuleIcon module={owner} />}<span>{name}</span><TxIcon name="arrow-up-right" />
          </button>)}
      </nav>
      <button type="button" className="talyx-home-card talyx-home-community" aria-label={t("Open Community")} onClick={onOpenCommunity}>
        <span className="talyx-home-plane-clip" aria-hidden="true"><span className="talyx-home-plane">
          {modules.length > 0 && Array.from({ length: 80 }, (_, index) =>
            <span className="talyx-home-tile" key={index}><ModuleIcon module={modules[(index * 3 + Math.floor(index / 10)) % modules.length].id} /></span>)}
        </span></span>
        <span className="talyx-home-community-text">
          <span className="talyx-home-community-title">{t("Community")}<TxIcon name="arrow-up-right" /></span>
          <span className="talyx-home-community-sub">{t("Discover modules · {count} installed", { count: modules.length })}</span>
        </span>
      </button>
    </div>
  </div>;
}

function readSavedScreen(): Screen {
  try {
    if (typeof sessionStorage === "undefined") return "home";
    const stored = sessionStorage.getItem("talyx:shell-screen");
    if (stored === "home" || stored === "manager" || stored === "community") return stored;
  } catch { /* storage unavailable */ }
  return "home";
}

/** The home window: Home, all workspaces and Community. Each open workspace is a frame beside it (workspaceWindows). */
export function HomeWindow() {
  const toast = useTxToast();
  const say = useCallback((title: string, failed = false) => toast({ title, tone: failed ? "failed" : "info" }), [toast]);
  const [screen, setScreen] = useState<Screen>(readSavedScreen);
  const homeRoot = useRef<HTMLDivElement>(null);
  const communityBack = useRef<(() => boolean) | null>(null);
  const previous = useRef<Screen[]>([]);
  const navigateBack = () => {
    if (homeRoot.current?.closest("[hidden]")) return;
    if (screen === "community" && communityBack.current?.()) return;
    setScreen(previous.current.pop() ?? "home");
  };
  useBackShortcut(screen === "home" ? undefined : navigateBack);
  useEffect(() => {
    try {
      if (typeof sessionStorage !== "undefined") sessionStorage.setItem("talyx:shell-screen", screen);
    } catch { /* storage unavailable */ }
  }, [screen]);
  const catalog = useSavedWorkspaces();
  const [renaming, setRenaming] = useState<SavedWorkspace | null>(null);
  const [deleting, setDeleting] = useState<SavedWorkspace | null>(null);
  const alerts = useShellAlerts();

  const goHome = useCallback(() => { previous.current = []; setScreen("home"); }, []);
  const goManager = useCallback(() => { setScreen("manager"); void catalog.refresh(); }, [catalog.refresh]);
  const [communityFocus, setCommunityFocus] = useState<string | null>(null);
  const openCommunity = useCallback((id: string | null) => { setCommunityFocus(id); setScreen("community"); }, []);
  const goCommunity = () => openCommunity(null);
  useEffect(() => {
    document.title = "TALYX";
    // Leaving the last workspace lands on Workspaces; a workspace's TALYX menu leads to Home or Community.
    window.addEventListener("talyx:workspace-manager", goManager);
    const community = (event: Event) => openCommunity((event as CustomEvent<string | null>).detail);
    window.addEventListener("talyx:shell-community", community);
    window.addEventListener("talyx:shell-home", goHome);
    return () => {
      window.removeEventListener("talyx:workspace-manager", goManager);
      window.removeEventListener("talyx:shell-community", community);
      window.removeEventListener("talyx:shell-home", goHome);
    };
  }, [openCommunity, goHome, goManager]);

  const open = (snapshotId: string | null, name: string, presentation: WorkspaceState | null) =>
    workspaceWindowCommand({ kind: "open", snapshotId, name, presentation }).catch(reason => say(String(reason), true));
  const openSaved = (item: SavedWorkspace) => void open(item.snapshotId, item.name, null);
  const openNew = (name: string, panels: WorkspaceState["panels"] = []) => void open(null, name, {
    workspaceId: crypto.randomUUID(), snapshotId: null, snapshotRevision: null, name, panels, activePanelId: panels[0]?.id ?? null,
    dockLayout: null, changes: panels.length ? 1 : 0, savedChanges: 0,
  });
  const opened = useContext(OpenWorkspacesContext);
  const entries = workspaceEntries(catalog.saved, opened);
  let last: string | null = null;
  try { last = localStorage.getItem("talyx:last-user-workspace"); } catch { /* storage unavailable */ }
  const recent = entries.find(row => row.workspaceId === last) ?? entries.find(row => row.saved || row.tiles?.length) ?? entries[0];
  const openEntry = (row: WorkspaceEntry) => {
    if (row.open) void workspaceWindowCommand({ kind: "select", id: row.workspaceId }).catch(reason => say(String(reason), true));
    else if (row.saved) openSaved(row.saved);
  };
  const openModule = (id: string, chartSymbol?: string) => {
    const entry = homeEntries(moduleTiles()).find(item => item.id === id);
    if (!entry) return;
    const workspaceId = homeModuleId(id);
    void navigator.locks.request(workspaceId + ":open", async () => {
      let chartTarget: string | undefined;
      if (chartSymbol) {
        const { items } = await platformRuntime().bridge.call("market.instruments.get", { symbols: [chartSymbol] }) as {
          items: { status: string; instrument?: { instrumentId: string } | null }[];
        };
        const match = items[0];
        if (!match?.instrument || !["found", "redirect"].includes(match.status)) throw new Error(t("Unknown instrument {symbol}", { symbol: chartSymbol }));
        chartTarget = `instrument:${match.instrument.instrumentId}/1d`;
      }
      const records = await workspaceWindowCommand({ kind: "list" });
      if (records.some(record => record.workspaceId === workspaceId)) {
        if (!chartTarget) await workspaceWindowCommand({ kind: "select", id: workspaceId });
      } else {
        const panel = freshPanel(entry.owner, entry.name);
        panel.id = workspaceId + "-main";
        if (id === "market.intelligence" || id === "market.monitor") panel.state = { panelType: id, state: null };
        if (chartTarget) panel.state = { panelType: "chart.main", state: { objectId: chartTarget } };
        await workspaceWindowCommand({ kind: "open", snapshotId: null, name: entry.name, presentation: {
          workspaceId, snapshotId: null, snapshotRevision: null, name: entry.name, panels: [panel],
          activePanelId: panel.id, dockLayout: null, changes: 0, savedChanges: 0,
        } });
        return;
      }
      if (chartTarget) await workspaceWindowCommand({ kind: "chart-sheet", id: workspaceId, chartTarget });
    }).catch(reason => say(t("Module not opened: {reason}", { reason: reason instanceof Error ? reason.message : String(reason) }), true));
  };
  const openFault = (item: ShellAttention) => openCommunity(item.id);
  const navigate = (target: HomeBarTarget) => {
    if ((target === "workspace" && screen === "community") || (target === "community" && screen === "manager")) {
      previous.current = [...previous.current.slice(-19), screen];
    }
    if (target === "home") goHome();
    if (target === "workspace") goManager();
    if (target === "community") goCommunity();
  };

  return <div ref={homeRoot} data-screen={screen} id="talyx-layout-manager-candidate">
    <ExperienceShellStyles />
    <div className="product">
      <ShellHomeBar onNavigateBack={screen === "home" ? undefined : navigateBack} active={screen === "manager" ? "workspace" : screen} attention={alerts.faults} settingsAlert={alerts.settings}
        onNavigate={navigate} onFault={openFault} />
      <SavedWorkspaceDialogs rename={renaming} remove={deleting} say={say}
        onClose={() => { setRenaming(null); setDeleting(null); }}
        onRenamed={() => { say(t("Workspace renamed.")); void catalog.refresh(); }}
        onDeleted={() => { say(t("Workspace deleted.")); void catalog.refresh(); }} />
      <MigrationReportModal onOpenCommunity={id => openCommunity(id)} />
      <main>
        <section className={`screen${screen === "home" ? " is-active" : ""}`}>
          <HomeScreen recent={recent ?? null} onOpenLayouts={goManager} onOpenCommunity={goCommunity}
            onModule={openModule} onChart={symbol => openModule("chart", symbol)} onOpenRecent={() => { if (recent) openEntry(recent); }} onNew={() => openNew(t("Untitled"))} />
        </section>
        <section className={`screen${screen === "manager" ? " is-active" : ""}`}>
          {screen === "manager" && <Suspense fallback={null}>
            <ManagerScreen entries={entries} phase={catalog.phase} error={catalog.error} onRetry={() => void catalog.refresh()}
              onOpen={openEntry} onCreate={() => openNew(t("Untitled"))} onRename={setRenaming} onDelete={setDeleting} />
          </Suspense>}
        </section>
        <section className={`screen${screen === "community" ? " is-active" : ""}`}>
          {screen === "community" && <Suspense fallback={null}><CommunityScreen backRef={communityBack} key={communityFocus} initialFocus={communityFocus} onOpenModule={openModule} /></Suspense>}
        </section>
      </main>
    </div>
  </div>;
}
