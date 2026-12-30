/* Markets · A-shares · Overview: real-time benchmarks, breadth, CSI 300 heatmap,
   financing balance + 000001.SH overlay chart, 4 limit pools, movers, and Eastmoney Concepts/Industries. */
import { useCallback, useContext, useEffect, useRef, useState } from "react";
import { ModuleContextProvider, TxButton, TxSegmented } from "@talyx/sdk";
import { t } from "../i18n";
import { errorText, panelCall } from "../panel/data";
import { BalanceChart, Scale } from "./charts";
import { InstCell, RankTable } from "./cells";
import { Detail, openInstrumentInChart } from "./Detail";
import { compact, dir, num, pct } from "./format";
import { LeftColumn } from "./LeftColumn";
import { ListBlock, type SlotList, type SlotRow } from "./ListBlock";
import { MapView } from "./MapView";
import type { Go, Keys } from "./nav";
import { useBoardPoll } from "./polling";
import { isAbortError } from "./screenerModel";
import type { AvailableListItem, BoardInstrument, BoardSectorRow, Breadth, MapGroup, MarginPoint } from "./types";

export interface OverviewStart { pick?: string; balance?: boolean; listsMenu?: boolean; sourceFailed?: boolean }
export type { Keys };

interface CnPoolRow {
  code: string;
  name: string;
  price?: number | null;
  pct?: number | null;
  boards?: number;
  industry?: string;
  sealed?: number | null;
}

interface OverviewPayload {
  marketOpen?: boolean;
  refreshedAt?: string;
  errors?: Record<string, string>;
  benchmarks: BoardInstrument[];
  breadth: Breadth;
  mapGroups: MapGroup[];
  movers: { gainers: BoardInstrument[]; losers: BoardInstrument[]; active: BoardInstrument[] };
  sectors?: { concepts: BoardSectorRow[]; industries: BoardSectorRow[] };
  marginSeries?: MarginPoint[];
  marginTop?: BoardInstrument[];
  pools?: {
    limit_up: CnPoolRow[];
    broken: CnPoolRow[];
    limit_down: CnPoolRow[];
    yesterday_limit_up?: CnPoolRow[];
  };
  availableLists?: AvailableListItem[];
}

const quoteRow = (r: BoardInstrument, showTurnover = false): SlotRow => ({
  key: r.instrumentId || r.code || r.name,
  name: r.name,
  code: r.code,
  instrumentId: r.instrumentId,
  pct: r.pct,
  industry: r.industry,
  cells: [
    { content: <InstCell r={r} /> },
    { content: r.last == null ? "—" : num(r.last, r.dp), numeric: true },
    { content: pct(r.pct), numeric: true, cls: dir(r.pct) },
    ...(showTurnover ? [{ content: r.turnover != null && r.turnover > 0 ? compact(r.turnover) : "—", numeric: true, cls: "q" }] : []),
  ],
});

const marginRow = (r: BoardInstrument): SlotRow => ({
  key: r.instrumentId || r.code || r.name,
  name: r.name,
  code: r.code,
  instrumentId: r.instrumentId,
  pct: r.pct,
  industry: r.industry,
  cells: [
    { content: <InstCell r={r} /> },
    { content: r.last == null ? "—" : num(r.last, r.dp), numeric: true },
    { content: pct(r.pct), numeric: true, cls: dir(r.pct) },
    { content: compact(r.financingNetBuy), numeric: true, cls: dir(r.financingNetBuy) },
  ],
});

export function Overview({ start, keys, go, refreshNonce = 0, onSelectScreen, onSelectWatchlist }: {
  start: OverviewStart;
  keys: Keys;
  go: Go;
  refreshNonce?: number;
  onSelectScreen?: (id: string) => void;
  onSelectWatchlist?: (id: string) => void;
}) {
  const ctx = useContext(ModuleContextProvider);
  const [data, setData] = useState<OverviewPayload | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [loadErr, setLoadErr] = useState<string | null>(null);
  const [current, setCurrent] = useState(start.balance ? -1 : 0);
  const [picked, setPicked] = useState<BoardInstrument | null>(null);
  const [kind, setKind] = useState<"concepts" | "industries">("concepts");
  const userPickedKind = useRef(false);
  const reqId = useRef(0);
  const inFlightRef = useRef(false);
  const abortRef = useRef<AbortController | null>(null);

  const load = useCallback((force = false, background = false) => {
    if (!ctx) return;
    if (background && inFlightRef.current) return;
    abortRef.current?.abort();
    const ac = new AbortController();
    abortRef.current = ac;
    inFlightRef.current = true;
    const seq = ++reqId.current;
    void panelCall<OverviewPayload>(ctx, "board_overview", { market: "a-shares", ...(force ? { force: true } : {}) }, ac.signal).then(res => {
      if (reqId.current !== seq) return;
      setData(res);
      if (!userPickedKind.current) {
        const hasConcepts = (res.sectors?.concepts?.length ?? 0) > 0;
        const hasIndustries = (res.sectors?.industries?.length ?? 0) > 0;
        if (!hasConcepts && hasIndustries) setKind("industries");
      }
      setLoaded(true);
      setLoadErr(null);
    }).catch(err => {
      if (isAbortError(err)) return;
      if (reqId.current === seq) {
        setLoaded(true);
        setLoadErr(errorText(err));
      }
    }).finally(() => {
      if (reqId.current === seq) inFlightRef.current = false;
    });
  }, [ctx]);

  const loading = !loaded && !data;

  useEffect(() => {
    load(false);
    return () => {
      abortRef.current?.abort();
      inFlightRef.current = false;
    };
  }, [load, refreshNonce]);
  useBoardPoll(() => load(false, true), 10000, Boolean(ctx && (data?.marketOpen ?? true)));

  keys.current = event => {
    if (event.key === "Escape" && picked) { setPicked(null); return true; }
    if (event.key === "Enter" && picked) { openInstrumentInChart(ctx, picked); return true; }
    return false;
  };

  const benchmarks = data?.benchmarks ?? [];
  const breadth = data?.breadth ?? { total: 0, up: 0, flat: 0, down: 0, buckets: [], edges: [], turnover: null };
  const mapGroups = data?.mapGroups ?? [];

  const saveBenchmarks = async (items: BoardInstrument[]) => {
    if (!ctx) return;
    await panelCall(ctx, "board_set_benchmarks", {
      market: "a-shares",
      items: items.map(b => ({ symbol: b.symbol || b.code, name: b.name, code: b.code || b.symbol, market: b.market || "CN", dp: b.dp ?? 2 })),
    });
    load(false);
  };
  const marginSeries = data?.marginSeries ?? [];
  const lastBal = marginSeries.length ? marginSeries[marginSeries.length - 1] : null;
  const lastBalCny = lastBal ? (lastBal.financingBalance ?? lastBal.totalBalance ?? (lastBal.balance != null ? lastBal.balance * 1e8 : null)) : null;
  const sectorsRaw = (kind === "concepts" ? data?.sectors?.concepts : data?.sectors?.industries) ?? [];
  const sectors = sectorsRaw.slice().sort((a, b) => b.pct - a.pct).map(s => ({
    name: s.name,
    pct: s.pct,
    leader: s.leader ? { name: s.leader.name, code: s.leader.code, pct: s.leader.pct } : null,
  }));

  const errorsMap = data?.errors ?? {};
  const hasLeftData = benchmarks.length > 0 || breadth.total > 0;
  const leftErr = !hasLeftData ? (loadErr || errorsMap.cn_margin || Object.values(errorsMap)[0] || null) : null;
  const mapErr = mapGroups.length === 0 ? (errorsMap.cn_csi300 || null) : null;
  const pools = data?.pools;
  const hasListData = Boolean(
    (pools?.limit_up?.length ?? 0) > 0
    || (pools?.broken?.length ?? 0) > 0
    || (pools?.limit_down?.length ?? 0) > 0
    || (pools?.yesterday_limit_up?.length ?? 0) > 0
    || (data?.movers.gainers?.length ?? 0) > 0
    || (data?.movers.losers?.length ?? 0) > 0
    || (data?.movers.active?.length ?? 0) > 0,
  );
  const listsErr = !hasListData ? (errorsMap.cn_pools || errorsMap.cn_boards || null) : null;

  const pickInst = (item: Partial<BoardInstrument> & { name: string; code?: string }) => {
    setPicked({
      instrumentId: item.instrumentId ?? null,
      symbol: item.symbol || item.code,
      name: item.name,
      code: item.code || item.name,
      market: "CN",
      ccy: "CNY",
      dp: 2,
      last: item.last ?? null,
      pct: item.pct ?? null,
      industry: item.industry,
    });
  };

  const openPreset = (presetId: string, fallbackList?: "limit" | "yest" | "margin" | "mine") => {
    if (onSelectScreen) onSelectScreen(presetId);
    else go({ area: "screener", ...(fallbackList ? { list: fallbackList } : {}) });
  };
  const poolTab = (rows: CnPoolRow[], label: string, presetId: string, fallbackList: "limit" | "yest" = "limit") => ({
    label,
    count: rows.length,
    head: [[t("Boards"), true], [t("Name")], [t("Industry")], [t("Sealed"), true]] as [string, boolean?][],
    more: () => openPreset(presetId, fallbackList),
    rows: rows.slice(0, 8).map(r => ({
      key: r.code,
      name: r.name,
      code: r.code,
      pct: r.pct ?? null,
      industry: r.industry,
      cells: [
        { content: r.boards ?? 1, numeric: true },
        { content: r.name },
        { content: r.industry || "—", cls: "q" },
        { content: compact(r.sealed), numeric: true, cls: "q" },
      ],
    })),
  });
  const quoteHead: [string, boolean?][] = [[t("Name")], [t("Last"), true], [t("Chg %"), true]];
  const slotLists: SlotList[] = [
    {
      section: t("Lists"),
      label: t("Limit pools"),
      more: () => openPreset("preset:cn_limit_up", "limit"),
      tabs: [
        poolTab(pools?.limit_up ?? [], t("Limit up"), "preset:cn_limit_up", "limit"),
        poolTab(pools?.broken ?? [], t("Broken"), "preset:cn_broken_limit", "limit"),
        poolTab(pools?.limit_down ?? [], t("Limit dn"), "preset:cn_limit_down", "limit"),
        poolTab(pools?.yesterday_limit_up ?? [], t("Yest. up"), "preset:cn_yesterday_limit_up", "yest"),
      ],
    },
    {
      section: t("Lists"),
      label: t("Movers"),
      more: () => openPreset("preset:cn_gainers", "mine"),
      tabs: [
        { label: t("Gainers"), head: quoteHead, rows: (data?.movers.gainers ?? []).slice(0, 8).map(r => quoteRow(r)), more: () => openPreset("preset:cn_gainers", "mine") },
        { label: t("Losers"), head: quoteHead, rows: (data?.movers.losers ?? []).slice(0, 8).map(r => quoteRow(r)), more: () => openPreset("preset:cn_losers", "mine") },
        { label: t("Most active"), head: [...quoteHead, [t("Turnover"), true]], rows: (data?.movers.active ?? []).slice(0, 8).map(r => quoteRow(r, true)), more: () => openPreset("preset:cn_top_turnover", "mine") },
      ],
    },
    {
      id: "preset:cn_margin_net_buy",
      section: t("Lists"),
      label: t("Net financing bought"),
      more: () => openPreset("preset:cn_margin_net_buy", "margin"),
      tabs: [{ head: [...quoteHead, [t("Net"), true]], rows: (data?.marginTop ?? []).slice(0, 8).map(marginRow) }],
    },
  ];

  const openDynamic = (av: AvailableListItem) => {
    if (av.id.startsWith("wl-")) onSelectWatchlist?.(av.id);
    else if (av.id.startsWith("sc-") || av.id.startsWith("preset:")) onSelectScreen?.(av.id);
    else go({ area: "screener" });
  };

  return <div className="mkb-o3 mkb-cn-overview">
    <section>
      {leftErr && <div className="mkb-err-bar">
        <span title={leftErr}>{leftErr}</span>
        <TxButton size="sm" variant="quiet" onClick={() => load(true)}><span>{t("Retry")}</span></TxButton>
      </div>}
      <LeftColumn bench={benchmarks} chartH={140} current={current} onCurrent={setCurrent}
        breadthTotal={breadth.total} onSaveBenchmarks={saveBenchmarks} loading={loading}
        chart={<BalanceChart values={marginSeries} />}
        detail={picked && <Detail place="inplace" r={picked} w={384} onClose={() => setPicked(null)} />}
        top={<>
          <span>{t("declining")} <span className="mkb-num mkb-down">{num(breadth.down, 0)}</span></span>
          <span>{t("flat")} <span className="mkb-num">{breadth.flat}</span></span>
          <span>{t("advancing")} <span className="mkb-num mkb-up">{num(breadth.up, 0)}</span></span>
        </>}
        dist={breadth.buckets.length ? { buckets: breadth.buckets, edges: breadth.edges, ends: [t("Limit dn"), t("Limit up")], flat: t("Flat") } : undefined}>
        <div className="mkb-line" data-foot="">
          <span title={t("Total A-shares session turnover")}>{t("Turnover (A-shares)")} <span className="mkb-num">{breadth.turnover != null && breadth.turnover > 0 ? `¥${compact(breadth.turnover)}` : "—"}</span></span>
          {breadth.turnoverVsYesterday != null && (
            <span>{t("vs yesterday at this time")} <span className={`mkb-num ${dir(breadth.turnoverVsYesterday)}`}>{pct(breadth.turnoverVsYesterday, 1)}</span></span>
          )}
        </div>
        <div className="mkb-line mkb-bal" data-foot="" data-on={current < 0 ? "" : undefined} role="button" tabIndex={0}
          onClick={() => setCurrent(-1)} onKeyDown={event => { if (event.key === "Enter") setCurrent(-1); }}>
          <span>{t("Financing balance")} <span className="mkb-num">{lastBalCny != null ? `¥${compact(lastBalCny)}` : "—"}</span></span>
          {lastBal && <span>{lastBal.date.slice(5)}</span>}
        </div>
      </LeftColumn>
    </section>
    <section>
      <div className="mkb-h"><h3>{t("Map")}</h3>
        <span className="mkb-asof">{t("CSI 300")}</span>
        <div className="mkb-end"><Scale cap={4} /></div>
      </div>
      {mapErr && <div className="mkb-err-bar">
        <span title={mapErr}>{mapErr}</span>
        <TxButton size="sm" variant="quiet" onClick={() => load(true)}><span>{t("Retry")}</span></TxButton>
      </div>}
      <MapView groups={mapGroups} cap={4} loading={loading} picked={picked?.code ?? picked?.name ?? null}
        onPick={(stock, ind) => pickInst({ name: stock.name, code: stock.code, instrumentId: stock.instrumentId, pct: stock.pct, industry: ind })} />
    </section>
    <section className="mkb-cn-lists">
      {listsErr && <div className="mkb-err-bar">
        <span title={listsErr}>{listsErr}</span>
        <TxButton size="sm" variant="quiet" onClick={() => load(true)}><span>{t("Retry")}</span></TxButton>
      </div>}
      <ListBlock lists={slotLists} availableLists={data?.availableLists} rowBuilder={r => quoteRow(r)} dynamicHead={quoteHead}
        onOpenDynamic={openDynamic} loading={loading}
        picked={picked?.code ?? picked?.name ?? null}
        onPick={row => pickInst({ name: row.name, code: row.code, instrumentId: row.instrumentId, pct: row.pct, industry: row.industry })}
        menuOpen={start.listsMenu} />
      <div className="mkb-rule" />
      {errorsMap.cn_boards && <div className="mkb-err-bar">
        <span title={errorsMap.cn_boards}>{errorsMap.cn_boards}</span>
        <TxButton size="sm" variant="quiet" onClick={() => load(true)}><span>{t("Retry")}</span></TxButton>
      </div>}
      <div className="mkb-h">
        <TxSegmented size="sm" value={kind} onChange={next => { userPickedKind.current = true; setKind(next); }} options={[{ value: "concepts", label: t("Concepts") }, { value: "industries", label: t("Industries") }]} />
        <div className="mkb-end"><TxButton variant="quiet" size="sm" onClick={() => go({ market: "a-shares", page: "sectors" })}>{t("All")}</TxButton></div>
      </div>
      <RankTable head={[t("Sector"), t("Chg %"), t("Leader")]} rows={sectors} loading={loading} picked={picked?.name ?? null}
        onPick={s => s.leader && pickInst({ name: s.leader.name, code: s.leader.code, pct: s.leader.pct, industry: s.name })} />
    </section>
  </div>;
}
