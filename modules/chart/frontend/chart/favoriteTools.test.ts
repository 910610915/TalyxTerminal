import { afterEach, describe, expect, it } from "vitest";
import {
  clampFavoriteTools,
  favoriteDropIndex,
  favoriteToolsOf,
  reorderFavorites,
} from "./FavoriteTools";
import {
  FLOATING_BAR_DRAG_THRESHOLD,
  clampFloatingBar,
  fromNormalizedFloatingPosition,
  toNormalizedFloatingPosition,
} from "./floatingBar";
import {
  DEFAULT_FAVORITES,
  DEFAULT_FAVORITE_TOOLS,
  magnetRanges,
  newPanelUi,
  onlyActiveChanged,
  setUi,
  store,
  toggleFavorite,
  withLayoutDefaults,
  type Layout,
} from "../store";

afterEach(() => {
  store.setState({ layouts: {}, ui: {} });
});

describe("favorite tools & layout normalization", () => {
  it("normalizes legacy pre-PR layouts missing favorites.drawingTools so DrawingToolbar never crashes", () => {
    const legacy = {
      arrangement: "1",
      charts: ["c1"],
      active: "c1",
      sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false },
      favorites: { timeframes: ["1h"], chartTypes: ["candles"], indicators: [] },
    } as unknown as Layout;
    const normalized = withLayoutDefaults(legacy);
    expect(normalized.sync.drawings).toBe(false);
    expect(normalized.favorites.drawingTools).toEqual(DEFAULT_FAVORITES.drawingTools);
    expect(normalized.magnet).toBe("off");
    expect(normalized.weakRange).toBe(30);
    expect(normalized.strongRange).toBe(120);
    expect(normalized.favoriteTools).toEqual(DEFAULT_FAVORITE_TOOLS);
    expect(normalized.replayHideFutureDrawings).toBe(true);
    expect(withLayoutDefaults({ ...normalized, replayHideFutureDrawings: false }).replayHideFutureDrawings).toBe(false);
  });

  it("raises strongRange to match weakRange without shrinking weakRange", () => {
    expect(magnetRanges(200, 120)).toEqual({ weakRange: 200, strongRange: 200 });
    expect(magnetRanges(25, 150)).toEqual({ weakRange: 25, strongRange: 150 });
  });

  it("reorders, clamps inside container, and filters unknown tool ids cleanly", () => {
    expect(reorderFavorites(["trendline", "hline", "rect", "brush"], "brush", 1)).toEqual([
      "trendline", "brush", "hline", "rect",
    ]);
    expect(favoriteDropIndex([
      { id: "trendline", center: 20 },
      { id: "hline", center: 60 },
      { id: "rect", center: 100 },
    ], "trendline", 80)).toBe(1);
    expect(clampFavoriteTools).toBe(clampFloatingBar);
    expect(clampFloatingBar({ x: -20, y: -10 }, { width: 120, height: 32 }, { width: 500, height: 400 })).toEqual({
      x: 0,
      y: 0,
    });
    expect(clampFavoriteTools({ x: 900, y: 700 }, { width: 120, height: 32 }, { width: 500, height: 400 })).toEqual({
      x: 380,
      y: 368,
    });
    expect(favoriteToolsOf(["trendline", "removed_tool", "brush"], { hidden: false })).toEqual(["trendline", "brush"]);
    expect(favoriteToolsOf(["trendline", "brush"], { hidden: true })).toEqual([]);
  });

  it("enforces drag threshold >= 5px and preserves relative floating-bar position across resize and 1-pane <-> 2-pane split", () => {
    expect(FLOATING_BAR_DRAG_THRESHOLD).toBeGreaterThanOrEqual(5);
    const barSize = { width: 240, height: 34 };
    const widePane = { width: 1200, height: 700 };
    const splitPane = { width: 560, height: 700 };
    const narrowPane = { width: 360, height: 320 };

    // Bottom-center in a 1200x700 pane: x = 480 (rx = 0.5), y = 630 (ry ≈ 0.946).
    const norm = toNormalizedFloatingPosition({ x: 480, y: 630 }, barSize, widePane);
    expect(norm.rx).toBeCloseTo(0.5, 4);
    expect(norm.ry).toBeCloseTo(630 / (700 - 34), 4);

    // Splitting to 2 panes (560x700) keeps the bar centered (x = 160), NEVER pinned to top-right (320, 40)!
    const splitPos = fromNormalizedFloatingPosition(norm, barSize, splitPane);
    expect(splitPos.x).toBe(160);
    expect(splitPos.y).toBe(630);

    // Narrowing both width and height stays proportionally bottom-center and strictly within bounds.
    const narrowPos = fromNormalizedFloatingPosition(norm, barSize, narrowPane);
    expect(narrowPos.x).toBe(60);
    expect(narrowPos.y).toBeLessThanOrEqual(narrowPane.height - barSize.height);
    expect(narrowPos.y).toBeGreaterThan(narrowPane.height * 0.75);
  });

  it("syncs kept UI fields into layout without false dirtying on identical values", () => {
    const base = withLayoutDefaults({
      arrangement: "1", charts: ["c1", "c2"], active: "c1",
      sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: false },
      favorites: { ...DEFAULT_FAVORITES },
    });
    store.setState({ layouts: { p1: base }, ui: { p1: newPanelUi(base) } });

    const beforeRef = store.getState().layouts.p1;
    // Setting the same magnet/ranges/position must NOT replace layout reference.
    setUi("p1", { favoriteTools: { ...DEFAULT_FAVORITE_TOOLS } });
    expect(store.getState().layouts.p1).toBe(beforeRef);

    // Changing magnet updates layout and is detected as a real user change (not onlyActiveChanged).
    setUi("p1", { magnet: "weak", weakRange: 45, strongRange: 140 });
    const after = store.getState().layouts.p1;
    expect(after).not.toBe(beforeRef);
    expect(onlyActiveChanged(beforeRef, after)).toBe(false);
    expect(after.magnet).toBe("weak");
    expect(after.weakRange).toBe(45);
    expect(after.strongRange).toBe(140);

    // Default favoriteTools starts hidden so fresh charts stay unobstructed.
    expect(DEFAULT_FAVORITE_TOOLS.hidden).toBe(true);
    expect(store.getState().ui.p1.favoriteTools.hidden).toBe(true);

    // Toggling a new favorite drawing tool adds it and reveals the floating bar if it was hidden.
    toggleFavorite("p1", "drawingTools", "volume_profile");
    expect(store.getState().layouts.p1.favorites.drawingTools).toContain("volume_profile");
    expect(store.getState().ui.p1.favoriteTools.hidden).toBe(false);

    // Removing a favorite tool does not re-open a hidden floating bar.
    setUi("p1", { favoriteTools: { ...store.getState().ui.p1.favoriteTools, hidden: true } });
    toggleFavorite("p1", "drawingTools", "volume_profile");
    expect(store.getState().layouts.p1.favorites.drawingTools).not.toContain("volume_profile");
    expect(store.getState().ui.p1.favoriteTools.hidden).toBe(true);
  });
});
