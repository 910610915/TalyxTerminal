import { describe, expect, it } from "vitest";
import type { Json, ModuleContext } from "@talyx/sdk";
import { ansiRuns, carriage, stripAnsi } from "./ansi";
import { columnsFor, normalizeKind, sortRows } from "./home/ObjectsPage";
import { kernelLabel } from "./NotebookPage";
import { chooseMime } from "./NotebookOutput";
import { buildPackageRows } from "./PackagesPage";
import {
  appendOutput,
  disconnected,
  enqueue,
  fileModel,
  kernelControls,
  nextToSend,
  notebookApi,
  openDoc,
  receive,
  refused,
  toCodePoints,
  toUnits,
  type Doc,
  type KernelView,
  type NotebookRead,
} from "./notebook";
import type { ObjectRow } from "./objects";
import { addRequirement, removeRequirement, requirementProblem } from "./requirements";

const kernel = (patch: Partial<KernelView> = {}): KernelView => ({
  objectId: "n",
  sessionId: "s1",
  state: "idle",
  message: null,
  busy: false,
  running: [],
  panels: 1,
  pythonVersion: "3.13",
  mode: "host",
  environment: { pythonVersion: "3.13", mode: "host", preparation: null },
  ...patch,
});

function notebook(...sources: string[]): Doc {
  const read: NotebookRead = {
    objectId: "n",
    name: "Scratch",
    version: 3,
    projectDigest: "d",
    kernel: kernel(),
    notebook: {
      metadata: {},
      cells: sources.map((source, index) => ({
        id: `c${index}`,
        type: "code",
        source,
        outputs: [],
        executionCount: null,
        metadata: {},
      })),
    },
  };
  return { ...openDoc(read), connected: true };
}

const pump = (doc: Doc) => {
  const step = nextToSend(doc);
  return step === null ? doc : step.doc;
};

describe("Notebook kernel messages & single Python 3.13 status", () => {
  it("shows action results while the action owns the file write", () => {
    for (const dirty of [false, true]) {
      let doc = { ...notebook("6 * 7"), dirty };
      doc = receive(doc, { type: "accepted", cell: "c0", msgId: "m", savedByAction: true });
      doc = receive(doc, {
        type: "output",
        cell: "c0",
        msgId: "m",
        savedByAction: true,
        output: { output_type: "execute_result", data: { "text/plain": "42" }, metadata: {} },
      });
      doc = receive(doc, { type: "reply", cell: "c0", msgId: "m", savedByAction: true, status: "ok", executionCount: 1 });
      expect(doc.cells[0].executionCount).toBe(1);
      expect(doc.cells[0].outputs).toHaveLength(1);
      expect(doc.dirty).toBe(dirty);
    }
  });

  it("refuses late output and accepts only the saved version from its own execution", () => {
    const doc = pump(enqueue(notebook("print(1)"), ["c0"]));
    const active = receive(doc, { type: "accepted", cell: "c0", msgId: "m", panelId: "p", savedByAction: true, version: 3 }, "p");
    const stale = receive(active, { type: "output", cell: "c0", msgId: "m", version: 2,
      output: { output_type: "stream", name: "stdout", text: "discard" } });
    expect(stale).toBe(active);
    const reply = receive(active, { type: "reply", cell: "c0", msgId: "m", version: 3, saved: true, savedVersion: 7,
      projectDigest: "new", status: "ok", savedByAction: true, executionCount: 1 });
    expect(reply).toMatchObject({ sent: null, dirty: false, version: 7, projectDigest: "new" });
  });

  it("runs a panel's queue one cell at a time and stops it at a failed cell", () => {
    let doc = pump(enqueue(notebook("a = 1", "b = a", "  ", "c = b"), ["c0", "c1", "c2", "c3"]));
    expect(doc.sent).toEqual({ cell: "c0", code: "a = 1", msgId: null });
    expect(doc.cells.map(cell => cell.status)).toEqual(["queued", "queued", "idle", "queued"]);
    doc = receive(doc, { type: "accepted", cell: "c0", msgId: "m0" });
    doc = receive(doc, { type: "reply", cell: "c0", msgId: "m0", status: "ok", executionCount: 1 });
    doc = pump(doc);
    expect(doc.sent).toEqual({ cell: "c1", code: "b = a", msgId: null });
    doc = receive(doc, { type: "accepted", cell: "c1", msgId: "m1" });
    doc = receive(doc, { type: "output", cell: "c1", msgId: "m1", output: { output_type: "error", ename: "NameError", evalue: "a", traceback: [] } });
    doc = receive(doc, { type: "reply", cell: "c1", msgId: "m1", status: "error", executionCount: 2 });
    expect(doc.queue).toEqual([]);
    expect(doc.cells.map(cell => [cell.status, cell.executionCount])).toEqual([["idle", 1], ["idle", 2], ["idle", null], ["idle", null]]);
    expect(doc.cells[1].outputs).toHaveLength(1);
  });

  it("joins stream text, redraws carriage returns and replaces a display by its id", () => {
    let doc = receive(pump(enqueue(notebook("x"), ["c0"])), { type: "accepted", cell: "c0", msgId: "m" });
    for (const text of ["10%\r", "50%\r", "100%\ndone\n"]) {
      doc = receive(doc, { type: "output", cell: "c0", msgId: "m", output: { output_type: "stream", name: "stdout", text } });
    }
    expect(doc.cells[0].outputs).toEqual([{ output_type: "stream", name: "stdout", text: "100%\ndone\n" }]);
    doc = receive(doc, { type: "output", cell: "c0", msgId: "m", displayId: "p", output: { output_type: "display_data", data: { "text/plain": "1" }, metadata: {} } });
    doc = receive(doc, { type: "output_update", cell: "c0", msgId: "m", displayId: "p", output: { output_type: "display_data", data: { "text/plain": "2" }, metadata: {} } });
    expect(doc.cells[0].outputs[1]).toEqual({ output_type: "display_data", data: { "text/plain": "2" }, metadata: {}, displayId: "p" });
    expect(fileModel(doc).cells[0].outputs[1]).toEqual({ output_type: "display_data", data: { "text/plain": "2" }, metadata: {} });
    doc = receive(doc, { type: "clear_output", cell: "c0", msgId: "m", wait: true });
    expect(doc.cells[0].outputs).toHaveLength(2);
    doc = receive(doc, { type: "output", cell: "c0", msgId: "m", output: { output_type: "stream", name: "stdout", text: "fresh" } });
    expect(doc.cells[0].outputs).toEqual([{ output_type: "stream", name: "stdout", text: "fresh" }]);
  });

  it("formats single Python 3.13 kernel status labels cleanly (host & overlay)", () => {
    const idle = notebook("x = 1");
    expect(kernelLabel(idle, 0)).toEqual({ text: "Python 3.13", tone: "ok" });

    const overlayBusy = {
      ...idle,
      kernel: kernel({ state: "busy", mode: "overlay", pythonVersion: "3.13.14" }),
    };
    expect(kernelLabel(overlayBusy, 0)).toEqual({ text: "Python 3.13.14 · overlay · running", tone: "busy" });

    const stopped = { ...idle, kernel: kernel({ state: "stopped" }) };
    expect(kernelLabel(stopped, 0)).toEqual({ text: "Python 3.13 · stopped", tone: "off" });
  });

  it("reads the full panel document and uses public actions for kernel control and extraction", async () => {
    const calls: { name: string; input: Json }[] = [];
    const ctx = {
      actions: {
        call: async (name: string, input: Json) => {
          calls.push({ name, input });
          if (name === "quant.read_object" && (input as { part?: string }).part === "kernel") {
            if ((input as { variableName?: string }).variableName) {
              return { state: "idle", variable: "df", found: true, shape: [2, 1], columns: ["a"], rows: [[1], [2]], size: 64 };
            }
            return { state: "idle", pythonVersion: "3.13", mode: "host", busy: false, running: [], panels: 1, variables: [], loaded: [] };
          }
          if (name === "quant.validate_object") {
            return {
              mode: "notebook_extract",
              valid: true, expectedVersion: 2, expectedProjectDigest: "d", previewDigest: "preview",
              targetKind: "signal",
              cellCount: 1,
              code: "# cell [1]\nx = 1\n",
              data: { timeframe: "1d" },
              libraryInputs: { rev: "sv_1" },
              libraryReads: [{ key: "rev", name: "Rev", version: 1, versionId: "sv_1", resolved: true }],
              unresolvedLibraryInputs: [],
              runs: [],
              conflicts: [],
              notTaken: ["Cell [2] defines helper that these cells use"],
            };
          }
          if (name === "quant.create_object") {
            return { objectId: "sig_1", name: "My Signal", kind: "signal", workspaceId: "ws", notTaken: [] };
          }
          return { objectId: "nb1", op: "restart", state: "idle" };
        },
        handle: () => undefined,
      },
      routes: { fetch: async () => new Response(JSON.stringify({
        objectId: "nb1", version: 2, projectDigest: "d",
        notebook: { metadata: {}, cells: [{ id: "c1", type: "code", source: "x = 1", executionCount: null, outputs: [], metadata: {} }] },
      })), websocket: () => ({} as WebSocket) },
    } as unknown as ModuleContext;

    const api = notebookApi(ctx);
    const read = await api.read("nb1", "Scratch");
    expect(read.notebook.cells[0].id).toBe("c1");
    expect(read.kernel.pythonVersion).toBe("3.13");

    const table = await api.variableTable("nb1", "df");
    expect(table?.shape).toEqual([2, 1]);

    const preview = await api.previewExtract("nb1", ["c1"], "signal");
    expect(preview.targetKind).toBe("signal");
    expect(preview.notTaken).toEqual(["Cell [2] defines helper that these cells use"]);

    const created = await api.createFromNotebook("nb1", ["c1"], preview, "My Signal");
    expect(created.objectId).toBe("sig_1");

    expect(calls.find(c => c.name === "quant.create_object")!.input).toMatchObject({
      fromNotebook: { expectedVersion: 2, expectedProjectDigest: "d", previewDigest: "preview" },
    });
    await api.controlKernel("nb1", "restart", read.kernel);
    expect(calls.some(c => c.name === "quant.control_notebook_kernel")).toBe(true);
  });

  it("says the kernel restarted when Quant replaced it, not when the user restarted it, until a cell runs", () => {
    const unasked = receive(notebook("x = 1"), { type: "state", ...kernel({ sessionId: "s2" }) });
    expect(unasked.restarted).toBe(true);
    expect(receive(unasked, { type: "accepted", cell: "c0", msgId: "m" }).restarted).toBe(false);
    const asked = receive(notebook("x = 1"), { type: "state", ...kernel({ state: "restarting" }) });
    expect(receive(asked, { type: "state", ...kernel({ sessionId: "s2" }) }).restarted).toBe(false);
  });

  it("marks cells interrupted when the kernel's session changes, and shows cells another panel runs", () => {
    let doc = receive(pump(enqueue(notebook("while True: pass", "y = 1"), ["c0", "c1"])), { type: "accepted", cell: "c0", msgId: "m" });
    doc = receive(doc, { type: "state", ...kernel({ sessionId: "s2", state: "starting" }) });
    expect(doc.cells.map(cell => [cell.status, cell.note])).toEqual([["idle", { kind: "interrupted" }], ["idle", { kind: "interrupted" }]]);
    expect([doc.sent, doc.queue]).toEqual([null, []]);
    doc = receive(doc, { type: "state", ...kernel({ sessionId: "s2", busy: true, running: [{ cell: "c1", msgId: "other", startedAt: 0, preview: "y = 1" }] }) });
    expect(doc.cells[1]).toMatchObject({ status: "running", msgId: "other", note: null });
    const same = receive(doc, { type: "state", ...kernel({ sessionId: "s2", busy: true, running: [{ cell: "c1", msgId: "other", startedAt: 0, preview: "y = 1" }] }) });
    expect(same.cells).toBe(doc.cells);
  });

  it("keeps a refused cell and the cells behind it unrun, and stops the queue when the socket drops before a cell is accepted", () => {
    const sent = pump(enqueue(notebook("%pip install ta", "x"), ["c0", "c1"]));
    const doc = refused(sent, "c0", "pip_blocked", "Use Packages");
    expect(doc.cells.map(cell => [cell.status, cell.note])).toEqual([["idle", { kind: "blocked", code: "pip_blocked", message: "Use Packages" }], ["idle", null]]);
    expect(disconnected(sent)).toMatchObject({ connected: false, sent: null, queue: [] });
    expect(disconnected(sent).cells.map(cell => cell.status)).toEqual(["idle", "idle"]);
  });
});

describe("Notebook output text", () => {
  it("reads colour codes into runs and strips them", () => {
    const text = "\x1b[0;31mValueError\x1b[0m: bad \x1b[1;38;5;196mx\x1b[0m";
    expect(ansiRuns(text)).toEqual([
      { text: "ValueError", fg: "1", bg: null, bold: false, dim: false, italic: false, underline: false },
      { text: ": bad ", fg: null, bg: null, bold: false, dim: false, italic: false, underline: false },
      { text: "x", fg: "rgb(255,0,0)", bg: null, bold: true, dim: false, italic: false, underline: false },
    ]);
    expect(stripAnsi(text)).toBe("ValueError: bad x");
  });

  it("redraws a line after a carriage return but keeps a trailing one for the next piece", () => {
    expect(carriage("a\rb\nc\r")).toBe("b\nc\r");
    expect(carriage("x\r\ny")).toBe("x\ny");
    expect(appendOutput([{ output_type: "stream", name: "stderr", text: "1/3\r" }], { output_type: "stream", name: "stderr", text: "3/3\n" }))
      .toEqual([{ output_type: "stream", name: "stderr", text: "3/3\n" }]);
  });

  it("chooses the richest output, falling back to plain text for widget views", () => {
    expect(chooseMime({ "text/plain": "fig", "image/png": "..", "text/html": "<b>" })).toBe("text/html");
    expect(chooseMime({ "text/plain": "Widget", "application/vnd.jupyter.widget-view+json": {} })).toBe("text/plain");
    expect(chooseMime({ "application/vnd.plotly.v1+json": {}, "text/html": "" })).toBe("application/vnd.plotly.v1+json");
  });

  it("counts the kernel's cursor in code points", () => {
    expect(toCodePoints("𝑥 = 1", 3)).toBe(2);
    expect(toUnits("𝑥 = 1", 2)).toBe(3);
  });
});

describe("Single Python 3.13 Packages page & requirements", () => {
  it("adds and removes requirements by package name, keeping comments", () => {
    const file = "# header\nPandas_TA==0.3\n";
    expect(addRequirement(file, " ta>=0.11 ")).toBe("# header\nPandas_TA==0.3\nta>=0.11\n");
    expect(removeRequirement("# header\nPandas_TA==0.3  # pinned\nta\n", "pandas-ta")).toBe("# header\nta\n");
    expect(requirementProblem("pandas-ta", ["Pandas_TA==0.3"])).toBe("pandas-ta is already in the list.");
    expect(requirementProblem("ta >= 0.11", [])).toBeNull();
    expect(requirementProblem("--index-url x", [])).not.toBeNull();
    expect(requirementProblem("numpy pandas", [])).not.toBeNull();
  });

  it("computes single-column Python 3.13 overlay package states", () => {
    expect(buildPackageRows(["torch>=2.5", "ta"], ["torch>=2.5", "old-pkg"])).toEqual([
      { spec: "torch>=2.5", state: "installed" },
      { spec: "ta", state: "pending" },
      { spec: "old-pkg", state: "removed" },
    ]);
  });
});

describe("ObjectsPage unified Signal & neutral sorting", () => {
  it("merges factor/model into Signal and sorts unified signal metrics without Checks", () => {
    expect(normalizeKind("factor")).toBe("signal");
    expect(normalizeKind("model")).toBe("signal");
    expect(normalizeKind("signal")).toBe("signal");
    expect(columnsFor("signal").map(c => c.label)).toEqual(["Rank IC", "ICIR", "Long–short, net", "Turnover"]);

    const base = {
      folder: null,
      preset: null,
      workspaceId: "ws",
      version: 1,
      createdAt: 100,
      updatedAt: 100,
      inThisWorkspace: true,
      workspace: "ws",
      runsCount: 2,
      changedAt: 100,
      checks: null,
      representative: { run: "r1", number: 1, how: "latest_successful" as const },
      library: null,
      lastRun: null,
    };
    const rows: ObjectRow[] = [
      { ...base, id: "a", kind: "signal", name: "A", keyNumbers: { rankIc: 0.015 } },
      { ...base, id: "b", kind: "signal", name: "B", keyNumbers: { rankIc: 0.042 } },
      { ...base, id: "c", kind: "signal", name: "C", keyNumbers: null },
    ];
    expect(sortRows("signal", rows, { label: "Rank IC", dir: -1 }).map(r => r.id)).toEqual(["b", "a", "c"]);
    expect(sortRows("signal", rows, { label: "Name", dir: 1 }).map(r => r.id)).toEqual(["a", "b", "c"]);
  });
});

describe("Notebook side panel and input messages", () => {
  it("the kernel's variables replace the list, and a restart empties it", () => {
    let doc = notebook("a = 1");
    doc = receive(doc, { type: "variables", variables: [{ name: "a", type: "int", shape: null, size: null, fromCell: 1 }] });
    expect(doc.variables.map(item => item.name)).toEqual(["a"]);
    doc = receive(doc, { type: "state", ...kernel({ sessionId: "s2" }) });
    expect(doc.variables).toEqual([]);
  });

  it.each(["stopped", "dead", "restarting"] as const)("drops the whole session snapshot when %s", state => {
    const snapshot = {
      type: "variables" as const, sessionId: "s1", startedAt: 1740000000000, memory: 123,
      variables: [{ name: "x", type: "int", shape: null, size: null, fromCell: 1 }],
      loaded: [{ name: "bars", kind: "data", what: "SPY" }],
    };
    let doc = receive(notebook("print(84)"), snapshot);
    doc.opened = { name: "x", table: null };
    doc.cells[0].outputs = [{ output_type: "stream", name: "stdout", text: "84" }];
    expect(doc.startedAt).toBe(snapshot.startedAt);
    const cleared = receive(doc, { type: "variables", variables: [], loaded: [], startedAt: null, memory: null });
    expect(cleared.startedAt).toBeNull();
    const ended = receive(doc, { type: "state", ...kernel({ state }) });
    expect(ended).toMatchObject({ variables: [], loaded: [], memory: null, startedAt: null, opened: null });
    expect(ended.cells[0].outputs).toEqual(doc.cells[0].outputs);
    expect(receive(ended, snapshot)).toBe(ended);
    expect(kernelControls(ended)).toMatchObject({ busy: false, canRun: false, canRestart: state !== "restarting" });
    if (state !== "restarting") expect(kernelControls(ended).canStop).toBe(false);
    const next = receive(ended, { type: "state", ...kernel({ sessionId: "s2" }) });
    expect(receive(next, snapshot)).toBe(next);
    expect(kernelControls(next)).toMatchObject({ canRun: true, canStop: true });
  });

  it("shows interrupt for a live kernel execution even when its cell is no longer visible", () => {
    const doc = { ...notebook("x"), kernel: kernel({ busy: true, state: "busy" }), restarted: true };
    expect(kernelLabel(doc, 0).tone).toBe("busy");
    expect(kernelControls(doc)).toMatchObject({ busy: true, canStop: true });
  });

  it("input_request shows a box on its cell and input_done takes it away", () => {
    let doc = receive(notebook("x = input()"), { type: "input_request", cellId: "c0", prompt: "n? ", password: false });
    expect(doc.inputs).toEqual({ c0: { prompt: "n? ", password: false } });
    doc = receive(doc, { type: "input_done", cellId: "c0", text: "n? 3" });
    expect(doc.inputs).toEqual({});
  });
});

it("keeps a Markdown attachment when another cell moves before it", () => {
  const doc = notebook("![cash](attachment:cash.svg)", "42");
  const attached = { "cash.svg": { "image/svg+xml": "<svg/>" } };
  const markdown = { ...doc.cells[0], type: "markdown" as const, attachments: attached };
  expect(fileModel({ ...doc, cells: [doc.cells[1], markdown] }).cells[1].attachments).toEqual(attached);
});
