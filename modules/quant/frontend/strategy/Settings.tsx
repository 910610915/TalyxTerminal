import { PropertySelect, PropertyInput } from "../shared/PropertyField";
import { CodeSetting } from "../shared/CodeSetting";
/* Strategy Setup pane (Plan A left column):
   - Flat, scannable core strategy parameters (q.param/q.choice/q.pick/q.table) with range inputs for Sweep/Walk-Forward
   - Flat, scannable core run settings (Capital, Fill, Benchmark, Risk-free, Fees & Spread)
   - Collapsible Advanced settings group with concise summary (Leverage, Margin, Liquidation, Limit ticks, Volume cap, Impact, Shorting)
   - Linked immutable library snapshot refs with plain-text version & one-click switch to newer version
   - "Open common code" button
   ZERO Held out group, ZERO halted="close", ZERO native <button>, ZERO status dots. */
import { t } from "../i18n";
import { useState, type ReactNode } from "react";
import { TxButton, TxCheckbox, TxIcon } from "@talyx/sdk";
import { TxParamGroup, TxParamLayer, TxParams } from "../ui";
import type { LibraryItemSummary, ObjectRef, Parameter, ParameterError, ParamValue } from "../objects";
import { Check, NumberBox, Row } from "../shared/SettingRows";
import type { RunSettings, RunSettingsView, StrategyRun } from "./api";
import { RangeBox } from "./validation/RangeBox";
import { EVERY } from "./validation/ranges";
import type { WalkUnit } from "./validation/types";
import type { WalkSettings } from "./validation/useValidation";
import { paramLabel, presetText } from "./names";

export const BENCHMARKS: Record<string, {label: () => string; title?: string}> = {
  hold: {label: () => t("Buy and hold"), title: t("What this strategy trades, bought at the first open and held")},
  none: {label: () => t("None")},
  equal: {label: () => t("Members, equal weight"), title: t("The members of this run's universe, equally weighted each day")},
  symbol: {label: () => t("Symbol"), title: t("Any Market symbol's daily closes, adjusted for splits and dividends")},
};

const RISK_FREE = [["zero", t("Zero")], ["irx", t("T-bill (^IRX)")], ["fixed", t("Fixed…")]] as const;

export function differing(now: unknown, before: unknown, prefix = ""): Set<string> {
  const found = new Set<string>();
  const walk = (a: unknown, b: unknown, path: string) => {
    if (a !== null && typeof a === "object" && !Array.isArray(a)) {
      for (const key of new Set([...Object.keys(a as object), ...Object.keys((b ?? {}) as object)])) {
        walk((a as Record<string, unknown>)[key], ((b ?? {}) as Record<string, unknown>)[key], path ? `${path}.${key}` : key);
      }
    } else if (a !== undefined && b !== undefined && JSON.stringify(a) !== JSON.stringify(b) && !(a === null && b === undefined)) {
      found.add(path);
    }
  };
  walk(now, before, prefix);
  return found;
}

export { paramLabel };

/** Sync `maxPosition` when raising leverage unless the user explicitly set a distinct position cap. */
export function leveragePatch(
  run: Pick<RunSettings, "maxPosition" | "exchange">,
  storedMaxPosition: unknown,
  nextLeverage: number,
): Record<string, unknown> {
  const patch: Record<string, unknown> = {exchange: {leverage: nextLeverage}};
  const prevLev = run.exchange.leverage;
  if (nextLeverage > prevLev && (storedMaxPosition === undefined || Math.abs(run.maxPosition - prevLev) < 1e-6)) {
    patch.maxPosition = nextLeverage;
  }
  return patch;
}

/** Check whether a cost field is applicable to the current Strategy universe. */
export function showsCostField(view: RunSettingsView | null, field: string): boolean {
  if (!view) return false;
  if (Array.isArray(view.applicable.costs)) return view.applicable.costs.includes(field);
  const kind = view.kind;
  switch (field) {
    case "commissionBps": return kind === "stock" || kind === "fx";
    case "commissionPerLot": return kind === "cfd";
    case "feePct": case "makerPct": return kind === "spot" || kind === "perpetual";
    case "halfSpreadBps": return true;
    case "halfSpreadAbs": return kind === "fx" || kind === "cfd";
    case "marginInterestPct": return view.effective.costs.marginInterestPct !== undefined;
    case "borrowPct": return view.effective.costs.borrowPct !== undefined;
    case "funding": return view.effective.costs.funding !== undefined;
    case "swap": return kind === "cfd" || view.effective.costs.swap !== undefined;
    default: return true;
  }
}

export function SettingsColumn({
  view,
  parameters,
  errors,
  params,
  library,
  refs,
  base,
  changed,
  extraChangedCount = 0,
  onParam,
  onRun,
  onRevert,
  onLine,
  onSwitchRef,
  onOpenLibraryVersion,
  ranges,
  rangeErrors,
  combinations,
  onRange,
  walk,
  onWalk,
}: {
  view: RunSettingsView | null;
  parameters: Parameter[];
  errors: ParameterError[];
  params: Record<string, ParamValue>;
  library: LibraryItemSummary[] | null;
  refs: ObjectRef[];
  base: StrategyRun | null;
  changed: Set<string>;
  extraChangedCount?: number;
  onParam(name: string, value: ParamValue): void;
  onRun(patch: Record<string, unknown>): void;
  onRevert(): void;
  onLine(file: string | undefined, line: number): void;
  onSwitchRef(fromVersionId: string, toVersionId: string): void;
  onOpenLibraryVersion(versionId: string): void;
  ranges?: Record<string, string>;
  rangeErrors?: Record<string, string>;
  combinations?: number;
  onRange?(name: string, text: string | null): void;
  walk?: WalkSettings;
  onWalk?(patch: Partial<WalkSettings>): void;
}) {
  const run = view?.effective;
  const [naming, setNaming] = useState(false);
  const shows = (field: string) => view?.applicable.exchange.includes(field) ?? false;
  const showsCost = (field: string) => showsCostField(view, field);
  const set = (group: "exchange" | "costs", key: string, value: unknown) => onRun({[group]: {[key]: value}});
  const mark = (...keys: string[]) => keys.some(key => changed.has(key));
  const restoreRun = (path: string) => {
    if (!base) return;
    const [group, key] = path.split(".");
    const prior = base.settings.run as Record<string, any>;
    if (!prior || prior[group] === undefined) return;
    if (!key || group === "riskFree" || group === "benchmark") onRun({[group]: prior[group]});
    else if (prior[group] && prior[group][key] !== undefined) onRun({[group]: {[key]: prior[group][key]}});
  };

  const codeChanged = [...changed].filter(key => key.startsWith("param:")).length;
  const paramVal = (name: string) => (params[name] !== undefined ? params[name] : parameters.find(item => item.name === name)?.default);
  const visibleParameters = parameters.filter(item => {
    if (!item.showIf) return true;
    return Object.entries(item.showIf).every(([dep, expected]) => {
      const current = paramVal(dep);
      return Array.isArray(expected) ? expected.some(value => value === current) : current === expected;
    });
  });

  const codeField = (item: Parameter): ReactNode => {
    const value = params[item.name] ?? item.default;
    if ((item.type === "int" || item.type === "float") && onRange) {
      return <RangeBox
        label={paramLabel(item).label}
        value={Number(value)}
        unit={paramLabel(item).unit}
        integer={item.type === "int"}
        min={item.min ?? undefined}
        max={item.max ?? undefined}
        range={ranges?.[item.name]}
        error={rangeErrors?.[item.name]}
        onValue={next => onParam(item.name, next)}
        onRange={text => onRange(item.name, text)}
      />;
    }
    if (item.type === "int" || item.type === "float") {
      return <NumberBox
        label={paramLabel(item).label}
        value={Number(value)}
        unit={paramLabel(item).unit}
        integer={item.type === "int"}
        min={item.min ?? undefined}
        max={item.max ?? undefined}
        onValue={next => next !== null && onParam(item.name, next)}
      />;
    }
    if (item.type === "bool") {
      return <TxCheckbox label={item.label === item.name ? t("On") : item.label} checked={Boolean(value)} onCheckedChange={next => onParam(item.name, next)} />;
    }
    if (item.type === "choice") {
      return <PropertySelect
        aria-label={presetText(item.label)}
        value={onRange && ranges?.[item.name] === EVERY ? EVERY : JSON.stringify(value)}
        onChange={event => {
          if (event.target.value === EVERY) {onRange?.(item.name, EVERY); return;}
          onRange?.(item.name, null);
          onParam(item.name, JSON.parse(event.target.value));
        }}
      >
        {(item.options ?? []).map(option => (
          <option key={JSON.stringify(option.value)} value={JSON.stringify(option.value)}>{presetText(option.label)}</option>
        ))}
        {onRange && <option value={EVERY}>{t("Each (sweep)")}</option>}
      </PropertySelect>;
    }
    if (item.type === "table" || item.type === "pick") {
      return <CodeSetting item={item} value={value} change={next => onParam(item.name, next)}/>;
    }
    if (item.type === "library") {
      const items = (library ?? []).filter(entry => !item.kinds?.length || item.kinds.includes(entry.kind));
      const current = typeof value === "string" ? value : (value as unknown as {name?: string} | null)?.name ?? "";
      return <PropertySelect
        aria-label={item.label}
        value={current}
        onChange={event => onParam(item.name, event.target.value)}
      >
        <option value="">{t("None")}</option>
        {items.map(entry => <option key={entry.itemId} value={entry.name}>{entry.name}</option>)}
      </PropertySelect>;
    }
    return <PropertyInput
      aria-label={presetText(item.label)}
      value={typeof value === "object" && value !== null ? JSON.stringify(value) : String(value ?? "")}
      onChange={event => onParam(item.name, event.target.value)}
    />;
  };

  const limit = run?.limitThroughTicks ?? 0;
  const limitMode = limit === 0 ? "touch" : limit === 1 ? "one" : "many";
  const advancedSummary = run
    ? [
        t("Position limit {pct}%", {pct: Math.round(run.maxPosition * 100)}),
        run.shorting === "allowed" && view?.applicable.shorting ? t("Shorting allowed") : t("Long only"),
        shows("leverage") ? `${run.exchange.leverage}×` : null,
      ].filter(Boolean).join(" · ")
    : "";

  const totalChanged = changed.size + extraChangedCount;
  const footer = (
    <div className="qx-setup-footer">
      {totalChanged > 0 && base && (
        <div className="qx-setup-changed">
          <span className="qx-warn">{t("{size} changed since #{number}", { size: totalChanged, number: base.number })}</span>
          <span className="tx-spacer" />
          {changed.size > 0 && <TxButton variant="quiet" size="sm" onClick={onRevert}>{t("Revert")}</TxButton>}
        </div>
      )}
    </div>
  );

  return <TxParams footer={totalChanged > 0 && base ? footer : undefined}>
    <TxParamLayer title={t("Strategy parameters")} changed={codeChanged} />
    {combinations !== undefined && combinations > 1 && (
      <div className="sv-combos">{t("{combinations} combinations in sweep", { combinations })}</div>
    )}
    {errors.map((error, index) => (
      <TxButton
        key={index}
        variant="quiet"
        size="sm"
        className="fx-paramerror"
        onClick={() => error.line && onLine(error.file, error.line)}
      >
        <TxIcon name="alert" /><span>{error.message}</span>
      </TxButton>
    ))}
    <div className="tx-params-group">
      {visibleParameters.map(item =>
        item.type === "bool" && onRange ? (
          <Row
            key={item.name}
            id={`param:${item.name}`}
            label={paramLabel(item).label}
            changed={changed.has(`param:${item.name}`)}
            onRevert={() => {onRange(item.name, null); onParam(item.name, base?.settings.params[item.name] ?? item.default);}}
            hint={item.help ?? undefined}
          >
            <PropertySelect
              aria-label={paramLabel(item).label}
              value={ranges?.[item.name] === EVERY ? "both" : Boolean(params[item.name] ?? item.default) ? "on" : "off"}
              onChange={event => {
                const next = event.target.value;
                if (next === "both") {onRange(item.name, EVERY); return;}
                onRange(item.name, null);
                onParam(item.name, next === "on");
              }}
            >
              <option value="on">{t("On")}</option>
              <option value="off">{t("Off")}</option>
              <option value="both">{t("Both (sweep)")}</option>
            </PropertySelect>
          </Row>
        ) : item.type === "bool" ? (
          <Check
            key={item.name}
            label={item.label}
            checked={Boolean(params[item.name] ?? item.default)}
            changed={changed.has(`param:${item.name}`)}
            onRevert={() => onParam(item.name, base?.settings.params[item.name] ?? item.default)}
            onChange={next => onParam(item.name, next)}
          />
        ) : (
          <Row
            key={item.name}
            id={`param:${item.name}`}
            label={paramLabel(item).label}
            changed={changed.has(`param:${item.name}`)}
            onRevert={() => {onRange?.(item.name, null); onParam(item.name, base?.settings.params[item.name] ?? item.default);}}
            hint={item.help ? presetText(item.help) : t("q.param(\"{name}\")", { name: item.name })}
          >
            {codeField(item)}
          </Row>
        ),
      )}
    </div>
    {!parameters.length && !errors.length && <div className="fx-paramnone">{t("No declared parameters")}</div>}

    {walk && onWalk && combinations !== undefined && combinations > 1 && (() => {
      const unit: WalkUnit = walk.unit ?? "month";
      const unitLabel = unit === "day" ? t.c("unit", "d") : unit === "week" ? t.c("unit", "wk") : t.c("unit", "mo");
      return <>
        <TxParamLayer title={t("Walk-forward")} />
        <div className="tx-params-group">
          <Row id="walk:type" label={t("Window type")} changed={false}>
            <PropertySelect aria-label={t("Window type")} value={walk.windowType} onChange={event => onWalk({windowType: event.target.value as "anchored" | "rolling"})}>
              <option value="rolling">{t("Rolling")}</option>
              <option value="anchored">{t("Anchored")}</option>
            </PropertySelect>
          </Row>
          <Row id="walk:unit" label={t("Window unit")} changed={false}>
            <PropertySelect aria-label={t("Window unit")} value={unit} onChange={event => onWalk({unit: event.target.value as WalkUnit})}>
              <option value="day">{t("Days")}</option>
              <option value="week">{t("Weeks")}</option>
              <option value="month">{t("Months")}</option>
            </PropertySelect>
          </Row>
          <Row id="walk:pickOn" label={t("Train window")} changed={false}>
            <NumberBox label={t("Train window")} value={walk.pickOn} unit={unitLabel} integer min={1} onValue={next => next !== null && onWalk({pickOn: next})} />
          </Row>
          <Row id="walk:trade" label={t("Test window")} changed={false}>
            <NumberBox label={t("Test window")} value={walk.trade} unit={unitLabel} integer min={1} onValue={next => next !== null && onWalk({trade: next})} />
          </Row>
          <Row id="walk:pickBy" label={t("Pick by")} changed={false}>
            <PropertySelect aria-label={t("Pick by")} value={walk.pickBy} onChange={event => onWalk({pickBy: event.target.value as "sharpe" | "cagr" | "calmar"})}>
              <option value="sharpe">{t("Sharpe")}</option>
              <option value="cagr">{t("CAGR")}</option>
              <option value="calmar">{t("Calmar")}</option>
            </PropertySelect>
          </Row>
        </div>
        <p className="sv-walknote">{t("Re-picks from the ranges above across {combinations} combinations per window", { combinations })}</p>
      </>;
    })()}

    {run && view && <>
      <TxParamLayer title={t("Run settings")} changed={[...changed].filter(key => !key.startsWith("param:")).length} />
      <div className="tx-params-group">
        <Row id="capital" label={t("Capital")} changed={changed.has("capital")} onRevert={() => restoreRun("capital")}>
          <NumberBox label={t("Capital")} value={run.capital} unit={run.currency} min={0} exclusiveMin onValue={next => next !== null && onRun({capital: next})} />
        </Row>
        {view.isMultiCurrency && view.currencies && view.currencies.length > 1 && (
          <Row id="currency" label={t("Currency")} changed={changed.has("currency")} onRevert={() => restoreRun("currency")}>
            <PropertySelect aria-label={t("Currency")} value={run.currency} onChange={event => onRun({currency: event.target.value})}>
              {[...new Set([run.currency, ...view.currencies])].map(code => (
                <option key={code} value={code}>{code}</option>
              ))}
            </PropertySelect>
          </Row>
        )}
        <Row id="fill" label={t("Fill at")} changed={changed.has("fill")} onRevert={() => restoreRun("fill")}>
          <PropertySelect aria-label={t("Fill at")} value={run.fill} onChange={event => onRun({fill: event.target.value})}>
            <option value="nextOpen">{t("Next bar open")}</option>
            <option value="nextClose">{t("Next bar close")}</option>
          </PropertySelect>
        </Row>
        <Row id="benchmark" label={t("Benchmark")} changed={changed.has("benchmark.kind")} onRevert={() => restoreRun("benchmark.kind")}>
          <PropertySelect
            aria-label={t("Benchmark")}
            value={naming ? "symbol" : run.benchmark.kind}
            onChange={event => {
              const next = event.target.value;
              setNaming(next === "symbol" && !view.defaults.benchmark.symbol);
              if (next !== "symbol") onRun({benchmark: {kind: next}});
              else if (view.defaults.benchmark.symbol) onRun({benchmark: {kind: "symbol", symbol: view.defaults.benchmark.symbol}});
            }}
          >
            {view.applicable.benchmark.map(item => (
              <option key={item} value={item}>{BENCHMARKS[item]?.label() ?? item}</option>
            ))}
          </PropertySelect>
        </Row>
        {(naming || run.benchmark.kind === "symbol") && (
          <Row id="benchmarkSymbol" label={t("Symbol")} changed={changed.has("benchmark.symbol")} onRevert={() => restoreRun("benchmark.symbol")}>
            <PropertyInput
              key={run.benchmark.symbol}
              aria-label={t("Benchmark symbol")}
              defaultValue={run.benchmark.symbol ?? ""}
              placeholder="US:SPY, CN:000300.SH"
              onBlur={event => {
                const symbol = event.target.value.trim();
                if (symbol && symbol !== run.benchmark.symbol) {
                  setNaming(false);
                  onRun({benchmark: {kind: "symbol", symbol}});
                }
              }}
            />
          </Row>
        )}
        <Row id="riskFree" label={t("Risk-free")} changed={changed.has("riskFree.basis")} onRevert={() => restoreRun("riskFree.basis")}>
          <PropertySelect
            aria-label={t("Risk-free")}
            value={run.riskFree.basis}
            onChange={event => onRun({riskFree: event.target.value === "fixed" ? {basis: "fixed", pct: run.riskFree.pct ?? 0} : {basis: event.target.value}})}
          >
            {RISK_FREE.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </PropertySelect>
        </Row>
        {run.riskFree.basis === "fixed" && (
          <Row id="riskFreePct" label={t("Rate")} changed={changed.has("riskFree.pct")} onRevert={() => restoreRun("riskFree.pct")}>
            <NumberBox label={t("Risk-free rate")} value={run.riskFree.pct ?? 0} unit={t("% a year")} boundsUnit="%" min={-5} max={50} onValue={next => next !== null && onRun({riskFree: {basis: "fixed", pct: next}})} />
          </Row>
        )}
        {showsCost("commissionBps") && (
          <Row id="commission" label={t("Commission")}
            hint={view.commission ? t("Enter basis points to replace per-share commission. Clear to restore the default.") : undefined}
            changed={changed.has("costs.commissionBps")} onRevert={() => restoreRun("costs.commissionBps")}>
            <NumberBox label={t("Commission")} value={run.costs.commissionBps}
              unit={run.costs.commissionBps == null && view.commission
                ? t("${rate}/share · ${min} min", {rate: view.commission.perShare, min: view.commission.minimum})
                : t("bps")}
              boundsUnit={t("bps")}
              min={0} max={500}
              allowEmpty onValue={next => set("costs", "commissionBps", next)} />
          </Row>
        )}
        {showsCost("commissionPerLot") && (
          <Row id="commissionPerLot" label={t("Commission / lot")} changed={changed.has("costs.commissionPerLot")} onRevert={() => restoreRun("costs.commissionPerLot")}>
            <NumberBox label={t("Commission / lot")} value={run.costs.commissionPerLot} unit={run.currency} min={0} max={1000} allowEmpty onValue={next => set("costs", "commissionPerLot", next)} />
          </Row>
        )}
        {showsCost("feePct") && (
          <Row id="feePct" label={t("Taker fee")} changed={changed.has("costs.feePct")} onRevert={() => restoreRun("costs.feePct")}>
            <NumberBox label={t("Taker fee")} value={run.costs.feePct} unit="%" min={0} max={5} allowEmpty onValue={next => set("costs", "feePct", next)} />
          </Row>
        )}
        {showsCost("makerPct") && (
          <Row id="makerPct" label={t("Maker fee")} changed={changed.has("costs.makerPct")} onRevert={() => restoreRun("costs.makerPct")}>
            <NumberBox label={t("Maker fee")} value={run.costs.makerPct} unit="%" min={0} max={5} allowEmpty onValue={next => set("costs", "makerPct", next)} />
          </Row>
        )}
        {showsCost("halfSpreadBps") && (
          <Row id="halfSpread" label={t("Half spread")} changed={changed.has("costs.halfSpreadBps")} onRevert={() => restoreRun("costs.halfSpreadBps")}>
            <NumberBox label={t("Half spread")} value={run.costs.halfSpreadBps} unit={t("bps")} min={0} max={1000} onValue={next => next !== null && set("costs", "halfSpreadBps", next)} />
          </Row>
        )}
      </div>

      <TxParamGroup
        defaultOpen={false}
        title={t("Advanced")}
        summary={advancedSummary}
        changed={mark("maxPosition", "shorting", "limitThroughTicks", "exchange.leverage", "exchange.liquidation", "exchange.maintenancePct", "exchange.stopTrigger", "exchange.shortMaintenancePct", "costs.marginInterestPct", "costs.halfSpreadAbs", "costs.slippageBps", "costs.impact", "costs.volumeCapPct", "costs.borrowPct", "costs.funding", "costs.swap", "costs.commissionPerLot")}
      >
        <Row id="maxPosition" label={t("Max position")} changed={changed.has("maxPosition")} onRevert={() => restoreRun("maxPosition")}>
          <NumberBox label={t("Max position")} value={Math.round(run.maxPosition * 10000) / 100} unit={t("% of equity")} boundsUnit="%" min={0} exclusiveMin max={10000} onValue={next => next !== null && onRun({maxPosition: next / 100})} />
        </Row>
        {view.applicable.shorting ? (
          <Row id="shorting" label={t("Shorting")} changed={changed.has("shorting")} onRevert={() => restoreRun("shorting")}>
            <PropertySelect aria-label={t("Shorting")} value={run.shorting} onChange={event => onRun({shorting: event.target.value})}>
              <option value="allowed">{t("Allowed")}</option>
              <option value="off">{t("Long only")}</option>
            </PropertySelect>
          </Row>
        ) : (
          <Row id="shorting" label={t("Shorting")} changed={false}><span className="qx-ro">{t("Long only")}</span></Row>
        )}
        {shows("leverage") && (
          <Row id="leverage" label={t("Leverage")} changed={changed.has("exchange.leverage")} onRevert={() => restoreRun("exchange.leverage")}>
            <NumberBox label={t("Leverage")} value={run.exchange.leverage} unit="×" min={0} exclusiveMin max={200} onValue={next => next !== null && onRun(leveragePatch(run, view.stored.maxPosition, next))} />
          </Row>
        )}
        {shows("liquidation") && <>
          <Check label={t("Liquidate below maintenance")} checked={run.exchange.liquidation} changed={changed.has("exchange.liquidation")} onRevert={() => restoreRun("exchange.liquidation")} onChange={next => set("exchange", "liquidation", next)} />
          {run.exchange.liquidation && (
            <Row id="maintenance" label={t("Maintenance")} changed={changed.has("exchange.maintenancePct")} onRevert={() => restoreRun("exchange.maintenancePct")}>
              <NumberBox label={t("Maintenance")} value={run.exchange.maintenancePct} unit="%" min={0} exclusiveMin max={100} onValue={next => next !== null && set("exchange", "maintenancePct", next)} />
            </Row>
          )}
        </>}
        {shows("stopTrigger") && (
          <Row id="stopTrigger" label={t("Stop trigger")} changed={changed.has("exchange.stopTrigger")} onRevert={() => restoreRun("exchange.stopTrigger")}>
            <PropertySelect aria-label={t("Stop trigger")} value={run.exchange.stopTrigger} onChange={event => set("exchange", "stopTrigger", event.target.value)}>
              <option value="last">{t("Last price")}</option>
              <option value="mark">{t("Mark price")}</option>
              <option value="index">{t("Index price")}</option>
            </PropertySelect>
          </Row>
        )}
        {shows("shortMaintenancePct") && run.exchange.liquidation && (
          <Row id="shortMaintenance" label={t("Short maintenance")} changed={changed.has("exchange.shortMaintenancePct")} onRevert={() => restoreRun("exchange.shortMaintenancePct")}>
            <NumberBox label={t("Short maintenance")} value={run.exchange.shortMaintenancePct} unit="%" min={0} exclusiveMin max={100} onValue={next => next !== null && set("exchange", "shortMaintenancePct", next)} />
          </Row>
        )}
        <Row id="slippage" label={t("Slippage")} changed={changed.has("costs.slippageBps")} onRevert={() => restoreRun("costs.slippageBps")}>
          <NumberBox label={t("Slippage")} value={run.costs.slippageBps} unit={t("bps")} min={0} max={1000} onValue={next => next !== null && set("costs", "slippageBps", next)} />
        </Row>
        {showsCost("halfSpreadAbs") && (
          <Row id="halfSpreadAbs" label={t("Half spread, price")} changed={changed.has("costs.halfSpreadAbs")} onRevert={() => restoreRun("costs.halfSpreadAbs")}>
            <NumberBox label={t("Half spread, price")} value={run.costs.halfSpreadAbs} allowEmpty unit={run.costs.halfSpreadAbs == null ? t("By instrument") : run.currency} boundsUnit={run.currency} min={0} max={1000}
              onValue={next => set("costs", "halfSpreadAbs", next)} />
          </Row>
        )}
        <Row id="limit" label={t("Limit orders")} changed={changed.has("limitThroughTicks")} onRevert={() => restoreRun("limitThroughTicks")}>
          <PropertySelect aria-label={t("Limit orders")} value={limitMode} onChange={event => onRun({limitThroughTicks: event.target.value === "touch" ? 0 : event.target.value === "one" ? 1 : Math.max(2, limit)})}>
            <option value="touch">{t("Fill on touch")}</option>
            <option value="one">{t("Through 1 tick")}</option>
            <option value="many">{t("Through N ticks")}</option>
          </PropertySelect>
        </Row>
        {limitMode === "many" && (
          <Row id="ticks" label={t("Ticks")} changed={changed.has("limitThroughTicks")} onRevert={() => restoreRun("limitThroughTicks")}>
            <NumberBox label={t("Ticks")} value={limit} unit={t("ticks")} integer min={0} max={100} onValue={next => next !== null && onRun({limitThroughTicks: Math.max(0, Math.round(next))})} />
          </Row>
        )}
        <Row id="impact" label={t("Impact")} changed={changed.has("costs.impact")} onRevert={() => restoreRun("costs.impact")}>
          <NumberBox label={t("Impact")} value={run.costs.impact} min={0} max={10} onValue={next => next !== null && set("costs", "impact", next)} />
        </Row>
        <Row id="volumeCap" label={t("Volume cap")} changed={changed.has("costs.volumeCapPct")} onRevert={() => restoreRun("costs.volumeCapPct")}>
          <NumberBox label={t("Volume cap")} value={run.costs.volumeCapPct} unit={t("% of volume")} boundsUnit="%" min={0} exclusiveMin max={100} allowEmpty onValue={next => set("costs", "volumeCapPct", next)} />
        </Row>
        {showsCost("marginInterestPct") && run.costs.marginInterestPct !== undefined && (
          <Row id="marginInterest" label={t("Margin interest")} changed={changed.has("costs.marginInterestPct")} onRevert={() => restoreRun("costs.marginInterestPct")}>
            <NumberBox label={t("Margin interest")} value={run.costs.marginInterestPct} unit={t("% a year")} boundsUnit="%" min={0} max={100} onValue={next => next !== null && set("costs", "marginInterestPct", next)} />
          </Row>
        )}
        {showsCost("borrowPct") && run.costs.borrowPct !== undefined && (
          <Row id="borrow" label={t("Borrow")} changed={changed.has("costs.borrowPct")} onRevert={() => restoreRun("costs.borrowPct")}>
            <NumberBox label={t("Borrow")} value={run.costs.borrowPct} unit={t("% a year")} boundsUnit="%" min={0} max={100} onValue={next => next !== null && set("costs", "borrowPct", next)} />
          </Row>
        )}
        {showsCost("funding") && run.costs.funding !== undefined && (
          <Check label={t("Funding")} checked={run.costs.funding} changed={changed.has("costs.funding")} onRevert={() => restoreRun("costs.funding")} onChange={next => set("costs", "funding", next)} />
        )}
        {showsCost("swap") && (
          <Check label={t("Overnight swap")} checked={run.costs.swap !== false} changed={changed.has("costs.swap")} onRevert={() => restoreRun("costs.swap")} onChange={next => set("costs", "swap", next)} />
        )}
        {view.notes && view.notes.length > 0 && (
          <div className="fx-paramnone">{view.notes.join(" · ")}</div>
        )}
      </TxParamGroup>
    </>}

    {refs.length > 0 && <>
      <TxParamLayer title={t("Linked snapshots")} />
      <div className="qx-refs-list">
        {refs.map(ref => {
          const hasNewer = Boolean(ref.latestVersionId && ref.latestVersionId !== ref.versionId && (ref.latestVersion ?? 0) > ref.version);
          return (
            <div key={`${ref.param ?? ref.name ?? ref.itemId}:${ref.versionId}`} className="qx-ref-row">
              <div className="qx-ref-head">
                <TxButton variant="quiet" size="sm" className="qx-ref-name" onClick={() => onOpenLibraryVersion(ref.versionId)}>
                  {ref.itemName ?? ref.name ?? ref.itemId}
                </TxButton>
                <span className="qx-ref-ver tx-num">v{ref.version}</span>
              </div>
              {hasNewer && ref.latestVersionId && (
                <div className="qx-ref-upgrade">
                  <span className="qx-warn">{t("Newer snapshot v{version} available", { version: ref.latestVersion ?? "" })}</span>
                  <TxButton size="sm" variant="quiet" onClick={() => onSwitchRef(ref.versionId, ref.latestVersionId!)}>
                    {t("Switch to v{version}", { version: ref.latestVersion ?? "" })}
                  </TxButton>
                </div>
              )}
            </div>
          );
        })}
      </div>
    </>}
  </TxParams>;
}
