/* A notebook as its panel holds it: the .ipynb's cells, single Python 3.13 kernel status/socket,
   and cell execution queue. Legacy dual-kernel, CUDA/deep env, and ipywidgets comm support are removed. */
import { t } from "./i18n";
import type { Json, ModuleContext } from "@talyx/sdk";
import { createClient, type PackagesStatusResult } from "../public/ts/types";
import { allPages } from "./shared/pages";
import { carriage } from "./ansi";
import { at, route } from "./types";
import type { TableData } from "./notebook/TableExplorer";

export type CellType = "code" | "markdown" | "raw";
export interface StreamOutput { output_type: "stream"; name: "stdout" | "stderr"; text: string }
export interface DataOutput { output_type: "display_data" | "execute_result"; data: Record<string, Json>; metadata: Record<string, Json>; execution_count?: number | null }
export interface ErrorOutput { output_type: "error"; ename: string; evalue: string; traceback: string[] }
/** An output as the file keeps it; `displayId` (never saved) names a display a later update replaces. */
export type Output = (StreamOutput | DataOutput | ErrorOutput) & { displayId?: string };
export interface FileCell {
  extra?: Record<string, Json>;
  attachments?: Record<string, Record<string, Json>>;
  id: string;
  type: CellType;
  source: string;
  outputs: Output[];
  executionCount: number | null;
  metadata: Record<string, Json>;
}
export interface NotebookModel { extra?: Record<string, Json>; cells: FileCell[]; metadata: Record<string, Json> }

export type KernelState = "none" | "stopped" | "preparing" | "starting" | "idle" | "busy" | "restarting" | "dead";
export interface KernelView {
  objectId: string;
  sessionId: string | null;
  state: KernelState;
  message: string | null;
  busy: boolean;
  running: { cell: string; msgId: string; startedAt: number; preview: string }[];
  panels: number;
  pythonVersion?: string;
  mode?: "host" | "overlay";
  environment: { preparation?: { state: string; message: string | null } | null; pythonVersion?: string; mode?: "host" | "overlay" } | null;
  /** When the kernel came to its state (epoch milliseconds). */
  since?: number;
}
/** One row of the side panel's variable list; `fromCell` is the execution count of the cell that last set it. */
export interface Loaded { name: string; kind: string; what: string }
export interface Variable { name: string; type: string; shape: string | null; size: number | null; fromCell: number | null }
export interface NotebookRead {
  objectId: string;
  name: string;
  version: number;
  projectDigest: string;
  autoRunCellId?: string | null;
  notebook: NotebookModel;
  kernel: KernelView;
  variables?: Variable[];
  loaded?: Loaded[];
  memory?: number | null;
  startedAt?: number | null;
}

export type HostMessage = { savedByAction?: boolean; sessionId?: string | null; panelId?: string | null; version?: number } & (
  | ({ type: "state" } & KernelView)
  | { type: "accepted"; cell: string; msgId: string; source?: string }
  | { type: "input"; cell: string; msgId: string; executionCount: number }
  | { type: "output"; cell: string; msgId: string; output: Output; displayId?: string }
  | { type: "output_update"; cell: string; msgId: string; displayId: string; output: Output }
  | { type: "clear_output"; cell: string; msgId: string; wait: boolean }
  | { type: "reply"; saved?: boolean; savedVersion?: number; projectDigest?: string; saveError?: string; cell: string; msgId: string; status: "ok" | "error" | "aborted" | "interrupted"; executionCount: number | null }
  | { type: "complete_reply"; id: number; status: string; matches: string[]; cursor_start: number; cursor_end: number; metadata: { _jupyter_types_experimental?: { type?: string }[] } }
  | { type: "inspect_reply"; id: number; status: string; found: boolean; data: Record<string, Json> }
  | { type: "variables"; variables: Variable[]; loaded?: Loaded[]; memory?: number | null; startedAt?: number | null }
  | { type: "variable_table"; name: string; table: TableData | null }
  | { type: "input_request"; cellId: string; prompt: string; password: boolean }
  | { type: "input_done"; cellId: string; text: string }
  | { type: "error"; op: string; cell?: string; id?: number; code: string; message: string }
);

export type PanelMessage =
  | { op: "execute"; cell: string; code: string; expectedVersion: number; expectedProjectDigest: string; sessionId: string | null }
  | { op: "input_reply"; cell: string; value: string }
  | { op: "variable"; name: string }
  | { op: "complete" | "inspect"; id: number; code: string; cursor: number };

/** Why a cell shows a line under its outputs: it was stopped, or never ran. */
export type Note = { kind: "interrupted" } | { kind: "blocked"; code: string; message: string };
/** A cell with what this panel knows about its run. `queued`: waiting here to be sent; `running`: the kernel has it. */
export interface Cell extends FileCell {
  status: "idle" | "queued" | "running";
  msgId: string | null;
  clearPending: boolean;
  note: Note | null;
  editing: boolean;
}
export interface Doc {
  objectId: string;
  name: string;
  version: number;
  projectDigest: string;
  autoRunCellId?: string | null;
  extra?: Record<string, Json>;
  metadata: Record<string, Json>;
  cells: Cell[];
  kernel: KernelView;
  connected: boolean;
  dirty: boolean;
  variables: Variable[];
  inputs: Record<string, { prompt: string; password: boolean }>;
  loaded: Loaded[];
  memory: number | null;
  startedAt: number | null;
  opened: { name: string; table: TableData | null } | null;
  sent: { cell: string; code: string; msgId: string | null } | null;
  queue: { cell: string; code: string }[];
  restarted?: boolean;
}

export const newCellId = () => crypto.randomUUID().replace(/-/g, "").slice(0, 12);
export const blankCell = (type: CellType = "code", source = ""): Cell => ({
  id: newCellId(),
  type,
  source,
  outputs: [],
  executionCount: null,
  metadata: {},
  status: "idle",
  msgId: null,
  clearPending: false,
  note: null,
  editing: true,
});

export const kernelLive = (state: KernelState) => state === "idle" || state === "busy";

export function kernelControls(doc: Doc) {
  const { state } = doc.kernel;
  const canRun = doc.connected && kernelLive(state);
  return {
    canRun,
    busy: canRun && (doc.kernel.busy || state === "busy" || busyCells(doc).length > 0),
    canStop: doc.connected && state !== "none" && state !== "stopped" && state !== "dead",
    canRestart: doc.connected && state !== "restarting",
  };
}

function kernelSnapshot(snapshot?: Pick<NotebookRead, "variables" | "loaded" | "memory" | "startedAt">) {
  return {
    variables: snapshot?.variables ?? [],
    loaded: snapshot?.loaded ?? [],
    memory: snapshot?.memory ?? null,
    startedAt: snapshot?.startedAt ?? null,
  };
}

export function openDoc(read: NotebookRead): Doc {
  return {
    objectId: read.objectId,
    name: read.name,
    version: read.version,
    projectDigest: read.projectDigest,
    autoRunCellId: read.autoRunCellId,
    extra: read.notebook.extra,
    metadata: read.notebook.metadata,
    cells: read.notebook.cells.map(cell => ({
      ...cell,
      status: "idle",
      msgId: null,
      clearPending: false,
      note: null,
      editing: cell.type !== "markdown" || cell.source.trim() === "",
    })),
    kernel: read.kernel,
    connected: false,
    dirty: false,
    ...kernelSnapshot(kernelLive(read.kernel.state) ? read : undefined),
    inputs: {},
    opened: null,
    sent: null,
    queue: [],
  };
}

/** The file's model of the cells: outputs without their display ids. */
export function fileModel(doc: Doc): NotebookModel {
  return {
    metadata: doc.metadata,
    extra: doc.extra,
    cells: doc.cells.map(cell => ({
      id: cell.id,
      extra: cell.extra,
      type: cell.type,
      source: cell.source,
      ...(cell.type !== "code" && cell.attachments && { attachments: cell.attachments }),
      executionCount: cell.executionCount,
      metadata: cell.metadata,
      outputs: cell.outputs.map(output => {
        if (output.displayId === undefined) return output;
        const { displayId: _displayId, ...saved } = output;
        return saved as Output;
      }),
    })),
  };
}

const mapCell = (doc: Doc, id: string, change: (cell: Cell) => Cell): Doc => ({
  ...doc,
  cells: doc.cells.map(cell => (cell.id === id ? change(cell) : cell)),
});

/** Adds an output; text to the same stream continues the last output, as Jupyter shows it. */
export function appendOutput(outputs: Output[], output: Output): Output[] {
  const last = outputs[outputs.length - 1];
  if (output.output_type === "stream" && last !== undefined && last.output_type === "stream" && last.name === output.name) {
    return [...outputs.slice(0, -1), { ...last, text: carriage(last.text + output.text) }];
  }
  return [...outputs, output.output_type === "stream" ? { ...output, text: carriage(output.text) } : output];
}

/** The kernel's view of the notebook applied to the cells. A new session means the cells this panel thought running were stopped. */
export function receive(doc: Doc, message: HostMessage, panelId?: string): Doc {
  if (message.type !== "state" && message.sessionId && message.sessionId !== doc.kernel.sessionId) return doc;
  const stale = message.version !== undefined && message.version !== doc.version;
  if (stale && message.type !== "reply") return doc;
  const dirty = doc.dirty || !message.savedByAction;
  switch (message.type) {
    case "state": {
      const { type: _type, ...kernel } = message;
      const restarted = doc.kernel.sessionId !== null && kernel.sessionId !== doc.kernel.sessionId;
      const reset = restarted || kernel.state === "stopped" || kernel.state === "dead" || kernel.state === "restarting";
      const live = new Map(kernel.running.map(item => [item.msgId, item.cell]));
      const cells = doc.cells.map(cell => {
        if (cell.status === "running" && !live.has(cell.msgId!)) {
          return { ...cell, status: "idle" as const, msgId: null, note: reset ? { kind: "interrupted" as const } : cell.note };
        }
        if (reset && cell.status === "queued") {
          return { ...cell, status: "idle" as const, note: { kind: "interrupted" as const } };
        }
        const running = kernel.running.find(item => item.cell === cell.id);
        if (cell.status !== "running" && running !== undefined && (!doc.dirty || cell.source === running.preview)) {
          return { ...cell, status: "running" as const, msgId: running.msgId, note: null };
        }
        return cell;
      });
      const same = cells.every((cell, index) => cell === doc.cells[index]);
      if (reset) {
        return {
          ...doc,
          kernel,
          cells,
          sent: null,
          queue: [],
          ...kernelSnapshot(),
          inputs: {},
          opened: null,
          restarted: restarted && doc.kernel.state !== "restarting",
        };
      }
      const lost = doc.sent !== null && doc.sent.msgId !== null && !live.has(doc.sent.msgId);
      if (lost) return { ...doc, kernel, cells: dropQueue(doc, cells), sent: null, queue: [] };
      return { ...doc, kernel, cells: same ? doc.cells : cells };
    }
    case "accepted": {
      const sent =
        (!message.savedByAction || message.panelId === panelId) && doc.sent !== null && doc.sent.cell === message.cell && doc.sent.msgId === null
          ? { ...doc.sent, msgId: message.msgId }
          : doc.sent;
      return {
        ...mapCell(doc, message.cell, cell => message.source !== undefined && message.source !== cell.source
          ? cell : ({
          ...cell,
          status: "running",
          msgId: message.msgId,
          outputs: [],
          clearPending: false,
          note: null,
        })),
        sent,
        dirty,
        restarted: false,
      };
    }
    case "input":
      return mapCell(doc, message.cell, cell =>
        cell.msgId === message.msgId ? { ...cell, executionCount: message.executionCount } : cell,
      );
    case "output":
      return {
        ...mapCell(doc, message.cell, cell =>
          cell.msgId !== message.msgId
            ? cell
            : {
                ...cell,
                clearPending: false,
                outputs: appendOutput(
                  cell.clearPending ? [] : cell.outputs,
                  message.displayId === undefined ? message.output : { ...message.output, displayId: message.displayId },
                ),
              },
        ),
        dirty,
      };
    case "output_update":
      return {
        ...doc,
        dirty,
        cells: doc.cells.map(cell =>
          cell.msgId === message.msgId && cell.outputs.some(output => output.displayId === message.displayId)
            ? {
                ...cell,
                outputs: cell.outputs.map(output =>
                  output.displayId === message.displayId ? { ...message.output, displayId: message.displayId } : output,
                ),
              }
            : cell,
        ),
      };
    case "clear_output":
      return {
        ...mapCell(doc, message.cell, cell =>
          cell.msgId !== message.msgId ? cell : message.wait ? { ...cell, clearPending: true } : { ...cell, outputs: [] },
        ),
        dirty,
      };
    case "reply": {
      const ours = doc.sent !== null && doc.sent.msgId === message.msgId;
      const next = mapCell(doc, message.cell, cell =>
        cell.msgId !== message.msgId || stale
          ? cell
          : {
              ...cell,
              status: "idle",
              msgId: null,
              clearPending: false,
              executionCount: message.status === "aborted" ? cell.executionCount : message.executionCount,
              note: message.status === "interrupted" ? { kind: "interrupted" } : null,
            },
      );
      if (!stale && message.saved && message.savedVersion && message.projectDigest) {
        next.version = message.savedVersion;
        next.projectDigest = message.projectDigest;
      }
      if (!ours) return { ...next, dirty };
      const stopped = message.status !== "ok" || stale || message.saved === false;
      return {
        ...next,
        dirty,
        sent: null,
        queue: stopped ? [] : next.queue,
        cells: stopped
          ? next.cells.map(cell => (doc.queue.some(item => item.cell === cell.id) ? { ...cell, status: "idle" } : cell))
          : next.cells,
      };
    }
    case "variables":
      return kernelLive(doc.kernel.state) ? { ...doc, ...kernelSnapshot(message) } : doc;
    case "variable_table":
      return kernelLive(doc.kernel.state) ? { ...doc, opened: { name: message.name, table: message.table } } : doc;
    case "input_request":
      return { ...doc, inputs: { ...doc.inputs, [message.cellId]: { prompt: message.prompt, password: message.password } } };
    case "input_done": {
      const { [message.cellId]: _gone, ...rest } = doc.inputs;
      return { ...doc, inputs: rest };
    }
    default:
      return doc;
  }
}

/** Queues cells to run here, in order, with their text as it is now. */
export function enqueue(doc: Doc, ids: string[]): Doc {
  const runnable = ids.filter(id => {
    const cell = doc.cells.find(item => item.id === id);
    return cell !== undefined && cell.type === "code" && cell.source.trim() !== "";
  });
  const queue = [...doc.queue, ...runnable.map(id => ({ cell: id, code: doc.cells.find(cell => cell.id === id)!.source }))];
  return {
    ...doc,
    queue,
    cells: doc.cells.map(cell => (runnable.includes(cell.id) && cell.status === "idle" ? { ...cell, status: "queued", note: null } : cell)),
  };
}

/** The next cell to send when nothing of this panel's is in the kernel, or null. */
export function nextToSend(doc: Doc): { doc: Doc; send: { cell: string; code: string } } | null {
  if (doc.sent !== null || doc.queue.length === 0 || !doc.connected) return null;
  const [first, ...rest] = doc.queue;
  return { doc: { ...doc, sent: { ...first, msgId: null }, queue: rest }, send: first };
}

const dropQueue = (doc: Doc, cells: Cell[]): Cell[] =>
  cells.map(cell => (cell.status === "queued" && doc.queue.some(item => item.cell === cell.id) ? { ...cell, status: "idle" } : cell));

export function refused(doc: Doc, cellId: string, code: string, message: string): Doc {
  const cells = doc.cells.map(cell =>
    cell.id === cellId ? { ...cell, status: "idle" as const, note: { kind: "blocked" as const, code, message } } : cell,
  );
  if (doc.sent === null || doc.sent.cell !== cellId) return { ...doc, cells };
  return { ...doc, sent: null, queue: [], cells: dropQueue(doc, cells) };
}

export function disconnected(doc: Doc): Doc {
  if (doc.sent === null || doc.sent.msgId !== null) return { ...doc, connected: false };
  const cellId = doc.sent.cell;
  return {
    ...doc,
    connected: false,
    sent: null,
    queue: [],
    cells: dropQueue(doc, doc.cells.map(cell => (cell.id === cellId && cell.status === "queued" ? { ...cell, status: "idle" as const } : cell))),
  };
}

export const busyCells = (doc: Doc) => doc.cells.filter(cell => cell.status !== "idle");

/** Jupyter counts cursor positions in code points; the editor counts UTF-16 units. */
export function toCodePoints(text: string, offset: number): number {
  return [...text.slice(0, offset)].length;
}
export function toUnits(text: string, points: number): number {
  return [...text].slice(0, points).join("").length;
}

export type ExtractKind = "signal" | "allocation" | "strategy";

export interface ExtractLibraryRead {
  key: string;
  name: string | null;
  version: number | null;
  versionId: string | null;
  resolved: boolean;
}

export interface ExtractPreview {
  expectedVersion: number;
  expectedProjectDigest: string;
  previewDigest: string;
  parameters: { name: string; default: Json }[];
  valid: boolean;
  targetKind: ExtractKind;
  cellCount: number;
  code: string;
  data: {
    symbols?: string[] | null;
    list?: string | null;
    index?: { symbol: string } | null;
    adjustment?: string;
    extras?: string[];
    timeframe?: string | null;
    start?: string | null;
    end?: string | null;
  };
  libraryInputs: Record<string, string>;
  libraryReads: ExtractLibraryRead[];
  unresolvedLibraryInputs: string[];
  runs: { strategy?: string; runId?: string }[];
  conflicts: string[];
  notTaken: string[];
}

export type PackageStatus = PackagesStatusResult;

function normalizeKernelInfo(objectId: string, raw: Record<string, unknown>): KernelView {
  const py = typeof raw.pythonVersion === "string" ? raw.pythonVersion : "3.13";
  const mode = raw.mode === "overlay" ? "overlay" : "host";
  return {
    objectId,
    sessionId: typeof raw.sessionId === "string" ? raw.sessionId : null,
    state: (typeof raw.state === "string" ? raw.state : "stopped") as KernelState,
    message: typeof raw.message === "string" ? raw.message : null,
    busy: Boolean(raw.busy),
    running: Array.isArray(raw.running) ? (raw.running as KernelView["running"]) : [],
    panels: typeof raw.panels === "number" ? raw.panels : 0,
    pythonVersion: py,
    mode,
    environment: { pythonVersion: py, mode, preparation: null },
  };
}

export const notebookApi = (ctx: ModuleContext) => {
  const quant = createClient(ctx);

  return {
    read: async (id: string, name = ""): Promise<NotebookRead> => {
      const [document, kernel] = await Promise.all([
        route<Pick<NotebookRead, "objectId" | "version" | "projectDigest" | "notebook" | "autoRunCellId">>(ctx, "GET", at`/notebooks/${id}`),
        quant.read_object({ objectId: id, part: "kernel" }) as Promise<Record<string, unknown>>,
      ]);
      return { ...document, name, kernel: normalizeKernelInfo(id, kernel),
        variables: kernel.variables as Variable[], loaded: kernel.loaded as Loaded[],
        memory: kernel.memory as number | null, startedAt: kernel.startedAt as number | null };
    },

    save: (id: string, notebook: NotebookModel, expectedVersion: number, expectedProjectDigest: string) =>
      route<{ objectId: string; version: number; projectDigest: string }>(
        ctx, "PUT", at`/notebooks/${id}`, { notebook, expectedVersion, expectedProjectDigest },
      ),

    kernel: async (id: string): Promise<KernelView> => {
      const res = (await quant.read_object({ objectId: id, part: "kernel" })) as Record<string, unknown>;
      return normalizeKernelInfo(id, res);
    },

    variableTable: async (id: string, variableName: string, cursor?: string): Promise<TableData | null> => {
      const res = (await quant.read_object({
        objectId: id,
        part: "kernel",
        variableName,
        ...(cursor ? { cursor } : {}),
        limit: 100,
      })) as Record<string, unknown>;
      if (!res.found) return null;
      const shape = Array.isArray(res.shape) && res.shape.length >= 2
        ? ([Number(res.shape[0]), Number(res.shape[1])] as [number, number])
        : ([Array.isArray(res.rows) ? res.rows.length : 0, Array.isArray(res.columns) ? res.columns.length : 0] as [number, number]);
      const rawCols = Array.isArray(res.columns) ? res.columns : [];
      const columns: TableData["columns"] = rawCols.map(c =>
        c && typeof c === "object"
          ? {
              name: String((c as Record<string, unknown>).name ?? ""),
              type: ((c as Record<string, unknown>).type ?? "text") as TableData["columns"][number]["type"],
              missing: Number((c as Record<string, unknown>).missing ?? 0),
              ...(Array.isArray((c as Record<string, unknown>).hist)
                ? { hist: (c as Record<string, unknown>).hist as number[] }
                : {}),
            }
          : { name: String(c), type: "text", missing: 0 },
      );
      return {
        shape,
        columns,
        offset: Number(cursor ?? 0),
        nextCursor: res.nextCursor as string | null,
        rows: Array.isArray(res.rows) ? (res.rows as Json[][]) : [],
        size: typeof res.size === "number" ? res.size : null,
      };
    },

    controlKernel: (id: string, op: "interrupt" | "stop" | "restart", kernel: KernelView) =>
      quant.control_notebook_kernel({ objectId: id, op, sessionId: kernel.sessionId,
        ...(op === "interrupt" && { executionId: kernel.running[0]?.msgId }) }),

    stop: (id: string) => quant.control_notebook_kernel({ objectId: id, op: "stop" }),

    packages: async (): Promise<PackageStatus> => {
      const res = await quant.read_resources({ part: "packages" });
      return res as unknown as PackageStatus;
    },

    library: async () => ({ items: await allPages(async cursor => {
      const page = await quant.read_library({ limit: 200, cursor });
      return { items: page.items!, total: page.total!, nextCursor: page.nextCursor };
    }) }),

    previewExtract: async (notebookId: string, cells: string[], targetKind: ExtractKind): Promise<ExtractPreview> => {
      const res = (await quant.validate_object({
        mode: "notebook_extract",
        objectId: notebookId,
        cells,
        targetKind,
      })) as Record<string, unknown>;
      return {
        valid: res.valid === true,
        expectedVersion: res.expectedVersion as number,
        expectedProjectDigest: res.expectedProjectDigest as string,
        previewDigest: res.previewDigest as string,
        parameters: res.parameters as ExtractPreview["parameters"],
        targetKind: (res.targetKind as ExtractKind) ?? targetKind,
        cellCount: typeof res.cellCount === "number" ? res.cellCount : cells.length,
        code: String(res.code ?? ""),
        data: (res.data && typeof res.data === "object" ? res.data : {}) as ExtractPreview["data"],
        libraryInputs: (res.libraryInputs && typeof res.libraryInputs === "object" ? res.libraryInputs : {}) as Record<string, string>,
        libraryReads: Array.isArray(res.libraryReads) ? (res.libraryReads as ExtractLibraryRead[]) : [],
        unresolvedLibraryInputs: Array.isArray(res.unresolvedLibraryInputs)
          ? res.unresolvedLibraryInputs.map(String)
          : [],
        runs: Array.isArray(res.runs) ? (res.runs as ExtractPreview["runs"]) : [],
        conflicts: Array.isArray(res.conflicts) ? res.conflicts.map(String) : [],
        notTaken: Array.isArray(res.notTaken) ? res.notTaken.map(String) : [],
      };
    },

    createFromNotebook: async (
      notebookId: string,
      cells: string[],
      preview: ExtractPreview,
      name: string,
    ): Promise<{ objectId: string; name: string; notTaken?: string[] }> => {
      const created = await quant.create_object({
        kind: preview.targetKind,
        name,
        fromNotebook: { objectId: notebookId, cells, expectedVersion: preview.expectedVersion,
          expectedProjectDigest: preview.expectedProjectDigest, previewDigest: preview.previewDigest },
      });
      return {
        objectId: created.objectId,
        name: created.name,
        notTaken: Array.isArray((created as Record<string, unknown>).notTaken)
          ? ((created as Record<string, unknown>).notTaken as string[])
          : undefined,
      };
    },
  };
};

export type NotebookApi = ReturnType<typeof notebookApi>;

/** The panel's socket to the notebook's kernel. */
export class KernelSocket {
  private socket: WebSocket | null = null;
  private closed = false;
  private retry: ReturnType<typeof setTimeout> | null = null;
  private delay = 1000;
  constructor(
    private open: () => WebSocket,
    private onMessage: (message: HostMessage) => void,
    private onConnected: (connected: boolean) => void,
  ) {
    this.connect();
  }
  private connect() {
    const socket = (this.socket = this.open());
    socket.onopen = () => {
      this.delay = 1000;
      this.onConnected(true);
    };
    socket.onmessage = event => this.onMessage(JSON.parse(String(event.data)) as HostMessage);
    socket.onclose = () => {
      if (this.socket !== socket) return;
      this.socket = null;
      this.onConnected(false);
      if (this.closed) return;
      this.retry = setTimeout(() => {
        this.retry = null;
        if (!this.closed) this.connect();
      }, this.delay);
      this.delay = Math.min(this.delay * 2, 10000);
    };
  }
  send(message: PanelMessage) {
    if (this.socket === null || this.socket.readyState !== WebSocket.OPEN) {
      throw new Error(t("The kernel connection is not open."));
    }
    this.socket.send(JSON.stringify(message));
  }
  close() {
    this.closed = true;
    if (this.retry !== null) clearTimeout(this.retry);
    const socket = this.socket;
    this.socket = null;
    if (socket !== null) socket.close();
  }
}
