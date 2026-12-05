import { describe, expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import { panelCall } from "../panel/data";
import { scheduleBoardDetailFetch } from "./Detail";

describe("board Detail rapid-switch debounce and AbortSignal cancellation", () => {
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
});
