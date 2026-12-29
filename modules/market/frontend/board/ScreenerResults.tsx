/* Market Screener results pane: match bar, zero-flash empty state, backend-sorted QuoteTable, and full HK 5-digit codes. */
import { useMemo } from "react";
import { TxButton, TxEmpty, TxIcon } from "@talyx/sdk";
import { t } from "../i18n";
import { InstCell } from "./cells";
import { compact, dir, fmtPrice, num, pct } from "./format";
import type { ScreenMode } from "./nav";
import { QuoteTable, type Column, type Group, type Sort } from "./QuoteTable";
import {
  COND_FIELDS_BY_KEY, resolveScreenerEmptyKind, toBoardInst,
  type MetricFormatKind, type MissingHistory, type ScreenOutput, type ScreenRowObj,
} from "./screenerModel";

export function formatMetricCell(raw: unknown, fmt?: MetricFormatKind): string {
  if (raw == null || typeof raw !== "number" || !Number.isFinite(raw)) return "—";
  if (fmt === "ratio") return `${(raw * 100).toFixed(2)}%`;
  if (fmt === "percent") return `${raw.toFixed(2)}%`;
  if (fmt === "multiple") return `${raw.toFixed(2)}x`;
  if (fmt === "decimal") return num(raw, 2);
  if (fmt === "usd") return `$${compact(raw)}`;
  if (fmt === "price") return fmtPrice(raw, 2);
  return compact(raw);
}

/** Group screener rows by `groupBy`: consecutive board counts for `"boards"`/`"yboards"`, string/scalar buckets otherwise. */
export function buildScreenerGroups(
  rows: readonly ScreenRowObj[],
  groupBy: string | null,
): Group<ScreenRowObj>[] | undefined {
  if (!groupBy || !rows.length) return undefined;
  if (groupBy === "boards" || groupBy === "yboards") {
    const by = new Map<number, ScreenRowObj[]>();
    for (const r of rows) {
      const raw = r[groupBy];
      const n = typeof raw === "number" && Number.isFinite(raw) ? raw : Number(raw ?? 1);
      const key = Number.isFinite(n) ? n : 1;
      by.set(key, [...(by.get(key) ?? []), r]);
    }
    return [...by.keys()].sort((a, b) => b - a).map(n => ({
      name: n === 1 ? t("First board") : t("{n} boards in a row", { n }),
      rows: by.get(n)!,
    }));
  }
  const by = new Map<string, ScreenRowObj[]>();
  const missing: ScreenRowObj[] = [];
  for (const r of rows) {
    const raw = r[groupBy];
    const label = raw == null
      ? ""
      : typeof raw === "number"
        ? (Number.isFinite(raw) ? String(raw) : "")
        : String(raw).trim();
    if (!label) {
      missing.push(r);
      continue;
    }
    by.set(label, [...(by.get(label) ?? []), r]);
  }
  const groups: Group<ScreenRowObj>[] = [...by.entries()]
    .sort((a, b) => b[1].length - a[1].length || a[0].localeCompare(b[0]))
    .map(([name, groupRows]) => ({ name, rows: groupRows }));
  if (missing.length > 0) {
    groups.push({ name: t("Other"), rows: missing });
  }
  return groups;
}

export function ScreenerResults({
  result, rows, groupBy, sort, openRow, mode,
  running, pendingRun, hasRun, problem,
  onPickRow, onSortKey, onRetry, onSaveAsWatchlist, onExportParquet,
}: {
  result: ScreenOutput | null;
  rows: ScreenRowObj[];
  groupBy: string | null;
  sort: Sort | null;
  openRow: ScreenRowObj | null;
  mode: ScreenMode;
  running: boolean;
  pendingRun: boolean;
  hasRun: boolean;
  problem: string | null;
  onPickRow: (row: ScreenRowObj) => void;
  onSortKey: (key: string) => void;
  onRetry: () => void;
  onSaveAsWatchlist: () => void;
  onExportParquet: () => void;
}) {
  const mh: MissingHistory | null = result?.missingHistory ?? null;
  const warnings = useMemo(
    () => (result?.warnings ?? []).map(w => w.trim()).filter(Boolean),
    [result?.warnings],
  );

  const tableCols: Column<ScreenRowObj>[] = useMemo(() => {
    const base: Column<ScreenRowObj>[] = [
      { key: "name", label: t("Instrument"), w: 224, cell: r => <InstCell r={toBoardInst(r)} />, sort: r => r.name || r.symbol },
      { key: "last", label: t("Last"), w: 92, numeric: true, cell: r => r.last == null ? "—" : fmtPrice(r.last, 2), cls: "last", sort: r => r.last },
      { key: "pct", label: t("Chg %"), w: 92, numeric: true, cell: r => pct(r.pct), cls: r => dir(r.pct), sort: r => r.pct },
      { key: "turnover", label: t("Turnover"), w: 96, numeric: true, cell: r => compact(r.turnover), cls: "q", sort: r => r.turnover },
    ];
    if (result?.columns.some(c => c.name === "boards")) {
      base.push({ key: "boards", label: t("Boards"), w: 72, numeric: true, cell: r => r.boards ?? "—", cls: "q", sort: r => r.boards ?? 0 });
    }
    if (result?.columns.some(c => c.name === "financing_net_buy")) {
      base.push({ key: "financing_net_buy", label: t("Net"), w: 100, numeric: true, cell: r => compact(r.financing_net_buy), cls: r => dir(r.financing_net_buy), sort: r => r.financing_net_buy ?? 0 });
    }
    if (result?.columns.some(c => c.name === "funding_8h")) {
      base.push({ key: "funding_8h", label: t("Funding (8h)"), w: 96, numeric: true, cell: r => r.funding_8h == null ? "—" : `${r.funding_8h.toFixed(4)}%`, cls: r => dir(r.funding_8h), sort: r => r.funding_8h ?? 0 });
    }
    if (result?.columns.some(c => c.name === "market_cap")) {
      base.push({ key: "market_cap", label: t("Mkt cap"), w: 96, numeric: true, cell: r => compact(r.market_cap), cls: "q", sort: r => r.market_cap ?? 0 });
    }
    if (result?.columns.some(c => c.name === "fdv")) {
      base.push({ key: "fdv", label: t("FDV"), w: 96, numeric: true, cell: r => compact(r.fdv), cls: "q", sort: r => r.fdv ?? 0 });
    }
    if (result?.columns.some(c => c.name === "delta")) {
      base.push({ key: "delta", label: t("Delta"), w: 96, numeric: true, cell: r => compact(r.delta), cls: r => dir(r.delta), sort: r => r.delta ?? 0 });
    }
    const existingKeys = new Set(base.map(c => c.key));
    for (const col of result?.columns ?? []) {
      if (existingKeys.has(col.name)) continue;
      const spec = COND_FIELDS_BY_KEY.get(col.name);
      if (!spec || !spec.format) continue;
      existingKeys.add(col.name);
      base.push({
        key: col.name,
        label: spec.label(),
        w: 108,
        numeric: true,
        cell: r => formatMetricCell(r[col.name], spec.format),
        cls: "q",
        sort: r => (typeof r[col.name] === "number" ? (r[col.name] as number) : -Infinity),
      });
    }
    return base;
  }, [result]);

  const groupedRows: Group<ScreenRowObj>[] | undefined = useMemo(
    () => buildScreenerGroups(rows, groupBy),
    [groupBy, rows],
  );

  const emptyKind = resolveScreenerEmptyKind({ running, pendingRun, hasRun, mode, problem });
  const emptyTitle = emptyKind === "scanning"
    ? t("Scanning…")
    : emptyKind === "idle_script"
      ? t("Click Run to execute script")
      : emptyKind === "error"
        ? (problem || t("Couldn't load"))
        : t("No matching instruments");

  return <div className="mkb-pg-main">
    <div className="mkb-pg-bar">
      <span className="mkb-sc-count">
        <b className="mkb-num">{result ? num(result.total, 0) : 0}</b> {t("matches")}
        {mh && <> · {t("history ready for {have} of {total}", { have: num(mh.have, 0), total: num(mh.total, 0) })}</>}
      </span>
      <div className="mkb-end">
        <TxButton size="sm" variant="primary" disabled={!rows.length} onClick={onSaveAsWatchlist}>
          <TxIcon name="star" /><span>{t("Save as watchlist")}</span>
        </TxButton>
        <TxButton size="sm" variant="quiet" disabled={!rows.length} onClick={onExportParquet}>
          <TxIcon name="download" /><span>{t("Export")}</span>
        </TxButton>
      </div>
    </div>
    {warnings.length > 0 && (
      <div className="mkb-sc-warnings" role="status" title={warnings.join("\n")}>
        <span>{warnings[0]}</span>
        {warnings.length > 1 && <span className="mkb-num">+{warnings.length - 1}</span>}
      </div>
    )}
    <div className="mkb-scroll">
      {rows.length === 0 ? (
        <div className="mkb-sc-empty">
          <TxEmpty title={emptyTitle} />
          {emptyKind === "error" && (
            <div className="mkb-sc-retry">
              <TxButton size="sm" variant="quiet" onClick={onRetry}>
                <span>{t("Retry")}</span>
              </TxButton>
            </div>
          )}
        </div>
      ) : (
        <QuoteTable
          columns={tableCols}
          rows={groupedRows ? undefined : rows}
          groups={groupedRows}
          rowKey={r => r.instrumentId || r.symbol}
          width={tableCols.reduce((a, c) => a + c.w, 0)}
          selected={openRow ? (openRow.instrumentId || openRow.symbol) : null}
          onPick={onPickRow}
          sort={sort}
          onSort={onSortKey}
        />
      )}
    </div>
  </div>;
}
