/* Market Data panel · Get data tab · Target selection pane: Symbols search/picker and Lists/Markets selector
   with failed-crypto retry banner and delisted-instruments toggle. */
import { Fragment, useContext, useEffect, useMemo, useRef, useState } from "react";
import {
  ModuleContextProvider, TxButton, TxCheckbox, TxEmpty, TxIcon, TxIconButton, TxSearch, TxSegmented,
} from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import { createClient } from "../../public/ts/types";
import { t } from "../i18n";
import { errorText, marketCall } from "../panel/data";
import {
  instrumentToSymbol,
  symbolVenueBadge,
  type GetListsPayload,
  type InitialDownloadSymbol,
  type LiveSourceRow,
  type PickedList,
  type TargetTab,
} from "./dataPanelShared";
import { num } from "./format";
import { sourceErrorHint } from "./sourceHealth";

export interface TargetListGroups {
  wlItems: PickedList[];
  screenItems: PickedList[];
  idxItems: PickedList[];
  equityItems: PickedList[];
  cryptoItems: PickedList[];
}

export function groupListsForTargetPane(lists: GetListsPayload | null): TargetListGroups {
  const wlItems: PickedList[] = (lists?.watchlists ?? [])
    .filter(w => w.count > 0)
    .map(w => ({
      key: `wl:${w.id}`, label: w.name, count: w.count, market: w.market, kind: "watchlist",
      id: w.id, symbols: w.symbols, items: w.items, venue: w.venue, marketType: w.marketType,
      supportsDelisted: w.supportsDelisted, capabilities: w.capabilities,
    }));
  const screenItems: PickedList[] = (lists?.screens ?? []).map(sc => ({
    key: `screen:${sc.id}`, label: sc.name, count: null, market: sc.market, kind: "screen",
    id: sc.id, targetMarket: sc.targetMarket ?? null, symbols: sc.symbols ?? undefined,
    venue: sc.venue, marketType: sc.marketType, capabilities: sc.capabilities,
  }));
  const idxItems: PickedList[] = (lists?.indices ?? [])
    .filter(i => i.count > 0)
    .map(i => ({
      key: `index:${i.id}`, label: i.name, count: i.count, market: i.market, kind: "index",
      id: i.id, indexSymbol: i.symbol,
    }));
  const rawEquity = lists?.equityMarkets ?? (lists?.markets ?? []).filter(m => m.market !== "crypto");
  const rawCrypto = lists?.cryptoMarkets ?? (lists?.markets ?? []).filter(m => m.market === "crypto");
  const equityItems: PickedList[] = rawEquity
    .filter(m => m.count > 0)
    .map(m => ({
      key: `mkt:${m.id}`, label: m.name, count: m.count, market: m.market, kind: "market",
      id: m.id, supportsDelisted: m.supportsDelisted, venue: m.venue, marketType: m.marketType,
    }));
  const cryptoItems: PickedList[] = rawCrypto
    .filter(m => m.count > 0)
    .map(m => ({
      key: `mkt:${m.id}`, label: m.name, count: m.count, market: m.market, kind: "market",
      id: m.id, supportsDelisted: m.supportsDelisted, venue: m.venue, marketType: m.marketType,
    }));
  return { wlItems, screenItems, idxItems, equityItems, cryptoItems };
}

export function defaultPickedList(groups: TargetListGroups): PickedList | null {
  const candidates = [
    ...groups.idxItems,
    ...groups.equityItems,
    ...groups.cryptoItems,
    ...groups.wlItems,
    ...groups.screenItems,
  ];
  return candidates[0] ?? null;
}

export function formatTargetSummaryLabel(params: {
  targetTab: TargetTab;
  pickedSymbols: readonly InitialDownloadSymbol[];
  pickedList: PickedList | null;
  resolvingScreen: boolean;
  effectiveCount: number | null;
}): string {
  const { targetTab, pickedSymbols, pickedList, resolvingScreen, effectiveCount } = params;
  if (targetTab === "symbols") {
    if (pickedSymbols.length === 0) return "—";
    if (pickedSymbols.length === 1) return pickedSymbols[0]!.label;
    return t("{first} +{rest} symbols", { first: pickedSymbols[0]!.symbol, rest: pickedSymbols.length - 1 });
  }
  if (!pickedList) return "—";
  if (resolvingScreen) return `${pickedList.label} · ${t("Loading…")}`;
  return effectiveCount != null ? `${pickedList.label} · ${num(effectiveCount, 0)}` : pickedList.label;
}

export interface DataGetTargetPaneProps {
  active: boolean;
  targetTab: TargetTab;
  onTargetTabChange: (next: TargetTab) => void;
  pickedSymbols: readonly InitialDownloadSymbol[];
  onTogglePickedSymbol: (sym: InitialDownloadSymbol) => void;
  onClearPickedSymbols: () => void;
  allGroups: TargetListGroups;
  pickedList: PickedList | null;
  onPickList: (item: PickedList) => void;
  failedCryptoSources: readonly LiveSourceRow[];
  canIncludeDelisted: boolean;
  includeDelisted: boolean;
  onIncludeDelistedChange: (next: boolean) => void;
  onRefresh: () => void;
  onReloadLists: () => void;
  onError: (msg: string | null) => void;
}

export function DataGetTargetPane({
  active,
  targetTab,
  onTargetTabChange,
  pickedSymbols,
  onTogglePickedSymbol,
  onClearPickedSymbols,
  allGroups,
  pickedList,
  onPickList,
  failedCryptoSources,
  canIncludeDelisted,
  includeDelisted,
  onIncludeDelistedChange,
  onRefresh,
  onReloadLists,
  onError,
}: DataGetTargetPaneProps) {
  const ctx = useContext(ModuleContextProvider)!;
  const [symQuery, setSymQuery] = useState("");
  const [symHits, setSymHits] = useState<InitialDownloadSymbol[]>([]);
  const [retryingSources, setRetryingSources] = useState(false);
  const symReqIdRef = useRef(0);

  useEffect(() => {
    if (!active) return;
    const q = symQuery.trim();
    if (!q) {
      symReqIdRef.current += 1;
      setSymHits([]);
      return;
    }
    const seq = ++symReqIdRef.current;
    const timer = window.setTimeout(() => {
      void createClient(ctx)["instruments.search"]({ query: q, limit: 20 }).then(page => {
        if (symReqIdRef.current !== seq) return;
        setSymHits(page.results.map(r => instrumentToSymbol(r.instrument as Instrument)));
      }).catch(err => {
        if (symReqIdRef.current === seq) {
          setSymHits([]);
          onError(errorText(err));
        }
      });
    }, 150);
    return () => {
      window.clearTimeout(timer);
      symReqIdRef.current += 1;
    };
  }, [active, ctx, symQuery, onError]);

  const retryFailedCrypto = async () => {
    const ids = failedCryptoSources.map(s => s.source.sourceId);
    if (!ids.length) return;
    setRetryingSources(true);
    onError(null);
    try {
      await marketCall(ctx, "write_source", { operation: { op: "test", sources: [ids[0]!, ...ids.slice(1)] } });
      onRefresh();
      onReloadLists();
    } catch (err) {
      onError(errorText(err));
    } finally {
      setRetryingSources(false);
    }
  };

  const renderListGroup = (title: string, items: PickedList[]) => items.length > 0 ? <Fragment key={title}>
    <div className="tx-menu-label">{title}</div>
    {items.map(item => <div key={item.key} className="mkb-dp-pick" role="option" aria-selected={pickedList?.key === item.key}
      data-on={pickedList?.key === item.key ? "" : undefined} onClick={() => onPickList(item)}>
      <span className="mkb-dp-pick-label" title={item.label}>{item.label}</span>
      {item.count != null && <span className="mkb-num">{num(item.count, 0)}</span>}
    </div>)}
  </Fragment> : null;

  const hasVisibleLists = allGroups.wlItems.length + allGroups.screenItems.length
    + allGroups.idxItems.length + allGroups.equityItems.length + allGroups.cryptoItems.length > 0;
  const pickedIdSet = useMemo(() => new Set(pickedSymbols.map(s => s.instrumentId)), [pickedSymbols]);

  return (
    <section className="mkb-dp-get-col">
      <div className="mkb-dp-target-head">
        <h3>{t("Target")}</h3>
        <TxSegmented
          size="sm"
          label={t("Target")}
          value={targetTab}
          onChange={next => { onTargetTabChange(next); onError(null); }}
          options={[
            { value: "symbols" as const, label: t("Symbols") },
            { value: "lists" as const, label: t.c("download", "Lists") },
          ]}
        />
      </div>
      {targetTab === "symbols" ? (
        <div className="mkb-dp-sym-split">
          <div className="mkb-dp-find">
            <TxSearch value={symQuery} onValueChange={setSymQuery} placeholder={t("Search symbols…")} />
          </div>
          {symQuery.trim() && (
            <div className="mkb-dp-search-hits" data-compact={pickedSymbols.length > 0 ? "true" : undefined} role="listbox" aria-label={t("Search results")}>
              {symHits.length > 0 ? symHits.map(hit => {
                const selected = pickedIdSet.has(hit.instrumentId);
                return (
                  <div key={hit.instrumentId} className="mkb-dp-pick" role="option" aria-selected={selected}
                    data-on={selected ? "" : undefined} onClick={() => onTogglePickedSymbol(hit)}>
                    <span className="mkb-dp-pick-label" title={hit.label}>{hit.label}</span>
                    <span className="mkb-dp-hit-meta">
                      <span>{symbolVenueBadge(hit)}</span>
                      {selected && <TxIcon name="check" />}
                    </span>
                  </div>
                );
              }) : <TxEmpty title={t("No matches")} />}
            </div>
          )}
          <div className="mkb-dp-picked-sec">
            <div className="mkb-dp-picked-bar">
              <span>{t("Selected ({n})", { n: pickedSymbols.length })}</span>
              {pickedSymbols.length > 0 && (
                <TxButton size="sm" variant="quiet" onClick={onClearPickedSymbols}>
                  <span>{t("Clear")}</span>
                </TxButton>
              )}
            </div>
            <div className="mkb-dp-picked-list">
              {pickedSymbols.length > 0 ? pickedSymbols.map(sym => (
                <div key={sym.instrumentId} className="mkb-dp-picked-row">
                  <span className="sym" title={sym.label}>{sym.label}</span>
                  <span className="ven">{symbolVenueBadge(sym)}</span>
                  <TxIconButton size="sm" icon="close" label={t("Remove")} onClick={() => onTogglePickedSymbol(sym)} />
                </div>
              )) : !symQuery.trim() ? (
                <TxEmpty title={t("Search to add symbols")} />
              ) : null}
            </div>
          </div>
        </div>
      ) : (
        <>
          <div className="mkb-dp-list" role="listbox" aria-label={t.c("download", "Lists")}>
            {hasVisibleLists || failedCryptoSources.length > 0 ? <>
              {renderListGroup(t("My watchlists"), allGroups.wlItems)}
              {renderListGroup(t("Screens"), allGroups.screenItems)}
              {renderListGroup(t("Index members, with history"), allGroups.idxItems)}
              {renderListGroup(t("Markets"), allGroups.equityItems)}
              {(allGroups.cryptoItems.length > 0 || failedCryptoSources.length > 0) && (
                <Fragment>
                  <div className="tx-menu-label">{t("Crypto exchanges")}</div>
                  {allGroups.cryptoItems.map(item => (
                    <div key={item.key} className="mkb-dp-pick" role="option" aria-selected={pickedList?.key === item.key}
                      data-on={pickedList?.key === item.key ? "" : undefined} onClick={() => onPickList(item)}>
                      <span className="mkb-dp-pick-label" title={item.label}>{item.label}</span>
                      {item.count != null && <span className="mkb-num">{num(item.count, 0)}</span>}
                    </div>
                  ))}
                  {failedCryptoSources.length > 0 && (
                    <div className="mkb-dp-failed-box" role="status">
                      <div
                        className="mkb-dp-failed-row"
                        title={failedCryptoSources.map(s => `${t(s.source.name)}: ${sourceErrorHint(s) ?? t("Unreachable")}`).join("\n")}
                      >
                        <TxIcon name="alert" />
                        <span className="mkb-dp-failed-names">
                          {t("{venues} unreachable", { venues: failedCryptoSources.map(s => t(s.source.name)).join(", ") })}
                        </span>
                      </div>
                      <div className="mkb-dp-failed-acts">
                        <TxButton size="sm" variant="quiet" loading={retryingSources} onClick={() => void retryFailedCrypto()}>
                          <span>{t("Retry")}</span>
                        </TxButton>
                        <TxButton size="sm" variant="quiet" onClick={() => ctx.platform?.settings?.open("general")}>
                          <span>{t("Network settings")}</span>
                        </TxButton>
                      </div>
                    </div>
                  )}
                </Fragment>
              )}
            </> : <TxEmpty title={t("No enabled source covers it")} />}
          </div>
          {canIncludeDelisted && <div className="mkb-dp-delisted">
            <label className="mkb-dp-kind-row">
              <TxCheckbox checked={includeDelisted} onCheckedChange={onIncludeDelistedChange} name={t("Include delisted")} />
              <span className="n">{t("Include delisted")}</span><span className="s" /><span className="h" />
            </label>
          </div>}
        </>
      )}
    </section>
  );
}
