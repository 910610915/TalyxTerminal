import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TxRoot, TxToastProvider, type ErrorValue, type ModuleContext, type Subscription } from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import { store } from "../store";
import type { Section, Watchlist } from "../wire";
import { WatchlistPanel } from "./WatchlistPanel";
import {
  addWatchlistSection,
  deleteWatchlistSection,
  findExistingInstrumentSection,
  formatDeleteWatchlistConfirm,
  hasNamedSections,
  moveInstrumentByDrop,
  nextSectionId,
  nextWatchlistSort,
  normalizeWatchlistSections,
  parseQuoteNumber,
  planAddToWatchlist,
  renameWatchlistSection,
  resolveDefaultAddSectionId,
  shouldShowEmptyWatchlist,
  sortSectionMembers,
  type QuoteLike,
} from "./watchlistHelpers";
import {
  addToWatchlist,
  consumePendingWatchlistSection,
  MAX_CHART_WATCHLIST_MEMBERS,
  notifyWatchlistFeedback,
  peekPendingWatchlistSection,
  quotesReconnectDelay,
  removeFromWatchlist,
  setPendingWatchlistSection,
  subscribeQuotesWithReconnect,
  subscribeWatchlistFeedback,
} from "./watchlists";
import { watchlistStyles } from "./watchlistStyles";

function makeInst(id: string, symbol: string, venueId = "US"): Instrument {
  return {
    identityVersion: venueId === "US" ? 2 : 1,
    instrumentId: id,
    venueId,
    symbol,
    displaySymbol: symbol,
    marketType: "spot",
    assetClass: venueId === "US" ? "equity" : "crypto",
    calendarId: venueId === "US" ? "XNYS" : "24_7",
    adjustmentEligible: venueId === "US",
    name: symbol,
  } as Instrument;
}

function makeSec(id: string, name: string, pairs: [string, string][]): Section {
  return {
    id,
    name,
    members: pairs.map(([iid, sym]) => ({ instrument: makeInst(iid, sym) })),
  };
}

function makeWatchlist(id: string, name: string, sections: Section[], revision = 1): Watchlist {
  return { id, name, revision, sections };
}

describe("Chart Watchlist section CRUD, visibility, and safe deletion", () => {
  it("shows empty state only when there are zero members and zero named sections", () => {
    expect(shouldShowEmptyWatchlist([])).toBe(true);
    expect(shouldShowEmptyWatchlist([makeSec("s1", "", [])])).toBe(true);
    expect(shouldShowEmptyWatchlist([makeSec("s1", "   ", [])])).toBe(true);
    expect(shouldShowEmptyWatchlist([makeSec("s1", "Semiconductors", [])])).toBe(false);
    expect(shouldShowEmptyWatchlist([makeSec("s1", "", []), makeSec("s2", "Crypto", [])])).toBe(false);
    expect(shouldShowEmptyWatchlist([makeSec("s1", "", [["i1", "AAPL"]])]) ).toBe(false);
    expect(hasNamedSections([makeSec("s1", "  ", [])])).toBe(false);
    expect(hasNamedSections([makeSec("s1", "Tech", [])])).toBe(true);
  });

  it("adds sections cleanly, reuses single empty unnamed placeholder, and rejects case-insensitive duplicates", () => {
    expect(nextSectionId([{ id: "s1" }, { id: "s3" }])).toBe("s2");

    // Reuses single empty unnamed placeholder so no ghost empty unnamed section remains
    const fromFresh = addWatchlistSection([makeSec("s1", "", [])], "  Semiconductors  ");
    expect(fromFresh.ok).toBe(true);
    if (fromFresh.ok) {
      expect(fromFresh.createdId).toBe("s1");
      expect(fromFresh.sections.map(s => [s.id, s.name])).toEqual([["s1", "Semiconductors"]]);
    }

    // Preserves non-empty unnamed section and appends s2
    const withMembers = addWatchlistSection([makeSec("s1", "", [["i1", "AAPL"]])], "Crypto");
    expect(withMembers.ok).toBe(true);
    if (withMembers.ok) {
      expect(withMembers.createdId).toBe("s2");
      expect(withMembers.sections.map(s => [s.id, s.name, s.members.length])).toEqual([
        ["s1", "", 1],
        ["s2", "Crypto", 0],
      ]);
    }

    expect(addWatchlistSection([makeSec("s1", "Tech", [])], "   ")).toEqual({ ok: false, reason: "empty" });
    expect(addWatchlistSection([makeSec("s1", "Tech", [])], "TECH")).toEqual({ ok: false, reason: "duplicate" });
  });

  it("renames sections with validation while preserving members", () => {
    const base = [makeSec("s1", "Crypto", [["i1", "BTC"]]), makeSec("s2", "Stocks", [["i2", "AAPL"]])];

    const renamed = renameWatchlistSection(base, "s2", "  US Tech ");
    expect(renamed.ok).toBe(true);
    if (renamed.ok) {
      expect(renamed.changed).toBe(true);
      expect(renamed.sections.map(s => s.name)).toEqual(["Crypto", "US Tech"]);
      expect(renamed.sections[1].members.map(m => m.instrument.instrumentId)).toEqual(["i2"]);
    }

    const unchanged = renameWatchlistSection(base, "s1", "Crypto");
    expect(unchanged.ok).toBe(true);
    if (unchanged.ok) expect(unchanged.changed).toBe(false);

    expect(renameWatchlistSection(base, "s2", "crypto")).toEqual({ ok: false, reason: "duplicate" });
    expect(renameWatchlistSection(base, "s2", "   ")).toEqual({ ok: false, reason: "empty" });
    expect(renameWatchlistSection(base, "missing", "Other")).toEqual({ ok: false, reason: "not_found" });
  });

  it("deletes sections safely without ever dropping watchlist instruments", () => {
    // 1. Single named section -> clears name, keeps all symbols
    const single = deleteWatchlistSection([makeSec("s1", "Tech", [["i1", "AAPL"], ["i2", "NVDA"]])], "s1");
    expect(single.changed).toBe(true);
    expect(single.sections).toHaveLength(1);
    expect(single.sections[0].name).toBe("");
    expect(single.sections[0].members.map(m => m.instrument.instrumentId)).toEqual(["i1", "i2"]);

    // 2. Empty section in multi-section list -> removes section
    const empty = deleteWatchlistSection(
      [makeSec("s1", "Crypto", [["i1", "BTC"]]), makeSec("s2", "Empty", [])],
      "s2",
    );
    expect(empty.changed).toBe(true);
    expect(empty.sections.map(s => s.id)).toEqual(["s1"]);

    // 3. Non-empty non-first section -> merges members onto previous section tail
    const merged = deleteWatchlistSection(
      [
        makeSec("s1", "Crypto", [["i1", "BTC"]]),
        makeSec("s2", "Stocks", [["i2", "AAPL"], ["i3", "MSFT"]]),
        makeSec("s3", "FX", [["i4", "EURUSD"]]),
      ],
      "s2",
    );
    expect(merged.changed).toBe(true);
    expect(merged.sections.map(s => [s.id, s.name, s.members.map(m => m.instrument.instrumentId)])).toEqual([
      ["s1", "Crypto", ["i1", "i2", "i3"]],
      ["s3", "FX", ["i4"]],
    ]);

    // 4. Non-empty first section -> clears name so symbols stay ungrouped at top
    const first = deleteWatchlistSection(
      [makeSec("s1", "Crypto", [["i1", "BTC"]]), makeSec("s2", "Stocks", [["i2", "AAPL"]])],
      "s1",
    );
    expect(first.changed).toBe(true);
    expect(first.sections.map(s => [s.id, s.name, s.members.map(m => m.instrument.instrumentId)])).toEqual([
      ["s1", "", ["i1"]],
      ["s2", "Stocks", ["i2"]],
    ]);
  });
});

describe("Chart Watchlist targeted section add, duplicate notice, 200-symbol cap, and pending context", () => {
  afterEach(() => {
    consumePendingWatchlistSection();
    store.setState({ watchlists: {} });
  });

  it("stages, peeks, and consumes pending target section isolated per panel and watchlist", () => {
    setPendingWatchlistSection("panel-a", "wl-1", "s2");
    setPendingWatchlistSection("panel-b", "wl-1", "s1");
    expect(peekPendingWatchlistSection("panel-a", "wl-1")).toBe("s2");
    expect(peekPendingWatchlistSection("panel-b", "wl-1")).toBe("s1");
    expect(peekPendingWatchlistSection("panel-a", "wl-other")).toBeNull();
    expect(consumePendingWatchlistSection("panel-a", "wl-other")).toBeNull();
    expect(consumePendingWatchlistSection("panel-b", "wl-1")).toBe("s1");
    expect(peekPendingWatchlistSection("panel-b", "wl-1")).toBeNull();
    // Consuming panel-b leaves panel-a completely untouched.
    expect(peekPendingWatchlistSection("panel-a", "wl-1")).toBe("s2");
    expect(consumePendingWatchlistSection("panel-a", "wl-1")).toBe("s2");
    expect(peekPendingWatchlistSection("panel-a", "wl-1")).toBeNull();
  });

  it("prunes empty unnamed leading sections alongside named sections and skips them in resolveDefaultAddSectionId", async () => {
    const withGhost = [
      makeSec("s1", "", []),
      makeSec("s2", "Tech", [["i2", "AAPL"]]),
    ];
    expect(resolveDefaultAddSectionId(withGhost, null)).toBe("s2");
    expect(normalizeWatchlistSections(withGhost).map(s => s.id)).toEqual(["s2"]);
    // Single empty unnamed section is preserved.
    expect(normalizeWatchlistSections([makeSec("s1", "", [])]).map(s => s.id)).toEqual(["s1"]);

    // Dragging the last symbol out of unnamed s1 into named s2 prunes s1 automatically.
    const dragged = moveInstrumentByDrop(
      [makeSec("s1", "", [["i1", "BTC"]]), makeSec("s2", "Tech", [["i2", "AAPL"]])],
      { sourceInstrumentId: "i1", targetSectionId: "s2", targetInstrumentId: null, placement: "into" },
    );
    expect(dragged.changed).toBe(true);
    expect(dragged.sections.map(s => [s.id, s.members.map(m => m.instrument.instrumentId)])).toEqual([
      ["s2", ["i2", "i1"]],
    ]);

    // Removing the last symbol out of unnamed s1 via removeFromWatchlist also prunes s1 automatically.
    const call = vi.fn(async () => ({}));
    const ctx = { actions: { call } } as unknown as ModuleContext;
    store.setState({
      watchlists: {
        "wl-prune": makeWatchlist("wl-prune", "Main", [
          makeSec("s1", "", [["i1", "BTC"]]),
          makeSec("s2", "Tech", [["i2", "AAPL"]]),
        ], 5),
      },
    });
    await removeFromWatchlist(ctx, "wl-prune", "i1");
    const payload = call.mock.calls[0][1] as { operation: { revision: number; sections: { id: string }[] } };
    expect(payload.operation.revision).toBe(5);
    expect(payload.operation.sections.map(s => s.id)).toEqual(["s2"]);
  });

  it("resolves default add section from picked/active symbol and plans targeted add with duplicate & cap checks", () => {
    const sections = [
      makeSec("s1", "Crypto", [["i1", "BTC"]]),
      makeSec("s2", "Stocks", [["i2", "AAPL"]]),
    ];
    expect(resolveDefaultAddSectionId(sections, "i2")).toBe("s2");
    expect(resolveDefaultAddSectionId(sections, "missing")).toBe("s1");
    expect(resolveDefaultAddSectionId(sections, null)).toBe("s1");
    expect(findExistingInstrumentSection(sections, "i2")?.id).toBe("s2");

    const addPlan = planAddToWatchlist({ sections }, makeInst("i3", "NVDA"), "s2", 200);
    expect(addPlan.status).toBe("add");
    if (addPlan.status === "add") {
      expect(addPlan.sectionId).toBe("s2");
      expect(addPlan.sections[1].members.map(m => m.instrument.instrumentId)).toEqual(["i2", "i3"]);
    }

    const dupNamed = planAddToWatchlist({ sections }, makeInst("i1", "BTC"), "s2", 200);
    expect(dupNamed.status).toBe("duplicate");
    if (dupNamed.status === "duplicate") {
      expect(dupNamed.existingSection.id).toBe("s1");
      expect(dupNamed.message).toBe("BTC is already in Crypto");
    }

    const dupUnnamed = planAddToWatchlist(
      { sections: [makeSec("s1", "", [["i1", "BTC"]])] },
      makeInst("i1", "BTC"),
      "s1",
      200,
    );
    expect(dupUnnamed.status).toBe("duplicate");
    if (dupUnnamed.status === "duplicate") {
      expect(dupUnnamed.message).toBe("BTC is already in this watchlist");
    }
  });

  it("addToWatchlist targets sectionId, surfaces duplicates, and blocks exceeding 200 symbols before writing", async () => {
    const call = vi.fn(async () => ({}));
    const ctx = { actions: { call } } as unknown as ModuleContext;

    const wl = makeWatchlist("wl-1", "Main", [
      makeSec("s1", "Crypto", [["i1", "BTC"]]),
      makeSec("s2", "Stocks", [["i2", "AAPL"]]),
    ], 4);
    store.setState({ watchlists: { "wl-1": wl } });

    // Targeted add into s2
    const added = await addToWatchlist(ctx, "wl-1", makeInst("i3", "NVDA"), "s2");
    expect(added).toEqual({ status: "added", sectionId: "s2", sectionName: "Stocks" });
    expect(call).toHaveBeenCalledTimes(1);
    const payload = call.mock.calls[0][1] as { operation: { sections: { id: string; members: { instrument: Instrument }[] }[] } };
    expect(payload.operation.sections[1].members.map(m => m.instrument.instrumentId)).toEqual(["i2", "i3"]);

    // Duplicate add does NOT call write_watchlist and returns clear feedback
    call.mockClear();
    const dup = await addToWatchlist(ctx, "wl-1", makeInst("i1", "BTC"), "s2");
    expect(dup).toEqual({
      status: "duplicate",
      existingSectionId: "s1",
      existingSectionName: "Crypto",
      message: "BTC is already in Crypto",
    });
    expect(call).not.toHaveBeenCalled();

    // 199 -> 200 is allowed
    const pairs199: [string, string][] = Array.from({ length: MAX_CHART_WATCHLIST_MEMBERS - 1 }, (_, idx) => [`id-${idx}`, `SYM${idx}`]);
    store.setState({ watchlists: { "wl-cap": makeWatchlist("wl-cap", "Big", [makeSec("s1", "All", pairs199)], 2) } });
    const atLimit = await addToWatchlist(ctx, "wl-cap", makeInst("id-199", "SYM199"), "s1");
    expect(atLimit.status).toBe("added");
    expect(call).toHaveBeenCalledTimes(1);

    // 200 -> 201 is blocked before writing so the watchlist never silently disappears from Chart
    call.mockClear();
    const pairs200: [string, string][] = Array.from({ length: MAX_CHART_WATCHLIST_MEMBERS }, (_, idx) => [`id-${idx}`, `SYM${idx}`]);
    store.setState({ watchlists: { "wl-cap": makeWatchlist("wl-cap", "Big", [makeSec("s1", "All", pairs200)], 3) } });
    const overLimit = await addToWatchlist(ctx, "wl-cap", makeInst("id-200", "SYM200"), "s1");
    expect(overLimit).toEqual({
      status: "limit_reached",
      limit: MAX_CHART_WATCHLIST_MEMBERS,
      message: "Chart watchlist shows up to 200 symbols; manage larger lists in Market.",
    });
    expect(call).not.toHaveBeenCalled();
  });

  it("delivers feedback notifications to subscribed listeners and cleans up on unsubscribe", () => {
    const seen: string[] = [];
    const stop = subscribeWatchlistFeedback(fb => { if (fb.message) seen.push(`${fb.watchlistId}:${fb.message}`); });
    notifyWatchlistFeedback({ watchlistId: "wl-1", message: "AAPL is already in Tech" });
    stop();
    notifyWatchlistFeedback({ watchlistId: "wl-1", message: "ignored" });
    expect(seen).toEqual(["wl-1:AAPL is already in Tech"]);
  });
});

describe("Chart Watchlist column sorting and drag-and-drop", () => {
  it("cycles sort states: Symbol asc -> desc -> custom; numeric columns desc -> asc -> custom", () => {
    expect(nextWatchlistSort(null, "symbol")).toEqual({ key: "symbol", dir: 1 });
    expect(nextWatchlistSort({ key: "symbol", dir: 1 }, "symbol")).toEqual({ key: "symbol", dir: -1 });
    expect(nextWatchlistSort({ key: "symbol", dir: -1 }, "symbol")).toBeNull();

    expect(nextWatchlistSort(null, "changePercent")).toEqual({ key: "changePercent", dir: -1 });
    expect(nextWatchlistSort({ key: "changePercent", dir: -1 }, "changePercent")).toEqual({ key: "changePercent", dir: 1 });
    expect(nextWatchlistSort({ key: "changePercent", dir: 1 }, "changePercent")).toBeNull();

    // Switching columns starts fresh at that column's initial direction
    expect(nextWatchlistSort({ key: "last", dir: 1 }, "symbol")).toEqual({ key: "symbol", dir: 1 });
    expect(nextWatchlistSort({ key: "symbol", dir: 1 }, "change")).toEqual({ key: "change", dir: -1 });
  });

  it("sorts Symbol, Last, Chg, and Chg% independently inside each section with missing values always last", () => {
    expect(parseQuoteNumber(" 12.5 ")).toBe(12.5);
    expect(parseQuoteNumber("")).toBeNull();
    expect(parseQuoteNumber("NaN")).toBeNull();
    expect(parseQuoteNumber(undefined)).toBeNull();

    const members = [
      { instrument: makeInst("i1", "NVDA") },
      { instrument: makeInst("i2", "AAPL") },
      { instrument: makeInst("i3", "MSFT") },
      { instrument: makeInst("i4", "TSLA") },
    ];
    const quotes: Record<string, QuoteLike> = {
      i1: { quote: { last: "140.5", change: "-3.2", changePercent: "-2.23" } },
      i2: { quote: { last: "225.0", change: "4.5", changePercent: "2.04" } },
      i3: { quote: { price: "415.0", change: "0", changePercent: "0.00" } },
      // i4 intentionally missing quote
    };

    // Custom order preserved when sort is null
    expect(sortSectionMembers(members, quotes, null).map(m => m.instrument.displaySymbol)).toEqual(["NVDA", "AAPL", "MSFT", "TSLA"]);

    // Symbol ascending & descending
    expect(sortSectionMembers(members, quotes, { key: "symbol", dir: 1 }).map(m => m.instrument.displaySymbol)).toEqual(["AAPL", "MSFT", "NVDA", "TSLA"]);
    expect(sortSectionMembers(members, quotes, { key: "symbol", dir: -1 }).map(m => m.instrument.displaySymbol)).toEqual(["TSLA", "NVDA", "MSFT", "AAPL"]);

    // Last descending & ascending (missing TSLA always at bottom)
    expect(sortSectionMembers(members, quotes, { key: "last", dir: -1 }).map(m => m.instrument.displaySymbol)).toEqual(["MSFT", "AAPL", "NVDA", "TSLA"]);
    expect(sortSectionMembers(members, quotes, { key: "last", dir: 1 }).map(m => m.instrument.displaySymbol)).toEqual(["NVDA", "AAPL", "MSFT", "TSLA"]);

    // Chg descending & ascending (missing TSLA always at bottom)
    expect(sortSectionMembers(members, quotes, { key: "change", dir: -1 }).map(m => m.instrument.displaySymbol)).toEqual(["AAPL", "MSFT", "NVDA", "TSLA"]);
    expect(sortSectionMembers(members, quotes, { key: "change", dir: 1 }).map(m => m.instrument.displaySymbol)).toEqual(["NVDA", "MSFT", "AAPL", "TSLA"]);

    // Chg% descending & ascending (missing TSLA always at bottom)
    expect(sortSectionMembers(members, quotes, { key: "changePercent", dir: -1 }).map(m => m.instrument.displaySymbol)).toEqual(["AAPL", "MSFT", "NVDA", "TSLA"]);
    expect(sortSectionMembers(members, quotes, { key: "changePercent", dir: 1 }).map(m => m.instrument.displaySymbol)).toEqual(["NVDA", "MSFT", "AAPL", "TSLA"]);
  });

  it("handles same-section drag, cross-section drag, empty-section drop, and drag from active column sort", () => {
    const sections = [
      makeSec("s1", "Crypto", [["i1", "BTC"], ["i2", "ETH"], ["i3", "SOL"]]),
      makeSec("s2", "Stocks", [["i4", "AAPL"], ["i5", "NVDA"]]),
      makeSec("s3", "Empty", []),
    ];

    // Same-section downward: BTC after ETH -> [ETH, BTC, SOL]
    const down = moveInstrumentByDrop(sections, {
      sourceInstrumentId: "i1",
      targetSectionId: "s1",
      targetInstrumentId: "i2",
      placement: "after",
    });
    expect(down.changed).toBe(true);
    expect(down.sections[0].members.map(m => m.instrument.instrumentId)).toEqual(["i2", "i1", "i3"]);

    // Same-section upward: SOL before ETH -> [BTC, SOL, ETH]
    const up = moveInstrumentByDrop(sections, {
      sourceInstrumentId: "i3",
      targetSectionId: "s1",
      targetInstrumentId: "i2",
      placement: "before",
    });
    expect(up.changed).toBe(true);
    expect(up.sections[0].members.map(m => m.instrument.instrumentId)).toEqual(["i1", "i3", "i2"]);

    // Same-section no-op
    const noop = moveInstrumentByDrop(sections, {
      sourceInstrumentId: "i1",
      targetSectionId: "s1",
      targetInstrumentId: "i2",
      placement: "before",
    });
    expect(noop.changed).toBe(false);

    // Cross-section before target row: SOL before NVDA in Stocks
    const crossRow = moveInstrumentByDrop(sections, {
      sourceInstrumentId: "i3",
      targetSectionId: "s2",
      targetInstrumentId: "i5",
      placement: "before",
    });
    expect(crossRow.changed).toBe(true);
    expect(crossRow.sections[0].members.map(m => m.instrument.instrumentId)).toEqual(["i1", "i2"]);
    expect(crossRow.sections[1].members.map(m => m.instrument.instrumentId)).toEqual(["i4", "i3", "i5"]);

    // Cross-section into empty section
    const intoEmpty = moveInstrumentByDrop(sections, {
      sourceInstrumentId: "i4",
      targetSectionId: "s3",
      targetInstrumentId: null,
      placement: "into",
    });
    expect(intoEmpty.changed).toBe(true);
    expect(intoEmpty.sections[1].members.map(m => m.instrument.instrumentId)).toEqual(["i5"]);
    expect(intoEmpty.sections[2].members.map(m => m.instrument.instrumentId)).toEqual(["i4"]);

    // Drag while column-sorted: stored [BTC, ETH, SOL], visible sorted [SOL, ETH, BTC];
    // dragging BTC before SOL freezes visible order and yields [BTC, SOL, ETH]
    const fromSorted = moveInstrumentByDrop(
      sections,
      { sourceInstrumentId: "i1", targetSectionId: "s1", targetInstrumentId: "i3", placement: "before" },
      { s1: ["i3", "i2", "i1"], s2: ["i5", "i4"], s3: [] },
    );
    expect(fromSorted.changed).toBe(true);
    expect(fromSorted.sections[0].members.map(m => m.instrument.instrumentId)).toEqual(["i1", "i3", "i2"]);
  });

  it("formats delete-watchlist confirmation with list name and singular/plural instrument count", () => {
    expect(formatDeleteWatchlistConfirm("Core Tech", 1)).toBe(
      "Delete \"Core Tech\" (1 instrument)? This removes the watchlist and cannot be undone.",
    );
    expect(formatDeleteWatchlistConfirm("Crypto", 0)).toBe(
      "Delete \"Crypto\" (0 instruments)? This removes the watchlist and cannot be undone.",
    );
    expect(formatDeleteWatchlistConfirm("Crypto", 12)).toBe(
      "Delete \"Crypto\" (12 instruments)? This removes the watchlist and cannot be undone.",
    );
  });
});

describe("useQuotes / subscribeQuotesWithReconnect exponential backoff & visibility recovery", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("computes exponential backoff 1s -> 2s -> 4s -> 8s -> 10s cap", () => {
    expect(quotesReconnectDelay(0)).toBe(1000);
    expect(quotesReconnectDelay(1)).toBe(2000);
    expect(quotesReconnectDelay(2)).toBe(4000);
    expect(quotesReconnectDelay(3)).toBe(8000);
    expect(quotesReconnectDelay(4)).toBe(10000);
    expect(quotesReconnectDelay(9)).toBe(10000);
  });

  it("reconnects on subscribe failure with exponential backoff and resets attempt once quotes arrive", async () => {
    const closeFns: ReturnType<typeof vi.fn>[] = [];
    const onItemCbs: ((val: unknown) => void)[] = [];
    const onEndCbs: ((err?: ErrorValue) => void)[] = [];
    let attemptNum = 0;

    const subscribe = vi.fn((_name: string, _params: unknown, onItem: (val: unknown) => void, opts?: { onEnd?: (err?: ErrorValue) => void }) => {
      attemptNum += 1;
      onItemCbs.push(onItem);
      onEndCbs.push(opts?.onEnd ?? (() => {}));
      if (attemptNum <= 3) {
        return Promise.reject(new Error(`down-${attemptNum}`));
      }
      const close = vi.fn(async () => {});
      closeFns.push(close);
      return Promise.resolve({ id: `sub-${attemptNum}`, close } as Subscription);
    });

    const ctx = { streams: { subscribe } } as unknown as ModuleContext;
    const errors: (string | null)[] = [];
    const received: unknown[][] = [];

    const stop = subscribeQuotesWithReconnect(ctx, [makeInst("i1", "AAPL")], {
      onItems: items => received.push(items),
      onError: err => errors.push(err),
    });

    // Attempt 1 fails -> schedules 1s retry
    await vi.advanceTimersByTimeAsync(0);
    expect(subscribe).toHaveBeenCalledTimes(1);
    expect(errors).toEqual(["down-1"]);

    await vi.advanceTimersByTimeAsync(999);
    expect(subscribe).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(subscribe).toHaveBeenCalledTimes(2);
    expect(errors.at(-1)).toBe("down-2");

    // Attempt 2 fails -> schedules 2s retry
    await vi.advanceTimersByTimeAsync(1999);
    expect(subscribe).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(1);
    expect(subscribe).toHaveBeenCalledTimes(3);
    expect(errors.at(-1)).toBe("down-3");

    // Attempt 3 fails -> schedules 4s retry
    await vi.advanceTimersByTimeAsync(3999);
    expect(subscribe).toHaveBeenCalledTimes(3);
    await vi.advanceTimersByTimeAsync(1);
    expect(subscribe).toHaveBeenCalledTimes(4);
    expect(errors.at(-1)).toBeNull();

    // Stream open resets attempt=0 even BEFORE any quote item arrives (e.g. quiet market).
    onEndCbs[3]({ code: "connection_lost", message: "quiet drop", execution: "unknown", effects: "none" } as ErrorValue);
    expect(errors.at(-1)).toBe("quiet drop");
    await vi.advanceTimersByTimeAsync(999);
    expect(subscribe).toHaveBeenCalledTimes(4);
    await vi.advanceTimersByTimeAsync(1);
    expect(subscribe).toHaveBeenCalledTimes(5);

    // Deliver quote item -> keeps backoff reset
    onItemCbs[4]({ type: "quotes", items: [{ instrumentId: "i1", quote: { last: "210" } }] });
    expect(received).toHaveLength(1);

    // Unexpected onEnd -> retries at 1s (backoff reset)
    onEndCbs[4]({ code: "connection_lost", message: "stream dropped", execution: "unknown", effects: "none" } as ErrorValue);
    expect(errors.at(-1)).toBe("stream dropped");
    await vi.advanceTimersByTimeAsync(1000);
    expect(subscribe).toHaveBeenCalledTimes(6);

    // Cleanup closes active sub and cancels any future retries
    stop();
    expect(closeFns.at(-1)).toHaveBeenCalledTimes(1);
    onEndCbs[5]({ code: "connection_lost", message: "late drop", execution: "unknown", effects: "none" } as ErrorValue);
    await vi.advanceTimersByTimeAsync(30_000);
    expect(subscribe).toHaveBeenCalledTimes(6);
  });

  it("reconnects immediately on visibilitychange while waiting for backoff and closes late promises on dispose", async () => {
    const listeners = new Map<string, Set<() => void>>();
    const fakeDoc = {
      visibilityState: "hidden",
      addEventListener: (type: string, fn: () => void) => {
        if (!listeners.has(type)) listeners.set(type, new Set());
        listeners.get(type)!.add(fn);
      },
      removeEventListener: (type: string, fn: () => void) => {
        listeners.get(type)?.delete(fn);
      },
    };
    vi.stubGlobal("document", fakeDoc);

    let resolveLate!: (sub: Subscription) => void;
    const lateClose = vi.fn(async () => {});
    const onEnds: ((err?: ErrorValue) => void)[] = [];
    let count = 0;

    const subscribe = vi.fn((_name: string, _params: unknown, _onItem: (val: unknown) => void, opts?: { onEnd?: (err?: ErrorValue) => void }) => {
      count += 1;
      onEnds.push(opts?.onEnd ?? (() => {}));
      if (count === 1) {
        return Promise.resolve({ id: "sub-1", close: vi.fn(async () => {}) } as Subscription);
      }
      return new Promise<Subscription>(resolve => { resolveLate = resolve; });
    });

    const ctx = { streams: { subscribe } } as unknown as ModuleContext;
    const stop = subscribeQuotesWithReconnect(ctx, [makeInst("i1", "AAPL")], {
      onItems: () => {},
      onError: () => {},
    });
    await Promise.resolve();
    expect(subscribe).toHaveBeenCalledTimes(1);

    // Unexpected clean close (no error) schedules 1s backoff timer
    onEnds[0](undefined);
    expect(subscribe).toHaveBeenCalledTimes(1);

    // Page wakes to visible before timer fires -> reconnects immediately
    fakeDoc.visibilityState = "visible";
    for (const fn of listeners.get("visibilitychange") ?? []) fn();
    expect(subscribe).toHaveBeenCalledTimes(2);

    // Dispose while second subscribe promise is still pending -> late resolution must close immediately
    stop();
    expect(listeners.get("visibilitychange")?.size ?? 0).toBe(0);
    resolveLate({ id: "sub-2", close: lateClose } as Subscription);
    await vi.advanceTimersByTimeAsync(0);
    expect(lateClose).toHaveBeenCalledTimes(1);
  });
});

describe("WatchlistPanel SSR & watchlistStyles design rules", () => {
  const origInitialState = store.getInitialState;
  beforeEach(() => {
    store.getInitialState = () => store.getState();
  });
  afterEach(() => {
    store.getInitialState = origInitialState;
    store.setState({ watchlists: {}, charts: {}, layouts: {} });
  });

  it("renders named empty sections instead of Empty list and exposes sortable column buttons", () => {
    store.setState({
      watchlists: {
        "wl-1": makeWatchlist("wl-1", "Watchlist", [
          makeSec("s1", "Semiconductors", []),
          makeSec("s2", "Crypto", [["i1", "BTCUSDT"]]),
        ]),
      },
    });
    const fakeCtx = {
      initialState: null,
      actions: { call: vi.fn(async () => ({})) },
      streams: { subscribe: vi.fn(async () => ({ id: "q", close: vi.fn(async () => {}) })) },
    } as unknown as ModuleContext;

    const html = renderToStaticMarkup(createElement(
      TxRoot,
      null,
      createElement(TxToastProvider, null, createElement(WatchlistPanel, { ctx: fakeCtx, panelId: "p1" })),
    ));
    expect(html).not.toContain("Empty list");
    expect(html).toContain("Semiconductors");
    expect(html).toContain("Nothing here");
    expect(html).toContain("chart-watch-col-btn");
    expect(html).toContain("Add section");
    expect(html).toContain("Add to section");
    expect(html).toContain("Rename section");
    expect(html).toContain("Delete section");
    expect(html).toContain("data-draggable");
  });

  it("keeps watchlistStyles free of literal colours and scrollbar rules", () => {
    expect(watchlistStyles).not.toMatch(/#[0-9a-fA-F]{3,8}\b/);
    expect(watchlistStyles).not.toMatch(/\b(?:rgba?|hsla?)\(\s*[\d.]/i);
    expect(watchlistStyles).not.toMatch(/scrollbar/i);
  });
});
