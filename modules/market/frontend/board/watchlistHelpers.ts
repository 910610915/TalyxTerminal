/* Pure helpers for Watchlists: single-item removal payload, delete confirmation copy, label dedupe, and perfFill race guards. */
import type { ContractTypes } from "../../public/ts/types";
import { t } from "../i18n";
import { resolveInstLabels } from "./cells";
import type { BoardInstrument } from "./types";

/** Build the single-instrument immediate remove operation (User Rule 2: no confirmation dialog). */
export function buildRemoveWatchlistItemOp(
  watchlistId: string,
  revision: number,
  row: Pick<BoardInstrument, "instrumentId" | "symbol" | "code">,
): ContractTypes["write_watchlist"]["input"]["operation"] {
  const target = row.instrumentId || row.symbol || row.code;
  return {
    op: "update",
    watchlistId,
    revision,
    remove: [target],
  };
}

/** Build the delete-watchlist confirmation prompt explicitly showing name and instrument count (User Rule 2). */
export function formatDeleteWatchlistConfirm(name: string, count: number): string {
  if (count === 1) {
    return t("Delete \"{name}\" (1 instrument)? This removes the watchlist and cannot be undone.", { name });
  }
  return t("Delete \"{name}\" ({count} instruments)? This removes the watchlist and cannot be undone.", { name, count });
}

/** Resolve watchlist row display labels, preventing duplicate "BTCUSDT BTCUSDT" when name matches code. */
export function resolveWatchlistRowLabels(r: Pick<BoardInstrument, "name" | "code" | "sym" | "crypto" | "noCode" | "market" | "venue">) {
  return resolveInstLabels(r);
}

/** Decide whether an incoming perfFill response still belongs to the active list and view. */
export function shouldApplyPerfFillResponse(params: {
  requestSeq: number;
  currentSeq: number;
  requestListId: string;
  activeListId: string | null;
  activeListCount: number;
  activeView: string;
}): boolean {
  if (params.requestSeq !== params.currentSeq) return false;
  if (!params.activeListId || params.activeListId !== params.requestListId) return false;
  if (params.activeListCount === 0) return false;
  if (params.activeView !== "Performance") return false;
  return true;
}

/** Compute responsive widths for Watchlists columns so Chg % and row quick-remove never clip at half-screen (<= 1149px). */
export function watchlistColumnWidths(tableWidth: number, narrow: boolean): {
  nameW: number;
  sparkW: number;
  sparkSvgW: number;
  lastW: number;
  pctW: number;
  removeW: number;
} {
  if (tableWidth < 560) {
    return { nameW: 156, sparkW: 64, sparkSvgW: 44, lastW: 80, pctW: 76, removeW: 32 };
  }
  if (narrow) {
    return { nameW: 188, sparkW: 84, sparkSvgW: 62, lastW: 86, pctW: 82, removeW: 32 };
  }
  return { nameW: 248, sparkW: 116, sparkSvgW: 92, lastW: 96, pctW: 92, removeW: 32 };
}
