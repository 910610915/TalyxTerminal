/* What a setting is called on screen: the label the code declares for a parameter, the form's label for a run or data setting, each with its unit
   as the draft writes it ("Taker fee, %"). A variable name (stop_atr, costs.feePct) is never shown. */
import { t } from "../i18n";
import type { Parameter } from "../objects";

const PARAM_TEXT: Record<string, () => string> = {
  "Fast window": () => t("Fast window"),
  "Signal snapshot": () => t("Signal snapshot"),
  "Allocation snapshot": () => t("Allocation snapshot"),
  "Weight scale": () => t("Weight scale"),
  "Slow window": () => t("Slow window"),
  "Trade the short side": () => t("Trade the short side"),
  "Target weight": () => t("Target weight"),
  "Momentum window": () => t("Momentum window"),
  "Top K names": () => t("Top K names"),
  "Rebalance every N bars": () => t("Rebalance every N bars"),
  "Total invested weight": () => t("Total invested weight"),
  "Band window": () => t("Band window"),
  "Entry z-score": () => t("Entry z-score"),
  "Stop loss": () => t("Stop loss"),
  "Take profit": () => t("Take profit"),
  "Risk per trade": () => t("Risk per trade"),
  "Hold top N": () => t("Hold top N"),
  "Hold buffer": () => t("Hold buffer"),
  "Invested share": () => t("Invested share"),
  "Breakout window": () => t("Breakout window"),
  "bars": () => t("bars"),
  "Rebalance": () => t("Rebalance"),
  "Every N signals": () => t("Every N signals"),
  "Every signal": () => t("Every signal"),
  "Weekly": () => t("Weekly"),
  "Monthly": () => t("Monthly"),
  "Quarterly": () => t("Quarterly"),
  "Yearly": () => t("Yearly"),
  "signals": () => t("signals"),
  "Invested": () => t("Invested"),
  "Weights field": () => t("Weights field"),
  "× equity": () => t("× equity"),
  "Max spread": () => t("Max spread"),
  "Max adverse funding": () => t("Max adverse funding"),
  "Min book imbalance": () => t("Min book imbalance"),
  "Fast EMA": () => t("Fast EMA"),
  "Slow EMA": () => t("Slow EMA"),
  "Flow window": () => t("Flow window"),
  "Flow imbalance threshold": () => t("Flow imbalance threshold"),
  "bps": () => t("bps"),
  "bps / 8h": () => t("bps / 8h"),
  "ticks": () => t("ticks"),
  "trades": () => t("trades"),
  "Weekly to yearly count the exchange days of each instrument's own market": () => t("Weekly to yearly count the exchange days of each instrument's own market"),
};
export const presetText = (text: string | null | undefined): string => (text && PARAM_TEXT[text]?.()) || text || "";

/** A parameter's label as the code declares it; explicit `unit` or a short trailing "(bars)" is its unit ("Lookback (bars)" → Lookback, bars). */
export function paramLabel(item: Pick<Parameter, "name" | "label" | "unit">): {label: string; unit?: string} {
  if (item.unit) return {label: presetText(item.label) || words(item.name), unit: presetText(item.unit)};
  const found = /^(.*\S)\s*\(([^()=;,]{1,10})\)$/.exec(item.label ?? "");
  if (found) return {label: presetText(found[1]), unit: presetText(found[2])};
  if (item.name === "invested" || item.label === "Invested") return {label: presetText(item.label) || words(item.name), unit: t("× equity")};
  return {label: presetText(item.label) || words(item.name)};
}

/** Human-readable time span converted from a `unit="signals"` parameter and the signal's median interval in calendar days. */
export function signalCadenceHint(every: number, intervalDays: number | null | undefined): string | null {
  if (!Number.isFinite(every) || every <= 0 || !intervalDays || !Number.isFinite(intervalDays) || intervalDays <= 0) return null;
  const formatPeriod = (days: number): string => {
    if (days >= 330) {
      const years = Math.max(1, Math.round(days / 365.25));
      return years === 1 ? t("about every year") : t("about every {count} years", { count: years });
    }
    if (days >= 25) {
      const months = Math.max(1, Math.round(days / 30.4375));
      return months === 1 ? t("about every month") : t("about every {count} months", { count: months });
    }
    if (days >= 6) {
      const weeks = Math.max(1, Math.round(days / 7));
      return weeks === 1 ? t("about every week") : t("about every {count} weeks", { count: weeks });
    }
    if (days >= 0.9) {
      const d = Math.max(1, Math.round(days));
      return d === 1 ? t("about daily") : t("about every {count} days", { count: d });
    }
    const hours = Math.max(1, Math.round(days * 24));
    return hours === 1 ? t("about hourly") : t("about every {count} hours", { count: hours });
  };
  const cadence = intervalDays >= 330 ? t("yearly") : intervalDays >= 25 ? t("about monthly") : intervalDays >= 6 ? t("about weekly") : intervalDays >= 0.9 ? t("daily") : t("intraday");
  return t("Signals {cadence} — {span}", { cadence, span: formatPeriod(every * intervalDays) });
}

const NAMES: Record<string, string> = {
  capital: t("Capital"), currency: t("Currency"), reportCurrency: t("Report currency"), maxPosition: t("Max position, × equity"), fill: t("Fill at"), accounts: t("Capital by venue"),
  "benchmark.kind": t("Benchmark"), "benchmark.symbol": t("Benchmark symbol"), limitThroughTicks: t("Limit orders, ticks through"),
  "exchange.leverage": t("Leverage, ×"), "exchange.maxLeverage": t("Leverage cap, ×"), "exchange.marginModel": t("Margin"), "exchange.liquidation": t("Liquidate below maintenance"),
  "exchange.maintenancePct": t("Maintenance, %"), "exchange.stopTrigger": t("Stop trigger"), "exchange.shortMaintenancePct": t("Short maintenance"),
  "costs.feePct": t("Taker fee, %"), "costs.makerPct": t("Maker fee, %"), "costs.feeSource": t("Fees"), "costs.commissionBps": t("Commission, bps"), "costs.commissionPerLot": t("Commission / lot"), "costs.marginInterestPct": t("Margin interest"), "costs.halfSpreadAbs": t("Half spread, price"), "costs.halfSpreadBps": t("Half spread, bps"), "costs.slippageBps": t("Slippage, bps"),
  "costs.impact": t("Impact, σ√q"), "costs.volumeCapPct": t("Volume cap, % ADV"), "costs.funding": t("Funding"), "costs.swap": t("Overnight swap"), "costs.borrowPct": t("Borrow, % a year"),
  executionMode: t("Execution mode"), shorting: t("Shorting"), halted: t("Halted names"), "riskFree.basis": t("Risk-free"), "riskFree.pct": t("Risk-free rate, %"),
  eventMode: t("Event mode"), intrabar: t("Intrabar precision"), magnifierTimeframe: t("Magnifier interval"), tickKind: t("Tick source"),
  positionMode: t("Position mode"), hedgedMarginMode: t("Hedged margin"), latencyMs: t("Order latency"), throttleMs: t("Callback throttle"),
  minPriceDelta: t("Min price delta"), minTradeSize: t("Min trade size"),
  "data.since": t("From"), "data.until": t("To"), "data.timeframe": t("Timeframe"), "data.fillBars": t("Fill bars"), code: t("Code"),
};

/** Words for a name nobody labelled yet: "volumeCapPct" → "Volume cap", "stop_atr" → "Stop atr" (still not the variable). */
function words(name: string): string {
  const last = name.split(".").pop() ?? name;
  const text = last.replace(/(Pct|Bps)$/, "").replace(/([a-z0-9])([A-Z])/g, "$1 $2").replace(/_/g, " ").trim().toLowerCase();
  return text.charAt(0).toUpperCase() + text.slice(1);
}

/** A setting's on-screen name: `param.x` or a declared parameter's name reads its label; run and data keys read the form's label. */
export function settingName(key: string, parameters: readonly Pick<Parameter, "name" | "label">[] = []): string {
  const bare = key.replace(/^(param|run)\./, "");
  const declared = parameters.find(item => item.name === bare);
  if (declared) { const {label, unit} = paramLabel(declared); return unit ? `${label}, ${unit}` : label; }
  return NAMES[bare] ?? words(bare);
}

/** The head line's few parameters as the draft writes them: "lookback 48, stop 2, trailing stop 3". */
export function paramsLine(params: Record<string, unknown>, parameters: readonly Pick<Parameter, "name" | "label">[] = [], count = 3): string {
  return Object.entries(params).slice(0, count).map(([name, value]) => {
    const declared = parameters.find(item => item.name === name);
    const label = (declared ? paramLabel(declared).label : words(name)).toLowerCase();
    return `${label} ${typeof value === "boolean" ? (value ? t("on") : t("off")) : String(value)}`;
  }).join(", ");
}
