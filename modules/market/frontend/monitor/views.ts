import type { LayoutSyncOptions as SharedSync } from "@talyx/sdk";
import { grid, leaves, type Layout } from "./layout";
import { periods, type Period } from "./periods";

export type LayoutSyncOptions = SharedSync & { symbol: boolean; interval: boolean };

import {validBook,type Book} from "./sketches";

export type Views = {
  syncDrawings:boolean;
  drawings:Record<string,Book>;
  single: boolean;
  symbol: string;
  count: number;
  slots: Period[];
  byStock: Record<string, Period>;
  ratios: Record<string, number>;
  together: LayoutSyncOptions;
  separate: LayoutSyncOptions;
};
export type SavedLayout = Layout & { views?: Views };

const defaults: Period[] = [1, 5, 15, 60, 30, 0];
function options(single: boolean, saved?: LayoutSyncOptions): LayoutSyncOptions {
  return {
    symbol: single, interval: saved?.interval === true,
    crosshair: saved?.crosshair ?? single, time: saved?.time ?? single, dateRange: saved?.dateRange === true,
  };
}

// Keep the original drag-and-drop tree as the canonical list of stocks, even in single-stock mode.
export function restoreViews(tree: Layout, saved?: Views): Views {
  const groups = leaves(tree), symbols = groups.flatMap(g => g.tabs);
  const symbol = saved && symbols.includes(saved.symbol) && (saved.single || groups.some(g => g.active === saved.symbol))
    ? saved.symbol : groups[0].active;
  const slots = defaults.map((p, i) => saved && periods.includes(saved.slots?.[i]) ? saved.slots[i] : p);
  const byStock: Record<string, Period> = {};
  for (const s of symbols) {
    const period = saved?.byStock?.[s];
    if (period !== undefined && periods.includes(period)) byStock[s] = period;
  }
  return {
    syncDrawings:saved?.syncDrawings!==false,
    drawings:Object.fromEntries(Object.entries(saved?.drawings??{}).filter(([s,d])=>symbols.includes(s)&&validBook(d))),
    single: !!symbol && saved?.single === true, symbol, byStock, slots,
    count: saved && [2, 4, 6].includes(saved.count) ? saved.count : 4,
    ratios: saved?.ratios ?? {},
    together: options(true, saved?.together), separate: options(false, saved?.separate),
  };
}

export const syncOptions = (v: Views) => v.single ? v.together : v.separate;
export const periodOf = (v: Views, id: string) => v.single ? v.slots[Number(id)] : v.byStock[id] ?? 1;

export function setPeriod(v: Views, id: string, period: Period, tree: Layout): Views {
  const all = syncOptions(v).interval;
  if (v.single) return {...v, slots: v.slots.map((p, i) => (all && i < v.count) || String(i) === id ? period : p)};
  const byStock = {...v.byStock};
  for (const s of all ? leaves(tree).map(g => g.active) : [id]) byStock[s] = period;
  return {...v, byStock};
}

export function slotTree(v: Views): Layout {
  const ids = Array.from({length: v.count}, (_, i) => String(i));
  // Keep each slot's chosen period as the grid expands. Read rows from left to right.
  const cells: Layout = v.count === 6
    ? {axis:"y", ratio:.5, first:row(["0","1","2"]), second:row(["4","3","5"])}
    : v.count === 4
      ? {axis:"y", ratio:.5, first:grid(ids.slice(0,2),2), second:grid(ids.slice(2),2)}
      : grid(ids, v.count);
  function row([a,b,c]: string[]): Layout {
    return {axis:"x", ratio:1/3, first:grid([a],1), second:grid([b,c],2)};
  }
  function apply(node: Layout, path: string): Layout {
    if ("tabs" in node) return node;
    const ratio = v.ratios[path];
    return {...node, ratio: Number.isFinite(ratio) && ratio >= .15 && ratio <= .85 ? ratio : node.ratio,
      first:apply(node.first,path+"a"), second:apply(node.second,path+"b")};
  }
  return apply(cells, String(v.count));
}

export function splitRatios(v: Views, tree: Layout) {
  const ratios = {...v.ratios};
  function visit(node: Layout, path: string) {
    if ("tabs" in node) return;
    ratios[path] = node.ratio;
    visit(node.first, path+"a"); visit(node.second, path+"b");
  }
  visit(tree, String(v.count));
  return ratios;
}
