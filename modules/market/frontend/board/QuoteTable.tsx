/* The quote table every page uses: 26px rows without row lines, numeric columns at fixed widths sitting together, a
   table that keeps its width instead of stretching its columns. Optional groups (collapsible), sorting by a column
   inside each group (down, up, then back to the user's own order), and optional native HTML5 drag-and-drop row
   reordering / cross-group moves. The caller keeps the sort, the closed groups and the selection, so it can move
   through the rows in the order shown. */
import { Fragment, useRef, useState, type DragEvent, type ReactNode } from "react";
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
export interface Group<R> {
  /** Stable group key (defaults to name when omitted). */
  id?: string;
  name: string;
  rows: R[];
  /** Said after the name instead of the count ("delayed 15 min"). */
  note?: string;
}
export interface Sort { key: string; dir: 1 | -1 }
export type DropPlacement = "before" | "after" | "into";
export interface RowDropTarget {
  sourceKey: string;
  targetGroupId: string;
  targetRowKey: string | null;
  placement: DropPlacement;
}

interface DropHint {
  groupId: string;
  rowKey: string | null;
  placement: DropPlacement;
}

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

const sameHint = (a: DropHint | null, b: DropHint | null) =>
  a === b || (Boolean(a && b) && a!.groupId === b!.groupId && a!.rowKey === b!.rowKey && a!.placement === b!.placement);

export function QuoteTable<R>({
  columns, groups, rows, rowKey, selected, onPick, sort, onSort, closed, onToggle, width, off,
  className = "", renderGroupLabel, renderGroupActions, onRowDrop,
}: {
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
  /** Collapsible groups: the ids (or names) of the closed ones. */
  closed?: Set<string>;
  onToggle?: (key: string) => void;
  /** The table's width when it keeps its columns' widths; null spans the box. */
  width: number | null;
  /** A row whose instrument does not trade now (halted). */
  off?: (row: R) => boolean;
  /** Optional custom label content inside a group header (e.g. inline rename input). */
  renderGroupLabel?: (group: Group<R>) => ReactNode;
  /** Optional right-aligned actions inside a group header. */
  renderGroupActions?: (group: Group<R>) => ReactNode;
  /** Optional native HTML5 drag-and-drop callback for row reordering and cross-group moves. */
  onRowDrop?: (drop: RowDropTarget) => void;
}) {
  const dragKeyRef = useRef<string | null>(null);
  const [draggingKey, setDraggingKey] = useState<string | null>(null);
  const [dropHint, setDropHint] = useState<DropHint | null>(null);
  const dnd = Boolean(onRowDrop);

  const clearDrag = () => {
    dragKeyRef.current = null;
    setDraggingKey(null);
    setDropHint(null);
  };

  const setHint = (next: DropHint | null) => {
    setDropHint(prev => (sameHint(prev, next) ? prev : next));
  };

  const rowPlacement = (event: DragEvent<HTMLTableRowElement>): "before" | "after" => {
    const rect = event.currentTarget.getBoundingClientRect();
    return event.clientY - rect.top < rect.height / 2 ? "before" : "after";
  };

  /* The column that takes the room left: one with no width, else (spanning the box) the first. */
  const flex = width || columns.some(c => !c.w) ? -1 : 0;
  const cls = (column: Column<R>, row: R) => typeof column.cls === "function" ? column.cls(row) : column.cls;
  const customSection = Boolean(renderGroupLabel || renderGroupActions);

  const line = (row: R, groupId: string) => {
    const key = rowKey(row);
    const dropPos = dnd && dropHint && dropHint.groupId === groupId && dropHint.rowKey === key ? dropHint.placement : undefined;
    return <tr
      key={key}
      className="row"
      data-selected={key === selected ? "true" : undefined}
      data-off={off?.(row) ? "" : undefined}
      data-draggable={dnd ? "" : undefined}
      data-dragging={dnd && draggingKey === key ? "" : undefined}
      data-drop={dropPos}
      draggable={dnd || undefined}
      onClick={() => onPick(row)}
      onDragStart={dnd ? event => {
        if ((event.target as HTMLElement | null)?.closest?.("button, input, select, textarea")) {
          event.preventDefault();
          return;
        }
        dragKeyRef.current = key;
        setDraggingKey(key);
        event.dataTransfer.effectAllowed = "move";
        event.dataTransfer.setData("text/plain", key);
      } : undefined}
      onDragOver={dnd ? event => {
        const source = dragKeyRef.current;
        if (!source) return;
        event.preventDefault();
        event.dataTransfer.dropEffect = "move";
        if (source === key) {
          setHint(null);
          return;
        }
        setHint({ groupId, rowKey: key, placement: rowPlacement(event) });
      } : undefined}
      onDrop={dnd ? event => {
        event.preventDefault();
        const source = dragKeyRef.current || event.dataTransfer.getData("text/plain");
        const placement = rowPlacement(event);
        clearDrag();
        if (source && source !== key) {
          onRowDrop!({ sourceKey: source, targetGroupId: groupId, targetRowKey: key, placement });
        }
      } : undefined}
      onDragEnd={dnd ? clearDrag : undefined}
    >
      {columns.map(column => <TxTd key={column.key} numeric={column.numeric} className={cls(column, row)}>{column.cell(row)}</TxTd>)}
    </tr>;
  };

  return <TxTable className={`mkb-qt ${className}`} stickyHead style={width ? { width } : undefined} data-fixed={width ? "" : undefined}>
    <colgroup>{columns.map((column, i) => <col key={column.key} style={column.w && i !== flex ? { width: column.w } : undefined} />)}</colgroup>
    <thead><tr>{columns.map(column => column.sort
      ? <TxTh key={column.key} numeric={column.numeric} className={column.thCls} sort={sort?.key === column.key ? (sort.dir < 0 ? "descending" : "ascending") : "none"}
        onClick={() => onSort(column.key)}>{column.label}</TxTh>
      : <TxTh key={column.key} numeric={column.numeric} className={column.thCls}>{column.label}</TxTh>)}</tr></thead>
    <tbody
      onDragLeave={dnd ? event => {
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setHint(null);
      } : undefined}
    >{groups ? groups.map(group => {
      const groupId = group.id ?? group.name;
      const shut = closed?.has(groupId);
      const secDrop = dnd && dropHint && dropHint.groupId === groupId && dropHint.placement === "into" ? "into" : undefined;
      return <Fragment key={groupId}>
        <tr
          className="sec"
          data-closed={shut ? "" : undefined}
          data-fold={onToggle ? "" : undefined}
          data-drop={secDrop}
          onClick={() => onToggle?.(groupId)}
          onDragOver={dnd ? event => {
            if (!dragKeyRef.current) return;
            event.preventDefault();
            event.dataTransfer.dropEffect = "move";
            setHint({ groupId, rowKey: null, placement: "into" });
          } : undefined}
          onDrop={dnd ? event => {
            event.preventDefault();
            const source = dragKeyRef.current || event.dataTransfer.getData("text/plain");
            clearDrag();
            if (source) {
              onRowDrop!({ sourceKey: source, targetGroupId: groupId, targetRowKey: null, placement: "into" });
            }
          } : undefined}
        >
          <td colSpan={columns.length}>{customSection ? (
            <div className="mkb-qt-sec-row">
              <div className="mkb-qt-sec-main">
                {onToggle && <span className="chev"><TxIcon name="chevron" /></span>}
                {renderGroupLabel ? renderGroupLabel(group) : group.name}
                <span className="n">{group.note ?? group.rows.length}</span>
              </div>
              {renderGroupActions && (
                <div className="mkb-qt-sec-acts" onClick={e => e.stopPropagation()}>{renderGroupActions(group)}</div>
              )}
            </div>
          ) : (
            <>{onToggle && <span className="chev"><TxIcon name="chevron" /></span>}{group.name}<span className="n">{group.note ?? group.rows.length}</span></>
          )}</td>
        </tr>
        {!shut && ordered(group.rows, columns, sort).map(row => line(row, groupId))}
      </Fragment>;
    }) : ordered(rows!, columns, sort).map(row => line(row, ""))}</tbody>
  </TxTable>;
}
