import { intlLocale } from "@talyx/sdk";
import { t } from "../i18n";
/* The timeframes: starred ones sit on the top bar, every one in a grouped picker with stars and custom intervals (TradingView).
   Seconds group (1s..59s) is gated per instrument + priceBasis by Market's declared coverage capabilities. */
import { useState } from "react";
import { TxButton, TxIcon, TxInput, TxPopover, TxSelect, TxTooltip, type ModuleContext } from "@talyx/sdk";
import { addCustomTimeframe, commit, removeCustomTimeframe, store, toggleFavorite, useStore } from "../store";
import { ensureInstrumentCapabilities, useInstrumentCapabilities } from "../chart/capabilities";
import {
  canonicalTimeframe,
  isSubMinuteTimeframe,
  normalizeTimeframeList,
  parseTimeframe,
  sameTimeframe,
  timeframeLabel,
  timeframeMs,
  validateCustomTimeframe,
  type CustomTimeframeUnit,
} from "../chart/timeframes";
import { StarList } from "./StarList";

export { isSubMinuteTimeframe };

export const TIMEFRAME_GROUPS: [string, string[]][] = [
  [t("Seconds"), ["1s", "5s", "10s", "15s", "30s"]],
  [t("Minutes"), ["1m", "2m", "3m", "5m", "10m", "15m", "20m", "30m", "45m"]],
  [t("Hours"), ["1h", "2h", "3h", "4h", "6h", "8h", "12h"]],
  [t("Days"), ["1d", "2d", "3d", "1w", "2w", "1mo", "3mo", "6mo", "12mo"]],
];

export const BUILTIN_TIMEFRAMES = new Set(TIMEFRAME_GROUPS.flatMap(([, list]) => list.map(canonicalTimeframe)));

const INTL_UNITS: Record<string, Intl.NumberFormatOptions["unit"]> = {
  s: "second",
  m: "minute",
  h: "hour",
  d: "day",
  w: "week",
  mo: "month",
  y: "year",
};

export function longName(timeframe: string): string {
  const { count, unit } = parseTimeframe(timeframe);
  const intlUnit = INTL_UNITS[unit];
  if (!intlUnit) return timeframeLabel(timeframe);
  return new Intl.NumberFormat(intlLocale(), { style: "unit", unit: intlUnit, unitDisplay: "long" }).format(count);
}

function groupIndexForTimeframe(timeframe: string): number {
  const { unit } = parseTimeframe(timeframe);
  if (unit === "s") return 0;
  if (unit === "m") return 1;
  if (unit === "h") return 2;
  return 3;
}

const CUSTOM_UNIT_OPTIONS: { value: CustomTimeframeUnit; label: string }[] = [
  { value: "s", label: t("Seconds") },
  { value: "m", label: t("Minutes") },
  { value: "h", label: t("Hours") },
  { value: "d", label: t("Days") },
  { value: "w", label: t("Weeks") },
  { value: "mo", label: t("Months") },
];

/** The active chart changes timeframe; with interval sync on, compatible peer charts follow while incompatible peers
    (e.g. an equity pane when switching to sub-minute) are skipped cleanly instead of failing. */
export async function setTimeframe(ctx: ModuleContext, panelId: string, timeframe: string): Promise<boolean> {
  const canonical = canonicalTimeframe(timeframe);
  const layout = store.getState().layouts[panelId];
  const targets = layout.sync.interval ? layout.charts : [layout.active];
  const subMinute = isSubMinuteTimeframe(canonical);
  let eligible = targets;
  if (subMinute && layout.sync.interval && targets.length > 1) {
    const checks = await Promise.all(targets.map(async id => {
      if (id === layout.active) return id;
      const doc = store.getState().charts[id]?.chart?.document;
      if (!doc) return id;
      const caps = await ensureInstrumentCapabilities(ctx, doc.instrument.instrumentId, doc.series.priceBasis);
      return caps.loaded && !caps.subMinute ? null : id;
    }));
    eligible = checks.filter((id): id is string => id !== null);
  }
  const done = await Promise.all(
    eligible.map(chartId => commit(ctx, chartId, [{ type: "selection.set", timeframe: canonical }], "selection.timeframe")),
  );
  return done.every(Boolean);
}

export function Timeframes({ ctx, panelId, chartId, current }: { ctx: ModuleContext; panelId: string; chartId?: string; current: string }) {
  const rawFavorites = useStore(state => state.layouts[panelId].favorites.timeframes);
  const rawCustom = useStore(state => state.layouts[panelId].customTimeframes);
  const activeChartId = chartId ?? store.getState().layouts[panelId]?.active;
  const instrumentId = useStore(state => activeChartId ? state.charts[activeChartId]?.chart?.document.instrument.instrumentId : undefined);
  const priceBasis = useStore(state => activeChartId ? state.charts[activeChartId]?.chart?.document.series.priceBasis : undefined);
  const caps = useInstrumentCapabilities(ctx, instrumentId, priceBasis);
  const [open, setOpen] = useState(false);
  const [customCount, setCustomCount] = useState("");
  const [customUnit, setCustomUnit] = useState<CustomTimeframeUnit>("m");
  const [customError, setCustomError] = useState("");

  const canonicalCurrent = canonicalTimeframe(current);
  const favorites = normalizeTimeframeList(rawFavorites);
  const customTimeframes = normalizeTimeframeList(rawCustom ?? []).filter(tf => !BUILTIN_TIMEFRAMES.has(tf));
  const customSet = new Set(customTimeframes);
  const starred = [...favorites].sort((a, b) => timeframeMs(a) - timeframeMs(b));
  const subMinuteDisabled = Boolean(caps.loaded && !caps.subMinute);
  const subMinuteReason = caps.subMinuteReason ?? t("No second-level or tick data available");

  const mergedGroups = TIMEFRAME_GROUPS.map(([name, builtins], idx) => {
    const extras = customTimeframes.filter(tf => groupIndexForTimeframe(tf) === idx);
    const items = extras.length
      ? normalizeTimeframeList([...builtins, ...extras]).sort((a, b) => timeframeMs(a) - timeframeMs(b))
      : builtins;
    return [name, items] as const;
  });

  const submitCustom = () => {
    const checked = validateCustomTimeframe(customCount, customUnit);
    if (!checked.ok) {
      setCustomError(t("Enter a whole number between 1 and {max}", { max: checked.max }));
      return;
    }
    const tf = checked.timeframe;
    if (BUILTIN_TIMEFRAMES.has(tf) || customSet.has(tf)) {
      setCustomError(t("Interval already exists"));
      return;
    }
    addCustomTimeframe(panelId, tf);
    setCustomCount("");
    setCustomError("");
    if (!(subMinuteDisabled && isSubMinuteTimeframe(tf))) {
      setOpen(false);
      void setTimeframe(ctx, panelId, tf);
    }
  };

  return <>
    {starred.map(timeframe => {
      const disabled = subMinuteDisabled && isSubMinuteTimeframe(timeframe);
      const btn = <TxButton key={timeframe} variant="tool" size="sm" aria-pressed={sameTimeframe(timeframe, canonicalCurrent)}
        disabled={disabled} title={disabled ? subMinuteReason : undefined}
        onClick={() => void setTimeframe(ctx, panelId, timeframe)}>{timeframeLabel(timeframe)}</TxButton>;
      return disabled
        ? <TxTooltip key={timeframe} label={subMinuteReason}><span className="chart-starlist-tip" title={subMinuteReason}>{btn}</span></TxTooltip>
        : btn;
    })}
    {!starred.some(tf => sameTimeframe(tf, canonicalCurrent)) && <TxButton variant="tool" size="sm" aria-pressed>{timeframeLabel(canonicalCurrent)}</TxButton>}
    <TxPopover flush open={open} onOpenChange={next => { setOpen(next); if (!next) setCustomError(""); }} label={t("Timeframes")}
      trigger={<TxButton variant="tool" size="sm" aria-label={t("Timeframes")}><TxIcon name="chevron-down" /></TxButton>}>
      <div className="chart-tf-pop">
        <StarList
          current={canonicalCurrent}
          matchId={sameTimeframe}
          onStar={id => toggleFavorite(panelId, "timeframes", id)}
          onRemove={id => removeCustomTimeframe(panelId, id)}
          onPick={id => { setOpen(false); void setTimeframe(ctx, panelId, id); }}
          groups={mergedGroups.map(([name, timeframes]) => {
            const isSecondsGroup = timeframes.every(isSubMinuteTimeframe);
            return {
              name,
              disabledHint: subMinuteDisabled && isSecondsGroup ? t("Unavailable") : undefined,
              disabledReason: subMinuteDisabled && isSecondsGroup ? subMinuteReason : undefined,
              rows: timeframes.map(id => {
                const disabled = subMinuteDisabled && isSubMinuteTimeframe(id);
                return {
                  id,
                  label: longName(id),
                  starred: favorites.some(item => sameTimeframe(item, id)),
                  removable: customSet.has(id),
                  disabled,
                  disabledReason: disabled ? subMinuteReason : undefined,
                };
              }),
            };
          })}
        />
        <div className="chart-tf-custom">
          <div className="chart-tf-custom-title">{t("Add custom interval")}</div>
          <div className="chart-tf-custom-row">
            <TxInput
              type="number"
              min="1"
              step="1"
              inputMode="numeric"
              className="chart-tf-custom-num"
              aria-label={t("Interval value")}
              placeholder="1"
              value={customCount}
              onChange={e => { setCustomCount(e.target.value); if (customError) setCustomError(""); }}
              onKeyDown={e => { if (e.key === "Enter") { e.preventDefault(); submitCustom(); } }}
            />
            <TxSelect
              className="chart-tf-custom-unit"
              aria-label={t("Interval unit")}
              value={customUnit}
              onChange={e => { setCustomUnit(e.target.value as CustomTimeframeUnit); if (customError) setCustomError(""); }}
            >
              {CUSTOM_UNIT_OPTIONS.map(opt => <option key={opt.value} value={opt.value}>{opt.label}</option>)}
            </TxSelect>
            <TxButton size="sm" onClick={submitCustom}>{t("Add")}</TxButton>
          </div>
          {customError && <div className="chart-tf-custom-err" role="alert">{customError}</div>}
        </div>
      </div>
    </TxPopover>
  </>;
}
