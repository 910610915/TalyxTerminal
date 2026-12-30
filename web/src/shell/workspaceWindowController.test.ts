import { afterEach, describe, expect, it, vi } from "vitest";
import { checkExitUnsaved, finalizeDesktopExit } from "./WorkspaceCloseFlow";
import { WorkspaceWindowController } from "./workspaceWindowController";
import { workspaceWindowChannel } from "./workspaceWindows";

const { mockPlatform, mockBridge } = vi.hoisted(() => ({
  mockPlatform: {
    "workspace.list_open": vi.fn(async () => []),
    "workspace.reorder": vi.fn(async () => []),
    "workspace.register_shell": vi.fn(async () => ({})),
    "workspace.delete_preview": vi.fn(async () => []),
    "workspace.close": vi.fn(async () => ({})),
    "workspace.open": vi.fn(async () => ({})),
  },
  mockBridge: {
    onHostRestart: () => undefined,
    subscribe: vi.fn(async () => ({ id: "sub-1", close: vi.fn(async () => undefined) })),
    onReconnect: vi.fn(() => () => undefined),
    windowActions: {} as Record<string, (input: unknown, caller?: unknown) => unknown>,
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
  mockPlatform["workspace.list_open"].mockReset().mockResolvedValue([]);
  mockPlatform["workspace.reorder"].mockReset().mockResolvedValue([]);
  mockPlatform["workspace.register_shell"].mockReset().mockResolvedValue({});
  mockPlatform["workspace.delete_preview"].mockReset().mockResolvedValue([]);
  mockPlatform["workspace.close"].mockReset().mockResolvedValue({});
  mockPlatform["workspace.open"].mockReset().mockResolvedValue({});
  mockBridge.subscribe.mockReset().mockResolvedValue({ id: "sub-1", close: vi.fn(async () => undefined) });
  mockBridge.onReconnect.mockReset().mockReturnValue(() => undefined);
  mockBridge.windowActions = {};
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("WorkspaceWindowController and desktop exit orchestration", () => {
  it("checkExitUnsaved and finalizeDesktopExit check without claiming, then save & flush before confirmExit", async () => {
    const workspaces = [
      { workspace: { workspaceId: "w1", name: "Desk", snapshotId: "snap-1" }, activities: [] },
      { workspace: { workspaceId: "w2", name: "Untitled", snapshotId: null }, activities: [] },
    ];

    const order: string[] = [];
    const unsavedIds = await checkExitUnsaved(workspaces, async (id, action, _name, opts) => {
      order.push(`${action}:${id}:${opts?.claimIfUnowned}`);
      return id === "w2";
    });
    expect(unsavedIds).toEqual(["w2"]);
    expect(order).toEqual(["status:w1:false", "status:w2:false"]);

    order.length = 0;
    await finalizeDesktopExit(workspaces, unsavedIds, "req-1", {
      save: true,
      names: { w2: "Saved W2" },
      onWorkspaceAction: async (id, action, name) => {
        order.push(name ? `${action}:${id}:${name}` : `${action}:${id}`);
        return false;
      },
      confirmExit: async reqId => {
        order.push(`confirm:${reqId}`);
      },
    });
    expect(order).toEqual(["save:w2:Saved W2", "flush:w1", "flush:w2", "confirm:req-1"]);
  });

  it("checkExitUnsaved detects unnamed workspaces with module data via delete_preview and finalizeDesktopExit discards dirty/unnamed workspaces on Don't save", async () => {
    const workspaces = [
      { workspace: { workspaceId: "clean-saved", name: "Clean", snapshotId: "snap-clean" }, activities: [] },
      { workspace: { workspaceId: "dirty-saved", name: "Dirty", snapshotId: "snap-dirty" }, activities: [] },
      { workspace: { workspaceId: "dirty-unnamed", name: "Untitled", snapshotId: null }, activities: [] },
      { workspace: { workspaceId: "data-unnamed", name: "Untitled", snapshotId: null }, activities: [] },
      { workspace: { workspaceId: "empty-unnamed", name: "Untitled", snapshotId: null }, activities: [] },
    ];

    const unsavedIds = await checkExitUnsaved(
      workspaces,
      async (id, action) => action === "status" && (id === "dirty-saved" || id === "dirty-unnamed"),
      async id => (id === "data-unnamed" ? ["Chart · BTC/USDT"] : []),
    );
    expect(unsavedIds).toEqual(["dirty-saved", "dirty-unnamed", "data-unnamed"]);

    // 1. User chooses "Don't save" (save: false):
    //    - All unnamed workspaces (dirty, data-only, empty) tear down frames and close on Host (never flushed)
    //    - Dirty saved workspaces tear down frames and reset via close+open snapshot (never flushed)
    //    - Clean saved workspaces flush as before
    const order: string[] = [];
    mockPlatform["workspace.close"].mockImplementation(async ({ workspaceId }: { workspaceId: string }) => {
      order.push(`host-close:${workspaceId}`);
      return {};
    });
    mockPlatform["workspace.open"].mockImplementation(async ({ snapshotId, show }: { snapshotId: string; show: boolean }) => {
      order.push(`host-open:${snapshotId}:show=${show}`);
      return {};
    });

    await finalizeDesktopExit(workspaces, unsavedIds, "req-dont-save", {
      save: false,
      onWorkspaceAction: async (id, action) => {
        order.push(`${action}:${id}`);
        return false;
      },
      onClosing: async id => {
        order.push(`frame-gone:${id}`);
      },
      confirmExit: async reqId => {
        order.push(`confirm:${reqId}`);
      },
    });
    expect(order).toEqual([
      "frame-gone:dirty-unnamed", "host-close:dirty-unnamed",
      "frame-gone:data-unnamed", "host-close:data-unnamed",
      "frame-gone:empty-unnamed", "host-close:empty-unnamed",
      "frame-gone:dirty-saved", "host-close:dirty-saved", "host-open:snap-dirty:show=false",
      "flush:clean-saved",
      "confirm:req-dont-save",
    ]);

    // 2. User chooses "Save and exit" (save: true):
    //    - All unsavedIds are saved (with provided names) and flushed
    //    - Untouched empty unnamed workspace is torn down and closed instead of lingering
    order.length = 0;
    await finalizeDesktopExit(workspaces, unsavedIds, "req-save", {
      save: true,
      names: { "dirty-unnamed": "Research", "data-unnamed": "Charts" },
      onWorkspaceAction: async (id, action, name) => {
        order.push(name ? `${action}:${id}:${name}` : `${action}:${id}`);
        return false;
      },
      onClosing: async id => {
        order.push(`frame-gone:${id}`);
      },
      confirmExit: async reqId => {
        order.push(`confirm:${reqId}`);
      },
    });
    expect(order).toEqual([
      "save:dirty-saved",
      "save:dirty-unnamed:Research",
      "save:data-unnamed:Charts",
      "frame-gone:empty-unnamed", "host-close:empty-unnamed",
      "flush:clean-saved", "flush:dirty-saved", "flush:dirty-unnamed", "flush:data-unnamed",
      "confirm:req-save",
    ]);
  });

  it("removeFrame broadcasts detachWorkspaceId to a peer window holding the workspace lock", async () => {
    const win = new EventTarget() as EventTarget & { postMessage: ReturnType<typeof vi.fn> };
    win.postMessage = vi.fn();
    vi.stubGlobal("window", win);
    vi.stubGlobal("location", { origin: "http://127.0.0.1", href: "http://127.0.0.1/" });
    vi.stubGlobal("history", { replaceState: vi.fn() });

    const channels: Array<{ onmessage: ((event: MessageEvent) => void) | null; listeners: Set<(event: MessageEvent) => void> }> = [];
    class FakeBroadcastChannel {
      onmessage: ((event: MessageEvent) => void) | null = null;
      listeners = new Set<(event: MessageEvent) => void>();
      constructor() { channels.push(this); }
      addEventListener(_type: string, fn: (event: MessageEvent) => void) { this.listeners.add(fn); }
      removeEventListener(_type: string, fn: (event: MessageEvent) => void) { this.listeners.delete(fn); }
      postMessage(data: unknown) {
        const event = { data } as MessageEvent;
        for (const peer of channels) {
          if (peer === this) continue;
          peer.onmessage?.(event);
          for (const listener of [...peer.listeners]) listener(event);
        }
      }
      close() {
        const idx = channels.indexOf(this);
        if (idx >= 0) channels.splice(idx, 1);
      }
    }
    vi.stubGlobal("BroadcastChannel", FakeBroadcastChannel);

    const held = new Set<string>(["talyx-workspace:ws-other"]);
    vi.stubGlobal("navigator", {
      locks: {
        request: vi.fn(),
        query: vi.fn(async () => ({ held: [...held].map(name => ({ name })) })),
      },
    });

    const controller = new WorkspaceWindowController(
      { show: vi.fn(), close: vi.fn(), fail: vi.fn() },
      { readyMs: 200, replyMs: 200, saveMs: 200, remoteMs: 200 },
    );
    const peer = new FakeBroadcastChannel();
    const detached: string[] = [];
    peer.onmessage = event => {
      if (event.data?.detachWorkspaceId && event.data?.requestId) {
        detached.push(event.data.detachWorkspaceId);
        held.delete("talyx-workspace:" + event.data.detachWorkspaceId);
        peer.postMessage({ requestId: event.data.requestId, detached: true });
      }
    };
    try {
      await controller.removeFrame("ws-other");
      expect(detached).toEqual(["ws-other"]);
    } finally {
      peer.close();
    }
  });

  it("checkExitUnsaved treats delete_preview module failures conservatively as unsaved, and finalizeDesktopExit tolerates retries", async () => {
    const workspaces = [
      { workspace: { workspaceId: "u-unavailable", name: "Untitled", snapshotId: null }, activities: [] },
      { workspace: { workspaceId: "u-gone", name: "Untitled", snapshotId: null }, activities: [] },
      { workspace: { workspaceId: "s-dirty", name: "Dirty", snapshotId: "snap-dirty" }, activities: [] },
    ];
    const unsavedIds = await checkExitUnsaved(
      workspaces,
      async () => false,
      async id => {
        if (id === "u-unavailable") throw Object.assign(new Error("Start Chart to delete this workspace."), { code: "unavailable" });
        if (id === "u-gone") throw Object.assign(new Error("Not found"), { code: "target_gone" });
        return [];
      },
    );
    expect(unsavedIds).toEqual(["u-unavailable"]);

    // Retrying Don't save after an earlier close already removed the workspace tolerates target_gone.
    const order: string[] = [];
    mockPlatform["workspace.close"].mockImplementation(async ({ workspaceId }: { workspaceId: string }) => {
      order.push(`close:${workspaceId}`);
      if (workspaceId === "u-unavailable") throw Object.assign(new Error("Already closed"), { code: "target_gone" });
      return {};
    });
    mockPlatform["workspace.open"].mockImplementation(async ({ snapshotId }: { snapshotId: string }) => {
      order.push(`open:${snapshotId}`);
      return {};
    });
    await finalizeDesktopExit(
      [workspaces[0], workspaces[2]],
      ["u-unavailable", "s-dirty"],
      "req-retry",
      {
        save: false,
        onWorkspaceAction: async () => false,
        confirmExit: async reqId => { order.push(`confirm:${reqId}`); },
      },
    );
    expect(order).toEqual(["close:u-unavailable", "close:s-dirty", "open:snap-dirty", "confirm:req-retry"]);

    // A workspace already saved in a prior partial Save-and-exit attempt is flushed, not closed, on subsequent Don't save.
    order.length = 0;
    const savedCallbacks: string[] = [];
    await finalizeDesktopExit(
      [workspaces[0]],
      ["u-unavailable"],
      "req-saved-partial",
      {
        save: false,
        savedIds: new Set(["u-unavailable"]),
        onWorkspaceSaved: id => savedCallbacks.push(id),
        onWorkspaceAction: async (id, action) => { order.push(`${action}:${id}`); return false; },
        confirmExit: async reqId => { order.push(`confirm:${reqId}`); },
      },
    );
    expect(savedCallbacks).toEqual([]);
    expect(order).toEqual(["flush:u-unavailable", "confirm:req-saved-partial"]);
  });

  it("new-window command focuses a workspace already held by another window instead of detaching it, and concurrent removeFrame calls both resolve", async () => {
    const win = new EventTarget() as EventTarget & { postMessage: ReturnType<typeof vi.fn>; open: ReturnType<typeof vi.fn> };
    win.postMessage = vi.fn();
    win.open = vi.fn();
    vi.stubGlobal("window", win);
    vi.stubGlobal("location", { origin: "http://127.0.0.1", href: "http://127.0.0.1/" });
    vi.stubGlobal("history", { replaceState: vi.fn() });

    const channels: Array<{ onmessage: ((event: MessageEvent) => void) | null; listeners: Set<(event: MessageEvent) => void> }> = [];
    class FakeBroadcastChannel {
      onmessage: ((event: MessageEvent) => void) | null = null;
      listeners = new Set<(event: MessageEvent) => void>();
      constructor() { channels.push(this); }
      addEventListener(_type: string, fn: (event: MessageEvent) => void) { this.listeners.add(fn); }
      removeEventListener(_type: string, fn: (event: MessageEvent) => void) { this.listeners.delete(fn); }
      postMessage(data: unknown) {
        const event = { data } as MessageEvent;
        for (const peer of channels) {
          if (peer === this) continue;
          peer.onmessage?.(event);
          for (const listener of [...peer.listeners]) listener(event);
        }
      }
      close() {
        const idx = channels.indexOf(this);
        if (idx >= 0) channels.splice(idx, 1);
      }
    }
    vi.stubGlobal("BroadcastChannel", FakeBroadcastChannel);

    const held = new Set<string>(["talyx-workspace:ws-peer"]);
    vi.stubGlobal("navigator", {
      locks: {
        request: vi.fn((name: string, _opts: unknown, cb: (lock: object | null) => Promise<void> | void) => {
          if (held.has(name)) { void cb(null); return Promise.resolve(); }
          held.add(name);
          void cb({});
          return Promise.resolve();
        }),
        query: vi.fn(async () => ({ held: [...held].map(name => ({ name })) })),
      },
    });
    mockPlatform["workspace.list_open"].mockResolvedValue([
      { workspaceId: "ws-peer", name: "Peer", snapshotId: null, presentation: null },
      { workspaceId: "ws-local", name: "Local", snapshotId: null, presentation: null },
    ]);

    const controller = new WorkspaceWindowController(
      { show: vi.fn(), close: vi.fn(), fail: vi.fn() },
      { readyMs: 200, replyMs: 200, saveMs: 200, remoteMs: 200 },
    );
    const stop = controller.start();
    const peer = new FakeBroadcastChannel();
    const events: string[] = [];
    peer.onmessage = event => {
      if (event.data?.focusWorkspaceId && event.data?.requestId) {
        events.push(`focus:${event.data.focusWorkspaceId}`);
        peer.postMessage({ requestId: event.data.requestId, focused: true });
      }
      if (event.data?.detachWorkspaceId && event.data?.requestId) {
        events.push(`detach:${event.data.detachWorkspaceId}`);
        peer.postMessage({ requestId: event.data.requestId, detached: true });
      }
    };
    try {
      const dispatch = (data: unknown) => {
        win.dispatchEvent(Object.assign(new Event("message"), { origin: "http://127.0.0.1", source: win, data }));
      };
      dispatch({ channel: workspaceWindowChannel, requestId: "req-nw", command: { kind: "new-window", id: "ws-peer" } });
      await vi.waitFor(() => expect(events).toEqual(["focus:ws-peer"]));
      expect(win.open).not.toHaveBeenCalled();

      // Concurrent removeFrame calls on a locally mounted frame both resolve when the frame unmounts.
      controller.frame("ws-local", { contentWindow: { postMessage: vi.fn() } } as unknown as HTMLIFrameElement);
      const r1 = controller.removeFrame("ws-local");
      const r2 = controller.removeFrame("ws-local");
      controller.frame("ws-local", null);
      await Promise.all([r1, r2]);
    } finally {
      peer.close();
      stop();
    }
  });

  it("never deadlocks closing an iframe that failed to load or timed out, and checks unowned dirty state without claiming", async () => {
    vi.useFakeTimers();
    const win = new EventTarget();
    vi.stubGlobal("window", win);
    vi.stubGlobal("location", { origin: "http://127.0.0.1", href: "http://127.0.0.1/" });
    vi.stubGlobal("history", { replaceState: vi.fn() });
    const locks = {
      request: vi.fn((_name: string, _opts: unknown, cb: (lock: object) => Promise<void>) => {
        void cb({});
        return Promise.resolve();
      }),
      query: vi.fn(async () => ({ held: [] })),
    };
    vi.stubGlobal("navigator", { locks });

    const controller = new WorkspaceWindowController(
      { show: vi.fn(), close: vi.fn(), fail: vi.fn() },
      { readyMs: 200, replyMs: 200, saveMs: 200, remoteMs: 200 },
    );

    const statusPromise = controller.request("broken-ws", { workspaceAction: "status" });
    await vi.waitFor(() => expect(locks.request).toHaveBeenCalled());
    controller.frameFailed("broken-ws", "Snapshot corrupt");
    await expect(statusPromise).resolves.toBe(false);
    await expect(controller.request("broken-ws", { workspaceAction: "save" })).rejects.toThrow("Snapshot corrupt");

    const hungStatus = controller.request("hung-ws", { workspaceAction: "status" });
    await vi.advanceTimersByTimeAsync(250);
    await expect(hungStatus).resolves.toBe(false);
    const hungSave = controller.request("hung-ws", { workspaceAction: "save" });
    const handled = expect(hungSave).rejects.toThrow("Workspace did not finish loading in time.");
    await vi.advanceTimersByTimeAsync(250);
    await handled;

    const locksBefore = locks.request.mock.calls.length;
    (controller as unknown as { view: { opened: Array<Record<string, unknown>> } }).view.opened = [{
      workspaceId: "unmounted-dirty",
      name: "Draft",
      snapshotId: "snap-9",
      presentation: { changes: 3, savedChanges: 1 },
    }];
    await expect(controller.request("unmounted-dirty", { workspaceAction: "status" }, { claimIfUnowned: false })).resolves.toBe(true);
    await expect(controller.request("unmounted-dirty", { flush: true }, { claimIfUnowned: false })).resolves.toBe(false);
    expect(locks.request).toHaveBeenCalledTimes(locksBefore);
  });

  it("preserves dirty fallback on reveal/broadcast timeout and runs ready/failed/dirty without tail deadlock", async () => {
    vi.useFakeTimers();
    const win = new EventTarget() as EventTarget & { postMessage: ReturnType<typeof vi.fn> };
    win.postMessage = vi.fn();
    vi.stubGlobal("window", win);
    vi.stubGlobal("location", { origin: "http://127.0.0.1", href: "http://127.0.0.1/" });
    vi.stubGlobal("history", { replaceState: vi.fn() });
    const locks = {
      request: vi.fn((_name: string, _opts: unknown, cb: (lock: object) => Promise<void>) => {
        void cb({});
        return Promise.resolve();
      }),
      query: vi.fn(async () => ({ held: [{ name: "talyx-workspace:remote-dirty" }] })),
    };
    vi.stubGlobal("navigator", { locks });

    mockPlatform["workspace.list_open"].mockResolvedValue([
      { workspaceId: "ws-race", name: "Race", snapshotId: null, presentation: null },
      { workspaceId: "ws-dirty-timeout", name: "Dirty", snapshotId: null, presentation: null },
      { workspaceId: "remote-dirty", name: "Remote", snapshotId: null, presentation: null },
    ]);
    let controller!: WorkspaceWindowController;
    const closeSpy = vi.fn(async (id: string) => {
      await controller.request(id, { workspaceAction: "status" });
    });
    controller = new WorkspaceWindowController(
      { show: vi.fn(), close: closeSpy, fail: vi.fn() },
      { readyMs: 200, replyMs: 200, saveMs: 200, remoteMs: 200 },
    );
    const stop = controller.start();

    try {
      const dispatchMessage = (source: unknown, data: unknown) => {
        win.dispatchEvent(Object.assign(new Event("message"), { origin: "http://127.0.0.1", source, data }));
      };
      const fakeFrameWin = { postMessage: vi.fn() } as unknown as Window;
      controller.frame("ws-race", { contentWindow: fakeFrameWin } as unknown as HTMLIFrameElement);
      await controller.request("ws-race", { workspaceAction: "status" }, { claimIfUnowned: false });

      dispatchMessage(win, {
        channel: workspaceWindowChannel,
        requestId: "req-dirty",
        command: { kind: "dirty", id: "ws-dirty-timeout", dirty: true },
      });

      const waitTimeoutStatus = controller.request("ws-dirty-timeout", { workspaceAction: "status" });
      await vi.advanceTimersByTimeAsync(250);
      await expect(waitTimeoutStatus).resolves.toBe(true);

      dispatchMessage(win, {
        channel: workspaceWindowChannel,
        requestId: "req-ready-no-cw",
        command: { kind: "ready", id: "ws-dirty-timeout" },
      });
      await expect(controller.request("ws-dirty-timeout", { workspaceAction: "status" })).resolves.toBe(true);

      controller.frame("ws-dirty-timeout", { contentWindow: { postMessage: vi.fn() } } as unknown as HTMLIFrameElement);
      const replyTimeoutStatus = controller.request("ws-dirty-timeout", { workspaceAction: "status" });
      await vi.advanceTimersByTimeAsync(250);
      await expect(replyTimeoutStatus).resolves.toBe(true);

      dispatchMessage(win, {
        channel: workspaceWindowChannel,
        requestId: "req-remote-dirty",
        command: { kind: "dirty", id: "remote-dirty", dirty: true },
      });
      const broadcastTimeoutStatus = controller.request("remote-dirty", { workspaceAction: "status" }, { claimIfUnowned: false });
      await vi.advanceTimersByTimeAsync(250);
      await expect(broadcastTimeoutStatus).resolves.toBe(true);

      dispatchMessage(win, {
        channel: workspaceWindowChannel,
        requestId: "req-close",
        command: { kind: "close", id: "ws-race" },
      });
      await vi.waitFor(() => expect(closeSpy).toHaveBeenCalledWith("ws-race"));

      (fakeFrameWin.postMessage as ReturnType<typeof vi.fn>).mockImplementation((msg: { requestId?: string; workspaceAction?: string }) => {
        if (msg.workspaceAction === "status" && msg.requestId) {
          dispatchMessage(fakeFrameWin, {
            channel: workspaceWindowChannel,
            requestId: msg.requestId,
            unsaved: false,
          });
        }
      });
      dispatchMessage(fakeFrameWin, {
        channel: workspaceWindowChannel,
        requestId: "req-ready-race",
        command: { kind: "ready", id: "ws-race" },
      });
      await vi.waitFor(() => {
        expect(win.postMessage).toHaveBeenCalledWith(
          expect.objectContaining({ channel: workspaceWindowChannel, requestId: "req-close" }),
          "http://127.0.0.1",
        );
      });
    } finally {
      stop();
    }
  });

  it("selects a background owned workspace on notificationNavigation and broadcasts when locked elsewhere", async () => {
    const win = new EventTarget() as EventTarget & { postMessage: ReturnType<typeof vi.fn> };
    win.postMessage = vi.fn();
    vi.stubGlobal("window", win);
    vi.stubGlobal("location", { origin: "http://127.0.0.1", href: "http://127.0.0.1/" });
    vi.stubGlobal("history", { replaceState: vi.fn() });

    const channels: Array<{ onmessage: ((event: MessageEvent) => void) | null; listeners: Set<(event: MessageEvent) => void> }> = [];
    class FakeBroadcastChannel {
      onmessage: ((event: MessageEvent) => void) | null = null;
      listeners = new Set<(event: MessageEvent) => void>();
      constructor() { channels.push(this); }
      addEventListener(_type: string, fn: (event: MessageEvent) => void) { this.listeners.add(fn); }
      removeEventListener(_type: string, fn: (event: MessageEvent) => void) { this.listeners.delete(fn); }
      postMessage(data: unknown) {
        const event = { data } as MessageEvent;
        for (const peer of channels) {
          if (peer === this) continue;
          peer.onmessage?.(event);
          for (const listener of [...peer.listeners]) listener(event);
        }
      }
      close() {
        const idx = channels.indexOf(this);
        if (idx >= 0) channels.splice(idx, 1);
      }
    }
    vi.stubGlobal("BroadcastChannel", FakeBroadcastChannel);

    const held = new Set<string>(["talyx-workspace:ws-remote"]);
    const locks = {
      request: vi.fn((name: string, _opts: unknown, cb: (lock: object | null) => Promise<void> | void) => {
        if (held.has(name)) {
          void cb(null);
          return Promise.resolve();
        }
        held.add(name);
        void cb({});
        return Promise.resolve();
      }),
      query: vi.fn(async () => ({ held: [...held].map(name => ({ name })) })),
    };
    vi.stubGlobal("navigator", { locks });

    mockPlatform["workspace.list_open"].mockResolvedValue([
      { workspaceId: "ws-bg", name: "Background", snapshotId: null, presentation: null },
      { workspaceId: "ws-fg", name: "Foreground", snapshotId: null, presentation: null },
      { workspaceId: "ws-remote", name: "Remote", snapshotId: null, presentation: null },
    ]);

    const views: Array<{ active: string | null; owned: string[] }> = [];
    const controller = new WorkspaceWindowController(
      { show: view => views.push({ active: view.active, owned: [...view.owned] }), close: vi.fn(), fail: vi.fn() },
      { readyMs: 200, replyMs: 200, saveMs: 200, remoteMs: 200 },
    );
    const stop = controller.start();

    try {
      const dispatchMessage = (source: unknown, data: unknown) => {
        win.dispatchEvent(Object.assign(new Event("message"), { origin: "http://127.0.0.1", source, data }));
      };

      // Claim ws-bg and ws-fg in this same window; ws-fg is currently active.
      const bgFrameWin = { postMessage: vi.fn() } as unknown as Window;
      const fgFrameWin = { postMessage: vi.fn() } as unknown as Window;
      (bgFrameWin.postMessage as ReturnType<typeof vi.fn>).mockImplementation((msg: { requestId?: string; notificationNavigation?: unknown; workspaceAction?: string }) => {
        if (msg.requestId && (msg.notificationNavigation || msg.workspaceAction)) {
          dispatchMessage(bgFrameWin, { channel: workspaceWindowChannel, requestId: msg.requestId, unsaved: false });
        }
      });
      (fgFrameWin.postMessage as ReturnType<typeof vi.fn>).mockImplementation((msg: { requestId?: string; workspaceAction?: string }) => {
        if (msg.requestId && msg.workspaceAction) {
          dispatchMessage(fgFrameWin, { channel: workspaceWindowChannel, requestId: msg.requestId, unsaved: false });
        }
      });

      controller.frame("ws-bg", { contentWindow: bgFrameWin } as unknown as HTMLIFrameElement);
      controller.frame("ws-fg", { contentWindow: fgFrameWin } as unknown as HTMLIFrameElement);
      dispatchMessage(bgFrameWin, { channel: workspaceWindowChannel, requestId: "r-bg", command: { kind: "ready", id: "ws-bg" } });
      dispatchMessage(fgFrameWin, { channel: workspaceWindowChannel, requestId: "r-fg", command: { kind: "ready", id: "ws-fg" } });

      await controller.request("ws-bg", { workspaceAction: "status" });
      await controller.request("ws-fg", { workspaceAction: "status" });
      expect(views.at(-1)?.active).toBe("ws-fg");

      // Status request for background ws-bg must NOT change the active workspace.
      await controller.request("ws-bg", { workspaceAction: "status" });
      expect(views.at(-1)?.active).toBe("ws-fg");

      // Notification navigation for background ws-bg MUST switch active workspace to ws-bg!
      const nav = { workspaceId: "ws-bg", panel: "chart.main", state: { objectId: "chart:c1" } };
      await controller.request("ws-bg", { notificationNavigation: nav });
      expect(views.at(-1)?.active).toBe("ws-bg");
      expect(bgFrameWin.postMessage).toHaveBeenCalledWith(
        expect.objectContaining({ notificationNavigation: nav }),
        "http://127.0.0.1",
      );

      // Notification navigation for ws-remote (held in another tab) broadcasts cleanly without throwing!
      const remotePeer = new FakeBroadcastChannel();
      const receivedRemote: unknown[] = [];
      remotePeer.onmessage = event => {
        if (event.data?.id === "ws-remote" && event.data?.request?.notificationNavigation) {
          receivedRemote.push(event.data.request.notificationNavigation);
          remotePeer.postMessage({ requestId: event.data.requestId, unsaved: false });
        }
      };
      const remoteNav = { workspaceId: "ws-remote", panel: "chart.main", state: { objectId: "chart:c2" } };
      await controller.request("ws-remote", { notificationNavigation: remoteNav });
      expect(receivedRemote).toEqual([remoteNav]);
      remotePeer.close();
    } finally {
      stop();
    }
  });

  it("registers as a shell host and handles focus_workspace for claim, newWindow, and remote tab focus", async () => {
    const win = new EventTarget() as EventTarget & {
      postMessage: ReturnType<typeof vi.fn>;
      open: ReturnType<typeof vi.fn>;
    };
    win.postMessage = vi.fn();
    win.open = vi.fn();
    vi.stubGlobal("window", win);
    vi.stubGlobal("location", { origin: "http://127.0.0.1", href: "http://127.0.0.1/" });
    vi.stubGlobal("history", { replaceState: vi.fn() });

    const channels: Array<{ onmessage: ((event: MessageEvent) => void) | null; listeners: Set<(event: MessageEvent) => void> }> = [];
    class FakeBroadcastChannel {
      onmessage: ((event: MessageEvent) => void) | null = null;
      listeners = new Set<(event: MessageEvent) => void>();
      constructor() { channels.push(this); }
      addEventListener(_type: string, fn: (event: MessageEvent) => void) { this.listeners.add(fn); }
      removeEventListener(_type: string, fn: (event: MessageEvent) => void) { this.listeners.delete(fn); }
      postMessage(data: unknown) {
        const event = { data } as MessageEvent;
        for (const peer of channels) {
          if (peer === this) continue;
          peer.onmessage?.(event);
          for (const listener of [...peer.listeners]) listener(event);
        }
      }
      close() {
        const idx = channels.indexOf(this);
        if (idx >= 0) channels.splice(idx, 1);
      }
    }
    vi.stubGlobal("BroadcastChannel", FakeBroadcastChannel);

    const held = new Set<string>(["talyx-workspace:ws-elsewhere"]);
    const locks = {
      request: vi.fn((name: string, _opts: unknown, cb: (lock: object | null) => Promise<void> | void) => {
        if (held.has(name)) { void cb(null); return Promise.resolve(); }
        held.add(name);
        void cb({});
        return Promise.resolve();
      }),
      query: vi.fn(async () => ({ held: [...held].map(name => ({ name })) })),
    };
    vi.stubGlobal("navigator", { locks });

    mockPlatform["workspace.list_open"].mockResolvedValue([
      { workspaceId: "ws-local", name: "Local", snapshotId: null, presentation: null },
      { workspaceId: "ws-elsewhere", name: "Elsewhere", snapshotId: null, presentation: null },
    ]);

    const views: Array<{ active: string | null; owned: string[] }> = [];
    const controller = new WorkspaceWindowController(
      { show: view => views.push({ active: view.active, owned: [...view.owned] }), close: vi.fn(), fail: vi.fn() },
      { readyMs: 200, replyMs: 200, saveMs: 200, remoteMs: 200 },
    );
    const stop = controller.start();

    try {
      await vi.waitFor(() => expect(mockPlatform["workspace.register_shell"]).toHaveBeenCalledOnce());
      expect(typeof mockBridge.windowActions.focus_workspace).toBe("function");

      await mockBridge.windowActions.focus_workspace({ workspaceId: "ws-local", newWindow: false });
      expect(views.at(-1)?.active).toBe("ws-local");
      expect(views.at(-1)?.owned).toContain("ws-local");

      const peer = new FakeBroadcastChannel();
      const focusedRemote: string[] = [];
      peer.onmessage = event => {
        if (event.data?.focusWorkspaceId && event.data?.requestId) {
          focusedRemote.push(event.data.focusWorkspaceId);
          peer.postMessage({ requestId: event.data.requestId, focused: true });
        }
      };
      await mockBridge.windowActions.focus_workspace({ workspaceId: "ws-elsewhere", newWindow: false });
      expect(focusedRemote).toEqual(["ws-elsewhere"]);
      peer.close();

      await mockBridge.windowActions.focus_workspace({ workspaceId: "ws-new", newWindow: true });
      expect(win.open).toHaveBeenCalledWith("http://127.0.0.1/?workspaceId=ws-new", "_blank");
    } finally {
      stop();
      expect(mockBridge.windowActions.focus_workspace).toBeUndefined();
    }
  });

  it("answers list commands immediately even while a close confirmation dialog is pending", async () => {
    const win = new EventTarget() as EventTarget & { postMessage: ReturnType<typeof vi.fn> };
    win.postMessage = vi.fn();
    vi.stubGlobal("window", win);
    vi.stubGlobal("location", { origin: "http://127.0.0.1", href: "http://127.0.0.1/" });
    vi.stubGlobal("history", { replaceState: vi.fn() });
    vi.stubGlobal("navigator", {
      locks: {
        request: vi.fn((_name: string, _opts: unknown, cb: (lock: object) => Promise<void>) => {
          void cb({});
          return Promise.resolve();
        }),
        query: vi.fn(async () => ({ held: [] })),
      },
    });
    mockPlatform["workspace.list_open"].mockResolvedValue([
      { workspaceId: "ws-pending", name: "Pending", snapshotId: null, presentation: null },
    ]);

    let releaseClose!: () => void;
    const closePromise = new Promise<void>(resolve => { releaseClose = resolve; });
    const closeSpy = vi.fn(() => closePromise);
    const controller = new WorkspaceWindowController(
      { show: vi.fn(), close: closeSpy, fail: vi.fn() },
      { readyMs: 200, replyMs: 200, saveMs: 200, remoteMs: 200 },
    );
    const stop = controller.start();

    try {
      const dispatchMessage = (data: unknown) => {
        win.dispatchEvent(Object.assign(new Event("message"), { origin: "http://127.0.0.1", source: win, data }));
      };
      dispatchMessage({
        channel: workspaceWindowChannel,
        requestId: "req-close-pending",
        command: { kind: "close", id: "ws-pending" },
      });
      await vi.waitFor(() => expect(closeSpy).toHaveBeenCalledWith("ws-pending"));

      dispatchMessage({
        channel: workspaceWindowChannel,
        requestId: "req-list-while-closing",
        command: { kind: "list" },
      });
      await vi.waitFor(() => {
        expect(win.postMessage).toHaveBeenCalledWith(
          expect.objectContaining({ channel: workspaceWindowChannel, requestId: "req-list-while-closing" }),
          "http://127.0.0.1",
        );
      });
      expect(win.postMessage).not.toHaveBeenCalledWith(
        expect.objectContaining({ requestId: "req-close-pending" }),
        "http://127.0.0.1",
      );

      releaseClose();
      await vi.waitFor(() => {
        expect(win.postMessage).toHaveBeenCalledWith(
          expect.objectContaining({ requestId: "req-close-pending" }),
          "http://127.0.0.1",
        );
      });
    } finally {
      stop();
    }
  });

  it("handles reorder command via platform.workspace.reorder and syncs order changes from platform.workspace.windows", async () => {
    const win = Object.assign(new EventTarget(), {
      postMessage: vi.fn(),
      open: vi.fn(),
    });
    vi.stubGlobal("window", win);
    vi.stubGlobal("location", { origin: "http://127.0.0.1", href: "http://127.0.0.1/?workspaceId=ws-a", reload: vi.fn() });
    vi.stubGlobal("history", { replaceState: vi.fn() });
    vi.stubGlobal("BroadcastChannel", class {
      onmessage: ((event: MessageEvent) => void) | null = null;
      addEventListener() {}
      removeEventListener() {}
      postMessage() {}
      close() {}
    });
    vi.stubGlobal("navigator", {
      locks: {
        request: vi.fn((_name: string, _opts: unknown, cb: (lock: object) => Promise<void>) => {
          void cb({});
          return Promise.resolve();
        }),
        query: vi.fn(async () => ({ held: [] })),
      },
    });

    let serverOrder = [
      { workspaceId: "ws-a", name: "Alpha", snapshotId: null, presentation: null },
      { workspaceId: "ws-b", name: "Beta", snapshotId: null, presentation: null },
      { workspaceId: "ws-c", name: "Gamma", snapshotId: null, presentation: null },
    ];
    mockPlatform["workspace.list_open"].mockImplementation(async () => [...serverOrder]);
    mockPlatform["workspace.reorder"].mockImplementation(async ({ workspaceIds }: { workspaceIds: string[] }) => {
      const byId = new Map(serverOrder.map(item => [item.workspaceId, item]));
      serverOrder = workspaceIds.map(id => byId.get(id)!).filter(Boolean);
      return [...serverOrder];
    });

    let windowsCallback: ((value: unknown) => void) | null = null;
    mockBridge.subscribe.mockImplementation(async (stream: string, _params: unknown, cb: (value: unknown) => void) => {
      if (stream === "platform.workspace.windows") windowsCallback = cb;
      return { id: `sub-${stream}`, close: vi.fn(async () => undefined) };
    });

    const views: { opened: { workspaceId: string }[] }[] = [];
    const controller = new WorkspaceWindowController({
      show: view => views.push({ opened: view.opened.map(item => ({ workspaceId: item.workspaceId })) }),
      close: vi.fn(async () => undefined),
      fail: vi.fn(),
    });
    const stop = controller.start();
    try {
      await vi.waitFor(() => expect(windowsCallback).not.toBeNull());

      // 1. Local reorder command delegates to platform.workspace.reorder and broadcasts updated list
      win.dispatchEvent(Object.assign(new Event("message"), {
        origin: "http://127.0.0.1",
        source: win,
        data: {
          channel: workspaceWindowChannel,
          requestId: "req-reorder-1",
          command: { kind: "reorder", workspaceIds: ["ws-c", "ws-a", "ws-b"] },
        },
      }));
      await vi.waitFor(() => {
        expect(mockPlatform["workspace.reorder"]).toHaveBeenCalledWith({ workspaceIds: ["ws-c", "ws-a", "ws-b"] });
      });
      await vi.waitFor(() => {
        expect(views.at(-1)?.opened.map(item => item.workspaceId)).toEqual(["ws-c", "ws-a", "ws-b"]);
      });

      // 2. Remote window reorder triggers platform.workspace.windows -> this window refreshes to match
      serverOrder = [
        { workspaceId: "ws-b", name: "Beta", snapshotId: null, presentation: null },
        { workspaceId: "ws-c", name: "Gamma", snapshotId: null, presentation: null },
        { workspaceId: "ws-a", name: "Alpha", snapshotId: null, presentation: null },
      ];
      windowsCallback!({
        workspaces: serverOrder.map(item => ({ workspaceId: item.workspaceId, name: item.name, snapshotId: null, sessionId: null, moduleInstances: {} })),
      });
      await vi.waitFor(() => {
        expect(views.at(-1)?.opened.map(item => item.workspaceId)).toEqual(["ws-b", "ws-c", "ws-a"]);
      });
    } finally {
      stop();
    }
  });

  it("uses 15s readyMs/replyMs/remoteMs defaults and routes open-target & show-toast across local and remote windows", async () => {
    const win = Object.assign(new EventTarget(), {
      postMessage: vi.fn(),
      open: vi.fn(),
      talyxDesktop: {
        openWorkspaceWindow: vi.fn(async () => undefined),
        onWorkspaceRequested: vi.fn(() => () => undefined),
      },
    });
    vi.stubGlobal("window", win);
    vi.stubGlobal("location", { origin: "http://127.0.0.1", href: "http://127.0.0.1/" });
    vi.stubGlobal("history", { replaceState: vi.fn() });

    const channels: Array<{ onmessage: ((event: MessageEvent) => void) | null; listeners: Set<(event: MessageEvent) => void> }> = [];
    class FakeBroadcastChannel {
      onmessage: ((event: MessageEvent) => void) | null = null;
      listeners = new Set<(event: MessageEvent) => void>();
      constructor() { channels.push(this); }
      addEventListener(_type: string, fn: (event: MessageEvent) => void) { this.listeners.add(fn); }
      removeEventListener(_type: string, fn: (event: MessageEvent) => void) { this.listeners.delete(fn); }
      postMessage(data: unknown) {
        const event = { data } as MessageEvent;
        for (const peer of channels) {
          if (peer === this) continue;
          peer.onmessage?.(event);
          for (const listener of [...peer.listeners]) listener(event);
        }
      }
      close() {
        const idx = channels.indexOf(this);
        if (idx >= 0) channels.splice(idx, 1);
      }
    }
    vi.stubGlobal("BroadcastChannel", FakeBroadcastChannel);

    const held = new Set<string>(["talyx-workspace:ws-remote"]);
    vi.stubGlobal("navigator", {
      locks: {
        request: vi.fn((name: string, _opts: unknown, cb: (lock: object | null) => Promise<void> | void) => {
          if (held.has(name)) { void cb(null); return Promise.resolve(); }
          held.add(name);
          void cb({});
          return Promise.resolve();
        }),
        query: vi.fn(async () => ({ held: [...held].map(name => ({ name })) })),
      },
    });

    mockPlatform["workspace.list_open"].mockResolvedValue([
      { workspaceId: "ws-local", name: "Local", snapshotId: null, presentation: null },
      { workspaceId: "ws-remote", name: "Remote", snapshotId: null, presentation: null },
    ]);

    const failSpy = vi.fn();
    const controller = new WorkspaceWindowController({
      show: vi.fn(),
      close: vi.fn(),
      fail: failSpy,
    });
    // Assert 15s timeout defaults (including remoteMs!)
    const timeouts = (controller as unknown as { timeouts: { readyMs: number; replyMs: number; remoteMs: number } }).timeouts;
    expect(timeouts.readyMs).toBe(15000);
    expect(timeouts.replyMs).toBe(15000);
    expect(timeouts.remoteMs).toBe(15000);

    const stop = controller.start();
    const peer = new FakeBroadcastChannel();
    const peerReceived: unknown[] = [];
    peer.onmessage = event => {
      if (event.data?.id === "ws-remote" && event.data?.request) {
        peerReceived.push(event.data.request);
        peer.postMessage({ requestId: event.data.requestId, unsaved: false });
      }
    };

    try {
      const dispatch = (source: unknown, data: unknown) => {
        win.dispatchEvent(Object.assign(new Event("message"), { origin: "http://127.0.0.1", source, data }));
      };

      // Local open-target waits for frame ready and dispatches openTarget + notice to frame
      const localFrameWin = { postMessage: vi.fn() } as unknown as Window;
      const localFrameReceived: unknown[] = [];
      let rejectOpenTargetError: string | null = null;
      (localFrameWin.postMessage as ReturnType<typeof vi.fn>).mockImplementation((msg: { requestId?: string; openTarget?: unknown; showToast?: unknown }) => {
        if (msg.requestId && (msg.openTarget || msg.showToast)) {
          localFrameReceived.push(msg);
          if (msg.openTarget && rejectOpenTargetError) {
            const err = rejectOpenTargetError;
            rejectOpenTargetError = null;
            dispatch(localFrameWin, { channel: workspaceWindowChannel, requestId: msg.requestId, error: err });
            return;
          }
          dispatch(localFrameWin, { channel: workspaceWindowChannel, requestId: msg.requestId, unsaved: false });
        }
      });
      controller.frame("ws-local", { contentWindow: localFrameWin } as unknown as HTMLIFrameElement);
      dispatch(localFrameWin, { channel: workspaceWindowChannel, requestId: "r-local", command: { kind: "ready", id: "ws-local" } });

      const target = { module: "quant", panelType: "workspace", objectId: "object:str_123" };
      const notice = {
        message: "Install extra packages before running.",
        actionLabel: "Open Packages",
        actionTarget: { module: "quant", panelType: "workspace", objectId: "packages" },
      };
      await controller.openTarget("ws-local", target, notice);
      expect(localFrameReceived).toContainEqual(expect.objectContaining({ openTarget: target, showToast: notice }));

      // Remote open-target & show-toast route over BroadcastChannel and bring Electron window forward
      await controller.openTarget("ws-remote", target);
      await controller.showToast("ws-remote", { message: "Import failed", tone: "failed" });
      expect(win.talyxDesktop.openWorkspaceWindow).toHaveBeenCalledWith("ws-remote");
      expect(peerReceived).toEqual([
        { openTarget: target },
        { showToast: { message: "Import failed", tone: "failed" } },
      ]);

      // Failed open-target command replies with error without invoking ui.fail (avoids double toast with caller)
      rejectOpenTargetError = "Panel rejected";
      dispatch(win, {
        channel: workspaceWindowChannel,
        requestId: "req-ot-fail",
        command: { kind: "open-target", workspaceId: "ws-local", target },
      });
      await vi.waitFor(() => {
        expect(win.postMessage).toHaveBeenCalledWith(
          expect.objectContaining({ channel: workspaceWindowChannel, requestId: "req-ot-fail", error: "Panel rejected" }),
          "http://127.0.0.1",
        );
      });
      expect(failSpy).not.toHaveBeenCalled();
    } finally {
      peer.close();
      stop();
    }
  });
});
