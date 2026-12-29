import { t } from "../i18n";
import { derivedOperandLabel, indicatorDisplayName, indicatorLabel } from "../indicatorText";
import type { ChartEntry } from "../store";
import type { CatalogEntry, Condition, Indicator, IndicatorRef, Operand, Scalar } from "../wire";

export interface AlertPlaceholderItem {
  token: string;
  label: string;
  secondaryToken?: string;
}

export interface AlertPlaceholderGroup {
  id: "general" | "bar" | "currency" | "plots";
  label: string;
  items: AlertPlaceholderItem[];
}

function escapePlotTitle(title: string): string {
  return title.replace(/\\/g, "\\\\").replace(/"/g, '\\"');
}

function canonicalParamsKey(params: Record<string, Scalar> | undefined): string {
  const entries = Object.entries(params ?? {})
    .filter(([, value]) => value !== undefined && value !== null)
    .sort(([a], [b]) => a.localeCompare(b));
  return JSON.stringify(entries);
}

function indicatorRefKey(definition: IndicatorRef, params: Record<string, Scalar> | undefined): string {
  return JSON.stringify([definition.source, definition.id, canonicalParamsKey(params)]);
}

function findMatchingChartIndicator(
  indicators: readonly Indicator[],
  definition: IndicatorRef,
  params: Record<string, Scalar> | undefined,
): Indicator | undefined {
  const wantedParams = canonicalParamsKey(params);
  const exact = indicators.find(
    item => item.definition.source === definition.source
      && item.definition.id === definition.id
      && canonicalParamsKey(item.params) === wantedParams,
  );
  if (exact) return exact;
  return indicators.find(item => item.definition.source === definition.source && item.definition.id === definition.id);
}

/** Collect grouped placeholder options for AlertDialog; Plots dynamically reflect indicators referenced in conditions. */
export function buildAlertPlaceholderGroups(
  conditions: readonly Condition[],
  entry: ChartEntry | undefined,
  catalog: readonly CatalogEntry[] | null,
): AlertPlaceholderGroup[] {
  const groups: AlertPlaceholderGroup[] = [
    {
      id: "general",
      label: t("General"),
      items: [
        { token: "{{ticker}}", label: t("Symbol") },
        { token: "{{exchange}}", label: t("Exchange") },
        { token: "{{interval}}", label: t("Interval") },
        { token: "{{time}}", label: t("Bar time (UTC)") },
        { token: "{{timenow}}", label: t("Trigger time (UTC)") },
      ],
    },
    {
      id: "bar",
      label: t("Bar data"),
      items: [
        { token: "{{open}}", label: t("Open") },
        { token: "{{high}}", label: t("High") },
        { token: "{{low}}", label: t("Low") },
        { token: "{{close}}", label: t.c("price", "Close") },
        { token: "{{volume}}", label: t("Volume") },
      ],
    },
    {
      id: "currency",
      label: t("Currency"),
      items: [
        { token: "{{syminfo.currency}}", label: t("Quote / currency") },
        { token: "{{syminfo.basecurrency}}", label: t("Base currency") },
      ],
    },
  ];

  // Collect indicator taps in the exact condition-reference order used by backend Watching.__init__.
  const refs: { key: string; definition: IndicatorRef; params: Record<string, Scalar>; fallbackOutputs: string[] }[] = [];
  const byKey = new Map<string, (typeof refs)[number]>();
  for (const condition of conditions) {
    const sides: (Operand | null | undefined)[] = [condition.left, condition.right, condition.right2];
    for (const operand of sides) {
      if (!operand || (operand.kind !== "indicator" && operand.kind !== "alertcondition")) continue;
      const key = indicatorRefKey(operand.definition, operand.params);
      let ref = byKey.get(key);
      if (!ref) {
        ref = { key, definition: operand.definition, params: operand.params ?? {}, fallbackOutputs: [] };
        byKey.set(key, ref);
        refs.push(ref);
      }
      if (operand.kind === "indicator" && !ref.fallbackOutputs.includes(operand.output)) {
        ref.fallbackOutputs.push(operand.output);
      }
    }
  }

  if (refs.length > 0) {
    const chartIndicators = entry?.chart?.document.indicators ?? [];
    const multiRef = refs.length > 1;
    const plotItems: AlertPlaceholderItem[] = [];
    let globalPlotIndex = 0;
    let indexKnown = true;

    for (const ref of refs) {
      const matched = findMatchingChartIndicator(chartIndicators, ref.definition, ref.params);
      const def = catalog?.find(item => item.source === ref.definition.source && item.id === ref.definition.id);
      const indName = matched
        ? indicatorDisplayName(matched, def)
        : (ref.definition.source === "derived"
          ? derivedOperandLabel(ref.definition, ref.params)
          : indicatorLabel(ref.definition.source, def?.shortTitle ?? ref.definition.id));
      const liveMeta = matched
        ? (entry?.feed.indicators.get(matched.id)?.meta ?? []).filter(meta => meta.kind === "plot")
        : [];
      const refCountKnown = liveMeta.length > 0 || ref.definition.source === "derived";
      if (!refCountKnown) indexKnown = false;

      const plotSpecs = liveMeta.length > 0
        ? liveMeta.map(meta => ({
          id: (meta.id ?? "").trim(),
          title: (meta.title ?? "").trim() || (meta.id ?? "").trim(),
        }))
        : ref.fallbackOutputs.map(id => {
          const trimmedId = (id ?? "").trim();
          return {
            id: trimmedId,
            title: ref.definition.source === "derived" && trimmedId === "value" ? indName : trimmedId,
          };
        });

      for (const plot of plotSpecs) {
        const currentIndex = globalPlotIndex;
        globalPlotIndex += 1;
        if (!plot.title) {
          if (!indexKnown) continue;
          const fallbackName = t("Plot {index}", { index: currentIndex + 1 });
          const label = multiRef
            ? t("{source}: {field}", { source: indName, field: fallbackName })
            : fallbackName;
          plotItems.push({
            token: `{{plot_${currentIndex}}}`,
            label,
          });
          continue;
        }
        const displayPlot = indicatorLabel(ref.definition.source, plot.title);
        const label = multiRef && displayPlot.toLowerCase() !== indName.toLowerCase()
          ? t("{source}: {field}", { source: indName, field: displayPlot })
          : displayPlot;
        plotItems.push({
          token: `{{plot("${escapePlotTitle(plot.title)}")}}`,
          ...(indexKnown ? { secondaryToken: `{{plot_${currentIndex}}}` } : {}),
          label,
        });
      }
    }

    if (plotItems.length > 0) {
      groups.push({ id: "plots", label: t("Plots"), items: plotItems });
    }
  }

  return groups;
}

/** Insert a placeholder token at the textarea's selection range (or end if unavailable). */
export function insertPlaceholderAtCursor(
  text: string,
  token: string,
  selection: { start: number; end: number } | null,
): { value: string; cursor: number } {
  if (!selection) {
    const value = `${text}${token}`;
    return { value, cursor: value.length };
  }
  const start = Math.max(0, Math.min(text.length, selection.start));
  const end = Math.max(start, Math.min(text.length, selection.end));
  const value = `${text.slice(0, start)}${token}${text.slice(end)}`;
  return { value, cursor: start + token.length };
}
