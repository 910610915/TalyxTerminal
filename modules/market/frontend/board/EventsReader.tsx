/* Market Events · News & filings stream pane + clean sanitized slide-over reader drawer. */
import { Fragment } from "react";
import { TxButton, TxEmpty, TxIcon, TxIconButton, TxMenu, TxSearch, TxSegmented, TxSelect, TxSwitch } from "@talyx/sdk";
import { t } from "../i18n";
import {
  formatFilingType, formatProviderName, localFullTime, localHHMM,
  type DayGroup, type EventsWatchlistOption, type ProviderSwitch, type ReaderState,
} from "./eventsHelpers";
import type { EventsMarketFilter } from "./nav";
import { safeExternalUrl, sanitizePlainText } from "./textSanitize";
import type { BoardEventRow } from "./types";

export function EventsReaderPane({
  streamKind, streamMarket, streamQuery, mine, watchlistId = "", watchlists = [], providers,
  loading, syncingStream, streamErrMsg, streamItemsCount, baseStreamCount, streamFiltered,
  streamGroups, reader,
  onStreamKindChange, onStreamMarketChange, onStreamQueryChange, onMineChange, onWatchlistIdChange,
  onToggleProvider, onRefresh, onResetFilters, onResetMineAndFilters,
  onOpenBody, onOpenSymbol, onCloseReader,
}: {
  streamKind: "all" | "F" | "N";
  streamMarket: EventsMarketFilter;
  streamQuery: string;
  mine: boolean;
  watchlistId?: string;
  watchlists?: EventsWatchlistOption[];
  providers: ProviderSwitch[];
  loading: boolean;
  syncingStream: boolean;
  streamErrMsg: string | null;
  streamItemsCount: number;
  baseStreamCount: number;
  streamFiltered: boolean;
  streamGroups: DayGroup[];
  reader: ReaderState | null;
  onStreamKindChange: (next: "all" | "F" | "N") => void;
  onStreamMarketChange: (next: EventsMarketFilter) => void;
  onStreamQueryChange: (q: string) => void;
  onMineChange: (v: boolean) => void;
  onWatchlistIdChange?: (id: string) => void;
  onToggleProvider: (p: ProviderSwitch) => void;
  onRefresh: () => void;
  onResetFilters: () => void;
  onResetMineAndFilters: () => void;
  onOpenBody: (ev: BoardEventRow) => void;
  onOpenSymbol: (ev: BoardEventRow) => void;
  onCloseReader: () => void;
}) {
  return (
    <section className="mkb-ev2-pane">
      <div className="mkb-ev2-head" data-tx-density="compact">
        <div className="mkb-ev2-bar-row">
          <h3>{t("News and filings")}</h3>
          <TxSegmented size="sm" value={streamKind} onChange={onStreamKindChange} options={[
            { value: "all", label: t("All") },
            { value: "N", label: t("Flash") },
            { value: "F", label: t("Filings") },
          ]} />
          <div className="mkb-ev2-bar-end">
            <TxSwitch checked={mine} onCheckedChange={onMineChange} label={t("Only my watchlists")} />
            {mine && watchlists.length > 0 && onWatchlistIdChange && (
              <TxSelect
                className="mkb-ev2-wl-pick"
                aria-label={t("Watchlist")}
                value={watchlistId}
                onChange={e => onWatchlistIdChange(e.target.value)}
              >
                <option value="">{t("All watchlists")}</option>
                {watchlists.map(w => (
                  <option key={w.id} value={w.id}>{w.name}</option>
                ))}
              </TxSelect>
            )}
            <TxMenu
              label={t("Sources")}
              items={providers.map(p => ({
                id: p.id,
                label: formatProviderName(p.id, p.name),
                checked: p.enabled,
                onSelect: () => onToggleProvider(p),
              }))}
              trigger={
                <TxButton size="sm">
                  <span>{t("Sources")}</span>
                  <TxIcon name="chevron-down" />
                </TxButton>
              }
            />
            <TxIconButton size="sm" icon="refresh" label={t("Refresh")} onClick={onRefresh} />
          </div>
        </div>
        <div className="mkb-ev2-bar-row">
          <TxSegmented size="sm" value={streamMarket} onChange={onStreamMarketChange} options={[
            { value: "all", label: t("All") },
            { value: "CN", label: t("A-shares") },
            { value: "US", label: t("US") },
            { value: "HK", label: t("HK") },
            { value: "CR", label: t.c("market", "Crypto") },
          ]} />
          <TxSearch
            className="mkb-ev2-search"
            value={streamQuery}
            onValueChange={onStreamQueryChange}
            placeholder={t("Filter news & filings…")}
          />
        </div>
      </div>

      {streamErrMsg && (
        <div className="mkb-err-bar">
          <span title={streamErrMsg}>{streamErrMsg}</span>
          <TxButton size="sm" variant="quiet" onClick={onRefresh}>
            <span>{t("Retry")}</span>
          </TxButton>
        </div>
      )}

      <div className="mkb-ev2-scroll">
        {(loading || syncingStream) && streamItemsCount === 0 ? (
          <div className="mkb-ev2-empty-wrap"><TxEmpty title={t("Loading…")} /></div>
        ) : streamItemsCount === 0 ? (
          <div className="mkb-ev2-empty-wrap">
            {baseStreamCount > 0 ? (
              <TxEmpty
                title={t("No news or filings match current filters")}
                action={
                  <TxButton size="sm" variant="quiet" onClick={onResetFilters}>
                    <span>{t("Show all ({n})", { n: baseStreamCount })}</span>
                  </TxButton>
                }
              />
            ) : streamFiltered && mine ? (
              <TxEmpty
                title={t("No news or filings match current filters")}
                action={
                  <TxButton size="sm" variant="quiet" onClick={onResetMineAndFilters}>
                    <span>{t("Reset filters")}</span>
                  </TxButton>
                }
              />
            ) : (
              <TxEmpty title={t("No news or filings stored yet")} />
            )}
          </div>
        ) : (
          streamGroups.map(grp => (
            <Fragment key={grp.key}>
              <div className="mkb-ev2-sday" data-today={grp.isToday ? "" : undefined}>{grp.label}</div>
              {grp.rows.map(s => {
                const providerLabel = formatProviderName(
                  s.provider,
                  (s as BoardEventRow & { providerName?: string }).providerName,
                );
                const isFiling = s.kind === "filing";
                const filingType = formatFilingType((s.meta as { filingType?: string } | undefined)?.filingType);
                const cleanTitle = sanitizePlainText(s.title);
                const cleanSummary = sanitizePlainText(s.summary);
                const distinctSummary = cleanSummary && cleanSummary !== cleanTitle ? cleanSummary : "";
                const selected = reader?.event.id === s.id;
                return (
                  <div
                    key={s.id}
                    className="mkb-ev2-item"
                    data-kind={isFiling ? "F" : "N"}
                    data-major={!isFiling && s.importance >= 3 ? "" : undefined}
                    data-selected={selected ? "" : undefined}
                    onClick={() => onOpenBody(s)}
                  >
                    <span className="mkb-ev2-item-time mkb-num">{localHHMM(s.time)}</span>
                    <div className="mkb-ev2-item-body">
                      {isFiling && (
                        <div className="mkb-ev2-item-head">
                          {s.symbol && (
                            <a
                              className="mkb-ev2-sym"
                              onClick={e => { e.stopPropagation(); onOpenSymbol(s); }}
                            >
                              <b>{s.symbol}</b>
                            </a>
                          )}
                          <span className="mkb-ev2-tag">{filingType}</span>
                        </div>
                      )}
                      <p className="mkb-ev2-item-title">{cleanTitle}</p>
                      {!isFiling && distinctSummary && (
                        <p className="mkb-ev2-item-summary">{distinctSummary}</p>
                      )}
                    </div>
                    <span className="mkb-ev2-item-src">{providerLabel}</span>
                  </div>
                );
              })}
            </Fragment>
          ))
        )}
      </div>

      {reader && (
        <div className="mkb-ev2-reader" role="dialog" aria-label={reader.title}>
          <div className="mkb-ev2-reader-head">
            <div className="mkb-ev2-reader-meta">
              <strong>
                {formatProviderName(
                  reader.event.provider,
                  (reader.event as BoardEventRow & { providerName?: string }).providerName,
                )}
              </strong>
              <span>·</span>
              <span className="mkb-num">{localFullTime(reader.event.time)}</span>
              {reader.event.symbol && (
                <>
                  <span>·</span>
                  <a
                    className="mkb-ev2-sym"
                    onClick={() => { onOpenSymbol(reader.event); onCloseReader(); }}
                  >
                    <b>{reader.event.symbol}</b>
                  </a>
                </>
              )}
            </div>
            <div className="mkb-ev2-reader-acts">
              {(() => {
                const safeUrl = safeExternalUrl(reader.url);
                return safeUrl ? (
                  <a className="mkb-ev2-ext-link" href={safeUrl} target="_blank" rel="noopener noreferrer">
                    <span>{t("Original link")}</span>
                    <TxIcon name="external" />
                  </a>
                ) : null;
              })()}
              <TxIconButton size="sm" icon="close" label={t("Close")} onClick={onCloseReader} />
            </div>
          </div>
          <div className="mkb-ev2-reader-body">
            <h4 className="mkb-ev2-reader-title">{reader.title}</h4>
            {reader.loading ? (
              <div className="mkb-ev2-note">{t("Loading…")}</div>
            ) : reader.contentType === "application/pdf" || Boolean(reader.url && reader.url.toLowerCase().split("?", 1)[0].endsWith(".pdf") && reader.body.trim() === reader.title.trim()) ? (
              <div className="mkb-ev2-reader-text">
                {reader.body.trim() && reader.body.trim() !== reader.title.trim() && (
                  <p>{reader.body.trim()}</p>
                )}
                <p className="mkb-ev2-note">{t("PDF document — click Original link to open full filing")}</p>
              </div>
            ) : (
              <div className="mkb-ev2-reader-text">
                {reader.body.split(/\n{2,}/).filter(Boolean).map((para, i) => (
                  <p key={i}>{para}</p>
                ))}
              </div>
            )}
          </div>
        </div>
      )}
    </section>
  );
}
