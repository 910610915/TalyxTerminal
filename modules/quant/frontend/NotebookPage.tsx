import { usePanelBack } from "@talyx/sdk";
import { t } from "./i18n";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { TxButton, TxIcon, type ModuleContext, type TxMenuItem } from "@talyx/sdk";
import { openCommonCode, type Api, type ObjectDetail } from "./objects";
import type { PanelHost } from "./QuantShell";
import { ExtractSheet } from "./notebook/ExtractSheet";
import { Rail, SidePanel, type Side } from "./notebook/SidePanel";
import { RunBand } from "./notebook/RunBand";
import { OpenRunContext, RunStateContext } from "./notebook/openRun";
import { Toolbar } from "./notebook/Toolbar";
import { kernelLabel } from "./notebook/kernelLabel";
import { NotebookCell } from "./notebook/NotebookCell";
import { KernelConfirmDialog, NotebookHeader, NotebookNotices } from "./notebook/NotebookBanners";
import { useNotebookSession, useSourceRunInfo } from "./notebook/useNotebookSession";
import "./notebook.css";
import "./notebook/notebook.css";

export { kernelLabel };

const notebookScroll = new Map<string, number>();

/** Single-environment Python 3.13 Jupyter-style notebook page. */
export function NotebookPage({
  ctx,
  host,
  api,
  detail,
  title,
  menu,
  panelKey,
  onPackages,
  onOpenObject,
}: {
  ctx: ModuleContext;
  host: PanelHost;
  api: Api;
  detail: ObjectDetail;
  title: ReactNode;
  menu: TxMenuItem[];
  panelKey: string;
  onPackages(): void;
  onOpenObject(objectId: string, runId?: string, cell?: number): void;
}) {
  const sourceRunId = detail.settings.fromRun?.runId;
  const sourceCell = detail.settings.fromRun?.cell;
  const { runGone, resolvedFrom } = useSourceRunInfo(api, sourceRunId, sourceCell);
  const session = useNotebookSession({ ctx, host, detail, panelKey, onPackages });
  const { doc, docRef, controls, error, fail } = session;

  const [side, setSide] = useState<Side>(() => (sourceRunId ? "lib" : "vars"));
  usePanelBack(ctx, () => {
    if (side === "vars" && doc?.opened) session.closeVariable();
    else if (side === "lib" && !sourceRunId) setSide("vars");
    else return false;
    return true;
  }, "detail");
  const [confirmOp, setConfirmOp] = useState<"restart" | "stop" | null>(null);

  const scrollRef = useRef<HTMLDivElement>(null);
  const scrollKey = `${panelKey}:${detail.id}`;
  const restoredScroll = useRef<string | null>(null);
  useEffect(() => {
    if (doc === null || restoredScroll.current === scrollKey) return;
    const saved = notebookScroll.get(scrollKey);
    restoredScroll.current = scrollKey;
    if (saved === undefined || saved <= 0) return;
    const raf = requestAnimationFrame(() => {
      if (scrollRef.current) scrollRef.current.scrollTop = saved;
    });
    return () => cancelAnimationFrame(raf);
  }, [doc !== null, scrollKey]);

  const waiting = doc !== null && ["none", "preparing", "starting", "restarting"].includes(doc.kernel.state);
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!waiting) return;
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [waiting]);

  useEffect(() => {
    const current = docRef.current;
    if (session.autoRan.current || current === null || !current.connected || current.kernel.state !== "idle") return;
    if (!sourceRunId || !current.autoRunCellId || current.dirty) return;
    const first = current.cells.find(cell => cell.id === current.autoRunCellId);
    if (first === undefined || first.type !== "code" || first.executionCount !== null || first.outputs.length > 0 || !first.source.trim()) return;
    session.autoRan.current = true;
    session.runCells([first.id]);
  }, [doc?.connected, doc?.kernel.state, sourceRunId]);

  const readRun = useCallback(
    (runId: string) => api.run(runId).then(found => ({ state: found.state as string, objectId: found.objectId })),
    [api],
  );

  if (doc === null || !controls) {
    return (
      <div className="qx-page">
        <div className="qx-bar">{title}</div>
        {error !== null ? (
          <div className="qx-page-error" role="alert">
            <span>{error}</span>
          </div>
        ) : (
          <p className="qx-muted qx-pad">{t("Opening notebook…")}</p>
        )}
      </div>
    );
  }

  const { busy, canRun } = controls;
  const kernel = kernelLabel(doc, now, busy);

  return (
    <OpenRunContext.Provider value={onOpenObject}>
      <RunStateContext.Provider value={readRun}>
        <div className="qx-page">
          <NotebookHeader
            title={title}
            doc={doc}
            saving={session.saving}
            menu={menu}
            onSave={() => void session.save()}
            onClearAll={() =>
              session.change(current => ({
                ...current,
                dirty: true,
                cells: current.cells.map(cell => ({ ...cell, outputs: [], executionCount: null, note: null })),
              }))
            }
            onOpenCommonCode={() => void openCommonCode(ctx, api).catch(fail)}
            onOpenInDeveloper={() =>
              void ctx.platform.panels.openTarget({ module: "developer", panelType: "main", objectId: `file:${detail.entryUri}` }).catch(fail)
            }
          />

          <Toolbar
            status={
              <span className="qx-nb-kernel" data-state={kernel.tone} title={kernel.text}>
                {(kernel.tone === "wait" || kernel.tone === "busy") && <span className="qx-spin" />}
                <span>{kernel.text}</span>
              </span>
            }
            {...controls}
            selected={session.ticked.length}
            extracting={session.extractMode}
            onRunAll={session.runAll}
            onInterrupt={session.interruptKernel}
            onRestart={() => setConfirmOp("restart")}
            onStop={() => setConfirmOp("stop")}
            onAdd={type => session.insertAfter(null, type)}
            onStartExtract={() => session.setExtractMode(true)}
            onExtract={() => session.openExtract()}
            onClear={() => {
              session.setTicked([]);
              session.setExtractMode(false);
            }}
          />

          {resolvedFrom !== null && (
            <RunBand
              from={{ ...resolvedFrom, deleted: runGone || resolvedFrom.deleted }}
              onOpen={() => {
                if (resolvedFrom.runId) onOpenObject(resolvedFrom.objectId ?? "", resolvedFrom.runId, sourceCell ?? undefined);
              }}
            />
          )}

          <NotebookNotices
            doc={doc}
            packagesChanged={session.packagesChanged}
            canRun={canRun}
            busy={busy}
            saving={session.saving}
            error={error}
            onRestart={() => setConfirmOp("restart")}
            onReload={() => void session.reload(true).catch(fail)}
            onExportDraft={session.exportDraft}
            onDismissError={() => session.setError(null)}
          />

          <div className="qv-body">
            <div
              ref={scrollRef}
              className="qx-nb"
              role="list"
              aria-label={t("Cells")}
              onScroll={event => notebookScroll.set(scrollKey, event.currentTarget.scrollTop)}
            >
              {doc.cells.map(cell => (
                <NotebookCell
                  key={cell.id}
                  ctx={ctx}
                  canRun={canRun}
                  cell={cell}
                  active={cell.id === session.active}
                  actions={session.stable}
                  ticked={session.ticked.includes(cell.id)}
                  ticking={session.extractMode || session.ticked.length > 0}
                  input={doc.inputs[cell.id]}
                  answer={session.answers[cell.id]}
                  focusRequestId={session.focus !== null && session.focus.cell === cell.id ? session.focus.id : undefined}
                />
              ))}
              <div className="qx-nb-add">
                <TxButton size="sm" variant="quiet" onClick={() => session.insertAfter(null, "code")}>
                  <TxIcon name="plus" />
                  {t("Code")}
                </TxButton>
                <TxButton size="sm" variant="quiet" onClick={() => session.insertAfter(null, "markdown")}>
                  <TxIcon name="plus" />
                  {t("Text")}
                </TxButton>
              </div>
            </div>

            {side !== null && (
              <SidePanel
                side={side}
                variables={doc.variables}
                loaded={doc.loaded}
                opened={doc.opened}
                library={session.library}
                onInsert={session.insertLine}
                onOpenVariable={session.openVariable}
                onCloseVariable={session.closeVariable}
                kernelLine={[
                  doc.startedAt === null
                    ? ""
                    : t("Started {time} UTC", { time: new Date(doc.startedAt).toISOString().slice(11, 16) }),
                  doc.memory === null ? "" : t("{memory} GB in use", { memory: (doc.memory / 1024 ** 3).toFixed(1) }),
                ]
                  .filter(Boolean)
                  .join(" · ")}
              />
            )}
            <Rail side={side} onSide={setSide} />
          </div>

          {session.extract !== null && (
            <ExtractSheet
              open
              count={session.ticked.length}
              total={doc.cells.filter(cell => cell.type === "code").length}
              kind={session.extract.kind}
              preview={session.extract.preview}
              failure={session.extract.failure}
              busy={Boolean(session.extract.busy)}
              onKind={kind => session.openExtract(kind)}
              onClose={() => {
                session.extractSeq.current += 1;
                session.setExtract(null);
              }}
              onCreate={name => {
                const currentExtract = session.extract;
                if (!currentExtract || currentExtract.busy || !currentExtract.preview || docRef.current?.dirty) return;
                session.setExtract(current => (current === null ? null : { ...current, busy: true, failure: null }));
                void session.nb.createFromNotebook(detail.id, session.ticked, currentExtract.preview, name).then(
                  made => {
                    session.setExtract(null);
                    session.setTicked([]);
                    session.setExtractMode(false);
                    onOpenObject(made.objectId);
                  },
                  reason =>
                    session.setExtract(current =>
                      current === null
                        ? null
                        : { ...current, busy: false, failure: reason instanceof Error ? reason.message : String(reason) },
                    ),
                );
              }}
            />
          )}

          <KernelConfirmDialog
            op={confirmOp}
            onClose={() => setConfirmOp(null)}
            onConfirm={op => {
              setConfirmOp(null);
              void session.controlKernel(op).catch(fail);
            }}
          />
        </div>
      </RunStateContext.Provider>
    </OpenRunContext.Provider>
  );
}
