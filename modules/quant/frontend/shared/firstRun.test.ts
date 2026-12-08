import { describe, expect, it, vi } from "vitest";
import { viaWork } from "./FirstRun";

describe("FirstRun navigation helper", () => {
  it("switches to Work before invoking the line callback on the next tick", () => {
    vi.useFakeTimers();
    try {
      const order: string[] = [];
      const [line] = viaWork([{ label: "Names", value: "x", onClick: () => order.push("open") }], () => order.push("work"));
      line.onClick!();
      expect(order).toEqual(["work"]);
      vi.runAllTimers();
      expect(order).toEqual(["work", "open"]);
    } finally {
      vi.useRealTimers();
    }
  });
});
