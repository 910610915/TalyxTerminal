import { expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import { ChartFeed } from "./feed";
import { reportHealth } from "./health";
import { defaultParams } from "./panel/IndicatorsDialog";
import { chartEntry, commit, store, type ChartEntry } from "./store";
import type { ChartState, Command, IndicatorInput } from "./wire";

it("folds a typed field's keystrokes that wait behind another change into its newest value", async () => {
  const document = { series: { seriesId: "series" } } as unknown as ChartState["document"];
  const chart = (revision: number) => ({ chartId: "chart", revision, document, drawingGroup: "group", canUndo: true, canRedo: false }) as ChartState;
  store.setState({ charts: { chart: { chart: chart(1), feed: new ChartFeed() } as ChartEntry } });
  const sent: { baseRevision: number; commands: Command[] }[] = [];
  const answers: (() => void)[] = [];
  const ctx = { routes: { fetch: (_path: string, init: { body: string }) => new Promise(resolve => {
    const body = JSON.parse(init.body);
    sent.push(body);
    answers.push(() => resolve({ ok: true, json: async () => chart(body.baseRevision + 1) }));
  }) } } as unknown as ModuleContext;
  const text = (value: string): Command[] => [{ type: "drawing.update", id: "d", patch: { text: value } }];
  const first = commit(ctx, "chart", [{ type: "drawing.update", id: "d", patch: { locked: true } }]);
  const typed = ["H", "He", "Hel", "Hell", "Hello"].map(value => commit(ctx, "chart", text(value), "d.text"));
  const other = commit(ctx, "chart", [{ type: "drawing.update", id: "e", patch: { locked: true } }]);
  await new Promise(resolve => setTimeout(resolve));
  expect(sent).toHaveLength(1);
  answers[0]();
  await new Promise(resolve => setTimeout(resolve));
  expect(sent).toHaveLength(2);
  expect(sent[1]).toMatchObject({ baseRevision: 2, commands: text("Hello") });
  answers[1]();
  await new Promise(resolve => setTimeout(resolve));
  answers[2]();
  expect(await Promise.all([first, ...typed, other])).toEqual(Array(7).fill(true));
  expect(sent.map(item => item.baseRevision)).toEqual([1, 2, 3]);
  expect(chartEntry("chart").chart!.revision).toBe(4);
});

it("reports an indicator restart only after 30 seconds and keeps the storage reason in the tooltip", () => {
  vi.useFakeTimers();
  const set = vi.fn();
  const unsubscribe = reportHealth({ status: { set } } as unknown as ModuleContext);
  try {
    store.setState({ health: { pine: { state: "restarting", reason: "worker exited" },
      alertStore: { state: "failing", reason: "disk full" } } });
    expect(set).toHaveBeenCalledWith("alert_store", {
      level: "error", text: "Alerts couldn't be saved", tooltip: "Retry\ndisk full",
    });
    vi.advanceTimersByTime(29_999);
    expect(set).not.toHaveBeenCalledWith("indicators", expect.objectContaining({ level: "error" }));
    vi.advanceTimersByTime(1);
    expect(set).toHaveBeenCalledWith("indicators", {
      level: "error", text: "Indicators can't run", tooltip: "Restart\nworker exited",
    });
    store.setState({ health: { pine: { state: "ok", reason: null }, alertStore: { state: "ok", reason: null } } });
    expect(set).toHaveBeenLastCalledWith("alert_store", { level: "ok", visible: false });
    expect(set).toHaveBeenCalledWith("indicators", { level: "ok", visible: false });
  } finally {
    unsubscribe();
    store.setState({ health: null });
    vi.useRealTimers();
  }
});

it("defaultParams keeps scalar defaults and omits null or non-finite values", () => {
  const inputs: IndicatorInput[] = [
    { id: "len", title: "Len", type: "int", default: 14 },
    { id: "mult", title: "Mult", type: "float", default: 2.5 },
    { id: "show", title: "Show", type: "bool", default: true },
    { id: "src", title: "Src", type: "source", default: "close" },
    { id: "opt_color", title: "Opt Color", type: "color", default: null },
    { id: "opt_nan", title: "Opt NaN", type: "float", default: Number.NaN },
    { id: "opt_inf", title: "Opt Inf", type: "float", default: Number.POSITIVE_INFINITY },
    { id: "opt_obj", title: "Opt Obj", type: "string", default: { bad: true } },
  ];
  expect(defaultParams(inputs)).toEqual({ len: 14, mult: 2.5, show: true, src: "close" });
});
