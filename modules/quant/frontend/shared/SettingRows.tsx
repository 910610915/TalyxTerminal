import { PropertyInput } from "./PropertyField";
/* The rows a settings column is made of, shared by the pages: a labelled row with its changed mark, a checkbox row, a number box that may also take a list. */
import { useEffect, useRef, useState, type ReactNode } from "react";
import { TxCheckbox } from "@talyx/sdk";
import { TxParamRow } from "../ui";
import { t } from "../i18n";

export function Row({id, label, hint, changed, onRevert, children}: {id: string; label: string; hint?: string; changed: boolean; onRevert?: () => void; children: ReactNode}) {
  return <div id={`fx-row-${id}`} className="fx-rowwrap"><TxParamRow label={label} hint={hint} changed={changed} onRevert={onRevert}>{children}</TxParamRow></div>;
}

export function Check({label, checked, changed, onRevert, onChange}: {label: string; checked: boolean; changed: boolean; onRevert?: () => void; onChange(value: boolean): void}) {
  if (onRevert) return <TxParamRow wide changed={changed} onRevert={onRevert}><TxCheckbox label={label} checked={checked} onCheckedChange={onChange} /></TxParamRow>;
  return <div className="fx-chk" data-changed={changed ? "" : undefined}><TxCheckbox label={label} checked={checked} onCheckedChange={onChange} /></div>;
}

/** A number box: it keeps what is typed until it is a valid number, debouncing commits so intermediate edits never trigger HTTP 400. */
export function NumberBox({label, value, unit, boundsUnit, integer, min, max, exclusiveMin, onValue, allowEmpty, disabled, title}: {
  label: string; value: number | null | undefined; unit?: string; boundsUnit?: string; integer?: boolean;
  min?: number; max?: number; exclusiveMin?: boolean; onValue(value: number | null): void; allowEmpty?: boolean;
  disabled?: boolean; title?: string;
}) {
  const [draft, setDraft] = useState<string | null>(null);
  const [invalid, setInvalid] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => {
    if (timer.current) { clearTimeout(timer.current); timer.current = null; }
    setDraft(null);
    setInvalid(false);
    return () => { if (timer.current) { clearTimeout(timer.current); timer.current = null; } };
  }, [value]);
  const external = value === null || value === undefined ? "" : String(value);

  const belowMin = (number: number) => min !== undefined && (exclusiveMin ? number <= min : number < min);
  const aboveMax = (number: number) => max !== undefined && number > max;

  const commit = (raw: string, immediate: boolean) => {
    if (timer.current) { clearTimeout(timer.current); timer.current = null; }
    const text = raw.trim();
    if (text === "") {
      setInvalid(!allowEmpty);
      if (allowEmpty) {
        const fire = () => { timer.current = null; setDraft(null); onValue(null); };
        if (immediate) fire(); else timer.current = setTimeout(fire, 450);
      }
      return;
    }
    if (text === "-" || text === "." || text === "-.") {
      setInvalid(true);
      return;
    }
    const number = Number(text);
    const bad = !Number.isFinite(number) || (integer && !Number.isInteger(number))
      || belowMin(number) || aboveMax(number);
    setInvalid(bad);
    if (bad) return;
    const fire = () => {
      timer.current = null;
      setDraft(null);
      if (number !== value) onValue(number);
    };
    if (immediate) fire();
    else timer.current = setTimeout(fire, 450);
  };

  const n = Number(draft);
  const u = boundsUnit ?? unit;
  const rangeProblem = (): string => {
    if (min !== undefined && max !== undefined) {
      if (exclusiveMin) {
        return u
          ? t("Must be above {min} and at most {max} {unit}", { min, max, unit: u })
          : t("Must be above {min} and at most {max}", { min, max });
      }
      return u
        ? t("Must be {min}–{max} {unit}", { min, max, unit: u })
        : t("Must be {min}–{max}", { min, max });
    }
    if (belowMin(n) && min !== undefined) {
      if (exclusiveMin) return u ? t("Must be above {min} {unit}", { min, unit: u }) : t("Must be above {min}", { min });
      return u ? t("Must be at least {min} {unit}", { min, unit: u }) : t("Must be at least {min}", { min });
    }
    if (aboveMax(n) && max !== undefined) {
      return u ? t("Must be at most {max} {unit}", { max, unit: u }) : t("Must be at most {max}", { max });
    }
    return t("Enter a valid number");
  };
  const problem = !invalid ? undefined : !draft?.trim() || !Number.isFinite(n) ? t("Enter a valid number")
    : integer && !Number.isInteger(n) ? t("Enter a whole number")
    : belowMin(n) || aboveMax(n) ? rangeProblem() : t("Enter a valid number");
  return <PropertyInput numeric aria-label={label} aria-invalid={invalid || undefined} value={draft ?? external} suffix={unit} problem={problem} disabled={disabled} title={title}
    onChange={event => {
      const text = event.target.value;
      setDraft(text);
      commit(text, false);
    }}
    onBlur={() => { if (draft !== null) commit(draft, true); }} />;
}
