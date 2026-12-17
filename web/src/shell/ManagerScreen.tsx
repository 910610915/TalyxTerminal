import { t } from "./i18n";
import { useEffect, useMemo, useState } from "react";
import {
  TxAlert, TxButton, TxIcon, TxIconButton, TxMenu, TxRoot, TxSearch, TxSegmented, TxSkeleton, TxToastProvider, TxTooltipProvider,
  useTxToast, type TxMenuItem,
} from "@talyx/sdk";
import type { TalyxDesktop } from "../../../host/desktop/preload";
import { platformRuntime } from "../kernel/runtime";
import { openWorkspaceFolder } from "./shellChrome";
import type { CatalogPhase, SavedWorkspace } from "./savedWorkspaces";
import { ModuleIcon } from "./ModuleIcon";
import { moduleLine, savedWhen, type LayoutTile } from "./workspaceSummary";
import type { WorkspaceEntry as Row } from "./workspaceCatalog";
import { workspaceWindowCommand } from "./workspaceWindows";
import "./ManagerScreen.css";

/* All workspaces: a list in the manner of saved layouts. Each row starts with a small sketch of the
   workspace's arrangement as it was saved (where each panel sits, with its module's icon), then the name, its
   modules and when it was last saved; whether it is open. Hovering a row brings Open and a ⋯ menu (open, rename,
   duplicate, show its folder, delete). */

type Sort = "modified" | "name";

const percent = (value: number) => `${value * 100}%`;

function Sketch({ tiles }: { tiles: LayoutTile[] | null }) {
  return <span className="ws-sketch" aria-hidden="true">
    <span className="ws-sketch-area">
      {tiles?.map((tile, index) => <span key={index} className="ws-tile"
        style={{ left: percent(tile.x), top: percent(tile.y), width: percent(tile.w), height: percent(tile.h) }}>
        <span><ModuleIcon module={tile.module} /></span>
      </span>)}
    </span>
  </span>;
}

export interface ManagerScreenProps {
  entries: Row[];
  phase: CatalogPhase;
  error: string | null;
  onOpen: (item: Row) => void;
  onCreate: () => void;
  onRetry: () => void;
  onRename: (item: SavedWorkspace) => void;
  onDelete: (item: SavedWorkspace) => void;
}

export default function ManagerScreen(props: ManagerScreenProps) {
  return <TxRoot className="ws-root">
    <TxToastProvider><TxTooltipProvider><WorkspacePage {...props} /></TxTooltipProvider></TxToastProvider>
  </TxRoot>;
}

function WorkspacePage({ entries: all, phase, error, onOpen, onCreate, onRetry, onRename, onDelete }: ManagerScreenProps) {
  const toast = useTxToast();
  const [query, setQuery] = useState("");
  const [sort, setSort] = useState<Sort>("modified");
  const [desktop, setDesktop] = useState<TalyxDesktop | undefined>();

  useEffect(() => {
    const host = window.top!;
    const ready = () => setDesktop(host.talyxDesktop);
    host.addEventListener("talyx-desktop-ready", ready);
    ready();
    return () => host.removeEventListener("talyx-desktop-ready", ready);
  }, []);

  const shown = useMemo(() => {
    const words = query.trim().toLowerCase().split(/\s+/).filter(Boolean);
    return all
      .filter(row => words.every(word => `${row.name} ${row.tiles ? moduleLine(row.tiles) : ""}`.toLowerCase().includes(word)))
      .sort(sort === "name"
        ? (a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: "base", numeric: true })
        : (a, b) => (b.saved?.savedAt ?? "").localeCompare(a.saved?.savedAt ?? ""));
  }, [all, query, sort]);

  const duplicate = async (item: SavedWorkspace) => {
    try {
      const copy = await platformRuntime().platform["workspace.copy"]({ workspaceId: item.workspaceId });
      onRetry();
      toast({ title: t("Saved {name}", { name: copy.name }) });
    } catch (reason) {
      toast({ title: t("Couldn't duplicate {name}", { name: item.name }), detail: reason instanceof Error ? reason.message : String(reason), tone: "failed" });
    }
  };

  const showFolder = async (item: Row) => {
    try { await openWorkspaceFolder(item.workspaceId); }
    catch (reason) {
      toast({ title: t("Couldn't show the folder of {name}", { name: item.name }), detail: reason instanceof Error ? reason.message : String(reason), tone: "failed" });
    }
  };

  const closeWorkspace = async (workspaceId: string, name: string) => {
    try {
      await workspaceWindowCommand({ kind: "close", id: workspaceId });
      onRetry();
    } catch (reason) {
      toast({ title: t("Couldn't close {name}", { name }), detail: reason instanceof Error ? reason.message : String(reason), tone: "failed" });
    }
  };

  const menu = (row: Row): TxMenuItem[] => {
    const item = row.saved;
    const items: TxMenuItem[] = [{ id: "open", label: t("Open"), icon: "external", onSelect: () => onOpen(row) }];
    if (item) items.push(
      { id: "rename", label: t("Rename"), icon: "edit", onSelect: () => onRename(item) },
      { id: "duplicate", label: t("Duplicate"), icon: "copy", onSelect: () => void duplicate(item) });
    if (desktop && row.open) items.push({ id: "folder", label: t("Show folder"), icon: "folder", onSelect: () => void showFolder(row) });
    if (row.open) items.push({ id: "close", label: t("Close workspace"), icon: "close",
      onSelect: () => void closeWorkspace(row.workspaceId, row.name) });
    if (item) items.push({ id: "delete", label: t("Delete"), icon: "trash", tone: "danger", separated: true, onSelect: () => onDelete(item) });
    return items;
  };

  const nothingSaved = phase === "ready" && !error && all.length === 0;

  return <div className="ws-shell">
    {nothingSaved
      ? <div className="ws-empty">
        <h1>{t("No saved workspaces yet")}</h1>
        <TxButton variant="primary" onClick={onCreate}><TxIcon name="plus" />{t("New workspace")}</TxButton>
      </div>
      : <div className="ws-page">
        <div className="ws-main">
          <header className="ws-head">
            <h1>{t("Workspaces")}</h1>
            {phase === "ready" && <span className="ws-count">{shown.length}</span>}
            <div className="ws-tools">
              <TxSearch className="ws-search" value={query} onValueChange={setQuery} aria-label={t("Search workspaces")} placeholder={t("Search workspaces")} />
              <TxSegmented size="sm" label={t("Sort")} value={sort} onChange={setSort} options={[
                { value: "modified", label: t("Last modified") }, { value: "name", label: t("Name") },
              ]} />
              <TxButton variant="primary" onClick={onCreate}><TxIcon name="plus" />{t("New workspace")}</TxButton>
            </div>
          </header>

          <div className="ws-table" role="table" aria-label={t("Workspaces")}>
            <div className="ws-table-head" role="row">
              <span role="columnheader" className="ws-col-name">{t("Name")}</span>
              <span role="columnheader">{t("Modified")}</span>
              <span />
            </div>
            <div className="ws-rows" role="rowgroup">
              {phase === "loading" && <>
                <span className="ws-sr" role="status">{t("Loading saved workspaces")}</span>
                {Array.from({ length: 6 }, (_, index) => <div key={index} className="ws-row" aria-hidden="true">
                  <span className="ws-sketch" /><span className="ws-name"><TxSkeleton width="40%" /><TxSkeleton width="22%" /></span>
                </div>)}
              </>}
              {phase === "error" && <div className="ws-state">
                <TxAlert title={t("Saved workspaces are unavailable")} actions={<TxButton size="sm" onClick={onRetry}><TxIcon name="refresh" />{t("Retry")}</TxButton>}>
                  {error ?? undefined}
                </TxAlert>
              </div>}
              {phase === "ready" && error && <TxAlert title={t("Some saved workspaces could not be read")}>{error}</TxAlert>}
              {shown.map(row => {
                const when = row.saved && savedWhen(row.saved.savedAt);
                return <div key={row.workspaceId} className="ws-row" role="row">
                  <button type="button" className="ws-hit" aria-label={t("Open {name}", { name: row.name })} onClick={() => onOpen(row)} />
                  <Sketch tiles={row.tiles} />
                  <span className="ws-name" role="cell">
                    <span className="ws-name-line">
                      <strong title={row.name}>{row.name}</strong>
                      {row.open && <span className="ws-open"><i />{t("Active")}</span>}
                    </span>
                    <span className="ws-sub">{row.tiles ? moduleLine(row.tiles) : ""}</span>
                  </span>
                  <span role="cell" className="ws-when" title={when?.full}>{when?.label ?? t("Not saved")}</span>
                  <span role="cell" className="ws-actions">
                    <TxButton size="sm" onClick={() => onOpen(row)}>{t("Open")}</TxButton>
                    <TxMenu label={t("Actions for {name}", { name: row.name })} align="end" items={menu(row)}
                      trigger={<TxIconButton size="sm" icon="more" label={t("More actions for {name}", { name: row.name })} />} />
                  </span>
                </div>;
              })}
              {phase === "ready" && !shown.length && <div className="ws-nothing">{t("No workspace matches “{query}”", { query: query.trim() })}</div>}
            </div>
          </div>
        </div>
      </div>}
  </div>;
}
