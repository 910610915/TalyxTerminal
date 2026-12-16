import { describe, expect, it } from "vitest";
import { displayRoutineWhen, routineRuns, signalChannelOptionLabel } from "./Rail";
import type { Routine, Run, SignalChannelChoice } from "./model";
import { wakeText } from "./wake";

describe("wakeText", () => {
  it("renders human-readable signal channel and source names instead of raw capability ids", () => {
    expect(wakeText({ kind: "event", event: "signals.events", routine: "Watch BTC" })).toBe("External signal · Watch BTC");
    expect(wakeText({ kind: "event", event: "platform.signals.events", routine: "Watch BTC" })).toBe("External signal · Watch BTC");
    expect(wakeText({ kind: "event", event: "signals.events", channelName: "TradingView", routine: "Watch BTC" })).toBe("TradingView · Watch BTC");
    expect(wakeText({ kind: "event", event: "chart.alert_fired", routine: "RSI Cross" })).toBe("Chart alert fired · RSI Cross");
    expect(wakeText({ kind: "event", event: "TradingView", routine: "Watch BTC" })).toBe("TradingView · Watch BTC");
    expect(wakeText({ kind: "event", event: "TradingView", routine: "Watch BTC", count: 10 })).toBe("TradingView · Watch BTC (10)");
  });
});

describe("Bot Routine UI helpers", () => {
  const makeRun = (id: string, wake: Run["wake"]): Run => ({
    id, at: "2026-12-15T00:00Z", wake, outcome: "done", duration: "0m 1s", cost: "", tokens: "10", notice: null,
  });

  it("filters routine run history by stable routineId across renames and duplicate names", () => {
    const runs: Run[] = [
      makeRun("r1", { kind: "event", event: "TV", routine: "Old Name", routineId: "rt_a" }),
      makeRun("r2", { kind: "event", event: "TV", routine: "Shared Name", routineId: "rt_b" }),
      makeRun("r3", { kind: "you", routine: "Old Name", routineId: "rt_a", test: true }),
      makeRun("r4", { kind: "schedule", routine: "Renamed Routine" }), // legacy wake without routineId
    ];
    const matched = routineRuns(runs, { id: "rt_a", name: "Renamed Routine" });
    expect(matched.map(r => r.id)).toEqual(["r1", "r3", "r4"]);

    const other = routineRuns(runs, { id: "rt_b", name: "Shared Name" });
    expect(other.map(r => r.id)).toEqual(["r2"]);
  });

  it("displays live renamed signal channel name and channel state labels", () => {
    const routine: Routine = {
      id: "rt_1",
      name: "Watch",
      kind: "event",
      when: ["External signal · Old Channel"],
      active: true,
      instruction: "Check",
      source: "platform.signals.events",
      params: { channelId: "sig_1" },
    };
    const channels: SignalChannelChoice[] = [
      { channelId: "sig_1", name: "Renamed Desk Feed", kind: "websocket", enabled: true, state: "error", problem: "401" },
      { channelId: "sig_2", name: "Backup SSE", kind: "sse", enabled: true, state: "reconnecting" },
      { channelId: "sig_3", name: "Off Hook", kind: "webhook", enabled: false, state: "disabled" },
    ];
    expect(displayRoutineWhen(routine, [], channels)).toEqual(["External signal · Renamed Desk Feed"]);
    expect(signalChannelOptionLabel(channels[0])).toBe("Renamed Desk Feed (error)");
    expect(signalChannelOptionLabel(channels[1])).toBe("Backup SSE (reconnecting)");
    expect(signalChannelOptionLabel(channels[2])).toBe("Off Hook (disabled)");
  });
});
