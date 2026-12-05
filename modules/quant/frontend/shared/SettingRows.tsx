/* The rows a settings column is made of, shared by the pages: a labelled row with its changed mark, a checkbox row, a number box that may also take a list. */
import { useEffect, useRef, useState, type ReactNode } from "react";
import { TxCheckbox, TxInput, TxParamRow } from "@talyx/sdk";

export function Row({id, label, hint, changed, onRevert, children}: {id: string; label: string; hint?: string; changed: boolean; onRevert?: () => void; children: ReactNode}) {
  return <div id={`fx-row-${id}`} className="fx-rowwrap"><TxParamRow label={label} hint={hint} changed={changed} onRevert={onRevert}>{children}</TxParamRow></div>;
}

export function Check({label, checked, changed, onRevert, onChange}: {label: string; checked: boolean; changed: boolean; onRevert?: () => void; onChange(value: boolean): void}) {
  if (onRevert) return <TxParamRow wide changed={changed} onRevert={onRevert}><TxCheckbox label={label} checked={checked} onCheckedChange={onChange} /></TxParamRow>;
  return <div className="fx-chk" data-changed={changed ? "" : undefined}><TxCheckbox label={label} checked={checked} onCheckedChange={onChange} /></div>;
}

/** A number box: it keeps what is typed until it is a valid number, debouncing commits so intermediate edits never trigger HTTP 400. */
export function NumberBox({label, value, unit, integer, min, max, onValue, allowEmpty}: {
  label: string; value: number | null | undefined; unit?: string; integer?: boolean; min?: number; max?: number; onValue(value: number | null): void; allowEmpty?: boolean;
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

  const commit = (raw: string, immediate: boolean) => {
    if (timer.current) { clearTimeout(timer.current); timer.current = null; }
    const text = raw.trim();
    if (text === "") {
      setInvalid(false);
      if (allowEmpty) {
        const fire = () => { timer.current = null; setDraft(null); onValue(null); };
        if (immediate) fire(); else timer.current = setTimeout(fire, 450);
      } else if (immediate) {
        setDraft(null);
      }
      return;
    }
    if (text === "-" || text === "." || text === "-.") {
      setInvalid(false);
      return;
    }
    const number = Number(text);
    const bad = !Number.isFinite(number) || (integer && !Number.isInteger(number))
      || (min !== undefined && number < min) || (max !== undefined && number > max);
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

  return <TxInput numeric aria-label={label} aria-invalid={invalid || undefined} value={draft ?? external} suffix={unit}
    onChange={event => {
      const text = event.target.value;
      setDraft(text);
      commit(text, false);
    }}
    onBlur={() => { if (draft !== null) commit(draft, true); }} />;
}
