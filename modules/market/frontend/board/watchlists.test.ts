import { describe, expect, it } from "vitest";
import type { Instrument, WatchlistSection } from "../../public/ts/types";
import { ordered, type Column } from "./QuoteTable";
import {
  addWatchlistSection,
  buildAddWatchlistItemOp,
  buildRemoveWatchlistItemOp,
  buildRenameWatchlistOp,
  buildUpdateSectionsOp,
  deleteWatchlistSection,
  findExistingInstrumentSection,
  formatDeleteWatchlistConfirm,
  hasNamedSections,
  moveInstrumentByDrop,
  nextSectionId,
  renameWatchlistSection,
  resolveDefaultAddSectionId,
  resolveWatchlistCurrency,
  resolveWatchlistRowLabels,
  shouldApplyPerfFillResponse,
  shouldShowEmptyWatchlist,
  watchlistColumnWidths,
} from "./watchlistHelpers";

function fakeInst(id: string, symbol: string, venueId = "US"): Instrument {
  return {
    instrumentId: id,
    identityVersion: venueId === "US" ? 2 : 1,
    venueId,
    symbol,
    displaySymbol: symbol,
    marketType: "spot",
    assetClass: venueId === "US" ? "equity" : "crypto",
    contractOrientation: "none",
    calendarId: venueId === "US" ? "XNYS" : "24_7",
    adjustmentEligible: venueId === "US",
    name: symbol,
  };
}

function makeSec(id: string, name: string, ids: [string, string][]): WatchlistSection {
  return {
    id,
    name,
    members: ids.map(([iid, sym]) => ({ instrument: fakeInst(iid, sym) })),
  };
}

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

  it("propagates instrument currency for foreign-currency Taiwan ETFs instead of hardcoding TWD", () => {
    expect(resolveWatchlistCurrency({ quote: null, currency: "USD" }, "TW")).toBe("USD");
    expect(resolveWatchlistCurrency({ quote: null, currency: "CNY" }, "TW")).toBe("CNY");
    expect(resolveWatchlistCurrency({ quote: null, currency: null }, "TW")).toBe("TWD");
    expect(resolveWatchlistCurrency({ quote: "USDT", currency: null }, "CR")).toBe("USDT");
    expect(resolveWatchlistCurrency({ quote: null, currency: null }, "TW", "USD")).toBe("USD");
  });
});

describe("Watchlists v0.3.2 section management, targeted add, and drag-and-drop", () => {
  it("keeps empty named sections visible while showing empty state for unsectioned empty lists", () => {
    expect(shouldShowEmptyWatchlist([])).toBe(true);
    expect(shouldShowEmptyWatchlist([makeSec("s1", "", [])])).toBe(true);
    expect(shouldShowEmptyWatchlist([makeSec("s1", "Semiconductors", [])])).toBe(false);
    expect(shouldShowEmptyWatchlist([makeSec("s1", "", []), makeSec("s2", "Crypto", [])])).toBe(false);
    expect(shouldShowEmptyWatchlist([makeSec("s1", "", [["i1", "AAPL"]])]) ).toBe(false);
    expect(hasNamedSections([makeSec("s1", "  ", [])])).toBe(false);
    expect(hasNamedSections([makeSec("s1", "Tech", [])])).toBe(true);
  });

  it("allocates collision-free section ids and adds sections cleanly", () => {
    expect(nextSectionId([{ id: "s1" }, { id: "s3" }])).toBe("s2");

    // Naming a fresh single empty unnamed placeholder reuses s1 instead of creating a ghost section
    const fromFresh = addWatchlistSection([makeSec("s1", "", [])], "  Semiconductors ");
    expect(fromFresh.ok).toBe(true);
    if (fromFresh.ok) {
      expect(fromFresh.createdId).toBe("s1");
      expect(fromFresh.sections.map(s => [s.id, s.name])).toEqual([["s1", "Semiconductors"]]);
    }

    // Adding a section when an unnamed section already has members preserves it and appends s2
    const withMembers = addWatchlistSection([makeSec("s1", "", [["i1", "AAPL"]])], "Crypto");
    expect(withMembers.ok).toBe(true);
    if (withMembers.ok) {
      expect(withMembers.createdId).toBe("s2");
      expect(withMembers.sections.map(s => [s.id, s.name, s.members.length])).toEqual([
        ["s1", "", 1],
        ["s2", "Crypto", 0],
      ]);
    }

    // Rejects empty and case-insensitive duplicate names
    expect(addWatchlistSection([makeSec("s1", "Tech", [])], "   ")).toEqual({ ok: false, reason: "empty" });
    expect(addWatchlistSection([makeSec("s1", "Tech", [])], "tech")).toEqual({ ok: false, reason: "duplicate" });
  });

  it("renames watchlists and sections with validation", () => {
    expect(buildRenameWatchlistOp("wl-9", 3, "  Core Holdings  ")).toEqual({
      op: "update",
      watchlistId: "wl-9",
      revision: 3,
      name: "Core Holdings",
    });

    const base = [makeSec("s1", "Crypto", [["i1", "BTC"]]), makeSec("s2", "Stocks", [["i2", "AAPL"]])];
    const ok = renameWatchlistSection(base, "s2", "US Tech");
    expect(ok.ok).toBe(true);
    if (ok.ok) {
      expect(ok.changed).toBe(true);
      expect(ok.sections.map(s => s.name)).toEqual(["Crypto", "US Tech"]);
      expect(ok.sections[1].members.map(m => m.instrument.instrumentId)).toEqual(["i2"]);
    }

    const same = renameWatchlistSection(base, "s1", "Crypto");
    expect(same.ok).toBe(true);
    if (same.ok) expect(same.changed).toBe(false);

    expect(renameWatchlistSection(base, "s2", "crypto")).toEqual({ ok: false, reason: "duplicate" });
    expect(renameWatchlistSection(base, "s2", "  ")).toEqual({ ok: false, reason: "empty" });
    expect(renameWatchlistSection(base, "missing", "Other")).toEqual({ ok: false, reason: "not_found" });
  });

  it("deletes sections safely without ever dropping instruments", () => {
    // 1. Single named section -> clears section name, keeps all symbols
    const single = deleteWatchlistSection([makeSec("s1", "Tech", [["i1", "AAPL"], ["i2", "NVDA"]])], "s1");
    expect(single.changed).toBe(true);
    expect(single.sections).toHaveLength(1);
    expect(single.sections[0].name).toBe("");
    expect(single.sections[0].members.map(m => m.instrument.instrumentId)).toEqual(["i1", "i2"]);

    // 2. Empty section in multi-section list -> removes section completely
    const dropEmpty = deleteWatchlistSection(
      [makeSec("s1", "Crypto", [["i1", "BTC"]]), makeSec("s2", "Empty", [])],
      "s2",
    );
    expect(dropEmpty.changed).toBe(true);
    expect(dropEmpty.sections.map(s => s.id)).toEqual(["s1"]);

    // 3. Non-empty section at idx > 0 -> merges members onto the end of previous section
    const mergePrev = deleteWatchlistSection(
      [
        makeSec("s1", "Crypto", [["i1", "BTC"]]),
        makeSec("s2", "Stocks", [["i2", "AAPL"], ["i3", "MSFT"]]),
        makeSec("s3", "FX", [["i4", "EURUSD"]]),
      ],
      "s2",
    );
    expect(mergePrev.changed).toBe(true);
    expect(mergePrev.sections.map(s => [s.id, s.name, s.members.map(m => m.instrument.instrumentId)])).toEqual([
      ["s1", "Crypto", ["i1", "i2", "i3"]],
      ["s3", "FX", ["i4"]],
    ]);

    // 4. Non-empty first section (idx === 0) -> clears its name so symbols stay ungrouped at top
    const unnameFirst = deleteWatchlistSection(
      [makeSec("s1", "Crypto", [["i1", "BTC"]]), makeSec("s2", "Stocks", [["i2", "AAPL"]])],
      "s1",
    );
    expect(unnameFirst.changed).toBe(true);
    expect(unnameFirst.sections.map(s => [s.id, s.name, s.members.map(m => m.instrument.instrumentId)])).toEqual([
      ["s1", "", ["i1"]],
      ["s2", "Stocks", ["i2"]],
    ]);
  });

  it("resolves default target section and builds targeted add operations with duplicate checks", () => {
    const sections = [
      makeSec("s1", "Crypto", [["i1", "BTC"]]),
      makeSec("s2", "Stocks", [["i2", "AAPL"]]),
    ];
    expect(resolveDefaultAddSectionId(sections, "i2")).toBe("s2");
    expect(resolveDefaultAddSectionId(sections, "missing")).toBe("s1");
    expect(resolveDefaultAddSectionId(sections, null)).toBe("s1");
    expect(findExistingInstrumentSection(sections, "i2")?.id).toBe("s2");

    const list = { id: "wl-1", revision: 4, sections };
    const nvda = fakeInst("i3", "NVDA");
    const added = buildAddWatchlistItemOp(list, { instrument: nvda }, "s2");
    expect(added).toEqual({
      ok: true,
      operation: {
        op: "update",
        watchlistId: "wl-1",
        revision: 4,
        add: [{ instrument: nvda, section: "Stocks" }],
      },
    });

    const dup = buildAddWatchlistItemOp(list, { instrument: fakeInst("i1", "BTC") }, "s2");
    expect(dup.ok).toBe(false);
    if (!dup.ok) {
      expect(dup.reason).toBe("duplicate");
      expect(dup.existingSection.id).toBe("s1");
    }

    // Raw symbol fallback targets the selected section by name (including unnamed "")
    const rawOp = buildAddWatchlistItemOp(
      { id: "wl-2", revision: 2, sections: [makeSec("s1", "", []), makeSec("s2", "Tech", [])] },
      { symbol: "MSFT" },
      "s1",
    );
    expect(rawOp).toEqual({
      ok: true,
      operation: {
        op: "update",
        watchlistId: "wl-2",
        revision: 2,
        add: [{ symbol: "MSFT", section: "" }],
      },
    });
  });

  it("reorders rows within a section, across sections, into empty sections, and from active column sort", () => {
    const sections = [
      makeSec("s1", "Crypto", [["i1", "BTC"], ["i2", "ETH"], ["i3", "SOL"]]),
      makeSec("s2", "Stocks", [["i4", "AAPL"], ["i5", "NVDA"]]),
      makeSec("s3", "Empty", []),
    ];

    // Same-section downward move: BTC after ETH -> [ETH, BTC, SOL]
    const down = moveInstrumentByDrop(sections, {
      sourceKey: "i1",
      targetGroupId: "s1",
      targetRowKey: "i2",
      placement: "after",
    });
    expect(down.changed).toBe(true);
    expect(down.sections[0].members.map(m => m.instrument.instrumentId)).toEqual(["i2", "i1", "i3"]);

    // Same-section upward move: SOL before ETH -> [BTC, SOL, ETH]
    const up = moveInstrumentByDrop(sections, {
      sourceKey: "i3",
      targetGroupId: "s1",
      targetRowKey: "i2",
      placement: "before",
    });
    expect(up.changed).toBe(true);
    expect(up.sections[0].members.map(m => m.instrument.instrumentId)).toEqual(["i1", "i3", "i2"]);

    // Same-section no-op: BTC before ETH is already its position
    const noop = moveInstrumentByDrop(sections, {
      sourceKey: "i1",
      targetGroupId: "s1",
      targetRowKey: "i2",
      placement: "before",
    });
    expect(noop.changed).toBe(false);

    // Cross-section drop before a target row: SOL before NVDA in Stocks
    const crossRow = moveInstrumentByDrop(sections, {
      sourceKey: "i3",
      targetGroupId: "s2",
      targetRowKey: "i5",
      placement: "before",
    });
    expect(crossRow.changed).toBe(true);
    expect(crossRow.sections[0].members.map(m => m.instrument.instrumentId)).toEqual(["i1", "i2"]);
    expect(crossRow.sections[1].members.map(m => m.instrument.instrumentId)).toEqual(["i4", "i3", "i5"]);

    // Cross-section drop onto empty section header ("into")
    const intoEmpty = moveInstrumentByDrop(sections, {
      sourceKey: "i4",
      targetGroupId: "s3",
      targetRowKey: null,
      placement: "into",
    });
    expect(intoEmpty.changed).toBe(true);
    expect(intoEmpty.sections[1].members.map(m => m.instrument.instrumentId)).toEqual(["i5"]);
    expect(intoEmpty.sections[2].members.map(m => m.instrument.instrumentId)).toEqual(["i4"]);

    // Drag while column-sorted: stored order is [BTC, ETH, SOL], visible sorted order is [SOL, ETH, BTC].
    // Dragging BTC before SOL yields [BTC, SOL, ETH] (exact visual result after clearing sort).
    const fromSorted = moveInstrumentByDrop(
      sections,
      { sourceKey: "i1", targetGroupId: "s1", targetRowKey: "i3", placement: "before" },
      { s1: ["i3", "i2", "i1"], s2: ["i5", "i4"], s3: [] },
    );
    expect(fromSorted.changed).toBe(true);
    expect(fromSorted.sections[0].members.map(m => m.instrument.instrumentId)).toEqual(["i1", "i3", "i2"]);

    // Payload helper wraps updated sections cleanly for write_watchlist
    const op = buildUpdateSectionsOp("wl-1", 7, intoEmpty.sections);
    expect(op.op).toBe("update");
    if (op.op === "update") {
      expect(op.watchlistId).toBe("wl-1");
      expect(op.revision).toBe(7);
      expect(op.sections?.map(s => [s.id, s.name, s.members?.length])).toEqual([
        ["s1", "Crypto", 3],
        ["s2", "Stocks", 1],
        ["s3", "Empty", 1],
      ]);
    }
  });

  it("sorts Instrument column rows by symbol ascending/descending via QuoteTable ordered()", () => {
    const rows = [{ symbol: "NVDA" }, { symbol: "AAPL" }, { symbol: "MSFT" }];
    const cols: Column<{ symbol: string }>[] = [
      { key: "name", label: "Instrument", w: 200, sort: r => r.symbol, cell: r => r.symbol },
    ];
    expect(ordered(rows, cols, { key: "name", dir: 1 }).map(r => r.symbol)).toEqual(["AAPL", "MSFT", "NVDA"]);
    expect(ordered(rows, cols, { key: "name", dir: -1 }).map(r => r.symbol)).toEqual(["NVDA", "MSFT", "AAPL"]);
    expect(ordered(rows, cols, null).map(r => r.symbol)).toEqual(["NVDA", "AAPL", "MSFT"]);
  });

  it("rejects section duplicates matching either raw name or localized display name and prunes leading empty unnamed section", () => {
    const zhDisplay = (name: string) =>
      name === "" || name === "Watchlist" ? "自选"
        : name === "Crypto" ? "加密货币"
        : name === "Stocks" ? "股票"
        : name;

    // Duplicate check compares both raw name and localized display name.
    const defaultSections = [
      makeSec("s1", "Crypto", [["i1", "BTC"]]),
      makeSec("s2", "Stocks", [["i2", "AAPL"]]),
    ];
    expect(addWatchlistSection(defaultSections, "加密货币", zhDisplay)).toEqual({ ok: false, reason: "duplicate" });
    expect(addWatchlistSection(defaultSections, "crypto", zhDisplay)).toEqual({ ok: false, reason: "duplicate" });
    expect(renameWatchlistSection(defaultSections, "s2", "加密货币", zhDisplay)).toEqual({ ok: false, reason: "duplicate" });
    // Renaming a section to its own localized name is allowed (no collision with another section).
    const selfLocalized = renameWatchlistSection(defaultSections, "s1", "加密货币", zhDisplay);
    expect(selfLocalized.ok).toBe(true);
    // And once stored as Chinese "加密货币", adding raw "Crypto" is blocked because display name matches.
    if (selfLocalized.ok) {
      expect(addWatchlistSection(selfLocalized.sections, "Crypto", zhDisplay)).toEqual({ ok: false, reason: "duplicate" });
    }
    // Non-empty unnamed section displays as "自选" in zh-CN, blocking a second section displaying as "自选".
    const withUnnamed = [makeSec("s1", "", [["i1", "AAPL"]]), makeSec("s2", "Stocks", [["i2", "NVDA"]])];
    expect(addWatchlistSection(withUnnamed, "自选", zhDisplay)).toEqual({ ok: false, reason: "duplicate" });
    expect(addWatchlistSection(withUnnamed, "Watchlist", zhDisplay)).toEqual({ ok: false, reason: "duplicate" });
    // Single empty unnamed placeholder can still be named "Watchlist" or "自选" in place.
    const namedPlaceholder = addWatchlistSection([makeSec("s1", "", [])], "自选", zhDisplay);
    expect(namedPlaceholder.ok).toBe(true);

    // Dragging the last symbol out of leading unnamed section into a named section prunes the empty unnamed section.
    const draggedEmpty = moveInstrumentByDrop(
      [makeSec("s1", "", [["i1", "BTC"]]), makeSec("s2", "Stocks", [["i2", "AAPL"]])],
      { sourceKey: "i1", targetGroupId: "s2", targetRowKey: null, placement: "into" },
    );
    expect(draggedEmpty.changed).toBe(true);
    expect(draggedEmpty.sections.map(s => [s.id, s.name, s.members.map(m => m.instrument.instrumentId)])).toEqual([
      ["s2", "Stocks", ["i2", "i1"]],
    ]);

    // Deleting an empty named section when a leading empty unnamed section coexists with other named sections prunes sections[0].
    const prunedOnDelete = deleteWatchlistSection(
      [makeSec("s1", "", []), makeSec("s2", "Crypto", []), makeSec("s3", "Stocks", [["i2", "AAPL"]])],
      "s2",
    );
    expect(prunedOnDelete.changed).toBe(true);
    expect(prunedOnDelete.sections.map(s => [s.id, s.name])).toEqual([["s3", "Stocks"]]);

    // Deleting an empty first named section removes it cleanly without introducing an empty unnamed section.
    const dropFirstEmpty = deleteWatchlistSection(
      [makeSec("s1", "Crypto", []), makeSec("s2", "Stocks", [["i2", "AAPL"]])],
      "s1",
    );
    expect(dropFirstEmpty.changed).toBe(true);
    expect(dropFirstEmpty.sections.map(s => [s.id, s.name])).toEqual([["s2", "Stocks"]]);

    // Dragging the last symbol out of a NAMED section keeps the empty named section intact.
    const keepEmptyNamed = moveInstrumentByDrop(
      [makeSec("s1", "Crypto", [["i1", "BTC"]]), makeSec("s2", "Stocks", [["i2", "AAPL"]])],
      { sourceKey: "i1", targetGroupId: "s2", targetRowKey: null, placement: "into" },
    );
    expect(keepEmptyNamed.changed).toBe(true);
    expect(keepEmptyNamed.sections.map(s => [s.id, s.name, s.members.length])).toEqual([
      ["s1", "Crypto", 0],
      ["s2", "Stocks", 2],
    ]);
  });
});
