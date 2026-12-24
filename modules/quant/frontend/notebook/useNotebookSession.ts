/* Notebook document lifecycle, kernel WebSocket messaging, autosave/conflict recovery, and cell actions hooks. */
import { t } from "../i18n";
import { useEffect, useMemo, useRef, useState, type Dispatch, type MutableRefObject, type SetStateAction } from "react";
import { ContractError, type LeaveDecision, type ModuleContext } from "@talyx/sdk";
import { stripAnsi } from "../ansi";
import {
  KernelSocket,
  blankCell,
  busyCells,
  disconnected,
  enqueue,
  fileModel,
  kernelControls,
  kernelLive,
  nextToSend,
  notebookApi,
  openDoc,
  receive,
  refused,
  toCodePoints,
  toUnits,
  type Cell,
  type CellType,
  type Doc,
  type ExtractKind,
  type ExtractPreview,
  type HostMessage,
  type NotebookApi,
} from "../notebook";
import { useEvent, type Api, type ObjectDetail } from "../objects";
import type { PanelHost } from "../QuantShell";
import { at } from "../types";
import { createAutosave } from "./autosave";
import { COMPLETION_KINDS, jupyterMeta, outputsHidden, type Actions, type Answer } from "./kernelLabel";
import type { OpenedFrom } from "./RunBand";
import { libraryEntries, type LibraryEntry } from "./SidePanel";

const SAVE_PAUSE = 4000;
const SAVE_AT_MOST = 20000;

export type SaveState = "idle" | "saving" | "conflict" | "failed";
export type ExtractState = { kind: ExtractKind; preview: ExtractPreview | null; failure: string | null; busy?: boolean };
type RequestEntry = { cell: string; requestId: string; value: string; kind: "complete" | "inspect" };

export function useSourceRunInfo(api: Api, sourceRunId?: string, sourceCell?: number | null) {
  const [runGone, setRunGone] = useState(false);
  const [resolvedFrom, setResolvedFrom] = useState<OpenedFrom | null>(null);

  useEffect(() => {
    if (!sourceRunId) {
      setResolvedFrom(null);
      setRunGone(false);
      return;
    }
    let live = true;
    void api.run(sourceRunId, sourceCell).then(
      found => {
        if (!live) return;
        setRunGone(false);
        setResolvedFrom({
          runId: sourceRunId,
          objectId: found.objectId,
          cell: sourceCell,
          cellLabel: found.cellLabel ?? undefined,
          objectName: found.summary.name,
          number: found.number,
          at: found.summary.createdAt || undefined,
        });
      },
      reason => {
        if (!live) return;
        setRunGone(reason instanceof ContractError && reason.code === "not_found");
        setResolvedFrom({
          runId: sourceRunId,
          cell: sourceCell,
          deleted: reason instanceof ContractError && reason.code === "not_found",
        });
      },
    );
    return () => { live = false; };
  }, [api, sourceRunId, sourceCell]);

  return { runGone, resolvedFrom };
}

export function applyKernelMessage(
  message: HostMessage,
  deps: {
    panelKey: string;
    socket: MutableRefObject<KernelSocket | null>;
    requests: MutableRefObject<Map<number, RequestEntry>>;
    change(update: (doc: Doc) => Doc): void;
    setAnswers: Dispatch<SetStateAction<Record<string, Answer>>>;
    setError(value: string | null): void;
  },
) {
  const answer = (id: number, value: (request: { requestId: string; value: string }) => Answer) => {
    const request = deps.requests.current.get(id);
    if (request === undefined) return;
    deps.requests.current.delete(id);
    deps.setAnswers(current => ({ ...current, [request.cell]: value(request) }));
  };

  if (message.type === "complete_reply") {
    answer(message.id, request => ({
      requestId: request.requestId,
      kind: "complete",
      start: toUnits(request.value, message.cursor_start),
      end: toUnits(request.value, message.cursor_end),
      items:
        message.status !== "ok"
          ? []
          : message.matches.slice(0, 2000).map((label, index) => {
              const types = message.metadata._jupyter_types_experimental;
              const type = types === undefined || types[index] === undefined ? undefined : types[index].type;
              return type !== undefined && type in COMPLETION_KINDS ? { label, kind: COMPLETION_KINDS[type] } : { label };
            }),
    }));
  } else if (message.type === "inspect_reply") {
    answer(message.id, request => ({
      requestId: request.requestId,
      kind: "inspect",
      text:
        message.status === "ok" && message.found && typeof message.data["text/plain"] === "string"
          ? stripAnsi(message.data["text/plain"])
          : null,
    }));
  } else if (message.type === "error") {
    if (message.op === "execute" && message.cell !== undefined) {
      deps.change(current => refused(current, message.cell!, message.code, message.message));
    } else if ((message.op === "complete" || message.op === "inspect") && message.id !== undefined) {
      answer(message.id, request =>
        message.op === "complete"
          ? { requestId: request.requestId, kind: "complete", start: 0, end: 0, items: [] }
          : { requestId: request.requestId, kind: "inspect", text: null },
      );
    } else {
      if (message.op === "connect") deps.socket.current!.close();
      deps.setError(message.message);
    }
  } else {
    if (message.type === "reply" && message.saveError) deps.setError(message.saveError);
    deps.change(current => receive(current, message, deps.panelKey));
  }
}

function exportNotebookDraft(doc: Doc) {
  const blob = new Blob([JSON.stringify(fileModel(doc), null, 2)], { type: "application/json" });
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = doc.name + ".draft.json";
  link.click();
  URL.revokeObjectURL(link.href);
}

function useNotebookLeaveGuard(host: PanelHost, docRef: MutableRefObject<Doc | null>) {
  useEffect(() => {
    host.leave.guard = (): LeaveDecision => {
      const current = docRef.current;
      if (current === null) return { decision: "allow" };
      const cells = busyCells(current);
      const others = current.kernel.panels - (current.connected ? 1 : 0);
      if (cells.length === 0 || others > 0) return { decision: "allow" };
      const lines = cells.map(cell => `• ${cell.source.split("\n").find(line => line.trim()) ?? ""}`.slice(0, 90));
      return {
        decision: "confirm",
        message:
          cells.length === 1
            ? t("{name} is still running a cell:\n{lines}\n\nClose it and stop the kernel? Its variables are lost.", {
                name: current.name,
                lines: lines.join("\n"),
              })
            : t("{name} is still running {cellsCount} cells:\n{lines}\n\nClose it and stop the kernel? Its variables are lost.", {
                name: current.name,
                cellsCount: cells.length,
                lines: lines.join("\n"),
              }),
      };
    };
    return () => { host.leave.guard = null; };
  }, []);
}

function useNotebookPersistence(opts: {
  ctx: ModuleContext;
  host: PanelHost;
  nb: NotebookApi;
  lasting: NotebookApi;
  detail: ObjectDetail;
  doc: Doc | null;
  docRef: MutableRefObject<Doc | null>;
  socket: MutableRefObject<KernelSocket | null>;
  saving: SaveState;
  savingRef: MutableRefObject<SaveState>;
  setSaving(next: SaveState): void;
  change(update: (doc: Doc) => Doc): void;
  setError(value: string | null): void;
  fail(reason: unknown): void;
}) {
  const { ctx, host, nb, lasting, detail, doc, docRef, socket, saving, savingRef, setSaving, change, setError, fail } = opts;
  const savingTask = useRef<Promise<boolean> | null>(null);

  const save = (): boolean | Promise<boolean> => {
    if (savingTask.current) return savingTask.current;
    if (!docRef.current?.dirty) return true;
    if (savingRef.current === "conflict") return false;
    const flush = async () => {
      savingRef.current = "saving";
      setSaving("saving");
      try {
        while (docRef.current?.dirty) {
          const current = docRef.current;
          const saved = await lasting.save(current.objectId, fileModel(current), current.version, current.projectDigest);
          if (docRef.current?.objectId !== current.objectId) return false;
          change(latest => ({
            ...latest,
            autoRunCellId: null,
            version: saved.version,
            projectDigest: saved.projectDigest,
            dirty: latest.cells !== current.cells || latest.metadata !== current.metadata,
          }));
        }
        setError(null);
        return true;
      } catch (reason) {
        if (reason instanceof ContractError && reason.code === "conflict") savingRef.current = "conflict";
        else { savingRef.current = "failed"; fail(reason); }
        return false;
      } finally {
        if (savingRef.current === "saving") savingRef.current = "idle";
        setSaving(savingRef.current);
        savingTask.current = null;
        if (savingRef.current === "idle" && !docRef.current?.dirty) change(current => current);
      }
    };
    savingTask.current = flush();
    return savingTask.current;
  };

  useEffect(() => {
    host.flush.current = save;
    return () => { host.flush.current = null; };
  }, [host, detail.id]);

  const reload = async (discardEdits = false) => {
    const before = docRef.current?.cells;
    const read = await nb.read(detail.id, detail.name);
    const latest = docRef.current;
    if (!latest || latest.objectId !== read.objectId || latest.version > read.version) return;
    if ((!discardEdits || latest.cells !== before) && latest.dirty) {
      savingRef.current = "conflict";
      setSaving("conflict");
      return;
    }
    const fresh = openDoc(read);
    change(current => ({
      ...current,
      version: fresh.version,
      autoRunCellId: fresh.autoRunCellId,
      projectDigest: fresh.projectDigest,
      extra: fresh.extra,
      metadata: fresh.metadata,
      dirty: false,
      cells: fresh.cells.map(cell => {
        const old = current.cells.find(item => item.id === cell.id);
        return old !== undefined && old.status !== "idle" ? { ...cell, status: old.status, msgId: old.msgId } : cell;
      }),
    }));
    savingRef.current = "idle";
    setSaving("idle");
  };

  const dirty = doc !== null && doc.dirty;
  const cellsKey = doc === null ? null : doc.cells;
  const saveRef = useRef<() => void>(() => undefined);
  saveRef.current = () => { if (savingRef.current === "idle") void save(); };
  const autosave = useMemo(() => createAutosave({ pause: SAVE_PAUSE, atMost: SAVE_AT_MOST, save: () => saveRef.current() }), []);
  useEffect(() => { if (dirty && saving === "idle") autosave.touch(); }, [dirty, cellsKey, saving, autosave]);
  useEffect(() => () => autosave.cancel(), [autosave]);

  useEvent(ctx, "quant.object_changed", payload => {
    const event = payload as { objectId: string };
    const current = docRef.current;
    if (!current || event.objectId !== current.objectId || current.kernel.busy || savingRef.current !== "idle") return;
    void reload().catch(fail);
  });

  useNotebookLeaveGuard(host, docRef);

  const leave = () => {
    const connection = socket.current;
    const current = docRef.current;
    const { reason, confirmed: agreed } = host.leave;
    host.leave.confirmed = false;
    if (connection === null || current === null) return;
    if (reason !== "close") host.detached.set(current.objectId, { name: current.name, running: busyCells(current).length });
    void (async () => {
      try {
        if (current.dirty && !await save()) return;
        if (reason !== "close") return;
        const kernel = await lasting.kernel(current.objectId);
        const others = kernel.panels - (current.connected ? 1 : 0);
        if (others <= 0 && (kernel.running.length === 0 || agreed)) await lasting.stop(current.objectId);
      } finally {
        connection.close();
      }
    })().catch(reason => console.error(t("Closing the notebook failed"), reason));
  };

  return { save, reload, exportDraft: () => exportNotebookDraft(docRef.current!), autosave, leave };
}

function useCellActionProxy(opts: {
  doc: Doc | null;
  docRef: MutableRefObject<Doc | null>;
  sequence: MutableRefObject<number>;
  requests: MutableRefObject<Map<number, RequestEntry>>;
  setActive(id: string | null): void;
  setTicked: Dispatch<SetStateAction<string[]>>;
  change(update: (doc: Doc) => Doc): void;
  send(message: Parameters<KernelSocket["send"]>[0]): void;
  save(): boolean | Promise<boolean>;
  focusCell(id: string): void;
  runCells(ids: string[]): void;
  runAndAdvance(id: string, insert: boolean): void;
  interruptKernel(): void;
  onPackages(): void;
}) {
  const { doc, docRef, sequence, requests, setActive, setTicked, change, send, save, focusCell, runCells, runAndAdvance, interruptKernel, onPackages } = opts;
  const mapCell = (id: string, update: (cell: Cell) => Cell) =>
    change(current => ({ ...current, dirty: true, cells: current.cells.map(cell => (cell.id === id ? update(cell) : cell)) }));
  const controls = doc && kernelControls(doc);
  const actionsRef = useRef<Actions>(null!);
  actionsRef.current = {
    edit: (id, value) => {
      const cell = docRef.current!.cells.find(item => item.id === id);
      if (cell !== undefined && cell.source !== value) mapCell(id, item => ({ ...item, source: value, outputs: [], executionCount: null, msgId: null }));
    },
    focus: id => setActive(id),
    key: (id, key) => {
      if (key === "Ctrl+S") void save();
      else if (docRef.current?.cells.find(cell => cell.id === id)?.type === "code" && !controls?.canRun) return;
      else if (key === "Ctrl+Enter") runCells([id]);
      else runAndAdvance(id, key === "Alt+Enter");
    },
    ask: (id, kind, request) => {
      const number = ++sequence.current;
      requests.current.set(number, { cell: id, kind, requestId: request.requestId, value: request.value });
      send({ op: kind, id: number, code: request.value, cursor: toCodePoints(request.value, request.offset) });
    },
    run: id => runCells([id]),
    move: (id, by) =>
      change(current => {
        const index = current.cells.findIndex(cell => cell.id === id);
        const target = index + by;
        if (target < 0 || target >= current.cells.length) return current;
        const cells = [...current.cells];
        [cells[index], cells[target]] = [cells[target], cells[index]];
        return { ...current, cells, dirty: true };
      }),
    remove: id => change(current => ({ ...current, dirty: true, cells: current.cells.filter(cell => cell.id !== id) })),
    convert: (id, type) => mapCell(id, cell => ({ ...cell, type, outputs: [], executionCount: null, note: null, editing: true })),
    clear: id => mapCell(id, cell => ({ ...cell, outputs: [], executionCount: null, note: null })),
    editMarkdown: id => { mapCell(id, cell => ({ ...cell, editing: true })); focusCell(id); },
    toggleOutput: id =>
      mapCell(id, cell => ({
        ...cell,
        metadata: { ...cell.metadata, jupyter: { ...jupyterMeta(cell), outputs_hidden: !outputsHidden(cell) } },
      })),
    packages: () => onPackages(),
    interrupt: interruptKernel,
    tick: id => setTicked(current => (current.includes(id) ? current.filter(item => item !== id) : [...current, id])),
    reply: (id, value) => send({ op: "input_reply", cell: id, value }),
  };
  const stable = useMemo<Actions>(
    () =>
      new Proxy({} as Actions, {
        get: (_target, name: keyof Actions) => (...args: never[]) => (actionsRef.current[name] as (...items: never[]) => void)(...args),
      }),
    [],
  );
  return { controls, stable };
}

function useNotebookCommands(opts: {
  nb: NotebookApi;
  detail: ObjectDetail;
  doc: Doc | null;
  docRef: MutableRefObject<Doc | null>;
  active: string | null;
  setActive(id: string | null): void;
  setFocus(next: { cell: string; id: string } | null): void;
  sequence: MutableRefObject<number>;
  requests: MutableRefObject<Map<number, RequestEntry>>;
  variableRequest: MutableRefObject<number>;
  ticked: string[];
  setTicked: Dispatch<SetStateAction<string[]>>;
  extractSeq: MutableRefObject<number>;
  setExtract: Dispatch<SetStateAction<ExtractState | null>>;
  setPackagesChanged(value: boolean): void;
  setError(value: string | null): void;
  fail(reason: unknown): void;
  change(update: (doc: Doc) => Doc): void;
  send(message: Parameters<KernelSocket["send"]>[0]): void;
  save(): boolean | Promise<boolean>;
  cancelAutosave(): void;
  onPackages(): void;
}) {
  const {
    nb, detail, doc, docRef, active, setActive, setFocus, sequence, requests, variableRequest,
    ticked, setTicked, extractSeq, setExtract, setPackagesChanged, setError, fail, change, send, save, cancelAutosave, onPackages,
  } = opts;

  const focusCell = (id: string) => { setActive(id); setFocus({ cell: id, id: String(++sequence.current) }); };
  const insertAfter = (id: string | null, type: CellType = "code") => {
    const cell = blankCell(type);
    change(current => {
      const index = id === null ? current.cells.length : current.cells.findIndex(item => item.id === id) + 1;
      return { ...current, dirty: true, cells: [...current.cells.slice(0, index), cell, ...current.cells.slice(index)] };
    });
    focusCell(cell.id);
  };
  const runCellsNow = (ids: string[]) =>
    change(current =>
      enqueue(
        {
          ...current,
          cells: current.cells.map(cell =>
            ids.includes(cell.id) && cell.type === "markdown" && cell.source.trim() ? { ...cell, editing: false } : cell,
          ),
        },
        ids,
      ),
    );
  const runCells = (ids: string[]) => {
    cancelAutosave();
    void Promise.resolve(save()).then(ok => {
      if (ok && docRef.current?.objectId === detail.id && !docRef.current.dirty) runCellsNow(ids);
    });
  };
  const runAll = () => runCells(docRef.current!.cells.map(cell => cell.id));
  const runAndAdvance = (id: string, insert: boolean) => {
    const cells = docRef.current!.cells;
    const index = cells.findIndex(cell => cell.id === id);
    if (insert || index === cells.length - 1) insertAfter(id);
    else focusCell(cells[index + 1].id);
    runCells([id]);
  };
  const interruptKernel = () => {
    const current = docRef.current!;
    if (!current.kernel.running.length) {
      change(item => ({
        ...item,
        queue: [],
        cells: item.cells.map(cell => (cell.status === "queued" ? { ...cell, status: "idle" } : cell)),
      }));
      return;
    }
    void nb.controlKernel(detail.id, "interrupt", current.kernel).catch(fail);
  };
  const controlKernel = async (op: "stop" | "restart") => {
    if (!await save()) return;
    const current = docRef.current;
    if (!current || current.objectId !== detail.id) return;
    await nb.controlKernel(detail.id, op, current.kernel);
    setPackagesChanged(false);
    change(latest => ({
      ...latest,
      queue: [],
      sent: null,
      cells: latest.cells.map(cell => ({ ...cell, status: "idle", msgId: null })),
    }));
  };
  const openVariable = (name: string, cursor?: string) => {
    const request = ++variableRequest.current;
    const epoch = docRef.current!.kernel.sessionId;
    void nb.variableTable(detail.id, name, cursor).then(table => {
      const current = docRef.current;
      if (request === variableRequest.current && current && epoch === current.kernel.sessionId && kernelLive(current.kernel.state)) {
        change(item => ({ ...item, opened: { name, table } }));
      }
    }).catch(fail);
  };
  const closeVariable = () => { variableRequest.current++; change(current => ({ ...current, opened: null })); };
  const insertLine = (line: string) => {
    const current = docRef.current!;
    const atCell = current.cells.find(cell => cell.id === active);
    if (atCell !== undefined && atCell.type === "code" && atCell.source.trim() === "") {
      change(latest => ({ ...latest, dirty: true, cells: latest.cells.map(cell => (cell.id === atCell.id ? { ...cell, source: line } : cell)) }));
      focusCell(atCell.id);
      return;
    }
    const cell = blankCell("code", line);
    change(latest => {
      const index = atCell === undefined ? latest.cells.length : latest.cells.findIndex(item => item.id === atCell.id) + 1;
      return { ...latest, dirty: true, cells: [...latest.cells.slice(0, index), cell, ...latest.cells.slice(index)] };
    });
    focusCell(cell.id);
  };
  const openExtract = (kind: ExtractKind = "signal") => {
    if (ticked.length === 0) { setError(t("Select the cells to take: tick them in the left margin")); return; }
    const seq = ++extractSeq.current;
    setExtract({ kind, preview: null, failure: null, busy: false });
    Promise.resolve(save())
      .then(ok => {
        if (!ok) throw new Error(t("Save the notebook before extracting."));
        return nb.previewExtract(detail.id, ticked, kind);
      })
      .then(
        preview => { if (seq === extractSeq.current) setExtract(current => (current === null ? null : { ...current, preview })); },
        reason => {
          if (seq === extractSeq.current) {
            setExtract(current => (current === null ? null : { ...current, failure: reason instanceof Error ? reason.message : String(reason) }));
          }
        },
      );
  };

  const { controls, stable } = useCellActionProxy({
    doc, docRef, sequence, requests, setActive, setTicked, change, send, save,
    focusCell, runCells, runAndAdvance, interruptKernel, onPackages,
  });

  return {
    controls, insertAfter, runCells, runAll, interruptKernel, controlKernel,
    openVariable, closeVariable, insertLine, openExtract, stable,
  };
}

export function useNotebookSession({
  ctx,
  host,
  detail,
  panelKey,
  onPackages,
}: {
  ctx: ModuleContext;
  host: PanelHost;
  detail: ObjectDetail;
  panelKey: string;
  onPackages(): void;
}) {
  const nb = useMemo(() => notebookApi(ctx), [ctx]);
  const lasting = useMemo(() => notebookApi(host.module), [host.module]);
  const [doc, setDoc] = useState<Doc | null>(null);
  const docRef = useRef<Doc | null>(null);
  const socket = useRef<KernelSocket | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [active, setActive] = useState<string | null>(null);
  const [focus, setFocus] = useState<{ cell: string; id: string } | null>(null);
  const [answers, setAnswers] = useState<Record<string, Answer>>({});
  const requests = useRef(new Map<number, RequestEntry>());
  const sequence = useRef(0);
  const [packagesChanged, setPackagesChanged] = useState(false);
  const [saving, setSaving] = useState<SaveState>("idle");
  const savingRef = useRef<SaveState>("idle");
  const variableRequest = useRef(0);
  const [library, setLibrary] = useState<LibraryEntry[]>([]);
  const [ticked, setTicked] = useState<string[]>([]);
  const [extractMode, setExtractMode] = useState(false);
  const [extract, setExtract] = useState<ExtractState | null>(null);
  const extractSeq = useRef(0);
  const autoRan = useRef(false);
  const fail = (reason: unknown) => setError(reason instanceof Error ? reason.message : String(reason));

  const change = (update: (current: Doc) => Doc) => {
    const current = docRef.current;
    if (current === null) return;
    let next = update(current);
    const step = next.dirty || savingRef.current !== "idle" || !next.kernel.sessionId ? null : nextToSend(next);
    if (step !== null) {
      next = step.doc;
      try {
        socket.current!.send({
          op: "execute",
          ...step.send,
          sessionId: next.kernel.sessionId,
          expectedVersion: next.version,
          expectedProjectDigest: next.projectDigest,
        });
      } catch (reason) {
        next = disconnected(next);
        fail(reason);
      }
    }
    docRef.current = next;
    setDoc(next);
  };

  const send = (message: Parameters<KernelSocket["send"]>[0]) => {
    try { socket.current!.send(message); } catch (reason) { fail(reason); }
  };

  const handler = useRef<(message: HostMessage) => void>(() => undefined);
  handler.current = message => applyKernelMessage(message, { panelKey, socket, requests, change, setAnswers, setError });

  const persistence = useNotebookPersistence({
    ctx, host, nb, lasting, detail, doc, docRef, socket, saving, savingRef, setSaving, change, setError, fail,
  });

  useEffect(() => {
    let live = true;
    docRef.current = null;
    autoRan.current = false;
    variableRequest.current++;
    savingRef.current = "idle";
    setSaving("idle");
    extractSeq.current += 1;
    setDoc(null);
    setTicked([]);
    setExtract(null);
    setError(null);
    setPackagesChanged(false);
    setActive(null);
    setFocus(null);
    host.detached.delete(detail.id);
    void nb.read(detail.id, detail.name).then(
      read => {
        if (!live) return;
        docRef.current = openDoc(read);
        setDoc(docRef.current);
        socket.current = new KernelSocket(
          () => host.module.routes.websocket(at`/notebooks/${detail.id}/kernel/socket` + `?panel=${encodeURIComponent(panelKey)}`),
          message => handler.current(message),
          connected => change(current => (connected ? { ...current, connected: true } : disconnected(current))),
        );
      },
      reason => { if (live) fail(reason); },
    );
    return () => { live = false; persistence.leave(); };
  }, [detail.id]);

  useEffect(() => {
    void nb.library().then(listing => setLibrary(libraryEntries(listing)), fail);
  }, [detail.id]);
  useEvent(ctx, "quant.library_changed", () => void nb.library().then(listing => setLibrary(libraryEntries(listing)), fail));
  useEvent(ctx, "quant.packages_changed", payload => {
    const ev = payload as { state?: string } | null;
    if (ev?.state === "completed") setPackagesChanged(true);
  });

  const running = doc === null ? [] : busyCells(doc);
  useEffect(() => {
    if (running.length === 0) return;
    let live = true;
    const timer = setInterval(
      () =>
        void nb.kernel(detail.id).then(
          view => { if (live) change(current => ({ ...current, kernel: { ...current.kernel, panels: view.panels } })); },
          () => undefined,
        ),
      3000,
    );
    return () => { live = false; clearInterval(timer); };
  }, [running.length > 0, detail.id]);

  const commands = useNotebookCommands({
    nb, detail, doc, docRef, active, setActive, setFocus, sequence, requests, variableRequest,
    ticked, setTicked, extractSeq, setExtract, setPackagesChanged, setError, fail, change, send,
    save: persistence.save, cancelAutosave: () => persistence.autosave.cancel(), onPackages,
  });

  return {
    nb, doc, docRef, autoRan, error, setError, fail, active, focus, answers,
    packagesChanged, saving, library, ticked, setTicked, extractMode, setExtractMode, extract, setExtract, extractSeq,
    change, ...commands, save: persistence.save, reload: persistence.reload, exportDraft: persistence.exportDraft,
  };
}
