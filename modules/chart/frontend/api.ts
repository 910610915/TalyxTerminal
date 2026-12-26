import { t } from "./i18n";
/* Chart's own backend: private routes (POST /m/chart/<path>) and its two streams, each a WebSocket on a private route
   (/streams/chart/<chartId>, /streams/workspace) whose last message is {end: null | error}. Errors arrive in the
   platform's one format. */
import { ContractError, failure, type ErrorValue, type ModuleContext, type Subscription } from "@talyx/sdk";
import type { ChartItem, Routes, WorkspaceItem } from "./wire";

export const DEFAULT_POST_TIMEOUT_MS = 15_000;
export const CATALOG_POST_TIMEOUT_MS = 25_000;
export const SAVE_POST_TIMEOUT_MS = 10_000;
export const RECONNECT_DELAYS_MS = [500, 1000, 2000, 4000, 8000, 10_000] as const;

export function reconnectDelay(attempt: number): number {
  return RECONNECT_DELAYS_MS[Math.min(Math.max(0, attempt), RECONNECT_DELAYS_MS.length - 1)];
}

/** Run `callback` whenever the page transitions back to visible (e.g. waking from sleep or switching tabs). */
export function onPageVisible(callback: () => void): () => void {
  if (typeof document === "undefined" || typeof document.addEventListener !== "function") return () => undefined;
  const handler = () => { if (document.visibilityState === "visible") callback(); };
  document.addEventListener("visibilitychange", handler);
  return () => document.removeEventListener("visibilitychange", handler);
}

export async function post<P extends keyof Routes>(
  ctx: ModuleContext,
  path: P,
  body: Routes[P][0],
  options?: { timeoutMs?: number },
): Promise<Routes[P][1]> {
  const defaultTimeout = path === "/charts/save"
    ? SAVE_POST_TIMEOUT_MS
    : path === "/indicators/catalog"
      ? CATALOG_POST_TIMEOUT_MS
      : DEFAULT_POST_TIMEOUT_MS;
  const timeoutMs = options?.timeoutMs ?? defaultTimeout;
  const controller = typeof AbortController === "function" ? new AbortController() : null;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<never>((_, reject) => {
    timer = setTimeout(() => {
      controller?.abort();
      reject(failure("timeout", t("{path} timed out", { path }), undefined, "unknown"));
    }, timeoutMs);
  });
  let response: Response;
  try {
    const init: RequestInit = {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      ...(controller ? { signal: controller.signal } : {}),
    };
    response = await Promise.race([ctx.routes.fetch(path, init), timeout]);
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") {
      throw failure("timeout", t("{path} timed out", { path }), undefined, "unknown");
    }
    throw error;
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }
  const value = await response.json() as Routes[P][1] & { error?: ErrorValue };
  if (response.ok) return value;
  if (value.error) throw new ContractError(value.error);
  throw failure("handler_error", t("{path} answered {status}", { path, status: response.status }));
}

function closeErrorCode(code: number | undefined): ErrorValue["code"] {
  if (code === 4404) return "not_found";
  if (code === 4403) return "permission_denied";
  if (code === 4400) return "invalid_input";
  return "connection_lost";
}

/** A stream of Chart's backend over its WebSocket; `onEnd` hears how it ended (an error, or none when closed cleanly).
    Any close without an explicit server `{end}` frame — even code 1000 — is treated as an unexpected disconnect; Host
    4400/4403/4404 close codes map to terminal ContractError codes so callers stop reconnecting. */
function stream<T>(ctx: ModuleContext, path: string, onItem: (item: T) => void, onEnd: (error?: ErrorValue) => void): Promise<Subscription> {
  const socket = ctx.routes.websocket(path);
  socket.binaryType = "arraybuffer";
  const decoder = new TextDecoder();
  let ended = false;
  let closedLocally = false;
  let settled = false;
  const end = (error?: ErrorValue) => { if (!ended) { ended = true; onEnd(error); } };
  socket.onmessage = event => {
    const value = JSON.parse(typeof event.data === "string" ? event.data : decoder.decode(event.data as ArrayBuffer)) as T & { end?: ErrorValue | null };
    if (value !== null && typeof value === "object" && "end" in value && Object.keys(value).length === 1) end(value.end ?? undefined);
    else onItem(value);
  };
  return new Promise((resolve, reject) => {
    socket.onopen = () => {
      settled = true;
      resolve({ id: path, close: async () => { closedLocally = true; ended = true; socket.close(); } });
    };
    socket.onerror = () => {
      // Wait for `onclose` (guaranteed to follow `onerror`) so Host close codes (4400/4403/4404) are preserved.
    };
    socket.onclose = event => {
      const code = closeErrorCode(event?.code);
      if (!settled) {
        settled = true;
        reject(failure(code, event?.reason || t("Chart's stream {path} could not open", { path }), undefined, "not_started"));
        return;
      }
      if (!ended && !closedLocally) {
        end({ code, message: event?.reason || t("Chart's stream closed"), execution: "unknown", effects: "none" } as ErrorValue);
      }
    };
  });
}

export function subscribeChart(ctx: ModuleContext, chartId: string, onItem: (item: ChartItem) => void, onEnd: (error?: ErrorValue) => void): Promise<Subscription> {
  return stream(ctx, `/streams/chart/${encodeURIComponent(chartId)}`, onItem, onEnd);
}

export function subscribeWorkspace(ctx: ModuleContext, onItem: (item: WorkspaceItem) => void, onEnd: (error?: ErrorValue) => void): Promise<Subscription> {
  return stream(ctx, "/streams/workspace", onItem, onEnd);
}
