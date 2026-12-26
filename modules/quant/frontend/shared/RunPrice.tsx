import { useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { ModuleContextProvider, ModuleView, TxButton, TxFailure, TxIcon, TxPopover, TxSearch, TxSkeleton, TxTable, useTxToast, type ModuleContext } from "@talyx/sdk";
import { isSubMinuteTimeframe } from "@talyx/vocab";
import { createClient, type LayerAttribution, type LayerContributor, type ReadRun, type RunChartLayer, type RunChartSection } from "../../public/ts/types";
import { t } from "../i18n";
import type { Trade } from "../strategy/api";
import { mdy, nf, pc } from "./format";
import { localizeResearchLayer, openLayerInChart, openRunInChart } from "./openInChart";
import { allPages } from "./pages";
import {
  fetchChartSlice,
  LARGE_BAR_SLICE_THRESHOLD,
  SlicedPriceChart,
  type ChartViewportSlice,
  type SliceInstrument,
} from "./SlicedPriceChart";
import "./runPrice.css";

type LayerInstrument = NonNullable<RunChartLayer["instruments"]>[number];
type PickableInstrument = Pick<LayerInstrument, "instrumentId" | "symbol">;

const VALID_TF_RE = /^[1-9]\d*(?:[smhdwy]|mo|M)$/i;

export type ChartLoadMode = "layer" | "slice" | "probe";

/** Decide whether RunPrice loads full `chart.layer_chart` directly (0 slice RTTs), fetches `chart/slice` directly (>50k bars), or probes `chart/slice` (legacy null barCount on 1m/sub-minute). */
export function resolveChartLoadMode(opts: {
  barCount?: number | null;
  timeframe?: string | null;
  compareTo?: string;
  portfolio?: boolean;
  instrumentId?: string;
}): ChartLoadMode {
  if (opts.compareTo) return "layer";
  if (opts.portfolio && !opts.instrumentId) return "layer";
  if (opts.barCount != null) {
    return opts.barCount > LARGE_BAR_SLICE_THRESHOLD ? "slice" : "layer";
  }
  const tf = String(opts.timeframe ?? "").trim();
  if (tf && (tf === "1m" || (VALID_TF_RE.test(tf) && isSubMinuteTimeframe(tf)))) {
    return "probe";
  }
  return "layer";
}

function Contributors({ items, selected, pick, attribution }: { attribution: LayerAttribution; items: LayerContributor[]; selected: string; pick(item: LayerInstrument): void }) {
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
        <td><TxButton size="sm" variant="row" onClick={event => { event.stopPropagation(); pick(item); }}>{item.symbol}</TxButton></td>
        <td>{nf(item.pnl, 2)}</td><td>{total ? pc(item.pnl / total, 1) : "—"}</td><td>{item.trades}</td><td>{item.weight == null ? "—" : pc(item.weight, 1)}</td>
      </tr>)}</tbody>)}
    {attribution.remainder !== 0 && <tfoot><tr><th>{t("Unattributed")}</th><td>{nf(attribution.remainder, 2)}</td><td colSpan={3} /></tr></tfoot>}</TxTable>;
}

function InstrumentPicker({
  items,
  selected,
  open,
  onOpenChange,
  query,
  onQueryChange,
  onPick,
  customBody,
}: {
  items: readonly PickableInstrument[];
  selected: PickableInstrument;
  open: boolean;
  onOpenChange(next: boolean): void;
  query: string;
  onQueryChange(next: string): void;
  onPick(item: PickableInstrument): void;
  customBody?: ReactNode;
}) {
  return (
    <div className="qx-price-pick">
      <TxPopover
        flush
        label={t("Choose instrument")}
        open={open}
        onOpenChange={onOpenChange}
        trigger={
          <TxButton size="sm" variant="quiet" aria-label={t("Choose instrument, {symbol}", { symbol: selected.symbol })}>
            {selected.symbol}<TxIcon name="chevron" />
          </TxButton>
        }
      >
        {customBody ? (
          <div className="tx-popover-scroll qx-price-custom">{customBody}</div>
        ) : (
          <>
            <div className="qx-price-search">
              <TxSearch value={query} onValueChange={onQueryChange} placeholder={t("Find instrument")} />
            </div>
            <div className="tx-popover-scroll qx-price-options">
              {items.filter(i => i.symbol.toLowerCase().includes(query.toLowerCase())).map(item => (
                <TxButton
                  size="sm"
                  variant="row"
                  key={item.instrumentId}
                  aria-current={item.instrumentId === selected.instrumentId || undefined}
                  onClick={() => onPick(item)}
                >
                  {item.symbol}
                </TxButton>
              ))}
            </div>
          </>
        )}
      </TxPopover>
    </div>
  );
}

export type RunPriceLoadResult =
  | { kind: "slice"; slice: ChartViewportSlice }
  | { kind: "layer"; snapshot: RunChartLayer };

/** Load embedded chart data using `resolveChartLoadMode`: 0 slice RTTs for <= 50,000 bars, direct slice for > 50,000 bars. */
export async function loadRunPriceData(
  ctx: ModuleContext,
  opts: {
    runId: string;
    cell?: number | null;
    compareTo?: string;
    portfolio?: boolean;
    barCount?: number | null;
    timeframe?: string | null;
    request: { instrumentId?: string; around?: string };
    signal?: AbortSignal;
  },
): Promise<RunPriceLoadResult> {
  const mode = resolveChartLoadMode({
    barCount: opts.barCount,
    timeframe: opts.timeframe,
    compareTo: opts.compareTo,
    portfolio: opts.portfolio,
    instrumentId: opts.request.instrumentId,
  });

  if (mode === "slice" || mode === "probe") {
    const sliced = await fetchChartSlice(ctx, {
      runId: opts.runId,
      cell: opts.cell,
      instrumentId: opts.request.instrumentId,
      signal: opts.signal,
    }).catch(() => null);
    if (sliced && sliced.bars.length > 0 && (mode === "slice" || sliced.totalBars > LARGE_BAR_SLICE_THRESHOLD)) {
      return { kind: "slice", slice: sliced };
    }
  }

  const read = async (cursor?: string) => {
    const found = await createClient(ctx).read_run({
      cursor,
      runId: opts.runId,
      part: "chartLayer",
      ...(opts.cell != null ? { cell: opts.cell } : {}),
      includeInstruments: true,
      ...opts.request,
      compareTo: opts.compareTo ? (opts.compareTo.split(",") as ReadRun["compareTo"]) : undefined,
    });
    if (found.runId !== opts.runId || found.part !== "chartLayer") throw new Error(t("The complete chart layer is unavailable."));
    return (found as RunChartSection).data;
  };
  const first = await read();
  const instruments = await allPages(async cursor => {
    const page = cursor ? await read(cursor) : first;
    if (page.instrumentId !== first.instrumentId) throw new Error(t("Choose a unique instrument from this run."));
    return { items: page.instruments!, total: page.instrumentCount!, nextCursor: page.nextCursor };
  });
  return { kind: "layer", snapshot: { ...first, instruments } };
}

function useRunPriceData(
  ctx: ModuleContext,
  runId: string,
  cell: number | null | undefined,
  compareTo: string | undefined,
  portfolio: boolean,
  barCount: number | null | undefined,
  timeframe: string | null | undefined,
  request: { instrumentId?: string; around?: string },
) {
  const [snapshot, setSnapshot] = useState<RunChartLayer | null>(null);
  const [fastSlice, setFastSlice] = useState<ChartViewportSlice | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    let active = true;
    const ac = new AbortController();
    setError("");
    setSnapshot(null);
    setFastSlice(null);

    void loadRunPriceData(ctx, {
      runId,
      cell,
      compareTo,
      portfolio,
      barCount,
      timeframe,
      request,
      signal: ac.signal,
    }).then(
      loaded => {
        if (!active) return;
        if (loaded.kind === "slice") setFastSlice(loaded.slice);
        else setSnapshot(loaded.snapshot);
      },
      reason => {
        if (active) setError(reason instanceof Error ? reason.message : String(reason));
      },
    );

    return () => { active = false; ac.abort(); };
  }, [ctx, runId, cell, compareTo, portfolio, barCount, timeframe, request]);

  return { snapshot, fastSlice, error };
}

/** Embedded price & trade chart for a Quant run:
    - Uses full `chart.layer_chart` (with ctx.plot indicators, sub-panes, equity pane, and Option A markerFile) for <= 50,000 bars with 0 slice RTTs.
    - Uses fast viewport-sliced canvas chart (`GET /runs/{id}/chart/slice`) for ultra-large runs (> 50,000 bars) with multi-instrument switcher.
    - "Open in Chart" always opens the full Chart panel via Option A `markerFile` / `chartLayer`. */
export function RunPrice({ runId, cell, compareTo, trade, initialSymbol, portfolio = false, barCount, timeframe, head }: {
  runId: string;
  cell?: number | null;
  compareTo?: string;
  trade?: Trade | null;
  initialSymbol?: string;
  portfolio?: boolean;
  barCount?: number | null;
  timeframe?: string | null;
  head?: { className: string; title: ReactNode; tools: ReactNode };
}) {
  const ctx = useContext(ModuleContextProvider)!;
  const toast = useTxToast();
  const [request, setRequest] = useState<{ instrumentId?: string; around?: string }>({ instrumentId: initialSymbol });
  const [opening, setOpening] = useState(false);
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [focus, setFocus] = useState<string>();
  const [focusMs, setFocusMs] = useState<number | null>(null);
  const { snapshot, fastSlice, error } = useRunPriceData(ctx, runId, cell, compareTo, portfolio, barCount, timeframe, request);

  useEffect(() => {
    setRequest(prev => (prev.instrumentId === initialSymbol ? prev : { instrumentId: initialSymbol }));
  }, [initialSymbol]);

  useEffect(() => {
    if (!trade) return;
    const time = new Date(trade.entry).toISOString();
    setFocus(time);
    setFocusMs(trade.entry);
    const pool: readonly (LayerInstrument | SliceInstrument)[] = snapshot?.instruments ?? fastSlice?.instruments ?? [];
    const instrumentId = pool.find(item => item.key === trade.nativeInstrument || item.instrumentId === trade.instrumentId || item.symbol === trade.instrument)?.instrumentId
      ?? trade.instrumentId ?? trade.nativeInstrument;
    if (fastSlice) {
      if (instrumentId && instrumentId !== fastSlice.instrumentId) setRequest({ instrumentId, around: time });
      return;
    }
    const inside = snapshot && trade.entry >= Date.parse(snapshot.window.from) && trade.entry <= Date.parse(snapshot.window.to);
    if (!inside || (instrumentId && instrumentId !== snapshot?.instrumentId)) setRequest({ instrumentId, around: time });
  }, [trade]);

  const localizedLayer = useMemo(() => snapshot ? localizeResearchLayer(snapshot.layer) : null, [snapshot]);
  const props = useMemo(
    () => localizedLayer ? { layer: localizedLayer, showOpen: false, ...(focus ? { focusTime: focus } : {}) } : null,
    [localizedLayer, focus],
  );

  const openInChart = async () => {
    if (opening) return;
    setOpening(true);
    try {
      if (localizedLayer) {
        await openLayerInChart(ctx, localizedLayer);
      } else {
        await openRunInChart(ctx, {
          runId,
          cell,
          instrumentId: fastSlice?.instrumentId ?? request.instrumentId,
          compareTo,
        });
      }
    } catch (reason) {
      toast({ title: t("Could not open in Chart"), detail: reason instanceof Error ? reason.message : String(reason), tone: "failed" });
    } finally {
      setOpening(false);
    }
  };

  if (error) return <TxFailure title={t("Could not open the run on price")} message={error} />;

  const pick = (item: PickableInstrument) => {
    setOpen(false);
    setQuery("");
    setFocus(undefined);
    setFocusMs(null);
    setRequest({ instrumentId: item.instrumentId });
  };

  const openBtn = <TxButton size="sm" variant="quiet" disabled={opening} onClick={() => void openInChart()}>
    <TxIcon name="arrow-up-right" />{t("Open in Chart")}
  </TxButton>;

  if (fastSlice) {
    const sliceItems = fastSlice.instruments ?? [];
    const sliceSelected = sliceItems.find(item => item.instrumentId === fastSlice.instrumentId) ?? sliceItems[0];
    const slicePicker = sliceItems.length > 1 && sliceSelected && (
      <InstrumentPicker
        items={sliceItems}
        selected={sliceSelected}
        open={open}
        onOpenChange={setOpen}
        query={query}
        onQueryChange={setQuery}
        onPick={pick}
      />
    );
    return (
      <div className="qx-runprice">
        {head
          ? <div className={head.className}>{head.title}{slicePicker}<span className="qx-price-tools">{head.tools}{openBtn}</span></div>
          : <div className="qx-price-head">{slicePicker}<span className="qx-price-tools">{openBtn}</span></div>}
        <div className="qx-price-body">
          <SlicedPriceChart
            ctx={ctx}
            runId={runId}
            cell={cell}
            instrumentId={fastSlice.instrumentId}
            initialSlice={fastSlice}
            focusTimeMs={focusMs}
          />
        </div>
      </div>
    );
  }

  if (!snapshot || !props) return <TxSkeleton width="45%" />;
  const items = snapshot.instruments ?? [];
  const selected = items.find(item => item.instrumentId === snapshot.instrumentId);
  const grouped = portfolio && items.length > 1 && snapshot.attribution != null;
  const list = grouped && selected && <Contributors attribution={snapshot.attribution!} items={items as LayerContributor[]} selected={selected.instrumentId} pick={pick} />;
  const picker = items.length > 1 && selected && (
    <InstrumentPicker
      items={items}
      selected={selected}
      open={open}
      onOpenChange={setOpen}
      query={query}
      onQueryChange={setQuery}
      onPick={pick}
      customBody={list || undefined}
    />
  );
  const note = snapshot.truncated && <span className="fx-t3 qx-price-note">{t("Showing {start} – {end}", { start: mdy(Date.parse(snapshot.window.from)), end: mdy(Date.parse(snapshot.window.to)) })}</span>;
  const adjNote = snapshot.adjustmentNormalized && snapshot.adjustmentNote && <span className="fx-t3 qx-price-note" title={snapshot.adjustmentNote}>{t("Raw prices")}</span>;
  return <div className="qx-runprice" data-portfolio={grouped || undefined}>
    {head ? <div className={head.className}>{head.title}{picker}{note}{adjNote}<span className="qx-price-tools">{head.tools}{openBtn}</span></div>
      : <div className="qx-price-head">{picker}{note}{adjNote}<span className="qx-price-tools">{openBtn}</span></div>}
    <div className="qx-price-body"><ModuleView id="chart.layer_chart" props={props} />
      {grouped && <aside aria-label={t("Contributions by sector")}>{list}</aside>}
    </div></div>;
}
