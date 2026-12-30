/* Market Data panel · Sources tab orchestrator: 5 collapsible source categories, Enable/Disable switches,
   selection pinning across refreshes, right-hand detail pane, and delete-local-data confirmation dialog. */
import { useContext, useEffect, useMemo, useState, type MutableRefObject } from "react";
import { ModuleContextProvider, TxButton, TxDialog, TxEmpty, TxSwitch, TxTooltip } from "@talyx/sdk";
import { createClient, type ContractTypes } from "../../public/ts/types";
import { t } from "../i18n";
import { errorText, marketCall, panelCall } from "../panel/data";
import type { LiveSourceRow } from "./dataPanelShared";
import { DataSourceDetailPane } from "./DataSourceDetailPane";
import {
  DEFAULT_COLLAPSED_CATEGORIES,
  formatSourceGivesSummary,
  groupSourcesByCategory,
  sourceCategoryOf,
  terminalStatusOf,
} from "./dataSourcesModel";
import { num } from "./format";
import { QuoteTable, type Column } from "./QuoteTable";
import { isEnabledSourceBroken, isSourceBroken, resolveSelectedSourceId } from "./sourceHealth";

export {
  buildSourceConfigurePayload,
  buildSourceGivesRows,
  canApplyMt5Timezone,
  DEFAULT_COLLAPSED_CATEGORIES,
  formatSourceGivesSummary,
  groupSourcesByCategory,
  isSecretFieldConfigured,
  mt5TerminalOptionLabel,
  parseMt5TimezoneRule,
  shouldShowUsagePriority,
  SOURCE_CATEGORY_ORDER,
  sourceCategoryLabel,
  sourceCategoryOf,
  sourceDetailNote,
  sourceSettingsResetKey,
  terminalStatusOf,
  visibleSourceSettings,
} from "./dataSourcesModel";

export function DataSourcesTab({
  sources,
  loaded,
  loadError,
  initialSourceId,
  narrow,
  compact = false,
  active = true,
  onRefresh,
  onEscapeRef,
}: {
  sources: LiveSourceRow[];
  loaded: boolean;
  loadError: string | null;
  initialSourceId?: string | null;
  narrow: boolean;
  compact?: boolean;
  active?: boolean;
  onRefresh: () => void;
  onEscapeRef: MutableRefObject<(() => boolean) | null>;
}) {
  const ctx = useContext(ModuleContextProvider)!;
  const [chosenId, setChosenId] = useState<string | null>(initialSourceId ?? null);
  const [drawerOpen, setDrawerOpen] = useState<boolean>(Boolean(initialSourceId));
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [launchingSourceId, setLaunchingSourceId] = useState<string | null>(null);
  const [installingMt5Bridge, setInstallingMt5Bridge] = useState(false);
  const [confirmDeleteSource, setConfirmDeleteSource] = useState<LiveSourceRow | null>(null);
  const [closedGroups, setClosedGroups] = useState<Set<string>>(() => new Set(DEFAULT_COLLAPSED_CATEGORIES));

  const sourceGroups = useMemo(() => groupSourcesByCategory(sources), [sources]);

  useEffect(() => {
    if (initialSourceId) {
      setChosenId(initialSourceId);
      setDrawerOpen(true);
      const target = sources.find(x => x.source.sourceId === initialSourceId);
      if (target) {
        const cat = sourceCategoryOf(target);
        setClosedGroups(prev => {
          if (!prev.has(cat)) return prev;
          const next = new Set(prev);
          next.delete(cat);
          return next;
        });
      }
    }
  }, [initialSourceId, sources]);

  // Auto-expand any category containing a failing enabled source so issues are immediately visible.
  useEffect(() => {
    const brokenCats = new Set<string>();
    for (const x of sources) {
      if (isEnabledSourceBroken(x)) brokenCats.add(sourceCategoryOf(x));
    }
    if (brokenCats.size === 0) return;
    setClosedGroups(prev => {
      let changed = false;
      const next = new Set(prev);
      for (const cat of brokenCats) {
        if (next.delete(cat)) changed = true;
      }
      return changed ? next : prev;
    });
  }, [sources]);

  const toggleGroup = (groupKey: string) => {
    setClosedGroups(prev => {
      const next = new Set(prev);
      if (next.has(groupKey)) next.delete(groupKey);
      else next.add(groupKey);
      return next;
    });
  };

  // Pin an explicit chosenId once sources load in wide mode so subsequent status re-sorting never jumps back to index 0.
  useEffect(() => {
    if (sources.length === 0) return;
    setChosenId(prev => resolveSelectedSourceId(sources, prev, initialSourceId, !narrow));
  }, [sources, initialSourceId, narrow]);

  // Collapse drawer automatically when resizing into narrow mode so the table is never occluded by default.
  useEffect(() => {
    if (narrow && !initialSourceId) setDrawerOpen(false);
  }, [narrow, initialSourceId]);

  useEffect(() => {
    if (!active) return;
    onEscapeRef.current = () => {
      if (narrow && drawerOpen) {
        setDrawerOpen(false);
        return true;
      }
      return false;
    };
    return () => { onEscapeRef.current = null; };
  }, [active, narrow, drawerOpen, onEscapeRef]);

  const effectiveId = resolveSelectedSourceId(sources, chosenId, null, !narrow);
  const s = effectiveId ? sources.find(x => x.source.sourceId === effectiveId) ?? null : null;
  const showSide = !narrow || (drawerOpen && Boolean(s));

  useEffect(() => { setProblem(null); }, [s?.source.sourceId]);

  const writeSource = async (operation: ContractTypes["write_source"]["input"]["operation"]): Promise<boolean> => {
    if (s) setChosenId(s.source.sourceId);
    setBusy(true); setProblem(null);
    try {
      await marketCall(ctx, "write_source", { operation });
      onRefresh();
      return true;
    } catch (err) {
      setProblem(errorText(err));
      return false;
    } finally {
      setBusy(false);
    }
  };

  const launchSource = async (sourceId: string) => {
    setChosenId(sourceId);
    setLaunchingSourceId(sourceId); setProblem(null);
    try {
      await createClient(ctx).launch_source({ source: sourceId });
      window.setTimeout(onRefresh, 1500);
    } catch (err) {
      setProblem(errorText(err));
    } finally {
      setLaunchingSourceId(null);
    }
  };

  const installMt5Bridge = async (terminalPath?: string | null) => {
    setChosenId("mt5");
    setInstallingMt5Bridge(true); setProblem(null);
    try {
      await createClient(ctx).install_mt5_bridge(terminalPath ? { terminalPath } : {});
      onRefresh();
    } catch (err) {
      setProblem(errorText(err));
    } finally {
      setInstallingMt5Bridge(false);
    }
  };

  const configureSource = async (settings: Record<string, string | number | boolean | null>): Promise<boolean> => {
    if (!s || Object.keys(settings).length === 0) return false;
    setChosenId(s.source.sourceId);
    setBusy(true); setProblem(null);
    try {
      await panelCall(ctx, "configure", { source: s.source.sourceId, settings });
      onRefresh();
      return true;
    } catch (err) {
      setProblem(errorText(err));
      return false;
    } finally {
      setBusy(false);
    }
  };

  const clearSecretField = async (fieldName: string) => {
    if (!s) return;
    await configureSource({ [fieldName]: null });
  };

  const deleteSourceData = async (sourceId: string) => {
    setChosenId(sourceId);
    setBusy(true); setProblem(null);
    try {
      await panelCall(ctx, "delete_source_data", { source: sourceId });
      setConfirmDeleteSource(null);
      onRefresh();
    } catch (err) {
      setProblem(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const stateCell = (x: LiveSourceRow) => {
    const term = terminalStatusOf(x);
    if (term) {
      if (launchingSourceId === x.source.sourceId) return <span className="q3t">{t("Connecting")}</span>;
      if (!term.running) return <span className="q3t">{t("Not running")}</span>;
      if (term.bridge?.mode === "service") {
        if (term.bridge.needsUpdate) return <span className="mkb-fixing">{t("Plugin update")}</span>;
        if (!term.bridge.installed) return <span className="mkb-fixing">{t("Plugin required")}</span>;
        if (!term.bridge.running) return <span className="q3t">{t("Plugin off")}</span>;
      }
      if (term.earliest1mMonth) {
        return <TxTooltip label={t("The terminal gives at most {max} bars a chart (Tools › Options › Charts › Max bars in chart), so 1-minute bars reach back to {month}. Set it to Unlimited to get earlier ones.", { max: num(term.maxbars ?? 100000, 0), month: term.earliest1mMonth })}>
          <span className="q3t mkb-dp-limit">{t("Bars from {month}", { month: term.earliest1mMonth })}</span>
        </TxTooltip>;
      }
      return <span className="q3t">{term.server || t("Connected")}</span>;
    }
    if (!x.enabled) return null;
    if (isSourceBroken(x)) return <span className="mkb-fixing">{t("Failed")}</span>;
    if (x.lastTest?.tests?.length) return <span className="q3t">{t("OK")}</span>;
    return <span className="q3t">{t("Not tested")}</span>;
  };

  const enabledCell = (x: LiveSourceRow) => (
    <span onClick={event => event.stopPropagation()}>
      <TxSwitch
        hideLabel
        label={t("Enable {source}", { source: t(x.source.name) })}
        checked={x.enabled}
        disabled={busy}
        onCheckedChange={next => {
          if (busy) return;
          void writeSource({ op: next ? "enable" : "disable", source: x.source.sourceId });
        }}
      />
    </span>
  );

  const columns: Column<LiveSourceRow>[] = [
    {
      key: "name", label: t("Source"), w: compact ? 0 : (narrow ? 188 : 228),
      cell: x => (
        <span title={t(x.source.name)}>
          {t(x.source.name)}
          {!narrow && x.usageBilled && x.enabled && <span className="q3t"> · {t("Usage-billed")}</span>}
        </span>
      ),
      cls: "k",
    },
    { key: "enabled", label: t("Enabled"), w: compact ? 64 : 72, cell: enabledCell, cls: "txt", thCls: "txt" },
    ...(compact ? [] : [{
      key: "gives", label: t("Gives"), w: 0,
      cell: (x: LiveSourceRow) => { const text = formatSourceGivesSummary(x); return <span title={text}>{text}</span>; },
      cls: "txt", thCls: "txt",
    }]),
    {
      key: "key", label: t("Key"), w: compact ? 102 : (narrow ? 112 : 112),
      cell: x => {
        const text = x.credentials === "none" ? t("None needed") : x.keyConfigured ? t("Set") : t("Not set");
        return <span title={text}>{text}</span>;
      },
      cls: x => x.credentials === "none" ? "txt q3t" : "txt", thCls: "txt",
    },
    ...(narrow ? [] : [{ key: "series", label: t("In use by"), w: 76, numeric: true, cell: (x: LiveSourceRow) => x.held ? num(x.held, 0) : "–", cls: "q" }]),
    ...(compact ? [] : [{ key: "state", label: "", w: narrow ? 104 : 116, cell: stateCell, cls: "txt", thCls: "txt" }]),
  ];

  const inplaceDetail = narrow && showSide;
  const showDetailProblem = showSide && Boolean(s);

  return <div className="mkb-dp" data-compact={compact ? "true" : undefined}>
    <div className="mkb-dp-main" hidden={inplaceDetail}>
      {problem && !showDetailProblem && <div className="mkb-fail"><span className="mkb-fixing">{problem}</span></div>}
      {!loaded && sources.length === 0 ? (
        <div className="mkb-dp-loading"><TxEmpty title={t("Loading…")} /></div>
      ) : loadError && sources.length === 0 ? (
        <div className="mkb-dp-loading">
          <TxEmpty title={t("Couldn't load")} text={loadError}
            action={<TxButton size="sm" onClick={onRefresh}><span>{t("Retry")}</span></TxButton>} />
        </div>
      ) : (
        <div className="mkb-scroll">
          <QuoteTable className="mkb-dp-src" columns={columns} groups={sourceGroups} rowKey={x => x.source.sourceId} width={null}
            selected={showSide ? (s?.source.sourceId ?? null) : null}
            closed={closedGroups} onToggle={toggleGroup}
            onPick={x => { setChosenId(x.source.sourceId); if (narrow) setDrawerOpen(true); }}
            sort={null} onSort={() => undefined} off={x => !x.enabled} />
        </div>
      )}
    </div>
    {showSide && (
      <DataSourceDetailPane
        source={s}
        problem={problem}
        inplaceDetail={inplaceDetail}
        busy={busy}
        launchingSourceId={launchingSourceId}
        installingMt5Bridge={installingMt5Bridge}
        onCloseInplace={() => setDrawerOpen(false)}
        onTest={sourceId => void writeSource({ op: "test", sources: [sourceId] })}
        onToggleEnabled={(sourceId, next) => void writeSource({ op: next ? "enable" : "disable", source: sourceId })}
        onChangeRole={(sourceId, role) => void writeSource({ op: "set_role", source: sourceId, role })}
        onLaunch={sourceId => void launchSource(sourceId)}
        onInstallMt5Bridge={terminalPath => void installMt5Bridge(terminalPath)}
        onConfigureMt5={(sourceId, settings) => writeSource({ op: "configure", source: sourceId, settings })}
        onSaveSettings={configureSource}
        onClearSecret={clearSecretField}
        onRefresh={onRefresh}
        onRequestDeleteData={setConfirmDeleteSource}
      />
    )}
    <TxDialog
      open={Boolean(confirmDeleteSource)}
      onOpenChange={next => { if (!next && !busy) setConfirmDeleteSource(null); }}
      title={t("Delete source data")}
      size="compact"
      footer={<>
        <TxButton size="sm" variant="quiet" disabled={busy} onClick={() => setConfirmDeleteSource(null)}><span>{t("Cancel")}</span></TxButton>
        <TxButton size="sm" variant="primary" loading={busy} disabled={busy} onClick={() => {
          if (confirmDeleteSource) void deleteSourceData(confirmDeleteSource.source.sourceId);
        }}><span>{t("Delete")}</span></TxButton>
      </>}
    >
      {confirmDeleteSource && (
        <p className="mkb-w-confirm">
          {t("Delete all local data cached from {source} ({count} series)? This removes stored files from disk and cannot be undone.", {
            source: t(confirmDeleteSource.source.name),
            count: num(confirmDeleteSource.held ?? 0, 0),
          })}
        </p>
      )}
    </TxDialog>
  </div>;
}
