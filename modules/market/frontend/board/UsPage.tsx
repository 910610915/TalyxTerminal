/* Markets · US: <1s first-paint benchmarks, S&P 500 map, Nasdaq 48h earnings, movers, and async full-market breadth. */
import { useCallback, useContext, useEffect, useRef, useState } from "react";
import { ModuleContextProvider, TxButton, TxTable, TxTd, TxTh } from "@talyx/sdk";
import { t } from "../i18n";
import { errorText, panelCall } from "../panel/data";
import { Scale } from "./charts";
import { InstCell } from "./cells";
import { Detail, openInstrumentInChart } from "./Detail";
import { formatEarningsEps } from "./eventsHelpers";
import { compact, dir, num, pct } from "./format";
import { LeftColumn } from "./LeftColumn";
import { ListBlock, type SlotRow } from "./ListBlock";
import { MapView } from "./MapView";
import type { Go, Keys } from "./nav";
import { useBoardPoll } from "./polling";
import { isAbortError } from "./screenerModel";
import type { AvailableListItem, BoardEventRow, BoardInstrument, Breadth, MapGroup } from "./types";

interface UsOverviewPayload {
  marketOpen?: boolean;
  errors?: Record<string, string>;
  benchmarks: BoardInstrument[];
  breadth: Breadth;
  mapGroups: MapGroup[];
  movers: { gainers: BoardInstrument[]; losers: BoardInstrument[]; active: BoardInstrument[] };
  earnings?: BoardEventRow[];
  availableLists?: AvailableListItem[];
}

const toRow = (r: BoardInstrument): SlotRow => ({
  key: r.instrumentId || r.code,
  name: r.code,
  code: r.code,
  instrumentId: r.instrumentId,
  pct: r.pct,
  cells: [
    { content: <InstCell r={{ ...r, sym: true }} /> },
    { content: r.last == null ? "—" : num(r.last, 2), numeric: true },
    { content: pct(r.pct), numeric: true, cls: dir(r.pct) },
    { content: r.turnover != null && r.turnover > 0 ? compact(r.turnover) : "—", numeric: true, cls: "q" },
  ],
});

export function UsPage({ keys, go, start, refreshNonce = 0, onSelectScreen, onSelectWatchlist }: {
  keys: Keys;
  go: Go;
  start: { pick?: string; listsMenu?: boolean };
  refreshNonce?: number;
  onSelectScreen?: (id: string) => void;
  onSelectWatchlist?: (id: string) => void;
}) {
  const ctx = useContext(ModuleContextProvider);
  const [data, setData] = useState<UsOverviewPayload | null>(null);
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
    void panelCall<UsOverviewPayload>(ctx, "board_overview", { market: "us", ...(force ? { force: true } : {}) }, ac.signal).then(res => {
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
  const earnings = data?.earnings ?? [];
  const errorsMap = data?.errors ?? {};
  const hasLeftData = benchmarks.length > 0 || breadth.total > 0;
  const leftErr = !hasLeftData ? (loadErr || errorsMap.us_breadth || null) : null;
  const mapErr = mapGroups.length === 0 ? (errorsMap.us_top || null) : null;
  const head: [string, boolean?][] = [[t("Ticker")], [t("Last"), true], [t("Chg %"), true], [t("Turnover"), true]];

  const saveBenchmarks = async (items: BoardInstrument[]) => {
    if (!ctx) return;
    await panelCall(ctx, "board_set_benchmarks", {
      market: "us",
      items: items.map(b => ({ symbol: b.symbol || b.code, name: b.name, code: b.code || b.symbol, market: b.market || "US", dp: b.dp ?? 2 })),
    });
    load(false);
  };

  const pickInst = (item: Partial<BoardInstrument> & { code: string; name?: string }) => {
    setPicked({
      instrumentId: item.instrumentId ?? null,
      symbol: item.symbol || item.code,
      code: item.code,
      name: item.name || item.code,
      market: "US",
      ccy: "USD",
      dp: 2,
      sym: true,
      last: item.last ?? null,
      pct: item.pct ?? null,
    });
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
          <span title={t("Total session turnover across tracked US breadth stocks")}>{t("Turnover (tracked)")} <span className="mkb-num">{breadth.turnover != null && breadth.turnover > 0 ? `$${compact(breadth.turnover)}` : "—"}</span></span>
        </div>
      </LeftColumn>
    </section>
    <section>
      <div className="mkb-h"><h3>{t("Map")}</h3>
        <span className="mkb-asof">{t("S&P 500")}</span>
        <div className="mkb-end"><Scale cap={4} /></div>
      </div>
      {mapErr && <div className="mkb-err-bar">
        <span title={mapErr}>{mapErr}</span>
        <TxButton size="sm" variant="quiet" onClick={() => load(true)}><span>{t("Retry")}</span></TxButton>
      </div>}
      <MapView groups={mapGroups} cap={4} latin loading={loading} picked={picked?.code ?? null}
        onPick={stock => pickInst({ code: stock.code || stock.name, name: stock.name, instrumentId: stock.instrumentId, pct: stock.pct })} />
    </section>
    <section>
      <div className="mkb-h">
        <h3>{t("Earnings")}</h3>
        <div className="mkb-end"><TxButton variant="quiet" size="sm" onClick={() => go({ area: "events", eventsKind: "E" })}>{t("All")}</TxButton></div>
      </div>
      <div className="mkb-slot-body">
        {earnings.length === 0 ? (
          <div style={{ padding: "8px 16px" }}><span className="mkb-asof">{loading ? t("Loading…") : t("No upcoming earnings cached")}</span></div>
        ) : (
          <TxTable className="mkb-side mkb-fix">
            <thead><tr><TxTh>{t("Ticker")}</TxTh><TxTh>{t("Date")}</TxTh><TxTh numeric>{t("EPS")}</TxTh></tr></thead>
            <tbody>{earnings.slice(0, 6).map(ev => {
              const eps = formatEarningsEps(ev.actual, ev.forecast);
              return <tr key={ev.id} onClick={() => ev.symbol && pickInst({
                code: ev.symbol,
                name: String((ev.meta as { companyName?: string } | undefined)?.companyName || ev.symbol || ev.title),
                instrumentId: ev.instrumentId,
              })}>
                <TxTd className="mkb-num">{ev.symbol || "—"}</TxTd>
                <TxTd className="q mkb-num">{ev.time.slice(5, 10)}</TxTd>
                <TxTd numeric className={`${eps.isEstimate ? "q3" : "q"} mkb-num`} title={eps.isEstimate ? t("Forecast") : t("Actual")}>{eps.text}</TxTd>
              </tr>;
            })}</tbody>
          </TxTable>
        )}
      </div>
      <div className="mkb-rule" />
      <ListBlock cls="mkb-fix" loading={loading} picked={picked?.code ?? null}
        onPick={r => pickInst({ code: r.code || r.name, name: r.name, instrumentId: r.instrumentId, pct: r.pct })}
        menuOpen={start.listsMenu}
        availableLists={data?.availableLists}
        rowBuilder={toRow}
        dynamicHead={head}
        onOpenDynamic={av => {
          if (av.id.startsWith("wl-")) onSelectWatchlist?.(av.id);
          else if (av.id.startsWith("sc-") || av.id.startsWith("preset:")) onSelectScreen?.(av.id);
          else go({ area: "screener" });
        }}
        lists={[
          {
            section: t("Lists"),
            label: t("Movers"),
            more: () => { if (onSelectScreen) onSelectScreen("preset:us_gainers"); else go({ area: "screener" }); },
            tabs: [
              { label: t("Gainers"), head, rows: (data?.movers.gainers ?? []).slice(0, 7).map(toRow), more: () => { if (onSelectScreen) onSelectScreen("preset:us_gainers"); else go({ area: "screener" }); } },
              { label: t("Losers"), head, rows: (data?.movers.losers ?? []).slice(0, 7).map(toRow), more: () => { if (onSelectScreen) onSelectScreen("preset:us_losers"); else go({ area: "screener" }); } },
              { label: t("Most active"), head, rows: (data?.movers.active ?? []).slice(0, 7).map(toRow), more: () => { if (onSelectScreen) onSelectScreen("preset:us_active"); else go({ area: "screener" }); } },
            ],
          },
        ]} />
    </section>
  </div>;
}
