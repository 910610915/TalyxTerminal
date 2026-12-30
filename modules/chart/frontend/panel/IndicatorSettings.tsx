import { derivedStyleLabel, displayIndicator, indicatorDisplayName, indicatorLabel } from "../indicatorText";
import { t } from "../i18n";
/* Indicator settings (TradingView): a small dialog that does not dim the chart, Inputs and Style tabs, labels on the
   left and controls on the right; every change shows on the chart at once, Cancel puts back what was there. */
import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { TxButton, TxCheckbox, TxColorInput, TxDialog, TxField, TxInput, TxMenu, TxSelect, TxTabs, type ModuleContext, type Platform } from "@talyx/sdk";
import { createClient as marketClient, type DerivedCatalogItem } from "../../../market/public/ts/types";
import { commit, openOverlay, refreshCatalog, refreshSignalChannels, shownZone, useStore } from "../store";
import { isIndicatorInputApplicable } from "../chart/Legend";
import { useFeedVersion } from "../chart/feedVersion";
import { NA_COLOR } from "../engine/pinePrimitives";
import { findSignalChannel, missingSignalChannelLabel, signalChannelOptionLabel } from "../signalChannels";
import type { IndicatorInput, PlotStyle, Scalar } from "../wire";
import { DocumentInput } from "./DocumentField";
import { formatWallDateTime, parseWallDateTime } from "./DrawingSettings";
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

/** An input.time param (UTC ms) as a date and time (preserving seconds) on the chart's clock; 0 is none (empty). */
function TimeInput({ input, value, zone, onChange }: { input: IndicatorInput; value: Scalar | null | undefined; zone: string; onChange(value: Scalar): void }) {
  const ms = Number(value ?? 0);
  const wall = ms ? formatWallDateTime(ms, zone) : "";
  return <TxInput type="datetime-local" step={1} aria-label={input.title} value={wall} onChange={event => {
    const text = event.target.value;
    if (!text) { onChange(0); return; }
    const next = parseWallDateTime(text, zone);
    if (Number.isFinite(next)) onChange(next);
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

export type InputsAvailability =
  | { kind: "ready"; canReset: true }
  | { kind: "loading"; canReset: false }
  | { kind: "catalog_error"; canReset: false; message: string | null }
  | { kind: "entry_error"; canReset: false; message: string }
  | { kind: "missing"; canReset: false };

export function resolveInputsAvailability(params: {
  isDerived: boolean;
  catalogLoaded: boolean;
  catalogStatus: "idle" | "loading" | "ready" | "error";
  catalogError: string | null;
  hasDefinition: boolean;
  entryError: string | null;
}): InputsAvailability {
  if (params.isDerived) return { kind: "ready", canReset: true };
  if (params.hasDefinition && !params.entryError) return { kind: "ready", canReset: true };
  if (params.entryError) return { kind: "entry_error", canReset: false, message: params.entryError };
  if (params.catalogStatus === "error") {
    return { kind: "catalog_error", canReset: false, message: params.catalogError };
  }
  if (!params.catalogLoaded || params.catalogStatus === "loading") {
    return { kind: "loading", canReset: false };
  }
  return { kind: "missing", canReset: false };
}

function MissingInputsNote({
  state,
  onRetry,
}: {
  state: Exclude<InputsAvailability, { kind: "ready" }>;
  onRetry(): void;
}) {
  if (state.kind === "catalog_error") {
    return <div className="chart-settings-note">
      <p className="chart-alert-error" role="alert">{t("Indicator catalog could not be loaded:")} {state.message}</p>
      <TxButton size="sm" onClick={onRetry}>{t("Retry")}</TxButton>
    </div>;
  }
  if (state.kind === "loading") {
    return <p className="chart-muted">{t("Loading indicator inputs…")}</p>;
  }
  if (state.kind === "entry_error") {
    return <div className="chart-settings-note">
      <p className="chart-alert-error" role="alert">{state.message}</p>
      <TxButton size="sm" onClick={onRetry}>{t("Retry")}</TxButton>
    </div>;
  }
  return <div className="chart-settings-note">
    <p className="chart-muted">{t("Indicator definition is unavailable.")}</p>
    <TxButton size="sm" onClick={onRetry}>{t("Retry")}</TxButton>
  </div>;
}

function StyleRow({
  source,
  item,
  style,
  onChange,
}: {
  source: string;
  item: { id: string; kind: string; title?: string | null; color?: string | null; linewidth?: number | null; linestyle?: string | null };
  style: PlotStyle;
  onChange(change: PlotStyle): void;
}) {
  const color = style.color ?? (item.color && item.color !== NA_COLOR ? item.color : "");
  const label = indicatorLabel(source, item.title ?? item.id);
  return <div className="chart-style-row">
    <TxCheckbox label={label} checked={style.visible !== false} onCheckedChange={visible => onChange({ visible })} />
    <TxColorInput aria-label={t("{value} color", { value: label })} value={color} onValueChange={value => onChange({ color: value })} />
    {item.kind === "plot" || item.kind === "hline" ? <>
      <TxSelect aria-label={t("Line width")} value={String(style.lineWidth ?? item.linewidth ?? 1)} onChange={event => onChange({ lineWidth: Number(event.target.value) })}>
        {WIDTHS.map(width => <option key={width} value={width}>{width}{t("px")}</option>)}
      </TxSelect>
      <TxSelect aria-label={t("Line style")} value={style.lineStyle ?? item.linestyle ?? "solid"} onChange={event => onChange({ lineStyle: event.target.value as PlotStyle["lineStyle"] })}>
        {LINE_STYLES.map(lineStyle => <option key={lineStyle} value={lineStyle!}>{{ solid: t("Solid"), dashed: t("Dashed"), dotted: t("Dotted") }[lineStyle!]}</option>)}
      </TxSelect>
    </> : null}
  </div>;
}

function useDerivedMeta(ctx: ModuleContext, derivedId: string | null, instrumentId: string | undefined): DerivedCatalogItem | null {
  const [derivedMeta, setDerivedMeta] = useState<DerivedCatalogItem | null>(null);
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
  return derivedMeta;
}

export function IndicatorSettings({ ctx, panelId, chartId, indicatorId }: { ctx: ModuleContext; panelId: string; chartId: string; indicatorId: string }) {
  const entry = useStore(state => state.charts[chartId]);
  const indicator = entry?.chart?.document.indicators.find(item => item.id === indicatorId);
  const catalog = useStore(state => state.catalog);
  const catalogStatus = useStore(state => state.catalogStatus);
  const catalogError = useStore(state => state.catalogError);
  const catalogEntry = indicator && catalog?.find(item => item.source === indicator.definition.source && item.id === indicator.definition.id);
  useFeedVersion(entry);
  const meta = entry?.feed.indicators.get(indicatorId)?.meta ?? EMPTY_META;
  const zone = shownZone(entry);
  const original = useRef(indicator);
  const definition = catalogEntry && displayIndicator(catalogEntry);
  const isDerived = indicator?.definition.source === "derived";
  const derivedId = isDerived ? indicator.definition.id : null;
  const instrumentId = entry?.chart?.document.instrument.instrumentId;
  const derivedMeta = useDerivedMeta(ctx, derivedId, instrumentId);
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
  const draftParamsRef = useRef<Record<string, Scalar> | null>(null);
  const lastCommittedParamsKey = useRef<string>("");
  const currentParamsKey = indicator ? JSON.stringify(indicator.params) : "";
  if (indicator && currentParamsKey !== lastCommittedParamsKey.current) {
    lastCommittedParamsKey.current = currentParamsKey;
    draftParamsRef.current = { ...indicator.params };
  }
  const close = () => openOverlay(panelId, null);
  const openSignalSettings = () => {
    close();
    ctx.platform?.settings?.open("external_signals");
  };
  if (!indicator) return null;
  const patch = (change: { params?: Record<string, Scalar>; styles?: Record<string, PlotStyle> }, field?: string) =>
    void commit(ctx, chartId, [{ type: "indicator.update", id: indicatorId, patch: change }], field === undefined ? undefined : `${indicatorId}.${field}`);
  // Fold rapid back-to-back input changes into the latest local draft so changing two selects in one dialog
  // (e.g. scope + display) never overwrites the first change before its server commit resolves.
  const setParam = (id: string, value: Scalar) => {
    const base = draftParamsRef.current ?? indicator.params;
    const next = { ...base, [id]: value };
    draftParamsRef.current = next;
    patch({ params: next }, "params");
  };
  const setStyle = (id: string, change: PlotStyle) => patch({ styles: { ...indicator.styles, [id]: { ...indicator.styles[id], ...change } } });
  const cancel = () => {
    const before = original.current!;
    draftParamsRef.current = { ...before.params };
    if (JSON.stringify([before.params, before.styles]) !== JSON.stringify([indicator.params, indicator.styles])) patch({ params: before.params, styles: before.styles });
    close();
  };
  const availability = resolveInputsAvailability({
    isDerived,
    catalogLoaded: catalog !== null,
    catalogStatus,
    catalogError,
    hasDefinition: Boolean(definition),
    entryError: catalogEntry?.error ?? null,
  });
  const definitionReady = availability.canReset;
  const inputs = isDerived ? derivedInputs : (definition?.inputs ?? []);
  const visibleInputs = inputs.filter(input => isIndicatorInputApplicable(input.id, indicator.params, inputs));
  const retryCatalog = () => { void refreshCatalog(ctx, { force: true }).catch(() => undefined); };
  const resetParams = () => {
    if (!definitionReady) return;
    const next = defaultParams(inputs);
    if (isDerived) {
      for (const keep of ["label", "unit", "binding"] as const) {
        if (indicator.params[keep] !== undefined) next[keep] = indicator.params[keep];
      }
      if (next.timeframe === undefined && indicator.params.timeframe !== undefined) {
        next.timeframe = indicator.params.timeframe;
      }
    }
    draftParamsRef.current = { ...next };
    patch({ params: next, styles: {} });
  };
  const plots = meta.filter(item =>
    item.display !== "none"
    && (item.kind === "plot" || item.kind === "hline" || item.kind === "fill" || item.kind === "bgcolor" || item.kind === "candle" || item.kind === "bar"),
  );
  return <TxDialog open dim={false} onOpenChange={open => { if (!open) cancel(); }} title={indicatorDisplayName(indicator, definition)} draggable
    tabs={<TxTabs value={tab} onChange={setTab} label={t("Indicator settings")} options={[{ value: "inputs", label: t("Inputs") }, { value: "style", label: t("Style") }]} />}
    footer={<>
      <TxMenu label={t("Defaults")} items={[{ id: "reset", label: t("Reset settings"), disabled: !definitionReady, onSelect: resetParams }]}
        trigger={<TxButton size="sm" disabled={!definitionReady}>{t("Defaults")}</TxButton>} />
      <span className="chart-tb-spacer" />
      <TxButton size="sm" onClick={cancel}>{t("Cancel")}</TxButton>
      <TxButton size="sm" variant="primary" onClick={close}>{t("Ok")}</TxButton>
    </>}>
    <div className="chart-form chart-settings-form">
      {tab === "inputs" && (availability.kind !== "ready"
        ? <MissingInputsNote state={availability} onRetry={retryCatalog} />
        : visibleInputs.length ? visibleInputs.map((input, index) => <Fragment key={input.id}>
        {/* A group's title above its first input (Pine's input group). */}
        {input.group && input.group !== visibleInputs[index - 1]?.group && <div className="chart-settings-group">{indicatorLabel(indicator.definition.source, input.group)}</div>}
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
      {tab === "style" && plots.map(item => (
        <StyleRow
          key={item.id}
          source={indicator.definition.source}
          item={item}
          style={indicator.styles[item.id] ?? {}}
          onChange={change => setStyle(item.id, change)}
        />
      ))}
    </div>
  </TxDialog>;
}
