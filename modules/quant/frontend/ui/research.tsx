/* Quant research workbench UI components migrated from sdk/ui.
   Composed exclusively from @talyx/sdk primitives; styles live in research.css. */
import { useState, type CSSProperties, type ReactNode } from "react";
import { formatShortcut, TxButton, TxIcon, TxMenu, TxPopover, type IconName, type TxMenuItem } from "@talyx/sdk";
import { t } from "../i18n";
import "./research.css";

const on = (value: boolean | undefined) => (value ? "" : undefined);

export function TxSpacer() {
  return <span className="tx-spacer" />;
}

export function TxObjectTitle({ name, kind, tags, onClick }: { name: string; kind: string; tags?: ReactNode; onClick?: () => void }) {
  return <TxButton variant="quiet" className="tx-objtitle" onClick={onClick}><b>{name}</b><span className="tx-objkind">{kind}</span>{tags}</TxButton>;
}

/** One part of the data chip. Priority 2 parts hide first when the head is narrow, then priority 3; priority 1 truncates. */
export interface TxDataPart { text: string; strong?: boolean; lock?: boolean; priority?: 1 | 2 | 3; title?: string }

// ---------------------------------------------------------------- run button and progress
/** One kind of run in the run button's menu. A kind that cannot run gives the reason, shown under its name. */
export interface TxRunKind { id: string; label: string; icon?: IconName; hint?: string; disabled?: boolean; reason?: string; separated?: boolean; current?: boolean }

/** One run button whose label follows the chosen kind; the arrow opens the kinds. A locked button uses something once (a held-out period). */
export function TxRunButton({ label, kinds, onRun, onKind, locked, disabled, title }: {
  label: string; kinds: TxRunKind[]; onRun: () => void; onKind: (id: string) => void; locked?: boolean; disabled?: boolean; title?: string;
}) {
  const items: TxMenuItem[] = kinds.map(kind => ({
    id: kind.id, label: kind.label, icon: kind.icon, hint: kind.hint, disabled: kind.disabled, detail: kind.disabled ? kind.reason : undefined,
    separated: kind.separated, checked: kind.current, onSelect: () => onKind(kind.id),
  }));
  const variant = locked ? "default" : "primary";
  return <span className="tx-runbutton" data-locked={on(locked)} data-disabled={on(disabled)}>
    <TxButton variant={variant} className="tx-runbutton-main" disabled={disabled} onClick={onRun} title={title ?? t("{label} ({shortcut})", { label, shortcut: formatShortcut("Ctrl+Enter") })}>
      {locked ? <TxIcon name="lock" /> : <TxIcon name="play" data-fill="" />}{label}
    </TxButton>
    <TxMenu label={t("Kind of run")} align="end" items={items} trigger={
      <TxButton variant={variant} className="tx-runbutton-caret" disabled={disabled} aria-label={t("Kind of run")}>
        <TxIcon name="chevron" />
      </TxButton>
    } />
  </span>;
}

export interface TxRunStep { label: string; state: "done" | "now" | "next"; time?: string }

/** What is running, in the head: run, short count, bar, time, Stop. The stage shows when the head is wide; the steps open on click. */
export function TxRunProgress({ run, stage, count, value, elapsed, steps, onStop }: {
  run: string; stage: string; count?: string; value?: number | null; elapsed?: string; steps?: TxRunStep[]; onStop?: () => void;
}) {
  const [open, setOpen] = useState(false);
  const trigger = <TxButton variant="default" className="tx-runprogress-btn" title={stage}>
    <span className="tx-spin" /><b>{run}</b><span className="tx-runstage">{stage}</span>{count && <span className="tx-runcount">{count}</span>}
    {value != null && <span className="tx-runbar"><i style={{ width: `${Math.round(value * 100)}%` }} /></span>}
    {elapsed && <span className="tx-runtime">{elapsed}</span>}
  </TxButton>;
  const main = steps
    ? <TxPopover open={open} onOpenChange={setOpen} trigger={trigger} label={t("Steps")}>
        <div className="tx-runsteps">{steps.map((step, index) => <div key={index} data-state={step.state}>
          {step.state === "done" ? <TxIcon name="check" /> : step.state === "now" ? <span className="tx-spin" /> : <TxIcon name="circle" />}
          <span>{step.label}</span><span className="tx-steptime">{step.time ?? ""}</span>
        </div>)}</div>
      </TxPopover>
    : trigger;
  return <span className="tx-runprogress">
    {main}
    {onStop && <TxButton variant="quiet" size="sm" className="tx-runstop" onClick={onStop}><TxIcon name="stop" />{t("Stop")}</TxButton>}
  </span>;
}

// ---------------------------------------------------------------- run strip: which run is shown, compared with what
/** The shown run as a menu of runs. */
export function TxRunPicker({ run, items }: { run: string; items: TxMenuItem[] }) {
  return <TxMenu label={t("Show another run")} items={items} trigger={<TxButton size="sm" className="tx-runpick">{run}<TxIcon name="chevron" /></TxButton>} />;
}

/** The compared run as a menu; `run` null offers Compare. Its line's look is in the chart, by its name at the line's end. */
export function TxCompare({ run, items }: { run: string | null; items: TxMenuItem[] }) {
  return <TxMenu label={t("Compare with another run")} items={items} trigger={<TxButton size="sm" variant="quiet" className="tx-compare">
    {run ? <>{t("vs")} <b>{run}</b></> : t("Compare")}<TxIcon name="chevron" />
  </TxButton>} />;
}

// ---------------------------------------------------------------- parameter column: code's settings and platform settings
export function TxParams({ children, footer }: { children: ReactNode; footer?: ReactNode }) {
  return <div className="tx-params"><div className="tx-params-scroll">{children}</div>{footer && <footer>{footer}</footer>}</div>;
}

/** One layer of settings: declared in the code, or given by the platform for every run. Counts values changed since the shown run. */
export function TxParamLayer({ title, source, note, changed, onReset }: { title: string; source?: string; note?: string; changed?: number; onReset?: () => void }) {
  return <div className="tx-params-layer"><h3>{title}</h3>{source && <span className="tx-layersource">{source}</span>}{note && <span className="tx-layernote">{note}</span>}
    {changed ? <span className="tx-layerstate"><span className="tx-layerchanged">{changed} {t("changed")}</span><TxButton size="sm" variant="quiet" className="tx-layerreset" onClick={onReset}>{t("Reset")}</TxButton></span> : null}</div>;
}

/** A folding group of settings; folded, it shows a one-line summary. */
export function TxParamGroup({ title, summary, changed, defaultOpen = true, children }: { title: string; summary?: string; changed?: boolean; defaultOpen?: boolean; children: ReactNode }) {
  const [open, setOpen] = useState(defaultOpen);
  return <div className="tx-params-group" data-closed={on(!open)}>
    <h4 data-changed={on(changed)} onClick={() => setOpen(!open)}><TxIcon name="chevron" /><span>{title}</span>{summary && <span className="tx-groupsummary" title={summary}>{summary}</span>}</h4>
    {children}
  </div>;
}

/** One setting. `hint` is its meaning on hover. A value changed but not run has an orange edge. */
export function TxParamRow({ label, hint, changed, wide, onRevert, children }: { label?: string; hint?: string; changed?: boolean; wide?: boolean; onRevert?: () => void; children: ReactNode }) {
  return <div className="tx-params-row" data-changed={on(changed)} data-wide={on(wide)} data-revert={on(changed && !!onRevert)}>
    {!wide && <span className="tx-paramlabel" title={hint}>{label}</span>}{children}
    {changed && onRevert && <TxButton size="sm" variant="quiet" title={t("Restore last run value")} aria-label={t("Restore {value} to last run value", { value: label ?? t("row") })} onClick={onRevert}><TxIcon name="undo" /></TxButton>}
  </div>;
}

/** A read-only value in the column (e.g. a fee read from another module). */
export function TxParamValue({ children, icon, text }: { children: ReactNode; icon?: IconName; text?: boolean }) {
  return <span className="tx-paramvalue" data-text={on(text)}>{icon && <TxIcon name={icon} />}{children}</span>;
}

// ---------------------------------------------------------------- heatmap
export interface TxHeatCell { value?: number; title?: string; state?: "failed" | "notrun" }

/**
 * Two settings against one measure, shown in place of the main chart for a sweep or a batch. By default one neutral hue from the
 * lowest value to the highest; `scale="updown"` colours by direction (up and down colours, the user's setting) around zero, for
 * measures whose sign is the point (a return, a profit).
 */
export function TxHeatmap({ title, axes, metric, x, y, cells, selected, best, scale = "neutral", format = value => value.toFixed(2), onCell }: {
  title: string; axes?: string; metric?: ReactNode; x: ReactNode[]; y: ReactNode[]; cells: (TxHeatCell | null)[][];
  selected?: [number, number]; best?: [number, number]; scale?: "neutral" | "updown"; format?: (value: number) => string; onCell?: (row: number, column: number) => void;
}) {
  const values = cells.flat().filter((cell): cell is TxHeatCell => Boolean(cell && cell.value !== undefined && !cell.state)).map(cell => cell.value as number);
  const low = values.length ? Math.min(...values) : 0, high = values.length ? Math.max(...values) : 0;
  const span = Math.max(1e-9, ...values.map(Math.abs));
  const heatStyle = (value: number): CSSProperties => {
    const alpha = scale === "updown"
      ? (8 + Math.min(1, Math.abs(value) / span) * 50) / 100
      : (12 + (high > low ? (value - low) / (high - low) : 1) * 58) / 100;
    return { ["--q-heat-alpha" as string]: alpha.toFixed(3) };
  };
  const same = (pair: [number, number] | undefined, r: number, c: number) => Boolean(pair && pair[0] === r && pair[1] === c);
  return <div className="tx-heatmap" data-scale={scale}>
    <header><h3>{title}</h3>{axes && <span className="tx-heataxes">{axes}</span>}{metric}
      {values.length > 0 && <span className="tx-heatscale"><span>{format(scale === "updown" ? -span : low)}</span><i /><span>{format(scale === "updown" ? span : high)}</span></span>}</header>
    <table><thead><tr><th />{x.map((value, index) => <th key={index} scope="col">{value}</th>)}</tr></thead>
      <tbody>{y.map((label, r) => <tr key={r}><th scope="row">{label}</th>{x.map((_, c) => {
        const cell = cells[r]?.[c];
        const hasValue = Boolean(cell && cell.value !== undefined && !cell.state);
        const heatKind = hasValue ? (scale === "updown" ? (cell!.value! >= 0 ? "up" : "down") : "neutral") : undefined;
        return <td key={c} data-state={cell?.state} data-heat={heatKind} data-selected={on(same(selected, r, c))} data-best={on(same(best, r, c))} title={cell?.title}
          style={hasValue ? heatStyle(cell!.value!) : undefined} onClick={() => onCell?.(r, c)}>
          {cell?.state === "failed" ? t("failed") : cell?.state === "notrun" || !cell || cell.value === undefined ? "—" : format(cell.value)}</td>;
      })}</tr>)}</tbody></table>
  </div>;
}

// ---------------------------------------------------------------- region heads
/** The title row of a region in the result area (a chart, a table, a log), with its own controls. */
export function TxRegionHead({ title, sub, children }: { title: string; sub?: string; children?: ReactNode }) {
  return <div className="tx-regionhead"><h3>{title}</h3>{sub && <span className="tx-regionsub" title={sub}>{sub}</span>}<span className="tx-spacer" /><span className="tx-regionkeys" data-tx-keys="" />{children}</div>;
}
