/* Unified managed stream lifecycle: exponential-backoff reconnect, terminal error stop,
   page-visibility recovery, and close-race protection for Chart WebSocket & SDK streams. */
import type { ErrorValue, Subscription } from "@talyx/sdk";
import { onPageVisible, reconnectDelay } from "./api";

/** Default terminal stream error codes that permanently halt reconnection. */
export const DEFAULT_TERMINAL_STREAM_CODES: ReadonlySet<string> = new Set([
  "not_found",
  "permission_denied",
  "invalid_input",
]);

export interface ManagedStreamOptions<T> {
  /** Open one underlying subscription and wire `onItem` and `onEnd`. Invoked synchronously on `start()`. */
  connect: (
    onItem: (item: T) => void,
    onEnd: (error?: ErrorValue) => void,
  ) => Promise<Subscription>;
  /** Invoked for every item received while this stream generation is active. */
  onItem: (item: T) => void;
  /** Invoked when a subscription resolves; `reconnecting` is true on any retry/recovery after initial connect. */
  onOpen?: (reconnecting: boolean) => void;
  /** Invoked when the stream ends with an error or fails to open; `terminal` is true if reconnection stops. */
  onError?: (error: unknown, terminal: boolean) => void;
  /** Error codes treated as terminal (no further reconnects). Defaults to `DEFAULT_TERMINAL_STREAM_CODES`. */
  terminalCodes?: ReadonlySet<string>;
  /** Whether an explicit clean stream end (`onEnd(undefined)`) should also schedule a reconnect (default: false). */
  reconnectOnCleanEnd?: boolean;
  /** Whether returning to a visible tab immediately retries when disconnected (default: true). */
  reconnectOnVisible?: boolean;
  /** Custom backoff delay function (defaults to `reconnectDelay`). */
  delayFn?: (attempt: number) => number;
}

export class ManagedStream<T> {
  private subscription: Promise<Subscription | null> = Promise.resolve(null);
  private timer: ReturnType<typeof setTimeout> | null = null;
  private stopVisibility: (() => void) | null = null;
  private attempt = 0;
  private generation = 0;
  private hasConnectedOnce = false;
  private _disconnected = false;
  private _closed = false;

  constructor(private readonly options: ManagedStreamOptions<T>) {}

  get disconnected(): boolean {
    return this._disconnected;
  }

  get closed(): boolean {
    return this._closed;
  }

  /** Begin connecting and register page-visibility recovery if enabled. */
  start(): void {
    if (this._closed) return;
    if (this.options.reconnectOnVisible !== false && !this.stopVisibility) {
      this.stopVisibility = onPageVisible(() => {
        if (this._closed) return;
        if (this._disconnected || this.timer !== null) {
          this.attempt = 0;
          this.open(true);
        }
      });
    }
    this.open(false);
  }

  /** Trigger an immediate reconnect attempt if the stream is still open. */
  reconnectNow(): void {
    if (this._closed) return;
    this.attempt = 0;
    this.open(true);
  }

  /** Permanently close this stream, cancelling any pending timer, visibility hook, and active/in-flight subscription. */
  close(): void {
    if (this._closed) return;
    this._closed = true;
    this.generation += 1;
    this._disconnected = false;
    this.clearTimer();
    this.stopVisibility?.();
    this.stopVisibility = null;
    const sub = this.subscription;
    this.subscription = Promise.resolve(null);
    void sub.then(s => s?.close()).catch(() => undefined);
  }

  private clearTimer(): void {
    if (this.timer !== null) {
      clearTimeout(this.timer);
      this.timer = null;
    }
  }

  private isTerminal(error: unknown): boolean {
    const code = error && typeof error === "object" && "code" in error
      ? String((error as { code?: unknown }).code ?? "")
      : "";
    if (!code) return false;
    const codes = this.options.terminalCodes ?? DEFAULT_TERMINAL_STREAM_CODES;
    return codes.has(code);
  }

  private scheduleReconnect(gen: number): void {
    if (this._closed || gen !== this.generation || this.timer !== null) return;
    this._disconnected = true;
    const delayFn = this.options.delayFn ?? reconnectDelay;
    const delay = delayFn(this.attempt++);
    this.timer = setTimeout(() => {
      this.timer = null;
      if (this._closed || gen !== this.generation) return;
      this.open(true);
    }, delay);
  }

  private open(reconnecting: boolean): void {
    if (this._closed) return;
    this.clearTimer();
    const prevSub = this.subscription;
    const gen = ++this.generation;
    this._disconnected = false;
    void prevSub.then(s => s?.close()).catch(() => undefined);

    const handleEnd = (error?: ErrorValue) => {
      if (this._closed || gen !== this.generation) return;
      this.subscription = Promise.resolve(null);
      if (!error) {
        if (this.options.reconnectOnCleanEnd) {
          this.scheduleReconnect(gen);
        }
        return;
      }
      const terminal = this.isTerminal(error);
      this.options.onError?.(error, terminal);
      if (!terminal) {
        this.scheduleReconnect(gen);
      }
    };

    let rawConnect: Promise<Subscription>;
    try {
      rawConnect = this.options.connect(
        item => {
          if (this._closed || gen !== this.generation) return;
          this.attempt = 0;
          this.options.onItem(item);
        },
        handleEnd,
      );
    } catch (error) {
      rawConnect = Promise.reject(error);
    }

    this.subscription = rawConnect.then(
      sub => {
        if (this._closed || gen !== this.generation) {
          void sub.close();
          return null;
        }
        const wasReconnect = reconnecting || this.hasConnectedOnce;
        this.hasConnectedOnce = true;
        this.attempt = 0;
        this.options.onOpen?.(wasReconnect);
        return sub;
      },
      error => {
        if (this._closed || gen !== this.generation) return null;
        this.subscription = Promise.resolve(null);
        const terminal = this.isTerminal(error);
        this.options.onError?.(error, terminal);
        if (!terminal) {
          this.scheduleReconnect(gen);
        }
        return null;
      },
    );
  }
}
