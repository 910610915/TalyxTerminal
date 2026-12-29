import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { translator, type ModuleDefinition } from "@talyx/sdk";
import { platformRuntime } from "../kernel/runtime";

export const MAX_PINNED_MODULES = 10;

export interface PinnableModuleCandidate {
  id: string;
  name: string;
  official: boolean;
}

/** Whether a module definition is enabled and declares at least one `launcher: true` workspace panel. */
export function hasLauncherPanel(definition: ModuleDefinition | undefined): boolean {
  if (!definition) return false;
  return Object.values(definition.manifest.panels ?? {}).some(panel => panel.launcher === true);
}

/** Pure resolver: computes effective pinned module IDs (official-first default when `rawPinned === null`, else filtered). */
export function computeEffectivePinned(
  rawPinned: readonly string[] | null,
  candidates: readonly PinnableModuleCandidate[],
): string[] {
  if (rawPinned === null) {
    return [...candidates]
      .sort((a, b) => Number(b.official) - Number(a.official) || a.name.localeCompare(b.name))
      .slice(0, MAX_PINNED_MODULES)
      .map(item => item.id);
  }
  const valid = new Set(candidates.map(item => item.id));
  const out: string[] = [];
  const seen = new Set<string>();
  for (const id of rawPinned) {
    if (typeof id === "string" && valid.has(id) && !seen.has(id)) {
      seen.add(id);
      out.push(id);
      if (out.length >= MAX_PINNED_MODULES) break;
    }
  }
  return out;
}

/** Candidate pool of enabled launcher modules derived purely from registered declarations. */
export function readPinnableCandidates(): PinnableModuleCandidate[] {
  return [...platformRuntime().kernel.definitions.values()]
    .filter(item => item.id !== "platform" && item.enabled && hasLauncherPanel(item))
    .map(item => ({
      id: item.id,
      name: translator(item.id)(item.name),
      official: item.source === "official",
    }));
}

/** Reads and subscribes to global `platform.pinnedModules`, with optimistic write & rollback support. */
export function usePinnedModules() {
  const runtime = platformRuntime();
  const kernel = runtime.kernel;
  const [rawPinned, setRawPinned] = useState<string[] | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [kernelTick, setKernelTick] = useState(0);
  const mountedRef = useRef(true);
  const rawPinnedRef = useRef<string[] | null>(null);
  rawPinnedRef.current = rawPinned;
  const reqSeqRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  useEffect(() => kernel.change.watch(() => setKernelTick(value => value + 1)), [kernel]);

  const refresh = useCallback(async () => {
    const seq = ++reqSeqRef.current;
    try {
      const result = await runtime.bridge.call("platform.settings.read", {
        module: "platform",
        workspaceId: "global",
        keys: ["pinnedModules"],
      }) as { values?: { pinnedModules?: { value?: unknown } } };
      if (!mountedRef.current || seq !== reqSeqRef.current) return;
      const value = result?.values?.pinnedModules?.value;
      setRawPinned(Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : null);
      setLoaded(true);
    } catch {
      if (mountedRef.current && seq === reqSeqRef.current) setLoaded(true);
    }
  }, [runtime]);

  useEffect(() => {
    void refresh();
    let closed = false;
    let closeSub: (() => Promise<void>) | null = null;
    void runtime.bridge.subscribe("platform.settings.changes", {}, item => {
      const change = item as { module?: string; workspaceId?: string; keys?: string[] };
      if (change.module === "platform" && change.workspaceId === "global" && (!change.keys || change.keys.includes("pinnedModules"))) {
        void refresh();
      }
    }).then(
      sub => {
        if (closed) void sub.close();
        else closeSub = sub.close;
      },
      () => undefined,
    );
    return () => {
      closed = true;
      void closeSub?.();
    };
  }, [runtime, refresh]);

  const candidates = useMemo(() => readPinnableCandidates(), [kernelTick]);
  const effectivePinned = useMemo(
    () => computeEffectivePinned(rawPinned, candidates),
    [rawPinned, candidates],
  );

  const savePinned = useCallback(async (next: string[]) => {
    const seq = ++reqSeqRef.current;
    const previous = rawPinnedRef.current;
    const deduped = [...new Set(next)].slice(0, MAX_PINNED_MODULES);
    setRawPinned(deduped);
    try {
      const written = await runtime.bridge.call("platform.settings.write", {
        module: "platform",
        workspaceId: "global",
        values: { pinnedModules: deduped },
      }) as { values?: { pinnedModules?: { value?: unknown } } };
      if (!mountedRef.current || seq !== reqSeqRef.current) return;
      const confirmed = written?.values?.pinnedModules?.value;
      setRawPinned(Array.isArray(confirmed) ? confirmed.filter((item): item is string => typeof item === "string") : deduped);
    } catch (error) {
      if (mountedRef.current && seq === reqSeqRef.current) setRawPinned(previous);
      throw error;
    }
  }, [runtime]);

  return { rawPinned, effectivePinned, loaded, savePinned, refresh };
}
