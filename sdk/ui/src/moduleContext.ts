import { createContext } from "react";
import type { ModuleContext } from "./linkage";

/** Shared React context exposing the active module context to components rendered inside a module root. */
export const ModuleContextProvider = createContext<ModuleContext | null>(null);

export type FaultReporter = (message: string) => void;

const FAULT_MAP_KEY = "__talyxPanelFaultHandlers__";

function faultMap(): WeakMap<Node, FaultReporter> {
  const holder = globalThis as unknown as Record<string, WeakMap<Node, FaultReporter> | undefined>;
  let map = holder[FAULT_MAP_KEY];
  if (!map) {
    map = new WeakMap<Node, FaultReporter>();
    holder[FAULT_MAP_KEY] = map;
  }
  return map;
}

/** Bind a mounted module container or overlay root to its panel/view render fault reporter. */
export function registerFaultTarget(node: Node, report: FaultReporter): void {
  faultMap().set(node, report);
}

/** Walk up from a DOM node (crossing shadow boundaries) to find the owning panel/view fault reporter, if any. */
export function lookupFaultTarget(node: Node | null | undefined): FaultReporter | null {
  const map = faultMap();
  let current: Node | null | undefined = node;
  while (current) {
    const found = map.get(current);
    if (found) return found;
    if (current.parentNode) {
      current = current.parentNode;
    } else if ("host" in current && (current as ShadowRoot).host) {
      current = (current as ShadowRoot).host;
    } else {
      current = null;
    }
  }
  return null;
}
