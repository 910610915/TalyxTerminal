/* Spacious top formula editor bar for Signal Formula mode.
   Instant syntax validation via validate_object(mode="formula"), exact char offset & fix button,
   searchable 47-operator picker, $vwap / $lib.* field picker, and one-click Write as code.
   Strictly compliant with moduleUiRules: zero native <button>/<input>/<textarea>, 100% @talyx/sdk controls. */
import { t } from "../i18n";
import { useMemo, useRef, useState } from "react";
import { TxButton, TxIcon, TxPopover, TxSearch, TxTextarea } from "@talyx/sdk";
import type { FieldSpec, FormulaError, FormulaWarning, OperatorSpec } from "./api";
import type { SignalUniverseFlags } from "./SignalSetup";

const EQUITY_ONLY_MARKET_FIELDS = new Set(["$shares", "$industry"]);

export function filterFieldSpecsForUniverse(
  specs: readonly FieldSpec[],
  flags?: Pick<SignalUniverseFlags, "resolved" | "hasPerp" | "hasCn" | "hasEquity">,
): FieldSpec[] {
  if (!flags || !flags.resolved) return [...specs];
  return specs.filter(item => {
    if (item.group === "perpetual") return flags.hasPerp;
    if (item.group === "cn_equity") return flags.hasCn;
    if (item.group === "fundamentals") return flags.hasEquity;
    if (item.group === "market" && EQUITY_ONLY_MARKET_FIELDS.has(item.name)) return flags.hasEquity;
    return true;
  });
}

function fieldDescriptions(): Record<string, string> {
  return {
    "$open": t("Open price"),
    "$high": t("High price"),
    "$low": t("Low price"),
    "$close": t("Close price"),
    "$volume": t("Trading volume"),
    "$turnover": t("Real trading turnover"),
    "$vwap": t("Real turnover-based VWAP (NaN when source lacks real turnover)"),
    "$amount": t("Dollar volume (real turnover when present, else close × volume)"),
    "$industry": t("Industry classification"),
    "$size": t("Market capitalization (or dollar volume proxy)"),
    "$shares": t("Total shares outstanding"),
    "$liq_long": t("Long position liquidations in USD within the bar (0 when covered and quiet, NaN when uncovered)"),
    "$liq_short": t("Short position liquidations in USD within the bar (0 when covered and quiet, NaN when uncovered)"),
    "$liq_total": t("Total liquidations in USD (long + short) within the bar"),
    "$liq_net": t("Net liquidation flow in USD (short - long) within the bar"),
    "$liq_count": t("Liquidation event count on tick-covered bars (NaN for periodic aggregators)"),
  };
}

function fieldGroupLabel(group: string): string {
  if (group === "market") return t("Market & orderflow");
  if (group === "perpetual") return t("Perpetual & derivatives");
  if (group === "cn_equity") return t("China A-share");
  if (group === "derived") return t("Derived series");
  if (group === "fundamentals") return t("Fundamentals (PIT)");
  if (group === "library") return t("Library snapshots");
  return group;
}

function cadenceLabel(cadence: string): string {
  if (cadence === "Bar") return t("Bar");
  if (cadence === "Daily") return t("Daily");
  if (cadence === "Raw") return t("Raw");
  return cadence;
}

function operatorGroupLabel(group: string): string {
  if (group === "Over time") return t("Over time");
  if (group === "Across names") return t("Across names");
  if (group === "Math and logic") return t("Math and logic");
  if (group === "Other series") return t("Other series");
  return group;
}

export function SignalFormulaBar({
  value,
  error,
  warnings = [],
  validating,
  operators,
  fields,
  fieldSpecs,
  universeFlags,
  derivedSeries,
  libraryKeys,
  onChange,
  onRun,
  onWriteAsCode,
  writingCode,
}: {
  value: string;
  error: FormulaError | null;
  warnings?: FormulaWarning[];
  validating: boolean;
  operators: OperatorSpec[];
  fields: string[];
  fieldSpecs?: FieldSpec[];
  universeFlags?: Pick<SignalUniverseFlags, "resolved" | "hasPerp" | "hasCn" | "hasEquity">;
  derivedSeries?: { provider: string; key: string; alias?: string | null; timeframe?: string | null }[] | null;
  libraryKeys: string[];
  onChange(next: string): void;
  onRun(): void;
  onWriteAsCode(): void;
  writingCode: boolean;
}) {
  const areaRef = useRef<HTMLTextAreaElement>(null);
  const [fieldsOpen, setFieldsOpen] = useState(false);
  const [fieldQuery, setFieldQuery] = useState("");
  const [opsOpen, setOpsOpen] = useState(false);
  const [opQuery, setOpQuery] = useState("");

  const insertAtCursor = (snippet: string) => {
    const el = areaRef.current;
    const start = el ? (el.selectionStart ?? value.length) : value.length;
    const end = el ? (el.selectionEnd ?? value.length) : value.length;
    const next = value.slice(0, start) + snippet + value.slice(end);
    onChange(next);
    setFieldsOpen(false);
    setOpsOpen(false);
    requestAnimationFrame(() => {
      el?.focus();
      const pos = start + snippet.length;
      el?.setSelectionRange(pos, pos);
    });
  };

  const applyFix = () => {
    if (!error?.fix) return;
    const at = Math.max(0, Math.min(error.at, value.length));
    const len = Math.max(0, error.length);
    const next = value.slice(0, at) + error.fix + value.slice(at + len);
    onChange(next);
    requestAnimationFrame(() => areaRef.current?.focus());
  };

  const groupedOperators = useMemo(() => {
    const q = opQuery.trim().toLowerCase();
    const groups = new Map<string, OperatorSpec[]>();
    for (const op of operators) {
      if (q && !op.name.toLowerCase().includes(q) && !op.help.toLowerCase().includes(q) && !op.signature.toLowerCase().includes(q)) {
        continue;
      }
      const list = groups.get(op.group) ?? [];
      list.push(op);
      groups.set(op.group, list);
    }
    return [...groups.entries()];
  }, [operators, opQuery]);

  const groupedFields = useMemo(() => {
    const q = fieldQuery.trim().toLowerCase();
    const descs = fieldDescriptions();
    const baseSpecs: FieldSpec[] = fieldSpecs && fieldSpecs.length > 0
      ? [...fieldSpecs]
      : (fields.length ? fields : Object.keys(descs)).map(name => ({
          name,
          group: "market",
          label: name,
          help: descs[name] ?? "",
        }));
    const rawSpecs: FieldSpec[] = derivedSeries !== undefined
      ? baseSpecs.filter(item => item.group !== "derived")
      : baseSpecs;
    const specs: FieldSpec[] = filterFieldSpecsForUniverse(rawSpecs, universeFlags);
    const existingNames = new Set(specs.map(item => item.name));
    for (const ds of derivedSeries ?? []) {
      const provider = String(ds.provider ?? "").trim();
      const key = String(ds.key ?? "").trim();
      if (!provider || !key) continue;
      const alias = String(ds.alias ?? `${provider}.${key}`).trim();
      const name = `$derived.${alias}`;
      if (existingNames.has(name)) continue;
      existingNames.add(name);
      specs.push({
        name,
        group: "derived",
        label: `${provider}:${key}`,
        cadence: ds.timeframe ?? "PIT",
        help: t("Configured derived series {provider}:{key}", { provider, key }),
      });
    }
    for (const k of libraryKeys) {
      const name = k.startsWith("$lib.") ? k : `$lib.${k}`;
      specs.push({ name, group: "library", label: k, help: t("Attached snapshot library series") });
    }
    const groups = new Map<string, FieldSpec[]>();
    for (const item of specs) {
      if (
        q
        && !item.name.toLowerCase().includes(q)
        && !item.label.toLowerCase().includes(q)
        && !item.help.toLowerCase().includes(q)
      ) {
        continue;
      }
      const list = groups.get(item.group) ?? [];
      list.push(item);
      groups.set(item.group, list);
    }
    return [...groups.entries()];
  }, [fieldSpecs, fields, universeFlags, derivedSeries, libraryKeys, fieldQuery]);

  const errorPos = error ? (typeof error.offset === "number" ? error.offset : error.at) + 1 : null;

  return <section className="sg-formula-bar" aria-label={t("Signal formula")} data-invalid={error ? "" : undefined}>
    <div className="sg-formula-main">
      <div className="sg-formula-input-wrap">
        <TxTextarea
          ref={areaRef}
          className="sg-formula-input"
          rows={2}
          spellCheck={false}
          aria-label={t("Signal formula")}
          aria-invalid={error ? true : undefined}
          placeholder={t("e.g. CSRank($close / Ref($close, 20) - 1)")}
          value={value}
          onChange={event => onChange(event.target.value.replace(/\r?\n/g, " "))}
          onKeyDown={event => {
            if (event.key === "Enter" && !event.shiftKey) {
              event.preventDefault();
              onRun();
            }
          }}
        />
      </div>
      <div className="sg-formula-tools">
        <TxPopover
          flush
          open={fieldsOpen}
          onOpenChange={setFieldsOpen}
          label={t("Fields")}
          align="end"
          trigger={<TxButton size="sm" variant="quiet">{t("Fields")}</TxButton>}
        >
          <div className="sg-picker-pop">
            <div className="sg-picker-search">
              <TxSearch
                value={fieldQuery}
                onValueChange={setFieldQuery}
                placeholder={t("Filter fields")}
                aria-label={t("Filter fields")}
              />
            </div>
            <div className="tx-popover-scroll sg-picker-list">
              {groupedFields.length === 0 ? (
                <p className="fx-empty">{t("No matching fields")}</p>
              ) : (
                groupedFields.map(([group, items]) => (
                  <div key={group} className="sg-op-group">
                    <div className="sg-op-group-title">{fieldGroupLabel(group)}</div>
                    {items.map(spec => (
                      <TxButton
                        key={spec.name}
                        size="sm"
                        variant="row"
                        className="sg-picker-row"
                        title={spec.help || spec.label}
                        onClick={() => insertAtCursor(spec.name)}
                      >
                        <span className="fx-num sg-picker-code">{spec.name}</span>
                        {spec.cadence && <span className="fx-t3 sg-picker-cadence">{cadenceLabel(spec.cadence)}</span>}
                        <span className="fx-t3 sg-picker-help">{spec.label || spec.help}</span>
                      </TxButton>
                    ))}
                  </div>
                ))
              )}
            </div>
          </div>
        </TxPopover>

        <TxPopover
          flush
          size="compact"
          open={opsOpen}
          onOpenChange={setOpsOpen}
          label={t("Operators")}
          align="end"
          trigger={<TxButton size="sm" variant="quiet">{t("Operators ({count})", { count: operators.length || 47 })}</TxButton>}
        >
          <div className="sg-picker-pop sg-picker-ops">
            <div className="sg-picker-search">
              <TxSearch
                value={opQuery}
                onValueChange={setOpQuery}
                placeholder={t("Filter 47 operators")}
                aria-label={t("Filter 47 operators")}
              />
            </div>
            <div className="tx-popover-scroll sg-picker-list">
              {groupedOperators.length === 0 ? (
                <p className="fx-empty">{t("No matching operators")}</p>
              ) : (
                groupedOperators.map(([group, items]) => (
                  <div key={group} className="sg-op-group">
                    <div className="sg-op-group-title">{operatorGroupLabel(group)}</div>
                    {items.map(op => (
                      <TxButton
                        key={op.name}
                        size="sm"
                        variant="row"
                        className="sg-picker-row"
                        title={op.help}
                        onClick={() => insertAtCursor(`${op.name}(`)}
                      >
                        <span className="fx-num sg-picker-code">{op.signature}</span>
                        <span className="fx-t3 sg-picker-help">{op.help}</span>
                      </TxButton>
                    ))}
                  </div>
                ))
              )}
            </div>
          </div>
        </TxPopover>

        <TxButton
          size="sm"
          variant="quiet"
          disabled={writingCode || !value.trim() || error !== null}
          title={t("Convert formula into editable Python code")}
          onClick={onWriteAsCode}
        >
          <TxIcon name="code" />
          <span>{writingCode ? t("Converting…") : t("Write as code")}</span>
        </TxButton>
      </div>
    </div>

    {(error || validating) && (
      <div className="sg-formula-status" role={error ? "alert" : "status"}>
        {error ? (
          <>
            <TxIcon name="alert" />
            <span className="sg-formula-err-msg">
              {error.kind === "future" ? t("Lookahead blocked: {message}", { message: error.message }) : error.message}
            </span>
            {errorPos !== null && (
              <span className="fx-t3 fx-num">{t("char {pos}", { pos: errorPos })}</span>
            )}
            {error.fix && (
              <TxButton size="sm" variant="quiet" onClick={applyFix}>
                {t("Use {fix}", { fix: error.fix })}
              </TxButton>
            )}
          </>
        ) : (
          <span className="fx-t3">{t("Checking formula…")}</span>
        )}
      </div>
    )}
    {!error && warnings.length > 0 && warnings.map((warn, idx) => (
      <div key={`${warn.code}-${idx}`} className="sg-formula-warn" role="status">
        <TxIcon name="alert" />
        <span>{warn.message}</span>
      </div>
    ))}
  </section>;
}
