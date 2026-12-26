/* Helpers for Quant public actions declared with task=True (start_run, analyze_run, publish_snapshot).
   Polls platform.tasks.get until terminal state, reporting compact progress updates along the way. */
import { ContractError, Platform, type Json, type ModuleContext, type TaskRef } from "@talyx/sdk";
import { t } from "../i18n";

export interface TaskProgress {
  taskId?: string;
  runId?: string;
  number?: number;
  stage?: string;
  message?: string;
  progress?: number;
  pct?: number | null;
  done?: number;
  total?: number;
}

export async function waitQuantTask<T>(
  ctx: ModuleContext,
  ref: TaskRef,
  options?: {
    onProgress?: (progress: TaskProgress) => void;
    signal?: AbortSignal;
    pollMs?: number;
  },
): Promise<T> {
  const platform = Platform.createClient(ctx);
  const pollMs = options?.pollMs ?? 300;
  let cancelSent = false;
  const requestCancel = () => {
    if (cancelSent) return;
    cancelSent = true;
    void cancelQuantTask(ctx, ref.taskId).catch(() => {});
  };
  for (;;) {
    if (options?.signal?.aborted) {
      requestCancel();
      throw new DOMException("Aborted", "AbortError");
    }
    const task = await platform["tasks.get"]({ taskId: ref.taskId });
    if (options?.signal?.aborted) {
      requestCancel();
      throw new DOMException("Aborted", "AbortError");
    }
    if (task.progress && typeof task.progress === "object" && !Array.isArray(task.progress)) {
      const raw = task.progress as Record<string, unknown>;
      const pct = typeof raw.progress === "number" ? raw.progress : typeof raw.pct === "number" ? raw.pct : null;
      options?.onProgress?.({...(raw as TaskProgress), taskId: ref.taskId, pct});
    }
    if (task.state === "completed") return task.result as T;
    if (task.state === "cancelled" && cancelSent) {
      throw new DOMException("Aborted", "AbortError");
    }
    if (task.state !== "running") {
      if (task.error && typeof task.error === "object") {
        const err = task.error as Record<string, unknown>;
        if (typeof err.code === "string" && typeof err.message === "string") {
          throw new ContractError({
            code: err.code,
            message: err.message,
            execution: (err.execution as "failed" | "unknown" | "not_started") ?? "failed",
            effects: (err.effects as "none" | "may_have_occurred") ?? "may_have_occurred",
            ...(err.details && typeof err.details === "object" ? {details: err.details as Json} : {}),
          });
        }
        throw new Error(String(err.message ?? JSON.stringify(err)));
      }
      throw new Error(t("Task ended with state {state}", { state: task.state }));
    }
    await new Promise<void>((resolve, reject) => {
      if (options?.signal?.aborted) {
        requestCancel();
        reject(new DOMException("Aborted", "AbortError"));
        return;
      }
      const onAbort = () => {
        clearTimeout(timer);
        requestCancel();
        reject(new DOMException("Aborted", "AbortError"));
      };
      const timer = setTimeout(() => { options?.signal?.removeEventListener("abort", onAbort); resolve(); }, pollMs);
      options?.signal?.addEventListener("abort", onAbort, { once: true });
    });
  }
}

export async function cancelQuantTask(ctx: ModuleContext, taskId: string): Promise<void> {
  await Platform.createClient(ctx)["tasks.cancel"]({ taskId });
}
