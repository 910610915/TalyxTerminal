import { describe, expect, it } from "vitest";
import { placeAlertLineButtons, type AlertButtonStyleTarget, type PlacedAlertButton } from "./AlertLineActions";

function makeButton() {
  let mutations = 0;
  const raw = { visibility: "", pointerEvents: "", top: "", left: "", right: "" };
  const style = new Proxy(raw, {
    set(target, prop, value) {
      mutations += 1;
      target[prop as keyof typeof raw] = String(value);
      return true;
    },
  });
  return { target: { style } as AlertButtonStyleTarget, raw, get mutations() { return mutations; } };
}

describe("placeAlertLineButtons (callback-driven, zero idle rAF)", () => {
  it("positions buttons on right or left price scale and skips DOM writes when unchanged", () => {
    const b1 = makeButton();
    const b2 = makeButton();
    const buttons = new Map<string, AlertButtonStyleTarget>([["a:100", b1.target], ["b:200", b2.target]]);
    const placed = new Map<string, PlacedAlertButton>();

    const firstWrites = placeAlertLineButtons({
      buttons, placed,
      positions: [{ key: "a:100", y: 80 }, { key: "b:200", y: -10 }],
      pane: { top: 20, height: 300 },
      axisWidth: 64,
      side: "right",
    });
    expect(firstWrites).toBe(2);
    expect(b1.raw).toEqual({ visibility: "visible", pointerEvents: "auto", top: "100px", left: "auto", right: "70px" });
    expect(b2.raw.visibility).toBe("hidden");
    expect(b2.raw.pointerEvents).toBe("none");

    const mutBefore = b1.mutations + b2.mutations;
    // Re-running with identical coordinates performs ZERO style writes.
    const repeatWrites = placeAlertLineButtons({
      buttons, placed,
      positions: [{ key: "a:100", y: 80 }, { key: "b:200", y: -10 }],
      pane: { top: 20, height: 300 },
      axisWidth: 64,
      side: "right",
    });
    expect(repeatWrites).toBe(0);
    expect(b1.mutations + b2.mutations).toBe(mutBefore);

    // Switching scale side to left moves button to left edge and clears right.
    const sideWrites = placeAlertLineButtons({
      buttons, placed,
      positions: [{ key: "a:100", y: 80 }, { key: "b:200", y: 120 }],
      pane: { top: 20, height: 300 },
      axisWidth: 64,
      side: "left",
    });
    expect(sideWrites).toBe(2);
    expect(b1.raw).toEqual({ visibility: "visible", pointerEvents: "auto", top: "100px", left: "70px", right: "auto" });
    expect(b2.raw).toEqual({ visibility: "visible", pointerEvents: "auto", top: "140px", left: "70px", right: "auto" });
  });
});
