import { intlLocale } from "@talyx/sdk";
/* The check before training and the time axis it draws: warm-up, period, held-out period and each window's training, validation and test with the
   gaps between them; windows that are thin or peek are marked. Narrow shows only what did not pass; wide and full show every check. */
import { t } from "../i18n";
import type { ReactNode } from "react";
import { TxChecks, TxIcon } from "@talyx/sdk";
import type { Axis, Check, CheckAnswer } from "./api";
import type { Width } from "./Prep";
import { dataCount } from "./Experiments";
import type { ModelCheckData } from "../../public/ts/types";

const my = (stamp: number) => new Date(stamp).toLocaleString(intlLocale(), {month: "short", year: "numeric", timeZone: "UTC"});

export function Timeline({axis, width = "narrow"}: {axis: Axis; width?: Width}) {
  const span = Math.max(axis.end - axis.start, 1);
  const at = (stamp: number) => `${Math.max(0, Math.min(100, ((stamp - axis.start) / span) * 100))}%`;
  const wide = (from: number, to: number) => `${Math.max(0.3, Math.min(100, ((Math.min(to, axis.end) - from) / span) * 100))}%`;
  const seg = (kind: string, from: number, to: number, title: string) => <i key={`${kind}-${from}`} data-kind={kind} title={title} style={{left: at(from), width: wide(from, to)}} />;
  const track = (children: ReactNode) => <div className="mx-tl2track">{axis.heldOut && <i className="mx-tl2ho" data-kind="" style={{left: at(axis.heldOut.from), width: wide(axis.heldOut.from, axis.heldOut.to), background: "rgba(255,255,255,.035)", top: -2, bottom: -2}} />}{children}</div>;
  const years: number[] = [];
  for (let year = new Date(axis.start).getUTCFullYear(); year <= new Date(axis.end).getUTCFullYear(); year += 1) if (Date.UTC(year, 0, 1) >= axis.start) years.push(year);
  const flagged = axis.windows.filter(item => item.flag).map(item => item.k - 1), last = axis.windows.length - 1;
  const pick = width === "narrow" ? [...new Set([0, last])] : [...new Set([0, 1, ...flagged, last])].filter(index => index >= 0 && index <= last).sort((x, y) => x - y);
  const rows: ReactNode[] = [];
  let previous = -1;
  pick.forEach(index => {
    const item = axis.windows[index];
    if (index - previous > 1) rows.push(<div key={`gap${index}`} className="mx-tl2row mx-tl2more"><span>⋯</span><span>{t("{index} more, {every}", { index: index - previous - 1, every: axis.every })}</span></div>);
    rows.push(<div key={item.k} className="mx-tl2row" data-flag={item.flag ? "" : undefined}><span title={item.flag}>{width === "narrow" ? `W${item.k}` : t("Window {k}", { k: item.k })}</span>
      {track(<>{seg(item.flag ? "bad" : "train", item.train.from, item.train.to, t("Window {window}: training {start} – {end}{flag}", { window: item.k, start: my(item.train.from), end: my(item.train.to), flag: item.flag ? ` · ${item.flag}` : "" }))}
        {seg("valid", item.valid.from, item.valid.to, t("Window {window}: validation", { window: item.k }))}{seg("test", item.test.from, item.test.to, t("Window {window}: test {start} – {end}", { window: item.k, start: my(item.test.from), end: my(item.test.to) }))}</>)}</div>);
    previous = index;
  });
  return <div className="mx-tl2" data-width={width} role="img" aria-label={t("Time axis of the windows")}>
    <div className="mx-tl2row mx-tl2axis"><span />{track(years.map(year => <b key={year} style={{left: at(Date.UTC(year, 0, 1))}}>{width === "full" ? year : width === "narrow" && year % 2 ? "" : `'${String(year).slice(2)}`}</b>))}</div>
    <div className="mx-tl2row"><span>{t("Data")}</span>{track(<>{seg("warm", axis.warmUp.from, axis.warmUp.to, t("Warm-up"))}{seg("period", axis.period.from, axis.period.to, `${my(axis.period.from)} – ${my(axis.period.to)}`)}
      {axis.heldOut && seg("held", axis.heldOut.from, axis.heldOut.to, t("Held out from {date}", { date: my(axis.heldOut.from) }))}</>)}</div>
    {axis.inputs.map(item => <div key={item.name} className="mx-tl2row" title={item.note}><span>{item.name}</span>{track(<>
      {item.missingTo && seg("missing", axis.period.from, item.missingTo, `${item.name}: ${item.note}`)}{seg(item.peek ? "peek" : "input", item.missingTo ?? axis.period.from, axis.period.to, item.note)}</>)}</div>)}
    {rows}
    <div className="mx-tllegend"><span>{my(axis.start)}</span><span>{(axis.count === 1 ? t("{count} window · {every} · gap {gap} bars", { count: axis.count, every: axis.every, gap: axis.gap }) : t("{count} windows · {every} · gap {gap} bars", { count: axis.count, every: axis.every, gap: axis.gap }))}</span><span>{my(axis.end)}</span></div>
  </div>;
}

/** What a check in progress is doing: fetching its data (how far, and which source it waits for), or checking. */
function checkingText(fetching: ModelCheckData | null) {
  return fetching ? t("Preparing the data") + dataCount(fetching) : t("checking…");
}

const CHECK_NAMES: Record<string, string> = {
  "Windows": t("Windows"),
  "Training rows": t("Training rows"),
  "Algorithm": t("Algorithm"),
  "Environment": t("Environment"),
  "Inputs": t("Inputs"),
  "Label": t("Label"),
  "Memory": t("Memory"),
  "Gap": t("Gap"),
  "Held out": t("Held out"),
  "Future data": t("Future data"),
  "Data": t("Data"),
  "Start from": t("Start from"),
  "Concepts": t("Concepts"),
  "Auxiliary labels": t("Auxiliary labels"),
};
const CHECK_TEXT: Record<string, string> = {
  "none": t("none"),
  "at least one": t("at least one"),
  "not chosen": t("not chosen"),
  "chosen": t("chosen"),
  "installed": t("installed"),
  "Deep learning environment not installed": t("Deep learning environment not installed"),
};

export function CheckBand({check, checking, fetching = null, width, onGo}: {check: CheckAnswer | null; checking: boolean; fetching?: ModelCheckData | null; width: Width; onGo(group: string): void}) {
  if (check === null) return <div className="mx-checks" data-state="wait"><div className="mx-ckhead"><b>{t("Checks")}</b><span className="mx-t3">{checking ? checkingText(fetching) : t("waiting for a universe, inputs and an algorithm")}</span></div></div>;
  if (!check.ok && check.failure) return <div className="mx-checks"><div className="mx-ckhead"><b>{t("Checks")}</b></div><div className="mx-ck" data-state="block"><TxIcon name="alert" /><span>{check.failure.title}</span><span className="mx-t3">{check.failure.message}</span></div></div>;
  const open = (item: Check) => item.state !== "ok";
  const shown = width === "narrow" ? check.checks.filter(open) : check.checks;
  const hidden = check.checks.length - shown.length;
  const need = check.checks.filter(item => item.state === "block" || item.state === "fix").length, review = check.checks.filter(item => item.state === "watch").length;
  return <div className="mx-checks" data-width={width} data-state={need ? "fix" : review ? "watch" : "ok"}>
    <div className="mx-ckhead"><b>{width === "narrow" ? t("Checks") : t("Check before training")}</b>{checking && <span className="mx-t3">{checkingText(fetching)}</span>}{need > 0 && <span className="mx-ckfix">{t("{need} to fix", { need })}</span>}{review > 0 && <span className="mx-ckwatch">{t("{review} to review", { review })}</span>}
      {!need && !review && <span className="mx-t3">{t("all pass")}</span>}{check.seconds ? <span className="tx-spacer" /> : null}{check.seconds ? <span className="mx-t3">{check.seconds.toFixed(1)} s</span> : null}
      {width !== "narrow" && <span className="mx-legend">{[["train", t("Train")], ["valid", t("Validation")], ["test", t("Test")], ["warm", t("Warm-up")], ["held", t("Held out")]].map(([kind, text]) => <span key={kind}><i data-kind={kind} />{text}</span>)}</span>}</div>
    <div className="mx-bandbody" data-width={width}>
    {check.axis && <Timeline axis={check.axis} width={width} />}
    <TxChecks title="" groups={[{items: shown.map(item => ({name: CHECK_NAMES[item.name] ?? item.name, value: CHECK_TEXT[item.value] ?? item.value, need: item.state === "block" ? t("Blocks sending") : width !== "narrow" ? (CHECK_TEXT[item.need] ?? item.need) : undefined, state: item.state === "block" ? "fix" as const : item.state, title: item.detail, onClick: () => onGo(item.group)}))}]} />
    </div>
    {hidden > 0 && <div className="mx-t3 mx-more">{t("{hidden} more pass", { hidden })}</div>}
  </div>;
}
