import { usePanelBack } from "@talyx/sdk";
/* Market Events coordinator: manages 7-day calendar & stream state, provider toggle with catch+rollback,
   and clean delegation to EventsCalendar and EventsReaderPane. */
import { useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { language, ModuleContextProvider } from "@talyx/sdk";
import { createClient, type ContractTypes } from "../../public/ts/types";
import { errorText, panelCall } from "../panel/data";
import { openInstrumentInChart } from "./Detail";
import { EventsCalendar } from "./EventsCalendar";
import {
  eventCodeKind, eventMs, formatDayLabel, formatProviderName, formatRegion, isMajorCalendarRow,
  localDayKey, localDayKeyFromDate, matchesRegionFilter, matchesStreamMarket, patchProviderEnabled,
  type DayGroup, type EventsPayload, type EventsWatchlistOption, type ImportanceMode, type ProviderSwitch,
  type RangeMode, type ReaderState, type RegionFilter,
} from "./eventsHelpers";
import { EventsReaderPane } from "./EventsReader";
import type { EventsKindFilter, EventsMarketFilter, Keys } from "./nav";
import { useBoardPoll } from "./polling";
import { sanitizePlainText } from "./textSanitize";
import type { BoardEventRow, BoardInstrument, MarketCode } from "./types";
import "./events.css";

export function Events({
  keys,
  initialKind = "all",
  initialMarket = "all",
}: {
  keys: Keys;
  initialKind?: EventsKindFilter;
  initialMarket?: EventsMarketFilter;
}) {
  const ctx = useContext(ModuleContextProvider)!;
  const uiLang = language();
  const isZh = uiLang.toLowerCase().startsWith("zh");

  const [data, setData] = useState<EventsPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [rpcErr, setRpcErr] = useState<string | null>(null);
  const [rangeMode, setRangeMode] = useState<RangeMode>("7d");
  const [only, setOnly] = useState<EventsKindFilter>(initialKind);
  const [region, setRegion] = useState<RegionFilter>("all");
  const [impMode, setImpMode] = useState<ImportanceMode>("important");
  const [calQuery, setCalQuery] = useState("");
  const [streamMarket, setStreamMarket] = useState<EventsMarketFilter>(initialMarket);
  const [streamKind, setStreamKind] = useState<"all" | "F" | "N">("all");
  const [streamQuery, setStreamQuery] = useState("");
  const [mine, setMine] = useState(false);
  const [watchlistId, setWatchlistId] = useState<string>("");
  const [liveWatchlists, setLiveWatchlists] = useState<EventsWatchlistOption[] | null>(null);
  const [openInst, setOpenInst] = useState<BoardInstrument | null>(null);
  const [reader, setReader] = useState<ReaderState | null>(null);

  const reqId = useRef(0);
  const bodyReqId = useRef(0);
  const closeReader = () => { ++bodyReqId.current; setReader(null); };
  usePanelBack(ctx, () => {
    if (!reader || openInst) return false;
    closeReader();
    return true;
  }, "section");
  const syncPollCount = useRef(0);
  const calScrollRef = useRef<HTMLDivElement>(null);
  const didAutoScrollRef = useRef(false);

  useEffect(() => { setOnly(initialKind); }, [initialKind]);
  useEffect(() => { setStreamMarket(initialMarket); }, [initialMarket]);

  // Subscribe to global watchlists stream so the Events watchlist selector stays synced across workspaces.
  useEffect(() => {
    let disposed = false;
    type WatchlistsStreamItem = ContractTypes["stream:watchlists"]["item"];
    const toOpt = (w: { id: string; name: string; sections: { members: unknown[] }[] }): EventsWatchlistOption => ({
      id: w.id,
      name: w.name,
      count: w.sections.reduce((acc, s) => acc + s.members.length, 0),
    });
    const opened = ctx.streams.subscribe("market.watchlists", {}, item => {
      if (disposed) return;
      const ev = item as unknown as WatchlistsStreamItem;
      if (ev.type === "snapshot") {
        setLiveWatchlists(ev.watchlists.map(toOpt));
      } else if (ev.type === "watchlist") {
        const nextOpt = toOpt(ev.value);
        setLiveWatchlists(prev => {
          const base = prev ?? [];
          return base.some(w => w.id === nextOpt.id)
            ? base.map(w => (w.id === nextOpt.id ? nextOpt : w))
            : [...base, nextOpt];
        });
      } else if (ev.type === "watchlist_removed") {
        setLiveWatchlists(prev => (prev ?? []).filter(w => w.id !== ev.id));
        setWatchlistId(prev => (prev === ev.id ? "" : prev));
      }
    }).then(sub => sub, () => null);
    return () => { disposed = true; void opened.then(sub => sub?.close()); };
  }, [ctx]);

  const reload = useCallback((force = false, silent = false) => {
    const seq = ++reqId.current;
    if (force) syncPollCount.current = 0;
    if (!silent) setLoading(true);
    const now = new Date();
    const startYesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
    const end7d = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 6, 0, 0, 0, -1);
    void panelCall<EventsPayload>(ctx, "board_events", {
      language: uiLang,
      onlyWatchlists: mine,
      ...(mine && watchlistId ? { watchlistId } : {}),
      start: startYesterday.toISOString(),
      end: end7d.toISOString(),
      ...(force ? { force: true } : {}),
    }).then(res => {
      if (reqId.current !== seq) return;
      setData(res);
      setRpcErr(null);
      setLoading(false);
    }).catch(err => {
      if (reqId.current !== seq) return;
      setRpcErr(errorText(err));
      setLoading(false);
    });
  }, [ctx, mine, watchlistId, uiLang]);

  useEffect(() => {
    syncPollCount.current = 0;
    reload(false, false);
  }, [reload]);

  useBoardPoll(() => reload(false, true), 45000, Boolean(ctx));

  useEffect(() => {
    if (!data?.syncingCalendar && !data?.syncingStream) {
      syncPollCount.current = 0;
      return;
    }
    if (syncPollCount.current >= 6) return;
    const timer = window.setTimeout(() => {
      syncPollCount.current += 1;
      reload(false, true);
    }, 1800);
    return () => { window.clearTimeout(timer); };
  }, [data?.syncingCalendar, data?.syncingStream, data?.calendar.length, data?.stream.length, reload]);

  keys.current = event => {
    if (event.key === "Escape") {
      if (openInst) { setOpenInst(null); return true; }
      if (reader) { closeReader(); return true; }
    }
    if (event.key === "Enter" && openInst) { openInstrumentInChart(ctx, openInst); return true; }
    return false;
  };

  // Toggle event provider with optimistic update and explicit rollback + error surfacing on failure.
  const toggleProvider = async (p: ProviderSwitch) => {
    const nextEnabled = !p.enabled;
    setRpcErr(null);
    setData(prev => (prev ? { ...prev, providers: patchProviderEnabled(prev.providers, p.id, nextEnabled) } : prev));
    try {
      await panelCall(ctx, "board_set_provider", { provider: p.id, enabled: nextEnabled });
      reload(false, false);
    } catch (err) {
      setData(prev => (prev ? { ...prev, providers: patchProviderEnabled(prev.providers, p.id, p.enabled) } : prev));
      setRpcErr(errorText(err));
    }
  };

  const openSymbol = (ev: BoardEventRow) => {
    if (!ev.symbol && !ev.instrumentId) return;
    const c = formatRegion(ev);
    const symU = (ev.symbol || "").trim().toUpperCase();
    const mkt: MarketCode = c === "CN" || symU.endsWith(".SH") || symU.endsWith(".SZ") || symU.endsWith(".BJ")
      ? "CN"
      : c === "HK" || symU.endsWith(".HK")
        ? "HK"
        : c === "TW" || symU.endsWith(".TW") || symU.endsWith(".TWO")
          ? "TW"
          : c === "CRYPTO"
            ? "CR"
            : "US";
    const meta = (ev.meta ?? {}) as { companyName?: string; stockName?: string };
    setOpenInst({
      instrumentId: ev.instrumentId,
      symbol: ev.symbol || undefined,
      code: ev.symbol || sanitizePlainText(ev.title),
      name: sanitizePlainText(String(meta.companyName || meta.stockName || ev.symbol || ev.title)),
      market: mkt,
      ...(mkt === "TW" ? { venue: "TW" } : {}),
      dp: 2,
      sym: mkt === "US" || mkt === "CR",
      crypto: mkt === "CR",
      last: null,
      pct: null,
    });
  };

  const openBody = async (ev: BoardEventRow) => {
    const seq = ++bodyReqId.current;
    const cleanTitle = sanitizePlainText(ev.title);
    const cleanSummary = sanitizePlainText(ev.summary, true);
    const fallback = (cleanSummary && cleanSummary !== cleanTitle ? cleanSummary : cleanTitle).trim();
    const looksPdf = Boolean(ev.url && ev.url.toLowerCase().split("?", 1)[0].endsWith(".pdf"));
    setReader({
      event: ev,
      title: cleanTitle,
      body: fallback,
      contentType: looksPdf ? "application/pdf" : "text/plain",
      url: ev.url ?? null,
      loading: true,
    });
    try {
      const res = await createClient(ctx).read_event_body({ eventId: ev.id });
      if (bodyReqId.current !== seq) return;
      const cleanBody = sanitizePlainText(res.body, true) || fallback;
      setReader({
        event: ev,
        title: sanitizePlainText(res.title) || cleanTitle,
        body: cleanBody,
        contentType: res.contentType || (looksPdf ? "application/pdf" : "text/plain"),
        url: res.url ?? ev.url ?? null,
        loading: false,
      });
    } catch {
      if (bodyReqId.current !== seq) return;
      setReader({
        event: ev,
        title: cleanTitle,
        body: fallback,
        contentType: looksPdf ? "application/pdf" : "text/plain",
        url: ev.url ?? null,
        loading: false,
      });
    }
  };

  const nowDate = useMemo(() => new Date(data?.now || Date.now()), [data?.now]);
  const yesterdayKey = useMemo(
    () => localDayKeyFromDate(new Date(nowDate.getFullYear(), nowDate.getMonth(), nowDate.getDate() - 1)),
    [nowDate],
  );
  const todayKey = useMemo(
    () => localDayKeyFromDate(new Date(nowDate.getFullYear(), nowDate.getMonth(), nowDate.getDate())),
    [nowDate],
  );
  const tomorrowKey = useMemo(
    () => localDayKeyFromDate(new Date(nowDate.getFullYear(), nowDate.getMonth(), nowDate.getDate() + 1)),
    [nowDate],
  );
  const end7dKey = useMemo(
    () => localDayKeyFromDate(new Date(nowDate.getFullYear(), nowDate.getMonth(), nowDate.getDate() + 5)),
    [nowDate],
  );
  const nowMs = nowDate.getTime();

  const baseCalItems = useMemo(() => {
    const raw = data?.calendar ?? [];
    const seen = new Set<string>();
    return raw.filter(ev => {
      if (seen.has(ev.id)) return false;
      seen.add(ev.id);
      if (ev.kind === "macro" || ev.kind === "central_bank") {
        if (isZh && ev.provider === "forexfactory") return false;
        if (!isZh && ev.provider === "wscn_calendar") return false;
      }
      return true;
    }).sort((a, b) => eventMs(a) - eventMs(b));
  }, [data?.calendar, isZh]);

  const calItems = useMemo(() => {
    const q = calQuery.trim().toLowerCase();
    return baseCalItems.filter(ev => {
      const dk = localDayKey(ev.time);
      if (rangeMode === "yesterday" && dk !== yesterdayKey) return false;
      if (rangeMode === "today" && dk !== todayKey) return false;
      if (rangeMode === "tomorrow" && dk !== tomorrowKey) return false;
      if (rangeMode === "7d" && (dk < yesterdayKey || dk > end7dKey)) return false;
      if (only !== "all" && eventCodeKind(ev) !== only) return false;
      if (!matchesRegionFilter(ev, region)) return false;
      if (impMode === "important" && !isMajorCalendarRow(ev, mine)) return false;
      if (q) {
        const meta = (ev.meta ?? {}) as { companyName?: string; countryName?: string };
        const hay = `${sanitizePlainText(ev.title)} ${ev.symbol || ""} ${meta.companyName || ""} ${meta.countryName || ""} ${formatRegion(ev)}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [baseCalItems, calQuery, end7dKey, impMode, mine, only, rangeMode, region, todayKey, tomorrowKey, yesterdayKey]);

  const calGroups = useMemo<DayGroup[]>(() => {
    const groups: DayGroup[] = [];
    for (const row of calItems) {
      const dk = localDayKey(row.time);
      let grp = groups[groups.length - 1];
      if (!grp || grp.key !== dk) {
        const label = formatDayLabel(dk, yesterdayKey, todayKey, tomorrowKey);
        grp = { key: dk, label, isToday: dk === todayKey, rows: [] };
        groups.push(grp);
      }
      grp.rows.push(row);
    }
    return groups;
  }, [calItems, todayKey, tomorrowKey, yesterdayKey]);

  useLayoutEffect(() => {
    const scroller = calScrollRef.current;
    if (!scroller) return;
    if (rangeMode !== "7d") {
      scroller.scrollTop = 0;
      return;
    }
    if (didAutoScrollRef.current || calGroups.length === 0) return;
    const anchor =
      scroller.querySelector<HTMLElement>("tr.mkb-ev2-day[data-today]")
      ?? scroller.querySelector<HTMLElement>("tr.mkb-ev2-now");
    if (anchor) {
      const theadH = scroller.querySelector("thead")?.offsetHeight ?? 28;
      scroller.scrollTop = Math.max(0, anchor.offsetTop - theadH - 36);
    }
    didAutoScrollRef.current = true;
  }, [calGroups, rangeMode]);

  const baseStreamItems = useMemo(() => {
    const raw = data?.stream ?? [];
    const seen = new Set<string>();
    return raw.filter(ev => {
      if (seen.has(ev.id)) return false;
      seen.add(ev.id);
      return true;
    }).sort((a, b) => eventMs(b) - eventMs(a));
  }, [data?.stream]);

  const streamItems = useMemo(() => {
    const q = streamQuery.trim().toLowerCase();
    return baseStreamItems.filter(ev => {
      if (streamKind !== "all" && (streamKind === "F" ? ev.kind !== "filing" : ev.kind !== "news")) {
        return false;
      }
      if (!matchesStreamMarket(ev, streamMarket)) return false;
      if (q) {
        const provLabel = formatProviderName(
          ev.provider,
          (ev as BoardEventRow & { providerName?: string }).providerName,
        );
        const hay = `${sanitizePlainText(ev.title)} ${sanitizePlainText(ev.summary)} ${ev.symbol || ""} ${ev.coin || ""} ${provLabel}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [baseStreamItems, streamKind, streamMarket, streamQuery]);

  const streamGroups = useMemo<DayGroup[]>(() => {
    const groups: DayGroup[] = [];
    for (const row of streamItems) {
      const dk = localDayKey(row.time);
      let grp = groups[groups.length - 1];
      if (!grp || grp.key !== dk) {
        const label = formatDayLabel(dk, yesterdayKey, todayKey, tomorrowKey);
        grp = { key: dk, label, isToday: dk === todayKey, rows: [] };
        groups.push(grp);
      }
      grp.rows.push(row);
    }
    return groups;
  }, [streamItems, todayKey, tomorrowKey, yesterdayKey]);

  const providers = data?.providers ?? [];
  const watchlists = liveWatchlists ?? data?.watchlists ?? [];

  const resetCalendarFilters = () => {
    didAutoScrollRef.current = false;
    setRangeMode("7d");
    setOnly("all");
    setRegion("all");
    setImpMode("all");
    setCalQuery("");
  };

  const resetStreamFilters = () => {
    setStreamMarket("all");
    setStreamKind("all");
    setStreamQuery("");
  };

  const rawErrors = data?.errors ?? {};
  const calErrMsg = useMemo(() => {
    if (rpcErr) return rpcErr;
    if (loading || data?.syncingCalendar || baseCalItems.length > 0) return null;
    for (const [k, v] of Object.entries(rawErrors)) {
      if ((k === "wscn_calendar" || k === "forexfactory" || k.startsWith("nasdaq_earnings:")) && v?.trim()) {
        return v;
      }
    }
    return null;
  }, [baseCalItems.length, data?.syncingCalendar, loading, rawErrors, rpcErr]);

  const streamErrMsg = useMemo(() => {
    if (rpcErr) return rpcErr;
    if (loading || data?.syncingStream || baseStreamItems.length > 0) return null;
    for (const [k, v] of Object.entries(rawErrors)) {
      if (k !== "wscn_calendar" && k !== "forexfactory" && !k.startsWith("nasdaq_earnings:") && v?.trim()) {
        return v;
      }
    }
    return null;
  }, [baseStreamItems.length, data?.syncingStream, loading, rawErrors, rpcErr]);

  const calFiltered =
    rangeMode !== "7d" || only !== "all" || region !== "all" || impMode !== "all" || Boolean(calQuery.trim()) || mine;
  const streamFiltered =
    streamMarket !== "all" || streamKind !== "all" || Boolean(streamQuery.trim()) || mine;

  return (
    <div className="mkb-ev2">
      <EventsCalendar
        calScrollRef={calScrollRef}
        rangeMode={rangeMode}
        only={only}
        region={region}
        impMode={impMode}
        calQuery={calQuery}
        loading={loading}
        syncingCalendar={Boolean(data?.syncingCalendar)}
        calErrMsg={calErrMsg}
        calItemsCount={calItems.length}
        baseCalCount={baseCalItems.length}
        calFiltered={calFiltered}
        mine={mine}
        calGroups={calGroups}
        nowDate={nowDate}
        nowMs={nowMs}
        openInst={openInst}
        onRangeChange={next => {
          if (next === "7d") didAutoScrollRef.current = false;
          setRangeMode(next);
        }}
        onOnlyChange={setOnly}
        onRegionChange={setRegion}
        onImpChange={setImpMode}
        onQueryChange={setCalQuery}
        onRetry={() => reload(true, false)}
        onResetFilters={resetCalendarFilters}
        onResetMineAndFilters={() => { setMine(false); setWatchlistId(""); resetCalendarFilters(); }}
        onOpenSymbol={openSymbol}
        onCloseInst={() => setOpenInst(null)}
      />
      <EventsReaderPane
        streamKind={streamKind}
        streamMarket={streamMarket}
        streamQuery={streamQuery}
        mine={mine}
        watchlistId={watchlistId}
        watchlists={watchlists}
        providers={providers}
        loading={loading}
        syncingStream={Boolean(data?.syncingStream)}
        streamErrMsg={streamErrMsg}
        streamItemsCount={streamItems.length}
        baseStreamCount={baseStreamItems.length}
        streamFiltered={streamFiltered}
        streamGroups={streamGroups}
        reader={openInst ? null : reader}
        onStreamKindChange={setStreamKind}
        onStreamMarketChange={setStreamMarket}
        onStreamQueryChange={setStreamQuery}
        onMineChange={v => { setMine(v); if (!v) setWatchlistId(""); }}
        onWatchlistIdChange={setWatchlistId}
        onToggleProvider={p => void toggleProvider(p)}
        onRefresh={() => reload(true, false)}
        onResetFilters={resetStreamFilters}
        onResetMineAndFilters={() => { setMine(false); setWatchlistId(""); resetStreamFilters(); }}
        onOpenBody={ev => void openBody(ev)}
        onOpenSymbol={openSymbol}
        onCloseReader={closeReader}
      />
    </div>
  );
}
