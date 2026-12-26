/* All objects directory: 4 unified peer kinds (Signal / Allocation / Strategy / Notebook),
   folder tree with create/rename/delete (`manage_folders`), workspace scope toggle, search,
   duplicate/delete object actions, plain-text versions & neutral key metrics, zero ChecksCell,
   responsive down to <= 450px. */
import { t } from "../i18n";
import { useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  ModuleContextProvider,
  TxButton,
  TxDialog,
  TxIcon,
  TxIconButton,
  TxInput,
  TxMenu,
  TxSearch,
  TxSegmented,
  TxTable,
  TxTd,
  TxTh,
  type ModuleContext,
} from "@talyx/sdk";
import { TxObjectTitle, TxSpacer } from "../ui";
import { isZeroText, nf, pc, pct, sgn } from "../shared/format";
import { createClient } from "../../public/ts/types";
import { KINDS, PEER_KINDS, type Kind, type ObjectRow, type ResearchKind } from "../objects";
import { RepCell, whenText } from "./cells";
import "./objects.css";

export interface Column {
  label: string;
  value(row: ObjectRow): number | undefined;
  show(row: ObjectRow): ReactNode;
}

export interface FolderEntry {
  kind: ResearchKind;
  name: string;
  count: number;
}

const signed = (v: number, text: string) =>
  isZeroText(text) ? <span>{text}</span> : <span className={v >= 0 ? "qv-objects-up" : "qv-objects-down"}>{text}</span>;

const drawdownCell = (v: number) => {
  const text = pc(v, 1);
  return isZeroText(text) ? <span>{text}</span> : <span className="qv-objects-down">{text}</span>;
};

const firstNum = (...keys: string[]) => (row: ObjectRow): number | undefined => {
  const nums = row.keyNumbers;
  if (!nums) return undefined;
  for (const key of keys) {
    const v = nums[key];
    if (typeof v === "number" && Number.isFinite(v)) return v;
  }
  return undefined;
};

const column = (label: string, keys: string[], show: (v: number, row: ObjectRow) => ReactNode): Column => {
  const getter = firstNum(...keys);
  return {
    label,
    value: getter,
    show: row => {
      const v = getter(row);
      return v === undefined ? <span className="fx-t3">—</span> : show(v, row);
    },
  };
};

const horizon = (row: ObjectRow) =>
  typeof row.keyNumbers?.horizon === "string" ? (
    <span className="qv-objects-hz">{row.keyNumbers.horizon}</span>
  ) : null;

const SIGNAL_COLUMNS: Column[] = [
  column("Rank IC", ["rankIc", "rank_ic", "test_rank_ic", "ic"], (v, row) => (
    <>
      {signed(v, sgn(v, 4))}
      {horizon(row)}
    </>
  )),
  column("ICIR", ["icir"], v => nf(v, 2)),
  column("Long–short, net", ["longShortNet", "long_short_net", "longShort"], v => signed(v, pc(v, 1))),
  column("Turnover", ["turnover"], v => pct(v, 0)),
];

const COLUMNS: Record<ResearchKind, Column[]> = {
  signal: SIGNAL_COLUMNS,
  allocation: [
    column("Sharpe", ["sharpe", "dailySharpe"], v => nf(v, 2)),
    column("Return a year", ["cagr", "return_a_year", "totalReturn"], v => signed(v, pc(v, 1))),
    column("Volatility", ["vol", "volatility"], v => pct(v, 1)),
    column("Max drawdown", ["maxDrawdown", "max_drawdown"], drawdownCell),
  ],
  strategy: [
    column("Total return", ["totalReturn", "total_return", "cagr"], v => signed(v, pc(v, 1))),
    column("Sharpe", ["sharpe", "dailySharpe"], v => nf(v, 2)),
    column("Max drawdown", ["maxDrawdown", "max_drawdown"], drawdownCell),
    column("Trades", ["trades"], v => nf(v, 0)),
  ],
  notebook: [{ label: "Cells", value: row => row.cells ?? undefined, show: row => row.cells ?? "" }], // i18n-ignore
};

function modeLabel(mode: string): string {
  switch (mode) {
    case "formula": return t("Formula");
    case "multi_factor": return t("Multi-factor");
    case "tabular_ml": return t("Tabular ML");
    case "code": return t("Code");
    case "standard": return t("Standard");
    default: return mode;
  }
}

function columnHeading(label: string): string {
  switch (label) {
    case "Name": return t("Name");
    case "Folder": return t("Folder");
    case "Rank IC": return t("Rank IC");
    case "ICIR": return t("ICIR");
    case "Long–short, net": return t("Long–short, net");
    case "Turnover": return t("Turnover");
    case "Sharpe": return t("Sharpe");
    case "Total return": return t("Total return");
    case "Return a year": return t("Return a year");
    case "Volatility": return t("Volatility");
    case "Max drawdown": return t("Max drawdown");
    case "Trades": return t("Trades");
    case "Cells": return t("Cells");
    case "Runs": return t("Runs");
    case "Changed": return t("Changed");
    default: return label;
  }
}

export function normalizeKind(kind: Kind): ResearchKind {
  if (kind === "factor" || kind === "model") return "signal";
  if (kind === "allocation" || kind === "strategy" || kind === "notebook") return kind;
  return "signal";
}

export const columnsFor = (kind: Kind): Column[] => COLUMNS[normalizeKind(kind)] ?? [];

export interface Sort {
  label: string;
  dir: 1 | -1;
}

const ORDER: ResearchKind[] = [...PEER_KINDS];
const PUBLISHED: ResearchKind[] = ["signal", "allocation", "strategy"];

/** A kind's rows in the column's order; unsorted, the newest change first. Empty values go last. */
export function sortRows(kind: Kind, rows: ObjectRow[], sort: Sort | null): ObjectRow[] {
  if (sort === null) return [...rows].sort((a, b) => b.changedAt - a.changedAt);
  const keys: Record<string, (row: ObjectRow) => string | number | undefined> = {
    Name: row => row.name.toLowerCase(),
    Folder: row => row.folder ?? "",
    Changed: row => row.changedAt,
    Runs: row => row.runsCount,
  };
  columnsFor(kind).forEach(item => {
    keys[item.label] = item.value;
  });
  const key = keys[sort.label] ?? (() => undefined);
  return [...rows].sort((a, b) => {
    const x = key(a);
    const y = key(b);
    if (x === undefined && y === undefined) return 0;
    if (x === undefined) return 1;
    if (y === undefined) return -1;
    return (x > y ? 1 : x < y ? -1 : 0) * sort.dir;
  });
}

type FolderDialogState =
  | { op: "create"; kind: ResearchKind }
  | { op: "rename"; kind: ResearchKind; fromName: string }
  | { op: "delete"; kind: ResearchKind; name: string }
  | { op: "delete_object"; row: ObjectRow };

export function KindTable({
  kind,
  rows,
  sort,
  onSort,
  onOpen,
  onDuplicate,
  onDelete,
  showWorkspace,
}: {
  kind: ResearchKind;
  rows: ObjectRow[];
  sort: Sort | null;
  onSort(sort: Sort): void;
  onOpen(row: ObjectRow): void;
  onDuplicate?: (row: ObjectRow) => void;
  onDelete?: (row: ObjectRow) => void;
  showWorkspace: boolean;
}) {
  const columns = columnsFor(kind);
  const notebook = kind === "notebook";
  const library = PUBLISHED.includes(kind);
  const hasActions = Boolean(onDuplicate || onDelete);

  const th = (label: string, left?: boolean, title?: string) => (
    <TxTh
      key={label}
      align={left ? "left" : "right"}
      className="qv-objects-sort"
      title={title}
      sort={sort?.label === label ? (sort.dir > 0 ? "ascending" : "descending") : "none"}
      onClick={() =>
        onSort({
          label,
          dir:
            sort?.label === label
              ? sort.dir === 1
                ? -1
                : 1
              : label === "Name" || label === "Folder"
                ? 1
                : -1,
        })
      }
    >
      {columnHeading(label)}
    </TxTh>
  );

  return (
    <section className="qv-objects-group">
      <div className="qv-objects-grouphead">
        <b>{KINDS[kind].plural}</b>
        <span className="tx-num">{rows.length}</span>
      </div>
      <div className="qv-objects-tblwrap">
        <TxTable className="qv-objects-table">
          <thead>
            <tr>
              {th("Name", true)}
              {th("Folder", true)}
              {showWorkspace && <TxTh>{t("Workspace")}</TxTh>}
              {notebook ? (
                <TxTh>{t("Reads")}</TxTh>
              ) : (
                <>
                  {library && <TxTh>{t("Version")}</TxTh>}
                  <TxTh title={t("Published run; else the starred one; else the latest successful")}>
                    {t("Representative run")}
                  </TxTh>
                </>
              )}
              {columns.map(item => th(item.label))}
              {!notebook && th("Runs")}
              {th("Changed")}
              {hasActions && <TxTh align="right" />}
            </tr>
          </thead>
          <tbody>
            {sortRows(kind, rows, sort).map(row => (
              <tr key={row.id} onClick={() => onOpen(row)}>
                <TxTd className="qv-objects-name">
                  <span>{row.name}</span>
                  {row.mode && <span className="qv-objects-mode">{modeLabel(row.mode)}</span>}
                </TxTd>
                <TxTd className="qv-objects-dim">{row.folder ?? "—"}</TxTd>
                {showWorkspace && (
                  <TxTd className="qv-objects-dim">
                    {row.inThisWorkspace ? t("This workspace") : row.workspace ?? ""}
                  </TxTd>
                )}
                {notebook ? (
                  <TxTd className="qv-objects-dim">{row.reads ?? "—"}</TxTd>
                ) : (
                  <>
                    {library && (
                      <TxTd className="tx-num qv-objects-dim2">
                        {row.representative.version ?? row.library?.text ?? "—"}
                      </TxTd>
                    )}
                    <TxTd>
                      <RepCell o={row} />
                    </TxTd>
                  </>
                )}
                {columns.map(item => (
                  <TxTd key={item.label} numeric>
                    {item.show(row)}
                  </TxTd>
                ))}
                {!notebook && (
                  <TxTd numeric className="qv-objects-dim">
                    {row.runsCount}
                  </TxTd>
                )}
                <TxTd align="right" className="qv-objects-dim">
                  {whenText(row.changedAt)}
                </TxTd>
                {hasActions && (
                  <TxTd align="right" onClick={e => e.stopPropagation()}>
                    <TxMenu
                      label={t("{name} actions", { name: row.name })}
                      align="end"
                      items={[
                        ...(onDuplicate
                          ? [
                              {
                                id: "duplicate",
                                label: t("Duplicate"),
                                icon: "copy" as const,
                                onSelect: () => onDuplicate(row),
                              },
                            ]
                          : []),
                        ...(onDelete
                          ? [
                              {
                                id: "delete",
                                label: t("Delete…"),
                                icon: "trash" as const,
                                tone: "danger" as const,
                                onSelect: () => onDelete(row),
                              },
                            ]
                          : []),
                      ]}
                      trigger={<TxIconButton size="sm" icon="more" label={t("{name} actions", { name: row.name })} />}
                    />
                  </TxTd>
                )}
              </tr>
            ))}
          </tbody>
        </TxTable>
      </div>
    </section>
  );
}

export function ObjectsPage({
  ctx: ctxProp,
  rows,
  all,
  onAll,
  onOpen,
  onBack,
  onLibrary,
  initialSort,
}: {
  ctx?: ModuleContext | null;
  rows: ObjectRow[];
  all: boolean;
  onAll(value: boolean): void;
  onOpen(row: ObjectRow): void;
  onBack(): void;
  onLibrary(): void;
  initialSort?: { kind: Kind; label: string; direction: 1 | -1 };
}) {
  const inheritedCtx = useContext(ModuleContextProvider);
  const ctx = ctxProp !== undefined ? ctxProp : inheritedCtx;
  const quant = useMemo(() => (ctx ? createClient(ctx) : null), [ctx]);

  const [kind, setKind] = useState<"all" | ResearchKind>("all");
  const [selectedFolder, setSelectedFolder] = useState<{ kind: ResearchKind; name: string } | null>(null);
  const [query, setQuery] = useState("");
  const [foldersFromApi, setFoldersFromApi] = useState<FolderEntry[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [dialog, setDialog] = useState<FolderDialogState | null>(null);
  const [sorts, setSorts] = useState<Partial<Record<ResearchKind, Sort>>>(
    initialSort
      ? { [normalizeKind(initialSort.kind)]: { label: initialSort.label, dir: initialSort.direction } }
      : {},
  );

  const foldersSeq = useRef(0);
  const loadFolders = () => {
    if (!quant) return;
    const seq = ++foldersSeq.current;
    void quant
      .list_objects({ scope: all ? "all" : "workspace", limit: 1 })
      .then(
        res => {
          if (seq !== foldersSeq.current) return;
          const raw = Array.isArray(res.folders) ? (res.folders as Record<string, unknown>[]) : [];
          setFoldersFromApi(
            raw
              .filter(item => typeof item.name === "string" && item.name.trim())
              .map(item => ({
                kind: normalizeKind(String(item.kind ?? "strategy") as Kind),
                name: String(item.name),
                count: typeof item.count === "number" ? item.count : 0,
              })),
          );
        },
        reason => {
          if (seq !== foldersSeq.current) return;
          setError(reason instanceof Error ? reason.message : String(reason));
        },
      );
  };

  useEffect(() => {
    loadFolders();
  }, [quant, all, rows.length]);

  const folders = useMemo<FolderEntry[]>(() => {
    const map = new Map<string, FolderEntry>();
    for (const f of foldersFromApi) {
      map.set(`${f.kind}:${f.name}`, { ...f, count: 0 });
    }
    for (const row of rows) {
      if (!row.folder) continue;
      const k = normalizeKind(row.kind);
      const key = `${k}:${row.folder}`;
      const existing = map.get(key);
      if (existing) existing.count += 1;
      else map.set(key, { kind: k, name: row.folder, count: 1 });
    }
    return [...map.values()].sort((a, b) => a.kind.localeCompare(b.kind) || a.name.localeCompare(b.name));
  }, [foldersFromApi, rows]);

  const pool = useMemo(() => {
    const q = query.trim().toLowerCase();
    return rows.filter(row => {
      if (q && !row.name.toLowerCase().includes(q) && !(row.folder ?? "").toLowerCase().includes(q)) {
        return false;
      }
      if (selectedFolder) {
        return normalizeKind(row.kind) === selectedFolder.kind && row.folder === selectedFolder.name;
      }
      return true;
    });
  }, [rows, query, selectedFolder]);

  const kinds = kind === "all" ? ORDER : [kind];

  const handleDuplicate = quant
    ? (row: ObjectRow) => {
        setError(null);
        void quant
          .create_object({ kind: normalizeKind(row.kind), copyOf: row.id })
          .then(
            created => {
              onOpen({
                ...row,
                id: created.objectId,
                objectId: created.objectId,
                name: created.name,
                representative: { run: null, number: null, how: "none" },
                runsCount: 0,
              });
            },
            reason => setError(reason instanceof Error ? reason.message : String(reason)),
          );
      }
    : undefined;

  const handleDelete = quant ? (row: ObjectRow) => setDialog({ op: "delete_object", row }) : undefined;

  return (
    <div className="qv-objects-page">
      <header className="tx-panelhead qx-bar qv-objects-bar">
        <TxButton variant="quiet" size="sm" onClick={onBack}>
          <TxIcon name="arrow-left" />
          {t("Back")}
        </TxButton>
        <TxObjectTitle name={t("All objects")} kind={String(pool.length)} />
        <TxSegmented
          label={t("Kind")}
          value={kind}
          onChange={v => {
            setKind(v as "all" | ResearchKind);
            setSelectedFolder(null);
          }}
          options={[
            { value: "all", label: t("All") },
            ...ORDER.map(item => ({
              value: item,
              label: `${KINDS[item].plural} ${pool.filter(row => normalizeKind(row.kind) === item).length}`,
            })),
          ]}
        />
        <TxSearch
          className="qv-objects-search"
          value={query}
          onValueChange={setQuery}
          placeholder={t("Search")}
          aria-label={t("Search objects")}
        />
        <TxSpacer />
        <TxSegmented
          label={t("Scope")}
          value={all ? "all" : "here"}
          onChange={value => onAll(value === "all")}
          options={[
            { value: "here", label: t("This workspace") },
            { value: "all", label: t("All workspaces") },
          ]}
        />
        <TxButton variant="quiet" size="sm" onClick={onLibrary}>
          <TxIcon name="bookmark" />
          {t("Library")}
        </TxButton>
      </header>

      {error && (
        <div className="qx-page-error" role="alert">
          <span>{error}</span>
          <TxButton size="sm" variant="quiet" onClick={() => setError(null)}>
            {t("Dismiss")}
          </TxButton>
        </div>
      )}

      <div className="qv-objects-body">
        <aside className="qv-objects-folders" aria-label={t("Folders")}>
          <div className="qv-objects-fhead">
            <span>{t("Folders")}</span>
            {quant && (
              <TxMenu
                label={t("New folder")}
                align="end"
                items={ORDER.map(k => ({
                  id: k,
                  label: t("{label} folder", { label: KINDS[k].label }),
                  icon: "folder" as const,
                  onSelect: () => setDialog({ op: "create", kind: k }),
                }))}
                trigger={<TxIconButton size="sm" icon="plus" label={t("New folder")} />}
              />
            )}
          </div>
          <div className="qv-objects-flist">
            <TxButton
              variant="row"
              size="sm"
              className="qv-objects-frow"
              aria-current={selectedFolder === null ? "true" : undefined}
              onClick={() => setSelectedFolder(null)}
            >
              <span>{t("All folders")}</span>
              <span className="tx-num qv-objects-dim">{rows.length}</span>
            </TxButton>
            {ORDER.map(k => {
              const groupFolders = folders.filter(f => f.kind === k);
              if (groupFolders.length === 0) return null;
              return (
                <div key={k} className="qv-objects-fgroup">
                  <div className="qv-objects-fkind">{KINDS[k].plural}</div>
                  {groupFolders.map(f => {
                    const active = selectedFolder?.kind === f.kind && selectedFolder.name === f.name;
                    return (
                      <div key={`${f.kind}:${f.name}`} className="qv-objects-fitem">
                        <TxButton
                          variant="row"
                          size="sm"
                          className="qv-objects-frow"
                          aria-current={active ? "true" : undefined}
                          onClick={() => {
                            setSelectedFolder(active ? null : { kind: f.kind, name: f.name });
                            setKind(f.kind);
                          }}
                        >
                          <TxIcon name="folder" />
                          <span className="qv-objects-fname">{f.name}</span>
                          <span className="tx-num qv-objects-dim">{f.count}</span>
                        </TxButton>
                        {quant && (
                          <TxMenu
                            label={t("Folder {name} actions", { name: f.name })}
                            align="end"
                            items={[
                              {
                                id: "rename",
                                label: t("Rename…"),
                                icon: "edit",
                                onSelect: () => setDialog({ op: "rename", kind: f.kind, fromName: f.name }),
                              },
                              ...(f.count === 0
                                ? [
                                    {
                                      id: "delete",
                                      label: t("Delete"),
                                      icon: "trash" as const,
                                      tone: "danger" as const,
                                      onSelect: () => setDialog({ op: "delete", kind: f.kind, name: f.name }),
                                    },
                                  ]
                                : []),
                            ]}
                            trigger={
                              <TxIconButton
                                size="sm"
                                className="qv-objects-fmore"
                                icon="more"
                                label={t("Folder {name} actions", { name: f.name })}
                              />
                            }
                          />
                        )}
                      </div>
                    );
                  })}
                </div>
              );
            })}
          </div>
        </aside>

        <div className="qv-objects-scroll">
          {kinds.map(item => {
            const own = pool.filter(row => normalizeKind(row.kind) === item);
            return own.length > 0 ? (
              <KindTable
                key={item}
                kind={item}
                rows={own}
                sort={sorts[item] ?? null}
                showWorkspace={all}
                onSort={sort => setSorts(current => ({ ...current, [item]: sort }))}
                onOpen={onOpen}
                onDuplicate={handleDuplicate}
                onDelete={handleDelete}
              />
            ) : null;
          })}
          {pool.length === 0 && (
            <div className="qv-objects-empty">
              {query.trim() || selectedFolder
                ? t("No matching objects in this view.")
                : t("No objects in this workspace yet.")}
            </div>
          )}
        </div>
      </div>

      {dialog && quant && (
        <ObjectsDialog
          dialog={dialog}
          onClose={() => setDialog(null)}
          onSubmit={async value => {
            setError(null);
            if (dialog.op === "create") {
              await quant.manage_folders({ op: "create", kind: dialog.kind, name: value });
            } else if (dialog.op === "rename") {
              await quant.manage_folders({
                op: "rename",
                kind: dialog.kind,
                fromName: dialog.fromName,
                name: value,
              });
              if (selectedFolder?.kind === dialog.kind && selectedFolder.name === dialog.fromName) {
                setSelectedFolder({ kind: dialog.kind, name: value });
              }
            } else if (dialog.op === "delete") {
              await quant.manage_folders({ op: "delete", kind: dialog.kind, name: dialog.name });
              if (selectedFolder?.kind === dialog.kind && selectedFolder.name === dialog.name) {
                setSelectedFolder(null);
              }
            } else if (dialog.op === "delete_object") {
              await quant.delete_object({ objectId: dialog.row.id });
            }
            setDialog(null);
            loadFolders();
          }}
          onError={reason => {
            setDialog(null);
            setError(reason instanceof Error ? reason.message : String(reason));
          }}
        />
      )}
    </div>
  );
}

function ObjectsDialog({
  dialog,
  onClose,
  onSubmit,
  onError,
}: {
  dialog: FolderDialogState;
  onClose(): void;
  onSubmit(value: string): Promise<void>;
  onError(reason: unknown): void;
}) {
  const [text, setText] = useState(dialog.op === "rename" ? dialog.fromName : "");
  const [busy, setBusy] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const isDelete = dialog.op === "delete" || dialog.op === "delete_object";
  const valid = isDelete || text.trim().length > 0;

  const submit = () => {
    if (!valid || busy) {
      inputRef.current?.focus();
      return;
    }
    setBusy(true);
    void onSubmit(text.trim()).then(
      () => setBusy(false),
      reason => {
        setBusy(false);
        onError(reason);
      },
    );
  };

  const title =
    dialog.op === "create"
      ? t("New folder")
      : dialog.op === "rename"
        ? t("Rename folder")
        : dialog.op === "delete"
          ? t("Delete folder")
          : t("Delete");

  return (
    <TxDialog
      open
      onOpenChange={open => {
        if (!open && !busy) onClose();
      }}
      title={title}
      footer={
        <>
          <TxButton disabled={busy} onClick={onClose}>
            {t("Cancel")}
          </TxButton>
          <TxButton variant="primary" loading={busy} disabled={!valid || busy} onClick={submit}>
            {isDelete ? t("Delete") : dialog.op === "create" ? t("Create") : t("Rename")}
          </TxButton>
        </>
      }
    >
      {dialog.op === "delete" ? (
        <p>{t("Delete folder {name}?", { name: dialog.name })}</p>
      ) : dialog.op === "delete_object" ? (
        <p>{t("Delete {name}? Its code is removed with it.", { name: dialog.row.name })}</p>
      ) : (
        <TxInput
          ref={inputRef}
          autoFocus
          aria-label={t("Folder name")}
          placeholder={t("Folder name")}
          value={text}
          onChange={e => setText(e.target.value)}
          onKeyDown={e => {
            if (e.key === "Enter") submit();
          }}
        />
      )}
    </TxDialog>
  );
}
