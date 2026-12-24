import { t } from "./i18n";
import { TxButton, TxIcon, TxIconButton, TxMenu, TxSearch, type TxMenuItem } from "@talyx/sdk";
import { formatNumber } from "./format";
import { isZeroText, sgn } from "./shared/format";
import { KINDS, active, percent, type Kind, type ObjectList, type ObjectSummary, type Preset, type RunSummary } from "./objects";
import type { LibraryRow } from "./library/api";

export type ObjectAction = "rename" | "move" | "delete";
export type FolderAction = "create" | "rename" | "delete";

/** Every kind's presets as menu items after the empty one. */
export const presetItems = (presets: Preset[], kind: Kind, onCreate: (preset: string) => void): TxMenuItem[] =>
  presets.filter(preset => preset.kind === kind).map(preset => ({
    id: "preset-" + preset.id,
    label: t("From a preset: {label}", { label: preset.label }),
    icon: KINDS[kind].icon,
    onSelect: () => onCreate(preset.id),
  }));

export function ObjectNavigation({list, all, onAll, query, onQuery, current, workspaceId, onOpen, onCreate, presets, onFolder, onObject, library, libraryCurrent, onLibrary, onExpand, onHome}: {
  list: ObjectList | null; all: boolean; onAll(value: boolean): void; query: string; onQuery(value: string): void;
  current?: string; workspaceId: string | null; onOpen(id: string): void; onCreate(kind: Kind, folder?: string, preset?: string): void; presets: Preset[];
  onFolder(action: FolderAction, kind: Kind, name?: string): void; onObject(action: ObjectAction, item: ObjectSummary): void;
  library: LibraryRow[] | null; libraryCurrent: string | null | undefined; onLibrary(itemId?: string): void;
  onExpand(): void;
  onHome?(): void;
}) {
  const creatable = list ? list.kinds.filter(item => item.creatable) : [];
  const newItems: TxMenuItem[] = [
    ...creatable.flatMap(item => [
      {id: item.kind, label: KINDS[item.kind].label, icon: KINDS[item.kind].icon, onSelect: () => onCreate(item.kind)},
      ...presetItems(presets, item.kind, preset => onCreate(item.kind, undefined, preset)),
    ]),
    ...creatable.map((item, index) => ({
      id: "folder-" + item.kind,
      label: creatable.length > 1 ? t("{label} folder", { label: KINDS[item.kind].label }) : t("Folder"),
      icon: "folder" as const,
      separated: index === 0,
      onSelect: () => onFolder("create", item.kind),
    })),
  ];
  return <div className="qx-nav-body">
    <div className="qx-nav-head">
      <TxMenu label={t("Workspace filter")} items={[
        {id: "this", label: t("This workspace"), checked: !all, onSelect: () => onAll(false)},
        {id: "all", label: t("All workspaces"), checked: all, onSelect: () => onAll(true)},
      ]} trigger={<TxButton size="sm" variant="quiet" className="qx-scope">{all ? t("All workspaces") : t("This workspace")}<TxIcon name="chevron" /></TxButton>} />
      <span className="tx-spacer" />
      <TxIconButton size="sm" label={t("All objects")} icon="list" onClick={onExpand} />
      {newItems.length > 0 && <TxMenu label={t("New")} align="end" items={newItems} trigger={<TxIconButton size="sm" label={t("New")} icon="plus" />} />}
    </div>
    <TxSearch className="qx-nav-search" value={query} onValueChange={onQuery} placeholder={t("Search")} />
    <div className="qx-nav-list" role="tree" aria-label={t("Quant")}>
      {onHome && <div className="qx-nav-item qx-nav-heading">
        <TxButton size="sm" variant="quiet" className="qx-nav-open qx-nav-section" onClick={onHome}>
          <TxIcon name="flask" /><span>{t("Home")}</span>
        </TxButton>
      </div>}
      {list && list.kinds.map(section => {
        if (section.kind === "library") return <LibrarySection key="library" items={library} current={libraryCurrent} onLibrary={onLibrary} />;
        const items = list.items.filter(item => item.kind === section.kind);
        const folders = list.folders.filter(folder => folder.kind === section.kind);
        return <div key={section.kind} role="group" aria-label={KINDS[section.kind].plural} data-empty={section.count === 0 && !section.creatable}>
          <div className="qx-nav-section">
            <span>{KINDS[section.kind].plural}</span><span className="qx-count">{section.count}</span><span className="tx-spacer" />
            {section.creatable && <TxMenu label={t("New {label}", { label: KINDS[section.kind].label.toLowerCase() })} align="end" items={[
              {id: "new", label: KINDS[section.kind].label, icon: KINDS[section.kind].icon, onSelect: () => onCreate(section.kind)},
              ...presetItems(presets, section.kind, preset => onCreate(section.kind, undefined, preset)),
              {id: "folder", label: t("Folder"), icon: "folder", separated: true, onSelect: () => onFolder("create", section.kind)},
            ]} trigger={<TxIconButton size="sm" className="qx-nav-add" label={t("New {label}", { label: KINDS[section.kind].label.toLowerCase() })} icon="plus" />} />}
          </div>
          {items.filter(item => !item.folder).map(item => <Row key={item.id} item={item} current={current} workspaceId={workspaceId} onOpen={onOpen} onObject={onObject} />)}
          {folders.map(folder => <div key={folder.name} role="group" aria-label={folder.name}>
            <div className="qx-nav-folder">
              <TxIcon name="folder" /><span className="qx-name">{folder.name}</span>
              <TxMenu label={t("Folder {name}", { name: folder.name })} align="end" items={[
                ...(section.creatable ? [{id: "new", label: t("New {label} here", { label: KINDS[folder.kind].label.toLowerCase() }), icon: "plus" as const, onSelect: () => onCreate(folder.kind, folder.name)}] : []),
                {id: "rename", label: t("Rename…"), icon: "edit", onSelect: () => onFolder("rename", folder.kind, folder.name)},
                ...(folder.count === 0 ? [{id: "delete", label: t("Delete"), icon: "trash" as const, tone: "danger" as const, onSelect: () => onFolder("delete", folder.kind, folder.name)}] : []),
              ]} trigger={<TxIconButton size="sm" className="qx-row-more" label={t("Folder {name} actions", { name: folder.name })} icon="more" />} />
            </div>
            {items.filter(item => item.folder === folder.name).map(item => <Row key={item.id} item={item} nested current={current} workspaceId={workspaceId} onOpen={onOpen} onObject={onObject} />)}
          </div>)}
        </div>;
      })}
    </div>
  </div>;
}

/** A signal shows its rank IC, strategies and allocations show total return or Sharpe. */
function lastNumber(run: RunSummary) {
  const rankIc = run.numbers?.rankIc ?? run.metrics?.rankIc;
  if (typeof rankIc === "number") {
    const text = sgn(rankIc, 4);
    return <span className="qx-meta tx-num" data-sign={isZeroText(text) ? 0 : Math.sign(rankIc)} title={t("Rank IC")}>
      {text}
    </span>;
  }
  const total = run.metrics?.totalReturn ?? (typeof run.numbers?.totalReturn === "number" ? run.numbers.totalReturn : undefined);
  if (typeof total !== "number") return null;
  const text = percent(total, 1);
  return <span className="qx-meta tx-num" data-sign={isZeroText(text) ? 0 : Math.sign(total)}>{text}</span>;
}

function Row({item, nested, current, workspaceId, onOpen, onObject}: {item: ObjectSummary; nested?: boolean; current?: string; workspaceId: string | null;
  onOpen(id: string): void; onObject(action: ObjectAction, item: ObjectSummary): void}) {
  const run = item.lastRun;
  const meta = run === null ? null : active(run)
    ? <span className="qx-meta">{t("Running")}</span>
    : run.state === "failed"
      ? <span className="qx-meta" data-tone="warn">{t("Failed")}</span>
      : run.state === "completed" ? lastNumber(run) : null;
  return <div className="qx-nav-item" data-nested={nested} aria-current={item.id === current} role="treeitem">
    <TxButton size="sm" variant="quiet" className="qx-nav-open" onClick={() => onOpen(item.id)} title={item.name}>
      <span className="qx-name">{item.name}</span>
      {workspaceId && item.workspaceId !== workspaceId && <span className="qx-tag">{t("Other workspace")}</span>}
      {meta}
    </TxButton>
    <TxMenu label={t("{name} actions", { name: item.name })} align="end" items={[
      {id: "rename", label: t("Rename…"), icon: "edit", onSelect: () => onObject("rename", item)},
      {id: "move", label: t("Move to folder…"), icon: "folder", onSelect: () => onObject("move", item)},
      {id: "delete", label: t("Delete…"), icon: "trash", tone: "danger", onSelect: () => onObject("delete", item)},
    ]} trigger={<TxIconButton size="sm" className="qx-row-more" label={t("{name} actions", { name: item.name })} icon="more" />} />
  </div>;
}

function libraryKindLabel(kind: string): string {
  if (kind === "signal") return t("Signal");
  if (kind === "allocation") return t("Allocation");
  if (kind === "strategy_returns") return t("Strategy returns");
  return kind;
}

/** The library's items under its heading; the heading opens the whole list. */
function LibrarySection({items, current, onLibrary}: {items: LibraryRow[] | null; current: string | null | undefined; onLibrary(itemId?: string): void}) {
  return <div role="group" aria-label={t("Library")}>
    <div className="qx-nav-item qx-nav-heading" aria-current={current === null}>
      <TxButton size="sm" variant="quiet" className="qx-nav-open qx-nav-section" onClick={() => onLibrary()}>
        <span>{t("Library")}</span><span className="qx-count">{items === null ? "" : formatNumber(items.length)}</span>
      </TxButton>
    </div>
    {(items ?? []).map(item => <div key={item.itemId} className="qx-nav-item" aria-current={item.itemId === current} role="treeitem">
      <TxButton size="sm" variant="quiet" className="qx-nav-open" onClick={() => onLibrary(item.itemId)} title={item.name}>
        <span className="qx-name">{item.name}</span>
        {item.kind && <span className="qx-tag">{libraryKindLabel(item.kind)}</span>}
        {item.attention ? <span className="qx-meta" data-tone="warn">{item.stateLabel}</span> : null}
      </TxButton>
    </div>)}
  </div>;
}
