import { usePanelBack } from "@talyx/sdk";
/* Passive 2-pane Snapshot Library directory + 3-Step CSV/Parquet Import Wizard.
   Zero background auto-refresh daemon UI, zero ops attention badges, zero native controls. */
import { t } from "../i18n";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  TxButton,
  TxIcon,
  TxSearch,
  TxSegmented,
  TxSkeleton,
  useTxToast,
  type ModuleContext,
} from "@talyx/sdk";
import { TxObjectTitle } from "../ui";
import { useEvent } from "../objects";
import type { ShellState } from "../QuantShell";
import { libraryApi, type LibraryApi, type LibraryList, type LibraryRow, type SnapshotKind } from "./api";
import { LibraryItem, type TabId } from "./LibraryItem";
import { LibraryTable } from "./LibraryTable";
import { CodePane } from "./ItemCode";
import { useCode } from "./useCode";
import { ImportWizard, type InitialImportTarget } from "./ImportWizard";
import "./library.css";

/** The row after (or before) this one in the list; the ends stay where they are. */
export function neighbour(ids: string[], current: string, delta: 1 | -1): string {
  const index = ids.indexOf(current);
  if (ids.length === 0) return current;
  return ids[Math.max(0, Math.min(ids.length - 1, (index < 0 ? 0 : index) + delta))];
}

/** Up to this many items the table opens the first beside it on initial entry. */
export const FEW_ITEMS = 6;

/** The list's width beside an open item: at least 300, and never so wide that the item has less than 480. */
export const clampSplit = (total: number, wanted: number) => Math.max(300, Math.min(total - 480, wanted));

/** The passive library's item list, shared by LibraryPage and QuantShell navigation. */
export function useLibrary(ctx: ModuleContext, api: LibraryApi, query = "") {
  const [data, setData] = useState<LibraryList | null>(null);
  const [error, setError] = useState<string | null>(null);
  const asked = useRef(0);
  const load = () => {
    const ticket = ++asked.current;
    return api.list(query.trim() ? { query: query.trim() } : {}).then(
      value => {
        if (ticket === asked.current) {
          setData(value);
          setError(null);
        }
      },
      reason => {
        if (ticket === asked.current) setError(reason instanceof Error ? reason.message : String(reason));
      },
    );
  };
  useEffect(() => {
    void load();
  }, [api, query]);
  useEvent(ctx, "quant.library_changed", () => void load(), () => void load());
  return { data, items: data === null ? null : data.items, error, reload: load };
}

type FilterId = "all" | SnapshotKind;

const FILTERS: { id: FilterId; label: string; test(row: LibraryRow): boolean }[] = [
  { id: "all", label: t("All"), test: () => true },
  { id: "signal", label: t("Signals"), test: row => row.kind === "signal" },
  { id: "strategy_returns", label: t("Strategy returns"), test: row => row.kind === "strategy_returns" },
  { id: "allocation", label: t("Allocations"), test: row => row.kind === "allocation" },
];

export function LibraryPage({
  ctx,
  state,
  update,
  onHome,
  onOpenObject,
  onOpenVersion,
  onOpenRun,
}: {
  ctx: ModuleContext;
  state: ShellState;
  update(patch: Partial<ShellState>): void;
  onHome(): void;
  onOpenObject(id: string): void;
  onOpenVersion(versionId: string): void;
  onOpenRun(runId: string, cell?: number): void;
}) {
  const api = useMemo(() => libraryApi(ctx), [ctx]);
  const toast = useTxToast();
  const [filter, setFilter] = useState<FilterId>("all");
  const [query, setQuery] = useState("");
  const { data, items, error, reload } = useLibrary(ctx, api);
  const [width, setWidth] = useState<number | null>(null);
  const [filled, setFilled] = useState(false);
  const [code, setCode] = useState<{ open: boolean; file?: string }>({ open: false });
  const [importOpen, setImportOpen] = useState(false);
  const [importTarget, setImportTarget] = useState<InitialImportTarget | undefined>(undefined);
  const body = useRef<HTMLDivElement>(null);
  const [compact, setCompact] = useState(false);

  useEffect(() => {
    if (!body.current) return;
    const observer = new ResizeObserver(([entry]) => setCompact(entry.contentRect.width < 820));
    observer.observe(body.current);
    return () => observer.disconnect();
  }, []);

  const current = state.itemId ?? null;
  const tab = (state.libraryTab as TabId | undefined) ?? "overview";

  const rows = useMemo(() => {
    const test = FILTERS.find(item => item.id === filter)?.test ?? (() => true);
    const q = query.trim().toLowerCase();
    return (items ?? []).filter(test).filter(row => !q || row.name.toLowerCase().includes(q));
  }, [items, filter, query]);

  const open = current !== null;
  const select = (itemId: string | null) => {
    update({ itemId: itemId ?? undefined, versionId: undefined, libraryTab: undefined });
    setCode({ open: false });
  };

  const backInside = () => {
    if (code.open) setCode({ open: false });
    else if (filled) setFilled(false);
    else if (state.versionId) update({versionId: undefined});
    else if (tab !== "overview") update({libraryTab: undefined});
    else if (open) select(null);
    else return false;
    return true;
  };
  usePanelBack(ctx, backInside, "detail");

  const arrived = useRef(false);
  useEffect(() => {
    if (arrived.current || items === null) return;
    arrived.current = true;
    if (current === null && items.length > 0 && !compact) {
      select(items[0].itemId);
    }
  }, [items]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (document.querySelector("[role=dialog], [data-radix-popper-content-wrapper]")) return;
      const target = event.target as HTMLElement | null;
      if (event.key === "Escape" && open && !target?.closest("input")) {
        select(null);
        setFilled(false);
      }
      if (
        (event.key === "ArrowDown" || event.key === "ArrowUp")
        && open
        && !target?.closest("input, textarea, select, [role=tablist]")
      ) {
        const ids = rows.map(row => row.itemId);
        if (ids.length > 0) {
          event.preventDefault();
          select(neighbour(ids, current!, event.key === "ArrowDown" ? 1 : -1));
        }
      }
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [open, current, rows]);

  const drag = (event: React.MouseEvent) => {
    event.preventDefault();
    if (!body.current) return;
    const box = body.current.getBoundingClientRect();
    const move = (moved: MouseEvent) => setWidth(clampSplit(box.width, moved.clientX - box.left));
    const up = () => {
      window.removeEventListener("mousemove", move);
      window.removeEventListener("mouseup", up);
    };
    window.addEventListener("mousemove", move);
    window.addEventListener("mouseup", up);
  };

  return (
    <div className="lb-page">
      <header className="tx-panelhead qx-bar lb-bar">
        <TxButton variant="quiet" size="sm" onClick={() => { if (!backInside()) onHome(); }}>
          <TxIcon name="arrow-left" />
          {t("Back")}
        </TxButton>
        <TxObjectTitle
          name={t("Library")}
          kind={
            items === null
              ? ""
              : items.length === 1
                ? t("1 item")
                : t("{count} items", { count: items.length })
          }
        />
        <span className="tx-spacer" />
        <TxButton
          size="sm"
          variant="primary"
          onClick={() => {
            setImportTarget(undefined);
            setImportOpen(true);
          }}
        >
          <TxIcon name="download" />
          {t("Import CSV / Parquet")}
        </TxButton>
        {open && (
          <TxButton
            size="sm"
            variant="quiet"
            onClick={() => setCode(value => ({ open: !value.open, file: value.file }))}
          >
            <TxIcon name="code" />
            {code.open ? t("Hide source") : t("Frozen source")}
          </TxButton>
        )}
      </header>

      {error && (
        <div className="qx-page-error" role="alert">
          <span>{error}</span>
        </div>
      )}

      <div
        className={`lb${open ? " lb-open" : ""}${open && filled ? " lb-filled" : ""}`}
        ref={body}
        style={open && width !== null ? ({ ["--lb-w" as string]: `${width}px` } as React.CSSProperties) : undefined}
      >
        <div className="lb-lpane">
          <div className="lb-tbar">
            {open ? (
              <>
                <TxButton
                  size="sm"
                  variant="quiet"
                  onClick={() => {
                    select(null);
                    setFilled(false);
                  }}
                >
                  <TxIcon name="arrow-left" />
                  {t("All snapshots")}
                </TxButton>
                <span className="lb-sp" />
                <TxSearch value={query} onValueChange={setQuery} placeholder={t("Name")} aria-label={t("Name")} />
              </>
            ) : (
              <>
                <TxSegmented
                  label={t("Filter")}
                  value={filter}
                  onChange={val => setFilter(val as FilterId)}
                  options={FILTERS.map(item => ({
                    value: item.id,
                    label: `${item.label} ${(items ?? []).filter(item.test).length}`,
                  }))}
                />
                <TxSearch value={query} onValueChange={setQuery} placeholder={t("Name")} aria-label={t("Name")} />
                <span className="lb-sp" />
              </>
            )}
          </div>

          <div className="lb-tscroll">
            {items !== null && rows.length === 0 ? (
              <div className="lb-calm">
                {items.length === 0
                  ? t("No snapshots published yet. Publish from a run or import a local CSV / Parquet file.")
                  : t("No snapshots match the current filter.")}
              </div>
            ) : (
              <LibraryTable rows={rows} selected={current} compact={open || compact} onSelect={select} />
            )}
          </div>
        </div>

        {open && <div className="lb-gut" onMouseDown={drag} role="separator" aria-orientation="vertical" />}

        {open && (
          <div className="lb-cpane">
            <LibraryItem
              key={current}
              ctx={ctx}
              api={api}
              itemId={current!}
              versionId={state.versionId}
              tab={tab}
              refresh={data?.total ?? 0}
              handlers={{
                onClose: () => {
                  select(null);
                  setFilled(false);
                },
                onFill: () => setFilled(value => !value),
                filled,
                onTab: next => update({ libraryTab: next }),
                onVersion: nextVersionId => update({ versionId: nextVersionId || undefined }),
                onCode: () => setCode(curr => ({ open: !curr.open, file: curr.file })),
                codeOpen: code.open,
                onImportNewVersion: target => {
                  setImportTarget(target);
                  setImportOpen(true);
                },
                onOpenObject,
                onOpenVersion,
                onOpenRun,
                onItemDeleted: () => {
                  select(null);
                  setFilled(false);
                  void reload();
                },
              }}
            />
          </div>
        )}

        {open && code.open && (
          <CodeColumn
            api={api}
            itemId={current!}
            versionId={state.versionId}
            requestedFile={code.file}
            onSelectFile={file => setCode({ open: true, file })}
            onClose={() => setCode({ open: false })}
          />
        )}
      </div>

      <ImportWizard
        api={api}
        open={importOpen}
        initialTarget={importTarget}
        onClose={() => setImportOpen(false)}
        onPublished={result => {
          setImportOpen(false);
          toast({
            title: t("Imported {name} v{version}", { name: result.name, version: result.version }),
          });
          void reload();
          update({ itemId: result.itemId, versionId: result.versionId, libraryTab: "overview" });
        }}
      />
    </div>
  );
}

function CodeColumn({
  api,
  itemId,
  versionId,
  requestedFile,
  onSelectFile,
  onClose,
}: {
  api: LibraryApi;
  itemId: string;
  versionId: string | undefined;
  requestedFile?: string;
  onSelectFile(name: string): void;
  onClose(): void;
}) {
  const view = useCode(api, itemId, versionId, requestedFile);
  if (view === null) {
    return (
      <div className="lb-code">
        <div className="lb-pad">
          <TxSkeleton width="40%" />
        </div>
      </div>
    );
  }
  return (
    <CodePane
      title={view.title}
      file={view.file}
      files={view.files}
      lines={view.lines}
      frozen={view.frozen}
      from={view.from}
      onSelectFile={onSelectFile}
      onClose={onClose}
    />
  );
}
