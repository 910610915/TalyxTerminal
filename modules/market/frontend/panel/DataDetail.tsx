import { usePanelBack } from "@talyx/sdk";
import { StockIntelligence } from "../Intelligence";
import { t } from "../i18n";
import { useEffect, useMemo, useState } from "react";
import { intlLocale, TxButton, TxField, TxIcon, TxIconButton, TxInspector, TxSection, TxSegmented, TxStatus, TxTable, TxTd, TxTh } from "@talyx/sdk";
import { errorText, formatBytes, groupOf, panelCall, type Series } from "./data";
import { chartable, isStock, SeriesStatus, usePanelContext } from "./MarketPanel";

import "./periods.css";

type TxPeriodState = "ok" | "late" | "miss" | "none" | "pending";

/** One cell a period: on time, late, missing or failed, none, pending. Large cells can be picked. */
function TxPeriods({ items, large, selected, onSelect, titles }: { items: TxPeriodState[]; large?: boolean; selected?: number; onSelect?: (index: number) => void; titles?: string[] }) {
  return <span className="tx-periods" data-large={large || undefined}>{items.map((state, index) =>
    <i key={index} data-state={state === "ok" ? undefined : state} data-selected={selected === index || undefined} title={titles?.[index]} onClick={large ? () => onSelect?.(index) : undefined} />)}</span>;
}

const months = Array.from({ length: 12 }, (_, month) => new Date(2000, month, 1).toLocaleDateString(intlLocale(), { month: "short" }));

interface DetailGap { from: string; to: string; fillable: boolean; reason: "missing" | "none" | "waiting" }
interface DetailAction { date: string; events: { kind: string; ratio: string | null; amount: string | null; currency: string | null }[]; factor: string }
type Row = { time: string } & Record<string, string | number | null | undefined>;
interface Detail {
  source: string | null; rows: number; bytes: number; first: string | null; last: string | null; gaps: DetailGap[]; actions: DetailAction[];
  codes: { code: string; from: string | null; until: string | null; name: string | null }[]; columns?: string[]; latest: Row[];
}

interface Line { label: string; cells: TxPeriodState[]; titles: string[]; keys: string[] }

/** One line a year and one cell a month; over 16 years, one line a decade and one cell a year. Before the first row and after
    the last are empty, a cell holding a gap that can be filled is marked. */
function coverage(series: Series, gaps: DetailGap[]): Line[] {
  if (!series.from || !series.to) return [];
  const first = Number(series.from.slice(0, 4)), last = Number(series.to.slice(0, 4));
  const fillable = gaps.filter(gap => gap.fillable);
  const state = (key: string): [TxPeriodState, string] => {
    if (key < series.from.slice(0, key.length) || key > series.to.slice(0, key.length)) return ["none", t("no data")];
    const hit = fillable.filter(gap => gap.from.slice(0, key.length) <= key && gap.to.slice(0, key.length) >= key);
    return hit.length ? ["miss", t("missing {ranges}", { ranges: hit.map(gap => `${gap.from.slice(0, 10)} – ${gap.to.slice(0, 10)}`).join(", ") })] : ["ok", t("stored")];
  };
  if (last - first > 16) {
    const start = Math.floor(first / 10) * 10;
    return Array.from({ length: Math.floor(last / 10) - start / 10 + 1 }, (_, index) => {
      const decade = start + index * 10;
      const keys = Array.from({ length: 10 }, (_, year) => String(decade + year));
      const states = keys.map(state);
      return { label: t("{decade}s", { decade }), keys, cells: states.map(([cell]) => cell), titles: states.map(([, text], year) => `${keys[year]}: ${text}`) };
    }).reverse();
  }
  return Array.from({ length: last - first + 1 }, (_, index) => {
    const year = first + index;
    const keys = months.map((_, month) => `${year}-${String(month + 1).padStart(2, "0")}`);
    const states = keys.map(state);
    return { label: String(year), keys, cells: states.map(([cell]) => cell), titles: states.map(([, text], month) => `${months[month]} ${year}: ${text}`) };
  }).reverse();
}

/** Gaps; each opens in Chart at its first day. */
function Periods({ gaps, chart }: { gaps: DetailGap[]; chart?: (date: string) => void }) {
  return <TxTable density="compact">
    <thead><tr><TxTh>{t("From")}</TxTh><TxTh>{t("To")}</TxTh><TxTh>{t("Reason")}</TxTh>{chart && <TxTh />}</tr></thead>
    <tbody>{gaps.map(gap => <tr key={gap.from}>
      <TxTd className="tx-num">{gap.from.slice(0, 16)}</TxTd><TxTd className="tx-num">{gap.to.slice(0, 16)}</TxTd>
      <TxTd className="tx-cell-wrap tx-secondary">{gap.reason === "waiting" ? t("Fills in later") : gap.fillable ? t("Not fetched yet") : t("The source has no data here")}</TxTd>
      {chart && <TxTd className="market-open-cell"><TxIconButton variant="tool" size="sm" icon="chart" label={t("Open in Chart at {from}", { from: gap.from.slice(0, 10) })} onClick={() => chart(gap.from)} /></TxTd>}
    </tr>)}</tbody>
  </TxTable>;
}

type Adjust = "raw" | "split" | "split_dividend";
const price = (value: number) => value.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 6 });
const formatValue = (name: string, value: unknown): string => {
  if (value === undefined || value === null || value === "") return "—";
  const num = Number(value);
  if (!Number.isFinite(num)) return String(value);
  if (name === "volume" || name === "value" || name === "valueQuote") return num.toLocaleString("en-US", { maximumFractionDigits: 6 });
  if (name === "rate") return num.toLocaleString("en-US", { minimumFractionDigits: 4, maximumFractionDigits: 8 });
  if (name === "intervalHours") return num.toLocaleString("en-US", { maximumFractionDigits: 2 });
  return price(num);
};
const columnHeader = (name: string): string => {
  switch (name) {
    case "open": return t.c("price", "Open");
    case "high": return t.c("price", "High");
    case "low": return t.c("price", "Low");
    case "close": return t.c("price", "Close");
    case "volume": return t("Volume");
    case "rate": return t("Rate");
    case "intervalHours": return t("Interval (h)");
    case "value": return t("Value");
    case "valueQuote": return t("Quote value");
    case "ratio": return t("Ratio");
    default: return name;
  }
};

const eventText = (action: DetailAction) => action.events.map(event => event.kind === "split" || event.kind === "stock_dividend"
  ? t("Split {ratio}:1", { ratio: String(event.ratio) }) : event.kind === "cash_dividend" ? t("Dividend {amount}", { amount: `${event.amount}${event.currency ? ` ${event.currency}` : ""}` }) : event.kind).join(", ") || t("Adjustment");


export function DataDetail({ series, onClose, onStep, onFill, onChart }: { series: Series; onClose: () => void; onStep: (delta: number) => void;
  onFill: () => void; onChart: (date?: string) => void }) {
  const ctx = usePanelContext();
  usePanelBack(ctx, () => { onClose(); return true; }, "detail");
  const [picked, setPicked] = useState<string | null>(null);
  const [adjust, setAdjust] = useState<Adjust>("raw");
  const [detail, setDetail] = useState<Detail | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const end = picked === null ? null : picked.length === 4 ? `${Number(picked) + 1}-01-01` : nextMonth(picked);
  useEffect(() => {
    let live = true;
    setProblem(null);
    panelCall<Detail>(ctx, "detail", { instrumentId: series.instrumentId, capability: series.capability, timeframe: series.timeframe,
      priceBasis: series.priceBasis, importId: series.importId,
      adjustment: adjust === "raw" ? null : adjust, limit: 40, ...(end ? { beforeDate: end } : {}) })
      .then(value => { if (live) setDetail(value); }).catch(error => { if (live) setProblem(errorText(error)); });
    return () => { live = false; };
  }, [ctx, series.id, series.instrumentId, series.capability, series.timeframe, series.priceBasis, series.importId, adjust, end]);
  const gaps = detail?.gaps ?? [];
  const lines = useMemo(() => coverage(series, gaps), [series, gaps]);
  const fillable = gaps.filter(gap => gap.fillable);
  const market = groupOf(series.market, null).label;
  const imported = series.group === "imported";
  const stock = isStock(series) && !imported;
  const sourceLabel = imported ? series.source : series.source === market ? series.source : `${series.source} · ${market}`;
  const rowColumns = detail?.columns?.length ? detail.columns : series.capability === "ohlcv" ? ["open", "high", "low", "close", "volume"] : [];

  return <TxInspector header={<>
    <span className="market-detail-title"><span className="tx-cell-name">{series.code}</span><span className="tx-secondary market-clip">{series.kind}</span></span>
    <span className="tx-spacer" />
    {chartable(series) && <TxButton variant="tool" size="sm" onClick={() => onChart()}><TxIcon name="chart" />{t("Open in Chart")}</TxButton>}
    <TxIconButton size="sm" icon="arrow-up" label={t("Previous series")} onClick={() => onStep(-1)} />
    <TxIconButton size="sm" icon="arrow-down" label={t("Next series")} onClick={() => onStep(1)} />
    <TxIconButton size="sm" icon="arrow-left" label={t("Back")} onClick={onClose} />
  </>}>
    <TxSection>
      {series.name && <TxField label={t("Name")}><span>{series.name}</span></TxField>}
      <TxField label={imported ? t("Imported from") : t("Source")}><span className={imported ? "tx-num" : undefined}>{sourceLabel}</span></TxField>
      <TxField label={t("Range")}><span className="tx-num">{series.from} → {series.to}</span></TxField>
      <TxField label={t("Rows")}><span className="tx-num">{series.rows.toLocaleString("en-US")} · {formatBytes(series.bytes)}</span></TxField>
      {stock && <TxField label={t("Stored")}><span>{detail?.actions.length ? t("Unadjusted, {actionsCount} corporate actions", { actionsCount: detail.actions.length }) : t("Unadjusted, no corporate actions")}</span></TxField>}
      {series.status !== "current" && <TxField label={t("Status")}><span className="market-fact-status"><SeriesStatus series={series} />{series.statusText && <span className="tx-secondary">{series.statusText}</span>}</span></TxField>}
      {problem && <TxStatus tone="failed" label={problem} />}
    </TxSection>
    {stock && series.group==="cn" && /^\d{6}\.(SZ|SH|BJ)$/.test(series.code) && <StockIntelligence key={series.instrumentId} ctx={ctx} symbol={series.code}/>}
    <TxSection title={t("Coverage")} actions={picked && <TxButton size="sm" variant="quiet" onClick={() => setPicked(null)}>{t("Latest rows")}</TxButton>}>
      <div className="market-coverage">{lines.map(line => <div key={line.label} className="market-coverage-year">
        <span className="tx-num tx-muted market-coverage-label">{line.label}</span>
        <TxPeriods large items={line.cells} titles={line.titles} selected={picked !== null && line.keys.includes(picked) ? line.keys.indexOf(picked) : undefined}
          onSelect={index => { if (line.cells[index] !== "none") setPicked(line.keys[index]!); }} />
      </div>)}</div>
    </TxSection>
    <TxSection title={t("Gaps · {fillableCount}", { fillableCount: fillable.length })} actions={fillable.length > 0 && !imported && <TxButton size="sm" onClick={onFill}><TxIcon name="refresh" />{(fillable.length === 1 ? t("Fill gap") : t("Fill {fillableCount} gaps", { fillableCount: fillable.length }))}</TxButton>}>
      {gaps.length > 0 ? <Periods gaps={gaps} chart={chartable(series) ? onChart : undefined} /> : <span className="tx-secondary">{t("None")}</span>}
    </TxSection>
    {detail && detail.codes.length > 1 && <TxSection title={t("Codes over time")}>
      <TxTable density="compact">
        <thead><tr><TxTh>{t("From")}</TxTh><TxTh>{t("To")}</TxTh><TxTh>{t("Code")}</TxTh><TxTh>{t("Name")}</TxTh></tr></thead>
        <tbody>{detail.codes.map(item => <tr key={`${item.code}:${item.from}`}>
          <TxTd className="tx-num">{item.from ?? ""}</TxTd><TxTd className="tx-num">{item.until ?? t("now")}</TxTd><TxTd className="tx-cell-name">{item.code}</TxTd><TxTd className="tx-cell-wrap">{item.name ?? ""}</TxTd>
        </tr>)}</tbody>
      </TxTable>
    </TxSection>}
    {stock && <TxSection title={t("Corporate actions · {actionsCount}", { actionsCount: detail?.actions.length ?? 0 })}>
      {detail?.actions.length ? <TxTable density="compact">
        <thead><tr><TxTh>{t("Ex-date")}</TxTh><TxTh>{t("Event")}</TxTh><TxTh numeric>{t("Factor")}</TxTh></tr></thead>
        <tbody>{[...detail.actions].reverse().map(action => <tr key={action.date}><TxTd className="tx-num">{action.date}</TxTd><TxTd>{eventText(action)}</TxTd><TxTd numeric>{action.factor}</TxTd></tr>)}</tbody>
      </TxTable> : <span className="tx-secondary">{t("None stored")}</span>}
    </TxSection>}
    <TxSection title={picked ? t("Rows to {picked}", { picked }) : t("Latest rows")} actions={stock && <TxSegmented size="sm" value={adjust} onChange={setAdjust} label={t("Adjustment")} options={[
      { value: "raw", label: t("Raw") }, { value: "split", label: t("Splits") }, { value: "split_dividend", label: t("Splits + dividends") },
    ]} />}>
      <TxTable density="compact">
        <thead><tr><TxTh>{t("Time")}</TxTh>{rowColumns.map(name => <TxTh key={name} numeric>{columnHeader(name)}</TxTh>)}</tr></thead>
        <tbody>{[...(detail?.latest ?? [])].reverse().map(row => <tr key={row.time}>
          <TxTd className="tx-num tx-secondary">{row.time.replace("T", " ").replace("Z", "").slice(0, 16)}</TxTd>
          {rowColumns.map(name => <TxTd key={name} numeric>{formatValue(name, row[name])}</TxTd>)}
        </tr>)}</tbody>
      </TxTable>
    </TxSection>
  </TxInspector>;
}

function nextMonth(key: string): string {
  const [year, month] = key.split("-").map(Number) as [number, number];
  return month === 12 ? `${year + 1}-01-01` : `${year}-${String(month + 1).padStart(2, "0")}-01`;
}
