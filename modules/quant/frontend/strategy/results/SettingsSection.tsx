/* Strategy Results settings snapshot section, instrument specifications table, and specification footnotes. */
import type { ReactNode } from "react";
import { TxButton } from "@talyx/sdk";
import { t } from "../../i18n";
import type { Parameter } from "../../objects";
import { nf, pct } from "../../shared/format";
import { FundamentalsDataNotes } from "../../shared/FundamentalsControls";
import type { StrategyRun } from "../api";
import { settingName } from "../names";
import { Block, Grid } from "./shared";

const show = (value: unknown) =>
  value === null || value === undefined ? "—"
    : typeof value === "boolean" ? (value ? t("on") : t("off"))
      : typeof value === "number"
        ? value.toLocaleString("en-US", { maximumFractionDigits: Math.abs(value) > 0 && Math.abs(value) < 0.01 ? 8 : 4 })
        : typeof value === "object" ? JSON.stringify(value) : String(value);

const SETTING_VALUE_LABELS: Record<string, Record<string, () => string>> = {
  fill: { nextOpen: () => t("Next bar open"), nextClose: () => t("Next bar close") },
  shorting: { allowed: () => t("Allowed"), off: () => t("Off") },
  halted: { hold: () => t("Hold until trading resumes") },
  "benchmark.kind": {
    hold: () => t("Buy & hold"),
    equal: () => t("Equal-weight hold"),
    symbol: () => t("Symbol"),
    none: () => t("No benchmark"),
  },
  "exchange.stopTrigger": {
    last: () => t("Last price"),
    mark: () => t("Mark price"),
    index: () => t("Index price"),
  },
  "costs.feeSource": { exchange: () => t("Exchange default"), custom: () => t("Custom") },
  "riskFree.basis": {
    zero: () => t("Zero"),
    irx: () => t("USD 13-week T-bill (^IRX)"),
    tbill: () => t("USD 13-week T-bill (^IRX)"),
    fixed: () => t("Fixed"),
  },
  eventMode: { quotes: () => t("Quote ticks"), trades: () => t("Trade ticks"), bars: () => t("Bars") },
  intrabar: { magnifier: () => t("Lower-timeframe magnifier"), tick: () => t("Real ticks"), ohlc: () => t("Same-bar OHLC") },
  tickKind: { quotes: () => t("Quote ticks"), trades: () => t("Trade ticks") },
  positionMode: { dual_side: () => t("Dual-side"), ticket: () => t("Ticket (per-order)"), net: () => t.c("position mode", "Net") },
  hedgedMarginMode: {
    both_legs: () => t("Both legs"),
    gross: () => t("Both legs"),
    larger_leg: () => t("Larger leg"),
    default: () => t("Larger leg"),
  },
  spreadMode: { real_bid_ask: () => t("Real Bid/Ask"), synthetic_fixed: () => t("Synthetic fixed") },
};

function formatStrategySettingValue(key: string, value: unknown): string {
  const bare = key.replace(/^run\./, "");
  if (bare === "latencyMs" || bare === "throttleMs") return `${show(value)} ${t("ms")}`;
  if (typeof value === "string") {
    const mapped = SETTING_VALUE_LABELS[bare]?.[value];
    if (mapped) return mapped();
  }
  return show(value);
}

const LAYER_LABELS: Record<string, string> = {
  "Account": t("Account"),
  "Execution": t("Execution"),
  "Data": t("Data"),
  "Parameters": t("Parameters"),
  "Costs": t("Costs"),
  "Exchange": t("Exchange"),
};

function appendExecutionFidelityRows(data: any, seen: Set<string>, rows: ReactNode[][]) {
  const add = (key: string, label: string, val: ReactNode) => {
    if (seen.has(key)) return;
    seen.add(key);
    rows.push([t("Execution"), label, val]);
  };
  if (data.eventMode) add("eventMode", t("Event mode"), formatStrategySettingValue("eventMode", data.eventMode));
  if (data.intrabar && (!data.eventMode || data.eventMode === "bars")) {
    add("intrabar", t("Intrabar precision"), formatStrategySettingValue("intrabar", data.intrabar));
  }
  if (data.magnifierTimeframe) add("magnifierTimeframe", t("Magnifier interval"), String(data.magnifierTimeframe));
  if (data.tickKind) add("tickKind", t("Tick source"), formatStrategySettingValue("tickKind", data.tickKind));
  if (data.positionMode) add("positionMode", t("Position mode"), formatStrategySettingValue("positionMode", data.positionMode));
  if (data.hedgedMarginMode && data.positionMode && data.positionMode !== "net") {
    add("hedgedMarginMode", t("Hedged margin"), formatStrategySettingValue("hedgedMarginMode", data.hedgedMarginMode));
  }
  if (typeof data.latencyMs === "number") add("latencyMs", t("Order latency"), formatStrategySettingValue("latencyMs", data.latencyMs));
  if (typeof data.ticksProcessed === "number" && data.ticksProcessed > 0) {
    add("ticksProcessed", t("Ticks processed"), nf(data.ticksProcessed, 0));
  }
  if (data.spreadMode) add("spreadMode", t("Spread mode"), formatStrategySettingValue("spreadMode", data.spreadMode));
}

export function formatInstrumentFees(inst: any): string {
  const comm = inst.commission;
  if (comm?.perShare > 0) {
    return t("${rate}/share · ${min} min", { rate: comm.perShare, min: comm.minimum });
  }
  if (comm?.perLot > 0) {
    const amount = inst.currency ? `${show(comm.perLot)} ${inst.currency}` : show(comm.perLot);
    return t("{rate}/lot", { rate: amount });
  }
  if (comm?.bps > 0) {
    return comm.minimum > 0
      ? t("{rate} bps · {min} min", { rate: show(comm.bps), min: show(comm.minimum) })
      : `${show(comm.bps)} ${t("bps")}`;
  }
  const hasMakerTaker = (typeof inst.makerFee === "number" && inst.makerFee > 0)
    || (typeof inst.takerFee === "number" && inst.takerFee > 0)
    || String(inst.market ?? "").startsWith("CRYPTO");
  if (hasMakerTaker && (typeof inst.makerFee === "number" || typeof inst.takerFee === "number")) {
    const maker = typeof inst.makerFee === "number" ? pct(inst.makerFee, 3) : "—";
    const taker = typeof inst.takerFee === "number" ? pct(inst.takerFee, 3) : "—";
    return `${maker} / ${taker}`;
  }
  return "—";
}

export function formatInstrumentSpread(inst: any, spreadMode: unknown): string {
  if (spreadMode === "real_bid_ask") return t("Real Bid/Ask");
  const parts: string[] = [];
  if (typeof inst.cfdSpreadPoints === "number" && inst.cfdSpreadPoints > 0) {
    parts.push(`${show(inst.cfdSpreadPoints)} pt`);
  } else if (typeof inst.halfSpreadAbs === "number" && inst.halfSpreadAbs > 0) {
    parts.push(show(inst.halfSpreadAbs));
  }
  if (typeof inst.halfSpreadBps === "number" && inst.halfSpreadBps > 0) {
    parts.push(`${show(inst.halfSpreadBps)} ${t("bps")}`);
  }
  return parts.length ? parts.join(" + ") : "—";
}

function formatInstrumentSizing(inst: any): string {
  const parts: string[] = [];
  if (typeof inst.contractMultiplier === "number" && inst.contractMultiplier !== 1) parts.push(`×${show(inst.contractMultiplier)}`);
  if (typeof inst.minQty === "number" && inst.minQty > 0) parts.push(`min ${show(inst.minQty)}`);
  if (typeof inst.qtyStep === "number" && inst.qtyStep > 0) parts.push(`step ${show(inst.qtyStep)}`);
  if (typeof inst.priceTick === "number" && inst.priceTick > 0) parts.push(`tick ${show(inst.priceTick)}`);
  return parts.length ? parts.join(" · ") : "—";
}

function InstrumentSpecsBlock({ instruments, spreadMode }: { instruments: any[]; spreadMode: unknown }) {
  return (
    <Block title={t("Instrument specifications")}>
      <Grid
        head={[t("Symbol"), t("Market"), t("Currency"), t("Fees"), t.c("trading costs", "Spread"), t("Sizing"), t("Leverage")]}
        left={[0, 1, 2, 3, 4, 5]}
        rows={instruments.map(inst => [
          inst.symbol ?? inst.instrumentId ?? "—",
          inst.market ?? "—",
          inst.currency ?? "—",
          formatInstrumentFees(inst),
          formatInstrumentSpread(inst, spreadMode),
          formatInstrumentSizing(inst),
          inst.leverage != null
            ? `${show(inst.leverage)}×${inst.liquidationEnabled && inst.maintenanceMarginRate != null ? ` (${pct(inst.maintenanceMarginRate, 1)})` : ""}`
            : "—",
        ])}
      />
    </Block>
  );
}

function SpecFootnotesBlock({ footnotes }: { footnotes: any[] }) {
  return (
    <div className="qx-spec-footnotes" aria-label={t("Specification notes")}>
      <div className="qx-spec-footnotes-head">{t("Specification notes")}</div>
      <ul className="qx-spec-footnotes-list">
        {footnotes.map((fn, idx) => (
          <li key={`${fn.symbol ?? fn.instrumentId ?? idx}-${fn.field ?? idx}`}>
            <span className="tx-num">{fn.symbol ?? fn.instrumentId}</span>
            {" · "}
            <span>{fn.field}</span>
            {fn.fallback != null && <>{" = "}<span className="tx-num">{show(fn.fallback)}</span></>}
            {fn.reason && <>{" — "}<span className="fx-t3">{fn.reason}</span></>}
          </li>
        ))}
      </ul>
    </div>
  );
}

function appendLegacyEffectiveRows(data: any, rows: ReactNode[][]) {
  const effective = data.settings?.run;
  if (!effective) return;
  for (const group of ["costs", "exchange"]) {
    for (const [key, value] of Object.entries(effective[group] ?? {})) {
      if (value != null) {
        const fullKey = `${group}.${key}`;
        rows.push([group === "costs" ? t("Costs") : t("Exchange"), settingName(fullKey), formatStrategySettingValue(fullKey, value)]);
      }
    }
  }
  const commission = data.instruments?.[0]?.commission;
  if (commission?.perShare > 0) {
    rows.push([t("Costs"), t("Commission"), t("${rate}/share · ${min} min", { rate: commission.perShare, min: commission.minimum })]);
  }
  if (commission?.maximumRate) rows.push([t("Costs"), t("Commission cap"), pct(commission.maximumRate, 2)]);
  if (effective.benchmark) {
    rows.push([t("Data"), t("Benchmark"), effective.benchmark.symbol ?? formatStrategySettingValue("benchmark.kind", effective.benchmark.kind)]);
  }
}

function buildSettingsRows(data: any, run: StrategyRun, parameters?: Parameter[]): ReactNode[][] {
  const rows: ReactNode[][] = [];
  const seen = new Set<string>();
  if (Array.isArray(data.layers)) {
    for (const row of data.layers) {
      const bare = String(row.setting ?? "").replace(/^run\./, "");
      seen.add(bare);
      rows.push([LAYER_LABELS[row.layer] ?? row.layer, settingName(row.setting, parameters), formatStrategySettingValue(String(row.setting ?? ""), row.then)]);
    }
  } else {
    if (data.capital != null) rows.push([t("Account"), t("Capital"), `${show(data.capital)} ${data.currency ?? ""}`.trim()]);
    if (data.fill) rows.push([t("Execution"), t("Fill at"), formatStrategySettingValue("fill", data.fill)]);
    if (data.shorting != null) rows.push([t("Execution"), t("Shorting"), formatStrategySettingValue("shorting", data.shorting)]);
    if (data.maxPosition != null) rows.push([t("Account"), t("Max position"), pct(data.maxPosition, 1)]);
    if (data.resolvedUntil) rows.push([t("Data"), t("Resolved until"), String(data.resolvedUntil)]);
    if (data.freezeId) rows.push([t("Data"), t("Freeze ID"), String(data.freezeId)]);
    appendLegacyEffectiveRows(data, rows);
    for (const [k, v] of Object.entries(data.params ?? {})) {
      rows.push([t("Parameters"), settingName(k, parameters), show(v)]);
    }
  }
  if (data.fundamentalsMeta?.filingDateMode) {
    rows.push([
      t("Data"),
      t("Filing dates"),
      data.fundamentalsMeta.filingDateMode === "statutory_lag"
        ? t("Statutory deadline when unavailable")
        : t("Actual filing date only"),
    ]);
  }
  appendExecutionFidelityRows(data, seen, rows);
  const engineBuild = run.engineBuildId ?? (typeof data.engineBuildId === "string" ? data.engineBuildId : null);
  if (engineBuild) {
    rows.push([t("Execution"), t("Engine build"), <span key="eb" className="tx-num fx-t3">{engineBuild}</span>]);
  }
  return rows;
}

export function SettingsSection({ data, run, parameters, onUse }: { data: any; run: StrategyRun; parameters?: Parameter[]; onUse?(): void }) {
  const rows = buildSettingsRows(data, run, parameters);
  return (
    <>
      <Grid head={[t("Layer"), t("Setting"), `#${run.number}`]} left={[0, 1, 2]} rows={rows} />
      {Array.isArray(data.instruments) && data.instruments.length > 0 && (
        <InstrumentSpecsBlock instruments={data.instruments} spreadMode={data.spreadMode} />
      )}
      {Array.isArray(data.specFootnotes) && data.specFootnotes.length > 0 && (
        <SpecFootnotesBlock footnotes={data.specFootnotes} />
      )}
      <FundamentalsDataNotes meta={data.fundamentalsMeta} />
      {onUse && (
        <div className="qx-note2">
          <TxButton size="sm" onClick={onUse}>{t("Apply #{number}'s settings", { number: run.number })}</TxButton>
        </div>
      )}
    </>
  );
}
