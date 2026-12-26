import { displayIndicator, indicatorGuide } from "../indicatorText";
import { t } from "../i18n";
/* Indicators, Metrics & Strategies, TradingView's library: categories on the left (favorites, user indicators,
   external derived-value data, built-in by kind), search by full name and short name on top; a click adds to the
   active chart and the dialog stays. A script row's {} on hover opens its code in the editor under the chart. */
import { useEffect, useMemo, useState } from "react";
import { TxButton, TxDialog, TxEmpty, TxIconButton, TxSearch, TxTooltip, type ModuleContext } from "@talyx/sdk";
import { createClient as marketClient, type DerivedCatalogItem } from "../../../market/public/ts/types";
import { commit, openOverlay, openSource, refreshCatalog, store, toggleFavorite, useStore } from "../store";
import { PRICE_PANE, type CatalogEntry, type IndicatorInput, type Scalar } from "../wire";
import { useInstrumentCapabilities } from "../chart/capabilities";

const key = (entry: CatalogEntry) => `${entry.source}:${entry.id}`;
const derivedKey = (item: DerivedCatalogItem) => `derived:${item.id}`;
const fresh = (prefix: string) => `${prefix}-${crypto.randomUUID().slice(0, 8)}`;

function isScalar(value: unknown): value is Scalar {
  return typeof value === "string" || typeof value === "boolean" || (typeof value === "number" && Number.isFinite(value));
}

export function defaultParams(inputs: IndicatorInput[]): Record<string, Scalar> {
  const params: Record<string, Scalar> = {};
  for (const input of inputs) {
    if (isScalar(input.default)) params[input.id] = input.default;
  }
  return params;
}

export function addIndicator(ctx: ModuleContext, chartId: string, entry: CatalogEntry): Promise<boolean> {
  const params = defaultParams(entry.inputs);
  return commit(ctx, chartId, [{ type: "indicator.add", value: {
    id: fresh("ind"), definition: { source: entry.source, id: entry.id }, params, paneId: entry.overlay ? PRICE_PANE : fresh("pane"), visible: true, styles: {},
  } }]);
}

function IndicatorName({ entry, onAdd }: { entry: CatalogEntry; onAdd: () => void }) {
  const guide = indicatorGuide(entry);
  const button = <TxButton variant="row" size="sm" disabled={Boolean(entry.error)}
    title={guide ? undefined : entry.error ?? entry.description} onClick={onAdd}>
    <span className="chart-library-name">{entry.title}</span>{entry.error && <span className="chart-library-error">{entry.error}</span>}
  </TxButton>;
  return guide ? <TxTooltip label={guide} disableHoverableContent>{button}</TxTooltip> : button;
}

export function addDerivedIndicator(ctx: ModuleContext, chartId: string, item: DerivedCatalogItem): Promise<boolean> {
  const params: Record<string, Scalar> = {
    style: item.defaultStyle || "line",
    label: item.label || item.key,
    binding: item.binding,
  };
  if (item.defaultTimeframe) params.timeframe = item.defaultTimeframe;
  if (item.unit) params.unit = item.unit;
  return commit(ctx, chartId, [{ type: "indicator.add", value: {
    id: fresh("ind"),
    definition: { source: "derived", id: item.id },
    params,
    paneId: fresh("pane"),
    visible: true,
    styles: {},
  } }]);
}

async function fetchDerivedCatalog(ctx: ModuleContext, instrumentId: string | undefined): Promise<DerivedCatalogItem[]> {
  const client = marketClient(ctx);
  const items: DerivedCatalogItem[] = [];
  let cursor: string | null | undefined;
  for (let page = 0; page < 5; page += 1) {
    const res = await client.read_derived_catalog({
      ...(instrumentId ? { instrumentId } : {}),
      limit: 200,
      ...(cursor ? { cursor } : {}),
    });
    if (Array.isArray(res?.items)) items.push(...res.items);
    cursor = res?.nextCursor;
    if (!cursor) break;
  }
  return items;
}

export function derivedMetaText(item: DerivedCatalogItem): string {
  if (item.binding === "global") return `${t("Global")} · ${item.sourceName}`;
  if (item.binding === "asset" && item.assetCode) return `${item.assetCode} · ${item.sourceName}`;
  return item.sourceName;
}

export function visibleIndicatorSections(
  categories: readonly string[],
  derivedItems: readonly DerivedCatalogItem[] | null,
  activeSection?: string,
): string[] {
  const showExternalData = Boolean(derivedItems && derivedItems.length > 0)
    || (derivedItems === null && activeSection === "External Data");
  return ["Favorites", "My indicators", ...(showExternalData ? ["External Data"] : []), "Built-in", ...categories];
}

export function resolveIndicatorSection(section: string, derivedItems: readonly DerivedCatalogItem[] | null): string {
  if (derivedItems === null) return section;
  return derivedItems.length === 0 && section === "External Data" ? "Built-in" : section;
}

export function IndicatorsDialog({ ctx, panelId }: { ctx: ModuleContext; panelId: string }) {
  const entries = useStore(state => state.catalog);
  const catalogStatus = useStore(state => state.catalogStatus);
  const catalogError = useStore(state => state.catalogError);
  const activeChartId = useStore(state => state.layouts[panelId]?.active);
  const instrumentId = useStore(state => activeChartId ? state.charts[activeChartId]?.chart?.document.instrument.instrumentId : undefined);
  const caps = useInstrumentCapabilities(ctx, instrumentId);
  const allowHeatmap = caps.orderBook;
  const catalog = useMemo(
    () => entries?.filter(entry =>
      !(entry.source === "builtin" && entry.id === "footprint")
      && !(entry.source === "builtin" && entry.id === "cumulative_volume_delta")
      && !(entry.source === "builtin" && entry.id === "liquidity_heatmap" && !allowHeatmap),
    ).map(displayIndicator) ?? null,
    [entries, allowHeatmap],
  );
  const [derivedItems, setDerivedItems] = useState<DerivedCatalogItem[] | null>(null);
  const favorites = useStore(state => state.layouts[panelId].favorites.indicators);
  // The folder is read again on opening: an indicator put there by hand (or changed outside TALYX) shows without a reload.
  useEffect(() => { void refreshCatalog(ctx).catch(() => undefined); }, [ctx]);
  useEffect(() => {
    let cancelled = false;
    setDerivedItems(null);
    fetchDerivedCatalog(ctx, instrumentId)
      .then(items => { if (!cancelled) setDerivedItems(items); })
      .catch(() => { if (!cancelled) setDerivedItems([]); });
    return () => { cancelled = true; };
  }, [ctx, instrumentId]);
  const [query, setQuery] = useState(""), [section, setSection] = useState("Built-in");
  const hasExternalData = Boolean(derivedItems && derivedItems.length > 0);
  const activeSection = resolveIndicatorSection(section, derivedItems);
  useEffect(() => {
    if (activeSection !== section) setSection(activeSection);
  }, [activeSection, section]);
  const categories = useMemo(() => [...new Set((catalog ?? []).filter(item => item.source === "builtin").map(item => item.category))].sort(), [catalog]);
  const words = query.trim().toLowerCase().split(/\s+/).filter(Boolean);
  const isExternalSection = !words.length && activeSection === "External Data";
  const rows = (catalog ?? []).filter(entry => {
    if (words.length) return words.every(word => `${entry.title} ${entry.shortTitle}`.toLowerCase().includes(word));
    if (activeSection === "Favorites") return favorites.includes(key(entry));
    if (activeSection === "My indicators") return entry.source === "user";
    if (activeSection === "External Data") return false;
    if (activeSection === "Built-in") return entry.source === "builtin";
    return entry.source === "builtin" && entry.category === activeSection;
  }).sort((a, b) => a.title.localeCompare(b.title));
  const derivedRows = (derivedItems ?? []).filter(item => {
    if (words.length) {
      const hay = `${item.label} ${item.id} ${item.provider} ${item.sourceName} ${item.description ?? ""} ${item.binding === "global" ? "global" : ""}`.toLowerCase();
      return words.every(word => hay.includes(word));
    }
    if (activeSection === "Favorites") return favorites.includes(derivedKey(item));
    if (activeSection === "External Data") return hasExternalData;
    return false;
  }).sort((a, b) => a.label.localeCompare(b.label) || a.id.localeCompare(b.id));
  const sections = visibleIndicatorSections(categories, derivedItems, activeSection);
  const catalogFailed = !isExternalSection && catalog === null && catalogStatus === "error";
  const loading = isExternalSection
    ? derivedItems === null
    : !catalogFailed && (catalog === null || (words.length > 0 && rows.length === 0 && derivedItems === null));
  const empty = !loading && !catalogFailed && rows.length === 0 && derivedRows.length === 0;
  return <TxDialog open onOpenChange={open => { if (!open) openOverlay(panelId, null); }} title={t("Indicators")} size="wide" footer={false}>
    <div className="chart-library">
      <TxSearch value={query} onValueChange={setQuery} placeholder={t("Search")} autoFocus />
      <div className="chart-library-body">
        <nav className="chart-library-nav" aria-label={t("Indicator categories")}>
          {sections.map(name => <TxButton key={name} variant="row" size="sm" aria-current={!words.length && activeSection === name} onClick={() => { setSection(name); setQuery(""); }}
            className={name === "Built-in" || name === "My indicators" || name === "Favorites" || name === "External Data" ? undefined : "chart-library-sub"}>
            {name === "Built-in" ? t("Built-in") : name === "Favorites" ? t("Favorites") : name === "My indicators" ? t("My indicators") : name === "External Data" ? t("External Data") : name}
          </TxButton>)}
        </nav>
        <div className="chart-library-list" role="list">
          {catalogFailed && <TxEmpty title={t("Indicator catalog is unavailable")} text={catalogError ?? undefined}
            action={<TxButton size="sm" onClick={() => void refreshCatalog(ctx, { force: true }).catch(() => undefined)}>{t("Retry")}</TxButton>} />}
          {loading && <TxEmpty title={t("Loading indicators")} />}
          {empty && <TxEmpty title={words.length ? t("Nothing matches") : activeSection === "Favorites" ? t("No favorites yet") : activeSection === "My indicators" ? t("No indicators of your own yet") : t("Nothing here")} />}
          {rows.map(entry => <div key={key(entry)} className="chart-library-row" role="listitem">
            <TxIconButton size="sm" icon="star" tone={favorites.includes(key(entry)) ? "active" : "default"}
              label={favorites.includes(key(entry)) ? t("Remove from favorites") : t("Add to favorites")} onClick={() => toggleFavorite(panelId, "indicators", key(entry))} />
            <IndicatorName entry={entry} onAdd={() => void addIndicator(ctx, store.getState().layouts[panelId].active, entry)} />
            <TxIconButton size="sm" icon="code" label={t("Source code")}
              onClick={() => { openSource(panelId, { source: entry.source, id: entry.id }); openOverlay(panelId, null); }} />
          </div>)}
          {derivedRows.map(item => <div key={derivedKey(item)} className="chart-library-row" role="listitem">
            <TxIconButton size="sm" icon="star" tone={favorites.includes(derivedKey(item)) ? "active" : "default"}
              label={favorites.includes(derivedKey(item)) ? t("Remove from favorites") : t("Add to favorites")} onClick={() => toggleFavorite(panelId, "indicators", derivedKey(item))} />
            <TxButton variant="row" size="sm" title={item.description || `${item.sourceName} · ${item.id}`}
              onClick={() => void addDerivedIndicator(ctx, store.getState().layouts[panelId].active, item)}>
              <span className="chart-library-name">{item.label}{item.unit ? ` (${item.unit})` : ""}</span>
              <span className="chart-library-meta">{derivedMetaText(item)}</span>
            </TxButton>
          </div>)}
        </div>
      </div>
    </div>
  </TxDialog>;
}
