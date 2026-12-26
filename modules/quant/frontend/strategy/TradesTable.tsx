/* Trades table for a strategy run, paginated via read_run_table(table="trades").
   Clicking a trade row highlights it and switches the chart to that symbol & bar window. */
import { t } from "../i18n";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { TxButton, TxIcon, TxSegmented, TxSelect } from "@talyx/sdk";
import { mdy, nf, pc, toneClass } from "../shared/format";
import type { ReportProjection, StrategyApi, Trade } from "./api";
import type { PositionMode } from "./capabilities";
import { useVirtual } from "./useVirtual";

export const TRADE_ROW = 26;

const EXITS = ["any", "stop", "trail", "target", "channel", "signal", "liquidation", "open at the end"];
const EXIT_LABELS: Record<string, string> = {
  "stop": t.c("exit reason", "Stop"),
  "trail": t.c("exit reason", "Trail"),
  "target": t.c("exit reason", "Target"),
  "channel": t.c("exit reason", "Channel"),
  "signal": t.c("exit reason", "Signal"),
  "liquidation": t.c("exit reason", "Liquidation"),
  "open at the end": t.c("trade status", "Open"),
};
export const exitLabel = (value: string) => {
  if (!value) return "";
  if (EXIT_LABELS[value]) return EXIT_LABELS[value];
  const cleaned = value.replace(/_/g, " ").trim();
  return cleaned ? cleaned[0].toUpperCase() + cleaned.slice(1) : "";
};

export const utcStamp = (ms: number | null, showSeconds = false) => {
  if (ms === null || !Number.isFinite(ms)) return "—";
  const at = new Date(ms);
  const two = (value: number) => String(value).padStart(2, "0");
  const sec = at.getUTCSeconds();
  const base = `${two(at.getUTCMonth() + 1)}-${two(at.getUTCDate())} ${two(at.getUTCHours())}:${two(at.getUTCMinutes())}`;
  return showSeconds || sec !== 0 ? `${base}:${two(sec)}` : base;
};
const signed = (value: number | null, digits = 2) =>
  value === null ? "—" : (value > 0 ? "+" : value < 0 ? "−" : "") + nf(Math.abs(value), digits);

export function TradesTable({
  api,
  runId,
  multi,
  cell,
  positionMode,
  projection,
  picked,
  onPick,
  extra,
  during,
  onClearDuring,
}: {
  api: StrategyApi;
  runId: string;
  currency: string;
  multi?: boolean;
  cell?: number | null;
  positionMode?: PositionMode | null;
  projection?: ReportProjection | null;
  picked: number | null;
  onPick(trade: Trade): void;
  extra?: ReactNode;
  during?: {n?: number; label?: string; from: number; to: number} | null;
  onClearDuring?(): void;
}) {
  const [side, setSide] = useState<"all" | "Long" | "Short" | "losing">("all");
  const [exit, setExit] = useState("any");
  const [rows, setRows] = useState<Trade[]>([]);
  const [total, setTotal] = useState(0);
  const [next, setNext] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);

  const seqRef = useRef(0);
  const load = (offset: number, seq: number) =>
    api.trades(runId, {
      ...(side === "Long" || side === "Short" ? {side} : {}),
      ...(exit !== "any" ? {exit} : {}),
      ...(side === "losing" ? {losing: true} : {}),
      ...(during ? {since: during.from, until: during.to} : {}),
      cell,
      offset,
      limit: 500,
    }).then(page => {
      if (seq !== seqRef.current) return;
      setError(null);
      setRows(current => (offset ? [...current, ...page.rows] : page.rows));
      setTotal(page.total);
      setNext(page.nextOffset);
    }, reason => {
      if (seq !== seqRef.current) return;
      setError(reason instanceof Error ? reason.message : String(reason));
    });

  useEffect(() => {
    const seq = ++seqRef.current;
    loading.current = false;
    void load(0, seq);
  }, [runId, side, exit, during?.from, during?.to, cell]);

  const loading = useRef(false);
  const view = useVirtual(rows.length, TRADE_ROW);
  useEffect(() => {
    if (next === null || loading.current || view.end < rows.length - 40) return;
    loading.current = true;
    const seq = seqRef.current;
    void load(next, seq).finally(() => {if (seq === seqRef.current) loading.current = false;});
  }, [view.end, next, rows.length]);

  const at = picked === null ? -1 : rows.findIndex(row => row.id === picked);
  useEffect(() => {if (at >= 0) view.scrollTo(at);}, [picked, at >= 0]);
  const showPositionId = positionMode === "ticket";
  const showEntryTag = rows.some(row => Boolean(row.entryTag));
  const showFunding = projection ? Boolean(projection.hasFunding) : rows.some(row => row.funding != null && row.funding !== 0);
  const showSwap = projection ? Boolean(projection.hasSwap) : rows.some(row => row.swap != null && row.swap !== 0);

  return <div className="qx-trades qx-blk">
    <div className="qx-bh">
      <h3>{t("Trades")}</h3>
      <span className="qx-cnt">{total}</span>
      <TxSegmented
        label={t("Side")}
        size="sm"
        value={side}
        options={[
          {value: "all", label: t("All")},
          {value: "Long", label: t.c("position side", "Long")},
          {value: "Short", label: t.c("position side", "Short")},
          {value: "losing", label: t("Losing")},
        ]}
        onChange={value => setSide(value as typeof side)}
      />
      <TxSelect className="qx-exit-select" aria-label={t.c("trade", "Exit")} value={exit} onChange={event => setExit(event.target.value)}>
        {EXITS.map(item => (
          <option key={item} value={item}>
            {item === "any" ? t("Any exit") : t("Exit: {reason}", { reason: exitLabel(item).toLowerCase() })}
          </option>
        ))}
      </TxSelect>
      {during && (
        <TxButton
          size="sm"
          variant="quiet"
          onClick={onClearDuring}
          aria-label={t("Clear {label}", { label: during.label ?? t("drawdown {n}", { n: String(during.n) }) })}
        >
          {during.label ?? t("Drawdown {n}", { n: during.n ?? "" })} <TxIcon name="close" />
        </TxButton>
      )}
      <span className="tx-spacer" />
      {extra}
    </div>
    {error && <p className="fx-empty" role="alert">{error}</p>}
    <div className="fx-rtable qx-scroll" ref={view.ref}>
      <table className="fx-g" aria-label={t("Trades")}>
        <thead>
          <tr>
            <th className="l">#</th>
            {showPositionId && <th className="l">{t("Position ID")}</th>}
            {multi && <th className="l">{t("Symbol")}</th>}
            <th className="l">{t("Side")}</th>
            {showEntryTag && <th className="l">{t("Entry tag")}</th>}
            <th className="l">{t("Entry, UTC")}</th>
            <th className="l">{t("Exit, UTC")}</th>
            <th className="l">{t("Exit by")}</th>
            <th>{t("P&L")}</th>
            <th>{t.c("performance", "Return")}</th>
            <th>{t("Bars")}</th>
            <th>{t("MAE")}</th>
            <th>{t("MFE")}</th>
            <th>{t("Fees")}</th>
            {showFunding && <th>{t("Funding")}</th>}
            {showSwap && <th>{t("Swap")}</th>}
          </tr>
        </thead>
        <tbody>
          {view.before > 0 && <tr aria-hidden style={{height: view.before}} />}
          {rows.slice(view.start, view.end).map(row => (
            <tr key={row.id} style={{height: TRADE_ROW}} data-selected={picked === row.id ? "" : undefined} onClick={() => onPick(row)}>
              <td className="l fx-t2">{row.id}</td>
              {showPositionId && <td className="l fx-t2 tx-num">{row.positionId ?? "—"}</td>}
              {multi && <td className="l">{row.instrument}</td>}
              <td className="l fx-t2">{row.side === "Long" ? t.c("position side", "Long") : t.c("position side", "Short")}</td>
              {showEntryTag && <td className="l fx-t2">{row.entryTag ?? "—"}</td>}
              <td className="l" title={mdy(row.entry)}>{utcStamp(row.entry)}</td>
              <td className="l">{row.exit === null || row.exitBy === "open at the end" ? "—" : utcStamp(row.exit)}</td>
              <td className="l fx-t2">{exitLabel(row.exitBy)}</td>
              <td className={toneClass(row.pnl)}>{signed(row.pnl)}</td>
              <td className={toneClass(row.ret)}>{row.ret === null ? "—" : pc(row.ret, 2)}</td>
              <td>{row.bars ?? ""}</td>
              <td>{row.mae === null ? "—" : pc(row.mae, 2)}</td>
              <td>{row.mfe === null ? "—" : pc(row.mfe, 2)}</td>
              <td>{row.fees ? "−" + nf(Math.abs(row.fees), 2) : nf(0, 2)}</td>
              {showFunding && <td className={toneClass(row.funding === null ? null : -row.funding)}>{signed(row.funding === null ? null : -row.funding)}</td>}
              {showSwap && <td className={toneClass(row.swap == null ? null : -row.swap)}>{signed(row.swap == null ? null : -row.swap)}</td>}
            </tr>
          ))}
          {view.after > 0 && <tr aria-hidden style={{height: view.after}} />}
        </tbody>
      </table>
    </div>
  </div>;
}
