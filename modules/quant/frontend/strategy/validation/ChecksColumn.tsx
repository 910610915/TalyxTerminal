/* The checks of a run: each with its value and what it needs, the ones that did not pass marked, and the ones not run with a button that runs them. */
import { t } from "../../i18n";
import {TxButton, TxIcon} from "@talyx/sdk";
import type {CheckGo, CheckRow} from "./types";

export interface CheckActions {
  validate(): void; walk(): void; sweep(): void; costs(): void; open(runId: string): void; resweep(runId: string): void; section(id: string): void;
}
/** The button label of a check that can be run, or of the one that opens what it came from. */
export function buttonFor(row: {state: string; go: CheckGo | string | null}): {label: string; run: keyof CheckActions} | null {
  const go = row.go;
  if (!go || typeof go === "string") return null;
  if (row.state === "notrun") {
    switch (go.kind) {
      case "validate": return {label: t("Validate"), run: "validate"};
      case "walk": return {label: t("Walk-forward"), run: "walk"};
      case "sweep": return {label: t("Sweep"), run: "sweep"};
      case "costs": return {label: t("Rerun at 2× costs"), run: "costs"};
      default: return null;
    }
  }
  return null;
}
function act(go: CheckGo, actions: CheckActions) {
  switch (go.kind) {
    case "validate": return actions.validate();
    case "walk": return actions.walk();
    case "sweep": return actions.sweep();
    case "costs": return actions.costs();
    case "open": return go.resweep ? actions.resweep(go.runId) : actions.open(go.runId);
    case "section": return actions.section(go.id);
  }
}
const CHECK_NAMES: Record<string, () => string> = {
  "Held-out Sharpe": () => t("Held-out Sharpe"),
  "Walk-forward": () => t("Walk-forward"),
  "Neighbours": () => t("Neighbours"),
  "Edge of the grid": () => t("Edge of the grid"),
  "Costs doubled": () => t("Costs doubled"),
  "Shuffled trades": () => t("Shuffled trades"),
  "Best five": () => t("Best five"),
  "Deflated Sharpe": () => t("Deflated Sharpe"),
};
const CHECK_NEEDS: Record<string, () => string> = {
  "≥ 50% of in-sample": () => t("≥ 50% of in-sample"),
  "≥ 80% of this": () => t("≥ 80% of this"),
  "inside the ranges": () => t("inside the ranges"),
  "≥ 50% of Sharpe": () => t("≥ 50% of Sharpe"),
  "≤ 2× actual": () => t("≤ 2× actual"),
  "≤ 50% of net": () => t("≤ 50% of net"),
};
const CHECK_VALUES: Record<string, () => string> = {
  "Not run": () => t("Not run"),
  "inside": () => t("inside"),
  "no net profit": () => t("no net profit"),
  "fewer than 5 trades": () => t("fewer than 5 trades"),
  "no neighbour ran": () => t("no neighbour ran"),
  "no efficiency": () => t("no efficiency"),
  "no held-out Sharpe": () => t("no held-out Sharpe"),
  "cell Sharpe ≤ 0": () => t("cell Sharpe ≤ 0"),
  "Sharpe as set ≤ 0": () => t("Sharpe as set ≤ 0"),
};
export const checkNameText = (name: string) => CHECK_NAMES[name]?.() ?? name;
export const checkNeedText = (need: string | undefined) => (need ? CHECK_NEEDS[need]?.() ?? need : need);
export const checkValueText = (value: string) => CHECK_VALUES[value]?.() ?? value;
export function checkDetailText(detail: string | null | undefined): string | null | undefined {
  if (!detail) return detail;
  if (detail === "edge") return t("edge");
  const tries = /^(\d+)\s+tr(y|ies)$/.exec(detail);
  if (tries) {
    const count = Number(tries[1]);
    return count === 1 ? t("{count} try", { count }) : t("{count} tries", { count });
  }
  const ran = /^(\d+)\s+of\s+(\d+)\s+ran$/.exec(detail);
  if (ran) return t("{ran} of {total} ran", { ran: Number(ran[1]), total: Number(ran[2]) });
  return detail;
}

/** The "Edge of the grid" row is judged only when a sweep was read, so it is there with the others; its words are the fact. */
export function ChecksColumn({rows, actions}: {rows: CheckRow[]; actions: CheckActions}) {
  return <div className="sv-checks"><ul>{rows.map(row => {
    const button = buttonFor(row);
    const detail = checkDetailText(row.detail);
    return <li key={row.id} data-state={row.state}>
      <span className="sv-dot" data-state={row.state} aria-hidden="true" />
      <span className="sv-cname" title={row.title}>{checkNameText(row.name)}</span>
      <span className="sv-cval">{checkValueText(row.value)}{detail ? <span className="dim"> · {detail}</span> : null}</span>
      {row.need && row.state !== "notrun" && <span className="sv-cneed dim">{checkNeedText(row.need)}</span>}
      {button ? <TxButton size="sm" variant="quiet" onClick={() => act(row.go!, actions)}><TxIcon name="play" />{button.label}</TxButton>
        : row.go && row.state !== "notrun" ? <TxButton size="sm" variant="quiet" onClick={() => act(row.go!, actions)}>{row.go.kind === "open" && row.go.resweep ? t("Sweep around these") : t.c("action", "Open")}</TxButton> : null}
    </li>;
  })}</ul></div>;
}
