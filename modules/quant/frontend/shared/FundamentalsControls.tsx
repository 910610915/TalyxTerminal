/* Equity-only Filing dates selector, collapsible Raw financial fields editor (max 20),
   and restrained borderless statutory-lag notice line. */
import { useState } from "react";
import { TxButton, TxIconButton } from "@talyx/sdk";
import { t } from "../i18n";
import type { DataSettings, FilingDateMode, RawFinancialSpec } from "../objects";
import { TxParamRow } from "../ui";
import { PropertyInput, PropertySelect } from "./PropertyField";
import { isEquityUniverse } from "./universeMarkets";

export { isEquityUniverse };

const RAW_ALIAS_RE = /^[A-Za-z_][A-Za-z0-9_]{0,63}$/;
const MAX_RAW_FINANCIALS = 20;
const formatRawFieldToken = (alias: string, context: "signal" | "strategy" = "signal") =>
  context === "strategy" ? `ctx.fundamentals.raw(symbol, "${alias}")` : "$raw_fin." + alias;

export function formatSourceDisplayName(sourceId: string): string {
  const raw = String(sourceId ?? "").trim();
  if (!raw) return "";
  if (raw.toLowerCase() === "statutory_lag") return t("Statutory deadline");
  return raw;
}

export function filingDateTooltip(markets?: readonly string[]): string {
  const norm = new Set((markets ?? []).map(m => String(m ?? "").trim().toUpperCase()).filter(Boolean));
  if (norm.size === 1 && norm.has("CN")) {
    return t(
      "Actual filing date only enforces real announcement timestamps. Statutory deadline mode fills missing announcement dates with China A-share statutory deadlines (Q1 Apr 30, H1 Aug 31, Q3 Oct 31, FY Apr 30), may reflect post-filing restatements, and excludes delisted stocks.",
    );
  }
  return t(
    "Actual filing date only enforces real announcement timestamps. Statutory deadline mode fills missing announcement dates with each market's statutory reporting deadline, may reflect post-filing restatements, and excludes delisted stocks.",
  );
}

export function rawMetricPlaceholder(markets?: readonly string[]): string {
  const norm = new Set((markets ?? []).map(m => String(m ?? "").trim().toUpperCase()).filter(Boolean));
  if (norm.size === 1 && norm.has("US")) {
    return t("Market metric (e.g. raw:sec:us-gaap:DeferredRevenue)");
  }
  if (norm.size === 1 && norm.has("CN")) {
    return t("Market metric (e.g. raw:cn:net_profit)");
  }
  return t("Market raw financial metric name (e.g. raw:...)");
}

export interface FundamentalsNotice {
  filingDateMode?: string;
  statutoryLagSources?: string[];
}

export interface FundamentalsMeta {
  filingDateMode?: string;
  statutoryLagUsed?: boolean;
  statutoryLagSources?: string[];
  droppedMissingKnownAtCount?: number;
  adrGuardedSymbols?: string[];
  staleDecayedCount?: number;
  missingReportingFx?: string[];
  rawAliases?: string[];
  footnotes?: string[];
}

/** Plain borderless `.fx-attn` single-line notice shown ONLY when statutory_lag financial data was actually consumed. */
export function StatutoryLagNoticeLine({ notice }: { notice?: FundamentalsNotice | null }) {
  if (!notice) return null;
  const labels = Array.isArray(notice.statutoryLagSources)
    ? [...new Set(notice.statutoryLagSources.map(formatSourceDisplayName).filter(Boolean))]
    : [];
  const sources = labels.length > 0 ? labels.join(", ") : t("Statutory deadline");
  return (
    <div className="qx-statutory-note" title={filingDateTooltip()}>
      <span className="fx-attn" title={filingDateTooltip()}>
        {t("Financials include statutory filing dates ({sources}) · restated figures, delisted stocks excluded", { sources })}
      </span>
    </div>
  );
}

/** Synthesize live-localized data notes from structured metadata fields, falling back to legacy `footnotes`. */
export function buildFundamentalsDataNotes(meta?: FundamentalsMeta | null): string[] {
  if (!meta) return [];
  const hasStructured =
    meta.filingDateMode !== undefined
    || meta.statutoryLagUsed !== undefined
    || meta.statutoryLagSources !== undefined
    || meta.droppedMissingKnownAtCount !== undefined
    || meta.adrGuardedSymbols !== undefined
    || meta.staleDecayedCount !== undefined
    || meta.missingReportingFx !== undefined;
  if (!hasStructured) {
    return Array.isArray(meta.footnotes) ? meta.footnotes.filter(Boolean) : [];
  }
  const notes: string[] = [];
  if (meta.filingDateMode === "statutory_lag" || meta.statutoryLagUsed) {
    const labels = Array.isArray(meta.statutoryLagSources)
      ? [...new Set(meta.statutoryLagSources.map(formatSourceDisplayName).filter(Boolean))]
      : [];
    const sources = labels.length > 0 ? labels.join(", ") : t("Statutory deadline");
    notes.push(
      t(
        "Filing date mode: statutory deadline when unavailable ({sources}); restated figures may be reflected and delisted stocks are excluded.",
        { sources },
      ),
    );
  } else if (meta.filingDateMode !== undefined) {
    notes.push(t("Filing date mode: actual filing date only (strict PIT)."));
  }
  if (typeof meta.droppedMissingKnownAtCount === "number" && meta.droppedMissingKnownAtCount > 0) {
    notes.push(
      t("Dropped {count} financial rows lacking a valid publication timestamp.", {
        count: meta.droppedMissingKnownAtCount,
      }),
    );
  }
  if (Array.isArray(meta.adrGuardedSymbols) && meta.adrGuardedSymbols.length > 0) {
    notes.push(
      t(
        "Valuation multiples (#30-#36) blanked to NaN for SEC 20-F ADR symbols ({symbols}) due to unavailable ordinary-to-ADS share ratios in free filings.",
        { symbols: meta.adrGuardedSymbols.slice(0, 10).join(", ") },
      ),
    );
  }
  if (typeof meta.staleDecayedCount === "number" && meta.staleDecayedCount > 0) {
    notes.push(
      t(
        "Expired stale financial readings decayed to NaN ({count} observations beyond 195/230d quarterly or 400/510d annual limits).",
        { count: meta.staleDecayedCount },
      ),
    );
  }
  if (Array.isArray(meta.missingReportingFx) && meta.missingReportingFx.length > 0) {
    notes.push(
      t(
        "Missing FX series for reporting currencies ({currencies}); cross-currency valuation multiples for affected symbols evaluated to NaN.",
        { currencies: meta.missingReportingFx.join(", ") },
      ),
    );
  }
  return notes;
}

/** Quiet Data Notes list rendered inside the bottom Settings/Data details section. */
export function FundamentalsDataNotes({ meta }: { meta?: FundamentalsMeta | null }) {
  const notes = buildFundamentalsDataNotes(meta);
  if (notes.length === 0) return null;
  return (
    <div className="qx-spec-footnotes" aria-label={t("Data notes")}>
      <div className="qx-spec-footnotes-head">{t("Data notes")}</div>
      <ul className="qx-spec-footnotes-list">
        {notes.map((note, idx) => (
          <li key={idx} className="fx-t3">{note}</li>
        ))}
      </ul>
    </div>
  );
}

export function FundamentalsControls({
  data,
  onDataChange,
  context = "signal",
  markets,
}: {
  data: DataSettings;
  onDataChange(patch: Partial<DataSettings>): void;
  context?: "signal" | "strategy";
  markets?: readonly string[];
}) {
  const [rawOpen, setRawOpen] = useState(false);
  const [aliasDraft, setAliasDraft] = useState("");
  const [metricDraft, setMetricDraft] = useState("");
  const [rawError, setRawError] = useState<string | null>(null);

  const filingMode: FilingDateMode = data.filingDateMode === "statutory_lag" ? "statutory_lag" : "strict";
  const rawList: RawFinancialSpec[] = Array.isArray(data.rawFinancials) ? data.rawFinancials : [];
  const tooltip = filingDateTooltip(markets);

  const handleAddRaw = () => {
    const alias = aliasDraft.trim();
    const metric = metricDraft.trim();
    if (!alias || !RAW_ALIAS_RE.test(alias)) {
      setRawError(t("Alias must start with a letter or underscore (letters, digits, underscores; max 64 chars)."));
      return;
    }
    if (!metric) {
      setRawError(t("Enter a Market raw financial metric name."));
      return;
    }
    if (rawList.some(item => item.alias === alias)) {
      setRawError(t("Alias '{alias}' is already declared.", { alias }));
      return;
    }
    if (rawList.length >= MAX_RAW_FINANCIALS) {
      setRawError(t("At most {limit} raw financial fields can be declared.", { limit: MAX_RAW_FINANCIALS }));
      return;
    }
    setRawError(null);
    onDataChange({ rawFinancials: [...rawList, { alias, metric }], freezeId: null });
    setAliasDraft("");
    setMetricDraft("");
  };

  const handleRemoveRaw = (alias: string) => {
    const next = rawList.filter(item => item.alias !== alias);
    onDataChange({ rawFinancials: next.length ? next : null, freezeId: null });
  };

  return (
    <>
      <TxParamRow label={t("Filing dates")} hint={tooltip}>
        <PropertySelect
          aria-label={t("Filing dates")}
          title={tooltip}
          value={filingMode}
          onChange={event => {
            const next = event.target.value as FilingDateMode;
            onDataChange({ filingDateMode: next, freezeId: null });
          }}
        >
          <option value="strict">{t("Actual filing date only")}</option>
          <option value="statutory_lag">{t("Statutory deadline when unavailable")}</option>
        </PropertySelect>
      </TxParamRow>

      <div className="qx-raw-fin">
        <TxButton
          size="sm"
          variant="quiet"
          className="qx-raw-fin-toggle"
          aria-expanded={rawOpen}
          onClick={() => setRawOpen(v => !v)}
        >
          <span>{t("Raw financial fields")}</span>
          {rawList.length > 0 && <span className="fx-t3 fx-num">{`${rawList.length}/${MAX_RAW_FINANCIALS}`}</span>}
        </TxButton>

        {rawOpen && (
          <div className="qx-raw-fin-body">
            {rawList.length > 0 && (
              <div className="qx-raw-fin-list">
                {rawList.map(item => (
                  <div key={item.alias} className="qx-raw-fin-item">
                    <span className="fx-num qx-raw-fin-alias">{formatRawFieldToken(item.alias, context)}</span>
                    <span className="fx-t3 qx-raw-fin-metric" title={item.metric}>{item.metric}</span>
                    <TxIconButton
                      size="sm"
                      icon="close"
                      label={t("Remove {alias}", { alias: item.alias })}
                      onClick={() => handleRemoveRaw(item.alias)}
                    />
                  </div>
                ))}
              </div>
            )}
            {rawList.length < MAX_RAW_FINANCIALS && (
              <div className="qx-raw-fin-add">
                <PropertyInput
                  aria-label={t("Field alias")}
                  placeholder={t("Alias (e.g. deferred_rev)")}
                  value={aliasDraft}
                  onChange={event => { setAliasDraft(event.target.value); setRawError(null); }}
                />
                <PropertyInput
                  aria-label={t("Raw metric name")}
                  placeholder={rawMetricPlaceholder(markets)}
                  value={metricDraft}
                  onChange={event => { setMetricDraft(event.target.value); setRawError(null); }}
                />
                <TxButton size="sm" variant="quiet" onClick={handleAddRaw}>{t("Add field")}</TxButton>
              </div>
            )}
            {rawError && <p className="fx-attn qx-raw-fin-err" role="alert">{rawError}</p>}
          </div>
        )}
      </div>
    </>
  );
}
