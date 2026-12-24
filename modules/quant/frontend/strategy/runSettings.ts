/* Strategy run-setting pure helpers: timeframe durations (via @talyx/vocab), merge/diff/prune, and field labels. */
import { timeframeMs } from "@talyx/vocab";
import { t } from "../i18n";
import type { RunSettings, RunSettingsView } from "./api";
import { magnifierOptionsFor, type StrategyCapabilities } from "./capabilities";
import { BENCHMARKS } from "./Settings";
import { plain } from "../objects";

const VALID_TF_RE = /^[1-9]\d*(?:[smhdwy]|mo|M)$/i;

export const barMs = (timeframe: string): number => {
  const trimmed = String(timeframe ?? "").trim();
  if (!VALID_TF_RE.test(trimmed)) return 86_400_000;
  return timeframeMs(trimmed, true) ?? 86_400_000;
};

export function timeframeLabel(tf: string | undefined, eventMode?: string | undefined): string {
  if (eventMode === "quotes") return t("Quote ticks");
  if (eventMode === "trades") return t("Trade ticks");
  if (!tf) return "";
  if (tf === "quotes") return t("Quote ticks");
  if (tf === "trades") return t("Trade ticks");
  const m = /^(\d+)([smhdw])$/i.exec(tf);
  if (!m) return tf;
  const [, count, unit] = m;
  const u = unit.toLowerCase();
  if (u === "s") return t("{count} s", { count });
  if (u === "m") return t("{count} m", { count });
  if (u === "h") return t("{count} h", { count });
  if (u === "d") return t("{count} d", { count });
  if (u === "w") return t("{count} w", { count });
  return `${count} ${unit}`;
}

export function mergeRun(stored: Record<string, any>, patch: Record<string, any>): Record<string, any> {
  const out: Record<string, any> = { ...stored };
  for (const [key, value] of Object.entries(patch)) {
    if (value === null) delete out[key];
    else if ((key === "exchange" || key === "costs") && typeof value === "object") {
      const merged = { ...(out[key] ?? {}), ...value };
      for (const [name, item] of Object.entries(merged)) if (item === null) delete merged[name];
      if (Object.keys(merged).length) out[key] = merged; else delete out[key];
    } else out[key] = value;
  }
  return out;
}

/** The public API merges nested keys. Send removals explicitly when clearing an override. */
export function runPatch(base: Record<string, any>, next: Record<string, any>): Record<string, any> {
  const patch = { ...next };
  for (const [key, value] of Object.entries(base)) {
    if (!(key in next)) patch[key] = null;
    else if (value && typeof value === "object" && next[key]) patch[key] = runPatch(value, next[key]);
  }
  return patch;
}

export function mergeEffective(effective: RunSettings, patch: Record<string, any>): RunSettings {
  const next: Record<string, any> = { ...effective };
  for (const [key, value] of Object.entries(patch)) {
    next[key] = (key === "exchange" || key === "costs") && value ? { ...(next[key] ?? {}), ...value } : value;
  }
  const explicitLiq = patch.exchange && typeof patch.exchange === "object"
    && patch.exchange.liquidation !== undefined && patch.exchange.liquidation !== null;
  if (!explicitLiq && next.exchange && (Number(next.exchange.leverage) > 1 || next.shorting === "allowed")) {
    next.exchange = { ...next.exchange, liquidation: true };
  }
  if ((next.eventMode ?? "bars") === "bars" && (next.intrabar ?? "ohlc") === "ohlc") {
    next.latencyMs = 0;
  }
  return next as RunSettings;
}

/** Resolve the canonical available `tickKind` for `intrabar="tick"` from Market coverage capabilities (independent of code eventMode limits). */
export function preferredTickKind(
  caps?: StrategyCapabilities | null,
  current?: unknown,
): "quotes" | "trades" {
  const mkt = caps?.marketEventModes;
  const quoteCap = caps?.eventModes?.find(m => m.id === "quotes");
  const tradeCap = caps?.eventModes?.find(m => m.id === "trades");
  const quotesDisabled = mkt ? !mkt.quotes : quoteCap?.enabled === false;
  const tradesDisabled = mkt ? !mkt.trades : tradeCap?.enabled === false;
  const tradesEnabled = mkt ? mkt.trades : tradeCap?.enabled === true;
  const quotesEnabled = mkt ? mkt.quotes : quoteCap?.enabled === true;
  if (current === "trades") {
    return tradesDisabled && quotesEnabled ? "quotes" : "trades";
  }
  if (current === "quotes") {
    return quotesDisabled && tradesEnabled ? "trades" : "quotes";
  }
  return quotesDisabled && tradesEnabled ? "trades" : "quotes";
}

/** Normalize a run settings patch so switching `eventMode` or `intrabar` explicitly clears mutually exclusive keys to `null`. */
export function executionModePatch(
  patch: Record<string, unknown>,
  caps?: StrategyCapabilities | null,
): Record<string, unknown> {
  if (!patch || typeof patch !== "object") return patch;
  const touchesMode = "eventMode" in patch || "intrabar" in patch || "magnifierTimeframe" in patch || "tickKind" in patch;
  if (!touchesMode) return patch;

  const out: Record<string, unknown> = { ...patch };
  if ("eventMode" in out && out.eventMode !== undefined && out.eventMode !== null) {
    if (out.eventMode !== "bars") {
      out.intrabar = null;
      out.magnifierTimeframe = null;
      out.tickKind = null;
      return out;
    }
    if (!("intrabar" in out)) {
      out.intrabar = null;
      out.magnifierTimeframe = null;
      out.tickKind = null;
      return out;
    }
  }

  if ("intrabar" in out) {
    if (out.intrabar === "ohlc" || out.intrabar === null) {
      out.magnifierTimeframe = null;
      out.tickKind = null;
    } else if (out.intrabar === "magnifier") {
      out.tickKind = null;
    } else if (out.intrabar === "tick") {
      out.magnifierTimeframe = null;
      out.tickKind = preferredTickKind(caps, out.tickKind);
    }
    return out;
  }

  if (out.magnifierTimeframe != null) {
    out.tickKind = null;
  } else if (out.tickKind != null) {
    out.magnifierTimeframe = null;
  }
  return out;
}

/** Strip mutually exclusive execution-mode keys on a stored `settings.run` object and normalize `tickKind` for `intrabar="tick"`. */
export function normalizeExecutionRun(
  stored: Record<string, any>,
  caps?: StrategyCapabilities | null,
): Record<string, any> {
  if (!stored || typeof stored !== "object") return stored;
  const out: Record<string, any> = { ...stored };
  const eventMode = out.eventMode ?? "bars";
  if (eventMode !== "bars") {
    delete out.intrabar;
    delete out.magnifierTimeframe;
    delete out.tickKind;
    return out;
  }
  const intrabar = out.intrabar ?? "ohlc";
  if (intrabar === "ohlc") {
    delete out.magnifierTimeframe;
    delete out.tickKind;
  } else if (intrabar === "magnifier") {
    delete out.tickKind;
  } else if (intrabar === "tick") {
    delete out.magnifierTimeframe;
    out.tickKind = preferredTickKind(caps, out.tickKind);
  }
  return out;
}

function pruneExecutionModes(
  out: Record<string, any>,
  caps: StrategyCapabilities | null,
  timeframe?: string,
): void {
  if (caps?.eventModes && out.eventMode) {
    const curOpt = caps.eventModes.find(m => m.id === out.eventMode);
    if (curOpt && !curOpt.enabled) {
      const enabledModes = caps.eventModes.filter(m => m.enabled).map(m => m.id);
      const rec = caps.codeCapabilities?.recommendedEventMode;
      const fallback = (rec && enabledModes.includes(rec) ? rec : enabledModes.includes("bars") ? "bars" : enabledModes[0]) ?? "bars";
      if (fallback === "bars") delete out.eventMode;
      else out.eventMode = fallback;
      delete out.intrabar;
      delete out.magnifierTimeframe;
      delete out.tickKind;
    }
  }
  const effEventMode = out.eventMode ?? caps?.defaults.eventMode ?? "bars";
  if (effEventMode !== "bars") return;
  if (out.intrabar && caps?.intrabarModes) {
    const ibOpt = caps.intrabarModes.find(m => m.id === out.intrabar);
    if (ibOpt && !ibOpt.enabled) {
      delete out.intrabar;
      delete out.magnifierTimeframe;
      delete out.tickKind;
    }
  }
  if (out.intrabar === "magnifier" && timeframe) {
    const finer = magnifierOptionsFor(timeframe, caps).filter(o => o.enabled);
    if (!finer.length) {
      delete out.intrabar;
      delete out.magnifierTimeframe;
    } else if (out.magnifierTimeframe && !finer.some(o => o.id === out.magnifierTimeframe)) {
      delete out.magnifierTimeframe;
    }
  } else if (out.intrabar === "tick") {
    out.tickKind = preferredTickKind(caps, out.tickKind);
  }
}

export function pruneRunForView(
  stored: Record<string, any>,
  view: Pick<RunSettingsView, "applicable" | "strategyCapabilities"> | null,
  timeframe?: string,
): Record<string, any> {
  if (!stored || typeof stored !== "object") return stored;
  const caps = view?.strategyCapabilities ?? null;
  const out: Record<string, any> = normalizeExecutionRun(stored, caps);
  if (!view) return out;
  if (out.shorting === "allowed" && !view.applicable.shorting) delete out.shorting;
  if (out.benchmark && typeof out.benchmark === "object" && out.benchmark.kind && !view.applicable.benchmark.includes(out.benchmark.kind)) {
    delete out.benchmark;
  }
  const allowedPosModes = caps?.allowedPositionModes ?? view.applicable.positionModes;
  if (out.positionMode && Array.isArray(allowedPosModes) && allowedPosModes.length > 0 && !allowedPosModes.includes(out.positionMode)) {
    delete out.positionMode;
    delete out.hedgedMarginMode;
  }
  pruneExecutionModes(out, caps, timeframe);
  if (out.exchange && typeof out.exchange === "object") {
    const allowedEx = new Set(caps?.applicableExchange ?? view.applicable.exchange);
    const leveraged = typeof out.exchange.leverage === "number" && out.exchange.leverage > 1;
    const shortAllowed = out.shorting === "allowed";
    if (leveraged || shortAllowed) {
      allowedEx.add("liquidation");
      allowedEx.add("maintenancePct");
    }
    const ex = Object.fromEntries(Object.entries(out.exchange).filter(([key]) => allowedEx.has(key)));
    if (Object.keys(ex).length) out.exchange = ex; else delete out.exchange;
  }
  const rawCosts = caps?.applicableCosts ?? view.applicable.costs;
  if (out.costs && typeof out.costs === "object" && Array.isArray(rawCosts)) {
    const allowedCosts = new Set([...rawCosts, "slippageBps", "impact", "volumeCapPct"]);
    const costs = Object.fromEntries(Object.entries(out.costs).filter(([key]) => allowedCosts.has(key)));
    if (Object.keys(costs).length) out.costs = costs; else delete out.costs;
  }
  return out;
}

const STORED_TOP_KEYS = [
  "capital", "currency", "maxPosition", "fill", "shorting", "benchmark", "riskFree", "limitThroughTicks",
  "eventMode", "intrabar", "magnifierTimeframe", "tickKind", "positionMode", "hedgedMarginMode",
  "latencyMs", "throttleMs", "minPriceDelta", "minTradeSize",
] as const;

export function stored_of(run: Partial<RunSettings>, view: RunSettingsView | null): Record<string, any> {
  if (view === null) return run as Record<string, any>;
  const out: Record<string, any> = {};
  for (const key of STORED_TOP_KEYS) {
    if (JSON.stringify((run as any)[key]) !== JSON.stringify((view.defaults as any)[key]) && (run as any)[key] !== undefined && (run as any)[key] !== null) {
      out[key] = (run as any)[key];
    }
  }
  for (const group of ["exchange", "costs"] as const) {
    const part = Object.fromEntries(
      Object.entries((run as any)[group] ?? {}).filter(([name, value]) => {
        if (name === "maxLeverage" || name === "feeSource" || value === null) return false;
        return JSON.stringify(value) !== JSON.stringify((view.defaults as any)[group]?.[name]);
      }),
    );
    if (Object.keys(part).length) out[group] = part;
  }
  return out;
}

export const RUN_FIELD_LABELS: Record<string, string> = {
  capital: t("Capital"),
  currency: t("Currency"),
  maxPosition: t("Position limit"),
  fill: t("Fill at"),
  shorting: t("Shorting"),
  eventMode: t("Event mode"),
  intrabar: t("Intrabar precision"),
  magnifierTimeframe: t("Magnifier interval"),
  tickKind: t("Tick source"),
  positionMode: t("Position mode"),
  hedgedMarginMode: t("Hedged margin"),
  latencyMs: t("Order latency"),
  throttleMs: t("Callback throttle"),
  minPriceDelta: t("Min price delta"),
  minTradeSize: t("Min trade size"),
  benchmark: t("Benchmark"),
  "benchmark.kind": t("Benchmark"),
  "benchmark.symbol": t("Benchmark symbol"),
  riskFree: t("Risk-free rate"),
  "riskFree.basis": t("Risk-free"),
  "riskFree.pct": t("Risk-free rate"),
  limitThroughTicks: t("Limit fill"),
  "exchange.leverage": t("Leverage"),
  "exchange.liquidation": t("Liquidation"),
  "exchange.maintenancePct": t("Maintenance"),
  "exchange.shortMaintenancePct": t("Short maintenance"),
  "exchange.stopTrigger": t("Stop trigger"),
  "costs.commissionBps": t("Commission"),
  "costs.commissionPerLot": t("Commission / lot"),
  "costs.feePct": t("Taker fee"),
  "costs.makerPct": t("Maker fee"),
  "costs.halfSpreadBps": t("Half spread"),
  "costs.halfSpreadAbs": t("Half spread"),
  "costs.slippageBps": t("Slippage"),
  "costs.impact": t("Price impact"),
  "costs.volumeCapPct": t("Volume cap"),
  "costs.funding": t("Funding"),
  "costs.swap": t("Overnight swap"),
  "costs.marginInterestPct": t("Margin interest"),
  "costs.borrowPct": t("Borrow rate"),
};

export function readRunPath(source: Record<string, any> | undefined, path: string): unknown {
  if (!source) return undefined;
  const parts = path.split(".");
  let cur: any = source;
  for (const part of parts) {
    if (cur == null || typeof cur !== "object") return undefined;
    cur = cur[part];
  }
  return cur;
}

const ENUM_LABELS: Record<string, Record<string, () => string>> = {
  fill: { nextOpen: () => t("Next bar open"), nextClose: () => t("Next bar close") },
  shorting: { allowed: () => t("Allowed"), off: () => t("Off") },
  eventMode: { quotes: () => t("Quote ticks"), trades: () => t("Trade ticks"), bars: () => t("Bars") },
  intrabar: { magnifier: () => t("Lower-timeframe magnifier"), tick: () => t("Real ticks"), ohlc: () => t("Same-bar OHLC") },
  positionMode: { dual_side: () => t("Dual-side"), ticket: () => t("Ticket (per-order)"), net: () => t.c("position mode", "Net") },
  hedgedMarginMode: { both_legs: () => t("Both legs"), larger_leg: () => t("Larger leg") },
  "riskFree.basis": { zero: () => "0%", irx: () => t("T-bill"), fixed: () => t("Fixed") },
};

function formatObjectFieldValue(path: string, value: Record<string, unknown>): string {
  if (path === "benchmark") {
    const kind = typeof value.kind === "string" ? value.kind : "";
    if (kind === "symbol") return typeof value.symbol === "string" ? value.symbol : t("Symbol");
    return Object.hasOwn(BENCHMARKS, kind) ? BENCHMARKS[kind].label() : String(kind || "—");
  }
  if (path === "riskFree") {
    const basis = typeof value.basis === "string" ? value.basis : "";
    if (basis === "fixed") return `${value.pct ?? 0}%`;
    return basis === "zero" ? "0%" : t("T-bill");
  }
  return t("Setting changed");
}

export function formatRunFieldValue(path: string, value: unknown): string {
  if (value == null) return "—";
  if (typeof value === "boolean") return value ? t("On") : t("Off");
  if (typeof value === "string") {
    const mapped = ENUM_LABELS[path]?.[value];
    if (mapped) return mapped();
    if (path === "benchmark.kind" && Object.hasOwn(BENCHMARKS, value)) return BENCHMARKS[value].label();
    return value;
  }
  if (typeof value === "number") {
    if (path === "maxPosition") return `${Math.round(value * 100)}%`;
    if (path === "riskFree.pct") return `${plain(value, 6)}%`;
    if (path === "latencyMs" || path === "throttleMs") return `${plain(value, 0)} ${t("ms")}`;
    return plain(value, 6);
  }
  return typeof value === "object" ? formatObjectFieldValue(path, value as Record<string, unknown>) : String(value);
}
