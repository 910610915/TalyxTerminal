/* Slimmed 3-tier Allocation Setup orchestrator (Code mode + Flat 10 Standard inputs + AdvancedSection + PoolSheet re-export). */
import { useEffect, useMemo, useRef, useState } from "react";
import { TxButton, TxCheckbox, TxIcon } from "@talyx/sdk";
import { t } from "../i18n";
import type { Parameter, ParameterError, ParamValue } from "../objects";
import { CodeSetting } from "../shared/CodeSetting";
import { PropertyInput, PropertySelect } from "../shared/PropertyField";
import { NumberBox } from "../shared/SettingRows";
import { RangeBox } from "../strategy/validation/RangeBox";
import { TxParamGroup, TxParamLayer, TxParamRow, TxParams, TxParamValue } from "../ui";
import { DEFAULTS, groupDisplay } from "./api";
import type { AllocationMode, BudgetRow, GroupLimitRow, MethodCapability, PoolRow } from "./api";
import { readAxis } from "./axis";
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
import { AdvancedSection } from "./settings/AdvancedSection";
import {
  COVARIANCE_LABELS,
  FREQUENCY_LABELS,
  OBJECTIVE_LABELS,
  RISK_MEASURE_LABELS,
  allocationFieldErrors,
  benchmarkSyntaxError,
  buildPoolRows,
  computeAllocationPoolEligibility,
  defaultGroupBps,
  defaultGroupForInstrument,
  isBorrowEligiblePoolRow,
  isPerpetualPoolRow,
  listValues,
  normalizeGroupCosts,
  poolHasBorrowEligible,
  poolHasPerpetual,
  poolImpact,
  shownDay,
  withStrategySnapshot,
  withWorkspaceStrategy,
  type AllocationFieldErrors,
} from "./settings/allocationHelpers";
import { PoolSheet } from "./settings/PoolSheet";

export {
  COVARIANCE_LABELS,
  FREQUENCY_LABELS,
  OBJECTIVE_LABELS,
  PoolSheet,
  RISK_MEASURE_LABELS,
  allocationFieldErrors,
  benchmarkSyntaxError,
  buildPoolRows,
  computeAllocationPoolEligibility,
  defaultGroupBps,
  defaultGroupForInstrument,
  isBorrowEligiblePoolRow,
  isPerpetualPoolRow,
  listValues,
  normalizeGroupCosts,
  poolHasBorrowEligible,
  poolHasPerpetual,
  poolImpact,
  shownDay,
  withStrategySnapshot,
  withWorkspaceStrategy,
  type AllocationFieldErrors,
};

export interface AllocationSettingsProps {
  mode: AllocationMode;
  values: Record<string, unknown>;
  pool: PoolRow[];
  poolSummary?: string | null;
  hasDynamicUniverse?: boolean;
  universeResolved?: boolean;
  resolvedHasPerp?: boolean;
  resolvedHasBorrowEligible?: boolean;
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
  hasDynamicUniverse = false,
  universeResolved = false,
  resolvedHasPerp,
  resolvedHasBorrowEligible,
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
  const {
    showFundingToggle,
    poolEligibility,
  } = useMemo(
    () => computeAllocationPoolEligibility(pool, {
      hasDynamicUniverse,
      universeResolved,
      resolvedHasPerp,
      resolvedHasBorrowEligible,
    }),
    [pool, hasDynamicUniverse, universeResolved, resolvedHasPerp, resolvedHasBorrowEligible],
  );
  const shows = (field: string) => isFieldVisible(field, values, capabilities, poolEligibility);
  const turnoverDisabled = isMaxTurnoverDisabled(values, capabilities);

  const [benchDraft, setBenchDraft] = useState(String(values.benchmark ?? ""));
  const benchEditing = useRef(false);
  useEffect(() => {
    if (!benchEditing.current) setBenchDraft(String(values.benchmark ?? ""));
    benchEditing.current = false;
  }, [values.benchmark]);
  const benchErr = benchmarkSyntaxError(benchDraft);

  const groups = useMemo(() => Array.from(new Set(pool.map(r => r.group || "Other"))), [pool]);
  const accountCurrency = String(values.currency ?? DEFAULTS.currency).trim().toUpperCase();
  const nonUsdTbill = String(values.risk_free ?? DEFAULTS.risk_free) === "tbill" && Boolean(accountCurrency) && accountCurrency !== "USD";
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
    () => allocationFieldErrors(values, capabilities, groups, poolEligibility),
    [values, capabilities, groups, poolEligibility],
  );
  const totalChanged = changed.size + extraChangedCount;
  const advSum = useMemo(() => advancedSummary(values, capabilities, poolEligibility), [values, capabilities, poolEligibility]);
  const isAdvancedObj = caps.tier === "advanced";

  const sweepableNumber = (name: string, label: string, suffix?: string, hint?: string, boundsUnit?: string) => {
    const typed = lists[name];
    const error = typed === undefined ? undefined : readAxis(name, typed).error ?? undefined;
    return (
      <TxParamRow label={label} hint={hint} changed={changed.has(name) || typed !== undefined}>
        <RangeBox
          label={label}
          value={Number(values[name] ?? DEFAULTS.lookback)}
          unit={suffix}
          boundsUnit={boundsUnit}
          integer
          min={20}
          max={2520}
          range={typed}
          error={error}
          onRange={range => onList(name, range ?? undefined)}
          onValue={value => onValue(name, value)}
        />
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

        {showFundingToggle && (
          <TxParamRow
            wide
            hint={t("Apply historical perpetual funding rate settlements to daily returns")}
            changed={changed.has("include_funding")}
          >
            <div className="fx-chk">
              <TxCheckbox
                label={t("Include perpetual funding")}
                checked={values.include_funding !== false}
                onCheckedChange={checked => onValue("include_funding", checked)}
              />
            </div>
          </TxParamRow>
        )}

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
              return (
                <TxParamRow key={param.name} wide={param.type === "bool"} label={param.label} hint={param.help ?? undefined}>
                  <CodeSetting item={param} value={val} change={next => onValue(param.name, next)} />
                </TxParamRow>
              );
            })}
          </TxParamGroup>
        )}
      </TxParams>
    );
  }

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

      <TxParamRow label={t("Currency")} changed={changed.has("currency")}>
        <PropertyInput
          aria-label={t("Currency")}
          value={String(values.currency ?? DEFAULTS.currency)}
          onChange={event => onValue("currency", event.target.value.toUpperCase())}
        />
      </TxParamRow>

      <TxParamRow label={t("Objective")} changed={changed.has("objective")}>
        <PropertySelect aria-label={t("Objective")} value={objective} onChange={event => onValue("objective", event.target.value)}>
          <optgroup label={t("Primary methods")}>
            {PRIMARY_OBJECTIVES.map(id => <option key={id} value={id}>{OBJECTIVE_LABELS[id] ?? id}</option>)}
          </optgroup>
          <optgroup label={t("Advanced methods")}>
            {ADVANCED_OBJECTIVES.map(id => <option key={id} value={id}>{OBJECTIVE_LABELS[id] ?? id}</option>)}
          </optgroup>
        </PropertySelect>
      </TxParamRow>

      {shows("risk_measure") && (
        <TxParamRow label={t("Risk measure")} changed={changed.has("risk_measure")}>
          <PropertySelect
            aria-label={t("Risk measure")}
            value={String(values.risk_measure ?? DEFAULTS.risk_measure)}
            onChange={event => onValue("risk_measure", event.target.value)}
          >
            {PRIMARY_RISK_MEASURES.map(id => <option key={id} value={id}>{RISK_MEASURE_LABELS[id] ?? id}</option>)}
            {Object.keys(RISK_MEASURE_LABELS)
              .filter(id => !(PRIMARY_RISK_MEASURES as readonly string[]).includes(id))
              .map(id => <option key={id} value={id}>{RISK_MEASURE_LABELS[id]}</option>)}
          </PropertySelect>
        </TxParamRow>
      )}

      {shows("covariance") && (
        <TxParamRow label={t("Covariance")} changed={changed.has("covariance")}>
          <PropertySelect
            aria-label={t("Covariance")}
            value={String(values.covariance ?? DEFAULTS.covariance)}
            onChange={event => onValue("covariance", event.target.value)}
          >
            {PRIMARY_COVARIANCES.map(id => <option key={id} value={id}>{COVARIANCE_LABELS[id] ?? id}</option>)}
            {Object.keys(COVARIANCE_LABELS)
              .filter(id => !(PRIMARY_COVARIANCES as readonly string[]).includes(id))
              .map(id => <option key={id} value={id}>{COVARIANCE_LABELS[id]}</option>)}
          </PropertySelect>
        </TxParamRow>
      )}

      {sweepableNumber("lookback", t("Lookback"), "d", t("Trading days before each rebalance"), t("trading days"))}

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

      {shows("min_weight") && (
        <TxParamRow label={t("Min / Max weight")} changed={changed.has("min_weight") || changed.has("max_weight")}>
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
        </TxParamRow>
      )}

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

      <TxParamRow
        label={t("Risk-free")}
        hint={nonUsdTbill ? t("USD 13-week T-bill (^IRX) is a US Dollar rate; consider Fixed or Zero for {ccy} accounts", { ccy: accountCurrency }) : undefined}
        changed={changed.has("risk_free") || changed.has("risk_free_pct")}
      >
        <span className="al-inline">
          <PropertySelect
            aria-label={t("Risk-free")}
            value={String(values.risk_free ?? DEFAULTS.risk_free)}
            onChange={event => onValue("risk_free", event.target.value)}
          >
            <option value="tbill">{t("USD 13-week T-bill (^IRX)")}</option>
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

      {showFundingToggle && (
        <TxParamRow
          wide
          hint={t("Apply historical perpetual funding rate settlements to daily returns")}
          changed={changed.has("include_funding")}
        >
          <div className="fx-chk">
            <TxCheckbox
              label={t("Include perpetual funding")}
              checked={values.include_funding !== false}
              onCheckedChange={checked => onValue("include_funding", checked)}
            />
          </div>
        </TxParamRow>
      )}

      <AdvancedSection
        values={values}
        caps={caps}
        shows={shows}
        hasPerp={showFundingToggle}
        turnoverDisabled={turnoverDisabled}
        groups={groups}
        groupLimits={groupLimits}
        budgetRows={budgetRows}
        fieldErrors={fieldErrors}
        changed={changed}
        summary={advSum}
        defaultOpen={isAdvancedObj}
        onValue={onValue}
      />
    </TxParams>
  );
}
