import { indicatorDisplayName, indicatorLabel } from "../indicatorText";
import { t } from "../i18n";
/* TradingView's status line: symbol, timeframe and exchange with the market state, OHLC and the change under the pointer;
   one row per indicator (name, inputs, values) with show/hide, settings, source code and remove on hover. Data state only when not live. */
import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { useFeedVersion } from "./feedVersion";
import { TxButton, TxCheckbox, TxField, TxIconButton, TxInput, TxMenu, TxPopover, TxSelect, type ModuleContext, type Platform } from "@talyx/sdk";
import type { PaneRect } from "../engine/paneLayout";
import { formatCompact, formatPrice, formatValue, shownFormat } from "../engine/precision";
import { pineColor, scriptColor } from "../engine/pinePrimitives";
import type { PineMeta } from "../engine/indicatorView";
import { findSignalChannel } from "../signalChannels";
import { commit, executeChartRemedy, openSource, refreshChart, removeComparison, retryChart, retryIndicator, shownZone, useStore, type ChartEntry } from "../store";
import { PRICE_PANE, type CatalogEntry, type Comparison, type FootprintSettings, type Indicator, type IndicatorInput, type PlotStyle, type ProblemRemedy, type Scalar } from "../wire";
import { comparisonColor } from "../engine/theme";
import { wallClock } from "../engine/timeZone";
import { isDailyOrLonger, isSubMinuteTimeframe, timeframeLabel } from "./timeframes";
import { getHistoryNotice, subscribeHistoryNotice } from "./bindingHistory";

function quietLabel(state: string | undefined, delayMinutes?: number | null) {
  switch (state) {
    case "recovering": return t("Reconnecting…");
    case "history_only": return t("History only");
    case "market_closed": return t("Closed");
    case "delayed": return delayMinutes ? t("Delayed {n} min", { n: delayMinutes }) : "";
    default: return "";
  }
}

function connectionLabel(state: string | undefined, delayMinutes?: number | null) {
  switch (state) {
    case "live": return t("Live");
    case "delayed": return delayMinutes ? t("Delayed {n} min", { n: delayMinutes }) : t("Delayed");
    case "connecting": return t("Connecting…");
    case "recovering": return t("Reconnecting…");
    case "history_only": return t("History only");
    case "market_closed": return t("Closed");
    case "failed": return t("Failed");
    default: return t("Connecting…");
  }
}

/** Format instrument title cleanly, guarding against empty strings or upstream encoding mojibake while keeping code + localized name visible. */
export function formatInstrumentTitle(instrument: { name?: string | null; displaySymbol: string }): string {
  const raw = (instrument.name ?? "").trim();
  const display = instrument.displaySymbol;
  if (!raw || raw === display) return display;
  if (/[\u0000-\u001f\uFFFD]/.test(raw) || /^\?+$/.test(raw) || /[\u00C0-\u00FF]{3,}/.test(raw)) {
    return display;
  }
  if (/^\d{4,6}\.[A-Z]{2}$/.test(display) && !raw.includes(display)) {
    return `${raw} (${display})`;
  }
  return raw;
}

const two = (v: number) => (v < 10 ? "0" : "") + v;

/** Format a loaded bar range cleanly: dates for daily+, HH:MM for intraday, and HH:MM:SS for sub-minute timeframes. */
export function formatBarsRange(firstMs: number, lastMs: number, timeframe: string, zone = "UTC"): string {
  const daily = isDailyOrLonger(timeframe);
  const subMinute = isSubMinuteTimeframe(timeframe);
  const fmt = (ms: number) => {
    const w = wallClock(zone, ms);
    const d = `${w.getUTCFullYear()}-${two(w.getUTCMonth() + 1)}-${two(w.getUTCDate())}`;
    if (daily) return { d, t: "" };
    const hm = `${two(w.getUTCHours())}:${two(w.getUTCMinutes())}`;
    return { d, t: subMinute ? `${hm}:${two(w.getUTCSeconds())}` : hm };
  };
  const a = fmt(firstMs), b = fmt(lastMs);
  if (daily) return `${a.d} – ${b.d}`;
  if (a.d === b.d) return `${a.d} ${a.t} – ${b.t}`;
  return `${a.d} ${a.t} – ${b.d} ${b.t}`;
}

/** Subscribe only to structural feed flags (hasBars, liveOnly) so Legend chrome never re-renders per tick or hover. */
function useFeedStructure(entry: ChartEntry | undefined): { hasBars: boolean; liveOnly: boolean } {
  const feed = entry?.feed;
  const [meta, setMeta] = useState(() => ({
    hasBars: (feed?.bars.time.length ?? 0) > 0,
    liveOnly: feed?.liveOnly ?? false,
  }));
  useEffect(() => {
    if (!feed) return;
    const sync = () => {
      const nextHasBars = feed.bars.time.length > 0;
      const nextLiveOnly = feed.liveOnly;
      setMeta(prev => (prev.hasBars === nextHasBars && prev.liveOnly === nextLiveOnly ? prev : { hasBars: nextHasBars, liveOnly: nextLiveOnly }));
    };
    sync();
    return feed.listen(event => { if (event.kind === "bars") sync(); });
  }, [feed]);
  return meta;
}

/** Subscribe only to an indicator's generic inline status & remedy so Legend chrome never re-renders per tick or hover. */
function useIndicatorStatus(
  entry: ChartEntry | undefined,
  indicatorId: string,
): { statusText: string | null; statusDetail: string | null; remedy: ProblemRemedy | null } {
  const feed = entry?.feed;
  const read = () => {
    const data = feed?.indicators.get(indicatorId);
    return {
      statusText: data?.statusText ?? null,
      statusDetail: data?.statusDetail ?? null,
      remedy: data?.remedy ?? null,
    };
  };
  const [status, setStatus] = useState(read);
  useEffect(() => {
    setStatus(read());
    if (!feed) return;
    return feed.listen(event => {
      if ((event.kind === "indicator" && event.id === indicatorId) || (event.kind === "bars" && event.replace)) {
        const next = read();
        setStatus(prev => (
          prev.statusText === next.statusText
          && prev.statusDetail === next.statusDetail
          && prev.remedy === next.remedy
            ? prev
            : next
        ));
      }
    });
  }, [feed, indicatorId]);
  return status;
}

function ConnectionPopoverBody({ ctx, chartId, entry, issue, remedy, remedyBusy, runRemedy, stalled, onClose }: {
  ctx: ModuleContext; chartId: string; entry: ChartEntry; issue: string;
  remedy: ProblemRemedy | null; remedyBusy: boolean; runRemedy(item: ProblemRemedy): void;
  stalled: boolean; onClose(): void;
}) {
  useFeedVersion(entry);
  const { document } = entry.chart!, feed = entry.feed, bars = feed.bars, status = entry.status;
  const count = bars.time.length;
  const historyNotice = useSyncExternalStore(subscribeHistoryNotice, () => getHistoryNotice(chartId));
  const lastUpdate = feed.lastReceivedAt;
  const rangeText = count > 0
    ? formatBarsRange(bars.time[0], bars.time[count - 1], document.series.timeframe!, shownZone(entry))
    : "—";
  const canRetry = status?.state === "failed" || stalled || (count === 0 && Boolean(status?.problem));
  const canRefresh = !canRetry && !entry.replay?.active;
  return <div className="chart-conn-pop">
    <div className="chart-conn-row"><span>{t("Status")}</span><span>{connectionLabel(status?.state, status?.delayMinutes)}</span></div>
    <div className="chart-conn-row"><span>{t("Source")}</span><span>{document.instrument.venueName ?? document.instrument.venueId}</span></div>
    <div className="chart-conn-row"><span>{t("Symbol")}</span><span>{document.instrument.displaySymbol} · {timeframeLabel(document.series.timeframe!)}</span></div>
    <div className="chart-conn-row"><span>{t("Bars")}</span><span>{count.toLocaleString()} ({rangeText})</span></div>
    {lastUpdate && <div className="chart-conn-row"><span>{t("Last update")}</span><span>{new Date(lastUpdate).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false })}</span></div>}
    {feed.liveOnly && !issue && <div className="chart-conn-hint">{historyNotice ?? t("Live only · full history available after daily archive")}</div>}
    {issue && <div className="chart-conn-issue">{issue}</div>}
    {(remedy || canRetry || canRefresh) && <div className="chart-conn-actions">
      {remedy && <TxButton size="sm" variant="primary" loading={remedyBusy} onClick={() => runRemedy(remedy)}>{remedy.label}</TxButton>}
      {canRetry && <TxButton size="sm" onClick={() => { onClose(); retryChart(ctx, chartId); }}>{t("Retry")}</TxButton>}
      {canRefresh && <TxButton size="sm" onClick={() => { onClose(); refreshChart(ctx, chartId); }}>{t("Refresh")}</TxButton>}
    </div>}
  </div>;
}

function MainBarReadout({ chartId, entry, showOhlc, showChange, showVolume, isCfd }: {
  chartId: string; entry: ChartEntry; showOhlc: boolean; showChange: boolean; showVolume: boolean; isCfd: boolean;
}) {
  const hoverIndex = useStore(state => state.hoverByChart[chartId] ?? null);
  useFeedVersion(entry);
  const feed = entry.feed, bars = feed.bars, count = bars.time.length;
  const index = hoverIndex !== null && hoverIndex < count ? hoverIndex : count - 1;
  if (index < 0) return null;
  const precision = shownFormat(feed.priceFormat, entry.chart!.document.display.precision).precision;
  const up = bars.close[index] >= bars.open[index];
  const previous = index > 0 ? bars.close[index - 1] : null;
  const change = previous !== null ? bars.close[index] - previous : null;
  return <>
    {showOhlc && <span className="chart-legend-values" data-direction={up ? "up" : "down"}>
      <span><span className="chart-legend-key">{t("O")}</span>{formatPrice(bars.open[index], precision)}</span>
      <span><span className="chart-legend-key">{t("H")}</span>{formatPrice(bars.high[index], precision)}</span>
      <span><span className="chart-legend-key">{t("L")}</span>{formatPrice(bars.low[index], precision)}</span>
      <span><span className="chart-legend-key">{t("C")}</span>{formatPrice(bars.close[index], precision)}</span>
    </span>}
    {showChange && change !== null && <span className="chart-legend-values" data-direction={up ? "up" : "down"}>{change >= 0 ? "+" : ""}{formatPrice(change, precision)} ({change >= 0 ? "+" : ""}{(change / previous! * 100).toFixed(2)}%)</span>}
    {showVolume && bars.volume[index] !== null && <span className="chart-legend-values"><span className="chart-legend-key">{isCfd ? t("Tick volume") : t("Vol")}</span>{formatCompact(bars.volume[index]!)}</span>}
  </>;
}

const LEGEND_HOVER_GRACE_MS = 250;

/** Keeps a legend row's hover state open briefly after pointer leave while switching immediately to another row. */
function useHoverGrace(delayMs = LEGEND_HOVER_GRACE_MS) {
  const [hovered, setHovered] = useState<string | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => () => {
    if (timer.current !== null) clearTimeout(timer.current);
  }, []);
  const enter = (key: string) => {
    if (timer.current !== null) { clearTimeout(timer.current); timer.current = null; }
    setHovered(key);
  };
  const leave = (key: string) => {
    if (timer.current !== null) clearTimeout(timer.current);
    timer.current = setTimeout(() => {
      timer.current = null;
      setHovered(cur => (cur === key ? null : cur));
    }, delayMs);
  };
  return {
    rowProps: (key: string) => ({
      hovered: hovered === key,
      onPointerEnter: () => enter(key),
      onPointerLeave: () => leave(key),
    }),
  };
}

export function Legend({ ctx, panelId, chartId, onIndicatorSettings, rects }: { ctx: ModuleContext; panelId: string; chartId: string; onIndicatorSettings(id: string): void; rects: Map<string, PaneRect> }) {
  const entry = useStore(state => state.charts[chartId]);
  const catalog = useStore(state => state.catalog);
  const hoverGrace = useHoverGrace();
  const [expanded, setExpanded] = useState(false);
  const [collapsed, setCollapsed] = useState(false);
  const [infoOpen, setInfoOpen] = useState(false);
  const [fpOpen, setFpOpen] = useState(false);
  const [remedyBusy, setRemedyBusy] = useState(false);
  const { hasBars, liveOnly } = useFeedStructure(entry);
  const historyNotice = useSyncExternalStore(subscribeHistoryNotice, () => getHistoryNotice(chartId));
  const status = entry?.status;
  const quiet = quietLabel(status?.state, status?.delayMinutes);
  const [shown, show] = useState("");
  const [stalled, stall] = useState(false);
  const connecting = status?.state === "connecting" || status?.state === "recovering";
  const seriesKey = entry?.chart?.document.series.seriesId;
  useEffect(() => {
    setInfoOpen(false);
    setFpOpen(false);
    setExpanded(false);
  }, [seriesKey]);
  useEffect(() => {
    show("");
    stall(false);
    if (!quiet && !connecting) return;
    const age = Date.now() - status!.since;
    const timers: ReturnType<typeof setTimeout>[] = [];
    if (quiet) timers.push(setTimeout(() => show(quiet), Math.max(0, 3000 - age)));
    // Still not live after 30 s (even when cached bars are shown): most likely the network or proxy, which the user can act on.
    if (connecting) timers.push(setTimeout(() => stall(true), Math.max(0, 30_000 - age)));
    return () => timers.forEach(clearTimeout);
  }, [quiet, connecting, status?.since]);
  if (!entry?.chart) return null;
  const { document } = entry.chart, feed = entry.feed;
  // Chart settings › Status line: each part is shown unless turned off.
  const shows = { title: true, ohlc: true, change: true, volume: true, indicatorArguments: true, indicatorValues: true, ...document.display.statusLine };
  const problem = status?.problem;
  const remedy = problem?.remedy ?? entry.errorRemedy ?? null;
  const runRemedy = (item: ProblemRemedy) => {
    void executeChartRemedy(ctx, panelId, chartId, item, {
      fromStreamProblem: Boolean(problem?.remedy),
      onBeforeOverlay: () => setInfoOpen(false),
      onActionSettled: ok => { if (ok) setInfoOpen(false); },
      onBusyChange: setRemedyBusy,
    });
  };
  // A series that stopped or stalled always says why, even when cached historical bars are already on screen.
  const healthy = status?.state === "live" || status?.state === "delayed" || status?.state === "history_only" || status?.state === "market_closed";
  const sourceFailure = problem && (
    status?.state === "failed"
    || status?.state === "recovering"
    || !hasBars
    || problem.program
    || problem.remedy
    || (!healthy && stalled)
  ) ? problem : null;
  const unreachable = !healthy && stalled && connecting ? t("Can't reach {Source}. Check your network or proxy.", { Source: document.instrument.venueName ?? document.instrument.venueId }) : "";
  const preserveError = Boolean(entry.errorRemedy || entry.errorCode === "payment_required" || entry.errorCode === "cost_exceeded");
  const entryErrorText = entry.error ? (preserveError ? entry.error : t("That didn't go through")) : "";
  const issue = sourceFailure?.message || unreachable || entryErrorText;
  const details = [...new Set([sourceFailure?.message, entryErrorText, shown === quiet && quiet].filter(Boolean))];
  const more = details.length > 1 ? <TxButton variant="quiet" size="sm" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>+{details.length - 1}</TxButton> : null;
  const lastUpdate = feed.lastReceivedAt;
  const hover = status?.state === "recovering" && lastUpdate
    ? t.c("last update", "{time}", { time: new Date(lastUpdate).toLocaleTimeString([], {hour:"2-digit", minute:"2-digit", hour12:false}) })
    : undefined;
  const isCfd = document.instrument.marketType === "cfd";
  const isCn = (document.instrument.venueId ?? "").toUpperCase() === "CN";
  const isFootprint = document.chartType === "footprint";
  const fpSettings: FootprintSettings = document.display.footprint ?? {};
  const updateFootprint = (patch: Partial<FootprintSettings>) =>
    void commit(ctx, chartId, [{ type: "display.update", patch: { footprint: { ...fpSettings, ...patch } } }]);
  const row = (indicator: Indicator) => <IndicatorRow key={indicator.id} ctx={ctx} panelId={panelId} chartId={chartId} entry={entry} indicator={indicator}
    arguments={shows.indicatorArguments} values={shows.indicatorValues} isCfd={isCfd}
    definition={catalog?.find(item => item.source === indicator.definition.source && item.id === indicator.definition.id)} onSettings={() => onIndicatorSettings(indicator.id)}
    {...hoverGrace.rowProps(`ind:${indicator.id}`)} />;
  // TradingView: an indicator in its own pane has its legend at that pane's top left; clip to each pane's height.
  const panes = document.panes.filter(pane => pane.id !== PRICE_PANE && rects.has(pane.id));
  const mainRect = rects.get(PRICE_PANE);
  const hasVolumeIndicator = document.indicators.some(ind => ind.visible && ind.definition.source === "builtin" && ind.definition.id === "volume");
  return <>{panes.map(pane => {
    const rect = rects.get(pane.id)!;
    const paneIndicators = document.indicators.filter(indicator => indicator.paneId === pane.id);
    return <div key={pane.id} className="chart-legend chart-pane-legend"
      style={{ top: `calc(${rect.top}px + var(--tx-space-1-half))`, maxHeight: `${Math.max(30, rect.height - 12)}px` }}>
      {paneIndicators.map(row)}
    </div>;
  })}<div className="chart-legend"
    style={{ top: `calc(${mainRect?.top ?? 0}px + var(--tx-space-1-half))`, maxHeight: mainRect ? `${Math.max(32, mainRect.height - 12)}px` : undefined }}>
    {/* One line; parts that don't fit wrap onto the hidden second line, the last first: volume, change, OHLC, then the title shortens. */}
    <div className="chart-legend-row chart-legend-main chart-legend-fit">
      <span className="chart-legend-head">
        {shows.title && <TxPopover open={infoOpen} onOpenChange={setInfoOpen} label={t("Data & connection")}
          trigger={<TxButton variant="quiet" size="sm" className="chart-legend-title chart-legend-title-btn">
            {formatInstrumentTitle(document.instrument)} · {timeframeLabel(document.series.timeframe!)} · {(document.instrument.venueName ?? document.instrument.venueId)}
          </TxButton>}>
          {infoOpen && <ConnectionPopoverBody ctx={ctx} chartId={chartId} entry={entry} issue={issue} remedy={remedy} remedyBusy={remedyBusy} runRemedy={runRemedy} stalled={stalled} onClose={() => setInfoOpen(false)} />}
        </TxPopover>}
        {(document.series.priceBasis === "mark" || document.series.priceBasis === "index") && (
          <span className="chart-basis-tag">{document.series.priceBasis === "mark" ? t("Mark") : t("Index")}</span>
        )}
        {isFootprint && <TxPopover open={fpOpen} onOpenChange={setFpOpen} label={t("Footprint settings")}
          trigger={<TxIconButton size="sm" icon="settings" label={t("Footprint settings")} />}>
          <div className="chart-form chart-fp-pop">
            <TxField label={t("Data source")} layout="inline">
              <TxSelect aria-label={t("Data source")} value={fpSettings.mode ?? "auto"}
                onChange={e => updateFootprint({ mode: e.target.value as FootprintSettings["mode"] })}>
                <option value="auto">{t("Auto")}</option>
                <option value="trades">{t("Real trades only")}</option>
              </TxSelect>
            </TxField>
            <TxField label={t("Cells")} layout="inline">
              <TxSelect aria-label={t("Cells")} value={fpSettings.cluster ?? "bidAsk"}
                onChange={e => updateFootprint({ cluster: e.target.value as FootprintSettings["cluster"] })}>
                <option value="bidAsk">{isCn ? t("At bid × at ask") : t("Bid × ask")}</option>
                <option value="delta">{t("Delta")}</option>
                <option value="profile">{t("Volume profile")}</option>
                <option value="deltaProfile">{t("Delta profile")}</option>
              </TxSelect>
            </TxField>
            <TxField label={t("Price step")} layout="inline">
              <TxInput aria-label={t("Price step")} type="number" min="0" step="any" placeholder={t("Auto")}
                value={fpSettings.step ?? ""}
                onChange={e => {
                  const v = Number(e.target.value);
                  updateFootprint({ step: e.target.value === "" || !Number.isFinite(v) || v <= 0 ? null : v });
                }} />
            </TxField>
            <TxCheckbox label={t("Show OHLC bar")} checked={fpSettings.showCandle !== false}
              onCheckedChange={showCandle => updateFootprint({ showCandle })} />
            <TxCheckbox label={t("Point of control")} checked={fpSettings.poc !== false}
              onCheckedChange={poc => updateFootprint({ poc })} />
            <TxCheckbox label={t("Stacked imbalance")} checked={fpSettings.stacked !== false}
              onCheckedChange={stacked => updateFootprint({ stacked })} />
            {fpSettings.stacked !== false && <>
              <TxField label={t("Imbalance ratio")} layout="inline">
                <TxInput aria-label={t("Imbalance ratio")} type="number" min="1.1" max="50" step="0.5"
                  value={fpSettings.imbalanceRatio ?? 3}
                  onChange={e => {
                    const v = Number(e.target.value);
                    if (Number.isFinite(v) && v >= 1.1) updateFootprint({ imbalanceRatio: v });
                  }} />
              </TxField>
              <TxField label={t("Stacked levels")} layout="inline">
                <TxInput aria-label={t("Stacked levels")} type="number" min="2" max="20" step="1"
                  value={fpSettings.minImbalanceRun ?? 3}
                  onChange={e => {
                    const v = Math.round(Number(e.target.value));
                    if (Number.isFinite(v) && v >= 2) updateFootprint({ minImbalanceRun: v });
                  }} />
              </TxField>
            </>}
          </div>
        </TxPopover>}
        <span className="chart-legend-refresh" data-always={Boolean(issue || stalled || status?.state === "failed" || status?.state === "recovering") || undefined}>
          <TxIconButton size="sm" icon="refresh" label={t("Refresh chart")} onClick={() => refreshChart(ctx, chartId)} />
        </span>
        {/* Not live while it looks live (reconnecting, delayed): orange; a closed market or history only: grey. */}
        {!issue && shown && shown === quiet && <span className={status?.state === "market_closed" || status?.state === "history_only" ? "chart-muted" : "chart-data-stale"} title={hover}>{quiet}</span>}
        {!issue && liveOnly && (!shown || shown !== quiet) && <span className="chart-muted" title={historyNotice ?? t("Live only · full history available after daily archive")}>{t("Live only")}</span>}
      </span>
      <MainBarReadout chartId={chartId} entry={entry} showOhlc={shows.ohlc} showChange={shows.change} showVolume={shows.volume && !hasVolumeIndicator} isCfd={isCfd} />
    </div>
    {isFootprint && entry.footprintDegraded === "zoom" && <div className="chart-legend-row chart-muted chart-fp-note">{t("Zoom in to show footprint numbers")}</div>}
    {isFootprint && entry.footprintLoading && entry.footprintDegraded !== "zoom" && <div className="chart-legend-row chart-muted chart-fp-note">{t("Loading…")}</div>}
    {isFootprint && !entry.footprintLoading && entry.footprintDegraded === "no_trades" && <div className="chart-legend-row chart-muted chart-fp-note">
      {(fpSettings.mode ?? "auto") === "trades" ? t("No tick data — switch to Auto or download ticks") : t("No footprint data for this timeframe")}
    </div>}
    {issue && <div className="chart-legend-row chart-data-state" data-state="failed" role="alert" title={[sourceFailure?.status && ("HTTP " + sourceFailure.status), entry.error].filter(Boolean).join("\n") || undefined}>
      <span>{issue}</span>
      {remedy
        ? <TxButton variant="quiet" size="sm" loading={remedyBusy} onClick={() => runRemedy(remedy)}>{remedy.label}</TxButton>
        : sourceFailure && (sourceFailure.code === "unauthorized" || sourceFailure.status === 402)
          ? <TxButton variant="quiet" size="sm" onClick={() => ctx.platform.settings.open("market.sources")}>{t("Data sources")}</TxButton>
          : !sourceFailure?.program && !["not_found", "unsupported"].includes(sourceFailure?.code ?? "") &&
            <TxButton variant="quiet" size="sm" onClick={() => !sourceFailure && !unreachable && entry.retryOperation ? entry.retryOperation() : retryChart(ctx, chartId)}>{t("Retry")}</TxButton>}
      {more}
    </div>}
    {expanded && more && <div className="chart-data-state">{details.slice(1).map((text, i) => <div key={i}>{text}</div>)}</div>}
    {document.comparisons.map((comparison, at) => <ComparisonRow key={comparison.id} ctx={ctx} chartId={chartId} entry={entry} comparison={comparison} color={comparison.color ?? comparisonColor(at)} {...hoverGrace.rowProps(`cmp:${comparison.id}`)} />)}
    {!collapsed && document.indicators.filter(indicator => indicator.paneId === PRICE_PANE).map(row)}
    {document.indicators.some(indicator => indicator.paneId === PRICE_PANE) && <TxIconButton size="sm" className="chart-legend-toggle" label={collapsed ? t("Show indicator legend") : t("Hide indicator legend")}
      icon={collapsed ? "chevron-down" : "chevron"} onClick={() => setCollapsed(!collapsed)} />}
  </div></>;
}

function ComparisonValue({ chartId, entry, comparisonId, color }: { chartId: string; entry: ChartEntry; comparisonId: string; color: string }) {
  const hoverIndex = useStore(state => state.hoverByChart[chartId] ?? null);
  useFeedVersion(entry);
  const count = entry.feed.bars.time.length;
  const index = hoverIndex !== null && hoverIndex < count ? hoverIndex : count - 1;
  const data = entry.feed.comparisons.get(comparisonId);
  if (!data || index < 0) return null;
  const value = data.value[index];
  return <span className="chart-legend-values"><span style={{ color }}>{value === null || value === undefined ? "∅" : formatPrice(value, data.priceFormat.precision)}</span></span>;
}

/** TradingView's compare row: the symbol in its line's colour and its value under the pointer; show/hide and remove on hover. */
function ComparisonRow({ ctx, chartId, entry, comparison, color, hovered, onPointerEnter, onPointerLeave }: {
  ctx: ModuleContext; chartId: string; entry: ChartEntry; comparison: Comparison; color: string;
  hovered?: boolean; onPointerEnter?: () => void; onPointerLeave?: () => void;
}) {
  return <div className="chart-legend-row chart-legend-indicator chart-legend-fit" data-hidden={!comparison.visible}
    data-hovered={hovered ? "true" : undefined} onPointerEnter={onPointerEnter} onPointerLeave={onPointerLeave}>
    <span className="chart-legend-head"><span className="chart-legend-name" style={{ color }}>{comparison.instrument.displaySymbol}</span></span>
    <span className="chart-legend-actions">
      <TxIconButton size="sm" icon={comparison.visible ? "eye" : "eye-off"} label={comparison.visible ? t("Hide") : t("Show")} onClick={() => void commit(ctx, chartId, [{ type: "comparison.update", id: comparison.id, visible: !comparison.visible }])} />
      <TxIconButton size="sm" icon="close" label={t("Remove")} onClick={() => void removeComparison(ctx, chartId, comparison.id)} />
    </span>
    {comparison.visible && <ComparisonValue chartId={chartId} entry={entry} comparisonId={comparison.id} color={color} />}
  </div>;
}

/** Plots visible in the status-line legend: include `plot`, `candle`, and `bar`, excluding `display.none`, `display.data_window`, and hidden styles. */
export function visibleLegendPlots(
  metaList: readonly PineMeta[],
  styles: Record<string, PlotStyle>,
): PineMeta[] {
  return metaList.filter(
    meta => (meta.kind === "plot" || meta.kind === "candle" || meta.kind === "bar")
      && meta.display !== "none"
      && meta.display !== "data_window"
      && styles[meta.id]?.visible !== false,
  );
}

/** True when an indicator declares `input.signal_channel`, has no channel configured, and has no hardcoded code channels. */
export function needsSignalChannelSelection(
  indicator: Pick<Indicator, "params">,
  definition: Pick<CatalogEntry, "inputs" | "codeSignalChannels"> | undefined,
): boolean {
  if (!definition) return false;
  const channelInputs = definition.inputs.filter(input => input.type === "signal_channel");
  if (channelInputs.length === 0) return false;
  if ((definition.codeSignalChannels?.length ?? 0) > 0) return false;
  return channelInputs.every(input => {
    const raw = indicator.params[input.id] ?? input.default;
    return typeof raw !== "string" || raw.trim() === "";
  });
}

function IndicatorReadout({ chartId, entry, indicator, showValues, definition }: {
  chartId: string; entry: ChartEntry; indicator: Indicator; showValues: boolean; definition: CatalogEntry | undefined;
}) {
  const hoverIndex = useStore(state => state.hoverByChart[chartId] ?? null);
  useFeedVersion(entry);
  const data = entry.feed.indicators.get(indicator.id);
  const isDeltaOrCvd = indicator.definition.source === "builtin" && (indicator.definition.id === "cvd" || indicator.definition.id === "delta");
  const isTicksOnly = isDeltaOrCvd && indicator.params.mode === "ticks";
  const ticksOnlyMissing = isTicksOnly && indicator.visible && Boolean(
    data && (data.values[indicator.definition.id]?.some(v => v === null || v === undefined) ?? false),
  );
  const calculating = indicator.visible && (!data || (!data.received && data.meta.length === 0));
  if (calculating) return <span className="chart-muted chart-of-note">{t("Calculating…")}</span>;
  const count = entry.feed.bars.time.length;
  const index = hoverIndex !== null && hoverIndex < count ? hoverIndex : count - 1;
  const plots = visibleLegendPlots(data?.meta ?? [], indicator.styles);
  const pricePrecision = shownFormat(entry.feed.priceFormat, entry.chart!.document.display.precision).precision;
  const precision = definition?.overlay ? pricePrecision : 2;
  return <>
    {showValues && indicator.visible && index >= 0 && plots.length > 0 && <span className="chart-legend-values">{plots.map(meta => {
      const valKey = meta.kind === "plot" ? meta.id : `${meta.id} (close)`;
      const rawVal = data!.values[valKey]?.[index];
      const isBuiltinVolume = indicator.definition.source === "builtin" && indicator.definition.id === "volume" && meta.id === "volume";
      const fallbackVol = isBuiltinVolume ? entry.feed.bars.volume[index] : undefined;
      const value = rawVal !== null && rawVal !== undefined
        ? rawVal
        : (typeof fallbackVol === "number" && Number.isFinite(fallbackVol) ? fallbackVol : rawVal);
      const color = indicator.styles[meta.id]?.color ?? pineColor(scriptColor(meta.dynamic ? data!.colors[meta.id]?.[index] : undefined, meta.color)) ?? undefined;
      return <span key={meta.id} style={{ color }}>{value === null || value === undefined ? "∅" : formatValue(value, meta.format, meta.precision ?? precision)}</span>;
    })}</span>}
    {ticksOnlyMissing && <span className="chart-muted chart-of-note">{t("No ticks for historical span")}</span>}
  </>;
}

/** True when an indicator input is applicable given the current parameter values (e.g. hides `lookbackBars` when `rangeMode === "visible"`). */
export function isIndicatorInputApplicable(
  inputId: string,
  params: Record<string, Scalar>,
  inputs: readonly IndicatorInput[],
): boolean {
  if (inputId === "lookbackBars" || inputId === "lookback_bars") {
    const modeInput = inputs.find(i => i.id === "rangeMode" || i.id === "range_mode");
    if (modeInput) {
      const modeVal = params[modeInput.id] ?? modeInput.default;
      if (modeVal === "visible") return false;
    }
  }
  return true;
}

/** Format a signal_channel param for the chart legend without ever exposing internal `sig_*` ids. */
export function formatSignalChannelArg(
  raw: unknown,
  signalChannels: Record<string, Platform.SignalChannel>,
  loaded: boolean,
): string | null {
  const ref = typeof raw === "string" ? raw.trim() : "";
  if (!ref) return null;
  const channel = findSignalChannel(ref, signalChannels);
  if (channel?.name) return channel.name;
  if (!loaded) return null;
  return ref.startsWith("sig_") ? t("Deleted channel") : ref;
}

export function IndicatorRow({ ctx, panelId, chartId, entry, indicator, arguments: showArguments, values: showValues, isCfd, definition, onSettings, hovered, onPointerEnter, onPointerLeave }: {
  ctx: ModuleContext; panelId: string; chartId: string; entry: ChartEntry; indicator: Indicator; arguments: boolean; values: boolean; isCfd: boolean;
  definition: CatalogEntry | undefined; onSettings(): void;
  hovered?: boolean; onPointerEnter?: () => void; onPointerLeave?: () => void;
}) {
  const error = entry.indicatorErrors[indicator.id];
  const { statusText, statusDetail, remedy } = useIndicatorStatus(entry, indicator.id);
  const signalChannels = useStore(state => state.signalChannels);
  const signalChannelsLoaded = useStore(state => state.signalChannelsLoaded);
  const isDerived = indicator.definition.source === "derived";
  const isHeatmap = indicator.definition.source === "builtin" && indicator.definition.id === "liquidity_heatmap";
  const heatmapNote = isHeatmap && indicator.visible
    ? entry.heatmapState === "loading"
      ? t("Loading order-book depth…")
      : entry.heatmapState === "unsupported"
        ? t("No order book depth for this instrument")
        : entry.heatmapState === "daily" || entry.heatmapState === "subminute"
          ? t("Switch to a minute timeframe to view")
          : entry.heatmapState === "no_data"
            ? t("No historical order-book data for this span")
            : null
    : null;
  const inputs = isHeatmap
    ? ""
    : isDerived
      ? [
          typeof indicator.params.timeframe === "string" && indicator.params.timeframe
            ? timeframeLabel(indicator.params.timeframe)
            : null,
          typeof indicator.params.unit === "string" && indicator.params.unit
            ? indicator.params.unit
            : null,
        ].filter(Boolean).join(" · ")
      : definition?.inputs.filter(input =>
            !["source", "color", "bool", "time"].includes(input.type)
            && isIndicatorInputApplicable(input.id, indicator.params, definition.inputs),
          )
          .map(input => {
            const raw = indicator.params[input.id] ?? input.default;
            if (raw === null || raw === undefined) return null;
            if (input.type === "signal_channel") {
              return formatSignalChannelArg(raw, signalChannels, signalChannelsLoaded);
            }
            return input.type === "enum" ? indicatorLabel(indicator.definition.source, String(raw)) : raw;
          })
          .filter(value => value !== null && value !== undefined).join(" ");
  const displayName = indicator.name ?? (
    isCfd && indicator.definition.source === "builtin" && indicator.definition.id === "volume"
      ? t("Tick volume")
      : indicatorDisplayName(indicator, definition)
  );
  const doc = entry.chart!.document;
  const isSubpane = indicator.paneId !== PRICE_PANE;
  const paneIdx = isSubpane ? doc.panes.findIndex(pane => pane.id === indicator.paneId) : -1;
  const samePaneIndicators = isSubpane ? [] : doc.indicators.filter(item => item.paneId === PRICE_PANE);
  const samePaneIdx = isSubpane ? -1 : samePaneIndicators.findIndex(item => item.id === indicator.id);
  const canMoveUp = isSubpane ? paneIdx > 0 : samePaneIdx > 0;
  const canMoveDown = isSubpane ? paneIdx >= 0 && paneIdx < doc.panes.length - 1 : samePaneIdx >= 0 && samePaneIdx < samePaneIndicators.length - 1;
  const move = (direction: -1 | 1) => void commit(ctx, chartId, [
    isSubpane ? { type: "pane.move", id: indicator.paneId, direction } : { type: "indicator.reorder", id: indicator.id, direction },
  ]);
  const actions = <span className="chart-legend-actions">
    <TxIconButton size="sm" icon={indicator.visible ? "eye" : "eye-off"} label={indicator.visible ? t("Hide") : t("Show")} onClick={() => void commit(ctx, chartId, [{ type: "indicator.update", id: indicator.id, patch: { visible: !indicator.visible } }])} />
    {(!error || error.code === "signal_channel_degraded") && <TxIconButton size="sm" icon="refresh" label={t("Recalculate")} onClick={() => void retryIndicator(ctx, chartId, indicator.id)} />}
    <TxIconButton size="sm" icon="settings" label={t("Settings")} onClick={event => { if (event.detail > 0) event.currentTarget.blur(); onSettings(); }} />
    {!isDerived && <TxIconButton size="sm" icon="code" label={t("Source code")} onClick={() => openSource(panelId, indicator.definition)} />}
    <TxIconButton size="sm" icon="close" label={t("Remove")} onClick={() => void commit(ctx, chartId, [{ type: "indicator.delete", id: indicator.id }])} />
    <TxMenu label={t("More")} items={[
      { id: "duplicate", label: t("Duplicate"), icon: "copy", onSelect: () => void commit(ctx, chartId, [{ type: "indicator.duplicate", id: indicator.id }]) },
      { id: "up", label: t("Move up"), icon: "arrow-up", disabled: !canMoveUp, onSelect: () => move(-1) },
      { id: "down", label: t("Move down"), icon: "arrow-down", disabled: !canMoveDown, onSelect: () => move(1) },
    ]} trigger={<TxIconButton size="sm" icon="more" label={t("More")} />} />
  </span>;
  const isSignalDegraded = error?.code === "signal_channel_degraded";
  const selectChannelPrompt = !error && indicator.visible && needsSignalChannelSelection(indicator, definition);
  const errorNode = error
    ? error.code === "symbol_not_covered"
      ? <span className="chart-muted chart-of-note" title={error.message}>{t("No data for this symbol")}</span>
      : error.code === "worker_restarted" || isSignalDegraded
        ? <span className="chart-muted chart-of-note" title={error.message}>{error.message}</span>
        : error.code === "source_disabled"
          ? <span className="chart-legend-error-wrap">
              <span className="chart-legend-error" title={error.message}>{t("Provider module disabled")}</span>
              <TxIconButton size="sm" icon="refresh" label={t("Recalculate")} onClick={() => void retryIndicator(ctx, chartId, indicator.id)} />
            </span>
          : error.code === "source_uninstalled"
            ? <span className="chart-legend-error-wrap">
                <span className="chart-legend-error" title={error.message}>{t("Provider module not installed")}</span>
              </span>
            : <span className="chart-legend-error-wrap">
                <span className="chart-legend-error" title={error.message}>{error.message}</span>
                <TxIconButton size="sm" icon="refresh" label={t("Recalculate")} onClick={() => void retryIndicator(ctx, chartId, indicator.id)} />
              </span>
    : null;
  const actionsAfterError = Boolean(errorNode && !isSignalDegraded);
  // TradingView: actions appear after the name on hover; when an error is shown, place actions to the right of the error so hover never shifts the error/refresh button.
  return <div className="chart-legend-row chart-legend-indicator chart-legend-fit" data-hidden={!indicator.visible}
    data-hovered={hovered ? "true" : undefined} onPointerEnter={onPointerEnter} onPointerLeave={onPointerLeave}>
    <span className="chart-legend-head">
      <span className="chart-legend-name">{displayName}{showArguments && inputs ? ` ${inputs}` : ""}</span>
    </span>
    {!actionsAfterError && actions}
    {selectChannelPrompt && <TxButton variant="quiet" size="sm" className="chart-legend-signal-prompt" onClick={onSettings}>{t("Select channel")}</TxButton>}
    {(!error || isSignalDegraded) && (isHeatmap
      ? (heatmapNote ? <span className="chart-muted chart-of-note">{heatmapNote}</span> : null)
      : <IndicatorReadout chartId={chartId} entry={entry} indicator={indicator} showValues={showValues} definition={definition} />)}
    {!error && indicator.visible && statusText && (
      <span className="chart-muted chart-of-note" title={statusDetail ?? undefined}>{statusText}</span>
    )}
    {!error && indicator.visible && statusText && remedy && (
      <TxButton variant="quiet" size="sm" className="chart-legend-signal-prompt"
        onClick={() => void executeChartRemedy(ctx, panelId, chartId, remedy, { skipRetry: true })}>
        {remedy.label}
      </TxButton>
    )}
    {errorNode}
    {actionsAfterError && actions}
  </div>;
}

