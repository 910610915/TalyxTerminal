import type { Draft } from "./shared/draft";
import { t } from "./i18n";
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { ContractError, TxTextarea, TxButton, TxEmpty, TxDialog, TxIcon, TxIconButton, TxInput, TxMenu, TxPopover, TxSearch, TxSegmented, TxSelect, TxSkeleton, TxTabs, type ModuleContext } from "@talyx/sdk";
import "./shared/dataControls.css";
import { createClient as marketClient, type ContractTypes as MarketTypes } from "../../market/public/ts/types";
import { RESEARCH_KINDS, TIMEFRAMES, universeText, monthsBack, plain, rangeLabel, lastFullDay, untilDay, useEvent,
  symbolEntryDisplay, symbolEntryId, symbolEntryInstrument, symbolEntryVenue,
  type Api, type DataDefaults, type DataSettings, type IndexMaterial,
  type CoverageItem, type IndexSelection, type Instrument, type Kind, type ResearchList, type ResearchListSummary, type Timeframe } from "./objects";
import { dayRead } from "./shared/DayInput";
import { useProjection } from "./shared/projection";

type ResearchInstrument = Pick<Instrument, "venueId" | "marketType" | "assetClass" | "identityVersion">
  & Partial<Pick<Instrument, "symbol" | "displaySymbol" | "contractOrientation" | "quote" | "settle" | "contractSize" | "expiry">>;

const DUKASCOPY_FX_PAIRS = new Set([
  "XAUUSD", "XAGUSD", "EURUSD", "USDJPY", "GBPUSD", "AUDUSD",
  "USDCAD", "USDCHF", "NZDUSD", "EURGBP", "EURJPY", "GBPJPY", "USDCNH",
]);
const TW_VENUES = new Set(["XTAI", "ROCO", "TWSE", "TPEX", "TW"]);

function isLinearCryptoSwap(item: ResearchInstrument): boolean {
  return (item.assetClass === "crypto" || item.assetClass === "tokenized_equity")
    && item.contractOrientation === "linear"
    && !!item.settle
    && item.settle === item.quote
    && Number(item.contractSize) > 0
    && item.expiry == null;
}

/** Capability-driven instrument filter: Strategy admits tradable execution instruments; Signal/Allocation/Notebook admit broader research series. */
export function isQuantSelectableInstrument(item: ResearchInstrument, kind: Kind = "strategy"): boolean {
  const asset: string = item.assetClass;
  if (item.marketType === "option" || asset === "option") return false;
  const venueUp = item.venueId.toUpperCase();
  const symUp = String(item.symbol ?? item.displaySymbol ?? "").toUpperCase();
  const isMt5 = venueUp.startsWith("MT5:") || venueUp === "MT5" || item.marketType === "cfd";
  if (kind !== "strategy") {
    if (item.marketType === "swap") return isLinearCryptoSwap(item);
    return true;
  }
  if (isMt5) return true;
  if (item.marketType === "future" || symUp.endsWith("=F") || symUp.endsWith("=X")) return false;
  if (asset === "index" || asset === "rate" || asset === "rates" || symUp.startsWith("^")) return false;
  if (TW_VENUES.has(venueUp) || symUp.endsWith(".TW") || symUp.endsWith(".TWO")) return false;
  if (item.marketType === "swap") return isLinearCryptoSwap(item);
  if (asset === "crypto" || asset === "tokenized_equity") return item.marketType === "spot";
  if (asset === "fx" || asset === "precious_metal" || asset === "commodity") {
    const pair = symUp.replace(/[^A-Z]/g, "");
    return DUKASCOPY_FX_PAIRS.has(pair);
  }
  return asset === "equity" || asset === "stock" || asset === "etf" || asset === "fund";
}

type Universe = "symbols" | "list" | "index" | "code";
const RANGES = [["6M", 6], ["1Y", 12], ["2Y", 24], ["5Y", 60], ["10Y", 120]] as const;
/** Members shown before "Show all": a long list stays one short block in the popover. */
const SHOWN = 24;
const fee = (rate: number) => `${plain(rate * 100, 4)}%`;
const message = (reason: unknown) => reason instanceof Error ? reason.message : String(reason);

/** Coverage is per instrument; Market aggregates the source's base periods. */
export type CapabilityRow = CoverageItem;
const duration = (period: string): number => {
  const parsed = /^(\d+)([mhd])$/.exec(period);
  return parsed === null ? 0 : Number(parsed[1]) * ({m: 60_000, h: 3_600_000, d: 86_400_000}[parsed[2] as "m" | "h" | "d"]);
};
export function verifiedTimeframes(rows: CapabilityRow[]): Timeframe[] {
  const bases = rows.filter(row => row.capability === "ohlcv").flatMap(row => row.available.periods);
  return TIMEFRAMES.filter(period => bases.some(base => base === period ||
    duration(base) > 0 && period.endsWith("d") === base.endsWith("d") && duration(period) % duration(base) === 0));
}
const SERIES_NAMES: Record<string, string> = {funding_rate: t("Funding rate"), open_interest: t("Open interest")};
/** The series beyond prices Market has for this instrument, in words. */
export function extraSeriesOf(rows: CapabilityRow[]): string[] {
  return [...new Set(rows.filter(row => row.capability !== "ohlcv" && SERIES_NAMES[row.capability] &&
    (row.source !== null || row.local !== null)).map(row => SERIES_NAMES[row.capability]))];
}
/** Coverage belongs to one instrument, including where its stored history came from. */
export function useCapabilities(ctx: ModuleContext, instrument: Instrument | undefined) {
  const market = useMemo(() => marketClient(ctx), [ctx]);
  const [value, setValue] = useState<{key: string; rows: CapabilityRow[]; error: string | null} | null>(null);
  const key = instrument?.instrumentId ?? "";
  useEffect(() => {
    let live = true;
    if (instrument === undefined) return;
    void market.read_coverage({symbols:[instrument.instrumentId],limit:500}).then(found => {
      const capability = found.columns.findIndex(c => c.name === "capability");
      const available = found.columns.findIndex(c => c.name === "available");
      const source = found.columns.findIndex(c => c.name === "source");
      const local = found.columns.findIndex(c => c.name === "local");
      const rows: CapabilityRow[] = found.rows.filter(row => row[available]).map(row => ({
        capability: String(row[capability]), available: row[available] as CapabilityRow["available"],
        source: row[source], local: row[local]
      }));
      if (live) setValue({key, rows, error:null});
    }, reason => {if (live) setValue({key, rows: [], error: message(reason)});});
    return () => {live = false;};
  }, [market, key]);
  return value !== null && value.key === key ? value : {rows: null, error: null};
}

/** Settings that make sense for a new symbol: hourly bars for crypto, daily otherwise, two years. */
export function withSymbol(data: DataSettings, instrument: Instrument): DataSettings {
  const rest = Object.fromEntries(
    Object.entries(data).filter(([key]) => !["list", "listId", "index", "universe", "candidates"].includes(key)),
  ) as DataSettings;
  const symbols = [...(data.symbols ?? []).filter(item => symbolEntryId(item) !== instrument.instrumentId), {instrument}];
  return {...rest, symbols, timeframe: data.timeframe ?? (instrument.assetClass === "crypto" ? "1h" : "1d"),
    since: data.since ?? monthsBack(24), until: data.until ?? "latest"};
}
/** Where research on an index starts unless set: long enough for multi-year factor/model training windows. */
const RESEARCH_SINCE = "2016-01-01";
/** What a new signal/research object starts with: S&P 500 members, daily, from Jan 2016 to latest; null when Market has no such index. */
export function defaultResearchData(items: IndexMaterial[]): DataSettings | null {
  const found = items.find(item => item.index.symbol === "^GSPC");
  return found === undefined ? null : {index: selectionOf(found), timeframe: "1d", since: RESEARCH_SINCE, until: "latest"};
}
/** The same settings choosing the symbols another way; whatever chose them before is dropped. */
function choose(data: DataSettings, universe: Universe, list?: string, index?: IndexSelection): DataSettings {
  const rest = Object.fromEntries(Object.entries(data).filter(([key]) => !["symbols", "list", "listId", "index", "universe", "candidates"].includes(key))) as DataSettings;
  const base = {...rest, timeframe: data.timeframe ?? "1d", since: data.since ?? (universe === "index" ? RESEARCH_SINCE : monthsBack(24)), until: data.until ?? "latest"};
  return universe === "symbols" ? {...base, symbols: []} : universe === "list" ? {...base, list} : universe === "index" ? {...base, index} : {...base, universe: "code"};
}
/** Market's history boundary when a range starts too early: its reason names the earliest bar; the settings and the failed run show the same one. */
export interface HistoryBoundary {earliestAt: number; earliestDate?: string; reason: string}
export function historyBoundary(code: string, details: unknown): HistoryBoundary | null {
  if (code !== "history_unavailable") return null;
  const value = details as HistoryBoundary;
  return {earliestAt: value.earliestAt, earliestDate: value.earliestDate, reason: value.reason};
}
/** The first whole UTC day the history covers, the earliest a range can start on. */
const firstFullDay = (at: number) => new Date(Math.ceil(at / 86_400_000) * 86_400_000).toISOString().slice(0, 10);
export function HistoryStart({boundary, onStart}: {boundary: HistoryBoundary; onStart?(since: string): void}) {
  return <div className="qx-history-start">
    <span>{boundary.reason}</span>
    {onStart && <TxButton size="sm" onClick={() => onStart((boundary.earliestDate ?? firstFullDay(boundary.earliestAt)))}>{t("Start on {earliestDate}", { earliestDate: (boundary.earliestDate ?? firstFullDay(boundary.earliestAt)) })}</TxButton>}
  </div>;
}
const universeOf = (data: DataSettings): Universe => (data.list || data.listId) ? "list" : data.index ? "index" : data.universe === "code" ? "code" : "symbols";
const selectionOf = (item: IndexMaterial): IndexSelection => ({instrument: item.index});
const sameIndex = (item: IndexMaterial, selection: IndexSelection | undefined) =>
  selection !== undefined && item.index.instrumentId === selection.instrument.instrumentId;

/** Market's indices with a historical membership source. */
export function useIndexMaterials(ctx: ModuleContext) {
  const market = useMemo(() => marketClient(ctx), [ctx]);
  const [items, setItems] = useState<IndexMaterial[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = async () => {
    const items: IndexMaterial[] = [];
    let cursor: string | null = null;
    do {
      const found = await market.read_coverage({data:"members",limit:100,cursor});
      const records = found.rows.map(row => Object.fromEntries(found.columns.map((c,i) => [c.name,row[i]])));
      if (records.length) {
        const ids = records.map(row => String(row.instrumentId)) as [string, ...string[]];
        let next: string | null = null, i = 0;
        do {
          const page = await market["instruments.get"]({symbols:ids,limit:100,cursor:next});
          for (const match of page.items) {
            const record = records[i++];
            if (match.instrument) items.push({index:match.instrument,source:record.source as {name:string},
              start:record.start as string|null,end:record.end as string|null});
          }
          next = page.nextCursor;
        } while (next);
      }
      cursor = found.nextCursor;
    } while (cursor);
    setItems(items); setError(null);
  };
  useEffect(() => {void load().catch(reason => setError(message(reason)));}, [market]);
  return {items, error};
}

/** Research lists every workspace shares, kept current with the backend's change event. */
export function useResearchLists(ctx: ModuleContext, api: Api) {
  const [items, setItems] = useState<ResearchListSummary[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = () => api.lists().then(value => {setItems(value.items); setError(null);}, reason => setError(message(reason)));
  useEffect(() => {void load();}, [api]);
  useEvent(ctx, "quant.research_lists_changed", () => void load());
  return {items, error};
}

/** Each save starts once the one before has answered, so an older one cannot land after a newer one. */
export function savesInTurn<T>(onSave: (next: T) => Promise<unknown>, onError: (reason: unknown) => void): (next: T) => void {
  let last: Promise<unknown> = Promise.resolve();
  return next => {last = last.then(() => onSave(next)).catch(onError);};
}

async function commonIntervals(ctx: ModuleContext, ids: string[]): Promise<Timeframe[]> {
  const market = marketClient(ctx);
  // Presets may spell a symbol as US:SPY. Market groups its answer by canonical id.
  const groups = new Map<string, CapabilityRow[]>();
  for (let i = 0; i < ids.length; i += 50) {
    const symbols = ids.slice(i, i+50) as [string, ...string[]];
    let cursor: string | null = null;
    do {
      const page = await market.read_coverage({symbols, data:"bars", cursor, limit:500});
      const identity = page.columns.findIndex(c => c.name === "instrumentId");
      const available = page.columns.findIndex(c => c.name === "available");
      for (const row of page.rows) if (row[available]) {
        const id = String(row[identity]);
        const rows = groups.get(id) ?? [];
        rows.push({capability:"ohlcv", available:row[available] as CoverageItem["available"], source:null, local:null});
        groups.set(id, rows);
      }
      cursor = page.nextCursor;
    } while (cursor);
  }
  if (groups.size !== ids.length) return [];
  const periods = Array.from(groups.values(), verifiedTimeframes);
  return TIMEFRAMES.filter(tf => periods.every(values => values.includes(tf)));
}

async function resolveNames(ctx:ModuleContext, names:string[]) {
  const market = marketClient(ctx);
  const resolved = new Map<string,Instrument>();
  for (let start = 0; start < names.length; start += 500) {
    const symbols = names.slice(start,start+500) as [string, ...string[]];
    let cursor: string|null = null;
    let index = 0;
    do {
      const page = await market["instruments.get"]({symbols, limit:100, cursor});
      for (const match of page.items) {
        if (match.instrument) resolved.set(symbols[index],match.instrument);
        index++;
      }
      cursor = page.nextCursor;
    } while (cursor);
  }
  return resolved;
}

export type DataPanel = "symbols" | "interval" | "date" | "adjustment";

type EditorProps = {
  objectId: string; draft: Draft; ctx: ModuleContext; api: Api; kind: Kind; data: DataSettings;
};

interface ChipProps extends EditorProps {
  defaults: DataDefaults | null; defaultsError: string | null; boundary: HistoryBoundary | null;
  open: DataPanel | false; onOpenChange(open: DataPanel | false): void;
  onSave(data: DataSettings): Promise<void>; alsoBuilt?: string | null;
}

export function dateCaption(data: DataSettings) {
  return data.since && data.until ? data.since + " – " + (data.until === "latest" ? t("latest") : data.until) : t("Range");
}

function DateFields({data, boundary, busy, onApply, onCancel}: {
  data: DataSettings; boundary: HistoryBoundary | null; busy: boolean; onApply(next: DataSettings): void; onCancel(): void;
}) {
  const [start, setStart] = useState(data.since ?? "");
  const [end, setEnd] = useState(data.until ?? "latest");
  const since = dayRead(start);
  const until = end === "latest" ? "latest" : dayRead(end);
  const invalid = !since || !until || since > (until === "latest" ? lastFullDay() : until);
  const range = since && until === "latest" ? rangeLabel(since, until) : "";
  return <div className="qd-dates">
    <TxSegmented label={t("Range")} value={range} options={RANGES.map(([label]) => ({value: label, label}))}
      onChange={label => {setStart(monthsBack(RANGES.find(item => item[0] === label)![1])); setEnd("latest");}} />
    <label>{t("From")}<TxInput value={start} aria-label={t("From")} placeholder="YYYY-MM-DD" aria-invalid={!since || undefined}
      onChange={event => setStart(event.target.value)}/></label>
    <label>{t("To")}<TxSelect aria-label={t("To")} value={end === "latest" ? "latest" : "date"}
      onChange={event => setEnd(event.target.value === "latest" ? "latest" : lastFullDay())}>
      <option value="latest">{t("Latest close")}</option>
      <option value="date">{t("A date")}</option>
    </TxSelect></label>
    {end !== "latest" && <TxInput value={end} aria-label={t("End date")} placeholder="YYYY-MM-DD" aria-invalid={!until || undefined}
      onChange={event => setEnd(event.target.value)} />}
    {boundary && <HistoryStart boundary={boundary} onStart={setStart}/>}
    {invalid && start && <span role="alert" className="qx-error">{t("Choose valid dates in chronological order.")}</span>}
    <div className="qx-data-foot"><span className="tx-spacer" />
      <TxButton size="sm" disabled={busy} onClick={onCancel}>{t("Cancel")}</TxButton>
      <TxButton size="sm" variant="primary" loading={busy} disabled={invalid} onClick={() => {
        if (since && until && !invalid) onApply({...data, since, until});
      }}>{t("Apply")}</TxButton>
    </div>
  </div>;
}

export const intervalName = (value: Timeframe | string) => value === "1d" ? t("Daily") : value;
const adjustments = [
  {value: "split_dividend", label: t("Adjusted for splits and dividends"), caption: t("Adjusted")},
  {value: "split", label: t("Splits"), caption: t("Splits")},
  {value: "raw", label: t("Raw"), caption: t("Raw")},
] as const;

export function DataSettingsChip(props: ChipProps) {
  const {objectId, draft, ctx, api, kind, data, defaults, defaultsError, boundary, open, onOpenChange, onSave, alsoBuilt} = props;
  const {items: lists, error: listsError} = useResearchLists(ctx, api);
  const indexes = useIndexMaterials(ctx);
  const symbols = data.symbols ?? [];
  const first = kind === "allocation" || open !== "interval" || symbols.length !== 1 ? undefined : symbolEntryInstrument(symbols[0]);
  const {rows: capabilities, error: capabilityError} = useCapabilities(ctx, first);
  const ids = symbols.map(symbolEntryId);
  const lookup = open === "interval" && !first && ids.length > 0;
  const shared = useProjection(lookup ? JSON.stringify(ids) : "", () => commonIntervals(ctx, ids));
  const verified = lookup ? shared.value : capabilities && verifiedTimeframes(capabilities);
  const [multi, setMulti] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);
  const change = (next: DataPanel | false, add = false) => {
    if (busyRef.current) return;
    setError(null);
    setMulti(add);
    onOpenChange(next);
  };
  const commit = async (next: DataSettings, code?: string): Promise<boolean> => {
    if (busyRef.current) return false;
    busyRef.current = true;
    setBusy(true);
    setError(null);
    try {
      if (code === undefined) await onSave(next);
      else await draft.transform(base => api.settings(base, {data:next, universeCode:code}));
      busyRef.current = false;
      setBusy(false);
      setError(null);
      setMulti(false);
      onOpenChange(false);
      return true;
    } catch (reason) {
      setError(message(reason));
      return false;
    } finally {
      busyRef.current = false;
      setBusy(false);
    }
  };
  const venueSummary = (() => {
    if (!defaults) return boundary !== null ? "—" : defaultsError;
    if (defaults.instruments.length > 0) {
      const marketTypeLabel = (mt: string) =>
        mt === "swap" ? t("perpetual") : mt === "spot" ? t("spot") : mt === "cfd" ? t("CFD") : mt === "future" ? t("futures") : mt;
      const venues = [...new Set(defaults.instruments.map(item => `${item.venueLabel} ${marketTypeLabel(item.marketType)}`))].join(", ");
      const feePart = defaults.instruments.some(item => item.marketType === "cfd")
        ? t("Commission per lot, configured in Run settings")
        : defaults.account.fee === null
          ? (defaults.instruments.some(item => item.assetClass !== "equity" && item.assetClass !== "fund") ? t("Fees per symbol, from Market") : t("Stock commission and taxes follow instrument rules"))
          : t("Fees {maker} maker / {taker} taker", { maker: fee(defaults.account.fee.maker), taker: fee(defaults.account.fee.taker) });
      return `${venues} · ${feePart}`;
    }
    if (defaults.market) {
      return `${defaults.market} · ${defaults.account.currency}${defaults.timezone ? ` · ${defaults.timezone}` : ""}`;
    }
    return "—";
  })();

  const label = symbols.length > 2
    ? t("{symbol} and {count} more", {symbol: symbolEntryDisplay(symbols[0]), count: symbols.length - 1})
    : universeText(data, lists, indexes.items) ?? t("Choose symbols…");
  const adjustment = data.adjustment ?? "split_dividend";
  const select = (panel: DataPanel) => (opened: boolean) => change(opened ? panel : false);
  const fault = error && <p role="alert" className="qx-error">{error}</p>;
  const interval = data.timeframe ? intervalName(data.timeframe) : t("Interval");
  const days = dateCaption(data);
  const intervalOptions: readonly Timeframe[] = data.index || data.candidates?.index ? ["1d"]
    : symbols.length ? verified ?? [] : TIMEFRAMES;
  return <div className="qd-controls">
    {kind !== "allocation" && <>
      <TxButton size="sm" variant="quiet" className="qd-symbol-btn" title={label} onClick={() => change("symbols")}>
        <span className="qd-cut">{label}</span><TxIcon name="chevron" className="qd-chevron"/>
      </TxButton>
      {universeOf(data) === "symbols" && symbols.length > 0 &&
        <TxIconButton size="sm" label={t("Add symbols")} icon="plus" onClick={() => change("symbols", true)}/>}
      {open === "symbols" && <UniverseEditor {...{objectId, draft, ctx, api, kind, data, lists, indexes, busy}}
        error={error ?? listsError} multiple={multi} onClose={() => change(false)} onApply={commit}/>}
      <TxPopover open={open === "interval"} onOpenChange={select("interval")} className="qd-options" label={t("Interval")}
        trigger={<TxButton size="sm" variant="quiet" title={t("Interval")}><span>{interval}</span><TxIcon name="chevron" className="qd-chevron"/></TxButton>}>
        {intervalOptions.map(tf => <TxButton key={tf} size="sm" variant="row" disabled={busy} aria-pressed={tf === data.timeframe}
          onClick={() => { if (tf === data.timeframe) change(false); else void commit({...data, timeframe:tf}); }}>{intervalName(tf)}</TxButton>)}
        {(capabilityError || shared.error) && <span className="qx-error" role="alert">{capabilityError || shared.error}</span>}
        {!intervalOptions.length && !capabilityError && !shared.error &&
          <span className="qx-muted">{verified ? t("No available intervals") : t("Loading…")}</span>}
        {kind === "strategy" && <div className="qd-context">
          {venueSummary && <div>{venueSummary}</div>}
          {alsoBuilt && <div>{t("Also built")} · {alsoBuilt}</div>}
          {capabilities && <div>{extraSeriesOf(capabilities).join(", ")}</div>}
        </div>}
        {fault}
      </TxPopover>
    </>}
    <TxPopover open={open === "date"} onOpenChange={select("date")} className="qd-date-pop" label={t("Range")}
      trigger={<TxButton size="sm" variant="quiet" title={days} aria-label={days}>
        <span className="qd-long">{days}</span><span className="qd-short">{t("Range")}</span><TxIcon name="chevron" className="qd-chevron"/>
      </TxButton>}>
      <DateFields data={data} boundary={boundary} busy={busy} onApply={commit} onCancel={() => change(false)} />
      {fault}
    </TxPopover>
    {kind !== "allocation" && RESEARCH_KINDS.includes(kind) && <TxPopover open={open === "adjustment"} onOpenChange={select("adjustment")}
      label={t("Prices")} className="qd-options"
      trigger={<TxButton size="sm" variant="quiet" title={t("Prices")}>
        <span className="qd-long">{adjustments.find(item => item.value === adjustment)?.caption}</span>
        <span className="qd-short">{t("Prices")}</span><TxIcon name="chevron" className="qd-chevron"/>
      </TxButton>}>
      {adjustments.map(item => <TxButton key={item.value} variant="row" size="sm" disabled={busy} aria-pressed={item.value === adjustment}
        onClick={() => {if (item.value === adjustment) change(false); else void commit({...data, adjustment:item.value});}}>{item.label}</TxButton>)}
      {fault}
    </TxPopover>}
  </div>;
}


type UniverseProps = EditorProps & {
  lists: ResearchListSummary[] | null;
  indexes: ReturnType<typeof useIndexMaterials>;
  busy: boolean;
  error: string | null;
  multiple: boolean;
  onClose(): void;
  onApply(data: DataSettings, code?: string): Promise<boolean> | void;
};

export function UniverseEditor({objectId, draft, ctx, api, kind, data, lists, indexes, busy, error, multiple, onClose, onApply}: UniverseProps) {
  const [source, setSource] = useState(() => universeOf(data));
  const [batch, setBatch] = useState(multiple || (data.symbols?.length ?? 0) > 1 || universeOf(data) !== "symbols");
  const [selection, setSelection] = useState<DataSettings>(() => ({...data, symbols:data.symbols ?? data.candidates?.symbols ?? []}));
  const [candidateSource, setCandidateSource] = useState<DataSettings>(data.candidates ?? data);
  const [listId, setListId] = useState(data.list ?? data.listId);
  const [chosenIndex, setChosenIndex] = useState(data.index);
  const [issue, setIssue] = useState<string | null>(null);
  const [listDialog, setListDialog] = useState<"create" | "import" | "rename" | "delete" | null>(null);
  const [members, setMembers] = useState<ResearchList["members"] | null>(null);
  const [rule, setRule] = useState<string | null>(null);
  const [checking, setChecking] = useState(false);
  const {detail: list, error: listError} = useListDetail(ctx, api, listId);
  const index = indexes.items?.find(item => sameIndex(item, chosenIndex));
  const requested = selection.symbols ?? [];
  const names = requested.filter(item => typeof item === "string").map(symbolEntryId);
  const resolved = useProjection(batch && source === "symbols" && names.length ? JSON.stringify(names) : "", () => resolveNames(ctx,names));
  const symbols = requested.map(item => {
    const exact = resolved.value?.get(symbolEntryId(item));
    return exact ? {instrument:exact} : item;
  });
  const working = busy || checking || resolved.busy;
  const added = useMemo(() => new Set(symbols.map(symbolEntryId)), [symbols]);
  const [confirmPeriod, setConfirmPeriod] = useState<DataSettings | null>(null);
  const options: {value: Universe; label: string}[] = [
    {value: "symbols", label: t("Symbols")}, {value: "list", label: t("Research list")},
    {value: "index", label: t("Index")}, {value: "code", label: t("Rule in the code")},
  ];
  const proposal = source === "list" ? choose(data, "list", listId)
    : source === "index" ? {...choose(data, "index", undefined, chosenIndex), timeframe:"1d" as const}
    : source === "symbols" ? {...choose(selection, "symbols"), symbols}
    : data;
  const previous = universeOf(data);
  const candidates = candidateSource.index ? {index: candidateSource.index}
    : candidateSource.list || candidateSource.listId ? {list: candidateSource.list ?? candidateSource.listId}
    : {symbols: candidateSource.symbols};
  const canApply = source === "symbols" ? symbols.length > 0 : source === "list" ? Boolean(list && list.members.length > 0)
    : source === "index" ? !!index : !!rule?.trim() && !!(candidates?.index || candidates?.list || candidates?.symbols?.length);

  const chooseSource = (next: Universe) => {
    if (working || source === next) return;
    setIssue(null);
    setConfirmPeriod(null);
    if (source !== "code" && canApply) setCandidateSource(proposal);
    setSource(next);
    setBatch(true);
  };
  useEffect(() => {
    if (source !== "code" || rule !== null) return;
    let live = true;
    setChecking(true);
    void draft.flush().then(base => api.universe(base)).then(existing => {
      if (live) setRule(existing ?? "def select_universe(as_of, candidates):\n    return [item[\"instrumentId\"] for item in candidates]\n"); // i18n-ignore
    }, reason => {if (live) setIssue(message(reason));}).finally(() => {if (live) setChecking(false);});
    return () => {live=false;};
  }, [source, rule, draft, api]);

  const apply = async (next: DataSettings) => {
    if (working) return;
    setIssue(null);
    if (source === "code") {
      if (!rule || !canApply) return;
      setChecking(true);
      try {
        await api.validateUniverse(objectId, rule);
        onApply({...choose(candidateSource, "code"), since:data.since ?? candidateSource.since ?? monthsBack(24),
          until:data.until ?? candidateSource.until ?? "latest", timeframe:candidates.index ? "1d" : data.timeframe ?? "1d",
          adjustment:data.adjustment, candidates}, rule);
      } catch (reason) { setIssue(message(reason)); }
      finally {setChecking(false);}
      return;
    }
    if (source === "symbols" && next.timeframe && kind !== "allocation" && !confirmPeriod) {
      const changed = next.symbols?.filter(item => !(data.symbols ?? []).some(old => symbolEntryId(old) === symbolEntryId(item))) ?? [];
      if (changed.length) {
        setChecking(true);
        try {
          const supported = await commonIntervals(ctx, next.symbols!.map(symbolEntryId));
          if (!supported.includes(next.timeframe)) {
            if (!supported.length) {setIssue(t("No shared interval is available.")); return;}
            setBatch(true);
            setSelection(next);
            setConfirmPeriod({...next, timeframe: supported.includes("1d") ? "1d" : supported[0]});
            return;
          }
        } catch (reason) {setIssue(message(reason));return;}
        finally {setChecking(false);}
      }
    }
    const applied = await onApply(confirmPeriod ?? next);
    if (applied !== false) setSelection(confirmPeriod ?? next);
  };

  const toggle = (inst: Instrument) => {
    if (working) return;
    setIssue(null);
    setConfirmPeriod(null);
    if (!batch) {
      const next = withSymbol({...selection, symbols:[]}, inst);
      void apply(next);
    } else if (added.has(inst.instrumentId)) {
      setSelection({...selection, symbols:symbols.filter(s => symbolEntryId(s) !== inst.instrumentId)});
    } else setSelection(withSymbol({...selection,symbols}, inst));
  };

  const listCreated = (created: ResearchList) => {setListId(created.id);setListDialog(null);};
  const saveMembers = async () => {
    if (!list || !members) return;
    setChecking(true);
    try {
      await api.updateList(list.id, {members:members.map(({instrument}) => ({instrument}))});
      setMembers(null); setIssue(null);
    } catch (reason) {setIssue(message(reason));}
    finally {setChecking(false);}
  };
  const fault = issue ?? error ?? resolved.error ?? (source === "list" ? listError : source === "index" ? indexes.error : null);
  const title = members ? t("Edit shared list") : !batch && symbols.length ? t("Replace {symbol}", {symbol: symbolEntryDisplay(symbols[0])})
    : batch ? t("Universe") : t("Choose symbol");
  return <>
    <TxDialog open onOpenChange={value => {if (!value && !working) {if (members) setMembers(null); else onClose();}}} title={title} size="standard"
      footer={<>
        {fault && <span role="alert" className="qx-error">{fault}</span>}
        <span className="tx-spacer"/>
        <TxButton size="sm" disabled={working} onClick={() => members ? setMembers(null) : onClose()}>{t("Cancel")}</TxButton>
        {members
          ? <TxButton size="sm" variant="primary" loading={working} onClick={() => void saveMembers()}>{t("Save shared list")}</TxButton>
          : batch && <TxButton size="sm" variant="primary" loading={working} disabled={!canApply}
              onClick={() => void apply(proposal)}>{t("Apply")}</TxButton>}
      </>}>
      <div className="qd-chooser">
        {!members && <TxTabs label={t("Universe")} value={source} options={options} onChange={chooseSource}/>}
        {source !== previous && <span className="qx-data-note">{t("Applying replaces {source} for this research.", {
          source: universeText(data, lists, indexes.items) ?? t("Universe")})}</span>}
        {confirmPeriod && <span className="fx-attn">{t("The new selection requires a different interval. Apply {interval}?", {interval:intervalName(confirmPeriod.timeframe!)})}</span>}
        {source === "symbols" && <>
          {batch && !!symbols.length && <div className="qx-data-symbols qd-selection">
            {symbols.map(item => <span className="qx-symbol" key={symbolEntryId(item)}>
              <span>{symbolEntryDisplay(item)}</span><span className="qx-muted">{symbolEntryVenue(item)}</span>
              <TxIconButton size="sm" icon="close" label={t("Remove {displaySymbol}", {displaySymbol:symbolEntryDisplay(item)})}
                onClick={() => {setConfirmPeriod(null); setSelection({...selection, symbols:symbols.filter(other => symbolEntryId(other)!==symbolEntryId(item))});}}/>
            </span>)}
          </div>}
          <div className="qd-search-host">
            <QuantSymbolSearch ctx={ctx} kind={kind} selected={batch ? added : undefined} onSelected={toggle} onClosed={() => {if (!working) onClose();}}/>
          </div>
        </>}
        {source === "list" && !members && <>
          <div className="qx-data-list">
            <TxSelect aria-label={t("Research list")} value={listId ?? ""} onChange={event => setListId(event.target.value)}>
              <option disabled value="">{t("Choose a list")}</option>
              {(lists ?? []).map(item => <option key={item.id} value={item.id}>{item.name} · {item.count}</option>)}
            </TxSelect>
            <TxButton size="sm" onClick={() => setListDialog("create")}><TxIcon name="plus"/>{t("New list")}</TxButton>
            <TxMenu label={t("List actions")} align="end" items={[
              {id: "import", label: t("Import from watchlist…"), icon:"download", onSelect: () => setListDialog("import")},
              {id: "rename", label: t("Rename…"), icon:"edit", disabled:!list, onSelect: () => setListDialog("rename")},
              {id: "delete", label: t("Delete…"), icon:"trash", disabled:!list || listId === (data.list ?? data.listId),
                detail:listId === (data.list ?? data.listId) ? t("Switch to another source before deleting this list.") : undefined, onSelect: () => setListDialog("delete")},
            ]} trigger={<TxIconButton size="sm" label={t("List actions")} icon="more"/>}/>
          </div>
          {list && <>
            {list.members.length === 0
              ? <span className="qx-data-note">{t("Add at least one symbol to this list before applying.")}</span>
              : <ListMembers list={list}/>}
            <TxButton size="sm" onClick={() => setMembers(list.members)}>{t("Edit shared list")}</TxButton>
          </>}
        </>}
        {members && list && <>
          <span className="qx-data-note">{t("Saving changes this list for all research that uses it.")}</span>
          <ListMembers list={{...list, members}} onRemove={id => setMembers(members.filter(m => m.instrument.instrumentId !== id))}/>
          <div className="qd-search-host"><QuantSymbolSearch ctx={ctx} kind={kind} onClosed={() => {if (!working) setMembers(null);}}
            onSelected={instrument => {
              if (!members.some(m => m.instrument.instrumentId === instrument.instrumentId))
                setMembers([...members, {instrument, displaySymbol:instrument.displaySymbol, venue:instrument.venueId}]);
            }}/></div>
        </>}
        {source === "index" && <>
          <TxSelect aria-label={t("Historical index")} value={chosenIndex?.instrument.instrumentId ?? ""}
            onChange={event => {const next = indexes.items?.find(item => item.index.instrumentId === event.target.value); if (next) setChosenIndex(selectionOf(next));}}>
            <option value="" disabled>{indexes.items === null ? t("Loading…") : indexes.items.length ? t("Choose an index") : t("Market keeps historical members for no index.")}</option>
            {(indexes.items ?? []).map(item => <option key={item.index.instrumentId} value={item.index.instrumentId}>{indexLabel(item)}</option>)}
          </TxSelect>
          {data.timeframe && data.timeframe !== "1d" && <span className="fx-attn">{t("Index members use daily bars.")}</span>}
          {index && <IndexFacts ctx={ctx} item={index} at={untilDay(data) ?? lastFullDay()} asOf={chosenIndex?.asOf}/>}
        </>}
        {source === "code" && <>
          <span className="qx-data-note">{t("Candidates")} · {universeText(candidates ?? {}, lists, indexes.items) ?? t("Choose symbols, a list or an index as the code's candidates.")}</span>
          <TxTextarea rows={12} aria-label={t("Edit universe.py")} value={rule ?? ""} disabled={working || rule === null} onChange={event => setRule(event.target.value)}/>
        </>}
      </div>
    </TxDialog>
    {listDialog === "import" && <ImportWatchlistDialog ctx={ctx} api={api} names={(lists ?? []).map(item => item.name)}
      onClose={() => setListDialog(null)} onCreated={listCreated}/>}
    {listDialog !== null && listDialog !== "import" && <ListDialog action={listDialog} api={api} list={list} names={(lists ?? []).map(item => item.name)}
      onImport={() => setListDialog("import")} onClose={() => setListDialog(null)} onCreated={listCreated}
      onDelete={async () => {await api.deleteList(list!.id); setListId(undefined); setListDialog(null);}}/>}
  </>;
}

function indexLabel(item: IndexMaterial) {
  const range = item.start === null ? "" : " · " + item.start.slice(0, 7) + " – " + (item.end === null ? "latest" : item.end.slice(0, 7));
  return (item.index.name ?? item.index.displaySymbol) + " · " + item.source.name + range;
}
function IndexFacts({ctx, item, at, asOf}: {ctx: ModuleContext; item: IndexMaterial; at: string; asOf?: number}) {
  const market = useMemo(() => marketClient(ctx), [ctx]);
  const [counts, setCounts] = useState<{mapped: number; unmapped: number} | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let live = true; setCounts(null); setError(null);
    void (async () => {
      const time = Date.parse(at + "T23:59:59.999Z");
      const cutoff = new Date(asOf ?? time).toISOString();
      const mapped = new Set<string>(); let unmapped = 0, cursor: string | null = null;
      do {
        const page = await market.read_research({data:"members",index:{symbol:item.index.instrumentId,at},asOf:cutoff,limit:5000,cursor});
        const column = page.columns.findIndex(c => c.name === "instrumentId");
        for (const row of page.rows) if (typeof row[column] === "string") mapped.add(row[column] as string);
        unmapped = page.unmapped; cursor = page.nextCursor;
      } while (cursor !== null);
      if (live) setCounts({mapped: mapped.size, unmapped});
    })().catch(reason => {if (live) setError(message(reason));});
    return () => {live = false;};
  }, [market, item.index.instrumentId, at, asOf]);
  return <span className="qx-data-defaults">
    {error !== null ? error : counts === null ? <TxSkeleton width="12em" /> : <>{t("{mapped} of {mapped2} members have Market symbols", { mapped: counts.mapped, mapped2: counts.mapped + counts.unmapped })}</>}
  </span>;
}

/** The selected list's members, read again whenever any list changes. */
function useListDetail(ctx: ModuleContext, api: Api, listId: string | undefined) {
  const [detail, setDetail] = useState<ResearchList | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = (id: string) => api.readList(id).then(value => {setDetail(value); setError(null);}, reason => setError(message(reason)));
  useEffect(() => {setDetail(null); setError(null); if (listId) void load(listId);}, [listId]);
  useEvent(ctx, "quant.research_lists_changed", payload => {if (listId && (payload as {listId: string}).listId === listId) void load(listId);});
  return {detail: detail !== null && detail.id === listId ? detail : null, error};
}

function ListMembers({list, onRemove}: {list: ResearchList; onRemove?(instrumentId: string): void}) {
  const [all, setAll] = useState(false);
  const shown = all ? list.members : list.members.slice(0, SHOWN);
  return <div className="qx-data-symbols">
    {shown.map(member => <span key={member.instrument.instrumentId} className="qx-symbol">
      <span>{member.displaySymbol}</span><span className="qx-muted">{member.venue}</span>
      {onRemove && <TxIconButton size="sm" label={t("Remove {displaySymbol} from {name}", { displaySymbol: member.displaySymbol, name: list.name })} icon="close" onClick={() => onRemove(member.instrument.instrumentId)} />}
    </span>)}
    {list.members.length > SHOWN && <TxButton size="sm" variant="quiet" onClick={() => setAll(!all)}>{all ? t("Show fewer") : t("Show all {membersCount}", { membersCount: list.members.length })}</TxButton>}
  </div>;
}

/** The name a new list gets when none is typed: "List 1", or the next available number. */
export const nextListName = (names: string[]) => {
  const taken = new Set(names.map(name => name.trim().toLowerCase()));
  let at = 1;
  while (taken.has(t("List {number}", { number: at }).toLowerCase())) at += 1;
  return t("List {number}", { number: at });
};

/** Create, rename or delete a research list. */
function ListDialog({action, api, list, names, onImport, onClose, onCreated, onDelete}: {
  action: "create" | "rename" | "delete"; api: Api; list: ResearchList | null; names: string[]; onImport(): void; onClose(): void; onCreated(list: ResearchList): void; onDelete(): Promise<void>;
}) {
  const [name, setName] = useState(action === "rename" && list !== null ? list.name : "");
  const fallback = action === "create" ? nextListName(names) : list?.name ?? "";
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submit = async () => {
    setBusy(true); setError(null);
    try {
      if (action === "create") onCreated(await api.createList(name.trim() || fallback));
      else if (action === "rename") {await api.updateList(list!.id, {name: name.trim() || fallback}); onClose();}
      else await onDelete();
    } catch (reason) {
      setError(reason instanceof ContractError && reason.code === "conflict" ? t("Not deleted. {reason}", { reason: reason.message }) : message(reason));
    } finally {setBusy(false);}
  };
  const title = action === "create" ? t("New research list") : action === "rename" ? t("Rename research list") : t("Delete research list");
  return <TxDialog open onOpenChange={value => {if (!value) onClose();}} title={title}
    footer={<>
      {action === "create" && <TxButton variant="quiet" onClick={onImport}>{t("Import from watchlist…")}</TxButton>}
      <span className="tx-spacer" />
      <TxButton onClick={onClose}>{t("Cancel")}</TxButton>
      <TxButton variant="primary" onClick={() => {if (!busy) void submit();}}>
        {action === "create" ? t("Create") : action === "rename" ? t("Rename") : t("Delete")}</TxButton>
    </>}>
    {action === "delete" ? <p>{t("Delete {value}? This page stops using it; runs that used it keep the members they ran with.", { value: list === null ? t("this list") : list.name })}</p>
      : <TxInput autoFocus aria-label={t("Name")} placeholder={fallback} value={name} onChange={event => setName(event.target.value)}
          onKeyDown={event => {if (event.key === "Enter" && !busy) void submit();}} />}
    {error && <p role="alert" className="qx-error">{error}</p>}
  </TxDialog>;
}

/** Import an independent research list copy from a Market watchlist via write_research_list(fromWatchlist). */
export async function importMarketWatchlist(ctx: ModuleContext, api: Api, watchlistId: string, name: string): Promise<ResearchList> {
  if (typeof api.createListFromWatchlist === "function") {
    return api.createListFromWatchlist(watchlistId, name);
  }
  const market = marketClient(ctx);
  const members: {instrument: Instrument}[] = [];
  const seen = new Set<string>();
  let cursor: string | null = null;
  do {
    const page = await market.read_watchlist({view: "one", watchlistId, includeQuotes: false, limit: 500, cursor});
    if (page.view === "one") {
      for (const row of page.members) {
        const inst = row.instrument as Instrument;
        if (!seen.has(inst.instrumentId)) {
          seen.add(inst.instrumentId);
          members.push({instrument: inst});
        }
      }
      cursor = page.nextCursor ?? null;
    } else {
      cursor = null;
    }
  } while (cursor !== null);
  return api.createList(name, members);
}

function uniqueImportName(base: string, existing: string[]): string {
  const taken = new Set(existing.map(item => item.trim().toLowerCase()));
  const cleaned = base.trim() || "Watchlist";
  if (!taken.has(cleaned.toLowerCase())) return cleaned;
  let suffix = 2;
  while (taken.has(`${cleaned} ${suffix}`.toLowerCase())) suffix += 1;
  return `${cleaned} ${suffix}`;
}

function ImportWatchlistDialog({ctx, api, names, onClose, onCreated}: {
  ctx: ModuleContext; api: Api; names: string[]; onClose(): void; onCreated(list: ResearchList): void;
}) {
  const market = useMemo(() => marketClient(ctx), [ctx]);
  const [watchlists, setWatchlists] = useState<Extract<MarketTypes["read_watchlist"]["output"], { view: "list" }>["watchlists"][number][] | null>(null);
  const [selectedId, setSelectedId] = useState("");
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let live = true;
    const loadAll = async () => {
      const items: Extract<MarketTypes["read_watchlist"]["output"], { view: "list" }>["watchlists"][number][] = [];
      const seen = new Set<string>();
      let cursor: string | null = null;
      do {
        const res = await market.read_watchlist({view: "list", limit: 200, cursor});
        if (!live) return;
        if (res.view !== "list") break;
        for (const row of res.watchlists) {
          if (!seen.has(row.id)) {
            seen.add(row.id);
            items.push(row);
          }
        }
        cursor = res.nextCursor ?? null;
      } while (cursor !== null);
      if (!live) return;
      setWatchlists(items);
      if (items.length > 0) {
        setSelectedId(items[0].id);
        setName(uniqueImportName(items[0].name, names));
      }
    };
    void loadAll().catch(reason => { if (live) setError(message(reason)); });
    return () => { live = false; };
  }, [market]);

  const submit = async () => {
    if (!selectedId) return;
    setBusy(true); setError(null);
    try {
      const picked = watchlists?.find(item => item.id === selectedId);
      const targetName = name.trim() || uniqueImportName(picked?.name ?? nextListName(names), names);
      onCreated(await importMarketWatchlist(ctx, api, selectedId, targetName));
    } catch (reason) {
      setError(message(reason));
    } finally {
      setBusy(false);
    }
  };

  return <TxDialog open onOpenChange={value => {if (!value) onClose();}} title={t("Import from watchlist")}
    footer={<>
      <TxButton onClick={onClose}>{t("Cancel")}</TxButton>
      <TxButton variant="primary" disabled={busy || !selectedId} onClick={() => {if (!busy) void submit();}}>{t("Import")}</TxButton>
    </>}>
    {watchlists === null ? <TxSkeleton width="70%" /> : watchlists.length === 0 ? (
      <p className="qx-muted">{t("No watchlists in this workspace.")}</p>
    ) : (
      <div className="qx-data-grid">
        <span className="qx-data-key">{t("Watchlist")}</span>
        <TxSelect aria-label={t("Watchlist")} value={selectedId} onChange={event => {
          const id = event.target.value;
          setSelectedId(id);
          const picked = watchlists.find(item => item.id === id);
          if (picked) setName(uniqueImportName(picked.name, names));
        }}>
          {watchlists.map(item => <option key={item.id} value={item.id}>{item.name} · {item.memberCount}</option>)}
        </TxSelect>
        <span className="qx-data-key">{t("Name")}</span>
        <TxInput aria-label={t("Name")} value={name} onChange={event => setName(event.target.value)}
          onKeyDown={event => {if (event.key === "Enter" && !busy) void submit();}} />
      </div>
    )}
    {error && <p role="alert" className="qx-error">{error}</p>}
  </TxDialog>;
}

const SEARCH_ASSETS = [
  { value: "", label: t("All") }, { value: "crypto", label: t("Crypto") }, { value: "equity", label: t("Stocks") },
  { value: "fund", label: t("Funds") }, { value: "index", label: t("Indices") }, { value: "fx", label: t("Forex") },
];
const SEARCH_KINDS: Record<string, string> = {
  equity: t("Stock"), fund: t("Fund"), index: t("Index"), fx: t("Forex"), commodity: t("Commodity"), precious_metal: t("Metal"),
  spot: t("Spot"), swap: t("Perpetual"), cfd: t("CFD"), future: t("Futures"), option: t("Options"),
};

/** Quant's instrument picker over Market's search action (plain-text market/kind metadata, no bordered pills). */
export function QuantSymbolSearch({ctx, kind = "strategy", onSelected, onClosed, selected}: {
  kind?: Kind;
  selected?: ReadonlySet<string>;
  ctx: ModuleContext; onSelected(instrument: Instrument): void; onClosed(): void;
}) {
  const [query, setQuery] = useState("");
  const [asset, setAsset] = useState("");
  const [results, setResults] = useState<MarketTypes["instruments.search"]["output"]["results"]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [active, setActive] = useState<string | null>(null);
  const latest = useRef(0);
  const listId = useId();
  const market = useMemo(() => marketClient(ctx), [ctx]);
  const assetTabs = useMemo(
    () => (kind === "strategy" ? SEARCH_ASSETS.filter(item => item.value !== "index") : SEARCH_ASSETS),
    [kind],
  );

  const buildRequest = (after: string | null): MarketTypes["instruments.search"]["input"] => ({
    query: query.trim(), limit: 50, cursor: after,
    ...(asset ? { assetClass: asset === "crypto" ? ["crypto", "tokenized_equity"] : asset === "fx" ? ["fx", "precious_metal", "commodity"] : [asset] } : {}),
  } as MarketTypes["instruments.search"]["input"]);

  useEffect(() => {
    const id = ++latest.current;
    setActive(null); setError(null); setResults([]); setCursor(null);
    if (!query.trim()) { setResults([]); setCursor(null); setLoading(false); return; }
    setLoading(true);
    const timer = setTimeout(async () => {
      try {
        const page = await market["instruments.search"](buildRequest(null));
        if (latest.current !== id) return;
        setResults(page.results.filter(item => isQuantSelectableInstrument(item.instrument, kind)));
        setCursor(page.nextCursor);
      } catch (reason) {
        if (latest.current === id) setError(message(reason));
      } finally { if (latest.current === id) setLoading(false); }
    }, 120);
    return () => clearTimeout(timer);
  }, [query, asset, kind, market]);

  const loadMore = async () => {
    const id = latest.current;
    try {
      const page = await market["instruments.search"](buildRequest(cursor));
      if (latest.current !== id) return;
      setResults(prev => [...prev, ...page.results.filter(item => isQuantSelectableInstrument(item.instrument, kind))]);
      setCursor(page.nextCursor);
    } catch (reason) { setError(message(reason)); }
  };

  return <div className="qx-search">
    <TxSearch value={query} onValueChange={setQuery} autoFocus data-autofocus="" placeholder={t("Search symbol")} aria-label={t("Search symbol")}
      role="combobox" aria-autocomplete="list" aria-expanded={results.length > 0} aria-controls={listId}
      onKeyDown={event => {
        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
          event.preventDefault();
          if (!results.length) return;
          const idx = results.findIndex(item => item.instrument.instrumentId === active);
          const step = event.key === "ArrowDown" ? 1 : -1;
          setActive(results[idx < 0 ? (step > 0 ? 0 : results.length - 1) : (idx + step + results.length) % results.length].instrument.instrumentId);
        } else if (event.key === "Enter") {
          const chosen = results.find(item => item.instrument.instrumentId === active) ?? results[0];
          if (chosen && !loading) { event.preventDefault(); onSelected(chosen.instrument); }
        } else if (event.key === "Escape") {
          event.preventDefault();
          event.stopPropagation();
          onClosed();
        }
      }} />
    <TxTabs value={asset} options={assetTabs} onChange={setAsset} />
    {loading && !results.length && <TxSkeleton width="70%" />}
    {error && <p role="alert" className="qx-error">{error}</p>}
    {!query.trim() && <TxEmpty title={t("Search for a symbol")} text={t("Type a code or a name, such as BTCUSDT, AAPL or 00700.")} />}
    {!loading && !error && query.trim() && !results.length && <TxEmpty title={t("No matches")} text={t("Nothing matches \"{query}\".", { query: query.trim() })} />}
    {(results.length > 0 || cursor !== null) && <div id={listId} role="listbox" aria-multiselectable={!!selected} aria-label={t("Instruments")} className="qx-search-results">
      {results.map(item => {
        const inst = item.instrument;
        const kindTag = inst.marketType === "cfd" ? SEARCH_KINDS.cfd : inst.identityVersion === 2 ? (SEARCH_KINDS[inst.assetClass] ?? inst.assetClass) : (SEARCH_KINDS[inst.marketType] ?? inst.marketType);
        return <TxButton key={inst.instrumentId} variant="quiet" role="option" aria-selected={selected ? selected.has(inst.instrumentId) : inst.instrumentId === active}
          className="qx-search-row" data-active={inst.instrumentId === active || undefined}
          onClick={() => onSelected(inst)} onFocus={() => setActive(inst.instrumentId)}>
          <span className="qx-search-sym">{selected?.has(inst.instrumentId) && <TxIcon name="check"/>}{inst.displaySymbol}</span>
          <span className="qx-search-name">{inst.name ?? inst.base ?? inst.symbol}</span>
          <span className="qx-search-kind">{kindTag}</span>
          <span className="qx-search-venue">{inst.venueName ?? inst.venueId}</span>
        </TxButton>;
      })}
      {cursor !== null && <TxButton size="sm" variant="quiet" onClick={() => void loadMore()}>{t("More matches")}</TxButton>}
    </div>}
  </div>;
}
