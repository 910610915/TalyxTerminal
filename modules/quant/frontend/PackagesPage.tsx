/* Single-column Python 3.13 Packages page:
   displays host .venv (70 core packages) + isolated ctx.environments overlay status (`read_resources(part="packages")`),
   wires `install_packages` (`from_common_file` / `replace_requirements` / `add_requirements`) with task progress &
   `platform.tasks.cancel`, plus `Open common code` (`developer.projects.open`). */
import { t } from "./i18n";
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { TxButton, TxIcon, TxIconButton, TxInput, TxTable, TxTd, TxTh, type ModuleContext } from "@talyx/sdk";
import { createClient, type PackagesStatusResult } from "../public/ts/types";
import { openCommonCode, useEvent, type Api } from "./objects";
import { cancelQuantTask, waitQuantTask, type TaskProgress } from "./shared/tasks";
import { packageName, requirementProblem } from "./requirements";
import "./notebook.css";

const STAGE_LABEL: Record<string, string> = {
  resolving: t("Resolving overlay dependencies"),
  installing: t("Building isolated Python 3.13 overlay"),
  queued: t("Waiting"),
  preparing: t("Building isolated Python 3.13 overlay"),
};

export interface PackageRowState {
  spec: string;
  state: "installed" | "pending" | "removed";
}

export interface RunningKernelRow {
  objectId: string;
  name: string;
  state: string;
  stale?: boolean;
}

const LIVE_KERNEL_STATES = new Set(["idle", "busy", "starting", "preparing"]);

/** Build the single-column Python 3.13 package rows from `requested` and `installed` lists. */
export function buildPackageRows(requested: string[], installed: string[]): PackageRowState[] {
  const installedSet = new Set(installed);
  const requestedNames = new Set(requested.map(packageName));

  const rows: PackageRowState[] = requested.map(spec => ({
    spec,
    state: installedSet.has(spec) ? "installed" : "pending",
  }));
  for (const spec of installed) {
    if (!requestedNames.has(packageName(spec))) {
      rows.push({ spec, state: "removed" });
    }
  }
  return rows;
}

export function PackagesPage({
  ctx,
  api,
  title,
  onBack,
}: {
  ctx: ModuleContext;
  api: Api;
  title: ReactNode;
  onBack?: () => void;
}) {
  const quant = useMemo(() => createClient(ctx), [ctx]);
  const [status, setStatus] = useState<PackagesStatusResult | null>(null);
  const [text, setText] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [activeTaskId, setActiveTaskId] = useState<string | null>(null);
  const [progress, setProgress] = useState<TaskProgress | null>(null);
  const [cancelling, setCancelling] = useState(false);
  const [pathsOpen, setPathsOpen] = useState(false);
  const [packagesDirty, setPackagesDirty] = useState(false);
  const [runningKernels, setRunningKernels] = useState<RunningKernelRow[]>([]);
  const [restartingId, setRestartingId] = useState<string | null>(null);
  const generation = useRef(0);
  const kernelGen = useRef(0);
  const abortRef = useRef<AbortController | null>(null);

  const fail = (reason: unknown) => {
    if (reason instanceof DOMException && reason.name === "AbortError") return;
    setError(reason instanceof Error ? reason.message : String(reason));
  };

  const loadKernels = async (pkgStatus?: PackagesStatusResult | null) => {
    const req = ++kernelGen.current;
    const rawStale = (pkgStatus as (PackagesStatusResult & { staleKernels?: unknown }) | null | undefined)?.staleKernels;
    const byId = new Map<string, RunningKernelRow>();
    if (Array.isArray(rawStale)) {
      for (const item of rawStale) {
        if (!item || typeof item !== "object") continue;
        const rec = item as Record<string, unknown>;
        const objectId = String(rec.objectId ?? rec.id ?? "");
        if (!objectId) continue;
        byId.set(objectId, {
          objectId,
          name: String(rec.name ?? objectId),
          state: String(rec.state ?? "idle"),
          stale: true,
        });
      }
    }
    try {
      const listed = await api.list({ kind: "notebook", all: true });
      const checks = await Promise.all(
        listed.items.map(async item => {
          try {
            const info = (await quant.read_object({ objectId: item.id, part: "kernel" })) as Record<string, unknown>;
            const state = String(info.state ?? "stopped");
            if (LIVE_KERNEL_STATES.has(state)) {
              return { objectId: item.id, name: item.name, state } as RunningKernelRow;
            }
          } catch (reason) {
            // Skip notebooks whose kernel info cannot be read while recording the diagnostic.
            console.warn(`Reading kernel status for notebook ${item.id} failed:`, reason);
          }
          return null;
        }),
      );
      for (const row of checks) {
        if (!row) continue;
        const prev = byId.get(row.objectId);
        byId.set(row.objectId, { ...row, stale: prev?.stale ?? false });
      }
    } catch (reason) {
      // Keep staleKernels reported by packages status if listing notebooks fails.
      console.warn("Listing notebook kernels failed:", reason);
    }
    if (kernelGen.current === req) setRunningKernels([...byId.values()]);
  };

  const load = async () => {
    const request = ++generation.current;
    const res = (await quant.read_resources({ part: "packages" })) as unknown as PackagesStatusResult;
    if (generation.current === request) {
      setStatus(res);
      void loadKernels(res);
    }
  };

  useEffect(() => {
    void load().catch(fail);
    return () => {
      abortRef.current?.abort();
    };
  }, [quant]);

  useEvent(ctx, "quant.packages_changed", () => {
    setPackagesDirty(true);
    void load().catch(fail);
  });

  const restartKernel = async (objectId: string) => {
    if (restartingId) return;
    setRestartingId(objectId);
    setError(null);
    try {
      await quant.control_notebook_kernel({ objectId, op: "restart" });
      setRunningKernels(prev => prev.filter(item => item.objectId !== objectId));
    } catch (reason) {
      fail(reason);
    } finally {
      setRestartingId(null);
    }
  };

  const runInstall = async (
    mode: "from_common_file" | "replace_requirements" | "add_requirements",
    requirements?: string[],
    onAccepted?: () => void,
  ) => {
    setError(null);
    setCancelling(false);
    setProgress(null);
    const controller = new AbortController();
    abortRef.current = controller;
    try {
      const ref = await quant.install_packages({
        mode,
        ...(requirements !== undefined ? { requirements } : {}),
      });
      onAccepted?.();
      setActiveTaskId(ref.taskId);
      const updated = await waitQuantTask<PackagesStatusResult>(ctx, ref, {
        signal: controller.signal,
        onProgress: p => setProgress(p),
      });
      generation.current++;
      setStatus(updated);
      setPackagesDirty(true);
      void loadKernels(updated);
      setActiveTaskId(null);
      setProgress(null);
    } catch (reason) {
      setActiveTaskId(null);
      setProgress(null);
      fail(reason);
      void load().catch(fail);
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      setCancelling(false);
    }
  };

  const cancelInstall = () => {
    if (!activeTaskId || cancelling) return;
    setCancelling(true);
    void cancelQuantTask(ctx, activeTaskId).catch(reason => { setCancelling(false); fail(reason); });
  };

  const requested = status?.requested ?? [];
  const installed = status?.installed ?? [];
  const rows = useMemo(() => buildPackageRows(requested, installed), [requested, installed]);
  const running = activeTaskId !== null || Boolean(status?.installing);
  const hasPending = rows.some(row => row.state !== "installed");

  const add = () => {
    if (!status || running) return;
    const found = requirementProblem(text, requested);
    setProblem(found);
    if (found !== null) return;
    const spec = text.trim();
    void runInstall("add_requirements", [spec], () => setText(""));
  };

  const remove = (spec: string) => {
    if (!status || running) return;
    const target = packageName(spec);
    const remaining = requested.filter(item => packageName(item) !== target);
    void runInstall("replace_requirements", remaining);
  };

  if (status === null) {
    return (
      <div className="qx-page">
        <header className="tx-panelhead qx-bar qx-pk-bar">{title}</header>
        {error !== null ? (
          <div className="qx-page-error" role="alert">
            <span>{error}</span>
          </div>
        ) : (
          <p className="qx-muted qx-pad">{t("Loading packages…")}</p>
        )}
      </div>
    );
  }

  const stageText = progress?.stage ? STAGE_LABEL[progress.stage] ?? progress.stage : t("Installing");
  const pctText = typeof progress?.pct === "number" ? ` · ${Math.round(progress.pct * 100)}%` : "";

  return (
    <div className="qx-page">
      <header className="tx-panelhead qx-bar qx-pk-bar">
        {title}
        <span className="tx-spacer" />
        <TxButton size="sm" variant="quiet" onClick={() => void openCommonCode(ctx, api).catch(fail)}>
          <TxIcon name="folder" />
          {t("Open common code")}
        </TxButton>
        {onBack !== undefined && (
          <TxButton size="sm" variant="quiet" onClick={onBack}>
            {t("Back")}
          </TxButton>
        )}
        {running ? (
          <TxButton size="sm" disabled={!activeTaskId || cancelling} onClick={cancelInstall}>
            <span className="qx-spin" />
            {cancelling ? t("Cancelling") : t("Cancel")}
          </TxButton>
        ) : (
          <TxButton
            size="sm"
            variant={hasPending ? "primary" : "default"}
            onClick={() => void runInstall("from_common_file")}
          >
            <TxIcon name="download" />
            {t("Sync requirements.txt")}
          </TxButton>
        )}
      </header>

      {error !== null && (
        <div className="qx-page-error" role="alert">
          <span>{error}</span>
          <TxButton size="sm" variant="quiet" onClick={() => setError(null)}>
            {t("Dismiss")}
          </TxButton>
        </div>
      )}

      <div className="qx-pk">
        <section className="qx-pk-envcard" aria-label={t("Python 3.13 environment")}>
          <dl className="qx-pk-kv">
            <dt>{t("Runtime")}</dt>
            <dd className="qx-pk-mono">{t("Python {version}", { version: status.pythonVersion })}</dd>
            <dt>{t("Environment")}</dt>
            <dd>
              {status.mode === "overlay"
                ? t("Isolated Python 3.13 overlay (host .venv untouched)")
                : t("Host Python 3.13 (.venv · 70 core packages)")}
            </dd>
          </dl>
          <div className="qx-pk-details-toggle">
            <TxButton size="sm" variant="quiet" aria-expanded={pathsOpen} onClick={() => setPathsOpen(open => !open)}>
              <TxIcon name={pathsOpen ? "chevron-down" : "chevron"} />
              {t("Environment paths")}
            </TxButton>
          </div>
          {pathsOpen && (
            <dl className="qx-pk-kv qx-pk-details">
              <dt>{t("Requirements file")}</dt>
              <dd className="qx-pk-mono">{status.requirementsPath}</dd>
              <dt>{t("Interpreter")}</dt>
              <dd className="qx-pk-mono">{status.interpreterPath}</dd>
              {status.environmentPath && (
                <>
                  <dt>{t("Overlay path")}</dt>
                  <dd className="qx-pk-mono">{status.environmentPath}</dd>
                </>
              )}
            </dl>
          )}
        </section>

        {runningKernels.length > 0 && (packagesDirty || runningKernels.some(k => k.stale)) && (
          <section className="qx-pk-kernels" aria-label={t("Running kernels needing restart")} role="status">
            <div className="qx-pk-kernels-head">
              <h3 className="qx-pk-heading">{t("Running kernels needing restart")}</h3>
              <span className="qx-muted">{t("Restart running notebook kernels so they load the updated packages.")}</span>
            </div>
            <ul className="qx-pk-kernel-list">
              {runningKernels.map(kernel => (
                <li key={kernel.objectId} className="qx-pk-kernel-row">
                  <span className="qx-pk-kernel-name">{kernel.name}</span>
                  <span className="qx-muted">{kernel.state === "busy" ? t("Busy") : t("Running")}</span>
                  <span className="tx-spacer" />
                  <TxButton
                    size="sm"
                    variant="quiet"
                    loading={restartingId === kernel.objectId}
                    disabled={restartingId !== null}
                    onClick={() => void restartKernel(kernel.objectId)}
                  >
                    {t("Restart kernel")}
                  </TxButton>
                </li>
              ))}
            </ul>
          </section>
        )}

        {running && (
          <div className="qx-pk-progress" role="status">
            <span className="qx-spin" />
            <span>{`${stageText}${pctText}`}</span>
          </div>
        )}

        <section className="qx-pk-list" aria-label={t("Extra packages")}>
          <h3 className="qx-pk-heading">{t("Extra packages")}</h3>
          {rows.length === 0 ? (
            <p className="qx-pk-empty">
              {t(
                "No extra packages added. The Python 3.13 base environment includes core packages (pandas, numpy, scipy, statsmodels, scikit-learn, lightgbm, skfolio, cvxpy, and more). Optional ML models (XGBoost, CatBoost) can be installed in Settings › Quant › Optional packages; extra packages such as torch install into an isolated overlay without modifying host .venv.",
              )}
            </p>
          ) : (
            <div className="qx-pk-tblwrap">
              <TxTable className="qx-pk-table">
                <thead>
                  <tr>
                    <TxTh>{t("Package")}</TxTh>
                    <TxTh>{t("Python 3.13")}</TxTh>
                    <TxTh align="right" />
                  </tr>
                </thead>
                <tbody>
                  {rows.map(row => (
                    <tr key={row.spec} className={row.state === "removed" ? "qx-pk-removed" : undefined}>
                      <TxTd className="qx-pk-name">{row.spec}</TxTd>
                      <TxTd>
                        {row.state === "installed" ? (
                          <span className="qx-pk-state" data-state="ok">
                            {t("Installed")}
                          </span>
                        ) : row.state === "pending" ? (
                          <span className="qx-pk-state" data-state="pending">
                            {t("Pending sync")}
                          </span>
                        ) : (
                          <span className="qx-pk-state">{t("Removed · sync to uninstall")}</span>
                        )}
                      </TxTd>
                      <TxTd align="right">
                        {!running && row.state !== "removed" && (
                          <TxIconButton
                            size="sm"
                            icon="trash"
                            label={t("Remove {requirement}", { requirement: row.spec })}
                            onClick={() => remove(row.spec)}
                          />
                        )}
                      </TxTd>
                    </tr>
                  ))}
                </tbody>
              </TxTable>
            </div>
          )}

          {!running && (
            <form
              className="qx-pk-add"
              onSubmit={event => {
                event.preventDefault();
                add();
              }}
            >
              <TxInput
                aria-label={t("Package")}
                placeholder={t("torch, pandas-ta, or ta>=0.11")}
                value={text}
                aria-invalid={problem !== null || undefined}
                onChange={event => {
                  setText(event.target.value);
                  setProblem(null);
                }}
              />
              <TxButton type="submit">
                <TxIcon name="plus" />
                {t("Add & install")}
              </TxButton>
              {problem !== null && <span className="qx-error">{problem}</span>}
            </form>
          )}
        </section>
      </div>
    </div>
  );
}
