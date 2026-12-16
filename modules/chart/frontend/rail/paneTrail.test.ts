import { expect, it } from "vitest";
import { ChartPaneTrail } from "./paneTrail";

it("returns in tool opening order even if the chart editor was already open", () => {
  const t = new ChartPaneTrail();
  const base = {bottomPanel: "editor" as const, rightPanel:null, dom:false};
  t.visit(base);
  t.visit({...base, rightPanel:"alerts"});
  t.visit({...base, rightPanel:"objects"});
  expect(t.back()).toEqual({rightPanel:"alerts"});
  t.visit({...base, rightPanel:"alerts"});
  expect(t.back()).toEqual({rightPanel:null});
  expect(t.back()).toEqual({bottomPanel:null});
  expect(t.back()).toBeUndefined();
});
it("never reopens manually hidden panels or unsupported depth", () => {
  const t = new ChartPaneTrail();
  const base = {bottomPanel:null, rightPanel:"alerts" as const, dom:true};
  t.visit(base);
  t.visit({...base, rightPanel:"watchlist"});
  t.visit({bottomPanel:"editor", rightPanel:null, dom:false});
  expect(t.back()).toEqual({bottomPanel:null});
  expect(t.back()).toBeUndefined();
});
