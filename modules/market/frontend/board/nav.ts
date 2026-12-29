/* Where the board is: its area, and inside Markets the market and that market's page; the Screener's list and how its
   own screen is written; the data panel's view. A link on one page (a list block's "All", "Open in Screener", the Data
   button) moves the board to another place. */
import type { KeyboardEvent, MutableRefObject } from "react";

export type Area = "markets" | "watchlists" | "screener" | "events" | "data";
export type MarketTab = "global" | "a-shares" | "us" | "hk" | "tw" | "crypto";
export type CnPage = "overview" | "sectors" | "dragon-tiger";
export type ScreenList = "mine" | "limit" | "yest" | "margin";
export type ScreenMode = "conditions" | "formula" | "script";
export type DataView = "library" | "sources" | "get";
export type GetTab = "history" | "live";
export type EventsKindFilter = "all" | "D" | "C" | "E";
export type EventsMarketFilter = "all" | "CN" | "US" | "HK" | "CR";

export interface Place {
  area: Area;
  market: MarketTab;
  page: CnPage;
  list: ScreenList;
  mode: ScreenMode;
  data: DataView;
  getTab?: GetTab;
  eventsKind?: EventsKindFilter;
  eventsMarket?: EventsMarketFilter;
}
export type Go = (to: Partial<Place>) => void;
/** The page's own keys, given the keydown the panel did not use itself; true when the page took it. */
export type Keys = MutableRefObject<((event: KeyboardEvent) => boolean) | null>;
