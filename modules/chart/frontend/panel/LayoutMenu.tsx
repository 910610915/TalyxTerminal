import { t } from "../i18n";
/* Layout: TradingView's grid of pictures, one row per chart count (1 to 8), then the sync switches. A larger layout adds
   charts that copy the active chart's symbol and timeframe; a smaller one closes the last charts. */
import { useState } from "react";
import { TxButton, TxPopover, TxSwitch, TxTooltip, type ModuleContext } from "@talyx/sdk";
import { ARRANGEMENTS, type Arrangement } from "../chart/layouts";
import { MAX_WORKSPACE_CHARTS, closeChart, createChart, chartAction, setLayout, setUi, store, useStore, workspaceChartCount, type SyncOptions } from "../store";
import { ChartGlyph } from "../chart/icons";

const SYNC: [keyof SyncOptions, string][] = [
  ["symbol", t("Symbol")],
  ["interval", t("Interval")],
  ["crosshair", t("Crosshair")],
  ["time", t("Time")],
  ["dateRange", t("Date range")],
  ["drawings", t("Drawings")],
  ["replay", t("Replay")],
  ["timeZone", t("Time zone")],
];

const arrangingPanels = new Set<string>();

export async function arrange(ctx: ModuleContext, panelId: string, next: Arrangement): Promise<void> {
  if (arrangingPanels.has(panelId)) return;
  arrangingPanels.add(panelId);
  try {
    const otherCharts = workspaceChartCount(panelId);
    if (otherCharts + next.count > MAX_WORKSPACE_CHARTS) {
      throw new Error(t("Workspace limit is 8 charts ({count} used in other panels)", { count: otherCharts }));
    }
    const layout = store.getState().layouts[panelId];
    if (!layout) return;
    const kept = layout.charts.slice(0, next.count);
    const removed = layout.charts.slice(next.count);
    const added: string[] = [];
    try {
      for (let index = kept.length; index < next.count; index += 1) added.push(await createChart(ctx, { copyOf: layout.active }));
    } catch (error) {
      for (const chartId of added) closeChart(chartId);
      throw error;
    }
    const charts = [...kept, ...added];
    const removedSet = new Set(removed);
    setLayout(panelId, current => {
      const { lockedCharts: previousLocked, colWeights: previousCols, rowWeights: previousRows, ...rest } = current;
      const lockedCharts = previousLocked
        ? Object.fromEntries(Object.entries(previousLocked).filter(([id, locked]) => locked && !removedSet.has(id)))
        : null;
      const keepWeights = current.arrangement === next.id;
      return {
        ...rest,
        arrangement: next.id,
        charts,
        active: charts.includes(current.active) ? current.active : charts[0],
        ...(lockedCharts && Object.keys(lockedCharts).length ? { lockedCharts } : {}),
        ...(keepWeights && previousCols ? { colWeights: previousCols } : {}),
        ...(keepWeights && previousRows ? { rowWeights: previousRows } : {}),
      };
    });
    const ui = store.getState().ui[panelId];
    if (ui?.replayPick && removedSet.has(ui.replayPick)) setUi(panelId, { replayPick: null });
    for (const chartId of removed) closeChart(chartId);
  } finally {
    arrangingPanels.delete(panelId);
  }
}

function Picture({ item }: { item: Arrangement }) {
  return <span className="chart-layout-picture" style={{ gridTemplateColumns: item.columns, gridTemplateRows: item.rows }}>
    {item.areas.map((area, index) => <span key={index} style={{ gridArea: area }} />)}
  </span>;
}

export function LayoutMenu({ ctx, panelId }: { ctx: ModuleContext; panelId: string }) {
  const layouts = useStore(state => state.layouts);
  const layout = layouts[panelId];
  const [open, setOpen] = useState(false);
  const counts = [...new Set(ARRANGEMENTS.map(item => item.count))];
  const otherCharts = Object.entries(layouts).filter(([id]) => id !== panelId).reduce((sum, [, item]) => sum + item.charts.length, 0);
  const remaining = Math.max(0, MAX_WORKSPACE_CHARTS - otherCharts);
  return <TxPopover open={open} onOpenChange={setOpen} label={t("Layout")} align="end"
    trigger={<TxButton variant="tool" size="sm" aria-label={t("Layout")}><ChartGlyph name="layout" /></TxButton>}>
    <div className="chart-layouts">
      {counts.map(count => <div key={count} className="chart-layouts-row">
        <span className="chart-layouts-count">{count}</span>
        {ARRANGEMENTS.filter(item => item.count === count).map(item => {
          const disabled = item.count > remaining;
          const label = disabled
            ? t("Workspace limit is 8 charts ({count} used in other panels)", { count: otherCharts })
            : count === 1 ? t("1 chart") : t("{count} charts", { count });
          return <TxTooltip key={item.id} label={label}>
            <TxButton variant="tool" size="sm" disabled={disabled} aria-label={t("Layout {id}", { id: item.id })} aria-pressed={item.id === layout.arrangement}
              onClick={() => { setOpen(false); void chartAction(layout.active, () => arrange(ctx, panelId, item)); }}><Picture item={item} /></TxButton>
          </TxTooltip>;
        })}
      </div>)}
      {layout.charts.length > 1 && <div className="chart-layouts-sync">
        <span className="chart-layouts-title">{t("Sync in layout")}</span>
        {SYNC.map(([key, label]) => <TxSwitch key={key} label={label} checked={Boolean(layout.sync[key])}
          onCheckedChange={checked => setLayout(panelId, current => ({ ...current, sync: { ...current.sync, [key]: checked } }))} />)}
      </div>}
    </div>
  </TxPopover>;
}
