/* Helpers for Quant's on-demand optional ML packages (XGBoost & CatBoost).
   Uses the generated public TypeScript client (`createClient`) exclusively. */
import { ContractError, Platform, type ModuleContext } from "@talyx/sdk";
import {
  createClient,
  type OptionalPackageItem,
  type OptionalPackagesStatusResult,
} from "../public/ts/types";
import { t } from "./i18n";
import { cancelQuantTask, type TaskProgress } from "./shared/tasks";

export type OptionalPackageId = "xgboost" | "catboost";

export const OPTIONAL_PACKAGE_IDS: readonly OptionalPackageId[] = ["xgboost", "catboost"];

export type OptionalPackagesMap = Partial<Record<OptionalPackageId, OptionalPackageItem>>;

export interface OptionalPackageMissingInfo {
  package: OptionalPackageId;
  displayName: string;
  estimatedDownloadMb: number;
  builtInAlternatives: string[];
  settingsSection: string;
  message: string;
}

export function isOptionalPackageId(value: string | null | undefined): value is OptionalPackageId {
  return value === "xgboost" || value === "catboost";
}

export function indexOptionalPackages(
  result: OptionalPackagesStatusResult | null | undefined,
): OptionalPackagesMap {
  const map: OptionalPackagesMap = {};
  for (const item of result?.packages ?? []) {
    if (isOptionalPackageId(item.id)) {
      map[item.id] = item;
    }
  }
  return map;
}

export async function fetchOptionalPackages(ctx: ModuleContext): Promise<OptionalPackagesStatusResult> {
  const quant = createClient(ctx);
  return await quant["optional_packages.status"]({});
}

export async function uninstallOptionalPackage(
  ctx: ModuleContext,
  pkg: OptionalPackageId,
): Promise<OptionalPackageItem> {
  const quant = createClient(ctx);
  return await quant["optional_packages.uninstall"]({ package: pkg });
}

export interface StartedOptionalInstall {
  taskId: string;
  done: Promise<OptionalPackageItem>;
  cancel(): Promise<void>;
}

export interface OptionalPackageInstallOptions {
  onProgress?: (progress: TaskProgress) => void;
  shouldStopPolling?: () => boolean;
  pollMs?: number;
}

/** Attach to an already-running `quant.optional_packages.install` task and poll until terminal without cancelling on unmount. */
export function attachOptionalPackageInstall(
  ctx: ModuleContext,
  taskId: string,
  options?: OptionalPackageInstallOptions,
): StartedOptionalInstall {
  const platform = Platform.createClient(ctx);
  const pollMs = options?.pollMs ?? 300;
  let cancelledByUser = false;

  const cancel = async () => {
    cancelledByUser = true;
    await cancelQuantTask(ctx, taskId);
  };

  const done = (async (): Promise<OptionalPackageItem> => {
    for (;;) {
      if (options?.shouldStopPolling?.()) {
        throw new DOMException("Detached", "AbortError");
      }
      const task = await platform["tasks.get"]({ taskId });
      if (options?.shouldStopPolling?.()) {
        throw new DOMException("Detached", "AbortError");
      }
      if (task.progress && typeof task.progress === "object" && !Array.isArray(task.progress)) {
        const raw = task.progress as Record<string, unknown>;
        const pct = typeof raw.progress === "number" ? raw.progress : typeof raw.pct === "number" ? raw.pct : null;
        options?.onProgress?.({ ...(raw as TaskProgress), taskId, pct });
      }
      if (task.state === "completed") {
        return task.result as OptionalPackageItem;
      }
      if (task.state === "cancelled") {
        throw new DOMException(cancelledByUser ? "Cancelled" : "Aborted", "AbortError");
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
              ...(err.details && typeof err.details === "object" ? { details: err.details as Record<string, never> } : {}),
            });
          }
          throw new Error(String(err.message ?? JSON.stringify(err)));
        }
        throw new Error(t("Installation ended with state {state}", { state: task.state }));
      }
      await new Promise<void>(resolve => setTimeout(resolve, pollMs));
    }
  })();

  return { taskId, done, cancel };
}

/** Start `quant.optional_packages.install` (task=True) and poll until terminal without cancelling on unmount. */
export async function startOptionalPackageInstall(
  ctx: ModuleContext,
  pkg: OptionalPackageId,
  options?: OptionalPackageInstallOptions,
): Promise<StartedOptionalInstall> {
  const quant = createClient(ctx);
  const ref = await quant["optional_packages.install"]({ package: pkg });
  return attachOptionalPackageInstall(ctx, ref.taskId, options);
}

/** Extract structured metadata from a `ContractError("optional_package_missing", ...)`. */
export function parseOptionalPackageMissing(reason: unknown): OptionalPackageMissingInfo | null {
  let code = "";
  let message = "";
  let details: Record<string, unknown> | null = null;
  if (reason instanceof ContractError) {
    code = reason.code;
    message = reason.message;
    details = reason.value.details && typeof reason.value.details === "object"
      ? (reason.value.details as Record<string, unknown>)
      : null;
  } else if (reason && typeof reason === "object") {
    const rec = reason as Record<string, unknown>;
    const val = (rec.value && typeof rec.value === "object" ? rec.value : rec) as Record<string, unknown>;
    code = typeof val.code === "string" ? val.code : typeof rec.code === "string" ? rec.code : "";
    message = typeof val.message === "string" ? val.message : typeof rec.message === "string" ? rec.message : "";
    details = val.details && typeof val.details === "object" ? (val.details as Record<string, unknown>) : null;
  }
  if (code !== "optional_package_missing" || !details) return null;
  const rawPkg = typeof details.package === "string" ? details.package : "";
  if (!isOptionalPackageId(rawPkg)) return null;
  const displayName = typeof details.displayName === "string" && details.displayName
    ? details.displayName
    : rawPkg === "xgboost"
      ? "XGBoost"
      : "CatBoost";
  const mb = typeof details.estimatedDownloadMb === "number" && Number.isFinite(details.estimatedDownloadMb)
    ? details.estimatedDownloadMb
    : Number(details.estimatedDownloadMb ?? 0);
  const alts = Array.isArray(details.builtInAlternatives)
    ? details.builtInAlternatives.map(String)
    : ["lightgbm", "linear", "ridge", "lasso"];
  const settingsSection = typeof details.settingsSection === "string" && details.settingsSection
    ? details.settingsSection
    : "quant.optional_packages";
  return {
    package: rawPkg,
    displayName,
    estimatedDownloadMb: Number.isFinite(mb) ? mb : 0,
    builtInAlternatives: alts,
    settingsSection,
    message,
  };
}

export function formatDiskBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  const mb = bytes / (1024 * 1024);
  if (mb >= 100) return `${Math.round(mb)} MB`;
  if (mb >= 1) return `${mb.toFixed(1)} MB`;
  const kb = bytes / 1024;
  if (kb >= 1) return `${Math.round(kb)} KB`;
  return `${Math.round(bytes)} B`;
}

export function optionalPackageStageLabel(stage: string | null | undefined): string {
  switch (stage) {
    case "downloading":
      return t("Downloading package…");
    case "verifying":
      return t("Verifying import…");
    case "finalizing":
      return t("Finalizing installation…");
    case "completed":
      return t("Installed");
    default:
      return t("Installing…");
  }
}
