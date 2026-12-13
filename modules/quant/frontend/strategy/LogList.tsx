/* Simulated-time event log for a strategy run, paginated via read_run_table(table="log"). */
import { t } from "../i18n";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { TxButton, TxIcon, TxMenu } from "@talyx/sdk";
import { utcStamp } from "./TradesTable";
import type { LogLine, StrategyApi } from "./api";
import { useVirtual } from "./useVirtual";

export const LOG_ROW = 22;

const KIND_LABELS: Record<string, string> = {
  "Signal": t.c("log event", "Signal"),
  "Order": t.c("log event", "Order"),
  "Stop": t.c("log event", "Stop"),
  "Funding": t("Funding"),
  "Trade": t.c("log event", "Trade"),
  "Skip": t("Skip"),
  "Error": t("Error"),
  "Info": t("Info"),
  "Partial": t("Partial"),
  "Unfilled": t("Unfilled"),
  "Not filled": t("Not filled"),
  "Liquidation stop": t("Liquidation stop"),
};
export const KINDS = Object.keys(KIND_LABELS);

const short = (instrument: string | null) => instrument ? instrument.split(/[/:.-]/)[0] : "";

export function LogList({
  api,
  runId,
  cell,
  trade,
  kinds,
  onKinds,
  onTrade,
  extra,
}: {
  api: StrategyApi;
  runId: string;
  cell?: number | null;
  trade: number | null;
  kinds: string[];
  onKinds(kinds: string[]): void;
  onTrade(id: number): void;
  extra?: ReactNode;
}) {
  const [rows, setRows] = useState<LogLine[]>([]);
  const [next, setNext] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const loading = useRef(false);
  const seqRef = useRef(0);

  const load = async (offset: number, seq: number) => {
    try {
      const page = kinds.length === 1
        ? await api.log(runId, {kind: kinds[0], offset, limit: 1000, cell})
        : await api.log(runId, {offset, limit: 1000, cell});
      if (seq !== seqRef.current) return;
      setError(null);
      const rowsIn = kinds.length > 1 ? page.rows.filter(row => kinds.includes(row.kind)) : page.rows;
      setRows(current => (offset ? [...current, ...rowsIn] : rowsIn));
      setNext(page.nextOffset);
    } catch (reason) {
      if (seq !== seqRef.current) return;
      setError(reason instanceof Error ? reason.message : String(reason));
    }
  };

  useEffect(() => {
    const seq = ++seqRef.current;
    loading.current = false;
    void load(0, seq);
  }, [runId, kinds.join("|"), cell]);

  const view = useVirtual(rows.length, LOG_ROW, 400);
  const first = trade === null ? -1 : rows.findIndex(row => row.trade === trade);
  useEffect(() => {if (first >= 0) view.scrollTo(first);}, [trade, first >= 0]);

  useEffect(() => {
    if (next === null || loading.current || view.end < rows.length - 200) return;
    loading.current = true;
    const seq = seqRef.current;
    void load(next, seq).finally(() => {if (seq === seqRef.current) loading.current = false;});
  }, [view.end, next, rows.length]);

  return <div className="qx-log">
    <div className="qx-bh" role="group" aria-label={t("Kinds")}>
      <h3>{t("Log, UTC")}</h3>
      <TxMenu
        label={t("Kinds")}
        items={KINDS.map(kind => ({
          id: kind,
          label: KIND_LABELS[kind],
          checked: kinds.includes(kind),
          onSelect: () => onKinds(kinds.includes(kind) ? kinds.filter(item => item !== kind) : [...kinds, kind]),
        }))}
        trigger={
          <TxButton variant="quiet" size="sm">
            {kinds.length === 0 ? t("All kinds") : kinds.length === 1 ? KIND_LABELS[kinds[0]] ?? kinds[0] : t("{kindsCount} kinds", { kindsCount: kinds.length })}
            <TxIcon name="chevron" />
          </TxButton>
        }
      />
      <span className="tx-spacer" />
      {extra}
    </div>
    {error && <p className="fx-empty" role="alert">{error}</p>}
    <div className="qx-loglines qx-scroll" role="log" ref={view.ref}>
      {view.before > 0 && <div aria-hidden style={{height: view.before}} />}
      {rows.slice(view.start, view.end).map((row, at) => {
        const index = view.start + at;
        return (
          <div
            key={index}
            className="qx-logline"
            style={{height: LOG_ROW}}
            data-kind={row.kind}
            data-hit={trade !== null && row.trade === trade ? "" : undefined}
            onClick={() => row.trade !== undefined && onTrade(row.trade)}
          >
            <span className="fx-t3">{utcStamp(row.t)}</span>
            <span className="fx-t3">{short(row.instrument)}</span>
            <span className="qx-logkind">{KIND_LABELS[row.kind] ?? row.kind}</span>
            <span title={row.text}>{row.text}</span>
          </div>
        );
      })}
      {view.after > 0 && <div aria-hidden style={{height: view.after}} />}
    </div>
  </div>;
}
