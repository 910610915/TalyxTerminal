/* Market Data panel · Live recording tab: exchange-wide 1-click liquidation recording (Binance UM/CM,
   OKX, Gate), per-symbol trades / order-book / liquidations capture with MT5 real-trade verification,
   TW exclusion, real rows/disk bytes/last data time, connection-based liquidation liveness, and gap count. */
import { useContext, useEffect, useMemo, useRef, useState } from "react";
import {
  ModuleContextProvider, TxButton, TxCheckbox, TxEmpty, TxIcon, TxIconButton,
  TxSearch, TxSelect, TxSwitch, TxTable, TxTd, TxTh,
} from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import { createClient } from "../../public/ts/types";
import { t } from "../i18n";
import { errorText, formatBytes, panelCall } from "../panel/data";
import {
  buildRecordingSearchQueries, capabilitiesFor, capabilitiesForSymbol, datasetKindLabel,
  instrumentToSymbol, marketLabel, marketOfVenue, mergeCapabilities, normalizeMarketType, symbolVenueBadge,
  type GetListsPayload, type InitialDownloadSymbol, type LiveSourceRow, type PickedList, type RecordCapability, type RecordingRow,
} from "./dataPanelShared";
import { num } from "./format";

export interface ExchangeLiquidationPreset {
  id: string;
  venueId: "binance" | "okx" | "gate";
  marketType: "swap" | "swap_linear" | "swap_inverse";
  orientation?: "linear" | "inverse";
  label: () => string;
}

export const EXCHANGE_LIQUIDATION_PRESETS: readonly ExchangeLiquidationPreset[] = [
  { id: "venue__binance__swap_linear__liquidations", venueId: "binance", marketType: "swap_linear", orientation: "linear", label: () => t("Binance · USDT-M") },
  { id: "venue__binance__swap_inverse__liquidations", venueId: "binance", marketType: "swap_inverse", orientation: "inverse", label: () => t("Binance · COIN-M") },
  { id: "venue__okx__swap__liquidations", venueId: "okx", marketType: "swap", label: () => t("OKX · Perpetual") },
  { id: "venue__gate__swap_linear__liquidations", venueId: "gate", marketType: "swap_linear", orientation: "linear", label: () => t("Gate · USDT Perpetual") },
  { id: "venue__gate__swap_inverse__liquidations", venueId: "gate", marketType: "swap_inverse", orientation: "inverse", label: () => t("Gate · BTC-M") },
];

/** Check whether an exchange-wide liquidation preset's underlying Market source is currently enabled. */
export function isExchangePresetEnabled(
  preset: Pick<ExchangeLiquidationPreset, "venueId">,
  sources?: ReadonlyArray<Pick<LiveSourceRow, "source" | "enabled" | "state">>,
): boolean {
  if (!sources || sources.length === 0) return true;
  const row = sources.find(s => s.source.sourceId.toLowerCase() === preset.venueId.toLowerCase());
  if (!row) return false;
  return Boolean(row.enabled && row.state !== "off");
}

function normalizeExchangeMarketType(
  venueId: string,
  marketType: string | null | undefined,
  orientation?: string | null,
): string {
  const v = venueId.toLowerCase();
  const raw = (marketType ?? "swap").toLowerCase();
  const orient = (orientation ?? "").toLowerCase();
  if (raw === "swap_cm" || raw === "coinm" || raw === "inverse" || raw === "swap_btc") return "swap_inverse";
  if (raw === "swap_um" || raw === "usdm" || raw === "linear" || raw === "swap_usdt") return "swap_linear";
  if ((orient === "linear" || orient === "inverse") && (raw === "swap" || raw === "perpetual")) {
    return `swap_${orient}`;
  }
  if ((v === "binance" || v === "gate") && (raw === "swap" || raw === "perpetual")) return "swap_linear";
  return raw === "perpetual" ? "swap" : raw;
}

export function findExchangeRecording(
  recordings: readonly RecordingRow[],
  preset: Pick<ExchangeLiquidationPreset, "id" | "venueId" | "marketType" | "orientation">,
): RecordingRow | null {
  const wantMt = normalizeExchangeMarketType(preset.venueId, preset.marketType, preset.orientation);
  for (const r of recordings) {
    if (r.id === preset.id) return r;
    const scope = r.scope ?? "instrument";
    const ven = (r.venueId ?? r.venue ?? "").toLowerCase();
    const mt = normalizeExchangeMarketType(ven, r.marketType, r.orientation);
    if (scope === "exchange" && r.kind === "liquidations" && ven === preset.venueId && mt === wantMt) {
      return r;
    }
  }
  return null;
}

export function exchangeRecordingLabel(
  rec: Pick<RecordingRow, "id" | "symbol" | "venue" | "venueId" | "marketType" | "orientation">,
): string {
  const ven = (rec.venueId ?? rec.venue).toLowerCase();
  const mt = normalizeExchangeMarketType(ven, rec.marketType, rec.orientation);
  const matched = EXCHANGE_LIQUIDATION_PRESETS.find(
    p => p.id === rec.id
      || (p.venueId === ven && normalizeExchangeMarketType(p.venueId, p.marketType, p.orientation) === mt),
  );
  return matched ? matched.label() : rec.symbol;
}

export interface RecordingStatusView {
  text: string;
  tone: "normal" | "error" | "stall" | "muted";
  title?: string;
}

/** Resolve truthful recording status: liquidations use WebSocket liveness (never a silent-data false stall). */
export function recordingStatusInfo(rec: RecordingRow): RecordingStatusView {
  if (rec.error) {
    return {
      text: rec.active ? t("Reconnecting") : t("Failed"),
      tone: "error",
      title: rec.error,
    };
  }
  if (rec.kind === "liquidations") {
    if (!rec.active) return { text: t("Stopped"), tone: "muted" };
    if (rec.connected === false) {
      return { text: t("Connecting"), tone: "muted" };
    }
    if ((rec.rows ?? 0) === 0) {
      return { text: t("Listening (awaiting liquidations)"), tone: "normal" };
    }
    return { text: t("Recording"), tone: "normal" };
  }
  if (rec.stalled) {
    return {
      text: t("No data"),
      tone: "stall",
      title: t("No data received during trading hours"),
    };
  }
  if (rec.active && rec.marketOpen === false) {
    return { text: t("Market closed"), tone: "muted" };
  }
  return { text: rec.active ? t("Recording") : t("Stopped"), tone: rec.active ? "normal" : "muted" };
}

function formatLastDataTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(11, 19) || iso;
  const now = new Date();
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  const ss = String(d.getSeconds()).padStart(2, "0");
  const sameDay = d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate();
  if (sameDay) return `${hh}:${mm}:${ss}`;
  return `${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")} ${hh}:${mm}`;
}

export function LiveRecordingTab({
  lists, recordings, sources = [], disk, onRefresh,
}: {
  lists: GetListsPayload | null;
  recordings: RecordingRow[];
  sources?: LiveSourceRow[];
  disk: { drive: string; free: number } | null;
  onRefresh: () => void;
}) {
  const ctx = useContext(ModuleContextProvider)!;
  const [recQuery, setRecQuery] = useState("");
  const [recHits, setRecHits] = useState<InitialDownloadSymbol[]>([]);
  const [recSuggestOpen, setRecSuggestOpen] = useState(false);
  const [recSymbols, setRecSymbols] = useState<InitialDownloadSymbol[]>([]);
  const [recStreams, setRecStreams] = useState<{ trades: boolean; order_book: boolean; liquidations: boolean }>({
    trades: true,
    order_book: false,
    liquidations: false,
  });
  const [recBusy, setRecBusy] = useState(false);
  const [exchangeBusyId, setExchangeBusyId] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [verifiedRecordKinds, setVerifiedRecordKinds] = useState<Record<string, RecordCapability[]>>({});
  const recSearchWrapRef = useRef<HTMLDivElement>(null);
  const searchReqIdRef = useRef(0);

  // Search for Live Recording with slash/hyphen fallback, TW exclusion, and backend MT5 chartMode==1 verification.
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
          const mt5Candidates: InitialDownloadSymbol[] = [];
          for (const q of queries) {
            if (searchReqIdRef.current !== seq) return;
            const page = await createClient(ctx)["instruments.search"]({ query: q, limit: 50 });
            if (searchReqIdRef.current !== seq) return;
            for (const row of page.results) {
              const sym = instrumentToSymbol(row.instrument as Instrument);
              if (seen.has(sym.instrumentId)) continue;
              // Never allow TW equities into live recording.
              if (sym.market === "tw" || (sym.venue ?? "").toUpperCase() === "TW") continue;
              if (sym.market === "mt5" || (sym.venue ?? "").toLowerCase().startsWith("mt5:")) {
                seen.add(sym.instrumentId);
                mt5Candidates.push(sym);
                continue;
              }
              if (capabilitiesForSymbol(lists, sym).recordKinds.length > 0) {
                seen.add(sym.instrumentId);
                found.push(sym);
              }
            }
            if (found.length > 0 || mt5Candidates.length > 0) break;
          }
          // Verify MT5 candidates against backend capabilities so real-trade exchange symbols pass and FX CFDs are excluded.
          if (mt5Candidates.length > 0) {
            const capRes = await panelCall<{ bySymbol?: Record<string, { recordKinds: RecordCapability[] }> }>(
              ctx,
              "capabilities",
              { symbols: mt5Candidates.map(c => c.instrumentId) },
            );
            if (searchReqIdRef.current !== seq) return;
            const bySym = capRes.bySymbol ?? {};
            const verifiedPatch: Record<string, RecordCapability[]> = {};
            for (const cand of mt5Candidates) {
              const rks = bySym[cand.instrumentId]?.recordKinds ?? [];
              if (rks.length > 0) {
                verifiedPatch[cand.instrumentId] = rks;
                found.push(cand);
              }
            }
            if (Object.keys(verifiedPatch).length > 0) {
              setVerifiedRecordKinds(prev => ({ ...prev, ...verifiedPatch }));
            }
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
        id: w.id, symbols: w.symbols, venue: w.venue, marketType: w.marketType, capabilities: w.capabilities,
      };
      return capabilitiesFor(lists, probe).recordKinds.length > 0;
    })
  ), [lists]);

  const recCaps = useMemo(() => {
    if (recSymbols.length === 0) return null;
    return mergeCapabilities(recSymbols.map(s => {
      const verified = verifiedRecordKinds[s.instrumentId];
      if (verified) return { downloadKinds: [], recordKinds: verified };
      return capabilitiesForSymbol(lists, s);
    }));
  }, [lists, recSymbols, verifiedRecordKinds]);
  const canRecTrades = recCaps ? recCaps.recordKinds.some(r => r.id === "trades") : true;
  const canRecOrderBook = recCaps ? recCaps.recordKinds.some(r => r.id === "order_book") : true;
  const hasCryptoDerivSelected = recSymbols.length === 0 || recSymbols.some(
    s => s.market === "crypto" && (s.marketType === "swap" || s.marketType === "future"),
  );
  const canRecLiquidations = (recCaps ? recCaps.recordKinds.some(r => r.id === "liquidations") : true) && hasCryptoDerivSelected;
  const chosenRecKinds = useMemo(() => {
    const out: ("trades" | "order_book" | "liquidations")[] = [];
    if (recStreams.trades && canRecTrades) out.push("trades");
    if (recStreams.order_book && canRecOrderBook) out.push("order_book");
    if (recStreams.liquidations && canRecLiquidations) out.push("liquidations");
    return out;
  }, [recStreams, canRecTrades, canRecOrderBook, canRecLiquidations]);
  const canStartRecord = recSymbols.length > 0 && chosenRecKinds.length > 0 && !recBusy;
  const recIdSet = useMemo(() => new Set(recSymbols.map(s => s.instrumentId)), [recSymbols]);

  const toggleExchangeLiquidation = async (preset: ExchangeLiquidationPreset, enable: boolean) => {
    setExchangeBusyId(preset.id);
    setProblem(null);
    try {
      const existing = findExchangeRecording(recordings, preset);
      if (enable) {
        await panelCall(ctx, "start_recording", {
          scope: "exchange",
          venueId: preset.venueId,
          marketType: preset.marketType,
          ...(preset.orientation ? { orientation: preset.orientation } : {}),
          kind: "liquidations",
        });
      } else {
        await panelCall(ctx, "stop_recording", existing
          ? { id: existing.id }
          : {
              scope: "exchange",
              venueId: preset.venueId,
              marketType: preset.marketType,
              ...(preset.orientation ? { orientation: preset.orientation } : {}),
              kind: "liquidations",
            });
      }
      onRefresh();
    } catch (err) {
      setProblem(errorText(err));
    } finally {
      setExchangeBusyId(null);
    }
  };

  const toggleRecSymbol = (sym: InitialDownloadSymbol) => {
    setRecSymbols(prev => (
      prev.some(s => s.instrumentId === sym.instrumentId)
        ? prev.filter(s => s.instrumentId !== sym.instrumentId)
        : [...prev, sym]
    ));
  };

  const importWatchlistToRecord = async (wlId: string) => {
    if (!wlId) return;
    const wl = smallRecordWatchlists.find(w => w.id === wlId);
    if (!wl) return;
    const members: InitialDownloadSymbol[] = (wl.items && wl.items.length > 0)
      ? wl.items.map(it => {
          const mkt = marketOfVenue(it.venue);
          const mt = normalizeMarketType(it.marketType);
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
          marketType: normalizeMarketType(wl.marketType) ?? wl.marketType,
        }));
    const recordable: InitialDownloadSymbol[] = [];
    const mt5Candidates: InitialDownloadSymbol[] = [];
    for (const m of members) {
      if (m.market === "tw" || (m.venue ?? "").toUpperCase() === "TW") continue;
      if (m.market === "mt5" || (m.venue ?? "").toLowerCase().startsWith("mt5:")) {
        mt5Candidates.push(m);
      } else if (capabilitiesForSymbol(lists, m).recordKinds.length > 0) {
        recordable.push(m);
      }
    }
    if (mt5Candidates.length > 0) {
      try {
        const capRes = await panelCall<{ bySymbol?: Record<string, { recordKinds: RecordCapability[] }> }>(
          ctx,
          "capabilities",
          { symbols: mt5Candidates.map(c => c.instrumentId) },
        );
        const bySym = capRes.bySymbol ?? {};
        const verifiedPatch: Record<string, RecordCapability[]> = {};
        for (const cand of mt5Candidates) {
          const rks = bySym[cand.instrumentId]?.recordKinds ?? [];
          if (rks.length > 0) {
            verifiedPatch[cand.instrumentId] = rks;
            recordable.push(cand);
          }
        }
        if (Object.keys(verifiedPatch).length > 0) {
          setVerifiedRecordKinds(prev => ({ ...prev, ...verifiedPatch }));
        }
      } catch (err) {
        setProblem(errorText(err));
      }
    }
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
        scope: "instrument",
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

  const renderStatus = (rec: RecordingRow) => {
    const view = recordingStatusInfo(rec);
    if (view.tone === "error") {
      return <span className="mkb-fixing" title={view.title}>{view.text}</span>;
    }
    if (view.tone === "stall") {
      return <span className="mkb-dp-rec-stall" title={view.title}>{view.text}</span>;
    }
    return <span className="mkb-dp-rec-st" title={view.title}>{view.text}</span>;
  };

  return <div className="mkb-dp-rec-shell">
    <div className="mkb-dp-ex-liq">
      <div className="mkb-dp-ex-liq-head">
        <h3>{t("Exchange-wide liquidation recording")}</h3>
        <span className="mkb-asof">
          {t("Single WebSocket connection per exchange · Bybit and Bitget use per-symbol recording below")}
        </span>
      </div>
      <div className="mkb-dp-ex-liq-grid">
        {EXCHANGE_LIQUIDATION_PRESETS.map(preset => {
          const rec = findExchangeRecording(recordings, preset);
          const isOn = Boolean(rec?.active);
          const sourceEnabled = isExchangePresetEnabled(preset, sources);
          const busy = exchangeBusyId === preset.id || recBusy;
          const cardDisabled = !sourceEnabled && !isOn;
          const status = rec
            ? recordingStatusInfo(rec)
            : !sourceEnabled
              ? { text: t("Source disabled"), tone: "muted" as const }
              : { text: t("Off"), tone: "muted" as const };
          const label = preset.label();
          return (
            <div
              key={preset.id}
              className="mkb-dp-ex-card"
              data-active={isOn ? "true" : undefined}
              data-disabled={cardDisabled ? "true" : undefined}
            >
              <div className="mkb-dp-ex-card-top">
                <span className="mkb-dp-ex-card-name">{label}</span>
                <TxSwitch
                  hideLabel
                  label={label}
                  checked={isOn}
                  disabled={busy || cardDisabled}
                  onCheckedChange={next => void toggleExchangeLiquidation(preset, next)}
                />
              </div>
              <div className="mkb-dp-ex-card-meta">
                <span className={status.tone === "error" ? "mkb-fixing" : "mkb-dp-ex-card-st"} title={status.title}>
                  {status.text}
                </span>
                {rec && (
                  <span className="mkb-num mkb-dp-ex-card-nums">
                    {t("{rows} rows", { rows: num(rec.rows, 0) })}
                    {" · "}
                    {t("{n} symbols", { n: num(rec.symbolsCount ?? 0, 0) })}
                    {rec.bytes ? ` · ${formatBytes(rec.bytes)}` : ""}
                  </span>
                )}
              </div>
            </div>
          );
        })}
      </div>
    </div>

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
            onChange={e => void importWatchlistToRecord(e.target.value)}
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
          <label
            className="mkb-dp-rec-stream-opt"
            data-disabled={!canRecLiquidations ? "true" : undefined}
            title={t("Record real-time forced liquidations to local storage")}
          >
            <TxCheckbox
              checked={recStreams.liquidations && canRecLiquidations}
              disabled={!canRecLiquidations}
              name={t("Liquidations")}
              onCheckedChange={checked => setRecStreams(prev => ({ ...prev, liquidations: checked }))}
            />
            <span>{t("Liquidations")}</span>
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
                <TxTh numeric>{t("Size")}</TxTh>
                <TxTh numeric>{t("Last data")}</TxTh>
                <TxTh numeric>{t("Gaps")}</TxTh>
                <TxTh align="right">{t("Action")}</TxTh>
              </tr>
            </thead>
            <tbody>
              {recordings.map(rec => {
                const isExchange = rec.scope === "exchange";
                return (
                  <tr key={rec.id}>
                    <TxTd>
                      <span className="mkb-dp-rec-sym">
                        <b>{isExchange ? exchangeRecordingLabel(rec) : rec.symbol}</b>
                        <span>
                          {isExchange
                            ? t("{n} symbols", { n: num(rec.symbolsCount ?? 0, 0) })
                            : marketLabel(rec.venueId ?? rec.venue)}
                        </span>
                      </span>
                    </TxTd>
                    <TxTd>{datasetKindLabel(rec.kind, null)}</TxTd>
                    <TxTd>{renderStatus(rec)}</TxTd>
                    <TxTd numeric>{num(rec.rows, 0)}</TxTd>
                    <TxTd numeric>{rec.bytes ? formatBytes(rec.bytes) : "—"}</TxTd>
                    <TxTd numeric title={rec.lastAt ?? undefined}>{formatLastDataTime(rec.lastAt)}</TxTd>
                    <TxTd numeric className={rec.gaps ? "gap" : undefined}>{rec.gaps ? num(rec.gaps, 0) : "–"}</TxTd>
                    <TxTd align="right">
                      <TxButton size="sm" variant="quiet" onClick={() => void stopRecording(rec.id)}>
                        <span>{t("Stop")}</span>
                      </TxButton>
                    </TxTd>
                  </tr>
                );
              })}
            </tbody>
          </TxTable>
        )}
      </div>
    </div>
  </div>;
}
