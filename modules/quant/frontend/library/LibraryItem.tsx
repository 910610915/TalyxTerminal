/* Passive snapshot item detail pane: plain-text version selector, manual rerun v(N+1) / import new version,
   one-click downstream object creation, ref-protected deletion, and Overview / Values / Versions tabs. */
import { t } from "../i18n";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  TxButton,
  TxIcon,
  TxIconButton,
  TxMenu,
  TxSkeleton,
  useTxToast,
  type ModuleContext,
  type TxMenuItem,
} from "@talyx/sdk";
import { useEvent } from "../objects";
import { openRunInChart } from "../shared/openInChart";
import { mdy, nf } from "./format";
import type {
  DownstreamTarget,
  ImportKind,
  ItemDetail,
  LibraryApi,
  SnapshotKind,
  SnapshotRef,
  SnapshotVersion,
} from "./api";
import { KIND_LABEL } from "./LibraryTable";
import { ItemOverview } from "./ItemOverview";
import { ItemValues } from "./ItemValues";
import { ItemVersions } from "./ItemVersions";
import { ArchiveSheet } from "./ArchiveSheet";
import type { InitialImportTarget } from "./ImportWizard";

export type TabId = "overview" | "values" | "versions";

export interface Tab {
  id: TabId;
  label: string;
  count?: number;
}

export function tabsFor({ kind, versions }: { kind: SnapshotKind; versions: number }): Tab[] {
  return [
    { id: "overview", label: t("Overview") },
    { id: "values", label: kind === "allocation" ? t("Weights") : t("Values") },
    { id: "versions", label: t("Versions"), count: versions },
  ];
}

export interface DownstreamOption {
  id: string;
  label: string;
  target: DownstreamTarget;
}

/** One-click downstream object creation targets per snapshot kind. */
export function buildDownstreamOptions(kind: SnapshotKind, version: number): DownstreamOption[] {
  if (kind === "signal") {
    return [
      {
        id: "multi_factor",
        label: t("New multi-factor signal with v{version}", { version }),
        target: { kind: "signal", mode: "multi_factor" },
      },
      {
        id: "strategy",
        label: t("New strategy that reads v{version}", { version }),
        target: { kind: "strategy" },
      },
      {
        id: "notebook",
        label: t("Open v{version} in a notebook", { version }),
        target: { kind: "notebook" },
      },
    ];
  }
  if (kind === "strategy_returns") {
    return [
      {
        id: "allocation",
        label: t("New allocation with v{version}", { version }),
        target: { kind: "allocation" },
      },
      {
        id: "notebook",
        label: t("Open v{version} in a notebook", { version }),
        target: { kind: "notebook" },
      },
    ];
  }
  return [
    {
      id: "strategy",
      label: t("New strategy that rebalances to v{version}", { version }),
      target: { kind: "strategy" },
    },
    {
      id: "notebook",
      label: t("Open v{version} in a notebook", { version }),
      target: { kind: "notebook" },
    },
  ];
}

export interface ItemHandlers {
  onClose(): void;
  onFill(): void;
  filled: boolean;
  onTab(tab: TabId): void;
  onVersion(versionId: string): void;
  onCode(): void;
  codeOpen: boolean;
  onImportNewVersion(target: InitialImportTarget): void;
  onOpenObject(id: string): void;
  onOpenVersion(versionId: string): void;
  onOpenRun(runId: string, cell?: number): void;
  onItemDeleted(): void;
}

export function LibraryItem({
  ctx,
  api,
  itemId,
  versionId,
  tab,
  refresh,
  handlers,
}: {
  ctx: ModuleContext;
  api: LibraryApi;
  itemId: string;
  versionId: string | undefined;
  tab: TabId;
  refresh: number;
  handlers: ItemHandlers;
}) {
  const toast = useTxToast();
  const [detail, setDetail] = useState<ItemDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [tick, setTick] = useState(0);
  const [rerunning, setRerunning] = useState(false);
  const [rerunCancelled, setRerunCancelled] = useState(false);
  const rerunAbortRef = useRef<AbortController | null>(null);
  const [openingChart, setOpeningChart] = useState(false);
  const [switchingId, setSwitchingId] = useState<string | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<SnapshotVersion | null>(null);
  const workspaceId = ctx.workspace.identity.get()?.workspaceId ?? null;

  useEffect(() => {
    setRerunCancelled(false);
    return () => {
      rerunAbortRef.current?.abort();
      rerunAbortRef.current = null;
    };
  }, [itemId, versionId]);

  useEffect(() => {
    let live = true;
    setError(null);
    setDetail(prev => (prev && prev.item.itemId === itemId ? prev : null));
    void api.item(itemId, versionId ? { versionId } : {}).then(
      value => {
        if (live) {
          setDetail(value);
          setError(null);
        }
      },
      reason => {
        if (live) setError(reason instanceof Error ? reason.message : String(reason));
      },
    );
    return () => {
      live = false;
    };
  }, [api, itemId, versionId, refresh, tick]);

  useEvent(ctx, "quant.library_changed", () => setTick(v => v + 1));

  const version = useMemo<SnapshotVersion | null>(() => {
    if (!detail) return null;
    if (versionId) {
      return detail.selectedVersion?.versionId === versionId ? detail.selectedVersion : null;
    }
    return detail.selectedVersion;
  }, [detail, versionId]);

  if (error !== null) {
    return (
      <div className="lb-calm lb-block" role="alert">
        {error}
      </div>
    );
  }
  if (detail === null || detail.item.itemId !== itemId || version === null) {
    return (
      <div className="lb-skel" aria-busy="true">
        <TxSkeleton width="30%" />
        <TxSkeleton width="55%" />
        <TxSkeleton width="70%" />
      </div>
    );
  }

  const item = detail.item;
  const tabs = tabsFor({ kind: item.kind, versions: detail.versions.length });
  const currentTab: TabId = tabs.some(itemTab => itemTab.id === tab) ? tab : "overview";
  const isImport = version.sourceKind === "import";
  const canImportNewVersion = item.kind === "signal" || item.kind === "strategy_returns";

  const triggerRerun = () => {
    if (rerunning) return;
    rerunAbortRef.current?.abort();
    const controller = new AbortController();
    rerunAbortRef.current = controller;
    setRerunning(true);
    setRerunCancelled(false);
    void api
      .rerun(item.itemId, { baseVersionId: version.versionId, signal: controller.signal })
      .then(
        published => {
          if (rerunAbortRef.current === controller) {
            rerunAbortRef.current = null;
            setRerunning(false);
          }
          toast({
            title: t("Published {name} v{version}", { name: published.name, version: published.version }),
          });
          handlers.onVersion(published.versionId);
          setTick(v => v + 1);
        },
        reason => {
          if (rerunAbortRef.current === controller) {
            rerunAbortRef.current = null;
            setRerunning(false);
          }
          const isAborted = controller.signal.aborted
            || (reason instanceof DOMException && reason.name === "AbortError")
            || (reason instanceof Error && reason.name === "AbortError");
          if (isAborted) {
            setRerunCancelled(true);
            toast({
              title: t("Recalculation cancelled"),
              tone: "info",
            });
            return;
          }
          toast({
            title: reason instanceof Error ? reason.message : String(reason),
            tone: "failed",
          });
        },
      );
  };

  const cancelRerun = () => {
    rerunAbortRef.current?.abort();
  };

  const createDownstream = (target: DownstreamTarget) => {
    void api.createFrom(version.versionId, target).then(
      created => {
        toast({
          title: t("Created {name}", { name: created.name }),
          detail: t("{name} pinned at v{version}", { name: item.name, version: version.version }),
        });
        handlers.onOpenObject(created.objectId);
      },
      reason => {
        toast({
          title: reason instanceof Error ? reason.message : String(reason),
          tone: "failed",
        });
      },
    );
  };

  const switchOne = (ref: SnapshotRef, toVersionId: string) => {
    setSwitchingId(`${ref.versionId}:${ref.ownerId}`);
    void api.switchRefs(ref.versionId, toVersionId, [ref.ownerId]).then(
      res => {
        setSwitchingId(null);
        toast({
          title: t("Switched {count} reference(s)", { count: res.switchedCount }),
        });
        setTick(v => v + 1);
      },
      reason => {
        setSwitchingId(null);
        toast({
          title: reason instanceof Error ? reason.message : String(reason),
          tone: "failed",
        });
      },
    );
  };

  const switchAll = (fromVersionId: string, toVersionId: string) => {
    setSwitchingId(`all:${fromVersionId}`);
    void api.switchRefs(fromVersionId, toVersionId).then(
      res => {
        setSwitchingId(null);
        toast({
          title: t("Switched {count} reference(s)", { count: res.switchedCount }),
        });
        setTick(v => v + 1);
      },
      reason => {
        setSwitchingId(null);
        toast({
          title: reason instanceof Error ? reason.message : String(reason),
          tone: "failed",
        });
      },
    );
  };

  const canOpenChart = item.kind === "strategy_returns" && version.runAvailable && Boolean(version.runId);
  const openInChart = () => {
    if (!version.runId || openingChart) return;
    setOpeningChart(true);
    const cell = typeof version.meta.cell === "number" ? version.meta.cell : null;
    void openRunInChart(ctx, { runId: version.runId, cell }).then(
      () => { setOpeningChart(false); },
      reason => {
        setOpeningChart(false);
        toast({
          title: t("Could not open in Chart"),
          detail: reason instanceof Error ? reason.message : String(reason),
          tone: "failed",
        });
      },
    );
  };

  const moreMenu: TxMenuItem[] = [
    {
      id: "code",
      label: t("Frozen source & report"),
      icon: "code",
      onSelect: handlers.onCode,
    },
    {
      id: "notebook",
      label: t("Open in a notebook"),
      icon: "external",
      onSelect: () => createDownstream({ kind: "notebook" }),
    },
    {
      id: "delete",
      label: t("Delete v{version}", { version: version.version }),
      icon: "trash",
      tone: "danger",
      separated: true,
      onSelect: () => setDeleteTarget(version),
    },
  ];

  const metaParts: string[] = [
    KIND_LABEL[item.kind],
    t("{rows} rows", { rows: nf(version.rowCount, 0) }),
  ];
  if (version.currency) metaParts.push(version.currency);
  if (version.calendarId) metaParts.push(version.calendarId);
  if (version.netOfCost !== null) metaParts.push(version.netOfCost ? t("Net of cost") : t("Gross"));

  const deleteRefs = deleteTarget
    ? detail.refs.filter(ref => ref.versionId === deleteTarget.versionId)
    : [];

  return (
    <div className="lb-care">
      <div className="lb-chd">
        <div className="lb-t1">
          <h3 title={item.name}>{item.name}</h3>
          <div className="lb-t1-acts">
            {isImport ? (
              canImportNewVersion && (
                <TxButton
                  size="sm"
                  onClick={() =>
                    handlers.onImportNewVersion({
                      itemId: item.itemId,
                      name: item.name,
                      kind: item.kind as ImportKind,
                    })
                  }
                >
                  <TxIcon name="plus" />
                  {t("Import new version")}
                </TxButton>
              )
            ) : (
              <>
                <TxButton
                  size="sm"
                  loading={rerunning}
                  disabled={rerunning || !version.canRerun}
                  title={version.rerunReason ?? t("Recalculate this version without changing its consumers.")}
                  onClick={triggerRerun}
                >
                  <TxIcon name="refresh" />
                  {t("Update from v{version}", { version: version.version })}
                </TxButton>
                {rerunning && (
                  <TxButton
                    size="sm"
                    variant="quiet"
                    onClick={cancelRerun}
                  >
                    {t("Cancel")}
                  </TxButton>
                )}
                {rerunCancelled && !rerunning && (
                  <span className="lb-t3" role="status">{t("Recalculation cancelled")}</span>
                )}
              </>
            )}

            <TxMenu
              label={t("New from this")}
              align="end"
              items={buildDownstreamOptions(item.kind, version.version).map(opt => ({
                id: opt.id,
                label: opt.label,
                onSelect: () => createDownstream(opt.target),
              }))}
              trigger={
                <TxButton size="sm">
                  <TxIcon name="plus" />
                  {t("New from this")}
                </TxButton>
              }
            />

            {canOpenChart && (
              <TxButton
                size="sm"
                variant="quiet"
                disabled={openingChart}
                title={t("Open this strategy snapshot in Chart")}
                onClick={openInChart}
              >
                <TxIcon name="arrow-up-right" />
                {t("Open in Chart")}
              </TxButton>
            )}

            {version.runAvailable && version.runId && (
              <TxButton
                size="sm"
                variant="quiet"
                title={t("Back to the run it was published from")}
                onClick={() => handlers.onOpenRun(version.runId!, typeof version.meta.cell === "number" ? version.meta.cell : undefined)}
              >
                {t("Source run")}
              </TxButton>
            )}

            <TxMenu
              label={t("More")}
              align="end"
              items={moreMenu}
              trigger={<TxIconButton size="sm" label={t("More")} icon="more" />}
            />
          </div>
        </div>

        <div className="lb-t2r">
          <div className="lb-vlist" role="group" aria-label={t("Versions")}>
            {detail.versions.map(ver => {
              const selected = ver.versionId === version.versionId;
              const refsForVer = detail.refs.filter(r => r.versionId === ver.versionId).length;
              return (
                <TxButton
                  key={ver.versionId}
                  size="sm"
                  variant="quiet"
                  className="lb-vbtn"
                  data-on={selected ? "true" : undefined}
                  title={ver.legacyCalc
                    ? `${t("Published {publishedAt}", { publishedAt: mdy(ver.createdAt) })} · ${t("Produced by an earlier calculation engine; recompute to refresh.")}`
                    : t("Published {publishedAt}", { publishedAt: mdy(ver.createdAt) })}
                  onClick={() => handlers.onVersion(ver.versionId)}
                >
                  <span className="lb-num">{`v${ver.version}`}</span>
                  {ver.legacyCalc && <span className="lb-t3">{t("Legacy")}</span>}
                  {refsForVer > 0 && <span className="lb-t3">{`· ${refsForVer}`}</span>}
                </TxButton>
              );
            })}
          </div>
          <span className="lb-meta">{metaParts.join(" · ")}</span>
        </div>
      </div>

      <div className="lb-ctabs" role="tablist">
        {tabs.map(itemTab => (
          <TxButton
            key={itemTab.id}
            size="sm"
            variant="quiet"
            role="tab"
            aria-selected={itemTab.id === currentTab}
            className="lb-tab"
            data-selected={itemTab.id === currentTab ? "true" : undefined}
            onClick={() => handlers.onTab(itemTab.id)}
          >
            {itemTab.label}
            {itemTab.count !== undefined ? <span className="lb-tab-count lb-num">{itemTab.count}</span> : null}
          </TxButton>
        ))}
        <span className="lb-sp" />
        <TxIconButton
          size="sm"
          label={handlers.filled ? t("Show the list") : t("Fill with this item")}
          icon={handlers.filled ? "restore" : "maximize"}
          onClick={handlers.onFill}
        />
        <TxIconButton size="sm" label={t("Close (Esc)")} icon="close" onClick={handlers.onClose} />
      </div>

      <div className="lb-scroll">
        {currentTab === "overview" && (
          <ItemOverview
            detail={detail}
            version={version}
            workspaceId={workspaceId}
            switchingId={switchingId}
            onSwitchOne={switchOne}
            onSwitchAll={switchAll}
            onOpenObject={handlers.onOpenObject}
            onOpenRun={handlers.onOpenRun}
            onOpenCode={handlers.onCode}
          />
        )}
        {currentTab === "values" && <ItemValues key={version.versionId} api={api} version={version} />}
        {currentTab === "versions" && (
          <ItemVersions
            api={api}
            detail={detail}
            current={version}
            workspaceId={workspaceId}
            switchingId={switchingId}
            onSelect={handlers.onVersion}
            onSwitchOne={switchOne}
            onSwitchAll={switchAll}
            onDeleteVersion={ver => setDeleteTarget(ver)}
            onOpenObject={handlers.onOpenObject}
            onOpenCode={handlers.onCode}
          />
        )}
      </div>

      {deleteTarget && (
        <ArchiveSheet
          api={api}
          open
          name={item.name}
          version={deleteTarget}
          refs={deleteRefs}
          onClose={() => setDeleteTarget(null)}
          onOpenObject={handlers.onOpenObject}
          onDone={({ itemDeleted }) => {
            const removedVer = deleteTarget.version;
            setDeleteTarget(null);
            toast({
              title: t("Deleted {name} v{version}", { name: item.name, version: removedVer }),
            });
            if (itemDeleted) {
              handlers.onItemDeleted();
            } else {
              handlers.onVersion("");
              setTick(v => v + 1);
            }
          }}
        />
      )}
    </div>
  );
}
