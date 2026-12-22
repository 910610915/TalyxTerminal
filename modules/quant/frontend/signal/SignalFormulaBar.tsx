/* Spacious top formula editor bar for Signal Formula mode.
   Instant syntax validation via validate_object(mode="formula"), exact char offset & fix button,
   searchable 47-operator picker, $vwap / $lib.* field picker, and one-click Write as code.
   Strictly compliant with moduleUiRules: zero native <button>/<input>/<textarea>, 100% @talyx/sdk controls. */
import { t } from "../i18n";
import { useMemo, useRef, useState } from "react";
import { TxButton, TxIcon, TxPopover, TxSearch, TxTextarea } from "@talyx/sdk";
import type { FormulaError, FormulaWarning, OperatorSpec } from "./api";

const FIELD_DESCRIPTIONS: Record<string, string> = {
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
};

const OPERATOR_GROUP_LABELS: Record<string, string> = {
  "Over time": t("Over time"),
  "Across names": t("Across names"),
  "Math and logic": t("Math and logic"),
  "Other series": t("Other series"),
};

export function SignalFormulaBar({
  value,
  error,
  warnings = [],
  validating,
  operators,
  fields,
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
  libraryKeys: string[];
  onChange(next: string): void;
  onRun(): void;
  onWriteAsCode(): void;
  writingCode: boolean;
}) {
  const areaRef = useRef<HTMLTextAreaElement>(null);
  const [fieldsOpen, setFieldsOpen] = useState(false);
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

  const allFields = useMemo(() => {
    const base = fields.length ? fields : Object.keys(FIELD_DESCRIPTIONS);
    const lib = libraryKeys.map(k => (k.startsWith("$lib.") ? k : `$lib.${k}`));
    return [...base, ...lib];
  }, [fields, libraryKeys]);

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
          open={fieldsOpen}
          onOpenChange={setFieldsOpen}
          label={t("Fields")}
          align="end"
          trigger={<TxButton size="sm" variant="quiet">{t("Fields")}</TxButton>}
        >
          <div className="sg-picker-pop">
            <div className="sg-picker-head">
              <span>{t("Price & library fields")}</span>
            </div>
            <div className="sg-picker-list">
              {allFields.map(fld => (
                <TxButton
                  key={fld}
                  size="sm"
                  variant="row"
                  className="sg-picker-row"
                  onClick={() => insertAtCursor(fld)}
                >
                  <span className="fx-num sg-picker-code">{fld}</span>
                  <span className="fx-t3 sg-picker-help">
                    {FIELD_DESCRIPTIONS[fld] ?? (fld.startsWith("$lib.") ? t("Attached snapshot library series") : "")}
                  </span>
                </TxButton>
              ))}
            </div>
          </div>
        </TxPopover>

        <TxPopover
          open={opsOpen}
          onOpenChange={setOpsOpen}
          label={t("Operators")}
          align="end"
          trigger={<TxButton size="sm" variant="quiet">{t("Operators ({count})", { count: operators.length || 47 })}</TxButton>}
        >
          <div className="sg-picker-pop sg-picker-ops">
            <TxSearch
              value={opQuery}
              onValueChange={setOpQuery}
              placeholder={t("Filter 47 operators")}
              aria-label={t("Filter 47 operators")}
            />
            <div className="sg-picker-list">
              {groupedOperators.length === 0 ? (
                <p className="fx-empty">{t("No matching operators")}</p>
              ) : (
                groupedOperators.map(([group, items]) => (
                  <div key={group} className="sg-op-group">
                    <div className="sg-op-group-title">{OPERATOR_GROUP_LABELS[group] ?? group}</div>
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
