import { PropertySelect, PropertyInput } from "../shared/PropertyField";
import { CodeSetting } from "../shared/CodeSetting";
/* Slimmed 3-tier Allocation Setup + PoolSheet dialog:
   - Flat 10 main inputs: Pool (PoolSheet), Currency, Objective (7 primary + 7 in Advanced),
     Risk measure (5 primary), Covariance (default Ledoit-Wolf), Lookback, Frequency (weekly/monthly/quarterly/yearly),
     Min/Max weight, Benchmark, Costs & Risk-free.
   - Collapsible Advanced section with live summary, strictly gated by 14-method capability matrix.
   - PoolSheet dialog: pure symbols, pure immutable strategy_returns snapshot versions (versionId), or mixed pool
     with per-group fee rates (Strategies default 0 bps). ZERO proxy column, ZERO un-published runId pinning. */
import { t } from "../i18n";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  TxButton, TxCheckbox, TxDialog, TxIcon, TxIconButton, TxSkeleton,
  type ModuleContext,
} from "@talyx/sdk";
import { TxParamGroup, TxParamLayer, TxParamRow, TxParams, TxParamValue } from "../ui";
import {QuantSymbolSearch, UniverseEditor, useIndexMaterials, useResearchLists, withSymbol} from "../DataSettings";
import type {Draft} from "../shared/draft";
import {RangeBox} from "../strategy/validation/RangeBox";
import {readAxis} from "./axis";
import { NumberBox } from "../shared/SettingRows";
import { mdy } from "../shared/format";
import {
  symbolEntryDisplay, symbolEntryId, monthsBack, universeText, type Api,
  type DataSettings, type Instrument, type Parameter, type ParameterError, type ParamValue,
} from "../objects";
import { DEFAULTS, groupDisplay } from "./api";
import type {
  AllocationMode,
  BudgetRow,
  CostRow,
  GroupLimitRow,
  MethodCapability,
  PoolRow,
  StrategyLibraryCandidate,
  WorkspaceStrategyCandidate,
} from "./api";
import {
  ADVANCED_OBJECTIVES,
  PRIMARY_COVARIANCES,
  PRIMARY_OBJECTIVES,
  PRIMARY_RISK_MEASURES,
  advancedSummary,
  capabilityOf,
  isFieldVisible,
  isMaxTurnoverDisabled,
} from "./settingsRules";

export const OBJECTIVE_LABELS: Record<string, string> = {
  equal_weight: t("Equal weight"),
  inverse_volatility: t("Inverse volatility"),
  min_risk: t("Minimum risk"),
  max_ratio: t("Maximum ratio"),
  risk_parity: t("Risk parity"),
  hrp: t("Hierarchical risk parity"),
  benchmark_tracking: t("Benchmark tracking"),
  max_utility: t("Maximum utility"),
  max_return: t("Maximum return"),
  risk_budget: t("Risk budget by group"),
  max_diversification: t("Maximum diversification"),
  herc: t("Hierarchical equal risk contribution"),
  nco: t("Nested clusters"),
  schur: t("Schur complementary"),
};

export const RISK_MEASURE_LABELS: Record<string, string> = {
  variance: t("Variance"),
  standard_deviation: t("Standard deviation"),
  cvar: t("CVaR"),
  max_drawdown: t("Max drawdown"),
  cdar: t("CDaR"),
  semi_deviation: t("Semi deviation"),
  semi_variance: t("Semi variance"),
  mean_absolute_deviation: t("Mean absolute deviation"),
  evar: t("EVaR"),
  worst_realization: t("Worst realization"),
  average_drawdown: t("Average drawdown"),
  edar: t("EDaR"),
  first_lower_partial_moment: t("First lower partial moment"),
  ulcer_index: t("Ulcer index"),
  gini_mean_difference: t("Gini mean difference"),
};

export const COVARIANCE_LABELS: Record<string, string> = {
  ledoit_wolf: t("Ledoit-Wolf"),
  empirical: t("Sample"),
  ew: t("Exponentially weighted"),
  denoise: t("Denoised"),
  oas: t("Oracle approximating shrinkage"),
  shrunk: t("Shrunk"),
  gerber: t("Gerber"),
  detone: t("Detoned"),
  graphical_lasso: t("Graphical lasso"),
  geodesic: t("Geodesic shrinkage"),
};

export const FREQUENCY_LABELS: Record<string, string> = {
  daily: t("Daily"),
  weekly: t("Weekly"),
  monthly: t("Monthly"),
  quarterly: t("Quarterly"),
  yearly: t("Yearly"),
};

export const shownDay = (value: string | undefined) =>
  /^\d{4}-\d{2}-\d{2}$/.test(value ?? "") ? mdy(new Date(`${value}T00:00:00Z`)) : (value ?? "");

export function listValues(text:string) {
  return readAxis("lookback", text).values.map(Number);
}

export function defaultGroupBps(group: string): number {
  return (DEFAULTS.costs.find(r => r.group === group) ?? DEFAULTS.costs.find(r => r.group === "Other")!).bps;
}

export function defaultGroupForInstrument(inst: Instrument): string {
  const map: Record<string, string> = {
    equity: "Stocks",
    fund: "Funds",
    crypto: "Crypto",
    commodity: "Commodities",
    fx: "Currencies",
    index: "Indices",
  };
  return map[inst.assetClass ?? ""] ?? "Other";
}

/** Merge Market symbols from data.symbols and strategy entries (snapshots & workspace strategies) from params.pool into unified PoolRow[]. */
export function buildPoolRows(data: DataSettings, rawPool: unknown): PoolRow[] {
  const saved = Array.isArray(rawPool) ? (rawPool as PoolRow[]) : [];
  const byTicker = new Map(saved.filter(r => !r.versionId && !r.strategyObjectId).map(r => [r.instrumentId || r.ticker, r]));
  const rows: PoolRow[] = [];

  for (const sym of data.symbols ?? []) {
    const id = symbolEntryId(sym);
    const ticker = symbolEntryDisplay(sym);
    const existing = byTicker.get(id) ?? byTicker.get(ticker);
    const inst = typeof sym === "string" ? undefined : sym.instrument;
    rows.push({
      ticker,
      name: inst?.name ?? ticker,
      instrumentId: id,
      group: existing?.group || (inst ? defaultGroupForInstrument(inst) : "Other"),
      currency: existing?.currency || inst?.currency || inst?.quote || "",
      from: existing?.from ?? "",
    });
  }

  for (const item of saved) {
    if (!item.versionId && !item.strategyObjectId && !rows.some(r => item.instrumentId ? item.instrumentId === r.instrumentId : r.ticker === item.ticker)) {
      rows.push(item);
    }
    if (item.versionId) {
      rows.push({
        ticker: item.ticker || item.name || item.versionId,
        name: item.name || item.ticker || item.versionId,
        group: item.group || "Strategies",
        currency: item.currency,
        from: item.from ?? "",
        kind: "strategy_returns",
        versionId: item.versionId, version: item.version,
        calendarId: item.calendarId,
        netOfCost: item.netOfCost,
      });
    } else if (item.strategyObjectId) {
      rows.push({
        ticker: item.ticker || item.name || item.strategyObjectId,
        name: item.name || item.ticker || item.strategyObjectId,
        group: item.group || "Strategies",
        currency: item.currency,
        from: item.from ?? "",
        kind: "workspace_strategy",
        strategyObjectId: item.strategyObjectId,
        resolvedRunId: item.resolvedRunId ?? null,
        resolvedRunNumber: item.resolvedRunNumber ?? null,
      });
    }
  }
  return rows;
}

/** Add an immutable strategy_returns snapshot version to pool rows (deduplicated by versionId). */
export function withStrategySnapshot(rows: PoolRow[], snap: StrategyLibraryCandidate): PoolRow[] {
  if (rows.some(r => r.versionId === snap.versionId)) return rows;
  return [
    ...rows,
    {
      ticker: snap.name,
      name: snap.name,
      group: "Strategies",
      currency: snap.currency,
      from: "",
      kind: "strategy_returns",
      versionId: snap.versionId, version: snap.version,
      calendarId: snap.calendarId,
      netOfCost: snap.netOfCost,
    },
  ];
}

/** Add a workspace strategy reference to pool rows (deduplicated by strategyObjectId). */
export function withWorkspaceStrategy(rows: PoolRow[], strategy: WorkspaceStrategyCandidate): PoolRow[] {
  if (rows.some(r => r.strategyObjectId === strategy.objectId)) return rows;
  return [
    ...rows,
    {
      ticker: strategy.name,
      name: strategy.name,
      group: "Strategies",
      currency: strategy.currency ?? "",
      from: "",
      kind: "workspace_strategy",
      strategyObjectId: strategy.objectId,
      resolvedRunId: strategy.runId,
      resolvedRunNumber: strategy.runNumber,
    },
  ];
}

/** Ensure per-group fee rates cover every group in the pool (Strategies defaults to 0 bps). */
export function normalizeGroupCosts(pool: PoolRow[], rawCosts: unknown): CostRow[] {
  const existing = new Map(
    (Array.isArray(rawCosts) ? (rawCosts as CostRow[]) : []).map(r => [r.group, Number(r.bps ?? 0)]),
  );
  const groups = Array.from(new Set(pool.map(r => r.group || "Other")));
  return groups.map(group => ({
    group,
    bps: existing.has(group) ? existing.get(group)! : defaultGroupBps(group),
  }));
}

/** Client-side format validation for custom allocation benchmark text ("SPY 60%, IEF 40%" or "QQQ"). */
export function benchmarkSyntaxError(text: string): string | null {
  const raw = text.trim();
  if (!raw) return null;
  const pieces = raw.split(",").map(part => part.trim());
  if (pieces.some(part => part === "")) return t("Finish the benchmark entry after the comma");
  let total = 0;
  for (const piece of pieces) {
    const words = piece.split(/\s+/);
    if (words.length > 2) return t("Write each entry as SYMBOL or SYMBOL 60%");
    if (words.length === 1) {
      if (pieces.length > 1) return t("Give each symbol a percent weight adding up to 100%");
      total += 100;
    } else {
      if (!words[1].endsWith("%")) return t("Write weights as percentages, e.g. SPY 60%, IEF 40%");
      const weight = Number(words[1].slice(0, -1));
      if (!Number.isFinite(weight) || weight <= 0) return t("Each weight must be a positive percent");
      total += weight;
    }
  }
  if (Math.abs(total - 100) > 1e-3) return t("Weights add up to {total}%, must be 100%", { total: Number(total.toFixed(2)) });
  return null;
}

export interface AllocationFieldErrors {
  min_weight?: string;
  max_weight?: string;
  min_return?: string;
  net?: string;
  max_turnover?: string;
  max_tracking?: string;
  risk_cap?: string;
  budget: Record<string, string>;
  budgetTotal?: string;
  group_limits: Record<string, { min?: string; max?: string }>;
  first: string | null;
}

function parseOptionalNumber(raw: unknown): { empty: true } | { empty: false; ok: false } | { empty: false; ok: true; value: number } {
  const text = raw === null || raw === undefined ? "" : String(raw).trim();
  if (text === "") return { empty: true };
  if (text === "-" || text === "." || text === "-.") return { empty: false, ok: false };
  const value = Number(text);
  return Number.isFinite(value) ? { empty: false, ok: true, value } : { empty: false, ok: false };
}

/** Client-side field validation matching `allocation_limits.py` bounds for all raw numeric inputs. */
export function allocationFieldErrors(
  values: Record<string, unknown>,
  capabilities: Record<string, MethodCapability>,
  groups: string[],
): AllocationFieldErrors {
  const objective = String(values.objective ?? DEFAULTS.objective);
  const caps = capabilityOf(objective, capabilities);
  const turnoverDisabled = isMaxTurnoverDisabled(values, capabilities);
  const errors: AllocationFieldErrors = { budget: {}, group_limits: {}, first: null };
  const recordFirst = (msg: string | undefined) => {
    if (msg && !errors.first) errors.first = msg;
  };

  if (caps.assetBounds) {
    const minP = parseOptionalNumber(values.min_weight);
    const maxP = parseOptionalNumber(values.max_weight);
    if (!minP.empty && !minP.ok) {
      errors.min_weight = t("Enter a valid percentage");
    } else if (!minP.empty && minP.ok && minP.value < 0 && !caps.short) {
      errors.min_weight = t("Must be at least 0% (this method does not support short positions)");
    }
    if (!maxP.empty && !maxP.ok) {
      errors.max_weight = t("Enter a valid percentage");
    }
    if (!minP.empty && minP.ok && !maxP.empty && maxP.ok && minP.value > maxP.value) {
      if (!errors.min_weight) errors.min_weight = t("Must be at most {max}%", { max: maxP.value });
      if (!errors.max_weight) errors.max_weight = t("Must be at least {min}%", { min: minP.value });
    }
    recordFirst(errors.min_weight);
    recordFirst(errors.max_weight);
  }

  if (caps.budget && groups.length > 0) {
    const savedBudget = Array.isArray(values.budget) ? (values.budget as BudgetRow[]) : [];
    let sum = 0;
    let hasInvalidRow = false;
    for (const group of groups) {
      const found = savedBudget.find(r => r.group === group);
      const rawShare = found ? found.share : 100 / groups.length;
      const parsed = parseOptionalNumber(rawShare);
      if (parsed.empty || !parsed.ok || parsed.value < 0) {
        errors.budget[group] = t("Must be 0% or more");
        hasInvalidRow = true;
        recordFirst(errors.budget[group]);
      } else {
        sum += parsed.value;
      }
    }
    if (hasInvalidRow || !Number.isFinite(sum)) {
      errors.budgetTotal = t("Enter a non-negative percentage for each group (must sum to 100%)");
      recordFirst(errors.budgetTotal);
    } else if (Math.abs(sum - 100) > 1e-6) {
      errors.budgetTotal = t("Risk budget shares sum to {sum}%, must be 100%", { sum: Number(sum.toFixed(2)) });
      recordFirst(errors.budgetTotal);
    }
  }

  if (caps.minReturn) {
    const parsed = parseOptionalNumber(values.min_return);
    if (!parsed.empty && !parsed.ok) {
      errors.min_return = t("Enter a valid percentage");
      recordFirst(errors.min_return);
    }
  }

  if (caps.groupBounds && groups.length > 0) {
    const savedLimits = Array.isArray(values.group_limits) ? (values.group_limits as GroupLimitRow[]) : [];
    for (const group of groups) {
      const found = savedLimits.find(r => r.group === group);
      const minP = parseOptionalNumber(found?.min ?? "");
      const maxP = parseOptionalNumber(found?.max ?? "");
      const rowErr: { min?: string; max?: string } = {};
      if (!minP.empty && !minP.ok) rowErr.min = t("Enter a valid percentage");
      if (!maxP.empty && !maxP.ok) rowErr.max = t("Enter a valid percentage");
      if (!minP.empty && minP.ok && !maxP.empty && maxP.ok && minP.value > maxP.value) {
        if (!rowErr.min) rowErr.min = t("Must be at most {max}%", { max: maxP.value });
        if (!rowErr.max) rowErr.max = t("Must be at least {min}%", { min: minP.value });
      }
      if (rowErr.min || rowErr.max) {
        errors.group_limits[group] = rowErr;
        recordFirst(rowErr.min ?? rowErr.max);
      }
    }
  }

  if (caps.maxTurnover && !turnoverDisabled) {
    const parsed = parseOptionalNumber(values.max_turnover);
    if (!parsed.empty && (!parsed.ok || parsed.value < 0)) {
      errors.max_turnover = t("Must be 0% or more");
      recordFirst(errors.max_turnover);
    }
  }

  if (caps.tracking) {
    const parsed = parseOptionalNumber(values.max_tracking);
    if (!parsed.empty && (!parsed.ok || parsed.value <= 0)) {
      errors.max_tracking = t("Must be above 0%");
      recordFirst(errors.max_tracking);
    }
  }

  if (caps.riskCaps.length > 0) {
    const parsed = parseOptionalNumber(values.risk_cap);
    if (!parsed.empty && (!parsed.ok || parsed.value <= 0)) {
      errors.risk_cap = t("Must be above 0%");
      recordFirst(errors.risk_cap);
    }
  }

  {
    const parsed = parseOptionalNumber(values.net);
    if (!parsed.empty) {
      if (!parsed.ok) {
        errors.net = t("Enter a valid percentage");
      } else if (!caps.net && (parsed.value < 0 || parsed.value > 100)) {
        errors.net = t("Must be between 0% and 100%");
      }
      recordFirst(errors.net);
    }
  }

  return errors;
}

type PoolProps = {
  ctx: ModuleContext;
  api: Api;
  draft: Draft;
  objectId: string;
  data: DataSettings;
  values: Record<string, unknown>;
  pool: PoolRow[];
  costs: CostRow[];
  snapshots: StrategyLibraryCandidate[] | null;
  workspaceStrategies?: WorkspaceStrategyCandidate[] | null;
  onClose(): void;
  onLoadSnapshots(): void;
  onLoadWorkspaceStrategies?(): void;
  onApply(data:DataSettings, pool:PoolRow[], costs:CostRow[], extra:Record<string, unknown>, code?:string):Promise<void>;
};

export function PoolSheet({open, ...props}: PoolProps & {open:boolean}) {
  return open ? <EditPool {...props}/> : null;
}

export function poolImpact(before: PoolRow[], after: PoolRow[], values:Record<string, unknown>) {
  const current = new Set(after.map(row => row.group));
  const old = new Set(before.map(row => row.group));
  const removed = [...old].filter(group => !current.has(group));
  const limits = (values.group_limits as GroupLimitRow[] | undefined) ?? [];
  const budget = (values.budget as BudgetRow[] | undefined) ?? [];
  const changedBudget = budget.length > 0 && (!!removed.length || [...current].some(group => !old.has(group)));
  return {removed, changedBudget, limits:limits.filter(row => !removed.includes(row.group))};
}

/** All edits, including membership and associated fees, are staged until Apply. */
function EditPool({ctx, api, draft, objectId, data, values, pool:initial, costs:initialCosts, snapshots, workspaceStrategies = null, onClose, onLoadSnapshots, onLoadWorkspaceStrategies, onApply}: PoolProps) {
  const [selection, setSelection] = useState(data);
  const [code, setCode] = useState<string | undefined>();
  const [pool, onPoolChange] = useState(initial);
  const [costs, onCostsChange] = useState(initialCosts);
  const dynamic = !!(selection.universe || selection.list || selection.listId || selection.index);
  const [editingSource, setEditingSource] = useState(false);
  const [addingSymbol, setAddingSymbol] = useState(!dynamic && initial.length === 0);
  const [addingStrategy, setAddingStrategy] = useState(false);
  const [addingWorkspaceStrategy, setAddingWorkspaceStrategy] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const {items:lists,error:listsError} = useResearchLists(ctx,api);
  const indexes = useIndexMaterials(ctx);
  const impact = poolImpact(initial, pool, values);
  const [shares, setShares] = useState<Record<string,string>>({});
  const effectiveCosts = useMemo(
    () => (dynamic && pool.length === 0 ? (costs.length ? costs : [{ group: "Stocks", bps: defaultGroupBps("Stocks") }]) : normalizeGroupCosts(pool, costs)),
    [dynamic, pool, costs],
  );
  const active = effectiveCosts.map(row => row.group);
  const budget = (values.budget as BudgetRow[] | undefined) ?? [];
  const nextBudget = active.map(group => ({group,share:shares[group] ?? budget.find(row => row.group === group)?.share ?? ""}));
  const total = nextBudget.reduce((sum,row) => sum + Number(row.share),0);
  const badBudgetShare = nextBudget.some(row => {
    const raw = String(row.share ?? "").trim();
    if (!raw) return true;
    const n = Number(raw);
    return !Number.isFinite(n) || n < 0;
  });
  const invalidBudget = impact.changedBudget && nextBudget.length > 0 &&
    (badBudgetShare || !Number.isFinite(total) || Math.abs(total - 100) > 1e-6);

  useEffect(() => {
    if (addingStrategy && snapshots === null) onLoadSnapshots();
  }, [addingStrategy, snapshots, onLoadSnapshots]);
  useEffect(() => {
    if ((addingWorkspaceStrategy || pool.some(r => Boolean(r.strategyObjectId))) && workspaceStrategies === null) {
      onLoadWorkspaceStrategies?.();
    }
  }, [addingWorkspaceStrategy, pool, workspaceStrategies, onLoadWorkspaceStrategies]);

  const updateSelection = (next:DataSettings, nextCode?:string) => {
    const keep = new Set((next.symbols ?? []).map(symbolEntryId));
    setSelection({...next, timeframe:"1d"});
    setCode(nextCode);
    onPoolChange(buildPoolRows(next, pool.filter(r => Boolean(r.versionId || r.strategyObjectId) || (Boolean(r.instrumentId) && keep.has(r.instrumentId!)))));
    setEditingSource(false);
  };
  const onRemoveSymbol = (id:string) => {
    updateSelection({...selection,symbols:selection.symbols?.filter(item => symbolEntryId(item) !== id)});
  };
  const apply = async () => {
    if (busy || invalidBudget) return;
    const extra:Record<string,unknown> = {};
    if (impact.removed.length && Array.isArray(values.group_limits)) extra.group_limits = impact.limits;
    if (impact.changedBudget) extra.budget = nextBudget.map(row => ({group:row.group, share:Number(row.share)}));
    setBusy(true);
    try {
      const next:DataSettings = {...selection,timeframe:"1d",since:selection.since ?? monthsBack(24),until:selection.until ?? "latest"};
      await onApply(next, pool, effectiveCosts, extra, code);
      onClose();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {setBusy(false);}
  };

  if (editingSource) return <UniverseEditor ctx={ctx} api={api} kind="allocation" draft={draft} objectId={objectId}
    data={selection} lists={lists} indexes={indexes} busy={busy} multiple error={listsError} onClose={() => setEditingSource(false)}
    onApply={updateSelection}/>;

  const marketRows = pool.filter(r => !r.versionId && !r.strategyObjectId);
  const strategyRows = pool.filter(r => Boolean(r.versionId || r.strategyObjectId));
  const usedVersionIds = new Set(strategyRows.map(r => r.versionId).filter(Boolean));
  const usedStrategyIds = new Set(strategyRows.map(r => r.strategyObjectId).filter(Boolean));
  const availableSnapshots = (snapshots ?? []).filter(s => !usedVersionIds.has(s.versionId));
  const availableWorkspaceStrategies = (workspaceStrategies ?? []).filter(s => !usedStrategyIds.has(s.objectId));
  const wsById = new Map((workspaceStrategies ?? []).map(s => [s.objectId, s]));

  const rowIdentity = (row: PoolRow) => row.versionId ?? row.strategyObjectId ?? row.instrumentId ?? row.ticker;
  const updateRow = (target: PoolRow, patch: Partial<PoolRow>) => {
    const id = rowIdentity(target);
    onPoolChange(
      pool.map(row => (rowIdentity(row) === id ? { ...row, ...patch } : row)),
    );
  };

  const setGroupCost = (group: string, bps: number) => {
    const next = effectiveCosts.map(c => (c.group === group ? { group, bps } : c));
    onCostsChange(next);
  };

  return (
    <TxDialog
      open
      onOpenChange={next => {if (!next && !busy) onClose();}}
      title={t("Asset & strategy pool")}
      size="standard"
      footer={
        <>
          <TxButton size="sm" disabled={busy} onClick={onClose}>{t("Cancel")}</TxButton>
          <TxButton size="sm" variant="primary" disabled={invalidBudget || pool.some(row => !row.group.trim())} loading={busy}
            onClick={() => void apply()}>{t("Apply")}</TxButton>
        </>
      }
    >
      <div className="al-poolsheet">
        <div className="qx-data-symbols">
          {!dynamic && <TxButton size="sm" aria-pressed={addingSymbol} onClick={() => { setAddingStrategy(false); setAddingWorkspaceStrategy(false); setAddingSymbol(v => !v); }}>
            <TxIcon name="plus" />
            <span>{t("Symbols")}</span>
          </TxButton>}
          <TxButton size="sm" aria-pressed={addingStrategy} onClick={() => { setAddingSymbol(false); setAddingWorkspaceStrategy(false); setAddingStrategy(v => !v); }}>
            <TxIcon name="bookmark" />
            <span>{t("Add strategy snapshot")}</span>
          </TxButton>
          {onLoadWorkspaceStrategies && (
            <TxButton size="sm" aria-pressed={addingWorkspaceStrategy} onClick={() => { setAddingSymbol(false); setAddingStrategy(false); setAddingWorkspaceStrategy(v => !v); }}>
              <TxIcon name="bolt" />
              <span>{t("Add workspace strategy")}</span>
            </TxButton>
          )}
          <TxButton size="sm" variant="quiet" onClick={() => {setAddingSymbol(false);setAddingStrategy(false);setAddingWorkspaceStrategy(false);setEditingSource(true);}}>
            {t("Universe")}<TxIcon name="chevron"/>
          </TxButton>
        </div>
        {error && <span className="qx-error" role="alert">{error}</span>}
        {dynamic &&
          <div>{t("Universe")} · {universeText(selection,lists,indexes.items)}</div>}
        {addingSymbol && !dynamic && <div className="qd-pool-search">
          <QuantSymbolSearch ctx={ctx} kind="allocation" selected={new Set((selection.symbols ?? []).map(symbolEntryId))}
            onSelected={inst => {
              if (marketRows.some(row => row.instrumentId === inst.instrumentId)) onRemoveSymbol(inst.instrumentId);
              else updateSelection(withSymbol(selection, inst));
            }} onClosed={() => setAddingSymbol(false)}/>
        </div>}
        {impact.removed.length > 0 && <p className="fx-attn">
          {t("Removing these groups also removes their fees and limits: {groups}", {groups:impact.removed.map(groupDisplay).join(", ")})}
        </p>}
        {impact.changedBudget && nextBudget.map(row => {
          const parsed = parseOptionalNumber(row.share);
          const rowErr = parsed.empty || !parsed.ok || parsed.value < 0 ? t("Must be 0% or more") : undefined;
          return <TxParamRow key={row.group} label={groupDisplay(row.group)}>
            <PropertyInput numeric aria-label={groupDisplay(row.group)} aria-invalid={Boolean(rowErr) || undefined} problem={rowErr} value={row.share} suffix="%"
              onChange={event => setShares({...shares, [row.group]:event.target.value})}/>
          </TxParamRow>;
        })}
        {invalidBudget && <span className="qx-error" role="alert">
          {Number.isFinite(total)
            ? t("Risk budget shares sum to {sum}%, must be 100%", { sum: Number(total.toFixed(2)) })
            : t("Enter a non-negative percentage for each group (must sum to 100%)")}
        </span>}

        {addingStrategy && (
          <div className="al-pool-picker" role="region" aria-label={t("Published strategy snapshots")}>
            <div className="al-picker-title">{t("Published strategy return snapshots")}</div>
            {snapshots === null ? (
              <TxSkeleton width="60%" />
            ) : availableSnapshots.length === 0 ? (
              <p className="fx-empty">
                {snapshots.length > 0
                  ? t("All published strategy snapshots are already in this pool.")
                  : t("No strategy return snapshots in Library yet. Publish a strategy run or import daily returns first.")}
              </p>
            ) : (
              <div className="al-snap-list">
                {availableSnapshots.map(snap => (
                  <TxButton
                    key={snap.versionId}
                    size="sm"
                    variant="row"
                    className="al-snap-row"
                    onClick={() => {
                      const nextPool = withStrategySnapshot(pool, snap);
                      onPoolChange(nextPool);
                      setAddingStrategy(false);
                    }}
                  >
                    <span>{snap.name}</span>
                    <span className="fx-num fx-t3">{`v${snap.version} · ${snap.currency} · ${snap.calendarId}${snap.netOfCost ? ` · ${t("net")}` : ""}`}</span>
                  </TxButton>
                ))}
              </div>
            )}
          </div>
        )}

        {addingWorkspaceStrategy && (
          <div className="al-pool-picker" role="region" aria-label={t("Workspace strategies")}>
            <div className="al-picker-title">{t("Workspace strategies (uses latest completed run)")}</div>
            {workspaceStrategies === null ? (
              <TxSkeleton width="60%" />
            ) : availableWorkspaceStrategies.length === 0 ? (
              <p className="fx-empty">
                {workspaceStrategies.length > 0
                  ? t("All workspace strategies are already in this pool.")
                  : t("No strategies in this workspace yet.")}
              </p>
            ) : (
              <div className="al-snap-list">
                {availableWorkspaceStrategies.map(ws => (
                  <TxButton
                    key={ws.objectId}
                    size="sm"
                    variant="row"
                    className="al-snap-row"
                    onClick={() => {
                      onPoolChange(withWorkspaceStrategy(pool, ws));
                      setAddingWorkspaceStrategy(false);
                    }}
                  >
                    <span>{ws.name}</span>
                    <span className="fx-num fx-t3">
                      {ws.runNumber != null && ws.runState === "completed"
                        ? t("Run #{number}", { number: ws.runNumber })
                        : t("No completed run")}
                    </span>
                  </TxButton>
                ))}
              </div>
            )}
          </div>
        )}

        {pool.length === 0 ? (
          !dynamic && <p className="fx-empty">{t("Pool is empty. Add Market symbols, published strategy snapshots, or workspace strategies.")}</p>
        ) : (
          <div className="fx-rtable">
            <table className="fx-g al-pool-table" aria-label={t("Pool items")}>
              <thead>
                <tr>
                  <th className="l">{t("Item")}</th>
                  <th className="l">{t("Group")}</th>
                  <th className="l">{t("Source / Calendar")}</th>
                  <th className="l">{t("Currency")}</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {marketRows.map(row => (
                  <tr key={row.instrumentId ?? row.ticker}>
                    <td className="l fx-num" title={row.name}>{row.ticker}</td>
                    <td className="l">
                      <PropertyInput
                        aria-label={t("Group of {ticker}", { ticker: row.ticker })}
                        value={row.group}
                        onChange={event => updateRow(row, { group: event.target.value })}
                      />
                    </td>
                    <td className="l fx-t3">{t("Market")}</td>
                    <td className="l fx-t3">{row.currency || "—"}</td>
                    <td>
                      <TxIconButton
                        size="sm"
                        icon="close"
                        label={t("Remove {ticker}", { ticker: row.ticker })}
                        onClick={() => { if (row.instrumentId) onRemoveSymbol(row.instrumentId); }}
                      />
                    </td>
                  </tr>
                ))}
                {strategyRows.map(row => {
                  const ws = row.strategyObjectId ? wsById.get(row.strategyObjectId) : undefined;
                  const runNum = ws?.runNumber ?? row.resolvedRunNumber;
                  const wsStatus = row.strategyObjectId
                    ? (ws?.runState === "completed" && runNum != null
                      ? t("Workspace · #{number} (unpublished)", { number: runNum })
                      : row.resolvedRunId
                        ? t("Workspace · resolved (unpublished)")
                        : t("Workspace · no completed run"))
                    : `${row.calendarId || "—"} · ${row.netOfCost == null ? "—" : row.netOfCost ? t("net of cost") : t("before costs")}`;
                  return (
                    <tr key={row.versionId ?? row.strategyObjectId ?? row.ticker}>
                      <td className="l" title={row.versionId ?? row.strategyObjectId}>{row.name ?? row.ticker}{row.version ? ` v${row.version}` : ""}</td>
                      <td className="l">
                        <PropertyInput
                          aria-label={t("Group of {ticker}", { ticker: row.ticker })}
                          value={row.group}
                          onChange={event => updateRow(row, { group: event.target.value })}
                        />
                      </td>
                      <td className="l fx-t3">{wsStatus}</td>
                      <td className="l fx-t3">{row.currency || ws?.currency || "—"}</td>
                      <td>
                        <TxIconButton
                          size="sm"
                          icon="close"
                          label={t("Remove {ticker}", { ticker: row.ticker })}
                          onClick={() => onPoolChange(pool.filter(r => rowIdentity(r) !== rowIdentity(row)))}
                        />
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}

        {effectiveCosts.length > 0 && (
          <div className="al-pool-costs">
            <div className="al-picker-title">{t("Trading fee by group (bps one-way)")}</div>
            <div className="fx-rtable">
              <table className="fx-g">
                <thead>
                  <tr>
                    <th className="l">{t("Group")}</th>
                    <th>{t("Fee (bps)")}</th>
                  </tr>
                </thead>
                <tbody>
                  {effectiveCosts.map(c => (
                    <tr key={c.group}>
                      <td className="l">{groupDisplay(c.group)}</td>
                      <td>
                        <NumberBox
                          label={t("Fee for {group}", { group: c.group })}
                          value={c.bps}
                          unit={t("bps")}
                          min={0}
                          max={500}
                          onValue={v => { if (v !== null) setGroupCost(c.group, v); }}
                        />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}
      </div>
    </TxDialog>
  );
}

export interface AllocationSettingsProps {
  mode: AllocationMode;
  values: Record<string, unknown>;
  pool: PoolRow[];
  poolSummary?: string | null;
  capabilities: Record<string, MethodCapability>;
  changed: Set<string>;
  extraChangedCount?: number;
  runLabel: string | null;
  codeParameters: Parameter[];
  codeErrors: ParameterError[];
  lists: Record<string, string>;
  onList(name: string, text: string | undefined): void;
  onValue(name: string, value: unknown): void;
  onRevert(): void;
  onEditPool(): void;
  onOpenCommonCode(): void;
  onCodeErrorLine?(file: string | null | undefined, line: number): void;
}

export function AllocationSettings({
  mode,
  values,
  pool,
  poolSummary,
  capabilities,
  changed,
  extraChangedCount = 0,
  runLabel,
  codeParameters,
  codeErrors,
  lists,
  onList,
  onValue,
  onRevert,
  onEditPool,
  onOpenCommonCode,
  onCodeErrorLine,
}: AllocationSettingsProps) {
  const objective = String(values.objective ?? DEFAULTS.objective);
  const caps = capabilityOf(objective, capabilities);
  const shows = (field: string) => isFieldVisible(field, values, capabilities);
  const turnoverDisabled = isMaxTurnoverDisabled(values, capabilities);

  const [benchDraft, setBenchDraft] = useState(String(values.benchmark ?? ""));
  const benchEditing = useRef(false);
  useEffect(() => {
    if (!benchEditing.current) setBenchDraft(String(values.benchmark ?? ""));
    benchEditing.current = false;
  }, [values.benchmark]);
  const benchErr = benchmarkSyntaxError(benchDraft);

  const groups = useMemo(() => Array.from(new Set(pool.map(r => r.group || "Other"))), [pool]);
  const effectiveCosts = useMemo(() => normalizeGroupCosts(pool, values.costs), [pool, values.costs]);
  const groupLimits: GroupLimitRow[] = useMemo(
    () =>
      groups.map(group => {
        const found = (Array.isArray(values.group_limits) ? (values.group_limits as GroupLimitRow[]) : []).find(r => r.group === group);
        return { group, min: String(found?.min ?? ""), max: String(found?.max ?? "") };
      }),
    [groups, values.group_limits],
  );
  const budgetRows: BudgetRow[] = useMemo(
    () =>
      groups.map(group => {
        const found = (Array.isArray(values.budget) ? (values.budget as BudgetRow[]) : []).find(r => r.group === group);
        return { group, share: found?.share ?? 100 / groups.length };
      }),
    [groups, values.budget],
  );
  const fieldErrors = useMemo(
    () => allocationFieldErrors(values, capabilities, groups),
    [values, capabilities, groups],
  );
  const totalChanged = changed.size + extraChangedCount;

  const advSum = useMemo(() => advancedSummary(values, capabilities), [values, capabilities]);
  const isAdvancedObj = caps.tier === "advanced";

  const sweepableNumber = (name: string, label: string, suffix?: string, hint?: string, boundsUnit?: string) => {
    const typed = lists[name];
    const error = typed === undefined ? undefined : readAxis(name, typed).error ?? undefined;
    return (
      <TxParamRow label={label} hint={hint} changed={changed.has(name) || typed !== undefined}>
        <RangeBox label={label} value={Number(values[name] ?? DEFAULTS.lookback)}
          unit={suffix} boundsUnit={boundsUnit} integer min={20} max={2520} range={typed} error={error}
          onRange={range => onList(name, range ?? undefined)}
          onValue={value => onValue(name, value)}/>
      </TxParamRow>
    );
  };

  if (mode === "code") {
    return (
      <TxParams
        footer={
          <div className="al-setup-footer">
            <TxButton size="sm" variant="quiet" className="qx-common-btn" onClick={onOpenCommonCode}>
              <TxIcon name="folder" />
              <span>{t("Open common code")}</span>
            </TxButton>
          </div>
        }
      >
        <TxParamLayer title={t("Custom allocation code")} source="allocation.py" />
        <TxParamRow label={t("Pool")}>
          <span className="al-inline">
            <TxParamValue text>
              {pool.length === 0 ? (poolSummary || t("Empty")) : t("{count} items", { count: pool.length })}
            </TxParamValue>
            <TxButton size="sm" variant="quiet" className="al-inline-btn" onClick={onEditPool}>{t("Edit")}</TxButton>
          </span>
        </TxParamRow>
        <TxParamRow label={t("Currency")}>
          <PropertyInput
            aria-label={t("Currency")}
            value={String(values.currency ?? DEFAULTS.currency)}
            onChange={event => onValue("currency", event.target.value.toUpperCase())}
          />
        </TxParamRow>
        {sweepableNumber("lookback", t("Lookback"), "d", undefined, t("trading days"))}
        <TxParamRow label={t("Frequency")}>
          <PropertySelect
            aria-label={t("Frequency")}
            value={String(values.frequency ?? DEFAULTS.frequency)}
            onChange={event => onValue("frequency", event.target.value)}
          >
            {(["daily", "weekly", "monthly", "quarterly", "yearly"] as const).map(f => (
              <option key={f} value={f}>{FREQUENCY_LABELS[f]}</option>
            ))}
          </PropertySelect>
        </TxParamRow>

        {codeErrors.length > 0 && (
          <div className="al-code-errors">
            {codeErrors.map((err, idx) => (
              <TxButton
                key={idx}
                size="sm"
                variant="row"
                className="fx-paramerror"
                onClick={() => { if (err.line != null) onCodeErrorLine?.(err.file, err.line); }}
              >
                <TxIcon name="alert" />
                <span>{err.line != null ? t("Line {line}: {message}", { line: err.line, message: err.message }) : err.message}</span>
              </TxButton>
            ))}
          </div>
        )}

        {codeParameters.length > 0 && (
          <TxParamGroup title={t("Code parameters")} defaultOpen>
            {codeParameters.map(param => {
              const val = (values[param.name] ?? param.default) as ParamValue;
              return <TxParamRow key={param.name} wide={param.type === "bool"} label={param.label} hint={param.help ?? undefined}>
                <CodeSetting item={param} value={val} change={next => onValue(param.name, next)}/>
              </TxParamRow>;
            })}
          </TxParamGroup>
        )}
      </TxParams>
    );
  }

  // Standard mode: Flat 10 primary inputs + collapsible Advanced section
  return (
    <TxParams
      footer={
        <div className="al-setup-footer">
          {totalChanged > 0 && runLabel && (
            <div className="qx-setup-changed">
              <span className="fx-t3">{t("{count} changed since {run}", { count: totalChanged, run: runLabel })}</span>
              <span className="tx-spacer" />
              <TxButton size="sm" variant="quiet" onClick={onRevert}>{t("Revert")}</TxButton>
            </div>
          )}
          <TxButton size="sm" variant="quiet" className="qx-common-btn" onClick={onOpenCommonCode}>
            <TxIcon name="folder" />
            <span>{t("Open common code")}</span>
          </TxButton>
        </div>
      }
    >
      <TxParamLayer
        title={t("Allocation settings")}
        source={t("Standard")}
        changed={totalChanged}
        onReset={totalChanged > 0 ? onRevert : undefined}
      />

      {/* 1. Pool */}
      <TxParamRow label={t("Pool")} changed={changed.has("pool")}>
        <span className="al-inline">
          <TxParamValue text>
            {pool.length === 0
              ? (poolSummary || t("Empty"))
              : t("{count} in {groups} grp", { count: pool.length, groups: groups.length })}
          </TxParamValue>
          <TxButton size="sm" variant="quiet" className="al-inline-btn" onClick={onEditPool}>{t("Edit")}</TxButton>
        </span>
      </TxParamRow>

      {/* 2. Currency */}
      <TxParamRow label={t("Currency")} changed={changed.has("currency")}>
        <PropertyInput
          aria-label={t("Currency")}
          value={String(values.currency ?? DEFAULTS.currency)}
          onChange={event => onValue("currency", event.target.value.toUpperCase())}
        />
      </TxParamRow>

      {/* 3. Objective (7 primary directly selectable; shows current advanced objective if picked in Advanced) */}
      <TxParamRow label={t("Objective")} changed={changed.has("objective")}>
        <PropertySelect
          aria-label={t("Objective")}
          value={objective}
          onChange={event => onValue("objective", event.target.value)}
        >
          <optgroup label={t("Primary methods")}>
            {PRIMARY_OBJECTIVES.map(id => (
              <option key={id} value={id}>{OBJECTIVE_LABELS[id] ?? id}</option>
            ))}
          </optgroup>
          <optgroup label={t("Advanced methods")}>
            {ADVANCED_OBJECTIVES.map(id => (
              <option key={id} value={id}>{OBJECTIVE_LABELS[id] ?? id}</option>
            ))}
          </optgroup>
        </PropertySelect>
      </TxParamRow>

      {/* 4. Risk measure (5 primary; hidden when objective does not accept risk_measure) */}
      {shows("risk_measure") && (
        <TxParamRow label={t("Risk measure")} changed={changed.has("risk_measure")}>
          <PropertySelect
            aria-label={t("Risk measure")}
            value={String(values.risk_measure ?? DEFAULTS.risk_measure)}
            onChange={event => onValue("risk_measure", event.target.value)}
          >
            {PRIMARY_RISK_MEASURES.map(id => (
              <option key={id} value={id}>{RISK_MEASURE_LABELS[id] ?? id}</option>
            ))}
            {Object.keys(RISK_MEASURE_LABELS)
              .filter(id => !(PRIMARY_RISK_MEASURES as readonly string[]).includes(id))
              .map(id => (
                <option key={id} value={id}>{RISK_MEASURE_LABELS[id]}</option>
              ))}
          </PropertySelect>
        </TxParamRow>
      )}

      {/* 5. Covariance (default Ledoit-Wolf) */}
      {shows("covariance") && <TxParamRow label={t("Covariance")} changed={changed.has("covariance")}>
        <PropertySelect
          aria-label={t("Covariance")}
          value={String(values.covariance ?? DEFAULTS.covariance)}
          onChange={event => onValue("covariance", event.target.value)}
        >
          {PRIMARY_COVARIANCES.map(id => (
            <option key={id} value={id}>{COVARIANCE_LABELS[id] ?? id}</option>
          ))}
          {Object.keys(COVARIANCE_LABELS)
            .filter(id => !(PRIMARY_COVARIANCES as readonly string[]).includes(id))
            .map(id => (
              <option key={id} value={id}>{COVARIANCE_LABELS[id]}</option>
            ))}
        </PropertySelect>
      </TxParamRow>}

      {/* 6. Lookback */}
      {sweepableNumber("lookback", t("Lookback"), "d", t("Trading days before each rebalance"), t("trading days"))}

      {/* 7. Frequency (daily / weekly / monthly / quarterly / yearly) */}
      <TxParamRow label={t("Frequency")} changed={changed.has("frequency")}>
        <PropertySelect
          aria-label={t("Frequency")}
          value={String(values.frequency ?? DEFAULTS.frequency)}
          onChange={event => onValue("frequency", event.target.value)}
        >
          {(["daily", "weekly", "monthly", "quarterly", "yearly"] as const).map(id => (
            <option key={id} value={id}>{FREQUENCY_LABELS[id]}</option>
          ))}
        </PropertySelect>
      </TxParamRow>

      {/* 8. Min / Max weight */}
      {shows("min_weight") && <TxParamRow label={t("Min / Max weight")} changed={changed.has("min_weight") || changed.has("max_weight")}>
        <span className="al-inline">
          <PropertyInput
            numeric
            aria-label={t("Min weight")}
            aria-invalid={Boolean(fieldErrors.min_weight) || undefined}
            problem={fieldErrors.min_weight}
            placeholder="0"
            suffix="%"
            value={String(values.min_weight ?? "")}
            onChange={event => onValue("min_weight", event.target.value)}
          />
          <PropertyInput
            numeric
            aria-label={t("Max weight")}
            aria-invalid={Boolean(fieldErrors.max_weight) || undefined}
            problem={fieldErrors.max_weight}
            placeholder="100"
            suffix="%"
            value={String(values.max_weight ?? "")}
            onChange={event => onValue("max_weight", event.target.value)}
          />
        </span>
      </TxParamRow>}

      {/* 9. Benchmark */}
      <TxParamRow
        label={t("Benchmark")}
        hint={t("Leave blank for equal weight with the same trading dates and fees, or enter SPY 60%, IEF 40%")}
        changed={changed.has("benchmark")}
      >
        <div className="al-bench-wrap">
          <PropertyInput
            aria-label={t("Benchmark")}
            aria-invalid={benchErr ? true : undefined}
            placeholder={t("Auto")}
            value={benchDraft}
            onChange={event => {
              const v = event.target.value;
              benchEditing.current = true;
              setBenchDraft(v);
              if (benchmarkSyntaxError(v) === null) onValue("benchmark", v.trim());
            }}
            onBlur={() => {
              if (benchmarkSyntaxError(benchDraft) === null) onValue("benchmark", benchDraft.trim());
            }}
          />
          {benchErr && <span className="fx-attn al-field-err" role="alert">{benchErr}</span>}
        </div>
      </TxParamRow>

      {/* 10. Costs & Risk-free */}
      <TxParamRow label={t("Risk-free")} changed={changed.has("risk_free") || changed.has("risk_free_pct")}>
        <span className="al-inline">
          <PropertySelect
            aria-label={t("Risk-free")}
            value={String(values.risk_free ?? DEFAULTS.risk_free)}
            onChange={event => onValue("risk_free", event.target.value)}
          >
            <option value="tbill">{t("13-week T-bill")}</option>
            <option value="fixed">{t("Fixed")}</option>
            <option value="zero">{t("Zero")}</option>
          </PropertySelect>
          {shows("risk_free_pct") && (
            <NumberBox
              label={t("Risk-free rate")}
              value={Number(values.risk_free_pct ?? DEFAULTS.risk_free_pct)}
              unit="%"
              min={-5}
              max={50}
              onValue={v => { if (v !== null) onValue("risk_free_pct", v); }}
            />
          )}
        </span>
      </TxParamRow>

      <TxParamRow label={t("Costs")} changed={changed.has("costs")}>
        <span className="al-inline">
          <TxParamValue text>
            {effectiveCosts.length
              ? `${effectiveCosts.map(c => `${groupDisplay(c.group)} ${c.bps}`).join(", ")} ${t("bps")}`
              : t("Default bps")}
          </TxParamValue>
          <TxButton size="sm" variant="quiet" className="al-inline-btn" onClick={onEditPool}>{t("Edit")}</TxButton>
        </span>
      </TxParamRow>

      {/* Collapsible Advanced section — dynamically gated by 14-method capabilities matrix */}
      <TxParamGroup
        title={t("Advanced")}
        summary={advSum || t("defaults")}
        defaultOpen={isAdvancedObj}
      >
        {shows("budget") && (
          <TxParamRow wide changed={changed.has("budget")}>
            <div className="al-mini-wrap">
              <table className="tx-params-mini">
                <thead>
                  <tr>
                    <th>{t("Risk budget")}</th>
                    <th>{t("Share (%)")}</th>
                  </tr>
                </thead>
                <tbody>
                  {budgetRows.map(row => (
                    <tr key={row.group}>
                      <td>{groupDisplay(row.group)}</td>
                      <td>
                        <PropertyInput
                          numeric
                          aria-label={t("Risk share for {group}", { group: row.group })}
                          aria-invalid={Boolean(fieldErrors.budget[row.group] || fieldErrors.budgetTotal) || undefined}
                          problem={fieldErrors.budget[row.group]}
                          value={typeof row.share === "number" ? String(Number(row.share.toFixed(6))) : row.share}
                          suffix="%"
                          onChange={event => {
                            const next = budgetRows.map(r => (r.group === row.group ? { ...r, share: event.target.value } : r));
                            onValue("budget", next);
                          }}
                        />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {fieldErrors.budgetTotal && (
                <span className="fx-attn al-field-err" role="alert">
                  {fieldErrors.budgetTotal}
                </span>
              )}
            </div>
          </TxParamRow>
        )}

        {shows("risk_aversion") && (
          <TxParamRow label={t("Risk aversion")} changed={changed.has("risk_aversion")}>
            <NumberBox
              label={t("Risk aversion")}
              value={Number(values.risk_aversion ?? DEFAULTS.risk_aversion)}
              min={0.01}
              max={100}
              onValue={v => { if (v !== null) onValue("risk_aversion", v); }}
            />
          </TxParamRow>
        )}

        {shows("ew_half_life") && (
          <TxParamRow label={t("EW half-life")} hint={t("Trading days (auto-scaled on weekly/monthly covariance)")} changed={changed.has("ew_half_life")}>
            <NumberBox
              label={t("EW half-life")}
              value={Number(values.ew_half_life ?? DEFAULTS.ew_half_life)}
              unit="d"
              integer
              min={2}
              max={500}
              onValue={v => { if (v !== null) onValue("ew_half_life", v); }}
            />
          </TxParamRow>
        )}

        {shows("expected_returns") && (
          <TxParamRow label={t("Expected returns")} changed={changed.has("expected_returns")}>
            <PropertySelect
              aria-label={t("Expected returns")}
              value={String(values.expected_returns ?? DEFAULTS.expected_returns)}
              onChange={event => onValue("expected_returns", event.target.value)}
            >
              <option value="historical">{t("Historical")}</option>
              <option value="shrunk">{t("Shrunk")}</option>
              <option value="equilibrium">{t("Equilibrium")}</option>
            </PropertySelect>
          </TxParamRow>
        )}

        {shows("min_return") && (
          <TxParamRow label={t("Min return")} hint={t("Annualized return floor for minimum risk")} changed={changed.has("min_return")}>
            <PropertyInput
              numeric
              aria-label={t("Min return")}
              aria-invalid={Boolean(fieldErrors.min_return) || undefined}
              problem={fieldErrors.min_return}
              placeholder={t("none")}
              suffix="%"
              value={String(values.min_return ?? "")}
              onChange={event => onValue("min_return", event.target.value)}
            />
          </TxParamRow>
        )}

        {shows("confidence") && (
          <TxParamRow label={t("Confidence")} hint={t("Tail confidence level (cvar_beta / cdar_beta)")} changed={changed.has("confidence")}>
            <NumberBox
              label={t("Confidence")}
              value={Number(values.confidence ?? DEFAULTS.confidence)}
              unit="%"
              min={50}
              max={99.9}
              onValue={v => { if (v !== null) onValue("confidence", v); }}
            />
          </TxParamRow>
        )}

        {shows("l1") && (
          <TxParamRow label={t("Regularization")} changed={changed.has("l1") || changed.has("l2")}>
            <span className="al-inline">
              <NumberBox
                label="L1"
                value={Number(values.l1 ?? 0)}
                unit="L1"
                min={0}
                onValue={v => { if (v !== null) onValue("l1", v); }}
              />
              <NumberBox
                label="L2"
                value={Number(values.l2 ?? 0)}
                unit="L2"
                min={0}
                onValue={v => { if (v !== null) onValue("l2", v); }}
              />
            </span>
          </TxParamRow>
        )}

        {shows("short_cap") ? (
          <TxParamRow wide changed={changed.has("long_cap") || changed.has("short_cap") || changed.has("net")}>
            <table className="tx-params-mini">
              <thead>
                <tr>
                  <th>{t("Long ≤")}</th>
                  <th>{t("Short ≤")}</th>
                  {shows("net") && <th>{t("Net")}</th>}
                </tr>
              </thead>
              <tbody>
                <tr>
                  <td>
                    <NumberBox
                      label={t("Long cap")}
                      value={Number(values.long_cap ?? DEFAULTS.long_cap)}
                      unit="%"
                      min={0}
                      onValue={v => { if (v !== null) onValue("long_cap", v); }}
                    />
                  </td>
                  <td>
                    <NumberBox
                      label={t("Short cap")}
                      value={Number(values.short_cap ?? DEFAULTS.short_cap)}
                      unit="%"
                      min={0}
                      onValue={v => { if (v !== null) onValue("short_cap", v); }}
                    />
                  </td>
                  {shows("net") && <td>
                    <NumberBox
                      label={t("Net exposure")}
                      value={Number(values.net ?? DEFAULTS.net)}
                      unit="%"
                      min={caps.net ? undefined : 0}
                      max={caps.net ? undefined : 100}
                      onValue={v => { if (v !== null) onValue("net", v); }}
                    />
                  </td>}
                </tr>
              </tbody>
            </table>
          </TxParamRow>
        ) : shows("net") ? (
          <TxParamRow
            label={t("Target allocation")}
            hint={t("Remainder below 100% stays in cash")}
            changed={changed.has("net")}
          >
            <NumberBox
              label={t("Target allocation")}
              value={Number(values.net ?? DEFAULTS.net)}
              unit="%"
              min={0}
              max={100}
              onValue={v => { if (v !== null) onValue("net", v); }}
            />
          </TxParamRow>
        ) : null}

        {/* Group limits: ONLY group, min, max — NO count column! */}
        {shows("group_limits") && groups.length > 0 && (
          <TxParamRow wide changed={changed.has("group_limits")}>
            <table className="tx-params-mini">
              <thead>
                <tr>
                  <th>{t("Group limit")}</th>
                  <th>{t("Min")}</th>
                  <th>{t("Max")}</th>
                </tr>
              </thead>
              <tbody>
                {groupLimits.map(row => (
                  <tr key={row.group}>
                    <td>{groupDisplay(row.group)}</td>
                    <td>
                      <PropertyInput
                        numeric
                        aria-label={t("Min weight for {group}", { group: row.group })}
                        aria-invalid={Boolean(fieldErrors.group_limits[row.group]?.min) || undefined}
                        problem={fieldErrors.group_limits[row.group]?.min}
                        placeholder="0"
                        suffix="%"
                        value={row.min}
                        onChange={event => {
                          const next = groupLimits.map(r => (r.group === row.group ? { ...r, min: event.target.value } : r));
                          onValue("group_limits", next);
                        }}
                      />
                    </td>
                    <td>
                      <PropertyInput
                        numeric
                        aria-label={t("Max weight for {group}", { group: row.group })}
                        aria-invalid={Boolean(fieldErrors.group_limits[row.group]?.max) || undefined}
                        problem={fieldErrors.group_limits[row.group]?.max}
                        placeholder="100"
                        suffix="%"
                        value={row.max}
                        onChange={event => {
                          const next = groupLimits.map(r => (r.group === row.group ? { ...r, max: event.target.value } : r));
                          onValue("group_limits", next);
                        }}
                      />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </TxParamRow>
        )}

        {shows("max_turnover") && (
          <TxParamRow
            label={t("Turnover cap")}
            hint={turnoverDisabled ? t("Disabled for homogeneous objectives when net exposure is 0%") : t("Total portfolio one-way turnover limit per rebalance (0.5 × L1)")}
            changed={changed.has("max_turnover")}
          >
            <PropertyInput
              numeric
              aria-label={t("Portfolio turnover cap")}
              aria-invalid={Boolean(fieldErrors.max_turnover) || undefined}
              problem={fieldErrors.max_turnover}
              disabled={turnoverDisabled}
              placeholder={turnoverDisabled ? t("unavailable at 0% net") : t("no limit")}
              suffix="%"
              value={turnoverDisabled ? "" : String(values.max_turnover ?? "")}
              onChange={event => onValue("max_turnover", event.target.value)}
            />
          </TxParamRow>
        )}

        {shows("max_tracking") && (
          <TxParamRow label={t("Tracking cap")} changed={changed.has("max_tracking")}>
            <PropertyInput
              numeric
              aria-label={t("Tracking error cap")}
              aria-invalid={Boolean(fieldErrors.max_tracking) || undefined}
              problem={fieldErrors.max_tracking}
              placeholder={t("no limit")}
              suffix="%"
              value={String(values.max_tracking ?? "")}
              onChange={event => onValue("max_tracking", event.target.value)}
            />
          </TxParamRow>
        )}

        {shows("risk_cap") && (
          <TxParamRow label={t("Risk cap")} changed={changed.has("risk_cap") || changed.has("risk_cap_measure")}>
            <span className="al-inline">
              <PropertySelect
                aria-label={t("Risk cap measure")}
                value={String(values.risk_cap_measure ?? DEFAULTS.risk_cap_measure)}
                onChange={event => onValue("risk_cap_measure", event.target.value)}
              >
                {caps.riskCaps.map(m => (
                  <option key={m} value={m}>{RISK_MEASURE_LABELS[m] ?? m}</option>
                ))}
              </PropertySelect>
              <PropertyInput
                numeric
                aria-label={t("Risk cap value")}
                aria-invalid={Boolean(fieldErrors.risk_cap) || undefined}
                problem={fieldErrors.risk_cap}
                placeholder={t("no limit")}
                suffix="%"
                value={String(values.risk_cap ?? "")}
                onChange={event => onValue("risk_cap", event.target.value)}
              />
            </span>
          </TxParamRow>
        )}

        {shows("cost_aware") && (
          <div className="fx-chk">
            <TxCheckbox
              label={t("Count trading costs in objective")}
              checked={Boolean(values.cost_aware)}
              onCheckedChange={checked => onValue("cost_aware", checked)}
            />
          </div>
        )}

        {shows("distance") && (
          <>
            <TxParamRow label={t("Distance")} changed={changed.has("distance")}>
              <PropertySelect
                aria-label={t("Distance")}
                value={String(values.distance ?? DEFAULTS.distance)}
                onChange={event => onValue("distance", event.target.value)}
              >
                <option value="pearson">{t("Pearson")}</option>
                <option value="kendall">{t("Kendall")}</option>
                <option value="spearman">{t("Spearman")}</option>
                <option value="covariance">{t("Covariance")}</option>
                <option value="mutual_information">{t("Mutual information")}</option>
              </PropertySelect>
            </TxParamRow>
            <TxParamRow label={t("Linkage")} changed={changed.has("linkage")}>
              <PropertySelect
                aria-label={t("Linkage")}
                value={String(values.linkage ?? DEFAULTS.linkage)}
                onChange={event => onValue("linkage", event.target.value)}
              >
                <option value="ward">{t("Ward")}</option>
                <option value="single">{t("Single")}</option>
                <option value="complete">{t("Complete")}</option>
                <option value="average">{t("Average")}</option>
              </PropertySelect>
            </TxParamRow>
          </>
        )}

        <TxParamRow label={t("Align")} hint={t("Cross-timezone pools default to complete W-FRI weekly covariance")} changed={changed.has("align")}>
          <PropertySelect
            aria-label={t("Align")}
            value={String(values.align ?? DEFAULTS.align)}
            onChange={event => onValue("align", event.target.value)}
          >
            <option value="auto">{t("Auto (weekly for cross-timezone)")}</option>
            <option value="common">{t("Daily")}</option>
            <option value="weekly">{t("Weekly (W-FRI)")}</option>
            <option value="monthly">{t("Monthly")}</option>
          </PropertySelect>
        </TxParamRow>

        <TxParamRow label={t("Capital")} changed={changed.has("capital")}>
          <NumberBox
            label={t("Capital")}
            value={Number(values.capital ?? DEFAULTS.capital)}
            unit={String(values.currency ?? DEFAULTS.currency)}
            min={0}
            onValue={v => { if (v !== null) onValue("capital", v); }}
          />
        </TxParamRow>
      </TxParamGroup>
    </TxParams>
  );
}
