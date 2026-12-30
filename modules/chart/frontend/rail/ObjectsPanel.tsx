import { usePanelBack } from "@talyx/sdk";
import { dataWindowRows, indicatorDisplayName } from "../indicatorText";
import { t } from "../i18n";
/* Object tree and data window (TradingView keeps them in one panel, two tabs), for the active chart.
   Object tree: each pane's series, indicators and drawings, with show/hide, lock and remove. Data window: the values of
   the bar under the pointer (the newest bar otherwise) for the symbol and every indicator. */
import { useState } from "react";
import { TxIconButton, TxTabs, type ModuleContext } from "@talyx/sdk";
import { commit, focusChart, isDrawingEffectivelyHidden, removeComparison, selectDrawing, shownZone, useStore, type ChartEntry, type PanelUi } from "../store";
import { overlayTool } from "../drawings/registry";
import { formatCompact, formatPrice, formatValue, shownFormat } from "../engine/precision";
import { BRICK_TYPES, PRICE_PANE, type Drawing } from "../wire";
import { isDailyOrLonger, timeframeLabel } from "../chart/timeframes";
import { clockText, dateText } from "../engine/timeZone";
import { useFeedVersion } from "../chart/feedVersion";
import { matchesLayer } from "../engine/researchLayer";

export { isDrawingEffectivelyHidden };

/** Midpoint timestamp across finite anchor points for jumping to a drawing (`null` for hline or anchorless drawings). */
export function drawingFocusTime(drawing: Pick<Drawing, "tool" | "points">): number | null {
  if (drawing.tool === "hline") return null;
  let minTime = Number.POSITIVE_INFINITY;
  let maxTime = Number.NEGATIVE_INFINITY;
  for (const point of drawing.points) {
    if (!Number.isFinite(point.time)) continue;
    if (point.time < minTime) minTime = point.time;
    if (point.time > maxTime) maxTime = point.time;
  }
  if (!Number.isFinite(minTime) || !Number.isFinite(maxTime)) return null;
  return Math.round((minTime + maxTime) / 2);
}

export function ObjectsPanel({ ctx, panelId }: { ctx: ModuleContext; panelId: string }) {
  const [tab, setTab] = useState<"tree" | "data">("tree");
  const chartId = useStore(state => state.layouts[panelId]?.active);
  const multiChart = useStore(state => (state.layouts[panelId]?.charts.length ?? 1) > 1);
  const entry = useStore(state => chartId ? state.charts[chartId] : undefined);
  const back = () => {
    if (tab !== "data") return false;
    setTab("tree");
    return true;
  };
  usePanelBack(ctx, back, "detail");
  const ui = useStore(state => state.ui[panelId]);
  return <div className="chart-rail-panel">
    <div className="chart-rail-head"><TxTabs value={tab} onChange={setTab} label={t("Objects")} options={[{ value: "tree", label: t("Object tree") }, { value: "data", label: t("Data window") }]} /></div>
    {entry?.chart && (tab === "tree" ? <ObjectTree ctx={ctx} chartId={chartId!} entry={entry} ui={ui} multiChart={multiChart} /> : <DataWindow entry={entry} />)}
  </div>;
}

function ObjectTree({ ctx, chartId, entry, ui, multiChart }: { ctx: ModuleContext; chartId: string; entry: ChartEntry; ui: PanelUi | undefined; multiChart: boolean }) {
  const catalog = useStore(state => state.catalog);
  const { document, drawingGroup } = entry.chart!;
  const drawings = document.drawings[drawingGroup] ?? [];
  const isBrick = BRICK_TYPES.includes(document.chartType);
  const run = (command: Parameters<typeof commit>[2][number]) => void commit(ctx, chartId, [command]);
  return <div className="chart-rail-list" role="tree" aria-label={t("Object tree")}>
    {document.panes.map((pane, index) => {
      const indicators = document.indicators.filter(item => item.paneId === pane.id);
      const paneDrawings = drawings.filter(item => item.paneId === pane.id);
      if (pane.id !== PRICE_PANE && !indicators.length && !paneDrawings.length) return null;
      return <div key={pane.id} role="group" aria-label={t("Pane {value}", { value: index + 1 })}>
        <div className="chart-tree-pane">{pane.id === PRICE_PANE ? t("Main pane") : t("Pane {value}", { value: index + 1 })}</div>
        {pane.id === PRICE_PANE && <>
          <div className="chart-tree-row" role="treeitem"><span>{document.instrument.displaySymbol}, {timeframeLabel(document.series.timeframe!)}</span></div>
          {document.layers.map(layer => <div key={layer.id} className="chart-tree-row" role="treeitem" data-hidden={!layer.visible || undefined}>
            <span>{layer.label}</span>
            {!matchesLayer(layer, document.instrument.instrumentId, document.series.adjustment) &&
              <span className="chart-tree-layer-owner">{layer.symbol} · {{raw: t("unadjusted"), split: t("split-adjusted"), split_dividend: t("split and dividend-adjusted")}[layer.adjustment]}</span>}
            <span className="chart-tree-actions">
              <TxIconButton size="sm" icon={layer.visible ? "eye" : "eye-off"} label={layer.visible ? t("Hide") : t("Show")} onClick={() => run({ type: "layer.visible", id: layer.id, visible: !layer.visible })} />
              <TxIconButton size="sm" icon="trash" label={t("Remove")} onClick={() => run({ type: "layer.delete", id: layer.id })} />
            </span>
          </div>)}
          {document.comparisons.map(item => <div key={item.id} className="chart-tree-row" role="treeitem">
            <span>{item.instrument.displaySymbol}</span>
            <span className="chart-tree-actions">
              <TxIconButton size="sm" icon={item.visible ? "eye" : "eye-off"} label={item.visible ? t("Hide") : t("Show")} onClick={() => run({ type: "comparison.update", id: item.id, visible: !item.visible })} />
              <TxIconButton size="sm" icon="trash" label={t("Remove")} onClick={() => void removeComparison(ctx, chartId, item.id)} />
            </span>
          </div>)}
        </>}
        {indicators.map(item => <div key={item.id} className="chart-tree-row" role="treeitem" data-hidden={!item.visible || undefined}>
          <span>{indicatorDisplayName(item, catalog?.find(definition => definition.source === item.definition.source && definition.id === item.definition.id))}</span>
          <span className="chart-tree-actions">
            <TxIconButton size="sm" icon={item.visible ? "eye" : "eye-off"} label={item.visible ? t("Hide") : t("Show")} onClick={() => run({ type: "indicator.update", id: item.id, patch: { visible: !item.visible } })} />
            <TxIconButton size="sm" icon="trash" label={t("Remove")} onClick={() => run({ type: "indicator.delete", id: item.id })} />
          </span>
        </div>)}
        {paneDrawings.map(item => {
          const hidden = isDrawingEffectivelyHidden(entry, ui, item);
          const selected = !hidden && entry.selectedDrawing === item.id;
          const selectAndFocus = () => {
            if (hidden) return;
            selectDrawing(chartId, item.id);
            const at = drawingFocusTime(item);
            if (at !== null) {
              focusChart(chartId, {
                at,
                seriesId: document.series.seriesId,
                instrumentId: document.instrument.instrumentId,
              });
            }
          };
          return <div
            key={item.id}
            className="chart-tree-row chart-tree-drawing"
            role="treeitem"
            aria-selected={selected}
            data-selected={selected || undefined}
            data-hidden={hidden || undefined}
            data-clickable={!hidden || undefined}
            onClick={selectAndFocus}
          >
            <span>{item.name || overlayTool(item.tool).label}</span>
            <span className="chart-tree-actions" onClick={event => event.stopPropagation()}>
              {multiChart && item.paneId === PRICE_PANE && !isBrick && (
                <TxIconButton size="sm" icon="link"
                  label={item.sync === "layout" ? t("Stop syncing") : t("Sync in layout")}
                  tone={item.sync === "layout" ? "active" : "default"}
                  aria-pressed={item.sync === "layout"}
                  onClick={() => run({ type: "drawing.update", id: item.id, patch: { sync: item.sync === "layout" ? null : "layout" } })} />
              )}
              <TxIconButton size="sm" icon={item.visible ? "eye" : "eye-off"} label={item.visible ? t("Hide") : t("Show")} onClick={() => run({ type: "drawing.update", id: item.id, patch: { visible: !item.visible } })} />
              <TxIconButton size="sm" icon="lock" label={item.locked ? t("Unlock") : t("Lock")} aria-pressed={item.locked} onClick={() => run({ type: "drawing.update", id: item.id, patch: { locked: !item.locked } })} />
              <TxIconButton size="sm" icon="trash" label={t("Remove")} onClick={() => run({ type: "drawing.delete", id: item.id })} />
            </span>
          </div>;
        })}
      </div>;
    })}
  </div>;
}

/** Values follow the pointer: the store's hover index, and the feed read in place. */
function DataWindow({ entry }: { entry: ChartEntry }) {
  const catalog = useStore(state => state.catalog);
  const chartId = entry.chart!.chartId;
  const hoverIndex = useStore(state => state.hoverByChart[chartId] ?? null);
  useFeedVersion(entry);
  const { document } = entry.chart!, feed = entry.feed, bars = feed.bars, count = bars.time.length;
  const index = hoverIndex !== null && hoverIndex < count ? hoverIndex : count - 1;
  if (index < 0) return null;
  const precision = shownFormat(feed.priceFormat, document.display.precision).precision;
  const previous = index > 0 ? bars.close[index - 1] : null, change = previous === null ? null : bars.close[index] - previous;
  // In the chart's own time zone; daily and longer bars have a date only.
  const zone = shownZone(entry);
  const time = bars.time[index], daily = isDailyOrLonger(document.series.timeframe!);
  const rows: [string, string][] = [
    [t("Date"), dateText(zone, time)], ...(daily ? [] : [[t("Time"), clockText(zone, time)] as [string, string]]),
    [t("Open"), formatPrice(bars.open[index], precision)], [t("High"), formatPrice(bars.high[index], precision)],
    [t("Low"), formatPrice(bars.low[index], precision)], [t.c("price", "Close"), formatPrice(bars.close[index], precision)],
    [t("Change"), change === null ? "—" : `${change >= 0 ? "+" : ""}${formatPrice(change, precision)} (${(change / previous! * 100).toFixed(2)}%)`],
    [document.instrument.marketType === "cfd" ? t("Tick volume") : t("Volume"), bars.volume[index] === null ? "—" : formatCompact(bars.volume[index]!)],
  ];
  return <div className="chart-rail-list chart-data-window">
    <div className="chart-tree-pane">{document.instrument.displaySymbol}, {timeframeLabel(document.series.timeframe!)}</div>
    {rows.map(([label, value]) => <div key={label} className="chart-data-row"><span>{label}</span><span>{value}</span></div>)}
    {document.indicators.map(indicator => {
      const data = feed.indicators.get(indicator.id);
      const definition = catalog?.find(item => item.source === indicator.definition.source && item.id === indicator.definition.id);
      const outputs = data ? dataWindowRows(indicator.definition.source, data.meta, data.values, index) : [];
      return <div key={indicator.id}>
        <div className="chart-tree-pane">{indicatorDisplayName(indicator, definition)}</div>
        {outputs.map(({ key, label, value, meta }) =>
          <div key={key} className="chart-data-row"><span>{label}</span><span>{value === null ? "∅" : formatValue(value, meta.format, meta.precision ?? (definition?.overlay ? precision : 2))}</span></div>)}
      </div>;
    })}
  </div>;
}
