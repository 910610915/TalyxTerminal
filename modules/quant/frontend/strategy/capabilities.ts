/* Backend-driven Strategy Capability Registry client, React hook, and workload helpers.
   Single source of truth: GET/POST /strategy/capabilities + read_object(part="options"|"data_defaults"). */
import { useEffect, useState } from "react";
import type { ModuleContext } from "@talyx/sdk";
import { timeframeMs as vocabTimeframeMs } from "@talyx/vocab";
import { route } from "../types";
import type { DataDefaults, DataSettings, Instrument, Kind } from "../objects";
import { symbolEntryId } from "../objects";
import type { CapabilityOption } from "../shared/CapabilityOptionList";
import type { WalkUnit } from "./validation/types";

export type { CapabilityOption };

export type StrategyTimeframe =
  | "1s" | "5s" | "10s" | "15s" | "30s"
  | "1m" | "2m" | "5m" | "10m" | "15m" | "20m" | "30m"
  | "1h" | "4h" | "6h" | "8h" | "12h" | "1d";
export type EventMode = "bars" | "quotes" | "trades";
export type IntrabarMode = "ohlc" | "magnifier" | "tick";
export type PositionMode = "net" | "dual_side" | "ticket";
export type HedgedMarginMode = "larger_leg" | "both_legs";

export interface CodeCapabilities {
  parsed: boolean;
  parseError: { line: number; column: number; message: string } | null;
  callbacks: string[];
  hasEventHandler: boolean;
  hasLegacyOnQuote: boolean;
  supportedEventModes: EventMode[];
  recommendedEventMode: EventMode;
  eventModeReasons: Record<string, string>;
}

export interface StrategyAdmissionRules {
  strategy?: {
    markets?: string[];
    usVenues?: string[];
    cnVenues?: string[];
    hkVenues?: string[];
    twVenues?: string[];
    cryptoVenues?: string[];
    dukascopyFxCodes?: string[];
    equityAssetClasses?: string[];
    fxMetalAssetClasses?: string[];
    blockedAssetClasses?: string[];
  };
}

export interface MarketRuleCapability {
  market: string;
  currency: string;
  positionModes: PositionMode[];
  allowedCosts: string[];
  allowedExchange: string[];
}

export interface DerivativeCapabilities {
  barOrderFlow: boolean;
  openInterest: boolean;
  longShortRatios: boolean;
  takerVolume: boolean;
  liquidations?: boolean;
  derivedValue: boolean;
  fields: string[];
}

export interface LatencyControlCapability {
  enabled: boolean;
  reason: string | null;
  enabledInModes: string[];
  disabledInModes: string[];
  ohlcDisabledReason: string;
}

export interface SpreadControlCapability {
  spreadMode: "real_bid_ask" | "synthetic_fixed";
  fixedSpreadEditable: boolean;
  fixedSpreadReason: string | null;
  halfSpreadAbsEnabled: boolean;
  halfSpreadAbsReason: string | null;
  isHeterogeneousFxPool: boolean;
}

export interface StrategyCapabilities {
  schemaVersion: number;
  markets: string[];
  marketRules: Record<string, MarketRuleCapability>;
  admissionRules?: StrategyAdmissionRules;
  codeCapabilities?: CodeCapabilities | null;
  timeframes: CapabilityOption[];
  eventModes: CapabilityOption[];
  marketEventModes?: { quotes: boolean; trades: boolean };
  intrabarModes: CapabilityOption[];
  positionModes: CapabilityOption[];
  allowedPositionModes: PositionMode[];
  orderTypes: string[];
  applicableCosts: string[];
  applicableExchange: string[];
  derivatives: DerivativeCapabilities;
  latencyControl?: LatencyControlCapability;
  spreadControl?: SpreadControlCapability;
  defaults: {
    eventMode: EventMode;
    intrabar: IntrabarMode;
    positionMode: PositionMode;
    latencyMs: number;
    throttleMs: number;
    recommendedTickSweepThrottleMs: number;
  };
  walkForwardUnits: WalkUnit[];
}

export interface StrategyDataExtra {
  extras?: string[];
  derivedSeries?: { provider: string; key: string }[];
  autoFillTicks?: boolean;
  source?: string | null;
  depthConflictResolution?: "shrink_start_keep_preferred" | "use_deeper_free_source" | null;
}

export type ExtendedDataSettings = Omit<DataSettings, "timeframe"> & StrategyDataExtra & {
  timeframe?: StrategyTimeframe | string;
};

const VALID_TF_RE = /^[1-9]\d*(?:[smhdwy]|mo|M)$/i;

function safeTimeframeMs(tf: string | undefined): number {
  const trimmed = String(tf ?? "").trim();
  if (!VALID_TF_RE.test(trimmed)) return 0;
  return vocabTimeframeMs(trimmed, true) ?? 0;
}

/** Return enabled magnifier timeframes strictly finer than the strategy's primary bar timeframe. */
export function magnifierOptionsFor(
  primaryTimeframe: string | undefined,
  capabilities: StrategyCapabilities | null | undefined,
): CapabilityOption[] {
  const primary = safeTimeframeMs(primaryTimeframe ?? "1d");
  const all = capabilities?.timeframes ?? [];
  return all.filter(item => {
    const ms = safeTimeframeMs(item.id);
    return ms > 0 && ms < primary;
  });
}

export function extractStrategyCapabilities(source: unknown): StrategyCapabilities | null {
  if (!source || typeof source !== "object") return null;
  const rec = source as Record<string, unknown>;
  const direct = rec.strategyCapabilities;
  if (direct && typeof direct === "object" && Array.isArray((direct as StrategyCapabilities).timeframes)) {
    return direct as StrategyCapabilities;
  }
  const nested = rec.strategy;
  if (nested && typeof nested === "object") {
    const inner = (nested as Record<string, unknown>).strategyCapabilities;
    if (inner && typeof inner === "object" && Array.isArray((inner as StrategyCapabilities).timeframes)) {
      return inner as StrategyCapabilities;
    }
  }
  return null;
}

export interface StrategyCapabilitiesRequest {
  symbols?: string[] | null;
  listId?: string | null;
  objectId?: string | null;
  source?: string | null;
  timeframe?: string | null;
  run?: Record<string, unknown> | null;
}

export async function fetchStrategyCapabilities(
  ctx: ModuleContext,
  request?: string[] | StrategyCapabilitiesRequest | null,
): Promise<StrategyCapabilities> {
  const req: StrategyCapabilitiesRequest = Array.isArray(request)
    ? { symbols: request }
    : (request ?? {});
  const clean = (req.symbols ?? []).map(s => s.trim()).filter(Boolean);
  const body: Record<string, unknown> = {};
  if (clean.length > 0) body.symbols = clean;
  if (req.listId) body.listId = req.listId;
  if (req.objectId) body.objectId = req.objectId;
  if (typeof req.source === "string") body.source = req.source;
  if (req.timeframe) body.timeframe = req.timeframe;
  if (req.run && Object.keys(req.run).length > 0) body.run = req.run;
  if (Object.keys(body).length > 0) {
    return route<StrategyCapabilities>(ctx, "POST", "/strategy/capabilities", body);
  }
  return route<StrategyCapabilities>(ctx, "GET", "/strategy/capabilities");
}

/** Normalize live draft execution mode so reverting to default `bars`/`ohlc` still overrides persisted DB `obj.settings.run`. */
export function capabilitiesRunSummary(
  run: Record<string, unknown> | null | undefined,
): Record<string, unknown> | null {
  if (!run) return null;
  return {
    eventMode: run.eventMode ?? "bars",
    intrabar: run.intrabar ?? "ohlc",
    ...(run.tickKind !== undefined && run.tickKind !== null ? { tickKind: run.tickKind } : {}),
  };
}

/** React hook keeping Strategy capabilities synced with the backend registry for the selected universe, timeframe, and code. */
export function useStrategyCapabilities(
  ctx: ModuleContext,
  data: DataSettings | ExtendedDataSettings,
  defaults: DataDefaults | null,
  enabled = true,
  opts?: { objectId?: string | null; projectDigest?: string | null; run?: Record<string, unknown> | null },
): StrategyCapabilities | null {
  const fromDefaults = extractStrategyCapabilities(defaults);
  const symbolIds = (data.symbols ?? []).map(symbolEntryId).filter(Boolean);
  const listId = data.list || data.listId || null;
  const timeframe = data.timeframe ?? null;
  const objectId = opts?.objectId ?? null;
  const projectDigest = opts?.projectDigest ?? null;
  const runArg = capabilitiesRunSummary(opts?.run);
  const key = enabled ? JSON.stringify({ symbolIds, listId, timeframe, objectId, projectDigest, runArg }) : "";
  const [fetched, setFetched] = useState<{ key: string; value: StrategyCapabilities } | null>(null);

  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    void fetchStrategyCapabilities(ctx, {
      symbols: symbolIds.length ? symbolIds : null,
      listId,
      objectId,
      timeframe,
      run: runArg,
    })
      .then(value => { if (alive) setFetched({ key, value }); })
      .catch(() => { /* Fall back to defaults.strategyCapabilities when route is unavailable. */ });
    return () => { alive = false; };
  }, [ctx, enabled, key]);

  if (fetched?.key === key) return fetched.value;
  return fromDefaults;
}

type SearchableInstrument = Pick<Instrument, "venueId" | "marketType" | "assetClass" | "identityVersion">
  & Partial<Pick<Instrument, "symbol" | "displaySymbol" | "contractOrientation" | "quote" | "settle" | "contractSize" | "expiry">>;

function isLinearCryptoSwap(item: SearchableInstrument): boolean {
  return (item.assetClass === "crypto" || item.assetClass === "tokenized_equity")
    && item.contractOrientation === "linear"
    && !!item.settle
    && item.settle === item.quote
    && Number(item.contractSize) > 0
    && item.expiry == null;
}

function normalizeFxCode(raw: string): string {
  const trimmed = raw.trim().toUpperCase();
  const tail = trimmed.includes(":") ? trimmed.slice(trimmed.lastIndexOf(":") + 1) : trimmed;
  return tail.replace(/[/\-_\s]/g, "");
}

function inferEquityKey(
  venueUp: string,
  symUp: string,
  admission?: StrategyAdmissionRules["strategy"] | null,
): string | null {
  const usVenues = new Set(admission?.usVenues ?? ["US", "XNYS", "XNAS", "ARCX", "BATS"]);
  const cnVenues = new Set(admission?.cnVenues ?? ["CN", "XSHG", "XSHE", "BJSE"]);
  const hkVenues = new Set(admission?.hkVenues ?? ["HK", "XHKG"]);
  const twVenues = new Set(admission?.twVenues ?? ["TW", "XTAI", "ROCO", "TWSE", "TPEX"]);
  if (usVenues.has(venueUp)) return "US";
  if (cnVenues.has(venueUp) || /\.(SH|SZ|BJ)$/.test(symUp)) return "CN";
  if (hkVenues.has(venueUp) || symUp.endsWith(".HK")) return "HK";
  if (twVenues.has(venueUp) || /\.(TW|TWO)$/.test(symUp)) return "TW";
  return venueUp || null;
}

function inferFxKey(
  venueUp: string,
  symUp: string,
  admission?: StrategyAdmissionRules["strategy"] | null,
): string | null {
  if (venueUp !== "FX" && venueUp !== "DUKASCOPY" && venueUp !== "SWISSQUOTE") return null;
  if (admission?.dukascopyFxCodes) {
    const allowed = new Set(admission.dukascopyFxCodes.map(c => c.toUpperCase()));
    if (!allowed.has(normalizeFxCode(symUp))) return null;
  }
  return "FX";
}

/** Infer structural market key matching backend Strategy capability registry rules (`admissionRules.strategy`). */
export function inferMarketRuleKey(
  item: SearchableInstrument,
  admission?: StrategyAdmissionRules["strategy"] | null,
): string | null {
  const asset = String(item.assetClass ?? "").toLowerCase();
  const marketType = String(item.marketType ?? "").toLowerCase();
  const venueUp = String(item.venueId ?? "").toUpperCase();
  const rawSymUp = String(item.symbol ?? item.displaySymbol ?? "").trim().toUpperCase();
  const symCodeUp = rawSymUp.includes(":") ? rawSymUp.slice(rawSymUp.indexOf(":") + 1) : rawSymUp;

  if (marketType === "option" || asset === "option") return null;
  if (venueUp.startsWith("MT5:") || venueUp === "MT5" || rawSymUp.startsWith("MT5:") || marketType === "cfd") return "MT5_CFD";
  if (marketType === "future" || symCodeUp.endsWith("=F") || symCodeUp.endsWith("=X")) return null;
  const blockedAssets = new Set(admission?.blockedAssetClasses ?? ["index", "rate", "rates"]);
  if (blockedAssets.has(asset) || symCodeUp.startsWith("^")) return null;
  if (marketType === "swap") return isLinearCryptoSwap(item) ? "CRYPTO_PERP" : null;
  if (asset === "crypto" || asset === "tokenized_equity") return marketType === "spot" ? "CRYPTO_SPOT" : null;
  const fxMetalAssets = new Set(admission?.fxMetalAssetClasses ?? ["fx", "precious_metal", "commodity"]);
  if (fxMetalAssets.has(asset)) return inferFxKey(venueUp, rawSymUp, admission);
  const equityAssets = new Set(admission?.equityAssetClasses ?? ["equity", "stock", "etf", "fund"]);
  return equityAssets.has(asset) ? inferEquityKey(venueUp, symCodeUp, admission) : null;
}

/** Backend-capability-driven instrument admission filter (single source of truth via `capabilities.admissionRules`). */
export function isInstrumentSelectable(
  item: SearchableInstrument,
  kind: Kind = "strategy",
  capabilities?: StrategyCapabilities | null,
): boolean {
  if (item.marketType === "option" || String(item.assetClass) === "option") return false;
  if (kind !== "strategy") {
    if (item.marketType === "swap") return isLinearCryptoSwap(item);
    return true;
  }
  const admission = capabilities?.admissionRules?.strategy ?? null;
  const ruleKey = inferMarketRuleKey(item, admission);
  if (!ruleKey) return false;
  const registered = capabilities?.marketRules && Object.keys(capabilities.marketRules).length > 0
    ? Object.keys(capabilities.marketRules)
    : admission?.markets && admission.markets.length > 0
      ? admission.markets
      : capabilities?.markets;
  if (registered && registered.length > 0) {
    return registered.includes(ruleKey);
  }
  return true;
}

export interface TickWorkloadEstimate {
  estimatedCallbacks: number;
  estimatedDays: number;
  combinations: number;
  throttleMs: number;
  recommendedThrottleMs: number;
  shouldConfirm: boolean;
}

const DEFAULT_TICKS_PER_DAY = 350_000;
const TICK_SWEEP_CONFIRM_CALLBACKS = 2_000_000;

/** Estimate Python callback volume for pure Tick/Trade Sweep or Walk-Forward runs (matches build.md §6.4). */
export function estimateTickSweepWorkload(opts: {
  eventMode: EventMode | string | undefined;
  since?: string;
  until?: string;
  symbolCount: number;
  combinations: number;
  throttleMs: number;
  recommendedThrottleMs?: number;
}): TickWorkloadEstimate {
  const recommendedThrottleMs = opts.recommendedThrottleMs ?? 500;
  const isTick = opts.eventMode === "quotes" || opts.eventMode === "trades";
  const combos = Math.max(1, Math.round(opts.combinations));
  const symbols = Math.max(1, opts.symbolCount);
  const startMs = opts.since ? Date.parse(`${opts.since.slice(0, 10)}T00:00:00Z`) : NaN;
  const endMs = opts.until && opts.until !== "latest" ? Date.parse(`${opts.until.slice(0, 10)}T23:59:59Z`) : Date.now();
  const estimatedDays = Number.isFinite(startMs) && Number.isFinite(endMs) && endMs > startMs
    ? Math.max(1, Math.round((endMs - startMs) / 86_400_000))
    : 30;
  if (!isTick) {
    return { estimatedCallbacks: 0, estimatedDays, combinations: combos, throttleMs: opts.throttleMs, recommendedThrottleMs, shouldConfirm: false };
  }
  const perDayRaw = DEFAULT_TICKS_PER_DAY * symbols;
  const perDayThrottled = opts.throttleMs > 0
    ? Math.min(perDayRaw, Math.round((86_400_000 / opts.throttleMs) * symbols))
    : perDayRaw;
  const estimatedCallbacks = Math.round(perDayThrottled * estimatedDays * combos);
  const shouldConfirm = combos >= 2 && (estimatedCallbacks >= TICK_SWEEP_CONFIRM_CALLBACKS || (opts.throttleMs <= 0 && combos >= 4));
  return {
    estimatedCallbacks,
    estimatedDays,
    combinations: combos,
    throttleMs: opts.throttleMs,
    recommendedThrottleMs,
    shouldConfirm,
  };
}
