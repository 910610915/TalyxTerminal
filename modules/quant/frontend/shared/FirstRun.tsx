import { t } from "../i18n";
import { type ReactNode } from "react";
import { TxButton, TxIcon } from "@talyx/sdk";
import "./firstrun.css";

export interface FirstLine {label: string; value: ReactNode; /** Still needed before the run can start. */ missing?: boolean; onClick?(): void}

export function FirstRun({lines, children, title}: {lines: FirstLine[]; children?: ReactNode; title: string}) {
  return <div className="qx-first">
    <h3>{title}</h3>
    <dl className="qx-first-lines" aria-label={t("The first run")}>
      {lines.map((line, idx) => <div key={`${line.label}-${idx}`} className="qx-first-line" data-missing={line.missing ? "" : undefined}>
        <dt>{line.label}</dt>
        <dd>{line.onClick ? <TxButton variant="row" size="sm" onClick={line.onClick}><span>{line.value}</span><TxIcon name="chevron-down" /></TxButton> : <span>{line.value}</span>}</dd>
      </div>)}
    </dl>
    {children && <div className="qx-first-more">{children}</div>}
  </div>;
}

/** The same lines on Results, where nothing they open is: each goes back to Work first, then opens its place there once Work is drawn. */
export const viaWork = (lines: FirstLine[], toWork: () => void): FirstLine[] =>
  lines.map(line => line.onClick ? {...line, onClick: () => {toWork(); setTimeout(line.onClick!, 0);}} : line);

export function NoResultsYet({lines, toWork}: {lines: FirstLine[]; toWork(): void}) {
  const missing = viaWork(lines.filter(line => line.missing && line.onClick), toWork)[0];
  return <div className="qx-first">
    <h3>{t("No report yet")}</h3>
    <p className="qx-first-note">{t("Open an earlier run from Runs or start a new experiment on Work.")}</p>
    <TxButton size="sm" onClick={missing?.onClick ?? toWork}>{missing?.value ?? t("Back to Work")}</TxButton>
  </div>;
}
