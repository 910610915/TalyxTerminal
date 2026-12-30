/* K-line bottom event marks primitive (Scheme A): paints standing structured badges inside the
   bottom of the main price pane right above the time axis — D (dividend), S (split), E (earnings),
   and M (3-star high-importance macro / central bank) on both daily and intraday timeframes. */
import type {
  IChartApiBase, IPrimitivePaneRenderer, IPrimitivePaneView, ISeriesPrimitive,
  SeriesAttachedParameter,
} from "lightweight-charts";
import type { CanvasRenderingTarget2D } from "fancy-canvas";
import { contrastInk } from "@talyx/sdk";
import type { ContractTypes as MarketTypes } from "../../../market/public/ts/types";
import { withAlpha, type ChartColors } from "./theme";
import { upperBound, type FutureBars } from "./timeMap";
import { isDailyOrLonger } from "../chart/timeframes";
import type { EventMarksSettings } from "../wire";

export type ChartEventItem = MarketTypes["read_events"]["output"]["events"][number];

export interface StandingBadge {
  key: string;
  barTime: number;
  mark: "D" | "S" | "E" | "M";
  events: ChartEventItem[];
}

export interface EventBadgeHit {
  kind: "standing";
  key: string;
  barTime: number;
  mark: "D" | "S" | "E" | "M";
  events: ChartEventItem[];
  x: number;
  y: number;
}

const BADGE_RADIUS = 9;
const BADGE_BOTTOM_OFFSET = 12;
const STACK_STEP = 21;
const MIN_CLUSTER_GAP_PX = BADGE_RADIUS * 2 - 2;

export interface ClusteredBadge {
  key: string;
  barTime: number;
  mark: StandingBadge["mark"];
  events: ChartEventItem[];
  x: number;
  barCount: number;
}

/** Merge overlapping badges of the same mark within `minGapPx` (e.g. dense D dividends on 1M All) into a single clustered badge. */
export function clusterVisibleBadges(
  positioned: readonly { badge: StandingBadge; x: number }[],
  minGapPx = MIN_CLUSTER_GAP_PX,
): ClusteredBadge[] {
  const byMark = new Map<StandingBadge["mark"], { badge: StandingBadge; x: number }[]>();
  for (const item of positioned) {
    let list = byMark.get(item.badge.mark);
    if (!list) { list = []; byMark.set(item.badge.mark, list); }
    list.push(item);
  }
  const result: ClusteredBadge[] = [];
  for (const [mark, items] of byMark.entries()) {
    items.sort((a, b) => a.x - b.x);
    let group: { badge: StandingBadge; x: number }[] = [];
    const flush = () => {
      if (!group.length) return;
      if (group.length === 1) {
        const only = group[0];
        result.push({
          key: only.badge.key,
          barTime: only.badge.barTime,
          mark,
          events: only.badge.events,
          x: only.x,
          barCount: 1,
        });
      } else {
        const first = group[0];
        const last = group[group.length - 1];
        const avgX = group.reduce((acc, item) => acc + item.x, 0) / group.length;
        const events = group.flatMap(item => item.badge.events);
        result.push({
          key: `cluster:${mark}:${first.badge.barTime}-${last.badge.barTime}`,
          barTime: last.badge.barTime,
          mark,
          events,
          x: avgX,
          barCount: group.length,
        });
      }
      group = [];
    };
    for (const item of items) {
      if (group.length && item.x - group[group.length - 1].x >= minGapPx) {
        flush();
      }
      group.push(item);
    }
    flush();
  }
  result.sort((a, b) => a.x - b.x || a.mark.localeCompare(b.mark));
  return result;
}

function markColor(mark: "D" | "S" | "E" | "M", colors: ChartColors): string {
  switch (mark) {
    case "D": return colors.up;
    case "S": return colors.series[0] ?? colors.accent;
    case "E": return colors.accent;
    case "M": return colors.down;
  }
}

function isDarkHex(hex: string): boolean {
  const m = /^#?([0-9a-f]{6})/i.exec(hex.trim());
  if (!m) return true;
  const v = parseInt(m[1], 16);
  const lum = 0.299 * ((v >> 16) & 255) + 0.587 * ((v >> 8) & 255) + 0.114 * (v & 255);
  return lum < 140;
}

export class EventMarksPrimitive implements ISeriesPrimitive<number> {
  private chart: IChartApiBase<number> | null = null;
  private request: () => void = () => undefined;
  private enabled = true;
  private standing: StandingBadge[] = [];
  private selectedKey: string | null = null;
  private colors: ChartColors;
  private hitBoxes: { hit: EventBadgeHit; left: number; top: number; right: number; bottom: number }[] = [];
  private readonly view: IPrimitivePaneView;

  constructor(colors: ChartColors) {
    this.colors = colors;
    this.view = {
      zOrder: () => "top",
      renderer: (): IPrimitivePaneRenderer => ({
        draw: (target: CanvasRenderingTarget2D) => this.draw(target),
      }),
    };
  }

  attached(param: SeriesAttachedParameter<number>): void {
    this.chart = param.chart;
    this.request = param.requestUpdate;
  }

  detached(): void {
    this.chart = null;
    this.hitBoxes = [];
  }

  updateAllViews(): void {}
  paneViews(): readonly IPrimitivePaneView[] { return [this.view]; }

  configure(options: { enabled: boolean; colors?: ChartColors }): void {
    this.enabled = options.enabled;
    if (options.colors) this.colors = options.colors;
    if (!this.enabled) this.hitBoxes = [];
    this.request();
  }

  setEvents(standing: StandingBadge[]): void {
    this.standing = standing;
    this.request();
  }

  setSelectedKey(key: string | null): void {
    if (this.selectedKey === key) return;
    this.selectedKey = key;
    this.request();
  }

  badgeAt(x: number, y: number): EventBadgeHit | null {
    if (!this.enabled) return null;
    for (let i = this.hitBoxes.length - 1; i >= 0; i--) {
      const box = this.hitBoxes[i];
      if (x >= box.left - 3 && x <= box.right + 3 && y >= box.top - 3 && y <= box.bottom + 3) {
        return box.hit;
      }
    }
    return null;
  }

  private draw(target: CanvasRenderingTarget2D): void {
    this.hitBoxes = [];
    if (!this.enabled || !this.chart) return;
    const ts = this.chart.timeScale();
    const colors = this.colors;
    const dark = isDarkHex(colors.background);

    target.useMediaCoordinateSpace(({ context: ctx, mediaSize }) => {
      if (mediaSize.height < 36) return;
      ctx.save();
      ctx.beginPath();
      ctx.rect(0, 0, mediaSize.width, mediaSize.height);
      ctx.clip();

      const baseY = mediaSize.height - BADGE_BOTTOM_OFFSET;
      const positioned: { badge: StandingBadge; x: number }[] = [];
      for (const badge of this.standing) {
        const x = ts.timeToCoordinate(badge.barTime);
        if (x === null || x < -BADGE_RADIUS || x > mediaSize.width + BADGE_RADIUS) continue;
        positioned.push({ badge, x });
      }
      const clusters = clusterVisibleBadges(positioned);
      const stacksBySlot = new Map<number, number>();

      // Standing circular letter badges: D (dividend), S (split), E (earnings), M (3-star macro)
      for (const cluster of clusters) {
        const slot = Math.round(cluster.x / MIN_CLUSTER_GAP_PX);
        const level = stacksBySlot.get(slot) ?? 0;
        stacksBySlot.set(slot, level + 1);
        const x = cluster.x;
        const y = baseY - level * STACK_STEP;
        const accent = markColor(cluster.mark, colors);
        const active = this.selectedKey === cluster.key;

        ctx.beginPath();
        ctx.arc(x, y, BADGE_RADIUS, 0, Math.PI * 2);
        ctx.fillStyle = active ? accent : withAlpha(accent, dark ? 0.22 : 0.16);
        ctx.fill();
        ctx.lineWidth = active ? 1.6 : 1.1;
        ctx.strokeStyle = accent;
        ctx.stroke();

        ctx.font = `600 10px ${colors.font}`;
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillStyle = active ? contrastInk(accent) : accent;
        ctx.fillText(cluster.mark, x, y + 0.5);

        if (cluster.barCount > 1 || cluster.events.length > 1) {
          const countText = cluster.events.length > 99 ? "99+" : String(cluster.events.length);
          const pillW = countText.length > 2 ? 18 : countText.length > 1 ? 14 : 11;
          const pillH = 10;
          const px = x + BADGE_RADIUS - 3;
          const py = y - BADGE_RADIUS - 2;
          ctx.fillStyle = accent;
          ctx.beginPath();
          ctx.roundRect(px - pillW / 2, py - pillH / 2, pillW, pillH, 4);
          ctx.fill();
          ctx.font = `700 8px ${colors.font}`;
          ctx.fillStyle = contrastInk(accent);
          ctx.fillText(countText, px, py + 0.5);
        }

        this.hitBoxes.push({
          hit: { kind: "standing", key: cluster.key, barTime: cluster.barTime, mark: cluster.mark, events: cluster.events, x, y },
          left: x - BADGE_RADIUS,
          top: y - BADGE_RADIUS,
          right: x + BADGE_RADIUS,
          bottom: y + BADGE_RADIUS,
        });
      }

      ctx.restore();
    });
  }
}

export interface EventBucketContext {
  instrumentId?: string;
  symbol?: string;
  venueId?: string;
  assetClass?: string;
  calendarId?: string;
  base?: string | null;
  quote?: string | null;
  currency?: string | null;
  lang?: string;
  /** Chart timeframe (e.g. "1m", "1h", "1d", "1w"). Daily-or-longer limits M badges to today & future. */
  timeframe?: string;
  /** Future bar schedule (matching ChartView.extendFuture) so upcoming events map onto future whitespace bars. */
  future?: FutureBars | null;
  /** Reference "now" UTC ms (defaults to Date.now(); injectable for deterministic tests). */
  nowMs?: number;
  /** Replay observation cutoff UTC ms; rejects all events strictly after this instant and disables future whitespace projection. */
  cutoffMs?: number | null;
}

/** Whether equity corporate events (dividends, splits, earnings) apply to this asset class. */
export function isEquityEventsAssetClass(assetClass?: string | null): boolean {
  return assetClass === "equity";
}

/** Whether 3-star macro (M) marks are shown: off by default on equities, on by default for all other asset classes. */
export function isMacroEventsEnabled(settings?: EventMarksSettings, assetClass?: string | null): boolean {
  if (isEquityEventsAssetClass(assetClass)) return settings?.macro === true;
  return settings?.macro !== false;
}

const EUROZONE_ECONOMIES = new Set([
  "EU", "EUR", "EMU", "EZ", "EUROZONE", "EURO AREA",
  "DE", "DEU", "GERMANY",
  "FR", "FRA", "FRANCE",
  "IT", "ITA", "ITALY",
  "ES", "ESP", "SPAIN",
  "NL", "NLD", "NETHERLANDS",
  "BE", "BEL", "BELGIUM",
  "AT", "AUT", "AUSTRIA",
  "PT", "PRT", "PORTUGAL",
  "IE", "IRL", "IRELAND",
  "FI", "FIN", "FINLAND",
  "GR", "GRC", "GREECE",
  "SK", "SVK", "SLOVAKIA",
  "SI", "SVN", "SLOVENIA",
  "EE", "EST", "ESTONIA",
  "LV", "LVA", "LATVIA",
  "LT", "LTU", "LITHUANIA",
  "LU", "LUX", "LUXEMBOURG",
  "MT", "MLT", "MALTA",
  "CY", "CYP", "CYPRUS",
  "HR", "HRV", "CROATIA",
]);

const EUROZONE_ZH = new Set([
  "欧元区", "欧洲", "德国", "法国", "意大利", "西班牙", "荷兰", "比利时", "奥地利", "葡萄牙",
  "爱尔兰", "芬兰", "希腊", "斯洛伐克", "斯洛文尼亚", "爱沙尼亚", "拉脱维亚", "立陶宛",
  "卢森堡", "马耳他", "塞浦路斯", "克罗地亚",
]);

function normalizeEconomy(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  const text = raw.trim();
  if (!text) return null;
  const upper = text.toUpperCase();
  if (upper === "US" || upper === "USA" || upper === "USD" || text === "美国") return "US";
  if (upper === "CN" || upper === "CHN" || upper === "CNY" || upper === "RMB" || text === "中国") return "CN";
  if (upper === "HK" || upper === "HKG" || upper === "HKD" || text === "香港" || text === "中国香港") return "HK";
  if (upper === "TW" || upper === "TWN" || upper === "TWD" || text === "台湾" || text === "中国台湾") return "TW";
  if (EUROZONE_ECONOMIES.has(upper) || EUROZONE_ZH.has(text)) return "EU";
  if (upper === "GB" || upper === "UK" || upper === "GBP" || text === "英国") return "GB";
  if (upper === "JP" || upper === "JPN" || upper === "JPY" || text === "日本") return "JP";
  if (upper === "AU" || upper === "AUS" || upper === "AUD" || text === "澳大利亚") return "AU";
  if (upper === "CA" || upper === "CAN" || upper === "CAD" || text === "加拿大") return "CA";
  if (upper === "CH" || upper === "CHE" || upper === "CHF" || text === "瑞士") return "CH";
  if (upper === "NZ" || upper === "NZL" || upper === "NZD" || text === "新西兰") return "NZ";
  return upper;
}

/** Relevant macro economies for a chart instrument: US/Crypto -> US, CN -> CN+US, HK -> HK+CN+US, FX -> base+quote. */
export function relevantEconomiesForInstrument(ctx?: EventBucketContext): Set<string> {
  if (!ctx) return new Set(["US"]);
  if (ctx.assetClass === "fx") {
    const out = new Set<string>();
    const b = normalizeEconomy(ctx.base);
    const q = normalizeEconomy(ctx.quote);
    if (b) out.add(b);
    if (q) out.add(q);
    return out.size ? out : new Set(["US"]);
  }
  const venue = (ctx.venueId ?? "").toUpperCase();
  const cal = (ctx.calendarId ?? "").toUpperCase();
  const ccy = normalizeEconomy(ctx.currency);
  if (venue === "CN" || cal === "XSHG" || cal === "XSHE" || ccy === "CN") return new Set(["CN", "US"]);
  if (venue === "HK" || cal === "XHKG" || ccy === "HK") return new Set(["HK", "CN", "US"]);
  if (venue === "TW" || cal === "XTAI" || cal === "ROCO" || ccy === "TW") return new Set(["TW", "US"]);
  if (venue === "JP" || cal === "XTKS" || ccy === "JP") return new Set(["JP", "US"]);
  if (venue === "EU" || ccy === "EU") return new Set(["EU", "US"]);
  if (venue === "GB" || venue === "UK" || ccy === "GB") return new Set(["GB", "US"]);
  return new Set(["US"]);
}

export function macroProviderMatchesLanguage(provider: string | null | undefined, lang?: string): boolean {
  const key = (provider ?? "").trim().toLowerCase();
  if (!key) return true;
  const isZh = (lang ?? "en").toLowerCase().startsWith("zh");
  const isWscn = key === "wscn" || key === "wscn_calendar" || key === "wallstreetcn" || key === "华尔街见闻";
  const isFf = key === "forexfactory" || key === "forex factory";
  if (isZh) return !isFf;
  return !isWscn;
}

const HOUR_MS = 3_600_000;
const DAY_MS = 86_400_000;
const FUTURE_AHEAD = 500;
const SESSION_DAILY_MIN_MS = 5 * HOUR_MS;
const SESSION_DAILY_MAX_MS = 20 * HOUR_MS;
const POST_MARKET_GRACE_MS = 8 * HOUR_MS;

function barEndOf(openMs: number, closeMs: number | undefined): number {
  if (closeMs === undefined || closeMs <= openMs) return openMs;
  const span = closeMs - openMs;
  return (span >= SESSION_DAILY_MIN_MS && span < SESSION_DAILY_MAX_MS)
    ? closeMs + POST_MARKET_GRACE_MS
    : closeMs;
}

/** Map structured Market EventItems (D / S / E + 3-star M) onto loaded and future bar timestamps. */
export function bucketEventsToBars(
  events: ChartEventItem[],
  barTimes: number[],
  barCloseTimes: number[],
  settings?: EventMarksSettings,
  context?: EventBucketContext,
): { standing: StandingBadge[] } {
  const standingMap = new Map<string, StandingBadge>();
  if (!barTimes.length || !events.length || settings?.enabled === false) {
    return { standing: [] };
  }
  const isEquity = context?.assetClass == null || isEquityEventsAssetClass(context.assetClass);
  const showCorp = isEquity && settings?.corporate !== false;
  const showEarn = isEquity && settings?.earnings !== false;
  const showMacro = isMacroEventsEnabled(settings, context?.assetClass);
  const instrumentId = context?.instrumentId;
  const allowedEconomies = relevantEconomiesForInstrument(context);

  const firstStart = barTimes[0];
  const lastIdx = barTimes.length - 1;
  const lastStart = barTimes[lastIdx];
  const rawLastClose = barCloseTimes[lastIdx] ?? lastStart;
  const lastSpan = rawLastClose - lastStart;
  const isSessionDaily = lastSpan >= SESSION_DAILY_MIN_MS && lastSpan < SESSION_DAILY_MAX_MS;
  const fallbackDaily = lastSpan === 0 && barTimes.length >= 2 && (lastStart - barTimes[lastIdx - 1]) >= SESSION_DAILY_MAX_MS;
  const lastEnd = isSessionDaily
    ? rawLastClose + POST_MARKET_GRACE_MS
    : fallbackDaily
      ? lastStart + DAY_MS
      : rawLastClose;

  const dailyOrLonger = context?.timeframe
    ? isDailyOrLonger(context.timeframe)
    : (isSessionDaily || fallbackDaily || lastSpan >= SESSION_DAILY_MAX_MS);
  const cutoffMs = context?.cutoffMs ?? null;
  const nowMs = cutoffMs ?? context?.nowMs ?? Date.now();
  const todayUtcStart = Math.floor(nowMs / DAY_MS) * DAY_MS;
  const lastBarDayUtc = Math.floor(lastStart / DAY_MS) * DAY_MS;
  const macroDailyCutoffMs = todayUtcStart >= lastBarDayUtc && todayUtcStart <= lastEnd + 3 * DAY_MS
    ? todayUtcStart
    : lastBarDayUtc;

  const findFutureBarTime = (eventMs: number): number | null => {
    if (cutoffMs !== null) return null;
    const future = context?.future;
    if (!future) return null;
    if (future.kind === "continuous") {
      if (future.step <= 0) return null;
      const k = Math.floor((eventMs - lastStart) / future.step);
      return k >= 1 && k <= FUTURE_AHEAD ? lastStart + k * future.step : null;
    }
    const startIdx = upperBound(future.open, lastStart);
    const endIdx = Math.min(future.open.length, startIdx + FUTURE_AHEAD);
    if (startIdx >= endIdx) return null;
    if (eventMs < future.open[startIdx]) return future.open[startIdx];
    let lo = startIdx;
    let hi = endIdx - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (future.open[mid] <= eventMs) lo = mid;
      else hi = mid - 1;
    }
    if (eventMs > barEndOf(future.open[lo], future.close[lo])) {
      return lo + 1 < endIdx ? future.open[lo + 1] : null;
    }
    return future.open[lo];
  };

  const findBarTime = (eventMs: number): number | null => {
    if (eventMs < firstStart) return null;
    if (eventMs > lastEnd) return findFutureBarTime(eventMs);
    let lo = 0;
    let hi = lastIdx;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (barTimes[mid] <= eventMs) lo = mid;
      else hi = mid - 1;
    }
    const closeMs = barCloseTimes[lo];
    if (closeMs !== undefined && closeMs > barTimes[lo]) {
      if (eventMs > barEndOf(barTimes[lo], closeMs)) {
        if (lo + 1 < barTimes.length) return barTimes[lo + 1];
        return findFutureBarTime(eventMs);
      }
    }
    return barTimes[lo] ?? null;
  };

  for (const ev of events) {
    // Scheme A: strictly structured D / S / E (exact instrument) and 3-star M (macro/central_bank); never news/filings.
    if (ev.kind === "filing" || ev.kind === "news") continue;

    const ms = Date.parse(ev.time);
    if (!Number.isFinite(ms)) continue;
    if (cutoffMs !== null && ms > cutoffMs) continue;
    const barTime = findBarTime(ms);
    if (barTime === null) continue;

    const matchesInstrument = () => {
      if (!instrumentId) return true;
      if (ev.instrumentId === instrumentId) return true;
      const rawSymbol = (ev as unknown as { symbol?: unknown }).symbol;
      const evSymbol = typeof rawSymbol === "string" ? rawSymbol.trim().toUpperCase() : "";
      return ev.instrumentId == null && Boolean(evSymbol && context?.symbol && evSymbol === context.symbol.trim().toUpperCase());
    };

    if (ev.kind === "action") {
      if (!showCorp) continue;
      if (!matchesInstrument()) continue;
      const mark = ev.mark === "S" ? "S" : "D";
      const key = `${mark}:${barTime}`;
      let badge = standingMap.get(key);
      if (!badge) { badge = { key, barTime, mark, events: [] }; standingMap.set(key, badge); }
      badge.events.push(ev);
      continue;
    }
    if (ev.kind === "earnings") {
      if (!showEarn) continue;
      if (!matchesInstrument()) continue;
      const key = `E:${barTime}`;
      let badge = standingMap.get(key);
      if (!badge) { badge = { key, barTime, mark: "E", events: [] }; standingMap.set(key, badge); }
      badge.events.push(ev);
      continue;
    }
    if ((ev.kind === "macro" || ev.kind === "central_bank") && ev.importance >= 3) {
      if (!showMacro) continue;
      if (dailyOrLonger && ms < macroDailyCutoffMs) continue;
      if (!macroProviderMatchesLanguage(ev.provider, context?.lang)) continue;
      const details = (ev.details ?? {}) as Record<string, unknown>;
      const ccyEcon = normalizeEconomy(details.currency);
      const econ = ccyEcon === "EU" ? "EU" : (normalizeEconomy(details.country) ?? ccyEcon);
      if (econ !== null && !allowedEconomies.has(econ)) continue;
      const key = `M:${barTime}`;
      let badge = standingMap.get(key);
      if (!badge) { badge = { key, barTime, mark: "M", events: [] }; standingMap.set(key, badge); }
      badge.events.push(ev);
    }
  }

  return { standing: [...standingMap.values()] };
}
