import { t } from "../i18n";
/* The one top bar (TradingView): symbol and compare, timeframes, chart type, indicators, alert, undo and redo; layout,
   settings and snapshot on the right. Saving is the workspace's Save, not here. */
import { useCallback, useEffect, useRef, useState, type ReactNode, type WheelEvent } from "react";
import type { ModuleContext } from "@talyx/sdk";
import { formatShortcut, isMacPlatform, TxButton, TxIcon, TxIconButton, TxTooltip } from "@talyx/sdk";
import { commit, openOverlay, toggleChartLock, undo, useStore, chartAction } from "../store";
import { PRICE_PANE, type Indicator, type Pane } from "../wire";
import { TemplateMenu } from "./TemplateMenu";
import { ChartGlyph } from "../chart/icons";
import type { ChartBinding } from "../chart/binding";
import { stopChartReplay, toggleReplayPick } from "../chart/Replay";
import { Timeframes, isSubMinuteTimeframe } from "./TimeframeMenu";
import { ChartTypes } from "./ChartTypeMenu";
import { LayoutMenu } from "./LayoutMenu";
import { SnapshotMenu } from "./SnapshotMenu";

/** A bar that does not fit scrolls sideways: the wheel turns it (a touchpad's sideways swipe scrolls it natively). */
export function wheelSideways(event: WheelEvent<HTMLElement>): void {
  if (!(event.target instanceof Node) || !event.currentTarget.contains(event.target)) return;
  if (!event.deltaX) event.currentTarget.scrollLeft += event.deltaY;
}

/** Smooth horizontal overflow bar with edge scroll chevrons when controls exceed narrow/half-screen widths. */
export function ScrollableBar({
  wrapClassName,
  className,
  role,
  ariaLabel,
  children,
}: {
  wrapClassName: string;
  className: string;
  role?: string;
  ariaLabel?: string;
  children: ReactNode;
}) {
  const scrollerRef = useRef<HTMLDivElement | null>(null);
  const [overflow, setOverflow] = useState({ left: false, right: false });

  const measure = useCallback(() => {
    const el = scrollerRef.current;
    if (!el) return;
    const left = el.scrollLeft > 2;
    const right = el.scrollLeft + el.clientWidth < el.scrollWidth - 2;
    setOverflow(prev => (prev.left === left && prev.right === right ? prev : { left, right }));
  }, []);

  useEffect(() => {
    measure();
    const el = scrollerRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, [measure, children]);

  const nudge = (delta: number) => {
    scrollerRef.current?.scrollBy({ left: delta, behavior: "smooth" });
  };

  return <div className={`chart-bar-wrap ${wrapClassName}`}>
    {overflow.left && <div className="chart-bar-scroll chart-bar-scroll-left">
      <TxIconButton variant="tool" size="sm" icon="chevron" label={t("Scroll toolbar left")} onClick={() => nudge(-180)} />
    </div>}
    <div ref={scrollerRef} className={className} role={role} aria-label={ariaLabel} onWheel={wheelSideways} onScroll={measure}>
      {children}
    </div>
    {overflow.right && <div className="chart-bar-scroll chart-bar-scroll-right">
      <TxIconButton variant="tool" size="sm" icon="chevron" label={t("Scroll toolbar right")} onClick={() => nudge(180)} />
    </div>}
  </div>;
}

/** Only futures and perpetual/swap contracts carry distinct Last / Mark / Index price bases. */
export function supportsPriceBasis(instrument: { marketType?: string | null }): boolean {
  const mt = (instrument.marketType ?? "").toLowerCase();
  return mt === "swap" || mt === "future" || mt === "perpetual";
}

export function TopBar({ ctx, panelId, chartId, binding }: { ctx: ModuleContext; panelId: string; chartId: string; binding: () => ChartBinding | undefined }) {
  const chart = useStore(state => state.charts[chartId]?.chart);
  const replaying = useStore(state => Boolean(state.charts[chartId]?.replay?.active));
  const picking = useStore(state => state.ui[panelId]?.replayPick === chartId);
  const locked = useStore(state => Boolean(state.layouts[panelId]?.lockedCharts?.[chartId]));
  if (!chart) return <div className="chart-bar-wrap chart-topbar-wrap"><div className="chart-topbar" /></div>;
  const { document } = chart;
  const step = (redo: boolean) => chartAction(chartId, () => undo(ctx, chartId, redo));
  return <ScrollableBar wrapClassName="chart-topbar-wrap" className="chart-topbar" role="toolbar" ariaLabel={t("Chart")}>
    <TxButton variant="tool" size="sm" className="chart-tb-symbol" onClick={() => openOverlay(panelId, { kind: "symbol", mode: "symbol", query: "" })}>
      <TxIcon name="search" />{document.instrument.displaySymbol}
    </TxButton>
    <TxIconButton variant="tool" size="sm" icon="plus" label={t("Compare or add symbol")} onClick={() => openOverlay(panelId, { kind: "symbol", mode: "compare", query: "" })} />
    <span className="chart-tb-divider" />
    <Timeframes ctx={ctx} panelId={panelId} chartId={chartId} current={document.series.timeframe!} />
    {supportsPriceBasis(document.instrument) && <>
      <span className="chart-tb-divider" />
      <div className="chart-basis-group" role="group" aria-label={t("Price basis")}>
        {(["last", "mark", "index"] as const).map(basis => (
          <TxButton key={basis} variant="tool" size="sm" aria-pressed={(document.series.priceBasis ?? "last") === basis}
            onClick={() => {
              const fallbackMinute = basis !== "last" && isSubMinuteTimeframe(document.series.timeframe ?? "");
              void commit(ctx, chartId, [{ type: "selection.set", priceBasis: basis, ...(fallbackMinute ? { timeframe: "1m" } : {}) }]);
            }}>
            {basis === "last" ? t("Last") : basis === "mark" ? t("Mark") : t("Index")}
          </TxButton>
        ))}
      </div>
    </>}
    <span className="chart-tb-divider" />
    <ChartTypes ctx={ctx} panelId={panelId} chartId={chartId} current={document.chartType} />
    <span className="chart-tb-divider" />
    <TxButton variant="tool" size="sm" onClick={() => openOverlay(panelId, { kind: "indicators" })}><TxIcon name="function" />{t("Indicators")}</TxButton>
    {/* An indicator template is the chart's indicators with their panes; applying one replaces the chart's. */}
    <TemplateMenu ctx={ctx} chartId={chartId} kind="indicators" tool={t("Indicator templates")}
      content={() => ({ indicators: document.indicators, panes: document.panes.filter(pane => pane.id !== PRICE_PANE) })}
      apply={content => void commit(ctx, chartId, [{ type: "indicators.replace", indicators: content.indicators as Indicator[],
        panes: [...document.panes.filter(pane => pane.id === PRICE_PANE), ...content.panes as Pane[]] }])} />
    <span className="chart-tb-divider" />
    <TxButton variant="tool" size="sm" onClick={() => openOverlay(panelId, { kind: "alert", chartId })}><TxIcon name="bell" />{t("Alert")}</TxButton>
    <TxButton variant="tool" size="sm" aria-pressed={replaying || picking}
      onClick={() => {
        if (replaying) {
          void stopChartReplay(ctx, chartId);
        } else {
          toggleReplayPick(panelId, chartId);
        }
      }}><ChartGlyph name="replay" />{t("Replay")}</TxButton>
    <span className="chart-tb-divider" />
    <TxTooltip label={t("Undo ({shortcut})", { shortcut: formatShortcut("Ctrl+Z") })}><TxIconButton variant="tool" size="sm" icon="undo" label={t("Undo")} disabled={!chart.canUndo} onClick={() => void step(false)} /></TxTooltip>
    <TxTooltip label={t("Redo ({shortcut})", { shortcut: formatShortcut(isMacPlatform() ? "Ctrl+Shift+Z" : "Ctrl+Y") })}><TxIconButton variant="tool" size="sm" icon="redo" label={t("Redo")} disabled={!chart.canRedo} onClick={() => void step(true)} /></TxTooltip>
    <span className="chart-tb-spacer" />
    <TxTooltip label={locked ? t("Unlock active chart (allow symbol jumps)") : t("Lock active chart (prevent symbol jumps)")}>
      <TxButton variant="tool" size="sm" aria-label={locked ? t("Unlock active chart") : t("Lock active chart")} aria-pressed={locked}
        onClick={() => toggleChartLock(panelId, chartId)}>
        {locked ? <TxIcon name="lock" /> : <ChartGlyph name="unlock" />}
      </TxButton>
    </TxTooltip>
    <LayoutMenu ctx={ctx} panelId={panelId} />
    <TxIconButton variant="tool" size="sm" icon="settings" label={t("Settings")} onClick={() => openOverlay(panelId, { kind: "settings", chartId })} />
    <SnapshotMenu ctx={ctx} chartId={chartId} binding={binding} name={document.instrument.displaySymbol} />
  </ScrollableBar>;
}
