import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createAutoSaveController, shouldScheduleAutoSave, useWorkspaceAutoSave } from "./workspaceAutoSave";
import type { WorkspaceState } from "./workspaceChanges";

const { mockPlatform, mockBridge } = vi.hoisted(() => ({
  mockPlatform: {
    "settings.read": vi.fn(async () => ({ values: { autoSaveWorkspaces: { value: true } } })),
    "settings.write": vi.fn(async () => ({})),
  },
  mockBridge: {
    onHostRestart: () => undefined,
    subscribe: vi.fn(async () => ({ id: "sub-1", close: vi.fn(async () => undefined) })),
    onReconnect: vi.fn(() => () => undefined),
  },
}));

vi.mock("../kernel/runtime", () => ({
  platformRuntime: () => ({
    platform: mockPlatform,
    kernel: { definitions: new Map(), displayed: { set: vi.fn() } },
    bridge: mockBridge,
    ready: vi.fn(async () => undefined),
  }),
}));

afterEach(() => {
  mockPlatform["settings.read"].mockReset().mockResolvedValue({ values: { autoSaveWorkspaces: { value: true } } });
  mockPlatform["settings.write"].mockReset().mockResolvedValue({});
  mockBridge.subscribe.mockReset().mockResolvedValue({ id: "sub-1", close: vi.fn(async () => undefined) });
  mockBridge.onReconnect.mockReset().mockReturnValue(() => undefined);
  vi.useRealTimers();
});

describe("workspaceAutoSave", () => {
  it("auto-saves only named saved workspaces after 2.5s debounce and avoids infinite retry loops on failure", async () => {
    vi.useFakeTimers();
    const runSave = vi.fn(async () => undefined);
    const onError = vi.fn();
    const controller = createAutoSaveController({ runSave, onError });

    expect(shouldScheduleAutoSave({
      enabled: false, workspace: { snapshotId: "s1", changes: 2, savedChanges: 0 }, saving: false, blocked: false, failedAtChanges: null,
    })).toBe(false);
    expect(shouldScheduleAutoSave({
      enabled: true, workspace: { snapshotId: null, changes: 2, savedChanges: 0 }, saving: false, blocked: false, failedAtChanges: null,
    })).toBe(false);
    expect(shouldScheduleAutoSave({
      enabled: true, workspace: { snapshotId: "s1", changes: 2, savedChanges: 2 }, saving: false, blocked: false, failedAtChanges: null,
    })).toBe(false);

    controller.sync({ enabled: true, workspace: { snapshotId: null, changes: 1, savedChanges: 0 }, saving: false, blocked: false });
    await vi.advanceTimersByTimeAsync(5000);
    expect(runSave).not.toHaveBeenCalled();

    controller.sync({ enabled: true, workspace: { snapshotId: "s1", changes: 1, savedChanges: 0 }, saving: false, blocked: false });
    await vi.advanceTimersByTimeAsync(1500);
    controller.sync({ enabled: true, workspace: { snapshotId: "s1", changes: 2, savedChanges: 0 }, saving: false, blocked: false });
    await vi.advanceTimersByTimeAsync(2000);
    expect(runSave).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(500);
    expect(runSave).toHaveBeenCalledOnce();

    runSave.mockRejectedValueOnce(new Error("disk full"));
    controller.sync({ enabled: true, workspace: { snapshotId: "s1", changes: 3, savedChanges: 2 }, saving: false, blocked: false });
    await vi.advanceTimersByTimeAsync(2500);
    expect(onError).toHaveBeenCalledOnce();

    controller.sync({ enabled: true, workspace: { snapshotId: "s1", changes: 3, savedChanges: 2 }, saving: false, blocked: false });
    await vi.advanceTimersByTimeAsync(5000);
    expect(runSave).toHaveBeenCalledTimes(2);

    controller.sync({ enabled: true, workspace: { snapshotId: "s1", changes: 4, savedChanges: 2 }, saving: false, blocked: false });
    await vi.advanceTimersByTimeAsync(2500);
    expect(runSave).toHaveBeenCalledTimes(3);

    controller.dispose();
  });

  it("useWorkspaceAutoSave stays active after React StrictMode mount -> unmount -> remount", async () => {
    vi.useFakeTimers();
    const internals = (React as unknown as {
      __SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED: {
        ReactCurrentDispatcher: { current: unknown };
      };
    }).__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED;

    const onSaveSilent = vi.fn(async () => undefined);
    const onSaveError = vi.fn();
    const onSettingError = vi.fn();
    const workspace: WorkspaceState = {
      workspaceId: "ws-strict",
      snapshotId: "snap-1",
      snapshotRevision: "r1",
      name: "Desk",
      panels: [],
      activePanelId: null,
      dockLayout: null,
      changes: 2,
      savedChanges: 1,
    };

    const states: unknown[] = [];
    const refs: Array<{ current: unknown }> = [];
    const callbacks: Array<{ fn: unknown; deps: unknown[] | undefined }> = [];
    const effects: Array<{ create: () => void | (() => void); deps: unknown[] | undefined; cleanup?: void | (() => void) }> = [];

    let rendering = false;
    let stateIdx = 0;
    let refIdx = 0;
    let cbIdx = 0;
    let effectIdx = 0;

    const depsChanged = (prev: unknown[] | undefined, next: unknown[] | undefined) =>
      !prev || !next || prev.length !== next.length || prev.some((v, i) => !Object.is(v, next[i]));

    const runRender = () => {
      stateIdx = 0;
      refIdx = 0;
      cbIdx = 0;
      effectIdx = 0;
      const pendingEffects: Array<{ idx: number; create: () => void | (() => void); deps: unknown[] | undefined; run: boolean }> = [];
      const prevDispatcher = internals.ReactCurrentDispatcher.current;
      internals.ReactCurrentDispatcher.current = {
        useState: (initial: unknown) => {
          const i = stateIdx++;
          if (i >= states.length) states.push(typeof initial === "function" ? (initial as () => unknown)() : initial);
          const setState = (next: unknown) => {
            const value = typeof next === "function" ? (next as (prev: unknown) => unknown)(states[i]) : next;
            if (!Object.is(states[i], value)) {
              states[i] = value;
              if (!rendering) runRender();
            }
          };
          return [states[i], setState];
        },
        useRef: (initial: unknown) => {
          const i = refIdx++;
          if (i >= refs.length) refs.push({ current: initial });
          return refs[i];
        },
        useCallback: (fn: unknown, deps?: unknown[]) => {
          const i = cbIdx++;
          if (i >= callbacks.length || depsChanged(callbacks[i].deps, deps)) {
            callbacks[i] = { fn, deps };
          }
          return callbacks[i].fn;
        },
        useEffect: (create: () => void | (() => void), deps?: unknown[]) => {
          const i = effectIdx++;
          const run = i >= effects.length || depsChanged(effects[i].deps, deps);
          pendingEffects.push({ idx: i, create, deps, run });
        },
      };
      rendering = true;
      try {
        useWorkspaceAutoSave({
          workspace,
          saving: false,
          blocked: false,
          onSaveSilent,
          onSaveError,
          onSettingError,
        });
      } finally {
        rendering = false;
        internals.ReactCurrentDispatcher.current = prevDispatcher;
      }
      for (const eff of pendingEffects) {
        if (!eff.run) continue;
        effects[eff.idx]?.cleanup?.();
        const cleanup = eff.create();
        effects[eff.idx] = { create: eff.create, deps: eff.deps, cleanup };
      }
    };

    runRender();
    for (const eff of effects) eff.cleanup?.();
    for (const eff of effects) eff.cleanup = eff.create();

    await Promise.resolve();
    await Promise.resolve();
    await vi.advanceTimersByTimeAsync(2500);
    expect(onSaveSilent).toHaveBeenCalledOnce();

    for (const eff of effects) eff.cleanup?.();
  });
});
