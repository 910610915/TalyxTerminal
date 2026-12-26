import { describe, expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import { panelCall } from "../panel/data";
import { intradaySparkPointsOf, intradayXFractions } from "./charts";
import { BoardDetailModeContext, buildDownloadTarget, resolveDetailQuote, scheduleBoardDetailFetch } from "./Detail";

describe("board Detail rapid-switch debounce, AbortSignal cancellation, and quote coherence", () => {
  it("panelCall forwards AbortSignal and rejects immediately when aborted mid-flight", async () => {
    let seenSignal: AbortSignal | null | undefined;
    const ctx = {
      routes: {
        fetch: (_route: string, init?: RequestInit) => {
          seenSignal = init?.signal;
          return new Promise<Response>(() => {
            // Never resolves — verifies abort interrupts awaiting immediately.
          });
        },
      },
    } as unknown as ModuleContext;

    const controller = new AbortController();
    const pending = panelCall(ctx, "board_detail", { symbol: "AAPL" }, controller.signal);
    expect(seenSignal).toBe(controller.signal);
    controller.abort();
    await expect(pending).rejects.toMatchObject({ name: "AbortError" });
  });

  it("debounces 10 rapid symbol switches into 1 backend request and aborts in-flight requests on late switch", async () => {
    vi.useFakeTimers();
    try {
      const calls: { symbol: string; signal?: AbortSignal | null }[] = [];
      const resolvers: Array<() => void> = [];
      const ctx = {
        routes: {
          fetch: (_route: string, init?: RequestInit) => {
            const body = JSON.parse(String(init?.body ?? "{}")) as { symbol?: string };
            calls.push({ symbol: body.symbol ?? "", signal: init?.signal });
            return new Promise<Response>(resolve => {
              resolvers.push(() => resolve({
                ok: true,
                json: async () => ({
                  found: true,
                  instrument: { symbol: body.symbol },
                  daily: [],
                  intraday: [],
                  financials: [],
                  filings: [],
                }),
              } as unknown as Response));
            });
          },
        },
      } as unknown as ModuleContext;

      const received: string[] = [];
      let cleanup: (() => void) | undefined;
      for (let i = 1; i <= 10; i++) {
        cleanup?.();
        cleanup = scheduleBoardDetailFetch(
          ctx,
          { symbol: `SYM${i}` },
          res => { received.push(String((res.instrument as { symbol?: string } | null)?.symbol ?? "")); },
          () => {},
          100,
        );
        vi.advanceTimersByTime(40);
      }
      // 9 prior clicks were cancelled before 100ms elapsed; only SYM10 should fire after remaining 60ms.
      expect(calls).toHaveLength(0);
      vi.advanceTimersByTime(60);
      expect(calls).toHaveLength(1);
      expect(calls[0]!.symbol).toBe("SYM10");
      expect(calls[0]!.signal?.aborted).toBe(false);

      // Now simulate switching to SYM11 while SYM10 is still in-flight: SYM10's signal MUST abort!
      cleanup?.();
      expect(calls[0]!.signal?.aborted).toBe(true);
      const cleanup11 = scheduleBoardDetailFetch(
        ctx,
        { symbol: "SYM11" },
        res => { received.push(String((res.instrument as { symbol?: string } | null)?.symbol ?? "")); },
        () => {},
        100,
      );
      vi.advanceTimersByTime(100);
      expect(calls).toHaveLength(2);
      expect(calls[1]!.symbol).toBe("SYM11");

      // Even if SYM10 resolves late, it must be ignored; SYM11 resolves and delivers cleanly.
      resolvers[0]?.();
      resolvers[1]?.();
      await vi.advanceTimersByTimeAsync(0);
      expect(received).toEqual(["SYM11"]);
      cleanup11();
    } finally {
      vi.useRealTimers();
    }
  });

  it("resolves (last, prev, chg, pct) as a single coherent tuple on CN ex-dividend days (600519.SH)", () => {
    // Map click stub carries pct=2.02 with last=null, prev=undefined; loadedInst carries authoritative ex-div quote.
    const mapStub = { last: null, prev: undefined, chg: undefined, pct: 2.02 };
    const loadedExDiv = { last: 1516.44, prev: 1486.4, chg: 30.04, pct: 2.02 };
    const q1 = resolveDetailQuote(mapStub, loadedExDiv);
    expect(q1.last).toBe(1516.44);
    expect(q1.prev).toBe(1486.4);
    expect(q1.chg).toBeCloseTo(30.04, 4);
    expect(q1.pct).toBeCloseTo(2.02, 2);

    // Partial row stub with last + pct from Source A vs mismatched prev from Source B must NEVER mix (+4.44 with +2.02%).
    const partialRow = { last: 1516.44, prev: undefined, chg: undefined, pct: 2.02 };
    const loadedUnadj = { last: 1516.44, prev: 1512.0, chg: 4.44, pct: 0.29 };
    const q2 = resolveDetailQuote(partialRow, loadedUnadj);
    expect(q2.prev).toBe(1512.0);
    expect(q2.chg).toBeCloseTo(4.44, 4);
    expect(q2.pct).toBeCloseTo(0.29, 2);

    // Consistent live streaming tick without prev reuses loadedInst.prev and recomputes coherent chg/pct.
    const liveTick = { last: 1520.0, prev: undefined, chg: undefined, pct: 2.26 };
    const q3 = resolveDetailQuote(liveTick, loadedExDiv);
    expect(q3.last).toBe(1520.0);
    expect(q3.prev).toBe(1486.4);
    expect(q3.chg).toBeCloseTo(33.6, 4);
    expect(q3.pct).toBeCloseTo(((1520.0 / 1486.4) - 1) * 100, 4);

    // Complete live row with both last and prev takes precedence cleanly.
    const fullLive = { last: 105.0, prev: 100.0, chg: 5.0, pct: 5.0 };
    const q4 = resolveDetailQuote(fullLive, { last: 101.0, prev: 100.0, chg: 1.0, pct: 1.0 });
    expect(q4).toEqual({ last: 105.0, prev: 100.0, chg: 5.0, pct: 5.0 });
  });

  it("never falls back to daily sparklines when real intraday points are absent", () => {
    expect(intradaySparkPointsOf({ intradaySpark: undefined })).toEqual([]);
    expect(intradaySparkPointsOf({ intradaySpark: [] })).toEqual([]);
    const mapped = intradayXFractions([], "US", {
      tz: "America/New_York",
      open: 570,
      close: 960,
      ticks: ["09:30", "12:00", "16:00"],
      live: true,
    });
    expect(mapped.points).toHaveLength(0);
    expect(mapped.fracs).toHaveLength(0);
    // BoardDetailModeContext defaults to null (panel-scoped, no shared module-global lastMode).
    expect(BoardDetailModeContext).toBeDefined();
  });

  it("routes TW instruments to market='tw' in buildDownloadTarget with or without explicit venue", () => {
    const byMarketOnly = buildDownloadTarget(
      { symbol: "2330.TW", code: "2330.TW", name: "台積電", market: "TW", dp: 2, last: 1080, pct: 1.5 },
      "equity",
    );
    expect(byMarketOnly).toMatchObject({ market: "tw", venue: "TW", symbol: "2330.TW", label: "2330.TW · 台積電" });

    const byVenue = buildDownloadTarget(
      { instrumentId: "vi2_tw_6488", symbol: "6488.TWO", code: "6488.TWO", name: "環球晶", market: "TW", venue: "TW", dp: 2, last: 516, pct: 3.2 },
      "equity",
    );
    expect(byVenue).toMatchObject({ instrumentId: "vi2_tw_6488", market: "tw", venue: "TW", symbol: "6488.TWO" });
  });
});
