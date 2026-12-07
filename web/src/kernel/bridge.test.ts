import { afterEach, expect, it, vi } from "vitest";
import { FrontendKernel } from "./registry";
import { BridgeClient } from "./bridge";

/** A WebSocket stand-in: what the window sends is kept as [envelope, body]; ``receive`` delivers a Host frame. */
class Socket {
  static OPEN = 1;
  static last: Socket;
  readyState = 1;
  binaryType = "blob";
  sent: [Record<string, unknown>, unknown][] = [];
  onmessage?: (event: { data: ArrayBuffer }) => void;
  onclose?: () => void;
  constructor() { Socket.last = this; }
  send(data: Uint8Array) {
    const text = new TextDecoder().decode(data), cut = text.indexOf("\n");
    this.sent.push([JSON.parse(text.slice(0, cut)), cut === text.length - 1 ? undefined : JSON.parse(text.slice(cut + 1))]);
  }
  close() { this.readyState = 3; }
  receive(envelope: Record<string, unknown>, body?: unknown) {
    const text = JSON.stringify(envelope) + "\n" + (body === undefined ? "" : JSON.stringify(body));
    this.onmessage?.({ data: new TextEncoder().encode(text).buffer as ArrayBuffer });
  }
}

function connected() {
  vi.stubGlobal("WebSocket", Socket);
  vi.stubGlobal("location", { protocol: "http:", host: "127.0.0.1", reload: vi.fn() });
  const bridge = new BridgeClient(new FrontendKernel());
  bridge.open();
  return { bridge, socket: Socket.last };
}

afterEach(() => { vi.unstubAllGlobals(); });

it("a call goes out as one binary frame (envelope line, then the body) and its result comes back by id", async () => {
  const { bridge, socket } = connected();
  socket.receive({ t: "welcome", session: "s1", host: "h1" });
  const answer = bridge.call("market.instruments.search", { query: "AAPL" });
  await vi.waitFor(() => expect(socket.sent).toHaveLength(1));
  const [envelope, body] = socket.sent[0];
  expect(envelope).toMatchObject({ t: "call", cap: "market.instruments.search" });
  expect(body).toEqual({ query: "AAPL" });
  socket.receive({ t: "result", id: envelope.id }, { results: [] });
  await expect(answer).resolves.toEqual({ results: [] });
});

it("an error answer is the one error type, with its code", async () => {
  const { bridge, socket } = connected();
  socket.receive({ t: "welcome", session: "s1", host: "h1" });
  const answer = bridge.call("market.data.read", {});
  await vi.waitFor(() => expect(socket.sent).toHaveLength(1));
  socket.receive({ t: "error", id: socket.sent[0][0].id, err: { code: "invalid_input", message: "No series", execution: "not_started", effects: "none" } });
  await expect(answer).rejects.toMatchObject({ code: "invalid_input", message: "No series" });
});

it("a connection that comes back (the Host restarted) asks the page to start again, once, and sends nothing", async () => {
  const { bridge, socket } = connected();
  const restarted = vi.fn();
  bridge.onHostRestart = restarted;
  socket.receive({ t: "welcome", session: "s1", host: "h1" });
  expect(restarted).not.toHaveBeenCalled();
  socket.receive({ t: "welcome", session: "s2", host: "h2" });
  expect(restarted).toHaveBeenCalledOnce();
  expect(socket.sent).toHaveLength(0);
});

it("a stream whose provider restarted is opened again from its last cursor, and the reader never sees the gap", async () => {
  const { bridge, socket } = connected();
  socket.receive({ t: "welcome", session: "s1", host: "h1" });
  const items: unknown[] = [], ended = vi.fn();
  const opening = bridge.subscribe("market.session", { series: "s" }, item => { items.push(item); }, { onEnd: ended });
  await vi.waitFor(() => expect(socket.sent).toHaveLength(1));
  const [first] = socket.sent[0];
  socket.receive({ t: "result", id: first.id }, null);
  const subscription = await opening;
  socket.receive({ t: "item", sub: first.sub, cursor: "c1" }, { n: 1 });
  socket.receive({ t: "end", sub: first.sub, err: { code: "provider_restarted", message: "restarted", execution: "unknown", effects: "may_have_occurred" } });
  await vi.waitFor(() => expect(socket.sent).toHaveLength(2));
  const [again, params] = socket.sent[1];
  expect(again).toMatchObject({ t: "sub", cap: "market.session", cursor: "c1" });
  expect(params).toEqual({ series: "s" });
  expect(again.sub).not.toBe(first.sub);
  socket.receive({ t: "result", id: again.id }, null);
  socket.receive({ t: "item", sub: again.sub }, { n: 2 });
  await vi.waitFor(() => expect(items).toEqual([{ n: 1 }, { n: 2 }]));
  expect(ended).not.toHaveBeenCalled();
  await subscription.close();
  expect(socket.sent[2][0]).toMatchObject({ t: "unsub", sub: again.sub });
});

it("any other end of a stream reaches its reader", async () => {
  const { bridge, socket } = connected();
  socket.receive({ t: "welcome", session: "s1", host: "h1" });
  const ended = vi.fn();
  const opening = bridge.subscribe("market.quotes", {}, () => undefined, { onEnd: ended });
  await vi.waitFor(() => expect(socket.sent).toHaveLength(1));
  socket.receive({ t: "result", id: socket.sent[0][0].id }, null);
  await opening;
  socket.receive({ t: "end", sub: socket.sent[0][0].sub, err: { code: "unavailable", message: "stopped", execution: "unknown", effects: "none" } });
  await vi.waitFor(() => expect(ended).toHaveBeenCalledWith(expect.objectContaining({ code: "unavailable" })));
  expect(socket.sent).toHaveLength(1);
});

it("reconnecting with the same bootId resumes session and streams smoothly without reloading", async () => {
  vi.useFakeTimers();
  try {
    const { bridge, socket: first } = connected();
    const restarted = vi.fn();
    const reconnected = vi.fn();
    const reopened = vi.fn();
    const ended = vi.fn();
    const items: unknown[] = [];
    bridge.onHostRestart = restarted;
    bridge.onReconnect(reconnected);

    first.receive({ t: "welcome", session: "s1", host: "h1", bootId: "boot-same" });
    const opening = bridge.subscribe("platform.workspace.changes", {}, item => { items.push(item); }, { onEnd: ended, onReopen: reopened });
    await vi.waitFor(() => expect(first.sent).toHaveLength(1));
    first.receive({ t: "result", id: first.sent[0][0].id }, null);
    await opening;
    first.receive({ t: "item", sub: first.sent[0][0].sub, cursor: "c9" }, { kind: "opened" });
    await vi.waitFor(() => expect(items).toEqual([{ kind: "opened" }]));

    // Simulate transient sleep/network drop and reconnect to the SAME Host process.
    first.onclose?.();
    expect(ended).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(500);
    const second = Socket.last;
    expect(second).not.toBe(first);

    second.receive({ t: "welcome", session: "s2", host: "h1", bootId: "boot-same" });
    expect(restarted).not.toHaveBeenCalled();
    expect(reconnected).toHaveBeenCalledOnce();
    expect(bridge.getSessionId()).toBe("s2");
    expect(bridge.kernel.sessionId).toBe("s2");

    // Suspended stream automatically reopens from its last cursor.
    await vi.waitFor(() => expect(second.sent).toHaveLength(1));
    const [resub] = second.sent[0];
    expect(resub).toMatchObject({ t: "sub", cap: "platform.workspace.changes", cursor: "c9" });
    second.receive({ t: "result", id: resub.id }, null);
    await vi.waitFor(() => expect(reopened).toHaveBeenCalledOnce());
    second.receive({ t: "item", sub: resub.sub }, { kind: "saved" });
    await vi.waitFor(() => expect(items).toEqual([{ kind: "opened" }, { kind: "saved" }]));
    expect(ended).not.toHaveBeenCalled();
    bridge.close();
  } finally {
    vi.useRealTimers();
  }
});

it("reconnecting with a different bootId triggers onHostRestart once and does not reopen stale streams", async () => {
  vi.useFakeTimers();
  try {
    const { bridge, socket: first } = connected();
    const restarted = vi.fn();
    const reconnected = vi.fn();
    bridge.onHostRestart = restarted;
    bridge.onReconnect(reconnected);

    first.receive({ t: "welcome", session: "s1", host: "h1", bootId: "boot-old" });
    const opening = bridge.subscribe("platform.workspace.changes", {}, () => undefined);
    await vi.waitFor(() => expect(first.sent).toHaveLength(1));
    first.receive({ t: "result", id: first.sent[0][0].id }, null);
    await opening;

    first.onclose?.();
    await vi.advanceTimersByTimeAsync(500);
    const second = Socket.last;
    second.receive({ t: "welcome", session: "s2", host: "h2", bootId: "boot-new" });

    expect(restarted).toHaveBeenCalledOnce();
    expect(reconnected).not.toHaveBeenCalled();
    expect(second.sent).toHaveLength(0);
    bridge.close();
  } finally {
    vi.useRealTimers();
  }
});

it("does not duplicate server subscriptions when provider_restarted and WS disconnect race", async () => {
  vi.useFakeTimers();
  try {
    const { bridge, socket: first } = connected();
    const reopened = vi.fn();
    const ended = vi.fn();
    first.receive({ t: "welcome", session: "s1", host: "h1", bootId: "boot-same" });

    const opening = bridge.subscribe("market.quotes", { sym: "BTC" }, () => undefined, { onEnd: ended, onReopen: reopened });
    await vi.waitFor(() => expect(first.sent).toHaveLength(1));
    const [sub1] = first.sent[0];
    first.receive({ t: "result", id: sub1.id }, null);
    const sub = await opening;

    // Provider restarts -> bridge starts reopening (sends sub2 on socket 1)
    first.receive({ t: "end", sub: sub1.sub, err: { code: "provider_restarted", message: "restarted", execution: "unknown", effects: "none" } });
    await vi.waitFor(() => expect(first.sent).toHaveLength(2));
    expect(first.sent[1][0]).toMatchObject({ t: "sub", cap: "market.quotes" });

    // WS drops before sub2 gets a reply, then reconnects to the same Host
    first.onclose?.();
    await vi.advanceTimersByTimeAsync(500);
    const second = Socket.last;
    expect(second).not.toBe(first);
    second.receive({ t: "welcome", session: "s2", host: "h1", bootId: "boot-same" });

    // Exactly ONE sub frame is sent on the new socket (no duplicate subscription leak).
    await vi.waitFor(() => expect(second.sent).toHaveLength(1));
    const [sub3] = second.sent[0];
    expect(sub3).toMatchObject({ t: "sub", cap: "market.quotes" });
    second.receive({ t: "result", id: sub3.id }, null);
    await vi.waitFor(() => expect(reopened).toHaveBeenCalledOnce());
    expect(second.sent).toHaveLength(1);
    expect(ended).not.toHaveBeenCalled();

    await sub.close();
    expect(second.sent[1][0]).toMatchObject({ t: "unsub", sub: sub3.sub });
    bridge.close();
  } finally {
    vi.useRealTimers();
  }
});

it("settles pending ready waiters and notifies suspended streams onEnd if onHostRestart fails without reloading", async () => {
  vi.useFakeTimers();
  try {
    const { bridge, socket: first } = connected();
    const ended = vi.fn();
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => undefined);
    bridge.onHostRestart = () => { throw new Error("reload blocked"); };

    first.receive({ t: "welcome", session: "s1", host: "h1", bootId: "boot-old" });
    const opening = bridge.subscribe("platform.workspace.changes", {}, () => undefined, { onEnd: ended });
    await vi.waitFor(() => expect(first.sent).toHaveLength(1));
    first.receive({ t: "result", id: first.sent[0][0].id }, null);
    await opening;

    // Disconnect and queue a call awaiting bridge readiness
    first.onclose?.();
    const waitingCall = bridge.call("platform.workspace.list_open", {});
    const waitingHandled = expect(waitingCall).rejects.toMatchObject({ code: "connection_lost" });

    await vi.advanceTimersByTimeAsync(500);
    const second = Socket.last;
    second.receive({ t: "welcome", session: "s2", host: "h2", bootId: "boot-new" });

    // Pending call rejects immediately instead of hanging for 120s, and suspended stream gets onEnd.
    await waitingHandled;
    expect(ended).toHaveBeenCalledWith(expect.objectContaining({ code: "connection_lost" }));
    expect(second.sent).toHaveLength(0);
    errorSpy.mockRestore();
    bridge.close();
  } finally {
    vi.useRealTimers();
  }
});
