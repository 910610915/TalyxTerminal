import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

interface Projection<T> {key: string; value: T | null; error: string | null; busy: boolean}

/** A stale reply cannot replace a newer read, including another request for the same key. */
export function useProjection<T>(key: string, read?: (signal: AbortSignal) => Promise<T>, poll?: (value: T) => boolean) {
  const [state, setState] = useState<Projection<T> | null>(null);
  const active = useRef<AbortController | null>(null);
  const current = useRef({key, read, poll});
  current.current = {key, read, poll};
  const load = useCallback((request?: (signal: AbortSignal) => Promise<T>) => {
    const task = request ?? current.current.read;
    if (!key || !task || key !== current.current.key) return;
    active.current?.abort();
    const controller = new AbortController();
    active.current = controller;
    const {signal} = controller;
    const run = async () => {
      if (signal.aborted) return;
      setState(prev => ({key, value: prev?.key === key ? prev.value : null, error: null, busy: true}));
      try {
        const value = await task(signal);
        if (signal.aborted) return;
        setState({key, value, error: null, busy: false});
        if (current.current.poll?.(value)) {
          const timer = setTimeout(run, 1000);
          signal.addEventListener("abort", () => clearTimeout(timer), {once: true});
        }
      } catch (reason) {
        if (!signal.aborted) setState({key, value: null, busy: false, error: reason instanceof Error ? reason.message : String(reason)});
      }
    };
    void run();
  }, [key]);
  useLayoutEffect(() => () => { active.current?.abort(); }, [key]);
  useEffect(() => { load(); }, [load]);
  return {value: state?.key === key ? state.value : null, error: state?.key === key ? state.error : null,
    busy: state?.key === key && state.busy, load};
}

export function useCompared<T>(runId: string | undefined, compareId: string | undefined,
  read: (runId: string, compareId?: string, signal?: AbortSignal) => Promise<T>) {
  const detail = useProjection(runId ? JSON.stringify([runId, compareId]) : "", signal => read(runId!, compareId, signal));
  const other = useProjection(compareId && runId ? compareId : "", signal => read(compareId!, undefined, signal));
  return {bundle: detail.value, compareBundle: other.value, error: detail.error ?? other.error};
}
