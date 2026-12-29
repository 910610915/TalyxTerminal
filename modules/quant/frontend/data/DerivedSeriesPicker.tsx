/* Derived series picker, Date range popover fields, and Interval popover content for DataSettings. */
import { useEffect, useMemo, useState, type ReactNode } from "react";
import { TxButton, TxInput, TxSearch, TxSegmented, TxSelect, TxSkeleton, TxTooltip, type ModuleContext } from "@talyx/sdk";
import { createClient as marketClient, type DerivedCatalogItem } from "../../../market/public/ts/types";
import { t } from "../i18n";
import { lastFullDay, monthsBack, rangeLabel, type DataSettings, type Timeframe } from "../objects";
import { CapabilityOptionList, type CapabilityOption } from "../shared/CapabilityOptionList";
import { dayRead } from "../shared/DayInput";
import type { EventMode, ExtendedDataSettings, IntrabarMode, StrategyCapabilities } from "../strategy/capabilities";
import {
  EXTRA_TOGGLES,
  RANGES,
  extraSeriesOf,
  firstFullDay,
  formatDerivedSeriesInput,
  intervalName,
  parseDerivedSeriesInput,
  type CapabilityRow,
  type HistoryBoundary,
} from "./dataHelpers";

export function HistoryStart({ boundary, onStart }: { boundary: HistoryBoundary; onStart?(since: string): void }) {
  return (
    <div className="qx-history-start">
      <span>{boundary.reason}</span>
      {onStart && (
        <TxButton size="sm" onClick={() => onStart(boundary.earliestDate ?? firstFullDay(boundary.earliestAt))}>
          {t("Start on {earliestDate}", { earliestDate: boundary.earliestDate ?? firstFullDay(boundary.earliestAt) })}
        </TxButton>
      )}
    </div>
  );
}

function bindingLabel(binding: DerivedCatalogItem["binding"]): string {
  if (binding === "instrument") return t("Instrument");
  if (binding === "asset") return t("Asset");
  return t("Global");
}

export interface DerivedSeriesSelection {
  provider: string;
  key: string;
  scope?: string | null;
  timeframe?: string | null;
  alias?: string | null;
}

/** Searchable derived series selector backed by `market.read_derived_catalog`, with manual fallback only when catalog is empty/unavailable. */
export function DerivedSeriesPicker({
  ctx,
  instrumentId,
  selected,
  busy,
  onChange,
}: {
  ctx: ModuleContext;
  instrumentId?: string | null;
  selected: DerivedSeriesSelection[];
  busy: boolean;
  onChange(next: DerivedSeriesSelection[]): void;
}) {
  const market = useMemo(() => marketClient(ctx), [ctx]);
  const [query, setQuery] = useState("");
  const [catalog, setCatalog] = useState<{ key: string; items: DerivedCatalogItem[]; loaded: boolean; failed: boolean }>({
    key: "",
    items: [],
    loaded: false,
    failed: false,
  });
  const selectedFormatted = formatDerivedSeriesInput(selected);
  const [manualDraft, setManualDraft] = useState(selectedFormatted);
  useEffect(() => { setManualDraft(selectedFormatted); }, [selectedFormatted]);

  const reqKey = instrumentId ?? "";
  useEffect(() => {
    let alive = true;
    void market.read_derived_catalog({
      limit: 100,
      ...(instrumentId ? { instrumentId } : {}),
    }).then(
      res => {
        if (alive) setCatalog({ key: reqKey, items: Array.isArray(res.items) ? res.items : [], loaded: true, failed: false });
      },
      () => {
        if (alive) setCatalog({ key: reqKey, items: [], loaded: true, failed: true });
      },
    );
    return () => { alive = false; };
  }, [market, reqKey, instrumentId]);

  const ready = catalog.key === reqKey && catalog.loaded;
  const items = catalog.key === reqKey ? catalog.items : [];
  const selectedIds = useMemo(
    () => new Set(parseDerivedSeriesInput(selectedFormatted).map(s => `${s.provider}:${s.key}`)),
    [selectedFormatted],
  );
  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return items;
    return items.filter(item =>
      item.label.toLowerCase().includes(q)
      || `${item.provider}:${item.key}`.toLowerCase().includes(q)
      || item.binding.toLowerCase().includes(q)
      || (item.unit ?? "").toLowerCase().includes(q)
      || (item.description ?? "").toLowerCase().includes(q),
    );
  }, [items, query]);

  const toggle = (item: DerivedCatalogItem) => {
    const id = `${item.provider}:${item.key}`;
    const next: DerivedSeriesSelection[] = selectedIds.has(id)
      ? selected.filter(s => `${s.provider}:${s.key}` !== id)
      : [
          ...selected,
          {
            provider: item.provider,
            key: item.key,
            scope: item.binding === "global" ? "global" : "instrument",
            ...(item.defaultTimeframe ? { timeframe: item.defaultTimeframe } : {}),
          },
        ];
    onChange(next);
  };

  if (!ready) {
    return (
      <div className="qd-derived-row">
        <TxSkeleton width="75%" />
      </div>
    );
  }

  if (catalog.failed || items.length === 0) {
    return (
      <div className="qd-derived-row">
        <TxInput
          aria-label={t("Derived series (provider:key)")}
          placeholder={t("Derived series (provider:key)")}
          disabled={busy}
          value={manualDraft}
          onChange={e => setManualDraft(e.target.value)}
          onBlur={() => {
            const parsed = parseDerivedSeriesInput(manualDraft);
            if (formatDerivedSeriesInput(parsed) !== formatDerivedSeriesInput(selected)) {
              const existingById = new Map(selected.map(s => [`${s.provider}:${s.key}`, s]));
              onChange(parsed.map(item => existingById.get(`${item.provider}:${item.key}`) ?? item));
            }
          }}
        />
      </div>
    );
  }

  return (
    <div className="qd-derived-picker">
      <div className="qd-derived-row">
        <TxSearch
          value={query}
          onValueChange={setQuery}
          placeholder={t("Search derived series")}
          aria-label={t("Search derived series")}
        />
      </div>
      <div className="qd-derived-list">
        {filtered.length === 0 ? (
          <span className="qd-context">{t("No matching derived series")}</span>
        ) : (
          filtered.slice(0, 50).map(item => {
            const code = `${item.provider}:${item.key}`;
            const active = selectedIds.has(code);
            const meta = [bindingLabel(item.binding), item.unit].filter(Boolean).join(" · ");
            return (
              <TxButton
                key={item.id || code}
                size="sm"
                variant="row"
                className="qd-derived-item"
                disabled={busy}
                aria-pressed={active}
                title={item.description ?? code}
                onClick={() => toggle(item)}
              >
                <span className="qd-derived-main">
                  <span className="qd-opt-label">{item.label}</span>
                  <span className="qd-derived-code">{code}</span>
                </span>
                <span className="qd-derived-meta">{meta}</span>
              </TxButton>
            );
          })
        )}
      </div>
    </div>
  );
}

export function DateFields({
  data,
  boundary,
  busy,
  onApply,
  onCancel,
}: {
  data: DataSettings;
  boundary: HistoryBoundary | null;
  busy: boolean;
  onApply(next: DataSettings): void;
  onCancel(): void;
}) {
  const [start, setStart] = useState(data.since ?? "");
  const [end, setEnd] = useState(data.until ?? "latest");
  const since = dayRead(start);
  const until = end === "latest" ? "latest" : dayRead(end);
  const invalid = !since || !until || since > (until === "latest" ? lastFullDay() : until);
  const range = since && until === "latest" ? rangeLabel(since, until) : "";
  return (
    <div className="qd-dates">
      <TxSegmented
        label={t("Range")}
        value={range}
        options={RANGES.map(([label]) => ({ value: label, label }))}
        onChange={label => {
          setStart(monthsBack(RANGES.find(item => item[0] === label)![1]));
          setEnd("latest");
        }}
      />
      <label>
        {t("From")}
        <TxInput
          value={start}
          aria-label={t("From")}
          placeholder="YYYY-MM-DD"
          aria-invalid={!since || undefined}
          onChange={event => setStart(event.target.value)}
        />
      </label>
      <label>
        {t("To")}
        <TxSelect
          aria-label={t("To")}
          value={end === "latest" ? "latest" : "date"}
          onChange={event => setEnd(event.target.value === "latest" ? "latest" : lastFullDay())}
        >
          <option value="latest">{t("Latest close")}</option>
          <option value="date">{t("A date")}</option>
        </TxSelect>
      </label>
      {end !== "latest" && (
        <TxInput
          value={end}
          aria-label={t("End date")}
          placeholder="YYYY-MM-DD"
          aria-invalid={!until || undefined}
          onChange={event => setEnd(event.target.value)}
        />
      )}
      {data.freezeId && (
        <div className="qd-freeze-row">
          <span className="qd-freeze-label" title={t("Pinned snapshot: {id}", { id: data.freezeId })}>
            {t("Pinned snapshot")}
          </span>
          <TxButton size="sm" variant="quiet" disabled={busy} onClick={() => onApply({ ...data, freezeId: null })}>
            {t("Use fresh data")}
          </TxButton>
        </div>
      )}
      {boundary && <HistoryStart boundary={boundary} onStart={setStart} />}
      {invalid && start && <span role="alert" className="qx-error">{t("Choose valid dates in chronological order.")}</span>}
      <div className="qx-data-foot">
        <span className="tx-spacer" />
        <TxButton size="sm" disabled={busy} onClick={onCancel}>{t("Cancel")}</TxButton>
        <TxButton
          size="sm"
          variant="primary"
          loading={busy}
          disabled={invalid}
          onClick={() => {
            if (since && until && !invalid) {
              const rec = data as Record<string, unknown>;
              const next: Record<string, unknown> = { ...data, since, until };
              if ("start" in rec) next.start = null;
              if ("end" in rec) next.end = null;
              if ("freezeId" in rec || data.freezeId) next.freezeId = null;
              onApply(next as DataSettings);
            }
          }}
        >
          {t("Apply")}
        </TxButton>
      </div>
    </div>
  );
}

export function IntervalPopoverBody({
  ctx,
  data,
  ids,
  isStrategy,
  hasPerpUniverse = false,
  strategyCapabilities,
  timeframeOptions,
  eventMode,
  intrabar = "ohlc",
  busy,
  hasEventModeHandler,
  intervalOptions,
  verifiedLoaded,
  capabilityError,
  capabilities,
  venueSummary,
  alsoBuilt,
  fault,
  onClose,
  onCommit,
  onCommitEventMode,
}: {
  ctx: ModuleContext;
  data: DataSettings;
  ids: string[];
  isStrategy: boolean;
  hasPerpUniverse?: boolean;
  strategyCapabilities?: StrategyCapabilities | null;
  timeframeOptions?: CapabilityOption[] | null;
  eventMode: EventMode;
  intrabar?: IntrabarMode;
  busy: boolean;
  hasEventModeHandler: boolean;
  intervalOptions: readonly string[];
  verifiedLoaded: boolean;
  capabilityError: string | null;
  capabilities: CapabilityRow[] | null;
  venueSummary: string | null;
  alsoBuilt?: string | null;
  fault: ReactNode;
  onClose(): void;
  onCommit(next: DataSettings, code?: string, runUpdates?: Record<string, unknown>, opts?: { keepOpen?: boolean }): Promise<boolean>;
  onCommitEventMode(nextMode: EventMode): Promise<boolean>;
}) {
  const extData = data as ExtendedDataSettings;
  const strategyTfChoices = useMemo(() => {
    if (!isStrategy) return null;
    if (data.index || data.candidates?.index) {
      return [{ id: "1d", enabled: true, reason: null, subMinute: false }];
    }
    return strategyCapabilities?.timeframes ?? [];
  }, [isStrategy, data.index, data.candidates?.index, strategyCapabilities?.timeframes]);

  const strategyEventChoices = useMemo(
    () => (isStrategy ? (strategyCapabilities?.eventModes ?? []).filter(m => m.id === "quotes" || m.id === "trades") : []),
    [isStrategy, strategyCapabilities?.eventModes],
  );
  const barsEventCap = useMemo(
    () => (isStrategy ? strategyCapabilities?.eventModes?.find(m => m.id === "bars") ?? null : null),
    [isStrategy, strategyCapabilities?.eventModes],
  );
  const availableExtras = useMemo(() => {
    if (!isStrategy || !strategyCapabilities?.derivatives) return [];
    const deriv = strategyCapabilities.derivatives;
    return EXTRA_TOGGLES.filter(item => Boolean(deriv[item.flag]));
  }, [isStrategy, strategyCapabilities?.derivatives]);
  const activeExtras = extData.extras ?? [];
  const hasBackendTimeframes = !isStrategy && Array.isArray(timeframeOptions) && timeframeOptions.length > 0;

  return (
    <div className="tx-popover-scroll qd-options-scroll">
      {isStrategy && strategyTfChoices ? (
        <>
          {strategyEventChoices.length > 0 && hasEventModeHandler && (
            <div className="qd-group">
              <div className="qd-group-title">{t("Tick stream")}</div>
              <CapabilityOptionList
                options={strategyEventChoices}
                selectedId={eventMode}
                busy={busy}
                formatLabel={opt => (opt.id === "quotes" ? t("Quote ticks (Bid/Ask)") : t("Trade ticks"))}
                onSelect={opt => {
                  if (eventMode === opt.id) { onClose(); return; }
                  void onCommitEventMode(opt.id as EventMode);
                }}
              />
            </div>
          )}
          <div className="qd-group">
            <div className="qd-group-title">{t("Bars")}</div>
            <CapabilityOptionList
              options={strategyTfChoices}
              selectedId={eventMode === "bars" ? data.timeframe : null}
              busy={busy}
              blockedReason={barsEventCap !== null && !barsEventCap.enabled ? (barsEventCap.reason ?? t("Unavailable")) : null}
              formatLabel={opt => intervalName(opt.id)}
              onSelect={opt => {
                if (opt.id === data.timeframe && eventMode === "bars") { onClose(); return; }
                const runUpdates = eventMode !== "bars" ? { eventMode: "bars" } : undefined;
                if (opt.id === data.timeframe && runUpdates) {
                  void onCommitEventMode("bars");
                  return;
                }
                void onCommit({ ...data, timeframe: opt.id as Timeframe }, undefined, runUpdates);
              }}
            />
          </div>
          {(availableExtras.length > 0 || strategyCapabilities?.derivatives?.derivedValue) && (
            <div className="qd-group">
              <div className="qd-group-title">{t("Extra series")}</div>
              {availableExtras.map(item => {
                const checked = activeExtras.includes(item.id);
                const tickBlocked = item.id === "liquidations" && (eventMode !== "bars" || intrabar === "tick");
                const blockedDisabled = tickBlocked && !checked;
                const tip = tickBlocked ? t("Liquidations extra is only supported in bar mode.") : undefined;
                const row = (
                  <div
                    key={item.id}
                    className="qd-opt-row"
                    data-disabled={blockedDisabled ? "true" : undefined}
                    title={tip}
                  >
                    <TxButton
                      size="sm"
                      variant="row"
                      disabled={busy || blockedDisabled}
                      title={tip}
                      aria-pressed={checked}
                      onClick={() => {
                        if (blockedDisabled) return;
                        const nextExtras = checked ? activeExtras.filter(k => k !== item.id) : [...activeExtras, item.id];
                        void onCommit(
                          { ...data, extras: nextExtras.length ? nextExtras : null } as unknown as DataSettings,
                          undefined,
                          undefined,
                          { keepOpen: true },
                        );
                      }}
                    >
                      <span className="qd-opt-label" data-disabled={blockedDisabled ? "true" : undefined}>
                        {item.label()}
                      </span>
                    </TxButton>
                  </div>
                );
                return tip ? <TxTooltip key={item.id} label={tip}>{row}</TxTooltip> : row;
              })}
              {strategyCapabilities?.derivatives?.derivedValue && (
                <DerivedSeriesPicker
                  ctx={ctx}
                  instrumentId={ids.length === 1 ? ids[0] : null}
                  selected={extData.derivedSeries ?? []}
                  busy={busy}
                  onChange={nextList => {
                    void onCommit(
                      { ...data, derivedSeries: nextList.length ? nextList : null } as unknown as DataSettings,
                      undefined,
                      undefined,
                      { keepOpen: true },
                    );
                  }}
                />
              )}
            </div>
          )}
        </>
      ) : hasBackendTimeframes ? (
        <>
          <div className="qd-group">
            <CapabilityOptionList
              options={timeframeOptions!}
              selectedId={data.timeframe}
              busy={busy}
              formatLabel={opt => intervalName(opt.id)}
              onSelect={opt => {
                if (opt.id === data.timeframe) { onClose(); return; }
                void onCommit({ ...data, timeframe: opt.id as Timeframe });
              }}
            />
          </div>
          {hasPerpUniverse && (
            <div className="qd-group">
              <div className="qd-group-title">{t("Extra series")}</div>
              {EXTRA_TOGGLES.map(item => {
                const checked = activeExtras.includes(item.id);
                return (
                  <TxButton
                    key={item.id}
                    size="sm"
                    variant="row"
                    disabled={busy}
                    aria-pressed={checked}
                    onClick={() => {
                      const nextExtras = checked ? activeExtras.filter(k => k !== item.id) : [...activeExtras, item.id];
                      void onCommit(
                        { ...data, extras: nextExtras.length ? nextExtras : null } as unknown as DataSettings,
                        undefined,
                        undefined,
                        { keepOpen: true },
                      );
                    }}
                  >
                    {item.label()}
                  </TxButton>
                );
              })}
            </div>
          )}
          <div className="qd-group">
            <div className="qd-group-title">{t("Derived series")}</div>
            <DerivedSeriesPicker
              ctx={ctx}
              instrumentId={ids.length === 1 ? ids[0] : null}
              selected={extData.derivedSeries ?? []}
              busy={busy}
              onChange={nextList => {
                void onCommit(
                  { ...data, derivedSeries: nextList.length ? nextList : null } as unknown as DataSettings,
                  undefined,
                  undefined,
                  { keepOpen: true },
                );
              }}
            />
          </div>
        </>
      ) : (
        intervalOptions.map(tf => (
          <TxButton
            key={tf}
            size="sm"
            variant="row"
            disabled={busy}
            aria-pressed={tf === data.timeframe}
            onClick={() => { if (tf === data.timeframe) onClose(); else void onCommit({ ...data, timeframe: tf as Timeframe }); }}
          >
            {intervalName(tf)}
          </TxButton>
        ))
      )}
      {capabilityError && <span className="qx-error" role="alert">{capabilityError}</span>}
      {!isStrategy && !hasBackendTimeframes && !intervalOptions.length && !capabilityError && (
        <span className="qx-muted">{verifiedLoaded ? t("No available intervals") : t("Loading…")}</span>
      )}
      {isStrategy && (
        <div className="qd-context">
          {venueSummary && <div>{venueSummary}</div>}
          {alsoBuilt && <div>{t("Also built")} · {alsoBuilt}</div>}
          {capabilities && <div>{extraSeriesOf(capabilities).join(", ")}</div>}
        </div>
      )}
      {fault}
    </div>
  );
}
