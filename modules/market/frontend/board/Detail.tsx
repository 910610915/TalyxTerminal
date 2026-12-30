import { usePanelBack } from "@talyx/sdk";
/* Shared Detail pane across all Market board pages: intraday/daily K toggle, category-specific stats & lower half
   (stocks: single-quarter/cumulative financials + filings; perp: 8h/annualized funding + OI + exchange notices;
   index/FX: both intraday and daily K). Selecting a row NEVER auto-switches Chart; clicking Chart or pressing Enter
   calls platform.panels.openTarget("instrument:...") so the most recently active unlocked Chart receives it. */
import { StockIntelligence } from "../Intelligence";
import { createContext, Fragment, useContext, useEffect, useRef, useState } from "react";
import { ModuleContextProvider, TxButton, TxIcon, TxIconButton, TxSegmented, TxSkeleton, type ModuleContext } from "@talyx/sdk";
import { createClient } from "../../public/ts/types";
import { t } from "../i18n";
import { panelCall } from "../panel/data";
import { Daily, Intraday } from "./charts";
import { buildChartObjectId, type PriceBasisOption } from "./dataPanelShared";
import { closed, closedLabel, halted, sessionOf } from "./day";
import { compact, dir, fmtPrice, num, pct, priceDp, signed } from "./format";
import { safeExternalUrl, sanitizePlainText } from "./textSanitize";
import { isCryptoDerivativeSymbol } from "./screenerModel";
import type { BoardCandle, BoardInstrument, FilingLinkRow, FinancialSummaryRow, InstrumentKind, IntradayPoint } from "./types";

export const kindOf = (r: BoardInstrument): InstrumentKind => {
  if (r.kind) return r.kind;
  const mt = String(r.marketType ?? "").toLowerCase();
  if (mt === "swap" || mt === "perpetual" || mt === "perp") return "perp";
  if (mt === "spot" && (r.crypto || r.market === "CR")) return "spot";
  const ac = String(r.assetClass ?? "").toLowerCase();
  if (ac === "index") return "index";
  if (ac === "fx" || ac === "forex" || ac === "precious_metal" || ac === "commodity" || ac === "rate" || r.market === "FX") return "fx";
  if (r.crypto || r.market === "CR") {
    return isCryptoDerivativeSymbol(r.symbol || r.code || "") ? "perp" : "spot";
  }
  return "equity";
};

/** Whether an instrument genuinely supports crypto derivative price bases (`last` / `mark` / `index`).
    Excludes Yahoo futures (`=F`) and spot tokens whose name/ticker happens to contain `"swap"`. */
export function supportsMultiPriceBasis(r: BoardInstrument): boolean {
  if (typeof r.supportsPriceBasis === "boolean") return r.supportsPriceBasis;
  const mt = String(r.marketType ?? "").toLowerCase();
  if (mt) {
    const isCryptoVenue = Boolean(r.crypto || r.market === "CR");
    return isCryptoVenue && (mt === "swap" || mt === "perpetual" || mt === "perp" || mt === "future");
  }
  return kindOf(r) === "perp";
}

export const bp = (v: number) => (v > 0 ? "+" : v < 0 ? "−" : "") + Math.abs(v).toFixed(1) + "bp";

export const price = (r: BoardInstrument) => {
  if (r.last == null || !Number.isFinite(r.last)) return "—";
  return (r.big ? compact(r.last) : fmtPrice(r.last, r.dp)) + (r.unit || "");
};

function persistentInstrumentId(id: string | null | undefined): string | null {
  if (!id || id.startsWith("live-")) return null;
  return id;
}

export function openInstrumentInChart(ctx: ModuleContext | null, r: BoardInstrument, priceBasis?: PriceBasisOption): void {
  if (!ctx) return;
  const persistedId = persistentInstrumentId(r.instrumentId);
  let target = persistedId || r.symbol || r.code;
  if (!target) return;
  if (!persistedId && !target.includes(":")) {
    if (r.venue && (r.crypto || r.market === "CR" || r.market === "FX")) {
      target = `${r.venue}:${target}`;
    } else if (r.market === "FX" && !target.endsWith("=X")) {
      target = `FX:${target}`;
    }
  }
  const multiBasis = supportsMultiPriceBasis(r);
  const effectiveBasis = priceBasis && (priceBasis !== "last" || multiBasis) ? priceBasis : undefined;
  void ctx.platform.panels.openTarget({
    module: "chart",
    panelType: "main",
    objectId: buildChartObjectId(target, effectiveBasis),
  });
}

export interface BoardDetailModeValue {
  mode: "1D" | "D";
  setMode: (next: "1D" | "D") => void;
}

export const BoardDetailModeContext = createContext<BoardDetailModeValue | null>(null);

export interface ResolvedDetailQuote {
  last: number | null;
  prev: number | null;
  chg: number | null;
  pct: number | null;
}

/**
 * Resolve ``(last, prev, chg, pct)`` as a single coherent quote tuple so a partial row stub
 * (e.g. Map click with ``pct`` only) never mixes an adjusted change % from one source with an
 * unadjusted prior close from another (such as CN/HK ex-dividend days).
 */
export function resolveDetailQuote(
  row: Pick<BoardInstrument, "last" | "prev" | "chg" | "pct">,
  loadedInst: Pick<BoardInstrument, "last" | "prev" | "chg" | "pct"> | null,
): ResolvedDetailQuote {
  const rowLast = row.last ?? null;
  const rowPrev = row.prev ?? null;
  const rowChg = row.chg ?? null;
  const rowPct = row.pct ?? null;

  if (rowLast != null && rowPrev != null && rowPrev > 0) {
    return {
      last: rowLast,
      prev: rowPrev,
      chg: rowChg ?? (rowLast - rowPrev),
      pct: rowPct ?? (((rowLast / rowPrev) - 1) * 100),
    };
  }

  const loadedLast = loadedInst?.last ?? null;
  const loadedPrev = loadedInst?.prev ?? null;
  const loadedChg = loadedInst?.chg ?? null;
  const loadedPct = loadedInst?.pct ?? null;

  if (loadedLast != null) {
    if (rowLast == null) {
      return {
        last: loadedLast,
        prev: loadedPrev,
        chg: loadedChg ?? (loadedPrev != null ? loadedLast - loadedPrev : null),
        pct: loadedPct ?? (loadedPrev != null && loadedPrev > 0 ? ((loadedLast / loadedPrev) - 1) * 100 : null),
      };
    }
    if (loadedPrev != null && loadedPrev > 0) {
      const impliedPct = ((rowLast / loadedPrev) - 1) * 100;
      if (rowPct == null || Math.abs(impliedPct - rowPct) <= 0.25) {
        return {
          last: rowLast,
          prev: loadedPrev,
          chg: rowLast - loadedPrev,
          pct: impliedPct,
        };
      }
      return {
        last: loadedLast,
        prev: loadedPrev,
        chg: loadedChg ?? (loadedLast - loadedPrev),
        pct: loadedPct ?? (((loadedLast / loadedPrev) - 1) * 100),
      };
    }
    return {
      last: rowLast,
      prev: null,
      chg: rowChg ?? loadedChg,
      pct: rowPct ?? loadedPct,
    };
  }

  return {
    last: rowLast,
    prev: rowPrev,
    chg: rowChg ?? (rowLast != null && rowPrev != null ? rowLast - rowPrev : null),
    pct: rowPct ?? (rowLast != null && rowPrev != null && rowPrev > 0 ? ((rowLast / rowPrev) - 1) * 100 : null),
  };
}

interface DetailPayload {
  found: boolean;
  instrument: BoardInstrument | null;
  daily: BoardCandle[];
  intraday: IntradayPoint[];
  financials: FinancialSummaryRow[];
  filings: FilingLinkRow[];
}

export interface PerpExtraStatItem {
  key: string;
  label: string;
  value: string;
  cls?: string;
  title?: string;
}

/** Build honest perpetual derivative stats: basis %, supported ratios (omitting unsupported),
    honest 24h vs partial recorded liquidations (never faking 24h), and global OI share. */
export function buildPerpExtraStats(item: BoardInstrument): PerpExtraStatItem[] {
  const out: PerpExtraStatItem[] = [];
  if (item.basisPct != null && Number.isFinite(item.basisPct)) {
    const b = item.basisPct;
    out.push({
      key: "basis",
      label: t("Basis"),
      value: `${b > 0 ? "+" : b < 0 ? "−" : ""}${Math.abs(b).toFixed(4)}%`,
      cls: dir(b),
      title: t("Perpetual mark price premium over index price"),
    });
  }
  const ratios = item.ratios ?? {};
  const ratioSpecs: Array<[string, number | null | undefined, string]> = [
    ["ls_acct", ratios.longShortAccountRatio ?? item.longShortAccountRatio ?? item.lsRatio, t("L/S account ratio")],
    ["tt_pos", ratios.topTraderPositionRatio ?? item.topTraderPositionRatio, t("Top trader pos.")],
    ["taker", ratios.takerVolumeRatio ?? item.takerVolumeRatio, t("Taker buy/sell")],
    ["tt_acct", ratios.topTraderAccountRatio ?? item.topTraderAccountRatio, t("Top trader acct.")],
  ];
  for (const [key, val, label] of ratioSpecs) {
    if (val != null && Number.isFinite(val)) {
      out.push({ key, label, value: num(val, 2) });
    }
  }
  if (item.liq24hUsd != null && Number.isFinite(item.liq24hUsd)) {
    const longTip = item.liqLong24hUsd != null ? `${t("Long")}: $${compact(item.liqLong24hUsd)}` : "";
    const shortTip = item.liqShort24hUsd != null ? `${t("Short")}: $${compact(item.liqShort24hUsd)}` : "";
    const tip = [longTip, shortTip].filter(Boolean).join(" · ") || undefined;
    out.push({
      key: "liq24h",
      label: t("24h liquidations"),
      value: `$${compact(item.liq24hUsd)}`,
      title: tip,
    });
  } else if (
    item.liqPartialHours != null
    && Number.isFinite(item.liqPartialHours)
    && item.liqPartialHours > 0
    && item.liqPartialUsd != null
    && Number.isFinite(item.liqPartialUsd)
  ) {
    const hoursStr = num(item.liqPartialHours, item.liqPartialHours >= 10 ? 0 : 1);
    const longTip = item.liqPartialLongUsd != null ? `${t("Long")}: $${compact(item.liqPartialLongUsd)}` : "";
    const shortTip = item.liqPartialShortUsd != null ? `${t("Short")}: $${compact(item.liqPartialShortUsd)}` : "";
    const tip = [longTip, shortTip].filter(Boolean).join(" · ") || undefined;
    out.push({
      key: "liq_partial",
      label: t("Recorded {h}h liq.", { h: hoursStr }),
      value: `$${compact(item.liqPartialUsd)}`,
      title: tip,
    });
  }
  if (item.globalOiShare != null && Number.isFinite(item.globalOiShare.sharePct)) {
    out.push({
      key: "global_oi_share",
      label: t("Global OI share"),
      value: `${item.globalOiShare.sharePct.toFixed(1)}%`,
      title: `${t("Global OI")}: $${compact(item.globalOiShare.globalOiUsd)} (${t("{n} exchanges", { n: item.globalOiShare.venueCount })})`,
    });
  }
  return out;
}

function Stat({ label, value, cls = "", title }: { label: string; value: string; cls?: string; title?: string }) {
  return <div title={title}><span>{label}</span><span className={`mkb-num ${cls}`}>{value}</span></div>;
}

export function scheduleBoardDetailFetch(
  ctx: ModuleContext,
  params: { instrumentId?: string; symbol?: string },
  onSuccess: (res: DetailPayload) => void,
  onError: () => void,
  debounceMs = 100,
): () => void {
  const controller = new AbortController();
  const timer = setTimeout(() => {
    void panelCall<DetailPayload>(ctx, "board_detail", params, controller.signal).then(res => {
      if (!controller.signal.aborted) onSuccess(res);
    }).catch(() => {
      if (!controller.signal.aborted) onError();
    });
  }, debounceMs);
  return () => {
    clearTimeout(timer);
    controller.abort();
  };
}

export interface DownloadSymbolTarget {
  instrumentId: string;
  symbol: string;
  label: string;
  market: string;
  venue?: string;
  marketType?: string;
}

export const BoardDownloadContext = createContext<((target: DownloadSymbolTarget) => void) | null>(null);

export function buildDownloadTarget(item: BoardInstrument, k: InstrumentKind): DownloadSymbolTarget {
  const sym = item.symbol || item.code || "";
  const persisted = persistentInstrumentId(item.instrumentId);
  const rawVenue = item.venue || "";
  const isMt5 = rawVenue.toLowerCase().startsWith("mt5:");
  const market = isMt5
    ? "mt5"
    : rawVenue === "TW" || item.market === "TW"
      ? "tw"
      : item.market === "CN"
        ? "cn"
        : item.market === "US"
          ? "us"
          : item.market === "HK"
            ? "hk"
            : item.market === "FX"
              ? "fx"
              : "crypto";
  const isCrypto = market === "crypto";
  const venue = isMt5
    ? rawVenue
    : isCrypto
      ? (rawVenue || (sym.includes(":") ? sym.split(":")[0] : undefined))
      : rawVenue || (market === "tw" ? "TW" : undefined);
  const marketType = isCrypto ? (k === "perp" ? "swap" : "spot") : undefined;
  const label = item.name && item.name !== sym ? `${sym} · ${item.name}` : sym;
  return {
    instrumentId: persisted || sym,
    symbol: sym,
    label,
    market,
    ...(venue ? { venue } : {}),
    ...(marketType ? { marketType } : {}),
  };
}

export function Detail({ r, w, nav, onClose, onMove, onDownload, place }: {
  r: BoardInstrument;
  w: number;
  nav?: boolean;
  onClose?: () => void;
  onMove?: (step: number) => void;
  onDownload?: (target: DownloadSymbolTarget) => void;
  place: "side" | "inplace" | "drawer" | "column" | "drawer-left";
}) {
  const ctx = useContext(ModuleContextProvider);
  const ctxDownload = useContext(BoardDownloadContext);
  const ctxMode = useContext(BoardDetailModeContext);
  const triggerDownload = onDownload ?? ctxDownload;
  const [localMode, setLocalMode] = useState<"1D" | "D">("1D");
  const mode = ctxMode ? ctxMode.mode : localMode;
  const [fundingUnit, setFundingUnit] = useState<"8h" | "ann">("8h");
  const [priceBasis, setPriceBasis] = useState<PriceBasisOption>("last");
  const [loaded, setLoaded] = useState<DetailPayload | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [bodyModal, setBodyModal] = useState<{ title: string; body: string; contentType?: string; url?: string | null } | null>(null);
  const reqId = useRef(0);
  const filingReqId = useRef(0);

  const keyId = r.instrumentId || r.symbol || r.code;
  useEffect(() => {
    filingReqId.current += 1;
    setBodyModal(null);
    setPriceBasis("last");
    setLoaded(null);
    if (!ctx || !keyId) { setLoadingDetail(false); return; }
    const seq = ++reqId.current;
    setLoadingDetail(true);
    return scheduleBoardDetailFetch(
      ctx,
      {
        instrumentId: persistentInstrumentId(r.instrumentId) || undefined,
        symbol: r.symbol || r.code || undefined,
      },
      res => {
        if (reqId.current === seq) {
          setLoaded(res);
          setLoadingDetail(false);
        }
      },
      () => {
        if (reqId.current === seq) {
          setLoaded(null);
          setLoadingDetail(false);
        }
      },
      100,
    );
  }, [ctx, keyId, r.instrumentId, r.symbol, r.code]);

  const loadedInst = loaded?.found && loaded.instrument ? loaded.instrument : null;
  const { last: liveLast, prev: livePrev, chg: liveChg, pct: livePct } = resolveDetailQuote(r, loadedInst);
  const loadedName = loadedInst?.name?.trim();
  const loadedNameIsJustCode = Boolean(
    loadedName && (loadedName === loadedInst?.code || loadedName === loadedInst?.symbol || loadedName === r.code),
  );
  const item: BoardInstrument = loadedInst
    ? {
        ...r,
        ...loadedInst,
        name: loadedName && !loadedNameIsJustCode ? loadedName : (r.name || loadedName || r.code),
        last: liveLast,
        prev: livePrev,
        pct: livePct,
        chg: liveChg,
        turnover: r.crypto ? (r.turnover ?? loadedInst.turnover) : (loadedInst.turnover ?? r.turnover),
        volume: r.crypto ? (r.volume ?? loadedInst.volume) : (loadedInst.volume ?? r.volume),
        pe: loadedInst.pe ?? r.pe,
        pb: loadedInst.pb ?? r.pb,
        dy: loadedInst.dy ?? r.dy,
        roe: loadedInst.roe ?? r.roe,
        cap: loadedInst.cap ?? r.cap,
        revenue: loadedInst.revenue ?? r.revenue,
        netIncome: loadedInst.netIncome ?? r.netIncome,
        revYoy: loadedInst.revYoy ?? r.revYoy,
        netYoy: loadedInst.netYoy ?? r.netYoy,
      }
    : r;
  const k = kindOf(item);
  const S = sessionOf(item);
  const cn = item.market === "CN";
  const off = halted(item);
  const both = k === "index" || k === "fx";
  const where = item.where ?? (
    item.market === "CN" ? (item.industry || t("A-shares"))
      : item.market === "US" ? t("US")
        : item.market === "HK" ? t("HK")
          : item.market === "TW" ? t("Taiwan")
            : k === "perp" ? `${item.venue || ""} · ${t("perpetual")}`
              : item.venue || ""
  );
  const title = item.crypto ? item.name.replace(".P", "") : item.name;
  const code = item.crypto || k === "index" || item.noCode ? "" : item.code;
  const state = off ? t("Halted") : closed(item) ? closedLabel(item) : item.delay ?? "";
  const chgVal = item.chg ?? (item.last != null && item.prev != null ? item.last - item.prev : null);
  const effDp = priceDp(item.last, item.dp);

  const daily = loaded?.daily ?? [];
  const intraday = loaded?.intraday ?? [];
  const financials = loaded?.financials ?? [];
  const filings = loaded?.filings ?? [];
  const latestCandle = daily.length ? daily[daily.length - 1] : null;
  const intraPrices = intraday.map(p => p.c).filter(Number.isFinite);
  const openPx = item.open ?? latestCandle?.o ?? (intraPrices.length ? intraPrices[0] : null);
  const highPx = item.high ?? latestCandle?.h ?? (intraPrices.length ? Math.max(...intraPrices) : null);
  const lowPx = item.low ?? latestCandle?.l ?? (intraPrices.length ? Math.min(...intraPrices) : null);
  const prevPx = item.prev ?? (daily.length >= 2 ? daily[daily.length - 2].c : null);

  const closeFiling = () => {
    ++filingReqId.current;
    setBodyModal(null);
  };
  const openFiling = async (f: FilingLinkRow) => {
    if (!ctx) return;
    const seq = ++filingReqId.current;
    try {
      const res = await createClient(ctx).read_event_body({ eventId: f.id });
      if (filingReqId.current !== seq) return;
      setBodyModal({
        title: sanitizePlainText(res.title || f.title),
        body: sanitizePlainText(res.body, true),
        contentType: res.contentType,
        url: res.url ?? f.url ?? null,
      });
    } catch {
      if (filingReqId.current !== seq) return;
      setBodyModal({
        title: sanitizePlainText(f.title),
        body: sanitizePlainText(f.url || f.title),
        url: f.url ?? null,
      });
    }
  };

  const renderStats = () => {
    const SItem = (key: string, label: string, value: string, cls?: string, title?: string) => (
      <Stat key={key} label={label} value={value} cls={cls} title={title} />
    );
    const fmtPx = (v: number | null | undefined) => v == null ? "—" : fmtPrice(v, effDp);
    const vol20 = item.volatility != null && Number.isFinite(item.volatility)
      ? [SItem("vol20", t("20D Vol"), `${num(item.volatility, 1)}%`)]
      : [];
    if (k === "perp") {
      const fVal = fundingUnit === "8h" ? item.funding8h : item.fundingAnnual;
      const fStr = fVal == null ? "—" : `${fVal > 0 ? "+" : ""}${fVal.toFixed(fundingUnit === "8h" ? 4 : 2)}%`;
      const mcVal = item.marketCap ?? item.cap;
      const extraStats = buildPerpExtraStats(item).map(st => SItem(st.key, st.label, st.value, st.cls, st.title));
      return [
        SItem("h", t("24h high"), fmtPx(highPx)),
        SItem("l", t("24h low"), fmtPx(lowPx)),
        SItem("t", t("24h turnover"), compact(item.turnover), undefined, t("24-hour rolling turnover on this venue")),
        SItem("f", fundingUnit === "8h" ? t("Funding (8h)") : t("Funding (ann.)"), fStr, dir(fVal)),
        SItem("o", t("Open interest"), item.oi == null ? "—" : `${item.oiUsd !== false ? "$" : ""}${compact(item.oi)}`),
        ...extraStats,
        SItem("c", t("Mkt cap"), mcVal != null ? `$${compact(mcVal)}` : "—"),
        ...(item.fdv != null ? [SItem("fdv", t("FDV"), `$${compact(item.fdv)}`)] : []),
        ...vol20,
      ];
    }
    if (k === "spot") {
      const mcVal = item.marketCap ?? item.cap;
      return [
        SItem("h", t("24h high"), fmtPx(highPx)),
        SItem("l", t("24h low"), fmtPx(lowPx)),
        SItem("t", t("24h turnover"), compact(item.turnover), undefined, t("24-hour rolling turnover on this venue")),
        SItem("v", t("Volume"), compact(item.volume)),
        SItem("c", t("Mkt cap"), mcVal != null ? `$${compact(mcVal)}` : "—"),
        ...(item.fdv != null ? [SItem("fdv", t("FDV"), `$${compact(item.fdv)}`)] : []),
        ...vol20,
      ];
    }
    const ohlc = [
      SItem("o", t.c("quote", "Open"), fmtPx(openPx)),
      SItem("hi", t("High"), fmtPx(highPx)),
      SItem("lo", t("Low"), fmtPx(lowPx)),
      SItem("p", t("Prev"), fmtPx(prevPx)),
    ];
    if (k === "fx") {
      return [
        ...ohlc,
        ...(item.spread != null ? [SItem("sp", t("Spread"), fmtPx(item.spread))] : []),
        ...(item.turnover ? [SItem("t", t("Turnover"), compact(item.turnover), undefined, t("Session traded value"))] : []),
        ...vol20,
      ];
    }
    if (k === "index") {
      return [
        ...ohlc,
        ...(item.turnover ? [SItem("t", t("Turnover"), compact(item.turnover), undefined, t("Session traded value"))] : []),
        ...vol20,
      ];
    }
    const volVal = item.volume ?? (latestCandle && latestCandle.v > 0 ? latestCandle.v : null);
    return [
      ...ohlc,
      SItem("v", t("Volume"), compact(volVal)),
      SItem("t", t("Turnover"), compact(item.turnover), undefined, t("Session traded value")),
      ...(cn ? [
        SItem("tp", t("Turn %"), item.turnPct == null ? "—" : `${num(item.turnPct, 2)}%`, undefined, t("Daily free-float turnover rate")),
        SItem("vr", t("Vol ratio"), item.volRatio == null ? "—" : num(item.volRatio, 2)),
      ] : []),
      ...(item.cap != null ? [SItem("c", t("Mkt cap"), compact(item.cap))] : []),
      ...(item.pe != null ? [SItem("pe", t("P/E"), num(item.pe, 1))] : []),
      ...(item.dy != null ? [SItem("dy", t("Div yield"), `${num(item.dy, 2)}%`)] : []),
      ...vol20,
    ];
  };

  const supportsBasis = supportsMultiPriceBasis(item);
  const showDetailSkeleton = loadingDetail && !loaded && daily.length === 0 && intraday.length === 0;
  usePanelBack(ctx, () => {
    if (bodyModal) closeFiling();
    else if (onClose) onClose();
    else return false;
    return true;
  }, "detail");
  const finScope = financials[0]?.periodScope === "cumulative" ? t("cumulative") : t("single quarter");
  const pickMode = (next: "1D" | "D") => {
    if (ctxMode) ctxMode.setMode(next);
    else setLocalMode(next);
  };

  return <aside className="mkb-focus" data-place={place}>
    <div className="mkb-f-head">
      {onClose && <TxIconButton size="sm" icon="arrow-left" label={t("Back")} onClick={() => bodyModal ? closeFiling() : onClose()} />}
      <h2>{title}</h2>{code && <span className="code mkb-num">{code}</span>}<span className="where">{where}</span>
      {triggerDownload && (persistentInstrumentId(item.instrumentId) || item.symbol || item.code) && (
        <TxIconButton size="sm" icon="download" label={t("Download history")} onClick={() => triggerDownload(buildDownloadTarget(item, k))} />
      )}
      <TxButton size="sm" variant="quiet" title="Enter" /* i18n-ignore */ onClick={() => openInstrumentInChart(ctx, item, supportsBasis ? priceBasis : undefined)}>
        <TxIcon name="line-chart" /><span>{t("Chart")}</span>
      </TxButton>
      {nav && <><span className="mkb-vsep" />
        <TxIconButton size="sm" icon="arrow-up" label="↑" onClick={() => onMove?.(-1)} />
        <TxIconButton size="sm" icon="arrow-down" label="↓" onClick={() => onMove?.(1)} /></>}
    </div>
    <div className="mkb-f-body">
      <div className="mkb-f-px">
        {showDetailSkeleton && item.last == null ? (
          <TxSkeleton width="128px" />
        ) : (
          <>
            <span className="v mkb-num">{price(item)}</span>
            <span className={`c mkb-num ${dir(item.pct)}`}>
              {item.bp != null ? <span>{bp(item.bp)}</span>
                : <>{!item.big && chgVal != null && <span>{signed(chgVal, effDp)}</span>}<span>{pct(item.pct)}</span></>}
            </span>
          </>
        )}
        <span className="t">{[item.ccy, state].filter(Boolean).join(" · ")}</span>
      </div>
      {!off && (showDetailSkeleton ? (
        <div className="mkb-f-chart mkb-f-skel">
          <TxSkeleton width="100%" className="mkb-f-skel-chart" />
        </div>
      ) : both
        ? <div className="mkb-f-chart">
          <Intraday r={item} points={intraday} w={w} h={132} />
          <div className="mkb-f-crow"><span className="avg">{t.c("chart", "Daily")}</span></div>
          <Daily r={item} candles={daily} w={w} h={132} />
        </div>
        : <div className="mkb-f-chart">
          <div className="mkb-f-crow">
            <span className="avg" />
            <div className="mkb-f-mode">
              <TxSegmented size="sm" value={mode} onChange={pickMode}
                options={[{ value: "1D", label: S.roll ? t("24h") : t("Intraday") }, { value: "D", label: t.c("chart", "Daily") }]} />
            </div>
          </div>
          {mode === "D" ? <Daily r={item} candles={daily} w={w} h={150} /> : <Intraday r={item} points={intraday} w={w} h={150} onSwitchDaily={() => pickMode("D")} />}
        </div>)}
      {supportsBasis && <div className="mkb-f-crow" style={{ padding: "4px 16px 0" }}>
        <span className="avg">{t("Price basis")}</span>
        <div className="mkb-f-mode">
          <TxSegmented size="sm" value={priceBasis} onChange={next => setPriceBasis(next as PriceBasisOption)}
            options={[
              { value: "last" as const, label: t("Last") },
              { value: "mark" as const, label: t("Mark price") },
              { value: "index" as const, label: t("Index price") },
            ]} />
        </div>
      </div>}
      {k === "perp" && <div className="mkb-f-crow" style={{ padding: "4px 16px 0" }}>
        <span className="avg">{t("Funding")}</span>
        <div className="mkb-f-mode">
          <TxSegmented size="sm" value={fundingUnit} onChange={setFundingUnit}
            options={[{ value: "8h", label: t("8h") }, { value: "ann", label: t("Annualized") }]} />
        </div>
      </div>}
      {showDetailSkeleton ? (
        <div className="mkb-f-stats" data-two={item.crypto ? "" : undefined}>
          {Array.from({ length: 6 }, (_, i) => (
            <div key={i}><TxSkeleton width="52px" /><TxSkeleton width="76px" /></div>
          ))}
        </div>
      ) : (
        <div className="mkb-f-stats" data-two={item.crypto ? "" : undefined}>{!off && renderStats()}</div>
      )}
      {k === "equity" && (financials.length > 0 || item.pe != null || item.pb != null || item.dy != null || item.roe != null || item.revenue != null || item.netIncome != null) && <div className="mkb-f-sec">
        <h3>
          {t.c("detail", "Financials")}
          {financials.length > 0 && <span>{finScope} · {t("Reported")} {financials[0].reportedDate}</span>}
        </h3>
        {(item.pe != null || item.pb != null || item.dy != null || item.roe != null || (financials.length === 0 && (item.revenue != null || item.netIncome != null))) && (
          <div className="mkb-f-stats">
            {item.pe != null && <Stat label={t("P/E")} value={num(item.pe, 1)} />}
            {item.pb != null && <Stat label={t("P/B")} value={num(item.pb, 2)} />}
            {item.dy != null && <Stat label={t("Div yield")} value={`${num(item.dy, 2)}%`} />}
            {item.roe != null && <Stat label={t("ROE")} value={`${num(item.roe, 1)}%`} />}
            {financials.length === 0 && item.revenue != null && <Stat label={t("Revenue")} value={compact(item.revenue)} />}
            {financials.length === 0 && item.netIncome != null && <Stat label={t("Net profit")} value={compact(item.netIncome)} />}
          </div>
        )}
        {financials.length > 0 && <table className="mkb-f-fin">
          <thead><tr><th /><th>{t("Revenue")}</th><th>{t("YoY")}</th><th>{t("Net profit")}</th><th>{t("YoY")}</th></tr></thead>
          <tbody>{financials.map(q => <tr key={q.periodEnd + q.periodScope}>
            <td>{q.periodLabel}</td>
            <td className="mkb-num">{compact(q.revenue)}</td>
            <td className="mkb-num y">{pct(q.revenueYoY, 1)}</td>
            <td className="mkb-num">{compact(q.netIncome)}</td>
            <td className="mkb-num y">{pct(q.netIncomeYoY, 1)}</td>
          </tr>)}</tbody>
        </table>}
      </div>}
      {(k === "equity" || k === "perp" || k === "spot") && <div className="mkb-f-sec">
        <h3>{k === "equity" ? t("Filings") : t("News & announcements")}</h3>
        {filings.length === 0 ? <span className="mkb-asof">{loadingDetail ? t("Loading…") : (k === "equity" ? t("No announcements stored yet") : t("No news or announcements stored yet"))}</span> : (
          <div className="mkb-f-news">
            {filings.map(f => {
              const cleanTitle = sanitizePlainText(f.title);
              return <Fragment key={f.id}>
                <span className="mkb-num">{f.date}</span>
                <span title={cleanTitle} style={{ cursor: "pointer" }} onClick={() => void openFiling(f)}>{cleanTitle}</span>
              </Fragment>;
            })}
          </div>
        )}
      </div>}
      {bodyModal && (() => {
        const safeUrl = safeExternalUrl(bodyModal.url);
        return <div className="mkb-f-sec">
          <h3>
            {bodyModal.title}
            {safeUrl && (
              <a className="mkb-asof" href={safeUrl} target="_blank" rel="noopener noreferrer" style={{ marginLeft: "auto", marginRight: 6 }}>
                {t("Original link")}
              </a>
            )}
            <TxIconButton size="sm" icon="arrow-left" label={t("Back")} onClick={closeFiling} />
          </h3>
          {bodyModal.contentType === "application/pdf" ? (
            <p className="mkb-asof" style={{ lineHeight: "18px" }}>{t("PDF document — click Original link to open full filing")}</p>
          ) : (
            <p className="mkb-asof" style={{ whiteSpace: "pre-wrap", lineHeight: "18px" }}>{bodyModal.body.slice(0, 2000)}</p>
          )}
        </div>;
      })()}
    {ctx && cn && k === "equity" && /^\d{6}\.(SH|SZ|BJ)$/.test(item.code || "") && <StockIntelligence key={item.code} ctx={ctx} symbol={item.code} />}
    </div>
  </aside>;
}
