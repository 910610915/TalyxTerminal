import { afterEach, describe, expect, it, vi } from "vitest";
import { checkExitUnsaved, finalizeDesktopExit } from "./WorkspaceCloseFlow";
import { WorkspaceWindowController } from "./workspaceWindowController";
import { workspaceWindowChannel } from "./workspaceWindows";

const { mockPlatform, mockBridge } = vi.hoisted(() => ({
  mockPlatform: {
    "workspace.list_open": vi.fn(async () => []),
    "workspace.register_shell": vi.fn(async () => ({})),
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
  mockPlatform["workspace.register_shell"].mockReset().mockResolvedValue({});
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
});
