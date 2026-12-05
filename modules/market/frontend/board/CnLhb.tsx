/* Markets · A-shares · Dragon-Tiger: live LHB records and on-demand top-5 buyer/seller seats. */
import { useCallback, useContext, useEffect, useRef, useState } from "react";
import { ModuleContextProvider, TxButton, TxEmpty, TxIconButton, TxTable, TxTd, TxTh } from "@talyx/sdk";
import { t } from "../i18n";
import { errorText, panelCall } from "../panel/data";
import { InstCell } from "./cells";
import { Detail, openInstrumentInChart } from "./Detail";
import { compactCny, dir, num, pct } from "./format";
import type { Keys } from "./nav";
import { nextSort, ordered, QuoteTable, type Column, type Sort } from "./QuoteTable";
import type { BoardInstrument } from "./types";

interface Seat { seat: string; buy: number; sell: number }
interface LhbRow {
  id: string;
  instrumentId?: string | null;
  code: string;
  name: string;
  date: string;
  reason: string;
  close: number | null;
  pct: number | null;
  buy: number;
  sell: number;
  net: number;
  deal: number;
  buys: Seat[];
  sells: Seat[];
}

interface LhbPayload {
  rows: LhbRow[];
  seats?: { buys: Seat[]; sells: Seat[] } | null;
  errors?: Record<string, string>;
}

const amount = (v: number) => (v === 0 ? "0" : (v > 0 ? "+" : "−") + compactCny(Math.abs(v)));

function Seats({ title, seats, loading = false }: { title: string; seats: Seat[]; loading?: boolean }) {
  return <>
    <div className="mkb-lhb-h"><h4>{title}</h4></div>
    <TxTable className="mkb-qt mkb-lhb-seats">
      <colgroup><col /><col style={{ width: 104 }} /><col style={{ width: 104 }} /><col style={{ width: 108 }} /></colgroup>
      <thead><tr><TxTh>{t("Seat")}</TxTh><TxTh numeric>{t("Buy")}</TxTh><TxTh numeric>{t("Sell")}</TxTh><TxTh numeric>{t.c("seat", "Net")}</TxTh></tr></thead>
      <tbody>{seats.length === 0 ? (
        <tr><TxTd colSpan={4} className="mkb-asof">{loading ? t("Loading…") : t("None stored")}</TxTd></tr>
      ) : seats.map((x, i) => <tr key={i}><TxTd title={x.seat}>{x.seat}</TxTd><TxTd numeric className="q">{compactCny(x.buy)}</TxTd><TxTd numeric className="q">{compactCny(x.sell)}</TxTd>
        <TxTd numeric className={dir(x.buy - x.sell)}>{amount(x.buy - x.sell)}</TxTd></tr>)}</tbody>
    </TxTable>
  </>;
}

export function CnLhb({ keys }: { keys: Keys }) {
  const ctx = useContext(ModuleContextProvider);
  const [rows, setRows] = useState<LhbRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [seatsByKey, setSeatsByKey] = useState<Record<string, { buys: Seat[]; sells: Seat[] }>>({});
  const [seatRefreshNonce, setSeatRefreshNonce] = useState(0);
  const [seatsLoading, setSeatsLoading] = useState(false);
  const [errMsg, setErrMsg] = useState<string | null>(null);
  const [sort, setSort] = useState<Sort | null>({ key: "net", dir: -1 });
  const [chosen, setChosen] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const reqId = useRef(0);
  const seatReqId = useRef(0);
  const forceSeatsRef = useRef(false);

  const load = useCallback((force = false) => {
    if (!ctx) return;
    const seq = ++reqId.current;
    if (force) {
      setLoading(true);
      // Clear cached seats on manual refresh so top buyer/seller seats are re-fetched from backend.
      setSeatsByKey({});
      forceSeatsRef.current = true;
      setSeatRefreshNonce(v => v + 1);
    }
    void panelCall<LhbPayload>(ctx, "board_lhb", force ? { force: true } : {}).then(res => {
      if (reqId.current !== seq) return;
      const list = res.rows ?? [];
      setRows(list);
      setLoading(false);
      setErrMsg(Object.values(res.errors ?? {})[0] || null);
      setChosen(prev => (prev && list.some(x => x.id === prev)) ? prev : (list[0]?.id ?? null));
    }).catch(err => {
      if (reqId.current === seq) {
        setLoading(false);
        setErrMsg(errorText(err));
      }
    });
  }, [ctx]);

  useEffect(() => { load(false); }, [load]);

  const toInst = (x: LhbRow): BoardInstrument => ({
    instrumentId: x.instrumentId,
    symbol: x.code,
    code: x.code,
    name: x.name,
    market: "CN",
    ccy: "CNY",
    dp: 2,
    last: x.close,
    pct: x.pct,
  });

  const columns: Column<LhbRow>[] = [
    { key: "name", label: t("Name"), w: 0, cell: x => <InstCell r={toInst(x)} /> },
    { key: "reason", label: t("Reason for listing"), w: 268, cell: x => x.reason, cls: "txt", thCls: "txt" },
    { key: "close", label: t.c("quote", "Close"), w: 84, numeric: true, cell: x => x.close == null ? "—" : num(x.close, 2), cls: "last", sort: x => x.close },
    { key: "pct", label: t("Chg %"), w: 88, numeric: true, cell: x => pct(x.pct), cls: x => dir(x.pct), sort: x => x.pct },
    { key: "net", label: t("Net buy"), w: 100, numeric: true, cell: x => amount(x.net), cls: x => dir(x.net), sort: x => x.net },
  ];

  const r = rows.find(x => x.id === chosen) ?? rows[0] ?? null;
  const seatKey = r ? `${r.code}|${r.date}` : "";

  useEffect(() => {
    if (!ctx || !r || !r.code || !r.date) { setSeatsLoading(false); return; }
    const forceSeats = forceSeatsRef.current;
    if (!forceSeats && ((r.buys?.length || r.sells?.length) || seatsByKey[seatKey])) { setSeatsLoading(false); return; }
    forceSeatsRef.current = false;
    const seq = ++seatReqId.current;
    setSeatsLoading(true);
    void panelCall<LhbPayload>(ctx, "board_lhb", { code: r.code, date: r.date, ...(forceSeats ? { force: true } : {}) }).then(res => {
      if (seatReqId.current !== seq) return;
      setSeatsLoading(false);
      if (res.seats) {
        setSeatsByKey(prev => ({ ...prev, [seatKey]: res.seats! }));
      }
    }).catch(() => {
      if (seatReqId.current === seq) setSeatsLoading(false);
    });
  }, [ctx, r?.code, r?.date, seatKey, seatRefreshNonce]);

  const activeBuys = (r?.buys?.length ? r.buys : seatsByKey[seatKey]?.buys) ?? [];
  const activeSells = (r?.sells?.length ? r.sells : seatsByKey[seatKey]?.sells) ?? [];

  keys.current = event => {
    if (event.key === "Escape" && open) { setOpen(false); return true; }
    if (event.key === "Enter" && r) { openInstrumentInChart(ctx, toInst(r)); return true; }
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return false;
    const order = ordered(rows, columns, sort);
    if (!order.length) return false;
    const at = order.findIndex(x => x.id === chosen);
    const next = order[Math.max(0, Math.min(order.length - 1, at + (event.key === "ArrowDown" ? 1 : -1)))];
    if (next) { setChosen(next.id); setOpen(false); }
    return true;
  };

  return <div className="mkb-pg mkb-sx">
    <div className="mkb-pg-main mkb-lhb-left">
      <div className="mkb-pg-bar">
        <span className="mkb-num">{r?.date || "—"}</span>
        <span className="note"><span className="mkb-num">{new Set(rows.map(x => x.code)).size}</span> {t("stocks")}</span>
        <div className="mkb-end">
          <TxIconButton size="sm" icon="refresh" label={t("Refresh")} onClick={() => load(true)} />
        </div>
      </div>
      {errMsg && <div className="mkb-err-bar">
        <span title={errMsg}>{errMsg}</span>
        <TxButton size="sm" variant="quiet" onClick={() => load(true)}><span>{t("Retry")}</span></TxButton>
      </div>}
      <div className="mkb-scroll">
        {rows.length === 0 ? (
          loading
            ? <TxEmpty title={t("Loading…")} />
            : <TxEmpty title={t("No Dragon-Tiger records stored yet")} action={!errMsg ? <TxButton size="sm" variant="quiet" onClick={() => load(true)}><span>{t("Retry")}</span></TxButton> : undefined} />
        ) : (
          <QuoteTable columns={columns} rows={rows} rowKey={x => x.id} width={null}
            selected={chosen} onPick={x => { setChosen(x.id); setOpen(false); }}
            sort={sort} onSort={k => setSort(nextSort(sort, k))} />
        )}
      </div>
      {open && r && <Detail place="drawer-left" r={toInst(r)} w={732} onClose={() => setOpen(false)} />}
    </div>
    <div className="mkb-pg-main mkb-sx-right">
      {r ? <>
        <div className="mkb-pg-bar">
          <h3>{r.name}</h3><span className="mkb-num note">{r.code}</span>
          <span className={`mkb-num ${dir(r.pct)}`}>{pct(r.pct)}</span>
          <div className="mkb-end"><TxButton size="sm" variant="quiet" onClick={() => setOpen(true)}><span>{t("Detail")}</span></TxButton></div>
        </div>
        <div className="mkb-lhb-why">
          {r.reason}
          <span>{t("Net buy")} <b className={`mkb-num ${dir(r.net)}`}>{amount(r.net)}</b></span>
        </div>
        <div className="mkb-lhb-body">
          <Seats title={t("Top buyers")} seats={activeBuys} loading={seatsLoading} />
          <Seats title={t("Top sellers")} seats={activeSells} loading={seatsLoading} />
        </div>
      </> : <div className="mkb-scroll"><TxEmpty title={loading ? t("Loading…") : t("Select a stock")} /></div>}
    </div>
  </div>;
}
