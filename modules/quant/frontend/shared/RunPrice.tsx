import { t } from "../i18n";
import { useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { ModuleContextProvider, ModuleView, TxButton, TxFailure, TxIcon, TxPopover, TxSearch, TxSkeleton, TxTable, useTxToast, type Json } from "@talyx/sdk";
import { createClient as chartClient, type ContractTypes as ChartTypes } from "../../../chart/public/ts/types";
import { createClient, type LayerAttribution, type LayerContributor, type ReadRun, type RunChartLayer, type RunChartSection } from "../../public/ts/types";
import { allPages } from "./pages";
import { mdy, nf, pc } from "./format";
import type { Trade } from "../strategy/api";
import "./runPrice.css";

type LayerInstrument = NonNullable<RunChartLayer["instruments"]>[number];

function Contributors({items, selected, pick, attribution}: {attribution: LayerAttribution; items: LayerContributor[]; selected: string; pick(item: LayerInstrument): void}) {
  const sectors = new Map<string, LayerContributor[]>();
  for (const item of items) {
    const members = sectors.get(item.sector);
    if (members) members.push(item);
    else sectors.set(item.sector, [item]);
  }
  const total = attribution.net;
  return <TxTable className="qx-contribution-table" density="compact"><thead><tr><th>{t("Name")}</th><th>{t("P&L ({currency})", { currency: attribution.currency })}</th><th>{t("Share")}</th><th>{t("Trades")}</th><th>{t("Weight")}</th></tr></thead>
    {Array.from(sectors, ([sector, members]) => <tbody key={sector}>
      <tr><th colSpan={5} scope="rowgroup"><span className="qx-sector-total"><span>{sector}</span><span>{nf(members.reduce((sum, item) => sum + item.pnl, 0), 2)}</span></span></th></tr>
      {[...members].sort((a, b) => b.pnl - a.pnl).map(item => <tr key={item.instrumentId} aria-selected={item.instrumentId === selected} onClick={() => pick(item)}>
        <td><TxButton size="sm" variant="row" onClick={event => {event.stopPropagation(); pick(item);}}>{item.symbol}</TxButton></td>
        <td>{nf(item.pnl, 2)}</td><td>{total ? pc(item.pnl / total, 1) : "—"}</td><td>{item.trades}</td><td>{item.weight == null ? "—" : pc(item.weight, 1)}</td>
      </tr>)}</tbody>)}
    {attribution.remainder !== 0 && <tfoot><tr><th>{t("Unattributed")}</th><td>{nf(attribution.remainder, 2)}</td><td colSpan={3} /></tr></tfoot>}</TxTable>;
}

const LAYER_PANES: Record<string, () => string> = {
  Equity: () => t("Equity"),
  Drawdown: () => t("Drawdown"),
  Price: () => t("Price"),
};

function localizeLayer(layer: RunChartLayer["layer"]): Json {
  if ("path" in layer) return layer as Json;
  const raw = layer as Record<string, unknown>;
  const panes = Array.isArray(raw.panes)
    ? raw.panes.map((p: Record<string, unknown>) => ({
        ...p,
        title: typeof p.title === "string" ? (LAYER_PANES[p.title]?.() ?? p.title) : p.title,
      }))
    : raw.panes;
  const series = Array.isArray(raw.series)
    ? raw.series.map((s: Record<string, unknown>) => {
        if (typeof s.name !== "string") return s;
        let name = s.name;
        const held = /^(.+?) hold$/.exec(name);
        if (held) name = t("{name} hold", { name: held[1] });
        return { ...s, name };
      })
    : raw.series;
  return { ...raw, ...(panes !== undefined ? { panes } : {}), ...(series !== undefined ? { series } : {}) } as Json;
}

/** Embedded `chart.layer_chart` for a Quant run, with "Open in Chart" aligned in the chart header. */
export function RunPrice({runId, cell, compareTo, trade, initialSymbol, portfolio = false, head}: {
  runId: string; cell?: number | null; compareTo?: string; trade?: Trade | null; initialSymbol?: string; portfolio?: boolean;
  head?: {className: string; title: ReactNode; tools: ReactNode};
}) {
  const ctx = useContext(ModuleContextProvider)!;
  const toast = useTxToast();
  const [request, setRequest] = useState<{instrumentId?: string; around?: string}>({instrumentId: initialSymbol});
  const [snapshot, setSnapshot] = useState<RunChartLayer | null>(null);
  const [error, setError] = useState("");
  const [opening, setOpening] = useState(false);
  const [open, setOpen] = useState(false), [query, setQuery] = useState("");
  const [focus, setFocus] = useState<string>();

  useEffect(() => {
    setRequest(prev => (prev.instrumentId === initialSymbol ? prev : {instrumentId: initialSymbol}));
  }, [initialSymbol]);

  useEffect(() => {
    if (!trade) return;
    const time = new Date(trade.entry).toISOString();
    setFocus(time);
    const inside = snapshot && trade.entry >= Date.parse(snapshot.window.from) && trade.entry <= Date.parse(snapshot.window.to);
    const instrumentId = snapshot?.instruments?.find(item => item.key === trade.nativeInstrument || item.instrumentId === trade.instrumentId || item.symbol === trade.instrument)?.instrumentId
      ?? trade.instrumentId ?? trade.nativeInstrument;
    if (!inside || (instrumentId && instrumentId !== snapshot?.instrumentId)) setRequest({instrumentId, around: time});
  }, [trade]);

  useEffect(() => {
    let active = true;
    setError("");
    setSnapshot(null);
    const read = async (cursor?: string) => {
      const found = await createClient(ctx).read_run({
      cursor,
      runId,
      part: "chartLayer",
      ...(cell != null ? {cell} : {}),
      includeInstruments: true,
      ...request,
      compareTo: compareTo ? (compareTo.split(",") as ReadRun["compareTo"]) : undefined,
      });
      if (found.runId !== runId || found.part !== "chartLayer") throw new Error(t("The complete chart layer is unavailable."));
      return (found as RunChartSection).data;
    };
    void read().then(async first => {
      const instruments = await allPages(async cursor => {
        const page = cursor ? await read(cursor) : first;
        if (page.instrumentId !== first.instrumentId) throw new Error(t("Choose a unique instrument from this run."));
        return {items: page.instruments!, total: page.instrumentCount!, nextCursor: page.nextCursor};
      });
      return {...first, instruments};
    }).then(found => {
      if (active) setSnapshot(found);
    }, reason => {if (active) setError(reason instanceof Error ? reason.message : String(reason));});
    return () => {active = false;};
  }, [ctx, runId, cell, compareTo, request]);

  const localizedLayer = useMemo(() => snapshot ? localizeLayer(snapshot.layer) : null, [snapshot]);
  const props = useMemo(
    () => localizedLayer ? {layer: localizedLayer, showOpen: false, ...(focus ? {focusTime: focus} : {})} : null,
    [localizedLayer, focus],
  );

  const openInChart = async () => {
    if (!localizedLayer || opening) return;
    setOpening(true);
    try {
      const layer = localizedLayer as unknown as ChartTypes["view:layer_chart"]["layer"];
      const result = await chartClient(ctx).write_chart({operation: {op: "create", layers: [layer]}});
      await ctx.platform.panels.openTarget({module: "chart", panelType: "main", objectId: `chart:${result.chartId}`});
    } catch (reason) {
      toast({title: t("Could not open in Chart"), detail: reason instanceof Error ? reason.message : String(reason), tone: "failed"});
    } finally {
      setOpening(false);
    }
  };

  if (error) return <TxFailure title={t("Could not open the run on price")} message={error} />;
  if (!snapshot || !props) return <TxSkeleton width="45%" />;
  const items = snapshot.instruments ?? [];
  const selected = items.find(item => item.instrumentId === snapshot.instrumentId);
  const grouped = portfolio && items.length > 1 && snapshot.attribution != null;
  const pick = (item: LayerInstrument) => {setOpen(false); setQuery(""); setFocus(undefined); setRequest({instrumentId: item.instrumentId});};
  const list = grouped && selected && <Contributors attribution={snapshot.attribution!} items={items as LayerContributor[]} selected={selected.instrumentId} pick={pick} />;
  const picker = items.length > 1 && selected && <div className="qx-price-pick"><TxPopover label={t("Choose instrument")} open={open} onOpenChange={setOpen}
    trigger={<TxButton size="sm" variant="quiet" aria-label={t("Choose instrument, {symbol}", { symbol: selected.symbol })}>{selected.symbol}<TxIcon name="chevron" /></TxButton>}>
    {list || <><TxSearch value={query} onValueChange={setQuery} placeholder={t("Find instrument")} />
      <div className="qx-price-options">{items.filter(i => i.symbol.toLowerCase().includes(query.toLowerCase())).map(item =>
        <TxButton size="sm" variant="row" key={item.instrumentId} aria-current={item.instrumentId === selected.instrumentId || undefined} onClick={() => pick(item)}>{item.symbol}</TxButton>)}</div></>}
  </TxPopover></div>;
  const note = snapshot.truncated && <span className="fx-t3 qx-price-note">{t("Showing {start} – {end}", { start: mdy(Date.parse(snapshot.window.from)), end: mdy(Date.parse(snapshot.window.to)) })}</span>;
  const adjNote = snapshot.adjustmentNormalized && snapshot.adjustmentNote && <span className="fx-t3 qx-price-note" title={snapshot.adjustmentNote}>{t("Raw prices")}</span>;
  const openBtn = <TxButton size="sm" variant="quiet" disabled={opening} onClick={() => void openInChart()}>
    <TxIcon name="arrow-up-right" />{t("Open in Chart")}
  </TxButton>;
  return <div className="qx-runprice" data-portfolio={grouped || undefined}>
    {head ? <div className={head.className}>{head.title}{picker}{note}{adjNote}<span className="qx-price-tools">{head.tools}{openBtn}</span></div>
      : <div className="qx-price-head">{picker}{note}{adjNote}<span className="qx-price-tools">{openBtn}</span></div>}
    <div className="qx-price-body"><ModuleView id="chart.layer_chart" props={props} />
      {grouped && <aside aria-label={t("Contributions by sector")}>{list}</aside>}
    </div></div>;
}
