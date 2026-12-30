/* Slimmed Allocation Results view:
   - Summary: KPI strip, equity & drawdown, covariance/annualization metadata
   - Weights: weight evolution (group/asset), turnover chart, periods table (with deferralNotice)
   - Risk & Shocks: risk share evolution, VaR/CVaR/CDaR/TE table, on-demand millisecond shock_preview + Save shock
   - Attribution & Styles: Day-0 net-of-cost Brinson attribution (with clean degraded fallback) + 7 Price Styles v1 exposures
   - Cost Sensitivity: on-demand millisecond read_run(part="cost_sensitivity")
   - Settings: frozen run settings snapshot. */
import { ChapterBody, LegacyCalcBar, Report, useReportVisit } from "../shared/Report";
import { KeyValueTable, ReportCard, ReportFigure, ReportNotice } from "../shared/ReportPrimitives";
import { t } from "../i18n";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { TxButton, TxInput, TxKeyNumbers, TxSegmented, TxSelect } from "@talyx/sdk";
import { TxRegionHead } from "../ui";
import { dayText, nf, pc, pct, toneClass } from "../shared/format";
import { allocationKeyNumbers } from "./Work";
import {
  assetLabel,
  cashRateLabel,
  covariancePeriod,
  groupDisplay,
  buildPortfolioEquityFigure,
  buildTurnoverFigure,
  buildWeightEvolutionFigure, flatWeightLabel,
  type AllocationApi,
  type AllocationResultsBundle,
  type AllocationTabId,
  type BrinsonSection,
  type CostSensitivityCase,
  type PoolRow,
  type ShockScenarioRow,
} from "./api";
import { COVARIANCE_LABELS, FREQUENCY_LABELS, OBJECTIVE_LABELS, RISK_MEASURE_LABELS, poolHasBorrowEligible, poolHasPerpetual } from "./Settings";
import { intervalName } from "../DataSettings";
import { symbolEntryDisplay, type SymbolEntry } from "../objects";

export const ALLOCATION_RESULT_TABS: { value: AllocationTabId; label: string }[] = [
  { value: "summary", label: t("Summary") },
  { value: "weights", label: t("Weights & periods") },
  { value: "risk", label: t("Risk & shocks") },
  { value: "attribution", label: t("Attribution & styles") },
  { value: "costs", label: t("Cost sensitivity") },
  { value: "settings", label: t("Settings") },
];

const STYLE_LABELS: Record<string, string> = {
  "Beta": t("Beta (252d)"),
  "Volatility": t("Volatility (60d)"),
  "Residual volatility": t("Residual volatility (60d)"),
  "Momentum": t("Momentum (12-1)"),
  "Reversal": t("Reversal (1M)"),
  "Liquidity": t("Liquidity (20d log turnover)"),
  "Size": t.c("factor", "Size"),
  "Specific": t("Specific"),
};

const ALLOCATION_SETTING_LABELS: Record<string, () => string> = {
  mode: () => t("Mode"),
  currency: () => t("Currency"),
  align: () => t("Align"),
  annualization: () => t("Return annualization"),
  covAnnual: () => t("Covariance annualization"),
  covFreq: () => t("Covariance frequency"),
  crossTimezone: () => t("Cross-timezone pool"),
  "data.since": () => t("From"),
  "data.start": () => t("From"),
  "data.until": () => t("To"),
  "data.end": () => t("To"),
  "data.timeframe": () => t("Interval"),
  "data.symbols": () => t("Symbols"),
  "data.list": () => t("Research list"),
  "data.listId": () => t("Research list"),
  "data.index": () => t("Index"),
  "data.universe": () => t("Universe"),
  "data.freezeId": () => t("Pinned snapshot"),
  freezeId: () => t("Pinned snapshot"),
  objective: () => t("Objective"),
  risk_measure: () => t("Risk measure"),
  covariance: () => t("Covariance"),
  lookback: () => t("Lookback"),
  frequency: () => t("Frequency"),
  min_weight: () => t("Min weight"),
  max_weight: () => t("Max weight"),
  benchmark: () => t("Benchmark"),
  risk_free: () => t("Risk-free"),
  risk_free_pct: () => t("Risk-free rate"),
  risk_aversion: () => t("Risk aversion"),
  ew_half_life: () => t("EW half-life"),
  expected_returns: () => t("Expected returns"),
  min_return: () => t("Minimum return"),
  confidence: () => t("Confidence"),
  l1: () => t("L1 regularization"),
  l2: () => t("L2 regularization"),
  long_cap: () => t("Long cap"),
  short_cap: () => t("Short cap"),
  borrow_pct: () => t("Short borrow rate (%/yr)"),
  margin_interest_pct: () => t("Margin interest (%/yr)"),
  include_funding: () => t("Include perpetual funding"),
  net: () => t("Net exposure"),
  max_turnover: () => t("Turnover cap"),
  max_tracking: () => t("Tracking error cap"),
  risk_cap_measure: () => t("Risk cap measure"),
  risk_cap: () => t("Risk cap"),
  cost_aware: () => t("Cost-aware objective"),
  distance: () => t("Distance"),
  linkage: () => t("Linkage"),
  capital: () => t("Capital"),
  group_limits: () => t("Group limits"),
  budget: () => t("Risk budget"),
};

const ALLOCATION_SKIP_KEYS = new Set([
  "fxColumns",
  "benchmarkColumns",
  "benchmarkLabel",
  "benchmarkUnavailable",
  "data.extras",
  "data.adjustment",
  "data.byCode",
]);

function formatAllocationSettingValue(key: string, v: unknown): string {
  if (typeof v === "boolean") return v ? t("On") : t("Off");
  if (key === "mode") return v === "code" ? t("Code") : t("Standard");
  if (key === "objective") return OBJECTIVE_LABELS[String(v)] ?? String(v);
  if (key === "risk_measure" || key === "risk_cap_measure") return RISK_MEASURE_LABELS[String(v)] ?? String(v);
  if (key === "covariance") return COVARIANCE_LABELS[String(v)] ?? String(v);
  if (key === "frequency") return FREQUENCY_LABELS[String(v)] ?? String(v);
  if (key === "covFreq") return covariancePeriod(String(v));
  if (key === "data.timeframe") return intervalName(String(v));
  if ((key === "data.until" || key === "data.end") && v === "latest") return t("Latest close");
  if (key === "risk_free") return v === "zero" ? t("Zero") : (v === "irx" || v === "tbill") ? t("USD 13-week T-bill (^IRX)") : t("Fixed");
  if (key === "expected_returns") {
    return v === "historical" ? t("Historical") : v === "shrunk" ? t("Shrunk") : v === "equilibrium" ? t("Equilibrium") : String(v);
  }
  if (key === "distance") {
    return v === "pearson" ? t("Pearson")
      : v === "kendall" ? t("Kendall")
      : v === "spearman" ? t("Spearman")
      : v === "covariance" ? t("Covariance")
      : v === "mutual_information" ? t("Mutual information") : String(v);
  }
  if (key === "linkage") {
    return v === "ward" ? t("Ward")
      : v === "single" ? t("Single")
      : v === "complete" ? t("Complete")
      : v === "average" ? t("Average") : String(v);
  }
  if (key === "borrow_pct" || key === "margin_interest_pct") return `${v}%/yr`;
  if (key === "align") {
    return v === "auto" ? t("Auto (weekly for cross-timezone)")
      : (v === "common" || v === "daily") ? t("Daily")
      : v === "weekly" ? t("Weekly (W-FRI)")
      : v === "monthly" ? t("Monthly") : String(v);
  }
  return String(v);
}

export function flattenAllocationSettings(
  obj: Record<string, unknown>,
  prefix = "",
  context?: {
    hasPool: boolean;
    hasPerp: boolean;
    hasBorrowEligible: boolean;
    hasShortCap: boolean;
    shortCap: number;
    hasLeverageCfg: boolean;
    leveragedLong: boolean;
  },
): [string, string][] {
  const ctx = context ?? (() => {
    const rawPool = Array.isArray(obj.pool)
      ? (obj.pool as PoolRow[])
      : (obj.params && typeof obj.params === "object" && Array.isArray((obj.params as Record<string, unknown>).pool))
        ? ((obj.params as Record<string, unknown>).pool as PoolRow[])
        : [];
    const paramsObj = (obj.params && typeof obj.params === "object" ? (obj.params as Record<string, unknown>) : obj);
    const hasShortCap = "short_cap" in paramsObj && paramsObj.short_cap !== undefined && paramsObj.short_cap !== null && paramsObj.short_cap !== "";
    const shortCap = hasShortCap ? Number(paramsObj.short_cap) : 0;
    const hasLongCap = "long_cap" in paramsObj && paramsObj.long_cap !== undefined && paramsObj.long_cap !== null && paramsObj.long_cap !== "";
    const hasNet = "net" in paramsObj && paramsObj.net !== undefined && paramsObj.net !== null && paramsObj.net !== "";
    const longCap = hasLongCap ? Number(paramsObj.long_cap) : 100;
    const netVal = hasNet ? Number(paramsObj.net) : 100;
    return {
      hasPool: rawPool.length > 0,
      hasPerp: rawPool.length > 0 ? poolHasPerpetual(rawPool) : true,
      hasBorrowEligible: rawPool.length > 0 ? poolHasBorrowEligible(rawPool) : true,
      hasShortCap,
      shortCap: Number.isFinite(shortCap) ? shortCap : 0,
      hasLeverageCfg: hasLongCap || hasNet,
      leveragedLong: (Number.isFinite(longCap) && longCap > 100) || (Number.isFinite(netVal) && netVal > 100),
    };
  })();
  const out: [string, string][] = [];
  for (const [k, v] of Object.entries(obj)) {
    if (v === null || v === undefined || v === "") continue;
    const key = prefix ? `${prefix}.${k}` : k;
    const stripped = key.replace(/^params\./, "");
    if (ALLOCATION_SKIP_KEYS.has(k) || ALLOCATION_SKIP_KEYS.has(key) || ALLOCATION_SKIP_KEYS.has(stripped)) continue;
    if (stripped === "include_funding" && ctx.hasPool && !ctx.hasPerp) continue;
    if (stripped === "borrow_pct" && ((ctx.hasShortCap && ctx.shortCap <= 0) || (ctx.hasPool && !ctx.hasBorrowEligible))) continue;
    if (stripped === "margin_interest_pct" && ((ctx.hasLeverageCfg && !ctx.leveragedLong && Number(v) <= 0) || (ctx.hasPool && !ctx.hasBorrowEligible))) continue;
    if (stripped === "data.start" && obj.since !== undefined && obj.since !== "") continue;
    if (stripped === "data.end" && obj.until !== undefined && obj.until !== "") continue;
    if (stripped === "data.listId" && obj.list !== undefined && obj.list !== "") continue;
    const label = ALLOCATION_SETTING_LABELS[stripped]?.() ?? ALLOCATION_SETTING_LABELS[k]?.() ?? ALLOCATION_SETTING_LABELS[key]?.() ?? stripped;
    if (Array.isArray(v)) {
      if (k === "pool") {
        for (const row of v as PoolRow[]) {
          const itemKey = row.versionId ?? row.strategyObjectId ?? row.ticker;
          const desc = [
            groupDisplay(row.group),
            row.currency,
            row.strategyObjectId ? t("Workspace strategy") : row.calendarId,
            row.netOfCost == null ? null : row.netOfCost ? t("net of cost") : t("before costs"),
          ].filter(Boolean).join(" · ");
          out.push([assetLabel(v as PoolRow[], itemKey), desc]);
        }
      } else if (k === "costs") {
        for (const row of v as { group: string; bps: number }[]) out.push([groupDisplay(row.group), `${row.bps} bps`]);
      } else if (k === "group_limits" && v.length) {
        for (const row of v as { group: string; min?: string; max?: string }[]) {
          if (row.min || row.max) out.push([`${t("Group limits")} · ${groupDisplay(row.group)}`, `${row.min || "—"}% – ${row.max || "—"}%`]);
        }
      } else if (k === "budget" && v.length) {
        for (const row of v as { group: string; share?: number | string }[]) {
          out.push([`${t("Risk budget")} · ${groupDisplay(row.group)}`, `${row.share ?? ""}%`]);
        }
      } else if (stripped === "data.symbols" && v.length) {
        const shown = v.length <= 3
          ? v.map(item => symbolEntryDisplay(item as SymbolEntry)).join(", ")
          : t("{count} symbols", { count: v.length });
        out.push([label, shown]);
      } else if (v.length) {
        out.push([label, t("{count} items", { count: v.length })]);
      }
    } else if (typeof v === "object") {
      if (stripped === "data.index") {
        const rec = v as Record<string, unknown>;
        const inst = rec.instrument as Record<string, unknown> | undefined;
        const name = String(inst?.displaySymbol ?? inst?.symbol ?? rec.symbol ?? "");
        const at = rec.at ? ` (${String(rec.at)})` : "";
        if (name) out.push([label, `${name}${at}`]);
      } else {
        out.push(...flattenAllocationSettings(v as Record<string, unknown>, key, ctx));
      }
    } else {
      out.push([label, formatAllocationSettingValue(stripped, v)]);
    }
  }
  return out;
}

export function BrinsonBlock({ brinson, benchmarkLabel, pool }: { pool: PoolRow[]; brinson: BrinsonSection | null | undefined; benchmarkLabel?: string }) {
  if (!brinson) return <p className="fx-empty">{t("No Brinson attribution available for this run.")}</p>;
  const title = benchmarkLabel ? t("Net-of-cost attribution vs {benchmark}", { benchmark: benchmarkLabel }) : t("Net-of-cost Brinson attribution");

  if (brinson.outOfPool) {
    const grpEntries = Object.entries(brinson.groupContributions ?? {});
    const assetEntries = Object.entries(brinson.assetContributions ?? {});
    const hasBorrowDrag = brinson.total.borrowCostDrag != null && Math.abs(brinson.total.borrowCostDrag) > 1e-9;
    const hasMarginDrag = brinson.total.marginInterestDrag != null && Math.abs(brinson.total.marginInterestDrag) > 1e-9;
    const txCostDrag = brinson.total.costDrag
      - (hasBorrowDrag ? brinson.total.borrowCostDrag! : 0)
      - (hasMarginDrag ? brinson.total.marginInterestDrag! : 0);
    return (
      <section className="al-card">
        <TxRegionHead title={title} sub={t("Out-of-pool benchmark (net-of-cost contribution breakdown)")} />
        <div className="al-card-pad">
          <div className="al-brinson-summary">
            <span>{t("Net return")}: <b className={`fx-num ${toneClass(brinson.total.netReturn) ?? ""}`}>{pc(brinson.total.netReturn, 2)}</b></span>
            <span>{t("Benchmark")}: <b className="fx-num">{pc(brinson.total.benchmarkReturn, 2)}</b></span>
            {hasBorrowDrag || hasMarginDrag ? (
              <>
                <span>{t("Transaction cost drag")}: <b className={`fx-num ${toneClass(txCostDrag) ?? ""}`}>{pc(txCostDrag, 2)}</b></span>
                {hasBorrowDrag && (
                  <span>{t("Short borrow drag")}: <b className={`fx-num ${toneClass(brinson.total.borrowCostDrag) ?? ""}`}>{pc(brinson.total.borrowCostDrag, 2)}</b></span>
                )}
                {hasMarginDrag && (
                  <span>{t("Margin interest drag")}: <b className={`fx-num ${toneClass(brinson.total.marginInterestDrag) ?? ""}`}>{pc(brinson.total.marginInterestDrag, 2)}</b></span>
                )}
              </>
            ) : (
              <span>{t("Cost drag")}: <b className={`fx-num ${toneClass(brinson.total.costDrag) ?? ""}`}>{pc(brinson.total.costDrag, 2)}</b></span>
            )}
            <span>{t("Net excess")}: <b className={`fx-num ${toneClass(brinson.total.excess) ?? ""}`}>{pc(brinson.total.excess, 2)}</b></span>
          </div>
          {grpEntries.length > 0 && (
            <div className="fx-rtable">
              <table className="fx-g">
                <thead>
                  <tr>
                    <th className="l">{t("Group")}</th>
                    <th>{t("Contribution")}</th>
                  </tr>
                </thead>
                <tbody>
                  {grpEntries.map(([grp, val]) => (
                    <tr key={grp}>
                      <td className="l">{groupDisplay(grp)}</td>
                      <td className={toneClass(val)}>{pc(val, 2)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          {assetEntries.length > 0 && (
            <div className="fx-rtable al-subtable">
              <table className="fx-g">
                <thead>
                  <tr>
                    <th className="l">{t("Asset")}</th>
                    <th>{t("Contribution")}</th>
                  </tr>
                </thead>
                <tbody>
                  {assetEntries.map(([asset, val]) => (
                    <tr key={asset}>
                      <td className="l fx-num">{assetLabel(pool, asset)}</td>
                      <td className={toneClass(val)}>{pc(val, 2)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </section>
    );
  }

  return (
    <section className="al-card">
      <TxRegionHead
        title={title}
        sub={brinson.includesDayZero ? t("Cariño linked, Day-0 buy-in cost included") : t("Cariño linked, net of cost")}
      />
      <div className="fx-rtable al-card-pad">
        <table className="fx-g">
          <thead>
            <tr>
              <th className="l">{t("Group")}</th>
              <th>{t("Allocation")}</th>
              <th>{t("Selection")}</th>
              <th>{t("Interaction")}</th>
              <th>{t("Total")}</th>
            </tr>
          </thead>
          <tbody>
            {brinson.rows.map(row => (
              <tr key={row.group}>
                <td className="l">{groupDisplay(row.group)}</td>
                <td className={toneClass(row.allocation)}>{pc(row.allocation, 2)}</td>
                <td className={toneClass(row.selection)}>{pc(row.selection, 2)}</td>
                <td className={toneClass(row.interaction)}>{pc(row.interaction, 2)}</td>
                <td className={toneClass(row.total)}>{pc(row.total, 2)}</td>
              </tr>
            ))}
            {(() => {
              const hasBorrowDrag = brinson.total.borrowCostDrag != null && Math.abs(brinson.total.borrowCostDrag) > 1e-9;
              const hasMarginDrag = brinson.total.marginInterestDrag != null && Math.abs(brinson.total.marginInterestDrag) > 1e-9;
              const txDrag = brinson.total.costDrag
                - (hasBorrowDrag ? brinson.total.borrowCostDrag! : 0)
                - (hasMarginDrag ? brinson.total.marginInterestDrag! : 0);
              return (
                <>
                  <tr>
                    <td className="l fx-t3">{t("Transaction cost drag")}</td>
                    <td colSpan={3} />
                    <td className={toneClass(txDrag)}>{pc(txDrag, 2)}</td>
                  </tr>
                  {hasBorrowDrag && (
                    <tr>
                      <td className="l fx-t3">{t("Short borrow drag")}</td>
                      <td colSpan={3} />
                      <td className={toneClass(brinson.total.borrowCostDrag)}>{pc(brinson.total.borrowCostDrag, 2)}</td>
                    </tr>
                  )}
                  {hasMarginDrag && (
                    <tr>
                      <td className="l fx-t3">{t("Margin interest drag")}</td>
                      <td colSpan={3} />
                      <td className={toneClass(brinson.total.marginInterestDrag)}>{pc(brinson.total.marginInterestDrag, 2)}</td>
                    </tr>
                  )}
                </>
              );
            })()}
            <tr className="al-subtotal">
              <td className="l">{t("Net excess")}</td>
              <td className={toneClass(brinson.total.allocation)}>{brinson.total.allocation != null ? pc(brinson.total.allocation, 2) : "—"}</td>
              <td className={toneClass(brinson.total.selection)}>{brinson.total.selection != null ? pc(brinson.total.selection, 2) : "—"}</td>
              <td className={toneClass(brinson.total.interaction)}>{brinson.total.interaction != null ? pc(brinson.total.interaction, 2) : "—"}</td>
              <td className={toneClass(brinson.total.excess)}>{pc(brinson.total.excess, 2)}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
  );
}

export function AllocationResults({
  aapi,
  bundle,
  compareBundle,
  compareNumber,
  pool,
  activeTab,
  onTab,
  onPickPeriod,
  cell,
  readOnly,
  legacyCalc,
  onRerun,
  rerunning,
}: {
  readOnly?: boolean;
  cell?: number;
  legacyCalc?: boolean;
  onRerun?(): void;
  rerunning?: boolean;
  aapi: AllocationApi;
  bundle: AllocationResultsBundle;
  compareBundle: AllocationResultsBundle | null;
  compareNumber?: number;
  pool: PoolRow[];
  activeTab: AllocationTabId;
  onTab(tab: AllocationTabId): void;
  onPickPeriod?(date: string): void;
}) {
  const [stackChoice, setStackBy] = useState<"group" | "asset" | null>(null);
  const stackBy = stackChoice ?? (new Set(pool.map(item => item.group)).size > 1 ? "group" : "asset");

  // On-demand millisecond cost_sensitivity state
  const [costMultText, setCostMultText] = useState("0, 0.5, 1, 2, 3");
  const [costCases, setCostCases] = useState<CostSensitivityCase[] | null>(null);
  const [costBusy, setCostBusy] = useState(false);
  const [costErr, setCostErr] = useState<string | null>(null);

  // On-demand millisecond shock_preview + save_shock state
  const shockTargets = useMemo(() => {
    const assets = Object.keys(bundle.currentWeights ?? {});
    const groups = Array.from(new Set(pool.map(r => r.group || "Other")));
    return [...assets.map(a => ({ key: "asset:" + a, label: t("Asset") + " · " + assetLabel(pool, a) })),
            ...groups.map(g => ({ key: "group:" + g, label: t("Group") + " · " + groupDisplay(g) }))];
  }, [bundle.currentWeights, pool]);

  const [shockTarget, setShockTarget] = useState("");
  const [shockPctText, setShockPctText] = useState("-20");
  const [shockPreviewRow, setShockPreviewRow] = useState<ShockScenarioRow | null>(null);
  const [savedScenarios, setSavedScenarios] = useState<ShockScenarioRow[]>(bundle.scenarios ?? bundle.sections.risk?.scenarios ?? []);
  const [shockBusy, setShockBusy] = useState(false);
  const [shockErr, setShockErr] = useState<string | null>(null);

  const costSeq = useRef(0);

  useEffect(() => {
    costSeq.current += 1;
    setCostCases(null);
    setCostErr(null);
    setCostBusy(false);
  }, [bundle.runId, cell]);

  useEffect(() => {
    setShockPreviewRow(null);
    setShockErr(null);
    setSavedScenarios(bundle.scenarios ?? bundle.sections.risk?.scenarios ?? []);
  }, [bundle.runId, bundle.scenarios, bundle.sections.risk?.scenarios]);

  const runCostSensitivity = useCallback(async () => {
    const seq = ++costSeq.current;
    const parsed = costMultText
      .split(/[,，、]/)
      .map(s => s.trim())
      .filter(Boolean)
      .map(s => Number(s))
      .filter(n => Number.isFinite(n) && n >= 0);
    const mults = parsed.length ? parsed : [0, 0.5, 1, 2, 3];
    setCostBusy(true);
    setCostErr(null);
    try {
      const cases = await aapi.costSensitivity(bundle.runId, mults, cell);
      if (seq !== costSeq.current) return;
      setCostCases(cases);
    } catch (reason) {
      if (seq !== costSeq.current) return;
      setCostErr(reason instanceof Error ? reason.message : String(reason));
    } finally {
      if (seq === costSeq.current) setCostBusy(false);
    }
  }, [aapi, bundle.runId, costMultText, cell]);

  const costs = useReportVisit();
  useEffect(() => {
    if (costs.visited) void runCostSensitivity();
  }, [costs.visited, bundle.runId, cell]);

  const effectiveTarget = shockTarget || shockTargets[0]?.key || "";
  const shockPctVal = Number(shockPctText);
  const shockInvalid = !effectiveTarget || !Number.isFinite(shockPctVal) || shockPctVal === 0 || shockPctVal <= -100;

  const showScenario = (row: ShockScenarioRow) => row.targetKey
    ? row.scenario.replace(row.targetKey, (row.targetKind === "group" ? t("Group") + " · " + groupDisplay(row.targetKey)
      : t("Asset") + " · " + assetLabel(pool, row.targetKey)))
    : row.scenario;
  useEffect(() => {
    setShockPreviewRow(null);
    setShockErr(null);
  }, [shockTarget, shockPctText]);

  const handlePreviewShock = async () => {
    if (shockInvalid) return;
    setShockBusy(true);
    setShockErr(null);
    try {
      const row = await aapi.shockPreview(bundle.runId, effectiveTarget, shockPctVal, cell);
      setShockPreviewRow(row);
    } catch (reason) {
      setShockErr(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setShockBusy(false);
    }
  };

  const handleSaveShock = async () => {
    if (shockInvalid) return;
    setShockBusy(true);
    setShockErr(null);
    try {
      const res = await aapi.saveShock(bundle.runId, effectiveTarget, shockPctVal);
      setSavedScenarios(res.scenarios);
      setShockPreviewRow(res.scenario);
    } catch (reason) {
      setShockErr(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setShockBusy(false);
    }
  };

  const equityFig = useMemo(
    () => buildPortfolioEquityFigure(bundle.work?.daily, compareBundle?.work?.daily, compareNumber, bundle.metrics.benchmarkLabel),
    [bundle.work?.daily, compareBundle?.work?.daily, compareNumber, bundle.metrics.benchmarkLabel],
  );
  const weightFig = useMemo(
    () => buildWeightEvolutionFigure(bundle.sections.weights?.weights, pool, stackBy, "weights"),
    [bundle.sections.weights?.weights, pool, stackBy],
  );
  const riskShareFig = useMemo(
    () => buildWeightEvolutionFigure(bundle.sections.weights?.riskShares, pool, stackBy, "risk"),
    [bundle.sections.weights?.riskShares, pool, stackBy],
  );
  const turnoverFig = useMemo(
    () => buildTurnoverFigure(bundle.sections.weights?.periods),
    [bundle.sections.weights?.periods],
  );

  const brinson = bundle.sections.brinson ?? bundle.sections.style?.groups;
  const styleRows = bundle.sections.style?.rows ?? [];
  const hasCarryBreakdown =
    bundle.metrics.borrowCostTotal != null
    || bundle.metrics.marginInterestTotal != null
    || bundle.metrics.fundingPnlTotal != null;
  const hasSummaryMeta =
    (bundle.metrics.cashWeight != null && Math.abs(bundle.metrics.cashWeight) > 1e-4)
    || hasCarryBreakdown;
  const carryRows: [string, ReactNode][] = [];
  if (hasCarryBreakdown) {
    if (bundle.metrics.costDrag != null) {
      carryRows.push([
        t("Trading fee drag"),
        <span className="fx-num tx-down">{pc(-bundle.metrics.costDrag, 2)} {t("a year")}</span>,
      ]);
    }
    if (bundle.metrics.borrowCostTotal != null) {
      const bTot = bundle.metrics.borrowCostTotal;
      const bAnn = bundle.metrics.borrowCostAnnual;
      carryRows.push([
        t("Short borrow cost"),
        <span className={`fx-num ${bTot > 0 ? "tx-down" : ""}`}>
          {bTot > 0 ? pc(-bTot, 2) : "0.00%"}
          {bAnn != null && bTot > 0 ? ` (${pc(-bAnn, 2)} ${t("a year")})` : ""}
        </span>,
      ]);
    }
    if (bundle.metrics.marginInterestTotal != null) {
      const mTot = bundle.metrics.marginInterestTotal;
      const mAnn = bundle.metrics.marginInterestAnnual;
      carryRows.push([
        t("Margin interest"),
        <span className={`fx-num ${mTot > 0 ? "tx-down" : ""}`}>
          {mTot > 0 ? pc(-mTot, 2) : "0.00%"}
          {mAnn != null && mTot > 0 ? ` (${pc(-mAnn, 2)} ${t("a year")})` : ""}
        </span>,
      ]);
    }
    if (bundle.metrics.fundingPnlTotal != null) {
      const fTot = bundle.metrics.fundingPnlTotal;
      const fAnn = bundle.metrics.fundingPnlAnnual;
      carryRows.push([
        t("Perpetual funding P&L"),
        <span className={`fx-num ${toneClass(fTot) ?? ""}`}>
          {pc(fTot, 2)}
          {fAnn != null ? ` (${pc(fAnn, 2)} ${t("a year")})` : ""}
        </span>,
      ]);
    }
  }

  return (
    <Report
      key={`${bundle.runId}:${cell ?? ""}`}
      items={ALLOCATION_RESULT_TABS}
      section={activeTab}
      onSection={onTab}
      label={t("Allocation result tabs")}
      header={legacyCalc ? <LegacyCalcBar onRerun={onRerun} rerunning={rerunning} /> : undefined}
    >
      <ChapterBody items={ALLOCATION_RESULT_TABS} content={{
        summary: (
          <>
            <TxKeyNumbers items={allocationKeyNumbers(bundle.metrics, compareBundle?.metrics, compareNumber)} />
            {hasSummaryMeta && (
              <div className="al-meta-line">
                {bundle.metrics.cashWeight != null && Math.abs(bundle.metrics.cashWeight) > 1e-4 && (
                  <span>
                    {t("Cash")}: <b className="fx-num">{pct(bundle.metrics.cashWeight, 1)}</b> ({cashRateLabel(bundle.metrics.cashRateBasis)})
                  </span>
                )}
                {bundle.metrics.borrowCostTotal != null && (
                  <span>
                    {t("Short borrow cost")}:{" "}
                    <b className={`fx-num ${bundle.metrics.borrowCostTotal > 0 ? "tx-down" : ""}`}>
                      {bundle.metrics.borrowCostTotal > 0 ? pc(-bundle.metrics.borrowCostTotal, 2) : "0.00%"}
                    </b>
                  </span>
                )}
                {bundle.metrics.marginInterestTotal != null && (
                  <span>
                    {t("Margin interest")}:{" "}
                    <b className={`fx-num ${bundle.metrics.marginInterestTotal > 0 ? "tx-down" : ""}`}>
                      {bundle.metrics.marginInterestTotal > 0 ? pc(-bundle.metrics.marginInterestTotal, 2) : "0.00%"}
                    </b>
                  </span>
                )}
                {bundle.metrics.fundingPnlTotal != null && (
                  <span>
                    {t("Perpetual funding")}:{" "}
                    <b className={`fx-num ${toneClass(bundle.metrics.fundingPnlTotal) ?? ""}`}>
                      {pc(bundle.metrics.fundingPnlTotal, 2)}
                    </b>
                  </span>
                )}
              </div>
            )}
            <ReportCard className="al-card" bodyClassName="al-card-pad" title={t("Portfolio equity & drawdown")} sub={t("Compounded, net of costs")}>
              <ReportFigure figure={equityFig} size="l" ariaLabel={t("Portfolio equity")} empty={t("No daily equity data.")} />
            </ReportCard>
          </>
        ),
        weights: (
          <>
            <ReportCard
              className="al-card"
              bodyClassName="al-card-pad"
              title={t("Target weights over time")}
              actions={
                <TxSegmented
                  size="sm"
                  label={t("Stack by")}
                  value={stackBy}
                  onChange={v => setStackBy(v as "group" | "asset")}
                  options={[{ value: "group", label: t("Group") }, { value: "asset", label: t("Asset") }]}
                />
              }
            >
              {flatWeightLabel(weightFig)
                ? <ReportNotice>{t("{name} held 100% throughout.", { name: flatWeightLabel(weightFig)! })}</ReportNotice>
                : <ReportFigure figure={weightFig} size="l" ariaLabel={t("Weights over time")} empty={t("No weight history available.")} />}
            </ReportCard>

            <ReportCard className="al-card" bodyClassName="al-card-pad" title={t("Turnover per rebalance")}>
              <ReportFigure figure={turnoverFig} size="s" ariaLabel={t("Turnover per rebalance")} empty={t("No turnover history.")} />
            </ReportCard>

            {bundle.sections.weights?.periods && (
              <section className="al-card">
                <TxRegionHead title={t("Rebalance periods")} sub={t("{count} periods", { count: bundle.sections.weights.periods.length })} />
                <div className="fx-rtable al-card-pad">
                  <table className="fx-g">
                    <thead>
                      <tr>
                        <th className="l">{t("Decision date")}</th>
                        <th className="l">{t("Effective date")}</th>
                        <th>{t("Observations")}</th>
                        <th>{t("Planned turnover")}</th>
                        <th>{t("Actual turnover")}</th>
                        <th>{t("Cost (bps)")}</th>
                        <th className="l">{t("Binding limits")}</th>
                        <th className="l">{t("Solver / Notice")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {bundle.sections.weights.periods.map(row => (
                        <tr key={row.date} className={onPickPeriod && "al-clickable"} onClick={onPickPeriod && (() => onPickPeriod(row.date))}>
                          <td className="l">{row.decisionDate && dayText(row.decisionDate)}</td>
                          <td className="l">{dayText(row.date)}</td>
                          <td>{row.covSampleObs} {covariancePeriod(row.covFreq)}</td>
                          <td>{row.initial ? t("Initial investment") : row.plannedTurnover == null ? "—" : pct(row.plannedTurnover, 1)}</td>
                          <td title={row.turnoverReason === "initial" ? t("Initial investment is charged and exempt from the turnover limit.")
                            : row.turnoverReason === "locked" ? t("Untradeable holdings retain their value and use part of the budget.")
                            : row.turnoverReason === "drift" ? t("Price drift between decision and execution") : undefined}>
                            {row.traded ? pct(row.turnover, 1) : t("held")}
                          </td>
                          <td className="tx-down">{row.traded ? `\u2212${nf(row.cost, 2)}` : "—"}</td>
                          <td className="l fx-t3">{pool.reduce((text, r) => text.replaceAll(r.ticker, assetLabel(pool, r.ticker)), row.limits)}</td>
                          <td className="l">
                            {row.status !== "optimal" && <span className="fx-watch">{row.note || row.status}</span>}
                            {row.deferralNotice && <span className="fx-t3">{row.deferralNotice}</span>}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </section>
            )}
          </>
        ),
        risk: (
          <>
            <ReportCard
              className="al-card"
              bodyClassName="al-card-pad"
              title={t("Risk share over time")}
              actions={
                <TxSegmented
                  size="sm"
                  label={t("Stack by")}
                  value={stackBy}
                  onChange={v => setStackBy(v as "group" | "asset")}
                  options={[{ value: "group", label: t("Group") }, { value: "asset", label: t("Asset") }]}
                />
              }
            >
              <ReportFigure figure={riskShareFig} size="m" ariaLabel={t("Risk shares over time")} empty={t("No risk share series available.")} />
            </ReportCard>

            <div className="al-grid2">
              <section className="al-card">
                <TxRegionHead title={t("Risk measures")} />
                <div className="fx-rtable al-card-pad">
                  {bundle.sections.risk?.measures?.length ? (
                    <table className="fx-g">
                      <tbody>
                        {bundle.sections.risk.measures.map(m => (
                          <tr key={m.label}>
                            <td className="l fx-t2">{m.label}</td>
                            <td>{m.plain ? pct(m.value, 2) : pc(m.value, 2)}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  ) : (
                    <p className="fx-empty">{t("No risk measures computed.")}</p>
                  )}
                </div>
              </section>

              <section className="al-card">
                <TxRegionHead title={t("Stress shock preview")} sub={t("On-demand covariance shock (zero rerun cost)")} />
                <div className="al-card-pad">
                  {shockTargets.length > 0 && (
                    <div className="al-shock-bar">
                      <TxSelect
                        aria-label={t("Shock target")} disabled={shockBusy}
                        value={effectiveTarget}
                        onChange={event => setShockTarget(event.target.value)}
                      >
                        {shockTargets.map(target => (
                          <option key={target.key} value={target.key}>{target.label}</option>
                        ))}
                      </TxSelect>
                      <TxInput
                        numeric
                        aria-label={t("Shock percent")}
                        value={shockPctText} disabled={shockBusy}
                        suffix="%"
                        aria-invalid={shockInvalid || undefined}
                        onChange={event => setShockPctText(event.target.value)}
                      />
                      <TxButton size="sm" disabled={shockBusy || shockInvalid} onClick={() => void handlePreviewShock()}>
                        {t("Preview")}
                      </TxButton>
                      {!readOnly && <TxButton size="sm" variant="primary" disabled={shockBusy || shockInvalid} onClick={() => void handleSaveShock()}>
                        {t("Save shock")}
                      </TxButton>}
                    </div>
                  )}
                  {shockErr && <p className="fx-attn al-field-err" role="alert">{shockErr}</p>}

                  {shockPreviewRow && (
                    <div className="al-shock-preview" role="status">
                      <span>{t("Preview")}: <b>{showScenario(shockPreviewRow)}</b></span>
                      <span className={toneClass(shockPreviewRow.portfolio)}>{pc(shockPreviewRow.portfolio, 2)}</span>
                      <span className="fx-t3">{t("Worst: {worst}", { worst: assetLabel(pool, shockPreviewRow.worst) })}</span>
                    </div>
                  )}

                  {savedScenarios.length > 0 ? (
                    <div className="fx-rtable al-subtable">
                      <table className="fx-g">
                        <thead>
                          <tr>
                            <th className="l">{t("Saved scenario")}</th>
                            <th>{t("Portfolio impact")}</th>
                            <th className="l">{t("Worst asset")}</th>
                          </tr>
                        </thead>
                        <tbody>
                          {savedScenarios.map((row, idx) => (
                            <tr key={`${row.scenario}-${idx}`}>
                              <td className="l">{showScenario(row)}</td>
                              <td className={toneClass(row.portfolio)}>{pc(row.portfolio, 2)}</td>
                              <td className="l fx-t3">{assetLabel(pool, row.worst)}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  ) : (
                    !readOnly && <p className="fx-empty">{t("No saved shock scenarios yet. Preview any asset or group shock above and click Save shock.")}</p>
                  )}
                </div>
              </section>
            </div>
          </>
        ),
        attribution: (
          <>
            <BrinsonBlock pool={pool} brinson={brinson} benchmarkLabel={bundle.sections.style?.benchmarkLabel} />
            <section className="al-card">
              <TxRegionHead title={t("Style exposures")} sub={bundle.sections.style?.version || "Price Styles v1"} />
              <div className="fx-rtable al-card-pad">
                {styleRows.length > 0 ? (
                  <table className="fx-g">
                    <thead>
                      <tr>
                        <th className="l">{t("Style")}</th>
                        <th>{t("Average exposure")}</th>
                        <th>{t("Latest")}</th>
                        <th>{t("Contribution / yr")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {styleRows.map(row => (
                        <tr key={row.style}>
                          <td className="l">{STYLE_LABELS[row.style] ?? row.style}</td>
                          <td>{row.average != null ? nf(row.average, 2) : "—"}</td>
                          <td>{row.now != null ? nf(row.now, 2) : "—"}</td>
                          <td className={toneClass(row.contribution)}>{row.contribution != null ? pc(row.contribution, 2) : "—"}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                ) : (
                  <p className="fx-empty">{t("Price Styles v1 requires at least 3 market assets with sufficient history.")}</p>
                )}
              </div>
            </section>
          </>
        ),
        costs: (
          <>
            {carryRows.length > 0 && (
              <ReportCard className="al-card" bodyClassName="al-card-pad" title={t("Execution & carry costs")}>
                <KeyValueTable valueAlign="right" rows={carryRows} />
              </ReportCard>
            )}
            <section ref={costs.ref} className="al-card">
            <TxRegionHead title={t("Post-hoc cost sensitivity")} sub={t("Instant recalculation from stored gross returns & daily costs")}>
              <div className="al-cost-bar">
                <TxInput
                  aria-label={t("Cost multiples")}
                  value={costMultText}
                  onChange={event => setCostMultText(event.target.value)}
                />
                <TxButton size="sm" disabled={costBusy} onClick={() => void runCostSensitivity()}>
                  {costBusy ? t("Computing…") : t("Recalculate")}
                </TxButton>
              </div>
            </TxRegionHead>
            <div className="fx-rtable al-card-pad">
              {costErr && <p className="fx-attn al-field-err" role="alert">{costErr}</p>}
              {costCases && costCases.length > 0 ? (
                <table className="fx-g">
                  <thead>
                    <tr>
                      <th className="l">{t("Cost scale")}</th>
                      <th>CAGR</th>
                      <th>{t("Sharpe")}</th>
                      <th>{t("Max drawdown")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {costCases.map(row => {
                      const mult = row.costMultiple ?? row.multiple;
                      return (
                        <tr key={mult} data-selected={Math.abs(mult - 1) < 1e-6 ? "" : undefined}>
                          <td className="l">{row.label || `${mult}×`}</td>
                          <td className={toneClass(row.cagr)}>{row.cagr != null ? pc(row.cagr, 2) : "—"}</td>
                          <td>{row.sharpe != null ? nf(row.sharpe, 2) : "—"}</td>
                          <td>{row.maxDrawdown != null ? pc(row.maxDrawdown, 1) : "—"}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              ) : (
                <p className="fx-empty">{costBusy ? t("Computing cost sensitivity…") : t("Click Recalculate to inspect cost scaling.")}</p>
              )}
            </div>
          </section>
          </>
        ),
        settings: (
          <ReportCard className="al-card" bodyClassName="al-card-pad" title={t("Settings snapshot")}>
            <KeyValueTable
              valueAlign="left"
              rows={flattenAllocationSettings((bundle.sections.settings?.settings ?? {}) as Record<string, unknown>).map(([k, v]) => [
                k,
                <span className="fx-num">{v}</span>,
              ])}
            />
          </ReportCard>
        ),
      }} />
    </Report>
  );
}
