/* Composable pre-run interactive intercept hooks for Strategy, Signal, and Allocation.
   - `usePrecheckController`: generic base state machine (402 paid fetch confirm + recoverable intercept dispatch).
   - `useRunPrecheck`: ready-to-use hook for Signal & Allocation (402 paid fetch confirm + source depth conflict). */
import { useCallback, useState } from "react";
import type { DataSettings } from "../objects";
import {
  parsePrecheckIntercept,
  withShrunkStart,
  type PrecheckIntercept,
  type RunPrecheckOverrides,
  type SourceDepthConflictIntercept,
} from "./PrecheckDialogs";

export interface PrecheckControllerState<TOverrides, TSource extends string = "run"> {
  intercept: PrecheckIntercept;
  retry: (overrides?: TOverrides) => void;
  source: TSource;
}

/** Composable base hook managing precheck intercept state, busy guard, and 402 payment completion/failure. */
export function usePrecheckController<TOverrides = RunPrecheckOverrides, TSource extends string = "run">({
  clearError,
  setError,
  fail,
}: {
  clearError(): void;
  setError(msg: string | null): void;
  fail(reason: unknown): void;
}) {
  const [state, setState] = useState<PrecheckControllerState<TOverrides, TSource> | null>(null);
  const [busy, setBusy] = useState(false);

  const interceptError = useCallback((
    reason: unknown,
    retry: (overrides?: TOverrides) => void,
    source: TSource = "run" as TSource,
  ): boolean => {
    const parsed = parsePrecheckIntercept(reason);
    if (!parsed) return false;
    clearError();
    setState({ intercept: parsed, retry, source });
    return true;
  }, [clearError]);

  const close = useCallback(() => setState(null), []);

  const onPaymentCompleted = useCallback(() => {
    const retry = state?.retry;
    setState(null);
    retry?.();
  }, [state]);

  const onPaymentFailed = useCallback((msg: string) => {
    setState(null);
    setError(msg);
  }, [setError]);

  const runResolution = useCallback(async (
    resolve: (current: PrecheckControllerState<TOverrides, TSource> | null) => Promise<void>,
  ) => {
    const current = state;
    setBusy(true);
    try {
      await resolve(current);
    } catch (reason) {
      fail(reason);
      setState(null);
    } finally {
      setBusy(false);
    }
  }, [state, fail]);

  return {
    state,
    setState,
    intercept: state?.intercept ?? null,
    busy,
    close,
    interceptError,
    onPaymentCompleted,
    onPaymentFailed,
    runResolution,
  };
}

/** Standard precheck hook for Signal & Allocation (402 paid fetch confirm + source depth conflict recovery). */
export function useRunPrecheck({
  data,
  saveData,
  clearError,
  setError,
  fail,
}: {
  data: DataSettings;
  saveData(nextData: DataSettings): Promise<unknown>;
  clearError(): void;
  setError(msg: string | null): void;
  fail(reason: unknown): void;
}) {
  const ctrl = usePrecheckController<RunPrecheckOverrides, "run">({ clearError, setError, fail });
  const { runResolution, close } = ctrl;

  const onResolveDepthConflict = useCallback(async (
    choice: "shrink_start_keep_preferred" | "use_deeper_free_source",
    intercept: SourceDepthConflictIntercept,
  ) => {
    await runResolution(async current => {
      if (choice === "shrink_start_keep_preferred" && intercept.suggestedStart) {
        await saveData(withShrunkStart(data, intercept.suggestedStart));
      }
      close();
      current?.retry({
        depthConflictResolution: choice,
        ...(choice === "use_deeper_free_source" && intercept.deeperSourceId ? { source: intercept.deeperSourceId } : {}),
      });
    });
  }, [runResolution, close, data, saveData]);

  const onConfirmAutoFillFinancials = useCallback(() => {
    const retry = ctrl.state?.retry;
    close();
    retry?.({ autoFillFinancials: true });
  }, [ctrl.state, close]);

  return {
    intercept: ctrl.intercept,
    busy: ctrl.busy,
    close: ctrl.close,
    interceptError: ctrl.interceptError,
    onPaymentCompleted: ctrl.onPaymentCompleted,
    onPaymentFailed: ctrl.onPaymentFailed,
    onResolveDepthConflict,
    onConfirmAutoFillFinancials,
  };
}
