import { t } from "../i18n";
/* The watchlist panel (TradingView): the list picker and add symbol on top, sections of rows with Last, Chg and Chg%
   (columns can be turned off), a details card for the row picked below. A click on a row shows it on the chart. */
import { useState } from "react";
import { TxButton, TxEmpty, TxIcon, TxIconButton, TxInput, TxMenu, TxTag, type ModuleContext, type TxMenuItem } from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import { compactZeros } from "../engine/precision";
import { message, openOverlay, switchSymbol, useStore } from "../store";
import { createWatchlist, deleteWatchlist, editWatchlist, isChartWatchlistEligible, removeFromWatchlist, useQuotes, watchlistDisplayName, type QuoteRow } from "./watchlists";
import { formatInstrumentTitle } from "../chart/Legend";

type Column = "last" | "change" | "changePercent";
function getColumns(): { id: Column; label: string }[] {
  return [
    { id: "last", label: t("Last") },
    { id: "change", label: t("Chg") },
    { id: "changePercent", label: t("Chg%") },
  ];
}

export function assetLabel(assetClass: string | undefined): string {
  switch (assetClass) {
    case "crypto": return t.c("asset", "Crypto");
    case "equity": return t.c("asset", "Equity");
    case "tokenized_equity": return t.c("asset", "Tokenized equity");
    case "fund": return t.c("asset", "Fund");
    case "index": return t.c("asset", "Index");
    case "fixed_income": return t.c("asset", "Fixed income");
    case "warrant": return t.c("asset", "Warrant");
    case "fx": return t.c("asset", "FX");
    case "precious_metal": return t.c("asset", "Precious metal");
    case "commodity": return t.c("asset", "Commodity");
    case "rate": return t.c("asset", "Rate");
    case "unknown": return t.c("asset", "Unknown");
    default: return assetClass ? assetClass.replace(/_/g, " ") : "";
  }
}

function productLabel(marketType: string | undefined): string {
  switch (marketType) {
    case "spot": return t("Spot");
    case "swap": return t("Perpetual");
    case "future": return t("Futures");
    case "option": return t("Option");
    case "margin": return t("Margin");
    case "cfd": return t("CFD");
    default: return assetLabel(marketType);
  }
}

/** The kind of instrument as a localized label: listings by their asset class, crypto products by market type (with translated precious_metal fallback). */
export const kindOf = (instrument: Instrument): string => {
  const kind = instrument.identityVersion === 2 || instrument.assetClass === "precious_metal"
    ? assetLabel(instrument.assetClass)
    : productLabel(instrument.marketType);
  return kind ? kind[0].toUpperCase() + kind.slice(1) : "";
};
const direction = (row: QuoteRow | undefined) => { const change = Number(row?.quote?.change ?? 0); return change > 0 ? "up" : change < 0 ? "down" : undefined; };
/** Market's decimal strings without trailing zeros or IEEE-754 float tails (0.06129000 → 0.06129,
    513.8389999999999 → 513.839), preserving tiny prices like -0.0000000000568 in plain decimal form. */
export const trim = (value: string | null | undefined): string | null => {
  if (value === null || value === undefined) return null;
  const text = value.trim();
  if (!text) return null;
  const num = Number(text);
  if (!Number.isFinite(num)) return text.includes(".") ? text.replace(/\.?0+$/, "") : text;
  if (num === 0) return "0";
  const sig = num.toPrecision(12);
  const expMatch = /^([+-]?)(\d+)(?:\.(\d+))?[eE]([+-]?\d+)$/.exec(sig);
  if (!expMatch) return sig.includes(".") ? sig.replace(/\.?0+$/, "") : sig;
  const [, sign, intPart, fracPart = "", expStr] = expMatch;
  const digits = (intPart + fracPart).replace(/0+$/, "") || "0";
  const pointPos = intPart.length + Number(expStr);
  if (pointPos <= 0) return `${sign}0.${"0".repeat(-pointPos)}${digits}`;
  if (pointPos >= digits.length) return `${sign}${digits}${"0".repeat(pointPos - digits.length)}`;
  return `${sign}${digits.slice(0, pointPos)}.${digits.slice(pointPos)}`;
};
/** Market's percent as TradingView shows it: two decimals; empty or non-finite values always show "—". */
export const percent = (value: string | null | undefined): string => {
  if (value === null || value === undefined) return "—";
  const text = value.trim();
  if (!text) return "—";
  const num = Number(text);
  if (!Number.isFinite(num)) return "—";
  return `${num > 0 ? "+" : ""}${num.toFixed(2)}%`;
};
/** A change as Market gives it, signed (Market forms it from the prices' decimals, so it carries the price's precision
    however small: BABYDOGE's -0.0000000000568 is not rounded away). */
export const signed = (value: string | null | undefined) => {
  const exact = trim(value);
  return exact === null ? "—" : Number(exact) === 0 ? "0" : `${Number(exact) > 0 ? "+" : ""}${exact}`;
};
const cellsOf = (row: QuoteRow | undefined): Record<Column, string> => {
  const quote = row?.quote;
  return { last: trim(quote?.last ?? quote?.price) ?? "—", change: signed(quote?.change), changePercent: percent(quote?.changePercent) };
};

export function WatchlistPanel({ ctx, panelId }: { ctx: ModuleContext; panelId: string }) {
  const watchlists = useStore(state => state.watchlists);
  const current = useStore(state => state.charts[state.layouts[panelId]?.active ?? ""]?.chart?.document.instrument);
  const target = ctx.initialState;
  const [chosen, setChosen] = useState<string | null>(() =>
    target && typeof target === "object" && !Array.isArray(target) && typeof target.objectId === "string" &&
    target.objectId.startsWith("watchlist:") ? target.objectId.slice("watchlist:".length) : null);
  const [picked, setPicked] = useState<string | null>(null);
  const [columns, setColumns] = useState<Column[]>(["last", "change", "changePercent"]);
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const [naming, setNaming] = useState<{ mode: "create" | "rename"; name: string } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const lists = Object.values(watchlists).filter(isChartWatchlistEligible).sort((a, b) => a.name.localeCompare(b.name));
  const list = lists.find(item => item.id === chosen) ?? lists[0];
  const members = list ? list.sections.flatMap(section => section.members.map(member => member.instrument)) : [];
  const { quotes, error: quoteError } = useQuotes(ctx, members);
  const fail = (failed: unknown) => setError(message(failed));

  const saveName = () => {
    const name = naming!.name.trim();
    if (!name) return;
    if (naming!.mode === "create") createWatchlist(ctx, name).then(id => { if (id) setChosen(id); setNaming(null); }, fail);
    else editWatchlist(ctx, list!.id, () => ({ name })).then(() => setNaming(null), fail);
  };
  if (naming) return <div className="chart-rail-panel">
    <div className="chart-rail-head">
      <TxInput aria-label={t("List name")} placeholder={t("List name")} autoFocus value={naming.name} onChange={event => setNaming({ ...naming, name: event.target.value })}
        onKeyDown={event => { if (event.key === "Enter") saveName(); if (event.key === "Escape") setNaming(null); }} />
      <TxButton size="sm" variant="primary" disabled={!naming.name.trim()} onClick={saveName}>{naming.mode === "create" ? t("Create") : t("Rename")}</TxButton>
      <TxButton size="sm" onClick={() => setNaming(null)}>{t("Cancel")}</TxButton>
    </div>
    {error && <p className="chart-alert-error" role="alert">{error}</p>}
  </div>;

  if (!list) return <div className="chart-rail-panel">
    <TxEmpty title={t("No watchlist")} />
    <div className="chart-rail-center"><TxButton size="sm" variant="primary" onClick={() => setNaming({ mode: "create", name: t("Watchlist") })}>{t("Create watchlist")}</TxButton></div>
  </div>;

  const allColumns = getColumns();
  const menu: TxMenuItem[] = [
    ...lists.map(item => ({ id: item.id, label: watchlistDisplayName(item.name), checked: item.id === list.id, onSelect: () => setChosen(item.id) })),
    { id: "create", label: t("Create new list…"), icon: "plus", separated: true, onSelect: () => setNaming({ mode: "create", name: "" }) },
    { id: "rename", label: t("Rename…"), icon: "edit", onSelect: () => setNaming({ mode: "rename", name: list.name }) },
    { id: "delete", label: t("Delete list"), icon: "trash", onSelect: () => deleteWatchlist(ctx, list.id).then(() => setChosen(null), fail) },
  ];
  const columnMenu: TxMenuItem[] = allColumns.map(column => ({ id: column.id, label: column.label, checked: columns.includes(column.id),
    onSelect: () => setColumns(value => value.includes(column.id) ? value.filter(item => item !== column.id) : allColumns.map(item => item.id).filter(id => id === column.id || value.includes(id))) }));
  const shown = allColumns.filter(column => columns.includes(column.id));
  const pickedInstrument = members.find(item => item.instrumentId === picked) ?? members.find(item => item.instrumentId === current?.instrumentId);
  return <div className="chart-rail-panel">
    <div className="chart-rail-head">
      <TxMenu label={t("Watchlists")} items={menu} trigger={<TxButton variant="quiet" size="sm" className="chart-rail-title">{watchlistDisplayName(list.name)}<TxIcon name="chevron-down" /></TxButton>} />
      <span className="chart-tb-spacer" />
      <TxIconButton size="sm" icon="plus" label={t("Add symbol")} onClick={() => openOverlay(panelId, { kind: "symbol", mode: "watchlist", query: "", watchlistId: list.id })} />
      <TxMenu label={t("Columns")} align="end" items={columnMenu} trigger={<TxIconButton size="sm" icon="columns" label={t("Columns")} />} />
    </div>
    {(error || quoteError) && <p className="chart-alert-error chart-rail-note" role="alert">{error ?? quoteError}</p>}
    {/* One grid for the header and every row (rows are subgrids). The symbol column is at least as wide as a common
        ticker (10ch: AVAXUSDT and the row's padding), so a rare long one (BABYDOGEUSDT) is cut until the rail is widened
        and the numbers get the width; Chg% (short) is never cut; Last and Chg are as wide as their longest value while
        there is room (tiny prices are compact, 0.0₅38766), and on a narrow rail only the longest are cut. */}
    <div className="chart-rail-list chart-watch-list" role="list" style={{ gridTemplateColumns: ["minmax(10ch, 1fr)", ...shown.map(column => column.id === "changePercent" ? "max-content" : "minmax(0, max-content)")].join(" ") }}>
      <div className="chart-watch-row chart-watch-columns" role="presentation">
        <span>{t("Symbol")}</span>{shown.map(column => <span key={column.id}>{column.label}</span>)}
      </div>
      {members.length === 0 && <div className="chart-watch-empty">
        <TxEmpty title={t("Empty list")} />
        <TxButton size="sm" variant="primary" onClick={() => openOverlay(panelId, { kind: "symbol", mode: "watchlist", query: "", watchlistId: list.id })}>
          <TxIcon name="plus" />{t("Add symbol")}
        </TxButton>
      </div>}
      {list.sections.map(section => <div key={section.id} role="group" aria-label={section.name || list.name}>
        {section.name && <TxButton variant="row" size="sm" className="chart-watch-section" aria-expanded={!collapsed[section.id]} onClick={() => setCollapsed(value => ({ ...value, [section.id]: !value[section.id] }))}>
          <TxIcon name={collapsed[section.id] ? "chevron" : "chevron-down"} />{section.name}
        </TxButton>}
        {!collapsed[section.id] && section.members.map(({ instrument }) => <Row key={instrument.instrumentId} instrument={instrument} row={quotes[instrument.instrumentId]} columns={columns}
          current={instrument.instrumentId === current?.instrumentId}
          onPick={() => { setPicked(instrument.instrumentId); switchSymbol(ctx, panelId, instrument.instrumentId); }}
          onRemove={() => void removeFromWatchlist(ctx, list.id, instrument.instrumentId).catch(fail)} />)}
      </div>)}
    </div>
    {pickedInstrument && <Details instrument={pickedInstrument} row={quotes[pickedInstrument.instrumentId]} />}
  </div>;
}

/** A row: tiny prices in compact notation (0.0₅38766) so they fit the rail; the details card shows them in full. */
function Row({ instrument, row, columns, current, onPick, onRemove }: { instrument: Instrument; row: QuoteRow | undefined; columns: Column[]; current: boolean; onPick(): void; onRemove(): void }) {
  const cells = cellsOf(row);
  return <div className="chart-watch-item" role="listitem" data-current={current || undefined}>
    <TxButton variant="row" size="sm" className="chart-watch-row" onClick={onPick} title={row?.problem?.message}>
      <span className="chart-watch-symbol" title={instrument.displaySymbol}>{instrument.displaySymbol}</span>
      {getColumns().filter(column => columns.includes(column.id)).map(column => <span key={column.id} className="chart-watch-value" data-direction={column.id === "last" ? undefined : direction(row)}>{compactZeros(cells[column.id])}</span>)}
    </TxButton>
    <TxIconButton size="sm" icon="close" label={t("Remove {displaySymbol}", { displaySymbol: instrument.displaySymbol })} onClick={onRemove} />
  </div>;
}

/** TradingView's card under the list: the picked symbol's name, price and change, exchange and type. */
function Details({ instrument, row }: { instrument: Instrument; row: QuoteRow | undefined }) {
  const quote = row?.quote;
  const subTitle = formatInstrumentTitle(instrument) !== instrument.displaySymbol
    ? (instrument.name ?? "").trim()
    : (instrument.base ?? instrument.symbol);
  return <section className="chart-watch-details" aria-label={t("{displaySymbol} details", { displaySymbol: instrument.displaySymbol })}>
    <div className="chart-watch-details-head"><strong>{instrument.displaySymbol}</strong><span className="chart-muted">{subTitle}</span></div>
    <div className="chart-watch-details-price">
      <span className="chart-watch-big">{trim(quote?.last ?? quote?.price) ?? "—"}</span>
      <span className="chart-watch-value" data-direction={direction(row)}>{cellsOf(row).change} ({percent(quote?.changePercent)})</span>
    </div>
    <div className="chart-watch-details-meta">
      <span>{instrument.venueName ?? instrument.venueId}</span>
      <TxTag tone="muted">{kindOf(instrument)}</TxTag>
      {quote?.delayed && <TxTag tone="muted">{t("Delayed")}</TxTag>}
      {row?.problem && <span className="chart-alert-error">{row.problem.message}</span>}
    </div>
  </section>;
}
