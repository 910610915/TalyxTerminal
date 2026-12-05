/* Independent right-hand DOM Ladder panel (TradingView style): live asks, mid/spread, bids, and bid/ask pressure bar.
   Clear and readable on every chart timeframe (1d, 1h, 1m) without squeezing onto the canvas price axis. */
import { useEffect, useMemo, useRef, useState } from "react";
import { TxIconButton, type ModuleContext } from "@talyx/sdk";
import { useInstrumentCapabilities } from "../chart/capabilities";
import { fmtCompactQty } from "../engine/orderFlowPrimitives";
import { formatPrice, shownFormat } from "../engine/precision";
import { t } from "../i18n";
import { setUi, useStore } from "../store";

const ROW_HEIGHT_PX = 20;
const MID_BAR_HEIGHT_PX = 30;
const MIN_LEVELS = 8;
const DEFAULT_MAX_LEVELS = 20;
const MAX_LEVELS_CAP = 50;

export interface LadderRow {
  price: number;
  qty: number;
  cum: number;
  pct: number;
}

export function computeDomLevelsForHeight(bodyHeightPx: number): number {
  if (!Number.isFinite(bodyHeightPx) || bodyHeightPx <= MID_BAR_HEIGHT_PX) return MIN_LEVELS;
  const perSide = Math.floor((bodyHeightPx - MID_BAR_HEIGHT_PX) / (2 * ROW_HEIGHT_PX));
  return Math.max(MIN_LEVELS, Math.min(MAX_LEVELS_CAP, perSide));
}

export function buildLadderRows(
  levels: [number, number][],
  side: "ask" | "bid",
  maxLevels = DEFAULT_MAX_LEVELS,
): { rows: LadderRow[]; total: number; best: number | null } {
  const valid = levels.filter(([p, q]) => Number.isFinite(p) && Number.isFinite(q) && q > 0);
  if (!valid.length) return { rows: [], total: 0, best: null };
  // Sort outward from the spread: asks ascending (best ask first), bids descending (best bid first).
  const sorted = [...valid].sort((a, b) => (side === "ask" ? a[0] - b[0] : b[0] - a[0])).slice(0, maxLevels);
  const best = sorted[0][0];
  let running = 0;
  let maxQty = 0;
  const computed = sorted.map(([price, qty]) => {
    running += qty;
    if (qty > maxQty) maxQty = qty;
    return { price, qty, cum: running };
  });
  const total = running;
  const rows = computed.map(item => ({
    ...item,
    pct: maxQty > 0 ? Math.min(100, (item.qty / maxQty) * 100) : 0,
  }));
  // Asks display highest at top, best ask right above spread; bids display best bid right below spread.
  if (side === "ask") rows.reverse();
  return { rows, total, best };
}

export function DomPanel({ ctx, panelId, chartId }: { ctx: ModuleContext; panelId: string; chartId: string }) {
  const entry = useStore(state => state.charts[chartId]);
  const document = entry?.chart?.document;
  const instrumentId = document?.instrument.instrumentId;
  const caps = useInstrumentCapabilities(ctx, instrumentId);
  const bodyRef = useRef<HTMLDivElement>(null);
  const [levelsPerSide, setLevelsPerSide] = useState(DEFAULT_MAX_LEVELS);

  const book = entry?.domBook ?? null;
  const precision = document && entry
    ? shownFormat(entry.feed.priceFormat, document.display.precision).precision
    : 2;

  const hasRawBook = Boolean((book?.asks.length ?? 0) > 0 || (book?.bids.length ?? 0) > 0);

  useEffect(() => {
    const el = bodyRef.current;
    if (!el) return;
    const update = (height: number) => {
      if (height <= 0) return;
      const next = computeDomLevelsForHeight(height);
      setLevelsPerSide(prev => (prev === next ? prev : next));
    };
    update(el.clientHeight);
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(entries => {
      for (const item of entries) update(item.contentRect.height);
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, [hasRawBook]);

  const { asks, bids, midDisplay, spread, spreadPct, bidShare } = useMemo(() => {
    const a = buildLadderRows(book?.asks ?? [], "ask", levelsPerSide);
    const b = buildLadderRows(book?.bids ?? [], "bid", levelsPerSide);
    const sp = a.best !== null && b.best !== null && a.best >= b.best ? a.best - b.best : null;
    // Always compute mid directly from this same order-book snapshot so it never inverts against best bid / best ask.
    const mid = a.best !== null && b.best !== null
      ? (a.best + b.best) / 2
      : a.best ?? b.best;
    const spPct = sp !== null && mid && mid > 0 ? (sp / mid) * 100 : null;
    const sum = a.total + b.total;
    const share = sum > 0 ? (b.total / sum) * 100 : 50;
    return { asks: a, bids: b, midDisplay: mid, spread: sp, spreadPct: spPct, bidShare: share };
  }, [book?.asks, book?.bids, levelsPerSide]);

  const hasData = asks.rows.length > 0 || bids.rows.length > 0;
  const noCapability = caps.loaded && !caps.liveOrderBook;

  return (
    <aside className="chart-dom-panel" aria-label={t("DOM ladder")}>
      <div className="chart-dom-head">
        <span className="chart-rail-title">{t("DOM ladder")}</span>
        {document && <span className="chart-dom-symbol">{document.instrument.displaySymbol}</span>}
        <span className="chart-tb-spacer" />
        <TxIconButton size="sm" icon="close" label={t("Close")} onClick={() => setUi(panelId, { dom: false })} />
      </div>

      {noCapability ? (
        <div className="chart-dom-state chart-muted">{t("No live order book for this instrument")}</div>
      ) : book?.status === "error" && !hasData ? (
        <div className="chart-dom-state chart-alert-error" role="alert">
          {book.error || t("Order book unavailable")}
        </div>
      ) : !hasData ? (
        <div className="chart-dom-state chart-muted">
          {book?.status === "connecting" ? t("Connecting to order book…") : t("Waiting for order book updates…")}
        </div>
      ) : (
        <>
          <div className="chart-dom-cols">
            <span>{t("Price")}</span>
            <span>{t("Size")}</span>
            <span>{t("Total")}</span>
          </div>

          <div ref={bodyRef} className="chart-dom-body">
            <div className="chart-dom-side chart-dom-asks" aria-label={t("Asks")}>
              {asks.rows.map(row => (
                <div key={`a-${row.price}`} className="chart-dom-row" data-side="ask">
                  <span className="chart-dom-bar" style={{ width: `${row.pct.toFixed(1)}%` }} />
                  <span className="chart-dom-price">{formatPrice(row.price, precision)}</span>
                  <span className="chart-dom-qty">{fmtCompactQty(row.qty)}</span>
                  <span className="chart-dom-cum">{fmtCompactQty(row.cum)}</span>
                </div>
              ))}
            </div>

            <div className="chart-dom-mid">
              <span className="chart-dom-last">{midDisplay !== null ? formatPrice(midDisplay, precision) : "—"}</span>
              {spread !== null && (
                <span className="chart-dom-spread">
                  {t("Spread")} {formatPrice(spread, precision)}
                  {spreadPct !== null ? ` (${spreadPct.toFixed(2)}%)` : ""}
                </span>
              )}
            </div>

            <div className="chart-dom-side chart-dom-bids" aria-label={t("Bids")}>
              {bids.rows.map(row => (
                <div key={`b-${row.price}`} className="chart-dom-row" data-side="bid">
                  <span className="chart-dom-bar" style={{ width: `${row.pct.toFixed(1)}%` }} />
                  <span className="chart-dom-price">{formatPrice(row.price, precision)}</span>
                  <span className="chart-dom-qty">{fmtCompactQty(row.qty)}</span>
                  <span className="chart-dom-cum">{fmtCompactQty(row.cum)}</span>
                </div>
              ))}
            </div>
          </div>

          {book?.status === "error" && book.error && (
            <div className="chart-dom-banner chart-alert-error" role="alert">{book.error}</div>
          )}

          <div className="chart-dom-foot">
            <div className="chart-dom-pressure-labels">
              <span className="chart-dom-bid-label">{t("Bid")} {Math.round(bidShare)}% ({fmtCompactQty(bids.total)})</span>
              <span className="chart-dom-ask-label">({fmtCompactQty(asks.total)}) {Math.round(100 - bidShare)}% {t("Ask")}</span>
            </div>
            <div className="chart-dom-pressure-track">
              <span className="chart-dom-pressure-bid" style={{ width: `${bidShare.toFixed(1)}%` }} />
              <span className="chart-dom-pressure-ask" style={{ width: `${(100 - bidShare).toFixed(1)}%` }} />
            </div>
          </div>
        </>
      )}
    </aside>
  );
}
