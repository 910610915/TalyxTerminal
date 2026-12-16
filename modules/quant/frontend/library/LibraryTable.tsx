/* Passive snapshot directory table: clean plain-text hierarchy (no ops states, no bordered pills or dots). */
import { t } from "../i18n";
import { TxTable, TxTd, TxTh } from "@talyx/sdk";
import { mdy, nf } from "./format";
import type { LibraryRow, SnapshotKind } from "./api";

export type { LibraryRow } from "./api";

export const KIND_LABEL: Record<SnapshotKind, string> = {
  signal: t("Signal"),
  strategy_returns: t("Strategy returns"),
  allocation: t("Allocation"),
};

export function formatSnapshotMeta(row: LibraryRow): string {
  const parts: string[] = [KIND_LABEL[row.kind]];
  if (row.currency) parts.push(row.currency);
  if (row.calendarId) parts.push(row.calendarId);
  if (row.netOfCost !== null) parts.push(row.netOfCost ? t("Net of cost") : t("Gross"));
  return parts.join(" · ");
}

export function LibraryTable({
  rows,
  selected,
  compact = false,
  onSelect,
}: {
  rows: LibraryRow[];
  selected: string | null;
  compact?: boolean;
  onSelect(itemId: string): void;
}) {
  if (compact) {
    return (
      <TxTable className="lb-table" data-compact="">
        <colgroup>
          <col />
          <col style={{ width: 124 }} />
          <col style={{ width: 52 }} />
        </colgroup>
        <thead>
          <tr>
            <TxTh>{t("Name")}</TxTh>
            <TxTh>{t("Kind")}</TxTh>
            <TxTh align="right">{t("Ver.")}</TxTh>
          </tr>
        </thead>
        <tbody>
          {rows.map(row => (
            <tr
              key={row.itemId}
              className="lb-click"
              data-selected={row.itemId === selected}
              onClick={() => onSelect(row.itemId)}
            >
              <TxTd className="lb-name" title={formatSnapshotMeta(row)}>
                <b>{row.name}</b>
              </TxTd>
              <TxTd className="lb-kind">{KIND_LABEL[row.kind]}</TxTd>
              <TxTd align="right" className="lb-num lb-t2">
                {row.latestVersion !== null ? `v${row.latestVersion}` : "—"}
              </TxTd>
            </tr>
          ))}
        </tbody>
      </TxTable>
    );
  }

  return (
    <TxTable className="lb-table">
      <colgroup>
        <col />
        <col style={{ width: 148 }} />
        <col style={{ width: 72 }} />
        <col style={{ width: 88 }} />
        <col style={{ width: 76 }} />
        <col style={{ width: 120 }} />
      </colgroup>
      <thead>
        <tr>
          <TxTh>{t("Name")}</TxTh>
          <TxTh>{t("Kind")}</TxTh>
          <TxTh align="right">{t("Latest")}</TxTh>
          <TxTh align="right">{t("Rows")}</TxTh>
          <TxTh align="right">{t("Refs")}</TxTh>
          <TxTh align="right">{t("Updated")}</TxTh>
        </tr>
      </thead>
      <tbody>
        {rows.map(row => (
          <tr
            key={row.itemId}
            className="lb-click"
            data-selected={row.itemId === selected}
            onClick={() => onSelect(row.itemId)}
          >
            <TxTd className="lb-name" title={formatSnapshotMeta(row)}>
              <b>{row.name}</b>
            </TxTd>
            <TxTd className="lb-kind">{KIND_LABEL[row.kind]}</TxTd>
            <TxTd align="right" className="lb-num lb-t2">
              {row.latestVersion !== null ? `v${row.latestVersion}` : "—"}
            </TxTd>
            <TxTd align="right" className="lb-num">
              {nf(row.rowCount, 0)}
            </TxTd>
            <TxTd align="right" className="lb-num lb-t2">
              {row.refCount > 0 ? row.refCount : <span className="lb-t4">0</span>}
            </TxTd>
            <TxTd align="right" className="lb-t3">
              {row.updatedAt ? mdy(row.updatedAt) : "—"}
            </TxTd>
          </tr>
        ))}
      </tbody>
    </TxTable>
  );
}
