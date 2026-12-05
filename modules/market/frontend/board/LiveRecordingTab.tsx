/* Market Data panel · Live recording tab: real-time trades & order-book capture with slash-pair search support. */
import { useContext, useEffect, useMemo, useRef, useState } from "react";
import {
  ModuleContextProvider, TxButton, TxCheckbox, TxEmpty, TxIcon, TxIconButton,
  TxSearch, TxSelect, TxTable, TxTd, TxTh,
} from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import { createClient } from "../../public/ts/types";
import { t } from "../i18n";
import { errorText, formatBytes, panelCall } from "../panel/data";
import {
  buildRecordingSearchQueries, capabilitiesFor, capabilitiesForSymbol, datasetKindLabel,
  instrumentToSymbol, marketLabel, marketOfVenue, mergeCapabilities, symbolVenueBadge,
  type GetListsPayload, type InitialDownloadSymbol, type PickedList, type RecordingRow,
} from "./dataPanelShared";
import { num } from "./format";

export function LiveRecordingTab({
  lists, recordings, disk, onRefresh,
}: {
  lists: GetListsPayload | null;
  recordings: RecordingRow[];
  disk: { drive: string; free: number } | null;
  onRefresh: () => void;
}) {
  const ctx = useContext(ModuleContextProvider)!;
  const [recQuery, setRecQuery] = useState("");
  const [recHits, setRecHits] = useState<InitialDownloadSymbol[]>([]);
  const [recSuggestOpen, setRecSuggestOpen] = useState(false);
  const [recSymbols, setRecSymbols] = useState<InitialDownloadSymbol[]>([]);
  const [recStreams, setRecStreams] = useState<{ trades: boolean; order_book: boolean }>({ trades: true, order_book: false });
  const [recBusy, setRecBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const recSearchWrapRef = useRef<HTMLDivElement>(null);
  const searchReqIdRef = useRef(0);

  // Search for Live Recording with normalized slash/hyphen fallback (e.g. "BTC/USDT" -> "BTCUSDT") and reqId guard.
  useEffect(() => {
    const queries = buildRecordingSearchQueries(recQuery);
    if (queries.length === 0) {
      searchReqIdRef.current += 1;
      setRecHits([]);
      return;
    }
    const seq = ++searchReqIdRef.current;
    const timer = window.setTimeout(() => {
      void (async () => {
        try {
          const seen = new Set<string>();
          const found: InitialDownloadSymbol[] = [];
          for (const q of queries) {
            if (searchReqIdRef.current !== seq) return;
            const page = await createClient(ctx)["instruments.search"]({ query: q, limit: 50 });
            if (searchReqIdRef.current !== seq) return;
            for (const row of page.results) {
              const sym = instrumentToSymbol(row.instrument as Instrument);
              if (seen.has(sym.instrumentId)) continue;
              if (capabilitiesForSymbol(lists, sym).recordKinds.length > 0) {
                seen.add(sym.instrumentId);
                found.push(sym);
              }
            }
            if (found.length > 0) break;
          }
          if (searchReqIdRef.current === seq) {
            setRecHits(found);
          }
        } catch (err) {
          if (searchReqIdRef.current === seq) {
            setRecHits([]);
            setProblem(errorText(err));
          }
        }
      })();
    }, 150);
    return () => { window.clearTimeout(timer); };
  }, [ctx, recQuery, lists]);

  useEffect(() => {
    if (!recSuggestOpen) return;
    const close = (event: PointerEvent) => {
      if (!recSearchWrapRef.current?.contains(event.target as Node)) setRecSuggestOpen(false);
    };
    document.addEventListener("pointerdown", close, true);
    return () => document.removeEventListener("pointerdown", close, true);
  }, [recSuggestOpen]);

  // Small watchlists (count <= 50) eligible for Live Recording import
  const smallRecordWatchlists = useMemo(() => (
    (lists?.watchlists ?? []).filter(w => {
      if (w.count <= 0 || w.count > 50) return false;
      const probe: PickedList = {
        key: `wl:${w.id}`, label: w.name, count: w.count, market: w.market, kind: "watchlist",
        id: w.id, symbols: w.symbols, venue: w.venue, marketType: w.marketType,
      };
      return capabilitiesFor(lists, probe).recordKinds.length > 0;
    })
  ), [lists]);

  const recCaps = useMemo(
    () => recSymbols.length > 0 ? mergeCapabilities(recSymbols.map(s => capabilitiesForSymbol(lists, s))) : null,
    [lists, recSymbols],
  );
  const canRecTrades = recCaps ? recCaps.recordKinds.some(r => r.id === "trades") : true;
  const canRecOrderBook = recCaps ? recCaps.recordKinds.some(r => r.id === "order_book") : true;
  const chosenRecKinds = useMemo(() => {
    const out: ("trades" | "order_book")[] = [];
    if (recStreams.trades && canRecTrades) out.push("trades");
    if (recStreams.order_book && canRecOrderBook) out.push("order_book");
    return out;
  }, [recStreams, canRecTrades, canRecOrderBook]);
  const canStartRecord = recSymbols.length > 0 && chosenRecKinds.length > 0 && !recBusy;
  const recIdSet = useMemo(() => new Set(recSymbols.map(s => s.instrumentId)), [recSymbols]);

  const toggleRecSymbol = (sym: InitialDownloadSymbol) => {
    setRecSymbols(prev => (
      prev.some(s => s.instrumentId === sym.instrumentId)
        ? prev.filter(s => s.instrumentId !== sym.instrumentId)
        : [...prev, sym]
    ));
  };

  const importWatchlistToRecord = (wlId: string) => {
    if (!wlId) return;
    const wl = smallRecordWatchlists.find(w => w.id === wlId);
    if (!wl) return;
    const members: InitialDownloadSymbol[] = (wl.items && wl.items.length > 0)
      ? wl.items.map(it => {
          const mkt = marketOfVenue(it.venue);
          const rawMt = (it.marketType || "").toLowerCase();
          const mt = rawMt === "swap" || rawMt === "perpetual" ? "swap" : rawMt === "spot" ? "spot" : undefined;
          return {
            instrumentId: it.instrumentId,
            symbol: it.symbol,
            label: it.symbol,
            market: mkt,
            venue: it.venue,
            marketType: mkt === "crypto" ? mt : undefined,
          };
        })
      : wl.symbols.map(id => ({
          instrumentId: id,
          symbol: id,
          label: id,
          market: wl.market,
          venue: wl.venue,
          marketType: wl.marketType,
        }));
    const recordable = members.filter(m => capabilitiesForSymbol(lists, m).recordKinds.length > 0);
    setRecSymbols(prev => {
      const seen = new Set(prev.map(s => s.instrumentId));
      const merged = [...prev];
      for (const item of recordable) {
        if (!seen.has(item.instrumentId) && merged.length < 50) {
          seen.add(item.instrumentId);
          merged.push(item);
        }
      }
      return merged;
    });
  };

  const startRecording = async () => {
    if (!canStartRecord) return;
    setRecBusy(true);
    setProblem(null);
    try {
      await panelCall(ctx, "start_recording", {
        kinds: chosenRecKinds,
        symbols: recSymbols.map(s => s.instrumentId),
      });
      setRecSymbols([]);
      setRecQuery("");
      setRecSuggestOpen(false);
      onRefresh();
    } catch (err) {
      setProblem(errorText(err));
    } finally {
      setRecBusy(false);
    }
  };

  const stopRecording = async (recId: string) => {
    setProblem(null);
    try {
      await panelCall(ctx, "stop_recording", { id: recId });
      onRefresh();
    } catch (err) {
      setProblem(errorText(err));
    }
  };

  const stopAllRecordings = async () => {
    if (recordings.length === 0) return;
    setRecBusy(true);
    setProblem(null);
    try {
      await Promise.all(recordings.map(r => panelCall(ctx, "stop_recording", { id: r.id })));
      onRefresh();
    } catch (err) {
      setProblem(errorText(err));
    } finally {
      setRecBusy(false);
    }
  };

  return <div className="mkb-dp-rec-shell">
    <div className="mkb-dp-rec-bar">
      <div className="mkb-dp-rec-controls">
        <div className="mkb-dp-rec-search" ref={recSearchWrapRef}>
          <TxSearch
            value={recQuery}
            onValueChange={val => { setRecQuery(val); setRecSuggestOpen(Boolean(val.trim())); }}
            onFocus={() => { if (recQuery.trim()) setRecSuggestOpen(true); }}
            onKeyDown={e => { if (e.key === "Escape") setRecSuggestOpen(false); }}
            placeholder={t("Add live-recordable symbols…")}
          />
          {recSuggestOpen && recQuery.trim() && (
            <div className="tx-menu tx-glass mkb-dp-rec-suggest" role="listbox" aria-label={t("Search results")}>
              {recHits.length > 0 ? recHits.map(hit => {
                const selected = recIdSet.has(hit.instrumentId);
                return (
                  <div key={hit.instrumentId} className="tx-menu-item" role="option" aria-selected={selected}
                    onClick={() => toggleRecSymbol(hit)}>
                    <span className="tx-menu-text">{hit.label}</span>
                    <span className="tx-menu-hint">{symbolVenueBadge(hit)}</span>
                    {selected && <TxIcon className="tx-menu-check" name="check" />}
                  </div>
                );
              }) : (
                <div className="tx-menu-item" data-disabled="">
                  <span className="tx-menu-text">{t("No matches")}</span>
                </div>
              )}
            </div>
          )}
        </div>

        {smallRecordWatchlists.length > 0 && (
          <TxSelect
            className="mkb-dp-rec-wl"
            aria-label={t("Import watchlist")}
            value=""
            onChange={e => importWatchlistToRecord(e.target.value)}
          >
            <option value="">{t("Import watchlist…")}</option>
            {smallRecordWatchlists.map(w => (
              <option key={w.id} value={w.id}>{w.name} ({w.count})</option>
            ))}
          </TxSelect>
        )}

        <div className="mkb-dp-rec-streams">
          <label
            className="mkb-dp-rec-stream-opt"
            data-disabled={!canRecTrades ? "true" : undefined}
            title={t("Record real-time executed trades to local storage")}
          >
            <TxCheckbox
              checked={recStreams.trades && canRecTrades}
              disabled={!canRecTrades}
              name={t("Trades")}
              onCheckedChange={checked => setRecStreams(prev => ({ ...prev, trades: checked }))}
            />
            <span>{t("Trades")}</span>
          </label>
          <label
            className="mkb-dp-rec-stream-opt"
            data-disabled={!canRecOrderBook ? "true" : undefined}
            title={t("Record 1-minute price-binned order-book depth snapshots")}
          >
            <TxCheckbox
              checked={recStreams.order_book && canRecOrderBook}
              disabled={!canRecOrderBook}
              name={t("Order book")}
              onCheckedChange={checked => setRecStreams(prev => ({ ...prev, order_book: checked }))}
            />
            <span>{t("Order book")}</span>
          </label>
        </div>

        <div className="mkb-dp-rec-end">
          {disk && (
            <span className="mkb-dp-rec-disk">
              {t("Free on disk")}<span className="mkb-num">{formatBytes(disk.free)}</span>
            </span>
          )}
          <TxButton size="sm" variant="primary" loading={recBusy} disabled={!canStartRecord} onClick={() => void startRecording()}>
            <TxIcon name="play" /><span>{t("Start recording")}</span>
          </TxButton>
        </div>
      </div>

      {recSymbols.length > 0 && (
        <div className="mkb-dp-rec-chips">
          {recSymbols.map(sym => (
            <span key={sym.instrumentId} className="mkb-dp-chip">
              <span>{sym.symbol}</span>
              <span className="ven">{symbolVenueBadge(sym)}</span>
              <TxIconButton size="sm" icon="close" label={t("Remove")} onClick={() => toggleRecSymbol(sym)} />
            </span>
          ))}
          {recSymbols.length > 1 && (
            <TxButton size="sm" variant="quiet" onClick={() => setRecSymbols([])}>
              <span>{t("Clear")}</span>
            </TxButton>
          )}
        </div>
      )}

      {problem && <div className="mkb-fail"><span className="mkb-fixing">{problem}</span></div>}
    </div>

    <div className="mkb-dp-rec-main">
      <div className="mkb-dp-rec-head">
        <h3>{t("Active recordings")}</h3>
        <span className="mkb-num">{num(recordings.length, 0)}</span>
        {recordings.length > 1 && (
          <div className="mkb-end">
            <TxButton size="sm" variant="quiet" disabled={recBusy} onClick={() => void stopAllRecordings()}>
              <TxIcon name="stop" /><span>{t("Stop all")}</span>
            </TxButton>
          </div>
        )}
      </div>
      <div className="mkb-dp-rec-tbl-wrap">
        {recordings.length === 0 ? (
          <div className="mkb-dp-loading"><TxEmpty title={t("No active recordings")} /></div>
        ) : (
          <TxTable density="compact" stickyHead>
            <thead>
              <tr>
                <TxTh>{t("Symbol")}</TxTh>
                <TxTh>{t("Stream")}</TxTh>
                <TxTh>{t("Status")}</TxTh>
                <TxTh numeric>{t("Rows")}</TxTh>
                <TxTh align="right">{t("Action")}</TxTh>
              </tr>
            </thead>
            <tbody>
              {recordings.map(rec => (
                <tr key={rec.id}>
                  <TxTd>
                    <span className="mkb-dp-rec-sym">
                      <b>{rec.symbol}</b>
                      <span>{marketLabel(rec.venue)}</span>
                    </span>
                  </TxTd>
                  <TxTd>{datasetKindLabel(rec.kind, null)}</TxTd>
                  <TxTd>
                    {rec.error ? (
                      <span className="mkb-fixing" title={rec.error}>
                        {rec.active ? t("Reconnecting") : t("Failed")}
                      </span>
                    ) : (
                      <span className="mkb-dp-rec-st">{rec.active ? t("Recording") : t("Stopped")}</span>
                    )}
                  </TxTd>
                  <TxTd numeric>{num(rec.rows, 0)}</TxTd>
                  <TxTd align="right">
                    <TxButton size="sm" variant="quiet" onClick={() => void stopRecording(rec.id)}>
                      <span>{t("Stop")}</span>
                    </TxButton>
                  </TxTd>
                </tr>
              ))}
            </tbody>
          </TxTable>
        )}
      </div>
    </div>
  </div>;
}
