import { derivedStyleLabel, displayIndicator, indicatorDisplayName, indicatorLabel } from "../indicatorText";
import { t } from "../i18n";
/* Indicator settings (TradingView): a small dialog that does not dim the chart, Inputs and Style tabs, labels on the
   left and controls on the right; every change shows on the chart at once, Cancel puts back what was there. */
import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { TxButton, TxCheckbox, TxColorInput, TxDialog, TxField, TxInput, TxMenu, TxSelect, TxTabs, type ModuleContext, type Platform } from "@talyx/sdk";
import { createClient as marketClient, type DerivedCatalogItem } from "../../../market/public/ts/types";
import { commit, openOverlay, refreshSignalChannels, shownZone, useStore } from "../store";
import { useFeedVersion } from "../chart/feedVersion";
import { NA_COLOR } from "../engine/pinePrimitives";
import { zoneOffset } from "../engine/timeZone";
import { findSignalChannel, missingSignalChannelLabel, signalChannelOptionLabel } from "../signalChannels";
import type { IndicatorInput, PlotStyle, Scalar } from "../wire";
import { DocumentInput } from "./DocumentField";
import { defaultParams } from "./IndicatorsDialog";

const EMPTY_META: never[] = [];
const SOURCES = ["open", "high", "low", "close", "hl2", "hlc3", "ohlc4", "hlcc4"];
const WIDTHS = [1, 2, 3, 4];
const LINE_STYLES: NonNullable<PlotStyle["lineStyle"]>[] = ["solid", "dashed", "dotted"];

/** A colour param as PyneCore reads it (`Color(text)` takes six or eight hex digits): `#RRGGBBAA`. */
function pineHex(value: string): string {
  const hex = value.slice(1).toUpperCase();
  const full = hex.length <= 4 ? [...hex].map(digit => digit + digit).join("") : hex;
  return `#${full.padEnd(8, "F")}`;
}

/** An input.time param (UTC ms) as a date and time on the chart's clock; 0 is none (an empty field). */
function TimeInput({ input, value, zone, onChange }: { input: IndicatorInput; value: Scalar | null | undefined; zone: string; onChange(value: Scalar): void }) {
  const ms = Number(value ?? 0);
  const wall = ms ? new Date(ms + zoneOffset(zone, ms)).toISOString().slice(0, 16) : "";
  return <TxInput type="datetime-local" aria-label={input.title} value={wall} onChange={event => {
    const text = event.target.value;
    if (!text) { onChange(0); return; }
    const at = Date.parse(`${text}:00Z`);
    if (Number.isFinite(at)) onChange(at - zoneOffset(zone, at));
  }} />;
}

function SignalChannelControl({
  input,
  value,
  channels,
  loaded,
  onChange,
  onOpenSettings,
}: {
  input: IndicatorInput;
  value: Scalar | null | undefined;
  channels: Platform.SignalChannel[];
  loaded: boolean;
  onChange(value: Scalar): void;
  onOpenSettings?(): void;
}) {
  const current = typeof value === "string" ? value.trim() : "";
  const sorted = useMemo(
    () => [...channels].sort((a, b) => a.name.localeCompare(b.name)),
    [channels],
  );
  const matched = useMemo(() => findSignalChannel(current, sorted), [current, sorted]);
  const selectedValue = matched ? matched.channelId : current;
  if (loaded && sorted.length === 0 && !current) {
    return <div className="chart-signal-empty">
      <span className="chart-muted">{t("No signal channels configured.")}</span>
      {onOpenSettings && (
        <TxButton size="sm" onClick={onOpenSettings}>{t("External Signals")}</TxButton>
      )}
    </div>;
  }
  return <TxSelect aria-label={input.title} value={selectedValue} onChange={event => onChange(event.target.value)}>
    <option value="">{t("Select a signal channel…")}</option>
    {sorted.map(ch => (
      <option key={ch.channelId} value={ch.channelId}>
        {signalChannelOptionLabel(ch)}
      </option>
    ))}
    {current && !matched && (
      <option value={current}>{missingSignalChannelLabel(current, loaded)}</option>
    )}
  </TxSelect>;
}

export function InputControl({
  source,
  input,
  value,
  zone,
  onChange,
  signalChannels = [],
  signalChannelsLoaded = true,
  onOpenSignalSettings,
}: {
  source: string;
  input: IndicatorInput;
  value: Scalar | null | undefined;
  zone: string;
  onChange(value: Scalar): void;
  signalChannels?: Platform.SignalChannel[];
  signalChannelsLoaded?: boolean;
  onOpenSignalSettings?(): void;
}) {
  if (input.type === "signal_channel") {
    return <SignalChannelControl
      input={input}
      value={value}
      channels={signalChannels}
      loaded={signalChannelsLoaded}
      onChange={onChange}
      onOpenSettings={onOpenSignalSettings}
    />;
  }
  if (input.type === "time") return <TimeInput input={input} value={value} zone={zone} onChange={onChange} />;
  if (input.type === "bool") return <TxCheckbox label={input.title} checked={value === true} onCheckedChange={onChange} />;
  if (input.type === "color") return <TxColorInput aria-label={input.title} value={typeof value === "string" ? value : ""} onValueChange={next => onChange(pineHex(next))} />;
  // The chosen option goes back as the script declared it (a number stays a number, an enum member is its value).
  const options = input.type === "source" ? SOURCES : input.options as Scalar[] | null | undefined;
  if (options?.length) {
    const selected = options.some(option => String(option) === String(value)) ? value : (input.default as Scalar | null | undefined);
    const optionText = (option: Scalar) => (
      source === "derived" && input.id === "style"
        ? derivedStyleLabel(String(option))
        : indicatorLabel(source, String(option))
    );
    return <TxSelect aria-label={input.title} value={selected == null ? "" : String(selected)} onChange={event => { const chosen = options.find(option => String(option) === event.target.value); if (chosen !== undefined) onChange(chosen); }}>
      {options.map(option => <option key={String(option)} value={String(option)}>{optionText(option)}</option>)}
    </TxSelect>;
  }
  if (input.type === "int" || input.type === "float") return <DocumentInput numeric type="number" aria-label={input.title} value={value == null ? "" : String(value)}
    min={input.min ?? undefined} max={input.max ?? undefined} step={input.step ?? (input.type === "int" ? 1 : "any")}
    onValue={text => { const next = Number(text); if (text !== "" && Number.isFinite(next)) onChange(input.type === "int" ? Math.round(next) : next); }} />;
  return <DocumentInput aria-label={input.title} value={value == null ? "" : String(value)} onValue={onChange} />;
}

export function IndicatorSettings({ ctx, panelId, chartId, indicatorId }: { ctx: ModuleContext; panelId: string; chartId: string; indicatorId: string }) {
  const entry = useStore(state => state.charts[chartId]);
  const indicator = entry?.chart?.document.indicators.find(item => item.id === indicatorId);
  const catalogEntry = useStore(state => indicator && state.catalog?.find(item => item.source === indicator.definition.source && item.id === indicator.definition.id));
  useFeedVersion(entry);
  const meta = entry?.feed.indicators.get(indicatorId)?.meta ?? EMPTY_META;
  const zone = shownZone(entry);
  const original = useRef(indicator);
  const definition = catalogEntry && displayIndicator(catalogEntry);
  const [derivedMeta, setDerivedMeta] = useState<DerivedCatalogItem | null>(null);
  const isDerived = indicator?.definition.source === "derived";
  const derivedId = isDerived ? indicator.definition.id : null;
  const instrumentId = entry?.chart?.document.instrument.instrumentId;
  useEffect(() => {
    if (!derivedId) { setDerivedMeta(null); return; }
    let cancelled = false;
    const [provider] = derivedId.split(":", 1);
    const client = marketClient(ctx);
    const load = async () => {
      let found: DerivedCatalogItem | null = null;
      if (instrumentId) {
        const res = await client.read_derived_catalog({ instrumentId, provider, limit: 200 });
        found = (res?.items ?? []).find(item => item.id === derivedId) ?? null;
      }
      if (!found) {
        const res = await client.read_derived_catalog({ provider, limit: 200 });
        found = (res?.items ?? []).find(item => item.id === derivedId) ?? null;
      }
      if (!cancelled) setDerivedMeta(found);
    };
    void load().catch(() => { if (!cancelled) setDerivedMeta(null); });
    return () => { cancelled = true; };
  }, [ctx, derivedId, instrumentId]);
  const derivedInputs = useMemo<IndicatorInput[]>(() => {
    if (!isDerived) return [];
    const list: IndicatorInput[] = [{
      id: "style",
      title: t("Style"),
      type: "enum",
      default: derivedMeta?.defaultStyle ?? "line",
      options: ["line", "histogram", "area"],
    }];
    const periods = derivedMeta?.periods ?? [];
    if (periods.length > 0) {
      list.push({
        id: "timeframe",
        title: t("Timeframe"),
        type: "enum",
        default: derivedMeta?.defaultTimeframe ?? periods[0],
        options: periods,
      });
    }
    return list;
  }, [isDerived, derivedMeta]);
  const signalChannelsMap = useStore(state => state.signalChannels);
  const signalChannelsLoaded = useStore(state => state.signalChannelsLoaded);
  const signalChannels = useMemo(() => Object.values(signalChannelsMap), [signalChannelsMap]);
  const hasSignalChannelInput = useMemo(
    () => Boolean(definition?.inputs.some(item => item.type === "signal_channel")),
    [definition],
  );
  useEffect(() => {
    if (!hasSignalChannelInput) return;
    void refreshSignalChannels(ctx);
  }, [ctx, hasSignalChannelInput]);
  const [tab, setTab] = useState<"inputs" | "style">("inputs");
  const close = () => openOverlay(panelId, null);
  const openSignalSettings = () => {
    close();
    ctx.platform?.settings?.open("external_signals");
  };
  if (!indicator) return null;
  const patch = (change: { params?: Record<string, Scalar>; styles?: Record<string, PlotStyle> }, field?: string) =>
    void commit(ctx, chartId, [{ type: "indicator.update", id: indicatorId, patch: change }], field === undefined ? undefined : `${indicatorId}.${field}`);
  // One input's changes waiting to be sent fold into its newest value.
  const setParam = (id: string, value: Scalar) => patch({ params: { ...indicator.params, [id]: value } }, id);
  const setStyle = (id: string, change: PlotStyle) => patch({ styles: { ...indicator.styles, [id]: { ...indicator.styles[id], ...change } } });
  const cancel = () => {
    const before = original.current!;
    if (JSON.stringify([before.params, before.styles]) !== JSON.stringify([indicator.params, indicator.styles])) patch({ params: before.params, styles: before.styles });
    close();
  };
  const inputs = isDerived ? derivedInputs : (definition?.inputs ?? []);
  const resetParams = () => {
    const next = defaultParams(inputs);
    if (isDerived) {
      for (const keep of ["label", "unit", "binding"] as const) {
        if (indicator.params[keep] !== undefined) next[keep] = indicator.params[keep];
      }
      if (next.timeframe === undefined && indicator.params.timeframe !== undefined) {
        next.timeframe = indicator.params.timeframe;
      }
    }
    patch({ params: next, styles: {} });
  };
  const plots = meta.filter(item => item.kind === "plot" || item.kind === "hline" || item.kind === "fill" || item.kind === "bgcolor" || item.kind === "candle" || item.kind === "bar");
  return <TxDialog open dim={false} onOpenChange={open => { if (!open) cancel(); }} title={indicatorDisplayName(indicator, definition)} draggable
    tabs={<TxTabs value={tab} onChange={setTab} label={t("Indicator settings")} options={[{ value: "inputs", label: t("Inputs") }, { value: "style", label: t("Style") }]} />}
    footer={<>
      <TxMenu label={t("Defaults")} items={[{ id: "reset", label: t("Reset settings"), onSelect: resetParams }]}
        trigger={<TxButton size="sm">{t("Defaults")}</TxButton>} />
      <span className="chart-tb-spacer" />
      <TxButton size="sm" onClick={cancel}>{t("Cancel")}</TxButton>
      <TxButton size="sm" variant="primary" onClick={close}>{t("Ok")}</TxButton>
    </>}>
    <div className="chart-form chart-settings-form">
      {tab === "inputs" && (inputs.length ? inputs.map((input, index) => <Fragment key={input.id}>
        {/* A group's title above its first input (Pine's input group). */}
        {input.group && input.group !== inputs[index - 1]?.group && <div className="chart-settings-group">{indicatorLabel(indicator.definition.source, input.group)}</div>}
        {input.type === "bool"
          ? <InputControl source={indicator.definition.source} input={input} value={indicator.params[input.id] ?? input.default as Scalar} zone={zone} onChange={value => setParam(input.id, value)} />
          : <TxField label={input.title} hint={input.tooltip ?? undefined} layout="inline">
            <InputControl
              source={indicator.definition.source}
              input={input}
              value={indicator.params[input.id] ?? input.default as Scalar}
              zone={zone}
              onChange={value => setParam(input.id, value)}
              signalChannels={signalChannels}
              signalChannelsLoaded={signalChannelsLoaded}
              onOpenSignalSettings={openSignalSettings}
            />
          </TxField>}
      </Fragment>) : <p className="chart-muted">{t("This indicator has no inputs.")}</p>)}
      {tab === "style" && plots.map(item => {
        const style = indicator.styles[item.id] ?? {};
        // The script's colour as the picker reads it (#RRGGBBAA); none for na.
        const color = style.color ?? (item.color && item.color !== NA_COLOR ? item.color : "");
        return <div key={item.id} className="chart-style-row">
          <TxCheckbox label={indicatorLabel(indicator.definition.source, item.title ?? item.id)} checked={style.visible !== false} onCheckedChange={visible => setStyle(item.id, { visible })} />
          <TxColorInput aria-label={t("{value} color", { value: indicatorLabel(indicator.definition.source, item.title ?? item.id) })} value={color} onValueChange={value => setStyle(item.id, { color: value })} />
          {item.kind === "plot" || item.kind === "hline" ? <>
            <TxSelect aria-label={t("Line width")} value={String(style.lineWidth ?? item.linewidth ?? 1)} onChange={event => setStyle(item.id, { lineWidth: Number(event.target.value) })}>
              {WIDTHS.map(width => <option key={width} value={width}>{width}{t("px")}</option>)}
            </TxSelect>
            <TxSelect aria-label={t("Line style")} value={style.lineStyle ?? item.linestyle ?? "solid"} onChange={event => setStyle(item.id, { lineStyle: event.target.value as PlotStyle["lineStyle"] })}>
              {LINE_STYLES.map(lineStyle => <option key={lineStyle} value={lineStyle!}>{{ solid: t("Solid"), dashed: t("Dashed"), dotted: t("Dotted") }[lineStyle!]}</option>)}
            </TxSelect>
          </> : null}
        </div>;
      })}
    </div>
  </TxDialog>;
}
