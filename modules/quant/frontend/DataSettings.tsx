/* Quant DataSettings toolbar chip: Universe, Interval (capability-driven for Strategy & Signal), Date range, Price adjustment. */
import { useRef, useState } from "react";
import { TxButton, TxIcon, TxIconButton, TxPopover } from "@talyx/sdk";
import "./shared/dataControls.css";
import { t } from "./i18n";
import {
  RESEARCH_KINDS, TIMEFRAMES, plain, symbolEntryDisplay, symbolEntryId, symbolEntryInstrument, universeText,
  type DataDefaults, type DataSettings,
} from "./objects";
import type { CapabilityOption } from "./shared/CapabilityOptionList";
import { useProjection } from "./shared/projection";
import { isEquityUniverse } from "./shared/FundamentalsControls";
import { signalUniverseFlags } from "./shared/universeMarkets";
import type { EventMode, IntrabarMode } from "./strategy/capabilities";
import {
  alignRunUpdatesForCapabilities,
  clearStaleUniverseFields,
  commonIntervals,
  dateCaption,
  defaultResearchData,
  errorMessage,
  extraSeriesOf,
  formatDerivedSeriesInput,
  historyBoundary,
  importMarketWatchlist,
  intervalName,
  isQuantSelectableInstrument,
  nextListName,
  parseDerivedSeriesInput,
  savesInTurn,
  universeOf,
  useCapabilities,
  useIndexMaterials,
  useResearchLists,
  verifiedEventModes,
  verifiedTimeframes,
  withSymbol,
  type CapabilityRow,
  type DataPanel,
  type EditorProps,
  type HistoryBoundary,
} from "./data/dataHelpers";
import { DateFields, DerivedSeriesPicker, HistoryStart, IntervalPopoverBody } from "./data/DerivedSeriesPicker";
import { QuantSymbolSearch } from "./data/QuantSymbolSearch";
import { UniverseEditor } from "./data/UniverseEditor";

export {
  DerivedSeriesPicker,
  HistoryStart,
  QuantSymbolSearch,
  UniverseEditor,
  alignRunUpdatesForCapabilities,
  clearStaleUniverseFields,
  dateCaption,
  defaultResearchData,
  extraSeriesOf,
  formatDerivedSeriesInput,
  historyBoundary,
  importMarketWatchlist,
  intervalName,
  isQuantSelectableInstrument,
  nextListName,
  parseDerivedSeriesInput,
  savesInTurn,
  useCapabilities,
  useIndexMaterials,
  useResearchLists,
  verifiedEventModes,
  verifiedTimeframes,
  withSymbol,
  type CapabilityRow,
  type DataPanel,
  type HistoryBoundary,
};

const fee = (rate: number) => `${plain(rate * 100, 4)}%`;

const ADJUSTMENTS = [
  { value: "split_dividend", label: t("Adjusted for splits and dividends"), caption: t("Adjusted") },
  { value: "split", label: t("Splits"), caption: t("Splits") },
  { value: "raw", label: t("Raw"), caption: t("Raw") },
] as const;

interface ChipProps extends EditorProps {
  defaults: DataDefaults | null;
  defaultsError: string | null;
  boundary: HistoryBoundary | null;
  timeframeOptions?: CapabilityOption[] | null;
  resolvedMarkets?: readonly string[];
  open: DataPanel | false;
  onOpenChange(open: DataPanel | false): void;
  onSave(data: DataSettings, runUpdates?: Record<string, unknown>): Promise<void>;
  alsoBuilt?: string | null;
  eventMode?: EventMode;
  intrabar?: IntrabarMode;
  onEventMode?(mode: EventMode): Promise<void> | void;
}

export function DataSettingsChip(props: ChipProps) {
  const {
    objectId, draft, ctx, api, kind, data, defaults, defaultsError, boundary, timeframeOptions, resolvedMarkets,
    open, onOpenChange, onSave, alsoBuilt, strategyCapabilities, eventMode = "bars", intrabar = "ohlc", onEventMode,
  } = props;
  const effectiveMarkets = (resolvedMarkets && resolvedMarkets.length > 0)
    ? resolvedMarkets
    : (strategyCapabilities?.markets && strategyCapabilities.markets.length > 0 ? strategyCapabilities.markets : undefined);
  const candidatesRec = data.candidates as Record<string, unknown> | undefined;
  const hasExplicitUniverse = Boolean(
    (effectiveMarkets && effectiveMarkets.length > 0)
    || data.symbols?.length
    || data.index
    || data.list
    || data.listId
    || data.candidates?.symbols?.length
    || data.candidates?.index
    || data.candidates?.list
    || candidatesRec?.listId,
  );
  const showPriceAdjustment = kind !== "allocation"
    && RESEARCH_KINDS.includes(kind)
    && (!hasExplicitUniverse || isEquityUniverse(data, effectiveMarkets));
  const universeFlags = signalUniverseFlags(data, effectiveMarkets);
  const hasPerpUniverse = universeFlags.resolved && universeFlags.hasPerp;
  const { items: lists, error: listsError } = useResearchLists(ctx, api);
  const indexes = useIndexMaterials(ctx);
  const symbols = data.symbols ?? [];
  const isStrategy = kind === "strategy";
  const hasBackendTimeframes = !isStrategy && Array.isArray(timeframeOptions) && timeframeOptions.length > 0;
  const first = isStrategy || hasBackendTimeframes || kind === "allocation" || open !== "interval" || symbols.length !== 1
    ? undefined
    : symbolEntryInstrument(symbols[0]);
  const { rows: capabilities, error: capabilityError } = useCapabilities(ctx, first);
  const ids = symbols.map(symbolEntryId);
  const lookup = !isStrategy && !hasBackendTimeframes && open === "interval" && !first && ids.length > 0;
  const shared = useProjection(lookup ? JSON.stringify([ids, false]) : "", () => commonIntervals(ctx, ids, false));
  const verified = lookup ? shared.value : capabilities && verifiedTimeframes(capabilities, false);
  const [multi, setMulti] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);

  const change = (next: DataPanel | false, add = false) => {
    if (busyRef.current) return;
    setError(null);
    setMulti(add);
    onOpenChange(next);
  };

  const commit = async (
    next: DataSettings,
    code?: string,
    runUpdates?: Record<string, unknown>,
    opts?: { keepOpen?: boolean },
  ): Promise<boolean> => {
    if (busyRef.current) return false;
    busyRef.current = true;
    setBusy(true);
    setError(null);
    const cleanedNext: DataSettings = ("freezeId" in (data as Record<string, unknown>) || "freezeId" in (next as Record<string, unknown>))
      ? { ...next, freezeId: null }
      : next;
    try {
      if (code === undefined) await onSave(cleanedNext, runUpdates);
      else await draft.transform(base => api.settings(base, { data: cleanedNext, universeCode: code }));
      busyRef.current = false;
      setBusy(false);
      setError(null);
      if (!opts?.keepOpen) {
        setMulti(false);
        onOpenChange(false);
      }
      return true;
    } catch (reason) {
      setError(errorMessage(reason));
      return false;
    } finally {
      busyRef.current = false;
      setBusy(false);
    }
  };

  const commitEventModeOnly = async (nextMode: EventMode): Promise<boolean> => {
    if (!onEventMode || busyRef.current) return false;
    busyRef.current = true;
    setBusy(true);
    setError(null);
    try {
      await onEventMode(nextMode);
      busyRef.current = false;
      setBusy(false);
      setError(null);
      onOpenChange(false);
      return true;
    } catch (reason) {
      setError(errorMessage(reason));
      return false;
    } finally {
      busyRef.current = false;
      setBusy(false);
    }
  };

  const venueSummary = (() => {
    if (!defaults) return boundary !== null ? "—" : defaultsError;
    if (defaults.instruments.length > 0) {
      const marketTypeLabel = (mt: string) =>
        mt === "swap" ? t("perpetual") : mt === "spot" ? t("spot") : mt === "cfd" ? t("CFD") : mt === "future" ? t("futures") : mt;
      const venues = [...new Set(defaults.instruments.map(item => `${item.venueLabel} ${marketTypeLabel(item.marketType)}`))].join(", ");
      const feePart = defaults.instruments.some(item => item.marketType === "cfd")
        ? t("Commission per lot, configured in Run settings")
        : defaults.account.fee === null
          ? (defaults.instruments.some(item => item.assetClass !== "equity" && item.assetClass !== "fund") ? t("Fees per symbol, from Market") : t("Stock commission and taxes follow instrument rules"))
          : t("Fees {maker} maker / {taker} taker", { maker: fee(defaults.account.fee.maker), taker: fee(defaults.account.fee.taker) });
      return `${venues} · ${feePart}`;
    }
    if (defaults.market) {
      const mLabel =
        defaults.market === "CRYPTO_PERP" ? t("Crypto perpetual")
          : defaults.market === "CRYPTO_SPOT" ? t("Crypto spot")
          : defaults.market === "CN" ? t("China A")
          : defaults.market === "US" ? t("US")
          : defaults.market === "HK" ? t("Hong Kong")
          : defaults.market === "TW" ? t("Taiwan")
          : defaults.market === "FX" ? t("FX")
          : defaults.market === "MT5_CFD" ? t("MT5 CFD")
          : defaults.market;
      return `${mLabel} · ${defaults.account.currency}${defaults.timezone ? ` · ${defaults.timezone}` : ""}`;
    }
    return "—";
  })();

  const label = symbols.length > 2
    ? t("{symbol} and {count} more", { symbol: symbolEntryDisplay(symbols[0]), count: symbols.length - 1 })
    : universeText(data, lists, indexes.items) ?? t("Choose symbols…");
  const adjustment = data.adjustment ?? "split_dividend";
  const select = (panel: DataPanel) => (opened: boolean) => change(opened ? panel : false);
  const fault = error && <p role="alert" className="qx-error">{error}</p>;
  const interval = isStrategy && eventMode !== "bars"
    ? intervalName(eventMode)
    : data.timeframe ? intervalName(data.timeframe) : t("Interval");
  const days = dateCaption(data);
  const intervalOptions: readonly string[] = data.index || data.candidates?.index ? ["1d"]
    : symbols.length ? verified ?? [] : TIMEFRAMES;

  return (
    <div className="qd-controls">
      {kind !== "allocation" && (
        <>
          <TxButton size="sm" variant="quiet" className="qd-symbol-btn" title={label} onClick={() => change("symbols")}>
            <span className="qd-cut">{label}</span><TxIcon name="chevron" className="qd-chevron" />
          </TxButton>
          {universeOf(data) === "symbols" && symbols.length > 0 && (
            <TxIconButton size="sm" label={t("Add symbols")} icon="plus" onClick={() => change("symbols", true)} />
          )}
          {open === "symbols" && (
            <UniverseEditor
              {...{ objectId, draft, ctx, api, kind, data, lists, indexes, busy, strategyCapabilities, eventMode, intrabar }}
              error={error ?? listsError}
              multiple={multi}
              onClose={() => change(false)}
              onApply={commit}
            />
          )}
          <TxPopover
            flush
            open={open === "interval"}
            onOpenChange={select("interval")}
            className="qd-options"
            label={t("Interval")}
            trigger={<TxButton size="sm" variant="quiet" title={t("Interval")}><span>{interval}</span><TxIcon name="chevron" className="qd-chevron" /></TxButton>}
          >
            <IntervalPopoverBody
              ctx={ctx}
              data={data}
              ids={ids}
              isStrategy={isStrategy}
              hasPerpUniverse={hasPerpUniverse}
              strategyCapabilities={strategyCapabilities}
              timeframeOptions={timeframeOptions}
              eventMode={eventMode}
              intrabar={intrabar}
              busy={busy}
              hasEventModeHandler={Boolean(onEventMode)}
              intervalOptions={intervalOptions}
              verifiedLoaded={Boolean(verified)}
              capabilityError={capabilityError || shared.error}
              capabilities={capabilities}
              venueSummary={venueSummary}
              alsoBuilt={alsoBuilt}
              fault={fault}
              onClose={() => change(false)}
              onCommit={commit}
              onCommitEventMode={commitEventModeOnly}
            />
          </TxPopover>
        </>
      )}
      <TxPopover
        flush
        open={open === "date"}
        onOpenChange={select("date")}
        className="qd-date-pop"
        label={t("Range")}
        trigger={
          <TxButton size="sm" variant="quiet" title={days} aria-label={days}>
            <span className="qd-long">{days}</span><span className="qd-short">{t("Range")}</span><TxIcon name="chevron" className="qd-chevron" />
          </TxButton>
        }
      >
        <div className="tx-popover-scroll qd-date-scroll">
          <DateFields data={data} boundary={boundary} busy={busy} onApply={commit} onCancel={() => change(false)} />
          {fault}
        </div>
      </TxPopover>
      {showPriceAdjustment && (
        <TxPopover
          flush
          open={open === "adjustment"}
          onOpenChange={select("adjustment")}
          label={t("Prices")}
          className="qd-options"
          trigger={
            <TxButton size="sm" variant="quiet" title={t("Prices")}>
              <span className="qd-long">{ADJUSTMENTS.find(item => item.value === adjustment)?.caption}</span>
              <span className="qd-short">{t("Prices")}</span><TxIcon name="chevron" className="qd-chevron" />
            </TxButton>
          }
        >
          <div className="tx-popover-scroll qd-options-scroll">
            {ADJUSTMENTS.map(item => (
              <TxButton
                key={item.value}
                variant="row"
                size="sm"
                disabled={busy}
                aria-pressed={item.value === adjustment}
                onClick={() => { if (item.value === adjustment) change(false); else void commit({ ...data, adjustment: item.value }); }}
              >
                {item.label}
              </TxButton>
            ))}
            {fault}
          </div>
        </TxPopover>
      )}
      {data.freezeId && (
        <span className="qd-freeze">
          <span className="qd-freeze-label" title={t("Pinned snapshot: {id}", { id: data.freezeId })}>
            {t("Pinned snapshot")}
          </span>
          <TxButton size="sm" variant="quiet" disabled={busy} onClick={() => void commit({ ...data, freezeId: null })}>
            {t("Use fresh data")}
          </TxButton>
        </span>
      )}
    </div>
  );
}
