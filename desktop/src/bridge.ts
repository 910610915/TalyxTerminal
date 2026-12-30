import fs from "node:fs";
import path from "node:path";
import WebSocket, { type RawData } from "ws";
import { t } from "./i18n";

export const DEFAULT_RECONNECT_DELAYS_MS = [500, 1000, 2000, 5000] as const;
const DESKTOP_CAPABILITIES = ["toast", "capture", "activate"] as const;
const PING_INTERVAL_MS = 60_000;
const WELCOME_TIMEOUT_MS = 30_000;

export interface BridgeErrorPayload {
  code?: string;
  message?: string;
}

export class BridgeError extends Error {
  readonly code: string | undefined;
  constructor(payload: BridgeErrorPayload) {
    super(payload.message || payload.code || "Bridge call failed");
    this.name = "BridgeError";
    this.code = payload.code;
  }
}

export interface DesktopToastPayload {
  id: string;
  title: string;
  message: string;
  silent: boolean;
}

export interface HostBridgeOptions {
  url: string;
  dataRoot: string;
  onReconnect?: () => void;
  onDesktopToast?: (payload: DesktopToastPayload) => void;
  onDesktopActivate?: () => void;
  reconnectDelaysMs?: readonly number[];
}

interface PendingCall {
  resolve: (value: unknown) => void;
  reject: (reason: unknown) => void;
  timer: NodeJS.Timeout;
}

interface ActiveSubscription {
  key: string;
  subId: string;
  capability: string;
  params: unknown;
  onItem: (item: unknown) => void;
  closed: boolean;
}

function encodeFrame(envelope: Record<string, unknown>, body?: unknown): Buffer {
  const head = JSON.stringify(envelope);
  const payload = body === undefined ? `${head}\n` : `${head}\n${JSON.stringify(body)}`;
  return Buffer.from(payload, "utf8");
}

function rawDataToBuffer(data: RawData): Buffer {
  if (Buffer.isBuffer(data)) return data;
  if (Array.isArray(data)) return Buffer.concat(data);
  if (data instanceof ArrayBuffer) return Buffer.from(data);
  return Buffer.from(String(data), "utf8");
}

/** Authenticated `/ws/bridge` client owned by the Electron main process (no Origin header, Bearer desktopToken). */
export class HostBridge {
  readonly url: string;
  readonly dataRoot: string;
  session: string | null = null;
  bootId: string | null = null;

  private readonly onReconnect?: () => void;
  private readonly onDesktopToast?: (payload: DesktopToastPayload) => void;
  private readonly onDesktopActivate?: () => void;
  private readonly reconnectDelaysMs: readonly number[];
  private ws: WebSocket | null = null;
  private connected = false;
  private closed = false;
  private hasWelcomedOnce = false;
  private nextId = 1;
  private reconnectAttempt = 0;
  private reconnectTimer: NodeJS.Timeout | null = null;
  private pingTimer: NodeJS.Timeout | null = null;
  private readonly pending = new Map<string, PendingCall>();
  private readonly subscriptions = new Map<string, ActiveSubscription>();
  private readonly connectWaiters: Array<{ resolve: () => void; reject: (err: Error) => void }> = [];

  constructor(options: HostBridgeOptions) {
    this.url = options.url;
    this.dataRoot = options.dataRoot;
    this.onReconnect = options.onReconnect;
    this.onDesktopToast = options.onDesktopToast;
    this.onDesktopActivate = options.onDesktopActivate;
    this.reconnectDelaysMs = options.reconnectDelaysMs?.length
      ? options.reconnectDelaysMs
      : DEFAULT_RECONNECT_DELAYS_MS;
  }

  /** Establish the initial `/ws/bridge` connection and complete the `welcome` + `desktop_hello` handshake. */
  async connect(): Promise<void> {
    if (this.closed) {
      throw new Error("HostBridge is already closed");
    }
    await this.openSocket(true);
  }

  isConnected(): boolean {
    return this.connected && this.ws !== null && this.ws.readyState === WebSocket.OPEN;
  }

  private readDesktopToken(): string {
    const instancePath = path.join(this.dataRoot, "host", "instance.json");
    const parsed = JSON.parse(fs.readFileSync(instancePath, "utf8")) as Record<string, unknown>;
    if (typeof parsed.desktopToken !== "string" || !parsed.desktopToken) {
      throw new Error("desktopToken is missing from host/instance.json");
    }
    return parsed.desktopToken;
  }

  private sendOn(sock: WebSocket, envelope: Record<string, unknown>, body?: unknown): void {
    sock.send(encodeFrame(envelope, body));
  }

  sendControl(envelope: Record<string, unknown>, body?: unknown): boolean {
    if (!this.isConnected() || !this.ws) return false;
    try {
      this.sendOn(this.ws, envelope, body);
      return true;
    } catch (error) {
      console.warn("Failed to send desktop control frame:", error);
      return false;
    }
  }

  sendToastResult(id: string, ok: boolean, error: string | null): void {
    this.sendControl({ t: "desktop_toast_result", id, ok, error });
  }

  sendToastClicked(id: string): void {
    this.sendControl({ t: "desktop_toast_clicked", id });
  }

  sendPowerResume(): void {
    this.sendControl({ t: "desktop_power_resume" });
  }

  private resolveConnectWaiters(): void {
    while (this.connectWaiters.length > 0) {
      this.connectWaiters.shift()?.resolve();
    }
  }

  private rejectConnectWaiters(error: Error): void {
    while (this.connectWaiters.length > 0) {
      this.connectWaiters.shift()?.reject(error);
    }
  }

  private failAllPending(message: string): void {
    const error = new Error(message);
    for (const [id, item] of this.pending.entries()) {
      clearTimeout(item.timer);
      this.pending.delete(id);
      item.reject(error);
    }
  }

  private clearPingTimer(): void {
    if (this.pingTimer) {
      clearInterval(this.pingTimer);
      this.pingTimer = null;
    }
  }

  private scheduleReconnect(): void {
    if (this.closed || this.reconnectTimer) return;
    const delay = this.reconnectDelaysMs[Math.min(this.reconnectAttempt, this.reconnectDelaysMs.length - 1)];
    this.reconnectAttempt += 1;
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (this.closed) return;
      void this.openSocket(false).catch((error) => {
        if (!this.closed) {
          console.warn("Desktop bridge reconnect failed:", error instanceof Error ? error.message : String(error));
          this.scheduleReconnect();
        }
      });
    }, delay);
  }

  private openSocket(initial: boolean): Promise<void> {
    return new Promise<void>((resolve, reject) => {
      let token: string;
      try {
        token = this.readDesktopToken();
      } catch (error) {
        reject(error instanceof Error ? error : new Error(String(error)));
        return;
      }

      const sock = new WebSocket(this.url, {
        headers: { Authorization: `Bearer ${token}` },
        perMessageDeflate: false,
        maxPayload: 0,
      });

      let settled = false;
      const welcomeTimer = setTimeout(() => {
        if (settled) return;
        settled = true;
        sock.terminate();
        reject(new Error("Timed out waiting for Host /ws/bridge welcome"));
      }, WELCOME_TIMEOUT_MS);

      const finishHandshake = (err: Error | null): void => {
        if (settled) return;
        settled = true;
        clearTimeout(welcomeTimer);
        if (err) reject(err);
        else resolve();
      };

      sock.on("message", (raw) => {
        const buffer = rawDataToBuffer(raw);
        const nl = buffer.indexOf(0x0a);
        const headText = (nl >= 0 ? buffer.subarray(0, nl) : buffer).toString("utf8");
        const bodyBuf = nl >= 0 && nl < buffer.length - 1 ? buffer.subarray(nl + 1) : null;
        let envelope: Record<string, unknown>;
        try {
          envelope = JSON.parse(headText) as Record<string, unknown>;
        } catch (error) {
          console.warn("Ignoring malformed bridge envelope:", error);
          return;
        }
        const kind = envelope.t;
        if (kind === "welcome") {
          if (this.closed) {
            sock.close();
            finishHandshake(new Error("HostBridge closed during handshake"));
            return;
          }
          const wasReconnect = this.hasWelcomedOnce;
          this.hasWelcomedOnce = true;
          this.reconnectAttempt = 0;
          this.session = typeof envelope.session === "string" ? envelope.session : null;
          this.bootId = typeof envelope.bootId === "string" ? envelope.bootId : null;
          this.ws = sock;
          this.connected = true;
          this.clearPingTimer();
          this.pingTimer = setInterval(() => {
            if (this.ws === sock && sock.readyState === WebSocket.OPEN) {
              try {
                sock.ping();
              } catch (error) {
                console.warn("Desktop bridge ping failed:", error);
              }
            }
          }, PING_INTERVAL_MS);
          // Immediately announce desktop host capabilities on every (re)connection.
          this.sendOn(sock, { t: "desktop_hello", capabilities: [...DESKTOP_CAPABILITIES] });
          this.resolveConnectWaiters();
          finishHandshake(null);
          if (wasReconnect) {
            void this.resubscribeAll();
            if (this.onReconnect) {
              try {
                this.onReconnect();
              } catch (error) {
                console.warn("Desktop bridge reconnect hook failed:", error);
              }
            }
          }
          return;
        }

        if (kind === "result" || kind === "error") {
          const id = typeof envelope.id === "string" ? envelope.id : "";
          const pending = this.pending.get(id);
          if (!pending) return;
          clearTimeout(pending.timer);
          this.pending.delete(id);
          if (kind === "error") {
            const errPayload = (envelope.err && typeof envelope.err === "object"
              ? envelope.err
              : {}) as BridgeErrorPayload;
            pending.reject(new BridgeError(errPayload));
          } else {
            let value: unknown = null;
            if (bodyBuf && bodyBuf.length > 0) {
              try {
                value = JSON.parse(bodyBuf.toString("utf8"));
              } catch (error) {
                pending.reject(error);
                return;
              }
            }
            pending.resolve(value);
          }
          return;
        }

        if (kind === "item" || kind === "end") {
          const subId = typeof envelope.sub === "string" ? envelope.sub : "";
          const entry = this.findSubscriptionBySubId(subId);
          if (!entry || entry.closed) return;
          if (kind === "end") {
            const errObj = envelope.err as BridgeErrorPayload | undefined;
            if (!this.closed && errObj?.code === "provider_restarted") {
              void this.openSubscription(entry).catch((error) => {
                console.warn(`Failed to reopen subscription ${entry.capability}:`, error);
              });
            }
            return;
          }
          let item: unknown = null;
          if (bodyBuf && bodyBuf.length > 0) {
            try {
              item = JSON.parse(bodyBuf.toString("utf8"));
            } catch (error) {
              console.warn(`Ignoring malformed stream item on ${entry.capability}:`, error);
              return;
            }
          }
          try {
            entry.onItem(item);
          } catch (error) {
            console.warn(`Desktop stream handler failed for ${entry.capability}:`, error);
          }
          return;
        }

        if (kind === "desktop_toast") {
          const id = typeof envelope.id === "string" ? envelope.id : "";
          const title = typeof envelope.title === "string" ? envelope.title : "TALYX-Fork";
          const message = typeof envelope.message === "string" ? envelope.message : "";
          const silent = Boolean(envelope.silent);
          if (this.onDesktopToast) {
            this.onDesktopToast({ id, title, message, silent });
          } else if (id) {
            this.sendToastResult(id, false, "No desktop notification handler registered");
          }
          return;
        }

        if (kind === "desktop_activate") {
          if (this.onDesktopActivate) {
            this.onDesktopActivate();
          }
          return;
        }

        if (kind === "call") {
          const callId = envelope.id;
          this.sendOn(sock, {
            t: "error",
            id: callId,
            err: {
              code: "not_found",
              message: t("The desktop has no panels"),
              execution: "not_started",
              effects: "none",
            },
          });
        }
      });

      sock.on("error", (error) => {
        if (!settled) {
          finishHandshake(error instanceof Error ? error : new Error(String(error)));
        }
      });

      sock.on("close", () => {
        const wasActive = this.ws === sock;
        if (wasActive) {
          this.ws = null;
          this.connected = false;
          this.clearPingTimer();
          this.failAllPending("The desktop's connection to the Host closed");
        }
        if (!settled) {
          finishHandshake(new Error("Host /ws/bridge closed before welcome"));
        }
        if (!this.closed && (wasActive || !initial)) {
          this.scheduleReconnect();
        }
      });
    });
  }

  private findSubscriptionBySubId(subId: string): ActiveSubscription | undefined {
    for (const entry of this.subscriptions.values()) {
      if (entry.subId === subId) return entry;
    }
    return undefined;
  }

  private async waitUntilConnected(deadlineMs: number): Promise<WebSocket> {
    while (true) {
      if (this.closed) {
        throw new Error("The desktop's connection to the Host closed");
      }
      if (this.connected && this.ws && this.ws.readyState === WebSocket.OPEN) {
        return this.ws;
      }
      const remaining = deadlineMs - Date.now();
      if (remaining <= 0) {
        throw new Error("Timed out waiting for Host /ws/bridge connection");
      }
      await new Promise<void>((resolve, reject) => {
        const timer = setTimeout(() => {
          const idx = this.connectWaiters.findIndex((item) => item.resolve === onResolve);
          if (idx >= 0) this.connectWaiters.splice(idx, 1);
          reject(new Error("Timed out waiting for Host /ws/bridge connection"));
        }, remaining);
        const onResolve = (): void => {
          clearTimeout(timer);
          resolve();
        };
        const onReject = (err: Error): void => {
          clearTimeout(timer);
          reject(err);
        };
        this.connectWaiters.push({ resolve: onResolve, reject: onReject });
      });
    }
  }

  /** Invoke a public platform action over `/ws/bridge`. */
  async call<T = unknown>(capability: string, value: unknown = {}, timeoutMs = 60_000): Promise<T> {
    const deadline = Date.now() + timeoutMs;
    const sock = await this.waitUntilConnected(deadline);
    const remaining = Math.max(50, deadline - Date.now());
    const id = `d${this.nextId++}`;
    return new Promise<T>((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`Timed out calling ${capability}`));
      }, remaining);
      this.pending.set(id, {
        resolve: resolve as (val: unknown) => void,
        reject,
        timer,
      });
      try {
        this.sendOn(sock, { t: "call", id, cap: capability }, value ?? {});
      } catch (error) {
        clearTimeout(timer);
        this.pending.delete(id);
        reject(error);
      }
    });
  }

  private async openSubscription(entry: ActiveSubscription): Promise<void> {
    if (entry.closed || this.closed) return;
    const deadline = Date.now() + 30_000;
    const sock = await this.waitUntilConnected(deadline);
    const reqId = `d${this.nextId++}`;
    const subId = `ds${this.nextId++}`;
    entry.subId = subId;
    await new Promise<void>((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(reqId);
        reject(new Error(`Timed out subscribing to ${entry.capability}`));
      }, 30_000);
      this.pending.set(reqId, {
        resolve: () => resolve(),
        reject,
        timer,
      });
      try {
        this.sendOn(sock, { t: "sub", id: reqId, sub: subId, cap: entry.capability }, entry.params ?? {});
      } catch (error) {
        clearTimeout(timer);
        this.pending.delete(reqId);
        reject(error);
      }
    });
  }

  private async resubscribeAll(): Promise<void> {
    for (const entry of this.subscriptions.values()) {
      if (entry.closed || this.closed) continue;
      try {
        await this.openSubscription(entry);
      } catch (error) {
        console.warn(`Failed to resubscribe to ${entry.capability}:`, error);
      }
    }
  }

  /** Subscribe to a public platform stream; automatically re-subscribes on reconnect. */
  async subscribe(
    capability: string,
    params: unknown,
    onItem: (item: unknown) => void,
  ): Promise<() => void> {
    const key = `sub-${this.nextId++}`;
    const entry: ActiveSubscription = {
      key,
      subId: "",
      capability,
      params,
      onItem,
      closed: false,
    };
    this.subscriptions.set(key, entry);
    await this.openSubscription(entry);
    return () => {
      if (entry.closed) return;
      entry.closed = true;
      this.subscriptions.delete(key);
      if (entry.subId && this.isConnected() && this.ws) {
        try {
          this.sendOn(this.ws, { t: "unsub", sub: entry.subId });
        } catch (error) {
          console.warn(`Failed to unsubscribe from ${capability}:`, error);
        }
      }
    };
  }

  close(): void {
    this.closed = true;
    this.connected = false;
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    this.clearPingTimer();
    const sock = this.ws;
    this.ws = null;
    if (sock) {
      try {
        sock.close();
      } catch (error) {
        console.warn("Error closing desktop bridge socket:", error);
      }
    }
    for (const entry of this.subscriptions.values()) {
      entry.closed = true;
    }
    this.subscriptions.clear();
    this.rejectConnectWaiters(new Error("The desktop's connection to the Host closed"));
    this.failAllPending("The desktop's connection to the Host closed");
  }
}
