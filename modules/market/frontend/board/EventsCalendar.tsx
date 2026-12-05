/* Market Events · Calendar pane: fixed-column macro & earnings table with "—" placeholders for aligned future rows. */
import { Fragment, type RefObject } from "react";
import { TxButton, TxEmpty, TxIcon, TxMenu, TxSearch, TxSegmented } from "@talyx/sdk";
import { t } from "../i18n";
import { Detail } from "./Detail";
import {
  eventMs, formatCalendarFigure, formatRegion, localHHMM,
  type DayGroup, type ImportanceMode, type RangeMode, type RegionFilter,
} from "./eventsHelpers";
import { dir, pct } from "./format";
import type { EventsKindFilter } from "./nav";
import { sanitizePlainText } from "./textSanitize";
import type { BoardEventRow, BoardInstrument } from "./types";

function ImportanceBars({ level }: { level: number }) {
  const clamped = Math.max(1, Math.min(3, Math.round(level || 1)));
  return (
    <span className="mkb-ev2-imp" data-level={clamped} aria-label={`${t("Importance")} ${clamped}/3`}>
      <i />
      <i />
      <i />
    </span>
  );
}

export function EventsCalendar({
  calScrollRef, rangeMode, only, region, impMode, calQuery,
  loading, syncingCalendar, calErrMsg, calItemsCount, baseCalCount, calFiltered, mine,
  calGroups, nowDate, nowMs, openInst,
  onRangeChange, onOnlyChange, onRegionChange, onImpChange, onQueryChange,
  onRetry, onResetFilters, onResetMineAndFilters, onOpenSymbol, onCloseInst,
}: {
  calScrollRef: RefObject<HTMLDivElement>;
  rangeMode: RangeMode;
  only: EventsKindFilter;
  region: RegionFilter;
  impMode: ImportanceMode;
  calQuery: string;
  loading: boolean;
  syncingCalendar: boolean;
  calErrMsg: string | null;
  calItemsCount: number;
  baseCalCount: number;
  calFiltered: boolean;
  mine: boolean;
  calGroups: DayGroup[];
  nowDate: Date;
  nowMs: number;
  openInst: BoardInstrument | null;
  onRangeChange: (next: RangeMode) => void;
  onOnlyChange: (next: EventsKindFilter) => void;
  onRegionChange: (next: RegionFilter) => void;
  onImpChange: (next: ImportanceMode) => void;
  onQueryChange: (q: string) => void;
  onRetry: () => void;
  onResetFilters: () => void;
  onResetMineAndFilters: () => void;
  onOpenSymbol: (ev: BoardEventRow) => void;
  onCloseInst: () => void;
}) {
  const regionOptions: { value: RegionFilter; label: string }[] = [
    { value: "all", label: t("All regions") },
    { value: "CN", label: t("China") },
    { value: "US", label: t.c("region", "US") },
    { value: "EU", label: t("Eurozone") },
    { value: "JP", label: t("Japan") },
    { value: "OTHER", label: t("Other") },
  ];
  const activeRegionLabel = regionOptions.find(o => o.value === region)?.label ?? t("All regions");

  return (
    <section className="mkb-ev2-pane">
      <div className="mkb-ev2-head" data-tx-density="compact">
        <div className="mkb-ev2-bar-row">
          <h3>{t("Calendar")}</h3>
          <TxSegmented size="sm" value={rangeMode} onChange={onRangeChange} options={[
            { value: "7d", label: t("7 days") },
            { value: "yesterday", label: t("Yesterday") },
            { value: "today", label: t("Today") },
            { value: "tomorrow", label: t("Tomorrow") },
          ]} />
          <div className="mkb-ev2-bar-end">
            <span className="mkb-ev2-note">{t("Local time")}</span>
          </div>
        </div>
        <div className="mkb-ev2-bar-row">
          <TxSegmented size="sm" value={only} onChange={onOnlyChange} options={[
            { value: "all", label: t("All") },
            { value: "D", label: t("Data") },
            { value: "C", label: t("Central banks") },
            { value: "E", label: t("Results") },
          ]} />
          <TxMenu
            label={t("Region")}
            items={regionOptions.map(opt => ({
              id: opt.value,
              label: opt.label,
              checked: opt.value === region,
              onSelect: () => onRegionChange(opt.value),
            }))}
            trigger={
              <TxButton size="sm">
                <span>{activeRegionLabel}</span>
                <TxIcon name="chevron-down" />
              </TxButton>
            }
          />
          <TxSegmented size="sm" value={impMode} onChange={onImpChange} options={[
            { value: "important", label: t("Important only") },
            { value: "all", label: t("All") },
          ]} />
          <TxSearch
            className="mkb-ev2-search"
            value={calQuery}
            onValueChange={onQueryChange}
            placeholder={t("Filter events…")}
          />
        </div>
      </div>

      {calErrMsg && (
        <div className="mkb-err-bar">
          <span title={calErrMsg}>{calErrMsg}</span>
          <TxButton size="sm" variant="quiet" onClick={onRetry}>
            <span>{t("Retry")}</span>
          </TxButton>
        </div>
      )}

      <div className="mkb-ev2-scroll" ref={calScrollRef}>
        {(loading || syncingCalendar) && calItemsCount === 0 ? (
          <div className="mkb-ev2-empty-wrap"><TxEmpty title={t("Loading…")} /></div>
        ) : calItemsCount === 0 ? (
          <div className="mkb-ev2-empty-wrap">
            {baseCalCount > 0 ? (
              <TxEmpty
                title={t("No calendar events match current filters")}
                action={
                  <TxButton size="sm" variant="quiet" onClick={onResetFilters}>
                    <span>{t("Show all ({n})", { n: baseCalCount })}</span>
                  </TxButton>
                }
              />
            ) : calFiltered && mine ? (
              <TxEmpty
                title={t("No calendar events match current filters")}
                action={
                  <TxButton size="sm" variant="quiet" onClick={onResetMineAndFilters}>
                    <span>{t("Reset filters")}</span>
                  </TxButton>
                }
              />
            ) : (
              <TxEmpty title={t("No calendar events stored yet")} />
            )}
          </div>
        ) : (
          <table className="mkb-ev2-table">
            <colgroup>
              <col className="mkb-ev2-cg-time" />
              <col className="mkb-ev2-cg-region" />
              <col className="mkb-ev2-cg-imp" />
              <col className="mkb-ev2-cg-event" />
              <col className="mkb-ev2-cg-val" />
              <col className="mkb-ev2-cg-val" />
              <col className="mkb-ev2-cg-val" />
            </colgroup>
            <thead>
              <tr>
                <th>{t("Time")}</th>
                <th>{t("Region")}</th>
                <th>{t("Importance")}</th>
                <th>{t("Event")}</th>
                <th className="col-num">{t("Actual")}</th>
                <th className="col-num">{t("Forecast")}</th>
                <th className="col-num">{t("Previous")}</th>
              </tr>
            </thead>
            <tbody>
              {calGroups.map(grp => {
                const firstFutureIdx = grp.isToday ? grp.rows.findIndex(r => eventMs(r) > nowMs) : -1;
                const showNowLine = grp.isToday && firstFutureIdx > 0;
                return (
                  <Fragment key={grp.key}>
                    <tr className="mkb-ev2-day" data-today={grp.isToday ? "" : undefined}>
                      <td colSpan={7}>{grp.label}</td>
                    </tr>
                    {grp.rows.map((r, idx) => {
                      const meta = (r.meta ?? {}) as {
                        countryName?: string;
                        companyName?: string;
                        reaction?: { market: string; pct: number };
                      };
                      const actual = formatCalendarFigure(r.actual);
                      const forecast = formatCalendarFigure(r.forecast);
                      const previous = formatCalendarFigure(r.previous);
                      const regionCode = formatRegion(r);
                      const titleText = sanitizePlainText(r.title);
                      const companyText = sanitizePlainText(meta.companyName);
                      const isPast = !actual.empty || eventMs(r) < nowMs;
                      return (
                        <Fragment key={r.id}>
                          {showNowLine && idx === firstFutureIdx && (
                            <tr className="mkb-ev2-now">
                              <td colSpan={7}>
                                <div className="mkb-ev2-now-line">
                                  <span className="mkb-num">{localHHMM(nowDate.toISOString())}</span>
                                </div>
                              </td>
                            </tr>
                          )}
                          <tr className="mkb-ev2-row" data-w={r.importance} data-out={isPast ? "" : undefined}>
                            <td className="mkb-ev2-col-time mkb-num">{localHHMM(r.time)}</td>
                            <td className="mkb-ev2-col-region" title={meta.countryName || regionCode}>{regionCode || "—"}</td>
                            <td className="mkb-ev2-col-imp"><ImportanceBars level={r.importance} /></td>
                            <td className="mkb-ev2-col-event" title={titleText}>
                              {r.kind === "earnings" && r.symbol ? (
                                <a className="mkb-ev2-sym" onClick={() => onOpenSymbol(r)}>
                                  <b>{r.symbol}</b>
                                  {companyText && companyText !== r.symbol && (
                                    <span className="mkb-ev2-event-sub">{companyText}</span>
                                  )}
                                  {r.period && <span className="mkb-ev2-event-sub">{r.period}</span>}
                                </a>
                              ) : (
                                <>
                                  <span>{titleText}</span>
                                  {r.period && <span className="mkb-ev2-event-sub">{r.period}</span>}
                                </>
                              )}
                              {meta.reaction && (
                                <span className="mkb-ev2-reaction">
                                  {meta.reaction.market}
                                  <span className={`mkb-num ${dir(meta.reaction.pct)}`}>{pct(meta.reaction.pct)}</span>
                                </span>
                              )}
                            </td>
                            <td className={`mkb-ev2-col-val col-num mkb-num ${actual.empty ? "is-empty" : "is-actual"}`} title={actual.empty ? undefined : actual.text}>{actual.text}</td>
                            <td className={`mkb-ev2-col-val col-num mkb-num ${forecast.empty ? "is-empty" : ""}`} title={forecast.empty ? undefined : forecast.text}>{forecast.text}</td>
                            <td className={`mkb-ev2-col-val col-num mkb-num ${previous.empty ? "is-empty" : ""}`} title={previous.empty ? undefined : previous.text}>{previous.text}</td>
                          </tr>
                        </Fragment>
                      );
                    })}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        )}
      </div>
      {openInst && <Detail place="drawer-left" r={openInst} w={652} onClose={onCloseInst} />}
    </section>
  );
}
