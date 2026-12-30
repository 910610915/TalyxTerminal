/* On-demand optional ML package install confirmation & progress dialog for Quant Signal Research.
   Flow: confirmation with download size -> progress bar with cancel -> auto-resumes run on success. */
import { useEffect, useRef, useState } from "react";
import { TxButton, TxDialog, TxProgress, type ModuleContext } from "@talyx/sdk";
import type { OptionalPackageItem } from "../../public/ts/types";
import { t } from "../i18n";
import {
  attachOptionalPackageInstall,
  fetchOptionalPackages,
  optionalPackageStageLabel,
  startOptionalPackageInstall,
  type OptionalPackageId,
  type StartedOptionalInstall,
} from "../optionalPackages";
import type { TaskProgress } from "../shared/tasks";
import "../optionalPackages.css";

export interface OptionalPackagePromptTarget {
  id: OptionalPackageId;
  displayName: string;
  version?: string;
  estimatedDownloadMb: number;
  autoResume?: boolean;
  alreadyInstalling?: boolean;
  existingTaskId?: string | null;
  initialProgress?: TaskProgress | null;
}

export function OptionalPackageInstallDialog({
  ctx,
  target,
  onClose,
  onInstalled,
}: {
  ctx: ModuleContext;
  target: OptionalPackagePromptTarget | null;
  onClose(): void;
  onInstalled(item: OptionalPackageItem): void;
}) {
  const [phase, setPhase] = useState<"confirm" | "installing" | "error">(
    target?.alreadyInstalling || target?.existingTaskId ? "installing" : "confirm",
  );
  const [activeHandle, setActiveHandle] = useState<StartedOptionalInstall | null>(null);
  const [progress, setProgress] = useState<TaskProgress | null>(target?.initialProgress ?? null);
  const [error, setError] = useState<string | null>(null);
  const [cancelling, setCancelling] = useState(false);
  const handleRef = useRef<StartedOptionalInstall | null>(null);
  const startingRef = useRef(false);
  const mountedRef = useRef(true);
  const sessionSeqRef = useRef(0);
  const onCloseRef = useRef(onClose);
  const onInstalledRef = useRef(onInstalled);
  onCloseRef.current = onClose;
  onInstalledRef.current = onInstalled;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      sessionSeqRef.current += 1;
    };
  }, []);

  useEffect(() => {
    const seq = ++sessionSeqRef.current;
    startingRef.current = false;
    handleRef.current = null;
    setActiveHandle(null);
    setError(null);
    setCancelling(false);

    if (!target) {
      setPhase("confirm");
      setProgress(null);
      return;
    }

    const attachMode = Boolean(target.alreadyInstalling || target.existingTaskId);
    if (!attachMode) {
      setPhase("confirm");
      setProgress(null);
      return;
    }

    setPhase("installing");
    setProgress(target.initialProgress ?? null);

    const isCurrent = () => mountedRef.current && sessionSeqRef.current === seq;
    const attachTask = async (taskId: string) => {
      const handle = attachOptionalPackageInstall(ctx, taskId, {
        shouldStopPolling: () => !isCurrent(),
        onProgress: next => {
          if (isCurrent()) setProgress(next);
        },
      });
      if (!isCurrent()) {
        void handle.done.catch(() => {});
        return;
      }
      handleRef.current = handle;
      setActiveHandle(handle);
      try {
        const item = await handle.done;
        if (!isCurrent()) return;
        handleRef.current = null;
        setActiveHandle(null);
        onInstalledRef.current(item);
      } catch (reason) {
        if (!isCurrent()) return;
        handleRef.current = null;
        setActiveHandle(null);
        if (reason instanceof DOMException && reason.name === "AbortError") {
          onCloseRef.current();
          return;
        }
        setError(reason instanceof Error ? reason.message : String(reason));
        setPhase("error");
      } finally {
        if (isCurrent()) setCancelling(false);
      }
    };

    if (target.existingTaskId) {
      void attachTask(target.existingTaskId);
    } else {
      void (async () => {
        for (;;) {
          if (!isCurrent()) return;
          try {
            const status = await fetchOptionalPackages(ctx);
            if (!isCurrent()) return;
            const item = status.packages?.find(p => p.id === target.id);
            if (!item) {
              setPhase("confirm");
              return;
            }
            if (item.status === "installed" || item.status === "user_overlay") {
              onInstalledRef.current(item);
              return;
            }
            if (item.status === "installing") {
              if (item.progress) {
                setProgress({
                  stage: item.progress.stage ?? undefined,
                  progress: item.progress.progress ?? undefined,
                  pct: item.progress.progress ?? null,
                  message: item.progress.message ?? undefined,
                });
              }
              if (item.taskId) {
                await attachTask(item.taskId);
                return;
              }
              await new Promise<void>(resolve => setTimeout(resolve, 300));
              continue;
            }
            if (item.error) {
              setError(item.error);
              setPhase("error");
              return;
            }
            setPhase("confirm");
            return;
          } catch (reason) {
            if (!isCurrent()) return;
            setError(reason instanceof Error ? reason.message : String(reason));
            setPhase("error");
            return;
          }
        }
      })();
    }

    return () => {
      sessionSeqRef.current += 1;
    };
  }, [ctx, target?.id, target?.autoResume, target?.alreadyInstalling, target?.existingTaskId]);

  if (!target) return null;

  const startInstall = async () => {
    if (startingRef.current || phase === "installing") return;
    startingRef.current = true;
    const seq = ++sessionSeqRef.current;
    const isCurrent = () => mountedRef.current && sessionSeqRef.current === seq;
    setPhase("installing");
    setError(null);
    setProgress(null);
    setCancelling(false);
    handleRef.current = null;
    setActiveHandle(null);
    try {
      const handle = await startOptionalPackageInstall(ctx, target.id, {
        shouldStopPolling: () => !isCurrent(),
        onProgress: next => {
          if (isCurrent()) setProgress(next);
        },
      });
      if (!isCurrent()) {
        void handle.done.catch(() => {});
        return;
      }
      handleRef.current = handle;
      setActiveHandle(handle);
      const item = await handle.done;
      if (!isCurrent()) return;
      handleRef.current = null;
      setActiveHandle(null);
      onInstalledRef.current(item);
    } catch (reason) {
      handleRef.current = null;
      if (!isCurrent()) return;
      setActiveHandle(null);
      if (reason instanceof DOMException && reason.name === "AbortError") {
        onCloseRef.current();
        return;
      }
      setError(reason instanceof Error ? reason.message : String(reason));
      setPhase("error");
    } finally {
      startingRef.current = false;
      if (isCurrent()) setCancelling(false);
    }
  };

  const handleCancel = () => {
    if (phase === "installing") {
      const active = handleRef.current ?? activeHandle;
      if (!active || cancelling) return;
      setCancelling(true);
      void active.cancel().catch(reason => {
        if (!mountedRef.current) return;
        setCancelling(false);
        setError(reason instanceof Error ? reason.message : String(reason));
        setPhase("error");
      });
      return;
    }
    onClose();
  };

  const pct = typeof progress?.pct === "number" ? Math.round(progress.pct * 100) : null;
  const stageLabel = optionalPackageStageLabel(progress?.stage);

  return (
    <TxDialog
      open
      onOpenChange={open => {
        if (!open && phase !== "installing") onClose();
      }}
      title={t("Install {name}", { name: target.displayName })}
      size="compact"
      footer={
        phase === "installing" ? (
          <TxButton size="sm" disabled={!activeHandle || cancelling} onClick={handleCancel}>
            {cancelling ? t("Cancelling") : t("Cancel")}
          </TxButton>
        ) : phase === "error" ? (
          <>
            <TxButton size="sm" variant="quiet" onClick={onClose}>{t("Cancel")}</TxButton>
            <TxButton size="sm" variant="primary" onClick={() => void startInstall()}>{t("Retry")}</TxButton>
          </>
        ) : (
          <>
            <TxButton size="sm" variant="quiet" onClick={onClose}>{t("Cancel")}</TxButton>
            <TxButton size="sm" variant="primary" onClick={() => void startInstall()}>
              {target.autoResume ? t("Install & run") : t("Install")}
            </TxButton>
          </>
        )
      }
    >
      <div className="qx-opt-dialog-body">
        {phase === "installing" ? (
          <>
            <p>
              {t("Downloading {name} (~{mb} MB) via your configured network route.", {
                name: target.displayName,
                mb: target.estimatedDownloadMb,
              })}
            </p>
            <TxProgress value={pct} label={stageLabel} />
          </>
        ) : phase === "error" ? (
          <p className="qx-error" role="alert">{error}</p>
        ) : (
          <>
            <p>
              {target.version
                ? t("{name} ({version}) is an optional tabular ML package (~{mb} MB download).", {
                    name: target.displayName,
                    version: target.version,
                    mb: target.estimatedDownloadMb,
                  })
                : t("{name} is an optional tabular ML package (~{mb} MB download).", {
                    name: target.displayName,
                    mb: target.estimatedDownloadMb,
                  })}
            </p>
            <p className="qx-opt-dialog-meta">
              {target.autoResume
                ? t("Downloaded once and stored locally for offline use. Your signal run will start automatically once installation finishes.")
                : t("Downloaded once and stored locally for offline use. Manage or remove it anytime in Settings › Quant › Optional packages.")}
            </p>
          </>
        )}
      </div>
    </TxDialog>
  );
}
