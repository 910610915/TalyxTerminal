import { failure, type ModuleContext } from "@talyx/sdk";
import { t } from "../i18n";
import { ARRANGEMENTS, arrangement } from "../chart/layouts";
import type { ChartBinding } from "../chart/binding";
import {
  MAX_WORKSPACE_CHARTS,
  chartEntry,
  closeChart,
  focusChart,
  openChart,
  setAutoScale,
  setLayout,
  setUi,
  store,
  toggleChartLock,
  workspaceChartCount,
  type NavigateCommand,
  type PanelUi,
  type SyncOptions,
} from "../store";
import type { PanelCommand } from "../wire";
import { arrange } from "./LayoutMenu";
import { setAuto } from "./ChartMenu";

export interface PanelCommandResult {
  panelId: string;
  arrangement: string;
  charts: string[];
  activeChartId: string;
  sync: SyncOptions;
  lockedCharts: Record<string, boolean>;
  dom: boolean;
  rightPanel: PanelUi["rightPanel"];
}

export interface NavigateCommandResult {
  chartId: string;
  op: NavigateCommand["op"];
  from: number | null;
  to: number | null;
  autoScale: boolean;
  backfilling: boolean;
}

function usedInOtherPanels(panelId: string, chartId: string): boolean {
  for (const [id, layout] of Object.entries(store.getState().layouts)) {
    if (id !== panelId && layout.charts.includes(chartId)) return true;
  }
  return false;
}

export async function executePanelCommand(
  ctx: ModuleContext,
  panelId: string,
  command: PanelCommand,
): Promise<Record<string, unknown>> {
  const initial = store.getState().layouts[panelId];
  if (!initial) {
    throw failure("not_found", t("No Chart panel {panelId} is mounted", { panelId }));
  }

  const targetArr = command.arrangement !== undefined
    ? ARRANGEMENTS.find(item => item.id === command.arrangement) ?? null
    : null;
  if (command.arrangement !== undefined && !targetArr) {
    throw failure("invalid_input", t("Unknown layout arrangement {id}", { id: command.arrangement }));
  }

  if (command.charts !== undefined) {
    const requested = command.charts;
    if (requested.length === 0 || requested.length > MAX_WORKSPACE_CHARTS) {
      throw failure("invalid_input", t("Charts list must contain between 1 and {limit} chart ids", { limit: MAX_WORKSPACE_CHARTS }));
    }
    if (new Set(requested).size !== requested.length) {
      throw failure("invalid_input", t("Charts list must not contain duplicate chart ids"));
    }
    const nextArr = targetArr
      ?? (arrangement(initial.arrangement)?.count === requested.length
        ? arrangement(initial.arrangement)
        : ARRANGEMENTS.find(item => item.count === requested.length));
    if (!nextArr) {
      throw failure("invalid_input", t("No layout arrangement supports {count} charts", { count: requested.length }));
    }
    if (requested.length !== nextArr.count) {
      throw failure(
        "invalid_input",
        t("Arrangement {id} expects {expected} charts, got {actual}", {
          id: nextArr.id,
          expected: nextArr.count,
          actual: requested.length,
        }),
      );
    }
    const otherCharts = workspaceChartCount(panelId);
    if (otherCharts + requested.length > MAX_WORKSPACE_CHARTS) {
      throw failure("invalid_input", t("Workspace limit is 8 charts ({count} used in other panels)", { count: otherCharts }));
    }
    for (const chartId of requested) {
      openChart(ctx, chartId);
    }
    const keptSet = new Set(requested);
    const removed = initial.charts.filter(id => !keptSet.has(id));
    setLayout(panelId, current => {
      const { lockedCharts: previousLocked, colWeights: previousCols, rowWeights: previousRows, ...rest } = current;
      const lockedCharts = previousLocked
        ? Object.fromEntries(Object.entries(previousLocked).filter(([id, locked]) => locked && keptSet.has(id)))
        : null;
      const keepWeights = current.arrangement === nextArr.id;
      return {
        ...rest,
        arrangement: nextArr.id,
        charts: [...requested],
        active: keptSet.has(current.active) ? current.active : requested[0],
        ...(lockedCharts && Object.keys(lockedCharts).length ? { lockedCharts } : {}),
        ...(keepWeights && previousCols ? { colWeights: previousCols } : {}),
        ...(keepWeights && previousRows ? { rowWeights: previousRows } : {}),
      };
    });
    const uiNow = store.getState().ui[panelId];
    if (uiNow?.replayPick && !keptSet.has(uiNow.replayPick)) setUi(panelId, { replayPick: null });
    for (const chartId of removed) {
      if (!usedInOtherPanels(panelId, chartId)) closeChart(chartId);
    }
  } else if (targetArr) {
    await arrange(ctx, panelId, targetArr);
  }

  if (command.activeChartId !== undefined) {
    const cur = store.getState().layouts[panelId];
    if (!cur.charts.includes(command.activeChartId)) {
      throw failure("invalid_input", t("Chart {chartId} is not in this panel", { chartId: command.activeChartId }));
    }
    setLayout(panelId, current => ({ ...current, active: command.activeChartId! }));
  }

  if (command.sync !== undefined) {
    setLayout(panelId, current => ({ ...current, sync: { ...current.sync, ...command.sync } }));
  }

  if (command.lockedCharts !== undefined) {
    const cur = store.getState().layouts[panelId];
    for (const [chartId, wantLocked] of Object.entries(command.lockedCharts)) {
      if (!cur.charts.includes(chartId)) {
        throw failure("invalid_input", t("Chart {chartId} is not in this panel", { chartId }));
      }
      const isLocked = Boolean(store.getState().layouts[panelId]?.lockedCharts?.[chartId]);
      if (isLocked !== Boolean(wantLocked)) {
        toggleChartLock(panelId, chartId);
      }
    }
  }

  const uiPatch: Partial<PanelUi> = {};
  if (command.dom !== undefined) uiPatch.dom = Boolean(command.dom);
  if ("rightPanel" in command) uiPatch.rightPanel = command.rightPanel ?? null;
  if (Object.keys(uiPatch).length > 0) {
    setUi(panelId, uiPatch);
  }

  const finalLayout = store.getState().layouts[panelId];
  const finalUi = store.getState().ui[panelId];
  const result: PanelCommandResult = {
    panelId,
    arrangement: finalLayout.arrangement,
    charts: [...finalLayout.charts],
    activeChartId: finalLayout.active,
    sync: { ...finalLayout.sync },
    lockedCharts: { ...(finalLayout.lockedCharts ?? {}) },
    dom: Boolean(finalUi?.dom),
    rightPanel: finalUi?.rightPanel ?? null,
  };
  return result as unknown as Record<string, unknown>;
}

export async function executeChartNavigation(
  chartId: string,
  binding: ChartBinding | undefined,
  jumpToLatest: () => void,
  command: NavigateCommand,
): Promise<Record<string, unknown>> {
  const view = binding?.view ?? null;
  const entry = chartEntry(chartId);
  if (!view || !entry) {
    throw failure("ui_required", t("Chart {chartId} view is not ready", { chartId }));
  }
  const times = entry.feed.bars.time;
  let backfilling = false;
  switch (command.op) {
    case "goto_time": {
      if (typeof command.at !== "number" || !Number.isFinite(command.at)) {
        throw failure("invalid_input", t("goto_time requires a timestamp"));
      }
      backfilling = times.length > 0 && (
        (command.at < times[0] && entry.feed.hasMoreBefore)
        || (command.at > times[times.length - 1] && entry.feed.hasMoreAfter)
      );
      focusChart(chartId, { at: command.at });
      break;
    }
    case "goto_range": {
      if (typeof command.from !== "number" || !Number.isFinite(command.from)) {
        throw failure("invalid_input", t("goto_range requires a start timestamp"));
      }
      backfilling = times.length > 0 && (
        (command.from < times[0] && entry.feed.hasMoreBefore)
        || (command.from > times[times.length - 1] && entry.feed.hasMoreAfter)
      );
      focusChart(chartId, { from: command.from, to: command.to ?? null });
      break;
    }
    case "jump_latest":
      jumpToLatest();
      break;
    case "reset_view":
      view.resetView();
      setAutoScale(chartId, true);
      break;
    case "set_auto_scale":
      setAuto(view, chartId, Boolean(command.autoScale));
      break;
  }
  const range = view.visibleRange();
  const updatedTimes = chartEntry(chartId)?.feed.bars.time ?? [];
  const first = range ? Math.max(0, Math.ceil(range.from)) : 0;
  const last = range ? Math.min(updatedTimes.length - 1, Math.floor(range.to)) : -1;
  const from = first <= last ? updatedTimes[first] : null;
  const to = first <= last ? updatedTimes[last] : null;
  const result: NavigateCommandResult = {
    chartId,
    op: command.op,
    from,
    to,
    autoScale: Boolean(chartEntry(chartId)?.autoScale),
    backfilling,
  };
  return result as unknown as Record<string, unknown>;
}
