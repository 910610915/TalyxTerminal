/* Quant's instrument picker over Market's search action (plain-text market/kind metadata, no bordered pills). */
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { TxButton, TxEmpty, TxIcon, TxSearch, TxSkeleton, TxTabs, type ModuleContext } from "@talyx/sdk";
import { createClient as marketClient, type ContractTypes as MarketTypes } from "../../../market/public/ts/types";
import { t } from "../i18n";
import type { Instrument, Kind } from "../objects";
import type { StrategyCapabilities } from "../strategy/capabilities";
import { errorMessage, isQuantSelectableInstrument } from "./dataHelpers";

const SEARCH_ASSETS = [
  { value: "", label: t("All") },
  { value: "crypto", label: t("Crypto") },
  { value: "equity", label: t("Stocks") },
  { value: "fund", label: t("Funds") },
  { value: "index", label: t("Indices") },
  { value: "fx", label: t("Forex") },
];

const SEARCH_KINDS: Record<string, string> = {
  equity: t("Stock"),
  fund: t("Fund"),
  index: t("Index"),
  fx: t("Forex"),
  commodity: t("Commodity"),
  precious_metal: t("Metal"),
  spot: t("Spot"),
  swap: t("Perpetual"),
  cfd: t("CFD"),
  future: t("Futures"),
  option: t("Options"),
};

export function QuantSymbolSearch({
  ctx,
  kind = "strategy",
  capabilities,
  onSelected,
  onClosed,
  selected,
}: {
  kind?: Kind;
  capabilities?: StrategyCapabilities | null;
  selected?: ReadonlySet<string>;
  ctx: ModuleContext;
  onSelected(instrument: Instrument): void;
  onClosed(): void;
}) {
  const [query, setQuery] = useState("");
  const [asset, setAsset] = useState("");
  const [results, setResults] = useState<MarketTypes["instruments.search"]["output"]["results"]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [active, setActive] = useState<string | null>(null);
  const latest = useRef(0);
  const listId = useId();
  const market = useMemo(() => marketClient(ctx), [ctx]);
  const assetTabs = useMemo(
    () => (kind === "strategy" ? SEARCH_ASSETS.filter(item => item.value !== "index") : SEARCH_ASSETS),
    [kind],
  );

  const buildRequest = (after: string | null): MarketTypes["instruments.search"]["input"] => ({
    query: query.trim(),
    limit: 50,
    cursor: after,
    ...(asset ? { assetClass: asset === "crypto" ? ["crypto", "tokenized_equity"] : asset === "fx" ? ["fx", "precious_metal", "commodity"] : [asset] } : {}),
  } as MarketTypes["instruments.search"]["input"]);

  useEffect(() => {
    const id = ++latest.current;
    setActive(null);
    setError(null);
    setResults([]);
    setCursor(null);
    if (!query.trim()) {
      setResults([]);
      setCursor(null);
      setLoading(false);
      return;
    }
    setLoading(true);
    const timer = setTimeout(async () => {
      try {
        const page = await market["instruments.search"](buildRequest(null));
        if (latest.current !== id) return;
        setResults(page.results.filter(item => isQuantSelectableInstrument(item.instrument, kind, capabilities)));
        setCursor(page.nextCursor);
      } catch (reason) {
        if (latest.current === id) setError(errorMessage(reason));
      } finally {
        if (latest.current === id) setLoading(false);
      }
    }, 120);
    return () => clearTimeout(timer);
  }, [query, asset, kind, market, capabilities]);

  const loadMore = async () => {
    const id = latest.current;
    try {
      const page = await market["instruments.search"](buildRequest(cursor));
      if (latest.current !== id) return;
      setResults(prev => [...prev, ...page.results.filter(item => isQuantSelectableInstrument(item.instrument, kind, capabilities))]);
      setCursor(page.nextCursor);
    } catch (reason) {
      setError(errorMessage(reason));
    }
  };

  return (
    <div className="qx-search">
      <TxSearch
        value={query}
        onValueChange={setQuery}
        autoFocus
        data-autofocus=""
        placeholder={t("Search symbol")}
        aria-label={t("Search symbol")}
        role="combobox"
        aria-autocomplete="list"
        aria-expanded={results.length > 0}
        aria-controls={listId}
        onKeyDown={event => {
          if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault();
            if (!results.length) return;
            const idx = results.findIndex(item => item.instrument.instrumentId === active);
            const step = event.key === "ArrowDown" ? 1 : -1;
            setActive(results[idx < 0 ? (step > 0 ? 0 : results.length - 1) : (idx + step + results.length) % results.length].instrument.instrumentId);
          } else if (event.key === "Enter") {
            const chosen = results.find(item => item.instrument.instrumentId === active) ?? results[0];
            if (chosen && !loading) {
              event.preventDefault();
              onSelected(chosen.instrument);
            }
          } else if (event.key === "Escape") {
            event.preventDefault();
            event.stopPropagation();
            onClosed();
          }
        }}
      />
      <TxTabs value={asset} options={assetTabs} onChange={setAsset} />
      {loading && !results.length && <TxSkeleton width="70%" />}
      {error && <p role="alert" className="qx-error">{error}</p>}
      {!query.trim() && <TxEmpty title={t("Search for a symbol")} text={t("Type a code or a name, such as BTCUSDT, AAPL or 00700.")} />}
      {!loading && !error && query.trim() && !results.length && <TxEmpty title={t("No matches")} text={t("Nothing matches \"{query}\".", { query: query.trim() })} />}
      {(results.length > 0 || cursor !== null) && (
        <div id={listId} role="listbox" aria-multiselectable={!!selected} aria-label={t("Instruments")} className="qx-search-results">
          {results.map(item => {
            const inst = item.instrument;
            const kindTag = inst.marketType === "cfd"
              ? SEARCH_KINDS.cfd
              : inst.identityVersion === 2
                ? (SEARCH_KINDS[inst.assetClass] ?? inst.assetClass)
                : (SEARCH_KINDS[inst.marketType] ?? inst.marketType);
            return (
              <TxButton
                key={inst.instrumentId}
                variant="quiet"
                role="option"
                aria-selected={selected ? selected.has(inst.instrumentId) : inst.instrumentId === active}
                className="qx-search-row"
                data-active={inst.instrumentId === active || undefined}
                onClick={() => onSelected(inst)}
                onFocus={() => setActive(inst.instrumentId)}
              >
                <span className="qx-search-sym">{selected?.has(inst.instrumentId) && <TxIcon name="check" />}{inst.displaySymbol}</span>
                <span className="qx-search-name">{inst.name ?? inst.base ?? inst.symbol}</span>
                <span className="qx-search-kind">{kindTag}</span>
                <span className="qx-search-venue">{inst.venueName ?? inst.venueId}</span>
              </TxButton>
            );
          })}
          {cursor !== null && <TxButton size="sm" variant="quiet" onClick={() => void loadMore()}>{t("More matches")}</TxButton>}
        </div>
      )}
    </div>
  );
}
