/* Validation API wired to Quant's real uncompacted GET /runs/{id}?part=sweep|walk_forward,
   POST /runs/{id}/sweep/select, start_run(mode="sweep"|"walk_forward"), analyze_run(kind="expand_cell"),
   and manage_run(op="apply"). Zero heldout or legacy /object-runs routes. */
import { t } from "../../i18n";
import type { ModuleContext } from "@talyx/sdk";
import { createClient as createQuantClient, type Axis } from "../../../public/ts/types";
import { at, route } from "../../types";
import { waitQuantTask, type TaskProgress } from "../../shared/tasks";
import type { AxisValue, Edge, Metric, SweepAxis, SweepCase, SweepDetail, SweepDsr, Walk, WalkUnit, WalkWindow } from "./types";

export interface SweepRequest {
  axes: {name: string; values: AxisValue[]}[];
  metric?: Metric;
  of?: string;
  autoFillTicks?: boolean;
  autoFillFinancials?: boolean;
  source?: string;
  depthConflictResolution?: "shrink_start_keep_preferred" | "use_deeper_free_source";
}

export interface WalkRequest extends SweepRequest {
  windowType: "anchored" | "rolling";
  unit?: WalkUnit;
  pickOn: number;
  trade: number;
  warmupBars?: number | null;
  warmupDuration?: string | null;
  pickBy?: "sharpe" | "cagr" | "calmar";
}

export interface Estimate {
  seconds: number;
  perCase: number;
  atOnce: number;
  limit: string;
  combinations: number;
}

function parseIsoMs(value: unknown): number {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string" && value.length >= 10) {
    const ms = Date.parse(value.slice(0, 10) + "T00:00:00Z");
    if (Number.isFinite(ms)) return ms;
  }
  return 0;
}

function normalizeEdges(raw: unknown, axes: SweepAxis[]): Edge[] {
  if (!Array.isArray(raw)) return [];
  const out: Edge[] = [];
  for (const item of raw) {
    if (!item || typeof item !== "object") continue;
    const rec = item as Record<string, unknown>;
    const name = String(rec.name ?? rec.axis ?? "");
    const axis = axes.find(a => a.name === name);
    const values = axis?.values ?? [];
    const endRaw = String(rec.end ?? rec.side ?? "largest");
    const end: "smallest" | "largest" = endRaw === "low" || endRaw === "min" || endRaw === "smallest" ? "smallest" : "largest";
    out.push({
      name,
      label: axis?.label ?? name,
      value: (rec.value ?? (end === "smallest" ? values[0] : values[values.length - 1]) ?? "") as AxisValue,
      end,
      low: (rec.low ?? values[0] ?? "") as AxisValue,
      high: (rec.high ?? values[values.length - 1] ?? "") as AxisValue,
    });
  }
  return out;
}

function normalizeSweepDoc(runId: string, state: string, raw: Record<string, unknown>, selectedCell?: number | null): SweepDetail {
  const rawAxes = Array.isArray(raw.axes) ? (raw.axes as Record<string, unknown>[]) : [];
  const axes: SweepAxis[] = rawAxes.map(a => ({
    name: String(a.name ?? ""),
    label: typeof a.label === "string" ? a.label : String(a.name ?? ""),
    values: Array.isArray(a.values) ? (a.values as AxisValue[]) : [],
  }));
  const bestRaw = (raw.best && typeof raw.best === "object" ? raw.best : null) as Record<string, unknown> | null;
  const bestIndex = typeof bestRaw?.index === "number" ? bestRaw.index : null;
  const bestEdges = normalizeEdges(bestRaw?.edges, axes);
  const rawNb = bestRaw?.neighbours as Record<string, unknown> | number | null | undefined;
  const bestNbMean = typeof rawNb === "number" ? rawNb : typeof rawNb?.mean === "number" ? rawNb.mean : null;
  const bestNbCount = typeof rawNb === "object" && rawNb !== null && typeof rawNb.ran === "number" ? rawNb.ran : 0;

  const rawCells = Array.isArray(raw.cells) ? (raw.cells as Record<string, unknown>[]) : [];
  const cases: SweepCase[] = rawCells.map((c, idx) => {
    const index = typeof c.index === "number" ? c.index : idx;
    const isBest = bestIndex === index;
    const cellEdges = normalizeEdges(c.edges ?? c.edge, axes);
    return {
      index,
      params: (c.params && typeof c.params === "object" ? c.params : {}) as Record<string, AxisValue>,
      state: (c.state ?? "completed") as SweepCase["state"],
      runId: null,
      message: typeof c.error === "string" ? c.error : typeof c.message === "string" ? c.message : null,
      error: typeof c.error === "string" ? c.error : null,
      metrics: (c.metrics && typeof c.metrics === "object" ? c.metrics : null) as Record<string, number | null> | null,
      trades: typeof c.trades === "number" ? c.trades : undefined,
      finalEquity: typeof c.finalEquity === "number" ? c.finalEquity : null,
      reportBuilt: Boolean(c.reportBuilt),
      neighbours: typeof c.neighbours === "number" ? c.neighbours : isBest ? bestNbMean : null,
      neighbourCount: typeof c.neighbourCount === "number" ? c.neighbourCount : isBest ? bestNbCount : 0,
      edge: cellEdges.length ? cellEdges : isBest ? bestEdges : [],
    };
  });

  const total = typeof raw.total === "number" ? raw.total : cases.length;
  const completed = typeof raw.completed === "number" ? raw.completed : cases.filter(c => c.state === "completed").length;
  const failed = typeof raw.failed === "number" ? raw.failed : cases.filter(c => c.state === "failed").length;
  const dsr = (raw.dsr && typeof raw.dsr === "object" ? raw.dsr : null) as SweepDsr | null;
  const metric = (raw.metric ?? "sharpe") as Metric;
  return {
    runId,
    objectId: "",
    state,
    number: null,
    metric,
    axes,
    cases,
    selected: selectedCell ?? null,
    viewed: selectedCell ?? null,
    bestIndex,
    bestNeighbours: bestNbMean !== null ? {mean: bestNbMean, count: bestNbCount} : null,
    bestEdges,
    dsr,
    done: completed + failed,
    total,
    failed,
    concurrency: {atOnce: null, limit: null},
    machine: {memory: 0, budget: 0, cores: 1},
    estimate: null,
    metrics: ["sharpe", "totalReturn", "maxDrawdown", "trades"],
    figures: {},
  };
}

export function normalizeWalkDoc(runId: string, state: string, raw: Record<string, unknown>): SweepDetail {
  const rawAxes = Array.isArray(raw.axes) ? (raw.axes as Record<string, unknown>[]) : [];
  const axes: SweepAxis[] = rawAxes.map(a => ({
    name: String(a.name ?? ""),
    label: typeof a.label === "string" ? a.label : String(a.name ?? ""),
    values: Array.isArray(a.values) ? (a.values as AxisValue[]) : [],
  }));
  const rawWindows = Array.isArray(raw.windows) ? (raw.windows as Record<string, unknown>[]) : [];
  const windows: WalkWindow[] = rawWindows.map((w, idx) => ({
    n: typeof w.window === "number" ? w.window : idx + 1,
    pickedOn: [parseIsoMs(w.trainFrom), parseIsoMs(w.trainTo)],
    traded: [parseIsoMs(w.testFrom), parseIsoMs(w.testTo)],
    trainFrom: typeof w.trainFrom === "string" ? w.trainFrom : undefined,
    trainTo: typeof w.trainTo === "string" ? w.trainTo : undefined,
    testFrom: typeof w.testFrom === "string" ? w.testFrom : undefined,
    testTo: typeof w.testTo === "string" ? w.testTo : undefined,
    warmupBars: typeof w.warmupBars === "number" ? w.warmupBars : undefined,
    index: null,
    values: (w.pickedParams && typeof w.pickedParams === "object" ? w.pickedParams : {}) as Record<string, AxisValue>,
    trainFailedCount: Number(w.trainFailedCount ?? 0),
    trainErrors: Array.isArray(w.trainErrors) ? w.trainErrors.map(e => JSON.stringify(e.params) + " · " + e.error) : [],
    sharpePicked: typeof w.sharpePicked === "number" ? w.sharpePicked : null,
    sharpeTraded: typeof w.sharpeTraded === "number" ? w.sharpeTraded : null,
    returnTraded: typeof w.oosReturn === "number" ? w.oosReturn : null,
    maxDrawdownTraded: typeof w.oosMaxDrawdown === "number" ? w.oosMaxDrawdown : null,
    trades: typeof w.trades === "number" ? w.trades : null,
    handoffCloseCost: typeof w.handoffCloseCost === "number" ? w.handoffCloseCost : undefined,
    bankrupt: Boolean(w.bankrupt),
    runId,
    failed: typeof w.error === "string" ? w.error : undefined,
  }));
  const stitched = Array.isArray(raw.stitched) ? (raw.stitched as [number, number][]) : [];
  const dates = Array.isArray(raw.stitchedDates)
    ? (raw.stitchedDates as string[])
    : stitched.map(([ms]) => new Date(ms).toISOString().slice(0, 10));
  const walkFigure = stitched.length >= 2 ? {
    data: [{
      type: "scatter",
      mode: "lines",
      name: t("OOS equity"),
      x: dates,
      y: stitched.map(([, val]) => val),
      meta: {role: "main"},
      line: {width: 1.8},
    }],
    layout: {
      margin: {l: 54, r: 16, t: 10, b: 28},
      showlegend: false,
      xaxis: {type: "date", showgrid: true},
    },
  } : undefined;

  const unit: WalkUnit = raw.unit === "hour" || raw.unit === "day" || raw.unit === "week" || raw.unit === "month" ? raw.unit : "month";
  const trainLength = typeof raw.trainLength === "number"
    ? raw.trainLength
    : typeof raw.trainMonths === "number" ? raw.trainMonths : 12;
  const testLength = typeof raw.testLength === "number"
    ? raw.testLength
    : typeof raw.testMonths === "number" ? raw.testMonths : 3;

  const walk: Walk = {
    windowType: raw.windowType === "anchored" ? "anchored" : "rolling",
    unit,
    pickOn: trainLength,
    trade: testLength,
    trainLength,
    testLength,
    warmupBars: typeof raw.warmupBars === "number" ? raw.warmupBars : undefined,
    warmupDuration: typeof raw.warmupDuration === "string" ? raw.warmupDuration : null,
    pickBy: String(raw.pickBy ?? "sharpe"),
    handoff: typeof raw.handoff === "string" ? raw.handoff : undefined,
    reportBuilt: typeof raw.reportBuilt === "boolean" ? raw.reportBuilt : undefined,
    windows,
    stitched,
    stitchedStats: (raw.stitchedStats && typeof raw.stitchedStats === "object" ? raw.stitchedStats : undefined) as Record<string, number | null> | undefined,
    efficiency: typeof raw.efficiency === "number" ? raw.efficiency : null,
    totalHandoffCloseCost: typeof raw.totalHandoffCloseCost === "number" ? raw.totalHandoffCloseCost : undefined,
  };
  return {
    runId,
    objectId: "",
    state,
    number: null,
    metric: "sharpe",
    axes,
    cases: [],
    selected: null,
    bestIndex: null,
    done: windows.length,
    total: windows.length,
    failed: windows.filter(w => Boolean(w.failed)).length,
    concurrency: {atOnce: null, limit: null},
    machine: {memory: 0, budget: 0, cores: 1},
    estimate: null,
    metrics: ["sharpe", "totalReturn", "maxDrawdown", "trades"],
    figures: {walk: walkFigure},
    walk,
  };
}

export function validationApi(ctx: ModuleContext) {
  const quant = createQuantClient(ctx);

  return {
    sweep: async (runId: string, state = "completed", selectedCell?: number | null): Promise<SweepDetail> => {
      const res = await route<{data?: Record<string, unknown>}>(ctx, "GET", at`/runs/${runId}`, {part: "sweep"});
      return normalizeSweepDoc(runId, state, res.data ?? {}, selectedCell);
    },

    walkForward: async (runId: string, state = "completed"): Promise<SweepDetail> => {
      const res = await route<{data?: Record<string, unknown>}>(ctx, "GET", at`/runs/${runId}`, {part: "walk_forward"});
      return normalizeWalkDoc(runId, state, res.data ?? {});
    },

    select: async (runId: string, cell: number): Promise<{runId: string; selectedCell: number | null}> => {
      return route<{runId: string; selectedCell: number | null}>(ctx, "POST", at`/runs/${runId}/sweep/select`, {cell});
    },

    expandCell: async (runId: string, cell: number): Promise<Record<string, unknown>> => {
      const ref = await quant.analyze_run({runId, kind: "expand_cell", cell});
      return waitQuantTask<Record<string, unknown>>(ctx, ref);
    },

    validateSweep: (objectId: string, axes: Axis[]) =>
      quant.validate_object({mode: "sweep", objectId, axes}),

    validateWalkForward: (
      objectId: string,
      axes: Axis[],
      window: {
        windowType: "anchored" | "rolling";
        unit?: WalkUnit;
        trainLength?: number;
        testLength?: number;
        trainMonths?: number;
        testMonths?: number;
        warmupBars?: number | null;
        warmupDuration?: string | null;
      },
    ) => quant.validate_object({mode: "walk_forward", objectId, axes, window}),

    startSweep: async (
      objectId: string,
      body: SweepRequest,
      accepted: (info: {taskId: string}) => void,
      onProgress?: (progress: TaskProgress) => void,
    ) => {
      const axes = body.axes.map(a => ({name: a.name, values: a.values})) as [Axis, ...Axis[]];
      const ref = await quant.start_run({
        mode: "sweep",
        objectId,
        axes,
        ...(body.metric ? {metric: body.metric} : {}),
        ...(body.of ? {ofRunId: body.of} : {}),
        ...(body.autoFillTicks ? {autoFillTicks: true} : {}),
        ...(body.autoFillFinancials ? {autoFillFinancials: true} : {}),
        ...(body.source ? {source: body.source} : {}),
        ...(body.depthConflictResolution ? {depthConflictResolution: body.depthConflictResolution} : {}),
      });
      accepted({taskId: ref.taskId});
      return waitQuantTask<Record<string, unknown>>(ctx, ref, {onProgress});
    },

    startWalk: async (
      objectId: string,
      body: WalkRequest,
      accepted: (info: {taskId: string}) => void,
      onProgress?: (progress: TaskProgress) => void,
    ) => {
      const axes = body.axes.map(a => ({name: a.name, values: a.values})) as [Axis, ...Axis[]];
      const unit = body.unit ?? "month";
      const ref = await quant.start_run({
        mode: "walk_forward",
        objectId,
        axes,
        windowType: body.windowType,
        unit,
        trainLength: body.pickOn,
        testLength: body.trade,
        ...(unit === "month" ? {trainMonths: body.pickOn, testMonths: body.trade} : {}),
        ...(body.warmupBars != null ? {warmupBars: body.warmupBars} : {}),
        ...(body.warmupDuration?.trim() ? {warmupDuration: body.warmupDuration.trim()} : {}),
        pickBy: body.pickBy ?? "sharpe",
        ...(body.autoFillTicks ? {autoFillTicks: true} : {}),
        ...(body.autoFillFinancials ? {autoFillFinancials: true} : {}),
        ...(body.source ? {source: body.source} : {}),
        ...(body.depthConflictResolution ? {depthConflictResolution: body.depthConflictResolution} : {}),
      });
      accepted({taskId: ref.taskId});
      return waitQuantTask<Record<string, unknown>>(ctx, ref, {onProgress});
    },
  };
}

export type ValidationApi = ReturnType<typeof validationApi>;
