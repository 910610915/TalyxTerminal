/* Market Data panel · Get data tab · Data kinds section: renders the 4 semantic capability groups
   (bars, orderflow, derivatives, fundamentals) with price-basis control, bar-timeframe coverage notes,
   and an explicit per-group extension point (notably `"fundamentals"` for upcoming D1). */
import type { ReactNode } from "react";
import { TxCheckbox, TxEmpty, TxSegmented } from "@talyx/sdk";
import { timeframeDivides, timeframeMs } from "@talyx/vocab";
import { t } from "../i18n";
import type { FetchKind } from "../panel/data";
import {
  basisLabel,
  type CapabilityGroup,
  type CapabilityGroupId,
  type DownloadCapability,
  type PriceBasisOption,
} from "./dataPanelShared";

const VALID_TF_RE = /^[1-9]\d*(?:[smhdwy]|mo|M)$/i;

/** Canonical capability group order; `"fundamentals"` is preserved for upcoming D1 standardized financials. */
export const DATA_GET_GROUP_ORDER: readonly CapabilityGroupId[] = [
  "bars",
  "orderflow",
  "derivatives",
  "fundamentals",
];

export const FUNDAMENTALS_GROUP_ID: CapabilityGroupId = "fundamentals";

export interface CapabilityGroupExtensionContext {
  group: CapabilityGroup;
  selectedKinds: Readonly<Record<string, boolean>>;
}

export interface CapabilityGroupSlots {
  /** Optional inline note rendered next to the group title. */
  titleNote?: (ctx: CapabilityGroupExtensionContext) => ReactNode;
  /** Optional control rendered on the trailing side of the group header. */
  headerExtra?: (ctx: CapabilityGroupExtensionContext) => ReactNode;
  /** Optional disclosure or sub-section rendered below the group's checkbox list. */
  footer?: (ctx: CapabilityGroupExtensionContext) => ReactNode;
}

export type DataGetGroupExtensions = Partial<Record<CapabilityGroupId, CapabilityGroupSlots>>;

export function checkedCoveringTf(
  item: { id: string; fetchKind: FetchKind; coveredBy?: string | null; earliestNs?: number | null },
  allBarItems: readonly { id: string; fetchKind: FetchKind; earliestNs?: number | null }[],
  selectedKinds: Readonly<Record<string, boolean>>,
): string | null {
  if (item.fetchKind.kind !== "bars") return null;
  const tf = item.fetchKind.timeframe;
  if (!tf || !VALID_TF_RE.test(tf)) return null;
  if (item.coveredBy && selectedKinds[`bars:${item.coveredBy}`]) return item.coveredBy;
  let best: { tf: string; ms: number } | null = null;
  for (const other of allBarItems) {
    if (!selectedKinds[other.id] || other.fetchKind.kind !== "bars") continue;
    const fineTf = other.fetchKind.timeframe;
    if (!fineTf || fineTf === tf || !VALID_TF_RE.test(fineTf)) continue;
    if (!timeframeDivides(fineTf, tf)) continue;
    if (item.earliestNs != null && other.earliestNs != null && other.earliestNs > item.earliestNs) continue;
    const fineMs = timeframeMs(fineTf) ?? Infinity;
    if (!best || fineMs < best.ms) best = { tf: fineTf, ms: fineMs };
  }
  return best ? best.tf : null;
}

export interface FundamentalsOverrideDisplay {
  sourceName: string;
  filingDateNote?: string | null;
}

export type FundamentalsOverrideMap = Partial<Record<"financials" | "shares", FundamentalsOverrideDisplay>>;

function resolveFundamentalsOverride(
  itemId: string,
  override?: FundamentalsOverrideDisplay | FundamentalsOverrideMap | null,
): FundamentalsOverrideDisplay | null {
  if (!override || (itemId !== "financials" && itemId !== "shares")) return null;
  if ("sourceName" in override && typeof override.sourceName === "string") return override;
  return (override as FundamentalsOverrideMap)[itemId] ?? null;
}

export interface KindRowMeta {
  coveredBy: string | null;
  synthNote: string | null;
  scopeNote: string | null;
  filingNote: string | null;
  effectiveSourceName: string;
  title: string;
}

export function buildKindRowMeta(
  item: DownloadCapability,
  group: Pick<CapabilityGroup, "id" | "items">,
  selectedKinds: Readonly<Record<string, boolean>>,
  fundamentalsOverride?: FundamentalsOverrideDisplay | FundamentalsOverrideMap | null,
): KindRowMeta {
  const coveredBy = group.id === "bars" ? checkedCoveringTf(item, group.items, selectedKinds) : null;
  const synthNote = item.synthesizedFrom === "trades"
    ? t("Synthesized from trades")
    : item.synthesizedFrom === "quotes"
      ? t("Synthesized from quotes")
      : null;
  const scopeNote = item.scopeLabel ? t("Only applies to {scope}", { scope: item.scopeLabel }) : null;
  const matchedFundOverride = group.id === "fundamentals"
    ? resolveFundamentalsOverride(item.id, fundamentalsOverride)
    : null;
  const effectiveSourceName = matchedFundOverride?.sourceName || item.sourceName;
  const filingNote = matchedFundOverride?.filingDateNote ?? null;
  const title = [
    item.label,
    synthNote ?? "",
    scopeNote ?? "",
    filingNote ?? "",
    coveredBy ? t("Covered by {tf}", { tf: coveredBy }) : "",
    effectiveSourceName,
    item.depthLabel,
  ].filter(Boolean).join(" · ");
  return { coveredBy, synthNote, scopeNote, filingNote, effectiveSourceName, title };
}

export interface DataGetKindsSectionProps {
  capabilityGroups: readonly CapabilityGroup[];
  selectedKinds: Readonly<Record<string, boolean>>;
  showPriceBasis: boolean;
  priceBasis: PriceBasisOption;
  priceBasisChoices: readonly PriceBasisOption[];
  basisScopeLabel?: string | null;
  emptyMessage: string;
  onPriceBasisChange: (next: PriceBasisOption) => void;
  onToggleKind: (kindId: string, next: boolean) => void;
  /** Active source/filing-date display for `financials` & `shares` inside `data-group="fundamentals"`. */
  fundamentalsOverride?: FundamentalsOverrideDisplay | FundamentalsOverrideMap | null;
  /** Per-group extension slots (e.g. `groupExtensions.fundamentals` for D1 standardized financials). */
  groupExtensions?: DataGetGroupExtensions;
}

export function DataGetKindsSection({
  capabilityGroups,
  selectedKinds,
  showPriceBasis,
  priceBasis,
  priceBasisChoices,
  basisScopeLabel,
  emptyMessage,
  onPriceBasisChange,
  onToggleKind,
  fundamentalsOverride,
  groupExtensions,
}: DataGetKindsSectionProps) {
  return (
    <div className="mkb-dp-section">
      <div className="mkb-h"><h3>{t("Data kinds")}</h3></div>
      {capabilityGroups.length > 0 ? (
        <div className="mkb-dp-groups">
          {capabilityGroups.map(group => {
            const slots = groupExtensions?.[group.id];
            const slotCtx: CapabilityGroupExtensionContext = { group, selectedKinds };
            const titleNote = slots?.titleNote?.(slotCtx);
            const headerExtra = slots?.headerExtra?.(slotCtx);
            const footer = slots?.footer?.(slotCtx);
            return (
              <div key={group.id} className="mkb-dp-group" data-group={group.id}>
                <div className="mkb-dp-group-head">
                  <span className="mkb-dp-group-title">
                    {group.label}
                    {group.id === "bars" && showPriceBasis && basisScopeLabel && (
                      <span className="mkb-dp-kind-note">{t("Only applies to {scope}", { scope: basisScopeLabel })}</span>
                    )}
                    {titleNote}
                  </span>
                  {group.id === "bars" && showPriceBasis && (
                    <TxSegmented
                      size="sm"
                      label={t("Price basis")}
                      value={priceBasis}
                      onChange={next => onPriceBasisChange(next as PriceBasisOption)}
                      options={priceBasisChoices.map(b => ({ value: b, label: basisLabel(b) || b }))}
                    />
                  )}
                  {headerExtra}
                </div>
                <div className="mkb-dp-kind-list">
                  {group.items.map(k => {
                    const meta = buildKindRowMeta(k, group, selectedKinds, fundamentalsOverride);
                    return (
                      <label key={k.id} className="mkb-dp-kind-row" title={meta.title}>
                        <TxCheckbox
                          checked={Boolean(selectedKinds[k.id])}
                          name={k.label}
                          onCheckedChange={next => onToggleKind(k.id, next)}
                        />
                        <span className="n">
                          <span>{k.label}</span>
                          {meta.synthNote && <span className="mkb-dp-kind-note">{meta.synthNote}</span>}
                          {meta.filingNote && <span className="mkb-dp-kind-note">{meta.filingNote}</span>}
                          {meta.coveredBy && (
                            <span className="mkb-dp-kind-note">{t("Covered by {tf}", { tf: meta.coveredBy })}</span>
                          )}
                          {meta.scopeNote && <span className="mkb-dp-kind-note">{meta.scopeNote}</span>}
                        </span>
                        <span className="s">{meta.effectiveSourceName}</span>
                        <span className="h mkb-num">{k.depthLabel}</span>
                      </label>
                    );
                  })}
                </div>
                {footer}
              </div>
            );
          })}
        </div>
      ) : (
        <TxEmpty title={emptyMessage} />
      )}
    </div>
  );
}
