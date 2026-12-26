import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { whenText } from "./cells";
import { columnsFor, sortRows } from "./ObjectsPage";
import { primaryMetricOf } from "./QuantHome";
import { percent, type ObjectRow } from "../objects";

const T = Date.UTC(2026, 10, 3);
const object = (over: Partial<ObjectRow> = {}): ObjectRow => ({
  id: "o1",
  kind: "signal",
  name: "Short-term reversal",
  folder: null,
  preset: null,
  workspaceId: "ws",
  version: 1,
  createdAt: T,
  updatedAt: T,
  inThisWorkspace: true,
  changedAt: T,
  runsCount: 4,
  representative: { run: "r3", number: 3, how: "latest_successful", version: "v2" },
  keyNumbers: { rankIc: 0.0312 },
  checks: null,
  library: null,
  lastRun: null,
  workspace: "ws",
  ...over,
});

describe("Quant home and object table helpers", () => {
  it("formats UTC timestamps and primary neutral metrics per research kind", () => {
    expect(whenText(Date.UTC(2026, 10, 4, 23, 30), Date.UTC(2026, 10, 4, 23, 50))).toBe("today 23:30 UTC");
    expect(primaryMetricOf(object({ kind: "signal", keyNumbers: { rankIc: 0.0312 } }))).toEqual({
      label: "Rank IC",
      value: "+0.0312",
      tone: "tx-up",
    });
    expect(primaryMetricOf(object({ kind: "signal", keyNumbers: { longShortNet: 0.145 } }))).toEqual({
      label: "Long–Short",
      value: "+14.5%",
      tone: "tx-up",
    });
    expect(primaryMetricOf(object({ kind: "strategy", keyNumbers: { sharpe: 1.42 } }))).toEqual({
      label: "Sharpe",
      value: "1.42",
      tone: "tx-up",
    });
    expect(primaryMetricOf(object({ kind: "allocation", keyNumbers: { totalReturn: -0.052 } }))).toEqual({
      label: "Return",
      value: "−5.2%",
      tone: "tx-down",
    });
    expect(primaryMetricOf(object({ kind: "notebook", keyNumbers: null, cells: 8 }))).toEqual({
      label: "Cells",
      value: "8",
    });
    expect(primaryMetricOf(object({ kind: "strategy", keyNumbers: null }))).toEqual({
      label: "",
      value: "—",
    });
  });

  it("declares signal columns and sorts rows with empty values last", () => {
    expect(columnsFor("signal").map(column => column.label)).toEqual(["Rank IC", "ICIR", "Long–short, net", "Turnover"]);
    const rows = [
      object({ id: "a", kind: "signal", name: "A", keyNumbers: { rank_ic: 0.01 } }),
      object({ id: "b", kind: "signal", name: "B", keyNumbers: { rank_ic: 0.03 } }),
      object({ id: "c", kind: "signal", name: "C", keyNumbers: null }),
    ];
    expect(sortRows("signal", rows, { label: "Rank IC", dir: -1 }).map(row => row.id)).toEqual(["b", "a", "c"]);
    expect(sortRows("signal", rows, { label: "Name", dir: 1 }).map(row => row.id)).toEqual(["a", "b", "c"]);

    // E2E sweep regressions: zero-rounded metrics must be neutral (never red/green or "-0.0%"), missing cells render em-dash.
    expect(percent(-0.0000546, 1)).toBe("0.0%");
    expect(primaryMetricOf(object({ kind: "allocation", keyNumbers: { totalReturn: -0.0000546 } }))).toEqual({
      label: "Return",
      value: "0.0%",
    });
    const tinyStrat = object({ kind: "strategy", keyNumbers: { totalReturn: -0.0000546, maxDrawdown: -0.0000546 } });
    const stratCols = columnsFor("strategy");
    const retHtml = renderToStaticMarkup(stratCols[0].show(tinyStrat) as JSX.Element);
    const ddHtml = renderToStaticMarkup(stratCols[2].show(tinyStrat) as JSX.Element);
    expect(retHtml).toContain("0.0%");
    expect(retHtml).not.toContain("qv-objects-down");
    expect(ddHtml).toContain("0.0%");
    expect(ddHtml).not.toContain("qv-objects-down");
    const sigMissingHtml = renderToStaticMarkup(columnsFor("signal")[2].show(object({ kind: "signal", keyNumbers: { rankIc: 0.05 } })) as JSX.Element);
    expect(sigMissingHtml).toContain("—");
  });
});
