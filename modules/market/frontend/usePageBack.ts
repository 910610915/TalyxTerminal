import { useLayoutEffect, useRef } from "react";
import { usePanelBack } from "@talyx/sdk";
import type { ModuleContext } from "@talyx/sdk";

// Only navigation state belongs here. Do not restore saved symbols, alerts or edited settings.
export function usePageBack<T>(ctx: ModuleContext, key: string, value: T, restore: (page: T) => void, fallback?: () => boolean) {
  const pages = useRef<{key: string; value: T}[]>([]);
  const current = useRef({key, value});
  const fallingBack = useRef(false);
  useLayoutEffect(() => {
    if (!fallingBack.current && current.current.key !== key) {
      pages.current.push(current.current);
      if (pages.current.length > 40) pages.current.shift();
    }
    fallingBack.current = false;
    current.current = {key, value};
  });
  const back = () => {
    const target = pages.current.pop();
    if (!target) {
      fallingBack.current = fallback?.() ?? false;
      return fallingBack.current;
    }
    current.current = target;
    restore(target.value);
    return true;
  };
  usePanelBack(ctx, back);
  return back;
}
