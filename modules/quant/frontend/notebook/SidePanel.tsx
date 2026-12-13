/** Notebook side panel: kernel variables + passive snapshot library browser (Signals / Strategy returns / Allocations).
 *  Obsolete `Models` group and ops-state indicators are removed; one click inserts `q.library.read(...)`. */
import { t } from "../i18n";
import { useState, type UIEvent } from "react";
import { TxButton, TxIcon, TxIconButton, TxInput } from "@talyx/sdk";
import type { Loaded, Variable } from "../notebook";
import { TableExplorer, type TableData } from "./TableExplorer";
import "./notebook.css";

export type LibraryGroup = "Signals" | "Strategy returns" | "Allocations";

export interface LibraryEntry {
  group: LibraryGroup;
  name: string;
  variable: string;
  version: number | null;
  versionId: string;
  note: string;
}
export type Side = "vars" | "lib" | null;

const GROUPS: Record<LibraryGroup, string> = {
  Signals: t("Signals"),
  "Strategy returns": t("Strategy returns"),
  Allocations: t("Allocations"),
};

function slugVariable(name: string): string {
  const base = name
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "_")
    .replace(/^_+|_+$/g, "");
  if (!base) return "snapshot";
  return /^\d/.test(base) ? `s_${base}` : base;
}

/** The line that reads a passive snapshot version into a variable. */
export const readLine = (entry: LibraryEntry) =>
  `${entry.variable} = q.library.read(version_id=${JSON.stringify(entry.versionId)})`;

export function sizeText(bytes: number | null): string {
  if (bytes === null) return "—";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 ** 2) return t("{value} KB", { value: Math.round(bytes / 1024) });
  return `${(bytes / 1024 ** 2).toFixed(bytes < 10 * 1024 ** 2 ? 1 : 0)} MB`;
}

const ROW = 28, OVERSCAN = 12;
export function visibleRows(count: number, scrollTop: number, viewport = 520): { from: number; to: number } {
  if (count <= 200) return { from: 0, to: count };
  const from = Math.max(0, Math.floor(scrollTop / ROW) - OVERSCAN);
  return { from, to: Math.min(count, from + Math.ceil(viewport / ROW) + 2 * OVERSCAN) };
}

export function SidePanel({
  side,
  variables,
  loaded,
  opened,
  library,
  kernelLine,
  onInsert,
  onOpenVariable,
  onCloseVariable,
}: {
  side: Exclude<Side, null>;
  variables: Variable[];
  loaded: Loaded[];
  opened: { name: string; table: TableData | null } | null;
  library: LibraryEntry[];
  kernelLine: string;
  onInsert(line: string): void;
  onOpenVariable(name: string, cursor?: string): void;
  onCloseVariable(): void;
}) {
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState("");
  const shown = variables.filter(item => item.name.toLowerCase().includes(filter.toLowerCase()));
  const [top, setTop] = useState(0);
  const window_ = visibleRows(shown.length, top);

  return (
    <aside className="qv-notebook-side">
      {side === "vars" ? (
        <>
          <div className="tx-regionhead">
            <h3>{t("Variables")}</h3>
            <span className="tx-regionsub">{variables.length}</span>
            <span className="tx-spacer" />
            {variables.length > 20 && (
              <span className="qv-notebook-search">
                <TxIcon name="search" />
                <TxInput value={filter} placeholder={t("Name")} onChange={event => setFilter(event.target.value)} />
              </span>
            )}
          </div>
          <div className="qv-scroll" onScroll={(event: UIEvent<HTMLDivElement>) => setTop(event.currentTarget.scrollTop)}>
            <table className="qv-table">
              <tbody>
                {window_.from > 0 && (
                  <tr aria-hidden="true" style={{ height: window_.from * ROW }}>
                    <td colSpan={4} />
                  </tr>
                )}
                {shown.slice(window_.from, window_.to).map(item => (
                  <tr
                    key={item.name}
                    title={item.fromCell === null ? undefined : t("From cell [{fromCell}]", { fromCell: item.fromCell })}
                    onClick={() => onOpenVariable(item.name)}
                  >
                    <td className="l qv-notebook-var">{item.name}</td>
                    <td className="l qv-notebook-dim">{item.type}</td>
                    <td>{item.shape ?? ""}</td>
                    <td className="qv-notebook-dim">{sizeText(item.size)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            {opened !== null && (
              <div className="qv-notebook-opened">
                <div className="tx-regionhead">
                  <h3>{opened.name}</h3>
                  <span className="tx-spacer" />
                  <TxButton variant="quiet" size="sm" onClick={onCloseVariable}>
                    <TxIcon name="close" />
                    {t.c("action", "Close")}
                  </TxButton>
                </div>
                {opened.table === null ? (
                  <p className="qv-notebook-dim">{t("Not a table")}</p>
                ) : (
                  <>
                    <TableExplorer table={opened.table} />
                    {Boolean(opened.table.offset) && (
                      <TxButton size="sm" onClick={() => onOpenVariable(opened.name)}>{t("First page")}</TxButton>
                    )}
                    {opened.table.nextCursor && <>
                      <TxButton size="sm" onClick={() => onOpenVariable(opened.name, opened.table!.nextCursor!)}>{t("Next page")}</TxButton>
                      <TxButton size="sm" onClick={() => onOpenVariable(opened.name, String(opened.table!.shape[0] - 1))}>{t("Last row")}</TxButton>
                    </>}
                  </>
                )}
              </div>
            )}
            {loaded.length > 0 && (
              <>
                <div className="tx-regionhead">
                  <h3>{t("Loaded")}</h3>
                  <span className="tx-regionsub">{loaded.length}</span>
                </div>
                {loaded.map((item, index) => (
                  <div key={index} className="qv-notebook-loaded">
                    <code>{item.name}</code>
                    <span>{item.what}</span>

                  </div>
                ))}
              </>
            )}
            {kernelLine && (
              <>
                <div className="tx-regionhead">
                  <h3>{t("Kernel")}</h3>
                </div>
                <div className="qv-notebook-loaded">
                  <span>{kernelLine}</span>
                </div>
              </>
            )}
          </div>
        </>
      ) : (
        <>
          <div className="tx-regionhead">
            <h3>{t("Library")}</h3>
            <span className="tx-regionsub">{library.length}</span>
            <span className="tx-spacer" />
            <span className="qv-notebook-search">
              <TxIcon name="search" />
              <TxInput value={query} placeholder={t("Name")} onChange={event => setQuery(event.target.value)} />
            </span>
          </div>
          <div className="qv-scroll">
            {(Object.entries(GROUPS) as [LibraryGroup, string][]).map(([group, label]) => {
              const items = library.filter(
                entry => entry.group === group && entry.name.toLowerCase().includes(query.toLowerCase()),
              );
              return items.length ? (
                <div key={group}>
                  <div className="qv-notebook-libgroup">{label}</div>
                  {items.map(entry => (
                    <TxButton
                      key={entry.versionId}
                      variant="row"
                      size="sm"
                      className="qv-notebook-libitem"
                      onClick={() => onInsert(readLine(entry))}
                    >
                      <span className="qv-notebook-libname">{entry.name}</span>
                      <span className="qv-notebook-dim tx-num">{entry.note}</span>
                      <span className="qv-notebook-insert">{t("Insert")}</span>
                    </TxButton>
                  ))}
                </div>
              ) : null;
            })}
          </div>
        </>
      )}
    </aside>
  );
}

export function Rail({ side, onSide }: { side: Side; onSide(next: Side): void }) {
  return (
    <nav className="qv-notebook-rail">
      <TxIconButton
        label={t("Variables")}
        icon="list"
        tone={side === "vars" ? "active" : "default"}
        onClick={() => onSide(side === "vars" ? null : "vars")}
      />
      <TxIconButton
        label={t("Library")}
        icon="bookmark"
        tone={side === "lib" ? "active" : "default"}
        onClick={() => onSide(side === "lib" ? null : "lib")}
      />
    </nav>
  );
}

/** Map `read_library` passive snapshots into side panel groups (`Signals`, `Strategy returns`, `Allocations`). */
export function libraryEntries(listing: unknown): LibraryEntry[] {
  const items =
    (
      listing as {
        items?: {
          name: string;
          variable?: string;
          kind: string;
          latestVersionId: string;
          latestVersion?: number | null;
          versions?: { version: number }[];
        }[];
      }
    )?.items ?? [];
  const group = (kind: string): LibraryGroup =>
    kind === "allocation" ? "Allocations" : kind === "strategy_returns" ? "Strategy returns" : "Signals";

  return items.filter(item => item.latestVersionId).map(item => {
    const newest =
      typeof item.latestVersion === "number"
        ? item.latestVersion
        : (item.versions ?? []).reduce<number | null>(
            (best, ver) => (best === null || ver.version > best ? ver.version : best),
            null,
          );
    return {
      group: group(item.kind),
      name: item.name,
      variable: item.variable || slugVariable(item.name),
      version: newest,
      versionId: item.latestVersionId,
      note: newest === null ? "" : `v${newest}`,
    };
  });
}
