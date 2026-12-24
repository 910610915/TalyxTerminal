import { t } from "../i18n";
/* Drawing settings (TradingView, opened by double-click): Style, Text, Coordinates and Visibility tabs in a small dialog
   that leaves the chart visible; changes show at once, Cancel puts the drawing back. Opened on the Text tab (a text tool
   just placed), the text starts focused and selected, so typing replaces it. */
import { useCallback, useEffect, useRef, useState } from "react";
import { TxButton, TxCheckbox, TxColorInput, TxDialog, TxField, TxSelect, TxSlider, TxTabs, TxTooltip, type ModuleContext } from "@talyx/sdk";
import { chartEntry, commit, openOverlay, shownZone, useStore } from "../store";
import { factoryDrawingDefaults, hasDrawingDefaults, POSITION_TOOLS, withDrawingDefaults, withoutDrawingDefaults } from "../drawings/defaults";
import { overlayLevels, overlayTool } from "../drawings/registry";
import type { Drawing, DrawingStyle, OverlaySettings, TimeUnit, TimeframeBand } from "../drawings/types";
import {
  DEFAULT_VOLUME_PROFILE_OPACITY,
  MAX_VOLUME_PROFILE_BINS,
  defaultVolumeProfileDownColor,
  defaultVolumeProfilePocColor,
  defaultVolumeProfileUpColor,
} from "../drawings/volumeProfile";
import { zoneOffset } from "../engine/timeZone";
import { BRICK_TYPES, type Command } from "../wire";
import { chartColors } from "../engine/theme";
import { TemplateMenu } from "./TemplateMenu";
import { DocumentInput, DocumentTextarea } from "./DocumentField";

type Tab = "style" | "text" | "coordinates" | "visibility";
const LINE_STYLES = ["solid", "dashed", "dotted"] as const;
const FILLED = new Set(["rect", "rotated_rect", "ellipse", "triangle", "parallel_channel", "regression_trend", "flat_top_bottom", "gann_box", "date_range", "price_range", "date_price_range", "long_position", "short_position"]);
const EXTENDS = new Set(["trendline", "info_line", "trend_angle", "parallel_channel", "regression_trend", "fib", "fib_extension", "fib_channel", "rect", "gann_fan"]);
export const DRAWING_VISIBILITY_UNITS: { key: TimeUnit; label: string; max: number }[] = [
  { key: "seconds", label: t("Seconds"), max: 59 },
  { key: "minutes", label: t("Minutes"), max: 59 },
  { key: "hours", label: t("Hours"), max: 24 },
  { key: "days", label: t("Days"), max: 366 },
  { key: "weeks", label: t("Weeks"), max: 52 },
  { key: "months", label: t("Months"), max: 12 },
];

export function formatWallDateTime(ms: number, zone: string): string {
  return new Date(ms + zoneOffset(zone, ms)).toISOString().slice(0, 19);
}

export function parseWallDateTime(text: string, zone: string): number {
  const trimmed = text.trim();
  const normalized = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(trimmed) ? `${trimmed}:00` : trimmed;
  const ms = Date.parse(`${normalized}Z`);
  return Number.isFinite(ms) ? ms - zoneOffset(zone, ms) : Number.NaN;
}

const SLIDER_COMMIT_MS = 70;

/** Bounded numeric slider backed by unified `TxSlider` (`onValueChange` + `onValueCommit`): previews every 70ms while
    dragging and flushes the final value immediately on commit without duplicating identical commits. */
function SliderField({ label, value, min, max, suffix, send }: {
  label: string; value: number; min: number; max: number; suffix?: string; send: (value: number) => void;
}) {
  const [local, setLocal] = useState<number | null>(null);
  const pending = useRef<number | null>(null);
  const lastSent = useRef<number | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const sendRef = useRef(send);
  sendRef.current = send;

  const flush = useCallback((explicit?: number) => {
    if (timer.current !== null) { clearTimeout(timer.current); timer.current = null; }
    const next = explicit ?? pending.current;
    pending.current = null;
    if (next === null) return;
    if (lastSent.current !== null && Math.abs(next - lastSent.current) < 1e-6) return;
    lastSent.current = next;
    sendRef.current(next);
  }, []);

  const change = useCallback((next: number) => {
    setLocal(next);
    pending.current = next;
    timer.current ??= setTimeout(() => flush(), SLIDER_COMMIT_MS);
  }, [flush]);

  const commitValue = useCallback((next: number) => {
    setLocal(next);
    flush(next);
  }, [flush]);

  useEffect(() => () => { if (timer.current !== null) clearTimeout(timer.current); }, []);
  useEffect(() => {
    if (local === null || pending.current !== null) return;
    if (Math.abs(value - local) < 1e-6) { lastSent.current = null; setLocal(null); return; }
    const wait = setTimeout(() => { if (pending.current === null) { lastSent.current = null; setLocal(null); } }, 300);
    return () => clearTimeout(wait);
  }, [value, local]);

  return <TxField label={label} layout="inline">
    <TxSlider aria-label={label} value={local ?? value} min={min} max={max} suffix={suffix}
      onValueChange={change} onValueCommit={commitValue} />
  </TxField>;
}

export function DrawingSettings({ ctx, panelId, chartId, drawingId, tab: opened }: { ctx: ModuleContext; panelId: string; chartId: string; drawingId: string; tab?: "text" }) {
  const drawing = useStore(state => { const chart = state.charts[chartId]?.chart; return chart?.document.drawings[chart.drawingGroup]?.find(item => item.id === drawingId); });
  const zone = useStore(state => shownZone(state.charts[chartId]));
  const bricks = useStore(state => BRICK_TYPES.includes(state.charts[chartId]?.chart?.document.chartType ?? "candles"));
  const display = useStore(state => state.charts[chartId]?.chart?.document.display);
  const original = useRef(drawing);
  const originalDisplay = useRef(display);
  const [tab, setTab] = useState<Tab>(opened ?? "style");
  const close = () => openOverlay(panelId, null);
  if (!drawing) return null;
  const tool = overlayTool(drawing.tool);
  const defaultFillOpacity = drawing.tool === "volume_profile" ? DEFAULT_VOLUME_PROFILE_OPACITY : 0.2;
  /** `field`: a typed field, whose keystrokes waiting to be sent fold into one change. */
  const update = (patch: Partial<Pick<Drawing, "points" | "text" | "style" | "settings" | "visibility">>, field?: string) =>
    void commit(ctx, chartId, [{ type: "drawing.update", id: drawingId, patch }], field === undefined ? undefined : `${drawingId}.${field}`);
  /** Save this tool's style/settings as its chart default in the same revision so undo reverts both atomically. */
  const look = (nextStyle: DrawingStyle, nextSettings: OverlaySettings): Command => ({
    type: "display.update",
    patch: { drawingDefaults: withDrawingDefaults(chartEntry(chartId)?.chart?.document.display, drawing.tool, { style: nextStyle, settings: nextSettings }) },
  });
  const refine = (patch: Partial<Pick<Drawing, "style" | "settings">>, nextStyle: DrawingStyle, nextSettings: OverlaySettings, field?: string) =>
    void commit(ctx, chartId, [{ type: "drawing.update", id: drawingId, patch }, look(nextStyle, nextSettings)], field === undefined ? undefined : `${drawingId}.${field}`);
  const style = (change: DrawingStyle, field?: string) => { const next = { ...drawing.style, ...change }; refine({ style: next }, next, drawing.settings, field); };
  const settings = (change: OverlaySettings, field?: string) => { const next = { ...drawing.settings, ...change }; refine({ settings: next }, drawing.style, next, field); };
  const restoreDefaults = () => {
    const factory = factoryDrawingDefaults(drawing.tool);
    const remaining = withoutDrawingDefaults(chartEntry(chartId)?.chart?.document.display, drawing.tool);
    void commit(ctx, chartId, [
      { type: "drawing.update", id: drawingId, patch: { style: factory.style, settings: factory.settings } },
      { type: "display.update", patch: { drawingDefaults: Object.keys(remaining).length ? remaining : null } },
    ]);
  };
  const cancel = () => {
    const before = original.current!;
    const commands: Command[] = [];
    const keys = ["points", "text", "style", "settings", "visibility"] as const;
    if (keys.some(key => JSON.stringify(before[key]) !== JSON.stringify(drawing[key]))) {
      commands.push({ type: "drawing.update", id: drawingId, patch: Object.fromEntries(keys.map(key => [key, before[key]])) });
    }
    if (JSON.stringify(originalDisplay.current?.drawingDefaults) !== JSON.stringify(display?.drawingDefaults)) {
      commands.push({ type: "display.update", patch: { drawingDefaults: originalDisplay.current?.drawingDefaults ?? null } });
    }
    if (commands.length) void commit(ctx, chartId, commands);
    close();
  };
  const wall = (ms: number) => formatWallDateTime(ms, zone);
  const fromWall = (text: string) => parseWallDateTime(text, zone);
  const levels = tool.levels ? overlayLevels(drawing.tool, drawing.settings.levels) : [];
  const tabs: { value: Tab; label: string }[] = [{ value: "style", label: t("Style") }, ...(tool.textMode !== "none" && tool.textMode !== "generated" ? [{ value: "text" as const, label: t("Text") }] : []),
    { value: "coordinates", label: t("Coordinates") }, { value: "visibility", label: t("Visibility") }];
  return <TxDialog open dim={false} onOpenChange={open => { if (!open) cancel(); }} title={tool.label} draggable
    tabs={<TxTabs value={tab} onChange={setTab} label={t("Drawing settings")} options={tabs} />}
    footer={<>
      {/* A drawing template is one tool's look: style and settings, not its points or text. */}
      <TemplateMenu ctx={ctx} chartId={chartId} kind="drawing" matches={template => template.content.tool === drawing.tool}
        content={() => ({ tool: drawing.tool, style: drawing.style, settings: drawing.settings })}
        apply={content => { const nextStyle = content.style as DrawingStyle, nextSettings = content.settings as OverlaySettings; refine({ style: nextStyle, settings: nextSettings }, nextStyle, nextSettings); }} />
      <TxButton size="sm" disabled={!hasDrawingDefaults(display, drawing.tool)} onClick={restoreDefaults}>{t("Restore defaults")}</TxButton>
      <span className="chart-tb-spacer" /><TxButton size="sm" onClick={cancel}>{t("Cancel")}</TxButton><TxButton size="sm" variant="primary" onClick={close}>{t("Ok")}</TxButton></>}>
    <div className="chart-form chart-settings-form">
      {tab === "style" && <>
        <TxField label={t("Line")} layout="inline"><div className="chart-style-row">
          <TxColorInput aria-label={t("Line color")} value={drawing.style.color ?? chartColors().series[0]} onValueChange={color => style({ color })} />
          <TxSelect aria-label={t("Line width")} value={String(drawing.style.lineWidth ?? 2)} onChange={event => style({ lineWidth: Number(event.target.value) })}>
            {[1, 2, 3, 4].map(width => <option key={width} value={width}>{width}{t("px")}</option>)}
          </TxSelect>
          <TxSelect aria-label={t("Line style")} value={drawing.style.lineStyle ?? "solid"} onChange={event => style({ lineStyle: event.target.value as DrawingStyle["lineStyle"] })}>
            {LINE_STYLES.map(item => <option key={item} value={item}>{{ solid: t("Solid"), dashed: t("Dashed"), dotted: t("Dotted") }[item]}</option>)}
          </TxSelect>
        </div></TxField>
        {FILLED.has(drawing.tool) && <>
          <TxField label={t("Background")} layout="inline">
            <TxColorInput aria-label={t("Background color")} value={drawing.style.fillColor ?? ""} onValueChange={fillColor => style({ fillColor })} />
          </TxField>
          <SliderField label={t("Background opacity")} suffix="%" value={Math.round((drawing.style.fillOpacity ?? defaultFillOpacity) * 100)} min={0} max={100}
            send={percent => style({ fillOpacity: percent / 100 }, "fillOpacity")} />
        </>}
        {drawing.tool === "volume_profile" && <>
          <TxField label={t("Row size")} layout="inline"><DocumentInput numeric type="number" aria-label={t("Row size")} min={1}
            max={MAX_VOLUME_PROFILE_BINS} value={String(drawing.settings.volumeProfileBins ?? 24)}
            onValue={text => { const value = Number(text); if (text !== "" && Number.isFinite(value)) settings({ volumeProfileBins: Math.min(MAX_VOLUME_PROFILE_BINS, Math.max(1, Math.round(value))) }, "volumeProfileBins"); }} /></TxField>
          <SliderField label={t("Value area volume %")} suffix="%" value={drawing.settings.volumeProfileValueArea ?? 70} min={1} max={100}
            send={value => settings({ volumeProfileValueArea: value }, "volumeProfileValueArea")} />
          <SliderField label={t("Histogram opacity")} suffix="%" value={Math.round((drawing.settings.volumeProfileOpacity ?? drawing.style.fillOpacity ?? defaultFillOpacity) * 100)} min={0} max={100}
            send={percent => settings({ volumeProfileOpacity: percent / 100 }, "volumeProfileOpacity")} />
          <TxField label={t("Up volume")} layout="inline">
            <TxColorInput aria-label={t("Up volume color")} value={drawing.settings.volumeProfileUpColor ?? defaultVolumeProfileUpColor()} onValueChange={color => settings({ volumeProfileUpColor: color })} />
          </TxField>
          <TxField label={t("Down volume")} layout="inline">
            <TxColorInput aria-label={t("Down volume color")} value={drawing.settings.volumeProfileDownColor ?? defaultVolumeProfileDownColor()} onValueChange={color => settings({ volumeProfileDownColor: color })} />
          </TxField>
          <TxField label={t("POC")} layout="inline">
            <TxColorInput aria-label={t("POC color")} value={drawing.settings.volumeProfilePocColor ?? defaultVolumeProfilePocColor()} onValueChange={color => settings({ volumeProfilePocColor: color })} />
          </TxField>
        </>}
        {EXTENDS.has(drawing.tool) && <div className="chart-style-row">
          <TxCheckbox label={t("Extend left")} checked={drawing.settings.extendLeft === true} onCheckedChange={extendLeft => settings({ extendLeft })} />
          <TxCheckbox label={t("Extend right")} checked={drawing.settings.extendRight === true} onCheckedChange={extendRight => settings({ extendRight })} />
        </div>}
        {POSITION_TOOLS.has(drawing.tool) && <>
          <TxField label={t("Account size")} layout="inline">
            <DocumentInput numeric type="number" aria-label={t("Account size")} min={0} step="any" placeholder={t("Optional")}
              value={drawing.settings.accountSize === undefined ? "" : String(drawing.settings.accountSize)}
              onValue={text => {
                if (text === "") { settings({ accountSize: undefined }, "accountSize"); return; }
                const value = Number(text);
                if (Number.isFinite(value) && value > 0) settings({ accountSize: value }, "accountSize");
              }} />
          </TxField>
          <TxField label={t("Risk")} layout="inline"><div className="chart-style-row">
            <DocumentInput numeric type="number" aria-label={t("Risk")} min={0} step="any"
              value={String(drawing.settings.risk ?? 1)}
              onValue={text => { const value = Number(text); if (text !== "" && Number.isFinite(value) && value >= 0) settings({ risk: value }, "risk"); }} />
            <TxSelect aria-label={t("Risk mode")} value={drawing.settings.riskMode ?? "percent"}
              onChange={event => settings({ riskMode: event.target.value as "percent" | "amount" })}>
              <option value="percent">{t("Percent")}</option>
              <option value="amount">{t("Fixed amount")}</option>
            </TxSelect>
          </div></TxField>
          <TxField label={t("Leverage")} layout="inline">
            <DocumentInput numeric type="number" aria-label={t("Leverage")} min={0} step="any"
              value={String(drawing.settings.leverage ?? 1)}
              onValue={text => { const value = Number(text); if (text !== "" && Number.isFinite(value) && value > 0) settings({ leverage: value }, "leverage"); }} />
          </TxField>
          <TxField label={t("Text position")} layout="inline">
            <TxSelect aria-label={t("Text position")} value={drawing.settings.textPosition ?? "right"}
              onChange={event => settings({ textPosition: event.target.value as "left" | "center" | "right" })}>
              {[{ value: "left", label: t("Left") }, { value: "center", label: t("Center") }, { value: "right", label: t("Right") }]
                .map(item => <option key={item.value} value={item.value}>{item.label}</option>)}
            </TxSelect>
          </TxField>
          <div className="chart-style-row">
            <TxCheckbox label={t("Show border")} checked={drawing.settings.showBorder !== false} onCheckedChange={showBorder => settings({ showBorder })} />
            {drawing.settings.accountSize !== undefined && drawing.settings.accountSize > 0
              ? <TxCheckbox label={t("Show notional value")} checked={drawing.settings.showCost !== false} onCheckedChange={showCost => settings({ showCost })} />
              : <TxTooltip label={t("Set account size to calculate notional value")}>
                <span><TxCheckbox label={t("Show notional value")} checked={drawing.settings.showCost !== false} disabled onCheckedChange={showCost => settings({ showCost })} /></span>
              </TxTooltip>}
            <TxCheckbox label={t("Prices")} checked={drawing.settings.showPriceLabels === true} onCheckedChange={showPriceLabels => settings({ showPriceLabels })} />
          </div>
        </>}
        {levels.length > 0 && <>
          <div className="chart-style-row">
            <TxCheckbox label={t("Prices")} checked={drawing.settings.showPrices !== false} onCheckedChange={showPrices => settings({ showPrices })} />
            <TxCheckbox label={t("Levels")} checked={drawing.settings.showLevels !== false} onCheckedChange={showLevels => settings({ showLevels })} />
            <TxCheckbox label={t("Background")} checked={drawing.settings.showBackground !== false} onCheckedChange={showBackground => settings({ showBackground })} />
            <TxCheckbox label={t("Reverse")} checked={drawing.settings.reverse === true} onCheckedChange={reverse => settings({ reverse })} />
          </div>
          <div className="chart-levels">
            {levels.map(value => {
              const own = drawing.settings.levelStyles?.find(item => item.value === value);
              const setLevel = (change: { visible?: boolean; color?: string }) => settings({ levelStyles: [
                ...(drawing.settings.levelStyles ?? []).filter(item => item.value !== value), { ...own, value, ...change }] });
              return <div key={value} className="chart-style-row">
                <TxCheckbox label={String(value)} checked={own?.visible !== false} onCheckedChange={visible => setLevel({ visible })} />
                <TxColorInput aria-label={t("Level {value} color", { value })} value={own?.color ?? drawing.style.color ?? ""} onValueChange={color => setLevel({ color })} />
              </div>;
            })}
          </div>
        </>}
      </>}
      {tab === "text" && <>
        {/* An emptied text removes it; a tool that needs text keeps its last one until the user types again. */}
        <DocumentTextarea aria-label={t("Text")} value={drawing.text ?? ""} rows={4} data-autofocus={opened === "text" || undefined}
          onFocus={opened === "text" ? event => event.currentTarget.select() : undefined}
          onValue={text => { if (text || tool.textMode !== "required") update({ text: text || null }, "text"); }} />
        <div className="chart-style-row">
          <TxColorInput aria-label={t("Text color")} value={drawing.style.textColor ?? drawing.style.color ?? ""} onValueChange={textColor => style({ textColor })} />
          <TxSelect aria-label={t("Font size")} value={String(drawing.style.fontSize ?? 14)} onChange={event => style({ fontSize: Number(event.target.value) })}>
            {[10, 11, 12, 14, 16, 20, 24, 28, 32, 40].map(size => <option key={size} value={size}>{size}</option>)}
          </TxSelect>
          <TxCheckbox label={t("Bold")} checked={drawing.style.fontWeight === 600} onCheckedChange={bold => style({ fontWeight: bold ? 600 : 400 })} />
          <TxCheckbox label={t("Italic")} checked={drawing.style.fontStyle === "italic"} onCheckedChange={italic => style({ fontStyle: italic ? "italic" : "normal" })} />
        </div>
      </>}
      {tab === "coordinates" && drawing.points.map((point, index) => <TxField key={index} label={`#${index + 1}`} layout="inline"><div className="chart-style-row">
        <DocumentInput numeric type="number" aria-label={t("Point {value} price", { value: index + 1 })} value={String(point.price)} step="any"
          onValue={text => { const price = Number(text); if (text !== "" && Number.isFinite(price)) update({ points: drawing.points.map((item, at) => at === index ? { ...item, price } : item) }, `price${index}`); }} />
        {bricks ? <DocumentInput numeric type="number" aria-label={t("Point {value} brick", { value: index + 1 })} value={String(point.time)} step={1}
          onValue={text => { if (text !== "") update({ points: drawing.points.map((item, at) => at === index ? { ...item, time: Math.round(Number(text)) } : item) }, `time${index}`); }} />
        : <DocumentInput type="datetime-local" step={1} aria-label={t("Point {value} time", { value: index + 1 })} value={wall(point.time)}
          onValue={text => {
            if (!text) return;
            const nextTime = fromWall(text);
            if (Number.isFinite(nextTime)) update({ points: drawing.points.map((item, at) => at === index ? { ...item, time: nextTime } : item) }, `time${index}`);
          }} />}
      </div></TxField>)}
      {tab === "visibility" && DRAWING_VISIBILITY_UNITS.map(({ key: unit, label, max }) => {
        const band: TimeframeBand = drawing.visibility[unit] ?? { enabled: true, from: 1, to: max };
        const set = (change: Partial<TimeframeBand>, field?: string) => update({ visibility: { ...drawing.visibility, [unit]: { ...band, ...change } } }, field);
        return <div key={unit} className="chart-style-row">
          <TxCheckbox label={label} checked={band.enabled} onCheckedChange={enabled => set({ enabled })} />
          <DocumentInput numeric type="number" aria-label={t("{label} from", { label })} min={1} max={max} value={String(band.from)} disabled={!band.enabled} onValue={text => { if (text !== "") set({ from: Number(text) }, `${unit}.from`); }} />
          <DocumentInput numeric type="number" aria-label={t("{label} to", { label })} min={1} max={max} value={String(band.to)} disabled={!band.enabled} onValue={text => { if (text !== "") set({ to: Number(text) }, `${unit}.to`); }} />
        </div>;
      })}
    </div>
  </TxDialog>;
}
