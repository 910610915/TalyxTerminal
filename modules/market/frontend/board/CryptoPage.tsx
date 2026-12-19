/* Markets · Crypto: dynamic enabled-exchange Spot / Perpetual scopes, 24/7 live polling,
   CoinGecko global market cap & BTC dominance bar, Turnover | Mkt cap treemap, and mainstream Categories. */
import { Fragment, useCallback, useContext, useEffect, useRef, useState } from "react";
import { ModuleContextProvider, TxButton, TxIcon, TxIconButton, TxMenu, TxSegmented, TxTable, TxTd, TxTh } from "@talyx/sdk";
import { createClient } from "../../public/ts/types";
import { t } from "../i18n";
import { errorText, panelCall } from "../panel/data";
import { Scale } from "./charts";
import { InstCell } from "./cells";
import { Detail, openInstrumentInChart } from "./Detail";
import { compact, dir, num, pct } from "./format";
import { LeftColumn } from "./LeftColumn";
import { ListBlock, type SlotList, type SlotRow } from "./ListBlock";
import { MapView } from "./MapView";
import type { Go, Keys } from "./nav";
import { useBoardPoll } from "./polling";
import { isAbortError } from "./screenerModel";
import { safeExternalUrl, sanitizePlainText } from "./textSanitize";
import type {
  AvailableListItem, BoardEventRow, BoardInstrument, Breadth, CryptoCategoryRow, CryptoGlobalStats, CryptoScopeOption, MapGroup,
} from "./types";

export interface CryptoStart { pick?: string; scope?: "spot" | "perp"; scopeMenu?: boolean; mapSize?: "turnover" | "cap"; listsMenu?: boolean }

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

interface CryptoOverviewPayload {
  marketOpen?: boolean;
  errors?: Record<string, string>;
  activeScope?: string;
  scopes?: CryptoScopeOption[];
  benchmarks: BoardInstrument[];
  breadth: Breadth;
  mapGroups: MapGroup[];
  capMapGroups?: MapGroup[];
  categories?: CryptoCategoryRow[];
  globalStats?: CryptoGlobalStats | null;
  attribution?: string | null;
  movers: { gainers: BoardInstrument[]; losers: BoardInstrument[]; active: BoardInstrument[] };
  funding?: BoardInstrument[];
  openInterest?: BoardInstrument[];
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

export function CryptoPage({ keys, go, start, refreshNonce = 0, onSelectScreen, onSelectWatchlist }: {
  keys: Keys;
  go: Go;
  start: CryptoStart;
  refreshNonce?: number;
  onSelectScreen?: (id: string) => void;
  onSelectWatchlist?: (id: string) => void;
}) {
  const ctx = useContext(ModuleContextProvider);
  const [scopeId, setScopeId] = useState<string>(start.scope === "perp" ? "perp" : "");
  const [size, setSize] = useState<"turnover" | "cap">(start.mapSize ?? "turnover");
  const [data, setData] = useState<CryptoOverviewPayload | null>(null);
  const [loadingScope, setLoadingScope] = useState(true);
  const [loadErr, setLoadErr] = useState<string | null>(null);
  const [current, setCurrent] = useState(0);
  const [picked, setPicked] = useState<BoardInstrument | null>(null);
  const [reader, setReader] = useState<CryptoNewsReader | null>(null);
  const reqId = useRef(0);
  const bodyReqId = useRef(0);
  const loadedScopeRef = useRef<string | null>(null);
  const syncedScopeRef = useRef<string | null>(null);
  const prevRefreshNonceRef = useRef(refreshNonce);
  const inFlightRef = useRef(false);
  const abortRef = useRef<AbortController | null>(null);

  const scopes: CryptoScopeOption[] = data?.scopes ?? [];
  const orderedScopes = [
    ...scopes.filter(s => s.marketType !== "swap" && !s.id.startsWith("perp:")),
    ...scopes.filter(s => s.marketType === "swap" || s.id.startsWith("perp:")),
  ];
  const resolvedScopeId = (scopeId && scopeId.includes(":") ? scopeId : "") || data?.activeScope || orderedScopes[0]?.id || "spot:binance";
  const activeScope = orderedScopes.find(s => s.id === resolvedScopeId) ?? orderedScopes[0] ?? {
    id: resolvedScopeId,
    label: scopeId === "perp" ? t("Perpetual") : t("Spot"),
    venue: resolvedScopeId.includes(":") ? resolvedScopeId.split(":")[1] : "binance",
    marketType: scopeId === "perp" || resolvedScopeId.startsWith("perp:") ? "swap" as const : "spot" as const,
  };
  const isPerp = activeScope.marketType === "swap" || activeScope.id.startsWith("perp:");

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

  keys.current = event => {
    if (event.key === "Escape" && reader) { setReader(null); return true; }
    if (event.key === "Escape" && picked) { setPicked(null); return true; }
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
  const shownMapGroups = size === "cap" && data?.capMapGroups?.length ? data.capMapGroups : mapGroups;
  const cgCategories = data?.categories ?? [];
  const cgGlobal = data?.globalStats ?? null;
  const cryptoNews = data?.news ?? [];
  const attributionRaw = data?.attribution ?? cgGlobal?.attribution ?? null;
  const attribution = attributionRaw === "Data provided by CoinGecko" ? t("Data provided by CoinGecko") : attributionRaw;
  const errorsMap = data?.errors ?? {};
  const hasLeftData = benchmarks.length > 0 || breadth.total > 0;
  const leftErr = !hasLeftData ? loadErr : null;
  const mapErr = shownMapGroups.length === 0 ? (errorsMap.crypto || null) : null;
  const cgErr = cgCategories.length === 0 ? (errorsMap.coingecko || null) : null;
  const head: [string, boolean?][] = [[t("Coin")], [t("Last"), true], [t("24h %"), true]];
  const fundingHead: [string, boolean?][] = [[t("Coin")], [t("Last"), true], [t("Funding (8h)"), true]];
  const oiHead: [string, boolean?][] = [[t("Coin")], [t("Last"), true], [t("Open interest"), true]];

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

  const lists: SlotList[] = [
    {
      section: t("Lists"),
      label: t("Movers"),
      more: () => go({ area: "screener" }),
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
        more: () => { onSelectScreen?.("preset:crypto_highest_funding"); },
        tabs: [{ head: fundingHead, rows: (data?.funding ?? []).slice(0, 8).map(toFundingRow) }],
      },
      {
        id: "preset:crypto_oi",
        section: t("Lists"),
        label: t("Open interest"),
        more: () => { onSelectScreen?.("preset:crypto_oi"); },
        tabs: [{ head: oiHead, rows: (data?.openInterest ?? []).slice(0, 8).map(toOiRow) }],
      },
    ] : []),
  ];

  const openDynamic = (av: AvailableListItem) => {
    if (av.id.startsWith("wl-")) onSelectWatchlist?.(av.id);
    else if (av.id.startsWith("sc-") || av.id.startsWith("preset:")) onSelectScreen?.(av.id);
    else go({ area: "screener" });
  };

  const pickInst = (item: Partial<BoardInstrument> & { name: string; code?: string }) => {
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
        detail={picked && <Detail place="inplace" r={picked} w={384} onClose={() => setPicked(null)} />}
        top={<>
          <span>{t("declining")} <span className="mkb-num mkb-down">{breadth.down}</span></span>
          <span>{t("advancing")} <span className="mkb-num mkb-up">{breadth.up}</span></span>
        </>}
        dist={breadth.buckets.length ? { buckets: breadth.buckets, edges: breadth.edges } : undefined}>
        <div className="mkb-line" data-foot="">
          <span title={t("24-hour rolling turnover on the selected exchange scope")}>{t("24h turnover")} <span className="mkb-num">{breadth.turnover != null && breadth.turnover > 0 ? `$${compact(breadth.turnover)}` : "—"}</span></span>
          {attribution && <span className="mkb-cg-attr">{attribution}</span>}
        </div>
      </LeftColumn>
    </section>
    <section>
      <div className="mkb-h"><h3>{t("Map")}</h3>
        <TxMenu label={t("Scope")} items={orderedScopes.map((s, idx) => {
          const isSwap = s.marketType === "swap" || s.id.startsWith("perp:");
          const prevSwap = idx > 0 && (orderedScopes[idx - 1].marketType === "swap" || orderedScopes[idx - 1].id.startsWith("perp:"));
          return {
            id: s.id,
            label: s.label,
            group: idx === 0 || isSwap !== prevSwap ? (isSwap ? t("Perpetual") : t("Spot")) : undefined,
            checked: s.id === activeScope.id,
            onSelect: () => {
              if (s.id !== scopeId) setLoadingScope(true);
              setScopeId(s.id);
              setPicked(null);
            },
          };
        })} trigger={<TxButton size="sm"><span>{activeScope.label}</span><TxIcon name="chevron-down" /></TxButton>} />
        <TxSegmented size="sm" value={size} onChange={setSize} options={[{ value: "turnover", label: t("Turnover") }, { value: "cap", label: t("Mkt cap") }]} />
        <div className="mkb-end"><Scale cap={10} /></div>
      </div>
      {mapErr && <div className="mkb-err-bar">
        <span title={mapErr}>{mapErr}</span>
        <TxButton size="sm" variant="quiet" onClick={() => load(true)}><span>{t("Retry")}</span></TxButton>
      </div>}
      <MapView key={size + activeScope.id} groups={shownMapGroups} cap={10} latin loading={loading} picked={picked?.code ?? picked?.name ?? null}
        onPick={stock => pickInst({ name: stock.name, code: stock.code, instrumentId: stock.instrumentId, pct: stock.pct })} />
    </section>
    <section>
      <ListBlock cls="" loading={loading} picked={picked?.code ?? picked?.name ?? null}
        onPick={r => pickInst({ name: r.name, code: r.code, instrumentId: r.instrumentId, pct: r.pct })}
        lists={lists} availableLists={data?.availableLists} rowBuilder={toRow} dynamicHead={head} onOpenDynamic={openDynamic} />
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
