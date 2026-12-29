/* Collapsible Advanced section for Allocation Standard mode, dynamically gated by the 14-method capability matrix. */
import { TxCheckbox } from "@talyx/sdk";
import { t } from "../../i18n";
import { PropertyInput, PropertySelect } from "../../shared/PropertyField";
import { NumberBox } from "../../shared/SettingRows";
import { TxParamGroup, TxParamRow } from "../../ui";
import { DEFAULTS, groupDisplay, type BudgetRow, type GroupLimitRow, type MethodCapability } from "../api";
import { RISK_MEASURE_LABELS, type AllocationFieldErrors } from "./allocationHelpers";

export function AdvancedSection({
  values,
  caps,
  shows,
  hasPerp = true,
  turnoverDisabled,
  groups,
  groupLimits,
  budgetRows,
  fieldErrors,
  changed,
  summary,
  defaultOpen,
  onValue,
}: {
  values: Record<string, unknown>;
  caps: MethodCapability;
  shows(field: string): boolean;
  hasPerp?: boolean;
  turnoverDisabled: boolean;
  groups: string[];
  groupLimits: GroupLimitRow[];
  budgetRows: BudgetRow[];
  fieldErrors: AllocationFieldErrors;
  changed: Set<string>;
  summary: string;
  defaultOpen: boolean;
  onValue(name: string, value: unknown): void;
}) {
  return (
    <TxParamGroup title={t("Advanced")} summary={summary || t("defaults")} defaultOpen={defaultOpen}>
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
            <NumberBox label="L1" value={Number(values.l1 ?? 0)} unit="L1" min={0} onValue={v => { if (v !== null) onValue("l1", v); }} />
            <NumberBox label="L2" value={Number(values.l2 ?? 0)} unit="L2" min={0} onValue={v => { if (v !== null) onValue("l2", v); }} />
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
                  <NumberBox label={t("Long cap")} value={Number(values.long_cap ?? DEFAULTS.long_cap)} unit="%" min={0} onValue={v => { if (v !== null) onValue("long_cap", v); }} />
                </td>
                <td>
                  <NumberBox label={t("Short cap")} value={Number(values.short_cap ?? DEFAULTS.short_cap)} unit="%" min={0} onValue={v => { if (v !== null) onValue("short_cap", v); }} />
                </td>
                {shows("net") && (
                  <td>
                    <NumberBox
                      label={t("Net exposure")}
                      value={Number(values.net ?? DEFAULTS.net)}
                      unit="%"
                      min={caps.net ? undefined : 0}
                      max={caps.net ? undefined : 100}
                      onValue={v => { if (v !== null) onValue("net", v); }}
                    />
                  </td>
                )}
              </tr>
            </tbody>
          </table>
        </TxParamRow>
      ) : shows("net") ? (
        <TxParamRow label={t("Target allocation")} hint={t("Remainder below 100% stays in cash")} changed={changed.has("net")}>
          <NumberBox label={t("Target allocation")} value={Number(values.net ?? DEFAULTS.net)} unit="%" min={0} max={100} onValue={v => { if (v !== null) onValue("net", v); }} />
        </TxParamRow>
      ) : null}

      {shows("borrow_pct") && (
        <TxParamRow
          label={t("Short borrow rate (%/yr)")}
          hint={hasPerp
            ? t("Annualized borrow fee for non-perpetual shorts; perpetuals settle via funding rates instead")
            : t("Annualized borrow fee applied to short positions")}
          changed={changed.has("borrow_pct")}
        >
          <NumberBox
            label={t("Short borrow rate (%/yr)")}
            value={Number(values.borrow_pct ?? DEFAULTS.borrow_pct)}
            unit={t("%/yr")}
            min={0}
            max={100}
            onValue={v => { if (v !== null) onValue("borrow_pct", v); }}
          />
        </TxParamRow>
      )}

      {shows("margin_interest_pct") && (
        <TxParamRow
          label={t("Margin interest (%/yr)")}
          hint={hasPerp
            ? t("Annualized interest rate on borrowed cash for non-perpetual longs above 100%; perpetuals settle via funding rates instead")
            : t("Annualized interest rate on borrowed cash when long exposure exceeds 100%")}
          changed={changed.has("margin_interest_pct")}
        >
          <NumberBox
            label={t("Margin interest (%/yr)")}
            value={Number(values.margin_interest_pct ?? DEFAULTS.margin_interest_pct)}
            unit={t("%/yr")}
            min={0}
            max={100}
            onValue={v => { if (v !== null) onValue("margin_interest_pct", v); }}
          />
        </TxParamRow>
      )}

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
            <PropertySelect aria-label={t("Distance")} value={String(values.distance ?? DEFAULTS.distance)} onChange={event => onValue("distance", event.target.value)}>
              <option value="pearson">{t("Pearson")}</option>
              <option value="kendall">{t("Kendall")}</option>
              <option value="spearman">{t("Spearman")}</option>
              <option value="covariance">{t("Covariance")}</option>
              <option value="mutual_information">{t("Mutual information")}</option>
            </PropertySelect>
          </TxParamRow>
          <TxParamRow label={t("Linkage")} changed={changed.has("linkage")}>
            <PropertySelect aria-label={t("Linkage")} value={String(values.linkage ?? DEFAULTS.linkage)} onChange={event => onValue("linkage", event.target.value)}>
              <option value="ward">{t("Ward")}</option>
              <option value="single">{t("Single")}</option>
              <option value="complete">{t("Complete")}</option>
              <option value="average">{t("Average")}</option>
            </PropertySelect>
          </TxParamRow>
        </>
      )}

      <TxParamRow label={t("Align")} hint={t("Cross-timezone pools default to complete W-FRI weekly covariance")} changed={changed.has("align")}>
        <PropertySelect aria-label={t("Align")} value={String(values.align ?? DEFAULTS.align)} onChange={event => onValue("align", event.target.value)}>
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
  );
}
