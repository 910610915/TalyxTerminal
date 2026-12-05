import { describe, expect, it } from "vitest";
import {
  buildRemoveWatchlistItemOp,
  formatDeleteWatchlistConfirm,
  resolveWatchlistRowLabels,
  shouldApplyPerfFillResponse,
  watchlistColumnWidths,
} from "./watchlistHelpers";

describe("Watchlists User Rule 2: quick remove, delete confirmation, label dedupe, perfFill race, half-screen widths", () => {
  it("builds a direct single-row removal payload without confirmation", () => {
    const op = buildRemoveWatchlistItemOp("wl-1", 5, {
      instrumentId: "inst-aapl",
      symbol: "AAPL",
      code: "AAPL",
    });
    expect(op).toEqual({
      op: "update",
      watchlistId: "wl-1",
      revision: 5,
      remove: ["inst-aapl"],
    });
  });

  it("formats delete-watchlist confirmation with both name and instrument count", () => {
    const single = formatDeleteWatchlistConfirm("Core Tech", 1);
    expect(single).toContain("Core Tech");
    expect(single).toContain("1 instrument");

    const multi = formatDeleteWatchlistConfirm("Crypto Watch", 14);
    expect(multi).toContain("Crypto Watch");
    expect(multi).toContain("14 instruments");
  });

  it("prevents duplicate BTCUSDT BTCUSDT labels when code and name match", () => {
    const dup = resolveWatchlistRowLabels({
      name: "BTCUSDT",
      code: "BTCUSDT",
      sym: true,
      crypto: true,
      market: "CR",
    });
    expect(dup.primary).toBe("BTCUSDT");
    expect(dup.secondary).toBeNull();

    const withVenue = resolveWatchlistRowLabels({
      name: "BTCUSDT",
      code: "BTCUSDT",
      sym: true,
      crypto: true,
      market: "CR",
      venue: "binance",
    });
    expect(withVenue.primary).toBe("BTCUSDT");
    expect(withVenue.secondary).toBe("binance");

    const hk = resolveWatchlistRowLabels({
      name: "Tencent Holdings Limited",
      code: "00700.HK",
      sym: false,
      crypto: false,
      market: "HK",
    });
    expect(hk.primary).toBe("Tencent Holdings Limited");
    expect(hk.secondary).toBe("00700.HK");
    expect(hk.codeSecondary).toBe(true);
  });

  it("blocks stale cross-list and empty-list pollPerfFill responses", () => {
    // Active matching request on non-empty Performance tab -> apply
    expect(
      shouldApplyPerfFillResponse({
        requestSeq: 4,
        currentSeq: 4,
        requestListId: "wl-a",
        activeListId: "wl-a",
        activeListCount: 10,
        activeView: "Performance",
      }),
    ).toBe(true);

    // Switched to another list -> drop stale response
    expect(
      shouldApplyPerfFillResponse({
        requestSeq: 4,
        currentSeq: 4,
        requestListId: "wl-a",
        activeListId: "wl-b",
        activeListCount: 5,
        activeView: "Performance",
      }),
    ).toBe(false);

    // Switched to an empty list -> drop stale response so progress bar never lingers
    expect(
      shouldApplyPerfFillResponse({
        requestSeq: 4,
        currentSeq: 4,
        requestListId: "wl-a",
        activeListId: "wl-a",
        activeListCount: 0,
        activeView: "Performance",
      }),
    ).toBe(false);

    // Switched back to Overview -> drop
    expect(
      shouldApplyPerfFillResponse({
        requestSeq: 4,
        currentSeq: 4,
        requestListId: "wl-a",
        activeListId: "wl-a",
        activeListCount: 10,
        activeView: "Overview",
      }),
    ).toBe(false);
  });

  it("keeps half-screen columns compact so Chg % and row quick-remove never clip", () => {
    const compactWidths = watchlistColumnWidths(480, true);
    const total = compactWidths.nameW + compactWidths.sparkW + compactWidths.lastW + compactWidths.pctW + compactWidths.removeW;
    expect(total).toBeLessThanOrEqual(480);
    expect(compactWidths.pctW).toBeGreaterThanOrEqual(72);
  });
});
