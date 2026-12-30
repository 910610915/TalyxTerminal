/* Markets · HK: Eastmoney 4,750-stock industry × turnover treemap + live HSI/HSTECH/HSCEI benchmarks. */
import { useCallback, useContext, useEffect, useRef, useState } from "react";
import { ModuleContextProvider, TxButton } from "@talyx/sdk";
import { t } from "../i18n";
import { errorText, panelCall } from "../panel/data";
import { Scale } from "./charts";
import { formatDisplayCode, InstCell } from "./cells";
import { Detail, openInstrumentInChart } from "./Detail";
import { compact, dir, num, pct } from "./format";
import { LeftColumn } from "./LeftColumn";
import { ListBlock, type SlotList, type SlotRow } from "./ListBlock";
import { MapView } from "./MapView";
import type { Go, Keys } from "./nav";
import { useBoardPoll } from "./polling";
import { isAbortError } from "./screenerModel";
import type { AvailableListItem, BoardInstrument, Breadth, MapGroup } from "./types";

interface HkOverviewPayload {
  marketOpen?: boolean;
  errors?: Record<string, string>;
  benchmarks: BoardInstrument[];
  breadth: Breadth;
  mapGroups: MapGroup[];
  movers: { gainers: BoardInstrument[]; losers: BoardInstrument[]; active: BoardInstrument[] };
  availableLists?: AvailableListItem[];
}

const smallRow = (r: BoardInstrument): SlotRow => {
  const fullCode = formatDisplayCode(r.code, "HK") || r.code;
  return {
    key: r.instrumentId || fullCode,
    name: r.name,
    code: fullCode,
    instrumentId: r.instrumentId,
    pct: r.pct,
    cells: [
      { content: <InstCell r={{ ...r, market: "HK", code: fullCode }} /> },
      { content: r.last == null ? "—" : num(r.last, r.dp), numeric: true },
      { content: pct(r.pct), numeric: true, cls: dir(r.pct) },
    ],
  };
};

export function HkPage({ keys, go, refreshNonce = 0, onSelectScreen, onSelectWatchlist }: {
  keys: Keys;
  go: Go;
  refreshNonce?: number;
  onSelectScreen?: (id: string) => void;
  onSelectWatchlist?: (id: string) => void;
}) {
  const ctx = useContext(ModuleContextProvider);
  const [data, setData] = useState<HkOverviewPayload | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [loadErr, setLoadErr] = useState<string | null>(null);
  const [current, setCurrent] = useState(0);
  const [picked, setPicked] = useState<BoardInstrument | null>(null);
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
    void panelCall<HkOverviewPayload>(ctx, "board_overview", { market: "hk", ...(force ? { force: true } : {}) }, ac.signal).then(res => {
      if (reqId.current !== seq) return;
      setData(res);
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
  useBoardPoll(() => load(false, true), 12000, Boolean(ctx && (data?.marketOpen ?? true)));

  keys.current = event => {
    if (event.key === "Escape" && picked) { setPicked(null); return true; }
    if (event.key === "Enter" && picked) { openInstrumentInChart(ctx, picked); return true; }
    return false;
  };

  const benchmarks = data?.benchmarks ?? [];
  const breadth = data?.breadth ?? { total: 0, up: 0, flat: 0, down: 0, buckets: [], edges: [], turnover: null };
  const mapGroups = data?.mapGroups ?? [];
  const errorsMap = data?.errors ?? {};
  const hasLeftData = benchmarks.length > 0 || breadth.total > 0;
  const leftErr = !hasLeftData ? loadErr : null;
  const mapErr = mapGroups.length === 0 ? (errorsMap.hk_snapshot || (benchmarks.length === 0 ? Object.values(errorsMap)[0] || null : null)) : null;
  const short: [string, boolean?][] = [[t("Name")], [t("Last"), true], [t("Chg %"), true]];

  const saveBenchmarks = async (items: BoardInstrument[]) => {
    if (!ctx) return;
    await panelCall(ctx, "board_set_benchmarks", {
      market: "hk",
      items: items.map(b => ({ symbol: b.symbol || b.code, name: b.name, code: b.code || b.symbol, market: b.market || "HK", dp: b.dp ?? 2 })),
    });
    load(false);
  };

  const lists: SlotList[] = [
    { section: t("Lists"), label: t("Turnover leaders"), more: () => { if (onSelectScreen) onSelectScreen("preset:hk_turnover"); else go({ area: "screener" }); }, tabs: [{ head: short, rows: (data?.movers.active ?? []).slice(0, 6).map(smallRow) }] },
    { section: t("Lists"), label: t("Gainers"), more: () => { if (onSelectScreen) onSelectScreen("preset:hk_gainers"); else go({ area: "screener" }); }, tabs: [{ head: short, rows: (data?.movers.gainers ?? []).slice(0, 6).map(smallRow) }] },
    { section: t("Lists"), label: t("Losers"), more: () => { if (onSelectScreen) onSelectScreen("preset:hk_losers"); else go({ area: "screener" }); }, tabs: [{ head: short, rows: (data?.movers.losers ?? []).slice(0, 6).map(smallRow) }] },
  ];

  const pickInst = (item: Partial<BoardInstrument> & { name: string; code?: string }) => {
    const fullCode = item.code ? (formatDisplayCode(item.code, "HK") || item.code) : item.name;
    setPicked({
      instrumentId: item.instrumentId ?? null,
      symbol: item.symbol || fullCode,
      code: fullCode,
      name: item.name,
      market: "HK",
      ccy: "HKD",
      dp: 2,
      last: item.last ?? null,
      pct: item.pct ?? null,
      industry: item.industry,
    });
  };

  const openDynamic = (av: AvailableListItem) => {
    if (av.id.startsWith("wl-")) onSelectWatchlist?.(av.id);
    else if (av.id.startsWith("sc-") || av.id.startsWith("preset:")) onSelectScreen?.(av.id);
    else go({ area: "screener" });
  };

  return <div className="mkb-o3">
    <section>
      {leftErr && <div className="mkb-err-bar">
        <span title={leftErr}>{leftErr}</span>
        <TxButton size="sm" variant="quiet" onClick={() => load(true)}><span>{t("Retry")}</span></TxButton>
      </div>}
      <LeftColumn bench={benchmarks} chartH={140} current={current} onCurrent={setCurrent}
        breadthTotal={breadth.total} onSaveBenchmarks={saveBenchmarks} loading={loading}
        detail={picked && <Detail place="inplace" r={picked} w={384} onClose={() => setPicked(null)} />}
        top={<>
          <span>{t("declining")} <span className="mkb-num mkb-down">{num(breadth.down, 0)}</span></span>
          <span>{t("flat")} <span className="mkb-num">{breadth.flat}</span></span>
          <span>{t("advancing")} <span className="mkb-num mkb-up">{num(breadth.up, 0)}</span></span>
        </>}
        dist={breadth.buckets.length ? { buckets: breadth.buckets, edges: breadth.edges } : undefined}>
        <div className="mkb-line" data-foot="">
          <span title={t("Total session turnover across HKEX equities")}>{t("Turnover (HKEX)")} <span className="mkb-num">{breadth.turnover != null && breadth.turnover > 0 ? `HK$${compact(breadth.turnover)}` : "—"}</span></span>
        </div>
      </LeftColumn>
    </section>
    <section>
      <div className="mkb-h"><h3>{t("Map")}</h3>
        <span className="mkb-asof">{t("HKEX · by turnover")}</span>
        <div className="mkb-end"><Scale cap={5} /></div>
      </div>
      {mapErr && <div className="mkb-err-bar">
        <span title={mapErr}>{mapErr}</span>
        <TxButton size="sm" variant="quiet" onClick={() => load(true)}><span>{t("Retry")}</span></TxButton>
      </div>}
      <MapView groups={mapGroups} cap={5} loading={loading} picked={picked?.code ?? picked?.name ?? null}
        onPick={(stock, ind) => pickInst({ name: stock.name, code: stock.code, instrumentId: stock.instrumentId, pct: stock.pct, industry: ind })} />
    </section>
    <section>
      <ListBlock cls="mkb-hk2" initial={0} loading={loading} lists={lists} availableLists={data?.availableLists} rowBuilder={smallRow} dynamicHead={short} onOpenDynamic={openDynamic} picked={picked?.code ?? picked?.name ?? null} onPick={r => pickInst({ name: r.name, code: r.code, instrumentId: r.instrumentId, pct: r.pct })} />
      <div className="mkb-rule" />
      <ListBlock cls="mkb-hk2" initial={1} loading={loading} lists={lists} availableLists={data?.availableLists} rowBuilder={smallRow} dynamicHead={short} onOpenDynamic={openDynamic} picked={picked?.code ?? picked?.name ?? null} onPick={r => pickInst({ name: r.name, code: r.code, instrumentId: r.instrumentId, pct: r.pct })} />
      <div className="mkb-rule" />
      <ListBlock cls="mkb-hk2" initial={2} loading={loading} lists={lists} availableLists={data?.availableLists} rowBuilder={smallRow} dynamicHead={short} onOpenDynamic={openDynamic} picked={picked?.code ?? picked?.name ?? null} onPick={r => pickInst({ name: r.name, code: r.code, instrumentId: r.instrumentId, pct: r.pct })} />
    </section>
  </div>;
}
