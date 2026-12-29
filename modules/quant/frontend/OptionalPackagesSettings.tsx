/* Settings › Quant › Optional packages (`platform.settings_section` view).
   Manages independent on-demand installation and removal of XGBoost and CatBoost. */
import { Fragment, useCallback, useEffect, useRef, useState } from "react";
import {
  TxButton,
  TxProgress,
  TxRow,
  TxSettingsGroup,
  TxSettingsNote,
  TxSettingsPage,
  TxSkeleton,
  type ModuleContext,
} from "@talyx/sdk";
import type { OptionalPackageItem, OptionalPackagesStatusResult } from "../public/ts/types";
import { t } from "./i18n";
import { useEvent } from "./objects";
import {
  fetchOptionalPackages,
  formatDiskBytes,
  optionalPackageStageLabel,
  startOptionalPackageInstall,
  uninstallOptionalPackage,
  type OptionalPackageId,
  type StartedOptionalInstall,
} from "./optionalPackages";
import { cancelQuantTask, type TaskProgress } from "./shared/tasks";
import "./optionalPackages.css";

interface ActiveInstall {
  handle: StartedOptionalInstall | null;
  progress: TaskProgress | null;
  cancelling: boolean;
}

function packageDetailText(item: OptionalPackageItem, active: ActiveInstall | undefined): string {
  if (active || item.status === "installing") {
    const stage = active?.progress?.stage ?? item.progress?.stage;
    return optionalPackageStageLabel(stage);
  }
  if (item.status === "user_overlay") {
    if (item.canUninstall && typeof item.installedBytes === "number") {
      return t("Provided by Extra packages (requirements.txt) · {size} cached in optional packages", {
        size: formatDiskBytes(item.installedBytes),
      });
    }
    return t("Provided by Extra packages (requirements.txt)");
  }
  if (item.status === "installed") {
    if (item.source === "ml_extras" && typeof item.installedBytes === "number") {
      return t("Installed · {size} on disk", { size: formatDiskBytes(item.installedBytes) });
    }
    return t("Installed in base environment");
  }
  return t("Not installed · ~{mb} MB download", { mb: item.estimatedDownloadMb });
}

export function OptionalPackagesSettings({ ctx }: { ctx: ModuleContext }) {
  const [status, setStatus] = useState<OptionalPackagesStatusResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [activeInstalls, setActiveInstalls] = useState<Partial<Record<OptionalPackageId, ActiveInstall>>>({});
  const [cancellingRemote, setCancellingRemote] = useState<Partial<Record<OptionalPackageId, boolean>>>({});
  const [uninstallingId, setUninstallingId] = useState<OptionalPackageId | null>(null);
  const mountedRef = useRef(true);
  const pendingInstallsRef = useRef<Set<OptionalPackageId>>(new Set());
  const reqSeq = useRef(0);

  const refresh = useCallback(async () => {
    const seq = ++reqSeq.current;
    try {
      const next = await fetchOptionalPackages(ctx);
      if (mountedRef.current && reqSeq.current === seq) {
        setStatus(next);
        setCancellingRemote(prev => {
          const stillInstalling = new Set(
            (next.packages ?? []).filter(pkg => pkg.status === "installing").map(pkg => pkg.id),
          );
          let changed = false;
          const updated: Partial<Record<OptionalPackageId, boolean>> = {};
          for (const [id, flag] of Object.entries(prev)) {
            if (flag && stillInstalling.has(id as OptionalPackageId)) {
              updated[id as OptionalPackageId] = true;
            } else if (flag) {
              changed = true;
            }
          }
          return changed ? updated : prev;
        });
      }
    } catch (reason) {
      if (mountedRef.current && reqSeq.current === seq) {
        setError(reason instanceof Error ? reason.message : String(reason));
      }
    }
  }, [ctx]);

  useEffect(() => {
    mountedRef.current = true;
    void refresh();
    return () => {
      mountedRef.current = false;
    };
  }, [refresh]);

  useEvent(ctx, "quant.optional_packages_changed", () => {
    void refresh();
  });

  const handleInstall = async (pkgId: OptionalPackageId) => {
    if (pendingInstallsRef.current.has(pkgId)) return;
    pendingInstallsRef.current.add(pkgId);
    setError(null);
    setActiveInstalls(prev => ({
      ...prev,
      [pkgId]: {
        handle: null,
        progress: { stage: "initializing", pct: null },
        cancelling: false,
      },
    }));
    try {
      const handle = await startOptionalPackageInstall(ctx, pkgId, {
        shouldStopPolling: () => !mountedRef.current,
        onProgress: progress => {
          if (!mountedRef.current) return;
          setActiveInstalls(prev => {
            const cur = prev[pkgId];
            if (!cur) return prev;
            return { ...prev, [pkgId]: { ...cur, progress } };
          });
        },
      });
      if (!mountedRef.current) {
        void handle.done.catch(() => {});
        return;
      }
      setActiveInstalls(prev => {
        const cur = prev[pkgId];
        return {
          ...prev,
          [pkgId]: {
            handle,
            progress: cur?.progress ?? null,
            cancelling: cur?.cancelling ?? false,
          },
        };
      });
      try {
        await handle.done;
      } catch (reason) {
        if (reason instanceof DOMException && reason.name === "AbortError") {
          return;
        }
        if (mountedRef.current) {
          setError(reason instanceof Error ? reason.message : String(reason));
        }
      }
    } catch (reason) {
      if (mountedRef.current) {
        setError(reason instanceof Error ? reason.message : String(reason));
      }
    } finally {
      pendingInstallsRef.current.delete(pkgId);
      if (mountedRef.current) {
        setActiveInstalls(prev => {
          if (!(pkgId in prev)) return prev;
          const next = { ...prev };
          delete next[pkgId];
          return next;
        });
        void refresh();
      }
    }
  };

  const handleCancel = (pkg: OptionalPackageItem) => {
    const current = activeInstalls[pkg.id];
    if (current?.handle) {
      if (current.cancelling) return;
      setActiveInstalls(prev => {
        const cur = prev[pkg.id];
        if (!cur) return prev;
        return { ...prev, [pkg.id]: { ...cur, cancelling: true } };
      });
      void current.handle.cancel().catch(reason => {
        if (!mountedRef.current) return;
        setError(reason instanceof Error ? reason.message : String(reason));
        setActiveInstalls(prev => {
          const cur = prev[pkg.id];
          if (!cur) return prev;
          return { ...prev, [pkg.id]: { ...cur, cancelling: false } };
        });
      });
      return;
    }
    const remoteTaskId = pkg.taskId;
    if (!remoteTaskId || cancellingRemote[pkg.id]) return;
    setCancellingRemote(prev => ({ ...prev, [pkg.id]: true }));
    void cancelQuantTask(ctx, remoteTaskId).then(
      () => {
        if (mountedRef.current) void refresh();
      },
      reason => {
        if (!mountedRef.current) return;
        setError(reason instanceof Error ? reason.message : String(reason));
        setCancellingRemote(prev => ({ ...prev, [pkg.id]: false }));
      },
    );
  };

  const handleUninstall = async (pkgId: OptionalPackageId) => {
    if (uninstallingId !== null) return;
    setUninstallingId(pkgId);
    setError(null);
    try {
      await uninstallOptionalPackage(ctx, pkgId);
      if (mountedRef.current) {
        await refresh();
      }
    } catch (reason) {
      if (mountedRef.current) {
        setError(reason instanceof Error ? reason.message : String(reason));
      }
    } finally {
      if (mountedRef.current) {
        setUninstallingId(null);
      }
    }
  };

  const packages = status?.packages ?? [];

  return (
    <TxSettingsPage
      lede={t("Install optional tabular ML packages on demand. LightGBM and linear models are built in.")}
    >
      <TxSettingsGroup
        title={t("Tabular ML packages")}
        detail={t("Downloaded once and stored locally for offline use. Removing a package frees disk space without affecting saved research.")}
      >
        {status === null ? (
          error !== null ? (
            <TxSettingsNote tone="error">{error}</TxSettingsNote>
          ) : (
            <div className="qx-opt-progress">
              <TxSkeleton width="60%" />
            </div>
          )
        ) : (
          packages.map(pkg => {
            const active = activeInstalls[pkg.id];
            const isInstalling = Boolean(active) || pkg.status === "installing";
            const canCancel = Boolean(active?.handle || pkg.taskId);
            const isCancelling = Boolean(active?.cancelling || cancellingRemote[pkg.id]);
            const rawPct = active?.progress?.pct ?? pkg.progress?.progress ?? null;
            const pctValue = typeof rawPct === "number" ? Math.round(rawPct * 100) : null;
            const stageLabel = optionalPackageStageLabel(active?.progress?.stage ?? pkg.progress?.stage);
            return (
              <Fragment key={pkg.id}>
                <TxRow
                  tone={pkg.error ? "failed" : "default"}
                  title={
                    <>
                      <span>{pkg.displayName}</span>
                      <span className="qx-opt-ver">{`v${pkg.version}`}</span>
                    </>
                  }
                  detail={packageDetailText(pkg, active)}
                >
                  {isInstalling ? (
                    <TxButton
                      size="sm"
                      disabled={!canCancel || isCancelling}
                      onClick={() => handleCancel(pkg)}
                    >
                      {isCancelling ? t("Cancelling") : t("Cancel")}
                    </TxButton>
                  ) : pkg.status === "not_installed" ? (
                    <TxButton
                      size="sm"
                      variant="primary"
                      onClick={() => void handleInstall(pkg.id)}
                    >
                      {t("Install")}
                    </TxButton>
                  ) : pkg.canUninstall ? (
                    <TxButton
                      size="sm"
                      variant="quiet"
                      loading={uninstallingId === pkg.id}
                      disabled={uninstallingId !== null}
                      onClick={() => void handleUninstall(pkg.id)}
                    >
                      {t("Uninstall")}
                    </TxButton>
                  ) : null}
                </TxRow>
                {isInstalling && (
                  <div className="qx-opt-progress">
                    <TxProgress value={pctValue} label={stageLabel} />
                  </div>
                )}
                {pkg.error && !isInstalling && (
                  <TxSettingsNote tone="error">{pkg.error}</TxSettingsNote>
                )}
              </Fragment>
            );
          })
        )}
        {error !== null && status !== null && <TxSettingsNote tone="error">{error}</TxSettingsNote>}
      </TxSettingsGroup>
    </TxSettingsPage>
  );
}
