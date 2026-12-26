/* Validation shapes matching Quant backend sweep.json and walk_forward.json (zero heldout/Checks). */
import type { PlotFigure } from "../../chart/Plot";

export type AxisValue = number | string | boolean | {since: string; until: string};
export interface SweepAxis {name: string; label?: string; values: AxisValue[]}
export interface Edge {name: string; label?: string; value: AxisValue; end: "smallest" | "largest"; low: AxisValue; high: AxisValue}
export type CaseState = "queued" | "running" | "completed" | "failed" | "cancelled" | "interrupted";

export interface SweepCase {
  index: number;
  params: Record<string, AxisValue>;
  state: CaseState;
  runId: string | null;
  message?: string | null;
  error?: string | null;
  metrics: Record<string, number | null> | null;
  trades?: number;
  finalEquity?: number | null;
  reportBuilt?: boolean;
  neighbours: number | null;
  neighbourCount: number;
  edge: Edge[];
}

export type Metric = "sharpe" | "cagr" | "totalReturn" | "maxDrawdown" | "trades" | "profitFactor" | "winRate";
export type Figure = PlotFigure | {unavailable: string};

export interface SweepDsr {
  dsr: number | null;
  srStar?: number | null;
  nEffective?: number | null;
  nValid?: number;
  nDropped?: number;
  observations?: number;
  highDimNotice?: boolean;
}

export interface WalkWindow {
  n: number;
  pickedOn: [number, number];
  traded: [number, number];
  trainFrom?: string;
  trainTo?: string;
  testFrom?: string;
  testTo?: string;
  warmupBars?: number;
  index: number | null;
  values: Record<string, AxisValue>;
  sharpePicked: number | null;
  sharpeTraded: number | null;
  returnTraded: number | null;
  maxDrawdownTraded?: number | null;
  trades: number | null;
  handoffCloseCost?: number;
  bankrupt?: boolean;
  runId: string;
  kept?: number;
  trainFailedCount?: number;
  trainErrors?: string[];
  failed?: string;
}

export type WalkUnit = "hour" | "day" | "week" | "month";

export interface Walk {
  windowType: "anchored" | "rolling";
  unit?: WalkUnit;
  pickOn: number;
  trade: number;
  trainLength?: number;
  testLength?: number;
  warmupBars?: number;
  warmupDuration?: string | null;
  pickBy: string;
  handoff?: string;
  reportBuilt?: boolean;
  windows: WalkWindow[];
  stitched: [number, number][];
  stitchedStats?: Record<string, number | null>;
  efficiency?: number | null;
  totalHandoffCloseCost?: number;
  changed?: number;
}

export interface SweepDetail {
  runId: string;
  objectId: string;
  state: string;
  old?: boolean;
  number: number | null;
  of?: string | null;
  message?: string | null;
  metric: Metric;
  axes: SweepAxis[];
  cases: SweepCase[];
  selected: number | null;
  viewed?: number | null;
  bestIndex: number | null;
  bestNeighbours?: {mean?: number | null; count?: number; values?: number[]} | null;
  bestEdges?: Edge[];
  dsr?: SweepDsr | null;
  done: number;
  total: number;
  failed: number;
  concurrency: {atOnce: number | null; limit: "cpu" | "memory" | null};
  machine: {memory: number; budget: number; cores: number};
  estimate: {seconds: number; perCase: number; atOnce: number; limit: string; combinations: number} | null;
  metrics: Metric[];
  figures: {heat?: Figure; preview?: Figure; walk?: Figure; years?: Figure};
  walk?: Walk;
}
