/* Live Order Book / DOM subscription controller with strict cross-symbol cleanup and throttled state publishing. */
import type { Json, ModuleContext, Subscription } from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import type { ContractTypes as MarketTypes } from "../../../market/public/ts/types";
import { onPageVisible, reconnectDelay } from "../api";
import type { HeatmapSnapshot } from "../engine/heatmapPrimitive";
import { t } from "../i18n";
import { setDomBook, type InstrumentCapabilities } from "../store";
import type { ChartDocument } from "../wire";
import { parseTimeMs } from "./footprintController";
import { extractOrderBookColumns, orderBookSeries, parseBookPairs, parseHeatmapSnapshot } from "./heatmapController";

export interface BookLevels {
  bids: [number, number][];
  asks: [number, number][];
}

export class DomController {
  private disposed = false;
  private domEnabled = false;
  private lastInstrumentId = "";
  private obKey = "";
  private obSeq = 0;
  private obSub: Promise<Subscription | null> | null = null;
  private obAttempt = 0;
  private obReconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private obStopVisible: (() => void) | null = null;
  private obDisconnected = false;
  private lastBook: BookLevels | null = null;
  private domFlushTimer: ReturnType<typeof setTimeout> | null = null;
  private domStatus: "connecting" | "live" | "error" = "connecting";
  private domError: string | null = null;

  constructor(
    private readonly ctx: ModuleContext,
    private readonly chartId: string,
    private readonly onLiveSnapshot: (snap: HeatmapSnapshot) => void,
    private readonly onLiveSnapshots: (snaps: HeatmapSnapshot[]) => void,
  ) {}

  seedFromHistory(book: BookLevels): void {
    if (this.disposed || this.lastBook) return;
    this.lastBook = book;
    if (this.domEnabled) this.publish(false);
  }

  private publish(immediate = false): void {
    if (this.disposed || !this.domEnabled) return;
    const emit = () => {
      this.domFlushTimer = null;
      if (this.disposed || !this.domEnabled) return;
      setDomBook(this.chartId, {
        bids: this.lastBook?.bids ?? [],
        asks: this.lastBook?.asks ?? [],
        status: this.domStatus,
        error: this.domError,
        updatedAt: Date.now(),
      });
    };
    if (immediate) {
      if (this.domFlushTimer) { clearTimeout(this.domFlushTimer); this.domFlushTimer = null; }
      emit();
      return;
    }
    if (!this.domFlushTimer) {
      this.domFlushTimer = setTimeout(emit, 100);
    }
  }

  sync(
    document: ChartDocument,
    domEnabled: boolean,
    heatmapNeedsLiveBook: boolean,
    caps: InstrumentCapabilities | undefined,
  ): void {
    if (this.disposed) return;
    this.domEnabled = domEnabled;
    const capsLoaded = Boolean(caps?.loaded);
    const liveObAllowed = capsLoaded && Boolean(caps?.liveOrderBook);
    const instrumentId = document.instrument.instrumentId;
    const instrumentChanged = this.lastInstrumentId !== "" && this.lastInstrumentId !== instrumentId;
    this.lastInstrumentId = instrumentId;

    // Cross-symbol switch: clear old DOM data FIRST so stale bids/asks never flash on the new symbol.
    if (instrumentChanged) {
      this.stopOrderBook();
      this.lastBook = null;
      this.domStatus = "connecting";
      this.domError = null;
    }

    const needLiveOb = (domEnabled && liveObAllowed) || heatmapNeedsLiveBook;
    if (!domEnabled) {
      if (this.domFlushTimer) { clearTimeout(this.domFlushTimer); this.domFlushTimer = null; }
    } else if (!capsLoaded) {
      this.lastBook = null;
      this.domStatus = "connecting";
      this.domError = null;
      this.publish(true);
    } else if (!caps?.liveOrderBook) {
      this.lastBook = null;
      this.domStatus = "error";
      this.domError = null;
      this.publish(true);
    }

    if (!needLiveOb) {
      this.stopOrderBook();
      return;
    }

    if (instrumentId !== this.obKey) {
      this.stopOrderBook();
      this.obKey = instrumentId;
      this.lastBook = null;
      this.domStatus = "connecting";
      this.domError = null;
      if (domEnabled) this.publish(true);
      void this.startOrderBook(document.instrument);
    } else if (domEnabled) {
      this.publish(true);
    }
  }

  private clearReconnect(): void {
    if (this.obReconnectTimer) {
      clearTimeout(this.obReconnectTimer);
      this.obReconnectTimer = null;
    }
    this.obStopVisible?.();
    this.obStopVisible = null;
  }

  private scheduleReconnect(instrument: Instrument, seq: number, key: string): void {
    if (this.disposed || seq !== this.obSeq || this.obKey !== key) return;
    this.obDisconnected = true;
    this.clearReconnect();
    const delay = reconnectDelay(this.obAttempt++);
    this.obReconnectTimer = setTimeout(() => {
      this.obReconnectTimer = null;
      if (this.disposed || seq !== this.obSeq || this.obKey !== key) return;
      void this.startOrderBook(instrument);
    }, delay);
    this.obStopVisible = onPageVisible(() => {
      if (this.disposed || seq !== this.obSeq || this.obKey !== key || !this.obDisconnected) return;
      this.obAttempt = 0;
      this.clearReconnect();
      void this.startOrderBook(instrument);
    });
  }

  stopOrderBook(): void {
    this.obSeq += 1;
    this.obKey = "";
    this.obAttempt = 0;
    this.obDisconnected = false;
    this.clearReconnect();
    this.lastBook = null;
    if (this.obSub) {
      const sub = this.obSub;
      this.obSub = null;
      void sub.then(s => s?.close()).catch(() => undefined);
    }
  }

  dispose(): void {
    this.disposed = true;
    this.stopOrderBook();
    if (this.domFlushTimer) { clearTimeout(this.domFlushTimer); this.domFlushTimer = null; }
    setDomBook(this.chartId, null);
  }

  private async startOrderBook(instrument: Instrument): Promise<void> {
    const seq = ++this.obSeq;
    const key = this.obKey;
    this.obDisconnected = false;
    this.clearReconnect();
    const obSeries = await orderBookSeries(instrument.instrumentId);
    if (this.disposed || seq !== this.obSeq || this.obKey !== key) return;
    const params = { instrument, series: obSeries, depth: 50 };
    const permanent = (err: unknown) => {
      const code = err && typeof err === "object" && "code" in err ? String((err as { code?: unknown }).code ?? "") : "";
      return code === "unsupported" || code === "not_found" || code === "invalid_input";
    };
    this.obSub = this.ctx.streams.subscribe("market.session", params as unknown as Json, raw => {
      if (this.disposed || seq !== this.obSeq || this.obKey !== key) return;
      const item = raw as unknown as MarketTypes["stream:session"]["item"];
      if (item.type === "update" && item.row) {
        this.obAttempt = 0;
        const row = item.row as Record<string, unknown>;
        const bids = parseBookPairs(row.bids);
        const asks = parseBookPairs(row.asks);
        if (bids.length || asks.length) {
          this.lastBook = { bids, asks };
          this.domStatus = "live";
          this.domError = null;
          if (this.domEnabled) this.publish();
          const ms = parseTimeMs(row.time) ?? Date.now();
          const bucket = Math.floor(ms / 60_000) * 60_000;
          const snap = parseHeatmapSnapshot(bucket, { bids, asks });
          if (snap) this.onLiveSnapshot(snap);
        }
      } else if (item.type === "replace" && item.page?.columns) {
        this.obAttempt = 0;
        const { snapshots, lastBook } = extractOrderBookColumns(item.page.columns as Record<string, unknown[]>);
        if (snapshots.length) this.onLiveSnapshots(snapshots);
        if (lastBook) {
          this.lastBook = lastBook;
          this.domStatus = "live";
          this.domError = null;
          if (this.domEnabled) this.publish(true);
        }
      } else if (item.type === "status") {
        if (item.state === "failed") {
          this.domStatus = "error";
          this.domError = item.problem?.message ?? t("Order book stream failed");
          if (this.domEnabled) this.publish(true);
        } else if (item.state === "live" || item.state === "delayed") {
          this.obAttempt = 0;
          this.domStatus = "live";
          this.domError = null;
          if (this.domEnabled) this.publish();
        } else if (item.state === "connecting" || item.state === "recovering") {
          if (!this.lastBook) this.domStatus = "connecting";
          this.domError = item.problem?.message ?? null;
          if (this.domEnabled) this.publish();
        }
      }
    }, {
      onEnd: error => {
        if (this.disposed || seq !== this.obSeq || this.obKey !== key) return;
        this.obSub = null;
        if (error) {
          this.domStatus = "error";
          this.domError = error.message;
          if (this.domEnabled) this.publish(true);
        }
        if (!permanent(error)) this.scheduleReconnect(instrument, seq, key);
      },
    }).then(sub => {
      if (this.disposed || seq !== this.obSeq || this.obKey !== key) {
        sub.close();
        return null;
      }
      return sub;
    }, err => {
      if (!this.disposed && seq === this.obSeq && this.obKey === key) {
        this.obSub = null;
        this.domStatus = "error";
        this.domError = err instanceof Error ? err.message : String(err);
        if (this.domEnabled) this.publish(true);
        if (!permanent(err)) this.scheduleReconnect(instrument, seq, key);
      }
      return null;
    });
  }
}
