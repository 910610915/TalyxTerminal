/* Strategy Setup core Run Settings & collapsible Advanced settings section (strictly backend capability-driven). */
import { useState } from "react";
import { t } from "../../i18n";
import { PropertyInput, PropertySelect } from "../../shared/PropertyField";
import { Check, NumberBox, Row } from "../../shared/SettingRows";
import { FundamentalsControls, isEquityUniverse } from "../../shared/FundamentalsControls";
import type { DataSettings } from "../../objects";
import { TxParamGroup, TxParamLayer } from "../../ui";
import type { RunSettings, RunSettingsView, StrategyRun } from "../api";
import {
  magnifierOptionsFor,
  type EventMode,
  type HedgedMarginMode,
  type IntrabarMode,
  type PositionMode,
  type StrategyCapabilities,
} from "../capabilities";
import { executionModePatch, preferredTickKind } from "../runSettings";

export const BENCHMARKS: Record<string, { label: () => string; title?: string }> = {
  hold: { label: () => t("Buy and hold"), title: t("What this strategy trades, bought at the first open and held") },
  none: { label: () => t("None") },
  equal: { label: () => t("Members, equal weight"), title: t("The members of this run's universe, equally weighted each day") },
  symbol: { label: () => t("Symbol"), title: t("Any Market symbol's daily closes, adjusted for splits and dividends") },
};

const RISK_FREE = [["zero", t("Zero")], ["irx", t("USD 13-week T-bill (^IRX)")], ["fixed", t("Fixed…")]] as const;

/** Sync `maxPosition` when raising leverage unless the user explicitly set a distinct position cap. */
export function leveragePatch(
  run: Pick<RunSettings, "maxPosition" | "exchange">,
  storedMaxPosition: unknown,
  nextLeverage: number,
): Record<string, unknown> {
  const patch: Record<string, unknown> = { exchange: { leverage: nextLeverage } };
  const prevLev = run.exchange.leverage;
  if (nextLeverage > prevLev && (storedMaxPosition === undefined || Math.abs(run.maxPosition - prevLev) < 1e-6)) {
    patch.maxPosition = nextLeverage;
  }
  return patch;
}

/** Check whether a cost field is applicable to the current Strategy universe (strictly backend capability-driven). */
export function showsCostField(view: RunSettingsView | null, field: string): boolean {
  if (!view) return false;
  const allowed = view.strategyCapabilities?.applicableCosts ?? view.applicable.costs;
  if (Array.isArray(allowed)) return allowed.includes(field);
  return false;
}

export function RunSettingsSection({
  view,
  caps,
  data,
  timeframe,
  base,
  changed,
  onRun,
  onDataChange,
}: {
  view: RunSettingsView;
  caps: StrategyCapabilities | null;
  data?: DataSettings;
  timeframe?: string;
  base: StrategyRun | null;
  changed: Set<string>;
  onRun(patch: Record<string, unknown>): void;
  onDataChange?(patch: Partial<DataSettings>): void;
}) {
  const run = view.effective;
  const [naming, setNaming] = useState(false);
  const shows = (field: string) => (caps?.applicableExchange ?? view.applicable.exchange ?? []).includes(field);
  const showsCost = (field: string) => showsCostField(view, field);
  const set = (group: "exchange" | "costs", key: string, value: unknown) => onRun({ [group]: { [key]: value } });
  const mark = (...keys: string[]) => keys.some(key => changed.has(key));
  const eventMode: EventMode = run.eventMode ?? caps?.defaults.eventMode ?? "bars";
  const isTickMode = eventMode === "quotes" || eventMode === "trades";
  const intrabar: IntrabarMode = run.intrabar ?? caps?.defaults.intrabar ?? "ohlc";
  const positionMode: PositionMode = run.positionMode ?? caps?.defaults.positionMode ?? "net";
  const hedgedMarginMode: HedgedMarginMode = run.hedgedMarginMode ?? "larger_leg";
  const intrabarChoices = caps?.intrabarModes ?? [];
  const magnifierChoices = magnifierOptionsFor(timeframe ?? "1d", caps);
  const positionChoices = caps?.positionModes ?? [];
  const allowedPositionModes = caps?.allowedPositionModes ?? view.applicable.positionModes ?? [];
  const showPositionMode = (allowedPositionModes.length > 1 || positionMode !== "net") && positionChoices.length > 0;
  const quoteEventCap = caps?.eventModes.find(m => m.id === "quotes");
  const tradeEventCap = caps?.eventModes.find(m => m.id === "trades");
  const marketQuotesOk = caps?.marketEventModes ? caps.marketEventModes.quotes : (quoteEventCap?.enabled !== false);
  const marketTradesOk = caps?.marketEventModes ? caps.marketEventModes.trades : (tradeEventCap?.enabled !== false);
  const marketQuotesReason = marketQuotesOk
    ? undefined
    : (caps?.marketEventModes ? t("Real quote ticks (Bid/Ask) are not available for the current universe's free sources.") : (quoteEventCap?.reason ?? undefined));
  const marketTradesReason = marketTradesOk
    ? undefined
    : (caps?.marketEventModes ? t("Real trade ticks are not available for the current universe's free sources.") : (tradeEventCap?.reason ?? undefined));
  const latencyModeKey = eventMode === "bars" ? `bars:${intrabar}` : eventMode;
  const latencyCap = caps?.latencyControl;
  const latencyDisabled = Boolean(
    latencyCap && (latencyCap.disabledInModes?.length ? latencyCap.disabledInModes.includes(latencyModeKey) : !latencyCap.enabled),
  );
  const latencyReason = latencyDisabled
    ? (latencyCap?.reason ?? latencyCap?.ohlcDisabledReason ?? t("Order latency requires magnifier or tick execution"))
    : undefined;
  const spreadCap = caps?.spreadControl;
  const fixedSpreadDisabled = Boolean(
    spreadCap && (spreadCap.spreadMode === "real_bid_ask" || !spreadCap.fixedSpreadEditable),
  );
  const fixedSpreadReason = fixedSpreadDisabled
    ? (spreadCap?.fixedSpreadReason ?? t("Real Bid/Ask quotes provide the actual spread; fixed spread is not applied."))
    : undefined;
  const halfSpreadAbsDisabled = fixedSpreadDisabled || Boolean(
    spreadCap && (!spreadCap.halfSpreadAbsEnabled || spreadCap.isHeterogeneousFxPool),
  );
  const halfSpreadAbsReason = fixedSpreadDisabled
    ? fixedSpreadReason
    : halfSpreadAbsDisabled
      ? (spreadCap?.halfSpreadAbsReason ?? t("Heterogeneous FX pools cannot share a single price-unit half spread."))
      : undefined;
  const liquidationAutoActive = Boolean(run.exchange.leverage > 1 || run.shorting === "allowed");
  const showLiquidation = shows("liquidation") || liquidationAutoActive;
  const storedLiq = view.stored?.exchange?.liquidation;
  const liquidationChecked = Boolean(
    storedLiq !== undefined ? run.exchange.liquidation : (run.exchange.liquidation || liquidationAutoActive),
  );

  const restoreRun = (path: string) => {
    if (!base) return;
    const [group, key] = path.split(".");
    const prior = base.settings.run as Record<string, any>;
    if (!prior || prior[group] === undefined) return;
    if (!key || group === "riskFree" || group === "benchmark") onRun({ [group]: prior[group] });
    else if (prior[group] && prior[group][key] !== undefined) onRun({ [group]: { [key]: prior[group][key] } });
  };

  const limit = run.limitThroughTicks ?? 0;
  const limitMode = limit === 0 ? "touch" : limit === 1 ? "one" : "many";
  const advancedSummary = [
    t("Position limit {pct}%", { pct: Math.round(run.maxPosition * 100) }),
    run.shorting === "allowed" && view.applicable.shorting ? t("Shorting allowed") : t("Long only"),
    shows("leverage") ? `${run.exchange.leverage}×` : null,
  ].filter(Boolean).join(" · ");

  return (
    <>
      <TxParamLayer title={t("Run settings")} changed={[...changed].filter(key => !key.startsWith("param:")).length} />
      <div className="tx-params-group">
        <Row id="capital" label={t("Capital")} changed={changed.has("capital")} onRevert={() => restoreRun("capital")}>
          <NumberBox label={t("Capital")} value={run.capital} unit={run.currency} min={0} exclusiveMin onValue={next => next !== null && onRun({ capital: next })} />
        </Row>
        {view.isMultiCurrency && view.currencies && view.currencies.length > 1 && (
          <Row id="currency" label={t("Currency")} changed={changed.has("currency")} onRevert={() => restoreRun("currency")}>
            <PropertySelect aria-label={t("Currency")} value={run.currency} onChange={event => onRun({ currency: event.target.value })}>
              {[...new Set([run.currency, ...view.currencies])].map(code => (
                <option key={code} value={code}>{code}</option>
              ))}
            </PropertySelect>
          </Row>
        )}
        {!isTickMode && (
          <Row id="fill" label={t("Fill at")} changed={changed.has("fill")} onRevert={() => restoreRun("fill")}>
            <PropertySelect aria-label={t("Fill at")} value={run.fill} onChange={event => onRun({ fill: event.target.value })}>
              <option value="nextOpen">{t("Next bar open")}</option>
              <option value="nextClose">{t("Next bar close")}</option>
            </PropertySelect>
          </Row>
        )}
        {!isTickMode && intrabarChoices.length > 0 && (
          <Row
            id="intrabar"
            label={t("Intrabar precision")}
            changed={changed.has("intrabar")}
            onRevert={() => restoreRun("intrabar")}
            hint={intrabarChoices.find(item => !item.enabled)?.reason ?? undefined}
          >
            <PropertySelect
              aria-label={t("Intrabar precision")}
              value={intrabar}
              onChange={event => {
                const next = event.target.value as IntrabarMode;
                if (next === "magnifier") {
                  const firstEnabled = magnifierChoices.find(c => c.enabled)?.id;
                  const currentMagValid = run.magnifierTimeframe && magnifierChoices.some(c => c.enabled && c.id === run.magnifierTimeframe);
                  const mag = currentMagValid ? run.magnifierTimeframe : firstEnabled;
                  onRun(executionModePatch(mag ? { intrabar: next, magnifierTimeframe: mag } : { intrabar: next }, caps));
                } else {
                  onRun(executionModePatch({ intrabar: next }, caps));
                }
              }}
            >
              {intrabarChoices.map(opt => (
                <option key={opt.id} value={opt.id} disabled={!opt.enabled} title={opt.reason ?? undefined}>
                  {opt.id === "ohlc" ? t("Same-bar OHLC") : opt.id === "magnifier" ? t("Lower-timeframe magnifier") : t("Real ticks")}
                </option>
              ))}
            </PropertySelect>
          </Row>
        )}
        {!isTickMode && intrabar === "magnifier" && magnifierChoices.length > 0 && (
          <Row id="magnifierTimeframe" label={t("Magnifier interval")} changed={changed.has("magnifierTimeframe")} onRevert={() => restoreRun("magnifierTimeframe")}>
            <PropertySelect
              aria-label={t("Magnifier interval")}
              value={run.magnifierTimeframe ?? magnifierChoices.find(c => c.enabled)?.id ?? ""}
              onChange={event => onRun(executionModePatch({ magnifierTimeframe: event.target.value }, caps))}
            >
              {magnifierChoices.map(opt => (
                <option key={opt.id} value={opt.id} disabled={!opt.enabled} title={opt.reason ?? undefined}>{opt.id}</option>
              ))}
            </PropertySelect>
          </Row>
        )}
        {!isTickMode && intrabar === "tick" && (
          <Row id="tickKind" label={t("Tick source")} changed={changed.has("tickKind")} onRevert={() => restoreRun("tickKind")}>
            <PropertySelect
              aria-label={t("Tick source")}
              value={run.tickKind ?? preferredTickKind(caps)}
              onChange={event => onRun(executionModePatch({ tickKind: event.target.value }, caps))}
            >
              <option value="quotes" disabled={!marketQuotesOk} title={marketQuotesReason}>{t("Quote ticks (Bid/Ask)")}</option>
              <option value="trades" disabled={!marketTradesOk} title={marketTradesReason}>{t("Trade ticks")}</option>
            </PropertySelect>
          </Row>
        )}
        {showPositionMode && (
          <Row
            id="positionMode"
            label={t("Position mode")}
            changed={changed.has("positionMode")}
            onRevert={() => restoreRun("positionMode")}
            hint={positionChoices.find(item => !item.enabled)?.reason ?? undefined}
          >
            <PropertySelect
              aria-label={t("Position mode")}
              value={positionMode}
              onChange={event => onRun({ positionMode: event.target.value })}
            >
              {positionChoices.map(opt => (
                <option key={opt.id} value={opt.id} disabled={!opt.enabled} title={opt.reason ?? undefined}>
                  {opt.id === "net" ? t.c("position mode", "Net") : opt.id === "dual_side" ? t("Dual-side") : t("Ticket (per-order)")}
                </option>
              ))}
            </PropertySelect>
          </Row>
        )}
        {showPositionMode && (positionMode === "dual_side" || positionMode === "ticket") && (
          <Row id="hedgedMarginMode" label={t("Hedged margin")} changed={changed.has("hedgedMarginMode")} onRevert={() => restoreRun("hedgedMarginMode")}>
            <PropertySelect
              aria-label={t("Hedged margin")}
              value={hedgedMarginMode}
              onChange={event => onRun({ hedgedMarginMode: event.target.value })}
            >
              <option value="larger_leg">{t("Larger leg")}</option>
              <option value="both_legs">{t("Both legs")}</option>
            </PropertySelect>
          </Row>
        )}
        <Row
          id="benchmark"
          label={t("Benchmark")}
          hint={run.benchmark.kind === "symbol"
            ? (isEquityUniverse(data, view.markets)
              ? t("Any Market symbol's daily closes, adjusted for splits and dividends")
              : t("Any Market symbol's daily closes"))
            : undefined}
          changed={changed.has("benchmark.kind")}
          onRevert={() => restoreRun("benchmark.kind")}
        >
          <PropertySelect
            aria-label={t("Benchmark")}
            value={naming ? "symbol" : run.benchmark.kind}
            onChange={event => {
              const next = event.target.value;
              setNaming(next === "symbol" && !view.defaults.benchmark.symbol);
              if (next !== "symbol") onRun({ benchmark: { kind: next } });
              else if (view.defaults.benchmark.symbol) onRun({ benchmark: { kind: "symbol", symbol: view.defaults.benchmark.symbol } });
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
                  onRun({ benchmark: { kind: "symbol", symbol } });
                }
              }}
            />
          </Row>
        )}
        <Row
          id="riskFree"
          label={t("Risk-free")}
          hint={run.riskFree.basis === "irx" && run.currency && run.currency.toUpperCase() !== "USD"
            ? t("USD 13-week T-bill (^IRX) is a US Dollar rate; consider Fixed or Zero for {ccy} accounts", { ccy: run.currency.toUpperCase() })
            : undefined}
          changed={changed.has("riskFree.basis")}
          onRevert={() => restoreRun("riskFree.basis")}
        >
          <PropertySelect
            aria-label={t("Risk-free")}
            value={run.riskFree.basis}
            onChange={event => onRun({ riskFree: event.target.value === "fixed" ? { basis: "fixed", pct: run.riskFree.pct ?? 0 } : { basis: event.target.value } })}
          >
            {RISK_FREE.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </PropertySelect>
        </Row>
        {run.riskFree.basis === "fixed" && (
          <Row id="riskFreePct" label={t("Rate")} changed={changed.has("riskFree.pct")} onRevert={() => restoreRun("riskFree.pct")}>
            <NumberBox label={t("Risk-free rate")} value={run.riskFree.pct ?? 0} unit={t("% a year")} boundsUnit="%" min={-5} max={50} onValue={next => next !== null && onRun({ riskFree: { basis: "fixed", pct: next } })} />
          </Row>
        )}
        {showsCost("commissionBps") && (
          <Row
            id="commission"
            label={t("Commission")}
            hint={view.commission ? t("Enter basis points to replace per-share commission. Clear to restore the default.") : undefined}
            changed={changed.has("costs.commissionBps")}
            onRevert={() => restoreRun("costs.commissionBps")}
          >
            <NumberBox
              label={t("Commission")}
              value={run.costs.commissionBps}
              unit={run.costs.commissionBps == null && view.commission
                ? t("${rate}/share · ${min} min", { rate: view.commission.perShare, min: view.commission.minimum })
                : t("bps")}
              boundsUnit={t("bps")}
              min={0}
              max={500}
              allowEmpty
              onValue={next => set("costs", "commissionBps", next)}
            />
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
        {fixedSpreadDisabled && (
          <Row id="spreadMode" label={t.c("trading costs", "Spread")} hint={fixedSpreadReason} changed={false}>
            <span className="qx-ro" title={fixedSpreadReason}>{t("Real Bid/Ask")}</span>
          </Row>
        )}
        {showsCost("halfSpreadBps") && (
          <Row id="halfSpread" label={t("Half spread")} hint={fixedSpreadReason} changed={changed.has("costs.halfSpreadBps")} onRevert={() => restoreRun("costs.halfSpreadBps")}>
            <NumberBox label={t("Half spread")} value={run.costs.halfSpreadBps} unit={t("bps")} min={0} max={1000} disabled={fixedSpreadDisabled} title={fixedSpreadReason} onValue={next => next !== null && set("costs", "halfSpreadBps", next)} />
          </Row>
        )}
      </div>

      <TxParamGroup
        defaultOpen={false}
        title={t("Advanced")}
        summary={advancedSummary}
        changed={mark("maxPosition", "shorting", "limitThroughTicks", "latencyMs", "throttleMs", "minPriceDelta", "minTradeSize", "exchange.leverage", "exchange.liquidation", "exchange.maintenancePct", "exchange.stopTrigger", "exchange.shortMaintenancePct", "costs.marginInterestPct", "costs.halfSpreadAbs", "costs.slippageBps", "costs.impact", "costs.volumeCapPct", "costs.borrowPct", "costs.funding", "costs.swap", "costs.commissionPerLot")}
      >
        <Row id="latencyMs" label={t("Order latency")} hint={latencyReason} changed={changed.has("latencyMs")} onRevert={() => restoreRun("latencyMs")}>
          <NumberBox label={t("Order latency")} value={run.latencyMs ?? caps?.defaults.latencyMs ?? 0} unit={t("ms")} integer min={0} max={60000} disabled={latencyDisabled} title={latencyReason} onValue={next => next !== null && onRun({ latencyMs: Math.round(next) })} />
        </Row>
        {isTickMode && (
          <>
            <Row
              id="throttleMs"
              label={t("Callback throttle")}
              changed={changed.has("throttleMs")}
              onRevert={() => restoreRun("throttleMs")}
              hint={t("Filters strategy callbacks only; order matching always uses 100% of ticks.")}
            >
              <NumberBox label={t("Callback throttle")} value={run.throttleMs ?? caps?.defaults.throttleMs ?? 0} unit={t("ms")} integer min={0} max={3600000} onValue={next => next !== null && onRun({ throttleMs: Math.round(next) })} />
            </Row>
            <Row id="minPriceDelta" label={t("Min price delta")} changed={changed.has("minPriceDelta")} onRevert={() => restoreRun("minPriceDelta")}>
              <NumberBox label={t("Min price delta")} value={run.minPriceDelta ?? 0} min={0} allowEmpty onValue={next => onRun({ minPriceDelta: next ?? 0 })} />
            </Row>
            {eventMode === "trades" && (
              <Row id="minTradeSize" label={t("Min trade size")} changed={changed.has("minTradeSize")} onRevert={() => restoreRun("minTradeSize")}>
                <NumberBox label={t("Min trade size")} value={run.minTradeSize ?? 0} min={0} allowEmpty onValue={next => onRun({ minTradeSize: next ?? 0 })} />
              </Row>
            )}
          </>
        )}
        <Row id="maxPosition" label={t("Max position")} changed={changed.has("maxPosition")} onRevert={() => restoreRun("maxPosition")}>
          <NumberBox label={t("Max position")} value={Math.round(run.maxPosition * 10000) / 100} unit={t("% of equity")} boundsUnit="%" min={0} exclusiveMin max={10000} onValue={next => next !== null && onRun({ maxPosition: next / 100 })} />
        </Row>
        {view.applicable.shorting ? (
          <Row id="shorting" label={t("Shorting")} changed={changed.has("shorting")} onRevert={() => restoreRun("shorting")}>
            <PropertySelect aria-label={t("Shorting")} value={run.shorting} onChange={event => onRun({ shorting: event.target.value })}>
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
        {showLiquidation && (
          <>
            <Check label={t("Liquidate below maintenance")} checked={liquidationChecked} changed={changed.has("exchange.liquidation")} onRevert={() => restoreRun("exchange.liquidation")} onChange={next => set("exchange", "liquidation", next)} />
            {liquidationChecked && (
              <Row id="maintenance" label={t("Maintenance")} changed={changed.has("exchange.maintenancePct")} onRevert={() => restoreRun("exchange.maintenancePct")}>
                <NumberBox label={t("Maintenance")} value={run.exchange.maintenancePct ?? 25} unit="%" min={0} exclusiveMin max={100} onValue={next => next !== null && set("exchange", "maintenancePct", next)} />
              </Row>
            )}
          </>
        )}
        {shows("stopTrigger") && (
          <Row id="stopTrigger" label={t("Stop trigger")} changed={changed.has("exchange.stopTrigger")} onRevert={() => restoreRun("exchange.stopTrigger")}>
            <PropertySelect aria-label={t("Stop trigger")} value={run.exchange.stopTrigger} onChange={event => set("exchange", "stopTrigger", event.target.value)}>
              <option value="last">{t("Last price")}</option>
              <option value="mark">{t("Mark price")}</option>
              <option value="index">{t("Index price")}</option>
            </PropertySelect>
          </Row>
        )}
        {shows("shortMaintenancePct") && liquidationChecked && (
          <Row id="shortMaintenance" label={t("Short maintenance")} changed={changed.has("exchange.shortMaintenancePct")} onRevert={() => restoreRun("exchange.shortMaintenancePct")}>
            <NumberBox label={t("Short maintenance")} value={run.exchange.shortMaintenancePct} unit="%" min={0} exclusiveMin max={100} onValue={next => next !== null && set("exchange", "shortMaintenancePct", next)} />
          </Row>
        )}
        <Row id="slippage" label={t("Slippage")} changed={changed.has("costs.slippageBps")} onRevert={() => restoreRun("costs.slippageBps")}>
          <NumberBox label={t("Slippage")} value={run.costs.slippageBps} unit={t("bps")} min={0} max={1000} onValue={next => next !== null && set("costs", "slippageBps", next)} />
        </Row>
        {showsCost("halfSpreadAbs") && (
          <Row id="halfSpreadAbs" label={t("Half spread, price")} hint={halfSpreadAbsReason} changed={changed.has("costs.halfSpreadAbs")} onRevert={() => restoreRun("costs.halfSpreadAbs")}>
            <NumberBox
              label={t("Half spread, price")}
              value={run.costs.halfSpreadAbs}
              allowEmpty
              unit={run.costs.halfSpreadAbs == null ? t("By instrument") : run.currency}
              boundsUnit={run.currency}
              min={0}
              max={1000}
              disabled={halfSpreadAbsDisabled}
              title={halfSpreadAbsReason}
              onValue={next => set("costs", "halfSpreadAbs", next)}
            />
          </Row>
        )}
        <Row id="limit" label={t("Limit orders")} changed={changed.has("limitThroughTicks")} onRevert={() => restoreRun("limitThroughTicks")}>
          <PropertySelect aria-label={t("Limit orders")} value={limitMode} onChange={event => onRun({ limitThroughTicks: event.target.value === "touch" ? 0 : event.target.value === "one" ? 1 : Math.max(2, limit) })}>
            <option value="touch">{t("Fill on touch")}</option>
            <option value="one">{t("Through 1 tick")}</option>
            <option value="many">{t("Through N ticks")}</option>
          </PropertySelect>
        </Row>
        {limitMode === "many" && (
          <Row id="ticks" label={t("Ticks")} changed={changed.has("limitThroughTicks")} onRevert={() => restoreRun("limitThroughTicks")}>
            <NumberBox label={t("Ticks")} value={limit} unit={t("ticks")} integer min={0} max={100} onValue={next => next !== null && onRun({ limitThroughTicks: Math.max(0, Math.round(next)) })} />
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
        {data && onDataChange && isEquityUniverse(data, view.markets) && (
          <FundamentalsControls data={data} onDataChange={onDataChange} context="strategy" markets={view.markets} />
        )}
        {view.notes && view.notes.length > 0 && (
          <div className="fx-paramnone">{view.notes.join(" · ")}</div>
        )}
      </TxParamGroup>
    </>
  );
}
