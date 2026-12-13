import { useCallback, useEffect, useRef, useState } from "react";
import type { ModuleContext } from "@talyx/sdk";
import { t } from "../i18n";
import { useEvent, useThrottled } from "../objects";
import type { ShellState } from "../QuantShell";
import { selectRun } from "./pages";

export function useHistory<T extends {id: string}>(ctx: ModuleContext, objectId: string, state: ShellState,
  read: (id: string) => Promise<{items: T[]}>, comparable: (row: T) => boolean, fail: (error: unknown) => void) {
  const [runs, setRuns] = useState<T[] | null>(null);
  const seq = useRef(0);
  const loadRuns = useCallback(async () => {
    const ticket = ++seq.current;
    try {
      const page = await read(objectId);
      if (ticket === seq.current) setRuns(page.items);
    } catch (reason) {
      if (ticket === seq.current) fail(reason);
    }
  }, [objectId, read, fail]);
  useEffect(() => {
    setRuns(null);
    void loadRuns();
    return () => {++seq.current;};
  }, [loadRuns]);
  const changed = useThrottled(() => void loadRuns());
  useEvent(ctx, "quant.object_run_changed", payload => {
    if ((payload as {objectId: string}).objectId === objectId) changed();
  }, () => void loadRuns());
  const list = runs ?? [];
  const selected = selectRun(list, state.runId);
  const compareRow = state.compareRunId ? list.find(row => row.id === state.compareRunId
    && row.id !== selected?.id && comparable(row)) ?? null : null;
  useEffect(() => {
    if (!runs) return;
    if (state.runId && !selected) fail(t("This run is unavailable for the selected research."));
    else if (state.compareRunId && !compareRow) fail(t("The comparison run is unavailable."));
  }, [runs, state.runId, selected, state.compareRunId, compareRow, fail]);
  return {runs, list, selected, compareRow, loadRuns};
}
