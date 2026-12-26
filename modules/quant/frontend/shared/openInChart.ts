/* Shared one-click "Open in Chart" helper for Strategy Work, Library Snapshots, and SnapshotReport.
   Smoothly preserves Chart Option A large-marker `markerFile` and pure-tick display timeframes. */
import type { Json, ModuleContext } from "@talyx/sdk";
import { createClient as chartClient, type ContractTypes as ChartTypes } from "../../../chart/public/ts/types";
import { createClient as quantClient, type ReadRun, type RunChartLayer, type RunChartSection } from "../../public/ts/types";
import { t } from "../i18n";

const LAYER_PANES: Record<string, () => string> = {
  Equity: () => t("Equity"),
  Drawdown: () => t("Drawdown"),
  Price: () => t("Price"),
};

/** Translate built-in pane/series labels while preserving all layer fields including `markerFile` and `markerCount`. */
export function localizeResearchLayer(layer: RunChartLayer["layer"]): Json {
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

/** Open an already-localized ResearchLayer in a new Chart panel. */
export async function openLayerInChart(ctx: ModuleContext, localizedLayer: Json): Promise<{ chartId: string }> {
  const layer = localizedLayer as unknown as ChartTypes["view:layer_chart"]["layer"];
  const result = await chartClient(ctx).write_chart({ operation: { op: "create", layers: [layer] } });
  await ctx.platform.panels.openTarget({ module: "chart", panelType: "main", objectId: `chart:${result.chartId}` });
  return { chartId: result.chartId };
}

/** Fetch a run's `chartLayer` (supporting Option A `markerFile` + pure-tick display bars) and open it in Chart. */
export async function openRunInChart(
  ctx: ModuleContext,
  opts: {
    runId: string;
    cell?: number | null;
    instrumentId?: string;
    compareTo?: string;
    chartAdjustment?: "raw" | "split" | "split_dividend";
  },
): Promise<{ chartId: string }> {
  const found = await quantClient(ctx).read_run({
    runId: opts.runId,
    part: "chartLayer",
    ...(opts.cell != null ? { cell: opts.cell } : {}),
    ...(opts.instrumentId ? { instrumentId: opts.instrumentId } : {}),
    ...(opts.chartAdjustment ? { chartAdjustment: opts.chartAdjustment } : {}),
    ...(opts.compareTo ? { compareTo: opts.compareTo.split(",") as ReadRun["compareTo"] } : {}),
  });
  if (found.runId !== opts.runId || found.part !== "chartLayer") {
    throw new Error(t("The complete chart layer is unavailable."));
  }
  const section = found as RunChartSection;
  const localized = localizeResearchLayer(section.data.layer);
  return openLayerInChart(ctx, localized);
}
