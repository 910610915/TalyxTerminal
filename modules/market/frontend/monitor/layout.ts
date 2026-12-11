export type Leaf = { tabs: string[]; active: string };
export type Layout = Leaf | { axis: "x" | "y"; ratio: number; first: Layout; second: Layout };
export type Zone = "left" | "right" | "top" | "bottom" | "center";
export const group = (tabs: string[]): Leaf => ({ tabs, active: tabs[0] ?? "" });

export function leaves(node: Layout): Leaf[] {
  return "tabs" in node ? [node] : [...leaves(node.first), ...leaves(node.second)];
}

export function mapGroups(node: Layout, fn: (leaf: Leaf) => Layout): Layout {
  if ("tabs" in node) return fn(node);
  const first = mapGroups(node.first, fn), second = mapGroups(node.second, fn);
  if ("tabs" in first && !first.tabs.length) return second;
  if ("tabs" in second && !second.tabs.length) return first;
  return { ...node, first, second };
}

export function reconcile(layout: Layout, symbols: string[]): Layout {
  const remaining = new Set(symbols);
  const tree = mapGroups(layout, leaf => {
    const tabs = leaf.tabs.filter(s => remaining.delete(s));
    return tabs.includes(leaf.active) ? { tabs, active: leaf.active } : group(tabs);
  });
  const head = leaves(tree)[0];
  head.tabs.push(...remaining);
  if (!head.active) head.active = head.tabs[0] ?? "";
  return tree;
}

export function move(tree: Layout, symbol: string, target: string, zone: Zone): Layout {
  const groups = leaves(tree);
  const dest = groups.find(leaf => leaf.active === target);
  if (!dest || !groups.some(g => g.tabs.includes(symbol))) return tree;
  if (zone !== "center" && groups.length >= 8 && groups.find(g => g.tabs.includes(symbol))!.tabs.length > 1) return tree;
  return mapGroups(tree, leaf => {
    const rest = leaf.tabs.filter(s => s !== symbol);
    const other = leaf.active === symbol ? group(rest) : { ...leaf, tabs: rest };
    if (leaf !== dest) return other;
    if (zone === "center") return { tabs: leaf.tabs.includes(symbol) ? leaf.tabs : [...rest, symbol], active: symbol };
    if (!rest.length) return leaf;
    const before = zone === "left" || zone === "top";
    const single = group([symbol]);
    return { axis: zone === "left" || zone === "right" ? "x" : "y", ratio: .5,
      first: before ? single : other, second: before ? other : single };
  });
}

export function grid(symbols: string[], count: number): Layout {
  const cells = Array.from({ length: Math.min(count, symbols.length) }, (_, i) => group([symbols[i]]));
  if (!cells.length) return group([]);
  cells[0].tabs.push(...symbols.slice(cells.length));
  function split(items: Leaf[], horizontal: boolean): Layout {
    if (items.length === 1) return items[0];
    const mid = Math.ceil(items.length / 2);
    return { axis: horizontal ? "x" : "y", ratio: .5, first: split(items.slice(0, mid), !horizontal),
      second: split(items.slice(mid), !horizontal) };
  }
  return split(cells, true);
}
