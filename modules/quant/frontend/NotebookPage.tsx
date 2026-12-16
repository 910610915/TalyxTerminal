import { usePanelBack } from "@talyx/sdk";
import { t } from "./i18n";
import { memo, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  ContractError,
  ModuleView,
  TxButton,
  TxCheckbox,
  TxDialog,
  TxIcon,
  TxIconButton,
  TxInput,
  TxMenu,
  type Json,
  type LeaveDecision,
  type ModuleContext,
  type TxMenuItem,
} from "@talyx/sdk";
import type { ContractTypes as DeveloperTypes } from "../../developer/public/ts/types";
import { stripAnsi } from "./ansi";
import { NotebookOutput, renderMarkdown } from "./NotebookOutput";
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
} from "./notebook";
import { openCommonCode, useEvent, type Api, type ObjectDetail } from "./objects";
import type { PanelHost } from "./QuantShell";
import { at } from "./types";
import { ExtractSheet } from "./notebook/ExtractSheet";
import { Rail, SidePanel, libraryEntries, type LibraryEntry, type Side } from "./notebook/SidePanel";
import { RunBand, type OpenedFrom } from "./notebook/RunBand";
import { OpenRunContext, RunStateContext } from "./notebook/openRun";
import { createAutosave } from "./notebook/autosave";
import { Toolbar } from "./notebook/Toolbar";
import "./notebook.css";
import "./notebook/notebook.css";

type EditorProps = DeveloperTypes["view:text_editor"];
type Answer = NonNullable<EditorProps["answer"]>;
type Key = NonNullable<EditorProps["keys"]>[number];
const KEYS: Key[] = ["Shift+Enter", "Ctrl+Enter", "Alt+Enter", "Ctrl+S"];
const COMPLETION_KINDS: Record<string, NonNullable<Extract<Answer, { kind: "complete" }>["items"][number]["kind"]>> = {
  function: "function",
  builtin_function: "function",
  method: "function",
  class: "class",
  type: "class",
  module: "module",
  instance: "variable",
  statement: "variable",
  param: "variable",
  keyword: "keyword",
  property: "property",
  path: "file",
  magic: "keyword",
};
const SAVE_PAUSE = 4000, SAVE_AT_MOST = 20000;
const notebookScroll = new Map<string, number>();

interface Actions {
  edit(cell: string, value: string): void;
  focus(cell: string): void;
  key(cell: string, key: Key): void;
  ask(cell: string, kind: "complete" | "inspect", request: { requestId: string; value: string; offset: number }): void;
  run(cell: string): void;
  move(cell: string, by: -1 | 1): void;
  remove(cell: string): void;
  convert(cell: string, type: CellType): void;
  clear(cell: string): void;
  editMarkdown(cell: string): void;
  toggleOutput(cell: string): void;
  packages(): void;
  interrupt(): void;
  tick(cell: string): void;
  reply(cell: string, value: string): void;
}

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
  const nb = useMemo(() => notebookApi(ctx), [ctx]);
  const lasting = useMemo(() => notebookApi(host.module), [host.module]);
  const [doc, setDoc] = useState<Doc | null>(null);
  const [runGone, setRunGone] = useState(false);
  const [resolvedFrom, setResolvedFrom] = useState<OpenedFrom | null>(null);

  const sourceRunId = detail.settings.fromRun?.runId;
  const sourceCell = detail.settings.fromRun?.cell;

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
    return () => {
      live = false;
    };
  }, [api, sourceRunId, sourceCell]);

  const docRef = useRef<Doc | null>(null);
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

  const socket = useRef<KernelSocket | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [active, setActive] = useState<string | null>(null);
  const [focus, setFocus] = useState<{ cell: string; id: string } | null>(null);
  const [answers, setAnswers] = useState<Record<string, Answer>>({});
  const requests = useRef(new Map<number, { cell: string; requestId: string; value: string; kind: "complete" | "inspect" }>());
  const sequence = useRef(0);
  const [packagesChanged, setPackagesChanged] = useState(false);
  const [saving, setSaving] = useState<"idle" | "saving" | "conflict" | "failed">("idle");
  const savingRef = useRef<"idle" | "saving" | "conflict" | "failed">("idle");
  const [confirmOp, setConfirmOp] = useState<"restart" | "stop" | null>(null);
  const savingTask = useRef<Promise<boolean> | null>(null);
  const variableRequest = useRef(0);
  const closeVariable = () => {
    variableRequest.current++;
    change(current => ({ ...current, opened: null }));
  };
  const [side, setSide] = useState<Side>(() => (sourceRunId ? "lib" : "vars"));
  usePanelBack(ctx, () => {
    if (side === "vars" && doc?.opened) closeVariable();
    else if (side === "lib" && !sourceRunId) setSide("vars");
    else return false;
    return true;
  }, "detail");
  const [library, setLibrary] = useState<LibraryEntry[]>([]);
  const [ticked, setTicked] = useState<string[]>([]);
  const [extractMode, setExtractMode] = useState(false);
  const [extract, setExtract] = useState<{ kind: ExtractKind; preview: ExtractPreview | null; failure: string | null; busy?: boolean } | null>(null);
  const extractSeq = useRef(0);
  const fail = (reason: unknown) => setError(reason instanceof Error ? reason.message : String(reason));

  const change = (update: (doc: Doc) => Doc) => {
    const current = docRef.current;
    if (current === null) return;
    let next = update(current);
    const step = next.dirty || savingRef.current !== "idle" || !next.kernel.sessionId
      ? null : nextToSend(next);
    if (step !== null) {
      next = step.doc;
      try {
        socket.current!.send({ op: "execute", ...step.send, sessionId: next.kernel.sessionId,
          expectedVersion: next.version, expectedProjectDigest: next.projectDigest });
      } catch (reason) {
        next = disconnected(next);
        fail(reason);
      }
    }
    docRef.current = next;
    setDoc(next);
  };

  const send = (message: Parameters<KernelSocket["send"]>[0]) => {
    try {
      socket.current!.send(message);
    } catch (reason) {
      fail(reason);
    }
  };

  const answer = (id: number, value: (request: { requestId: string; value: string }) => Answer) => {
    const request = requests.current.get(id);
    if (request === undefined) return;
    requests.current.delete(id);
    setAnswers(current => ({ ...current, [request.cell]: value(request) }));
  };

  const onMessage = (message: HostMessage) => {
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
        text: message.status === "ok" && message.found && typeof message.data["text/plain"] === "string"
          ? stripAnsi(message.data["text/plain"])
          : null,
      }));
    } else if (message.type === "error") {
      if (message.op === "execute" && message.cell !== undefined) {
        change(current => refused(current, message.cell!, message.code, message.message));
      } else if ((message.op === "complete" || message.op === "inspect") && message.id !== undefined) {
        answer(message.id, request =>
          message.op === "complete"
            ? { requestId: request.requestId, kind: "complete", start: 0, end: 0, items: [] }
            : { requestId: request.requestId, kind: "inspect", text: null },
        );
      } else {
        if (message.op === "connect") socket.current!.close();
        setError(message.message);
      }
    } else {
      if (message.type === "reply" && message.saveError) setError(message.saveError);
      change(current => receive(current, message, panelKey));
    }
  };
  const handler = useRef(onMessage);
  handler.current = onMessage;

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
      reason => {
        if (live) fail(reason);
      },
    );
    return () => {
      live = false;
      leave();
    };
  }, [detail.id]);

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
          change(latest => ({ ...latest, autoRunCellId: null, version: saved.version, projectDigest: saved.projectDigest,
            dirty: latest.cells !== current.cells || latest.metadata !== current.metadata }));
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

  const exportDraft = () => {
    const current = docRef.current!;
    const blob = new Blob([JSON.stringify(fileModel(current), null, 2)], { type: "application/json" });
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = current.name + ".draft.json";
    link.click();
    URL.revokeObjectURL(link.href);
  };

  const dirty = doc !== null && doc.dirty;
  const cellsKey = doc === null ? null : doc.cells;
  const saveRef = useRef<() => void>(() => undefined);
  saveRef.current = () => { if (savingRef.current === "idle") void save(); };
  const autosave = useMemo(() => createAutosave({ pause: SAVE_PAUSE, atMost: SAVE_AT_MOST, save: () => saveRef.current() }), []);
  useEffect(() => {
    if (dirty && saving === "idle") autosave.touch();
  }, [dirty, cellsKey, saving, autosave]);
  useEffect(() => () => autosave.cancel(), [autosave]);

  useEvent(ctx, "quant.object_changed", payload => {
    const event = payload as { objectId: string };
    const current = docRef.current;
    if (!current || event.objectId !== current.objectId || current.kernel.busy || savingRef.current !== "idle") return;
    void reload().catch(fail);
  });

  useEffect(() => {
    void nb.library().then(listing => setLibrary(libraryEntries(listing)), fail);
  }, [detail.id]);
  useEvent(ctx, "quant.library_changed", () => void nb.library().then(listing => setLibrary(libraryEntries(listing)), fail));

  useEvent(ctx, "quant.packages_changed", payload => {
    const ev = payload as { state?: string } | null;
    if (ev?.state === "completed") setPackagesChanged(true);
  });

  const waiting = doc !== null && ["none", "preparing", "starting", "restarting"].includes(doc.kernel.state);
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!waiting) return;
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [waiting]);

  const readRun = useCallback(
    (runId: string) => api.run(runId).then(found => ({ state: found.state as string, objectId: found.objectId })),
    [api],
  );
  const running = doc === null ? [] : busyCells(doc);
  useEffect(() => {
    if (running.length === 0) return;
    let live = true;
    const timer = setInterval(
      () =>
        void nb.kernel(detail.id).then(
          view => {
            if (live) change(current => ({ ...current, kernel: { ...current.kernel, panels: view.panels } }));
          },
          () => {},
        ),
      3000,
    );
    return () => {
      live = false;
      clearInterval(timer);
    };
  }, [running.length > 0, detail.id]);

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
    return () => {
      host.leave.guard = null;
    };
  }, []);

  const leave = () => {
    const connection = socket.current, current = docRef.current;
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

  const focusCell = (id: string) => {
    setActive(id);
    setFocus({ cell: id, id: String(++sequence.current) });
  };
  const insertAfter = (id: string | null, type: CellType = "code") => {
    const cell = blankCell(type);
    change(current => {
      const index = id === null ? current.cells.length : current.cells.findIndex(item => item.id === id) + 1;
      return { ...current, dirty: true, cells: [...current.cells.slice(0, index), cell, ...current.cells.slice(index)] };
    });
    focusCell(cell.id);
  };
  const runCells = (ids: string[]) => {
    autosave.cancel();
    void Promise.resolve(save()).then(ok => {
      if (ok && docRef.current?.objectId === detail.id && !docRef.current.dirty) runCellsNow(ids);
    });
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
  const runAll = () => runCells(docRef.current!.cells.map(cell => cell.id));

  const autoRan = useRef(false);
  useEffect(() => {
    const current = docRef.current;
    if (autoRan.current || current === null || !current.connected || current.kernel.state !== "idle") return;
    if (!sourceRunId || !current.autoRunCellId || current.dirty) return;
    const first = current.cells.find(cell => cell.id === current.autoRunCellId);
    if (first === undefined || first.type !== "code" || first.executionCount !== null || first.outputs.length > 0 || !first.source.trim()) return;
    autoRan.current = true;
    runCells([first.id]);
  }, [doc?.connected, doc?.kernel.state, sourceRunId]);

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
      change(doc => ({ ...doc, queue: [], cells: doc.cells.map(cell =>
        cell.status === "queued" ? { ...cell, status: "idle" } : cell) }));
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
    change(latest => ({ ...latest, queue: [], sent: null,
      cells: latest.cells.map(cell => ({ ...cell, status: "idle", msgId: null })) }));
  };

  const openVariable = (name: string, cursor?: string) => {
    const request = ++variableRequest.current;
    const epoch = docRef.current!.kernel.sessionId;
    void nb.variableTable(detail.id, name, cursor).then(table => {
      const current = docRef.current;
      if (request === variableRequest.current && current && epoch === current.kernel.sessionId && kernelLive(current.kernel.state)) {
        change(current => ({ ...current, opened: { name, table } }));
      }
    }).catch(fail);
  };

  const insertLine = (line: string) => {
    const current = docRef.current!, atCell = current.cells.find(cell => cell.id === active);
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
    if (ticked.length === 0) {
      setError(t("Select the cells to take: tick them in the left margin"));
      return;
    }
    const seq = ++extractSeq.current;
    setExtract({ kind, preview: null, failure: null, busy: false });
    Promise.resolve(save())
      .then(ok => {
        if (!ok) throw new Error(t("Save the notebook before extracting."));
        return nb.previewExtract(detail.id, ticked, kind);
      })
      .then(
        preview => {
          if (seq !== extractSeq.current) return;
          setExtract(current => (current === null ? null : { ...current, preview }));
        },
        reason => {
          if (seq !== extractSeq.current) return;
          setExtract(current => (current === null ? null : { ...current, failure: reason instanceof Error ? reason.message : String(reason) }));
        },
      );
  };

  const mapCell = (id: string, update: (cell: Cell) => Cell) =>
    change(current => ({ ...current, dirty: true, cells: current.cells.map(cell => (cell.id === id ? update(cell) : cell)) }));

  const controls = doc && kernelControls(doc);
  const actions = useRef<Actions>(null!);
  actions.current = {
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
        const index = current.cells.findIndex(cell => cell.id === id), target = index + by;
        if (target < 0 || target >= current.cells.length) return current;
        const cells = [...current.cells];
        [cells[index], cells[target]] = [cells[target], cells[index]];
        return { ...current, cells, dirty: true };
      }),
    remove: id => change(current => ({ ...current, dirty: true, cells: current.cells.filter(cell => cell.id !== id) })),
    convert: (id, type) => mapCell(id, cell => ({ ...cell, type, outputs: [], executionCount: null, note: null, editing: true })),
    clear: id => mapCell(id, cell => ({ ...cell, outputs: [], executionCount: null, note: null })),
    editMarkdown: id => {
      mapCell(id, cell => ({ ...cell, editing: true }));
      focusCell(id);
    },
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
        get: (_target, name: keyof Actions) => (...args: never[]) => (actions.current[name] as (...items: never[]) => void)(...args),
      }),
    [],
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
          <div className="tx-panelhead qx-bar qv-notebook-toolbar">
            {title}
            <span className="qx-muted">{t("Notebook")}</span>
            <span className="tx-spacer" />
            {saving === "conflict" && <span className="qx-nb-saved qx-muted">{t("Not saved")}</span>}
            <TxMenu
              label={t("Notebook actions")}
              align="end"
              items={[
                ...(doc.dirty && saving !== "conflict"
                  ? [{ id: "save", label: t("Save"), icon: "check" as const, shortcut: "Ctrl+S", disabled: saving === "saving", onSelect: () => void save() }]
                  : []),
                {
                  id: "clear",
                  label: t("Clear all outputs"),
                  icon: "close",
                  onSelect: () =>
                    change(current => ({
                      ...current,
                      dirty: true,
                      cells: current.cells.map(cell => ({ ...cell, outputs: [], executionCount: null, note: null })),
                    })),
                },
                {
                  id: "common",
                  label: t("Open common code"),
                  icon: "folder",
                  detail: t("Modules every workspace's code can import"),
                  separated: true,
                  onSelect: () => void openCommonCode(ctx, api).catch(fail),
                },
                {
                  id: "developer",
                  label: t("Open file in Developer"),
                  icon: "external",
                  onSelect: () =>
                    void ctx.platform.panels.openTarget({ module: "developer", panelType: "main", objectId: `file:${detail.entryUri}` }).catch(fail),
                },
                ...menu,
              ]}
              trigger={<TxIconButton label={t("Notebook actions")} icon="more" />}
            />
          </div>

          <Toolbar
            status={
              <span className="qx-nb-kernel" data-state={kernel.tone} title={kernel.text}>
                {(kernel.tone === "wait" || kernel.tone === "busy") && <span className="qx-spin" />}
                <span>{kernel.text}</span>
              </span>
            }
            {...controls}
            selected={ticked.length}
            extracting={extractMode}
            onRunAll={runAll}
            onInterrupt={interruptKernel}
            onRestart={() => setConfirmOp("restart")}
            onStop={() => setConfirmOp("stop")}
            onAdd={type => insertAfter(null, type)}
            onStartExtract={() => setExtractMode(true)}
            onExtract={() => openExtract()}
            onClear={() => {
              setTicked([]);
              setExtractMode(false);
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

          {doc.kernel.state === "dead" && doc.kernel.message !== null && (
            <div className="qx-page-error" role="alert">
              <span>{doc.kernel.message}</span>
              <TxButton size="sm" onClick={() => setConfirmOp("restart")}>
                {t("Restart kernel")}
              </TxButton>
            </div>
          )}

          {packagesChanged && canRun && (
            <div className="qx-nb-strip">
              <TxIcon name="box" />
              <span>{t("Packages changed. Restart the kernel to use them.")}</span>
              <TxButton size="sm" disabled={busy} onClick={() => setConfirmOp("restart")}>
                {t("Restart")}
              </TxButton>
            </div>
          )}

          {saving === "conflict" && (
            <div className="qx-nb-strip" data-tone="warn" role="alert">
              <span>{t("This notebook changed outside this panel since it was opened.")}</span>
              <TxButton size="sm" onClick={() => void reload(true).catch(fail)}>
                {t("Load the other version")}
              </TxButton>
              <TxButton size="sm" variant="quiet" onClick={exportDraft}>
                {t("Export this draft")}
              </TxButton>
            </div>
          )}

          {error !== null && (
            <div className="qx-page-error" role="alert">
              <span>{error}</span>
              <TxButton size="sm" variant="quiet" onClick={() => setError(null)}>
                {t("Dismiss")}
              </TxButton>
            </div>
          )}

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
                  active={cell.id === active}
                  actions={stable}
                  ticked={ticked.includes(cell.id)}
                  ticking={extractMode || ticked.length > 0}
                  input={doc.inputs[cell.id]}
                  answer={answers[cell.id]}
                  focusRequestId={focus !== null && focus.cell === cell.id ? focus.id : undefined}
                />
              ))}
              <div className="qx-nb-add">
                <TxButton size="sm" variant="quiet" onClick={() => insertAfter(null, "code")}>
                  <TxIcon name="plus" />
                  {t("Code")}
                </TxButton>
                <TxButton size="sm" variant="quiet" onClick={() => insertAfter(null, "markdown")}>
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
                library={library}
                onInsert={insertLine}
                onOpenVariable={openVariable}
                onCloseVariable={closeVariable}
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

          {extract !== null && (
            <ExtractSheet
              open
              count={ticked.length}
              total={doc.cells.filter(cell => cell.type === "code").length}
              kind={extract.kind}
              preview={extract.preview}
              failure={extract.failure}
              busy={Boolean(extract.busy)}
              onKind={kind => openExtract(kind)}
              onClose={() => {
                extractSeq.current += 1;
                setExtract(null);
              }}
              onCreate={name => {
                if (extract.busy || !extract.preview || docRef.current?.dirty) return;
                setExtract(current => (current === null ? null : { ...current, busy: true, failure: null }));
                void nb.createFromNotebook(detail.id, ticked, extract.preview, name).then(
                  made => {
                    setExtract(null);
                    setTicked([]);
                    setExtractMode(false);
                    onOpenObject(made.objectId);
                  },
                  reason =>
                    setExtract(current =>
                      current === null
                        ? null
                        : { ...current, busy: false, failure: reason instanceof Error ? reason.message : String(reason) },
                    ),
                );
              }}
            />
          )}

          {confirmOp && (
            <TxDialog
              open
              title={confirmOp === "restart" ? t("Restart the kernel?") : t("Stop the kernel?")}
              onOpenChange={open => { if (!open) setConfirmOp(null); }}
              footer={
                <>
                  <TxButton onClick={() => setConfirmOp(null)}>{t("Cancel")}</TxButton>
                  <TxButton
                    variant="primary"
                    onClick={() => {
                      setConfirmOp(null);
                      void controlKernel(confirmOp).catch(fail);
                    }}
                  >
                    {confirmOp === "restart" ? t("Restart") : t("Stop")}
                  </TxButton>
                </>
              }
            >
              <p>{t("Running cells will stop and all kernel variables will be lost.")}</p>
            </TxDialog>
          )}
        </div>
      </RunStateContext.Provider>
    </OpenRunContext.Provider>
  );
}

const jupyterMeta = (cell: Cell) =>
  cell.metadata.jupyter !== null && typeof cell.metadata.jupyter === "object" && !Array.isArray(cell.metadata.jupyter)
    ? (cell.metadata.jupyter as Record<string, Json>)
    : {};
const outputsHidden = (cell: Cell) => jupyterMeta(cell).outputs_hidden === true;

/** Plain-text Python 3.13 single-environment kernel status (silent when idle; spinner only while busy/starting). */
export function kernelLabel(doc: Doc, now: number, busy = kernelControls(doc).busy): { text: string; tone: "ok" | "busy" | "wait" | "off" } {
  const pyVer = doc.kernel.pythonVersion ?? doc.kernel.environment?.pythonVersion ?? "3.13";
  const mode = doc.kernel.mode ?? doc.kernel.environment?.mode;
  const python = mode === "overlay" ? `Python ${pyVer} · ${t("overlay")}` : `Python ${pyVer}`;
  if (!doc.connected) {
    return { text: `${python} · ${doc.kernel.sessionId === null ? t("connecting") : t("reconnecting")}`, tone: "wait" };
  }
  const waited = doc.kernel.since === undefined ? "" : ` · ${Math.max(0, Math.round((now - doc.kernel.since) / 1000))} s`;
  switch (doc.kernel.state) {
    case "none":
    case "preparing": {
      const preparation = doc.kernel.environment?.preparation ?? null;
      const step = preparation?.message ?? t("Preparing Python 3.13 environment");
      return { text: step + waited, tone: "wait" };
    }
    case "starting":
      return { text: t("{python} · starting{waited}", { python, waited }), tone: "wait" };
    case "restarting":
      return { text: t("{python} · restarting{waited}", { python, waited }), tone: "wait" };
    case "stopped":
    case "dead":
      return {
        text:
          doc.kernel.message !== null
            ? t("{python} · stopped: {message}", { python, message: doc.kernel.message.split("\n").slice(-3).join(" ") })
            : t("{python} · stopped", { python }),
        tone: "off",
      };
    default: {
      if (busy) {
        return { text: t("{python} · running", { python }), tone: "busy" };
      }
      if (doc.restarted) {
        return { text: t("{python} · restarted", { python }), tone: "ok" };
      }
      return { text: python, tone: "ok" };
    }
  }
}

const NotebookCell = memo(function NotebookCell({
  ctx,
  canRun,
  cell,
  active,
  actions,
  answer,
  focusRequestId,
  ticked,
  ticking,
  input,
}: {
  ctx: ModuleContext;
  canRun: boolean;
  cell: Cell;
  active: boolean;
  actions: Actions;
  answer: Answer | undefined;
  focusRequestId: string | undefined;
  ticked: boolean;
  ticking: boolean;
  input: { prompt: string; password: boolean } | undefined;
}) {
  const id = cell.id;
  const on = useMemo(
    () => ({
      changed: (payload: Json) => actions.edit(id, (payload as { value: string }).value),
      focus: (payload: Json) => {
        if ((payload as { focused: boolean }).focused) actions.focus(id);
      },
      key: (payload: Json) => actions.key(id, (payload as { key: Key }).key),
      complete: (payload: Json) => actions.ask(id, "complete", payload as { requestId: string; value: string; offset: number }),
      inspect: (payload: Json) => actions.ask(id, "inspect", payload as { requestId: string; value: string; offset: number }),
    }),
    [id, actions],
  );
  const language = cell.type === "code" ? "python" : cell.type === "markdown" ? "markdown" : "plaintext";
  const props = useMemo(
    () =>
      ({
        value: cell.source,
        language,
        autoHeight: true,
        keys: KEYS,
        assist: cell.type === "code",
        ...(answer !== undefined ? { answer } : {}),
        ...(focusRequestId !== undefined ? { focusRequestId } : {}),
      } satisfies EditorProps as unknown as Json),
    [cell.source, language, cell.type, answer, focusRequestId],
  );
  const prompt = cell.type !== "code" ? "" : cell.status !== "idle" ? "[*]:" : cell.executionCount !== null ? `[${cell.executionCount}]:` : "[ ]:";
  const result = cell.outputs.find(output => output.output_type === "execute_result");
  const hidden = outputsHidden(cell);
  const rendered = cell.type === "markdown" && !cell.editing;

  return (
    <div
      className="qx-nb-cell"
      role="listitem"
      data-active={active}
      data-status={cell.status}
      data-ticked={ticked ? "" : undefined}
      data-ticking={ticking ? "" : undefined}
      onPointerDown={() => actions.focus(id)}
    >
      <div className="qx-nb-prompt">{prompt}</div>
      {cell.type === "code" && (
        <span className="qv-notebook-tick" onPointerDown={event => event.stopPropagation()}>
          <TxCheckbox checked={ticked} onCheckedChange={() => actions.tick(id)} name={t("Select for Extract to new object")} />
        </span>
      )}
      <div className="qx-nb-source" data-kind={cell.type}>
        {rendered ? (
          <div
            className="qx-nb-markdown qx-nb-rendered"
            onDoubleClick={() => actions.editMarkdown(id)}
            title={t("Double-click to edit")}
            dangerouslySetInnerHTML={{ __html: renderMarkdown(cell.source, cell.attachments) }}
          />
        ) : (
          <div className="qx-nb-editor">
            <ModuleView id="developer.text_editor" context={ctx} props={props} on={on} />
          </div>
        )}
        <div className="qx-nb-tools">
          <TxIconButton
            size="sm"
            icon="play"
            disabled={cell.type === "code" && !canRun}
            label={cell.type === "code" ? t("Run cell (Shift+Enter)") : t("Show (Shift+Enter)")}
            onClick={() => actions.key(id, "Shift+Enter")}
          />
          <TxIconButton size="sm" icon="arrow-up" label={t("Move up")} onClick={() => actions.move(id, -1)} />
          <TxIconButton size="sm" icon="arrow-down" label={t("Move down")} onClick={() => actions.move(id, 1)} />
          <TxMenu
            label={t("Cell actions")}
            align="end"
            items={[
              ...(rendered ? [{ id: "edit", label: t("Edit"), icon: "edit" as const, onSelect: () => actions.editMarkdown(id) }] : []),
              cell.type === "code"
                ? { id: "markdown", label: t("Change to text"), icon: "file", onSelect: () => actions.convert(id, "markdown") }
                : { id: "code", label: t("Change to code"), icon: "code", onSelect: () => actions.convert(id, "code") },
              ...(cell.type === "code" && cell.outputs.length > 0
                ? [{ id: "clear", label: t("Clear output"), icon: "close" as const, onSelect: () => actions.clear(id) }]
                : []),
              { id: "delete", label: t("Delete cell"), icon: "trash", tone: "danger", separated: true, onSelect: () => actions.remove(id) },
            ]}
            trigger={<TxIconButton size="sm" icon="more" label={t("Cell actions")} />}
          />
        </div>
      </div>

      {cell.type === "code" && (cell.outputs.length > 0 || cell.note !== null || input !== undefined) && (
        <>
          <TxButton
            size="sm"
            variant="quiet"
            className="qx-nb-prompt qx-nb-out-prompt"
            onClick={() => actions.toggleOutput(id)}
            title={hidden ? t("Show output") : t("Hide output")}
          >
            {result !== undefined && !hidden
              ? t("Out[{executionCount}]:", { executionCount: cell.executionCount !== null ? cell.executionCount : " " })
              : ""}
          </TxButton>
          <div className="qx-nb-outputs">
            {hidden ? (
              <TxButton size="sm" variant="quiet" className="qx-nb-hidden" onClick={() => actions.toggleOutput(id)}>
                {t("Output hidden · show")}
              </TxButton>
            ) : (
              cell.outputs.map((output, index) => (
                <NotebookOutput
                  key={index}
                  output={output}
                  onStop={actions.interrupt}
                  live={cell.status === "running" || cell.status === "queued"}
                />
              ))
            )}
            {input !== undefined && (
              <InputLine prompt={input.prompt} password={input.password} onReply={value => actions.reply(id, value)} />
            )}
            {cell.note !== null &&
              (cell.note.kind === "interrupted" ? (
                <p className="qx-nb-note">{t("Interrupted")}</p>
              ) : (
                <div className="qx-nb-note" data-tone="warn" role="alert">
                  <span>{cell.note.message}</span>
                  {cell.note.code === "pip_blocked" && (
                    <TxButton size="sm" onClick={actions.packages}>
                      <TxIcon name="box" />
                      {t("Open packages")}
                    </TxButton>
                  )}
                </div>
              ))}
          </div>
        </>
      )}
    </div>
  );
});

function InputLine({ prompt, password, onReply }: { prompt: string; password: boolean; onReply(value: string): void }) {
  const [value, setValue] = useState("");
  return (
    <div className="qv-notebook-input">
      <span>{prompt}</span>
      <TxInput
        autoFocus
        type={password ? "password" : "text"}
        value={value}
        onChange={event => setValue(event.target.value)}
        onKeyDown={event => {
          if (event.key === "Enter") onReply(value);
        }}
      />
    </div>
  );
}
