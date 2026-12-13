import { PropertyInput } from "../../shared/PropertyField";
/* A number box that also takes several values ("24, 48, 96"): one value is the setting, several are a range to sweep. */
import { useEffect, useRef, useState } from "react";
import { t } from "../../i18n";

export function RangeBox({label, value, unit, boundsUnit, integer, min, max, range, error, onValue, onRange}: {
  label: string; value: number; unit?: string; boundsUnit?: string; integer?: boolean; min?: number; max?: number; range?: string; error?: string;
  onValue(value: number): void; onRange(text: string | null): void;
}) {
  const [draft, setDraft] = useState<string | null>(null);
  const [localError, setLocalError] = useState<string | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => {
    if (timer.current) { clearTimeout(timer.current); timer.current = null; }
    setDraft(null);
    setLocalError(null);
    return () => { if (timer.current) { clearTimeout(timer.current); timer.current = null; } };
  }, [value, range]);

  const validateSingle = (raw: string): { ok: true; num: number } | { ok: false; msg: string | null } => {
    const trimmed = raw.trim();
    const u = boundsUnit ?? unit;
    if (trimmed === "") return { ok: false, msg: t("Enter a valid number") };
    const num = Number(trimmed);
    if (!Number.isFinite(num)) return { ok: false, msg: t("Enter a valid number") };
    if (integer && !Number.isInteger(num)) {
      return {
        ok: false,
        msg: min !== undefined && max !== undefined && u
          ? t("Enter a whole number ({min}–{max} {unit})", { min, max, unit: u })
          : t("Enter a whole number"),
      };
    }
    if ((min !== undefined && num < min) || (max !== undefined && num > max)) {
      if (min !== undefined && max !== undefined) {
        return {
          ok: false,
          msg: u ? t("Must be {min}–{max} {unit}", { min, max, unit: u }) : t("Must be {min}–{max}", { min, max }),
        };
      }
      if (min !== undefined && num < min) {
        return { ok: false, msg: u ? t("Must be at least {min} {unit}", { min, unit: u }) : t("Must be at least {min}", { min }) };
      }
      if (max !== undefined && num > max) {
        return { ok: false, msg: u ? t("Must be at most {max} {unit}", { max, unit: u }) : t("Must be at most {max}", { max }) };
      }
    }
    return { ok: true, num };
  };

  const commit = (raw: string, immediate: boolean) => {
    if (timer.current) { clearTimeout(timer.current); timer.current = null; }
    if (/[,，、]/.test(raw)) {
      setLocalError(null);
      setDraft(null);
      onRange(raw.replace(/[，、]/g, ","));
      return;
    }
    const check = validateSingle(raw);
    if (!check.ok) {
      setLocalError(check.msg);
      return;
    }
    setLocalError(null);
    const fire = () => {
      timer.current = null;
      onRange(null);
      if (check.num !== value) onValue(check.num);
      setDraft(null);
    };
    if (immediate) fire();
    else timer.current = setTimeout(fire, 450);
  };

  const shown = draft ?? range ?? String(value);
  const shownError = draft === null ? error : localError ?? undefined;
  return <span className="sv-rangebox" data-range={range ? "" : undefined} data-error={shownError ? "" : undefined}>
    <PropertyInput aria-label={label} numeric={!range} aria-invalid={shownError ? true : undefined} value={shown} suffix={unit}
      title={t("Comma-separated values run a sweep")}
      onChange={event => {
        const text = event.target.value;
        setDraft(text);
        commit(text, false);
      }}
      onBlur={() => { if (draft !== null) commit(draft, true); }} />
    {shownError && <span className="sv-rangeerror" role="alert">{shownError}</span>}
  </span>;
}
