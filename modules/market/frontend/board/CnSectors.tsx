/* Markets · A-shares · Sectors: Eastmoney industry/concept boards + right-pane live constituent stocks list. */
import { useCallback, useContext, useEffect, useRef, useState } from "react";
import { ModuleContextProvider, TxButton, TxEmpty, TxSegmented } from "@talyx/sdk";
import { t } from "../i18n";
import { errorText, panelCall } from "../panel/data";
import { InstCell } from "./cells";
import { Detail, openInstrumentInChart } from "./Detail";
import { compact, dir, num, pct } from "./format";
import type { Go, Keys } from "./nav";
import { useBoardPoll } from "./polling";
import { nextSort, ordered, QuoteTable, type Column, type Sort } from "./QuoteTable";
import type { BoardInstrument, BoardSectorRow } from "./types";

interface SectorsPayload {
  sectors: BoardSectorRow[];
  constituents?: BoardInstrument[];
  marketOpen?: boolean;
  errors?: Record<string, string>;
}

export function CnSectors({ keys, go }: { keys: Keys; go: Go }) {
  const ctx = useContext(ModuleContextProvider);
  const [kind, setKind] = useState<"concepts" | "industries">("concepts");
  const [rows, setRows] = useState<BoardSectorRow[]>([]);
  const [sectorsLoading, setSectorsLoading] = useState(true);
  const [constituents, setConstituents] = useState<BoardInstrument[]>([]);
  const [constLoading, setConstLoading] = useState(false);
  const [marketOpen, setMarketOpen] = useState(true);
  const [errMsg, setErrMsg] = useState<string | null>(null);
  const [sectorSort, setSectorSort] = useState<Sort | null>({ key: "pct", dir: -1 });
  const [stockSort, setStockSort] = useState<Sort | null>({ key: "pct", dir: -1 });
  const [chosen, setChosen] = useState<string | null>(null);
  const [open, setOpen] = useState<BoardInstrument | null>(null);
  const reqId = useRef(0);
  const constReqId = useRef(0);

  const loadSectors = useCallback((force = false, showLoading = false) => {
    if (!ctx) return;
    const seq = ++reqId.current;
    if (showLoading) setSectorsLoading(true);
    void panelCall<SectorsPayload>(ctx, "board_sectors", { kind, ...(force ? { force: true } : {}) }).then(res => {
      if (reqId.current !== seq) return;
      const list = res.sectors ?? [];
      setRows(list);
      setSectorsLoading(false);
      setMarketOpen(res.marketOpen ?? true);
      setErrMsg(Object.values(res.errors ?? {})[0] || null);
      setChosen(prev => (prev && list.some(s => s.code === prev || s.name === prev)) ? prev : (list[0]?.code ?? null));
    }).catch(err => {
      if (reqId.current === seq) {
        setSectorsLoading(false);
        setErrMsg(errorText(err));
      }
    });
  }, [ctx, kind]);

  useEffect(() => { loadSectors(false, true); }, [loadSectors]);
  useBoardPoll(() => loadSectors(false, false), 12000, Boolean(ctx && marketOpen));

  const sector = rows.find(s => s.code === chosen || s.name === chosen) ?? rows[0] ?? null;

  const loadConstituents = useCallback((code: string, force = false) => {
    if (!ctx || !code) { setConstituents([]); setConstLoading(false); return; }
    const seq = ++constReqId.current;
    setConstLoading(true);
    void panelCall<SectorsPayload>(ctx, "board_sectors", { kind, code, ...(force ? { force: true } : {}) }).then(res => {
      if (constReqId.current !== seq) return;
      setConstituents(res.constituents ?? []);
      setConstLoading(false);
      if (res.errors?.constituents) setErrMsg(res.errors.constituents);
    }).catch(err => {
      if (constReqId.current === seq) {
        setConstLoading(false);
        setErrMsg(errorText(err));
      }
    });
  }, [ctx, kind]);

  useEffect(() => {
    if (sector?.code) loadConstituents(sector.code, false);
    else setConstituents([]);
  }, [sector?.code, loadConstituents]);

  const sectorColumns: Column<BoardSectorRow>[] = [
    { key: "name", label: t("Sector"), w: 168, cell: r => r.name },
    { key: "pct", label: t("Chg %"), w: 84, numeric: true, cell: r => pct(r.pct), cls: r => dir(r.pct), sort: r => r.pct },
    { key: "turnover", label: t("Turnover"), w: 96, numeric: true, cell: r => compact(r.turnover), cls: "q", sort: r => r.turnover ?? 0 },
    { key: "breadth", label: t("Up / all"), w: 100, numeric: true, cell: r => `${r.up ?? "—"} / ${r.total ?? "—"}`, cls: "q", sort: r => r.total && r.up != null ? r.up / r.total : 0 },
    { key: "leader", label: t("Leader"), w: 104, cell: r => r.leader?.name || "—", cls: "txt", thCls: "txt" },
    { key: "leaderPct", label: "", w: 84, numeric: true, cell: r => r.leader?.pct != null ? pct(r.leader.pct) : "", cls: r => dir(r.leader?.pct) },
  ];

  const stockColumns: Column<BoardInstrument>[] = [
    { key: "name", label: t("Name"), w: 168, cell: r => <InstCell r={r} /> },
    { key: "last", label: t("Last"), w: 84, numeric: true, cell: r => r.last == null ? "—" : num(r.last, r.dp ?? 2), cls: "last", sort: r => r.last },
    { key: "pct", label: t("Chg %"), w: 84, numeric: true, cell: r => pct(r.pct), cls: r => dir(r.pct), sort: r => r.pct },
    { key: "turnover", label: t("Turnover"), w: 96, numeric: true, cell: r => compact(r.turnover), cls: "q", sort: r => r.turnover },
    { key: "turnPct", label: t("Turn %"), w: 76, numeric: true, cell: r => r.turnPct == null ? "—" : `${num(r.turnPct, 2)}%`, cls: "q", sort: r => r.turnPct },
  ];

  keys.current = event => {
    if (event.key === "Escape" && open) { setOpen(null); return true; }
    if (event.key === "Enter" && open) { openInstrumentInChart(ctx, open); return true; }
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return false;
    const order = ordered(rows, sectorColumns, sectorSort);
    if (!order.length) return false;
    const at = order.findIndex(s => s.code === chosen || s.name === chosen);
    const next = order[Math.max(0, Math.min(order.length - 1, at + (event.key === "ArrowDown" ? 1 : -1)))];
    if (next) { setChosen(next.code); setOpen(null); }
    return true;
  };

  const totalW = sectorColumns.reduce((a, c) => a + c.w, 0);
  const openLeader = (s: BoardSectorRow) => {
    if (!s.leader) return;
    setOpen({
      name: s.leader.name,
      code: s.leader.code || s.leader.name,
      symbol: s.leader.code || s.leader.name,
      market: "CN",
      ccy: "CNY",
      dp: 2,
      last: null,
      pct: s.leader.pct ?? null,
      industry: s.name,
    });
  };

  return <div className="mkb-pg mkb-sx">
    <div className="mkb-pg-main mkb-sx-left">
      <div className="mkb-pg-bar">
        <TxSegmented value={kind} onChange={next => { setKind(next); setRows([]); setConstituents([]); setOpen(null); }}
          options={[{ value: "concepts", label: t("Concepts") }, { value: "industries", label: t("Industries") }]} />
      </div>
      {errMsg && <div className="mkb-err-bar">
        <span title={errMsg}>{errMsg}</span>
        <TxButton size="sm" variant="quiet" onClick={() => loadSectors(true, !rows.length)}><span>{t("Retry")}</span></TxButton>
      </div>}
      <div className="mkb-scroll">
        {rows.length === 0 ? (
          sectorsLoading
            ? <TxEmpty title={t("Loading…")} />
            : <TxEmpty title={t("No sector data loaded yet")} action={!errMsg ? <TxButton size="sm" variant="quiet" onClick={() => loadSectors(true, true)}><span>{t("Retry")}</span></TxButton> : undefined} />
        ) : (
          <QuoteTable columns={sectorColumns} rows={rows} rowKey={r => r.code || r.name} width={totalW}
            selected={sector?.code ?? chosen} onPick={r => { setChosen(r.code); setOpen(null); }}
            sort={sectorSort} onSort={k => setSectorSort(nextSort(sectorSort, k))} />
        )}
      </div>
      {open && <Detail place="drawer-left" r={open} w={632} onClose={() => setOpen(null)} />}
    </div>
    <div className="mkb-pg-main mkb-sx-right">
      {sector ? <>
        <div className="mkb-pg-bar">
          <h3>{sector.name}</h3>
          <span className={`mkb-num ${dir(sector.pct)}`}>{pct(sector.pct)}</span>
          <span className="note"><span className="mkb-num">{sector.up ?? "—"} / {sector.total ?? "—"}</span> · {compact(sector.turnover)}</span>
          <div className="mkb-end">
            {sector.leader && <TxButton size="sm" variant="quiet" onClick={() => openLeader(sector)}><span>{sector.leader.name}</span></TxButton>}
            <TxButton size="sm" variant="quiet" onClick={() => go({ area: "screener" })}><span>{t("Open in Screener")}</span></TxButton>
          </div>
        </div>
        <div className="mkb-scroll">
          {constituents.length === 0 ? (
            constLoading
              ? <TxEmpty title={t("Loading constituents…")} />
              : <TxEmpty title={t("No instruments")} action={<TxButton size="sm" variant="quiet" onClick={() => loadConstituents(sector.code, true)}><span>{t("Retry")}</span></TxButton>} />
          ) : (
            <QuoteTable columns={stockColumns} rows={constituents} rowKey={r => r.instrumentId || r.code} width={null}
              selected={open ? (open.instrumentId || open.code) : null}
              onPick={r => setOpen({ ...r, industry: sector.name })}
              sort={stockSort} onSort={k => setStockSort(nextSort(stockSort, k))} />
          )}
        </div>
      </> : <div className="mkb-scroll"><TxEmpty title={sectorsLoading ? t("Loading…") : t("Select a sector")} /></div>}
    </div>
  </div>;
}
