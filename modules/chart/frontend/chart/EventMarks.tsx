/* Floating event detail card anchored to K-line bottom structured badges (D / S / E / M).
   Hovering previews the card; clicking pins it or opens an attached earnings report via market.read_event_body. */
import { useEffect, useRef, useState } from "react";
import { TxButton, TxIconButton, type ModuleContext } from "@talyx/sdk";
import { createClient as marketClient, type ContractTypes as MarketTypes } from "../../../market/public/ts/types";
import type { ChartEventItem, EventBadgeHit } from "../engine/eventMarksPrimitive";
import { wallClock } from "../engine/timeZone";
import { t } from "../i18n";

type EventBody = MarketTypes["read_event_body"]["output"];

/** Filter out null / undefined / empty / literal "null" / "--" metadata fields so cards never print raw nulls. */
export function nonEmptyEventField(value: unknown): string | null {
  if (value == null) return null;
  const text = String(value).trim();
  if (!text || text.toLowerCase() === "null" || text === "--") return null;
  return text;
}

/** Human-readable source name mapping so raw slugs like `wscn_calendar` or `forexfactory` are never exposed. */
export function eventProviderLabel(provider: string | null | undefined): string {
  const raw = nonEmptyEventField(provider);
  if (!raw) return "";
  const key = raw.toLowerCase();
  switch (key) {
    case "wscn":
    case "wscn_calendar":
      return t("WallstreetCN");
    case "forexfactory":
      return "ForexFactory";
    case "nasdaq":
      return "Nasdaq";
    case "sec":
    case "sec_edgar":
      return "SEC";
    case "hkex":
    case "hkexnews":
      return t("HKEX");
    case "eastmoney":
    case "eastmoney_live":
    case "eastmoney_filings":
      return t("Eastmoney");
    case "cninfo":
      return t("CNINFO");
    case "sina_live":
      return t("Sina Finance");
    case "chaincatcher":
      return t("ChainCatcher");
    case "foresight":
      return "Foresight News";
    case "yahoo":
    case "yahoo_news":
    case "yfinance":
      return "Yahoo Finance";
    case "cnbc":
      return "CNBC";
    case "coindesk":
      return "CoinDesk";
    case "cointelegraph":
      return "Cointelegraph";
    case "theblock":
      return "The Block";
    case "decrypt":
      return "Decrypt";
    case "prnewswire":
      return "PR Newswire";
    case "fed":
      return t("Federal Reserve");
    case "research":
    case "market":
      return t("Market Data");
    default:
      return raw.replace(/_/g, " ").replace(/\b\w/g, ch => ch.toUpperCase());
  }
}

/** Avoid duplicating `(${period})` when the earnings title already contains that period token. */
export function formatEarningsTitle(title: string, period: unknown): string {
  const cleanTitle = title.trim();
  const periodText = nonEmptyEventField(period);
  if (!periodText) return cleanTitle;
  if (cleanTitle.toLowerCase().includes(periodText.toLowerCase())) return cleanTitle;
  return `${cleanTitle} (${periodText})`;
}

/** Suppress redundant summary text when it merely repeats the event title. */
export function shouldShowEventSummary(title: string, summary: unknown): boolean {
  const sum = nonEmptyEventField(summary);
  if (!sum) return false;
  return sum.toLowerCase() !== title.trim().toLowerCase();
}

function fmtNum(value: unknown, digits = 2): string {
  if (typeof value === "number" && Number.isFinite(value)) return value.toFixed(digits);
  const text = nonEmptyEventField(value);
  return text ?? "—";
}

function fmtMoney(value: unknown, currency?: unknown): string {
  const n = typeof value === "number" ? value : typeof value === "string" && value.trim() ? Number(value) : NaN;
  const ccy = nonEmptyEventField(currency);
  const prefix = ccy ? `${ccy} ` : "";
  if (!Number.isFinite(n)) return "—";
  const abs = Math.abs(n);
  if (abs >= 1e9) return `${prefix}${(n / 1e9).toFixed(2)}B`;
  if (abs >= 1e6) return `${prefix}${(n / 1e6).toFixed(2)}M`;
  if (abs >= 1e3) return `${prefix}${(n / 1e3).toFixed(1)}K`;
  return `${prefix}${n.toFixed(2)}`;
}

export function fmtYoY(value: unknown): string | null {
  const n = typeof value === "number" ? value : typeof value === "string" && value.trim() ? Number(value) : NaN;
  if (!Number.isFinite(n)) return null;
  return t("{value}% YoY", { value: `${n >= 0 ? "+" : ""}${n.toFixed(1)}` });
}

export function hasEventReport(event: ChartEventItem): boolean {
  if (event.provider === "research") return false;
  if (typeof event.url === "string" && event.url.trim().length > 0) return true;
  const details = (event.details ?? {}) as Record<string, unknown>;
  return Boolean(details.hasBody || details.filingId || details.reportUrl);
}

const two = (n: number) => (n < 10 ? `0${n}` : String(n));
const UTC_OFFSET_RE = /^UTC([+-])(\d{1,2})(?::?(\d{2}))?$/i;

/** Format an ISO-8601 event timestamp in the chart's display time zone as `YYYY-MM-DD HH:mm`. */
export function formatEventDateTime(iso: unknown, timeZone = "UTC"): string {
  const text = nonEmptyEventField(iso);
  if (!text) return "";
  if (!/T\d{2}:\d{2}/.test(text)) return text.slice(0, 10);
  const ms = Date.parse(text);
  if (!Number.isFinite(ms)) return text.slice(0, 16).replace("T", " ");
  const zone = (timeZone || "UTC").trim();
  const offsetMatch = UTC_OFFSET_RE.exec(zone);
  let wall: Date;
  if (offsetMatch) {
    const sign = offsetMatch[1] === "-" ? -1 : 1;
    const hours = Number(offsetMatch[2]);
    const mins = Number(offsetMatch[3] ?? 0);
    wall = new Date(ms + sign * (hours * 60 + mins) * 60_000);
  } else {
    wall = wallClock(zone, ms);
  }
  return `${wall.getUTCFullYear()}-${two(wall.getUTCMonth() + 1)}-${two(wall.getUTCDate())} ${two(wall.getUTCHours())}:${two(wall.getUTCMinutes())}`;
}

function fmtDate(iso: unknown): string {
  const text = nonEmptyEventField(iso);
  return text ? text.slice(0, 10) : "—";
}

export function EventMarkCard({
  ctx,
  hit,
  pinned,
  paneWidth,
  paneTop,
  timeZone = "UTC",
  onClose,
  onPin,
  onPointerEnter,
  onPointerLeave,
}: {
  ctx: ModuleContext;
  hit: EventBadgeHit;
  pinned: boolean;
  paneWidth: number;
  paneTop: number;
  paneHeight?: number;
  timeZone?: string;
  onClose(): void;
  onPin?(): void;
  onPointerEnter?(): void;
  onPointerLeave?(): void;
}) {
  const [selectedEvent, setSelectedEvent] = useState<ChartEventItem | null>(null);
  const [body, setBody] = useState<EventBody | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const reqIdRef = useRef(0);

  useEffect(() => {
    reqIdRef.current += 1;
    setSelectedEvent(null);
    setBody(null);
    setLoading(false);
    setError(null);
  }, [hit.key]);

  const openFullText = (event: ChartEventItem) => {
    const reqId = ++reqIdRef.current;
    onPin?.();
    setSelectedEvent(event);
    setBody(null);
    setError(null);
    setLoading(true);
    void marketClient(ctx).read_event_body({ eventId: event.id }).then(
      result => {
        if (reqId !== reqIdRef.current) return;
        setBody(result);
        setLoading(false);
      },
      err => {
        if (reqId !== reqIdRef.current) return;
        setError(err instanceof Error ? err.message : String(err));
        setLoading(false);
      },
    );
  };

  const desiredW = selectedEvent ? 360 : 288;
  const cardW = Math.min(desiredW, Math.max(180, paneWidth - 16));
  const left = Math.max(8, Math.min(Math.max(8, paneWidth - cardW - 8), hit.x - cardW / 2));
  const bottomAnchor = paneTop + Math.max(24, hit.y - 16);
  const maxHeight = Math.max(140, Math.min(360, bottomAnchor - 12));

  return (
    <div
      className="chart-event-card"
      role="dialog"
      aria-label={t("Event details")}
      style={{ left: `${left}px`, top: `${Math.max(8, bottomAnchor)}px`, width: `${cardW}px`, maxWidth: "calc(100% - 16px)", maxHeight: `${maxHeight}px`, transform: "translateY(-100%)" }}
      onPointerEnter={onPointerEnter}
      onPointerLeave={onPointerLeave}
      onMouseDown={e => e.stopPropagation()}
      onClick={e => e.stopPropagation()}
    >
      {selectedEvent ? (
        <div className="chart-event-reader">
          <div className="chart-event-head">
            <TxButton variant="quiet" size="sm" onClick={() => { reqIdRef.current += 1; setSelectedEvent(null); setBody(null); setError(null); setLoading(false); }}>
              ← {t("Back")}
            </TxButton>
            <span className="chart-tb-spacer" />
            {selectedEvent.url && (
              <a className="chart-event-link" href={selectedEvent.url} target="_blank" rel="noreferrer">{t("Source")}</a>
            )}
            <TxIconButton size="sm" icon="close" label={t("Close")} onClick={onClose} />
          </div>
          <div className="chart-event-title">{body?.title || selectedEvent.title}</div>
          <div className="chart-event-meta">{eventProviderLabel(selectedEvent.provider)} · {selectedEvent.mark === "M" ? formatEventDateTime(selectedEvent.time, timeZone) : fmtDate(selectedEvent.time)}</div>
          {loading && <div className="chart-event-body chart-muted">{t("Loading full text…")}</div>}
          {error && <div className="chart-event-body chart-alert-error">{error}</div>}
          {!loading && !error && (
            <div className="chart-event-body">
              {body?.body || nonEmptyEventField(selectedEvent.summary) || t("No full text available.")}
              {body?.truncated && <div className="chart-muted" style={{ marginTop: 6 }}>{t("Excerpt truncated")}</div>}
            </div>
          )}
        </div>
      ) : (
        <div>
          <div className="chart-event-head">
            <span className="chart-event-mark" data-mark={hit.mark}>{hit.mark}</span>
            <span className="chart-event-badge-title">
              {hit.mark === "D" ? t("Dividend") : hit.mark === "S" ? t("Split") : hit.mark === "E" ? t("Earnings") : t("Macro release")}
            </span>
            <span className="chart-tb-spacer" />
            {pinned && <TxIconButton size="sm" icon="close" label={t("Close")} onClick={onClose} />}
          </div>
          {hit.events.map(ev => <StandingEventBody key={ev.id} event={ev} timeZone={timeZone} onOpenBody={() => openFullText(ev)} />)}
        </div>
      )}
    </div>
  );
}

function StandingEventBody({ event, timeZone, onOpenBody }: { event: ChartEventItem; timeZone: string; onOpenBody(): void }) {
  const details = (event.details ?? {}) as Record<string, unknown>;
  const mark = event.mark;

  if (mark === "D") {
    const amount = details.amount ?? details.dividend ?? details.cashAmount;
    const currency = nonEmptyEventField(details.currency);
    const exDate = nonEmptyEventField(details.exDate ?? details.ex_date);
    const recordDate = nonEmptyEventField(details.recordDate ?? details.record_date);
    const payDate = nonEmptyEventField(details.payDate ?? details.pay_date);
    return (
      <div className="chart-event-section">
        <div className="chart-event-title">{event.title}</div>
        <div className="chart-event-grid">
          <span>{t("Amount")}</span><span>{currency ? `${currency} ` : ""}{fmtNum(amount, 4)}</span>
          <span>{t("Ex-date")}</span><span>{exDate ? fmtDate(exDate) : fmtDate(event.time)}</span>
          {recordDate && <><span>{t("Record date")}</span><span>{fmtDate(recordDate)}</span></>}
          {payDate && <><span>{t("Pay date")}</span><span>{fmtDate(payDate)}</span></>}
        </div>
      </div>
    );
  }

  if (mark === "S") {
    const ratio = nonEmptyEventField(details.ratio ?? details.splitRatio ?? details.split_ratio);
    const fallbackSummary = shouldShowEventSummary(event.title, event.summary) ? nonEmptyEventField(event.summary) : null;
    const exDate = nonEmptyEventField(details.exDate ?? details.ex_date);
    return (
      <div className="chart-event-section">
        <div className="chart-event-title">{event.title}</div>
        <div className="chart-event-grid">
          <span>{t("Split ratio")}</span><span>{ratio ?? fallbackSummary ?? "—"}</span>
          <span>{t("Ex-date")}</span><span>{exDate ? fmtDate(exDate) : fmtDate(event.time)}</span>
        </div>
      </div>
    );
  }

  if (mark === "E") {
    const period = details.period ?? details.fiscalPeriod;
    const epsActual = details.epsActual ?? details.eps_actual ?? details.eps;
    const epsEstimate = details.epsEstimate ?? details.eps_estimate;
    const revenue = details.revenue;
    const revenueYoY = fmtYoY(details.revenueYoY ?? details.revenue_yoy);
    const netIncome = details.netIncome ?? details.net_income;
    const netIncomeYoY = fmtYoY(details.netIncomeYoY ?? details.net_income_yoy);
    const currency = details.currency;
    return (
      <div className="chart-event-section">
        <div className="chart-event-title">{formatEarningsTitle(event.title, period)}</div>
        <div className="chart-event-grid">
          <span>{t("EPS actual")}</span><span>{fmtNum(epsActual, 2)}</span>
          <span>{t("EPS estimate")}</span><span>{fmtNum(epsEstimate, 2)}</span>
          <span>{t("Revenue")}</span><span>{fmtMoney(revenue, currency)}{revenueYoY ? ` (${revenueYoY})` : ""}</span>
          <span>{t("Net income")}</span><span>{fmtMoney(netIncome, currency)}{netIncomeYoY ? ` (${netIncomeYoY})` : ""}</span>
        </div>
        {hasEventReport(event) && (
          <div className="chart-event-actions">
            <TxButton variant="quiet" size="sm" onClick={onOpenBody}>{t("Open the report")}</TxButton>
          </div>
        )}
      </div>
    );
  }

  // Macro / central bank (M)
  const actual = nonEmptyEventField(details.actual);
  const forecast = nonEmptyEventField(details.forecast);
  const previous = nonEmptyEventField(details.previous);
  const country = nonEmptyEventField(details.country ?? details.currency);
  const providerLabel = eventProviderLabel(event.provider);
  const timeLabel = formatEventDateTime(event.time, timeZone);
  const metaParts = [country, providerLabel, timeLabel].filter(Boolean);
  const showSummary = shouldShowEventSummary(event.title, event.summary);
  return (
    <div className="chart-event-section">
      <div className="chart-event-title">{event.title}</div>
      {metaParts.length > 0 && <div className="chart-event-meta">{metaParts.join(" · ")}</div>}
      {(actual || forecast || previous) && (
        <div className="chart-event-grid">
          {actual && <><span>{t("Actual")}</span><span>{actual}</span></>}
          {forecast && <><span>{t("Forecast")}</span><span>{forecast}</span></>}
          {previous && <><span>{t("Previous")}</span><span>{previous}</span></>}
        </div>
      )}
      {showSummary && <div className="chart-event-summary">{event.summary.trim()}</div>}
    </div>
  );
}
