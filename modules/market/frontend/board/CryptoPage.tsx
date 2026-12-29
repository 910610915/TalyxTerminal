/* Markets · Crypto: dynamic enabled-exchange Spot / Perpetual scopes + All Exchanges Perpetual (`perp:all`)
   sortable panorama table / treemap, in-place cross-exchange breakdown drawer, single-venue active perp L/S
   ratio leaderboard (zero disclaimer tags), CoinGecko global stats, and crypto news. */
import { Fragment, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { ModuleContextProvider, TxButton, TxIcon, TxIconButton, TxMenu, TxSegmented, TxTable, TxTd, TxTh } from "@talyx/sdk";
import { createClient } from "../../public/ts/types";
import { t } from "../i18n";
import { errorText, panelCall } from "../panel/data";
import { Scale } from "./charts";
import { InstCell } from "./cells";
import {
  aggregateDefaultChartTarget,
  aggregateVenueChartTarget,
  collisionReasonLabel,
  formatAggregateLiq,
  formatBasisPct,
  formatChangePct,
  formatDecimalFunding,
  formatFundingSpread,
  formatOiToTurnover,
  formatRefPrice,
  formatSharePct,
  fundingDir,
  orderCryptoScopes,
  panoramaColumnVisibility,
  panoramaVisibleColumnCount,
  sortAggregateRows,
  sumAggregateLiq24h,
  venueDisplayLabel,
  venueDisplayName,
  type CryptoAggregateSortKey,
} from "./cryptoAggregateModel";
import { Detail, openInstrumentInChart } from "./Detail";
import { compact, dir, num, pct } from "./format";
import { LeftColumn } from "./LeftColumn";
import { ListBlock, type SlotList, type SlotRow } from "./ListBlock";
import { MapView } from "./MapView";
import type { Go, Keys } from "./nav";
import { useBoardPoll, useContainerWidth } from "./polling";
import { isAbortError } from "./screenerModel";
import { safeExternalUrl, sanitizePlainText } from "./textSanitize";
import type {
  AvailableListItem,
  BoardEventRow,
  BoardInstrument,
  Breadth,
  CryptoAggregateLists,
  CryptoAggregateRow,
  CryptoCategoryRow,
  CryptoCollisionRow,
  CryptoGlobalStats,
  CryptoLsRatiosLeaderboard,
  CryptoScopeOption,
  MapGroup,
} from "./types";

export interface CryptoStart {
  pick?: string;
  scope?: "spot" | "perp" | "perp:all";
  scopeMenu?: boolean;
  mapSize?: "oi" | "turnover" | "cap";
  listsMenu?: boolean;
}

function translateCategory(name: string): string {
  switch (name) {
    case "Layer 1": return t("Layer 1");
    case "Layer 2": return t("Layer 2");
    case "DeFi": return t("DeFi");
    case "AI": return t("AI");
    case "Meme": return t("Meme");
    case "RWA": return t("RWA");
    case "Gaming": return t("Gaming");
    case "DePIN": return t("DePIN");
    case "Storage": return t("Storage");
    case "Exchange": return t("Exchange");
    case "DEX": return t("DEX");
    case "Privacy": return t("Privacy");
    case "Infrastructure": return t("Infrastructure");
    case "Liquid Staking": return t("Liquid Staking");
    case "Oracle": return t("Oracle");
    case "Zero Knowledge": return t("Zero Knowledge");
    case "Modular": return t("Modular");
    case "Restaking": return t("Restaking");
    case "Cross-Chain": return t("Cross-Chain");
    case "NFT": return t("NFT");
    case "Metaverse": return t("Metaverse");
    case "Payments": return t("Payments");
    case "Other": return t("Other");
    default: return name;
  }
}

export interface CryptoOverviewPayload {
  marketOpen?: boolean;
  errors?: Record<string, string>;
  activeScope?: string;
  scopes?: CryptoScopeOption[];
  benchmarks: BoardInstrument[];
  breadth: Breadth;
  mapGroups: MapGroup[];
  capMapGroups?: MapGroup[];
  oiMapGroups?: MapGroup[];
  categories?: CryptoCategoryRow[];
  globalStats?: CryptoGlobalStats | null;
  attribution?: string | null;
  movers: { gainers: BoardInstrument[]; losers: BoardInstrument[]; active: BoardInstrument[] };
  funding?: BoardInstrument[];
  openInterest?: BoardInstrument[];
  lsRatios?: CryptoLsRatiosLeaderboard;
  aggregateRows?: CryptoAggregateRow[];
  aggregateLists?: CryptoAggregateLists;
  collisions?: CryptoCollisionRow[];
  oiCoverage?: Record<string, string>;
  news?: BoardEventRow[];
  availableLists?: AvailableListItem[];
}

interface CryptoNewsReader {
  event: BoardEventRow;
  title: string;
  body: string;
  url: string | null;
  loading: boolean;
}

function formatNewsStamp(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(5, 10);
  const now = new Date();
  const sameDay =
    d.getFullYear() === now.getFullYear()
    && d.getMonth() === now.getMonth()
    && d.getDate() === now.getDate();
  const p = (n: number) => String(n).padStart(2, "0");
  return sameDay ? `${p(d.getHours())}:${p(d.getMinutes())}` : `${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

function AggregateCoinDetail({
  row,
  collisions,
  fundingUnit,
  onFundingUnitChange,
  onOpenDefaultChart,
  onOpenVenueChart,
  onClose,
}: {
  row: CryptoAggregateRow;
  collisions: CryptoCollisionRow[];
  fundingUnit: "8h" | "ann";
  onFundingUnitChange: (next: "8h" | "ann") => void;
  onOpenDefaultChart: () => void;
  onOpenVenueChart: (venueRow: NonNullable<CryptoAggregateRow["venues"]>[number]) => void;
  onClose: () => void;
}) {
  const fVal = fundingUnit === "ann" ? row.fundingAnnual : row.funding8h;
  const oiVol = formatOiToTurnover(row);
  const venues = row.venues ?? [];
  const hasLiq = row.liqTotal24hUsd != null && Number.isFinite(row.liqTotal24hUsd);
  const hasVenueLiq = venues.some(v => v.liq24hUsd != null && Number.isFinite(v.liq24hUsd));
  const collisionTip = collisions.length > 0
    ? collisions.map(c => `${venueDisplayName(c.venueId)}: ${collisionReasonLabel(c.reason)}`).join("\n")
    : undefined;

  return (
    <aside className="mkb-focus" data-place="inplace" aria-label={row.coin}>
      <div className="mkb-f-head">
        <h2>{row.coin}</h2>
        <span className="where">{t("All Exchanges · Perpetual")}</span>
        <TxButton size="sm" variant="quiet" title="Enter" /* i18n-ignore */ onClick={onOpenDefaultChart}>
          <TxIcon name="line-chart" /><span>{t("Chart")}</span>
        </TxButton>
        <TxIconButton size="sm" icon="close" label="Esc" onClick={onClose} /* i18n-ignore */ />
      </div>
      <div className="mkb-f-body">
        <div className="mkb-f-px">
          <span className="v mkb-num">{formatRefPrice(row.refPrice)}</span>
          <span className={`c mkb-num ${dir(row.change24hPct)}`}>{formatChangePct(row.change24hPct)}</span>
          <span className="t">USD</span>
        </div>
        <div className="mkb-f-crow mkb-cr-agg-unit-row">
          <span className="avg">{t("Weighted funding")}</span>
          <div className="mkb-f-mode">
            <TxSegmented
              size="sm"
              value={fundingUnit}
              onChange={next => onFundingUnitChange(next as "8h" | "ann")}
              options={[{ value: "8h", label: t("8h") }, { value: "ann", label: t("Annualized") }]}
            />
          </div>
        </div>
        <div className="mkb-f-stats" data-two="">
          <div title={row.oiCoin != null ? `${num(row.oiCoin, 2)} ${row.coin}` : undefined}>
            <span>{t("Total OI")}</span>
            <span className="mkb-num">{row.oiUsd != null ? `$${compact(row.oiUsd)}` : "—"}</span>
          </div>
          <div>
            <span>{fundingUnit === "ann" ? t("Funding (ann.)") : t("Funding (8h)")}</span>
            <span className={`mkb-num ${fundingDir(fVal, fundingUnit)}`}>{formatDecimalFunding(fVal, fundingUnit)}</span>
          </div>
          <div>
            <span>{fundingUnit === "ann" ? t("Funding spread (ann.)") : t("Funding spread (8h)")}</span>
            <span className="mkb-num">{formatFundingSpread(row.fundingSpread8h, fundingUnit)}</span>
          </div>
          <div title={oiVol.title}>
            <span>{t("OI / Vol")}</span>
            <span className="mkb-num">{oiVol.text}</span>
          </div>
          {oiVol.mcapText && (
            <div>
              <span>{t("OI / MCap")}</span>
              <span className="mkb-num">{oiVol.mcapText}</span>
            </div>
          )}
          {hasLiq && (
            <div>
              <span>{t("24h long liq.")}</span>
              <span className="mkb-num mkb-down">
                {row.liqLong24hUsd != null ? `$${compact(row.liqLong24hUsd)}` : "—"}
              </span>
            </div>
          )}
          {hasLiq && (
            <div>
              <span>{t("24h short liq.")}</span>
              <span className="mkb-num mkb-up">
                {row.liqShort24hUsd != null ? `$${compact(row.liqShort24hUsd)}` : "—"}
              </span>
            </div>
          )}
        </div>
        <div className="mkb-f-sec">
          <h3>
            {t("Exchange breakdown")}
            <span title={collisionTip}>
              {t("{n} exchanges", { n: venues.length })}
              {collisions.length > 0 ? ` · ${t("{n} excluded", { n: collisions.length })}` : ""}
            </span>
          </h3>
          {venues.length === 0 ? (
            <span className="mkb-asof">{t("No exchange data")}</span>
          ) : (
            <div className="mkb-cr-venue-wrap">
              <TxTable density="compact" className="mkb-cr-venue-tbl">
                <thead>
                  <tr>
                    <TxTh>{t("Exchange")}</TxTh>
                    <TxTh numeric>{t("OI & Share")}</TxTh>
                    <TxTh numeric>{t("Funding")}</TxTh>
                    <TxTh numeric>{hasVenueLiq ? t("24h Liq") : t("Basis")}</TxTh>
                  </tr>
                </thead>
                <tbody>
                  {venues.map(v => {
                    const basis = formatBasisPct(v.basisPct);
                    const fRate = fundingUnit === "ann" && v.funding8h != null ? v.funding8h * 3 * 365 : v.funding8h;
                    const shareStr = formatSharePct(v.oiShare);
                    const vLabel = venueDisplayLabel(v);
                    const clickable = Boolean(v.instrumentId || v.symbol);
                    const tipParts = [t("Open {venue} perpetual chart", { venue: vLabel })];
                    if (v.basisPct != null && Number.isFinite(v.basisPct)) tipParts.push(`${t("Basis")}: ${basis.text}`);
                    if (v.lsRatio != null && Number.isFinite(v.lsRatio)) tipParts.push(`${t("L/S")}: ${num(v.lsRatio, 2)}`);
                    if (v.liq24hUsd != null && Number.isFinite(v.liq24hUsd)) tipParts.push(`${t("24h Liq")}: $${compact(v.liq24hUsd)}`);
                    return (
                      <tr
                        key={v.venueId}
                        className="mkb-cr-venue-row"
                        data-unclickable={!clickable ? "true" : undefined}
                        onClick={() => { if (clickable) onOpenVenueChart(v); }}
                        title={tipParts.join(" · ")}
                      >
                        <TxTd className="mkb-cr-venue-name">{vLabel}</TxTd>
                        <TxTd numeric>
                          <span className="mkb-cr-oi-cell">
                            <span>{v.oiUsd != null ? `$${compact(v.oiUsd)}` : "—"}</span>
                            {shareStr && <span className="mkb-cr-sub">{shareStr}</span>}
                          </span>
                        </TxTd>
                        <TxTd numeric>
                          <span className="mkb-cr-oi-cell">
                            <span className={fundingDir(fRate, fundingUnit)}>{formatDecimalFunding(fRate, fundingUnit)}</span>
                            {v.lsRatio != null && Number.isFinite(v.lsRatio) && (
                              <span className="mkb-cr-sub">{`${t("L/S")} ${num(v.lsRatio, 2)}`}</span>
                            )}
                          </span>
                        </TxTd>
                        <TxTd numeric>
                          {hasVenueLiq ? (
                            <span className="mkb-cr-oi-cell">
                              <span className="q">{v.liq24hUsd != null ? `$${compact(v.liq24hUsd)}` : "—"}</span>
                              {v.basisPct != null && Number.isFinite(v.basisPct) && (
                                <span className={`mkb-cr-sub ${basis.cls}`}>{basis.text}</span>
                              )}
                            </span>
                          ) : (
                            <span className={basis.cls}>{basis.text}</span>
                          )}
                        </TxTd>
                      </tr>
                    );
                  })}
                </tbody>
              </TxTable>
            </div>
          )}
        </div>
      </div>
    </aside>
  );
}

export function CryptoPage({ keys, go, start, refreshNonce = 0, onSelectScreen, onSelectWatchlist }: {
  keys: Keys;
  go: Go;
  start: CryptoStart;
  refreshNonce?: number;
  onSelectScreen?: (id: string) => void;
  onSelectWatchlist?: (id: string) => void;
}) {
  const ctx = useContext(ModuleContextProvider);
  const [scopeId, setScopeId] = useState<string>(
    start.scope === "perp:all" ? "perp:all" : start.scope === "perp" ? "perp" : "",
  );
  const [perpAllView, setPerpAllView] = useState<"table" | "map">("table");
  const [size, setSize] = useState<"oi" | "turnover" | "cap">(start.mapSize ?? "turnover");
  const [fundingUnit, setFundingUnit] = useState<"8h" | "ann">("8h");
  const [aggSortKey, setAggSortKey] = useState<CryptoAggregateSortKey>("oiUsd");
  const [aggSortDir, setAggSortDir] = useState<1 | -1>(-1);
  const [data, setData] = useState<CryptoOverviewPayload | null>(null);
  const [loadingScope, setLoadingScope] = useState(true);
  const [loadErr, setLoadErr] = useState<string | null>(null);
  const [current, setCurrent] = useState(0);
  const [picked, setPicked] = useState<BoardInstrument | null>(null);
  const [pickedAggCoin, setPickedAggCoin] = useState<string | null>(null);
  const [reader, setReader] = useState<CryptoNewsReader | null>(null);
  const midPaneRef = useRef<HTMLElement>(null);
  const midWidth = useContainerWidth(midPaneRef, 900);
  const reqId = useRef(0);
  const bodyReqId = useRef(0);
  const loadedScopeRef = useRef<string | null>(null);
  const syncedScopeRef = useRef<string | null>(null);
  const prevRefreshNonceRef = useRef(refreshNonce);
  const inFlightRef = useRef(false);
  const abortRef = useRef<AbortController | null>(null);

  const scopes: CryptoScopeOption[] = data?.scopes ?? [];
  const orderedScopes = useMemo(() => orderCryptoScopes(scopes), [scopes]);
  const resolvedScopeId = (scopeId && scopeId.includes(":") ? scopeId : "") || data?.activeScope || orderedScopes[0]?.id || "spot:binance";
  const activeScope = orderedScopes.find(s => s.id === resolvedScopeId) ?? orderedScopes[0] ?? {
    id: resolvedScopeId,
    label: resolvedScopeId === "perp:all" ? t("All Exchanges · Perpetual") : scopeId === "perp" ? t("Perpetual") : t("Spot"),
    venue: resolvedScopeId.includes(":") ? resolvedScopeId.split(":")[1]! : "binance",
    marketType: scopeId === "perp" || resolvedScopeId.startsWith("perp:") ? "swap" as const : "spot" as const,
  };
  const isPerp = activeScope.marketType === "swap" || activeScope.id.startsWith("perp:");
  const isPerpAll = activeScope.id === "perp:all";

  const load = useCallback((force = false, background = false) => {
    if (!ctx) return;
    if (background && inFlightRef.current) return;
    abortRef.current?.abort();
    const ac = new AbortController();
    abortRef.current = ac;
    inFlightRef.current = true;
    const seq = ++reqId.current;
    if (loadedScopeRef.current !== scopeId) {
      setLoadingScope(true);
    }
    const params: Record<string, unknown> = { market: "crypto" };
    if (scopeId) params.scope = scopeId;
    if (force) params.force = true;
    void panelCall<CryptoOverviewPayload>(ctx, "board_overview", params, ac.signal).then(res => {
      if (reqId.current !== seq) return;
      const resolved = res.activeScope || scopeId;
      loadedScopeRef.current = resolved;
      setData(res);
      setLoadingScope(false);
      setLoadErr(null);
      if ((!scopeId || !scopeId.includes(":")) && res.activeScope && res.activeScope !== scopeId) {
        // Record resolved scope before syncing state so cold-start does not trigger a duplicate board_overview request.
        syncedScopeRef.current = res.activeScope;
        setScopeId(res.activeScope);
      }
    }).catch(err => {
      if (isAbortError(err)) return;
      if (reqId.current === seq) {
        setLoadingScope(false);
        setLoadErr(errorText(err));
      }
    }).finally(() => {
      if (reqId.current === seq) inFlightRef.current = false;
    });
  }, [ctx, scopeId]);

  const loading = loadingScope;

  useEffect(() => {
    const nonceChanged = prevRefreshNonceRef.current !== refreshNonce;
    prevRefreshNonceRef.current = refreshNonce;
    if (!nonceChanged && syncedScopeRef.current && syncedScopeRef.current === scopeId) {
      syncedScopeRef.current = null;
      return;
    }
    load(false);
    return () => {
      abortRef.current?.abort();
      inFlightRef.current = false;
    };
  }, [load, scopeId, refreshNonce]);
  useBoardPoll(() => load(false, true), 8000, Boolean(ctx));

  useEffect(() => {
    setPicked(null);
    setPickedAggCoin(null);
  }, [resolvedScopeId]);

  const aggregateRows = data?.aggregateRows ?? [];
  const sortedAggregateRows = useMemo(
    () => sortAggregateRows(aggregateRows, aggSortKey, aggSortDir, fundingUnit),
    [aggregateRows, aggSortKey, aggSortDir, fundingUnit],
  );
  const pickedAggRow = useMemo(
    () => (pickedAggCoin ? aggregateRows.find(r => r.coin === pickedAggCoin) ?? null : null),
    [aggregateRows, pickedAggCoin],
  );

  const openAggDefaultChart = useCallback((row: CryptoAggregateRow) => {
    const target = aggregateDefaultChartTarget(row);
    if (target) openInstrumentInChart(ctx, target);
  }, [ctx]);

  keys.current = event => {
    if (event.key === "Escape" && reader) { setReader(null); return true; }
    if (event.key === "Escape" && pickedAggCoin) { setPickedAggCoin(null); return true; }
    if (event.key === "Escape" && picked) { setPicked(null); return true; }
    if (event.key === "Enter" && isPerpAll && pickedAggRow) {
      openAggDefaultChart(pickedAggRow);
      return true;
    }
    if (event.key === "Enter" && picked) { openInstrumentInChart(ctx, picked); return true; }
    return false;
  };

  const openNews = async (ev: BoardEventRow) => {
    const seq = ++bodyReqId.current;
    const cleanTitle = sanitizePlainText(ev.title);
    const fallback = sanitizePlainText(ev.summary || ev.title, true);
    setReader({ event: ev, title: cleanTitle, body: fallback, url: ev.url ?? null, loading: true });
    if (!ctx) {
      setReader(prev => prev ? { ...prev, loading: false } : null);
      return;
    }
    try {
      const res = await createClient(ctx).read_event_body({ eventId: ev.id });
      if (bodyReqId.current !== seq) return;
      setReader({
        event: ev,
        title: sanitizePlainText(res.title) || cleanTitle,
        body: sanitizePlainText(res.body, true) || fallback,
        url: res.url ?? ev.url ?? null,
        loading: false,
      });
    } catch {
      if (bodyReqId.current !== seq) return;
      setReader({ event: ev, title: cleanTitle, body: fallback, url: ev.url ?? null, loading: false });
    }
  };

  const toggleAggSort = (nextKey: CryptoAggregateSortKey) => {
    if (aggSortKey === nextKey) {
      setAggSortDir(d => (d === -1 ? 1 : -1));
    } else {
      setAggSortKey(nextKey);
      setAggSortDir(nextKey === "coin" ? 1 : -1);
    }
  };

  const benchmarks = data?.benchmarks ?? [];
  const breadth = data?.breadth ?? { total: 0, up: 0, flat: 0, down: 0, buckets: [], edges: [], turnover: null };
  const mapGroups = data?.mapGroups ?? [];

  const saveBenchmarks = async (items: BoardInstrument[]) => {
    if (!ctx) return;
    await panelCall(ctx, "board_set_benchmarks", {
      market: "crypto",
      items: items.map(b => ({ symbol: b.symbol || b.code, name: b.name, code: b.code || b.symbol, market: b.market || "CR", dp: b.dp ?? 2 })),
    });
    load(false);
  };

  const hasOiMap = Boolean(data?.oiMapGroups?.length);
  const effectiveMapSize = size === "oi" && !hasOiMap ? "turnover" : size;
  const shownMapGroups = effectiveMapSize === "oi" && data?.oiMapGroups?.length
    ? data.oiMapGroups
    : effectiveMapSize === "cap" && data?.capMapGroups?.length
      ? data.capMapGroups
      : mapGroups;

  const cgCategories = data?.categories ?? [];
  const cgGlobal = data?.globalStats ?? null;
  const cryptoNews = data?.news ?? [];
  const attributionRaw = data?.attribution ?? cgGlobal?.attribution ?? null;
  const attribution = attributionRaw === "Data provided by CoinGecko" ? t("Data provided by CoinGecko") : attributionRaw;
  const errorsMap = data?.errors ?? {};
  const hasLeftData = benchmarks.length > 0 || breadth.total > 0;
  const leftErr = !hasLeftData ? loadErr : null;
  const mapErr = (isPerpAll && perpAllView === "table" ? aggregateRows.length === 0 : shownMapGroups.length === 0)
    ? (errorsMap.crypto || null)
    : null;
  const cgErr = cgCategories.length === 0 ? (errorsMap.coingecko || null) : null;
  const totalAggLiq24h = useMemo(() => (isPerpAll ? sumAggregateLiq24h(aggregateRows) : null), [isPerpAll, aggregateRows]);

  const head: [string, boolean?][] = [[t("Coin")], [t("Last"), true], [t("24h %"), true]];
  const fundingHead: [string, boolean?][] = [[t("Coin")], [t("Last"), true], [t("Funding (8h)"), true]];
  const oiHead: [string, boolean?][] = [[t("Coin")], [t("Last"), true], [t("Open interest"), true]];
  const lsHead: [string, boolean?][] = [[t("Coin")], [t("Last"), true], [t("L/S ratio"), true]];
  const aggSpreadHead: [string, boolean?][] = [
    [t("Coin")],
    [t("Last"), true],
    [fundingUnit === "ann" ? t("Spread (ann.)") : t("Spread (8h)"), true],
  ];
  const aggLevHead: [string, boolean?][] = [[t("Coin")], [t("Total OI"), true], [t("OI / Vol"), true]];
  const aggLiqHead: [string, boolean?][] = [[t("Coin")], [t("24h %"), true], [t("24h Liq"), true]];

  const toRow = (r: BoardInstrument): SlotRow => ({
    key: r.instrumentId || r.code,
    name: r.name,
    code: r.code,
    instrumentId: r.instrumentId,
    pct: r.pct,
    cells: [
      { content: <InstCell r={{ ...r, crypto: true }} /> },
      { content: r.last == null ? "—" : num(r.last, r.dp), numeric: true },
      { content: pct(r.pct), numeric: true, cls: dir(r.pct) },
    ],
  });

  const toFundingRow = (r: BoardInstrument): SlotRow => ({
    key: r.instrumentId || r.code,
    name: r.name,
    code: r.code,
    instrumentId: r.instrumentId,
    pct: r.pct,
    cells: [
      { content: <InstCell r={{ ...r, crypto: true }} /> },
      { content: r.last == null ? "—" : num(r.last, r.dp), numeric: true },
      { content: r.funding8h == null ? "—" : `${r.funding8h > 0 ? "+" : ""}${r.funding8h.toFixed(4)}%`, numeric: true, cls: dir(r.funding8h) },
    ],
  });

  const toOiRow = (r: BoardInstrument): SlotRow => ({
    key: r.instrumentId || r.code,
    name: r.name,
    code: r.code,
    instrumentId: r.instrumentId,
    pct: r.pct,
    cells: [
      { content: <InstCell r={{ ...r, crypto: true }} /> },
      { content: r.last == null ? "—" : num(r.last, r.dp), numeric: true },
      { content: r.oi == null ? "—" : `$${compact(r.oi)}`, numeric: true, cls: "q" },
    ],
  });

  const toLsRow = (r: BoardInstrument): SlotRow => ({
    key: r.instrumentId || r.code,
    name: r.name,
    code: r.code,
    instrumentId: r.instrumentId,
    pct: r.pct,
    cells: [
      { content: <InstCell r={{ ...r, crypto: true }} /> },
      { content: r.last == null ? "—" : num(r.last, r.dp), numeric: true },
      { content: r.lsRatio == null ? "—" : num(r.lsRatio, 2), numeric: true, cls: "q" },
    ],
  });

  const toAggOiRow = (r: CryptoAggregateRow): SlotRow => ({
    key: r.coin,
    name: r.coin,
    code: r.coin,
    instrumentId: r.defaultInstrumentId ?? null,
    pct: r.change24hPct ?? null,
    cells: [
      { content: <span className="mkb-inst" data-sym=""><b>{r.coin}</b></span> },
      { content: formatRefPrice(r.refPrice), numeric: true },
      { content: r.oiUsd == null ? "—" : `$${compact(r.oiUsd)}`, numeric: true, cls: "q" },
    ],
  });

  const toAggSpreadRow = (r: CryptoAggregateRow): SlotRow => ({
    key: r.coin,
    name: r.coin,
    code: r.coin,
    instrumentId: r.defaultInstrumentId ?? null,
    pct: r.change24hPct ?? null,
    cells: [
      { content: <span className="mkb-inst" data-sym=""><b>{r.coin}</b></span> },
      { content: formatRefPrice(r.refPrice), numeric: true },
      { content: formatFundingSpread(r.fundingSpread8h, fundingUnit), numeric: true, cls: "q" },
    ],
  });

  const toAggLevRow = (r: CryptoAggregateRow): SlotRow => ({
    key: r.coin,
    name: r.coin,
    code: r.coin,
    instrumentId: r.defaultInstrumentId ?? null,
    pct: r.change24hPct ?? null,
    cells: [
      { content: <span className="mkb-inst" data-sym=""><b>{r.coin}</b></span> },
      { content: r.oiUsd == null ? "—" : `$${compact(r.oiUsd)}`, numeric: true, cls: "q" },
      { content: formatOiToTurnover(r).text, numeric: true, cls: "q" },
    ],
  });

  const toAggLiqRow = (r: CryptoAggregateRow): SlotRow => ({
    key: r.coin,
    name: r.coin,
    code: r.coin,
    instrumentId: r.defaultInstrumentId ?? null,
    pct: r.change24hPct ?? null,
    cells: [
      { content: <span className="mkb-inst" data-sym=""><b>{r.coin}</b></span> },
      { content: pct(r.change24hPct), numeric: true, cls: dir(r.change24hPct) },
      { content: formatAggregateLiq(r).text, numeric: true, cls: "q" },
    ],
  });

  const aggLists = data?.aggregateLists;
  const lsRatios = data?.lsRatios;

  const lists: SlotList[] = isPerpAll ? [
    {
      id: "agg:top_oi",
      section: t("Lists"),
      label: t("Global OI"),
      tabs: [{ head: oiHead, rows: (aggLists?.topOi ?? []).slice(0, 8).map(toAggOiRow) }],
    },
    {
      id: "agg:funding_arb",
      section: t("Lists"),
      label: t("Funding arbitrage"),
      tabs: [{ head: aggSpreadHead, rows: (aggLists?.fundingArb ?? []).slice(0, 8).map(toAggSpreadRow) }],
    },
    {
      id: "agg:crowded_leverage",
      section: t("Lists"),
      label: t("Crowded leverage (OI/Vol)"),
      tabs: [{ head: aggLevHead, rows: (aggLists?.crowdedLeverage ?? []).slice(0, 8).map(toAggLevRow) }],
    },
    {
      id: "agg:top_liq",
      section: t("Lists"),
      label: t("24h liquidations"),
      tabs: [{ head: aggLiqHead, rows: (aggLists?.topLiquidations ?? []).slice(0, 8).map(toAggLiqRow) }],
    },
  ] : [
    {
      section: t("Lists"),
      label: t("Movers"),
      more: () => { if (onSelectScreen) onSelectScreen("preset:crypto_gainers"); else go({ area: "screener" }); },
      tabs: [
        { label: t("Gainers"), head, rows: (data?.movers.gainers ?? []).slice(0, 8).map(toRow) },
        { label: t("Losers"), head, rows: (data?.movers.losers ?? []).slice(0, 8).map(toRow) },
        { label: t("Most active"), head, rows: (data?.movers.active ?? []).slice(0, 8).map(toRow) },
      ],
    },
    ...(isPerp ? [
      {
        id: "preset:crypto_highest_funding",
        section: t("Lists"),
        label: t("Funding"),
        more: () => { if (onSelectScreen) onSelectScreen("preset:crypto_highest_funding"); else go({ area: "screener" }); },
        tabs: [{ head: fundingHead, rows: (data?.funding ?? []).slice(0, 8).map(toFundingRow) }],
      },
      {
        id: "preset:crypto_oi",
        section: t("Lists"),
        label: t("Open interest"),
        more: () => { if (onSelectScreen) onSelectScreen("preset:crypto_oi"); else go({ area: "screener" }); },
        tabs: [{ head: oiHead, rows: (data?.openInterest ?? []).slice(0, 8).map(toOiRow) }],
      },
      {
        id: "preset:crypto_crowded_longs",
        section: t("Lists"),
        label: t("Active perp L/S ratio"),
        more: () => { if (onSelectScreen) onSelectScreen("preset:crypto_crowded_longs"); else go({ area: "screener" }); },
        tabs: [
          { label: t("Crowded longs"), head: lsHead, rows: (lsRatios?.crowdedLongs ?? []).slice(0, 8).map(toLsRow) },
          { label: t("Crowded shorts"), head: lsHead, rows: (lsRatios?.crowdedShorts ?? []).slice(0, 8).map(toLsRow) },
        ],
      },
    ] : []),
  ];

  const openDynamic = (av: AvailableListItem) => {
    if (av.id.startsWith("wl-")) onSelectWatchlist?.(av.id);
    else if (av.id.startsWith("sc-") || av.id.startsWith("preset:")) onSelectScreen?.(av.id);
    else go({ area: "screener" });
  };

  const pickInst = (item: Partial<BoardInstrument> & { name: string; code?: string }) => {
    if (isPerpAll) {
      const coinKey = (item.code || item.name).replace(/^all:/i, "").toUpperCase();
      if (aggregateRows.some(r => r.coin === coinKey)) {
        setPickedAggCoin(coinKey);
        return;
      }
    }
    setPicked({
      instrumentId: item.instrumentId ?? null,
      symbol: item.symbol || item.code,
      code: item.code || item.name,
      name: item.name,
      market: "CR",
      venue: activeScope.venue,
      kind: isPerp ? "perp" : "spot",
      crypto: true,
      ccy: "USDT",
      dp: 2,
      last: item.last ?? null,
      pct: item.pct ?? null,
    });
  };

  const colsVis = panoramaColumnVisibility(midWidth, aggregateRows);
  const panoColCount = panoramaVisibleColumnCount(colsVis);
  const sortMark = (key: CryptoAggregateSortKey) => (aggSortKey === key ? (aggSortDir === -1 ? " ↓" : " ↑") : "");
  const allCollisions = data?.collisions ?? [];
  const pickedAggCollisions = useMemo(
    () => (pickedAggRow ? allCollisions.filter(c => c.coin === pickedAggRow.coin) : []),
    [allCollisions, pickedAggRow],
  );
  const allCollisionsTip = useMemo(
    () => (allCollisions.length > 0
      ? allCollisions.map(c => `${c.coin} (${venueDisplayName(c.venueId)}): ${collisionReasonLabel(c.reason)}`).join("\n")
      : undefined),
    [allCollisions],
  );

  const mapSizeOptions: Array<{ value: "oi" | "turnover" | "cap"; label: string }> = isPerp && hasOiMap
    ? [
        { value: "oi", label: t("OI") },
        { value: "turnover", label: t("Turnover") },
        { value: "cap", label: t("Mkt cap") },
      ]
    : [
        { value: "turnover", label: t("Turnover") },
        { value: "cap", label: t("Mkt cap") },
      ];

  const activeDetail = isPerpAll && pickedAggRow
    ? (
        <AggregateCoinDetail
          row={pickedAggRow}
          collisions={pickedAggCollisions}
          fundingUnit={fundingUnit}
          onFundingUnitChange={setFundingUnit}
          onOpenDefaultChart={() => openAggDefaultChart(pickedAggRow)}
          onOpenVenueChart={v => {
            const target = aggregateVenueChartTarget(pickedAggRow, v);
            if (target) openInstrumentInChart(ctx, target);
          }}
          onClose={() => setPickedAggCoin(null)}
        />
      )
    : picked
      ? <Detail place="inplace" r={picked} w={384} onClose={() => setPicked(null)} />
      : undefined;

  return <div className="mkb-o3">
    <section>
      {leftErr && <div className="mkb-err-bar">
        <span title={leftErr}>{leftErr}</span>
        <TxButton size="sm" variant="quiet" onClick={() => load(true)}><span>{t("Retry")}</span></TxButton>
      </div>}
      {cgGlobal && (cgGlobal.totalMarketCapUsd != null || cgGlobal.btcDominance != null) && (
        <div className="mkb-cg-bar">
          {cgGlobal.totalMarketCapUsd != null && (
            <span className="mkb-cg-cap">
              {t("Total cap")} <span className="mkb-num">${compact(cgGlobal.totalMarketCapUsd)}</span>
              {cgGlobal.marketCapChange24h != null && (
                <span className={`mkb-num ${dir(cgGlobal.marketCapChange24h)}`}>{pct(cgGlobal.marketCapChange24h, 2)}</span>
              )}
            </span>
          )}
          {cgGlobal.btcDominance != null && (
            <span>{t("BTC Dominance")} <span className="mkb-num">{cgGlobal.btcDominance.toFixed(1)}%</span></span>
          )}
        </div>
      )}
      <LeftColumn bench={benchmarks} chartH={140} current={current} onCurrent={setCurrent}
        benchTitle={t.c("market", "Crypto")} breadthTotal={breadth.total} onSaveBenchmarks={saveBenchmarks} loading={loading}
        detail={activeDetail}
        top={<>
          <span>{t("declining")} <span className="mkb-num mkb-down">{breadth.down}</span></span>
          <span>{t("advancing")} <span className="mkb-num mkb-up">{breadth.up}</span></span>
        </>}
        dist={breadth.buckets.length ? { buckets: breadth.buckets, edges: breadth.edges } : undefined}>
        <div className="mkb-line" data-foot="">
          <span title={t("24-hour rolling turnover on the selected exchange scope")}>
            {t("24h turnover")} <span className="mkb-num">{breadth.turnover != null && breadth.turnover > 0 ? `$${compact(breadth.turnover)}` : "—"}</span>
          </span>
          {totalAggLiq24h != null && (
            <span>
              {t("24h liquidations")} <span className="mkb-num">${compact(totalAggLiq24h)}</span>
            </span>
          )}
          {isPerpAll && allCollisions.length > 0 && (
            <span className="mkb-asof" title={allCollisionsTip}>
              {t("{n} excluded", { n: allCollisions.length })}
            </span>
          )}
          {attribution && <span className="mkb-cg-attr">{attribution}</span>}
        </div>
      </LeftColumn>
    </section>
    <section ref={midPaneRef}>
      <div className="mkb-h mkb-cr-head">
        {!isPerpAll && <h3>{t("Map")}</h3>}
        <TxMenu label={t("Scope")} items={orderedScopes.map((s, idx) => {
          const isSwap = s.marketType === "swap" || s.id.startsWith("perp:");
          const prevSwap = idx > 0 && (orderedScopes[idx - 1]!.marketType === "swap" || orderedScopes[idx - 1]!.id.startsWith("perp:"));
          return {
            id: s.id,
            label: s.label,
            group: idx === 0 || isSwap !== prevSwap ? (isSwap ? t("Perpetual") : t("Spot")) : undefined,
            checked: s.id === activeScope.id,
            onSelect: () => {
              if (s.id !== scopeId) setLoadingScope(true);
              setScopeId(s.id);
              setPicked(null);
              setPickedAggCoin(null);
              if (s.id === "perp:all") {
                setPerpAllView("table");
                setSize("oi");
              } else if (size === "oi" && !s.id.startsWith("perp:")) {
                setSize("turnover");
              }
            },
          };
        })} trigger={<TxButton size="sm"><span>{activeScope.label}</span><TxIcon name="chevron-down" /></TxButton>} />
        {isPerpAll ? (
          <>
            <TxSegmented
              size="sm"
              value={perpAllView}
              onChange={next => setPerpAllView(next as "table" | "map")}
              options={[
                { value: "table", label: t("Panorama") },
                { value: "map", label: t("Map") },
              ]}
            />
            {perpAllView === "map" && (
              <TxSegmented
                size="sm"
                value={effectiveMapSize}
                onChange={next => setSize(next as "oi" | "turnover" | "cap")}
                options={mapSizeOptions}
              />
            )}
            <div className="mkb-end">
              {perpAllView === "table" ? (
                <TxSegmented
                  size="sm"
                  value={fundingUnit}
                  onChange={next => setFundingUnit(next as "8h" | "ann")}
                  options={[{ value: "8h", label: t("8h") }, { value: "ann", label: t("Annualized") }]}
                />
              ) : (
                <Scale cap={10} />
              )}
            </div>
          </>
        ) : (
          <>
            <TxSegmented
              size="sm"
              value={effectiveMapSize}
              onChange={next => setSize(next as "oi" | "turnover" | "cap")}
              options={mapSizeOptions}
            />
            <div className="mkb-end"><Scale cap={10} /></div>
          </>
        )}
      </div>
      {mapErr && <div className="mkb-err-bar">
        <span title={mapErr}>{mapErr}</span>
        <TxButton size="sm" variant="quiet" onClick={() => load(true)}><span>{t("Retry")}</span></TxButton>
      </div>}
      {isPerpAll && perpAllView === "table" ? (
        <div className="mkb-scroll mkb-cr-pano-wrap">
          <TxTable density="compact" stickyHead className="mkb-cr-pano">
            <thead>
              <tr>
                <TxTh
                  className="mkb-cr-sort"
                  aria-sort={aggSortKey === "coin" ? (aggSortDir === -1 ? "descending" : "ascending") : "none"}
                  onClick={() => toggleAggSort("coin")}
                >
                  {t("Coin")}{sortMark("coin")}
                </TxTh>
                <TxTh
                  numeric
                  className="mkb-cr-sort"
                  aria-sort={aggSortKey === "change24hPct" ? (aggSortDir === -1 ? "descending" : "ascending") : "none"}
                  onClick={() => toggleAggSort("change24hPct")}
                >
                  {t("Last / 24h%")}{sortMark("change24hPct")}
                </TxTh>
                <TxTh
                  numeric
                  className="mkb-cr-sort"
                  aria-sort={aggSortKey === "oiUsd" ? (aggSortDir === -1 ? "descending" : "ascending") : "none"}
                  onClick={() => toggleAggSort("oiUsd")}
                >
                  {t("Total OI")}{sortMark("oiUsd")}
                </TxTh>
                {colsVis.oiChange24h && (
                  <TxTh
                    numeric
                    className="mkb-cr-sort"
                    aria-sort={aggSortKey === "oiChange24hPct" ? (aggSortDir === -1 ? "descending" : "ascending") : "none"}
                    onClick={() => toggleAggSort("oiChange24hPct")}
                  >
                    {t("ΔOI 24h%")}{sortMark("oiChange24hPct")}
                  </TxTh>
                )}
                {colsVis.oiToTurnover && (
                  <TxTh
                    numeric
                    className="mkb-cr-sort"
                    aria-sort={aggSortKey === "oiToTurnover" ? (aggSortDir === -1 ? "descending" : "ascending") : "none"}
                    onClick={() => toggleAggSort("oiToTurnover")}
                  >
                    {t("OI / Vol")}{sortMark("oiToTurnover")}
                  </TxTh>
                )}
                <TxTh
                  numeric
                  className="mkb-cr-sort"
                  aria-sort={aggSortKey === "funding" ? (aggSortDir === -1 ? "descending" : "ascending") : "none"}
                  onClick={() => toggleAggSort("funding")}
                >
                  {fundingUnit === "ann" ? t("Weighted Funding (ann.)") : t("Weighted Funding")}{sortMark("funding")}
                </TxTh>
                {colsVis.fundingSpread && (
                  <TxTh
                    numeric
                    className="mkb-cr-sort"
                    aria-sort={aggSortKey === "fundingSpread8h" ? (aggSortDir === -1 ? "descending" : "ascending") : "none"}
                    onClick={() => toggleAggSort("fundingSpread8h")}
                  >
                    {fundingUnit === "ann" ? t("Funding spread (ann.)") : t("Funding spread")}{sortMark("fundingSpread8h")}
                  </TxTh>
                )}
                {colsVis.liq24h && (
                  <TxTh
                    numeric
                    className="mkb-cr-sort"
                    aria-sort={aggSortKey === "liqTotal24hUsd" ? (aggSortDir === -1 ? "descending" : "ascending") : "none"}
                    onClick={() => toggleAggSort("liqTotal24hUsd")}
                  >
                    {t("24h Liquidations")}{sortMark("liqTotal24hUsd")}
                  </TxTh>
                )}
              </tr>
            </thead>
            <tbody>
              {sortedAggregateRows.length === 0 ? (
                <tr>
                  <TxTd colSpan={panoColCount} className="mkb-asof">{loading ? t("Loading…") : t("No perpetual snapshots yet")}</TxTd>
                </tr>
              ) : sortedAggregateRows.map(row => {
                const fVal = fundingUnit === "ann" ? row.fundingAnnual : row.funding8h;
                const oiVol = formatOiToTurnover(row);
                const liqInfo = formatAggregateLiq(row);
                const selected = pickedAggCoin === row.coin;
                return (
                  <tr
                    key={row.coin}
                    data-selected={selected ? "true" : undefined}
                    onClick={() => setPickedAggCoin(row.coin)}
                    onDoubleClick={() => openAggDefaultChart(row)}
                  >
                    <TxTd>
                      <span className="mkb-inst" data-sym="">
                        <b>{row.coin}</b>
                        {row.venues && row.venues.length > 0 && (
                          <span className="mkb-inst-code">{row.venues.length}</span>
                        )}
                      </span>
                    </TxTd>
                    <TxTd numeric>
                      <span className="mkb-cr-px-cell">
                        <span>{formatRefPrice(row.refPrice)}</span>
                        <span className={dir(row.change24hPct)}>{pct(row.change24hPct)}</span>
                      </span>
                    </TxTd>
                    <TxTd numeric className="q" title={row.oiCoin != null ? `${num(row.oiCoin, 2)} ${row.coin}` : undefined}>
                      {row.oiUsd != null ? `$${compact(row.oiUsd)}` : "—"}
                    </TxTd>
                    {colsVis.oiChange24h && (
                      <TxTd numeric className={dir(row.oiChange24hPct)}>
                        {row.oiChange24hPct != null ? pct(row.oiChange24hPct) : "—"}
                      </TxTd>
                    )}
                    {colsVis.oiToTurnover && (
                      <TxTd numeric className="q" title={oiVol.title}>
                        {oiVol.text}
                      </TxTd>
                    )}
                    <TxTd numeric className={fundingDir(fVal, fundingUnit)}>
                      {formatDecimalFunding(fVal, fundingUnit)}
                    </TxTd>
                    {colsVis.fundingSpread && (
                      <TxTd numeric className="q">
                        {formatFundingSpread(row.fundingSpread8h, fundingUnit)}
                      </TxTd>
                    )}
                    {colsVis.liq24h && (
                      <TxTd numeric className="q" title={liqInfo.title}>
                        {liqInfo.text}
                      </TxTd>
                    )}
                  </tr>
                );
              })}
            </tbody>
          </TxTable>
        </div>
      ) : (
        <MapView key={effectiveMapSize + activeScope.id} groups={shownMapGroups} cap={10} latin loading={loading}
          picked={isPerpAll ? pickedAggCoin : (picked?.code ?? picked?.name ?? null)}
          onPick={stock => pickInst({ name: stock.name, code: stock.code, instrumentId: stock.instrumentId, pct: stock.pct })} />
      )}
    </section>
    <section>
      <ListBlock cls="" loading={loading} picked={isPerpAll ? pickedAggCoin : (picked?.code ?? picked?.name ?? null)}
        onPick={r => pickInst({ name: r.name, code: r.code, instrumentId: r.instrumentId, pct: r.pct })}
        lists={lists} availableLists={isPerpAll ? undefined : data?.availableLists} rowBuilder={toRow} dynamicHead={head} onOpenDynamic={openDynamic} />
      <div className="mkb-rule" />
      <div className="mkb-h">
        <h3>{t("Crypto news")}</h3>
        <div className="mkb-end">
          <TxButton size="sm" variant="quiet" className="mkb-all" onClick={() => go({ area: "events", eventsMarket: "CR" })}>
            <span>{t("All")}</span>
          </TxButton>
        </div>
      </div>
      <div className="mkb-cr-news">
        {cryptoNews.length === 0 ? (
          <span className="mkb-asof">{loading ? t("Loading…") : t("No crypto news stored yet")}</span>
        ) : (
          <div className="mkb-f-news">
            {cryptoNews.map(ev => {
              const cleanTitle = sanitizePlainText(ev.title);
              return <Fragment key={ev.id}>
                <span className="mkb-num">{formatNewsStamp(ev.time)}</span>
                <span className="mkb-cr-news-title" title={cleanTitle} role="button" tabIndex={0}
                  onClick={() => void openNews(ev)}
                  onKeyDown={e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); void openNews(ev); } }}>
                  {cleanTitle}
                </span>
              </Fragment>;
            })}
          </div>
        )}
      </div>
      <div className="mkb-rule" />
      <div className="mkb-h">
        <h3>{t("Categories")}</h3>
        {attribution && <div className="mkb-end"><span className="mkb-asof">{attribution}</span></div>}
      </div>
      {cgErr && <div className="mkb-err-bar">
        <span title={cgErr}>{cgErr}</span>
        <TxButton size="sm" variant="quiet" onClick={() => load(true)}><span>{t("Retry")}</span></TxButton>
      </div>}
      <div className="mkb-sectors">
        <TxTable className="mkb-side mkb-cat-tbl" stickyHead>
          <thead><tr><TxTh>{t("Category")}</TxTh><TxTh numeric>{t("24h %")}</TxTh><TxTh numeric>{t("Mkt cap")}</TxTh></tr></thead>
          <tbody>
            {cgCategories.length === 0 ? (
              <tr><TxTd colSpan={3} className="mkb-asof">{loading ? t("Loading…") : t("None stored")}</TxTd></tr>
            ) : cgCategories.map(cat => {
              const catLabel = translateCategory(cat.name);
              return <tr key={cat.id}>
                <TxTd title={catLabel}>{catLabel}</TxTd>
                <TxTd numeric className={dir(cat.change24h)}>{pct(cat.change24h)}</TxTd>
                <TxTd numeric className="q">{cat.marketCap != null ? `$${compact(cat.marketCap)}` : "—"}</TxTd>
              </tr>;
            })}
          </tbody>
        </TxTable>
      </div>
    </section>
    {reader && <>
      <div className="mkb-drawer-scrim" onClick={() => setReader(null)} />
      <aside className="mkb-focus" data-place="drawer" role="dialog" aria-label={reader.title}>
        <div className="mkb-f-head">
          <h2>{t("Crypto news")}</h2>
          <span className="where mkb-num">{formatNewsStamp(reader.event.time)}</span>
          {(() => {
            const safeUrl = safeExternalUrl(reader.url);
            return safeUrl ? (
              <a className="mkb-asof mkb-cr-ext" href={safeUrl} target="_blank" rel="noopener noreferrer">
                {t("Original link")}
              </a>
            ) : null;
          })()}
          <TxIconButton size="sm" icon="close" label={t("Close")} onClick={() => setReader(null)} />
        </div>
        <div className="mkb-f-body mkb-cr-reader-body">
          <h4>{reader.title}</h4>
          {reader.loading ? (
            <span className="mkb-asof">{t("Loading…")}</span>
          ) : (
            reader.body.split(/\n{2,}/).filter(Boolean).map((para, i) => <p key={i}>{para}</p>)
          )}
        </div>
      </aside>
    </>}
  </div>;
}
