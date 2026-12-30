/* Markets · Taiwan (TWSE + TPEx): 3-state coherent snapshot (live_full / eod_full & eod_partial / live_core),
   official 35-industry × turnover treemap, TAIEX / TPEx / 0050.TW benchmarks, and Three Major Institutional Investors strip. */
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

export type TwSnapshotMode = "live_full" | "eod_full" | "eod_partial" | "live_core" | null;

export interface TwInstitutionalFlow {
  asOfDate: string;
  scope: "combined" | "twse_only" | "tpex_only";
  foreign: number;
  trust: number;
  dealer: number;
  total: number;
}

interface TwOverviewPayload {
  marketOpen?: boolean;
  snapshotMode?: TwSnapshotMode;
  tradeDate?: string | null;
  settledExchanges?: string[];
  institutionalFlow?: TwInstitutionalFlow | null;
  errors?: Record<string, string>;
  benchmarks: BoardInstrument[];
  breadth: Breadth;
  mapGroups: MapGroup[];
  movers: { gainers: BoardInstrument[]; losers: BoardInstrument[]; active: BoardInstrument[] };
  availableLists?: AvailableListItem[];
}

export function formatTwSnapshotLabel(
  mode?: TwSnapshotMode,
  tradeDate?: string | null,
  settledExchanges?: string[],
): string {
  if (mode === "live_full") return t("Live · TWSE+TPEx");
  if (mode === "live_core") return t("TWSE+TPEx · Core 120 · live");
  if (mode === "eod_partial") {
    const hasTwse = Boolean(settledExchanges?.includes("TWSE"));
    const hasTpex = Boolean(settledExchanges?.includes("TPEx"));
    if (hasTwse && !hasTpex) return t("TWSE settled · TPEx settling");
    if (hasTpex && !hasTwse) return t("TPEx settled · TWSE settling");
  }
  if (tradeDate) return t("TWSE+TPEx · {date}", { date: tradeDate });
  return t("TWSE+TPEx · by turnover");
}

export function formatSignedCompact(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return "—";
  if (v === 0) return "0";
  return `${v > 0 ? "+" : "−"}${compact(Math.abs(v))}`;
}

/** Determine TwPage poll interval and enabled state, keeping polling active during cold background hydration and post-close settlement until both full EOD and combined institutional flow settle for tradeDate. */
export function resolveTwPollConfig(
  data: (
    Pick<TwOverviewPayload, "marketOpen" | "snapshotMode" | "tradeDate" | "institutionalFlow">
    & Partial<Pick<TwOverviewPayload, "breadth" | "mapGroups" | "errors">>
  ) | null,
): { enabled: boolean; intervalMs: number } {
  if (!data || data.marketOpen) return { enabled: true, intervalMs: 15000 };
  const mode = data.snapshotMode ?? null;
  const coldEmpty = mode === null
    && (data.mapGroups?.length ?? 0) === 0
    && (data.breadth?.total ?? 0) === 0
    && !data.errors?.tw_snapshot;
  if (coldEmpty) return { enabled: true, intervalMs: 2500 };
  const eodSettling = mode === "live_core" || mode === "eod_partial";
  const insti = data.institutionalFlow ?? null;
  const instiSettling = !insti
    || insti.scope !== "combined"
    || (Boolean(data.tradeDate) && insti.asOfDate !== data.tradeDate);
  return { enabled: eodSettling || instiSettling, intervalMs: 30000 };
}

const smallRow = (r: BoardInstrument): SlotRow => {
  const fullCode = formatDisplayCode(r.code, "TW") || r.code;
  return {
    key: r.instrumentId || fullCode,
    name: r.name,
    code: fullCode,
    instrumentId: r.instrumentId,
    pct: r.pct,
    cells: [
      { content: <InstCell r={{ ...r, market: "TW", code: fullCode }} /> },
      { content: r.last == null ? "—" : num(r.last, r.dp), numeric: true },
      { content: pct(r.pct), numeric: true, cls: dir(r.pct) },
    ],
  };
};

export function TwPage({ keys, go, refreshNonce = 0, onSelectScreen, onSelectWatchlist }: {
  keys: Keys;
  go: Go;
  refreshNonce?: number;
  onSelectScreen?: (id: string) => void;
  onSelectWatchlist?: (id: string) => void;
}) {
  const ctx = useContext(ModuleContextProvider);
  const [data, setData] = useState<TwOverviewPayload | null>(null);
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
    void panelCall<TwOverviewPayload>(ctx, "board_overview", { market: "tw", ...(force ? { force: true } : {}) }, ac.signal).then(res => {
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
  const pollCfg = resolveTwPollConfig(data);
  useBoardPoll(() => load(false, true), pollCfg.intervalMs, Boolean(ctx && pollCfg.enabled));

  keys.current = event => {
    if (event.key === "Escape" && picked) { setPicked(null); return true; }
    if (event.key === "Enter" && picked) { openInstrumentInChart(ctx, picked); return true; }
    return false;
  };

  const benchmarks = data?.benchmarks ?? [];
  const breadth = data?.breadth ?? { total: 0, up: 0, flat: 0, down: 0, buckets: [], edges: [], turnover: null };
  const mapGroups = data?.mapGroups ?? [];
  const errorsMap = data?.errors ?? {};
  const snapshotMode = data?.snapshotMode ?? null;
  const tradeDate = data?.tradeDate ?? null;
  const insti = data?.institutionalFlow ?? null;
  const hasLeftData = benchmarks.length > 0 || breadth.total > 0;
  const leftErr = !hasLeftData ? loadErr : null;
  const mapErr = mapGroups.length === 0 ? (errorsMap.tw_snapshot || (benchmarks.length === 0 ? Object.values(errorsMap)[0] || null : null)) : null;
  const short: [string, boolean?][] = [[t("Name")], [t("Last"), true], [t("Chg %"), true]];

  const saveBenchmarks = async (items: BoardInstrument[]) => {
    if (!ctx) return;
    await panelCall(ctx, "board_set_benchmarks", {
      market: "tw",
      items: items.map(b => ({
        symbol: b.symbol || b.code,
        name: b.name,
        code: b.code || b.symbol,
        market: b.market || "TW",
        ...(b.kind ? { kind: b.kind } : {}),
        dp: b.dp ?? 2,
      })),
    });
    load(false);
  };

  const lists: SlotList[] = [
    { section: t("Lists"), label: t("Turnover leaders"), more: () => { if (onSelectScreen) onSelectScreen("preset:tw_turnover"); else go({ area: "screener" }); }, tabs: [{ head: short, rows: (data?.movers.active ?? []).slice(0, 6).map(smallRow) }] },
    { section: t("Lists"), label: t("Gainers"), more: () => { if (onSelectScreen) onSelectScreen("preset:tw_gainers"); else go({ area: "screener" }); }, tabs: [{ head: short, rows: (data?.movers.gainers ?? []).slice(0, 6).map(smallRow) }] },
    { section: t("Lists"), label: t("Losers"), more: () => { if (onSelectScreen) onSelectScreen("preset:tw_losers"); else go({ area: "screener" }); }, tabs: [{ head: short, rows: (data?.movers.losers ?? []).slice(0, 6).map(smallRow) }] },
  ];

  const pickInst = (item: Partial<BoardInstrument> & { name: string; code?: string }) => {
    const fullCode = item.code ? (formatDisplayCode(item.code, "TW") || item.code) : item.name;
    setPicked({
      instrumentId: item.instrumentId ?? null,
      symbol: item.symbol || fullCode,
      code: fullCode,
      name: item.name,
      market: "TW",
      venue: "TW",
      ccy: item.ccy || "TWD",
      dp: 2,
      last: item.last ?? null,
      pct: item.pct ?? null,
      pe: item.pe ?? null,
      pb: item.pb ?? null,
      dy: item.dy ?? null,
      cap: item.cap ?? null,
      industry: item.industry,
    });
  };

  const openDynamic = (av: AvailableListItem) => {
    if (av.id.startsWith("wl-")) onSelectWatchlist?.(av.id);
    else if (av.id.startsWith("sc-") || av.id.startsWith("preset:")) onSelectScreen?.(av.id);
    else go({ area: "screener" });
  };

  const isCore = snapshotMode === "live_core";
  const turnoverLabel = isCore ? t("Core 120 turnover") : t("Turnover (TWSE+TPEx)");
  const turnoverTip = isCore
    ? t("Intraday turnover across the 120 core liquid TWSE and TPEx stocks")
    : t("Total session turnover across TWSE and TPEx");
  const snapshotMetaText = formatTwSnapshotLabel(snapshotMode, tradeDate, data?.settledExchanges);
  const instiScopeNote = insti?.scope === "twse_only"
    ? `${insti.asOfDate} · TWSE`
    : insti?.scope === "tpex_only"
      ? `${insti.asOfDate} · TPEx`
      : (insti?.asOfDate ?? "");

  return <div className="mkb-o3" data-tw="">
    <section>
      {leftErr && <div className="mkb-err-bar">
        <span title={leftErr}>{leftErr}</span>
        <TxButton size="sm" variant="quiet" onClick={() => load(true)}><span>{t("Retry")}</span></TxButton>
      </div>}
      <LeftColumn bench={benchmarks} chartH={104} current={current} onCurrent={setCurrent}
        breadthTotal={breadth.total} onSaveBenchmarks={saveBenchmarks} loading={loading}
        detail={picked && <Detail place="inplace" r={picked} w={384} onClose={() => setPicked(null)} />}
        top={<>
          <span>{t("declining")} <span className="mkb-num mkb-down">{num(breadth.down, 0)}</span></span>
          <span>{t("flat")} <span className="mkb-num">{breadth.flat}</span></span>
          <span>{t("advancing")} <span className="mkb-num mkb-up">{num(breadth.up, 0)}</span></span>
        </>}
        dist={breadth.buckets.length ? { buckets: breadth.buckets, edges: breadth.edges } : undefined}>
        <div className="mkb-line" data-foot="">
          <span title={turnoverTip}>{turnoverLabel} <span className="mkb-num">{breadth.turnover != null && breadth.turnover > 0 ? `NT$${compact(breadth.turnover)}` : "—"}</span></span>
        </div>
        {insti && (
          <div className="mkb-tw-insti" title={t("Three Major Institutional Investors daily net buy/sell (TWD)")}>
            <div className="mkb-tw-insti-head">
              <span>{t("Institutional flow")}</span>
              <span className="mkb-num">{instiScopeNote}</span>
            </div>
            <div className="mkb-tw-insti-row">
              <span>{t("Foreign")} <b className={`mkb-num ${dir(insti.foreign)}`}>{formatSignedCompact(insti.foreign)}</b></span>
              <span>{t("Trust")} <b className={`mkb-num ${dir(insti.trust)}`}>{formatSignedCompact(insti.trust)}</b></span>
              <span>{t("Dealer")} <b className={`mkb-num ${dir(insti.dealer)}`}>{formatSignedCompact(insti.dealer)}</b></span>
              <span>{t("Total")} <b className={`mkb-num ${dir(insti.total)}`}>{formatSignedCompact(insti.total)}</b></span>
            </div>
          </div>
        )}
      </LeftColumn>
    </section>
    <section>
      <div className="mkb-h"><h3>{t("Map")}</h3>
        <span className="mkb-asof" title={tradeDate ?? undefined}>{snapshotMetaText}</span>
        <div className="mkb-end"><Scale cap={10} /></div>
      </div>
      {mapErr && <div className="mkb-err-bar">
        <span title={mapErr}>{mapErr}</span>
        <TxButton size="sm" variant="quiet" onClick={() => load(true)}><span>{t("Retry")}</span></TxButton>
      </div>}
      <MapView groups={mapGroups} cap={10} loading={loading} picked={picked?.code ?? picked?.name ?? null}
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
