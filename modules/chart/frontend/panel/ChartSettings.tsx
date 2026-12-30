import { t } from "../i18n";
/* Chart settings (TradingView): a small dialog that leaves the chart undimmed, pages listed on the left, labels on the left
   and controls on the right; every change shows on the chart at once, Cancel puts the chart's display back. The settings
   live in the chart's display (the backend stores it and never reads it); a chart template keeps them under a name. */
import { useRef, useState } from "react";
import { TxButton, TxCheckbox, TxColorInput, TxDialog, TxField, TxSelect, type ModuleContext } from "@talyx/sdk";
import { commit, openOverlay, setUi, timeZoneSyncPeersOf, useStore, type PanelUi } from "../store";
import { DocumentInput } from "./DocumentField";
import { clampMagnetRange, MAX_MAGNET_RANGE } from "../drawings/magnet";
import { TemplateMenu } from "./TemplateMenu";
import { chartColors, chartColorsWith } from "../engine/theme";
import { isEquityEventsAssetClass, isMacroEventsEnabled } from "../engine/eventMarksPrimitive";
import type { Appearance, Display } from "../wire";
import { ZONES } from "./BottomBar";

type Page = "symbol" | "status" | "scales" | "magnet" | "canvas" | "events" | "trades" | "alerts";
const PAGES: { id: Page; label: string }[] = [
  { id: "symbol", label: t("Symbol") }, { id: "status", label: t("Status line") }, { id: "scales", label: t("Scales and lines") },
  { id: "magnet", label: t("Magnet") }, { id: "canvas", label: t("Canvas") }, { id: "events", label: t("Events") },
  { id: "trades", label: t("Trade markers") }, { id: "alerts", label: t("Alerts") },
];
/** A typed magnet range: an empty field is ignored, anything else is kept within 0–500 px (never NaN). */
function typedMagnetRange(text: string): number | null {
  return text.trim() === "" ? null : clampMagnetRange(Number(text));
}
/** What a chart template keeps (matching backend write_template): display.drawingDefaults is deliberately excluded. */
const TEMPLATE_KEYS = ["appearance", "precision", "scales", "statusLine", "alertLine", "footprint", "events", "tradeMarkers", "keepCenterOnTimeframe"] as const;

export function ChartSettings({ ctx, panelId, chartId }: { ctx: ModuleContext; panelId: string; chartId: string }) {
  const document = useStore(state => state.charts[chartId]?.chart?.document);
  const ui = useStore(state => state.ui[panelId]);
  const display = document?.display;
  const original = useRef(display);
  const originalMagnet = useRef(ui ? { weakRange: ui.weakRange, strongRange: ui.strongRange } : null);
  const [page, setPage] = useState<Page>("symbol");
  const close = () => openOverlay(panelId, null);
  if (!display || !document || !ui) return null;
  const update = (patch: Partial<Display>) => {
    void commit(ctx, chartId, [{ type: "display.update", patch }]);
    if (patch.timeZone !== undefined) {
      for (const peerId of timeZoneSyncPeersOf(chartId)) {
        void commit(ctx, peerId, [{ type: "display.update", patch: { timeZone: patch.timeZone } }]);
      }
    }
  };
  const setAnchor = (adjustmentAnchor: "latest" | "earliest") => void commit(ctx, chartId, [{ type: "selection.set", adjustmentAnchor }]);
  const cancel = () => {
    if (JSON.stringify(original.current) !== JSON.stringify(display)) void commit(ctx, chartId, [{ type: "display.replace", display: original.current! }]);
    const savedMagnet = originalMagnet.current;
    if (savedMagnet && (savedMagnet.weakRange !== ui.weakRange || savedMagnet.strongRange !== ui.strongRange)) {
      setUi(panelId, { weakRange: savedMagnet.weakRange, strongRange: savedMagnet.strongRange });
    }
    close();
  };
  return <TxDialog open dim={false} onOpenChange={open => { if (!open) cancel(); }} title={t("Chart settings")} draggable
    footer={<>
      <TemplateMenu ctx={ctx} chartId={chartId} kind="chart" apply={content => update(content as Partial<Display>)}
        content={() => Object.fromEntries(TEMPLATE_KEYS.filter(key => display[key] !== undefined).map(key => [key, display[key]]))} />
      <span className="chart-tb-spacer" />
      <TxButton size="sm" onClick={cancel}>{t("Cancel")}</TxButton>
      <TxButton size="sm" variant="primary" onClick={close}>{t("Ok")}</TxButton>
    </>}>
    <div className="chart-settings">
      <nav className="chart-settings-nav" aria-label={t("Chart settings pages")}>
        {PAGES.map(item => <TxButton key={item.id} variant="row" size="sm" aria-current={page === item.id} onClick={() => setPage(item.id)}>{item.label}</TxButton>)}
      </nav>
      <div className="chart-form chart-settings-page">
        {page === "symbol" && <SymbolPage display={display} update={update} series={document.series} onAnchor={setAnchor} />}
        {page === "status" && <Checks values={display.statusLine} onChange={statusLine => update({ statusLine })} items={[
          ["title", t("Symbol")], ["ohlc", t("OHLC values")], ["change", t("Bar change values")], ["volume", t("Volume")],
          ["indicatorArguments", t("Indicator arguments")], ["indicatorValues", t("Indicator values")],
        ]} />}
        {page === "scales" && <>
          <Checks values={display.scales} onChange={scales => update({ scales })} items={[
            ["lastPriceLabel", t("Symbol last price label")], ["lastPriceLine", t("Symbol last price line")], ["countdown", t("Countdown to bar close")],
            ["indicatorLabels", t("Indicator last value labels")],
          ]} />
          <TxCheckbox label={t("Keep the visible centre when the timeframe changes")} checked={display.keepCenterOnTimeframe === true}
            onCheckedChange={keepCenterOnTimeframe => update({ keepCenterOnTimeframe })} />
        </>}
        {page === "magnet" && <MagnetPage ui={ui} panelId={panelId} />}
        {page === "canvas" && <CanvasPage display={display} update={update} />}
        {page === "events" && <EventsPage events={display.events} assetClass={document.instrument.assetClass} onChange={events => update({ events })} />}
        {page === "trades" && <TradeMarkerPage value={display.tradeMarkers} onChange={tradeMarkers => update({ tradeMarkers })} />}
        {page === "alerts" && <AlertsPage display={display} update={update} />}
      </div>
    </div>
  </TxDialog>;
}

/** Checkboxes over one display group, each on unless turned off. */
function Checks<K extends string>({ values, items, onChange }: { values: Partial<Record<K, boolean>> | undefined; items: [K, string][]; onChange(next: Partial<Record<K, boolean>>): void }) {
  return <>{items.map(([key, label]) => <TxCheckbox key={key} label={label} checked={values?.[key] !== false} onCheckedChange={checked => onChange({ ...values, [key]: checked } as Partial<Record<K, boolean>>)} />)}</>;
}

/** Events settings page: equity-only events (dividends, splits, earnings) are hidden on non-equities;
    macro defaults off on equities and on for other asset classes so the switch matches the chart. */
function EventsPage({ events, assetClass, onChange }: {
  events: Display["events"];
  assetClass: string;
  onChange(next: NonNullable<Display["events"]>): void;
}) {
  const set = (patch: Partial<NonNullable<Display["events"]>>) => onChange({ ...events, ...patch });
  const isEquity = isEquityEventsAssetClass(assetClass);
  return <>
    <TxCheckbox label={t("Show events on chart")} checked={events?.enabled !== false} onCheckedChange={enabled => set({ enabled })} />
    {isEquity && <TxCheckbox label={t("Dividends & splits (D / S)")} checked={events?.corporate !== false} onCheckedChange={corporate => set({ corporate })} />}
    {isEquity && <TxCheckbox label={t("Earnings (E)")} checked={events?.earnings !== false} onCheckedChange={earnings => set({ earnings })} />}
    <TxCheckbox label={t("High-importance macro (M)")} checked={isMacroEventsEnabled(events, assetClass)} onCheckedChange={macro => set({ macro })} />
  </>;
}

function TradeMarkerPage({ value = {}, onChange }: {
  value?: Display["tradeMarkers"];
  onChange(next: NonNullable<Display["tradeMarkers"]>): void;
}) {
  return <>
    <TxField label={t("Trade labels")} layout="inline">
      <TxSelect aria-label={t("Trade labels")} value={value.labels ?? "en"}
        onChange={event => {
          const labels = event.target.value;
          onChange({ ...value, labels: labels === "off" || labels === "zh" ? labels : "en" });
        }}>
        <option value="en">Buy / Sell</option>{/* i18n-ignore: literal preview of the English marker labels */}
        <option value="zh">买入 / 卖出</option>
        <option value="off">{t("Arrows only")}</option>
      </TxSelect>
    </TxField>
    <TxField label={t("Arrow size")} layout="inline">
      <TxSelect aria-label={t("Arrow size")} value={String(value.size ?? 1.6)}
        onChange={event => {
          const size = Number(event.target.value);
          onChange({ ...value, size: size === 1 || size === 2 ? size : 1.6 });
        }}>
        <option value="1">1×</option>
        <option value="1.6">1.6×</option>
        <option value="2">2×</option>
      </TxSelect>
    </TxField>
    <small>{t("Applies to backtest fills on this chart. Zoom in to see crowded labels.")}</small>
  </>;
}

function ColorPair({ label, up, down, onChange }: { label: string; up: string; down: string; onChange(up: string, down: string): void }) {
  return <TxField label={label} layout="inline">
    <span className="chart-style-row">
      <TxColorInput aria-label={t("{label} up", { label })} value={up} onValueChange={value => onChange(value, down)} />
      <TxColorInput aria-label={t("{label} down", { label })} value={down} onValueChange={value => onChange(up, value)} />
    </span>
  </TxField>;
}

function SymbolPage({ display, update, series, onAnchor }: {
  display: Display; update(patch: Partial<Display>): void;
  series: { adjustment?: string; adjustmentAnchor?: string | null };
  onAnchor(anchor: "latest" | "earliest"): void;
}) {
  const look = display.appearance ?? {}, colors = chartColorsWith(look);
  const set = (change: Appearance) => update({ appearance: { ...look, ...change } });
  const local = Intl.DateTimeFormat().resolvedOptions().timeZone;
  const adjustable = series.adjustment === "split" || series.adjustment === "split_dividend";
  return <>
    <ColorPair label={t("Body")} up={colors.up} down={colors.down} onChange={(up, down) => set({ up, down })} />
    <ColorPair label={t("Borders")} up={colors.borderUp} down={colors.borderDown} onChange={(borderUp, borderDown) => set({ borderUp, borderDown })} />
    <ColorPair label={t("Wick")} up={colors.wickUp} down={colors.wickDown} onChange={(wickUp, wickDown) => set({ wickUp, wickDown })} />
    <TxField label={t("Precision")} layout="inline">
      <TxSelect aria-label={t("Precision")} value={display.precision === null || display.precision === undefined ? "default" : String(display.precision)}
        onChange={event => update({ precision: event.target.value === "default" ? null : Number(event.target.value) })}>
        <option value="default">{t("Default")}</option>
        {Array.from({ length: 9 }, (_, decimals) => <option key={decimals} value={decimals}>{(10 ** -decimals).toFixed(decimals)}</option>)}
      </TxSelect>
    </TxField>
    <TxField label={t("Time zone")} layout="inline">
      <TxSelect aria-label={t("Time zone")} value={display.timeZone ?? "exchange"} onChange={event => update({ timeZone: event.target.value })}>
        <option value="exchange">{t("Exchange")}</option>
        {[...new Set([local, ...ZONES])].map(zone => <option key={zone} value={zone}>{zone.replace(/_/g, " ")}</option>)}
      </TxSelect>
    </TxField>
    {adjustable && <TxField label={t("Adjustment anchor")} layout="inline">
      <TxSelect aria-label={t("Adjustment anchor")} value={series.adjustmentAnchor === "earliest" ? "earliest" : "latest"}
        onChange={event => onAnchor(event.target.value as "latest" | "earliest")}>
        <option value="latest">{t("Latest (forward-adjusted)")}</option>
        <option value="earliest">{t("Earliest (back-adjusted)")}</option>
      </TxSelect>
    </TxField>}
  </>;
}

/** Chart settings › Magnet: OHLC snap radii in pixels for weak and strong magnets (strong >= weak). */
function MagnetPage({ ui, panelId }: { ui: PanelUi; panelId: string }) {
  const setRanges = (weakRange: number, strongRange: number) => setUi(panelId, { weakRange, strongRange });
  return <>
    <TxField label={t("Weak magnet range")} layout="inline">
      <DocumentInput numeric type="number" aria-label={t("Weak magnet range")} min={0} max={MAX_MAGNET_RANGE} step={1} suffix={t("px")}
        value={String(ui.weakRange)}
        onValue={text => { const weak = typedMagnetRange(text); if (weak !== null) setRanges(weak, Math.max(ui.strongRange, weak)); }} />
    </TxField>
    <TxField label={t("Strong magnet range")} layout="inline">
      <DocumentInput numeric type="number" aria-label={t("Strong magnet range")} min={0} max={MAX_MAGNET_RANGE} step={1} suffix={t("px")}
        value={String(ui.strongRange)}
        onValue={text => { const strong = typedMagnetRange(text); if (strong !== null) setRanges(ui.weakRange, Math.max(ui.weakRange, strong)); }} />
    </TxField>
  </>;
}

function CanvasPage({ display, update }: { display: Display; update(patch: Partial<Display>): void }) {
  const look = display.appearance ?? {}, colors = chartColorsWith(look);
  const set = (change: Appearance) => update({ appearance: { ...look, ...change } });
  const clearBackground = () => {
    const next = { ...look };
    delete next.background;
    update({ appearance: next });
  };
  return <>
    <TxField label={t("Background")} layout="inline">
      <span className="chart-style-row">
        <TxColorInput aria-label={t("Background")} value={colors.background} onValueChange={background => set({ background })} />
        {look.background && <TxButton size="sm" variant="quiet" onClick={clearBackground}>{t("Follow global")}</TxButton>}
      </span>
    </TxField>
    <TxCheckbox label={t("Vertical grid lines")} checked={look.vertGrid !== false} onCheckedChange={vertGrid => set({ vertGrid })} />
    <TxCheckbox label={t("Horizontal grid lines")} checked={look.horzGrid !== false} onCheckedChange={horzGrid => set({ horzGrid })} />
    <TxCheckbox label={t("Symbol watermark")} checked={look.watermark === true} onCheckedChange={watermark => set({ watermark })} />
  </>;
}

/** TradingView's Alerts page: how the lines of alerts on this symbol are drawn, one control a row like the other pages. */
function AlertsPage({ display, update }: { display: Display; update(patch: Partial<Display>): void }) {
  const line = display.alertLine ?? {};
  const set = (change: NonNullable<Display["alertLine"]>) => update({ alertLine: { ...line, ...change } });
  return <>
    <TxField label={t("Line color")} layout="inline"><TxColorInput aria-label={t("Alert line color")} value={line.color ?? chartColors().accent} onValueChange={color => set({ color })} /></TxField>
    <TxField label={t("Line width")} layout="inline">
      <TxSelect aria-label={t("Alert line width")} value={String(line.width ?? 1)} onChange={event => set({ width: Number(event.target.value) })}>
        {[1, 2, 3, 4].map(width => <option key={width} value={width}>{width}{t("px")}</option>)}
      </TxSelect>
    </TxField>
    <TxField label={t("Line style")} layout="inline">
      <TxSelect aria-label={t("Alert line style")} value={line.style ?? "dashed"} onChange={event => set({ style: event.target.value as "solid" | "dashed" | "dotted" })}>
        <option value="solid">{t("Solid")}</option><option value="dashed">{t("Dashed")}</option><option value="dotted">{t("Dotted")}</option>
      </TxSelect>
    </TxField>
  </>;
}
