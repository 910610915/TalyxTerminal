/* Failure view for a strategy run that stopped with an error. */
import { UnexpectedRun } from "../shared/UnexpectedRun";
import { t } from "../i18n";
import { useState } from "react";
import { TxButton, TxFailure, TxIcon } from "@talyx/sdk";
import { TxRegionHead } from "../ui";
import { mdy } from "../shared/format";
import type { Failure, StrategyRun } from "./api";

export function FailureLocals({run, onNotebook}: {run: StrategyRun; onNotebook?(): void}) {
  const failure = run.failure as Failure;
  const inEngine = failure.inEngine || failure.line === null;
  return <div className="qx-locals">
    {inEngine
      ? <p className="fx-empty">{t("No frame of your code on the stack")}</p>
      : failure.locals.length === 0
        ? <p className="fx-empty">{t("No local variables in this frame")}</p>
        : <>
            <TxRegionHead title={t("At the failure")} sub={failure.function ? t("{function}, local values", { function: failure.function }) : t("local values")} />
            <table className="fx-g">
              <tbody>
                {failure.locals.map(([name, value]) => <tr key={name}><td className="l">{name}</td><td className="fx-vcell" title={value}>{value}</td></tr>)}
              </tbody>
            </table>
          </>}
    {onNotebook && <TxButton variant="quiet" size="sm" className="qx-locals-nb" onClick={onNotebook}><TxIcon name="book" />{t("Open in a notebook")}</TxButton>}
  </div>;
}

const BEFORE: Record<string, string> = {
  check: t("Stopped at pre-run validation"),
  code: t("Stopped while reading the code"),
  data: t("Stopped while fetching prices"),
  environment: t("Stopped while preparing Python"),
};

export function FailedBlock({run, onLine, onRetry}: {run: StrategyRun; onRetry?(): void; onLine(file: string | null, line: number): void}) {
  const [output, setOutput] = useState(false);
  const failure = run.failure as Failure;
  if (failure.internalDetails) return <UnexpectedRun details={failure.internalDetails} onRetry={onRetry} />;
  const inEngine = failure.inEngine || failure.line === null;
  const message = failure.error.split("\n")[0];
  const title = inEngine
    ? (BEFORE[failure.stage] ?? t("Stopped inside the engine"))
    : t("#{run} stopped at line {line}", { run: run.number, line: String(failure.line) });
  const more = failure.cause && failure.cause.trim() !== failure.error.trim();
  const when = failure.simulatedAt !== null
    ? t("Stopped at {date} {time} UTC, simulated", { date: mdy(failure.simulatedAt), time: new Date(failure.simulatedAt).toISOString().slice(11, 16) })
    : "";
  const context = [
    when,
    failure.instrument ?? "",
    failure.tradesBefore !== null ? t("{count} trades before", { count: failure.tradesBefore }) : "",
    failure.equityBefore !== null ? t("equity {value}", { value: Math.round(failure.equityBefore).toLocaleString("en-US") }) : "",
  ].filter(Boolean).join(" · ");

  return <div className="qx-failed">
    <TxFailure
      title={title}
      message={message}
      code
      location={inEngine ? undefined : {label: t("Go to line {line}", { line: failure.line ?? "" }), onOpen: () => onLine(failure.file, failure.line as number)}}
      context={context}
      actions={<>{onRetry && <TxButton size="sm" onClick={onRetry}>{t("Run current draft")}</TxButton>}
        {more && <TxButton variant="quiet" size="sm" onClick={() => setOutput(value => !value)}>{output ? t("Hide the error output") : t("Show the error output")}</TxButton>}</>}
      trace={inEngine ? undefined : [
        {text: failure.function ? t("File \"{file}\", line {line}, in {function}", { file: failure.file ?? "strategy.py", line: failure.line ?? "", function: failure.function }) : t("File \"{file}\", line {line}", { file: failure.file ?? "strategy.py", line: failure.line ?? "" }), mine: true},
        ...(failure.sourceLine ? [{text: `    ${failure.sourceLine}`}] : []),
        {text: message},
      ]}
    />
    {output && more && <pre className="qx-errout">{failure.cause}</pre>}
    {failure.withoutPrice && failure.withoutPrice.length > 0 && (
      <div>
        <h4>{t("Names without a price that day")}</h4>
        <p>{failure.withoutPrice.join(", ")}</p>
      </div>
    )}
  </div>;
}
