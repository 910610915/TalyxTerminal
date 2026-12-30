export type MarketTab = "library" | "watchlists" | "screener" | "sources" | "recordings";

export interface MarketRoute {
  tab: MarketTab;
  watchlistId?: string | null;
  screenId?: string | null;
  screenMode?: "conditions" | "formula" | "script" | null;
  sourceId?: string | null;
  jobId?: string | null;
}

/** Parse a Market panel open-target objectId. Returns null if the objectId is not a Market panel target. */
export function parseMarketTarget(objectId?: string | null): MarketRoute | null {
  if (!objectId || typeof objectId !== "string") return null;
  if (objectId === "watchlist" || objectId.startsWith("watchlist:")) {
    const id = objectId.startsWith("watchlist:") ? objectId.slice("watchlist:".length).trim() : "";
    return { tab: "watchlists", watchlistId: id || null };
  }
  if (objectId === "screen" || objectId.startsWith("screen:")) {
    const id = objectId.startsWith("screen:") ? objectId.slice("screen:".length).trim() : "";
    if (id === "script") {
      return { tab: "screener", screenId: null, screenMode: "script" };
    }
    return { tab: "screener", screenId: id || null };
  }
  if (objectId === "source" || objectId.startsWith("source:")) {
    const id = objectId.startsWith("source:") ? objectId.slice("source:".length).trim() : "";
    return { tab: "sources", sourceId: id || null };
  }
  if (objectId === "recordings" || objectId.startsWith("recordings:")) {
    return { tab: "recordings" };
  }
  if (objectId === "data" || objectId.startsWith("data:")) {
    return { tab: "library" };
  }
  if (objectId === "job" || objectId.startsWith("job:")) {
    const id = objectId.startsWith("job:") ? objectId.slice("job:".length).trim() : "";
    return { tab: "library", jobId: id || null };
  }
  return null;
}

/** Resolve initial route from persisted panel initialState, safely ignoring unknown or v0.2.282 shapes. */
export function initialMarketRoute(initialState: unknown): MarketRoute {
  return explicitMarketRoute(initialState) ?? { tab: "library" };
}

/** Return an explicit MarketRoute only when initialState carries a target objectId or v0.2.282 tab. */
export function explicitMarketRoute(initialState: unknown): MarketRoute | null {
  if (!initialState || typeof initialState !== "object") return null;
  const record = initialState as Record<string, unknown>;
  if (typeof record.objectId === "string") {
    const parsed = parseMarketTarget(record.objectId);
    if (parsed) return parsed;
  }
  if (
    record.tab === "library"
    || record.tab === "watchlists"
    || record.tab === "screener"
    || record.tab === "sources"
    || record.tab === "recordings"
  ) {
    return { tab: record.tab };
  }
  return null;
}

/** Map a MarketRoute to Board area & Data sub-view. */
export function routeToBoardPlace(route: MarketRoute): {
  area: "data" | "watchlists" | "screener";
  data?: "library" | "sources" | "get";
  getTab?: "history" | "live";
} {
  if (route.tab === "watchlists") return { area: "watchlists" };
  if (route.tab === "screener") return { area: "screener" };
  if (route.tab === "sources") return { area: "data", data: "sources" };
  if (route.tab === "recordings") return { area: "data", data: "get", getTab: "live" };
  return { area: "data", data: "library" };
}
