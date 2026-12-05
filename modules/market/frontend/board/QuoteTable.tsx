/* The quote table every page uses: 26px rows without row lines, numeric columns at fixed widths sitting together, a
   table that keeps its width instead of stretching its columns. Optional groups (collapsible), sorting by a column
   inside each group (down, up, then back to the user's own order). The caller keeps the sort, the closed groups and
   the selection, so it can move through the rows in the order shown. */
import { Fragment, type ReactNode } from "react";
import { TxIcon, TxTable, TxTd, TxTh } from "@talyx/sdk";

export interface Column<R> {
  key: string;
  label: ReactNode;
  /** Width in px. */
  w: number;
  numeric?: boolean;
  cell: (row: R) => ReactNode;
  cls?: string | ((row: R) => string);
  /** The value the column sorts by; a column without it does not sort. */
  sort?: (row: R) => number | string | null | undefined;
  thCls?: string;
}
export interface Group<R> { name: string; rows: R[]; /** Said after the name instead of the count ("delayed 15 min"). */ note?: string }
export interface Sort { key: string; dir: 1 | -1 }

/** The rows of a group in the order shown. */
export function ordered<R>(rows: R[], columns: Column<R>[], sort: Sort | null): R[] {
  const column = sort && columns.find(c => c.key === sort.key);
  if (!column?.sort) return rows;
  const value = column.sort;
  return rows.slice().sort((a, b) => {
    const x = value(a), y = value(b);
    if (x == null || y == null) return Number(x == null) - Number(y == null);
    if (typeof x === "string" || typeof y === "string") {
      return String(x).localeCompare(String(y)) * sort!.dir;
    }
    return (x - y) * sort!.dir;
  });
}
/** Down, up, then the user's own order. */
export function nextSort(sort: Sort | null, key: string): Sort | null {
  if (sort?.key !== key) return { key, dir: -1 };
  return sort.dir < 0 ? { key, dir: 1 } : null;
}

export function QuoteTable<R>({ columns, groups, rows, rowKey, selected, onPick, sort, onSort, closed, onToggle, width, off, className = "" }: {
  columns: Column<R>[];
  /** Rows in groups, each under its header; or plain rows. */
  groups?: Group<R>[];
  rows?: R[];
  className?: string;
  rowKey: (row: R) => string;
  selected: string | null;
  onPick: (row: R) => void;
  sort: Sort | null;
  onSort: (key: string) => void;
  /** Collapsible groups: the names of the closed ones. */
  closed?: Set<string>;
  onToggle?: (name: string) => void;
  /** The table's width when it keeps its columns' widths; null spans the box. */
  width: number | null;
  /** A row whose instrument does not trade now (halted). */
  off?: (row: R) => boolean;
}) {
  /* The column that takes the room left: one with no width, else (spanning the box) the first. */
  const flex = width || columns.some(c => !c.w) ? -1 : 0;
  const cls = (column: Column<R>, row: R) => typeof column.cls === "function" ? column.cls(row) : column.cls;
  const line = (row: R) => <tr key={rowKey(row)} className="row" data-selected={rowKey(row) === selected ? "true" : undefined}
    data-off={off?.(row) ? "" : undefined} onClick={() => onPick(row)}>
    {columns.map(column => <TxTd key={column.key} numeric={column.numeric} className={cls(column, row)}>{column.cell(row)}</TxTd>)}
  </tr>;
  return <TxTable className={`mkb-qt ${className}`} stickyHead style={width ? { width } : undefined} data-fixed={width ? "" : undefined}>
    <colgroup>{columns.map((column, i) => <col key={column.key} style={column.w && i !== flex ? { width: column.w } : undefined} />)}</colgroup>
    <thead><tr>{columns.map(column => column.sort
      ? <TxTh key={column.key} numeric={column.numeric} className={column.thCls} sort={sort?.key === column.key ? (sort.dir < 0 ? "descending" : "ascending") : "none"}
        onClick={() => onSort(column.key)}>{column.label}</TxTh>
      : <TxTh key={column.key} numeric={column.numeric} className={column.thCls}>{column.label}</TxTh>)}</tr></thead>
    <tbody>{groups ? groups.map(group => {
      const shut = closed?.has(group.name);
      return <Fragment key={group.name}>
        <tr className="sec" data-closed={shut ? "" : undefined} data-fold={onToggle ? "" : undefined} onClick={() => onToggle?.(group.name)}>
          <td colSpan={columns.length}>{onToggle && <span className="chev"><TxIcon name="chevron" /></span>}{group.name}<span className="n">{group.note ?? group.rows.length}</span></td>
        </tr>
        {!shut && ordered(group.rows, columns, sort).map(line)}
      </Fragment>;
    }) : ordered(rows!, columns, sort).map(line)}</tbody>
  </TxTable>;
}
